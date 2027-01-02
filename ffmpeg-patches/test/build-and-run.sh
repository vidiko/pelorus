#!/usr/bin/env bash
#
# build-and-run.sh — build this Pelorus tree, replay the shared FFmpeg fix series
# and then its complete patch stack on the configured immutable FFmpeg commit,
# link ffmpeg, and verify registration.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# Requires: an explicit local FFmpeg checkout, a Vulkan loader + headers, a
# `glslc` SPIR-V compiler, and what scripts/fetch-ffmpeg-series.sh needs to
# fetch and verify the shared series (network, cosign, an authenticated gh;
# ADR-0185). libpelorus is built, tested, and installed privately
# here. Optional encoder SDKs are enabled when their pkg-config packages are
# available so the cumulative link covers QSV, libaom, SVT-AV1, and NVENC.
#
# Env:
#   FFMPEG_REPO  path to a FFmpeg git checkout      (required)
#   WORKTREE     new path for the FFmpeg worktree   (optional)
#   JOBS         parallel build jobs                (default nproc)
#   KEEP_DIR     absolute path of a new directory that receives the linked
#                ffmpeg and libpelorus after every check passed; on Linux
#                receives ffmpeg, vulkan-export-contract and
#                lib/libpelorus.so* (run with LD_LIBRARY_PATH=$KEEP_DIR/lib;
#                VULKAN_DEVICE picks the test's device); on Windows receives ffmpeg.exe
#                and the libpelorus DLL in $KEEP_DIR (optional)
#   EXPORT_CONTRACT_SKIP  fixed text the Vulkan export contract test's SKIP
#                line must contain for its skip (exit 77) to pass, e.g. "no
#                Vulkan device"; unset, a skip fails the replay (optional,
#                ADR-0189)
#   NVENC_SMOKE_SKIP  fixed text the NVENC smoke's SKIP line must contain for
#                its skip (exit 77) to pass, e.g. "Cannot load libcuda.so.1"
#                on a host without an NVIDIA driver; unset, a skip fails the
#                replay (optional, ADR-0189)
#   NVENC_HOP_SMOKE_SKIP  fixed text the NVENC CUDA-hop smoke's SKIP line must
#                contain for its skip (exit 77) to pass, e.g.
#                "no usable CUDA or Vulkan device"; unset, a skip fails the
#                replay (optional, ADR-0189, ADR-0191)
#   DOC_RECIPES_SKIP  fixed text the doc recipes smoke's SKIP line must
#                contain for its skip (exit 77) to pass, e.g.
#                "no recipe device"; unset, a skip fails the
#                replay (optional, ADR-0189, ADR-0240)
#   MC_GAIN_SKIP  fixed text the mc subgroup gain smoke's SKIP line must
#                contain for its skip (exit 77) to pass, e.g.
#                "no guarded device"; unset, a skip fails the
#                replay (optional, ADR-0189, ADR-0256, ADR-0264)
#   KEYFRAME_SMOKE_SKIP  fixed text the Vulkan forced-keyframe smoke's SKIP
#                line must contain for its skip (exit 77) to pass, e.g.
#                "no Vulkan device with HEVC video"; unset, a skip fails the
#                replay (optional, ADR-0189)
#   FGS_SMOKE_SKIP  fixed text the pelorus_fgs sidedata smoke's SKIP line must
#                contain for its skip (exit 77) to pass, e.g. "no HEVC encoder"
#                on a host with neither libx265 nor NVENC; unset, a skip fails
#                the replay (optional, ADR-0189, ADR-0206)
#   GRAIN_SCORE_SMOKE_SKIP  fixed text the grain scoring smoke's SKIP line must
#                contain for its skip (exit 77) to pass, e.g. "no HEVC decoder"
#                on a host without an HEVC decoder; unset, a skip fails the
#                replay (optional, ADR-0189, ADR-0207)
#   GRAIN_SCORE_AV1_SMOKE_SKIP  fixed text the AV1 grain scoring smoke's SKIP
#                line must contain for its skip (exit 77) to pass, e.g. "no
#                libdav1d decoder" on a host without dav1d; unset, a skip fails
#                the replay (optional, ADR-0189)
#   GRAIN_CONFORMANCE_SKIP  fixed text the grain synthesis conformance test's
#                SKIP line must contain for its skip (exit 77) to pass, e.g.
#                "nm tool not available"; unset, a skip fails the replay
#                (optional, ADR-0189, ADR-0211)
#   FFMPEG_TIDY_SKIP  fixed text the FFmpeg-tree clang-tidy lane's SKIP line
#                must contain for its skip (exit 77) to pass; on Windows
#                defaults to "Windows MSYS2 UCRT64 replay"; unset on Linux, a
#                skip fails the replay (optional, ADR-0189)
set -euo pipefail

# Hermetic Git: neither global/system configuration (apply.whitespace,
# core.autocrlf, am.keepcr, ...) nor GIT_COMMITTER_* may reach `git am` or the
# worktree checkout; identity and policy come from explicit -c options only (#65).
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM=1
unset GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_COMMITTER_DATE

