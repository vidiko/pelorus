#!/usr/bin/env bash
#
# tag-release.sh — pre-tag release guard (ADR-0176).
#
# Refuse to tag a release candidate or final release before candidate legs
# are green, tag shape is valid, and meson.build version agrees. Refuse a
# tagger other than the one declared in release-tagger.json (ADR-0266).
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/$(basename "${BASH_SOURCE[0]}")"

SELF_TEST_TMP=""
# The self-test reaches this script through a path with a space, a link in its
# scratch directory.
readonly SPACED_SCRIPT="release checkout/scripts/release/tag-release.sh"
cleanup() {
    if [ -n "${SELF_TEST_TMP:-}" ] && [ -d "${SELF_TEST_TMP:-}" ]; then
        rm -rf "$SELF_TEST_TMP"
    fi
}
trap cleanup EXIT

usage() {
    cat <<'EOF'
Usage: tag-release.sh vX.Y.Z[-rc.N] [--sha SHA] [--repo OWNER/NAME] [--runs-file FILE]
                      [--dry-run | --push]
       tag-release.sh --self-test

Options:
  --sha SHA          Target commit SHA (default: origin/master after git fetch)
  --repo OWNER/NAME  GitHub repository (default: $GITHUB_REPOSITORY, else vidiko/pelorus);
                     origin must push to it and nowhere else
  --runs-file FILE   Path to workflow runs JSON file (skips git fetch)
  --dry-run          Print tag command without creating the tag
  --push             Push the tag, then read its tagger and verification back
                     from the forge
  --self-test        Run internal regression and planted-defect test suite
  -h, --help         Show this help message
EOF
}

# Git exports GIT_DIR, GIT_WORK_TREE, GIT_INDEX_FILE and related variables to
# hooks. Started from the pre-push `make verify-all`, the fixture `git init`,
# `config`, `commit` and `tag` calls below would follow them into the invoking
# repository (core.bare=true, a fixture identity, fixture commits on the pushed
# branch). Drop Git's own list of those variables, the same list
# check-build-config.py and Git's sample hooks unset, and use no user config.
isolate_from_invoking_repository() {
    local names name
    if ! names="$(git rev-parse --local-env-vars)"; then
        echo "tag-release: self-test isolation: git rev-parse --local-env-vars failed" >&2
        return 1
    fi
    for name in $names; do
        unset "$name"
    done
    export GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1
    export GIT_AUTHOR_NAME=self-test GIT_AUTHOR_EMAIL=self-test@pelorus.invalid
    # The tagger is the committer identity; the fixtures tag as the declared one.
    GIT_COMMITTER_NAME="$(declared_field name)" || return 1
    GIT_COMMITTER_EMAIL="$(declared_field email)" || return 1
    export GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL
}

declared_field() {
    python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))[sys.argv[2]])' \
        "$SCRIPT_DIR/release-tagger.json" "$1"
}

# The self-test runs the same push and read-back as a release, so no option or
# variable of this script swaps the forge. Only the programs git and gh start are
# stubs: ssh reaches the bare fixture instead of github.com, and gh shows a tag
# once that fixture holds it. No repository fixture/name is ours, so a run that
# missed the stubs would still find nothing to push to.
write_forge_stubs() {
    local tmp="$1" bin="$1/forge-bin"
    mkdir "$bin"
    cat >"$bin/ssh-stub" <<EOF
#!/bin/sh
[ "\$1" = git@github.com ] || exit 1
case "\$2" in
"git-receive-pack 'fixture/name.git'")
    git receive-pack "$tmp/origin.git" || exit 1
    [ ! -e "$tmp/lost-answer" ] || exit 1
    exit 0 ;;
"git-upload-pack 'fixture/name.git'")
    [ ! -e "$tmp/unreadable" ] || exit 1
    exec git upload-pack "$tmp/origin.git" ;;
esac
exit 1
EOF
    cat >"$bin/gh" <<EOF
#!/bin/sh
sha="\$(git --git-dir="$tmp/origin.git" rev-parse -q --verify refs/tags/v0.4.0-rc.1)" || exit 1
case "\$*" in
"api --hostname github.com repos/fixture/name/git/ref/tags/v0.4.0-rc.1")
    printf '{"object": {"type": "tag", "sha": "%s"}}' "\$sha" ;;
"api --hostname github.com repos/fixture/name/git/tags/\$sha") cat "$tmp/forge.json" ;;
*) exit 1 ;;
esac
EOF
    chmod +x "$bin/ssh-stub" "$bin/gh"
    export PATH="$bin:$PATH" GIT_SSH_COMMAND="'$bin/ssh-stub'" GIT_SSH_VARIANT=simple
}

# Origin is a bare fixture behind the stubs.
init_fixture_repo() {
    local repo="$1" bare="$2"
    mkdir -p "$repo"
    git -C "$repo" init -q
    git -C "$repo" config commit.gpgSign false
    git -C "$repo" config tag.gpgSign false

    cat <<'EOF' > "$repo/meson.build"
project(
  'pelorus',
  'c',
  version: '0.4.0-rc.1',
)
EOF
    git -C "$repo" add meson.build
    git -C "$repo" commit -q -m "rc.1 commit"

    cat <<'EOF' > "$repo/meson.build"
project(
  'pelorus',
  'c',
  version: '0.4.0',
)
EOF
    git -C "$repo" commit -q -am "mismatch commit"

    git init -q --bare "$bare"
    git -C "$repo" remote add origin git@github.com:fixture/name.git
}

