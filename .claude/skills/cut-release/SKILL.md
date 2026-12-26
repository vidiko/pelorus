---
name: cut-release
description: Use when cutting a Pelorus release — verify the gate, bump the version, render the changelog, then push a SemVer tag which triggers the release workflow (build + GitHub release + patch tarball).
---

# /cut-release

Releases are **tag-triggered**: pushing `vX.Y.Z` (or a candidate `vX.Y.Z-rc.N`,
see below) runs `.github/workflows/release.yml`,
which first checks the tagger and the verification of the tag (ADR-0266), then runs the full CI workflow,
then calls `.github/workflows/release-build.yml`.
That reusable workflow asserts the tag equals the `meson.build` version, gates on
build+tests, extracts notes from the `## [X.Y.Z]` changelog section (fails if missing or empty), packages the
FFmpeg patch stack, writes an SPDX SBOM and `SHA256SUMS`, attests SLSA build
provenance, and signs `SHA256SUMS` with cosign (ADR-0169). The `publish` job then
creates the GitHub release with five assets: `pelorus-ffmpeg-patches-vX.Y.Z.tar.gz`,
`.spdx.json`, `.provenance.sigstore.json`, `SHA256SUMS`, `SHA256SUMS.sigstore.json`.

## Steps

1. **Gate green**: `meson test -C build --suite=fast` and `/lint-all`.
2. **Bump the version** to `X.Y.Z` across all sites:

   ```sh
   python3 -I scripts/prepare-release.py --write X.Y.Z
   ```

   Verify consistency with `python3 -I scripts/prepare-release.py --check`, then run `praetorctl compile-context`.
   (If the interop ABI changed this cycle, confirm `PELORUS_ABI_MINOR` was
   bumped too — see `/bump-abi`.)
3. **Render and rotate the changelog**: `/render-changelog` (`--write`), then
   rotate `[Unreleased]` into a `## [X.Y.Z] - YYYY-MM-DD` section, write a
   leading `### Highlights` subsection by hand (3 to 6 user-facing bullets
   summarising the section's own entries; maintainer-internal items stay in the
   closing `### Maintenance` subsection), delete the consumed `changelog.d/`
   fragments, and re-run `--write` so `[Unreleased]` is empty and `--check`
   passes. `scripts/release/extract-release-notes.sh` unwraps paragraphs and
   list items to one line each, places `### Highlights` first and
   `### Maintenance` last, and fails the tag build if the section or its
   `### Highlights` (3 to 6 bullets) is missing.
4. **Commit** the version bump (`chore(release): vX.Y.Z`), open a PR, merge to
   `master`. A release PR carries `CHANGELOG.md`, optional fragment deletions, and the release files
   only (defined by `VERSION_SITES` in `scripts/prepare-release.py`, compile-context
   projections, and `RELEASE_DOCS` in `scripts/release/check-changelog-staleness.py`;
   any other path fails pull request CI per ADR-0251).
5. **Tag + push** (signed tag via pre-tag guard). Check out the commit to tag
   first: the hooks refuse to push a tag on any other commit.

   ```sh
   bash scripts/release/tag-release.sh --sha <full sha> vX.Y.Z --push
   ```

   It refuses a tagger other than `scripts/release/release-tagger.json` and reads
   the pushed tag back from the forge (ADR-0266). Read-back red: stop the release
   run, do not move or delete the tag.

6. Watch `gh run watch` for the release run; check `gh release view vX.Y.Z` lists
   the five assets, then verify them as `docs/development/build.md`
   ("Verifying a release") shows.

## Release candidates

From 0.4.0 every minor goes through `vX.Y.Z-rc.N` first; the full procedure is
`docs/development/release.md` (ADR-0176). Differences from a final cut:

- Bump version to `X.Y.Z-rc.N` via `python3 -I scripts/prepare-release.py --write X.Y.Z-rc.N`
  (sets `meson.build` and `PELORUS_VERSION_STR`, keeps `PELORUS_VERSION_MAJOR/MINOR/PATCH`
  numbers `X`, `Y`, `Z`, updates `README.md` and `AGENTS.md` to `vX.Y.Z-rc.N`, and runs `--check`;
  then `praetorctl compile-context`).
- Changelog section `## [X.Y.Z-rc.N]`; the final `## [X.Y.Z]` lists the whole release.
- Before tagging, dispatch `Tester publish` from the default branch at the
  release commit and wait for it to go green (the candidate gate reads that run).
- The pre-tag guard (`bash scripts/release/tag-release.sh --sha <full sha> vX.Y.Z-rc.N`)
  refuses the tag when its shape is wrong, when `rc.(N-1)` does not exist, or
  when a leg of `scripts/release/candidate-legs.json` is red. The release is a
  prerelease and never `latest`; check `gh release view vX.Y.Z-rc.N --json isPrerelease`.
- From 0.4.0 on, the guard and the release build refuse the final `vX.Y.0`
  until the newest candidate is a published prerelease; its tag alone does not
  count.

## Rules

- SemVer. The interop ABI is append-only — a release that changes it bumps the
  minor and ships the conformance-fixture update (ADR-0103, ADR-0109).
- Never tag a red `master`. Never force-push a tag.
