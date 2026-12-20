#!/usr/bin/env bash
#
# generate.sh — regenerate the Pelorus FFmpeg patch stack from files/.
#
# Copyright 2026 Lusoris
# SPDX-License-Identifier: EUPL-1.2
#
# This script is EUPL-1.2. The patches it writes change FFmpeg's
# LGPL-2.1-or-later sources and stay under that licence (REUSE.toml, ADR-0171).
#
# Mirrors vmafx's /ffmpeg-build-patches workflow: check out a pristine FFmpeg
# base in an isolated git worktree, apply the shared FFmpeg fix series
# (VMAFx/ffmpeg-patches, ADR-0185) on it, drop in the canonical filter sources
# from files/, wire each filter's registration hunks as its own commit, and
# `git format-patch` the range above the series tip. The cumulative stack (0001
# deband, then 0002 analyze on top) is the artifact; files/ is the source of
# truth. The series is fetched and verified by scripts/fetch-ffmpeg-series.sh,
# which needs network access, cosign and an authenticated gh.
#
# Usage:
#   FFMPEG_REPO=/path/to/ffmpeg ./generate.sh
#
set -euo pipefail

# Hermetic Git: no global or system configuration (apply.whitespace,
# core.autocrlf, am.*, ...) and no GIT_COMMITTER_* may change what `git am`
# applies or what the synthetic commits hold; identity and policy come from
# explicit -c options, the fixed dates from the exports below.
export GIT_CONFIG_GLOBAL=/dev/null
export GIT_CONFIG_NOSYSTEM=1
unset GIT_COMMITTER_NAME GIT_COMMITTER_EMAIL GIT_COMMITTER_DATE

HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
# shellcheck source=build-config.env
source "$ROOT/build-config.env"
: "${FFMPEG_REPO:?FFMPEG_REPO must name a local FFmpeg checkout}"
FILES_DIR="$HERE/files"
RUN_ROOT=""
SERIES_ROOT=""
OUT_ROOT=""
OWNED_WORKTREE=""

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
    if [[ -n "$RUN_ROOT" ]] && ! rmdir "$RUN_ROOT" 2>/dev/null; then
        echo "WARNING: owned scratch directory is not empty: $RUN_ROOT" >&2
        cleanup_failed=1
    fi
    if [[ -n "$OUT_ROOT" ]] && ! rm -rf -- "$OUT_ROOT"; then
        echo "WARNING: could not remove patch staging directory: $OUT_ROOT" >&2
        cleanup_failed=1
    fi
    if [[ -n "$SERIES_ROOT" ]] && ! rm -rf -- "$SERIES_ROOT"; then
        echo "WARNING: could not remove series scratch directory: $SERIES_ROOT" >&2
        cleanup_failed=1
    fi

    if (( status == 0 && cleanup_failed )); then
        status=1
    fi

    exit "$status"
}

if [[ ${WORKTREE+x} ]]; then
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
else
    RUN_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pelorus-ffmpeg-gen.XXXXXX")"
fi

trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n "$RUN_ROOT" ]]; then
    if ! CANONICAL_RUN_ROOT="$(canonicalize_existing_dir "$RUN_ROOT")"; then
        echo "ERROR: could not canonicalize scratch directory: $RUN_ROOT" >&2
        exit 1
    fi
    RUN_ROOT="$CANONICAL_RUN_ROOT"
    WORKTREE="$RUN_ROOT/ffmpeg"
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

# Deterministic output. `git format-patch` stamps each patch with the commit
# Date:, so without a fixed date two runs of this script produce patches that
# differ only in a timestamp -- which makes "do the committed artifacts still
# match generate.sh?" unanswerable, and silently hides real drift in the noise.
# The commits are synthetic anyway (format-patch runs with --zero-commit), so a
# fixed date costs nothing and makes regeneration byte-reproducible.
export GIT_AUTHOR_DATE="2026-01-01T00:00:00+00:00"
export GIT_COMMITTER_DATE="2026-01-01T00:00:00+00:00"

commit_patch() {
    local message_file="$1"

    git -C "$WORKTREE" \
        -c user.name=Lusoris -c user.email=lusoris@pm.me \
        -c commit.gpgSign=false -c core.hooksPath=/dev/null \
        -c diff.orderFile=/dev/null \
        commit --no-gpg-sign --no-verify -q -F "$message_file"
}

# Register first, then record ownership before the fallible checkout. This keeps
# cleanup safe if checkout filters fail and prevents caller hooks from modifying
# the synthetic patch inputs.
git -C "$FFMPEG_REPO" -c core.hooksPath=/dev/null \
    worktree add --no-checkout --detach "$WORKTREE" "$FFMPEG_COMMIT"
OWNED_WORKTREE="$WORKTREE"
git -C "$WORKTREE" -c core.hooksPath=/dev/null \
    checkout --force --detach "$FFMPEG_COMMIT"