HERE="$(cd "$(dirname "$0")" && pwd)"
PATCHDIR="$(cd "$HERE/.." && pwd)"
ROOT="$(cd "$PATCHDIR/.." && pwd)"
# shellcheck source=build-config.env
source "$ROOT/build-config.env"
: "${FFMPEG_REPO:?FFMPEG_REPO must name a local FFmpeg checkout}"
JOBS="${JOBS:-$(nproc)}"
IS_WINDOWS=0
if [[ "${MSYSTEM:-}" == "UCRT64" ]] || [[ "$(uname -o 2>/dev/null)" == "Msys" ]]; then
    IS_WINDOWS=1
    : "${FFMPEG_TIDY_SKIP:=Windows MSYS2 UCRT64 replay}"
fi

RUN_ROOT=""
PELORUS_BUILD=""
PRIVATE_PREFIX=""
FFMPEG_PREFIX=""
LOG_DIR=""
SERIES_ROOT=""
MC_TREE_DIR=""
OWNED_WORKTREE=""
CALLER_WORKTREE=0

canonicalize_existing_dir() {
    (cd -- "$1" 2>/dev/null && pwd -P)
}

canonicalize_new_path() {
    local path="$1"
    local parent
    local name
    local canonical_parent

    parent="$(dirname -- "$path")"
    name="$(basename -- "$path")"
    canonical_parent="$(canonicalize_existing_dir "$parent")" || return 1
    printf '%s/%s\n' "$canonical_parent" "$name"
}

if ! FFMPEG_REPO="$(canonicalize_existing_dir "$FFMPEG_REPO")"; then
    echo "ERROR: FFMPEG_REPO is not an accessible directory" >&2
    exit 1
fi

cleanup() {
    local status=$?
    local cleanup_failed=0
    local owned_dir
    trap - EXIT

    if [[ -n "$OWNED_WORKTREE" ]]; then
        # `am --abort` fails when no am session is in progress; that is the normal case.
        if [[ -d "$(git -C "$OWNED_WORKTREE" rev-parse --path-format=absolute --git-path rebase-apply 2>/dev/null)" ]]; then
            git -C "$OWNED_WORKTREE" -c core.hooksPath=/dev/null \
                am --abort >/dev/null 2>&1 || echo "WARNING: git am --abort failed in $OWNED_WORKTREE" >&2
        fi
        if ! git -C "$FFMPEG_REPO" worktree remove --force "$OWNED_WORKTREE" \
            >/dev/null 2>&1; then
            echo "WARNING: could not remove owned worktree: $OWNED_WORKTREE" >&2
            cleanup_failed=1
        fi
    fi

    for owned_dir in \
        "$PELORUS_BUILD" "$PRIVATE_PREFIX" "$FFMPEG_PREFIX" "$LOG_DIR" "$SERIES_ROOT" \
        "$MC_TREE_DIR"; do
        if [[ -n "$RUN_ROOT" && "$owned_dir" == "$RUN_ROOT/"* ]]; then
            if ! rm -rf -- "$owned_dir"; then
                echo "WARNING: could not remove owned path: $owned_dir" >&2
                cleanup_failed=1
            fi
        fi
    done
    if [[ -n "$RUN_ROOT" ]] && ! rmdir "$RUN_ROOT" 2>/dev/null; then
        echo "WARNING: owned scratch directory is not empty: $RUN_ROOT" >&2
        cleanup_failed=1
    fi

    if (( status == 0 && cleanup_failed )); then
        status=1
    fi
    exit "$status"
}

run_logged() {
    local label="$1"
    local log="$2"
    shift 2

    echo "== $label =="
    if ! "$@" >"$log" 2>&1; then
        echo "ERROR: $label failed; tail of $log:" >&2
        if [[ -f "$log" ]]; then
            tail -80 "$log" >&2
        fi
        return 1
    fi
}

if [[ ${WORKTREE+x} ]]; then
    CALLER_WORKTREE=1
    if [[ -z "$WORKTREE" ]]; then
        echo "ERROR: WORKTREE must not be empty when supplied" >&2
        exit 1
    fi
    if [[ -e "$WORKTREE" || -L "$WORKTREE" ]]; then
        echo "ERROR: refusing existing WORKTREE: $WORKTREE" >&2
        exit 1
    fi
    if ! WORKTREE="$(canonicalize_new_path "$WORKTREE")"; then
        echo "ERROR: WORKTREE parent is not an accessible directory" >&2
        exit 1
    fi
fi

RUN_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pelorus-ffmpeg-replay.XXXXXX")"
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if ! CANONICAL_RUN_ROOT="$(canonicalize_existing_dir "$RUN_ROOT")"; then
    echo "ERROR: could not canonicalize scratch directory: $RUN_ROOT" >&2
    exit 1
fi
RUN_ROOT="$CANONICAL_RUN_ROOT"
PELORUS_BUILD="$RUN_ROOT/pelorus-build"
PRIVATE_PREFIX="$RUN_ROOT/prefix"
FFMPEG_PREFIX="$RUN_ROOT/ffmpeg-prefix"
LOG_DIR="$RUN_ROOT/logs"
SERIES_ROOT="$RUN_ROOT/ffmpeg-series"
MC_TREE_DIR="$RUN_ROOT/mc-tree"
mkdir "$LOG_DIR"
if (( ! CALLER_WORKTREE )); then
    WORKTREE="$RUN_ROOT/ffmpeg"
