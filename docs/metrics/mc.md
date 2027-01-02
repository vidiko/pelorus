<!-- markdownlint-disable MD013 -->
# vf_pelorus_mc_vulkan

**Stance:** `experimental` — Available for motion side data and denoise warping today; promotion requires pinned-corpus MC-denoise evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)).

A GPU block-matching **motion estimator**, run as a zero-copy pass in VRAM. It
produces a per-block quarter-pel (sub-pel-refined) motion-vector field for the current frame
relative to the previous frame. By default it also attaches the field as the
`PEL_SEC_MOTION` interop section. **Frame pixels pass through unchanged.**

An adjacent `pelorus_denoise_vulkan=mc=1` can read the quarter-pel field and
confidence map directly from GPU buffers to warp temporal taps. With `meta=1`,
frame side data also supplies a non-adjacent denoiser, NVENC search hints
(`NV_ENC_EXTERNAL_ME_HINT`) and the scene-cut flag for `pelorus_scenecut`.
The field is specific to block matching. See
[ADR-0116](../adr/0116-pelorus-mc.md) for the producer decision,
[ADR-0113](../adr/0113-optical-flow-mc.md) for the motion-estimation strategy,
and [ADR-0114](../adr/0114-encoder-steering.md) Tier 3 for the gated NVENC
ME-hint consumer.

## Algorithm

A GPU adaptation of FFmpeg's block-matching EPZS
(`libavfilter/motion_estimation.c`, `ff_me_search_epzs` / `ff_me_search_ds`):

- **One workgroup per block.** A `bsize × bsize` block is owned by one compute
  workgroup. Its invocations cooperatively compute the **SAD** (sum of absolute
  luma differences) between the current block and the reference block displaced
  by a candidate MV, tree-reduced in shared memory.
- **Predictor-seeded diamond descent.** The candidate set is seeded with three
  predictors, then a small-diamond (`{(-1,0),(0,-1),(1,0),(0,1)}`, step-halving)
  hill-descent refines from the best, bounded by the search range. The
  predictors are:
  - the **zero MV** (static / locked-off content),
  - the previous frame's **global-motion MV** (camera pan / move),
  - the **collocated previous-frame block MV** (temporal continuity — a
    persistent device-local MV buffer that the predictor pass rewrites in place
    after each search).
- **Why no spatial predictors.** A serial CPU EPZS also seeds from the current
  frame's left/top neighbour MVs. On the GPU every block runs concurrently, so
  reading a neighbour block's result mid-dispatch is a cross-workgroup data race;
  those predictors are omitted on purpose. The temporal + global predictors
  recover most of the benefit, and this frame's field becomes next frame's
  temporal predictor.

The MV `(dx, dy)` is **quarter-pel** in luma units (Q2 fixed-point, stored
`= round(pel * 4)`): the displacement such that `cur[pos] ≈ ref[pos + mv/4]`.
The integer block-match minimum is sub-pel refined by a parabolic fit of the SAD
surface across the minimum and its four axis-neighbours (ADR-0130). The
`PelorusMotionSection` summary scalars (`global_motion_*`, `motion_magnitude_*`)
remain in whole luma pixels. The shipped shader is
`ffmpeg-patches/files/vulkan/pelorus_mc.comp.glsl`; the similarly named
`libpelorus/shaders/*.comp` file is a compile-checked standalone reference, not
a second shipped implementation. Luma loads are converted to the logical
sample domain before SAD evaluation.

### MV units

The search itself runs on the integer luma-pel grid; only its output is
refined to quarter-pel. Each MV-carrying field therefore has a fixed unit:

| Field | Unit |
| --- | --- |
| shader output `mv_x[]` / `mv_y[]` | Q2 quarter-pel luma |
| `PEL_SEC_MOTION` grid | Q2 quarter-pel luma, `int16` |
| `PelorusMotionSection` scalars | luma pixels (`float`) |
| shader input `prev_mv[]`, `gpred[2]`, push constant `search` | integer luma pel |

