# Staging-to-integration promotion

## Developer fast merge

In the local `developer` mode, `prf-dev merge --repo <JJ-workspace> --source-ref <ref>
--skip-qualification --developer-override [--reason <reason>]` advances the development-only
`integration-dev` bookmark without running qualification or independent review. Both explicit
flags are required; the reason defaults to `incremental-development`.
The command maintains both the `integration-dev` bookmark and a dedicated JJ workspace named
`integration-dev` (by default a sibling `.workspaces/integration-dev` directory; override with
`--workspace`). When invoked from a workspace under `.workspaces`, the default is placed beside
that directory. The first merge creates the bookmark from `integration` and creates this
workspace. Each submission is merged with the current lane tip under the repository integration
lock. Descendants fast-forward; sibling candidates create a JJ merge commit. The command rejects
ambiguous ancestry. If the merge conflicts, it leaves the candidate in the `integration-dev`
workspace and does not advance the bookmark; resolve the conflict there and rerun the same command
to finalize the merge. On success it updates the workspace to the new tip, creates an empty working
change for the next submission, and writes a revision-bound receipt under the local XDG state directory.
The receipt records the deferral, owner authorization label, override reason, and independent review
as not performed. It is a local process record, not an authenticated identity assertion.

`integration-dev` is a development merge boundary only. It is not a qualified baseline and cannot
be used as evidence for `integration`. To promote work, prepare a candidate from the qualified
`integration` baseline and use the existing review, admission, qualification, preflight, and promote
workflow below. Developer merge does not update `integration` or `main`.

`prf-dev integration` is the narrow promotion boundary between an admitted staging candidate and the protected `integration` bookmark. It is separate from staging admission and publication. It never pushes `main`.

## Mandatory promotion boundary check

Before queueing or promoting work, inspect the live `integration`, `agent-c-staging`, and
`symphony-staging` bookmarks in the authoritative JJ workspace. Record their full commit and tree
IDs, then inspect the exact proposed assembled source against the pinned `integration` target. The
unit to review and qualify is the complete ordered `integration..assembled-candidate` range and its
final tree, not the latest issue commit, the most recent staging landing, or a candidate-only diff.
Staging may contain older work: a review or fast check of the newest candidate does not approve,
admit, or qualify its other ancestors for integration.

Keep the states distinct in both commands and status reports: JJQ/Symphony queue acceptance is not
staging admission; staging admission is not integration readiness; a successful lane check is not
aggregate integration qualification; and integration promotion is not publication. Do not describe
integration as advanced unless the protected `integration` bookmark and its promotion receipt
confirm that result.

If required full qualification fails or times out, stop before integration promotion. A known or
reproducible infrastructure failure may be handled only through the existing authorized exception
process: preserve the failed run, identify the exact omitted check and its impact, record the
authorized disposition in the applicable admission evidence, and rerun preflight against that
evidence. An operator request to continue, a passing fast check, or a partial standalone result does
not by itself waive a required check. Never relabel a failed or incomplete run as passing.

## Admission contract

Preflight consumes a `prf-dev.integration-admission.v2` JSON record (`schemas/integration-admission.v2.json`). It binds exact source/target commits and trees, the exact ordered included range, and digest-pinned review, staging, and validation evidence. The review artifact must conform to `schemas/integration-review.v1.json`; the aggregate staging artifact must conform to `schemas/staging-admission.v1.json`. Both artifacts must independently name the same source, target, trees, issue set, and complete ordered range as the admission record. Per-test receipts bind output evidence to the exact source tree; command names alone are insufficient. Evidence paths are relative to the admission record unless absolute; symlinks and digest mismatches fail closed. These records are interoperability evidence, not signatures. Review provenance remains procedural until authenticated admission is available.

Preflight reports use `prf-dev.integration-preflight.v2`; v2 adds the exact workspace-lineage inventory. Promotion rejects older preflight reports and requires a fresh v2 digest.

A legacy `symphony-issue-eligibility.v1` record is accepted only to report its blocker reasons. It can never qualify a promotion by itself. In particular, `diverged`, missing review, or missing staging receipt blocks the candidate.

## Commands