write_fixture_runs() {
    local tmp="$1"
    local sha="$2"
    cat <<EOF > "$tmp/runs-green.json"
{"workflow_runs": [{"path": ".github/workflows/tester-publish.yml", "event": "workflow_dispatch", "head_sha": "$sha", "conclusion": "success", "created_at": "2026-10-15T12:00:00Z"}]}
EOF
    cat <<'EOF' > "$tmp/runs-missing.json"
{"workflow_runs": []}
EOF
    cat <<EOF > "$tmp/runs-red.json"
{"workflow_runs": [{"path": ".github/workflows/tester-publish.yml", "event": "workflow_dispatch", "head_sha": "$sha", "conclusion": "failure", "created_at": "2026-10-15T12:00:00Z"}]}
EOF
    cat <<EOF > "$tmp/runs-pr.json"
{"workflow_runs": [{"path": ".github/workflows/tester-publish.yml", "event": "pull_request", "head_sha": "$sha", "conclusion": "success", "created_at": "2026-10-15T12:00:00Z"}]}
EOF
}

run_planted_case() {
    local repo="$1"
    local name="$2"
    shift 2
    if (cd "$repo" && bash "$SCRIPT_PATH" "$@" >/dev/null 2>&1); then
        echo "self-test FAIL: $name was accepted (expected refusal)" >&2
        return 1
    fi
    echo "self-test PASS: $name refused as expected"
    return 0
}

run_green_case() {
    local repo="$1"
    local out="$2"
    shift 2
    if (cd "$repo" && bash "$SCRIPT_PATH" "$@" >"$out" 2>/dev/null); then
        if grep -q "git tag -s v0.4.0-rc.1" "$out"; then
            echo "self-test PASS: green case succeeded in --dry-run"
            return 0
        fi
        echo "self-test FAIL: green case missing tag command" >&2
    else
        echo "self-test FAIL: green case failed" >&2
    fi
    return 1
}

# Stands in for gpg, which the dev container image lacks (as it lacks
# ssh-keygen). The signature is the hash of the signed text, so a changed tag
# fails, and the key counts as known only while the file `trusted` exists.
write_signing_stub() {
    local dir="$1"
    cat <<'EOF' >"$dir/gpg-stub"
#!/bin/sh
dir="$(dirname "$0")"
verify=0
for arg in "$@"; do
    [ "$verify" = 1 ] && { verify=2; signature="$arg"; }
    [ "$arg" = --verify ] && verify=1
done
hash="$(sha256sum | cut -d' ' -f1)"
if [ "$verify" = 0 ]; then
    printf -- '-----BEGIN PGP SIGNATURE-----\n\n%s\n-----END PGP SIGNATURE-----\n' "$hash"
    printf '\n[GNUPG:] SIG_CREATED fixture\n' >&2
    exit 0
fi
echo '[GNUPG:] NEWSIG' # Git finds a result only after a first line
grep -qx "$hash" "$signature" || { echo '[GNUPG:] BADSIG 0 fixture'; exit 1; }
[ -e "$dir/trusted" ] || { echo '[GNUPG:] ERRSIG 0 0 0 0 0 9'; exit 2; }
echo '[GNUPG:] GOODSIG 0 fixture'
EOF
    chmod +x "$dir/gpg-stub"
    : >"$dir/trusted"
}

init_signing_fixture() {
    local tmp="$1" repo="$2"
    write_signing_stub "$tmp" || return 1
    git -C "$repo" config gpg.format openpgp
    git -C "$repo" config gpg.program "$tmp/gpg-stub"
    git -C "$repo" config user.signingKey fixture
}

write_forge_tag() {
    local file="$1" sha="$2" verified="$3"
    python3 -I - "$sha" "$verified" "$GIT_COMMITTER_NAME" "$GIT_COMMITTER_EMAIL" <<'EOF' >"$file"
import json
import sys

sha, verified, name, email = sys.argv[1:]
tag = {
    "tag": "v0.4.0-rc.1",
    "object": {"type": "commit", "sha": sha},
    "tagger": {"name": name, "email": email},
    "verification": {"verified": verified == "true", "reason": "fixture"},
}
json.dump(tag, sys.stdout)
EOF
}

# A declared name may hold any character JSON has to escape.
self_test_quoted_tagger() {
    local file="$1/forge-quoted.json" name='Ann "A\B" Example'
    GIT_COMMITTER_NAME="$name" write_forge_tag "$file" 0 true
    if ! python3 -I -c 'import json, sys
sys.exit(json.load(open(sys.argv[1]))["tagger"]["name"] != sys.argv[2])' "$file" "$name"; then
        echo "self-test FAIL: quoted tagger name" >&2
        return 1
    fi
    echo "self-test PASS: quoted tagger name kept"
}

# Fails unless the fixture tag exists locally and on origin as told (yes/no).
expect_tag_state() {
    local tmp="$1" name="$2" want_local="$3" want_origin="$4" local_state=no origin_state=no
    git -C "$tmp/repo" rev-parse -q --verify refs/tags/v0.4.0-rc.1 >/dev/null && local_state=yes
    git -C "$tmp/origin.git" rev-parse -q --verify refs/tags/v0.4.0-rc.1 >/dev/null && origin_state=yes
    if [ "$local_state/$origin_state" != "$want_local/$want_origin" ]; then
        echo "self-test FAIL: $name left tag local=$local_state origin=$origin_state" >&2
        return 1
    fi
}

