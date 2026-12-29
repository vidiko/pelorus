#!/usr/bin/env bash
#
# fetch-corpus.sh — materialize the pinned benchmark corpus as raw YUV.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Reads scripts/bench/corpus.lock, downloads each pinned clip (cached + sha256
# verified), and extracts its pinned segment to raw YUV at the pinned
# resolution/format. Output: <corpus-dir>/<name>.yuv (+ a .meta with dims).
# Makes the bench reproducible from a pinned source on any machine.
#
# Lock rows use name | url | sha256 | seek | scale | pixfmt | frames | fps | licence.
# For large sources, append #bytes=N-M to an HTTP URL to fetch and hash just
# those M-N+1 bytes (both endpoints inclusive). Other URLs fetch the whole file.
# WxH scales to that size. WxH+X+Y crops at native resolution from offset X,Y.
# A crop row is converted to pixfmt first. A crop outside the frame or off the
# chroma grid of pixfmt fails the extraction.
# Dimensions are positive. Offsets and byte positions may be zero. All use
# decimal integers of at most 18 digits without leading zeros. Generated
# lavfi:gradients clips take a WxH size only, with no byte range.
#
#   FFMPEG=/path/to/ffmpeg CORPUS=.bench-corpus ./fetch-corpus.sh [name...]
#   CORPUS_LOCK=<file> overrides the pin list.
#   CURL_MAX_TIME=<seconds, default 600> sets the per-attempt deadline.
#   CURL_STALL_TIME=<seconds, default 30> sets seconds without progress before abort.
#   CURL_RETRY_WINDOW=<seconds, default 2 * CURL_MAX_TIME> sets the retry window.
#   An attempt that receives nothing for CURL_STALL_TIME seconds is aborted and retried;
#   no new retry starts once CURL_RETRY_WINDOW has passed, but curl checks that before
#   its backoff sleep (1, 2, 4 ... s), so the worst case per file is about
#   CURL_RETRY_WINDOW + 32 s + CURL_MAX_TIME.
#   CORPUS_CATEGORIES=<file> overrides the category list (default: scripts/bench/corpus.categories).
#   --check-categories verifies category coverage against the lock and exits without downloading.
#   A category whose clips column reads 'parked #<issue>' has no set by recorded decision: it
#   prints PARKED and does not fail the check.
set -euo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
FFMPEG="${FFMPEG:-ffmpeg}"
CORPUS="${CORPUS:-$ROOT/.bench-corpus}"
LOCK="${CORPUS_LOCK:-$HERE/corpus.lock}"
CATEGORIES="${CORPUS_CATEGORIES:-$HERE/corpus.categories}"
# Per-attempt transfer deadline in seconds for whole files and byte ranges.
CURL_MAX_TIME="${CURL_MAX_TIME:-600}"
[[ "$CURL_MAX_TIME" =~ ^[1-9][0-9]*$ ]] || {
    echo "fetch-corpus: CURL_MAX_TIME must be a positive decimal integer: $CURL_MAX_TIME" >&2
    exit 1
}

CURL_STALL_TIME="${CURL_STALL_TIME:-30}"
[[ "$CURL_STALL_TIME" =~ ^[1-9][0-9]*$ ]] || {
    echo "fetch-corpus: CURL_STALL_TIME must be a positive decimal integer: $CURL_STALL_TIME" >&2
    exit 1
}

CURL_RETRY_WINDOW="${CURL_RETRY_WINDOW:-$((2 * CURL_MAX_TIME))}"
[[ "$CURL_RETRY_WINDOW" =~ ^[1-9][0-9]*$ ]] || {
    echo "fetch-corpus: CURL_RETRY_WINDOW must be a positive decimal integer: $CURL_RETRY_WINDOW" >&2
    exit 1
}

# Print each non-comment row of the categories file as trimmed cat|clips|used_by.
category_rows() {
    local cat clips used_by
    while IFS='|' read -r cat clips used_by; do
        case "$(printf '%s' "$cat" | tr -d '[:space:]')" in ''|\#*) continue;; esac
        printf '%s|%s|%s\n' "$(echo "$cat" | xargs)" "$(echo "$clips" | xargs)" \
            "$(echo "$used_by" | xargs)"
    done < "$CATEGORIES"
}

