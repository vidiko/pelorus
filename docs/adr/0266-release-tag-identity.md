<!-- markdownlint-disable MD013 -->
# ADR-0266: A release tag names the declared tagger and the forge reads it as verified

- **Status**: Accepted
- **Date**: 2026-12-24
- **Deciders**: Lusoris
- **Tags**: release, supply-chain, ci

## Context

The first `v0.4.2` tag was signed with the right key but carried a foreign tagger: another process had overwritten the global git configuration for a minute and a half. `git verify-tag` accepted the tag, because it checks the key and not the tagger. The forge reported it as unverified (`no_user`), because the tagger's address belongs to no account that holds the key. The release run was stopped by hand before it built or published anything.

Nothing in the repository would have stopped it. `scripts/release/tag-release.sh` ([ADR-0176](0176-rc-process-and-tester-publish.md)) checked the shape, the version and the candidate legs, and `release.yml` built every pushed `v*` tag.

## Decision

We will declare the tagger in `scripts/release/release-tagger.json` and check it in two independent places with one program, `scripts/release/check-tag-identity.py`:

1. **Before and after the push.** `tag-release.sh` refuses to tag when git would write another identity. It reads the new tag back (tagger and signature) and deletes it if either is wrong, while it is still local. Before it creates the tag it checks that `origin` pushes to the repository of the later read-back and to no other; otherwise a good tag there could vouch for one that went elsewhere. It also checks that the commit declares the same tagger as the local checkout, because the release run reads the declaration of the tagged commit; a patch branch can hold an older one. With `--push` it pushes the tag and reads tagger, target commit and verification back from the forge.
2. **In the release run.** `tag-identity` is the first job of `release.yml`, and the `ci` job needs it. It fails when the forge reads the pushed tag as unverified, by another tagger, or pointing at another commit. `scripts/check-build-config.py` refuses a workflow in which that job is missing, skipped, ignored or not needed by `ci`, or in which `ci` or `build` has its own `if:`, which could run it after a refusal.

A refused candidate leaves its tag behind. `verify-release.py` therefore no longer counts a candidate tag alone: from `v0.4.0` on, a final `vX.Y.0` needs its newest candidate to be a published prerelease (`v0.3.0` stays the plain cut of ADR-0176). The release list comes from the forge, and the candidate tags come from the repository that receives the push: `tag-release.sh` refuses when it cannot list them, and a tag that only the local checkout has does not count. This tightens point 1 of ADR-0176.

A fork that cuts its own releases replaces the name and address in `release-tagger.json` and passes `--repo` (or sets `GITHUB_REPOSITORY`), so that the read-back asks its own repository.

## Alternatives considered

| Option | Why not |
| --- | --- |
| Check the signature only | The wrong `v0.4.2` tag passed exactly that check |
| Check only in `tag-release.sh` | A tag made by plain `git tag` skips the script |
| Check only in `release.yml` | The wrong tag is already public when the run refuses it, and a public tag is not moved |
| Take the tagger from the previous release tag | Makes one wrong tag the reference for the next; a fork has no earlier tag |
| A tag ruleset on the forge that requires signatures | The rule would live outside the repository, so a fork would not get it and no self-test could prove it |

## Consequences

- Positive: a wrong tagger stops at the desk; if the script is skipped, the release run stops before CI, build and publish.
- Negative: a change of the maintainer's name or address needs a change of `release-tagger.json` first.
- Neutral: the workflow of a tag comes from the tagged commit, so a patch branch cut before this decision has only the check in `tag-release.sh`.

## References

- [ADR-0176](0176-rc-process-and-tester-publish.md): the pre-tag guard.
- [ADR-0199](0199-patch-branch-tester-evidence.md): patch releases from `lts-*`.
- [docs/development/release.md](../development/release.md): maintainer procedure.
- Source: `req` (2026-12-24): refuse a tagger other than the declared one, read the pushed tag back, and stop a release run whose tag the forge does not verify (paraphrased).
