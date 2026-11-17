import contextlib
import datetime as dt
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from prf_dev import cli


def canonical_hash(value, _config):
    data = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return "sha256:" + hashlib.sha256(data).hexdigest()


def run(args):
    return subprocess.run(args, check=True, capture_output=True, text=True)


class RepairBundleVerifierTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.keys = {}
        self.principals = {}
        roles = {
            "authorizer": "repair-authorizer",
            "executor": "repair-executor",
            "reviewer": "independent-reviewer",
            "governor-a": "governance-member",
            "governor-b": "governance-member",
            "governor-c": "governance-member",
        }
        for name, role in roles.items():
            key = self.root / f"{name}.key"
            run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)])
            public = " ".join(key.with_suffix(".key.pub").read_text().split()[:2])
            self.keys[name] = key
            self.principals[name] = {"public_key": public, "roles": [role],
                "repositories": ["fixture-repo"],
                "refs": ["refs/heads/candidate"],
                "operations": ["rewrite_local_git_history_metadata"], "status": "active"}
        self.trust = {"schema": "prf-dev-trust-policy.v1", "policy_id": "fixture-policy",
                      "principals": self.principals, "governance_threshold": 3}
        self.trust_path = self.root / "trust.json"
        self.trust_path.write_text(json.dumps(self.trust))
        self.snapshot = {"schema": "workspace-snapshot.v1", "profile": {}, "repositories": [],
                         "toolchain_sources": {}, "policy_roots": {}, "procedure": {},
                         "claim_boundary": "fixture", "toolchain_catalog_sha256": "b" * 64,
                         "trust_policy_root": None}
        self.snapshot["snapshot_root"] = canonical_hash(self.snapshot, {})
        self.snapshot_root = self.snapshot["snapshot_root"]
        self.assessment = {"schema": "repair-assessment.v1", "assessment_id": "fixture-assessment",
                           "snapshot_root": self.snapshot_root, "repository_id": "fixture-repo",
                           "incident": "fixture incident", "observed_defect": "empty commit metadata",
                           "recoverable_states": ["source revision"], "missing_information": [],
                           "proposed_actions": [], "claim_boundary": "synthetic test"}
        self.auth = {"schema": "repair-authorization.v1", "authorization_id": "fixture-auth",
                     "repository_id": "fixture-repo", "source_ref": "refs/heads/candidate",
                     "target_ref": "refs/heads/candidate", "source_revision": "1" * 40,
                     "target_revision": "2" * 40,
                     "operations": ["rewrite_local_git_history_metadata"],
                     "expires_at": self.future(), "snapshot_root": self.snapshot_root,
                     "trust_policy_root": canonical_hash(self.trust, {}), "authority_claim": True,
                     "governance_signatures": []}
        self.execution = {"schema": "repair-execution.v1", "repository_id": "fixture-repo",
                          "snapshot_root": self.snapshot_root, "authorization_root": "",
                          "executed_at": self.future(),
                          "source_ref": self.auth["source_ref"], "target_ref": self.auth["target_ref"],
                          "source_revision": self.auth["source_revision"],
                          "target_revision": self.auth["target_revision"],
                          "operations": self.auth["operations"], "operation_ids": ["jj-operation-fixture"],
                          "before_refs": [{"ref": self.auth["source_ref"], "revision": self.auth["source_revision"]}],
                          "after_refs": [{"ref": self.auth["target_ref"], "revision": self.auth["target_revision"]}],
                          "commands": [{"argv": ["jj", "rebase"], "exit_code": 0,
                                        "stdout_sha256": "c" * 64, "stderr_sha256": "d" * 64}],
                          "before_tree": "3" * 40, "after_tree": "3" * 40,
                          "conflicts": [], "exceptions": [], "source_mapping": [
                              {"source_revision": "4" * 40, "target_revision": "5" * 40,
                               "source_tree": "6" * 40, "target_tree": "6" * 40,
                               "disposition": "omitted"}],
                          "verification_results": [{"name": "tree-and-diff-check", "status": "passed",
                                                    "evidence_path": "evidence/tree-check.json"}],
                          "limitations": [], "evidence": [], "evidence_manifest_root": ""}
        self.review = {"schema": "repair-review.v1", "snapshot_root": self.snapshot_root,
                       "execution_root": "", "verdict": "approved", "findings": [], "limitations": []}
        self.write("workspace-snapshot.v1.json", self.snapshot)
        self.write("assessment.v1.json", self.assessment)
        evidence_dir = self.bundle / "evidence"
        evidence_dir.mkdir()
        (evidence_dir / "tree-check.json").write_text("{\"passed\":true}\n")
        evidence_items = [{"path": "evidence/tree-check.json",
                           "sha256": hashlib.sha256((evidence_dir / "tree-check.json").read_bytes()).hexdigest()}]
        self.execution["evidence"] = evidence_items
        self.execution["evidence_manifest_root"] = canonical_hash(evidence_items, {})
        self.rebuild_signed_records()

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def future():
        return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).replace(microsecond=0).isoformat()

    def write(self, filename, value):
        (self.bundle / filename).write_text(json.dumps(value, sort_keys=True))

    def sign_digest(self, principal, role, digest, signature_filename):
        payload = self.root / f"{signature_filename}.payload"
        payload.write_text(digest, encoding="utf-8")
        payload_signature = payload.with_name(payload.name + ".sig")
        payload_signature.unlink(missing_ok=True)
        run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.keys[principal]), "-n", role, str(payload)])
        (self.bundle / signature_filename).write_bytes(payload_signature.read_bytes())
        return {"principal": principal, "namespace": role, "payload_digest": digest,
                "file": signature_filename,
                "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()}

    def sign_record(self, value, filename, principal, role, signature_filename):
        digest = canonical_hash(value, {})
        signature = self.sign_digest(principal, role, digest, signature_filename)
        signed = {**value, "signature": signature}
        self.write(filename, signed)
        return signed

    def rebuild_signed_records(self, *, reviewer_principal="reviewer"):
        for path in self.bundle.glob("*.sig"):
            path.unlink()
        for path in self.bundle.glob("*.json"):
            path.unlink()
        self.write("workspace-snapshot.v1.json", self.snapshot)
        self.write("assessment.v1.json", self.assessment)
        auth_body = {**self.auth, "governance_signatures": []}
        gov_payload = cli._governance_payload(auth_body)
        for principal, suffix in (("governor-a", "a"), ("governor-b", "b"), ("governor-c", "c")):
            digest = canonical_hash(gov_payload, {})
            auth_body["governance_signatures"].append(
                self.sign_digest(principal, "governance-member", digest, f"governance-{suffix}.sig"))
        authorization = self.sign_record(auth_body, "authorization.v1.json", "authorizer",
                                         "repair-authorizer", "authorization.sig")
        self.execution["executed_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self.execution["authorization_root"] = canonical_hash(
            {key: value for key, value in authorization.items() if key != "signature"}, {})
        execution = self.sign_record(self.execution, "execution.v1.json", "executor",
                                     "repair-executor", "execution.sig")
        self.review["reviewed_at"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()
        self.review["execution_root"] = canonical_hash(
            {key: value for key, value in execution.items() if key != "signature"}, {})
        self.sign_record(self.review, "review.v1.json", reviewer_principal,
                         "independent-reviewer", "review.sig")

    def reseal_policy(self):
        self.auth["trust_policy_root"] = canonical_hash(self.trust, {})
        self.trust_path.write_text(json.dumps(self.trust))
        self.rebuild_signed_records()

    def verify(self):
        output = io.StringIO()
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(output):
            code = cli.cmd_verify(type("Args", (), {"offline": True, "artifact": str(self.bundle),
                                                     "trust_policy": str(self.trust_path)})())
        return code, json.loads(output.getvalue())

    def test_valid_authorization_execution_and_independent_review_verify(self):
        code, report = self.verify()
        self.assertEqual(0, code)
        self.assertEqual("verified-with-limitations", report["status"])

    def test_verification_report_is_written_exclusively_outside_the_bundle(self):
        output = self.root / "repair-verification.v1.json"
        args = type("Args", (), {"offline": True, "artifact": str(self.bundle),
                                  "trust_policy": str(self.trust_path), "output": str(output)})()
        stdout = io.StringIO()
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(stdout):
            code = cli.cmd_verify(args)
        self.assertEqual(0, code)
        report = json.loads(output.read_text())
        self.assertEqual(report, json.loads(stdout.getvalue()))
        self.assertEqual("repair-verification.v1", report["schema"])
        self.assertEqual(0o600, output.stat().st_mode & 0o777)

    def test_verification_report_refuses_existing_or_bundle_local_output(self):
        existing = self.root / "report.json"
        existing.write_text("keep\n")
        args = type("Args", (), {"offline": True, "artifact": str(self.bundle),
                                  "trust_policy": str(self.trust_path), "output": str(existing)})()
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), \
             self.assertRaisesRegex(cli.PrfDevError, "refusing to overwrite"):
            cli.cmd_verify(args)
        inside = self.bundle / "final-report.json"
        args.output = str(inside)
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), \
             self.assertRaisesRegex(cli.PrfDevError, "stored outside the evidence bundle"):
            cli.cmd_verify(args)

    def test_preflight_requires_signed_prior_authorization_and_matching_worktree(self):
        repo = self.root / "preflight-repo"
        repo.mkdir()
        run(["git", "init", "-q", str(repo)])
        run(["git", "-C", str(repo), "config", "user.name", "Fixture"])
        run(["git", "-C", str(repo), "config", "user.email", "fixture@example.test"])
        (repo / "source.txt").write_text("source\n")
        run(["git", "-C", str(repo), "add", "source.txt"])
        run(["git", "-C", str(repo), "commit", "-qm", "source"])
        source = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                                check=True, capture_output=True, text=True).stdout.strip()
        tree = subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD^{tree}"],
                              check=True, capture_output=True, text=True).stdout.strip()
        run(["git", "-C", str(repo), "update-ref", "refs/heads/candidate", source])

        with patch.object(cli, "canonical_hash", side_effect=canonical_hash):
            working_tree = cli._working_tree_evidence(repo, {})
            snapshot = {"schema": "workspace-snapshot.v1", "profile": {},
                "repositories": [{"repository_id": "fixture-repo", "available": True,
                    "git_commit": source, "git_tree": tree, "working_tree_clean": True,
                    "working_tree_evidence": working_tree}],
                "toolchain_sources": {}, "policy_roots": {}, "procedure": {},
                "claim_boundary": "fixture", "toolchain_catalog_sha256": "b" * 64,
                "trust_policy_root": None}
            snapshot["snapshot_root"] = canonical_hash(snapshot, {})
            snapshot_path = self.root / "preflight-snapshot.json"
            snapshot_path.write_text(json.dumps(snapshot))
            authorization_body = {**self.auth, "source_ref": "refs/heads/candidate",
                "target_ref": "refs/heads/candidate", "source_revision": source,
                "target_revision": "2" * 40, "snapshot_root": snapshot["snapshot_root"],
                "authority_claim": False, "trust_policy_root": canonical_hash(self.trust, {})}
            authorization_path = self.bundle / "preflight-authorization.json"
            self.sign_record(authorization_body, authorization_path.name, "authorizer",
                             "repair-authorizer", "preflight-authorization.sig")
            output = io.StringIO()
            args = type("Args", (), {"repo": str(repo), "authorization": str(authorization_path),
                "snapshot": str(snapshot_path), "trust_policy": str(self.trust_path)})()
            with patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(output):
                self.assertEqual(0, cli.cmd_repair_preflight(args))
            self.assertEqual("authorized-for-execution", json.loads(output.getvalue())["status"])

            (repo / "source.txt").write_text("changed after authorization\n")
            with patch.object(cli, "load_config", return_value={}):
                with self.assertRaisesRegex(cli.PrfDevError, "worktree does not match the snapshot"):
                    cli.cmd_repair_preflight(args)

    def test_authorization_payload_mutation_is_rejected(self):
        path = self.bundle / "authorization.v1.json"
        value = json.loads(path.read_text())
        value["operations"] = ["rewrite another range"]
        path.write_text(json.dumps(value))
        with self.assertRaisesRegex(cli.PrfDevError, "execution is not bound to the approved authorization"):
            self.verify()

    def test_expired_authorization_is_rejected(self):
        self.auth["expires_at"] = "2000-01-01T00:00:00Z"
        self.rebuild_signed_records()
        with self.assertRaisesRegex(cli.PrfDevError, "outside the signed authorization window"):
            self.verify()

    def test_out_of_scope_authorizer_and_revoked_key_are_rejected(self):
        self.principals["authorizer"]["operations"] = ["other-operation"]
        self.reseal_policy()
        with self.assertRaisesRegex(cli.PrfDevError, "outside its trusted operations scope"):
            self.verify()
        self.principals["authorizer"]["operations"] = ["rewrite_local_git_history_metadata"]
        self.principals["authorizer"]["status"] = "revoked"
        self.reseal_policy()
        with self.assertRaisesRegex(cli.PrfDevError, "not active and authorized"):
            self.verify()

    def test_wrong_trusted_key_is_rejected(self):
        self.principals["authorizer"]["public_key"] = self.principals["executor"]["public_key"]
        self.reseal_policy()
        with self.assertRaisesRegex(cli.PrfDevError, "Could not verify signature"):
            self.verify()

    def test_signer_role_collision_and_evidence_substitution_are_rejected(self):
        self.principals["authorizer"]["roles"].append("independent-reviewer")
        self.reseal_policy()
        self.rebuild_signed_records(reviewer_principal="authorizer")
        with self.assertRaisesRegex(cli.PrfDevError, "signer role collision"):
            self.verify()
        self.rebuild_signed_records()
        (self.bundle / "evidence/tree-check.json").write_text("{\"passed\":false}\n")
        with self.assertRaisesRegex(cli.PrfDevError, "evidence digest mismatch"):
            self.verify()


if __name__ == "__main__":
    unittest.main()