if [ "${1:-}" = "--check-categories" ]; then
    [ -f "$CATEGORIES" ] || { echo "  CATEGORIES FILE NOT FOUND: $CATEGORIES" >&2; exit 1; }
    lock_clips=()
    if [ -f "$LOCK" ]; then
        while IFS='|' read -r lname _; do
            case "$(printf '%s' "$lname" | tr -d '[:space:]')" in ''|\#*) continue;; esac
            lname="$(echo "$lname" | xargs)"
            lock_clips+=("$lname")
        done < "$LOCK"
    fi

    missing=0
    invalid_clips=0
    while IFS='|' read -r cat clips used_by; do
        if [ -z "$clips" ]; then
            echo "  MISSING $cat: no pinned set (used by $used_by)"
            missing=1
        elif [[ "$clips" =~ ^parked\ \#[0-9]+$ ]]; then
            echo "  PARKED $cat: no pinned set, ${clips#parked } (used by $used_by)"
        else
            IFS=',' read -r -a clip_list <<< "$clips"
            for c in "${clip_list[@]}"; do
                c="$(echo "$c" | xargs)"
                [ -n "$c" ] || continue
                found=0
                for lc in "${lock_clips[@]}"; do
                    if [ "$lc" = "$c" ]; then
                        found=1
                        break
                    fi
                done
                if [ "$found" -eq 0 ]; then
                    echo "  UNKNOWN CLIP: $c in category $cat (not found in $LOCK)" >&2
                    invalid_clips=1
                fi
            done
            echo "  $cat: $clips"
        fi
    done < <(category_rows)

    if [ "$missing" -ne 0 ] || [ "$invalid_clips" -ne 0 ]; then
        exit 1
    fi
    exit 0
fi

mkdir -p "$CORPUS"

want=("$@")
want_clip() { [ ${#want[@]} -eq 0 ] && return 0; for w in "${want[@]}"; do [ "$w" = "$1" ] && return 0; done; return 1; }

# Limit arithmetic to decimal values that fit even after the inclusive +1.
positive='[1-9][0-9]{0,17}'
offset="(0|$positive)"
range_re="^bytes=$offset-$offset$"
geometry_re="^($positive)x($positive)([+]${offset}[+]${offset})?$"

valid_size() {
    [[ -z "$2" || "$(stat -Lc%s "$1")" == "$2" ]]
}

download() {
    local url=$1 dest=$2 range=$3 size=$4 status
    local -a options=()
    if [[ -n "$range" ]]; then
        # Bound ignored ranges during transfer. Even a matching length can be a 200.
        options=(--range "$range" --max-filesize "$size" --write-out '%{response_code}')
    fi
    # 6 retries with exponential backoff absorb transient release-asset 504s (run 42044634889).
    # Stall detection retries hung transfers before the retry window expires (run 42464703696).
    status="$(curl --fail --show-error --silent --location \
        --connect-timeout "$CURL_STALL_TIME" --speed-time "$CURL_STALL_TIME" \
        --max-time "$CURL_MAX_TIME" --retry 6 --retry-max-time "$CURL_RETRY_WINDOW" \
        ${options[@]+"${options[@]}"} --output "$dest" -- "$url")" || return 1
    [[ -z "$range" || "$status" == 206 ]] && valid_size "$dest" "$size"
}

while IFS='|' read -r name url sha seek scale pixfmt frames fps licence; do
    # Skip blanks/comments BEFORE xargs: xargs treats quotes as syntax and dies on
    # an apostrophe in a comment ("unmatched single quote"), which made a prose
    # comment in corpus.lock able to break the whole fetch.
    case "$(printf '%s' "$name" | tr -d '[:space:]')" in ''|\#*) continue;; esac
    name="$(echo "$name" | xargs)"
    want_clip "$name" || continue
    # Trim padding without letting xargs consume quotes or escapes before validation.
    read -r url <<< "$url"
    read -r scale <<< "$scale"
    sha="$(echo "$sha" | xargs)"; seek="$(echo "$seek" | xargs)"
    pixfmt="$(echo "$pixfmt" | xargs)"
    frames="$(echo "$frames" | xargs)"; fps="$(echo "$fps" | xargs)"; licence="$(echo "${licence:-}" | xargs)"
    # Allow-list: every set names its licence, and only licences that permit
    # local measurement are pinned (ADR-0228). Checked before any download.
    case "$licence" in
        CC-BY-3.0|CC-BY-4.0|CC-BY-SA-4.0|CC-BY-NC-ND-4.0|no-copyright|generated) ;;
        '') echo "  NO LICENCE PINNED: $name (corpus.lock needs a licence column)" >&2; exit 1;;
        *) echo "  UNKNOWN LICENCE: $name ($licence)" >&2; exit 1;;
    esac
    range=""
    range_size=""
    if [[ "$url" == *'#'* ]]; then
        fragment="${url#*#}"
        url="${url%%#*}"
        if [[ "$url" == lavfi:gradients || ! "$fragment" =~ $range_re ]] ||
            (( BASH_REMATCH[1] > BASH_REMATCH[2] )); then
            echo "  BAD RANGE: $name (#$fragment)" >&2
            exit 1
        fi
        range="${fragment#bytes=}"
        range_size=$((BASH_REMATCH[2] - BASH_REMATCH[1] + 1))
    fi
    if [[ ! "$scale" =~ $geometry_re || ( "$url" == lavfi:gradients && "$scale" == *+* ) ]]; then
        echo "  BAD GEOMETRY: $name ($scale)" >&2
        exit 1
    fi
    w="${BASH_REMATCH[1]}"; h="${BASH_REMATCH[2]}"
    if [[ -n "${BASH_REMATCH[3]:-}" ]]; then
        x="${BASH_REMATCH[4]}"; y="${BASH_REMATCH[5]}"
        # ffmpeg moves a crop that leaves the frame and rounds one off the chroma
        # grid, both without an error. Size -1 makes it refuse them instead.
        # The leading format fixes the order: without it ffmpeg converts before
        # the crop only when the row has a seek, and the grid depends on that.
        # The trailing format is for packed formats such as yuyv422: crop cannot
        # take them, so ffmpeg crops another layout and would write that one.
        filter="format=$pixfmt,crop='if(gte(iw,$x+$w)*not(mod($x,hsub))*not(mod($w,hsub)),$w,-1)'"
        filter+=":'if(gte(ih,$y+$h)*not(mod($y,vsub))*not(mod($h,vsub)),$h,-1)':$x:$y,format=$pixfmt"
    else
        filter="scale=$w:$h:flags=bicubic,format=$pixfmt"
    fi
    yuv="$CORPUS/$name.yuv"

    echo "== $name (${scale} ${pixfmt} ${frames}f@${fps}, ${licence}; local measurement only, never redistributed) =="
    if [ "$url" = "lavfi:gradients" ]; then
        # Synthetic dark gradient (banding torture). gradients draws a random
        # pattern unless seeded (its seed defaults to -1), so the seed is fixed
        # and the generated bytes are checked against the pinned sha256: two
        # bench runs, or two candidates, must see the same clip.
        [ "$sha" != "-" ] || { echo "  NO SHA PINNED: $name (lavfi:gradients requires pinned sha256)" >&2; exit 1; }
        tmp_yuv="$(mktemp "$yuv.XXXXXX.part")"
        if ! "$FFMPEG" -hide_banner -loglevel error -y \
            -f lavfi -i "gradients=size=${scale}:x0=0:y0=0:x1=0:y1=${h}:c0=0x060608:c1=0x2a3038:nb_colors=2:rate=${fps}:seed=1" \
            -vf "format=${pixfmt}" -frames:v "$frames" -f rawvideo "$tmp_yuv"; then
            rm -f -- "$tmp_yuv"
            echo "  GENERATION FAILED: $name (ffmpeg lavfi failed)" >&2
            exit 1
        fi
        got="$(sha256sum "$tmp_yuv" | cut -d' ' -f1)"
        if [ "$got" != "$sha" ]; then
            rm -f -- "$tmp_yuv"
            echo "  SHA MISMATCH: $name (got $got want $sha)" >&2
            exit 1
        fi
        mv -- "$tmp_yuv" "$yuv"
        echo "  sha256 OK (generated)"
    else
        local_dl="$CORPUS/$(basename "$url")${range:+.$range}"
        if [ ! -f "$local_dl" ] || ! valid_size "$local_dl" "$range_size" ||
            [ "$(sha256sum "$local_dl" | cut -d' ' -f1)" != "$sha" ]; then
            echo "  downloading $url"
            # Download to a temporary name, verify, then publish: a failed or
            # corrupt transfer must never leave a file where the corpus belongs.
            # --fail turns an HTTP error into a non-zero exit instead of saving
            # the error page; --max-time bounds every attempt (HISS-02).
            tmp_dl="$(mktemp "$local_dl.XXXXXX.part")"
            if ! download "$url" "$tmp_dl" "$range" "$range_size"; then
                rm -f -- "$tmp_dl"
                echo "  DOWNLOAD FAILED: $name ($url)" >&2
                exit 1
            fi
            got="$(sha256sum "$tmp_dl" | cut -d' ' -f1)"
            if [ "$got" != "$sha" ]; then
                rm -f -- "$tmp_dl"
                echo "  SHA MISMATCH: $name (got $got want $sha)" >&2
                exit 1
            fi
            mv -- "$tmp_dl" "$local_dl"
        fi
        got="$(sha256sum "$local_dl" | cut -d' ' -f1)"
        [ "$got" = "$sha" ] || { echo "  SHA MISMATCH: $name (got $got want $sha)" >&2; exit 1; }
        echo "  sha256 OK; extracting pinned segment $seek -> $yuv"
        # shellcheck disable=SC2086
        if ! "$FFMPEG" -hide_banner -loglevel error -y $seek -i "$local_dl" \
            -vf "$filter" \
            -frames:v "$frames" -an -f rawvideo "$yuv"; then
            rm -f -- "$yuv"
            echo "  EXTRACT FAILED: $name (ffmpeg extraction failed, geometry $scale)" >&2
            exit 1
        fi
    fi
    printf 'width=%s\nheight=%s\npixfmt=%s\nframes=%s\nfps=%s\n' \
        "$w" "$h" "$pixfmt" "$frames" "$fps" > "$CORPUS/$name.meta"
    echo "  ready: $yuv ($(stat -c%s "$yuv") bytes)"
done < "$LOCK"

if [ ${#want[@]} -eq 0 ] && [ -f "$CATEGORIES" ]; then
    while IFS='|' read -r cat clips used_by; do
        if [ -z "$clips" ]; then
            echo "  MISSING $cat: no pinned set (used by $used_by)" >&2
        elif [[ "$clips" =~ ^parked\ \#[0-9]+$ ]]; then
            echo "  PARKED $cat: no pinned set, ${clips#parked } (used by $used_by)" >&2
        fi
    done < <(category_rows)
fi
