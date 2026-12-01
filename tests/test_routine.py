import json
import hashlib
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from prf_dev.integration import JJRepository
from prf_dev import routine


def run(args, cwd=None):
    subprocess.run(args, cwd=cwd, check=True, capture_output=True, text=True)


class RoutineAttestationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo_path = self.root / "repo"
        run(["jj", "git", "init", "--colocate", str(self.repo_path)])
        self.repo = JJRepository(self.repo_path)
        run(["jj", "--ignore-working-copy", "-R", str(self.repo_path), "new"])
        # Capture a stable base, then create one candidate change and an empty successor for staging.
        base = self.repo.resolve("@-")
        (self.repo_path / "change.txt").write_text("candidate\n")
        run(["jj", "-R", str(self.repo_path), "new"])
        self.candidate = self.repo.resolve("@-")
        run(["jj", "--ignore-working-copy", "-R", str(self.repo_path), "bookmark", "create", "test-base", "-r", base])
        run(["jj", "--ignore-working-copy", "-R", str(self.repo_path), "bookmark", "create", "candidate", "-r", self.candidate])
        run(["jj", "--ignore-working-copy", "-R", str(self.repo_path), "bookmark", "create", "staging", "-r", "@"])
        self.keys = {}
        principals = {}
        for name, role in [("coder", "routine-coder"), ("reviewer", "routine-reviewer"), ("stager", "routine-stager")]:
            private = self.root / f"{name}_key"
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(private)])
            pub = private.with_suffix(".pub").read_text().strip()
            self.keys[name] = private
            principals[name] = {"public_key": " ".join(pub.split()[:2]), "roles": [role],
                                "repositories": ["fixture"], "status": "active"}
        self.policy = self.root / "trust.json"
        self.policy.write_text(json.dumps({"schema": "prf-dev.routine-trust-policy.v1", "policy_id": "fixture-v1",
                                           "principals": principals}))
        self.evidence = self.root / "evidence.txt"
        self.evidence.write_text("reviewed fixture evidence\n")
        self.submission = self.root / "submission.json"
        self.review = self.root / "review.json"
        self.stage = self.root / "stage.json"
        self.execution_log = self.root / "qualification.json"
        candidate_tree = self.repo.tree(self.candidate)
        argv = ["/run/symphony-tools/command", "fixture", "qualification"]
        executable = shutil.which("/usr/bin/true") or "/usr/bin/true"
        self.execution_log.write_text(json.dumps({
            "schema": "symphony.command-execution.v1",
            "configured_argv": ["true", "fixture", "qualification"],
            "argv": argv,
            "runner_argv": [
                shutil.which("bwrap") or "/usr/bin/bwrap", "--die-with-parent", "--unshare-user",
                "--unshare-pid", "--unshare-net", "--cap-drop", "ALL", "--ro-bind", "/", "/", "--proc", "/proc",
                "--dev", "/dev", "--tmpfs", "/run", "--tmpfs", "/tmp", "--tmpfs", "/home",
                "--dir", "/run/symphony-tools", "--ro-bind", executable,
                "/run/symphony-tools/command", "--dir", "/workspace", "--bind",
                str(self.repo_path), "/workspace", "--chdir", "/workspace",
                *sum((["--ro-bind", "/dev/null", str(key)] for key in self.keys.values()), []),
                "--", *argv,
            ],
            "executable": executable,
            "masked_signer_keys": [str(key.resolve()) for key in self.keys.values()],
            "command": shlex.join(argv),
            "cwd": str(self.repo_path),
            "candidate_tree_before": candidate_tree,
            "candidate_tree_after": candidate_tree,
            "started_at_unix_ns": 1,
            "finished_at_unix_ns": 2,
            "exit_code": 0,
            "output": "fixture command passed against candidate tree\n",
        }))
        self.execution_receipts = [{"command": shlex.join(argv), "status": "passed",
            "tree": candidate_tree, "ref": str(self.execution_log),
            "sha256": hashlib.sha256(self.execution_log.read_bytes()).hexdigest()}]
        routine.submission(self.repo, repository_id="fixture", issue="PRO-106", base_ref="test-base",
            candidate_ref="candidate", principal="coder", key=self.keys["coder"], evidence=self.evidence,
            trust_path=self.policy, output=self.submission)
        routine.review(self.submission, verdict="approved", principal="reviewer", key=self.keys["reviewer"],
            evidence=self.evidence, trust_path=self.policy, output=self.review)
        routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base", staged_ref="staging",
            principal="stager", key=self.keys["stager"], execution_receipts=self.execution_receipts, trust_path=self.policy,
            output=self.stage)

    def tearDown(self):
        self.tmp.cleanup()

    def verify(self, *, issue="PRO-106", source="candidate", target="staging", trust=None):
        return routine.verify(self.repo, self.submission, self.review, self.stage,
            trust_path=trust or self.policy, repository_id="fixture", issue=issue,
            source_ref=source, target_ref=target)

    def test_signed_candidate_review_and_staging_verify_offline(self):
        result = self.verify()
        self.assertEqual("verified", result["status"])
        self.assertEqual(["coder", "reviewer", "stager"], [result[k] for k in ("coder", "reviewer", "stager")])
        command = [sys.executable, str(ROOT / "bin/prf-dev"), "routine", "verify", "--repo", str(self.repo_path),
            "--repository-id", "fixture", "--issue", "PRO-106", "--candidate-ref", "candidate",
            "--staging-ref", "staging", "--submission", str(self.submission), "--review", str(self.review),
            "--staging-receipt", str(self.stage), "--trust-policy", str(self.policy)]
        cli_result = subprocess.run(command, check=False, capture_output=True, text=True)
        self.assertEqual(0, cli_result.returncode, cli_result.stderr)
        self.assertEqual("verified", json.loads(cli_result.stdout)["status"])

    def test_signed_exact_tree_execution_waiver(self):
        evidence = self.root / "host-backstop.md"
        evidence.write_text("BACKSTOP FAST PASSED on the exact candidate tree; isolated runner waived by owner approval.\n")
        staged = self.repo.resolve("staging")
        tree = self.repo.tree(staged)
        waiver = {
            "schema": "prf-dev.routine-execution-waiver.v1",
            "reason": "Owner-approved one-time waiver of isolated execution; host pass evidence retained.",
            "candidate_commit": self.candidate,
            "candidate_tree": self.repo.tree(self.candidate),
            "staging_commit": staged,
            "staging_tree": tree,
            "evidence_ref": str(evidence),
            "evidence_sha256": hashlib.sha256(evidence.read_bytes()).hexdigest(),
        }
        waiver_stage = self.root / "waiver-stage.json"
        routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base", staged_ref="staging",
            principal="stager", key=self.keys["stager"], execution_receipts=[], execution_waiver=waiver,
            trust_path=self.policy, output=waiver_stage)
        verified = routine.verify(self.repo, self.submission, self.review, waiver_stage,
            trust_path=self.policy, repository_id="fixture", issue="PRO-106",
            source_ref="candidate", target_ref="staging")
        self.assertEqual("verified", verified["status"])
        evidence.write_text("changed after signature\n")
        with self.assertRaisesRegex(routine.RoutineError, "digest"):
            routine.verify(self.repo, self.submission, self.review, waiver_stage,
                trust_path=self.policy, repository_id="fixture", issue="PRO-106",
                source_ref="candidate", target_ref="staging")

    def test_swapped_issue_and_wrong_key_policy_fail(self):
        with self.assertRaisesRegex(routine.RoutineError, "issue"):
            self.verify(issue="PRO-999")
        wrong = self.root / "wrong.json"
        value = json.loads(self.policy.read_text())
        value["principals"]["reviewer"]["public_key"] = value["principals"]["coder"]["public_key"]
        wrong.write_text(json.dumps(value))
        with self.assertRaisesRegex(routine.RoutineError, "Could not verify signature"):
            self.verify(trust=wrong)
        with self.assertRaisesRegex(routine.RoutineError, "repository"):
            routine.verify(self.repo, self.submission, self.review, self.stage, trust_path=self.policy,
                repository_id="other-repo", issue="PRO-106", source_ref="candidate", target_ref="staging")

    def test_candidate_mutation_invalidates_commit_binding(self):
        with self.assertRaisesRegex(routine.RoutineError, "candidate commit/tree"):
            self.verify(source="test-base")

    def test_staging_admission_rejects_nonzero_command_artifact_even_with_matching_digest(self):
        artifact = json.loads(self.execution_log.read_text())
        artifact["exit_code"] = 7
        self.execution_log.write_text(json.dumps(artifact))
        receipts = [dict(self.execution_receipts[0])]
        receipts[0]["sha256"] = hashlib.sha256(self.execution_log.read_bytes()).hexdigest()
        with self.assertRaisesRegex(routine.RoutineError, "successful isolated command"):
            routine.staging(self.repo, self.submission, self.review,
                staging_base_ref="test-base", staged_ref="staging", principal="stager",
                key=self.keys["stager"], execution_receipts=receipts, trust_path=self.policy,
                output=self.root / "rejected-stage.json")

        artifact["exit_code"] = 0
        artifact["candidate_tree_after"] = "0" * 40
        self.execution_log.write_text(json.dumps(artifact))
        receipts[0]["sha256"] = hashlib.sha256(self.execution_log.read_bytes()).hexdigest()
        with self.assertRaisesRegex(routine.RoutineError, "successful isolated command"):
            routine.staging(self.repo, self.submission, self.review,
                staging_base_ref="test-base", staged_ref="staging", principal="stager",
                key=self.keys["stager"], execution_receipts=receipts, trust_path=self.policy,
                output=self.root / "rejected-tree-stage.json")

    def test_staging_admission_rejects_execution_without_isolated_signer_boundary(self):
        artifact = json.loads(self.execution_log.read_text())
        artifact["runner_argv"].remove("--unshare-net")
        self.execution_log.write_text(json.dumps(artifact))
        receipts = [dict(self.execution_receipts[0])]
        receipts[0]["sha256"] = hashlib.sha256(self.execution_log.read_bytes()).hexdigest()
        with self.assertRaisesRegex(routine.RoutineError, "isolated command"):
            routine.staging(self.repo, self.submission, self.review,
                staging_base_ref="test-base", staged_ref="staging", principal="stager",
                key=self.keys["stager"], execution_receipts=receipts, trust_path=self.policy,
                output=self.root / "rejected-isolation-stage.json")

    def test_staging_admission_requires_receipts_for_candidate_and_combined_result_trees(self):
        (self.repo_path / "combined-only.txt").write_text("combined staging tree\n")
        run(["jj", "-R", str(self.repo_path), "new"])
        staged = self.repo.resolve("@")
        run(["jj", "--ignore-working-copy", "-R", str(self.repo_path), "bookmark", "set",
             "--revision", staged, "staging"])
        staging_tree = self.repo.tree(staged)
        staging_artifact = self.root / "combined-qualification.json"
        artifact = json.loads(self.execution_log.read_text())
        artifact["candidate_tree_before"] = staging_tree
        artifact["candidate_tree_after"] = staging_tree
        staging_artifact.write_text(json.dumps(artifact))
        staging_receipt = {"command": artifact["command"], "status": "passed", "tree": staging_tree,
                           "ref": str(staging_artifact),
                           "sha256": hashlib.sha256(staging_artifact.read_bytes()).hexdigest()}
        incomplete = [dict(self.execution_receipts[0])]
        with self.assertRaisesRegex(routine.RoutineError, "must cover both"):
            routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base",
                staged_ref="staging", principal="stager", key=self.keys["stager"],
                execution_receipts=incomplete, trust_path=self.policy,
                output=self.root / "missing-combined-receipt.json")

        complete = [dict(self.execution_receipts[0]), staging_receipt]
        result = self.root / "combined-stage.json"
        routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base",
            staged_ref="staging", principal="stager", key=self.keys["stager"],
            execution_receipts=complete, trust_path=self.policy, output=result)
        self.assertEqual("verified", routine.verify(self.repo, self.submission, self.review, result,
            trust_path=self.policy, repository_id="fixture", issue="PRO-106",
            source_ref="candidate", target_ref="staging")["status"])

    def test_modified_review_and_self_review_fail_closed(self):
        record = json.loads(self.review.read_text())
        record["verdict"] = "rejected"
        self.review.write_text(json.dumps(record))
        with self.assertRaisesRegex(routine.RoutineError, "payload digest"):
            self.verify()

    def test_self_review_and_substituted_staging_receipt_fail(self):
        policy = json.loads(self.policy.read_text())
        policy["principals"]["coder"]["roles"].append("routine-reviewer")
        self.policy.write_text(json.dumps(policy))
        self.submission.unlink(); self.submission.with_name(self.submission.name + ".sig").unlink()
        routine.submission(self.repo, repository_id="fixture", issue="PRO-106", base_ref="test-base",
            candidate_ref="candidate", principal="coder", key=self.keys["coder"], evidence=self.evidence,
            trust_path=self.policy, output=self.submission)
        self.review.unlink(); self.review.with_name(self.review.name + ".sig").unlink()
        routine.review(self.submission, verdict="approved", principal="coder", key=self.keys["coder"],
            evidence=self.evidence, trust_path=self.policy, output=self.review)
        with self.assertRaisesRegex(routine.RoutineError, "coder cannot review their own submission"):
            routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base", staged_ref="staging",
                principal="stager", key=self.keys["stager"], execution_receipts=self.execution_receipts, trust_path=self.policy,
                output=self.stage)
        self.review.unlink(); self.review.with_name(self.review.name + ".sig").unlink()
        routine.review(self.submission, verdict="approved", principal="reviewer", key=self.keys["reviewer"],
            evidence=self.evidence, trust_path=self.policy, output=self.review)
        self.stage.unlink(); self.stage.with_name(self.stage.name + ".sig").unlink()
        routine.staging(self.repo, self.submission, self.review, staging_base_ref="test-base", staged_ref="staging",
            principal="stager", key=self.keys["stager"], execution_receipts=self.execution_receipts, trust_path=self.policy,
            output=self.stage)
        receipt = json.loads(self.stage.read_text())
        receipt["staging_result_tree"] = "0" * 40
        self.stage.write_text(json.dumps(receipt))
        with self.assertRaisesRegex(routine.RoutineError, "payload digest"):
            self.verify()


if __name__ == "__main__":
    unittest.main()