fi
if (( IS_WINDOWS )); then
    FFMPEG_EXE="$WORKTREE/ffmpeg.exe"
else
    FFMPEG_EXE="$WORKTREE/ffmpeg"
fi

if ! git -C "$FFMPEG_REPO" rev-parse --git-dir >/dev/null 2>&1; then
    echo "ERROR: FFMPEG_REPO is not a git checkout: $FFMPEG_REPO" >&2
    exit 1
fi
if ! TAG_COMMIT="$(git -C "$FFMPEG_REPO" rev-parse --verify \
    "refs/tags/${FFMPEG_TAG}^{commit}" 2>/dev/null)"; then
    echo "ERROR: configured FFmpeg tag is unavailable locally: $FFMPEG_TAG" >&2
    exit 1
fi
if [[ "$TAG_COMMIT" != "$FFMPEG_COMMIT" ]]; then
    echo "ERROR: $FFMPEG_TAG peels to $TAG_COMMIT, expected $FFMPEG_COMMIT" >&2
    exit 1
fi

echo "== private libpelorus prefix: $PRIVATE_PREFIX =="
run_logged "configure libpelorus" "$LOG_DIR/pelorus-configure.log" \
    meson setup "$PELORUS_BUILD" "$ROOT" \
    --prefix="$PRIVATE_PREFIX" --libdir=lib
run_logged "build libpelorus" "$LOG_DIR/pelorus-build.log" \
    meson compile -C "$PELORUS_BUILD" -j "$JOBS"
run_logged "test libpelorus" "$LOG_DIR/pelorus-test.log" \
    python3 -I "$ROOT/scripts/run-meson-test.py" -C "$PELORUS_BUILD" --suite=fast --print-errorlogs
run_logged "scan libpelorus testlogs" "$LOG_DIR/pelorus-testlog-scan.log" \
    python3 -I "$ROOT/scripts/check-testlog-credentials.py" "$PELORUS_BUILD"
run_logged "install libpelorus" "$LOG_DIR/pelorus-install.log" \
    meson install -C "$PELORUS_BUILD"

# Do not inherit a developer's libpelorus search paths. The installed prefix is
# first for pkg-config and the only non-system runtime library path.
export PKG_CONFIG_PATH="$PRIVATE_PREFIX/lib/pkgconfig"
if (( IS_WINDOWS )); then
    export PATH="$PRIVATE_PREFIX/bin:$PATH"
else
    export LD_LIBRARY_PATH="$PRIVATE_PREFIX/lib"
fi
resolved_prefix="$(pkg-config --variable=prefix libpelorus)"
if (( IS_WINDOWS )); then
    resolved_prefix="$(cygpath -u "$resolved_prefix")"
    expected_prefix="$(cygpath -u "$PRIVATE_PREFIX")"
else
    expected_prefix="$PRIVATE_PREFIX"
fi
if [[ "$resolved_prefix" != "$expected_prefix" ]]; then
    echo "ERROR: pkg-config did not resolve private libpelorus" >&2
    exit 1
fi
echo "libpelorus version: $(pkg-config --modversion libpelorus)"

# The shared FFmpeg fix series first (ADR-0185), fetched and verified (sha256
# pin, signed SHA256SUMS, build provenance), then the Pelorus stack.
SERIES_DIR="$("$ROOT/scripts/fetch-ffmpeg-series.sh" "$SERIES_ROOT")"
PATCHES=()
SERIES_COUNT=0
while IFS= read -r patch || [[ -n "$patch" ]]; do
    case "$patch" in
        ''|'#'*) continue ;;
    esac
    PATCHES+=("$SERIES_DIR/patches/$patch")
    SERIES_COUNT=$((SERIES_COUNT + 1))
done < "$SERIES_DIR/series.txt"
PELORUS_COUNT=0
while IFS= read -r patch || [[ -n "$patch" ]]; do
    case "$patch" in
        ''|'#'*) continue ;;
    esac
    if [[ ! -f "$PATCHDIR/$patch" ]]; then
        echo "ERROR: missing patch listed in series.txt: $patch" >&2
        exit 1
    fi
    PATCHES+=("$PATCHDIR/$patch")
    PELORUS_COUNT=$((PELORUS_COUNT + 1))
done < "$PATCHDIR/series.txt"
if (( SERIES_COUNT < 1 || PELORUS_COUNT != 23 )); then
    echo "ERROR: expected the shared series and 23 Pelorus patches," \
        "found $SERIES_COUNT and $PELORUS_COUNT" >&2
    exit 1
fi

# Register first, then record ownership before the fallible checkout. This keeps
# cleanup safe if checkout filters fail and prevents caller hooks from changing
# the replay input.
git -C "$FFMPEG_REPO" -c core.hooksPath=/dev/null \
    worktree add --no-checkout --detach "$WORKTREE" "$FFMPEG_COMMIT"
