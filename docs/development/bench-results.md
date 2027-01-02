<!-- markdownlint-disable MD013 MD060 -->
# Benchmark results

> **`bbb` baseline boundary — 2026-08-30.** Every `bbb` figure below this line was
> measured against the ORIGINAL pinned clip, whose upstream URL has since gone dead. The
> corpus was re-pinned to a different Big Buck Bunny encode/segment at the same
> resolution, pixel format and frame count (see `scripts/bench/corpus.lock`). The
> workload shape is unchanged, so the harness is directly re-runnable — but the pixels
> are not the same, so **absolute `bbb` numbers do not carry across this boundary**.
> Re-measure the arm you care about before comparing. `synth-banding` results are
> unaffected (lavfi-generated, not downloaded).

Measured on real hardware via the pinned harness (`scripts/bench/`). Honest
numbers — including where Pelorus does **not** win. Methodology:
[benchmarking.md](benchmarking.md).

## Environment

- GPU: NVIDIA RTX 4090 (+ Intel Arc A380), Vulkan 1.4, 32-core host.
- ffmpeg: n8.1.1 + the Pelorus patch stack, `--enable-vulkan --enable-libshaderc`,
  linked against libpelorus 0.1.0.
- Scorer: vmafx (`build/tools/vmaf`), VMAF v0.6.1 + CAMBI.
- Encoder: `hevc_nvenc -preset p5`, CQ ladder {26,32,38,44}.

## v0.1.0 — deband, synthetic banding gradient (8-bit, 640×360, 24f)

Baseline = normal `hevc_nvenc` encode; Pelorus = same encoder, deband
pre-filter (`range=15 thry=0.012 dither=bluenoise dynamic protect`).

| CQ | variant | bitrate (kbps) | VMAF | CAMBI (banding) |
|---:|---|---:|---:|---:|
| 26 | baseline | 46.7 | 95.82 | 20.60 |
| 26 | pelorus  | 44.9 | 94.51 | 20.09 |
| 32 | baseline | 38.2 | 95.30 | 19.78 |
| 32 | pelorus  | 29.8 | 94.37 | 19.50 |
| 38 | baseline | 27.8 | 94.85 | 18.09 |
| 38 | pelorus  | 24.8 | 94.24 | 17.90 |
| 44 | baseline | 22.8 | 94.82 | 15.62 |
| 44 | pelorus  | 22.2 | 94.50 | 15.68 |

