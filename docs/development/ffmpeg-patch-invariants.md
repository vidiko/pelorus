# FFmpeg patch invariants

This page holds the detailed reference behind [`ffmpeg-patches/AGENTS.md`](../../ffmpeg-patches/AGENTS.md).
That guide is loaded into every agent session that touches the patch stack, so it keeps only the rules.
Read the matching section here before you change a patch, a shared header or a smoke test.
Section numbers match the invariant numbers in the guide. The entries keep the short agent register.

## Layout

```text
ffmpeg-patches/
├── files/                   canonical C and hand-maintained encoder diffs
│   ├── pelorus_vulkan_sample.h
│   ├── pelorus_vulkan_input.h   input layout allow list + interlace refusal
│   └── vulkan/*.comp.glsl   canonical shipped shader sources
├── .commit-msg-*.txt        synthetic commit messages
├── 0001-*.patch … 0023-*    generated cumulative patch series (23; 0021 retired, 0009a/0009b)
├── series.txt               apply order, after shared series
├── generate.sh              deterministic isolated regeneration
├── test/build-and-run.sh    pinned replay, build, link, and smoke gate
└── test/series-coexistence.sh  shared + vmafx + Pelorus order/overlap gate
```

## Invariant 2: Logical sample domain (ADR-0147)

Arithmetic filters convert storage-image values into logical sample domain
via `pelorus_vulkan_sample.h`. `FF_VK_REP_FLOAT` only normalizes against
Vulkan storage container. LSB-aligned planar 10/12-bit formats need
`sample_scale`; P010/P012 require their descriptor shift. Multiply loads
before math; divide transform results at store boundary. Quantized
P010/P012 writeback derives `code_max` from descriptor shift as
specialization constant, not push field. Denoise keeps its push block at
or below Vulkan's 128-byte guaranteed minimum. Whole-texel copies such as
borderfix: exempt (ADR-0147).

## Invariant 7: Other hand-maintained encoder diffs

Other hand-maintained encoder/bitstream diffs (NVENC ME hints, qpmap, H.274
FGS, NVENC film grain, libaom ROI, SVT-AV1 ROI): compile in their
feature-enabled configuration. Default FFmpeg build may omit those TUs.
Preserve libaom's one-shot diagnostic and non-fatal fallback while its
non-RTC `AOME_SET_ROI_MAP` path rejects map.

## Invariant 9: Number 0021 retired (ADR-0185)

Number 0021 = retired (ADR-0185). Its `ff_vk_frame_barrier()` queue
family fix (`VUID-VkImageMemoryBarrier2-image-09118`) = shared series
patch 0001. Never reuse number; never renumber 0022/0023 (docs, ADRs,
tester, `v0.4.0-rc.2` cite them). New patches append after 0023. Proof of
fix = lavapipe validation run, unchanged.

## Invariant 6: NVENC and QSV ROI patches (0004/0005)

NVENC and QSV ROI patches (0004/0005) = hand-maintained libavcodec diffs.
QSV dense `mfxExtMBQP` and stock rectangle `mfxExtEncoderROI`: mutually
exclusive. Dense MBQP eligible only when all hold:

- progressive HEVC CQP;
- runtime API 1.28 or newer;
- state cached after successful init/reset says final attached
     `mfxExtCodingOption3` buffer, after external-buffer merging, has
     `EnableMBQP` enabled.

`AVQSVContext` same-BufferId replacement owns that final value. Never
rescan `q->param.ExtParam` per frame: parameter retrieval uses transient
query list. Every other case retains stock ROI. Each dense-path frame owns
one contiguous header+map allocation through `QSVFrame::enc_ctrl` until
its surface unlocks. Never share mutable map scratch across asynchronous
frames. Size 16x16 raster from aligned `mfxFrameInfo.Width/Height`, clip
regions to visible frame, preserve zero padding, retain every
overflow/narrowing check. Build affected encoder TU with oneVPL and run
dedicated sanitizer regression (ADR-0146).

## Invariant 10: Patch 0022, NVENC `udu_sei`