OWNED_WORKTREE="$WORKTREE"
git -C "$WORKTREE" -c core.hooksPath=/dev/null \
    checkout --force --detach "$FFMPEG_COMMIT"

apply_stack() {
    local patch
    for patch in "${PATCHES[@]}"; do
        echo "am: $patch"
        git -C "$WORKTREE" \
            -c user.name=Pelorus-Replay \
            -c user.email=replay@pelorus.invalid \
            -c commit.gpgSign=false \
            -c core.hooksPath=/dev/null \
            -c diff.orderFile=/dev/null \
            am --3way --no-gpg-sign --no-verify "$patch"
    done
}

configure_ffmpeg() (
    local configure_extra=()

    cd -- "$WORKTREE"
    if pkg-config --exists vpl; then
        echo "enabling oneVPL $(pkg-config --modversion vpl)"
        configure_extra+=(--enable-libvpl)
    fi
    # libdrm compiles FFmpeg's Vulkan -> DRM PRIME / VAAPI map, the path the
    # tiling=drm output pools exist for (ADR-0184); FFmpeg never autodetects it.
    if pkg-config --exists libdrm; then
        echo "enabling libdrm $(pkg-config --modversion libdrm)"
        configure_extra+=(--enable-libdrm)
    fi
    if pkg-config --exists aom; then
        echo "enabling libaom $(pkg-config --modversion aom)"
        configure_extra+=(--enable-libaom)
    fi
    if pkg-config --exists SvtAv1Enc; then
        echo "enabling SVT-AV1 $(pkg-config --modversion SvtAv1Enc)"
        configure_extra+=(--enable-libsvtav1)
    fi
    if pkg-config --exists dav1d; then
        echo "enabling libdav1d $(pkg-config --modversion dav1d)"
        configure_extra+=(--enable-libdav1d)
    fi
    # GNU ld stamps the link time into a PE image, and a plain GNU strip stamps
    # its own run time. A zero link stamp that strip -p keeps makes a relink
    # byte-identical, which the mc gain tree build requires (ADR-0264).
    if (( IS_WINDOWS )); then
        configure_extra+=('--extra-ldflags=-Wl,--no-insert-timestamp')
        configure_extra+=('--strip=strip -p')
    fi
    exec ./configure \
        --prefix="$FFMPEG_PREFIX" \
        --libdir="$FFMPEG_PREFIX/lib" \
        --enable-vulkan "${configure_extra[@]}" --disable-doc
)

# build_static_consumer SOURCE OUTPUT: links SOURCE against the installed
# static FFmpeg libraries, the way an external program would; the static link
# closure of libavfilter must carry -lpelorus.
build_static_consumer() {
    local pkg_config_path="$FFMPEG_PREFIX/lib/pkgconfig:$PKG_CONFIG_PATH"
    local static_libs_output
    local -a static_cflags
    local -a static_libs

    static_libs_output="$(
        PKG_CONFIG_PATH="$pkg_config_path" \
            pkg-config --static --libs libavfilter
    )"
    if [[ " $static_libs_output " != *" -lpelorus "* ]]; then
        echo "ERROR: pkg-config --static libavfilter omitted -lpelorus" >&2
        echo "static libs: $static_libs_output" >&2
        return 1
    fi
    read -r -a static_cflags <<< "$(
        PKG_CONFIG_PATH="$pkg_config_path" pkg-config --cflags libavfilter
    )"
    read -r -a static_libs <<< "$static_libs_output"
    "${CC:-cc}" "${static_cflags[@]}" "$1" -o "$2" "${static_libs[@]}"
}

verify_static_avfilter_consumer() {
    local consumer="$FFMPEG_PREFIX/static-libavfilter-consumer"
    if (( IS_WINDOWS )); then
        consumer="${consumer}.exe"
    fi

    build_static_consumer "$HERE/static-libavfilter-consumer.c" "$consumer"
    "$consumer"
}

# build_mc_tree_ffmpeg: links ffmpeg with the barrier-tree mc shader into
# $MC_TREE_DIR, then restores the shipped shader and links again. Returns 0 with
# $FFMPEG_EXE byte-identical to the binary it replaced, 1 on any failure.
build_mc_tree_ffmpeg() {
    local shader="$WORKTREE/libavfilter/vulkan/pelorus_mc.comp.glsl"
    local exe="${FFMPEG_EXE##*/}"
    local saved_shader="$MC_TREE_DIR/pelorus_mc.comp.glsl"
    local shipped="$MC_TREE_DIR/shipped-$exe"

    mkdir "$MC_TREE_DIR" || return 1
    cp -- "$FFMPEG_EXE" "$shipped" || return 1
    cp -- "$shader" "$saved_shader" || return 1
    "$HERE/mc-gain-smoke.py" --tree-shader "$saved_shader" "$shader" || return 1
    run_logged "link ffmpeg with the mc barrier tree" "$LOG_DIR/ffmpeg-mc-tree.log" \
        make -C "$WORKTREE" -j"$JOBS" "$exe" || return 1
    mv -- "$FFMPEG_EXE" "$MC_TREE_DIR/$exe" || return 1
    # A plain copy gives the shader a new mtime, so make rebuilds from it.
    cp -- "$saved_shader" "$shader" || return 1
    run_logged "relink the shipped ffmpeg" "$LOG_DIR/ffmpeg-mc-restore.log" \
        make -C "$WORKTREE" -j"$JOBS" "$exe" || return 1
    if ! cmp -- "$FFMPEG_EXE" "$shipped"; then
        echo "ERROR: relinked ffmpeg differs from the shipped binary" >&2
        return 1
    fi
}