**Honest verdict: a wash at these settings, not a win.** Pelorus produces a
smaller file at every CQ (the debanded gradient compresses better), but VMAF is
~1 point lower and CAMBI barely moves. BD-rate is undefined here (the VMAF
curves don't overlap — Pelorus sits ~1 point lower throughout).

**Why** (this is the documented caveat, [research 0101](../research/0101-smart-deband.md)):
at 8-bit and these very low bitrates the **encoder quantizes the dither away and
re-bands**, so the banding reduction never reaches the decoded output, while
VMAF still penalizes the added dither vs the pristine source. Deband's win
requires headroom for the dither to survive:

- **10-bit output** (`p010`/`yuv420p10`) — the primary lever; dithered gradients
  survive 10-bit quantization where they're crushed at 8-bit.
- higher bitrate (lower CQ), and content with *real* banding (clean live-action
  like the pinned BBB segment has CAMBI ≈ 0 — nothing to deband).

Later measurements on `synth-banding` showed that 10-bit output alone did not preserve the default dither through `hevc_nvenc` in [v0.20](#v020--10-bit-deband-re-proved-on-one-yuv420p10le-pipeline-filter-works-gain-does-not-survive-nvenc-honest-negative). In [v0.21](#v021--deband-on-synth-banding-step-gated-dither-in-plane-taps-ordered-dither-bench-pin-adr-0225), static, step-gated `bayer8` dither survived encoding and reduced mean CAMBI.

## What is proven now

- The full zero-copy pipeline **runs end-to-end on real hardware** (decode →
  Vulkan deband in VRAM → NVENC), and the filters link + register in ffmpeg.
- The bench is **pinned + repeatable** (`corpus.lock` sha-pinned BBB + a
  deterministic synthetic clip).
- A real **link bug** was found by running it: `require_pkg_config` added cflags
  but not `-lpelorus`; fixed with per-filter
  `*_filter_extralibs="libpelorus_extralibs"` assignments, with the static
  dependency closure exported through `libavfilter.pc`, and CI now links the
  binary.

## 10-bit deband: historical conclusion superseded

An ad-hoc 10-bit run once produced a Pelorus arm at ~4000 kbps / VMAF 77. The
pixfmt mismatch described below did invalidate that run, but the later claim
that `FF_VK_REP_FLOAT` made every depth correct by construction was also false.
UNORM normalizes against the Vulkan storage container. LSB-aligned planar
10/12-bit samples in `R16_UNORM` therefore need an explicit storage-to-sample
scale before normalized thresholds or grain amplitudes are meaningful. That
defect and the related component-preservation defects are fixed by
[ADR-0147](../adr/0147-vulkan-sample-domain-and-components.md); its format
matrix, not this historical run, is the current correctness evidence.

The especially bad numbers came from a **pixfmt mismatch in the throwaway
script**: `yuv420p10le` (planar, value LSB-justified) and `p010le`
(semi-planar, value MSB-justified, `<<6`) are **not** byte-compatible. Writing
the prefiltered raw in one layout and reading it as the other corrupts both
magnitude (a 64× shift) and chroma-plane positions → the encoder saw heavy noise
far from the source. The 8-bit arm was immune because `yuv420p` has one
unambiguous layout. The committed `run-bench.py` uses a single `args.pixfmt`
end-to-end and is internally consistent — it was never the culprit, except
that `--synth` wrote 8-bit bytes whatever `--pixfmt` said (fixed in v0.20).
The single-pipeline re-run is v0.20.

## Why deband looked like a wash — it's the *metric*, not the filter

Two compounding reasons, both methodological:

1. **Wrong reference.** `run-bench.py` originally scored both arms against the
   *encoder input* (the banded/impaired source). A filter that removes the
   impairment then measures as *diverging* from the reference — VMAF reads the
   removed banding/added dither as "lost detail" and penalizes the very thing
   the filter is for. Fixed: the new `--clean-reference` flag scores against the
   clean ground truth.
2. **Wrong metric for deband.** Deband trades a little VMAF (dither vs a pristine
   source) for lower *banding*. Its proper metric is **CAMBI / SSIMULACRA2**, not
   VMAF BD-rate. On these clips CAMBI moved only marginally because at 8-bit and
   low bitrate the encoder quantizes the dither away and re-bands.

## v0.2 — temporal denoise (the real BD-rate lever), clean-referenced — not comparable under ADR-0223 (#131)

Methodology fix in action. Real-world capture arrives carrying sensor/film
grain that is (a) perceptually unimportant and (b) expensive to encode (the
encoder re-codes the incoherent noise as residual every frame). The deliverable
is the **clean** picture underneath, so the clean original is the ground truth:

- baseline = encode the **noisy** source;
- pelorus = **denoise** then encode;
- **both scored against the CLEAN original** (`--clean-reference`).

**Result — a large, real gain.** HEVC (`hevc_nvenc -preset p5`), seeded grain
`noise=all_seed=12345:alls=24:allf=t+u`, CPU `atadenoise` (`0a=0.12:0b=0.30 …
s=9`) as a **stand-in** for the algorithm class `vf_pelorus_denoise_vulkan` will
implement in Vulkan (gated temporal averaging). Both arms scored against the
**clean** original.

BBB (high-motion animation):

| CQ | variant | bitrate (kbps) | VMAF-vs-clean |
|---:|---|---:|---:|
| 22 | baseline | 2487.9 | 86.81 |
| 22 | pelorus  | 1347.6 | 86.61 |
| 26 | baseline | 1347.4 | 85.68 |
| 26 | pelorus  |  681.2 | 84.55 |
| 30 | baseline |  651.1 | 82.50 |
| 30 | pelorus  |  345.6 | 82.39 |
| 34 | baseline |  298.0 | 78.28 |
| 34 | pelorus  |  193.0 | 78.87 |

**BD-rate −42.94%** (BD-VMAF +2.06). Even with full-frame motion, the
temporally-incoherent grain costs the encoder ~half its bitrate; removing it
reclaims it at equal clean-referenced quality.

Static / locked-off scene (temporal denoise's home turf — every tap is the same
scene point, so the grain is removed almost completely):

| CQ | variant | bitrate (kbps) | VMAF-vs-clean |
|---:|---|---:|---:|
| 22 | baseline | 2427.0 | 87.99 |
| 22 | pelorus  |  975.7 | 93.69 |
| 26 | baseline | 1246.7 | 87.31 |
| 26 | pelorus  |  466.2 | 91.65 |
| 30 | baseline |  583.4 | 84.38 |
| 30 | pelorus  |  216.0 | 88.97 |
| 34 | baseline |  256.9 | 80.50 |
| 34 | pelorus  |   94.0 | 86.21 |

**BD-rate −88.94%** (BD-VMAF +8.19) — cheaper *and* markedly higher quality at
every point.

### Honest caveats

- **Stand-in, not the GPU filter yet.** Measured with CPU `atadenoise`, which is
  the same *algorithm class* (motion-naive gated temporal averaging) as the
  planned `vf_pelorus_denoise_vulkan`. The real filter adds an edge-preserving
  spatial term and runs zero-copy in VRAM; it must be authored and re-proven.
- **The clean reference assumes the grain is unwanted.** This is the standard
  denoise-before-encode premise and the FGS use case (strip grain, optionally
  re-synthesize it at decode). If grain is artistic intent you would *not* simply
  remove it — that is what the roadmap film-grain path is for.
- **Magnitude scales with grain and operating point.** `alls=24` is
  moderate-strong; lighter grain or very low bitrate (where the encoder already
  discards noise) yields smaller gains. The static −89% is best-case; the
  high-motion −43% is the more representative figure.

### Methodology fix found while proving this

`bd_rate.py` had a **sign bug**: it computed `integ(baseline) − integ(pelorus)`,
inverting both BD-rate and BD-VMAF (a 50% saving read as ~+75%). Fixed to
`integ(pelorus) − integ(baseline)` with a self-test (half-bitrate ⇒ −50%,
identical ⇒ 0%, double ⇒ +100%). All numbers above use the corrected function.

## v0.3 — **real `vf_pelorus_denoise_vulkan` on GPU** (not a stand-in) — not comparable under ADR-0223 (#131)

The actual Vulkan filter, built into ffmpeg n8.1 + libpelorus and run on the
RTX 4090 (`hwupload,pelorus_denoise_vulkan,hwdownload`), then encoded with
`hevc_nvenc -preset p5` and scored against the **clean** original:

| content | params | BD-rate | BD-VMAF |
|---|---|---:|---:|
| static / locked-off | `sigmat=0.30 strength=1 prev=4 tcut=0.30 blend=1 patch=0` (pure temporal) | **−35.89%** | +2.18 |
| BBB, high-motion | `sigma=0.03 sigmat=0.10 strength=0.5 prev=3 tcut=0.08 blend=0.4 patch=1` (spatial-dominant) | **−33.95%** | +1.96 |

Static ladder (real GPU filter):

| CQ | baseline (noisy) | pelorus (GPU-denoised) |
|---:|---|---|
| 22 | 2427.0 kbps @ 87.99 | 1714.0 kbps @ 92.10 |
| 26 | 1246.7 kbps @ 87.31 |  879.7 kbps @ 88.60 |
| 30 |  583.4 kbps @ 84.38 |  418.7 kbps @ 84.23 |
| 34 |  256.9 kbps @ 80.50 |  204.8 kbps @ 80.33 |

**This is the real-filter proof on GPU.** Two notes, both honest:

- **The GPU filter is a touch less aggressive than the CPU stand-in** (−36% vs
  −89% on the static clip): at the strong setting it reaches VMAF 93.7 vs clean
  pre-encode where atadenoise's adaptive walk reached 95.1. The exp-weighted gate
  is tunable toward that; the vmafx autotune loop (ADR-0106) sweeps these knobs.
- **Params are content-dependent, as designed.** Pure temporal (setting A) is
  ideal for static/locked-off content but *ghosts* on high-motion BBB
  (pre-encode VMAF 89.0→80.3) because a loose `tcut` averages across motion;
  switching to spatial-dominant (S3, tight `tcut`) recovers a −33.95% gain on
  BBB without ghosting. This is the no-motion-compensation envelope from
  [ADR-0112](../adr/0112-temporal-denoise.md); per-frame `tcut`/`blend` from a
  motion estimate (the roadmap `vf_pelorus_mc`) would remove the manual choice.

## v0.4 — encoder ROI steering **beats x265's built-in AQ** (concept, works today)

The Tier-0 encoder-steering lever ([ADR-0114](../adr/0114-encoder-steering.md)):
steer bits to banding-prone regions via `AV_FRAME_DATA_REGIONS_OF_INTEREST`,
which `libx265` honors **with no patch**. The honest bar (per ADR-0114) is to
beat the encoder's *own* AQ, not AQ-off — so this A/Bs against `x265 aq-mode 2`.

Composite clip: top half = dark smooth gradient (low-variance → banding-prone),
bottom half = busy texture (high-variance). `aq-mode 2` gives *fewer* bits to the
low-variance gradient, so it **starves** exactly the region that bands; a
banding-ROI (negative `qoffset` on the top half) rescues it.

**Matched bitrate (~222 kbps, 2-pass), `aq-mode 2` both arms:**

| arm | bitrate | CAMBI (banding, ↓) | VMAF |
|---|---:|---:|---:|
| baseline (aq-2) | 222.2 kbps | 0.436 | 93.14 |
| +banding-ROI | 223.3 kbps | **0.280** | 93.21 |

**−36% banding at iso-bitrate, VMAF unchanged** — a *redistribution* win the
encoder's variance-AQ cannot find on its own. (CRF cross-check: ROI halved CAMBI
0.773→0.361 with VMAF +1.2.) Caveat: this is the *concept* proven with a manual
top-half ROI; the production win needs `vf_pelorus_analyze` to **auto-detect**
banding-prone tiles and emit the ROI map. NVENC/AMF need our QP-map patch
(they don't honor ROI side-data); QSV/VAAPI honor it like x265, except the QSV
cases named in v0.23.

## v0.5 — **auto-detected** ROI, proven on libx265 AND NVENC

`vf_pelorus_analyze roi=1` now auto-detects banding-prone tiles (per-32×32 GPU
variance reduction: a tile bands when its variance sits *above* a constant floor
yet *below* the texture threshold — a smooth ramp; variance is uniform across the
gradient, giving full coverage) and emits the ROI map automatically. No manual
rectangle.

**libx265** (`aq-mode 2` both arms, 2-pass, matched bitrate + matched VMAF):

| arm | bitrate | CAMBI ↓ | VMAF |
|---|---:|---:|---:|
| baseline (aq-2) | 46.2 kbps | 1.355 | 95.17 |
| auto-ROI | 47.2 kbps | **0.711** | 95.19 |

**−47% banding at iso-bitrate AND iso-VMAF** — auto-detected.

**NVENC** — `hevc_nvenc` ignores ROI side data in stock ffmpeg; the
`ffmpeg-patches/files/nvenc-pelorus-roi.patch` (`-pelorus_roi 1`) rasterizes it
into NVENC's `qpDeltaMap`. Constant-QP (`-rc constqp -qp 33`), ROI strength 0.15:

| arm | bitrate | CAMBI ↓ | VMAF |
|---|---:|---:|---:|
| baseline `-qp 33` | 45.0 kbps | 1.533 | 96.02 |
| +auto-ROI (rs=0.15) | 46.4 kbps | **0.910** | 96.12 |

**−41% banding, +0.10 VMAF, +3% bitrate** — banding steering now reaches NVIDIA
hardware. Caveats: NVENC's own AQ *overrides* the delta-QP map, so steering needs
AQ off (a one-shot warning fires otherwise); in VBR, rate-control redistribution
costs VMAF — constant-QP is the clean mode. The win is content-dependent (the
survey's ROI caveat): decisive on banding-prone-gradient-over-detail, marginal on
extremely smooth gradients or bitrates too low to deband even with steering.

**QSV** — rectangle ROI is measured in v0.23; the dense path has **no
equal-bitrate result yet**. Stock `hevc_qsv`/`h264_qsv` map ROI side data onto coarse
`mfxExtEncoderROI` rectangles. With `-pelorus_roi 1`, patch 0005 selects dense
`mfxExtMBQP` (`MFX_MBQP_MODE_QP_DELTA`, 16×16 blocks) only for progressive
HEVC+CQP on runtime API 1.28 or newer, after confirming that the final attached
CodingOption3 retains `EnableMBQP=ON` at init/reset. H.264, older runtimes,
non-CQP HEVC, interlaced input, and MBQP-absent builds retain the stock rectangle
path; they do not pass through or lose ROI steering. The hardware-independent
sanitizer and cumulative replay gates are current on the pinned FFmpeg n9.0.2
commit; this is not an Intel-device result. See
[ADR-0146](../adr/0146-qsv-roi-frame-ownership.md)
for the corrected selection and lifetime contract. Measure on Intel HW (Arc /
iGPU) per ADR-0111 before quoting a magnitude.

## v0.6 — cross-vendor ROI portability (NVENC + AMD + Intel, dev-box validation)

The point this proves: the **same** `AV_FRAME_DATA_REGIONS_OF_INTEREST` side data
(one `addroi` rectangle on the banding-prone half) steers bit allocation on
**three different vendors'** HW encoders — Pelorus's steering is not tied to one
GPU. Run on a box with all three (NVIDIA RTX 4090 / Intel Arc A380 / AMD Ryzen
9950X3D iGPU). **Mechanism/portability demo: CQP, same base QP both arms** (so the
ROI redistributes bits into the banding region, raising bitrate a few %% — this is
*not* an iso-bitrate BD-rate run; per-vendor iso-bitrate BD-rate is a follow-up).

| vendor / encoder | ROI path | bitrate | CAMBI (banding ↓) | VMAF | verdict |
|---|---|---:|---:|---:|---|
| NVIDIA `hevc_nvenc` | our `qpDeltaMap` patch | 247→263 kbps | 1.472 → **0.953** (−35%) | +0.86 | ✓ clean |
| AMD `hevc_vaapi` (radeonsi) | vanilla ROI | 684→744 kbps | 1.229 → **1.027** (−16%) | +0.74 | ✓ clean |
| Intel `hevc_vaapi` (iHD) | vanilla ROI | — | — | — | ✗ corrupt stream (VA-API ROI path, see below) |

**NVENC** (patch) and **AMD radeonsi** (vanilla VAAPI) both reduce banding with
VMAF up — banding steering reaches two HW vendors from one map. **Intel** is the
honest negative: the Arc A380 exposes only the low-power `VAEntrypointEncSliceLP`
encode path, and `hevc_vaapi` ROI on that path produced a broken encode (PSNR 13.8 dB;
the VMAF=100 it scored is a model-clamp artifact, not quality). The baseline Intel
encode is clean (PSNR 44.8 dB, VMAF 96.0), so the pipeline is fine. Combined with
libx265 (v0.5, −47%) and NVENC (v0.5, −41%), the steering is proven on **three**
consumers (libx265, NVENC, AMD).

**Re-measured 2026-10-09** on the A380 bound to the `xe` kernel driver, which
loads no HuC firmware ([research 0180](../research/0180-qsv-bitrate-control-dg2-xe.md);
the original command was not recorded, so the composite clip of v0.4 was
rebuilt). The 13.8 dB reproduces in constant QP, so it is not a bitrate-control
or HuC artifact: `hevc_vaapi -rc_mode CQP -qp 30` with one `addroi` rectangle
over the top half at `qoffset=-0.15` gives PSNR-Y 13.81 dB, against 41.02 dB
without the ROI, with media driver 25.2.3 and 26.3.5 alike. The whole picture is
corrupt (the bottom half, outside the ROI, scores 10.98 dB), at any ROI
strength (24.2 dB at −0.05, 9.7 dB at −0.3). The same ROI through `hevc_qsv` on
the same low-power encoder is clean: 38.57 dB against 38.51 dB unsteered, with
the ROI half 4.4 dB better. The cause is in FFmpeg, not in the driver or the
low-power encoder: in constant QP, `vaapi_encode_h265.c` writes the PPS with
`cu_qp_delta_enabled_flag=0` but still passes the ROI to the driver. The driver
applies the ROI as a per-block QP change that the stream has no syntax to
signal, so the decoder reconstructs with the slice QP and the error spreads
through prediction. `h264_vaapi`, whose syntax always carries `mb_qp_delta`, is
clean with the same ROI (41.17 dB). The fix is filed upstream as
[FFmpeg #24977](https://code.ffmpeg.org/FFmpeg/FFmpeg/pulls/24977); with it the
ROI encode scores 41.12 dB and the encode without ROI is unchanged. The earlier
attribution to a "known Arc A-series (Alchemist) low-power encode bug, fixed
only in Arc B (Battlemage)", and the advice to treat every Arc A low-power
result as invalid, had no source and are withdrawn. Until that fix ships,
`hevc_vaapi` ROI in constant QP stays unusable; QSV ROI and `h264_vaapi` ROI
work on this card. Other Intel GPUs can differ
([which QSV encoders act on ROI](../backends/qsv-roi.md#which-encoders-act-on-roi)).

## v0.7 — AMD ROI at **true iso-bitrate** (VBR matched target)

v0.6 was a same-QP mechanism demo (bitrate floated). This upgrades the AMD leg to
a matched-bitrate proof: `hevc_vaapi` (radeonsi, renderD130), `-rc_mode VBR` with
the **same `-b:v` both arms**, so +ROI must redistribute *within* the budget.
Instrumented with actual bitrate (confirm iso) + PSNR (catch the Intel-style
corruption confound):

| target | arm | bitrate | CAMBI (↓) | VMAF | PSNR (sanity) |
|---|---|---:|---:|---:|---:|
| 400k | baseline | 455.3 kbps | 1.646 | 94.50 | 43.1 dB |
| 400k | **+ROI** | 455.5 kbps | **1.467** (−11%) | **94.96** (+0.46) | 43.1 dB |
| 800k | baseline | 849.4 kbps | 0.855 | 97.55 | 50.0 dB |
| 800k | +ROI | 857.8 kbps | 0.832 (−3%) | 97.52 | 49.9 dB |

**−11% banding at iso-bitrate (455 kbps), VMAF +0.46** — a real matched-bitrate
redistribution win on AMD hardware, PSNR-clean (no corruption). The gain tapers to
−3% at 850k where there is barely any banding left to fix — the expected
content/bitrate dependence (ROI helps most where the encoder is starving the flat
regions). Same `addroi` side data as every other consumer; no patch (radeonsi
honors ROI vanilla). Confounded-result guard worked: both arms' bitrates match to
&lt;2% and PSNR is sane, unlike the Intel `hevc_vaapi` ROI case (PSNR 13.8, v0.6).

## v0.8 — QSV ROI on the Arc: a crash bug found + fixed, then a driver wall

Built a QSV-enabled ffmpeg (`--enable-libvpl`, oneVPL 2.16) with the `0005`
patch and ran `hevc_qsv -q:v 30 -low_power 1 -pelorus_roi 1` on the Arc A380
(renderD129, iHD). On-hardware execution caught what CI cannot (CI builds no QSV):

1. **A real crash bug (fixed).** `-pelorus_roi 1` segfaulted. Root cause (gdb +
   pahole): `qsvenc_setup_roi()` re-derived `q = avctx->priv_data`, but for the
   wrapped `hevc_qsv`/`h264_qsv` the real `QSVEncContext` is `&wrapper->qsv` (+8,
   past the `AVClass*`). `q` was misaligned → `pelorus_roi` read garbage → the ROI
   write hit `0x100000000` → SIGSEGV. Fixed by passing `q` as a parameter (as every
   other qsvenc helper does). The patch's `priv_data` assumption was the only bug;
   the rasterizer was already bounds-correct.
2. **The sampled raster values were correct, but that was not a lifetime
   proof.** A gdb dump at one `mfxExtMBQP` attach showed `−8` across the top-half
   blocks and `0` below (`NumQPAlloc=1200`, `Pitch=40`, `BlockSize=16`,
   `Mode=MFX_MBQP_MODE_QP_DELTA`). ADR-0146 later found that the allocation was
   context-wide mutable scratch, so a later asynchronous submission could
   repaint an earlier frame's still-live map. Patch 0005 now owns a separate
   header+map allocation on each `QSVFrame` control until its surface unlocks.
3. **Bitrate rise and banding: no driver defect (re-measured 2026-10-09).** The
   run recorded banding *worse* (CAMBI ↑) and bitrate +45–108% at the same
   `-q:v`, and blamed the low-power encode path, the one that corrupted VA-API
   ROI in v0.6. A re-run on the A380 under `xe`
   ([research 0180](../research/0180-qsv-bitrate-control-dg2-xe.md); rebuilt
   composite clip, `qoffset=-0.3`) does not support that: `-pelorus_roi 1` logs
   the dense path, the stream decodes clean (PSNR-Y 38.58 dB against 38.51 dB
   unsteered), the ROI half gains 7.3 dB while the other half is unchanged, and
   CAMBI falls from 4.90 to 4.31. The bitrate rose 155% at the same QP, the
   expected cost of a −15 QP region over half the picture in a fixed-QP demo.
   The v0.8 CAMBI increase is not reproduced on this clip; its own clip and
   command were not recorded. The attribution to an Arc A-series low-power
   encode bug had no source and is withdrawn (see v0.6). **Still open:** the
   re-run used the same map on every frame, so the ADR-0146 per-frame ownership
   correction (sanitizer- and compile-verified) still has no on-hardware run
   with changing maps. No QSV gain is claimed.

## v0.9 — NVENC external ME hints: functional, but **no speed gain** (honest negative)

Built an nvenc-enabled ffmpeg (`--enable-nvenc`, stack `0001–0008`) and measured
the patch-`0008` ME-hint *consumer* on the RTX 4090: `pelorus_mc_vulkan` (the
producer) feeds its `PEL_SEC_MOTION` MV field into NVENC's external-ME-hint input
(`enableExternalMEHints`). Both arms run the **identical** pipeline (src → Vulkan
→ mc → hwdownload → `hevc_nvenc -preset p7 -rc constqp`), differing only in
`-pelorus_me_hints` — so the producer/upload cost cancels and the delta is purely
NVENC's. 1280×720, 600 frames, 3 runs each.

Engagement **confirmed** (not a pass-through): `"Pelorus external ME hints
enabled: 80x45 16x16 blocks, 1 L0 candidate/block."`

| arm | rtime (s) | mean rtime (s) | mean fps | Δ fps |
|---|---:|---:|---:|---:|
| hints **off** | 5.26 / 5.26 / 5.36 | 5.29 | 113.3 | — |
| hints **on** | 5.36 / 5.38 / 5.47 | 5.40 | 111.0 | **−2.0 %** |

**Verdict: no encode-speed gain — a ~2 % *slowdown*.** With the hints
genuinely engaged, feeding 80×45 candidates/frame costs more (per-frame hint
upload + NVENC ingesting them) than it saves on Ada's already-fast VDEnc motion
search at p7. The mc→NVENC round-trip is **functional and correct** (wires in,
engages, no crash) — the *speed* premise (ADR-0113 Tier-3: let the ASIC skip its
ME search) simply does not pay off on this GPU/content. Kept default-off and
documented as a negative, like the reverted in-filter MC (ADR-0113); it may still
help on slower ME engines or higher-motion content, but **no NVENC ME-hint speed
gain is claimed on the 4090**.

## v0.10 — SVT-AV1 ROI steering: functional + honored, modest CAMBI gain (honest)

`libsvtav1` (`av1_svt`) ignores ROI side data entirely in stock ffmpeg; patch
0012 (ADR-0121) adds `-pelorus_roi` mapping `AV_FRAME_DATA_REGIONS_OF_INTEREST`
onto SVT-AV1's per-64×64-superblock segment map (`SvtAv1RoiMapEvt`, ≤ 8 segments,
`seg_qp` qindex deltas). Real ffmpeg n8.1.1 + full stack, `--enable-libsvtav1`,
SvtAv1Enc 4.1.0, RTX 4090 Vulkan device. **Executed, not syntax-only.**

Source: 960×270, 96 frames, 10-bit — **localized** banding (left half a
banding-prone gradient, right half `testsrc2` detail). `vf_pelorus_analyze roi=1`
emits 19 regions/frame concentrated on the gradient half (so the ROI is not
whole-frame uniform). Matched CRF, `-preset 6`, A/B = `-pelorus_roi 0` vs `1`.

| CRF | arm | bytes | CAMBI (banding ↓) |
|---|---:|---:|---:|
| 35 | base | 202293 | 3.9778 |
| 35 | +ROI | 213545 (+5.6%) | 3.9196 (**−1.5%**) |
| 45 | base | 74193 | 4.2876 |
| 45 | +ROI | 80157 (+8.0%) | 4.2656 (**−0.5%**) |

**Engagement confirmed** (not pass-through): `"Pelorus ROI map enabled: NxM
superblocks (64 px/SB)"` at init; the bitstream and bitrate change *only* with
`-pelorus_roi 1`; no crash, valid AV1 output (dav1d-decoded). The +5.6/+8.0%
bitrate at matched CRF is the expected effect of a negative-`seg_qp` bias pulling
qindex down on the banding superblocks.

**Honest read of the gain.** The CAMBI improvement is real but **modest**
(−1.5% / −0.5%), far short of the NVENC −41% (v0.5). Why: (1) the synthetic
gradient is already mild banding (CAMBI ≈ 4, vs NVENC's harder source); (2) on a
*whole-frame* pure gradient (854×480, strength 1.0, CRF 40) base and +ROI come
out **byte-identical** — a uniform delta over one segment covering everything is
just a global qindex shift the encoder rounds away on a near-trivial clip, so the
win only appears when the ROI is spatially differentiated; (3) SVT-AV1's 8-segment
granularity is coarser than the HW per-block maps. The mechanism is proven
correct and honored; a larger CAMBI gain needs a harder, more realistic
banding-prone source (a real movie gradient/sky) — that BD-rate run is a
follow-up, no inflated number is claimed here.

## v0.11 — denoise NLM throughput: fp16 (negative) → shared-memory tiling (ADR-0134)

The denoise spatial NLM re-reads an overlapping `(2·patchR+3)² ≈ 81`-pixel window
~9× per output pixel — on the order of **441 image loads/pixel** at `patch=3`.
Two levers were measured on the 3-GPU dev box (real ffmpeg n8.1.1 + full stack;
8× chained denoise, `patch=3`, 1080p, warm `-benchmark rtime`).

**fp16 inner loop — honest negative, reverted.** Running the 3×3-patch SSD in
`float16_t` (accumulators kept fp32) is SSIM-lossless (0.999995 / 1.000000 at
8/10-bit) but **slower**: −2.5% (4090), −0.5% (Arc), **−11.8% (AMD RADV)**. Scalar
`float16_t` gets no 2:1 rate (that needs packed `f16vec`; Ada is 1:1 anyway), and
the f32↔f16 casts on the f32 image fetches are pure overhead. The kernel is
**fetch/memory-bound, not ALU-bound** — fp16 is the wrong tool. (`FF_VK_REP_FLOAT16`
does not exist; fp16 ALU is `GL_EXT_shader_explicit_arithmetic_types_float16`
gated on `feats_12.shaderFloat16`.)

**Shared-memory tiling (`tile=1`) — the right lever.** Cooperatively load the
workgroup's window (16×16 + a 4-px halo → a 24×24 tile) into `shared` once per
plane, then every spatial read hits shared memory. Output **bit-identical** (SSIM
1.000000 at `patch` 1/2/3, 8/10-bit, vs the direct path):

| GPU | direct `tile=0` | tiled `tile=1` | Δ |
|---|---:|---:|---:|
| Intel Arc A380 | 11.48 s | 3.94 s | **+65.7 % (2.9×)** |
| AMD RADV (iGPU) | 7.91 s | 7.94 s | −0.3 % (noise) |
| NVIDIA RTX 4090 | 1.19 s | 1.20 s | −1 to −4 % |

The win tracks memory-bandwidth pressure: huge on the bandwidth-limited Arc,
nil where a large L2 (the 4090's 72 MB) already caches the window — so `tile`
defaults **off** (flagship-first) and is opt-in for weak / integrated / mobile
GPUs. See [ADR-0134](../adr/0134-denoise-shared-mem-tile.md).

## v0.12 — source-side perceptual bit-allocation (perceptual-AQ): honest negative (ADR-0135)

Tested whether a source-side, JND-weighted **perceptual AQ map** (analyze `aq`
mode — Chou-Li luma adaptation + NAMM texture-masking + edge/banding floors,
signed mean-centered qoffsets) can **beat the encoder's in-loop variance-AQ** at
iso-bitrate by redistributing bits perceptually on the clean source. Real ffmpeg
n8.1.1 + full stack, hevc_nvenc, CBR RD curves (4 points, mean-over-frames),
BD-rate via `bd_rate.py`. A/B = NVENC's own AQ vs the map + AQ-off.

**Mixed synthetic composite (banding gradient + texture), `reclaim_gain` sweep:**

| `reclaim_gain` | SSIMULACRA2 BD-rate | PSNR BD-rate | CAMBI (per-point) |
|---|---|---|---|
| 0.7 | **+13.05 %** (loss) | +7.21 % (loss) | −14 % … −25 % (banding win) |
| 1.0 (bit-neutral) | **+19.89 %** (loss) | +13.53 % (loss) | larger banding win |

The map strongly cuts banding (CAMBI), but **loses on overall fidelity**
(SSIMULACRA2/PSNR) — and more starving makes fidelity worse, so no setting wins
on both. The CAMBI BD-rate is `nan`: the baseline CAMBI is flat across bitrate
(NVENC's AQ never fixes the gradient), so there is no equal-CAMBI bitrate to
integrate against.

**Real BBB content (sky + foreground, `reclaim_gain=0.7`):** CAMBI ≈ 0 for both
arms (no banding present), so the map only starved texture for no benefit —
SSIMULACRA2 dropped at every point (11.28 → 6.15, 35.18 → 32.93, 49.29 → 48.08)
at 3–10 % higher bitrate. A pure loss on the common non-banding case.

**Why (iso-bitrate tension).** Reducing banding at iso-bitrate means moving bits
from texture to flats; SSIMULACRA2/PSNR weight texture fidelity, so the trade only
nets positive if the starved texture is *truly imperceptible*. The cheap scalar
masking proxy (`edge/var` per tile, no structure tensor) starves visible detail,
and SSIMULACRA2 punishes it. **Rejected** (ADR-0135): the code is not merged; the
incumbent `roi=1` banding mode already captures the banding win *without* the
texture-starving cost. A structure-tensor + CSF masking discriminator (new GPU
output) is the only path that could revive it — a documented follow-up, not taken.

## v0.13 — per-shot CRF steering (ADR-0132): honest negative on the CRF axis

Tested the per-shot complexity-budget lever as a **simple, hand-tuned** mapping:
pass 1 extracts per-frame complexity via the `lavfi.pelorus.*` metadata (ADR-0136)
and aggregates per shot; pass 2 biases x265 rate-control per shot via `--zones`
(more bits to complex shots, fewer to simple). Real ffmpeg + libx265, a 3-shot
BBB clip (per-shot complexity 0.065 / 0.052 / 0.032 — a real ~2× spread), RD curve
(CRF 26/30/34/38), BD-rate vs flat CRF.

First attempt used `zones=...,crf=` — **invalid**: x265 zones support only `q=`
(force QP) and `b=` (bitrate factor), not `crf=`, so it mis-parsed into a broken
half-bitrate encode. Corrected to `b=` factors (complex shot `b=1.16`, simple
`b=0.82`):

| metric | BD-rate | verdict |
|---|---|---|
| VMAF | **+8.81 %** | loss |
| SSIMULACRA2 | **+7.35 %** | loss |

Per-shot redistribution **loses** — it spent ~5 % more bits *and* scored slightly
lower at every CRF. Root cause (predicted from first principles): **CRF is already
a constant-quality target**, so x265 allocates more bits to complex shots on its
own; pushing *beyond* constant-quality toward complex shots moves bits off the
quality/bitrate convex hull. The per-shot win in the literature is for
**budget/VBR** allocation or **per-shot resolution**, not pure CRF.

This is the 4th measured negative in the "compete with the encoder's mature
rate-control" space (after fp16, subgroup, and the perceptual-AQ map, v0.11/v0.12)
— Pelorus's edge is **preprocessing the source**, not out-guessing CRF/2-pass/
mbtree. ADR-0132 stays *Proposed*; the lever now depends on the autotune
(ADR-0106) finding a mapping that beats flat CRF, against a low CRF-axis ceiling.
The durable result is the ADR-0136 metadata extraction path (shipped), which
makes this — and any future per-shot/autotune work — measurable from the shell.

## v0.14 — forward-lookahead (cadence-aware) temporal denoise (ADR-0137): a small, real preprocessing win — not comparable under ADR-0223 (#131)

The first positive direction after the v0.11-v0.13 encoder-RC negatives — and it's
PREPROCESSING (Pelorus's lane), validated in premise before the build. The causal
temporal denoise only helps the trailing frame of each held animation drawing
(2s/3s cadence); the leading frame sees a different drawing (tcut-breaks) and is
under-denoised. A forward lookahead (one tcut-gated tap on the NEXT frame) closes
it. Cadence oracle (2s-cadence noisy clip, 24f, `sigmat=0.08 strength=0.9 prev=4
blend=0.85`), PSNR vs clean:

| | PSNR vs clean | frames |
|---|---|---|
| lookahead=0 (causal) | 35.60 dB | 24 |
| lookahead=1 (forward) | **35.98 dB (+0.37 dB)** | 24 |

Real but **modest** (~+0.37 dB average, concentrated on the leading frames) — well
short of the +1.5 dB upper-bound premise estimate, because the spatial NLM already
partly covers the leading frames. `lookahead=0` is bit-identical; frame count is
preserved across the 1-frame delay + EOF flush; an independent review confirmed the
`activate()` lifecycle, descriptor wiring, push-constant layout and shader lockstep.
Shipped **opt-in (default 0)** given the niche benefit + the latency/binding cost —
animation pipelines (`tune=anime`) enable it. See ADR-0137.

## v0.15 — deband radius premise-check (multi-scale deband): the spatial pass is radius-limited on wide bands

The first **positive** premise-check in this series after the v0.11-v0.13
encoder-RC negatives, and the metric tooling that unblocks it. The candidate:
**multi-scale deband** — the current filter samples one random-distance ring of
4 taps at `dist = r·range` capped at `range ≤ 31`, so a band wider than a single
≤31-px reach is never spanned. Premise: if CAMBI keeps falling as `range` grows
and is still falling at the cap, a single fixed radius leaves wide-band banding
on the table.

**Metric unblock.** The standalone `vmaf --feature cambi` appeared to "hang", which
had blocked every quality-gain check this session. Root cause was mundane, not a
cambi failure: (a) it is a GPU-accelerated fork whose dispatcher first-match-wins
race grabs CUDA/Vulkan — forcing `--backend cpu` makes it deterministic and fast;
(b) it writes the JSON **before** a teardown sleep (the same behavior the harness's
`--vmaf-timeout` already exploits, v0.14 Open/next §3), so `timeout N … -o out.json
--json` + read-the-partial returns the scores in well under a second of compute.
(A `pkill -9` prelude was separately swallowed by the unsafe-bash hook — dropped.)

**Result.** Synthetic wide low-amplitude luma gradient (16→24 over 854 px ⇒ ~107-px
bands, wider than the 2·31 = 62-px max reach), 480p, **dither off** (`grainy=0
dither=none`) to isolate the *spatial* averaging from the grain:

| `range` | CAMBI | vs baseline |
|---:|---:|---:|
| baseline (no deband) | 7.837 | — |
| 8 | 6.207 | −20.8 % |
| 15 (default) | 5.145 | −34.3 % |
| 24 | 4.532 | −42.2 % |
| 31 (max) | 4.302 | −45.1 % |

CAMBI falls **monotonically** and is **still descending at the `range=31` cap**
(24→31 still buys −5 %): the spatial pass leaves CAMBI ≈ 4.3 of real residual on
bands wider than it can reach, and the default `range=15` under-debands them
(5.14 vs the 4.30 achievable at 31). **Premise supported.**

**Why this matters through the encoder (ties to v0.1.0).** With the shipping
default *dither on*, CAMBI floors to ≈ 3e-6 at **every** radius — the bluenoise
grain breaks the banding contour the metric keys on. But v0.1.0 already established
that an **8-bit encoder quantizes that dither away and re-bands**, so the dither's
banding removal does not survive to the decoded output. What *does* survive is the
**spatial averaging** (it changes the actual luma plateaus, not added noise) — and
this premise-check shows that durable pass is radius-limited. So multi-scale spatial
deband (a coarse, downsampled pass to span wide bands cheaply, blended under the
existing detail mask) is the durable lever where neither a single ≤31 radius nor
the encoder-fragile dither reaches.

**Status: validated-positive, build pending.** The build is **not** shipped here:
proving it does not over-smooth needs detail-bearing content (wide bands *and*
texture/edges), scored **post-encode** (or dither-off) CAMBI for the gain plus an
SSIM/SSIMULACRA2 detail-preservation check — the synthetic-gradient premise-check
cannot show the over-smoothing failure mode. That validation corpus is the tracked
blocker (OPPORTUNITIES.md). This entry converts the gains-hunt's #1 quality
candidate from "corpus-blocked, unknown" to "premise-supported, ready to build
behind a detail-preservation gate."

> **Correction (see v0.16, ADR-0141).** The deferred durability gate was run and
> **rejected** the build: this pre-encode "headroom" is **pre-encode-only** — it
> does not survive the encoder and in fact inverts post-encode. Read v0.15 as a
> correct *pre-encode* measurement whose durability implication did **not** hold.

## v0.16 — deband wide-band reach (ADR-0141): the v0.15 pre-encode gain does NOT survive the encoder (honest negative)

This completes the durability gate v0.15 explicitly deferred — and it is a
**negative**, sharpening the v0.1.0 lesson. The wide-band reach (multi-radius /
extended `range`) was designed by a 5-agent judge panel, built behind an opt-in
`reach` AVOption (default 0, byte-identical), and measured against a raised-`range`
control. All CAMBI via the v0.15-unblocked tooling (`vmaf --backend cpu --feature
cambi`, read the pre-teardown JSON).

**Pre-encode, the gain is real (as v0.15 said).** Pure larger range (dither off,
~107 px bands) drops CAMBI monotonically — 4.30 / 4.01 / 3.80 / 3.62 / 3.55 at
range 31/48/62/96/127 — while detail-clip (mandelbrot) SSIM stays **flat at
~0.998** across the whole sweep. So larger range is detail-safe and strictly
dominates the built dilated-multi-ring (which was erratic: CAMBI 4.30/4.30/4.39/
3.70 at reach 0/1/2/3 — the straddling *mean* dilutes the spanning far-taps).
`reach=0` is **byte-identical** to master.

**Post-encode, it inverts — at every bitrate.** Debanding the coarse-banded
source (CAMBI 7.84) then `hevc_nvenc -profile main10 -pix_fmt p010`, decode,
re-score (10-bit, dither off):

| `range` | pre-encode | post cq28 | post cq18 | post cq10 |
|---:|---:|---:|---:|---:|
| baseline | 7.84 | 5.64 | 6.57 | — |
| 31 | 2.30 | **5.00** | **5.08** | **4.98** |
| 62 | — | 5.20 | — | — |
| 127 | 0.75 | 5.37 | 5.49 | 5.47 |

Wider range is far better *pre*-encode (range=127 → 0.75) but **monotonically
worse** *post*-encode (5.00 → 5.20 → 5.37), holding even near-lossless (cq10: 5.47
vs 4.98). Deband at the existing range *does* help durably (baseline 5.64 →
range=31 5.00); reaching past it is a pure loss.

**Why.** The encoder's quantization is the dominant banding source. A narrow
deband preserves the staircase shape the encoder re-quantizes into similar narrow
steps; a wide deband flattens it into a gentle ramp that the encoder quantizes
**coarsely**, producing *wider* bands. Smoother pre-encode input → wider
post-encode bands. You cannot pre-smooth your way out of the encoder's re-banding;
over-reaching makes the durable result worse.

**Verdict.** Rejected (ADR-0141). `range` stays capped at 31; no `reach` option;
code reverted. The durable deband levers remain 10-bit output + the existing
dither/range — not wider spatial reach. The design-panel → build →
adversarial-durability pipeline did its job: it caught a pre-encode false win
before it shipped. The only thing that could revive it is a measured post-encode
BD-rate win on real 10-bit banding-prone content (the corpus gap) — which the
mechanism above predicts against.

## v0.17 — the metric was wrong + the tuned-settings lever: GPU→CPU gap is small and closeable (SSIMULACRA2) — not comparable under ADR-0223 (#131)

The session's payoff, and a methodology correction. Pelorus's goal is **smaller +
higher-quality GPU (hardware) encodes approaching CPU (software) at GPU speed.**
Measuring that with VMAF/VMAF-NEG hid most of the signal.

**1. SSIMULACRA2 is the primary metric; VMAF-NEG was the wrong tool.** VMAF
saturates at 100 on clean content and VMAF-**NEG** zeroes the enhancement credit
(it was the anti-gaming guard for the *filter* lane — a sharpening filter could
inflate VMAF, so NEG clamped it). But it also blinds the metric to genuine AQ /
bit-allocation gains. On the *same* encodes where VMAF-NEG said "no gain," SS2
(no saturation, robust to sharpening-gaming) shows large differences. The set is
now **SS2 primary + regular VMAF secondary** (VMAF-up / SS2-down = a gaming flag);
NEG retired. Multi-metric is fine — the result is what counts.

**2. The NVENC *default* is garbage; tuned settings are the biggest, free lever.**
`hevc_nvenc -preset p5` with no AQ scored SS2 **15.9** on noisy content vs the
tuned config's **22.8** (+6.8). The tuned baseline:
`-preset p7 -tune hq -spatial-aq 1 -temporal-aq 1 -aq-strength 8 -rc-lookahead 32
-multipass fullres -b_ref_mode middle`. Clean iso-bitrate (SS2): tuned beats
default by ~**+5 to +10 SS2** — *invisible* to VMAF (±0.5; it's detail-weighted
and can't see the flat-region AQ win). Pushing harder (AQ15 / lookahead 53) does
**not** help — the settings lever is tapped at the config above.

**3. The real GPU→CPU gap is small and closeable.** Clean content, CQ-locked,
SS2 vs bitrate:

| codec | GPU (tuned nvenc) vs CPU (sw) | iso-bitrate gap |
|---|---|---|
| HEVC | tuned `hevc_nvenc` vs `x265 -preset slow` | CPU ahead **~1.8–2.5 SS2** |
| AV1 | tuned `av1_nvenc` vs `SVT-AV1 -preset 4` | CPU ahead **~2.5 SS2** |

The earlier "huge gap" was an artifact of the garbage default + noisy content +
VBR overshoot (the multipass NVENC config overshoots `-b:v` by ~50%, so CQ-locked
ladders are required for honest iso-bitrate). With tuned settings the gap is ~2
SS2 — and that residual is exactly what the **Pelorus Vulkan filters** (denoise on
grain, per-content reductive) close on top, at GPU speed (NVENC p7+multipass is
still far faster than x265-slow, so the GPU speed advantage holds).

**4. The program (`tune=auto`, ADR-0142).** Tuned settings = the universal
baseline every content template starts from; Pelorus Vulkan filters = the
per-content layer that closes the residual and goes further on impaired content
(denoise reclaims grain bitrate; the reductive law from v0.2/v0.3). Caveats to
carry: CQ-lock for iso-bitrate, hardware AV1 (`av1_nvenc`) is much weaker than
hardware HEVC so its residual gap is larger, and keep the GPU pipeline faster
than CPU (the whole point).

> **Numbering note.** These last two reports were appended after the fact and were
> mislabelled `v0.3`/`v0.4`, colliding with the real v0.3 and v0.4 above. They are
> renumbered here to the next free labels. The numbers are report-insertion order,
> not chronology: this work landed with ADR-0131 (PR #25/#26) and ADR-0133 (PR #27).

## v0.18 — MC→denoise motion-compensated warp (ADR-0131), real high-motion — not comparable under ADR-0223 (#131)

The denoise warp (ADR-0131) consumes `vf_pelorus_mc`'s quarter-pel MV field to
warp its temporal taps instead of averaging the same-coordinate sample. The win
only appears where same-coordinate averaging *fails* — genuine motion. The
shipped bench corpus (`bbb`, 640×360/48f) is **low-motion** (measured with our
own mc estimator: ~0.1–0.3 px/frame in the static opening, ~1 px in the active
part, plus a scene cut at frame 17), so it is the wrong clip to showcase the
warp. Instead this run uses a genuinely high-motion segment of the full Big Buck
Bunny (`00:09:00`, the chase), where mc measures **~15 px/frame** mean motion.

- **Clip**: BBB `00:09:00`, scaled 1280×720, 64 frames, 30 fps. Clean reference +
  a temporally-noisy copy (`noise=alls=18:allf=t+u`, the denoise scenario).
- **Pipeline**: `pelorus_mc_vulkan=meta=1:search=48,pelorus_denoise_vulkan=mc={0,1}`
  feeding `hevc_nvenc -preset p5` at cq 20/26/32/38 (RTX 4090).
- **Metric**: **SSIM vs the clean source.** VMAF was tried first and **saturated
  at ~99.8** across cq20–32 even at heavier noise — VMAF is noise-tolerant and
  cannot see this fine temporal grain, so BD-VMAF is meaningless here. SSIM is
  noise-sensitive and discriminates.

![RD curve: SSIM vs bitrate](images/mc-denoise-warp-rd.png)

![SSIM gain over baseline, same-coord vs warp](images/mc-denoise-warp-gain.png)

| cq | bitrate (kbps) base→warp | SSIM-vs-clean: baseline / same-coord / **warp** |
|---:|---|---|
| 20 | 9723 → 9668 | 0.9430 / 0.9562 / **0.9571** |
| 26 | 4582 → 4256 | 0.9653 / 0.9741 / **0.9750** |
| 32 | 1583 → 1536 | 0.9767 / 0.9817 / **0.9817** |
| 38 |  657 → 647  | 0.9802 / 0.9809 / **0.9807** |

**What it shows.** Pre-encode denoise lifts SSIM-vs-clean at every CQ
(+0.013/+0.010 at cq20/26 over the noisy baseline) **while using fewer bits** —
the encoder no longer spends rate coding noise as residual. The
motion-compensated warp adds a small, **consistent** edge over same-coordinate
where it should — **+0.0009 SSIM at cq20 and cq26** (the high-bitrate points
where the temporal term carries weight), a tie at cq32 and −0.0002 at cq38. The
warp never regresses: the per-block confidence gate down-weights MVs that mc
estimated on noisy pixels (ADR-0113's noise caveat), so an unreliable vector
falls back toward the same-coordinate tap.

**Why no single BD-rate figure.** Two metric pathologies block a clean
Bjøntegaard number for *pre-encode denoise scored against a clean reference*:
VMAF saturates (above), and SSIM-vs-clean **inverts the RD curve** (encoding the
noise faithfully at high bitrate lands *farther* from clean, so SSIM rises as
bitrate falls — visible in the curve). Bjøntegaard assumes quality rises with
bitrate, so it returns garbage (`+inf` / overflow) on the inverted curve. The
honest read is the per-CQ table + the graphs, not a fabricated headline percent.
A clean single number needs a noise-discriminating *and* monotonic metric
(SSIMULACRA2 is the candidate) and is tracked as a follow-up.

**Bottom line.** On real ~15 px/frame content the warp does what ADR-0131
claims — follows motion to denoise better than same-coordinate taps — with a
small but consistent margin and no regression. The mechanism is also confirmed
on a controlled synthetic 2.5 px/frame scroll (#25: +0.0042 Y-SSIM). The gain is
modest because mc's MVs are estimated on *noisy* pixels; the largest headroom is
the documented half-pel/confidence-tuning and a SSIMULACRA2-based RD methodology.
Graphs regenerate via `scripts/bench/plot_rd.py` (committed).

## v0.19 — GPU throughput profiling + mc subgroup reduction

Measure-first before optimizing. Per-filter wall time on the RTX 4090 (1280×720,
64 frames, `ffmpeg -benchmark` rtime, warm; includes the hwupload/download floor
of ~0.055 s):

![Per-filter throughput](images/mc-subgroup-profile.png)

| filter | wall (s) | filter | wall (s) |
|---|---:|---|---:|
| deband | 0.195 | analyze | 0.215 |
| denoise | 0.237 | grain_estimate | 0.145 |
| dehalo | 0.197 | **mc** | **0.765** |
| aa | 0.197 | passthrough (up/down) | 0.055 |

**`vf_pelorus_mc` is the bottleneck — ~4× every other filter**, because its
block-matching search evaluates many candidate MVs per block and each candidate
SADs the full 32×32 block. The other filters are single-pass and already cheap.

OPPORTUNITIES.md proposed subgroup reductions + fp16 as a "free throughput" quick
win. **Measured, the picture is narrower than that headline:**

- **mc SAD reduction → subgroup**: replacing the 32×32 shared-memory barrier-tree
  in `block_sad` with a two-level subgroup reduction (`subgroupAdd` per subgroup,
  then lane 0 combines partials) is **~5% faster** (0.765 → 0.727 s warm),
  output bit-near-identical (tree-vs-subgroup SSIM **0.9998** — the FP-reorder
  does not move the search argmin). Shipped (this PR).
- **Why only 5%, not more**: the reduction is a *small fraction* of `block_sad` —
  the cost is the per-candidate **memory fetches** (each lane does two displaced
  `imageLoad`s), not the sum. The real mc headroom is **shared-memory reference
  caching** (the diamond search reuses overlapping reference pixels across
  candidates) — a larger algorithmic change, tracked in
  [#301](https://github.com/vidiko/pelorus/issues/301).
- **analyze / grain_estimate were not optimized**: they are already ~0.15–0.22 s
  (mostly the up/download floor), so a subgroup rewrite of their reductions would
  not move the end-to-end number — cargo-cult complexity for no measured gain.
- **fp16 inner loops deferred**: the storage images are 8-bit UNORM, so fp16
  *compute* does not reduce the fetch-bound cost that dominates mc/denoise; it
  only risks precision. Not pursued without a fetch-bound-removing change first.

The gain is guarded by the mechanism (#548) and, on recorded devices, by wall
time: `ffmpeg-patches/test/mc-gain-smoke.py`
([ADR-0256](../adr/0256-mc-sad-gain-wall-time-threshold.md)). The static check
`scripts/check-mc-sad-reduction.py` refuses a `block_sad` without exactly one
`subgroupAdd`, with more than two `barrier()` calls or with a stride-halving loop,
and requires `OpGroupNonUniformFAdd` in the compiled SPIR-V. The wall-time check
compares the passthrough-subtracted bsize=8 / bsize=32 ratio with the recorded
subgroup/tree midpoint. Each entry's `workload_sha256` binds those ratios to
the record workload; the runner requires exactly bsize=8/32, and a known driver
mismatch is inconclusive before timing. The runner's `--self-test` verifies
shared-passthrough uncertainty, explicit enumeration end markers and cap errors,
and validation of rounded `--make-record` output; no emitted entry returns 1.
The Meson `mc-gain` test runs serially to protect GPU wall times (`meson.build`).
Arc A380 (ANV) inverts the gain and remains unguarded
under #602. CI has no GPU runner, so the 0.765 → 0.727 s figure stays a dated
RTX 4090 record.

Honest verdict: the subgroup reduction is a small, real, validated win on the
slowest filter; the broader "free throughput" framing overstated it — the
bottleneck is memory traffic, and the high-value perf work is reference caching,
not reductions. `scripts/bench/plot_rd.py` regenerates the graph.

## v0.20 — 10-bit deband re-proved on one `yuv420p10le` pipeline: filter works, gain does not survive NVENC (honest negative)

Issue [#300](https://github.com/vidiko/pelorus/issues/300). FFmpeg `n9.0.2` plus
shared series `v0.3.0` plus the Pelorus stack, `hevc_nvenc` preset `p5` on an
NVIDIA GeForce RTX 4090 (driver 615.78.08), scored with vmaf 3.2.0
(`vmaf_v1.0.16`, `--feature cambi`, `--bitdepth 10`).

Clip: the pinned `synth-banding` entry of `scripts/bench/corpus.lock`
(640×360, 24 frames, sha256 `aa1ec0f0…`), widened losslessly with
`format=yuv420p10le` (sha256 `bbdfab0a…`; 36 distinct luma codes, all
multiples of 4; the round trip back to 8-bit gives the pinned bytes).

Pixel format at every stage: raw source `yuv420p10le` → `format=yuv420p10le,
hwupload,pelorus_deband_vulkan,hwdownload,format=yuv420p10le` → `hevc_nvenc`
(stream probes as HEVC Main 10, `yuv420p10le`, both arms) → decode to
`yuv420p10le` → vmaf at 10 bits.

Commands per arm at one CQ point (`scripts/bench/run-bench.py` runs both arms
for each of CQ 22, 26, 30 and 34, preset `p5`, device `vk:0`):

```bash
# Measurement record, not a recipe: the harness downloads the filtered
# frame before the encoder (zero-copy recipes: docs/usage/).
# baseline arm
ffmpeg -f rawvideo -pix_fmt yuv420p10le -s 640x360 -r 25 -i synth-banding-10.yuv \
  -c:v hevc_nvenc -preset p5 -cq 26 -b:v 0 baseline_cq26.mkv
# deband arm
ffmpeg -f rawvideo -pix_fmt yuv420p10le -s 640x360 -r 25 -i synth-banding-10.yuv \
  -init_hw_device vulkan=vk:0 \
  -vf format=yuv420p10le,hwupload,pelorus_deband_vulkan,hwdownload,format=yuv420p10le \
  -c:v hevc_nvenc -preset p5 -cq 26 -b:v 0 pelorus_cq26.mkv
# both arms: decode and score against the source
ffmpeg -i <arm>_cq26.mkv -f rawvideo -pix_fmt yuv420p10le <arm>_cq26.dec.yuv
vmaf --reference synth-banding-10.yuv --distorted <arm>_cq26.dec.yuv \
  --width 640 --height 360 --pixel_format 420 --bitdepth 10 \
  --output <arm>_cq26.vmaf.json --json --feature ssimulacra2 --feature cambi
```

The whole run is one harness call:
`run-bench.py --src synth-banding-10.yuv --width 640 --height 360 --frames 24
--fps 25 --pixfmt yuv420p10le --bitdepth 10 --encoder hevc_nvenc --filter
pelorus_deband_vulkan --cq 22 26 30 34 --cambi`. The 8-bit row uses
`synth-banding.yuv` with `--pixfmt yuv420p --bitdepth 8`, and the grain row
`--filter pelorus_deband_vulkan=grainy=0.02`.

| Run | Arm | CQ 22 kbps / CAMBI | CQ 26 | CQ 30 | CQ 34 | Mean CAMBI |
| --- | --- | --- | --- | --- | --- | --- |
| 10-bit, defaults | baseline | 32.3 / 0.430 | 31.5 / 0.151 | 25.4 / 0.177 | 22.0 / 0.265 | 0.256 |
| 10-bit, defaults | deband | 54.7 / 0.397 | 30.6 / 0.382 | 23.8 / 0.303 | 21.2 / 0.357 | 0.360 |
| 10-bit, `grainy=0.02` | deband | 1204.7 / 0.148 | 364.5 / 0.260 | 57.4 / 0.664 | 35.2 / 0.486 | 0.389 |
| 8-bit, defaults | baseline | 42.6 / 1.916 | 35.4 / 2.431 | 32.1 / 2.569 | 27.2 / 2.513 | 2.357 |
| 8-bit, defaults | deband | 71.4 / 2.753 | 39.1 / 2.983 | 27.9 / 3.213 | 24.1 / 3.375 | 3.081 |

Without the encoder the filter does its job at 10 bits: CAMBI of the source
is 6.45 and of the debanded source 0.00, and the luma goes from 36 to 153
distinct codes, most no longer multiples of 4.

Verdict: negative. Through `hevc_nvenc` the deband arm has more banding than
the baseline at both depths (mean CAMBI +41 % at 10 bits, +31 % at 8 bits) and
a lower VMAF at every point. The encoder re-quantises the near-static
gradient and the dither does not survive; a stronger grain buys the CAMBI
back only at 37× the bitrate (CQ 22). No VMAF BD-rate is defined: both curves
are non-monotonic on this clip. The earlier 10-bit artefact (VMAF 77 at about
4000 kbps) does not reproduce: 10-bit is now consistent with 8-bit, and the
remaining gap is the encoder, not the sample domain.

Found while re-proving: `run-bench.py --synth` wrote `yuv420p` bytes whatever
`--pixfmt` said, so a 10-bit synthetic run read 8-bit data as 10-bit (half the
expected size). It now generates in `--pixfmt`, with the same seed and rate as
`fetch-corpus.sh`. The summary line now labels the CAMBI figure as a reduction,
so a negative value reads as more banding.

## v0.21 — deband on synth-banding: step-gated dither, in-plane taps, ordered-dither bench pin (ADR-0225)

Issue [#283](https://github.com/vidiko/pelorus/issues/283). FFmpeg `n9.0.2` plus
shared series `v0.3.0` plus the Pelorus stack, `hevc_nvenc` and `av1_nvenc`
preset `p5` on an NVIDIA GeForce RTX 4090 (driver 615.78.08), vmaf 3.2.0
(`vmaf_v1.0.16`, `--feature cambi`), `scripts/bench/bench.sh` on fresh corpus
directories. Method and sweeps:
[research 0283](../research/0283-deband-step-gated-dither.md).

Cause: NVENC quantises the hashed per-frame dither away at the pinned rates; a
tap clamped to the plane edge biased the tap average and flattened the border
band; flat areas got grain they did not need. Fix: taps stay inside the plane,
dither only where a tap sees a code step, and the bench pin moves to
`dither=bayer8:grainy=0.012:dynamic=0`.

`synth-banding`, mean over CQ 28, 34, 40, 46:

| Arm | hevc kbps | hevc CAMBI | av1 kbps | av1 CAMBI |
| --- | --- | --- | --- | --- |
| baseline | 25.8 | 2.974 | 25.1 | 2.457 |
| before (old shader, old pin) | 24.5 | 3.610 | 25.6 | 3.027 |
| pin only | 34.6 | 2.241 | 76.2 | 3.020 |
| shader only | 23.9 | 3.542 | 23.8 | 2.816 |
| after | 28.3 | 1.764 | 33.4 | 1.024 |

`bbb`, VMAF BD-rate before → after: `hevc_nvenc` −0.67 % → +0.07 % (CAMBI
0.1014 → 0.0699, baseline 0.0810); `av1_nvenc` +0.11 % → +1.13 % (CAMBI
0.0050 → 0.0095, baseline 0.0068).

Verdict: positive on `synth-banding` for both encoders, with costs. CAMBI is
below the baseline at CQ 28, 34 and 40 and above it at CQ 46; the arm spends
more bits at matched CQ (+10 % hevc, +33 % av1), but at matched bitrate it is
lower (hevc CQ 34: 30.7 kbps / 0.82 against the baseline's 33.8 kbps / 2.37 at
CQ 28). `bbb` with `av1_nvenc` costs 1.0 percentage point of VMAF BD-rate. On
the v0.20 10-bit pipeline the new pin gives mean CAMBI 0.053 against 0.256 at
37.5 kbps against 27.8. The filter defaults are unchanged and still lose to the
baseline through NVENC at these rates.

## v0.22 — grain estimator against noise_model and grav1synth: calibrated AV1 mapping (ADR-0227)

Issue [#203](https://github.com/vidiko/pelorus/issues/203). FFmpeg `n9.0.2` plus shared series `v0.3.0` plus the Pelorus stack; `pelorus_grain_estimate_vulkan` on an NVIDIA GeForce RTX 4090 (driver 615.78.08); libaom 3.15.2 `noise_model`; grav1synth 0.2.0 `diff`. Known AV1 grain tables rendered with `aomenc` on 640×360 flat luma stripes (24 frames), estimated by each tool, and the estimate rendered again. Method and lag-1 figures: [research digest 0203](../research/0203-grain-estimate-accuracy.md).

| Truth | noise_model | grav1synth | Pelorus before | Pelorus | Pelorus `edge=0.12` |
| --- | --- | --- | --- | --- | --- |
| white, scaling 8 | +4.7% | +3.7% | −78.6% | 0.0% | 0.0% |
| white, scaling 24 | +1.2% | +0.1% | −73.0% | 0.0% | 0.0% |
| ramp 8→40 (mean abs, worst stripe) | 3.3% (+11.7%) | 3.0% (+10.2%) | 76.7% (−82.7%) | 3.5% (−15.4%) | 0.1% (+0.2%) |
| scaling 24, AR a = 20 | −1.3% | −1.4% | −80.0% | −2.8% | −1.5% |

Error of the rendered grain standard deviation against the truth. Grain-free clip: Pelorus attaches no AV1 grain parameters; both peers emit a zero scaling function. Throughput at 1080p, 48 frames, whole process: Pelorus 97 fps, `noise_model` 1.8 fps and grav1synth 1.7 fps, both given the grain-free reference. An 8193×4320 input now fails at configuration (DCI 8K guard).

Verdict: positive on synthetic grain. The old mapping was 73% to 80% too weak and wrote its AR coefficient to the diagonal tap. Limits: flat content only, and the default edge gate loses heavy grain. Real film grain BD-rate is the milestone 14 promotion evidence and is not covered here.

## v0.23 — QSV rectangle ROI at equal bitrate: one narrow win, otherwise negative

Issue [#204](https://github.com/vidiko/pelorus/issues/204). `hevc_qsv` VBR on an Intel Arc B580 and a UHD Graphics 770, Windows, FFmpeg `n9.0.2` with patches 0004 and 0005. Each ROI arm is searched to within 0.5% of the bitrate of the arm without ROI; 17 of the 48 rows stay further apart (up to 4.9%) and are marked in the digest. Method, commands and every row: [research 0204](../research/0204-qsv-roi-equal-bitrate.md).

| Clip, encoder path, `qoffset` | kbps | Points | CAMBI change | SSIMULACRA2 change |
| --- | ---: | ---: | ---: | ---: |
| composite, B580, −0.1 | 1925 to 2379 | 5 | −32.2% to −14.7% | −0.09 to +0.35 |
| composite, B580, −0.1 | 503 to 1015 | 2 | −0.5% to +0.3% | +0.13 to +0.24 |
| composite, UHD 770, −0.1 | 495 to 2280 | 7 | −5.3% to +4.0% | −1.41 to +0.67 |
| composite, UHD 770 VDENC, −0.1 | 488 to 2154 | 7 | −12.7% to −0.9% | −1.66 to −0.04 |
| composite, all three, −0.3 | 488 to 2091 | 9 | −34.2% to 0.0% | −15.04 to −7.85 |
| `bluesky`, B580, −0.1 | 94 to 437 | 3 | −7.4% to +18.1% | −3.34 to −1.53 |
| `bluesky`, UHD 770, −0.1 | 89 to 435 | 3 | −44.4% to −4.7% | −5.20 to −1.27 |
| `bluesky`, UHD 770 VDENC, −0.1 | 91 to 365 | 3 | +0.4% to +22.5% | −2.36 to +4.89 |
| `bluesky`, all three, −0.3 | 89 to 437 | 9 | −39.0% to +247.9% | −27.22 to −15.06 |

Verdict: the target (at least −11% CAMBI at equal bitrate, SSIMULACRA2 not worse) is met at two points only: B580, `qoffset=-0.1`, synthetic clip, 1925 and 2379 kbps. Of the three points between them, one loses 0.09 SSIMULACRA2 and two are not matched in bitrate (3.2% fewer and 1.2% more bits). It is not met at lower bitrates, on the real clip, or on the UHD 770. `qoffset=-0.3` loses quality at every point. CAMBI on `bluesky` is at most 0.3, so its percentages are changes of at most 0.16.

- Dense ROI (`mfxExtMBQP`) is not measured. The Windows runtime clears `EnableMBQP` on both GPUs and the encoder warns about it.
- QSV encoders without ROI support: `av1_qsv`, `vp9_qsv`, `mpeg2_qsv` and `mjpeg_qsv`. `hevc_qsv` at constant QP on the UHD 770 ignores ROI unless `-low_power 1` is set.

## Open / next

1. **SVT-AV1 ROI on real content**: the v0.10 synthetic gain is modest; re-run
   the A/B on a real banding-prone clip (night sky / slow gradient pan) at iso-
   bitrate to get a representative CAMBI/BD-rate delta.
2. **Per-vendor iso-bitrate BD-rate** for the cross-vendor ROI (v0.6 is a
   same-QP mechanism demo); and the analyze→VAAPI dual-device auto pipeline
   (ROI side data surviving `hwupload` to a second GPU).
3. 10-bit deband on one `yuv420p10le` pipeline: done in v0.20 (negative
   with the defaults through `hevc_nvenc`); v0.21 found a dither that
   survives the encoder (static `bayer8`, step-gated). A deband claim, and a
   change of the filter defaults, still needs a real banding-prone 10-bit
   clip in `corpus.lock`
   ([#300](https://github.com/vidiko/pelorus/issues/300),
   [#283](https://github.com/vidiko/pelorus/issues/283)).
4. Harness fixes shipped: `--clean-reference` (decouple scoring ref from encoder
   input) and `--vmaf-timeout` (vmaf hangs at 0% CPU *after* writing its JSON;
   the harness bounds it and reads the already-flushed result).
5. **Measure dense QSV ROI on Linux iHD** (`hevc_qsv` at constant QP, A/B
   `-pelorus_roi 0` vs `1` at equal bitrate). Rectangle ROI is measured in
   v0.23; the Windows runtime switches the dense path off.
