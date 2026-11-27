import json
import hashlib
from pathlib import Path
import subprocess
import tempfile
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from prf_dev import cli

class PublicationAndSchemaTests(unittest.TestCase):
    def test_all_allowlisted_files_exist(self):
        entries = [x for x in (ROOT / "PUBLICATION.allowlist").read_text().splitlines() if x]
        self.assertTrue(entries)
        self.assertTrue(all((ROOT / item).is_file() and not (ROOT / item).is_symlink() for item in entries))

    def test_all_json_artifacts_parse(self):
        for path in [*ROOT.rglob("*.json")]:
            with self.subTest(path=path.relative_to(ROOT)):
                json.loads(path.read_text())

    def test_snapshot_schema_requires_immutable_repository_identity(self):
        schema = json.loads((ROOT / "schemas/workspace-snapshot.v1.json").read_text())
        record = {"schema": "workspace-snapshot.v1", "profile": {}, "repositories": [],
                  "toolchain_sources": {}, "toolchain_catalog_sha256":"0"*64, "policy_roots": {},
                  "trust_policy_root":None, "procedure": {}, "claim_boundary": "identity only", "snapshot_root": "sha256:" + "0"*64}
        cli._validate_schema_value(record, schema, "snapshot", schema)
        record["unexpected"] = True
        with self.assertRaises(cli.PrfDevError):
            cli._validate_schema_value(record, schema, "snapshot", schema)

    def test_snapshot_schema_enforces_nullable_trust_root_type(self):
        schema = json.loads((ROOT / "schemas/workspace-snapshot.v1.json").read_text())
        record = {"schema": "workspace-snapshot.v1", "profile": {}, "repositories": [],
                  "toolchain_sources": {}, "toolchain_catalog_sha256": "0" * 64,
                  "policy_roots": {}, "trust_policy_root": None, "procedure": {},
                  "claim_boundary": "identity only", "snapshot_root": "sha256:" + "0" * 64}
        record["trust_policy_root"] = 7
        with self.assertRaisesRegex(cli.PrfDevError, "must be "):
            cli._validate_schema_value(record, schema, "snapshot", schema)

    def test_snapshot_worktree_evidence_binds_tracked_and_untracked_changes(self):
        with tempfile.TemporaryDirectory() as raw:
            repo = Path(raw)
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.name", "Fixture"], check=True)
            subprocess.run(["git", "-C", str(repo), "config", "user.email", "fixture@example.test"], check=True)
            tracked = repo / "tracked.txt"
            tracked.write_text("base\n")
            subprocess.run(["git", "-C", str(repo), "add", "tracked.txt"], check=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-qm", "base"], check=True)
            tracked.write_text("changed\n")
            untracked = repo / "new.txt"
            untracked.write_text("untracked\n")
            digest = lambda value, _config: "sha256:" + hashlib.sha256(
                json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
            with patch.object(cli, "canonical_hash", side_effect=digest):
                evidence = cli._working_tree_evidence(repo, {})
                snapshot = {"repositories": [{"repository_id": "fixture",
                    "working_tree_evidence": evidence}]}
                cli._verify_worktree_manifests(snapshot, {})
                evidence["untracked_files"][0]["sha256"] = "f" * 64
                with self.assertRaisesRegex(cli.PrfDevError, "commitment mismatch"):
                    cli._verify_worktree_manifests(snapshot, {})
            self.assertNotEqual(hashlib.sha256(b"").hexdigest(), evidence["tracked_patch_sha256"])

    def test_signature_schema_requires_signing_time_and_role_record_binding(self):
        schema = json.loads((ROOT / "schemas/authorization.v1.json").read_text())
        signature = {"principal":"test", "namespace":"repair-authorizer",
                     "payload_digest":"sha256:"+"0"*64, "file":"a.sig"}
        with self.assertRaises(cli.PrfDevError):
            cli._validate_schema_value(signature, schema["$defs"]["signature"], "signature", schema)

    def test_integration_gate_exposes_audit_preflight_promote_and_verify(self):
        audit = cli.build_parser().parse_args(["integration", "audit-workspaces", "--repo", "/tmp/repo"])
        self.assertEqual("audit-workspaces", audit.integration_command)
        self.assertIs(audit.func, cli.cmd_integration_audit_workspaces)
        args = cli.build_parser().parse_args(["integration", "preflight", "--repo", "/tmp/repo",
                                              "--admission-record", "/tmp/admission.json",
                                              "--stability-report", "/tmp/stability.json"])
        self.assertEqual("integration", args.command)
        self.assertEqual("preflight", args.integration_command)
        self.assertIs(args.func, cli.cmd_integration_preflight)
        self.assertEqual("main@origin", args.main_ref)
        recovery = cli.build_parser().parse_args(["integration", "preflight", "--repo", "/tmp/repo",
            "--admission-record", "/tmp/admission.json", "--main-recovery",
            "--stability-report", "/tmp/stability.json"])
        self.assertTrue(recovery.main_recovery)
        promote = cli.build_parser().parse_args(["integration", "promote", "--repo", "/tmp/repo",
            "--preflight-report", "/tmp/report.json", "--preflight-sha256", "0"*64,
            "--admission-record", "/tmp/admission.json", "--record", "/tmp/promotion.json",
            "--staging-refs", "agent-c-staging", "symphony-staging",
            "--repository-id", "prf", "--agent-trust-policy", "/tmp/policy.json",
            "--agent-auth-state", "/tmp/challenge-state.json",
            "--agent-auth-response", "/tmp/challenge-response.json"])
        self.assertIs(promote.func, cli.cmd_integration_promote)
        self.assertEqual(["agent-c-staging", "symphony-staging"], promote.staging_refs)
        verify = cli.build_parser().parse_args(["integration", "verify", "--repo", "/tmp/repo",
            "--record", "/tmp/promotion.json"])
        self.assertIs(verify.func, cli.cmd_integration_verify)
        sync = cli.build_parser().parse_args(["integration", "sync-main", "--repo", "/tmp/repo"])
        self.assertEqual("main@origin", sync.main_ref)
        self.assertIs(sync.func, cli.cmd_integration_sync_main)
        trigger = cli.build_parser().parse_args(["integration", "trigger", "--repo", "/tmp/repo",
            "--review-decision", "/tmp/review.json", "--staging-receipt", "/tmp/stage.json",
            "--issue", "PRO-94", "--reviewer", "reviewer-1", "--records-dir", "/tmp/records",
            "--stability-report", "/tmp/stability.json", "--repository-id", "prf",
            "--agent-trust-policy", "/tmp/policy.json", "--agent-auth-state", "/tmp/challenge-state.json",
            "--agent-auth-response", "/tmp/challenge-response.json"])
        self.assertIs(trigger.func, cli.cmd_integration_trigger)

    def test_candidate_registry_cli_is_read_only_except_explicit_register(self):
        capture = cli.build_parser().parse_args(["candidate", "capture", "--repo", "/tmp/repo",
            "--lane", "symphony", "--repository-id", "prf", "--workspace-id", "agent-c-1",
            "--source-ref", "candidate", "--integration-base-ref", "integration",
            "--lane-base-ref", "symphony-staging", "--scope", "PRO-123", "--output", "/tmp/submission.json"])
        self.assertIs(capture.func, cli.cmd_candidate_capture)
        register = cli.build_parser().parse_args(["candidate", "register", "--repo", "/tmp/repo",
                                                  "--registry", "/tmp/candidates.jsonl",
                                                  "--submission", "/tmp/candidate.json"])
        self.assertIs(register.func, cli.cmd_candidate_register)
        listing = cli.build_parser().parse_args(["candidate", "list", "--registry", "/tmp/candidates.jsonl"])
        self.assertIs(listing.func, cli.cmd_candidate_list)
        plan = cli.build_parser().parse_args(["candidate", "plan", "--registry", "/tmp/candidates.jsonl",
                                              "--candidate-ids", "a" * 64])
        self.assertIs(plan.func, cli.cmd_candidate_plan)
        cycle = cli.build_parser().parse_args(["candidate", "cycle-plan", "--repo", "/tmp/repo",
            "--registry", "/tmp/candidates.jsonl", "--ledger", "/tmp/dispositions.jsonl",
            "--candidate-ids", "a" * 64])
        self.assertIs(cycle.func, cli.cmd_candidate_cycle_plan)
        assemble = cli.build_parser().parse_args(["candidate", "cycle-assemble", "--repo", "/tmp/repo",
            "--registry", "/tmp/candidates.jsonl", "--ledger", "/tmp/dispositions.jsonl",
            "--candidate-ids", "a" * 64,
            "--workspace", "/tmp/cycle", "--output", "/tmp/cycle.json"])
        self.assertIs(assemble.func, cli.cmd_candidate_cycle_assemble)
        admit = cli.build_parser().parse_args(["candidate", "admit", "--repo", "/tmp/repo",
            "--registry", "/tmp/candidates.jsonl", "--candidate-id", "a" * 64,
            "--lane-ref", "agent-c-staging", "--receipt", "/tmp/staging.json"])
        self.assertIs(admit.func, cli.cmd_candidate_admit)
        check = cli.build_parser().parse_args(["candidate", "cycle-check", "--assembly", "/tmp/cycle.json",
            "--output", "/tmp/cycle-checked.json"])
        self.assertIs(check.func, cli.cmd_candidate_cycle_check)
        cycle_record = cli.build_parser().parse_args(["candidate", "cycle-record", "--repo", "/tmp/repo",
            "--assembly", "/tmp/assembly.json", "--promotion", "/tmp/promotion.json",
            "--ledger", "/tmp/dispositions.jsonl",
            "--output", "/tmp/epoch.json"])
        self.assertIs(cycle_record.func, cli.cmd_candidate_cycle_record)

    def test_routine_attestation_exposes_submit_review_stage_and_verify(self):
        submit = cli.build_parser().parse_args(["routine", "submit", "--repo", "/tmp/repo",
            "--repository-id", "prf", "--issue", "PRO-123", "--base-ref", "base",
            "--candidate-ref", "candidate", "--signer", "coder", "--key", "/tmp/coder",
            "--evidence", "/tmp/evidence", "--trust-policy", "/tmp/trust.json", "--output", "/tmp/submission.json"])
        self.assertIs(submit.func, cli.cmd_routine_submit)
        verify = cli.build_parser().parse_args(["routine", "verify", "--repo", "/tmp/repo",
            "--repository-id", "prf", "--issue", "PRO-123", "--candidate-ref", "candidate",
            "--staging-ref", "staging", "--submission", "/tmp/submission.json",
            "--review", "/tmp/review.json", "--staging-receipt", "/tmp/stage.json",
            "--trust-policy", "/tmp/trust.json"])
        self.assertIs(verify.func, cli.cmd_routine_verify)

    def test_repair_sign_cli_exposes_all_attestation_roles(self):
        for kind in ("authorization", "execution", "review", "governance-approval",
                     "publication-authorization"):
            args = cli.build_parser().parse_args(["repair", "sign", "--kind", kind,
                "--record", "/tmp/record.json", "--signer", "test-signer",
                "--key", "/tmp/test-key", "--output", "/tmp/signed-record.json"])
            self.assertEqual("repair", args.command)
            self.assertIs(args.func, cli.cmd_repair_sign)
        args = cli.build_parser().parse_args(["repair", "preflight", "--repo", "/tmp/repo",
            "--authorization", "/tmp/auth.json", "--snapshot", "/tmp/snapshot.json",
            "--trust-policy", "/tmp/trust.json"])
        self.assertEqual("preflight", args.repair_command)
        self.assertIs(args.func, cli.cmd_repair_preflight)
        publish = cli.build_parser().parse_args(["repair", "publish", "--repo", "/tmp/repo",
            "--authorization", "/tmp/publication-authorization.v1.json",
            "--snapshot", "/tmp/snapshot.json", "--trust-policy", "/tmp/trust.json",
            "--signer", "publisher", "--key", "/tmp/key", "--receipt", "/tmp/publication-receipt.v1.json"])
        self.assertIs(publish.func, cli.cmd_repair_publish)
        verify = cli.build_parser().parse_args(["repair", "verify-publication", "--bundle", "/tmp/bundle",
            "--trust-policy", "/tmp/trust.json"])
        self.assertIs(verify.func, cli.cmd_repair_verify_publication)

    def test_symlinked_artifact_is_not_accepted_as_regular_input(self):
        with tempfile.TemporaryDirectory() as raw:
            root=Path(raw); regular=root/"record.json"; regular.write_text("{}")
            alias=root/"alias.json"; alias.symlink_to(regular)
            with self.assertRaises(cli.PrfDevError): cli._load_json(alias)

if __name__ == "__main__": unittest.main()
