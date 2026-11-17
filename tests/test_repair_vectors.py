"""Fixed PRF canonical-hash and OpenSSH Ed25519 repair-signature vectors."""
import datetime as dt
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from prf_dev import cli


FIXTURES = ROOT / "tests" / "fixtures"
VECTOR = json.loads((FIXTURES / "repair-signature-vector.v1.json").read_text())


class RepairSignatureVectorTests(unittest.TestCase):
    def test_fixed_ed25519_signature_verifies_for_the_canonical_record_digest(self):
        body = VECTOR["record"]
        signature = VECTOR["signature"]
        self.assertEqual(VECTOR["payload_digest"], signature["payload_digest"])
        self.assertEqual(
            VECTOR["signature_sha256"],
            hashlib.sha256((FIXTURES / signature["file"]).read_bytes()).hexdigest(),
        )
        with tempfile.TemporaryDirectory() as raw:
            bundle = Path(raw)
            sig_path = bundle / signature["file"]
            sig_path.write_bytes((FIXTURES / signature["file"]).read_bytes())
            trust = {"principals": {signature["principal"]: {
                "public_key": VECTOR["trusted_public_key"],
                "roles": [signature["namespace"]], "repositories": [body["repository_id"]],
                "refs": [body["source_ref"], body["target_ref"]],
                "operations": body["operations"], "status": "active",
            }}}
            scope = {"repository_id": body["repository_id"], "source_ref": body["source_ref"],
                     "target_ref": body["target_ref"], "operations": body["operations"]}

            def vector_digest(value, _config):
                if value == body:
                    return VECTOR["payload_digest"]
                encoded = json.dumps(value, sort_keys=True, separators=(",", ":"),
                                     ensure_ascii=False).encode()
                return "sha256:" + hashlib.sha256(encoded).hexdigest()

            signed = {**body, "signature": signature}
            with patch.object(cli, "canonical_hash", side_effect=vector_digest):
                cli._check_signature(signed, bundle, trust, {}, signature["namespace"], set(),
                                     dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc), scope)
                mutated = {**body, "target_revision": "3" * 40, "signature": signature}
                with self.assertRaisesRegex(cli.PrfDevError, "payload digest mismatch"):
                    cli._check_signature(mutated, bundle, trust, {}, signature["namespace"], set(),
                                         dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc), scope)

    @unittest.skipUnless(os.environ.get("PRF_DEV_CANONICAL_FRAMEWORK"),
                         "set PRF_DEV_CANONICAL_FRAMEWORK to run the PRF canonical implementation vector")
    def test_fixed_digest_matches_the_prf_canonical_hash_implementation(self):
        framework = Path(os.environ["PRF_DEV_CANONICAL_FRAMEWORK"]).expanduser().resolve()
        actual = cli.canonical_hash(VECTOR["record"], {
            "repositories": {"protocol-robustness-framework": str(framework)},
        })
        self.assertEqual(VECTOR["payload_digest"], actual)


if __name__ == "__main__":
    unittest.main()