run_logged "apply the shared series and the Pelorus stack" \
    "$LOG_DIR/ffmpeg-apply.log" apply_stack
run_logged "configure FFmpeg" "$LOG_DIR/ffmpeg-configure.log" \
    configure_ffmpeg
run_logged "link ffmpeg" "$LOG_DIR/ffmpeg-build.log" \
    make -C "$WORKTREE" -j"$JOBS" "${FFMPEG_EXE##*/}"
run_logged "install static FFmpeg libraries" "$LOG_DIR/ffmpeg-install.log" \
    make -C "$WORKTREE" -j"$JOBS" install
run_logged "link and run external static libavfilter consumer" \
    "$LOG_DIR/ffmpeg-static-consumer.log" verify_static_avfilter_consumer

# Static analysis: run clang-tidy over every FFmpeg-tree Pelorus unit with the
# compile commands from the configured FFmpeg worktree and installed static
# prefix (issue #94). Exit 77 names why this host cannot run it; it passes only
# when FFMPEG_TIDY_SKIP names that reason (ADR-0189). Any other failure fails
# the replay.
echo "== FFmpeg-tree clang-tidy lane =="
tidy_status=0
FFMPEG_TREE="$WORKTREE" FFMPEG_PREFIX="$FFMPEG_PREFIX" \
    PRIVATE_PREFIX="$PRIVATE_PREFIX" \
    LIST_FILE="$ROOT/.config/clang-tidy/ffmpeg-tree-files.txt" \
    OUTPUT_ROOT="$LOG_DIR/ffmpeg-tidy" \
    "$HERE/tidy-ffmpeg-tree.sh" 2>&1 | tee "$LOG_DIR/ffmpeg-tidy.log" ||
    tidy_status=$? # pipefail: the lane's status, tee exits 0
if ! "$HERE/named-skip.sh" "FFmpeg-tree clang-tidy lane" "$tidy_status" \
    "$LOG_DIR/ffmpeg-tidy.log" "${FFMPEG_TIDY_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/tidy-ffmpeg-tree.sh" \
        "with FFMPEG_TREE, FFMPEG_PREFIX and OUTPUT_ROOT to keep them; on a host" \
        "that cannot run the lane, set FFMPEG_TIDY_SKIP to the reason it prints" >&2
    exit 1
fi

FILTERS=(
    pelorus_aa_vulkan
    pelorus_analyze_vulkan
    pelorus_borderfix_vulkan
    pelorus_deband_vulkan
    pelorus_deblock_vulkan
    pelorus_dehalo_vulkan
    pelorus_denoise_vulkan
    pelorus_grain_estimate_vulkan
    pelorus_mc_vulkan
    pelorus_scenecut
)

echo "== verify Pelorus registrations =="
if ! "$FFMPEG_EXE" -hide_banner -filters \
    >"$LOG_DIR/ffmpeg-filters.log" 2>&1; then
    if [[ -f "$LOG_DIR/ffmpeg-filters.log" ]]; then
        tail -80 "$LOG_DIR/ffmpeg-filters.log" >&2
    fi
    exit 1
fi
if (( IS_WINDOWS )); then
    tr -d '\r' < "$LOG_DIR/ffmpeg-filters.log" > "$LOG_DIR/ffmpeg-filters.log.tmp" &&
        mv "$LOG_DIR/ffmpeg-filters.log.tmp" "$LOG_DIR/ffmpeg-filters.log"
fi
for filter in "${FILTERS[@]}"; do
    if ! awk -v name="$filter" '$2 == name { found = 1 } END { exit !found }' \
        "$LOG_DIR/ffmpeg-filters.log"; then
        echo "ERROR: filter is not registered: $filter" >&2
        if [[ -f "$LOG_DIR/ffmpeg-filters.log" ]]; then
            tail -80 "$LOG_DIR/ffmpeg-filters.log" >&2
        fi
        exit 1
    fi
    echo "registered filter: $filter"
done

if ! "$FFMPEG_EXE" -hide_banner -bsfs \
    >"$LOG_DIR/ffmpeg-bsfs.log" 2>&1; then
    if [[ -f "$LOG_DIR/ffmpeg-bsfs.log" ]]; then
        tail -80 "$LOG_DIR/ffmpeg-bsfs.log" >&2
    fi
    exit 1
fi
if (( IS_WINDOWS )); then
    tr -d '\r' < "$LOG_DIR/ffmpeg-bsfs.log" > "$LOG_DIR/ffmpeg-bsfs.log.tmp" &&
        mv "$LOG_DIR/ffmpeg-bsfs.log.tmp" "$LOG_DIR/ffmpeg-bsfs.log"