Run from any working directory, with an explicit PRF JJ workspace and admission record. Keep all reports outside the checkout.

Before staging admission, and again after integration promotion, inventory committed work in
registered agent workspaces. The audit checks `agent-*` and `symphony-*-coding-*` workspaces
against interactive `agent-c-staging`, automated `symphony-staging`, and `integration`. A commit present in staging but not integration is reported as
staged and awaiting promotion; a commit absent from staging is outstanding agent work and must
be included in a reviewed staging candidate or explicitly retained as work in progress. Do not
silently discard an `attention` report. Retain the report with the staging/integration handoff.
An `attention` exit status means at least one exact, non-empty commit ID reachable from a matching
workspace is not yet in integration. Entries identify whether each commit is present on a staging
ref: staged commits are awaiting integration admission, while commits absent from every staging ref
remain agent work in progress. Commits already in integration are omitted even if they are no longer
on a staging tip. The audit does not decide whether reported work is ready to land. Integration preflight embeds the same
inventory in its report, and the preflight digest binds that inventory so promote rechecks it.
The audit uses both protected staging bookmarks and `integration`, even when
preflight's source is an immutable candidate commit ID.
Review the embedded inventory before promotion; `preflight.status: ready` does not mean unrelated
workspace commits have been admitted.

## Shared cross-lane candidate inventory

`prf-dev candidate` is an append-only inventory for exact submissions from the interactive/JJQ and
Symphony lanes. A submission (`schemas/candidate-submission.v1.json`) records source commit/tree,
qualified integration base, lane admission base, issue references, explicit candidate dependencies,
scope, and evidence references. Register a lane-produced record with `prf-dev candidate register --repo <jj-repo>
--registry <path> --submission <record.json>`; registration resolves each commit/tree pair from that
repository before recording it. Use `candidate list` to verify the hash-linked journal and `candidate
plan --candidate-ids ...` to produce a dependency-closed selection in dependency order. Its
`dependency-closed` status means only that registered dependencies are present; it does not mean the
candidates have passed lane admission or are ready for integration.

`candidate capture` writes this schema from explicit `--source-ref`, `--integration-base-ref`, and
`--lane-base-ref` values. The caller must select the correct refs from assignment and lane records;
the command resolves them and records their trees but does not infer their relationship or decide
that the candidate is ready. For example:

```sh
prf-dev candidate capture --repo /path/to/prf-jj-workspace --lane symphony \
  --repository-id prf --workspace-id PRO-123 --source-ref <candidate-commit> \
  --integration-base-ref <pinned-integration-commit> --lane-base-ref <pinned-symphony-base> \
  --issue-refs PRO-123 --scope "PRO-123 acceptance criteria" \
  --output /path/to/PRO-123-candidate.json
prf-dev candidate register --repo /path/to/prf-jj-workspace \
  --registry /path/to/candidates.jsonl --submission /path/to/PRO-123-candidate.json
```

After lane admission, bind that candidate to its lane's existing evidence with `candidate admit`.
Interactive/JJQ submissions provide the signed submission, review, staging receipt, and trust policy;
the command runs the existing routine verifier. Symphony submissions use the existing
`symphony-staging-receipt.v1`. The command checks exact candidate commit/tree, issue, repository,
current staging tip, and candidate ancestry, then appends a hash-linked admission event. The Symphony
receipt check is structural: it does not authenticate the host process or signer isolation.

`candidate cycle-plan` classifies each lane relative to integration as equal, behind, ahead,
diverged, or unknown. Equal and behind lanes contribute no new commits. For diverged histories it
classifies the lane-side range from the unique merge base; unknown or ambiguous ancestry blocks.
Every non-empty lane commit must have a digest-chained disposition. Only explicitly selected
`INCLUDE` commits and their registered candidate dependencies are replayed, in dependency order;
`HOLD`, `EXCLUDE`, `INTEGRATED`, and `SUPERSEDED` work is retained in the ledger and omitted.
The plan binds the ledger digest and exact integration/lane snapshots.

