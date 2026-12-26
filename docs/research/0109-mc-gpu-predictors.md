<!-- markdownlint-disable MD013 -->
# Research 0109: GPU predictors for pelorus_mc_vulkan

## Question

Can the next-frame search predictors be computed on the GPU so the host never reads the Q2 field back, making the `meta=0` path fully zero-copy?

## Old call sites

- `mc_snapshot`: after `ff_vk_exec_wait`, one `memcpy` per span copied the Q2 quarter-pel field (and, with `meta=1`, the SAD) from the mapped storage buffers into host scratch, which the host then read element-wise to build the next frame's `prev_mv`.
- `mc_roll_predictors` and `pel_mc_build_predictors` (`ffmpeg-patches/files/pelorus_mc_stats.h`): per-block round of Q2 to integer pel half away from zero, plus the rounded mean as the global predictor `gpred`; every frame the host took a new host-visible `prev_mv` buffer from the pool, wrote the per-block values into it and the mean into two push constants.
- The `prev_mv` host `memset`: the host zeroed the buffer only when it was first allocated or grew, so the first search after a size change started from zero predictors.
- Push constants: `gpred` (2 × int32) occupied 8 bytes of the 40-byte push block passed to the search dispatch.

## FFmpeg API facts

- **Exec reference**: each mc exec retains the five search and predictor buffers via `ff_vk_exec_add_dep_buf` (ref 1) plus the two grids when packing for denoise. It releases them when the exec context is reused, waited, or freed. This is how frame N's predictor dispatch coexists with frame N+1's search in the pool without a host-ordered release.
- **Semaphore ordering**: frame N+1 waits on the reference frame's timeline semaphore, which frame N's exec signals when it completes, after its predictor dispatch. No host wait is needed to establish this ordering.

## Bounds

- Per-block rounding: the host computes `(q ± 2) / 4` with C truncation, half away from zero. GLSL leaves integer division by a negative operand to the implementation, so `q2_to_pel()` divides magnitudes only.
- Mean rounding: the host computes `lround((double)S / (4.0 * n))` for the Q2 sum S. The search clamps every candidate to ±search ≤ 256 pel (the AVOption maximum) and the sub-pel offset to ±0.5, so |Q2| ≤ 1026 and |S| ≤ 1026·n < 2^53: S and 4n are exact doubles. A quotient exactly at k + 0.5 is a representable double, so the division returns it exactly and both sides round it away from zero. Any other quotient lies at least 1/(4n) from a half-integer, while the double division errs by at most 256.5·2^-53 < 1/(4n) for n ≤ 2^26, so `lround()` returns exactly the integer rounding that `round_quotient()` computes.
- Int32 bounds: S itself can exceed int32 (1026·2^26 > 2^31), so the sum is never formed. Each thread sums at most ceil(n/threads) blocks, |partial| ≤ 2^18·1026 < 2^31; thread 0 then folds the partials into a quotient and a remainder against d = 4n ≤ 2^28, with |remainder| < 2d before each fold. The host refuses grids above `PEL_MC_PRED_MAX_BLOCKS` = 2^26 blocks; the largest real grid, 16384×16384 at bsize 8, has 2^22.

## A/B method

`ffmpeg-patches/test/mc-predictor-ab.py`: 2 sources × 3 option sets, 48 frames, `meta=1`, with the frame count capped at the source by `trim=end_frame` (an output cap let `showinfo` print one frame past it). Every frame's Pelorus blob (the `PEL_SEC_MOTION` stats, MV grid and confidence grid) must be byte-identical between a baseline build of master at the branch's merge base (`c9168b4`) and a build of this branch on the same device.

## Results

Measured 2026-12-09 on one workstation, baseline build of `c9168b4` against a build of this branch, both linked by `ffmpeg-patches/test/build-and-run.sh`:

| Device | Driver | Frames per case | Cases byte-identical |
| --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090 | NVIDIA 620.85.02 | 48 | 6 of 6 |
| Intel Arc A380 (DG2) | Mesa 26.3.1 ANV | 48 | 6 of 6 |
| AMD Ryzen 9 9950X3D iGPU (RAPHAEL_MENDOCINO) | Mesa 26.3.1 RADV | 48 | 6 of 6 |
| llvmpipe (LLVM 23.1.3) | lavapipe, Mesa 26.2.5 | 16 | 6 of 6 |

The baseline build run against itself is identical in all six cases, so the blobs carry nothing build- or run-dependent.

Planted defect: `q2_to_pel()` truncating negative values instead of rounding them half away from zero.

- Planted only in the generated patch 0007, so the build carries it while `files/` stays clean, it makes the A/B on the RTX 4090 report a difference in all six cases, first at frame 2 (the first frame searched with predictors from the pass). The mutant changes the result only for negative values, so the positive pan's field also holds negative block vectors.
- Planted in the canonical shader, it fails `scripts/test-mc-pred-arith.py` ("shader q2_to_pel() changed").

Validation on lavapipe (Khronos validation layer, `ffmpeg-patches/test/vulkan-lavapipe-filters.sh`): the default mode passes every filter at 320x180 and 1280x720 with no VUID, and `--soak` passes `mc`, `mc_meta0` and `mc_denoise` at 300 and 3000 frames with no VUID and at most 1984 KiB maxrss growth (bound 16 MiB). `mc_meta0` attaches no side data, as intended.

## 3B-2 — GPU motion handoff to denoise

### Choosing a carrier

FFmpeg n9.0.2 defines no internal or opaque frame side-data type. `AVFrame.opaque_ref` belongs to API users and `private_ref` must be NULL on leaving the library (`libavutil/frame.h:779-804`). Adding a Pelorus `AV_FRAME_DATA` type would fork libavutil's public enum. Keeping only the side-data route would retain mc's per-frame readback wait and denoise's CPU repack.

[ADR-0260](../adr/0260-mc-gpu-predictors.md) chooses a ring in mc's private context for direct neighbours (controller decision `pelorus-109-3b2-gpu-carrier`, paraphrased, 2026-12-16). Revisit if FFmpeg gains an internal or opaque side-data type or a reviewer rejects sharing private filter state.

With `mc=1`, denoise registers through `PelorusMcPrefix` only for an immediate `pelorus_mc_vulkan` input on the same compute queue family. A different input, a queue family mismatch or a frame without a usable entry triggers a `PEL_SEC_MOTION` lookup. Denoise warns once per instance and uses same-coordinate taps if the side data lacks a usable motion and confidence pair (`vf_pelorus_denoise_vulkan.c`, `denoise_take_motion` and `denoise_setup_buffers`).

With `lookahead=1`, mc can publish two pairs of `DEVICE_LOCAL` buffers before denoise processes the first frame. Duplicate references can share both the `AVVkFrame` pointer and PTS, including `AV_NOPTS_VALUE`. Mc numbers every frame it sends from zero. Denoise counts every frame it consumes on that same link and saves the sequence with the held frame through the EOF flush.

The ring holds up to 16 entries. `pel_mc_take` releases both buffers of each older entry, including any stranded by an earlier error. At the requested sequence it transfers the buffers only if the frame pointer and PTS also match. Otherwise it releases them and reports a miss. The scan stops before any later sequence, preserving FIFO order (`ffmpeg-patches/files/pelorus_mc_handoff.h:147-183`).

### Lifetime and ordering