fi
if ! awk '$1 == "pelorus_fgs" { found = 1 } END { exit !found }' \
    "$LOG_DIR/ffmpeg-bsfs.log"; then
    echo "ERROR: bitstream filter is not registered: pelorus_fgs" >&2
    if [[ -f "$LOG_DIR/ffmpeg-bsfs.log" ]]; then
        tail -80 "$LOG_DIR/ffmpeg-bsfs.log" >&2
    fi
    exit 1
fi
echo "registered bitstream filter: pelorus_fgs"

verify_encoder_options() {
    local encoder="$1"
    local option
    local help_log="$LOG_DIR/ffmpeg-encoder-${encoder}.log"
    shift

    if ! "$FFMPEG_EXE" -hide_banner -h "encoder=$encoder" \
        >"$help_log" 2>&1; then
        echo "ERROR: could not inspect encoder: $encoder" >&2
        if [[ -f "$help_log" ]]; then
            tail -80 "$help_log" >&2
        fi
        return 1
    fi
    if (( IS_WINDOWS )); then
        tr -d '\r' < "$help_log" > "${help_log}.tmp" &&
            mv "${help_log}.tmp" "$help_log"
    fi
    for option in "$@"; do
        if ! grep -Eq "(^|[[:space:]])-${option}([[:space:]]|$)" "$help_log"; then
            echo "ERROR: encoder $encoder is missing option: $option" >&2
            if [[ -f "$help_log" ]]; then
                tail -80 "$help_log" >&2
            fi
            return 1
        fi
        echo "registered encoder option: ${encoder} -${option}"
    done
}

if pkg-config --exists vpl; then
    verify_encoder_options h264_qsv pelorus_roi udu_sei
    verify_encoder_options hevc_qsv pelorus_roi udu_sei
fi
if pkg-config --exists aom; then
    verify_encoder_options libaom-av1 pelorus_roi
fi
if pkg-config --exists SvtAv1Enc; then
    verify_encoder_options libsvtav1 pelorus_roi
fi
if pkg-config --exists ffnvcodec; then
    verify_encoder_options h264_nvenc pelorus_roi pelorus_me_hints
    verify_encoder_options hevc_nvenc pelorus_roi pelorus_me_hints
    verify_encoder_options av1_nvenc pelorus_roi pelorus_film_grain
fi
verify_encoder_options h264_vulkan pelorus_roi udu_sei
verify_encoder_options hevc_vulkan pelorus_roi udu_sei
verify_encoder_options av1_vulkan pelorus_roi

# GPU test: the export contract of the Pelorus Vulkan output pools (issue
# #104, docs/api/vulkan-export-contract.md): tiling, image count, device
# external-memory extensions and an fd export per image. Exit 77 names why
# this host cannot run all of it; it passes only when EXPORT_CONTRACT_SKIP
# names that reason (ADR-0189). Windows exports OPAQUE_WIN32 handles, which
# this POSIX fd test does not cover.
echo "== vulkan export contract =="
if (( IS_WINDOWS )); then
    echo "SKIP: vulkan export contract: Windows exports OPAQUE_WIN32 handles, not fds"
else
    export_status=0
    export_bin="$FFMPEG_PREFIX/vulkan-export-contract"
    run_logged "build vulkan export contract test" \
        "$LOG_DIR/vulkan-export-contract-build.log" \
        build_static_consumer "$HERE/vulkan-export-contract.c" "$export_bin"
    "$export_bin" 2>&1 | tee "$LOG_DIR/vulkan-export-contract.log" ||
        export_status=$? # pipefail: the test's status, tee exits 0
    if ! "$HERE/named-skip.sh" "vulkan export contract" "$export_status" \
        "$LOG_DIR/vulkan-export-contract.log" "${EXPORT_CONTRACT_SKIP:-}"; then
        echo "ERROR: on a host that cannot run the export contract test, set" \
            "EXPORT_CONTRACT_SKIP to the reason it prints" >&2
        exit 1
    fi
fi

# GPU smoke: hevc_nvenc -udu_sei 1 with the analyze maps (issue #267,
# ADR-0181). Exit 77 names why this host cannot run it (no NVENC device, no
# Vulkan device); it passes only when NVENC_SMOKE_SKIP names that reason
# (ADR-0189). Any other failure fails the replay.
echo "== hevc_nvenc udu_sei smoke =="
smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/nvenc-udu-sei" \
    "$HERE/nvenc-udu-sei-smoke.sh" 2>&1 | tee "$LOG_DIR/nvenc-udu-sei.log" ||
    smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "hevc_nvenc udu_sei smoke" "$smoke_status" \
    "$LOG_DIR/nvenc-udu-sei.log" "${NVENC_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/nvenc-udu-sei-smoke.sh" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set NVENC_SMOKE_SKIP to the reason it prints" >&2
    exit 1
fi

