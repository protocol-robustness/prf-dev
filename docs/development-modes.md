# Development modes

`policies/development-mode-policy.v1.json` defines three policies consumed by `prf-dev` tooling:

- **Developer** is the default for a new local configuration. It is for owner-directed development,
  including coding agents working under the repository owner's direction. Those agents are one
  accountability group; several directed agents do not count as independent developers. Qualification
  and independent review may be deferred while integrating work.
- **Collaborative** is for multiple independent developers. It requires review and applies scoped
  qualification requirements at promotion.
- **Autonomous** is for automated development and promotion without routine human supervision. It
  requires independent review and evidence-bound qualification.

Inspect or change the local selection with:

```sh
prf-dev mode show
prf-dev mode set developer
prf-dev mode set collaborative
prf-dev mode set autonomous
```

The selection is stored in the local `prf-dev` config. Selecting a mode does not itself qualify,
review, accept, ratify, or authorize release of any revision.

## Developer fast merge and qualification deferral

In developer mode, fast merge into `integration-dev` requires explicit deferral and an explicit
developer override:

```sh
prf-dev merge --repo /path/to/prf-jj-workspace --source-ref <ref> \
  --skip-qualification --developer-override --reason "incremental-development"
```

The operation maintains both the `integration-dev` bookmark and a dedicated JJ workspace named
`integration-dev`. By default it uses a sibling `.workspaces/integration-dev` directory, backing
out of an existing `.workspaces` directory when invoked from another workspace; pass `--workspace`
to select another location. The first merge creates the bookmark at `integration` and creates the
workspace. Each submission is merged with the current lane tip: descendants
fast-forward, while sibling candidates create a JJ merge commit. On conflict, the merge remains
in that workspace for resolution; rerun the command after resolving to advance the bookmark. The
command writes a local revision-bound receipt
under `$XDG_STATE_HOME/prf-dev/` (or `~/.local/state/prf-dev/`). The receipt records the mode, exact
source commit and tree, target, qualification deferral, override reason, and that independent
review was not performed. Its `authorized_by` value is the local policy label `repository-owner`;
the receipt is not a cryptographic identity assertion or proof of independent review.

`integration-dev` may contain merged but unqualified work. To establish technical qualification,
prepare a candidate from the current qualified `integration` baseline and use the existing exact
candidate qualification and promotion workflow. Do not represent a developer override as a
successful review or qualification. Requirements for protected `integration`, production
deployment, funding, activation, economic security acceptance, and researcher ratification remain
in force. Collaborative and autonomous modes do not permit this developer override.

The local mode is a policy selector, not an access-control boundary: a user with write access to
the JJ store can still move bookmarks outside `prf-dev`. Operational controls must continue to
restrict protected-ref writers.