# Runs the read-back command that the script printed after the given words, once
# without the tag on origin and once with it.
run_printed_read_back() {
    local repo="$1" out="$2" words="$3" name="$4" origin="$1/../origin.git" printed sha ok=1
    printed="$(sed -n "s/^.*$words//p" "$out")"
    sha="$(sed -n 's/^.* --sha \([0-9a-f]*\) .*$/\1/p' <<<"$printed")"
    if [ -z "$printed" ] || (cd "$repo" && bash -c "$printed") >/dev/null 2>&1; then ok=0; fi
    git --git-dir="$origin" fetch -q "$repo" "$sha" || ok=0
    git --git-dir="$origin" tag -a -m fixture v0.4.0-rc.1 "$sha" || ok=0
    (cd "$repo" && bash -c "$printed") >/dev/null 2>&1 || ok=0
    git --git-dir="$origin" update-ref -d refs/tags/v0.4.0-rc.1 || ok=0
    if [ "$ok" -eq 0 ]; then
        cat "$out" >&2
        echo "self-test FAIL: printed read-back command: $name" >&2
        return 1
    fi
    echo "self-test PASS: printed read-back command: $name"
}

# Without --push the script prints what is left to do.
self_test_printed_command() {
    local tmp="$1" repo="$1/repo" script="$1/$SPACED_SCRIPT" ok=1
    shift
    (cd "$repo" && bash "$script" "$@") >"$tmp/tag-only.out" 2>&1 || ok=0
    expect_tag_state "$tmp" "tag without a push" yes no || ok=0
    run_printed_read_back "$repo" "$tmp/tag-only.out" "Then run: " "tag without a push" || ok=0
    git -C "$repo" tag -d v0.4.0-rc.1 >/dev/null || ok=0
    [ "$ok" -eq 1 ]
}

# A failed push says nothing about origin, so the script has to look there: a
# refused tag goes, a stored one is read back, and an unreadable origin keeps it.
self_test_failed_push() {
    local tmp="$1" repo="$1/repo" script="$1/$SPACED_SCRIPT" hook="$1/origin.git/hooks/pre-receive" failures=0
    shift
    printf '#!/bin/sh\nexit 1\n' >"$hook"
    chmod +x "$hook"
    if (cd "$repo" && bash "$script" "$@") >"$tmp/refused-push.out" 2>&1; then
        echo "self-test FAIL: push refused by origin was accepted" >&2
        failures=$((failures + 1))
    fi
    run_printed_read_back "$repo" "$tmp/refused-push.out" "turns up there later: do not move it, run " \
        "push refused by origin" || failures=$((failures + 1))
    expect_tag_state "$tmp" "push refused by origin" no no || failures=$((failures + 1))

    printf '#!/bin/sh\n: >"%s"\nexit 1\n' "$tmp/unreadable" >"$hook"
    if (cd "$repo" && bash "$script" "$@" >"$tmp/failed-push.out" 2>&1) ||
        ! grep -qF 'git tag -d v0.4.0-rc.1' "$tmp/failed-push.out"; then
        echo "self-test FAIL: failed push with an unreadable origin" >&2
        failures=$((failures + 1))
    fi
    run_printed_read_back "$repo" "$tmp/failed-push.out" "origin holds it: do not move it, run " \
        "unreadable origin" || failures=$((failures + 1))
    expect_tag_state "$tmp" "failed push with an unreadable origin" yes no || failures=$((failures + 1))
    rm "$hook" "$tmp/unreadable"
    git -C "$repo" tag -d v0.4.0-rc.1 >/dev/null || failures=$((failures + 1))
    [ "$failures" -eq 0 ] || return 1
    echo "self-test PASS: failed push cleaned up or left with its recovery"
}

# Origin can store the tag although the push reports a failure. The read-back
# decides then, as after any other push.
self_test_lost_answer() {
    local tmp="$1" repo="$1/repo" sha="$2" failures=0
    shift 2
    : >"$tmp/lost-answer"
    write_forge_tag "$tmp/forge.json" "$sha" false
    run_planted_case "$repo" "stored tag of a failed push reads as unverified" "$@" || failures=$((failures + 1))
    drop_fixture_tag "$repo" || failures=$((failures + 1))
    write_forge_tag "$tmp/forge.json" "$sha" true
    if ! (cd "$repo" && bash "$SCRIPT_PATH" "$@" >"$tmp/lost-answer.out" 2>&1) ||
        ! grep -qF 'the push reported a failure' "$tmp/lost-answer.out"; then
        cat "$tmp/lost-answer.out" >&2
        echo "self-test FAIL: stored tag of a failed push was refused" >&2
        failures=$((failures + 1))
    fi
    expect_tag_state "$tmp" "stored tag of a failed push" yes yes || failures=$((failures + 1))
    rm "$tmp/lost-answer"
    drop_fixture_tag "$repo" || failures=$((failures + 1))
    [ "$failures" -eq 0 ] || return 1
    echo "self-test PASS: stored tag of a failed push read back"
}

