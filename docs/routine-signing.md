# Routine signing policy and pilot limits

`schemas/routine-trust-policy.v1.json` defines the versioned public-key roster used by the routine submission pilot. Keep the authoritative copy in access-controlled dev-ops configuration and provide it independently to each signer and verifier. The digest of its deterministic JSON encoding is copied into each signed record. Do not accept a trust policy from the candidate bundle itself.

Generate Ed25519 keys with OpenSSH (`ssh-keygen -t ed25519`). Keep each private key outside agent workspaces, candidate repositories, logs, artifacts, Codex homes, and host credential/state directories. Assign separate principals and OS identities to coding, review, and staging. A public key must appear only in the role(s) and repository scope it is authorized for. The verifier rejects inactive keys, role mismatches, repository mismatches, repeated principals, and changed policy roots. Symphony candidate checks run in a nested Bubblewrap user/PID/network namespace with host credential and signer-key paths masked; this protects the keys from candidate-controlled check code when the kernel enforces the mount namespace. It does not itself enforce separation between the Symphony host process and other same-UID host processes, nor protect against a compromised host/kernel. Use a restricted signing broker or separate account boundaries before production use.

For rotation, publish a new policy version with the replacement key and an explicit effective time in the surrounding operator change record. Retain prior policy snapshots for historical verification; do not edit old snapshots in place. For revocation, mark the principal revoked in the current policy and distribute the replacement policy. Current verification fails closed for revoked keys, so historical verification against an old policy must be reported as such and must not be represented as current authorization.

Routine signed records are credential attestations, not proof that a specific model or process acted. `routine stage --execution-receipts` requires digest-bound `symphony.command-execution.v1` artifacts for passed checks on the exact reviewed source tree and exact combined staging-result tree (one set when the trees are identical), and verifies them before signing and during offline verification. Each artifact records configured and executed argv, the read-only Bubblewrap command mount, masked signer-key paths, working directory, exit code, start/end times, output, and the exact tested tree. Admission requires user/PID/network namespaces, all capabilities dropped, a read-only host filesystem, hidden host `/home`, private `/tmp` and `/run` scratch filesystems, the candidate workspace as the only writable host-backed project mount, a read-only command executable mount, and all three signer keys either hidden under `/home` or explicitly masked. It rejects a nonzero exit, command mismatch, missing isolation controls, or changed tree, even when the artifact digest is recomputed.

An exception may use `routine stage --execution-waiver` only when the repository owner explicitly authorizes skipping isolated execution for that candidate. The waiver must bind the exact candidate and staging commits/trees and a SHA-256-digested evidence file; the stager signature covers the exception and evidence reference. A waiver does not claim the run was isolated and does not replace independent review or other qualification requirements. It is an exceptional, candidate-specific record, not a routine fallback. The receipt remains a host-side record rather than cryptographic process attestation; the deployed host boundary must be independently verified before production. Legacy unsigned submissions remain unsigned and must not be backfilled as signed.

## Interactive workspace authentication

Interactive workspaces use separate age identities such as `agent-a`, `agent-c-1`, and `agent-c-staging`. A versioned `interactive-agent-policy.v1.json` maps each workspace ID to its public age recipient, repository scope, allowed roles, and status. Copy recipient strings from the matching `identity.pub`; keep the policy outside candidate checkouts and never include private identity files in it. For `agent-c-staging`, grant `integration-promoter` only if it is approved to request that operation; keep the role separate from reviewer approval. An entry has the shape `"agent-c-staging": {"recipient": "<agent-c-staging age1 recipient>", "repositories": ["protocol-robustness-framework"], "roles": ["interactive-agent", "integration-promoter"], "status": "active"}`. Keep controller state files in a dedicated directory owned by the controller with mode `700`; the command rejects broader permissions.

The controller issues a fresh encrypted challenge and keeps the plaintext verifier state outside the JJ workspace. Use `--role integration-promoter` for an integration-promotion session:

```sh
prf-dev routine agent-challenge --repo <workspace-path> \
  --repository-id protocol-robustness-framework --workspace-id agent-c-staging \
  --role integration-promoter --ref <assembled-candidate-ref> --target-ref integration \
  --trust-policy <interactive-agent-policy.json> \
  --challenge-file <workspace-path>/.agent-auth/challenge.age \
  --state-file <controller-private-dir>/agent-c-staging.challenge-state.json
```

Place the encrypted challenge in the selected workspace so the sandbox can read it. The agent decrypts it with the identity mounted by the launcher and writes the short-lived response into that shared workspace:

```sh
age -d -i /run/envsec/identity.age \
  -o <workspace-path>/.agent-auth/response.json \
  <workspace-path>/.agent-auth/challenge.age
```

The controller verifies and consumes the response state against the same workspace and repository:

```sh
prf-dev routine agent-verify --repo <workspace-path> \
  --repository-id protocol-robustness-framework --workspace-id agent-c-staging \
  --role integration-promoter --ref <assembled-candidate-ref> --target-ref integration \
  --trust-policy <interactive-agent-policy.json> \
  --state-file <controller-private-dir>/agent-c-staging.challenge-state.json \
  --response-file <workspace-path>/.agent-auth/response.json
```

Challenges expire after 90 seconds by default (configurable up to five minutes), bind the workspace ID, repository ID, current JJ commit/tree, and current policy root, and can be consumed only once. Keep state files in a controller-only directory: they contain the plaintext challenge nonce. Remove the shared challenge and response files immediately after verification and never commit them. Verification demonstrates possession of the selected age identity at response time. It does not establish model/process identity or resist an active relay to someone with that identity. Mount the selected identity read-only to prevent the sandbox modifying the host file, while recognizing that read-only does not prevent the agent from reading or copying its own identity.

Age encryption here provides a challenge usable only by the corresponding identity; it does not create a digital signature. The `integration trigger` and `integration promote` CLI paths now require the `agent-c-staging` `integration-promoter` challenge state and response, bind it to the exact candidate and current `integration` commit, and record the authenticated principal in the promotion receipt. Independent review and staging admission remain mandatory. This is a CLI gate, not an OS security boundary: users with write access to the JJ store can still move bookmarks directly or call lower-level Python functions. Keep the single-writer host workflow in force until repository write access is isolated behind a broker. The existing routine submission, review, and staging signatures remain Ed25519 attestations. Keep those private signing keys outside agent-visible directories and use a separate signing broker if agents need signed workflow records. An envsec context name is not an access-control boundary; broker isolation must come from OS permissions or a separate service account.