- `avfilter_graph_free` starts with `graph->filters[0]` (`libavfilter/avfiltergraph.c:119-138`). Denoise can still hold an exec reference after mc is gone. The pooled `FFVkBuffer` free callback dereferences the pool's opaque `FFVulkanContext` (`libavutil/vulkan.c:1264-1291`), so borrowing mc's context would leave a dangling pointer. The pool owns a heap context and a device reference until its free callback runs after the last buffer in either teardown order. If pack shader setup fails after allocation, `pel_mc_pool_init` returns early on retry to preserve the existing pool and allocator (`pelorus_mc_handoff.h:104-131`).
- FFmpeg sets `hwctx` during output configuration (`libavfilter/vulkan_filter.c:163-168,209-225`). At that point both filters call `pel_vk_init_compute_exec`, which selects the compute family with `ff_vk_qf_find`. Mc publishes `s->qf->idx` in `mc_config_output`. Denoise compares it with its own index in `pelorus_denoise_vulkan_config_output` before registering. The buffers use `VK_SHARING_MODE_EXCLUSIVE` (`libavutil/vulkan.c:1063`), so limiting access to one family avoids a queue family ownership transfer.
- Mc adds its input frame as a dependency and signals its timeline semaphore after the pack dispatch. Denoise adds that same frame as `cur` and waits on the GPU (`vf_pelorus_mc_vulkan.c`, `mc_bind_images`, `vf_pelorus_denoise_vulkan.c:649-652`). `ff_vk_exec_add_dep_frame` records the wait and signal values and `ff_vk_exec_submit` advances the timeline (`libavutil/vulkan.c:859-874,937-940,956-971`).
- `host_waits` counts explicit `ff_vk_exec_wait` calls for readback. Reusing an unfinished slot in `ff_vk_exec_start` and draining at teardown can still block. Issue #666 remains open. An error after start and before submit can leave the slot's fence reset, so the next start on that slot waits forever.

### Pack arithmetic

Only a registered consumer adds `pelorus_mc_pack.comp.glsl` after the predictor pass. `mc_init_pack_shader` reserves 12 bytes and `mc_record_pack` pushes three uint32 values in order (`grid_cols`, `grid_rows`, `bsize`). The shader rejects columns and rows outside the grid before computing a linear index. It clamps each Q2 component to signed 16 bits and packs x low and y high, matching the host repack for binding 6. Binding 7 takes one confidence value per 32-bit word (`vulkan/pelorus_mc_pack.comp.glsl`, `vf_pelorus_denoise_vulkan.c:579-589`).

For `scale = 256 × bsize²`, integer rounding of `255 × (scale − 10 × SAD) / scale` must reproduce the double operations in `mc_alloc_conf_grid` (`vf_pelorus_mc_vulkan.c`). At `SAD / scale` of 7/100 and 7/300 the double results fall just below the exact halves 76.5 and 195.5. Subtracting one from the rounding numerator only at those ties restores the host result.

The fast test `mc-pack-arith` (`scripts/test-mc-pack-arith.py`) checks every `bsize` from 8 through 32 and every SAD through saturation. All larger SADs return zero before multiplication, including the two highest uint32 values checked explicitly. Its self-test rejects 11 planted defects, including a missing row guard and mismatched push constants. The fast test `shader-pelorus_mc_pack-compile` compiles the shipped shader.

### Handoff A/B method

The verbose shutdown lines distinguish a GPU handoff from a side-data lookup (`mc_vulkan_uninit` in `vf_pelorus_mc_vulkan.c`, `vf_pelorus_denoise_vulkan.c:1119-1122`).

```text
pelorus_mc_vulkan: frames=N host_waits=W max_pending=P
pelorus_denoise_vulkan: frames=N host_waits=W gpu_mv_handoffs=H mv_fallbacks=F
```

`ffmpeg-patches/test/mc-denoise-handoff-ab.py` compares the direct `meta=0` chain with `meta=1` followed by `null` to force side data on the same build. It requires byte-identical frame pixels by `framemd5`, one warning on the reference path and mc `host_waits=0` on the direct path. Every frame must take the GPU handoff with no fallback, because mc fills the ring for every frame, the first included. The 16 cases cross 1080p and 2160p, block sizes 16 and 32, runs of 1 and 8 frames, and denoise `lookahead=0` and `lookahead=1` (`mc-denoise-handoff-ab.py:23-25`). With `lookahead=1` denoise holds each frame while mc publishes the next one, so those cases exercise the sequence lookup. The lavapipe soak rows are `mc_handoff` and `mc_fallback` (`ffmpeg-patches/test/vulkan-lavapipe-filters.sh:60-61`).

