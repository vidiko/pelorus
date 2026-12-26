<!-- markdownlint-disable MD013 -->
# `pelorus_scenecut` — scene-cut → forced IDR (encoder steering)

**Stance:** `experimental` — Available to force IDRs from Pelorus scene-cut metadata today; promotion requires pinned-corpus scene-cut BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)).

A tiny **metadata-only** consumer that turns the scene-cut flag
`vf_pelorus_mc_vulkan` already measures into a **forced keyframe at the cut**. It
is **not** a Vulkan filter — no shader, no GPU work, no pixels touched
(`AVFILTER_FLAG_METADATA_ONLY`). On a frame `vf_pelorus_mc` flagged as a cut, it
sets `frame->pict_type = AV_PICTURE_TYPE_I` (+ the key flag) so the downstream
encoder opens a fresh GOP exactly at the cut instead of predicting across the
unrelated previous picture and re-keying at the next periodic IDR. Decision:
[ADR-0126](../adr/0126-scenecut-idr.md).

## What it does

`vf_pelorus_mc_vulkan` (ADR-0116) sets `has_scene_cut` in its `PEL_SEC_MOTION`
interop section when the mean residual SAD is high — no coherent match anywhere,
the signature of a cut. That flag rides the frame as UUID-keyed side data
(`AV_FRAME_DATA_SEI_UNREGISTERED`) and survives the graph via
`av_frame_copy_props`.

This filter reads that flag (via `pel_blob_find_section`, `PEL_SEC_MOTION`) and,
on a cut frame, marks the frame as a forced keyframe:

- `frame->pict_type = AV_PICTURE_TYPE_I`
- `frame->flags |= AV_FRAME_FLAG_KEY`

It is **codec-agnostic**: a forced `pict_type == I` is honoured as a keyframe by
every target encoder — x264, x265, NVENC, QSV, SVT-AV1 — with **no per-encoder
patch**, because `pict_type` is the standard libavcodec keyframe-request
mechanism. The filter links `libpelorus` (to parse the side data) but is **not**
gated on Vulkan.

## Options

| Option | Type | Default | Range | Meaning |
| --- | --- | --- | --- | --- |
| `force_idr` | bool | 1 (on) | 0–1 | set `pict_type = I` on a Pelorus scene-cut frame; `0` = transparent pass-through |

Defaults match the filter's actual `AVOption` table
(`ffmpeg-patches/files/vf_pelorus_scenecut.c`). With `force_idr=0` the filter
does nothing — the frame, including its side data, passes through untouched.

## Output

A frame with **no new side data** — only `pict_type`/`flags` are set on cut
frames. The filter emits nothing on the interop channel; it is a pure consumer.
Non-cut frames pass through unchanged.

## Usage

Run it **on the Vulkan frames**, right after `vf_pelorus_mc_vulkan` (and any
later Pelorus stage), before the frames leave VRAM. The filter has no format
callback, so it accepts hardware frames and passes the input frames context on;
it reads the side data and sets `pict_type` and the key flag, and touches no
pixels. Hardware encoders honour the `I` on hardware frames, so a hardware
recipe needs no `hwdownload`
([ADR-0186](../adr/0186-scenecut-on-hardware-frames.md)). Measured on a 120-frame
clip with a hard cut at frame 60 and a single keyframe at frame 0 in the
source; the encoder output has its `I` pictures at frames 0 and 60, and at
frame 0 only without `pelorus_scenecut`:

| Encoder | GPU | Graph | Exit code | `I` pictures |
| --- | --- | --- | --- | --- |
| `hevc_vulkan` | RTX 4090 | Vulkan decode, `mc`, `scenecut` | 0 | 0, 60 |
| `hevc_nvenc` | RTX 4090 | NVDEC, Vulkan device derived from CUDA (`vulkan=vk@cu`, ADR-0191), `mc`, deband, `scenecut` | 0 | 0, 60 |
| `hevc_qsv` | Arc A380 | VAAPI decode, `mc`, deband `tiling=drm`, `scenecut`, map to QSV | 0 | 0, 60 |

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
       -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan -extra_hw_frames 2 \
       -i input.mkv \
       -vf "pelorus_mc_vulkan=meta=1,pelorus_scenecut" \
       -force_key_frames source \
       -c:v hevc_vulkan -qp 28 out.mkv
