<!-- markdownlint-disable MD013 MD060 -->
# QSV ROI steering

Pelorus patch 0005 adds `-pelorus_roi` to FFmpeg's `h264_qsv` and `hevc_qsv`
encoders. It consumes standard `AV_FRAME_DATA_REGIONS_OF_INTEREST` side data.
The option defaults to `0`; enabling it prefers a dense QSV delta-QP map only
for eligible HEVC sessions where the documented oneVPL contract is complete.
It is not registered on `av1_qsv`; H.264 and HEVC are the only QSV encoders in
this patch.

## Which encoders act on ROI

Measured on Windows with an Arc B580 and a UHD Graphics 770 (2026-12-30,
[research 0204](../research/0204-qsv-roi-equal-bitrate.md)). "Ignored" means the
stream is byte-identical with and without ROI, and FFmpeg logs no warning.

| Encoder | B580, constant QP | B580, VBR | UHD 770, constant QP | UHD 770, VBR |
| --- | --- | --- | --- | --- |
| `h264_qsv` | acts | acts | acts | acts |
| `hevc_qsv` | acts | acts | **ignored** without VDENC, acts with `-low_power 1` | acts |
| `av1_qsv` | ignored | ignored | no AV1 encoder | no AV1 encoder |
| `vp9_qsv` | ignored | ignored | ignored | ignored |
| `mpeg2_qsv` | no MPEG-2 encoder | no MPEG-2 encoder | ignored | ignored |

`mjpeg_qsv` has no ROI support either.

Measure before you rely on ROI: with `hevc_qsv` VBR, `qoffset=-0.3` lowered
SSIMULACRA2 by 8 to 27 at all 18 measured points, and `qoffset=-0.1` still
lowered it at 22 of 30. Only two points met the target of at least 11% less
CAMBI at equal bitrate without a SSIMULACRA2 loss, both on the B580 with a
synthetic clip.

## Selection contract

| Input/build condition | Path used |
|---|---|
| Progressive HEVC, CQP, runtime API 1.28 or newer, MBQP headers available, final CodingOption3 has `EnableMBQP=ON` | Dense per-frame `mfxExtMBQP` with `MFX_MBQP_MODE_QP_DELTA` |
| H.264 | Stock `mfxExtEncoderROI` rectangles |
| HEVC on runtime API 1.27 or older | Stock `mfxExtEncoderROI` rectangles |
| HEVC with non-CQP rate control | Stock `mfxExtEncoderROI` rectangles |
| Interlaced HEVC session or frame | Stock `mfxExtEncoderROI` rectangles |
| Build headers older than API 1.13 | Stock `mfxExtEncoderROI` rectangles |
| Final CodingOption3 missing or `EnableMBQP` is not ON | Stock `mfxExtEncoderROI` rectangles |
| Frame has no ROI side data | No ROI ext-buffer is attached for that frame |

The dense and rectangle ext-buffers are mutually exclusive on a frame.
`mfxExtCodingOption3::EnableMBQP=ON` is a request made during initialization.
FFmpeg n9.0.2 attaches that coding-option buffer to HEVC only on runtime API
1.28 or newer. After successful init or reset, Pelorus caches whether the final
attached CodingOption3 has `EnableMBQP=ON`; an `AVQSVContext` replacement with
the field unset therefore uses stock rectangles. Frame submission consumes the
cached result because FFmpeg's later parameter-retrieval query uses a transient
ext-buffer list. oneVPL does not define a per-frame `mfxExtMBQP` query mode that
would make this a runtime capability probe. An actual hardware encode is still
required to establish that a particular implementation honors the request.

When `pelorus_roi` is on and the cached flag is off after init or reset (for
example a runtime that clears `EnableMBQP` after init, observed on Intel Windows
VPL 2.15/2.17, see [ADR-0146](../adr/0146-qsv-roi-frame-ownership.md)),
the encoder logs one `AV_LOG_WARNING` naming the cause and the rectangle
fallback. The fallback itself is unchanged; the warning is emitted once per
encoder, not per frame. Regression coverage is in
`ffmpeg-patches/test/qsv-roi-regression.c`.

## Lifetime and layout

Each dense-path frame owns one zeroed allocation containing the `mfxExtMBQP`
header followed immediately by its signed-byte `DeltaQP` array. The allocation
is attached to that frame's `mfxEncodeCtrl`. FFmpeg n9.0.2 keeps the control
object on `QSVFrame` and frees its ext-buffers only after the corresponding QSV
surface unlocks, so asynchronously queued frames never share mutable map data.

