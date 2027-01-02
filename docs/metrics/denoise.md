<!-- markdownlint-disable MD013 -->
# vf_pelorus_denoise_vulkan

**Stance:** `experimental` — Available for edge-preserving temporal denoise today; promotion requires a pinned-corpus four-arm comparison against encoder temporal filtering ([bench #198](https://github.com/vidiko/pelorus/issues/198); historical claims not comparable (ADR-0223, #131)).

Edge-preserving spatio-temporal denoiser, run as a zero-copy pre-encode pass in
VRAM. Removing temporally-incoherent grain before the encoder sees it is the
biggest BD-rate lever in the pipeline — the encoder would otherwise re-code the
noise as residual every frame. See [ADR-0112](../adr/0112-temporal-denoise.md)
for the design and [ADR-0111](../adr/0111-benchmark-methodology.md) for the
clean-referenced proof.

## Algorithm

`PEL_DENOISER_BILATERAL_TEMPORAL` — a single Vulkan compute pass over a **causal**
window (the current frame + *N* previous frames held in VRAM). Temporal taps are
same-coordinate by default. With `mc=1` (ADR-0131), denoise warps each tap
using motion vectors and per-block confidence from an adjacent
`pelorus_mc_vulkan` GPU handoff or from frame side data.

- **Spatial** (current frame): an NLM-lite joint bilateral whose *range* weight is
  a 3×3-patch SSD. A real edge has high patch SSD across it, so the weight
  collapses and the filter refuses to average across it — text and facial lines
  survive; flat-region noise is averaged away.
- **Temporal** (previous frames): the same-coordinate sample of each frame, gated
  by a per-pixel similarity threshold (a delta above `tcut` breaks the walk so
  motion / scene-cuts cannot ghost) and decayed by `tdecay` per frame.
- **Combine**: `num = (1−blend)·numS + blend·numT`, `den` likewise,
  `out = mix(in, num/den, strength)`.

All arithmetic runs in the logical `[0,1]` sample domain. The shader multiplies
storage-image loads by descriptor-derived `sample_scale`. At writeback on known
integer layouts it clamps and quantizes first, then returns to the storage
domain: `round(clamp(value, 0, 1) * code_max) / code_max / sample_scale`.
`code_max` is a specialization constant rather than another push field, keeping
the denoise push block at Vulkan's guaranteed 128-byte minimum. For P010/P012,
the descriptor shift is included in `sample_scale`, so this order maps the code
back into the shifted lane and leaves the low padding bits zero.

The standalone reference shader is `libpelorus/shaders/pelorus_denoise.comp`; the
filter ships the same algorithm as a build-time-compiled SPIR-V shader
(`ffmpeg-patches/files/vulkan/pelorus_*.comp.glsl`); the reference `.comp` is not a
second implementation to hand-synchronise (ADR-0143).

## Options

All thresholds are normalized in `[0,1]`, independent of bit depth. Per-plane
options follow the `{Y, Cb, Cr}` split.

| Option | Default | Range | Meaning |
| --- | --- | --- | --- |
| `sigma` | 0.03 | 0–0.5 | luma spatial range sigma (edge sensitivity) |
| `sigmac` | 0.04 | 0–0.5 | chroma spatial range sigma |
| `sigmat` | 0.05 | 0–0.5 | temporal gate bandwidth |
| `strength` | 0.30 | 0–1 | luma dry/wet mix `out = mix(in, filtered, strength)` |
| `strengthc` | 0.20 | 0–1 | chroma dry/wet mix |
| `blend` | 0.6 | 0–1 | spatial↔temporal blend (0 = spatial-only, 1 = temporal-only) |
| `tdecay` | 0.8 | 0–1 | per-frame temporal trust falloff |
| `tcut` | 0.10 | 0–0.5 | per-pixel scene-cut/fast-motion clamp |
| `patch` | 1 | 0–3 | spatial window radius (0 = temporal-only) |
| `prev` | 3 | 0–4 | temporal depth (previous frames in VRAM) |
| `protect` | on | bool | damp strength on textured regions |
| `planes` | 0xF | bitmask | physical planes to process; a selected semi-planar chroma plane contains both U and V |
| `meta` | off | bool | attach the `PEL_SEC_DENOISE` interop section (adds one GPU→host readback) |
| `mc` | off | bool | warp temporal taps with quarter-pel vectors from direct `pelorus_mc_vulkan` buffers or frame side data, gated by per-block confidence and `tcut` ([ADR-0131](../adr/0131-mc-denoise-warp.md)) |
| `tile` | off | bool | cache the current-frame spatial search window in shared memory before the NLM scan ([ADR-0134](../adr/0134-denoise-shared-mem-tile.md)). Output is **bit-identical** on every driver tested (RTX 4090, Arc A380, RADV; 8/10/12-bit, planar and semi-planar, with `mc=1`); a large throughput win on bandwidth-limited GPUs (~2.9× on an Arc A380), ~neutral on cache-rich GPUs (a 4090's L2 already absorbs the redundant fetches). Default off (flagship-first) — enable on weak / integrated / mobile GPUs |
| `lookahead` | 0 | 0–1 | forward-lookahead temporal depth ([ADR-0137](../adr/0137-denoise-forward-lookahead-cadence.md)). `1` delays output by one frame so the temporal walk also samples the **next** frame (same-coordinate, `tcut`-gated), recovering the leading frame of a held animation drawing (2s/3s cadence). `0` (default) is causal, bit-identical, no latency. Opt-in for cadence / animation content (+0.37 dB on a 2s-cadence clip); neutral on motion (the forward tap `tcut`-breaks) |
| `tiling` | optimal | optimal, drm | output pool: `optimal` is FFmpeg's pool; `drm` is a DRM-format-modifier pool that `hwmap=derive_device=vaapi` maps to VAAPI and QSV without `hwdownload` ([Vulkan output pools](../backends/vulkan-drm-modifiers.md)) |
| `drm_modifiers` | empty | up to 64, `\|`-separated | with `tiling=drm`: DRM format modifiers the consumer imports, 0x hex; empty = any usable modifier, `0x0` = LINEAR; ignored (with a warning) without `tiling=drm` |

Plane masks address physical storage planes. On NV12/P010/P012, plane 1 holds
both U and V, so selecting it denoises both components. Packed views are updated
with read-modify-write so components outside the scalar kernel remain intact.

Defaults are the conservative pre-encode preset — a safe floor the vmafx
`vmaf-tune` autotune ([ADR-0106](../adr/0106-autotune-control-plane.md)) sweeps
`sigma`/`strength` upward from against the encoded-VMAF-at-bitrate oracle.

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`, and 8-bit `rgba` (G, B and A pass through). Any other software layout stops the graph at configuration with `pelorus_denoise_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames (`AV_FRAME_FLAG_INTERLACED`) are refused with `EINVAL`, because the filter reads neighbouring rows, which belong to the other field. Deinterlace first (`bwdif_vulkan`), or mark frames that are progressive with `setfield=prog`.

## Pipeline placement

Denoise runs **before** deband so deband's flat-test sees a clean low-variance
field (not noise mistaken for texture) and re-injects its dither *after*:

```text
hwupload → pelorus_analyze → [pelorus_mc] → pelorus_denoise → pelorus_deband → (hwdownload) → encoder
```

### Motion input with `mc=1`

Put `pelorus_denoise_vulkan=mc=1` directly after `pelorus_mc_vulkan` on the
same Vulkan queue family. Denoise reads both grids from GPU buffers. Mc's
`meta=0` skips motion readback, while `meta=1` keeps the GPU handoff and
also exports motion side data. Denoise's own `meta` option controls readback
of residual statistics and defaults to off.

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
       -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan \
       -extra_hw_frames 11 -i input.mkv \
       -vf "pelorus_mc_vulkan=meta=0,pelorus_denoise_vulkan=mc=1" \
       -c:v hevc_vulkan -qp 28 direct.mkv
```

If any filter intervenes, keep mc's `meta=1` and ensure that filter preserves
`PEL_SEC_MOTION` and `PEL_SEC_MOTION_CONF`. Insert `null` to force this path.

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
       -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan \
       -extra_hw_frames 11 -i input.mkv \
       -vf "pelorus_mc_vulkan=meta=1,null,pelorus_denoise_vulkan=mc=1" \
       -c:v hevc_vulkan -qp 28 fallback.mkv
```

Denoise logs this warning once per instance on the first fallback through `null`.

```text
motion handoff unavailable (input filter is null); using the PEL_SEC_MOTION side-data path
```

Denoise also checks side data if the queue families differ or the frame has
no usable handoff entry. A queue mismatch adds `on another queue family` to
the input name in the warning. Without both grids, denoise samples the same
coordinates.

At verbose log level, check the shutdown counters to see which path ran.

```text
pelorus_mc_vulkan: frames=N host_waits=W max_pending=P
pelorus_denoise_vulkan: frames=N host_waits=W gpu_mv_handoffs=H mv_fallbacks=F
```

`P` is the peak number of mc submissions awaiting emission
([motion readback](mc.md#host-side-cost)). For `mc=1`, `H` counts GPU handoffs and `F` counts side-data lookups, even
when no usable grids were found. `W` counts each filter's explicit
`ff_vk_exec_wait` calls. Even at zero, `ff_vk_exec_start` can block on a
previous submission and teardown drains pending work
([ADR-0260](../adr/0260-mc-gpu-predictors.md)).

## Interop (`meta=1`)

Emits the pre-reserved 28-byte `PEL_SEC_DENOISE` section (append-only ABI, no
version bump): per-plane `residual_energy` (mean `|in−out|`), `applied_strength`,
`noise_sigma_estimate` (residual stddev), `psnr_vs_input`, and
`denoiser_id = PEL_DENOISER_BILATERAL_TEMPORAL`. These are telemetry for vmafx and
the autotune loop; they free-ride the denoise dispatch (one small readback).

The residual sums are exact: each workgroup reduces its residuals in shared
memory and adds one partial per statistic to 64-bit fixed-point slices (scale
2^23) of the readback buffer, so `noise_sigma_estimate` is non-zero on clean
content (it read 0 at the earlier 1e3 scale, which rounded every residual below
about 0.03 to zero in the squared sum) and cannot wrap at DCI 8K.
`scripts/test-denoise-accumulator-bounds.py` (fast suite) proves the bounds.
On the measured sigma check the estimate matches a CPU RMS of the downloaded
frames within 1.5% (8-bit) and 0.5% (10/12-bit).

## Gain envelope (honest)

The gain is concentrated where temporal averaging is valid — static / slow /
locked-off content with grain. Measured against the clean ground truth with a
stand-in temporal denoiser (ADR-0111): **−42.94% BD-rate** on high-motion BBB +
grain, **−88.94%** on a locked-off scene + grain. Fast full-frame motion sees
little benefit from the same-coordinate baseline. The shipped `mc=1` mode can
align confident moving blocks, but those historical stand-in figures predate it
and do not prove its gain. The clean-reference framing assumes the grain is
unwanted (otherwise re-synthesize it via the film-grain path). Re-prove the
current filter with both `mc=0` and `mc=1`.

## Usage

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan -extra_hw_frames 5 -i in.mkv \
  -vf "pelorus_mc_vulkan=meta=1,pelorus_denoise_vulkan=sigma=0.03:sigmat=0.05:strength=0.30:prev=3:tcut=0.10:blend=0.6:mc=1" \
  -c:v hevc_vulkan -qp 28 out.mkv
```

Verified on an RTX 4090 (exit code 0, 120 frames, no `hwdownload`, no CUDA hop).
`mc` keeps 2 frames at its default depth and `prev=3` keeps 3, hence `-extra_hw_frames 5`
([frames the filters keep](../usage/ffmpeg.md#frames-the-filters-keep--extra_hw_frames)).

NVENC zero-copy path (NVDEC → Vulkan → NVENC): with the derived Vulkan device
(`vulkan=vk@cu`), denoise passes all 120 frames without CUDA errors ([#296](https://github.com/vidiko/pelorus/issues/296),
[ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md); see [NVENC](../usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc)):

```bash
# Verified on an RTX 4090, exit code 0, NVDEC, 120 frames (default options, `prev=3`).
ffmpeg -init_hw_device cuda=cu:0 -init_hw_device vulkan=vk@cu -filter_hw_device vk \
       -hwaccel cuda -hwaccel_device cu -hwaccel_output_format cuda -extra_hw_frames 3 -i in.mkv \
       -vf "hwupload,pelorus_denoise_vulkan,hwupload=derive_device=cuda" \
       -c:v hevc_nvenc -cq 28 out.mkv
```

The software-decode alternative on the separate device setup also remains verified (120 frames):

```bash
# Verified on an RTX 4090, exit code 0, software decode, 120 frames (default options, `prev=3`).
ffmpeg -init_hw_device vulkan=vk:0,disable_multiplane=1 -filter_hw_device vk \
       -i in.mkv \
       -vf "format=nv12,hwupload,pelorus_denoise_vulkan,hwupload=derive_device=cuda" \
       -c:v hevc_nvenc -cq 28 out.mkv
```