# A tag of that name on origin that is not the local one is somebody else's.
self_test_foreign_tag() {
    local tmp="$1" repo="$1/repo" sha="$2" ok=1
    git -C "$repo" push -q origin "$sha:refs/tags/v0.4.0-rc.1"
    git -C "$repo" tag -a -m fixture v0.4.0-rc.1 "$sha"
    if (cd "$repo" && after_failed_push v0.4.0-rc.1 "$sha" fixture/name) >"$tmp/foreign.out" 2>&1; then ok=0; fi
    grep -qF 'origin holds another' "$tmp/foreign.out" || ok=0
    expect_tag_state "$tmp" "foreign tag on origin" no yes || ok=0
    git -C "$repo" push -q origin :refs/tags/v0.4.0-rc.1
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: foreign tag on origin after a failed push" >&2
        return 1
    fi
    echo "self-test PASS: foreign tag on origin is not read back as ours"
}

drop_fixture_tag() {
    git --git-dir="$1/../origin.git" update-ref -d refs/tags/v0.4.0-rc.1 && git -C "$1" tag -d v0.4.0-rc.1 >/dev/null
}

# Nothing may be tagged unless origin pushes to the named forge repository and
# nowhere else. A local repository never counts, not even the fixture itself.
self_test_refused_push() {
    local tmp="$1" repo="$1/repo" own=git@github.com:fixture/name.git failures=0
    shift
    run_planted_case "$repo" "push to another repository" "$@" --repo fixture/other || failures=$((failures + 1))
    git -C "$repo" remote set-url --push origin "$tmp/origin.git"
    run_planted_case "$repo" "push to a local repository" "$@" || failures=$((failures + 1))
    # The first URL is the right one. Nothing listens on the second.
    git -C "$repo" remote set-url --push origin "$own"
    git -C "$repo" remote set-url --push --add origin https://forge.invalid/a/b.git
    run_planted_case "$repo" "second push URL" "$@" || failures=$((failures + 1))
    git -C "$repo" config --unset-all remote.origin.pushurl
    expect_tag_state "$tmp" "refused push" no no || failures=$((failures + 1))
    [ "$failures" -eq 0 ]
}

# A tag that reaches the push destination after the checks stops the push. The
# signing program runs between the two, so the case plants the tag from there.
self_test_late_candidate() {
    local tmp="$1" repo="$1/repo" bare="$1/origin.git" ok=1 commit
    shift
    commit="$(git -C "$repo" rev-parse HEAD~1)"
    cat >"$tmp/late-stub" <<EOF
#!/bin/sh
git --git-dir="$bare" update-ref refs/tags/v0.4.0-rc.9 $commit
exec "$tmp/gpg-stub" "\$@"
EOF
    chmod +x "$tmp/late-stub"
    git -C "$repo" config gpg.program "$tmp/late-stub"
    run_planted_case "$repo" "candidate pushed during the run" "$@" || ok=0
    git -C "$bare" rev-parse -q --verify refs/tags/v0.4.0-rc.9 >/dev/null || ok=0
    expect_tag_state "$tmp" "candidate pushed during the run" no no || ok=0
    git -C "$bare" update-ref -d refs/tags/v0.4.0-rc.9
    printf '#!/bin/sh\n: >"%s"\nexec "%s" "$@"\n' "$tmp/unreadable" "$tmp/gpg-stub" >"$tmp/late-stub"
    run_planted_case "$repo" "tags unreadable right before the push" "$@" || ok=0
    expect_tag_state "$tmp" "tags unreadable right before the push" no no || ok=0
    rm "$tmp/unreadable"
    git -C "$repo" config gpg.program "$tmp/gpg-stub"
    [ "$ok" -eq 1 ]
}

# Only the push URLs count, and all of them. Reads the git configuration only.
self_test_destination() {
    local repo="$1/destination" name=vidiko/pelorus ok=1
    local good="https://github.com/$name.git"
    local other=https://github.com/fork/pelorus.git
    git init -q "$repo"
    git -C "$repo" remote add origin "$other"
    git -C "$repo" remote set-url --push origin "$good"
    (cd "$repo" && tag_identity destination --repo "$name") >/dev/null || ok=0
    git -C "$repo" remote set-url --push --add origin "$other"
    if (cd "$repo" && tag_identity destination --repo "$name") >/dev/null 2>&1; then ok=0; fi
    git -C "$repo" remote set-url --push --delete origin "$good"
    git -C "$repo" remote set-url origin "$good"
    if (cd "$repo" && tag_identity destination --repo "$name") >/dev/null 2>&1; then ok=0; fi
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: push destination of origin" >&2
        return 1
    fi
    echo "self-test PASS: every push URL of origin checked"
}

# Put a declaration into a new commit of the fixture and print the commit.
commit_declaration() {
    local repo="$1" email="$2" dir="$1/scripts/release"
    mkdir -p "$dir"
    python3 -I - "$SCRIPT_DIR/release-tagger.json" "$email" <<'EOF' >"$dir/release-tagger.json"
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    declared = json.load(handle)
if sys.argv[2]:
    declared["email"] = sys.argv[2]
json.dump(declared, sys.stdout)
EOF
    git -C "$repo" add scripts
    git -C "$repo" commit -q --allow-empty -m "declaration"
    git -C "$repo" rev-parse HEAD
}

