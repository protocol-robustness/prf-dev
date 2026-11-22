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
Its script, result, and bare clone are in
`/home/user/Code/prf-dev/.prf/repair-evidence/evm-metadata-repair-refresh-2026-11-22/`.
That directory's `SHA256SUMS` SHA-256 is
`e000cf3b76ee52497c65db1c573ba79b14d8c7eb40b517947b6b5b6b5ee30555`.

## Current workflow gate

`prf-dev doctor --profile evm` reports the environment unsuitable because the
required `protocol-deployments` and `protocol-robustness-framework` checkout
paths are unresolved in local configuration. Together with the dirty nested
submodule state, this prevents producing an accepted strict workspace
snapshot and running formal repair preflight here. No current authorization
record or independent trust-policy root is available in this workspace, and
the conditional signature disposition remains undecided. The fresh dry run is
the furthest safe step reached; no source ref was updated.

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
