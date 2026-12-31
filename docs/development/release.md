<!-- markdownlint-disable MD013 -->
# Releases and release candidates (maintainer procedure)

Every minor from 0.4.0 goes through at least one release candidate. `v0.3.0`
stays a plain cut, and patch releases (`vX.Y.Z`, `Z > 0`) need none. The
decisions are in [ADR-0176](../adr/0176-rc-process-and-tester-publish.md); the
workflow shape is in [build](build.md#release).

## Tags

| Tag | Release kind | Latest |
| --- | --- | --- |
| `v0.4.0-rc.1` | prerelease | never |
| `v0.4.0` | release | yes, by GitHub's own ordering |
| `v0.4.0-rc.01`, `v0.4.0-rc`, `v0.4.0-rc.0`, `v0.4.0-beta.1` | refused | |

`scripts/release/verify-release.py tag` also refuses an rc whose predecessor is
missing (`rc.3` without `rc.2`), an rc number that is not above the existing
ones, an rc of a version that is already released, and a final `vX.Y.0` (from
0.4.0) without any candidate or whose newest candidate is not a published
prerelease. The release build runs it on every tag push, with the tag and
release lists read from the remote. `tag-release.sh` runs it before it tags,
with the tag list of the repository that `origin` pushes to, so a stale local
tag does not count.

## Version strings

| Where | rc.1 of 0.4.0 | Final 0.4.0 |
| --- | --- | --- |
| tag | `v0.4.0-rc.1` | `v0.4.0` |
| `meson.build` `version:` | `0.4.0-rc.1` | `0.4.0` |
| `PELORUS_VERSION_STR` | `"0.4.0-rc.1"` | `"0.4.0"` |
| `PELORUS_VERSION_MAJOR`, `_MINOR`, `_PATCH` | `0`, `4`, `0` | `0`, `4`, `0` |
| `libpelorus.so.0.4.0`, `libpelorus.pc` `Version:` | `0.4.0` | `0.4.0` |
| `README.md` and `AGENTS.md` release line | `v0.4.0-rc.1` | `v0.4.0` |
| `README.md` release badge (`message=`) and "latest release" line | unchanged | `v0.4.0` |
| changelog section, release notes | `## [0.4.0-rc.1]` | `## [0.4.0]` |

Meson rejects a suffix in a shared-library version and pkg-config sorts
`0.4.0-rc.1` after `0.4.0`, so the shared object and the `.pc` file use the
numeric core (`pelorus_core_version` in `meson.build`). The tag step compares
the tag with the meson version with plain string equality, then checks that
`pelorus.h` agrees on the string and on the three numbers. There is no fallback
from an rc to its core.

## Candidate gate

`scripts/release/candidate-legs.json` lists the legs. For a `-rc.N` tag the
release build checks them on the exact tagged commit
(`check-candidate-legs.py`) and refuses the run when one is red or missing:

| Leg | Kind | Needs |
| --- | --- | --- |
| `ci` | needs | the full CI call in `release.yml`, which already gates the build |
| `tester-publish` | workflow_run | the newest `workflow_dispatch` run of `tester-publish.yml` for the tag commit concluded `success`: its `head_sha` is the tag commit, or it ran on master and its run name is `tester-publish workflow_dispatch <full sha>` ([ADR-0199](../adr/0199-patch-branch-tester-evidence.md)) |
| `hardware-coverage`, `bench-smoke` | manual | recorded as `manual`; the maintainer confirms them in the release pull request. Not machine-verified |

The result is `CANDIDATE_LEGS.json`: it is covered by the signed `SHA256SUMS`
and attached to the prerelease. A new leg goes into the JSON file; the
build-config checker fails when a leg names a job or workflow that does not
exist.

## Cut a candidate

1. In the release pull request, bump the version to `X.Y.Z-rc.N` across all sites
   (`python3 -I scripts/prepare-release.py --write X.Y.Z-rc.N`, verified by
   `python3 -I scripts/prepare-release.py --check`), then run
   `make compile-context`. Rotate the fragments of
   `changelog.d/` into `## [X.Y.Z-rc.N] - YYYY-MM-DD`, write a leading
   `### Highlights` subsection by hand (3 to 6 user-facing bullets drawn from
   the section's own entries; `scripts/release/extract-release-notes.sh` refuses
   a section without `### Highlights` or outside 3 to 6 bullets, unwraps hard
   line breaks, rewrites relative documentation links to absolute blob URLs
   at the release tag, and places `### Maintenance` last), delete every fragment
   rotated into the release section, then run
   `bash scripts/release/concat-changelog-fragments.sh --write` so `[Unreleased]`
   is empty and `--check` passes
   ([ADR-0245](../adr/0245-changelog-render-at-landing.md)). The hourly workflow
   `.github/workflows/changelog-render-pr.yml` opens the render PR as the release-bot
   App after 6 h owed using a signed API commit, arms squash auto-merge, and closes its
   own PR when the base renders current
   ([ADR-0252](../adr/0252-scheduled-changelog-render-pull-request.md)). A plain render pull request
   carries `CHANGELOG.md` only; a release pull request carries `CHANGELOG.md`, optional
   fragment deletions (the check allows a cut with none when prior candidates
   consumed them; the procedure deletes what it rotates), and the release files only
   (`VERSION_SITES` in `scripts/prepare-release.py`, compile-context projections, and
   `RELEASE_DOCS` in `scripts/release/check-changelog-staleness.py`). Pull requests fail
   when the base owes a render for more than 20 h judged on the merge commit's first parent,
   directing authors to land the render PR first
   ([ADR-0251](../adr/0251-changelog-render-owed-on-pull-requests.md)). A render pull
   request whose merge tree renders current passes even while the base owes more
   than 20 h (the remedy itself is never blocked). The section holds the changes
   since the previous candidate, or since the previous release for `rc.1`.
2. Run `bash scripts/test-abi-upgrade.sh --old-ref <previous tag> --build-dir build-upgrade`
   and attach its output to the release pull request.
3. Merge. Dispatch `Tester publish` from the default branch with an empty `ref`
   (the commit must be the merge commit), wait for the environment approval and a
   green run ([runbook](tester-image.md)).
4. Check out that commit: with the repository's hooks installed, Git refuses to
   push a tag on any commit but the checked-out one. Tag it and push the tag with
   the pre-tag guard:
   `bash scripts/release/tag-release.sh --sha <full sha> vX.Y.Z-rc.N --push`.
   Without `--sha` the script takes the newest commit of master, which may have
   moved since the `Tester publish` run. It refuses a tagger
   other than the one in `scripts/release/release-tagger.json`, and it refuses to
   tag when `origin` pushes to anything but the repository it reads back
   (`vidiko/pelorus`, or the one named with `--repo` or `GITHUB_REPOSITORY`).
   It also refuses when a Git `insteadOf` rule would send its search for an
   existing tag to another address than the push; remove that rule first.
   The commit to tag must declare the same tagger as the checkout you run the
   script from, because the release run reads the declaration of the tagged
   commit. If they differ, change `release-tagger.json` on the branch you
   release from, merge that change and repeat step 3 for the new commit. The
   `Tester publish` run of the old commit does not count for the new one.
   After the push it reads tagger and verification back from the forge
   ([ADR-0266](../adr/0266-release-tag-identity.md)). When that last read fails,
   stop the release run by hand and leave the tag as it is until you have decided
   what to do with it. Do not rely on the run to stop itself: its first job,
   `tag-identity`, reads the forge again with its own token. It refuses a tag that
   the forge does not verify, but if only the local read failed, the run goes on
   to build and publish.
   A fork that signs tags with an SSH key must set `gpg.ssh.allowedSignersFile`
   first: without it Git cannot check the signature, and the script deletes the
   new tag before the push.
5. Watch the run. The result is a prerelease with the same assets as a release
   plus `CANDIDATE_LEGS.json`. `gh release view vX.Y.Z-rc.N --json isPrerelease`
   must print `true`. If a job failed for a passing reason such as a network
   error, re-run the failed jobs. If the run still published no prerelease, cut
   the next candidate. The final release is refused until the newest candidate is
   a published prerelease: a candidate tag alone does not count.

## Cut the final release

Same steps with `X.Y.Z`, without the suffix. Tag with
`bash scripts/release/tag-release.sh --sha <full sha> vX.Y.Z --push`.
The `## [X.Y.Z]` section is the
whole release: merge the bullets of the candidate sections into it, write its
`### Highlights` subsection by hand (3 to 6 user-facing bullets for the whole
release), keep maintainer-internal items in the closing `### Maintenance`
subsection, and remove the candidate headings (the prereleases keep their own
notes). From 0.4.0 on, `tag-release.sh` and the release build refuse the tag
when the newest candidate of that version was not published.

If the release build still refuses a final tag that is already public, leave the
tag where it is. Wait until the release run of the newest candidate has ended,
then look at that candidate:

- It is a published prerelease by now, for example because its release run was
  still going: re-run the failed jobs of the run of the final tag.
- The `build` job of its release run passed and only `publish` failed: re-run
  the failed jobs of that run. When the prerelease is published, re-run the
  failed jobs of the run of the final tag.
- Anything else: the version stays unreleased. `verify-release.py` refuses every
  candidate of a version whose final tag exists, so a new candidate and a second
  `build` of the old one both fail. Go on with the next minor version and its
  own candidates.

## Patch release from a patch branch

A patch of an older minor whose fixes master cannot carry alone (master already
holds the next minor) comes from a patch branch `lts-X.Y`
([ADR-0199](../adr/0199-patch-branch-tester-evidence.md)). The ruleset
`praetor-lts-protection` covers `lts-*`, so every change reaches it through a pull
request with signed commits and the checks that ruleset requires.

1. Branch `lts-X.Y` from the tag `vX.Y.Z` (Z = the last patch) and pick the
   fixes in pull requests against it (`git cherry-pick -x -S -s`). The
   ruleset refuses to create the branch until the tag commit carries the
   required checks under their pull-request names (the runs prefixed `ci /` of the
   release workflow do not count): open a ready pull request whose head is a
   temporary branch at the tag commit and whose base is a temporary branch at
   its parent, wait for every required check, push the branch, then close the
   pull request and delete both temporary branches.
2. Bump the version and changelog in a `chore(release): vX.Y.Z+1` pull request
   against `lts-X.Y`.
3. Dispatch `Tester publish` **from master** with `ref` set to the full 40-hex
   SHA of the patch-branch tip; a branch name or short SHA is refused, so the
   run name names the commit.
4. Tag and push with the script of a master checkout, but run it inside a second
   checkout of the commit to tag: with the repository's hooks installed, Git
   refuses to push a tag on any commit but the checked-out one. From the master
   checkout, `git fetch origin`,
   `git worktree add --detach ../pelorus-lts <full sha>` and `cd ../pelorus-lts`
   lead there. Then run
   `bash <master checkout>/scripts/release/tag-release.sh --sha <full sha> vX.Y.Z+1 --push`.
   The hooks run the checks of the patch branch during the push. Afterwards
   `git worktree remove ../pelorus-lts`, run from the master checkout, removes
   the second checkout. On the forge,
   `release.yml` runs CI on the tag and builds the release. The workflow file comes
   from the tagged commit, so a patch branch cut before ADR-0266 runs without the
   `tag-identity` job: the read-back of `--push` is then the only check of the
   pushed tag.

## Rehearse

A manual dispatch of `Release` runs `ci` and `build` without the tag steps and
never publishes. Started on a tag instead of a branch, it still runs the
`tag-identity` check, because its files are signed as `refs/tags/<tag>`, the
identity that verifies a release. A tag cut before ADR-0266 runs its own older
workflow file, which has no such check. To rehearse the tag steps, push `vX.Y.Z-rc.N` in a fork, or
test the rules directly: `python3 -I scripts/release/verify-release.py --self-test`,
`python3 -I scripts/release/check-candidate-legs.py --self-test`,
`python3 -I scripts/release/check-changelog-staleness.py --self-test`,
`python3 -I scripts/release/open-render-pr.py --self-test`,
`python3 -I scripts/release/check-tag-identity.py --self-test`,
`bash scripts/release/tag-release.sh --self-test`,
`bash scripts/release/check-publish-ref.sh --self-test` and
`bash scripts/release/extract-release-notes.sh --self-test`.