# The release run reads the declaration of the tagged commit. The last case runs
# the whole script, and only the declaration can refuse it: the same commit
# without its own declaration is the green case.
self_test_declaration() {
    local tmp="$1" base="$2" repo="$1/declaration" same other bare ok=1
    git clone -q "$1/repo" "$repo" 2>/dev/null
    git -C "$repo" checkout -q --detach "$base"
    same="$(commit_declaration "$repo" "")" || ok=0
    other="$(commit_declaration "$repo" other@example.invalid)" || ok=0
    git -C "$repo" mv scripts/release/release-tagger.json scripts/release/check-tag-identity.py
    git -C "$repo" commit -q -m "check without declaration"
    bare="$(git -C "$repo" rev-parse HEAD)"
    (cd "$repo" && tag_identity declaration --sha "$base") >/dev/null || ok=0
    (cd "$repo" && tag_identity declaration --sha "$same") >/dev/null || ok=0
    if (cd "$repo" && tag_identity declaration --sha "$other") >/dev/null 2>&1; then ok=0; fi
    if (cd "$repo" && tag_identity declaration --sha "$bare") >/dev/null 2>&1; then ok=0; fi
    if (cd "$repo" && tag_identity declaration --sha missing) >/dev/null 2>&1; then ok=0; fi
    mkdir "$tmp/declaration-runs"
    write_fixture_runs "$tmp/declaration-runs" "$other"
    if (cd "$repo" && bash "$SCRIPT_PATH" v0.4.0-rc.1 --sha "$other" --dry-run \
        --runs-file "$tmp/declaration-runs/runs-green.json") >"$tmp/declaration.out" 2>&1; then ok=0; fi
    grep -qF 'its release run would refuse the tag' "$tmp/declaration.out" || ok=0
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: tagger declaration of the tagged commit" >&2
        return 1
    fi
    echo "self-test PASS: tagged commit with another declared tagger refused"
}

tag_is_free() {
    local tags
    tags="$(destination_tags)" && check_tag_exists "$1" "$tags"
}

# The search asks the repository that receives the push, not the fetch side,
# and a repository it cannot list is no proof that the tag is free.
self_test_tag_search() {
    local repo="$1/repo" push="$1/origin.git" fetch="$1/fetch.git" ok=1 own
    own="$(git -C "$repo" remote get-url origin)"
    git init -q --bare "$fetch"
    git -C "$repo" remote set-url origin "$fetch"
    git -C "$repo" remote set-url --push origin "$push"
    (cd "$repo" && tag_is_free v0.4.0-rc.1) || ok=0
    git -C "$repo" push -q origin "HEAD:refs/tags/v0.4.0-rc.1"
    if (cd "$repo" && tag_is_free v0.4.0-rc.1) 2>/dev/null; then ok=0; fi
    git -C "$repo" push -q origin :refs/tags/v0.4.0-rc.1
    git -C "$repo" remote set-url --push origin "$1/missing.git"
    if (cd "$repo" && tag_is_free v0.4.0-rc.1) 2>/dev/null; then ok=0; fi
    git -C "$repo" remote set-url --delete --push origin "$1/missing.git"
    # Pushes go to $push, but a search for that URL would be sent to $fetch.
    git -C "$repo" remote set-url origin alias:origin
    git -C "$repo" config "url.$push.pushInsteadOf" alias:origin
    (cd "$repo" && tag_is_free v0.4.0-rc.1) || ok=0
    git -C "$repo" config "url.$fetch.insteadOf" "$push"
    if (cd "$repo" && tag_is_free v0.4.0-rc.1) 2>/dev/null; then ok=0; fi
    git -C "$repo" config --remove-section "url.$fetch"
    git -C "$repo" config --remove-section "url.$push"
    git -C "$repo" remote set-url origin "$own"
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: search for an existing tag" >&2
        return 1
    fi
    echo "self-test PASS: existing tag searched at the push destination"
}

# Run the shape check as main does, with a stand-in for the forge.
shape_with_forge() {
    local repo="$1" bin="$2" tag="$3" tags
    (cd "$repo" && tags="$(destination_tags)" &&
        PATH="$bin:$PATH" check_tag_shape "$tag" fixture/name "$tags") 2>/dev/null
}

# A candidate tag whose release run was refused must not admit the final, and
# neither may a candidate tag that only the local checkout has.
self_test_published_candidate() {
    local repo="$1/published" bin="$1/gh-bin" ok=1
    local rc='{"tag_name": "v0.4.0-rc.1", "draft": false, "prerelease": true}'
    git clone -q "$1/repo" "$repo" 2>/dev/null
    git init -q --bare "$1/published.git"
    git -C "$repo" remote set-url --push origin "$1/published.git"
    git -C "$repo" tag v0.4.0-rc.1
    mkdir "$bin"
    cat >"$bin/gh" <<EOF
#!/bin/sh
[ "\$*" = "api --hostname github.com --paginate --slurp repos/fixture/name/releases?per_page=100" ] || exit 1
cat "$bin/releases.json"
EOF
    chmod +x "$bin/gh"
    printf '[[%s]]' "$rc" >"$bin/releases.json"
    if shape_with_forge "$repo" "$bin" v0.4.0; then ok=0; fi
    if shape_with_forge "$repo" "$bin" v0.4.0-rc.2; then ok=0; fi
    git -C "$repo" push -q origin v0.4.0-rc.1
    git -C "$repo" tag -d v0.4.0-rc.1 >/dev/null
    shape_with_forge "$repo" "$bin" v0.4.0 || ok=0
    shape_with_forge "$repo" "$bin" v0.4.0-rc.2 || ok=0
    printf '[[]]' >"$bin/releases.json"
    if shape_with_forge "$repo" "$bin" v0.4.0; then ok=0; fi
    rm "$bin/releases.json"
    if shape_with_forge "$repo" "$bin" v0.4.0; then ok=0; fi
    # v0.3.0 needs no candidate, so an unreadable list does not stop it.
    shape_with_forge "$repo" "$bin" v0.3.0 || ok=0
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: final release without a published candidate" >&2
        return 1
    fi
    echo "self-test PASS: final release needs a candidate published at the push destination"
}

