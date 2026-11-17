# Repair evidence

The public schemas are versioned interoperability views intended to align with PRO-90. PRO-90 owns protected repair authorization, evidence semantics, independent review, and separate publication authority. PRO-106 owns routine agent submission/review/staging. Those upstream contracts remain authoritative; this toolkit does not replace them.

The record sequence is assessment, prior authorization, execution, independent review, verification, and (where separately authorized) publication receipt. The verifier requires an independently supplied trust policy; a report cannot nominate its own trusted keys. Role separation and scope are checked, and authority-bearing acceptance requires three distinct governance members in the external trust policy. Repair approval does not grant publication authority.

Verification is offline and non-executing. It recomputes PRF canonical roots, checks artifact digests and OpenSSH Ed25519 signatures, then emits claim-scoped statuses (`verified`, `failed`, `unknown`, `not-applicable`). Historical completeness and process identity beyond the signing credential remain `unknown` unless separate evidence establishes them.

The fixed signature fixture in `tests/fixtures/repair-signature-vector.v1.json`
and its `.sig` file pin one repair-authorization payload digest, public key,
signature namespace, and Ed25519 signature. Unit tests verify the fixed
signature and reject a payload mutation. To also compare the fixed digest
against the canonical implementation, run
`PRF_DEV_CANONICAL_FRAMEWORK=/path/to/protocol-robustness-framework python3 -m unittest tests.test_repair_vectors`.

For an authority-bearing authorization, each governance member signs the
canonical authorization body with both `signature` and `governance_signatures`
omitted. This avoids circular signing while binding each approval to the
repository, refs, revisions, operation list, expiry, snapshot, and authority
claim. The authorizer's signature then covers the completed record, including
the governance signatures. Governance signatures over an empty object or over
only their own signature metadata are invalid.

The `repair sign` command signs OpenSSH Ed25519 digests under separate
namespaces. It emits a new JSON record and a sibling `.sig` file, refusing to
overwrite either. A common sequence is:

```sh
prf-dev repair sign --kind governance-approval --record authorization-unsigned.json \
  --signer governor-a --key /keys/governor-a --output authorization-gov-a.json
prf-dev repair sign --kind governance-approval --record authorization-gov-a.json \
  --signer governor-b --key /keys/governor-b --output authorization-gov-b.json
prf-dev repair sign --kind governance-approval --record authorization-gov-b.json \
  --signer governor-c --key /keys/governor-c --output authorization-gov-c.json
prf-dev repair sign --kind authorization --record authorization-gov-c.json \
  --signer authorizer --key /keys/authorizer --output authorization.v1.json
prf-dev repair preflight --repo /path/to/checkout \
  --authorization authorization.v1.json --snapshot workspace-snapshot.v1.json \
  --trust-policy /policy/repair-trust.json
```

The governance commands append one approval to each successive draft; the
final authorizer signs the complete authorization, including all governance
approvals. The preflight checks the independent policy, signature roles and
scopes, expiry, snapshot root, current source revision/tree, and dirty-worktree
evidence. It is read-only and does not perform the rewrite. Version 1
preflight supports a single fully qualified local Git ref whose source and
target ref are the same. It does not verify remote refs or authorize
publication.

After separately authorized execution, sign its complete report with
`--kind execution`; have a different reviewer sign the exact review record
with `--kind review`. `prf-dev verify /path/to/evidence-bundle --offline \
  --trust-policy /policy/repair-trust.json \
  --output /evidence/repair-verification.v1.json` verifies the complete bundle
and may persist the versioned final verification report to a new file outside
the evidence bundle. Output creation is exclusive with mode `0600`; existing
files and symlink outputs are rejected.
Signing produces a credential signature only. The verifier must still check
it against policy supplied outside the bundle.

## Signing-key custody and lifecycle