### Results

Measured 2026-12-17 after the switch to sequence-based lookup and the pack-failure fallback, with one build from the full series replay of this branch (`ffmpeg-patches/test/build-and-run.sh`, exit 0, MC_GAIN_SKIP naming the stale driver records of the mc gain smoke). The replay compiled against Vulkan-Headers 1.4.363: the host's 1.4.370 no longer defines `VK_KHR_PORTABILITY_SUBSET_EXTENSION_NAME`, which FFmpeg n9.0.2 `libavutil/hwcontext_vulkan.c` uses. Earlier rounds passed the eight `lookahead=0` cases on all four devices: before the review fixes on 2026-12-16 and after them on 2026-12-17. `mc-denoise-handoff-ab.py` passed all 16 cases on each device: byte-identical frames between the handoff and the side-data path, mc `host_waits=0`, a GPU handoff on every frame with no fallback, and one fallback warning on the `null` chain.

| Device | Driver | Cases | Log sha256 |
| --- | --- | --- | --- |
| NVIDIA GeForce RTX 4090 | NVIDIA 620.85.02 | 16/16 | `72dbe3e4c0ae` |
| Intel Arc A380 (DG2) | Mesa 26.3.2 ANV | 16/16 | `2366c29d61b4` |
| AMD Raphael iGPU (RADV) | Mesa 26.3.2 RADV | 16/16 | `1e629dc8f90c` |
| llvmpipe (lavapipe) | Mesa 26.2.5, LLVM 23.1.3 | 16/16 | `45096064cb17` |

The logs are kept in the maintainer's local evidence store (`.workingdir/evidence/109-3b2/ab-*-r5.log`); rerun the tool with `--ffmpeg` on a replay build to reproduce them.

## 3B-3 Deferred `meta=1` readback

[ADR-0262](../adr/0262-mc-deferred-readback.md) records the decision and its alternatives.

Run `ffmpeg-patches/test/mc-readback-ab.py --ffmpeg PATH --device N` on one replay build. Use the same device for each depth. The runner trims a moving 1280×720 source before upload to 1, 2, 3, 8 or 24 frames and uses block sizes 8 and 16. The short clips exercise the input status drain. Longer clips reuse FIFO slots.

For each clip, compare `async_depth=2`, `3` and `4` with `async_depth=1`. Require the requested number of complete `framemd5` rows in order, including PTS, and compare the Pelorus blobs from `showinfo` byte for byte. Each frame must carry exactly one blob. Every depth runs twice: the blobs come from a run at log level `info`, the shutdown counters from one at `verbose`, and both must give the same rows. `host_waits` must equal the frame count and `max_pending` must equal the smaller of the depth and the frame count. These counters measure calls and queue occupancy. They do not measure elapsed time.

Repeat the depth 1 and 4 comparison on 24 frames at block size 16 with a directly connected `pelorus_denoise_vulkan=mc=1` at both `lookahead=0` and `lookahead=1`. Place `showinfo` after denoise to keep the filters adjacent. Require identical pixels, a GPU handoff for every frame and zero fallbacks. For validation and lifetime checks, use the `mc_fallback` (depth 1), `mc` (depth 2) and `mc_denoise` (depth 4) rows of `ffmpeg-patches/test/vulkan-lavapipe-filters.sh`.

The runner also sends five progressive frames followed by interlaced ones, which mc refuses. Every depth from 1 to 4 must write all five frames before FFmpeg fails, both in a linear graph and with a `split` whose second branch ends in `nullsink`. All three GPUs pass. When mc returned the error at the next output request, the `split` graph wrote 5, 4 and 2 frames at depths 1, 2 and 4 on the RTX 4090.

`showinfo` prints a payload one byte per log call, so at `-v verbose` a message of another FFmpeg thread can land inside it. On an Arc A380 the message about the end of the input did so in every 8-frame run. The blob reader in `ffmpeg-patches/test/analyze-maps-check.py` refuses such a split payload, because nothing in the log marks where the foreign text ends; its self-test plants the split forms and a lost byte. The comparison therefore reads the blobs at `info`.