# The commit to tag comes from a fresh origin/master, never from a stale one.
self_test_failed_fetch() {
    local repo="$1/fetch" want ok=1
    git clone -q "$1/repo" "$repo" 2>/dev/null
    want="$(git -C "$1/repo" rev-parse HEAD)"
    git -C "$repo" update-ref refs/remotes/origin/master "$want"
    [ "$(cd "$repo" && resolve_sha "" "" 2>/dev/null)" = "$want" ] || ok=0
    git -C "$repo" remote set-url origin "$1/no-such-repository"
    if (cd "$repo" && resolve_sha "" "") >/dev/null 2>&1; then ok=0; fi
    if [ "$ok" -eq 0 ]; then
        echo "self-test FAIL: failed fetch before the tag" >&2
        return 1
    fi
    echo "self-test PASS: a failed fetch stops the search for the commit"
}

self_test_identity() {
    local tmp="$1" sha="$2" repo="$1/repo" failures=0
    local -a args=(v0.4.0-rc.1 --sha "$sha" --runs-file "$tmp/runs-green.json" --repo fixture/name --push)
    init_signing_fixture "$tmp" "$repo" || return 1
    write_forge_tag "$tmp/forge.json" "$sha" true
    self_test_destination "$tmp" || failures=$((failures + 1))
    self_test_tag_search "$tmp" || failures=$((failures + 1))
    self_test_quoted_tagger "$tmp" || failures=$((failures + 1))

    GIT_COMMITTER_NAME=scratch GIT_COMMITTER_EMAIL=scratch@example.invalid \
        run_planted_case "$repo" "wrong tagger" "${args[@]}" || failures=$((failures + 1))
    expect_tag_state "$tmp" "wrong tagger" no no || failures=$((failures + 1))
    GIT_COMMITTER_NAME=scratch GIT_COMMITTER_EMAIL=scratch@example.invalid \
        run_planted_case "$repo" "wrong tagger in --dry-run" "${args[@]:0:7}" --dry-run || failures=$((failures + 1))

    rm "$tmp/trusted"
    run_planted_case "$repo" "signature of an unknown key" "${args[@]}" || failures=$((failures + 1))
    expect_tag_state "$tmp" "signature of an unknown key" no no || failures=$((failures + 1))
    : >"$tmp/trusted"

    write_forge_tag "$tmp/forge.json" "$sha" false
    run_planted_case "$repo" "tag the forge reads as unverified" "${args[@]}" || failures=$((failures + 1))
    expect_tag_state "$tmp" "tag the forge reads as unverified" yes yes || failures=$((failures + 1))
    drop_fixture_tag "$repo" || failures=$((failures + 1))
    write_forge_tag "$tmp/forge.json" "$sha" true

    ln -s "$SCRIPT_DIR/../.." "$tmp/${SPACED_SCRIPT%%/*}" || return 1
    self_test_printed_command "$tmp" "${args[@]:0:7}" || failures=$((failures + 1))
    self_test_refused_push "$tmp" "${args[@]}" || failures=$((failures + 1))
    self_test_late_candidate "$tmp" "${args[@]}" || failures=$((failures + 1))
    self_test_failed_push "$tmp" "${args[@]}" || failures=$((failures + 1))
    self_test_lost_answer "$tmp" "$sha" "${args[@]}" || failures=$((failures + 1))
    self_test_foreign_tag "$tmp" "$sha" || failures=$((failures + 1))

    if (cd "$repo" && bash "$SCRIPT_PATH" "${args[@]}" >"$tmp/push.out" 2>&1); then
        echo "self-test PASS: declared tagger tagged and pushed"
    else
        cat "$tmp/push.out" >&2
        echo "self-test FAIL: declared tagger was refused" >&2
        failures=$((failures + 1))
    fi
    expect_tag_state "$tmp" "declared tagger" yes yes || failures=$((failures + 1))
    [ "$failures" -eq 0 ]
}