Keep private keys and signing agents outside Git checkouts and agent-writable
workspaces. Repair signing commands reject symlinked or permissively readable
keys and keys located inside any Git worktree, bare object store, or configured
Symphony agent workspace. These path checks do not prove that the caller is
human-controlled or that a deployment has not separately exposed a key.
For repair authorization and publication, invoke signing from an operator-owned
host boundary with an OpenSSH Ed25519 key that is not mounted into coding or
reviewer sandboxes. Use restrictive filesystem permissions and encrypted
storage. A key that an agent can read identifies only that credential; it does
not identify the model, process, or human controlling the action.

Maintain an encrypted, access-controlled recovery copy under the same
operator custody as the original. If the private key is lost, create a new key
and update the independently maintained trust policy; do not reconstruct or
claim the lost secret. For planned rotation, add the replacement public key,
set explicit validity bounds, test it against the verifier, then stop signing
with the old key. Keep the old principal active with a `valid_until` bound only
when it was not compromised and old evidence must remain verifiable. If a key
is suspected compromised, mark it revoked in the external trust policy
immediately; verification must fail for records signed by it. Preserve each
policy version and its digest with the audit record, while obtaining current
verification trust independently of the evidence bundle. Never put a private
key or recovery copy in a repair bundle.

This lifecycle is documented, not enforced by the current CLI or Symphony
launcher. Host-side credential isolation remains a deployment requirement.

Publication needs a new `repair-publication-authorization.v1` record signed
under `publication-authorizer`, bound to one remote endpoint digest, branch
ref, expected old revision, desired new revision, snapshot, policy root, and
expiry. After the updated checkout and snapshot are ready, the signed gate is:

```sh
prf-dev repair publish --repo /path/to/checkout \
  --authorization /evidence/publication-authorization.v1.json \
  --snapshot /evidence/workspace-snapshot.v1.json \
  --trust-policy /policy/repair-trust.json \
  --signer publisher-1 --key /keys/publisher-1 \
  --receipt /evidence/publication-receipt.v1.json
prf-dev repair verify-publication --bundle /evidence \
  --trust-policy /policy/repair-trust.json
```

The command checks the authorization, endpoint digest, current checkout
snapshot, executor's independent policy role, and remote's current ref before
issuing `git push --force-with-lease` with `--atomic`. A stale remote ref
blocks the push. The signed receipt records the before/after remote ref, lease
value, command result, output digests, and executor. Verification confirms
signature and record linkage; the remote state at publication remains an
executor attestation because Git servers do not provide a signed receipt to
this tool. The implementation is exercised against a disposable local bare
remote in tests; no production remote is used by those tests.

An execution record binds exact source and target refs/revisions, before/after
ref states, JJ operation IDs, command argv and output digests, before/after
trees, per-commit source mapping, verification results, unresolved conflicts,
exceptions, limitations, and an evidence-manifest root. The verifier requires
the authorized source and target identities to match the record, rejects
changes to refs outside the authorized target, rejects unresolved conflicts,
duplicate JJ operation IDs, nonzero command exits, and failed/unknown required
verification results, and enforces tree preservation for the
`rewrite_local_git_history_metadata` operation. Evidence files stay inside the
bundle and their byte digests are checked. These records
authenticate a signer's assertions; they do not independently prove that a
listed shell command ran or that the signing process was human controlled.

The publication authorization and lease-checked remote publication gate are a
separate required stage from repair authorization. Do not interpret a verified
repair bundle as publication authority. This initial CLI gate handles one
fully qualified existing branch ref per authorization; multi-ref atomic
publication and host-side policy integration remain outstanding.

The synthetic example demonstrates reproducible output. Its fixture keys, if used, are test-only and confer no production authority. A successful replay alone does not establish authorization, historical preservation, independent review, or publication.

## Local rebase repair notes

The Sew PRO-43/PRO-45 local, unpublished JJ rebase and its conflict resolution are recorded in [the 2026-10-28 repair note](repair-reports/2026-10-28-sew-pro43-pro45-local-rebase.md). This note is operational provenance only; it is not a signed protected-repair bundle or publication authorization.
