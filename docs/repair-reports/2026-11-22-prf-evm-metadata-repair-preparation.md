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
`lib/sp1-contracts` submodule. The archived rehearsal instead used candidate
`4762c7363899e447c44bd1862bcb43b49a1966a7`. This newer checkout observation
does not update or qualify the archived plan. The submodule state was not
changed during this cleanup.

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