# The shared FFmpeg fix series comes first (ADR-0185): fetched, verified
# (sha256 pin, signed SHA256SUMS, build provenance) and applied in its
# series.txt order. The Pelorus patches are generated above its tip, so none of
# them carries a series change, and `git am` replays them on the same tree.
SERIES_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pelorus-ffmpeg-series.XXXXXX")"
SERIES_DIR="$("$ROOT/scripts/fetch-ffmpeg-series.sh" "$SERIES_ROOT/release")"
while IFS= read -r series_patch || [[ -n "$series_patch" ]]; do
    case "$series_patch" in
        ''|'#'*) continue ;;
    esac
    git -C "$WORKTREE" \
        -c user.name=Pelorus-Replay \
        -c user.email=replay@pelorus.invalid \
        -c commit.gpgSign=false \
        -c core.hooksPath=/dev/null \
        -c diff.orderFile=/dev/null \
        am --3way --no-gpg-sign --no-verify "$SERIES_DIR/patches/$series_patch"
done < "$SERIES_DIR/series.txt"
SERIES_TIP="$(git -C "$WORKTREE" rev-parse --verify HEAD)"
if [[ "$SERIES_TIP" == "$FFMPEG_COMMIT" ]]; then
    echo "ERROR: the shared FFmpeg fix series applied no patch" >&2
    exit 1
fi

# FFmpeg 9 moved Vulkan filters from runtime-built inline GLSL to shaders compiled
# to SPIR-V at build time (ADR-0143). Each filter therefore ships a .comp.glsl that
# must land in libavfilter/vulkan/ and be registered in that directory's Makefile,
# which links it in as ff_pelorus_<name>_comp_spv_data[]. Idempotent: re-running
# generate.sh must not duplicate the OBJS line.
install_vk_shader() {
    local name="$1"                     # e.g. deband
    # The second argument is the owning filter (used to build the CONFIG_ symbol)
    # and defaults to $1 when omitted; e.g. `install_vk_shader mc_pred mc` links
    # the mc predictor pass shader into the mc filter.
    local owner="${2:-$name}"           # e.g. deband -> CONFIG_PELORUS_DEBAND_VULKAN_FILTER
    local cfg
    # The CONFIG_ prefix is load-bearing: OBJS-$(PELORUS_..._FILTER) is an
    # UNDEFINED make variable that expands to empty, so the shader object is
    # silently never built and the filter fails at LINK with an undefined
    # ff_pelorus_<name>_comp_spv_data. Naming the .spv.o directly on a make
    # command line still builds it via the pattern rule, which is exactly how
    # this hid from a targeted build -- verify by LINKING, not by building objects.
    cfg="CONFIG_PELORUS_$(printf '%s' "$owner" | tr '[:lower:]' '[:upper:]')_VULKAN_FILTER"
    cp "$FILES_DIR/vulkan/pelorus_${name}.comp.glsl" "$WORKTREE/libavfilter/vulkan/"
    python3 - "$WORKTREE" "$name" "$cfg" <<'PYSHADER'
import sys, pathlib
root, name, cfg = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3]
mk = root / "libavfilter/vulkan/Makefile"
line = f"OBJS-$({cfg}) += vulkan/pelorus_{name}.comp.spv.o\n"
t = mk.read_text()
if line in t:
    raise SystemExit(0)
if not t.endswith("\n"):
    t += "\n"
mk.write_text(t + line)
print(f"shader registered: pelorus_{name}.comp.glsl -> {cfg}")
PYSHADER
}

# One commit per filter, in stack order, so format-patch yields 0001, 0002, ...
# Each filter's source is dropped in *inside* its own iteration so the commit's
# `git add -A` captures only that filter's file (not later filters' sources).
for filter in deband analyze denoise; do
    # The arithmetic-filter family shares one descriptor-derived conversion
    # boundary. Introduce it with patch 0001 so every later filter can include
    # the same private libavfilter header.
    if [[ "$filter" == "deband" ]]; then
        cp "$FILES_DIR/pelorus_vulkan_sample.h" "$WORKTREE/libavfilter/"
        # Shared input refusals: interlaced frames, unsupported formats (#188).
        cp "$FILES_DIR/pelorus_vulkan_input.h" "$WORKTREE/libavfilter/"
        # Shared output-pool option of the filters that write new frames:
        # tiling=drm, DRM format modifier selection (ADR-0184).
        cp "$FILES_DIR/pelorus_drm_modifier.h" "$WORKTREE/libavfilter/"
        cp "$FILES_DIR/pelorus_vulkan_pool.h" "$WORKTREE/libavfilter/"
        # Shared consumer-side side-data lookup (analyze, denoise, scenecut).
        cp "$FILES_DIR/pelorus_sidedata.h" "$WORKTREE/libavfilter/"
        # Shared producer-side blob attach (deband, analyze, denoise, grain_estimate, mc).
        cp "$FILES_DIR/pelorus_sidedata_attach.h" "$WORKTREE/libavfilter/"
    fi
    if [[ "$filter" == "analyze" ]]; then
        # Host-side cell grid, per-cell scores and map packing (ADR-0177), a
        # private header Pelorus's fast suite unit-tests directly
        # (ffmpeg-patches/test/analyze_maps_test.c).
        cp "$FILES_DIR/pelorus_analyze_maps.h" "$WORKTREE/libavfilter/"
    fi
    if [[ "$filter" == "denoise" ]]; then
        # The consumer precedes the optional producer (0007).
        cp "$FILES_DIR/pelorus_mc_handoff.h" "$WORKTREE/libavfilter/"
    fi
    cp "$FILES_DIR/vf_pelorus_${filter}_vulkan.c" "$WORKTREE/libavfilter/"
    install_vk_shader "$filter"
    python3 - "$WORKTREE" "$filter" <<'PY'