One conversion point rolls a frame's Q2 field into the next frame's
predictors: the predictor pass `ffmpeg-patches/files/vulkan/pelorus_mc_pred.comp.glsl`,
which runs on the GPU right after the search, in the same command buffer
([ADR-0260](../adr/0260-mc-gpu-predictors.md)). It rounds each vector to
integer pel, half away from zero (the rounding the NVENC ME-hint consumer
applies to the same grid), and rounds the exact mean the same way for the
global predictor `gpred`. Both stay in device-local buffers the host never
maps. The pass must stay bit-exact with the host oracle
`pel_mc_build_predictors()` in `ffmpeg-patches/files/pelorus_mc_stats.h`:
`scripts/test-mc-pred-arith.py` checks its arithmetic in the fast suite, and
`ffmpeg-patches/test/mc-predictor-ab.py` compares a device build against one
without the pass. Before this conversion existed, the Q2 values went back
unchanged, and the search read them as whole pixels, four times too far
(BUG-009).

### Host-side cost

With `meta=0` the host skips the explicit wait for motion readback. The
predictors stay on the device, and the next frame is ordered after the
predictor pass by its reference frame's timeline semaphore. The host can still
block when it reuses a command buffer whose last submission has not finished
(`ff_vk_exec_start` waits on that buffer's fence), and closing the filter
drains the pending work.

With `meta=1`, mc queues submitted frames in order
([ADR-0262](../adr/0262-mc-deferred-readback.md)). At the default depth of 2,
it submits the next search before waiting on the oldest search's fence. At end
of input it finishes every remaining frame, even on a clip shorter than the
queue depth. Each readback still calls `ff_vk_exec_wait` and copies the MV and
SAD buffers out of device-local mapped memory with one sequential copy per
buffer. If mc refuses an input frame or cannot submit it, it emits the frames
it still holds. It returns the error once its output asks for a frame and its
input has a new frame or has ended, so `ffmpeg` can write the held frames first.
If a live source stalls without ending, neither a frame nor the error arrives
until it resumes or ends, so an application that restarts on errors needs its
own timeout.
The last frames can still be lost if a filter before mc sends several frames at
once, such as `fps` when it repeats a frame, above all if mc also feeds `split`
(see the ADR). If the readback of the oldest held frame fails, mc returns that
error at once, and the frames it still holds are not emitted. Mc computes the frame scalars and confidence grid
from cached host memory. It allocates the copy targets and p95 scratch only
when the block grid first appears or grows. `motion_magnitude_p95` is an O(n)
radix select over the non-negative magnitudes, bit-identical to the earlier
O(n²) counting scan (BUG-014).

## Options

| Option | Default | Range | Meaning |
| --- | --- | --- | --- |
| `bsize` | 16 | 8–32 | motion-estimation block edge in luma pixels |
| `search` | 24 | 1–256 | max search radius per axis in luma pixels |
| `meta` | on | bool | Read back and attach motion and confidence side data. Direct GPU handoff works with either setting. |
| `async_depth` | 2 | 1 to 4 | Limit the number of submitted frames awaiting emission with `meta=1`. |

**Latency.** With `meta=1`, a depth of D adds D minus 1 frames of latency.
Set `async_depth=1` to read each field back immediately. Between submissions
the filter keeps `async_depth` distinct input frames: the `async_depth - 1`
held frames, of which the newest is also the next reference, and the
reference frame that the oldest held frame's command buffer still reads. At
depth 1 it keeps only the previous frame. That is 2 frames by default and at
most 4. With `meta=0`,
mc ignores the depth and forwards each frame immediately after submission.

This command turns the added frame of latency off:

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk -i input.mkv \
       -vf "format=nv12,hwupload,pelorus_mc_vulkan=async_depth=1" \
       -c:v hevc_vulkan -qp 28 low-latency.mkv
```

With `meta=0` this instance attaches no new motion data; motion data an earlier
`pelorus_mc_vulkan=meta=1` attached passes through on the frame and stays
available to the denoise fallback, `pelorus_scenecut` and
`-pelorus_me_hints`. The search still runs on the GPU (the lavapipe soak row `mc_meta0` covers that mode).
Without the per-frame wait, each command buffer in flight keeps its input and
reference frame until the filter reuses it, so a fixed decoder pool needs room
for those frames too ([frames the filters keep](../usage/ffmpeg.md#frames-the-filters-keep--extra_hw_frames)).

`bsize` and `search` are device-agnostic — the same pipeline serves every block
size (the workgroup is `32 × 32`; lanes past `bsize` contribute 0), so the filter
is a product for any Vulkan GPU, not tuned to one device.

## Input formats

Accepts planar and semi-planar YUV at 4:2:0, 4:2:2 and 4:4:4 with 8, 10, 12 or 16 bits, plus `yuva420p`. Any other software layout stops the graph at configuration with `pelorus_mc_vulkan: input format <name> is not supported; supported: <list>`; convert first, for example with `scale_vulkan=format=nv12` ([Input formats and interlacing](../backends/vulkan.md#input-formats-and-interlacing), [ADR-0201](../adr/0201-vulkan-input-format-allow-list.md)).

Interlaced frames (`AV_FRAME_FLAG_INTERLACED`) are refused with `EINVAL`, because the filter reads neighbouring rows, which belong to the other field. Deinterlace first (`bwdif_vulkan`), or mark frames that are progressive with `setfield=prog`.

A block grid above 2^26 blocks is refused with `EINVAL` and the log line `... block grid (bsize B, frame WxH) exceeds the predictor pass limit of 67108864 blocks`, because the predictor pass reduces the field exactly in 32-bit integers only up to that size ([ADR-0260](../adr/0260-mc-gpu-predictors.md)). Real frames stay far below it: 16384x16384 at `bsize=8` is 2^22 blocks.

## Pipeline placement

The estimator reads the source luma; place it after `hwupload` and before any
pixel-modifying stage so its MVs describe the frames the encoder will see:

```text
hwupload → pelorus_analyze → pelorus_mc → pelorus_denoise → pelorus_deband → (hwdownload) → encoder
```

It keeps the previous frame (a clone — a refcount bump on the hwframe, no pixel
copy) as the reference. With `meta=1` it also holds submitted frames until their
readback (see Latency under [Options](#options)). Frame 0 has no reference and
emits a zero field.

### Motion handoff to denoise

Place `pelorus_denoise_vulkan=mc=1` immediately after `pelorus_mc_vulkan` on
the same Vulkan queue family. Mc packs the quarter-pel vectors and confidence
values into two device-local buffers. Set mc's `meta=0` to skip motion readback
when denoise is the only consumer ([ADR-0260](../adr/0260-mc-gpu-predictors.md)).

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
       -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan \
       -extra_hw_frames 11 -i input.mkv \
       -vf "pelorus_mc_vulkan=meta=0,pelorus_denoise_vulkan=mc=1" \
       -c:v hevc_vulkan -qp 28 direct.mkv
```

Keep mc's `meta=1` to export side data alongside the GPU handoff. Any
intervening filter forces denoise to use that side data and must preserve
both motion sections. Insert `null` to exercise this path.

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

Mc still forwards frames and attaches motion side data with `meta=1` after
either warning below (`%s` is the FFmpeg error). Mc warns once per instance
and retries a failed grid allocation on the next frame.

```text
Pack setup failed (%s). GPU motion handoff disabled. Denoise will use side data if available.
Grid allocation failed (%s). Skipping GPU motion handoff for this frame.
```

At verbose log level the filters print these counters at shutdown.

```text
pelorus_mc_vulkan: frames=N host_waits=W max_pending=P
pelorus_denoise_vulkan: frames=N host_waits=W gpu_mv_handoffs=H mv_fallbacks=F
```

`P` is the peak number of submitted frames awaiting emission. It is zero
for an empty input and one for any nonempty `meta=0` run.
`H` counts frames that used GPU buffers and `F` counts attempts to use side
data. Each filter's `W` counts explicit readback waits (`ff_vk_exec_wait`).
Exec reuse and teardown can still block with `W=0`.

## Interop (`meta=1`)

With `meta=1` the producer also emits **`PEL_SEC_MOTION_CONF`** (interop ABI
minor 2, ADR-0131): a per-block match-confidence field. The denoise fallback
uses it to gate the motion-compensated warp, so a weakly matched block
falls back to same-coordinate temporal averaging instead of dragging a bad
vector into the result. Append-only, so an older consumer that does not know the
section simply ignores it.

Emits the pre-reserved 32-byte `PEL_SEC_MOTION` section (append-only ABI, **no
version bump** — the section was reserved at ABI 1.0) plus the dense MV grid
appended after it (the `vf_pelorus_analyze` map-payload convention):

- `global_motion_x` / `global_motion_y` — mean block MV (pixels).
- `motion_magnitude_mean`, `motion_magnitude_p95` — MV magnitude mean and 95th
  percentile in pixels; the p95 is the `ceil(0.95 × N)`-th smallest block
  magnitude. The p95 is the robust pan/scene-cut signal; prefer it over the
  mean, which is diluted by aperture-ambiguous flat blocks.
- `motion_entropy` — normalized mean deviation of block MVs from the global MV
  (0 = rigid global motion, higher = complex / independent block motion).
- `has_scene_cut` — set when the mean residual SAD is high (no good match
  anywhere — characteristic of a cut, not coherent motion).
- `mv_field_offset` / `mv_field_size` — the appended `int16 (dx,dy)` grid,
  `grid_cols × grid_rows` cells, row-major.

These are telemetry for vmafx and the input contract for the denoise
fallback and NVENC ME hints.

## Scope and honesty

- **The NVENC leg is speed-only and optional.** On the measured RTX 4090 case it
  did not improve speed (roughly 2–3% slower at p7); do not infer a speed win from
  the existence of the hint consumer.
- **The denoise leg is confidence-gated.** ADR-0113's earlier un-gated raw-pixel
  warp was noise-limited (−28% vs the no-MC −34%). The shipped ADR-0131 path adds
  `PEL_SEC_MOTION_CONF` and `tcut` fallback so weak vectors use same-coordinate
  temporal averaging. This makes the consumer usable, but does not turn the old
  stand-in number into a current-filter BD-rate claim.
- **Magnitude under-reads on flat content.** On partially-flat frames many blocks
  are aperture-ambiguous (a range of displacements gives near-equal SAD) and settle
  at a small wrong MV, diluting the *mean*. Use `motion_magnitude_p95` or weight by
  per-block SAD rather than trusting the raw global mean for magnitude.
- **Start-up and large search radii.** Frame 1 has only the zero predictor, so a
  pan wider than the texture's correlation length needs a few frames to lock on
  through the temporal predictor. The global predictor is the plain mean, so
  wrong blocks pull it off the true pan; with `search=48` the 5 px pan below
  needed about 20 frames to converge.

## Verification

Measured with a noise-textured still (`testsrc2` + uniform noise + `gblur`,
looped), translated by `crop` with a known per-frame shift, 1920×1080 NV12,
30 frames, on an RTX 4090. "Exact" is the share of interior blocks whose Q2
vector equals the true shift; "steady" averages frames 10–29. Before is the
filter without the BUG-009 predictor conversion.

| Pan (px/frame) | Options | Before: exact / mean vector | After: exact / mean vector |
| --- | --- | --- | --- |
| (2, 0) | `bsize=16:search=24` | 83.6% / (1.73, 0.03) | 99.8% / (2.00, 0.00) |
| (6, 0) | `bsize=16:search=24` | 30.0% / (7.87, 6.15) | 99.8% / (6.00, 0.00) |
| (10, 0) | `bsize=16:search=24` | 63.0% / (10.52, 0.36) | 99.8% / (10.00, 0.00) |
| (3, −2) | `bsize=16:search=24` | 20.8% / (6.30, −5.91) | 99.9% / (3.00, −2.00) |
| (7, 3) | `bsize=16:search=24` | 6.2% / (7.62, 7.15) | 98.6% / (6.92, 2.96) |
| (2, 0) | `bsize=8:search=24` | 52.1% / (1.67, 0.00) | 99.7% / (2.00, 0.00) |
| (5, 0) | `bsize=16:search=48` | 16.6% / (−11.46, 13.25) | 86.1% / (3.02, −0.03) |
| static | `bsize=16:search=24` | 100% / (0, 0) | 100% / (0, 0) |

Over the same frames the mean per-block confidence rose from 218–249 to
249–255, and a hard cut spliced at frame 15 was flagged on that frame alone,
both before and after. The `search=48` case reaches 99.8% at frame 21 and 100%
from frame 22 (see the scope note above). The emitted p95 equals an O(n²) recomputation from the
emitted grid on every frame.

Wall time per frame (`ffmpeg -benchmark` rtime, median of interleaved before
and after runs, whole pipeline including source generation and upload). The
two values are two benchmark sessions on a shared host:

| Grid | Before | After |
| --- | --- | --- |
| 1080p, `bsize=16` (8160 blocks) | 30.1 / 41.9 ms | 4.5 / 3.0 ms |
| 1080p, `bsize=8` (32400 blocks) | 157.0 / 182.6 ms | 11.5 / 9.4 ms |
| 2160p, `bsize=8` (129600 blocks) | 1340.8 / 1570.3 ms | 56.3 / 45.7 ms |

Almost all of the old cost was host-side: the O(n²) p95 scan and element-wise
reads of the mapped GPU buffers. The fast suite test `mc-stats` asserts linear
scaling of the host path between the 1080p and 2160p `bsize=8` grids (ratio
$\le 8$ for a 4× grid) and an absolute 100 ms ceiling at 2160p. On Linux and macOS
it counts the CPU time of its own thread, on Windows elapsed time. It also
proves the detector on the old quadratic scan each run.

The mapped-read half is held by the fast test `vulkan-buffer-domain`, which
requires bulk copy-out before element-wise host reads
([ADR-0255](../adr/0255-mapped-memory-host-reads.md)); GPU wall-time regression
coverage remains with #167.

Subgroup reduction speed is guarded on recorded devices by
`ffmpeg-patches/test/mc-gain-smoke.py`
([ADR-0256](../adr/0256-mc-sad-gain-wall-time-threshold.md)). On Arc A380
(ANV), the subgroup reduction is slower than the tree (#602). The runner
pins `async_depth=1` to match the synchronous readback used for the timing
records. It binds recorded ratios to the exact bsize=8/32 workload through
`workload_sha256` and skips a known driver mismatch as inconclusive before
timing. Its GPU-free
`--self-test` covers workload binding, driver checks, explicit enumeration end
markers, cap errors and covariance-aware ratio uncertainty. `--make-record`
validates rounded JSON lines before emission and fails if none survive; the
Meson `mc-gain` test runs serially (`meson.build`).

The earlier mandelbrot pan check, which read about 7 px for a 10 px pan, was
taken with the 4× predictor error and is superseded by the table above.

## Usage

```bash
ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk -hwaccel_output_format vulkan -extra_hw_frames 5 -i in.mkv \
  -vf "pelorus_mc_vulkan=bsize=16:search=24:meta=1,pelorus_denoise_vulkan=mc=1" \
  -c:v hevc_vulkan -qp 28 out.mkv
```

Verified on an RTX 4090 (exit code 0, 120 frames, no `hwdownload`, no CUDA hop).
`mc` keeps 2 frames at the default depth and `denoise` keeps `prev=3` (default),
hence `-extra_hw_frames 5` ([frames the filters keep](../usage/ffmpeg.md#frames-the-filters-keep--extra_hw_frames)).

NVENC zero-copy path (NVDEC → Vulkan → NVENC): with the derived Vulkan device
(`vulkan=vk@cu`), `mc` with denoise passes all 120 frames without CUDA errors
([#296](https://github.com/vidiko/pelorus/issues/296), [ADR-0191](../adr/0191-nvenc-hop-derived-vulkan-device.md); see [NVENC](../usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc)):

```bash
# Verified on an RTX 4090, exit code 0, NVDEC, 120 frames.
ffmpeg -init_hw_device cuda=cu:0 -init_hw_device vulkan=vk@cu -filter_hw_device vk \
       -hwaccel cuda -hwaccel_device cu -hwaccel_output_format cuda -extra_hw_frames 5 -i in.mkv \
       -vf "hwupload,pelorus_mc_vulkan=meta=1,pelorus_denoise_vulkan=prev=3:mc=1,hwupload=derive_device=cuda" \
       -c:v hevc_nvenc -cq 28 out.mkv
```

The software-decode alternative on the separate device setup also remains verified (120 and 3000 frames):

```bash
# Verified on an RTX 4090, exit code 0, software decode, 120 and 3000 frames.
ffmpeg -init_hw_device vulkan=vk:0,disable_multiplane=1 -filter_hw_device vk \
       -i in.mkv \
       -vf "format=nv12,hwupload,pelorus_mc_vulkan=meta=1,pelorus_denoise_vulkan=prev=3:mc=1,hwupload=derive_device=cuda" \
       -c:v hevc_nvenc -cq 28 out.mkv
```

With `meta=1` the MV field rides the frames as `AV_FRAME_DATA_SEI_UNREGISTERED` (UUID-keyed)
and round-trips the filtergraph via `av_frame_copy_props`. vmafx, the denoise
fallback, and the NVENC ME-hint patch consume the same versioned section;
the first two can use libpelorus parsing, while the codec-local NVENC bridge
uses its bounded compatible parser.