### Results

| Check | RTX 4090 | Arc A380 | Radeon iGPU (RADV) | lavapipe |
| --- | --- | --- | --- | --- |
| `mc-readback-ab.py`: depths 2, 3 and 4 against depth 1, frames and side data byte-identical | 12 of 12 | 12 of 12 | 12 of 12 | 12 of 12 |
| `mc-denoise-handoff-ab.py`: GPU handoff against side data | 16 of 16 | 16 of 16 | 16 of 16 | 16 of 16 |

The lavapipe soak (`vulkan-lavapipe-filters.sh --soak`, 3000 frames, validation layer on) passes for `mc` (depth 2), `mc_denoise` (depth 4), `mc_fallback` (depth 1) and `mc_handoff` with no validation message and no memory growth above its limit.

### Cost of each depth

Measured 2026-12-17 on one replay build (full series replay, exit 0, Vulkan-Headers 1.4.363 as in 3B-2, `MC_GAIN_SKIP` naming the stale driver records). Eight uploaded `testsrc2` frames loop through `pelorus_mc_vulkan` into a null output, so decode, upload per frame and download are not in the numbers. Wall time is the `rtime` of `-benchmark`, the median of three interleaved runs, on a host that other builds also loaded. One run, with `DEVICE`, `SIZE`, `FRAMES` and the mc options replaced per cell:

```sh
ffmpeg -hide_banner -nostdin -benchmark -init_hw_device vulkan=vk:DEVICE -filter_hw_device vk \
  -f lavfi -i testsrc2=size=SIZE:rate=30,scroll=horizontal=0.004:vertical=0.002 \
  -vf "trim=end_frame=8,format=nv12,hwupload,loop=loop=-1:size=8,setpts=N/30/TB,trim=end_frame=FRAMES,pelorus_mc_vulkan=meta=1:async_depth=2,null" \
  -f null -
```

| Device | Size, frames | `async_depth=1` | `async_depth=2` | `async_depth=4` | `meta=0` |
| --- | --- | --- | --- | --- | --- |
| RTX 4090 | 1920x1080, 400 | 0.829 s | 0.461 s | 0.455 s | 0.375 s |
| RTX 4090 | 3840x2160, 120 | 0.913 s | 0.562 s | 0.597 s | 0.430 s |
| Arc A380 | 1920x1080, 200 | 14.020 s | 13.592 s | 13.585 s | 13.552 s |
| Arc A380 | 3840x2160, 60 | 16.050 s | 15.540 s | 15.538 s | 15.554 s |
| Radeon iGPU (RADV) | 1920x1080, 100 | 3.417 s | 3.375 s | 3.371 s | 3.365 s |
| Radeon iGPU (RADV) | 3840x2160, 40 | 5.464 s | 5.329 s | 5.325 s | 5.314 s |

- On the RTX 4090, depth 2 takes 44 % less time than depth 1 at 1080p and 38 % less at 2160p. What remains above `meta=0` is the copy and the host statistics.
- On the two slower GPUs the search itself dominates, so the gain is about 3 % on the Arc A380 and 1 % to 2 % on the Radeon.
- Depth 4 is not faster than depth 2 on any device beyond the spread of the runs, and it adds two more frames of latency. The default is therefore 2.

The documented decode recipes were rerun at the default depth on the RTX 4090: Vulkan decode to `hevc_vulkan` with `mc` and denoise, NVDEC to `hevc_nvenc` with `mc` and denoise and with `-pelorus_me_hints 1`, software decode to `hevc_nvenc` (120 and 3000 frames), and the `pelorus_scenecut` recipe. Every output decodes to the full frame count. VAAPI decode on the Arc A380 with `async_depth=4` and denoise also passes all 120 frames.

The logs are kept in the maintainer's local evidence store (`.workingdir/evidence/109-3b3/`).
