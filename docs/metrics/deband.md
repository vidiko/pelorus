<!-- markdownlint-disable MD013 -->
# `pelorus_deband_vulkan` — smart deband

**Stance:** `experimental` — Available for smart debanding today; promotion requires pinned-corpus BD-rate evidence that survives encoding ([bench #200](https://github.com/vidiko/pelorus/issues/200)).

This Vulkan compute filter smooths false contours that a hardware encoder can amplify. By default it adds sub-visible blue noise to help gradients survive quantization. See [Against libplacebo and neo_f3kdb](#against-libplacebo-and-neo_f3kdb) for what remains after encoding.

The filter processes `AV_PIX_FMT_VULKAN` frames entirely in VRAM. [Research 0101](../research/0101-smart-deband.md) describes the algorithm and [ADR-0102](../adr/0102-flagship-smart-deband.md) records the design decision.

## What it does

For each pixel it samples reference taps within `range` pixels at a
pseudo-random angle, decides whether the neighborhood is "flat" (per-plane
threshold), and if so blends toward the tap average — gated by a
local-variance detail mask so real texture/edges are left alone — then adds
zero-mean TPDF/blue-noise or ordered grain. Grain is added only where at least
one tap differs from the centre sample, so flat areas stay clean; taps near the
plane edge are pulled in so both taps of a pair stay inside the plane
([ADR-0225](../adr/0225-deband-step-gated-dither.md)). Output is clamped to the logical `[0,1]` sample
domain and converted back to the storage-image domain. The descriptor-derived
conversion is required because an `R16_UNORM` storage view does not by itself
normalize LSB-aligned planar 10/12-bit samples.

## Options

| Option | Type | Default | Meaning |
| --- | --- | --- | --- |
| `range` | int 1–31 | 15 | reference-sampling radius in pixels |
| `thry` | float 0–0.25 | 0.012 | luma threshold (normalized to full range) |
| `thrc` | float 0–0.25 | 0.012 | chroma threshold |
| `grainy` | float 0–0.4 | 0.006 | luma grain amplitude (≈1.5 LSB @ 8-bit) |
| `grainc` | float 0–0.4 | 0.0 | chroma grain amplitude (keep low/zero) |
| `softness` | float 0–1 | 0.5 | soft-blend transition width; `0` = hard switch |
| `detail` | float 0–0.25 | 0.06 | detail-mask activity threshold |
| `sample` | column/square/row/square_rot | square | reference-tap topology |
| `blur` | average/allrefs | average | flat-test mode |
| `dither` | none/bayer8/bluenoise | bluenoise | grain pattern |
| `dynamic` | bool | 1 | re-seed grain each frame |
| `protect` | bool | 1 | gate debanding off textured regions |
| `planes` | int bitmask | 0xF | physical planes to process; a selected semi-planar chroma plane contains both U and V |
| `meta` | bool | 0 | attach the Pelorus interop side-data blob |
| `tiling` | enum | optimal | output pool: `optimal` is FFmpeg's pool; `drm` is a DRM-format-modifier pool that `hwmap=derive_device=vaapi` maps to VAAPI and QSV without `hwdownload` ([Vulkan output pools](../backends/vulkan-drm-modifiers.md)); `optimal` or `drm` |
| `drm_modifiers` | string | empty | with `tiling=drm`: DRM format modifiers the consumer imports, 0x hex; empty = any usable modifier, `0x0` = LINEAR; ignored (with a warning) without `tiling=drm`; up to 64, `\|`-separated |

## Example

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
       -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan \
       -i input.mkv \
       -vf "pelorus_deband_vulkan=range=15:thry=0.012:dither=bluenoise:dynamic=1:protect=1" \
       -c:v hevc_vulkan -pix_fmt vulkan -qp 28 out.mkv  # or av1_vulkan
```

The filter is pure pre-processing, so it runs in front of any encoder. What it
gains or costs depends on the clip, the encoder and the settings; see
[the measured comparison](#against-libplacebo-and-neo_f3kdb).

Output: a debanded video stream; with `meta=1`, each frame additionally carries
a Pelorus side-data blob (`PEL_SEC_BANDING`) a downstream `vf_libvmaf*` can read
(see [interop ABI](../api/interop-abi.md)). The filter logs nothing on the happy
path; errors surface as a non-zero ffmpeg exit with an `[pelorus_deband_vulkan]`
message.

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`. Any other software layout stops the graph at configuration with `pelorus_deband_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames (`AV_FRAME_FLAG_INTERLACED`) are refused with `EINVAL`, because the filter reads neighbouring rows, which belong to the other field. Deinterlace first (`bwdif_vulkan`), or mark frames that are progressive with `setfield=prog`.

## Interactions & limitations

- **Requires a Vulkan hwframes context** (`AV_PIX_FMT_VULKAN` input). Pair with
  `hwupload`/`hwdownload` only at the pipeline edges; never mid-graph (it breaks
  zero-copy). See [usage/ffmpeg.md](../usage/ffmpeg.md).
- **`meta=1`** marks the banding section present with a config-derived summary;
  *measured* per-cell maps come from `vf_pelorus_analyze` (roadmap).
- **`coupling`** (all-planes-agree, requires 4:4:4) is intentionally not exposed
  yet — pre-encode wants per-plane independence.
- **VMAF caveat.** VMAF can count added dither as an error against the source, and the [score loss can persist after encoding](#against-libplacebo-and-neo_f3kdb). Judge the dither strength on the encoded clip at your target bitrate.
- **Dither and the encoder**: at low rates NVENC quantises the hashed
  `bluenoise` dither away, more so with `dynamic=1`. The pinned bench uses
  `dither=bayer8:grainy=0.012:dynamic=0`, which survives `hevc_nvenc` and
  `av1_nvenc` on `synth-banding` ([research 0283](../research/0283-deband-step-gated-dither.md)).

## Against libplacebo and neo_f3kdb

Measured after the encoder at equal bitrate, on four 8-bit 640x360 clips with `hevc_nvenc` and `av1_nvenc` ([research 0271](../research/0271-deband-encoder-in-loop.md)):

- With defaults, no tool wins overall. Of the three, Pelorus keeps the most SSIMULACRA2 in two of the eight clip and encoder pairs and the least in three. Against the unfiltered source it loses 0.03 to 0.98 on the three natural clips, and it raises CAMBI by 0.001 to 0.38 on all four.
- With the bench settings above, it lowers CAMBI by 1.2 to 2.1 on the two clips that band, and loses 1.4 to 4.8 SSIMULACRA2 there. Use them when visible contours matter more than fidelity to the source.
- On a clip without banding, leave the filter out: with defaults it lost 0.03 to 0.15 SSIMULACRA2 on `bbb` and did not lower CAMBI.

10-bit sources are not covered yet. To repeat the comparison, see [Comparing debanders after the encoder](../development/benchmarking.md#comparing-debanders-after-the-encoder-adr-0271-200).

## VMAF-measured tuning loop

Deband strength trades quality vs bitrate per content. Use vmafx as the oracle
([ADR-0106](../adr/0106-autotune-control-plane.md)):

```bash
# in-graph, one pass: deband then score against the source
ffmpeg -i src.mkv -i src.mkv -filter_complex \
  "[0:v]hwupload,pelorus_deband_vulkan=thry=0.012,hwdownload,format=p010le[pre];
   [pre][1:v]libvmaf_tune=recommend_target_vmaf=93" -f null -
# sweep thry/grainy with vmaf-tune's optimizer; pick the (quality, bitrate) winner
```

Defaults are the dark-scene preset from research 0101; raise `thry` for heavier
banding, lower `grainy` if a per-title VMAF regresses.

The subset of options `vmaf-tune` sweeps (`range`, `thry`, `thrc`, `grainy`,
`grainc`, `softness`, `detail`, `dither`, `dynamic`, `protect`) is a **frozen
control-plane contract** — see [control-plane.md](../api/control-plane.md)
([ADR-0110](../adr/0110-avoption-control-plane-contract.md)). `sample`, `blur`,
`planes`, and `meta` are intentionally out of that contract.
