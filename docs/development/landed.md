<!-- markdownlint-disable MD013 -->
# Landed so far

The build order Pelorus followed and what each step delivered. What comes next is
in the [roadmap](../roadmap.md); each release is in the
[changelog](../../CHANGELOG.md).

- [x] Step 1 — Core: `libpelorus` interop ABI + deband param contract + tests.
- [x] Step 2 — Flagship: `vf_pelorus_deband_vulkan` smart deband (Vulkan),
      build-time SPIR-V from its canonical `.comp.glsl`, side-data emission,
      patch stack against n9.0.2.
- [x] Step 3 — `vf_pelorus_analyze_vulkan`: measured banding/variance/edge stats
      (GPU reduction + readback) → interop side data.
- [x] Step 4 — Temporal denoise (`vf_pelorus_denoise_vulkan`; historical clean-reference claims not comparable ([ADR-0223](../adr/0223-noisy-source-bench-method.md), #131)).
- [x] Step 5 — FGS param estimation (`vf_pelorus_grain_estimate_vulkan`): GPU
      per-band HF-residual estimate → PEL_SEC_FILMGRAIN + native AV1 side data.
- [x] Step 6 — Motion-vector hints: `vf_pelorus_mc_vulkan` producer (0007 →
      `PEL_SEC_MOTION` + `PEL_SEC_MOTION_CONF`) + the confidence-gated denoise
      `mc=1` warp consumer and the **NVENC ME-hint consumer**
      (`-pelorus_me_hints`, patch 0008). The latter seeds NVENC's external motion
      search (encode speed only; measured 4090 case showed no gain). ADR-0116 /
      ADR-0131 / ADR-0114 Tier 3.
- [x] Step 7 — FGS round-trip: `pelorus_fgs` BSF (patch 0010) inserts the H.274
      FGC SEI into HEVC from static AVOptions (manual estimator-to-BSF mapping;
      no inline frame-side-data bridge); `av1_nvenc` carries the estimate into
      NVENC's hardware AV1 film-grain (`NV_ENC_FILM_GRAIN_PARAMS_AV1`,
      `-pelorus_film_grain`, patch 0011); AV1 software encoders round-trip via
      native side data. Per-frame HEVC + H.264/VVC legs are follow-ups
      (ADR-0117 / ADR-0118).
- [x] Step 8 — Anime dehalo: `vf_pelorus_dehalo_vulkan` (patch 0014), a
      single-pass zero-copy GPU port of HAvsFunc `DeHalo_alpha` + `FineDehalo`.
      Removes the bright/dark ring next to line-art (luma by default, with
      optional selected chroma; pure transform, no interop). Foundation of the
      planned `tune=anime` pipeline. Compile-verified
      and glslang-clean; on-content tuning + the SSIMULACRA2 / edge-region
      VMAF-NEG / CAMBI proof are follow-ups (ADR-0123 / ADR-0111).
- [x] Step 9 — Scene-cut → forced IDR: `vf_pelorus_scenecut` (patch 0016), a
      metadata-only encoder-steering consumer (NOT a Vulkan filter — no shader,
      no GPU work). It reads the `has_scene_cut` flag `vf_pelorus_mc_vulkan`
      already emits in `PEL_SEC_MOTION` and sets `pict_type=I` on cut frames, so
      the encoder opens a fresh GOP exactly at the cut. Vendor-neutral
      (`pict_type==I` honoured by x264/x265/NVENC/QSV/SVT-AV1 with no per-encoder
      patch); links libpelorus, not gated on Vulkan; runs on Vulkan frames, no
      `hwdownload` needed (ADR-0186).
      Producer + consumer + mechanism are build-verified; the end-to-end BD-rate
      A/B (cut-aligned GOPs vs periodic IDR on multi-shot content) is a documented
      follow-up — no number claimed (ADR-0126 / ADR-0111).
- Encoder steering (ADR-0114, opt-in `-pelorus_roi 1`): the `analyze roi=1`
  banding map drives dense per-block delta-QP on **NVENC** (`qpDeltaMap`, proven
  −41% banding), **QSV** (frame-owned `mfxExtMBQP` for progressive HEVC+CQP on
  runtime API 1.28 or newer;
  sanitizer/compile-complete, on-Intel-HW proof pending;
  [ADR-0146](../adr/0146-qsv-roi-frame-ownership.md)),
  and the native **Vulkan-Video** encoders via `VK_KHR_video_encode_quantization_map`
  (Tier 2; proven on an RTX 4090 for positive offsets, since that driver accepts
  no negative delta, and on RADV with Mesa 26.2 for both signs through a
  host-mapped `R32_SINT` map;
  [ADR-0166](../adr/0166-vulkan-qpmap-activation.md),
  [ADR-0182](../adr/0182-vulkan-qpmap-fill-paths.md)). The same map also steers **SVT-AV1** (`libsvtav1`) via its
  per-superblock ROI segment map (`SvtAv1RoiMapEvt`, ADR-0121, proven on hardware:
  CAMBI −1.5% at CRF 35, an honest modest gain on a mild synthetic source).
  Patches 0004 / 0005 / 0009 / 0012 (libaom) / 0013 (SVT-AV1).
- Closed-loop QP feedback (ADR-0114 step 6 / ADR-0119): new append-only interop
  section `PEL_SEC_QPREPORT` (ABI 1.1) carries the encoder's *honored* per-block
  QP/bit decisions back into the side-data blob, plus a vendor-neutral reader stub
  (`pel_qp_report_from_blocks`). The ABI + pack/parse + conformance test + stub are
  working; the libavcodec QSV per-block stat-extraction is the HW follow-up.
- Runnable QP-feedback reader (ADR-0122): a SDK-free x265 `--csv` stat reader
  (`pel_x265_csv_parse` + `pel_qp_report_from_x265_frames`) populates
  `PEL_SEC_QPREPORT` with the encoder's *actual* per-frame QP/bits/PSNR and a
  requested-vs-honored `honored_fraction` — the loop is now demonstrable
  end-to-end on the HEVC software encoder (the `tools/pelorus_qp_report`
  demonstrator; measured, not synthetic). The QSV per-block path stays HW-blocked.
- Interop ABI 1.4 (ADR-0174 / ADR-0175): `PEL_SEC_ENC_TELEMETRY` carries one
  normalised encoder-telemetry record per coded frame (native and
  H.264-equivalent QP, bits, picture type, PSNR/SSIM, optional maps, a presence
  bit per field) filled through the FFmpeg-free `pelorus/telemetry.h`. Its first
  adapters parse x265 level-1 CSV and SVT-AV1 stat files into caller-owned frame
  records; FFmpeg quality stats and caller-filled libaom C values also have adapters;
  `PEL_SEC_ENCODE_RECORD` carries the `sha256:` digest of the canonical encode
  record that VMAFx binds to a score (`pelorus/encode_record.h`); and the motion
  section names its block edge (`block_size_log2`). Layout, validation,
  canonical JSON and digests are tested; option-string parsers are a follow-up
  (#81).
- Interop ABI 1.5 (ADR-0183): a zero-free carrier form of the blob (COBS under
  its own UUID) that `h264_nvenc` and `hevc_nvenc` write, because NVENC
  truncates SEI payloads with many zero bytes (#284; rule pinned on an RTX 4090,
  driver 615.78.08); readers of decoded frames
  call `pel_blob_unwrap()`. Across 48 analyze cases on an RTX 4090 no picture
  loses its side data on either NVENC encoder (`hevc_nvenc` still strips
  maps over its budget, ADR-0181).
- Interop ABI 1.6 (ADR-0214): `PEL_SEC_QUALITY` carries time-aligned quality
  window scores from external oracles (VMAFx); `pel_quality_align` provides exact
  rational PTS matching via 64-bit integer cross-multiplication with nearest-neighbour
  joins strictly forbidden; zone emitters format contiguous shot targets into x265
  zonefile, x265 `--zones b=`, and SVT-AV1/libaom chunked segment plans (#83).
- [x] Step 10 — Anime `tune` chain: `vf_pelorus_aa_vulkan` (patch 0015) — warp
      anti-aliasing (awarpsharp2) plus optional line-darkening (FastLineDarken).
      De-jaggies line-art by warping along the gradient of a blurred edge map,
      luma by default with optional selected chroma, and side-data-free; the 2nd
      stage of the anime chain after dehalo.
- [x] Step 11 — Re-encode deblock: `vf_pelorus_deblock_vulkan` (patch 0017), a
      single-pass zero-copy GPU deblock/dering. At the prior codec's DCT block
      grid it applies a gated `[1 2 1]` low-pass, smoothing blocking so the new
      encoder does not spend bits coding it as false residual (luma by default;
      optional selected chroma). Runs early in the chain, before deband.
- [x] Step 12 — Border repair: `vf_pelorus_borderfix_vulkan` (patch 0018), a
      dirty-line / border repair pass that clamps the dirty edge band onto the
      clean interior rect — the zero-copy GPU equivalent of `fillborders=smear`.
      All planes, per-plane-pixel widths; runs first, before any other stage.
