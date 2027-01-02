<!-- markdownlint-disable MD013 -->
# vf_pelorus_borderfix_vulkan

**Stance:** `experimental` — Available for deterministic dirty-border repair today; promotion requires pinned-corpus border-repair quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)).

Dirty-line / **border repair**, run as a zero-copy pre-encode pass in VRAM. A
single-pass Vulkan compute filter — the GPU equivalent of FFmpeg's
`fillborders=smear` — that replaces the garbage rows/columns at the frame edge
with the nearest clean interior pixel. See
[ADR-0128](../adr/0128-borderfix.md) for the design.

Cropped, telecined, and analog-captured sources carry a dirty band at the frame
edge: half-pixels from an off-grid crop, clamp/repeat lines from an upstream
resize, head-switching noise on a VHS capture. The encoder cannot tell that band
from real signal, so it spends bits coding it as residual every frame, and the
band reads as a dirty border. This stage smears the clean edge outward over the
band before the encoder sees the pixels. **All planes are processed by default;
the band widths are interpreted in each plane's own pixels.**

## Algorithm

One Vulkan compute dispatch over FFmpeg's storage-image representation.
Borderfix copies the complete source texel without arithmetic, so it is
bit-depth/storage-domain agnostic and does not need the `sample_scale` / `code_max`
conversion required by arithmetic filters. Given the per-edge dirty-band widths
`left`, `right`, `top`, `bottom` and a plane of size `w × h`, the **clean
interior rectangle** is
`[left, w − 1 − right] × [top, h − 1 − bottom]`. For each output pixel at
`(x, y)`:

1. **Clamp the read coordinate onto the clean rect** —
   `cx = clamp(x, left, w − 1 − right)`,
   `cy = clamp(y, top, h − 1 − bottom)`. A pixel already inside the clean rect
   maps to itself; a pixel inside a dirty band maps to the nearest pixel on the
   clean edge.
2. **Smear the clean edge outward** — store the input sample read from the
   clamped coordinate. Every pixel in the dirty band is thus replaced by the
   nearest clean interior pixel — the good edge is extended over the garbage,
   exactly as `fillborders=smear` does on the CPU.

The smear is **exact and deterministic** — no threshold, no blend, no
estimation. With all widths at their default of `0` the filter is byte-identical
pass-through. A plane not selected in `planes` is copied through unchanged.

The only shipped shader source is
`ffmpeg-patches/files/vulkan/pelorus_borderfix.comp.glsl`, compiled to SPIR-V by
the FFmpeg build. `libpelorus/shaders/pelorus_borderfix.comp` is a standalone,
compile-checked reference for reading the algorithm, not a second implementation
to keep in lockstep. There is no inline GLSL form.

## Options

Band widths are integers in **each plane's own pixels** (not luma pixels).

| Option | Default | Range | Meaning |
| --- | --- | --- | --- |
| `left` | 0 | 0–4096 | dirty band width on the left edge (each selected plane's px) |
| `right` | 0 | 0–4096 | dirty band width on the right edge |
| `top` | 0 | 0–4096 | dirty band height on the top edge |
| `bottom` | 0 | 0–4096 | dirty band height on the bottom edge |
| `planes` | 0xF | 0x0–0xF | planes to process (bitmask; default all) |
| `tiling` | optimal | optimal, drm | output pool: `optimal` is FFmpeg's pool; `drm` is a DRM-format-modifier pool that `hwmap=derive_device=vaapi` maps to VAAPI and QSV without `hwdownload` ([Vulkan output pools](../backends/vulkan-drm-modifiers.md)) |
| `drm_modifiers` | empty | up to 64, `\|`-separated | with `tiling=drm`: DRM format modifiers the consumer imports, 0x hex; empty = any usable modifier, `0x0` = LINEAR; ignored (with a warning) without `tiling=drm` |

The widths are the **only** knob — set each to the measured thickness of the
source's dirty band on that edge. Default `0` is a no-op: nothing happens until
you tell the filter how wide the garbage is. The same numeric width is passed
unchanged to every selected physical plane and is measured in that plane's own
pixels. It is **not** rescaled for chroma subsampling: on 4:2:0,
`left=4:planes=0xF` removes four luma pixels and four chroma pixels (eight
luma-equivalent pixels). Use separate luma and chroma passes when their measured
plane-local widths differ.

## Output

A filtered frame — pixels only, **no side data**. Borderfix is a pure transform;
it does not link libpelorus and emits no interop section.

## Usage

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan -i in.mkv \
  -vf "pelorus_borderfix_vulkan=left=4:right=4:planes=0x1,pelorus_borderfix_vulkan=left=2:right=2:planes=0xE" \
  -c:v hevc_vulkan -qp 28 out.mkv
```

Verified on an RTX 4090 (exit code 0, 120 frames, no `hwdownload`, no CUDA hop).
The same two passes also run behind NVDEC with NVENC when the Vulkan device is
derived from the decoder's CUDA device (`vulkan=vk@cu`, 120 frames; see
[the zero-copy pipeline](../usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc),
[#296](https://github.com/vidiko/pelorus/issues/296) and
[ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md)). With a separate
Vulkan device they failed on that hop after 2 to 37 frames.

Here the first pass removes a 4-pixel dirty band from luma. The second selects
all non-luma physical planes and removes the corresponding 2-pixel band from
4:2:0 chroma. A single all-plane pass is sufficient when every selected plane
really has the same plane-local band width.

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`. Any other software layout stops the graph at configuration with `pelorus_borderfix_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames are accepted and keep their interlaced flag.

## Pipeline placement

Borderfix runs **first** — before any other Pelorus stage. The dirty edge band
should be cleaned before anything measures, flattens, or steers on the frame, so
the garbage never pollutes a downstream statistic (analyze's variance/banding
map, deband's flat-test) or gets smeared by a later spatial pass.

```text
hwupload → pelorus_borderfix → pelorus_analyze → pelorus_deband → … → (hwdownload) → encoder
```

## Interactions and limits (honest scope)

- **All planes by default** (`planes` = `0xF`) — the dirty band is in chroma as
  well as luma, so cleaning only luma would leave a coloured fringe. The widths
  are plane-local but are not subsampling-aware; split luma and chroma into
  separate `planes` passes when their measured widths differ.
- **Runs first** (see above), so the dirty band never pollutes a downstream
  measurement or gets dragged inward by a later spatial filter.
- **Deterministic, no tuning needed for correctness.** The smear is exact — there
  is no threshold or blend to tune. The only choice is the **band widths**, which
  must match the source's actual dirty edge: too narrow leaves part of the band,
  too wide smears away real picture content. The filter cannot detect the band
  width for you; the default `0` is a no-op precisely because there is no safe
  universal width.
- **A BD-rate note is a nice-to-have follow-up, not a correctness gate.** Because
  the transform is deterministic, no quality A/B is required to trust it. A
  BD-rate measurement on a **dirty-border corpus** (re-encode of a
  cropped/telecined/analog-captured source, with and without the borderfix stage)
  under the [ADR-0111](../adr/0111-benchmark-methodology.md) methodology would
  quantify the bits saved by not coding the garbage edge as residual — a
  documented follow-up.