import sys, pathlib
root, which = pathlib.Path(sys.argv[1]), sys.argv[2]

def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))

def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))

# The libpelorus probes sit right after FFmpeg's libvmaf check. FFmpeg commit
# (179d083493) made that check one three-line statement, so the anchor is the
# line that follows it, the same before and after that commit: inserting before
# it puts the probes in the same place on both bases, and the output for the
# older base stays byte-identical.
AFTER_LIBVMAF = ('enabled libvo_amrwbenc    && { check_pkg_config libvo_amrwbenc '
                 'vo-amrwbenc vo-amrwbenc/enc_if.h E_IF_init ||\n')

# libpelorus is not an FFmpeg config component and therefore must not appear in
# _deps. The guarded probe hard-errors if it is missing, while the symbolic
# per-filter extralibs entry closes both executable links and libavfilter.pc's
# static link metadata.
def libpelorus_link(name):
    return (f'{name}_filter_extralibs="libpelorus_extralibs"\n'
            f'enabled {name}_filter && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/interop.h pel_blob_pack\n')

if which == 'deband':
    ins_before("libavfilter/allfilters.c",
               "extern const FFFilter ff_vf_perms;\n",
               "extern const FFFilter ff_vf_pelorus_deband_vulkan;\n")
    ins_before("libavfilter/Makefile",
               "OBJS-$(CONFIG_PERMS_FILTER)                  += f_perms.o\n",
               "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n")
    ins_after("configure",
              'overlay_vulkan_filter_deps="vulkan spirv_compiler"\n',
              'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n')
    ins_before("configure", AFTER_LIBVMAF,
               libpelorus_link("pelorus_deband_vulkan"))
elif which == 'analyze':
    # analyze sorts before deband alphabetically; insert ahead of it.
    ins_before("libavfilter/allfilters.c",
               "extern const FFFilter ff_vf_pelorus_deband_vulkan;\n",
               "extern const FFFilter ff_vf_pelorus_analyze_vulkan;\n")
    ins_before("libavfilter/Makefile",
               "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n",
               "OBJS-$(CONFIG_PELORUS_ANALYZE_VULKAN_FILTER) += vf_pelorus_analyze_vulkan.o vulkan.o vulkan_filter.o\n")
    ins_before("configure",
               'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n',
               'pelorus_analyze_vulkan_filter_deps="vulkan spirv_compiler"\n')
    ins_after("configure", libpelorus_link("pelorus_deband_vulkan"),
              libpelorus_link("pelorus_analyze_vulkan"))
elif which == 'denoise':
    # denoise sorts after deband alphabetically (deban < denoi); insert after it.
    ins_before("libavfilter/allfilters.c",
               "extern const FFFilter ff_vf_perms;\n",
               "extern const FFFilter ff_vf_pelorus_denoise_vulkan;\n")
    ins_after("libavfilter/Makefile",
              "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n",
              "OBJS-$(CONFIG_PELORUS_DENOISE_VULKAN_FILTER) += vf_pelorus_denoise_vulkan.o vulkan.o vulkan_filter.o\n")
    ins_after("configure",
              'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n',
              'pelorus_denoise_vulkan_filter_deps="vulkan spirv_compiler"\n')
    ins_after("configure", libpelorus_link("pelorus_analyze_vulkan"),
              libpelorus_link("pelorus_denoise_vulkan"))
else:
    sys.exit("unknown filter: " + which)
print(f"registration applied: {which}")
PY
    git -C "$WORKTREE" add -A
    commit_patch "$HERE/.commit-msg-${filter}.txt"
done

# Pelorus libavcodec edit (NOT a filter): make NVENC honor ROI side data via its
# delta-QP map. generate.sh's filter model (drop a new file + inject registration
# hunks) can't express an edit to an existing file, so this is a hand-maintained
# unified diff in files/, applied as its own commit (-> patch 0004 below).
git -C "$WORKTREE" apply "$FILES_DIR/nvenc-pelorus-roi.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-nvenc.txt"

# Pelorus libavcodec edit (NOT a filter): make Intel QSV honor ROI side data via
# its dense per-block delta-QP map (mfxExtMBQP). Same hand-maintained-diff model
# as the NVENC patch above; applied as its own commit (-> patch 0005 below).
git -C "$WORKTREE" apply "$FILES_DIR/qsv-pelorus-roi.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-qsv.txt"

