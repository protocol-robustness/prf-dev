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


class RepairPublicationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.remote = self.root / "remote.git"
        run(["git", "init", "-q", "--bare", str(self.remote)])
        run(["git", "init", "-q", "-b", "main", str(self.repo)])
        run(["git", "-C", str(self.repo), "config", "user.name", "Fixture"])
        run(["git", "-C", str(self.repo), "config", "user.email", "fixture@example.test"])
        (self.repo / "source.txt").write_text("base\n")
        run(["git", "-C", str(self.repo), "add", "source.txt"])
        run(["git", "-C", str(self.repo), "commit", "-qm", "base"])
        self.before = self.git("rev-parse", "HEAD")
        run(["git", "-C", str(self.repo), "remote", "add", "origin", str(self.remote)])
        run(["git", "-C", str(self.repo), "push", "-q", "origin", "main:refs/heads/main"])
        (self.repo / "source.txt").write_text("rewritten target\n")
        run(["git", "-C", str(self.repo), "commit", "-qam", "rewritten target"])
        self.after = self.git("rev-parse", "HEAD")
        self.bundle = self.root / "bundle"
        self.bundle.mkdir()
        self.auth_key = self.make_key("publisher-authorizer")
        self.executor_key = self.make_key("publisher-executor")
        self.trust = {"schema": "prf-dev-trust-policy.v1", "policy_id": "fixture-publication",
            "governance_threshold": 3, "principals": {
                "publisher-authorizer": self.entry(self.auth_key, "publication-authorizer"),
                "publisher-executor": self.entry(self.executor_key, "publication-executor")}}
        self.trust_path = self.root / "trust.json"
        self.trust_path.write_text(json.dumps(self.trust))
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash):
            working_tree = cli._working_tree_evidence(self.repo, {})
        snapshot = {"schema": "workspace-snapshot.v1", "profile": {},
            "repositories": [{"repository_id": "fixture-repo", "available": True,
                "git_commit": self.after, "git_tree": self.git("rev-parse", "HEAD^{tree}"),
                "working_tree_clean": True, "working_tree_evidence": working_tree}],
            "toolchain_sources": {}, "policy_roots": {}, "procedure": {},
            "claim_boundary": "synthetic publication test", "toolchain_catalog_sha256": "a" * 64,
            "trust_policy_root": None}
        snapshot["snapshot_root"] = canonical_hash(snapshot, {})
        self.snapshot_path = self.bundle / "workspace-snapshot.v1.json"
        self.snapshot_path.write_text(json.dumps(snapshot))
        remote_url = self.git("remote", "get-url", "--push", "origin")
        self.authorization = {"schema": "repair-publication-authorization.v1",
            "authorization_id": "fixture-publication-auth", "repository_id": "fixture-repo",
            "remote": "origin", "remote_url_sha256": hashlib.sha256(remote_url.encode()).hexdigest(),
            "source_ref": "refs/heads/main", "target_ref": "refs/heads/main",
            "source_revision": self.before, "target_revision": self.after,
            "operations": ["publish-protected-ref"],
            "expires_at": (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=1)).replace(microsecond=0).isoformat(),
            "snapshot_root": snapshot["snapshot_root"], "trust_policy_root": canonical_hash(self.trust, {})}
        self.authorization_path = self.bundle / "publication-authorization.v1.json"
        self.sign_record(self.authorization, self.auth_key, "publisher-authorizer", "publication-authorizer",
                         self.authorization_path, "publication-authorization.v1.json.sig")

    def tearDown(self):
        self.tmp.cleanup()

    def git(self, *args):
        return subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                              capture_output=True, text=True).stdout.strip()

    def make_key(self, name):
        key = self.root / name
        run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", name, "-f", str(key)])
        return key

    def entry(self, key, role):
        public = " ".join(key.with_suffix(".pub").read_text().split()[:2])
        return {"public_key": public, "roles": [role], "repositories": ["fixture-repo"],
                "refs": ["refs/heads/main"], "operations": ["publish-protected-ref"],
                "status": "active"}

    def sign_digest(self, key, role, digest, signature_path):
        payload = self.root / f"{signature_path.name}.payload"
        payload.write_text(digest)
        payload_signature = payload.with_name(payload.name + ".sig")
        payload_signature.unlink(missing_ok=True)
        run(["ssh-keygen", "-q", "-Y", "sign", "-f", str(key), "-n", role, str(payload)])
        signature_path.write_bytes(payload_signature.read_bytes())
        return {"principal": "publisher-authorizer", "namespace": role,
                "payload_digest": digest, "file": signature_path.name,
                "signed_at": dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()}

    def sign_record(self, record, key, principal, role, output, signature_name):
        digest = canonical_hash(record, {})
        signature = self.sign_digest(key, role, digest, self.bundle / signature_name)
        signature["principal"] = principal
        output.write_text(json.dumps({**record, "signature": signature}, sort_keys=True))

    def publish(self):
        args = type("Args", (), {"repo": str(self.repo), "authorization": str(self.authorization_path),
            "snapshot": str(self.snapshot_path), "trust_policy": str(self.trust_path),
            "signer": "publisher-executor", "key": str(self.executor_key),
            "receipt": str(self.bundle / "publication-receipt.v1.json")})()
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            return cli.cmd_repair_publish(args)

    def test_separate_authorization_publishes_with_lease_and_signed_receipt(self):
        self.assertEqual(0, self.publish())
        remote_after = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "refs/heads/main"],
                                      check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(self.after, remote_after)
        with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
             patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(io.StringIO()):
            result = cli.cmd_repair_verify_publication(type("Args", (), {
                "bundle": str(self.bundle), "trust_policy": str(self.trust_path)})())
        self.assertEqual(0, result)

    def test_stale_remote_lease_blocks_before_push(self):
        run(["git", "-C", str(self.repo), "push", "-q", "--force", "origin",
             f"{self.after}:refs/heads/main"])
        with self.assertRaisesRegex(cli.PrfDevError, "remote ref differs from the authorized lease"):
            with patch.object(cli, "canonical_hash", side_effect=canonical_hash), \
                 patch.object(cli, "load_config", return_value={}), contextlib.redirect_stdout(io.StringIO()):
                self.publish()
        remote_after = subprocess.run(["git", "--git-dir", str(self.remote), "rev-parse", "refs/heads/main"],
                                      check=True, capture_output=True, text=True).stdout.strip()
        self.assertEqual(self.after, remote_after)


if __name__ == "__main__":
    unittest.main()