# GPU smoke: NVDEC -> Vulkan -> NVENC hop with derived Vulkan device (issue
# #296, ADR-0191). Exit 77 names why this host cannot run it; it passes only
# when NVENC_HOP_SMOKE_SKIP names that reason (ADR-0189). Any other failure
# fails the replay.
echo "== nvenc cuda hop smoke =="
hop_smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/nvenc-cuda-hop" \
    "$HERE/nvenc-cuda-hop-smoke.sh" 2>&1 | tee "$LOG_DIR/nvenc-cuda-hop.log" ||
    hop_smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "nvenc cuda hop smoke" "$hop_smoke_status" \
    "$LOG_DIR/nvenc-cuda-hop.log" "${NVENC_HOP_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/nvenc-cuda-hop-smoke.sh" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set NVENC_HOP_SMOKE_SKIP to the reason it prints" >&2
    exit 1
fi

# GPU smoke: documented zero-copy recipes run verbatim (ADR-0240).
# Exit 77 names why this host cannot run it; it passes only when
# DOC_RECIPES_SKIP names that reason (ADR-0189). Any other failure
# fails the replay.
echo "== doc zero-copy recipes =="
doc_recipes_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/doc-recipes" \
    "$HERE/doc-recipes-smoke.py" 2>&1 | tee "$LOG_DIR/doc-recipes.log" ||
    doc_recipes_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "doc zero-copy recipes smoke" "$doc_recipes_status" \
    "$LOG_DIR/doc-recipes.log" "${DOC_RECIPES_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/doc-recipes-smoke.py" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set DOC_RECIPES_SKIP to the reason it prints" >&2
    exit 1
fi

# GPU smoke: mc subgroup gain on recorded devices, timed against a barrier-tree
# build of the same stack (ADR-0256, ADR-0264).
# Only a named reason permits exit 77 (ADR-0189).
build_mc_tree_ffmpeg
echo "== mc subgroup gain =="
mc_gain_status=0
FFMPEG_BIN="$FFMPEG_EXE" TREE_FFMPEG_BIN="$MC_TREE_DIR/${FFMPEG_EXE##*/}" \
    "$HERE/mc-gain-smoke.py" 2>&1 | tee "$LOG_DIR/mc-gain.log" ||
    mc_gain_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "mc subgroup gain smoke" "$mc_gain_status" \
    "$LOG_DIR/mc-gain.log" "${MC_GAIN_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/mc-gain-smoke.py" \
        "with FFMPEG_BIN and TREE_FFMPEG_BIN; on a host with no guarded device" \
        "set MC_GAIN_SKIP" \
        "to the reason it prints" >&2
    exit 1
fi

# CI runners have no Vulkan driver. An absent driver file emulates that, so
# GPU host replays cover the path too; only the named skip passes (ADR-0256).
echo "== mc subgroup gain without a Vulkan driver =="
mc_gain_no_driver_status=0
VK_DRIVER_FILES="$LOG_DIR/absent-vulkan-driver.json" \
    VK_ICD_FILENAMES="$LOG_DIR/absent-vulkan-driver.json" \
    FFMPEG_BIN="$FFMPEG_EXE" TREE_FFMPEG_BIN="" "$HERE/mc-gain-smoke.py" 2>&1 |
    tee "$LOG_DIR/mc-gain-no-driver.log" ||
    mc_gain_no_driver_status=$? # pipefail: the smoke's status, tee exits 0
if [[ "$mc_gain_no_driver_status" != 77 ]] ||
    ! "$HERE/named-skip.sh" "mc subgroup gain smoke without a Vulkan driver" \
        "$mc_gain_no_driver_status" "$LOG_DIR/mc-gain-no-driver.log" \
        "no guarded device: no Vulkan device"; then
    echo "ERROR: driverless Vulkan emulation failed; rerun" \
        "VK_DRIVER_FILES='$LOG_DIR/absent-vulkan-driver.json'" \
        "VK_ICD_FILENAMES='$LOG_DIR/absent-vulkan-driver.json'" \
        "FFMPEG_BIN='$FFMPEG_EXE' TREE_FFMPEG_BIN=''" \
        "'$HERE/mc-gain-smoke.py'" >&2
    exit 1
fi

# GPU smoke: Vulkan HEVC decode into hevc_vulkan with -force_key_frames, 60
# runs (issue #309, series patch 0008). Exit 77 names why this host cannot run
# it; it passes only when KEYFRAME_SMOKE_SKIP names that reason (ADR-0189). A
# hang or any other failure fails the replay.
echo "== vulkan forced keyframe smoke =="
kf_smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/vulkan-forced-keyframe" \
    "$HERE/vulkan-forced-keyframe-smoke.sh" 2>&1 |
    tee "$LOG_DIR/vulkan-forced-keyframe.log" ||
    kf_smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "vulkan forced keyframe smoke" "$kf_smoke_status" \
    "$LOG_DIR/vulkan-forced-keyframe.log" "${KEYFRAME_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun" \
        "test/vulkan-forced-keyframe-smoke.sh with FFMPEG_BIN and OUTPUT_ROOT to" \
        "keep them; on a host that cannot run the smoke, set KEYFRAME_SMOKE_SKIP" \
        "to the reason it prints" >&2
    exit 1
fi