# vf_pelorus_grain_estimate_vulkan (FGS parameter estimator) is committed after
# the encoder patches so it lands as patch 0006 (nvenc keeps 0004, qsv 0005, no
# renumber of a shipped artifact). Same per-filter registration model as the
# deband/analyze/denoise loop above.
cp "$FILES_DIR/vf_pelorus_grain_estimate_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "grain_estimate"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
def libpelorus_link(name):
    return (f'{name}_filter_extralibs="libpelorus_extralibs"\n'
            f'enabled {name}_filter && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/interop.h pel_blob_pack\n')
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_perms;\n",
           "extern const FFFilter ff_vf_pelorus_grain_estimate_vulkan;\n")
ins_after("libavfilter/Makefile",
          "OBJS-$(CONFIG_PELORUS_DENOISE_VULKAN_FILTER) += vf_pelorus_denoise_vulkan.o vulkan.o vulkan_filter.o\n",
          "OBJS-$(CONFIG_PELORUS_GRAIN_ESTIMATE_VULKAN_FILTER) += vf_pelorus_grain_estimate_vulkan.o vulkan.o vulkan_filter.o\n")
ins_after("configure",
          'pelorus_denoise_vulkan_filter_deps="vulkan spirv_compiler"\n',
          'pelorus_grain_estimate_vulkan_filter_deps="vulkan spirv_compiler"\n')
ins_after("configure", libpelorus_link("pelorus_denoise_vulkan"),
          libpelorus_link("pelorus_grain_estimate_vulkan"))
print("registration applied: grain_estimate")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-grain_estimate.txt"

# vf_pelorus_mc_vulkan (motion estimator) is committed last so it lands as patch
# 0007. Same per-filter registration model as the loop above. Its host-side MV
# arithmetic (Q2 -> integer-pel predictors, O(n) p95) is a private header that
# Pelorus's fast suite unit-tests directly (ffmpeg-patches/test/mc_stats_test.c).
cp "$FILES_DIR/pelorus_mc_stats.h" "$WORKTREE/libavfilter/"
cp "$FILES_DIR/vf_pelorus_mc_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "mc"
# the mc predictor pass, ADR-0260.
install_vk_shader "mc_pred" "mc"
install_vk_shader "mc_pack" "mc"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
def libpelorus_link(name):
    return (f'{name}_filter_extralibs="libpelorus_extralibs"\n'
            f'enabled {name}_filter && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/interop.h pel_blob_pack\n')
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_perms;\n",
           "extern const FFFilter ff_vf_pelorus_mc_vulkan;\n")
ins_after("libavfilter/Makefile",
          "OBJS-$(CONFIG_PELORUS_GRAIN_ESTIMATE_VULKAN_FILTER) += vf_pelorus_grain_estimate_vulkan.o vulkan.o vulkan_filter.o\n",
          "OBJS-$(CONFIG_PELORUS_MC_VULKAN_FILTER)      += vf_pelorus_mc_vulkan.o vulkan.o vulkan_filter.o\n")
ins_after("configure",
          'pelorus_grain_estimate_vulkan_filter_deps="vulkan spirv_compiler"\n',
          'pelorus_mc_vulkan_filter_deps="vulkan spirv_compiler"\n')
ins_after("configure", libpelorus_link("pelorus_grain_estimate_vulkan"),
          libpelorus_link("pelorus_mc_vulkan"))
print("registration applied: mc")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-mc.txt"

# Pelorus libavcodec edit (NOT a filter): make NVENC honor the PEL_SEC_MOTION MV
# field (emitted by 0007's vf_pelorus_mc_vulkan) via its external-ME-hint input,
# so the ASIC seeds/short-circuits its own motion search (encode SPEED, not
# quality). Same hand-maintained-diff model as the NVENC/QSV ROI patches above;
# applied as its own commit (-> patch 0008 below). Must land after 0007 (the
# producer) and after 0004 (it shares the NvencContext block 0004 introduced).
git -C "$WORKTREE" apply "$FILES_DIR/nvenc-pelorus-me-hints.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-nvenc-me-hints.txt"

# libavutil enabler (NOT Pelorus code): FFmpeg's Vulkan hwcontext turns on
# VK_KHR_video_encode_quantization_map and its videoEncodeQuantizationMap
# feature when the driver offers both. It names nothing of Pelorus, so it can go
# upstream as the first commit of the ROI-to-quantization-map pull request; it
# stays in this stack because only the patch after it uses it (#308).
# Applied as its own commit (-> patch 0009a below).
git -C "$WORKTREE" apply "$FILES_DIR/vulkan-qpmap-enabler.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-vulkan-qpmap-enabler.txt"

# Pelorus libavcodec edit (NOT a filter): make the native Vulkan-video encoders
# (h264_vulkan/hevc_vulkan/av1_vulkan) honor ROI side data via the cross-vendor
# VK_KHR_video_encode_quantization_map (delta map for CQP, emphasis map for
# CBR/VBR). Same hand-maintained-diff model as the NVENC/QSV patches above;
# applied as its own commit (-> patch 0009b below), after the enabler it needs.
# ADR-0114 Tier 2.
git -C "$WORKTREE" apply "$FILES_DIR/vulkan-pelorus-qpmap.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-vulkan.txt"