The raster uses 16x16 cells. Its width and height come from the aligned storage
domain in `mfxFrameInfo.Width` and `Height`, not only the visible dimensions.
ROI rectangles are clipped to the visible `AVFrame`; cells that cover aligned
right or bottom padding remain zero. The implementation checks frame/storage
dimensions, cell-count multiplication, allocation-size addition, and narrowing
to oneVPL's 32-bit `Pitch` and `NumQPAlloc` fields before allocating or writing.
The first ROI in the side-data list keeps FFmpeg's established precedence when
regions overlap.

## Usage

Use runtime API 1.28 or newer with progressive HEVC+CQP when dense steering is
wanted:

```bash
LIBVA_DRIVER_NAME=iHD ffmpeg -init_hw_device vaapi=va:/dev/dri/renderD130 -init_hw_device vulkan=vk@va \
  -hwaccel vaapi -hwaccel_device va -hwaccel_output_format vaapi -i input.mkv \
  -vf "hwmap=derive_device=vulkan,pelorus_analyze_vulkan=roi=1,pelorus_deband_vulkan=tiling=drm,hwmap=derive_device=vaapi,format=vaapi,hwmap=derive_device=qsv,format=qsv" \
  -c:v hevc_qsv -q:v 30 -pelorus_roi 1 output.mkv
```

Verified on an Arc A380 (exit code 0, 120 frames, no `hwdownload`; the encoder
log says `Pelorus ROI: requesting per-frame HEVC delta-QP maps (mfxExtMBQP)`).
`analyze` passes its input through, so a writing filter with `tiling=drm` comes
last. This path is 8-bit NV12: P010 into VAAPI and QSV is not working
([Vulkan output pools](vulkan-drm-modifiers.md)).

`-q:v 30` sets FFmpeg's QScale flag as well as the quality value, so
`select_rc_mode()` actually selects QSV CQP. `-global_quality 30` by itself
selects ICQ and therefore takes the stock rectangle fallback, not dense MBQP.

H.264, an older runtime, or another HEVC rate-control mode is valid, but
`-pelorus_roi 1` then selects the stock rectangle path and emits a diagnostic
explaining why. The option itself does not turn unsupported dense cases into a
no-op, but the encoder can still ignore the rectangles: a UHD Graphics 770 under
Windows does so for `hevc_qsv` at constant QP unless `-low_power 1` is set
([table above](#which-encoders-act-on-roi)). The diagnostic does not report that
case.

## Arc A-series on the `xe` kernel driver

On DG2 (Arc A-series) bound to `xe`, which loads no HuC firmware, constant QP
is the only hardware rate control that works, so the dense path is available
there. Bitrate control needs `-extbrc 1` (oneVPL's software bitrate control,
CBR or VBR, `h264_qsv` and `hevc_qsv` only); that session is not constant QP,
so `-pelorus_roi 1` uses the stock rectangles. Set `LIBVA_DRIVER_NAME=iHD` when
the environment names another VA driver. Details and device options:
[Intel Arc A-series on the `xe` kernel driver](../usage/ffmpeg.md#intel-arc-a-series-on-the-xe-kernel-driver-bitrate-control).

On an A380 under `xe` (2026-10-09, [research 0180](../research/0180-qsv-bitrate-control-dg2-xe.md)),
a 60-frame `hevc_qsv -low_power 1 -q:v 30 -pelorus_roi 1` encode logged the
dense path, decoded clean (PSNR-Y 38.58 dB against 38.51 dB unsteered) and
raised the ROI half by 7.3 dB. The ROI was the same on every frame, so that run
does not test per-frame map ownership.

## Deterministic validation

The hardware-independent regression reads the immutable FFmpeg n9.0.2 tag and
commit from root `build-config.env`, requires an explicit local checkout, and
verifies that its namespaced tag peels to the configured commit. It applies
patches 0001-0004 plus the source-of-truth QSV diff in a hook-neutralized,
run-scoped worktree, runs the dense-map test under ASan/UBSan, and compiles the
QSV translation units with MBQP both present and forced absent:

```bash
FFMPEG_REPO=/path/to/ffmpeg bash ffmpeg-patches/test/qsv-roi-regression.sh
```

It verifies two simultaneously live frame maps, runtime 1.27 stock fallback
versus 1.28 dense selection, final CodingOption3 replacement with
`EnableMBQP` unset versus enabled, aligned storage padding, overlap precedence,
malformed side data, invalid dimensions, interlaced selection, and both
compile-time branches. CI runs it in the `ffmpeg-stack` job of
`.github/workflows/ci.yml` (step "QSV ROI regression"), and
`scripts/check-ci-test-wiring.py` fails when a program under
`ffmpeg-patches/test/` is run by no workflow or Meson test. It does not replace
an asynchronous on-hardware encode test. The harness was also exercised with hostile checkout/applypatch hooks;
the hooks did not run and the owned worktree and scratch directory were removed.

See [ADR-0146](../adr/0146-qsv-roi-frame-ownership.md) and the focused
[research digest](../research/0146-qsv-roi-frame-ownership.md).
