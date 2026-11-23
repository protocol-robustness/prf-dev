# PRF-EVM review follow-up — 2026-11-25

Status: local review findings B1 and S4 were applied to the PRF-EVM candidate.
The candidate is not publication-ready; the remaining findings and formal
repair gates below are unresolved.

## Applied candidate changes

- `1c4c2202` (`fix(evm): correct settlement integration golden roots`) records
  the two roots provided by the 2026-11-24 unsigned review for B1.
- `008f3815` (`docs(evm): correct proposal context golden hash`) updates S4's
  documented proposal-context hash to the value reported by that review.

The resulting local candidate branch is
`codex/prf-evm-candidate-context-binding` at
`008f38150a0d0cc709ac55fbbc6861a76ccaa430`, tree
`911c41da0cc2480e7aaddfdd0f67e66f3ee4ad74`. The working copy is clean. The
B1 test was not rerun after committing the constants; these changes rely on
the supplied review's recomputation and test evidence.

## Refreshed preparation evidence

A conditional dry run against the updated candidate proposes target
`9510678946885fbaf11a9fa8106a7f022d6e9a1f`, preserving the candidate tree
and binary diff. It still assumes signature disposition A (strip the
invalidated `gpgsig`); that disposition is not authorized. The candidate
branch in the rehearsal clone remains at the source revision.

A fresh strict `core` snapshot was created and offline-verified for the clean
PRF-EVM source plus the clean framework hasher checkout. Its root is
`sha256:240eb20234bcf3a05464180aa924ed8e79cf6ef5d7e788d56db208bda2546c8e`.
The local snapshot, verification report, rehearsal, and checksums are in
`/home/user/Code/prf-dev/.prf/repair-evidence/evm-metadata-repair-refresh-2026-11-25/`.
The archive `SHA256SUMS` digest is
`86d04df381f0896b38927af80be08f21cb60908e0c1f78cd293684e954ba44c1`.

## Still unresolved

- B2: CI's stage-gated partial-fill tests and Gate E fixture requirements.
- S1: the V3 reserve dust/fund-freeze finding.
- S2: intended behavior for funds after cancellation.
- S3: contribution-ID squatting and activation griefing.
- The unsigned review covered candidate `da87bcdb`, so it must be refreshed
  for the two new commits. No reviewer credential/signature is recorded.
- No formal repair authorization, independent trust-policy root, three
  distinct governance signatures, or authorizer signature is present.
- Signature disposition A/B/C remains a human decision. The rehearsal target
  cannot be treated as approved.

No source history rewrite or publication was performed. No `agent-c-staging`
push or merge was performed. The repair remains separate from publication;
any publication requires its own signed lease authorization.