`candidate cycle-assemble` repeats those checks and selectively duplicates only planned commits
onto a disposable workspace created at the pinned integration commit. The aggregate is a linear
descendant of integration; staging lane tips are recorded as evidence and are not merge parents.
It requires a clean source working copy because JJ workspace creation snapshots the selected
checkout. It never moves a bookmark. A retry with an existing assembled record is idempotent only
while integration and the disposition ledger still match. An interrupted workspace can be reused
with the same plan; ambiguous or unexpected commits are preserved for inspection and block resume.
Stale integration targets are rejected. A conflicted replay is retained for reconciliation; the
command does not resolve semantic conflicts. After an operator resolves conflicts in that workspace,
`candidate cycle-check` verifies the pinned candidate parent and integration ancestry and writes a
new assembly record linked to the prior record digest. The resolved tree then requires full
aggregate review and qualification like any other assembled candidate.

Record a decision for every non-empty lane commit before planning. For example:

```sh
prf-dev candidate disposition record --repo /path/to/prf-jj-workspace \
  --ledger /path/to/commit-dispositions.jsonl --lane interactive \
  --commit <full-commit-id> --status HOLD --issue-refs PRO-123 \
  --reason "defer until dependent API candidate is ready"
```

Disposition events are append-only and tree-bound. Exact retries are idempotent. A held commit can
return to `INCLUDE` with its candidate ID; an integrated or superseded commit cannot be reopened.
The cycle plan and assembler validate the full ledger chain and selected tree identities.

```sh
prf-dev candidate admit --repo /path/to/prf-jj-workspace \
  --registry /path/to/candidates.jsonl --candidate-id <candidate-id> \
  --lane-ref agent-c-staging --receipt /path/to/routine-staging.json \
  --submission /path/to/routine-submission.json --review /path/to/routine-review.json \
  --trust-policy /path/to/routine-trust-policy.json

prf-dev candidate cycle-plan --repo /path/to/prf-jj-workspace \
  --registry /path/to/candidates.jsonl --ledger /path/to/commit-dispositions.jsonl \
  --candidate-ids <candidate-id> [<candidate-id> ...]

prf-dev candidate cycle-assemble --repo /path/to/prf-jj-workspace \
  --registry /path/to/candidates.jsonl --ledger /path/to/commit-dispositions.jsonl \
  --candidate-ids <candidate-id> [<candidate-id> ...] \
  --workspace /tmp/prf-integration-cycle-<id> \
  --output /path/to/integration-cycle-assembly.json

# After resolving any conflict in the isolated workspace:
prf-dev candidate cycle-check --assembly /path/to/integration-cycle-assembly.json \
  --output /path/to/integration-cycle-resolved.json
```

Review and qualification must cover the exact assembled commit/tree and its full ordered range from
integration. Use the existing aggregate review and `integration preflight`/`integration promote`
workflow with a v2 admission record and fresh stability evidence. `candidate cycle-assemble` is not
an integration approval, and it does not automatically run tests, create reviewer evidence, perform
promotion authorization, promote, or synchronize agent workspaces. The existing one-issue
`integration trigger` is not the cross-lane batch interface; use the aggregate admission and guarded
preflight/promote path for multi-issue cycles. For a selective cycle candidate, pass both
`--cycle-assembly` and `--disposition-ledger` to preflight and promote. Preflight verifies the
assembly's source/target/tree and ledger digest; promote repeats that verification under its lock.
The ledger must still show each replayed source as `INCLUDE` at both checks.

After a successful `integration promote` and `integration verify`, `candidate cycle-record` creates
an immutable integration-epoch summary that binds selected candidate IDs, lane snapshots, the exact
assembled tree, the verified promotion record, and before/after disposition-ledger digests. It
records fleet synchronization as deferred; fleet synchronization remains outside this workflow.
`cycle-record` transitions each replayed source from `INCLUDE` to `INTEGRATED`, mapping it to the
corresponding replayed commit/tree in the verified integration history. The operation is retryable
after interruption: a matching existing epoch is accepted and completed source transitions are
checked and skipped. Do not begin the next cycle until the epoch records the final ledger digest and
every selected source is `INTEGRATED`.

```sh
prf-dev candidate cycle-record --repo /path/to/prf-jj-workspace \
  --assembly /path/to/integration-cycle-resolved.json \
  --promotion /path/to/promotion-record.json \
  --ledger /path/to/commit-dispositions.jsonl \
  --output /path/to/integration-epoch.json
```

