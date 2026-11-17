# Symphony interoperability

Symphony owns orchestration, dispatch, workspace lifecycle, reviewer execution, and staging. prf-dev does not run agents. The `prf-dev routine` pilot provides offline signed record creation and verification for adapters to consume, binding each record to exact candidate identities and an independent policy root.

Interactive/JJQ work and Symphony use separate staging refs: `agent-c-staging` and
`symphony-staging`. This is an intentional writer boundary. Neither workflow may advance the other
ref; integration composes selected changes from both streams into one reviewed candidate.

This is not yet a production lifecycle integration: current Symphony coding, review, and staging lanes do not request these signatures, and the existing staging admission/promotion path does not require a routine staging receipt. Do not treat the pilot as a gate or describe unsigned legacy work as signed. Integration must add an isolated signer boundary and require the verified receipt before staging acceptance; signer unavailability must fail signed qualification closed without weakening existing protected-publication controls.

Protected history repair is not yet integrated into Symphony's review/staging lifecycle. No hook creates or verifies PRO-90 authorizations, execution attestations, independent repair-review signatures, or separate publication authorizations. Routine review approval, staging admission, and integration promotion are not protected repair authority.

### Host-boundary audit (2026-11-20)

The Symphony launcher now leaves the broad `CODE_ROOT` unmounted. It mounts the
Symphony worktree read-only, issue workspaces and host evidence directories as
host-writable, and only configured source JJ repositories. Coding-role stores
are read-only in the outer namespace. Reviewer host hooks receive writable
mounts for configured JJ stores so they can run the staging gate; the Codex
turn policy is separately restricted to the current issue workspace. Startup
preflight rejects any workflow that grants another writable root or enables
agent network access. The launcher also unsets SSH-agent variables and does
not mount the operator's key directory through the broad code tree.

Disposable checks exercised new isolated workspaces, candidate export,
read-only coding-role source stores, reviewer host store mounts, and rejection
of legacy shared workspaces. A bubblewrap smoke test confirmed the coding
outer namespace could write its issue workspace but could not write the
configured JJ store, and operator key paths were absent. These tests inspect
the checked-in launcher and a disposable namespace; they do not attest that a
separately deployed host is running this exact launcher or that its Codex
runtime applies the workflow turn policy.

### Protected repair operator gate

The Symphony host launcher exposes an operator-only entry point:

```sh
./symphony repair-gate preflight --repo /path/to/checkout \
  --authorization /evidence/authorization.v1.json \
  --snapshot /evidence/workspace-snapshot.v1.json \
  --trust-policy /policy/repair-trust.json

# An operator performs only the exact operation covered by the signed
# authorization and records the signed execution and independent review.
./symphony repair-gate verify --repo /path/to/checkout \
  --bundle /evidence/repair-bundle \
  --trust-policy /policy/repair-trust.json \
  --report /evidence/repair-verification.v1.json

./symphony repair-gate publish --repo /path/to/checkout \
  --bundle /evidence/repair-bundle \
  --snapshot /evidence/publication-snapshot.v1.json \
  --trust-policy /policy/repair-trust.json \
  --signer publisher-1 --key /keys/publisher-1
```

Preflight validates the signed authorization and current snapshot before an
operator executes a rewrite. Verification requires verified authorization,
execution, independent-review, and evidence claims. Publication first
verifies that repair bundle, checks that its target revision matches the
separate publication authorization, delegates the lease-checked push to
`prf-dev repair publish`, then verifies the signed publication receipt. The
external trust policy must be a regular file outside the repository and
configured Symphony agent workspaces. The publisher key must also be outside
any Git worktree or bare object store and every agent workspace; it must
exclude group and other access. The launcher removes Linear and signing-agent
environment variables before dispatching this host command. Configure
`SYMPHONY_PRF_DEV_BIN` to an absolute, trusted PRF-Dev executable path; the
gate rejects PATH-only executable lookup.

This gate never performs the history rewrite. The operator must carry out only
the authorized operation and produce the execution and independent-review
records before invoking verification or publication. PRF-Dev owns record
semantics and cryptographic validation. Routine Symphony review, staging, and
integration approval remain unsigned and do not confer repair authority.
Coding and reviewer agents remain restricted to their issue workspaces and
cannot access mounted operator keys or protected JJ stores through the host
launcher. A deployed host must use this checked-in launcher and an
independently maintained trust policy; repository tests do not attest a
separately deployed runtime.