Patch 0022 = Pelorus half of NVENC `udu_sei`, one call
(`pelorus_udu_carrier()`) right after `av_memdup()` in
`prepare_sei_data_array()`: blob -> zero-free carrier on `h264_nvenc` and
`hevc_nvenc` (ADR-0183); on `hevc_nvenc` blob whose carrier misses
`pel_sei_hevc_budget()` loses maps first (ADR-0181), still missing ->
dropped, `continue` (ADR-0236). Calls no series or `nvenc.c` name: applies
with series 0003/0004/0028 and with FFmpeg's merged form (`96b7f8281a`,
`nvenc_hevc_sei_size_check()`, 512-byte payload cap). Never edit series or
upstream lines. Rebase-sensitive: hook position after `av_memdup()`,
`NV_ENC_SEI_PAYLOAD` copy owned by loop.
`files/pelorus_sei_fit.h` = own frozen `v0.3.0` rules (1024 limit, 256
reserve, epb count, nal size, truncation) + `PelSeiHevcRoom` (768 nal,
512 payload; payload charged only when it fits, as upstream check frees
the rest); planted twin per rule (`scripts/plant-header.py`); map
stripping, COBS carrier encoder; mirrors
interop offsets and `interop.c` encoder; fast test `sei-fit` checks offsets
with `offsetof()` and carrier bytes against `pel_blob_carrier_encode()`.
Budget charges carrier, never blob. New section with maps -> add its fields
to `pel_sei_map_fields`, its bit to `PEL_SEI_STRIPPABLE`. GPU proof =
`test/nvenc-udu-sei-smoke.sh` (exit 77 = no NVENC/Vulkan; `build-and-run.sh`
passes skip only when `NVENC_SMOKE_SKIP` names reason; `test/named-skip.sh`,
ADR-0189). Hop smoke `test/nvenc-cuda-hop-smoke.sh` (9 chains, derived
Vulkan device `vulkan=vk@cu`, `--self-test` = old separate setup must fail
`CUDA_ERROR_INVALID_VALUE`): skip named by `NVENC_HOP_SMOKE_SKIP` (ADR-0191).
Keyframe smoke `test/vulkan-forced-keyframe-smoke.sh` (#309: 60 runs Vulkan
HEVC decode -> `hevc_vulkan -force_key_frames 2`, 30 s timeout each, hang =
fail; `--self-test` = unfixed binary must hang; no `INPUT` -> generates clip
with binary under test, missing component -> skip with name): skip named by
`KEYFRAME_SMOKE_SKIP` (ADR-0192).
Grain smoke `test/fgs-sidedata-smoke.sh` (#82: estimator -> `hevc_nvenc`,
else probed libx265 (4.3 drops UDU SEI), `-udu_sei 1` ->
`pelorus_fgs=source=sidedata`; FGC per AU,
cancel, no-section planted zero, 10-bit refusal, options pass-through):
skip named by `FGS_SMOKE_SKIP` (ADR-0206).
Grain score smoke `test/grain-score-smoke.sh` (#82: verifies
`scripts/grain-score.sh` scores decoded grain synthesis, rejects
grain-free reconstruction, strips FGC SEI, rejects missing filters):
skip named by `GRAIN_SCORE_SMOKE_SKIP` (ADR-0207).
Grain score AV1 smoke `test/grain-score-av1-smoke.sh` (#368: AV1
via libdav1d, ADR-0212): skip named by `GRAIN_SCORE_AV1_SMOKE_SKIP`.
Mc gain smoke `test/mc-gain-smoke.py` (#459, #693: median over rounds of
bsize=8 `rtime` shipped build / barrier-tree build, `FFMPEG_BIN` /
`TREE_FFMPEG_BIN`, vs per-device `test/mc-gain-record.json`; above
`(1 + ratio) / 2` = fail; driver differs from record = note, still measures;
unrecorded device = `SKIP: no guarded device` line, exit 77 only when no
device guarded; no `FFMPEG_BIN`, or guarded device without `TREE_FFMPEG_BIN`
= exit 77; identical binaries = exit 1; stub-FFmpeg decision self-test
`test/mc-gain-self-test.py`): skip named by `MC_GAIN_SKIP` (ADR-0256,
ADR-0264). `build-and-run.sh` builds the tree binary, restores the shipped
shader, relinks and requires a byte-identical shipped binary. Driver change ->
nothing to re-record; workload change -> regenerate record lines with
`--make-record --tree-ffmpeg`; never hand-edit ratios. Shader change -> run
smoke against existing record first; fail = lost gain: fix shader, never
re-record to pass.

## Invariant 12: Patch 0023, QSV `udu_sei` budget