```

The NVENC and QSV graphs are the ones in
[the zero-copy pipeline](../usage/ffmpeg.md) with `pelorus_scenecut` after the
last Pelorus stage. For a software encoder (x264, x265, libsvtav1) the frames
are downloaded anyway; place the filter on either side of `hwdownload`
(inherent there). The software-encoder placement was not run on hardware.
`hevc_vulkan` with `-g 250` stalled at the cut in one run (the same encoder also
stalled on a plain numeric `-force_key_frames 2` without any Pelorus filter), so
the recipe sets no `-g` and uses `-force_key_frames source` only.

The encoder opens a fresh GOP on every frame the cut detector flagged.

**The `ffmpeg` command line needs `-force_key_frames source`.** Before each
encode, `fftools` overwrites `frame->pict_type` with the result of its own
forced-keyframe logic (`fftools/ffmpeg_enc.c:798` at the pinned `n9.0.2`,
`forced_kf_apply`). Without a `-force_key_frames` mode that matches the frame,
that result is `AV_PICTURE_TYPE_NONE`, so the `I` this filter sets is discarded.
`-force_key_frames source` keys every frame whose `AV_FRAME_FLAG_KEY` is set
(`ffmpeg_enc.c:763`). The filter sets that flag on each cut, so the cuts reach
the encoder. The option also keys the frames the decoder marked as keyframes
in the source. Applications that drive libavcodec directly receive the
`pict_type` unchanged and need no option. Measured on `hevc_qsv` (Arc B580 and
UHD 770, long-GOP source, hard cut at frame 10): without the option the only
keyframe is frame 0, with it frames 0 and 10 (PR #68).

## Interactions and limits (honest scope)

- **Needs `vf_pelorus_mc_vulkan` upstream with `meta=1`.** The scene-cut flag is
  produced only by the motion estimator. Without an upstream `mc` emitting
  `PEL_SEC_MOTION`, there is no side data to read and the filter is a no-op (it
  never forces a keyframe).
- **No `hwdownload` needed.** The motion side data is metadata and rides the
  frame through every hop (`av_frame_copy_props`); the consumer works on
  Vulkan frames as well as on system-memory frames. It does no GPU work and
  needs no Vulkan device of its own.
- **Codec-agnostic, no patch.** `pict_type == I` is the standard keyframe-request
  path; x264/x265/NVENC/QSV/SVT-AV1 all honour it. No per-encoder fork patch is
  shipped or needed (unlike the ROI/delta-QP tiers — see
  [ADR-0114](../adr/0114-encoder-steering.md)). The `ffmpeg` command line needs
  `-force_key_frames source` to pass the request through (see Usage).
- **Detector fidelity inherits from `mc`.** The cut flag is the mean-residual-SAD
  heuristic in `vf_pelorus_mc` ([docs/metrics/mc.md](mc.md)); false positives /
  negatives there propagate here as spurious / missed IDRs. Tuning that threshold
  is a `mc`-side follow-up.
- **Honest caveat — no BD-rate number is claimed.** The producer
  (`mc.has_scene_cut`), this consumer, and the `pict_type == I` mechanism are
  **build-verified** — the flag is read and the picture type is set. The
  **end-to-end BD-rate proof — a measured A/B of scene-cut-aligned GOPs vs
  periodic IDR on real multi-shot content — is the documented follow-up**, to be
  measured under the [ADR-0111](../adr/0111-benchmark-methodology.md) methodology
  (BD-rate at iso-quality over an RD-ladder on multi-shot footage). No quality or
  rate number ships with this filter.