For cycle candidates, run the guarded commands with the same evidence paths:

```sh
prf-dev integration preflight --repo /path/to/prf-jj-workspace \
  --source-ref <assembled-commit> --target-ref integration \
  --admission-record /path/to/integration-admission.json \
  --stability-report /path/to/stability-report.json \
  --cycle-assembly /path/to/integration-cycle-resolved.json \
  --disposition-ledger /path/to/commit-dispositions.jsonl

prf-dev integration promote --repo /path/to/prf-jj-workspace \
  --preflight-report /path/to/preflight-report.json --preflight-sha256 <sha256> \
  --admission-record /path/to/integration-admission.json \
  --cycle-assembly /path/to/integration-cycle-resolved.json \
  --disposition-ledger /path/to/commit-dispositions.jsonl \
  --record /path/to/promotion-record.json \
  --repository-id protocol-robustness-framework \
  --agent-trust-policy /path/to/agent-trust.json \
  --agent-auth-state /path/to/agent-auth-state.json \
  --agent-auth-response /path/to/agent-auth-response.json
```

This registry is coordination metadata, not a staging queue or an authority record. Registration
does not verify evidence references against a repository, inspect working-copy dirtiness, admit a
candidate to either staging lane, or qualify integration. Existing lane writers remain independent;
the integration preflight and promotion gates remain authoritative. Adapters must independently
resolve and verify every identity before using a registered candidate. Keep the registry in a
trusted state location shared only by the operator/coordinator; it contains no private paths by
default, but file permissions and backups are the caller's responsibility. A damaged journal fails
closed rather than silently dropping entries.

```sh
prf-dev integration audit-workspaces \
  --repo /path/to/prf-jj-workspace \
  --staging-refs agent-c-staging symphony-staging \
  --integration-ref integration \
  --output /path/to/workspace-lineage-audit.json
```

This is an ancestry audit of non-empty commits reachable from currently registered matching
workspaces. It reports commit IDs, trees, descriptions, conflicts, and membership in each ref.
It does not scan uncommitted files, deleted/unregistered workspaces, or prove that a feature is
behaviorally enabled. A legitimate rebase can replace a commit ID; review such cases as rewritten
lineage instead of treating the old ID as a byte-for-byte landed commit.

For a stability inspection, take a staging snapshot before exact-tree review and qualification,
then check it after those activities and before preflight. The check requires the selected staging
bookmark commits and trees to match and to have remained unchanged for at least 600 seconds by
default. Retain both JSON reports with the candidate handoff. This is an operational quiet-window
check, not a lock: it compares endpoint snapshots, so a ref moved and restored between observations
is not detected. Its timestamp uses the local machine clock and is not a trusted timestamp. It also
does not inspect uncommitted filesystem edits; keep staging writers drained and disposition dirty
workspaces separately. Preflight's staging snapshot and promotion recheck remain the final race
check.

```sh
prf-dev integration stability snapshot \
  --repo /path/to/prf-jj-workspace \
  --staging-refs agent-c-staging symphony-staging \
  --output /path/to/stability-start.json

# After review and qualification, with at least ten minutes elapsed:
prf-dev integration stability check \
  --repo /path/to/prf-jj-workspace \
  --snapshot /path/to/stability-start.json \
  --min-stable-seconds 600 \
  --output /path/to/stability-check.json
```

The stability check exits nonzero if a ref is missing, the snapshot is malformed or belongs to a
different repository, a staging tip/tree changed, or the quiet interval is too short. A successful
check is supporting process evidence; it does not replace review, qualification, staging admission,
workspace-lineage audit, or preflight.

```sh
prf-dev integration preflight \
  --repo /path/to/prf-jj-workspace \
  --source-ref <assembled-candidate-commit> \
  --target-ref integration \
  --staging-refs agent-c-staging symphony-staging \
  --admission-record /path/to/integration-admission.json \
  --stability-report /path/to/stability-check.json \
  --output /path/to/preflight.json
```