Patch 0023 = QSV `udu_sei` SEI budget (#286). Needs 0019 (changes its
`qsvenc_add_udu_payloads()`) and 0022 (`pelorus_sei_fit.h`).
`files/pelorus_sei_fit_qsv.h` = per-picture budget (sum of `mfxPayload.BufSize`;
H.264 adds emulation prevention bytes), reuses 0022 stripper; plain blob form,
never the NVENC carrier. Budgets 4040 B HEVC, 40960 B H.264, margin under
Arc A380 limits (docs/usage/ffmpeg.md). Fast test `sei-fit` covers it.
GPU proof = `tools/tester` `sidedata_roundtrip` on `hevc_qsv`, `h264_qsv`.

## Invariant 13: Output pools (ADR-0184)

Output pools (#103, ADR-0184): six frame-writing filters (deband, denoise,
dehalo, aa, deblock, borderfix) route output pad through
`files/pelorus_vulkan_pool.h`; `tiling=drm` = DRM-modifier pool, modifier
rule in `files/pelorus_drm_modifier.h` (fast test `drm-modifier`). Both
headers enter with 0001. Never patch stock `vulkan_filter.c` or
`hwcontext_*.c` for this: P010 `GR1616` import row (0005), format list (0006)
and RADV CPU wait before map (0007) are in shared series v0.2.0; AMD driver
warning removed. Never fall back to OPTIMAL when `drm` requested. New
frame-writing filter: same option and pad.
GPU proof = `test/vulkan-drm-map-smoke.sh` (exit 77 = no binary/GPU).

## Invariant 14: vmafx-series coexistence (#160)

vmafx-series coexistence (#160): `test/series-coexistence.sh` takes a full
VMAFx checkout's `ffmpeg-patches/` directory because its reader probe also
needs `../core`; patch numbers and names = opaque `series.txt` entries.
Check shared -> vmafx -> Pelorus and reverse. `git apply --check`
before every cumulative `git apply`; any failure names patch pair, file,
hunks. Current measured result = both orders unsupported at `configure`;
never hide conflict with 3-way auto-resolution. Reader check =
`AV_FRAME_DATA_SEI_UNREGISTERED` -> `vmaf_set_perceptual_sidedata`, compiled
distorted-frame buffer flow, raw `PelorusSideData` identity/major/layout,
and reader minor <= producer minor. ABI 1.5 COBS carrier = separate,
unsupported by vmafx ABI 1.3 reader, not part of raw filtergraph check.

## Invariant 15: Input layouts (ADR-0201)

Input layouts (#188, ADR-0201): every Vulkan filter's input
`config_props` goes through `pel_vk_config_input_yuv` or
`pel_vk_config_input_yuv_rgba` (`pelorus_vulkan_input.h`); unlisted
software layout -> `AVERROR(EINVAL)` naming layout + supported list.
Spatial filters (deband, denoise, mc, dehalo, aa, deblock) call
`pel_vk_refuse_interlaced` per frame; measuring filters keep flag. New
layout = list entry + `test/vulkan-format-matrix.sh` row in same PR;
never deny list.

## Invariant 16: Plane size (ADR-0202)

Plane size (#358, ADR-0202): shaders never call `imageSize()`; NVIDIA
reports padded nv12/nv24 plane widths. Size planes with
`pel_plane_size()` (spec IDs 16-19, same in every shader); host adds
`PEL_VK_SPEC_FRAME_SIZE_COUNT` entries via `pel_vk_spec_add_frame_size`.
New spatial filter = row in matrix edge block (widths 1918, 1920).

## Invariant 17: Mc predictors (ADR-0260)

Mc predictors (ADR-0260): second shader `pelorus_mc_pred.comp.glsl`
stays bit-exact with `pel_mc_build_predictors()`; proof
`scripts/test-mc-pred-arith.py` + `test/mc-predictor-ab.py`. `meta=0`:
no per-frame host wait (exec reuse may block); next ref cloned before
submit (ref semaphore orders pass).
Third shader `pelorus_mc_pack.comp.glsl` after predictors for registered denoise.
`pelorus_mc_handoff.h` ships in 0003 (consumer precedes producer 0007).
Keep `PelorusMcPrefix` handoff offset `static_assert` valid.
`meta=1` (ADR-0262): FIFO depth <= exec pool size. Submit first, wait oldest fence,
read saved grid. Publish at emit only. Drain before status. Proof:
`test/mc-readback-ab.py`.
Ring binding (`out_seq`, `in_seq`, `held_seq`), pack setup and grid fallback: proof
`scripts/test-mc-handoff-fallback.py` (fast test `mc-handoff-fallback`), run on
the shipped code; a stale planted edit fails it, so update the edit with the code.
