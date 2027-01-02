<!-- markdownlint-disable MD013 -->
# `pelorus_aa_vulkan` — anime warp anti-aliasing + line-darkening

**Stance:** `experimental` — Available for anime line-art anti-aliasing today; promotion requires pinned-corpus anti-aliasing quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)).

A single-pass Vulkan compute filter that removes the stair-stepped aliasing
("jaggies") anime line-art accumulates through repeated scale/encode, and
optionally darkens real lines so they stay crisp. A zero-copy GPU port of
**awarpsharp2** (warp-based AA) + **FastLineDarken** (line-darkening). It
operates on `AV_PIX_FMT_VULKAN` frames and never leaves VRAM. Descriptor-derived
storage-to-sample conversion makes its normalized arithmetic independent of
the integer storage layout. Decision:
[ADR-0124](../adr/0124-anime-aa.md).

## What it does

Anti-aliasing processes **luma by default** (`planes=0x1`). Chroma passes
through under that default, but selecting a chroma plane applies the same
operation; selecting the semi-planar NV12/P010/P012 chroma plane processes both
U and V. Per selected component, in one pass:

1. **Blurred edge-strength map.** A Sobel magnitude per pixel is clamped to a
   ceiling (`thresh`) and averaged over a `(2·blur+1)²` box to produce a smooth
   edge-strength field.
2. **Warp.** The central-difference gradient of that field points toward the
   nearest line. The sampling position is displaced by `depth ×` that gradient
   and the selected source component is **bilinearly resampled** at the displaced position —
   pulling stair-stepped samples onto the line (anti-aliasing + slight thinning)
   with no high-pass ringing.
3. **Optional line-darkening.** When `darkstr > 0`, a pixel whose Sobel
   magnitude exceeds `edge` is treated as a real line and the warped value is
   blended toward the local 3×3 minimum by `darkstr`, deepening the dark side of
   the edge. With `darkstr = 0` (default) this branch is skipped and the filter
   is pure warp-AA.

Output is clamped to logical `[0,1]` and converted back to the storage-image
domain at the write boundary. The shipped shader is
`ffmpeg-patches/files/vulkan/pelorus_aa.comp.glsl`; the similarly named
`libpelorus/shaders/*.comp` file is a compile-checked standalone reference, not
a second shipped implementation.

## Options

Thresholds are normalized in `[0,1]`, independent of bit depth. Defaults and
ranges below are the filter's actual `AVOption` table
(`ffmpeg-patches/files/vf_pelorus_aa_vulkan.c`).

| Option | Type | Default | Range | Meaning |
| --- | --- | --- | --- | --- |
| `blur` | int | 2 | 0–8 | edge-map blur radius in pixels (box is `(2·blur+1)²`) |
| `depth` | float | 8.0 | 0–64 | warp displacement scale (pixels per unit edge-map gradient) |
| `thresh` | float | 0.5 | 0–1 | edge-map clamp ceiling (normalized) — caps any single edge's contribution to the blur |
| `darkstr` | float | 0.0 | 0–1 | line-darkening strength; `0` = off (pure warp-AA) |
| `edge` | float | 0.08 | 0–1 | Sobel magnitude above which a pixel counts as a line (gates line-darkening) |
| `planes` | int bitmask | 0x1 | 0–0xF | physical planes to process; default `0x1` = luma. Selecting a semi-planar chroma plane processes both U and V components |
| `fast` | bool | 0 | 0–1 | hoist the redundant sobel-mag into shared memory ([ADR-0140](../adr/0140-aa-sobel-mag-hoist.md)). aa is ALU-bound — `sobel_mag` is recomputed ~1156×/px across the overlapping edge-map windows; `fast=1` computes each cell's sobel once per workgroup and reduces from the cache. **Bit-identical**; a large speedup on **every** GPU (**12.6× on Arc A380, 2.6× on the 4090** at `darkstr=0`). Opt-in; default off |
| `tiling` | enum | optimal | optimal, drm | output pool: `optimal` is FFmpeg's pool; `drm` is a DRM-format-modifier pool that `hwmap=derive_device=vaapi` maps to VAAPI and QSV without `hwdownload` ([Vulkan output pools](../backends/vulkan-drm-modifiers.md)) |
| `drm_modifiers` | string | empty | up to 64, `\|`-separated | with `tiling=drm`: DRM format modifiers the consumer imports, 0x hex; empty = any usable modifier, `0x0` = LINEAR; ignored (with a warning) without `tiling=drm` |

`depth` is the main knob: raise it for stronger de-aliasing/thinning, lower it if
lines start to over-thin or wobble. `blur` widens the edge map (a larger,
smoother warp field). Enable line-darkening with `darkstr` and gate it with
`edge`.

## Example

```bash
ffmpeg -init_hw_device cuda=cu:0 -init_hw_device vulkan=vk@cu -filter_hw_device vk \
       -hwaccel cuda -hwaccel_device cu -hwaccel_output_format cuda -i input.mkv \
       -vf "hwupload,pelorus_aa_vulkan=blur=2:depth=8:darkstr=0.3:edge=0.08,hwupload=derive_device=cuda" \
       -c:v hevc_nvenc -cq 24 out.mkv
```

Verified on an RTX 4090 (exit code 0, 120 frames, no `hwdownload` in the graph).
The NVENC hop derives Vulkan from CUDA (`vulkan=vk@cu`) and copies within VRAM; see
[the zero-copy pipeline](../usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc) ([#296](https://github.com/vidiko/pelorus/issues/296), [ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md)).

Output: a de-aliased (and optionally line-darkened) video stream. The filter
adds **no side data** — it is a pure pixel transform, so it does not link
`libpelorus` and emits nothing on the interop channel. It logs nothing on the
happy path; errors surface as a non-zero ffmpeg exit with a `[pelorus_aa_vulkan]`
message.

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`, and 8-bit `rgba` (G, B and A pass through). Any other software layout stops the graph at configuration with `pelorus_aa_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames (`AV_FRAME_FLAG_INTERLACED`) are refused with `EINVAL`, because the filter reads neighbouring rows, which belong to the other field. Deinterlace first (`bwdif_vulkan`), or mark frames that are progressive with `setfield=prog`.

## Pipeline placement

aa is a stage of the anime `tune` chain. It runs **after** dehalo
([ADR-0123](../adr/0123-anime-dehalo.md)) — dehalo removes the ringing/halos
around edges first, then aa de-aliases and darkens the now-clean lines — and
typically after any deband/denoise stage. Keep it inside the VRAM segment of the
graph; pair `hwupload`/`hwdownload` only at the pipeline edges, never mid-graph
(it breaks zero-copy):

```text
hwupload → pelorus_dehalo_vulkan → pelorus_aa_vulkan → (deband/denoise) → hwdownload → encoder
```

## Honest scope (tuning caveat)

The algorithm port is **compile-verified and glslang-clean**. **No quality
number is claimed.** The default option
values are carried over from the awarpsharp2 / FastLineDarken conventions and
have **not** been perceptually tuned on real anime content on the GPU. The
on-content tuning of the defaults and the proof against clean anime ground
truth — **SSIMULACRA2** and **edge-region VMAF-NEG** under the
[ADR-0111](../adr/0111-benchmark-methodology.md) methodology — are the documented
follow-up. Until then, treat the defaults as a starting point and tune `depth` /
`blur` / `darkstr` per title.