self_test() {
    isolate_from_invoking_repository || return 1
    SELF_TEST_TMP="$(mktemp -d)"
    local tmp="$SELF_TEST_TMP"
    local repo="$tmp/repo"
    write_forge_stubs "$tmp"
    init_fixture_repo "$repo" "$tmp/origin.git"

    local commit_rc1 commit_mismatch failures=0
    commit_rc1="$(git -C "$repo" rev-parse HEAD~1)"
    commit_mismatch="$(git -C "$repo" rev-parse HEAD)"
    write_fixture_runs "$tmp" "$commit_rc1"

    run_planted_case "$repo" "missing tester run" v0.4.0-rc.1 --sha "$commit_rc1" --runs-file "$tmp/runs-missing.json" --dry-run || failures=$((failures + 1))
    run_planted_case "$repo" "red tester run" v0.4.0-rc.1 --sha "$commit_rc1" --runs-file "$tmp/runs-red.json" --dry-run || failures=$((failures + 1))
    run_planted_case "$repo" "pull_request-only run" v0.4.0-rc.1 --sha "$commit_rc1" --runs-file "$tmp/runs-pr.json" --dry-run || failures=$((failures + 1))
    run_planted_case "$repo" "version mismatch" v0.4.0-rc.1 --sha "$commit_mismatch" --runs-file "$tmp/runs-green.json" --dry-run || failures=$((failures + 1))
    run_planted_case "$repo" "bad shape" v0.4.0-beta.1 --sha "$commit_rc1" --runs-file "$tmp/runs-green.json" --dry-run || failures=$((failures + 1))

    git -C "$repo" tag v0.4.0-rc.1 "$commit_rc1"
    run_planted_case "$repo" "existing tag" v0.4.0-rc.1 --sha "$commit_rc1" --runs-file "$tmp/runs-green.json" --dry-run || failures=$((failures + 1))
    git -C "$repo" tag -d v0.4.0-rc.1 >/dev/null

    run_green_case "$repo" "$tmp/green.out" v0.4.0-rc.1 --sha "$commit_rc1" --runs-file "$tmp/runs-green.json" --dry-run || failures=$((failures + 1))

    self_test_declaration "$tmp" "$commit_rc1" || failures=$((failures + 1))
    self_test_published_candidate "$tmp" || failures=$((failures + 1))
    self_test_failed_fetch "$tmp" || failures=$((failures + 1))
    self_test_identity "$tmp" "$commit_rc1" || failures=$((failures + 1))

    if [ "$failures" -ne 0 ]; then
        echo "tag-release: self-test FAILED ($failures failure(s))" >&2
        return 1
    fi
    echo "tag-release: self-test passed (28 cases)"
}

resolve_sha() {
    local target_sha="$1"
    local runs_file="$2"
    if [ -z "$target_sha" ]; then
        if [ -z "$runs_file" ]; then
            git fetch origin || return 1
        fi
        git rev-parse origin/master
    else
        git rev-parse "$target_sha"
    fi
}

# The release build judges a tag by the tags of the repository that receives the
# push, so this script does too: local tags can be stale, and origin may fetch
# from another repository.
destination_refs() {
    local url
    if ! url="$(git remote get-url --push origin)"; then
        echo "error: origin has no push destination to read the tags from" >&2
        return 1
    fi
    # Given a URL, ls-remote applies url.*.insteadOf to it once more.
    if [ "$(git ls-remote --get-url "$url")" != "$url" ]; then
        # The URL may hold a credential, so it is not printed.
        echo "error: an insteadOf rule sends the tag search away from origin's push destination; remove the rule" >&2
        return 1
    fi
    if ! git ls-remote --tags --refs "$url"; then
        echo "error: cannot list the tags of origin's push destination" >&2
        return 1
    fi
}

destination_tags() {
    local listing
    listing="$(destination_refs)" || return 1
    cut -d/ -f3- <<<"$listing"
}

# Only a final vX.Y.0 can need a published candidate, so only that asks the forge.
# Which versions do need one is the rule of verify-release.py: without the list
# it refuses those and accepts the others.
check_tag_shape() {
    local tag="$1" repo="$2" tags="$3" releases
    local -a args=(tag "$tag")
    if [[ "$tag" =~ ^v[0-9]+\.[0-9]+\.0$ ]]; then
        if releases="$(gh api --hostname github.com --paginate --slurp "repos/$repo/releases?per_page=100")"; then
            args+=(--releases-file /dev/stdin)
        else
            echo "warning: cannot list the releases of $repo" >&2
        fi
    fi
    if ! python3 -I "$SCRIPT_DIR/verify-release.py" "${args[@]}" --tags-file <(printf '%s\n' "$tags") \
        <<<"${releases:-}" >/dev/null; then
        echo "error: tag '$tag' failed verification" >&2
        return 1
    fi
}

check_tag_exists() {
    local tag="$1" tags="$2"
    if git rev-parse --verify --quiet "refs/tags/$tag" >/dev/null; then
        echo "error: tag '$tag' already exists locally" >&2
        return 1
    fi
    if grep -qxF -- "$tag" <<<"$tags"; then
        echo "error: tag '$tag' already exists on origin" >&2
        return 1
    fi
}

check_meson_version() {
    local sha="$1"
    local tag="$2"
    local content version expected="${tag#v}"
    if ! content="$(git show "$sha:meson.build" 2>/dev/null)"; then
        echo "error: could not read meson.build at commit $sha" >&2
        return 1
    fi
    version="$(printf '%s\n' "$content" | sed -n "s/^[[:space:]]*version:[[:space:]]*['\"]\([^'\"]*\)['\"].*$/\1/p")"
    if [ -z "$version" ]; then
        echo "error: could not extract version from meson.build at commit $sha" >&2
        return 1
    fi
    if [ "$version" != "$expected" ]; then
        echo "error: meson.build version at $sha is '$version', expected '$expected'" >&2
        return 1
    fi
}

check_candidate_legs() {
    local sha="$1"
    local repo="$2"
    local runs_file="$3"
    local ok=0
    if [ -n "$runs_file" ]; then
        if python3 -I "$SCRIPT_DIR/check-candidate-legs.py" --sha "$sha" --runs-file "$runs_file"; then
            ok=1
        fi
    else
        if python3 -I "$SCRIPT_DIR/check-candidate-legs.py" --sha "$sha" --repo "$repo"; then
            ok=1
        fi
    fi
    if [ "$ok" -eq 0 ]; then
        echo "hint: dispatch Tester publish (docs/development/release.md step 3)" >&2
        return 1
    fi
}

tag_identity() {
    python3 -I "$SCRIPT_DIR/check-tag-identity.py" "$@"
}