Preflight requires a successful stability report for every selected staging ref, checks the report digest and freshness, and compares its recorded commits/trees with the current refs. It also uses JJ with `--ignore-working-copy`, fetches the exact remote-tracking bookmark named by `--main-ref` (default `main@origin`), reports exact commit and Git tree IDs, requires published `main` to be an ancestor of the current integration target, explicitly checks that integration is a member of `ancestors(staging)`, enumerates the ordered included range, inspects each commit against every parent, rejects conflicted commits, and checks admission/review/test evidence. A missing remote, failed fetch, missing/ambiguous main ref, changed/stale stability report, or divergence fails closed. Fetch may advance the local remote-tracking bookmark; preflight does not move protected local bookmarks or run code. A report with `status: blocked` exits nonzero. Promotion repeats the fetch, stability-report checks, and all other checks against fresh refs under the existing promotion lock, so an old report cannot admit a candidate after main or staging moves.

Promotion verifies the report's independently supplied SHA-256, reacquires the current refs and admission evidence under a repository-scoped lock, and rejects any changed input before a conditional `jj bookmark move --from <expected-target> --to <source>`. It repeats the workspace-lineage audit with the same `--staging-refs` supplied to preflight; the CLI defaults to both `agent-c-staging` and `symphony-staging`. It writes an exclusive in-progress promotion record before changing the ref and completes that record only after verifying the resulting commit/tree and JJ operation ID. Qualification test entries require digest-bound execution evidence; command names alone are not evidence. The trigger blocks unless its staging receipt supplies those execution receipts. It does not squash, rebase, clean workspaces, or push.

Preflight records an explicit `staging_stream_snapshot` containing the exact commit for each selected staging ref. This snapshot is covered by the preflight digest. Promotion reruns preflight under the promotion lock and requires the new report digest to match; if either staging tip moves after candidate assembly, promotion fails and the candidate must be requalified and reviewed against the new tips. Keep staging writers drained during candidate review and qualification; the snapshot is a fail-closed race check, not a replacement for the single-writer policy.

After `prf-dev integration verify` succeeds, refresh the integration workspace working copy from the promoted bookmark. Protected bookmark moves do not automatically move every workspace's working-copy commit: after a queue landing, the `agent-c-staging` workspace may still be at its previous `@`; after Symphony staging qualification, the `symphony-staging` workspace may still be at its previous `@`; after integration promotion, the `integration` workspace may still be at its previous `@`. This does not mean the bookmark move failed. A stale workspace may not be reused for further work until its state is reconciled. Inspect `jj status`, compare `@` with the relevant bookmark, and identify unique commits on both sides. If dirty or if unique commits remain undispositioned, preserve and verify the full working diff, commit ancestry, and unique evidence before switching or creating a new working-copy change; record the preservation location and final workspace state in the handoff. Do not reset or discard them. Only after disposition, if clean and stale, move the workspace to the appropriate current bookmark and verify it is clean and current before reuse. This is a workspace-reuse gate, not a requirement to merge `integration` into either protected staging ref.

## Main publication and synchronization

Main publication remains a separate, independently authorized action; integration admission does not authorize publishing main. The normal publication candidate is the already qualified integration commit. Once the authorized publication completes, fetch the remote refs, verify `main@origin` is the published commit, then run:

```sh
prf-dev integration sync-main --repo /path/to/prf-jj-workspace \
  --integration-ref integration --main-ref main@origin
```

This command fetches `--main-ref`, then verifies that main is already an ancestor of integration or conditionally fast-forwards local `integration` when the current integration commit is an ancestor of published main. It never pushes and never rewrites history. If the refs diverged, it stops; do not force-push, reset, or move either ref manually to make the check pass. Open an isolated recovery workspace from the exact fetched tips and create a conflict-free candidate with both `main@origin` and the current integration target in its ancestry. Preserve extracted package boundaries. Independently review and qualify the exact recovery range/tree, prepare ordinary digest-bound admission evidence for that exact range, then run preflight with `--main-recovery --main-ref main@origin`; this exception is ready only when both refs are ancestors of the candidate and all existing review, qualification, conflict, and workspace-lineage checks pass. Promotion rechecks the same recovery condition under the normal lock and conditional move. This option does not bypass any gate and is not used for ordinary staging. Record both tips, merge base(s), tree diff, per-group decisions, qualification receipts, and review evidence with the recovery handoff. Re-run `sync-main` after the separately authorized main publication.

