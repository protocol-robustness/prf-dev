# Jujutsu observations

Snapshots record Git commit and tree identities and, when available, JJ change and operation identifiers. Commit/tree are immutable source identity. Change IDs help continuity but are not authority-bearing. Operation history is local evidence and may not be reconstructible from a fresh clone. A clean strict snapshot rejects uncommitted source state.

## Identity and description preflight

Before creating or publishing JJ changes, confirm that the effective identity is configured:

```sh
jj config get user.name
jj config get user.email
env | rg '^JJ_(USER|EMAIL)='
```

The configured name and email must be nonempty. `JJ_USER` and `JJ_EMAIL`, when set, override the config values, including when set to an empty string. If a wrapper launches JJ with a filtered environment, pass the identity explicitly with `jj --config user.name='…' --config user.email='…'` or ensure the wrapper preserves the intended variables. Keep personal or host-specific identity values in local ignored configuration, never in tracked workflow instructions.

JJ permits changes with empty descriptions. Before publishing, inspect every outgoing change and confirm it has a useful description and nonempty author and committer name/email. Do not bypass a push rejection with `--allow-empty-description` until the outgoing range has been reviewed and the empty descriptions are intentional. A minimal Git-side audit for an already-exported range is:

```sh
git log --format='%H%x09%an%x09%ae%x09%cn%x09%ce%x09%s' <base>..<candidate>
```

Reject the publication if any author/committer field or subject is empty. Treat this as a required operator preflight unless the repository's actual publisher path enforces an equivalent check; documentation alone is not an enforcement mechanism.