# The command that reads a pushed tag back, ready to paste: the path of the
# checkout may hold a space.
read_back_command() {
    printf 'python3 -I %q forge %q --sha %q --repo %q' "$SCRIPT_DIR/check-tag-identity.py" "$@"
}

emit_tag() {
    local tag="$1"
    local sha="$2"
    local dry_run="$3"
    local tag_msg="Pelorus ${tag#v}"
    tag_identity config || return 1
    if [ "$dry_run" -eq 1 ]; then
        echo "git tag -s $tag $sha -m \"$tag_msg\""
        echo "git push origin $tag"
    else
        git tag -s "$tag" "$sha" -m "$tag_msg"
        # The tag has not left this clone, so a bad one can still go.
        if ! tag_identity object "$tag"; then
            git tag -d "$tag"
            return 1
        fi
        echo "Created tag $tag pointing to $sha"
    fi
}

# Origin can store a tag although git reports a failed push, for example when the
# connection breaks before the answer. Succeeds when origin holds this very tag.
after_failed_push() {
    local tag="$1" sha="$2" repo="$3" now object
    object="$(git rev-parse "refs/tags/$tag")" || return 1
    if ! now="$(destination_refs)"; then
        echo "error: the push failed and origin cannot be read. Look for '$tag' there before anything else:" >&2
        echo "  origin holds it: do not move it, run $(read_back_command "$tag" "$sha" "$repo")" >&2
        echo "  origin does not hold it: run git tag -d $tag, then this script again" >&2
        return 1
    fi
    if ! grep -qxF -- "$object"$'\t'"refs/tags/$tag" <<<"$now"; then
        if cut -f2 <<<"$now" | grep -xF -- "refs/tags/$tag" >/dev/null; then
            echo "error: the push failed and origin holds another '$tag'; do not move it, find out who pushed it" >&2
        else
            echo "error: the push failed and origin does not hold '$tag'; fix the cause, then run this script again" >&2
            echo "  if '$tag' turns up there later: do not move it, run $(read_back_command "$tag" "$sha" "$repo")" >&2
        fi
        git tag -d "$tag"
        return 1
    fi
    echo "warning: the push reported a failure, but origin holds '$tag'; reading it back" >&2
}

# The checks read the tags once. A candidate pushed since then would leave a
# refused final tag in public; the release build stays the backstop for one that
# arrives during the push itself.
push_tag() {
    local tag="$1" sha="$2" repo="$3" checked="$4" now
    if ! now="$(destination_tags)" || [ "$now" != "$checked" ]; then
        echo "error: the tags of origin's push destination changed or cannot be read; run this script again" >&2
        git tag -d "$tag"
        return 1
    fi
    if ! git push origin "refs/tags/$tag"; then
        after_failed_push "$tag" "$sha" "$repo" || return 1
    fi
    if ! tag_identity forge "$tag" --sha "$sha" --repo "$repo"; then
        echo "error: the pushed tag '$tag' is not verified; stop its release run, do not move the tag" >&2
        return 1
    fi
}

main() {
    local tag="" sha="" repo="${GITHUB_REPOSITORY:-vidiko/pelorus}" runs_file="" tags dry_run=0 self_test_mode=0
    local push=0

    while [ $# -gt 0 ]; do
        case "$1" in
            --self-test) self_test_mode=1; shift ;;
            --sha) [ $# -ge 2 ] || { echo "error: --sha requires an argument" >&2; exit 2; }; sha="$2"; shift 2 ;;
            --repo) [ $# -ge 2 ] || { echo "error: --repo requires an argument" >&2; exit 2; }; repo="$2"; shift 2 ;;
            --runs-file) [ $# -ge 2 ] || { echo "error: --runs-file requires an argument" >&2; exit 2; }; runs_file="$2"; shift 2 ;;
            --dry-run) dry_run=1; shift ;;
            --push) push=1; shift ;;
            -h|--help) usage; exit 0 ;;
            -*) echo "error: unknown option: $1" >&2; usage >&2; exit 2 ;;
            *)
                if [ -z "$tag" ]; then tag="$1"; shift; else
                    echo "error: unexpected extra positional argument: $1" >&2; usage >&2; exit 2
                fi
                ;;
        esac
    done

    [ "$self_test_mode" -eq 1 ] && { self_test; return $?; }
    [ -z "$tag" ] && { echo "error: missing required tag argument" >&2; usage >&2; exit 2; }
    [ "$dry_run$push" = 11 ] && { echo "error: --dry-run and --push exclude each other" >&2; exit 2; }

    sha="$(resolve_sha "$sha" "$runs_file")"
    tags="$(destination_tags)"
    check_tag_shape "$tag" "$repo" "$tags"
    check_tag_exists "$tag" "$tags"
    check_meson_version "$sha" "$tag"
    check_candidate_legs "$sha" "$repo" "$runs_file"
    # The read-back proves nothing about a tag that went to another repository.
    if [ "$dry_run" -eq 0 ]; then
        tag_identity destination --repo "$repo"
    fi
    tag_identity declaration --sha "$sha"
    emit_tag "$tag" "$sha" "$dry_run"
    if [ "$push" -eq 1 ]; then
        push_tag "$tag" "$sha" "$repo" "$tags"
    elif [ "$dry_run" -eq 0 ]; then
        echo "Push it with: git push origin refs/tags/$tag"
        echo "Then run: $(read_back_command "$tag" "$sha" "$repo")"
    fi
}

main "$@"