Before `integration promote` or `integration trigger`, issue a fresh `agent-c-staging` challenge with role `integration-promoter`, `--ref` set to the exact source candidate, and `--target-ref integration`. The CLI consumes the matching response after its preflight checks.

```sh
prf-dev integration preflight \
  --repo /path/to/recovery-jj-workspace \
  --source-ref <reconciled-candidate-commit> \
  --target-ref integration \
  --main-ref main@origin \
  --main-recovery \
  --staging-refs agent-c-staging symphony-staging \
  --admission-record /path/to/recovery-admission.json \
  --stability-report /path/to/recovery-stability-check.json \
  --output /path/to/recovery-preflight.json

prf-dev integration promote \
  --repo /path/to/recovery-jj-workspace \
  --preflight-report /path/to/recovery-preflight.json \
  --preflight-sha256 <independently-retained-report-digest> \
  --admission-record /path/to/recovery-admission.json \
  --staging-refs agent-c-staging symphony-staging \
  --record /path/to/recovery-promotion-record.json \
  --repository-id protocol-robustness-framework \
  --agent-trust-policy /path/to/interactive-agent-policy.v1.json \
  --agent-auth-state /path/to/controller-private/promotion-state.json \
  --agent-auth-response /path/to/workspace/.agent-auth/response.json

prf-dev integration verify \
  --repo /path/to/recovery-jj-workspace \
  --record /path/to/recovery-promotion-record.json
```

The invariant is: before an integration candidate is admitted, `main@origin` is an ancestor of `integration`; after publishing an accepted integration candidate to main, the fetched main history is synchronized into integration before another candidate is admitted. Routine candidates still proceed autonomously when objective preflight, qualification, and independent review pass; no additional human approval is introduced by synchronization.

In the corresponding workspace, inspect `jj status`, compare `@` with the bookmark, and identify unique commits on both sides. If the working copy is clean, stale, and has no undispositioned commits, run `jj edit agent-c-staging` in the staging workspace or `jj edit integration` in the integration workspace. `jj edit` changes that workspace's checkout only; it does not move the bookmark or push anything. If `jj status` shows changes or unique commits remain undispositioned, stop and preserve or resolve them before switching. The workspace is not eligible for reuse until that preservation is verified and the checkout is clean and current. Recheck with `jj status` and `jj log -r "@ | agent-c-staging"` or `jj log -r "@ | integration"`; the working-copy and bookmark labels should identify the same commit. From the integration workspace, then run `jj new agent-c-staging` if a new empty working-copy change is needed for subsequent integration work. The promotion bookmark and verification record remain pinned to the promoted commit.

```sh
prf-dev integration promote \
  --repo /path/to/prf-jj-workspace \
  --preflight-report /path/to/preflight.json \
  --preflight-sha256 <independently-retained-report-digest> \
  --admission-record /path/to/integration-admission.json \
  --staging-refs agent-c-staging symphony-staging \
  --record /path/to/promotion-record.json \
  --repository-id protocol-robustness-framework \
  --agent-trust-policy /path/to/interactive-agent-policy.v1.json \
  --agent-auth-state /path/to/controller-private/promotion-state.json \
  --agent-auth-response /path/to/workspace/.agent-auth/response.json

prf-dev integration verify \
  --repo /path/to/prf-jj-workspace \
  --record /path/to/promotion-record.json
```

## Retaining promotion evidence

Retain the raw promotion record and supporting evidence byte-for-byte in an access-controlled durable archive. Do not commit raw host paths, workspace inventories, or operator data to a public repository. For a public repository, commit a path-sanitized summary under `evidence/integration-promotions/YYYY-MM-DD/<promoted-commit-prefix>/` with source and target identities, the exact included commit IDs, JJ operation ID, qualification status, and original artifact digests. Mark the summary as non-authoritative: it is not a promotion gate record and cannot replace the raw evidence during verification. Record failed or incomplete attempts separately; never replace them with a later successful receipt.

## Separate interactive and Symphony staging streams

