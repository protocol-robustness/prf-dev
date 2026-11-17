import datetime as dt
import hashlib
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
    payload = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    return "sha256:" + hashlib.sha256(payload).hexdigest()


class GovernanceSignatureBindingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.key = self.root / "governor"
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "governor",
                        "-f", str(self.key)], check=True, capture_output=True)
        self.public_key = " ".join(self.key.with_suffix(".pub").read_text().split()[:2])
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.record = {
            "schema": "repair-authorization.v1",
            "authorization_id": "fixture-authorization",
            "repository_id": "fixture-repo",
            "source_ref": "refs/heads/source",
            "target_ref": "refs/heads/target",
            "source_revision": "1" * 40,
            "target_revision": "2" * 40,
            "operations": ["rewrite metadata"],
            "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat(),
            "snapshot_root": "sha256:" + "3" * 64,
            "trust_policy_root": "sha256:" + "4" * 64,
            "authority_claim": True,
            "governance_signatures": [],
            "signature": {"principal": "authorizer", "payload_digest": "placeholder"},
        }

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def future():
        return (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).isoformat()

    def sign_governance_payload(self, payload, payload_digest):
        message = self.root / "message"
        message.write_text(payload_digest, encoding="utf-8")
        subprocess.run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(self.key),
                        "-n", "governance-member", str(message)], check=True, capture_output=True)
        signature_name = "governance.sig"
        (self.bundle / signature_name).write_bytes(message.with_name("message.sig").read_bytes())
        return {"principal": "governor", "namespace": "governance-member",
                "payload_digest": payload_digest, "file": signature_name,
                "signed_at": dt.datetime.now(dt.timezone.utc).isoformat()}

    def check(self, authorization, signature):
        trust = {"principals": {"governor": {"public_key": self.public_key,
                    "roles": ["governance-member"], "repositories": ["fixture-repo"],
                    "refs": ["refs/heads/source", "refs/heads/target"],
                    "operations": ["rewrite metadata"], "status": "active"}}}
        scope = {"repository_id": "fixture-repo", "source_ref": "refs/heads/source",
                 "target_ref": "refs/heads/target", "operations": ["rewrite metadata"]}
        record = {**cli._governance_payload(authorization), "signature": signature}
        cli._check_signature(record, self.bundle, trust, {}, "governance-member", set(),
                             dt.datetime.now(dt.timezone.utc), scope)

    def test_governance_signature_binds_authorization_body(self):
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash):
            payload = cli._governance_payload(self.record)
            digest = cli._record_digest({**payload}, {})
            signature = self.sign_governance_payload(payload, digest)
            self.check(self.record, signature)

            changed = {**self.record, "operations": ["rewrite a different range"]}
            with self.assertRaisesRegex(cli.PrfDevError, "payload digest mismatch"):
                self.check(changed, signature)

    def test_signature_over_empty_object_cannot_approve_authorization(self):
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash):
            empty_digest = cli.canonical_hash({}, {})
            signature = self.sign_governance_payload({}, empty_digest)
            with self.assertRaisesRegex(cli.PrfDevError, "payload digest mismatch"):
                self.check(self.record, signature)

    def test_cli_signs_authorization_digest_with_domain_separation(self):
        record = {**self.record, "authority_claim": False, "governance_signatures": []}
        record.pop("signature")
        source = self.root / "unsigned.json"
        output = self.root / "signed.json"
        source.write_text(json.dumps(record))
        args = type("Args", (), {"kind": "authorization", "record": str(source),
            "signer": "governor", "key": str(self.key), "output": str(output)})()
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}):
            cli.cmd_repair_sign(args)
            signed = json.loads(output.read_text())
            trust = {"principals": {"governor": {"public_key": self.public_key,
                "roles": ["repair-authorizer"], "repositories": ["fixture-repo"],
                "refs": ["refs/heads/source", "refs/heads/target"],
                "operations": ["rewrite metadata"], "status": "active"}}}
            scope = {"repository_id": "fixture-repo", "source_ref": "refs/heads/source",
                     "target_ref": "refs/heads/target", "operations": ["rewrite metadata"]}
            cli._check_signature(signed, self.root, trust, {}, "repair-authorizer", set(),
                                 dt.datetime.now(dt.timezone.utc), scope)
        self.assertEqual("repair-authorizer", signed["signature"]["namespace"])

    def test_private_key_custody_rejects_git_and_agent_workspaces(self):
        checkout = self.root / "signing-repo"
        subprocess.run(["git", "init", "-q", str(checkout)], check=True)
        key_in_repo = checkout / "authorizer.key"
        key_in_repo.write_bytes(self.key.read_bytes())
        key_in_repo.chmod(0o600)
        with self.assertRaisesRegex(cli.PrfDevError, "outside Git checkouts"):
            cli._assert_private_key_custody(key_in_repo)

        agent_root = self.root / "agent-workspace"
        agent_root.mkdir()
        key_in_workspace = agent_root / "authorizer.key"
        key_in_workspace.write_bytes(self.key.read_bytes())
        key_in_workspace.chmod(0o600)
        with patch.dict("os.environ", {"SYMPHONY_WORKSPACES_ROOT": str(agent_root)}):
            with self.assertRaisesRegex(cli.PrfDevError, "agent workspaces"):
                cli._assert_private_key_custody(key_in_workspace)

        loose_key = self.root / "loose.key"
        loose_key.write_bytes(self.key.read_bytes())
        loose_key.chmod(0o644)
        with self.assertRaisesRegex(cli.PrfDevError, "permissions must exclude"):
            cli._assert_private_key_custody(loose_key)

    def test_execution_must_match_authorized_refs_and_preserve_metadata_only_trees(self):
        source = "1" * 40
        target = "2" * 40
        ref = "refs/heads/candidate"
        authorization = {"repository_id": "fixture-repo", "source_ref": ref, "target_ref": ref,
                         "source_revision": source, "target_revision": target,
                         "operations": ["rewrite_local_git_history_metadata: repair commit metadata"],
                         "expires_at": self.future(),
                         "signature": {"signed_at": (dt.datetime.now(dt.timezone.utc)
                             - dt.timedelta(minutes=1)).isoformat()}}
        execution = {"source_ref": ref, "target_ref": ref, "source_revision": source,
                     "target_revision": target, "operations": authorization["operations"],
                     "executed_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                     "before_refs": [{"ref": ref, "revision": source}],
                     "after_refs": [{"ref": ref, "revision": target}],
                     "operation_ids": ["jj-operation-1"], "before_tree": "a" * 40,
                     "after_tree": "a" * 40, "conflicts": [],
                     "commands": [{"argv": ["jj", "rebase"], "exit_code": 0}],
                     "source_mapping": [{"source_tree": "b" * 40, "target_tree": "b" * 40}],
                     "verification_results": [{"status": "passed"}]}
        cli._validate_execution_claims(authorization, execution)

        changed = {**execution, "after_refs": [{"ref": ref, "revision": "3" * 40}]}
        with self.assertRaisesRegex(cli.PrfDevError, "target ref and revision"):
            cli._validate_execution_claims(authorization, changed)
        changed = {**execution, "after_tree": "c" * 40}
        with self.assertRaisesRegex(cli.PrfDevError, "changed the source tree"):
            cli._validate_execution_claims(authorization, changed)
        changed = {**execution, "conflicts": ["unresolved conflict"]}
        with self.assertRaisesRegex(cli.PrfDevError, "unresolved conflicts"):
            cli._validate_execution_claims(authorization, changed)
        changed = {**execution, "commands": [{"argv": ["jj", "rebase"], "exit_code": 1}]}
        with self.assertRaisesRegex(cli.PrfDevError, "failed command"):
            cli._validate_execution_claims(authorization, changed)
        changed = {**execution, "operation_ids": ["jj-operation-1", "jj-operation-1"]}
        with self.assertRaisesRegex(cli.PrfDevError, "duplicate JJ operation"):
            cli._validate_execution_claims(authorization, changed)

    def test_execution_schema_requires_ref_and_operation_evidence(self):
        value = {"schema": "repair-execution.v1", "repository_id": "fixture-repo",
                 "snapshot_root": "sha256:" + "0" * 64, "authorization_root": "sha256:" + "1" * 64,
                 "executed_at": "2026-11-19T10:00:00Z",
                 "source_ref": "refs/heads/source", "target_ref": "refs/heads/target",
                 "source_revision": "2" * 40, "target_revision": "3" * 40,
                 "operations": ["rewrite"], "operation_ids": ["operation-1"],
                 "before_refs": [{"ref": "refs/heads/source", "revision": "2" * 40}],
                 "after_refs": [{"ref": "refs/heads/target", "revision": "3" * 40}],
                 "commands": [{"argv": ["jj", "rebase"], "exit_code": 0,
                               "stdout_sha256": "4" * 64, "stderr_sha256": "5" * 64}],
                 "before_tree": "6" * 40, "after_tree": "7" * 40,
                 "conflicts": [], "exceptions": [],
                 "source_mapping": [{"source_revision": "2" * 40, "target_revision": "3" * 40,
                                     "source_tree": "6" * 40, "target_tree": "7" * 40,
                                     "disposition": "rewritten"}],
                 "verification_results": [{"name": "tree-check", "status": "passed",
                                           "evidence_path": "tree-check.json"}],
                 "limitations": [], "evidence": [], "evidence_manifest_root": "sha256:" + "8" * 64,
                 "signature": {"principal": "executor", "namespace": "repair-executor",
                               "payload_digest": "sha256:" + "9" * 64,
                               "file": "execution.sig", "signed_at": "2026-11-19T10:00:00Z"}}
        cli._check_schema(value, "execution.v1.json")
        del value["before_refs"]
        with self.assertRaisesRegex(cli.PrfDevError, "before_refs"):
            cli._check_schema(value, "execution.v1.json")


if __name__ == "__main__":
    unittest.main()