# pelorus_fgs bitstream filter (H.274 / HEVC FGC SEI inserter) lands as patch
# 0010 — the HEVC leg of the FGS round-trip the grain estimator (0006) started.
# A BSF is NOT an AVFilter: the source drops into libavcodec/bsf/ and the
# registration edits target bitstream_filters.c / bsf/Makefile / configure
# (not allfilters.c / libavfilter/Makefile). It is built on CBS (cbs_h265) and
# links libpelorus for pel_grain_aom_to_h274 in sidedata mode (ADR-0206).
cp "$FILES_DIR/h265_pelorus_fgs_bsf.c" "$WORKTREE/libavcodec/bsf/pelorus_fgs.c"
# pelorus_udu_wrap.h is included as "libavcodec/pelorus_udu_wrap.h" by pelorus_fgs.c (ADR-0210).
cp "$FILES_DIR/pelorus_udu_wrap.h" "$WORKTREE/libavcodec/"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
# bitstream_filters.c: alphabetical extern list (pcm < pelorus < pgs).
ins_before("libavcodec/bitstream_filters.c",
           "extern const FFBitStreamFilter ff_pgs_frame_merge_bsf;\n",
           "extern const FFBitStreamFilter ff_pelorus_fgs_bsf;\n")
# bsf/Makefile: alphabetical OBJS list (pcm_rechunk < pelorus_fgs < pgs_frame_merge).
ins_before("libavcodec/bsf/Makefile",
           "OBJS-$(CONFIG_PGS_FRAME_MERGE_BSF)        += bsf/pgs_frame_merge.o\n",
           "OBJS-$(CONFIG_PELORUS_FGS_BSF)            += bsf/pelorus_fgs.o\n")
# configure: alphabetical *_bsf_select list (mpeg2 < pelorus < smpte436m); the
# BSF itself is auto-discovered by find_things scanning bitstream_filters.c.
ins_before("configure",
           'smpte436m_to_eia608_bsf_select="smpte_436m"\n',
           'pelorus_fgs_bsf_select="cbs_h265"\n')
mc_link = ('pelorus_mc_vulkan_filter_extralibs="libpelorus_extralibs"\n'
           'enabled pelorus_mc_vulkan_filter && require_pkg_config libpelorus '
           '"libpelorus >= 0.2.0" pelorus/interop.h pel_blob_pack\n')
fgs_link = ('pelorus_fgs_bsf_extralibs="libpelorus_extralibs"\n'
            'enabled pelorus_fgs_bsf && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/grain_convert.h pel_grain_aom_to_h274\n')
ins_after("configure", mc_link, fgs_link)
print("registration applied: pelorus_fgs (bsf)")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-fgs-bsf.txt"

# Pelorus libavcodec edit (NOT a filter): make av1_nvenc carry the Pelorus AV1
# film-grain estimate into NVENC's hardware AV1 film-grain config so the grain
# is re-synthesized at decode instead of coded as residual — the HW-AV1 leg of
# the FGS round-trip (0010's BSF is the HEVC/H.274 leg; the AV1 software path
# round-trips via native side data). Same hand-maintained-diff model as the
# NVENC/QSV ROI + ME-hint patches above; applied as its own commit (-> patch
# 0011 below). Must land after 0006 (the grain producer) and after 0004 (it
# shares the NvencContext block 0004 introduced).
git -C "$WORKTREE" apply "$FILES_DIR/nvenc-pelorus-film-grain.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-nvenc-film-grain.txt"

# Pelorus libavcodec edit (NOT a filter): make libaom-av1 honor ROI side data via
# its segment-based AOME_SET_ROI_MAP (aom_roi_map_t) — the SW-AV1 ROI leg next to
# the NVENC/QSV dense delta-QP maps (ADR-0114 Tier 1). libaom has no dense
# per-block QP map: the bridge quantizes each frame's ROI qoffsets into <= 8
# AV1 segments (4x4-cell grid) and pushes the map per frame. Same hand-maintained
# -diff model as the NVENC/QSV ROI patches above; applied as its own commit
# (-> patch 0012 below). Independent of the encoder-specific patches, so it lands
# last to avoid renumbering any shipped artifact.
git -C "$WORKTREE" apply "$FILES_DIR/libaom-pelorus-roi.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-libaom.txt"

# Pelorus libavcodec edit (NOT a filter): make libsvtav1 (av1_svt) honor ROI side
# data via SVT-AV1's native per-superblock ROI segment map (SvtAv1RoiMapEvt /
# enable_roi_map / the ROI_MAP_EVENT priv-data node). Same hand-maintained-diff
# model as the NVENC/QSV ROI patches above; applied as its own commit (-> patch
# 0013 below). Must land after 0002 (the vf_pelorus_analyze producer); it touches
# libsvtav1.c only, so it has no dependency on the other encoder patches. The
# whole path is compile-guarded by SVT_AV1_CHECK_VERSION(1, 6, 0). ADR-0121.
git -C "$WORKTREE" apply "$FILES_DIR/svtav1-pelorus-roi.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-svtav1.txt"

