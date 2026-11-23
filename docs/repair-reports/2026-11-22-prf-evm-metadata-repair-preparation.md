# PRF-EVM metadata-repair preparation

Status: preparation and isolated rehearsal only. No metadata repair was
executed on the PRF-EVM source checkout, and no remote ref was changed as part
of this work. This note records the state of the preparation materials; it is
not a repair authorization, execution record, independent review, or
publication receipt.

## Scope and recorded proposal

The preserved draft audit proposes removing four empty commits and repairing
one committer identity in the candidate history. Its isolated rewrite
rehearsal reports candidate tree
`83db17110ee3e2bfa00249a9341fde93bb66f2d1` preserved and proposed target
`e68f866e4ba45dd267fb7761d8e27d340ce0e2a2`. The rehearsal also strips a
signature whose validity could not be established; the draft explicitly says
that disposition needs human authorization. These are claims from the
preserved preparation records, not independently requalified results.

The draft audit records conversational owner authorization, while also
stating that formal PRF-Dev authorization, full independent review, and
publication authorization are outstanding. The unsigned JSON files are
worksheets, not valid authorization records. Do not use this note or the
rehearsal ref as permission to rewrite or publish history.

## Source checkout observation

A read-only check on 2026-11-22 found `/home/user/Code/prf-evm` on
`codex/prf-evm-candidate-context-binding` at
`da87bcdb9c31d0143dd02897373beb471ce1318d`; Git reported a modified
`lib/sp1-contracts` submodule. Recursive status reports a modified
`contracts/lib/openzeppelin-contracts/.prettierrc`; its worktree blob hash
matches the blob at that nested checkout's HEAD, but Git still reports it
modified and `git diff` fails while indexing it. This discrepancy remains
unresolved and blocks a clean strict preflight. No source or submodule files
were changed during this cleanup.

The archived rehearsal used earlier candidate
`4762c7363899e447c44bd1862bcb43b49a1966a7`. A fresh conditional dry run was
then performed against current candidate `da87bcdb9c31d0143dd02897373beb471ce1318d`
in a local bare clone. It reports proposed target
`89520b8c65d1204b29d11a7d7c5486040b3aec17`, preserving tree
`d5026ddb31e5665928f583e271add6917318e64a` and binary diff SHA-256
`399167546e18586487c52c1e31bd37ddfdb18fc68fc917392cbdb9c74096c25a`.
The rehearsal branch remained at the source revision. The target assumes the
same conditional signature-stripping disposition and has no authorization.
Its script, result, bare clone, strict workspace snapshot, snapshot verification,
and local reproducibility config are in
`/home/user/Code/prf-dev/.prf/repair-evidence/evm-metadata-repair-refresh-2026-11-22/`.
That directory's `SHA256SUMS` SHA-256 is
`65d3189f79faebab91695e3401217cb60399ca50a790f32b1223ce55236ac989`.

## Current workflow state

The initial status check reported a dirty nested OpenZeppelin submodule, but
subsequent checks found the PRF-EVM checkout and both nested submodules clean;
the earlier `.prettierrc` status no longer reproduced. A strict `core` profile
snapshot was then created with a temporary local config that binds PRF-EVM
`da87bcdb9c31d0143dd02897373beb471ce1318d` and PRF framework
`31a821e9e93aa5ae626cb10cefe432218d368f69`. The framework snapshot is a clean
Git checkout with the same tree as the clean `agent-d` Jujutsu revision. The
workspace snapshot root is
`sha256:b3e9cfb79a64dee85a392edc7ed8ef2632e57897cbbaef41975f3d909552801f`.
Offline snapshot verification confirms declared-input identity; execution and
authorization remain unknown. The snapshot, verification report, and
reproducible local config are in the refresh archive.

The host-wide `prf-dev` configuration is unchanged. The temporary config uses
the `core` profile because the EVM profile's protocol-deployments checkout is
not configured; the repair snapshot includes only the PRF framework hasher and
PRF-EVM source. Formal repair preflight still requires a signed authorization
and an independently supplied trust-policy root. Full independent review and
the explicit signature disposition also remain outstanding. No PRF-EVM ref
was updated, and no `agent-c-staging` push or merge was performed.

On 2026-11-23 the user instructed proceeding with the repair and explicitly
prohibited any `agent-c-staging` push or merge. This records owner intent, but
does not replace the required signed authorization or identify whether the
invalidated `gpgsig` is to be re-signed or stripped. No history rewrite has
been executed.

## Local evidence archive

The raw materials from the `agent-d` PRF workspace were moved intact to:

`/home/user/Code/prf-dev/.prf/repair-evidence/evm-metadata-repair-2026-11-22/`

The archive includes the original audit, plan, rehearsal JSON and script,
five preflight captures, logs and verifier outputs, unsigned worksheets, and
the disposable bare rehearsal repository. Its checksum manifest covers 6,840
files; the manifest itself makes 6,841 files in total. The archive is excluded
from version control by the local `.prf/repair-evidence/` ignore rule. It
remains a local archive, not a portable signed repair bundle.

The archive's `SHA256SUMS` has SHA-256
`232942eff2d1ebc6ae739efa0f05b303a998f9c7fe4d4dc8adf4c4445512951f`.
Verify the archived files from that directory with:

```sh
sha256sum --check SHA256SUMS
```

The archive README explains its contents and authority limits. The project
repair contract and required workflow remain in [repairs.md](../repairs.md).