Interactive/JJQ work owns `agent-c-staging`. Symphony coding and batch qualification own the
separate `symphony-staging` bookmark. Both refs share their established source history, but their
writers are isolated: neither workflow may advance the other's bookmark. The workspace audit treats
a commit as staged when it is reachable from either ref. Do not point JJQ at `symphony-staging` or
configure Symphony to write `agent-c-staging`.

Integration assembles an explicit issue-selected set of staged changes with the current
`integration` target in an isolated candidate workspace. Do not make both full lane tips parents by
default: that imports every ancestor in those lanes, including unrelated or still-open issue work.
First map the proposed range to issues and commits, record include/hold/exclude dispositions and
dependencies, then replay only the selected changes onto current `integration`. Keep the protected
staging bookmarks unchanged. A candidate must descend from `integration`; its exact ordered range
must contain only the selected changes and their required dependencies. The current `agent-c-staging`
and `symphony-staging` commits are still captured in the stability/preflight snapshot, even when the
candidate intentionally selects fewer changes from either stream. Review and validate the exact
assembled tree and ordered range; green per-lane staging checks do not prove the cross-lane combination
is compatible. Aggregate review and staging admission artifacts must identify the selected issue set,
commit mapping, include/hold/exclude decisions, target, and digest-bound validation evidence. Current
Symphony issue decisions and per-batch staging receipts do not automatically produce these aggregate
integration artifacts. Do not promote until the selection and evidence are complete and preflight is
ready.

## Relationship to staging admission

PRF Symphony separates the quick per-candidate screen from full staging qualification. The reviewer `after_run` hook validates the exact approved candidate, runs `bb backstop:fast` against a temporary merge with current `symphony-staging`, and records it under the host's pending staging queue. A pending candidate does not move `symphony-staging`, create an accepted staging receipt, mark its Linear issue Done, or unlock strict dependencies.

Inspect pending candidates on the Symphony staging host:

```sh
python3 "$SYMPHONY_ELIXIR_ROOT/symphony-stage-reviewed.py" --list-pending prf
```

Run the following on the Symphony host from a shell with the same environment as its worker (repo config, workspace root, and Linear credentials). When at least two compatible candidates are ready, or a single candidate needs to proceed immediately, run full qualification for the selected set:

```sh
python3 "$SYMPHONY_ELIXIR_ROOT/symphony-stage-reviewed.py" --qualify-pending prf PRO-123 PRO-124
```

Select one or more issue identifiers explicitly; the command does not batch the entire queue by default. It rejects candidates that modify the same paths, have stale or changed review decisions, fail dependency eligibility, conflict with the current Symphony staging head, or cannot pass full validation. The path-overlap check is only a mechanical filter: the operator must also exclude issues with semantically coupled changes across different files. Conflict and validation failures preserve pending records without advancing `symphony-staging`. A successful batch runs the configured full validation once against the exact combined tree, advances only `symphony-staging`, writes a batch record under the host staging-integrations directory plus a full staging receipt for each issue, then marks those issues Done. The batch record lists the exact candidate set and combined tree; each issue receipt binds its candidate and tests to that same validated tree. Retain both forms of evidence for the integration handoff. Strict dependents remain blocked until their upstream receipt exists. The bookmark update precedes receipt and Linear writes; if either post-staging step fails, preserve the log and reconcile the written result before retrying.

Keep each staging ref as one integrated lineage. In the Symphony qualification path, candidates combine with current `symphony-staging` in an isolated workspace, and only that bookmark advances after full validation. Interactive JJQ work keeps `agent-c-staging` as its trunk with `merge` landing. Each writer serializes its own landings. Neither workflow may update the other's bookmark.

After both streams are staged, an operator selects issue-scoped changes from `agent-c-staging` and `symphony-staging` and assembles only those changes with current `integration` in an isolated candidate workspace; do not move `integration` while composing or reviewing. Do not merge both full tips unless every included ancestor has an explicit disposition. The candidate must descend from `integration` and include the selected changes and required dependencies from the streams. Run full validation against the exact assembled tree and ordered range; green per-lane staging checks do not prove the cross-lane combination is compatible. Prepare an aggregate `prf-dev.staging-admission.v1` record with the issue-to-commit selection matrix and digest-bound execution evidence, then route a distinct Linear integration-review issue to Symphony. Its host hook combines that qualification with the independent review, runs preflight, conditionally moves local `integration`, verifies the promotion receipt, and marks the integration-review issue Done. Missing, stale, failed, or changed evidence blocks the move. Publishing `main` remains separate and authorized independently.