# vf_pelorus_dehalo_vulkan (anime dehalo + dering) is a PURE pixel transform that
# does NOT link libpelorus (no interop emit), so its registration omits the
# require_pkg_config hunk entirely — just the deps line. Committed last so it
# lands as patch 0014. Same per-filter registration model as the deband loop.
cp "$FILES_DIR/vf_pelorus_dehalo_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "dehalo"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
# allfilters.c: alphabetical (deban < dehal < denoi) -> insert before denoise.
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_pelorus_denoise_vulkan;\n",
           "extern const FFFilter ff_vf_pelorus_dehalo_vulkan;\n")
# Makefile: insert after deband (deband < dehalo).
ins_after("libavfilter/Makefile",
          "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n",
          "OBJS-$(CONFIG_PELORUS_DEHALO_VULKAN_FILTER)  += vf_pelorus_dehalo_vulkan.o vulkan.o vulkan_filter.o\n")
# configure: deps ONLY — dehalo does not link libpelorus (no require_pkg_config).
ins_after("configure",
          'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n',
          'pelorus_dehalo_vulkan_filter_deps="vulkan spirv_compiler"\n')
print("registration applied: dehalo")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-dehalo.txt"

# vf_pelorus_aa_vulkan (anime warp-AA + line-darkening) is a PURE pixel transform
# that does NOT link libpelorus (no interop emit) -> registration is deps-only (no
# require_pkg_config). "aa" sorts first among the pelorus filters (aa < analyze),
# so it inserts ahead of analyze. Committed last -> patch 0015.
cp "$FILES_DIR/vf_pelorus_aa_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "aa"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
# allfilters.c: aa < analyze -> insert before analyze.
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_pelorus_analyze_vulkan;\n",
           "extern const FFFilter ff_vf_pelorus_aa_vulkan;\n")
# Makefile: aa < analyze -> insert before analyze.
ins_before("libavfilter/Makefile",
           "OBJS-$(CONFIG_PELORUS_ANALYZE_VULKAN_FILTER) += vf_pelorus_analyze_vulkan.o vulkan.o vulkan_filter.o\n",
           "OBJS-$(CONFIG_PELORUS_AA_VULKAN_FILTER)      += vf_pelorus_aa_vulkan.o vulkan.o vulkan_filter.o\n")
# configure: deps ONLY (aa does not link libpelorus); insert before analyze.
ins_before("configure",
           'pelorus_analyze_vulkan_filter_deps="vulkan spirv_compiler"\n',
           'pelorus_aa_vulkan_filter_deps="vulkan spirv_compiler"\n')
print("registration applied: aa")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-aa.txt"

# vf_pelorus_scenecut (scene-cut -> forced IDR) is a metadata-only consumer of
# PEL_SEC_MOTION — NOT a Vulkan filter (no shader, no _deps), but it LINKS
# libpelorus to parse the blob, so it carries the require_pkg_config hunk and a
# plain (no vulkan.o) OBJS line. Lands as patch 0016.
cp "$FILES_DIR/vf_pelorus_scenecut.c" "$WORKTREE/libavfilter/"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
def libpelorus_link(name):
    return (f'{name}_filter_extralibs="libpelorus_extralibs"\n'
            f'enabled {name}_filter && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/interop.h pel_blob_pack\n')
# allfilters.c: pelorus_scenecut sorts after pelorus_mc -> insert before perms.
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_perms;\n",
           "extern const FFFilter ff_vf_pelorus_scenecut;\n")
# Makefile: metadata-only -> plain .o (no vulkan.o), after mc.
ins_after("libavfilter/Makefile",
          "OBJS-$(CONFIG_PELORUS_MC_VULKAN_FILTER)      += vf_pelorus_mc_vulkan.o vulkan.o vulkan_filter.o\n",
          "OBJS-$(CONFIG_PELORUS_SCENECUT_FILTER)       += vf_pelorus_scenecut.o\n")
# configure: no _deps (not a Vulkan filter); use the guarded pkg-config probe and
# per-filter extralibs entry for libpelorus.
fgs_link = ('pelorus_fgs_bsf_extralibs="libpelorus_extralibs"\n'
            'enabled pelorus_fgs_bsf && require_pkg_config libpelorus '
            '"libpelorus >= 0.2.0" pelorus/grain_convert.h pel_grain_aom_to_h274\n')
ins_after("configure", fgs_link,
          libpelorus_link("pelorus_scenecut"))
print("registration applied: scenecut")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-scenecut.txt"

# vf_pelorus_deblock_vulkan (re-encode deblock/dering) is a PURE pixel transform
# that does NOT link libpelorus (deps-only registration). "deblock" sorts after
# deband, before dehalo. Committed last -> patch 0017.
cp "$FILES_DIR/vf_pelorus_deblock_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "deblock"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
def ins_after(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, anchor + line, 1))
# allfilters.c: deband < deblock < dehalo -> insert before dehalo.
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_pelorus_dehalo_vulkan;\n",
           "extern const FFFilter ff_vf_pelorus_deblock_vulkan;\n")
