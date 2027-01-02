<!-- markdownlint-disable MD013 -->
# vf_pelorus_deblock_vulkan

**Stance:** `experimental` — Available for prior-codec block-grid cleanup today; promotion requires pinned-corpus deblocking quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)).

Re-encode **deblock / dering**, run as a zero-copy pre-encode pass in VRAM. A
single-pass Vulkan compute filter that smooths the prior codec's DCT block-edge
discontinuities ("blocking") so the new encoder does not waste bits coding them
as false residual. See [ADR-0127](../adr/0127-deblock.md) for the design.

The largest real-world pre-encode corpus is re-transcode of already-compressed
sources. Those carry a block-grid step at the boundaries of the prior codec's
transform; the new encoder spends real bits coding that step as residual in
every frame. This stage removes it before the encoder sees the pixels. It
processes luma by default; selected chroma planes are also supported, including
both U and V in a selected semi-planar plane.

## Algorithm

One Vulkan compute dispatch. Descriptor-derived conversion puts samples in the
logical `[0,1]` domain before thresholding. At
the prior codec's block grid (`bsize`), for each pixel within `edge` of a block
boundary, apply a weak `[1 2 1]` low-pass **across** the boundary, **gated by the
cross-boundary step**:

1. **Boundary band** — the pixel's distance to the nearest block edge,
   `min(pos % bsize, bsize - pos % bsize)`, is computed per axis. When it is
   `<= edge`, the pixel is in the deblocked band around that boundary.
2. **Step gate** — sample the two pixels straddling the boundary. If their
   absolute difference is **below `thr`**, the step is a block-edge artefact and
   is smoothed; **above `thr`** it is real structure and is left untouched.
3. **Conditional `[1 2 1]` blend** — where the gate passes, the pixel is blended
   toward the `(a + 2·c + b) · 0.25` low-pass across the boundary by `str`. The
   horizontal and vertical passes are independent, so a grid corner is smoothed
   on both axes.

The shipped shader is
`ffmpeg-patches/files/vulkan/pelorus_deblock.comp.glsl`; the similarly named
`libpelorus/shaders/*.comp` file is a compile-checked standalone reference, not
a second shipped implementation.

## Options

Thresholds are normalized in `[0,1]`, independent of bit depth.

| Option | Default | Range | Meaning |
| --- | --- | --- | --- |
| `bsize` | 8 | 2–64 | prior codec block size (DCT grid) — the boundary spacing |
| `edge` | 1 | 0–8 | half-width of the deblocked band around a boundary (px) |
| `thr` | 0.06 | 0–1 | cross-boundary step below which it is an artefact (smooth); above it, real structure (preserve) |
| `str` | 0.6 | 0–1 | deblock strength — blend toward the low-pass (0 = off, 1 = full) |
| `planes` | 0x1 | 0x0–0xF | physical planes to process (default `0x1` = luma); selecting a semi-planar chroma plane processes both U and V components |
| `tiling` | optimal | optimal, drm | output pool: `optimal` is FFmpeg's pool; `drm` is a DRM-format-modifier pool that `hwmap=derive_device=vaapi` maps to VAAPI and QSV without `hwdownload` ([Vulkan output pools](../backends/vulkan-drm-modifiers.md)) |
| `drm_modifiers` | empty | up to 64, `\|`-separated | with `tiling=drm`: DRM format modifiers the consumer imports, 0x hex; empty = any usable modifier, `0x0` = LINEAR; ignored (with a warning) without `tiling=drm` |

`bsize` matches the prior codec's transform grid (8 for legacy H.264/MPEG-style
8×8 DCT — the default). `thr` is the key knob: raise it to deblock more
aggressively (treats larger steps as artefacts), lower it to preserve more
structure. `str` scales how hard the smoothed pixels are pulled. The vmafx
`vmaf-tune` autotune ([ADR-0106](../adr/0106-autotune-control-plane.md)) can
sweep these against the encoded-quality oracle once the defaults are tuned on
content.

## Output

A filtered frame — pixels only, **no side data**. Deblock is a pure transform; it
does not link libpelorus and emits no interop section.

## Usage

```bash
ffmpeg -init_hw_device cuda=cu:0 -init_hw_device vulkan=vk@cu -filter_hw_device vk \
  -hwaccel cuda -hwaccel_device cu -hwaccel_output_format cuda -i in.mkv \
  -vf "hwupload,pelorus_deblock_vulkan=bsize=8:thr=0.06:str=0.6,hwupload=derive_device=cuda" \
  -c:v hevc_nvenc -preset p5 -cq 28 out.mkv
```

Verified on an RTX 4090 (exit code 0, 120 frames, no `hwdownload` in the graph).
The NVENC hop derives Vulkan from CUDA (`vulkan=vk@cu`) and copies within VRAM; see
[the zero-copy pipeline](../usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc) ([#296](https://github.com/vidiko/pelorus/issues/296), [ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md)).

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`, and 8-bit `rgba` (G, B and A pass through). Any other software layout stops the graph at configuration with `pelorus_deblock_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames (`AV_FRAME_FLAG_INTERLACED`) are refused with `EINVAL`, because the filter reads neighbouring rows, which belong to the other field. Deinterlace first (`bwdif_vulkan`), or mark frames that are progressive with `setfield=prog`.

## Pipeline placement

Deblock runs **early**, before any flattening stage — in particular **before
deband**. It cleans the prior codec's hard block edges first; deband then sees a
clean flat field and re-injects its dither without the residual block step
fooling its flat-test.

```text
hwupload → pelorus_deblock → pelorus_deband → (hwdownload) → encoder
```

## Interactions and limits (honest scope)

- **Luma by default** — `planes=0x1` targets the dominant luma transform grid.
  Select a chroma plane when the source also needs chroma deblocking; on
  NV12/P010/P012 that selection processes both U and V.
- **Runs before deband** (see above), so the block step does not fool deband's
  flat-test.
- **Complements, does not duplicate, deband** — deblock targets the block-grid
  *boundaries*; deband flattens the slow contour stair-stepping *inside* flat
  regions. Different artefacts, different stages.
- **Honest caveat — defaults are not yet content-tuned.** The algorithm is
  build-verified and glslang-clean, but the perceptual tuning of the defaults
  against a real re-transcode corpus and the quality proof are the documented
  follow-up. **No SSIMULACRA2 or BD-rate number is claimed yet.** The proof must
  be measured under the [ADR-0111](../adr/0111-benchmark-methodology.md)
  methodology:
  - **SSIMULACRA2** on a re-transcode corpus (already-compressed source →
    new-codec encode) against the clean ground truth — overall perceptual
    fidelity of the deblocked re-encode;
  - **BD-rate** with and without the deblock stage — the bitrate saved by not
    coding the prior codec's block edges as false residual.