# GPU smoke: grain estimator -> HEVC encoder -udu_sei 1 ->
# pelorus_fgs=source=sidedata (issue #82, ADR-0206). Exit 77 names why this
# host cannot run it; it passes only when FGS_SMOKE_SKIP names that reason
# (ADR-0189). Any other failure fails the replay.
echo "== pelorus_fgs sidedata smoke =="
fgs_smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/fgs-sidedata" \
    "$HERE/fgs-sidedata-smoke.sh" 2>&1 | tee "$LOG_DIR/fgs-sidedata.log" ||
    fgs_smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "pelorus_fgs sidedata smoke" "$fgs_smoke_status" \
    "$LOG_DIR/fgs-sidedata.log" "${FGS_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/fgs-sidedata-smoke.sh" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set FGS_SMOKE_SKIP to the reason it prints" >&2
    exit 1
fi

# CPU smoke: grain scoring recipe verifies decoded grain-synthesised output vs
# grain-free reconstruction and strips FGC SEI (issue #82, ADR-0207). Exit 77
# names why this host cannot run it; it passes only when GRAIN_SCORE_SMOKE_SKIP
# names that reason (ADR-0189). Any other failure fails the replay.
echo "== grain score smoke =="
grain_smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/grain-score" \
    "$HERE/grain-score-smoke.sh" 2>&1 | tee "$LOG_DIR/grain-score.log" ||
    grain_smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "grain score smoke" "$grain_smoke_status" \
    "$LOG_DIR/grain-score.log" "${GRAIN_SCORE_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/grain-score-smoke.sh" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set GRAIN_SCORE_SMOKE_SKIP to the reason it prints" >&2
    exit 1
fi

echo "== grain score AV1 smoke =="
grain_av1_smoke_status=0
FFMPEG_BIN="$FFMPEG_EXE" OUTPUT_ROOT="$LOG_DIR/grain-score-av1" \
    "$HERE/grain-score-av1-smoke.sh" 2>&1 | tee "$LOG_DIR/grain-score-av1.log" ||
    grain_av1_smoke_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "grain score AV1 smoke" "$grain_av1_smoke_status" \
    "$LOG_DIR/grain-score-av1.log" "${GRAIN_SCORE_AV1_SMOKE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/grain-score-av1-smoke.sh" \
        "with FFMPEG_BIN and OUTPUT_ROOT to keep them; on a host that cannot run" \
        "the smoke, set GRAIN_SCORE_AV1_SMOKE_SKIP to the reason it prints" >&2
    exit 1
fi

# CPU test: conformance against reference synthesizers (AV1 and H.274 model 0)
# on converted parameters (issue #82, ADR-0211). Exit 77 names why this host
# cannot run it; it passes only when GRAIN_CONFORMANCE_SKIP names that reason
# (ADR-0189). Any other failure fails the replay.
echo "== grain synth conformance =="
grain_conf_status=0
FFMPEG_TREE="$WORKTREE" PELORUS_BUILD="$PELORUS_BUILD" \
    OUTPUT_ROOT="$LOG_DIR/grain-conformance" \
    "$HERE/grain-conformance.sh" 2>&1 | tee "$LOG_DIR/grain-conformance.log" ||
    grain_conf_status=$? # pipefail: the smoke's status, tee exits 0
if ! "$HERE/named-skip.sh" "grain synth conformance" "$grain_conf_status" \
    "$LOG_DIR/grain-conformance.log" "${GRAIN_CONFORMANCE_SKIP:-}"; then
    echo "ERROR: this run removes its logs, so rerun test/grain-conformance.sh" \
        "with FFMPEG_TREE, PELORUS_BUILD and OUTPUT_ROOT to keep them; on a host" \
        "that cannot run the test, set GRAIN_CONFORMANCE_SKIP to the reason it prints" >&2
    exit 1
fi

keep_binary() {
    if [[ "$KEEP_DIR" != /* ]]; then
        echo "ERROR: KEEP_DIR must be an absolute path: $KEEP_DIR" >&2
        return 1
    fi
    if [[ -e "$KEEP_DIR" || -L "$KEEP_DIR" ]]; then
        echo "ERROR: refusing existing KEEP_DIR: $KEEP_DIR" >&2
        return 1
    fi
    if (( IS_WINDOWS )); then
        mkdir -p -- "$KEEP_DIR"
        cp -- "$FFMPEG_EXE" "$KEEP_DIR/ffmpeg.exe"
        cp -- "$PRIVATE_PREFIX"/bin/*.dll "$KEEP_DIR/"
        echo "kept ffmpeg and libpelorus in $KEEP_DIR"
    else
        mkdir -p -- "$KEEP_DIR/lib"
        cp -- "$FFMPEG_EXE" "$KEEP_DIR/ffmpeg"
        cp -P -- "$PRIVATE_PREFIX"/lib/libpelorus.so* "$KEEP_DIR/lib/"
        cp -- "$FFMPEG_PREFIX/vulkan-export-contract" "$KEEP_DIR/"
        echo "kept ffmpeg, libpelorus and vulkan-export-contract in $KEEP_DIR"
    fi
}

if [[ -n "${KEEP_DIR:-}" ]]; then
    keep_binary
fi

echo "OK: $SERIES_COUNT shared series and $PELORUS_COUNT Pelorus patches applied" \
    "and ffmpeg linked against private libpelorus"