# Makefile: insert after deband (deband < deblock).
ins_after("libavfilter/Makefile",
          "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n",
          "OBJS-$(CONFIG_PELORUS_DEBLOCK_VULKAN_FILTER) += vf_pelorus_deblock_vulkan.o vulkan.o vulkan_filter.o\n")
# configure: deps ONLY (no libpelorus); insert after deband.
ins_after("configure",
          'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n',
          'pelorus_deblock_vulkan_filter_deps="vulkan spirv_compiler"\n')
print("registration applied: deblock")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-deblock.txt"

# vf_pelorus_borderfix_vulkan (dirty-line/border repair) is a PURE pixel transform
# that does NOT link libpelorus (deps-only registration). "borderfix" sorts after
# analyze, before deband. Committed last -> patch 0018.
cp "$FILES_DIR/vf_pelorus_borderfix_vulkan.c" "$WORKTREE/libavfilter/"
install_vk_shader "borderfix"
python3 - "$WORKTREE" <<'PY'
import sys, pathlib
root = pathlib.Path(sys.argv[1])
def ins_before(path, anchor, line):
    p = root / path; t = p.read_text()
    assert anchor in t, f"anchor missing in {path}: {anchor!r}"
    assert line.strip() not in t, f"already present in {path}: {line!r}"
    p.write_text(t.replace(anchor, line + anchor, 1))
# allfilters.c: analyze < borderfix < deband -> insert before deband.
ins_before("libavfilter/allfilters.c",
           "extern const FFFilter ff_vf_pelorus_deband_vulkan;\n",
           "extern const FFFilter ff_vf_pelorus_borderfix_vulkan;\n")
# Makefile: insert before deband.
ins_before("libavfilter/Makefile",
           "OBJS-$(CONFIG_PELORUS_DEBAND_VULKAN_FILTER)  += vf_pelorus_deband_vulkan.o vulkan.o vulkan_filter.o\n",
           "OBJS-$(CONFIG_PELORUS_BORDERFIX_VULKAN_FILTER) += vf_pelorus_borderfix_vulkan.o vulkan.o vulkan_filter.o\n")
# configure: deps ONLY (no libpelorus); insert before deband.
ins_before("configure",
           'pelorus_deband_vulkan_filter_deps="vulkan spirv_compiler"\n',
           'pelorus_borderfix_vulkan_filter_deps="vulkan spirv_compiler"\n')
print("registration applied: borderfix")
PY
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-borderfix.txt"

# Pelorus libavcodec edits (NOT filters): carry the Pelorus side-data blob
# (AV_FRAME_DATA_SEI_UNREGISTERED) into the H.264/HEVC bitstream on the encoders
# that stock FFmpeg does not cover. NVENC already has `udu_sei`; QSV (patch 0019)
# and the Vulkan Video encoders (patch 0020) gain the same-named AVOption, default
# off. Hand-maintained diffs like the ROI patches above; AV1 is not covered (no
# T.35 metadata OBU passthrough in either encoder).
git -C "$WORKTREE" apply "$FILES_DIR/qsv-pelorus-udu-sei.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-qsv-udu-sei.txt"

git -C "$WORKTREE" apply "$FILES_DIR/vulkan-pelorus-udu-sei.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-vulkan-udu-sei.txt"

# Number 0021 is retired: its libavutil/vulkan.c queue family fix is patch 0001
# of the shared series now (ADR-0185), and no shipped number moves.
#
# Pelorus libavcodec fix (NOT a filter): with udu_sei, NVENC writes every
# Pelorus blob in its zero-free carrier form (issue #284, ADR-0183) and
# hevc_nvenc strips the analyze maps from a blob that does not fit the picture's
# SEI room (issue #267, ADR-0181) and drops one that still does not fit
# (ADR-0236). The room covers the 1024-byte header limit and FFmpeg's 512-byte
# payload limit; this edit is one call right after av_memdup() and calls no
# series or nvenc.c name, so it applies with shared series patches 0003, 0004
# and 0028 and with FFmpeg's merged form (96b7f8281a). The size
# arithmetic is a private header Pelorus's fast suite unit-tests directly
# (ffmpeg-patches/test/sei_fit_test.c); the nvenc.c/nvenc.h edit is a
# hand-maintained diff like the other encoder patches (-> patch 0022).
cp "$FILES_DIR/pelorus_sei_fit.h" "$WORKTREE/libavcodec/"
git -C "$WORKTREE" apply "$FILES_DIR/nvenc-pelorus-udu-sei.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-nvenc-udu-sei.txt"

# Pelorus libavcodec fix (NOT a filter): the QSV runtime reserves a fixed SEI
# space per picture, which patch 0019's udu_sei did not guard against (issue
# #286). The budget arithmetic is a private header built on 0022's stripper
# (pelorus_sei_fit.h) that Pelorus's fast suite unit-tests directly
# (ffmpeg-patches/test/sei_fit_test.c); the qsvenc.c/qsvenc.h edit is a
# hand-maintained diff. Applied last (-> patch 0023) so no shipped patch is
# renumbered; it needs 0019 (the function it changes) and 0022 (the header).
cp "$FILES_DIR/pelorus_sei_fit_qsv.h" "$WORKTREE/libavcodec/"
git -C "$WORKTREE" apply "$FILES_DIR/qsv-pelorus-udu-sei-budget.patch"
git -C "$WORKTREE" add -A
commit_patch "$HERE/.commit-msg-qsv-udu-sei-budget.txt"