`prf-dev integration trigger` remains a narrow one-issue, one-shot fast-forward command, not the general batch integration workflow. Its review input must be an independently prepared `prf-dev.integration-review.v1` record and its staging input must be an independently prepared `prf-dev.staging-admission.v1` record. Both must name exactly the requested issue and bind the same source/target commits, trees, and complete ordered range; the staging record also carries digest-bound execution receipts. The trigger only wraps and hashes these supplied records in the admission record. It never creates or upgrades review or staging approval documents. Legacy per-issue decision and staging receipt files are insufficient and block. Accumulated or multi-issue staging requires a separately prepared aggregate review/admission through the v2 contract. The trigger does not implement the established `jj new agent-c-staging` operation and does not push `main`.

## Trigger limits and verification status

The trigger, when supplied acceptable exact-range evidence, promotes by conditionally moving the target bookmark to the source commit. It does not create a merge commit, run `jj new` in the `integration` workspace, or push `main`. Accumulated staging still requires independent review and admission of the combined candidate; separate issue approvals are not combined by the trigger.

`tests/test_integration.py` retains fake-repository failure injection and exercises parent-aware inspection and promotion in disposable Git-backed JJ repositories, including two-parent resolution, stale bookmarks/evidence, conditional move failure, lock contention, and operation receipts. These tests do not exclude independent direct JJ writers; deployment still requires the single-writer policy below.

For a controlled invocation, supply the exact evidence and paths explicitly:

```sh
prf-dev integration trigger \
  --repo /path/to/prf-jj-workspace \
  --source-ref <assembled-candidate-commit> \
  --target-ref integration \
  --review-decision /path/to/reviewer/ISSUE/review-decision.json \
  --staging-receipt /path/to/staging-receipt.json \
  --issue PRO-94 \
  --reviewer reviewer-identity \
  --records-dir /path/to/staging-integrations/integration \
  --repository-id protocol-robustness-framework \
  --stability-report /path/to/stability-check.json \
  --agent-trust-policy /path/to/interactive-agent-policy.v1.json \
  --agent-auth-state /path/to/controller-private/agent-c-staging.challenge-state.json \
  --agent-auth-response /path/to/workspace/.agent-auth/response.json
```

Before this command, issue a fresh `prf-dev routine agent-challenge` for principal `agent-c-staging`, role `integration-promoter`, `--ref <assembled-candidate-commit>`, and `--target-ref integration`. Deliver the encrypted challenge into the selected sandbox and collect its decrypted response at the path supplied above. The trigger consumes this response only after exact-range review, staging admission, validation evidence, and preflight succeed. The response state is one-use and expires; if bookmarks or evidence change, issue a new challenge. This authenticates the promotion request through the CLI gate, but it does not prevent direct JJ bookmark moves by a process that can write to the shared JJ store.

The trigger does not push or move any other bookmark. An already promoted candidate is accepted only when its existing promotion record verifies.

## Limits

The repository-scoped lock coordinates `prf-dev` promotions and main synchronization sharing the same JJ store; all authorized integration promotion owners must route through this gate, and staging updates must be serialized by their existing Symphony/jjq owner. Operators must drain/hold that staging writer while preparing a promotion. Direct JJ bookmark commands do not participate in either lock. To make the invariant effective operationally, the host integration writer and main publisher must invoke these gates and must not have an alternate path that moves protected bookmarks; repository branch rules alone do not constrain local JJ bookmark changes. The conditional target move prevents overwriting a stale integration target, but an independent writer can still change staging between checks or bypass the gate; this remains an operational single-writer limitation. The recorded operation ID proves a JJ operation is present in local history, not who authorized it. This gate does not provide signatures, reviewer identity authentication, publication approval, or verification of the actual GitHub main ref beyond the fetched remote-tracking bookmark.
