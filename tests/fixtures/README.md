# Fixtures

Tests use synthetic repositories, records and signer identities only. No private operational evidence or production credential belongs here. The fixed `repair-signature-vector.v1.json` fixture and adjacent `.sig` file contain a test-only public key and detached signature; their private signing key was discarded. Negative tests cover tampering, dirty snapshots, unsafe paths, self-supplied trust roots, role collisions, stale authorization, and incomplete claim sets.