# Clean stale patches, regenerate the whole range. format-patch writes into a
# staging directory; the named patches move into $HERE below.
rm -f "$HERE"/0*.patch
OUT_ROOT="$(mktemp -d "${TMPDIR:-/tmp}/pelorus-ffmpeg-out.XXXXXX")"
# Every byte-affecting format choice is explicit. Besides full blob hashes, this
# prevents repository/global format.*, diff.*, signature, threading, prefix, and
# filename policy from changing the shipped artifacts.
git -C "$WORKTREE" \
    -c format.mboxrd=false \
    -c format.pretty=medium \
    -c format.encodeEmailHeaders=true \
    -c diff.orderFile=/dev/null \
    format-patch \
    --zero-commit --full-index --binary --default-prefix \
    --find-renames=50% --diff-algorithm=myers --indent-heuristic \
    --unified=3 --inter-hunk-context=0 \
    --stat --stat-width=80 --stat-name-width=60 --stat-graph-width=20 \
    --no-ext-diff --no-textconv --no-signature --no-thread \
    --no-cover-letter --numbered --suffix=.patch --subject-prefix=PATCH \
    --no-signoff --no-base --no-attach --no-to --no-cc --no-add-header \
    --no-from --no-force-in-body-from --no-notes --filename-max-length=64 \
    --start-number=1 --quiet -o "$OUT_ROOT" "${SERIES_TIP}..HEAD"

# Normalize auto-generated filenames to the series.txt names. format-patch
# numbers its output by position; the shipped names keep their numbers, so the
# retired 0021 leaves a gap and the mapping goes by position, not by number.
pelorus_patch_names=(
    "0001-add-vf_pelorus_deband_vulkan.patch"
    "0002-add-vf_pelorus_analyze_vulkan.patch"
    "0003-add-vf_pelorus_denoise_vulkan.patch"
    "0004-nvenc-pelorus-roi.patch"
    "0005-qsv-pelorus-roi.patch"
    "0006-add-vf_pelorus_grain_estimate_vulkan.patch"
    "0007-add-vf_pelorus_mc_vulkan.patch"
    "0008-nvenc-pelorus-me-hints.patch"
    "0009a-avutil-vulkan-enable-qpmap.patch"
    "0009b-vulkan-pelorus-qpmap.patch"
    "0010-add-pelorus_fgs_bsf.patch"
    "0011-nvenc-pelorus-film-grain.patch"
    "0012-libaom-pelorus-roi.patch"
    "0013-svtav1-pelorus-roi.patch"
    "0014-add-vf_pelorus_dehalo_vulkan.patch"
    "0015-add-vf_pelorus_aa_vulkan.patch"
    "0016-add-vf_pelorus_scenecut.patch"
    "0017-add-vf_pelorus_deblock_vulkan.patch"
    "0018-add-vf_pelorus_borderfix_vulkan.patch"
    "0019-qsv-pelorus-udu-sei.patch"
    "0020-vulkan-pelorus-udu-sei.patch"
    "0022-nvenc-pelorus-udu-sei.patch"
    "0023-qsv-pelorus-udu-sei-budget.patch"
)
pelorus_generated=("$OUT_ROOT"/0*.patch)
if [[ ${#pelorus_generated[@]} -ne ${#pelorus_patch_names[@]} ||
      ! -f "${pelorus_generated[0]}" ]]; then
    echo "ERROR: expected ${#pelorus_patch_names[@]} generated patches in $OUT_ROOT," \
        "found: ${pelorus_generated[*]}" >&2
    exit 1
fi
# Generated and shipped names live in different directories, so the move order
# does not matter; a split patch (0009a/0009b) shifts later positions down.
for (( pelorus_index = 0; pelorus_index < ${#pelorus_patch_names[@]}; pelorus_index++ )); do
    pelorus_from="${pelorus_generated[pelorus_index]}"
    pelorus_to="$HERE/${pelorus_patch_names[pelorus_index]}"
    if [[ "$(basename -- "$pelorus_from")" != "$(printf '%04d' $((pelorus_index + 1)))"-* ]]; then
        echo "ERROR: generated patch out of order: $pelorus_from" >&2
        exit 1
    fi
    if [[ -e "$pelorus_to" ]]; then
        echo "ERROR: refusing to overwrite $pelorus_to" >&2
        exit 1
    fi
    mv -- "$pelorus_from" "$pelorus_to"
done

# shellcheck source=ffmpeg-patches/patch-regen-line.sh
source "$HERE/patch-regen-line.sh"
print_patch_regen_line "$ROOT" "ffmpeg-patches/0*.patch"

echo "patch(es) regenerated in $HERE:"
ls "$HERE"/0*.patch
