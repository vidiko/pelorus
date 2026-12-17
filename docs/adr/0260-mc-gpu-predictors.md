<!-- markdownlint-disable MD013 MD060 -->
# ADR-0260: Compute the mc predictors on the GPU and hand motion to denoise

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Lusoris
- **Tags**: vulkan, mc, zero-copy
- **Implementation**: landed (#653, #671)

## Context

Every frame of `pelorus_mc_vulkan`, even with `meta=0`, submitted a compute command, waited on the host (`ff_vk_exec_wait`), copied the Q2 quarter-pel field back via `mc_snapshot`, and the host computed the next frame's predictors with `pel_mc_build_predictors` (`ffmpeg-patches/files/pelorus_mc_stats.h`) into a host-visible `prev_mv` buffer and two push constants: per-block values rounded to integer pel half away from zero, plus the rounded mean as the global predictor. Frame N+1 could not start before the host read frame N back.

## Decision

1. A second shader, `ffmpeg-patches/files/vulkan/pelorus_mc_pred.comp.glsl`, runs in the same command buffer after the search as one workgroup of 256 threads (`PEL_MC_PRED_THREADS`).
2. It writes `prev_mv` (2n int32, integer pel, interleaved) and `gpred` (2 int32, rounded mean) in place.
3. Both buffers are `DEVICE_LOCAL`-only; the host never maps them.
4. A fresh `prev_mv` is zeroed with `vkCmdFillBuffer`.
5. The search reads `gpred` from binding 6 instead of push constants; the push block shrinks from 40 to 32 bytes.
6. The reduction uses a fixed-order int32 quotient/remainder fold of 256 partials with no atomics, matching the host `lround` form; the arithmetic model is checked by `scripts/test-mc-pred-arith.py`.
7. Grids above `PEL_MC_PRED_MAX_BLOCKS` (2^26; largest real grid 16384×16384 at bsize 8 = 2^22) are refused with `AVERROR(EINVAL)` and a log line.
8. `meta=0` skips the host-read barrier, the explicit post-submit wait and the copy. With `meta=1`, mc defers the wait and readback until the oldest submitted frame is due for output (3B-3). With `meta=0` the host can still block in `ff_vk_exec_start` when it reuses an exec context whose last submission is unfinished, and uninit drains pending work.
9. Frame ordering needs no per-frame host wait: frame N+1's exec waits on the timeline semaphore of its reference frame, frame N, which frame N's exec signals when it completes, after its predictor dispatch.
10. Each mc exec holds its own references to the five search and predictor buffers and, when packing, both output grids (`ff_vk_exec_add_dep_buf`, ref 1). It releases them when the exec context is reused, waited, or freed.
11. Hand motion and confidence to an adjacent `pelorus_denoise_vulkan=mc=1` on the same queue family in GPU buffers. Keep frame side data as the fallback described in [3B-2](#3b-2--hand-motion-and-confidence-to-denoise-on-the-gpu).

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Keep host predictors | No new shader | Every frame waits (status quo) | That wait is the problem |
| Atomic sums inside the search | No extra dispatch | Int32 overflows past about 2.09 million blocks (2^31/1026) | A fix needs 64-bit atomics (`shaderInt64` + `shaderBufferInt64Atomics`), a new device requirement |
| One-workgroup pass | Constant cost, no per-frame host wait, no new device requirement | One extra dispatch and one extra barrier per frame (with `meta=0` it takes the place of the host-read barrier) | Chosen |
| Fold the reduction into the next search | No extra dispatch | Every search workgroup re-reduces the whole field | Cost grows with blocks squared |

## 3B-2 — Hand motion and confidence to denoise on the GPU

FFmpeg n9.0.2 has no internal or opaque frame side-data type. API users own `AVFrame.opaque_ref`, and `private_ref` must be NULL when the frame leaves its library (`libavutil/frame.h:779-804`). Neither field can carry Pelorus device buffers across filters.

| Carrier | Decision |
| --- | --- |
| Append a Pelorus `AV_FRAME_DATA` type in a libavutil enabler patch | Rejected because the fork's public enum would diverge from the upstream libavutil ABI. |
| Ring in the mc private context | Chosen because direct neighbours can share device buffers without changing the frame ABI or waiting for host readback. Only a direct `pelorus_mc_vulkan` input exposes this prefix to denoise. |
| Keep only the host side-data path | Rejected because mc would still wait for readback on every frame that supplies motion to denoise. |

**Registration.** Both filters initialize their compute exec pools during output configuration, before mc creates its shaders on frame one. `mc_config_output` records the queue family index. With `mc=1`, `pelorus_denoise_vulkan_config_output` checks the input filter name before accessing `PelorusMcPrefix` and registers only if the indices match. A `static_assert` pins the offset of `handoff` in `vf_pelorus_mc_vulkan.c`.

**Packing.** Only a registered consumer adds `pelorus_mc_pack.comp.glsl` after the predictors. The host pushes three uint32 values in order (`grid_cols`, `grid_rows`, `bsize`). Each invocation checks both column and row bounds before indexing either grid. Mc publishes both `DEVICE_LOCAL` buffers when it emits the frame with either `meta` setting.

Mc disables the handoff for the instance on setup failure and skips only the affected frame's pack pass on grid allocation failure. Both paths preserve frame delivery and `meta=1` side data, with one warning per mc instance (`%s` is the FFmpeg error).

```text
Pack setup failed (%s). GPU motion handoff disabled. Denoise will use side data if available.
Grid allocation failed (%s). Skipping GPU motion handoff for this frame.
```

**Lookup.** Mc and denoise count frames from zero on their shared link. Denoise keeps the sequence number with the frame it holds for lookahead, so two references with the same `AVVkFrame` pointer and PTS still have distinct keys. `pel_mc_take` releases older entries from the head of the 16-entry ring and takes the requested sequence only if the pointer and PTS also match. It releases a mismatched entry for that sequence and leaves later entries in FIFO order. Another input, a queue family mismatch or an unusable or absent entry triggers a `PEL_SEC_MOTION` lookup and one `AV_LOG_WARNING` per denoise instance.

**Lifetime.** `avfilter_graph_free` frees `graph->filters[0]` first (`libavfilter/avfiltergraph.c:119-138`). A pooled `FFVkBuffer` is freed through the `FFVulkanContext` stored as pool opaque (`libavutil/vulkan.c:1264-1291`). If that context belonged to mc, denoise could release its last exec reference through a dead context. The handoff pool owns a heap-allocated `FFVulkanContext` with its own device reference. Mc releases the pool on pack setup failure or at teardown. Its free callback releases the allocator and device reference after the last buffer, in either filter teardown order (`pelorus_mc_handoff.h`).

**Ordering.** Both execs add the same input frame as a dependency. Mc's submission signals its timeline semaphore after packing. Denoise waits on that semaphore for `cur` before reading the grids (`libavutil/vulkan.c:859-874,937-940,956-971`, `ff_vk_exec_add_dep_frame` and `ff_vk_exec_submit`). The buffers use `VK_SHARING_MODE_EXCLUSIVE` (`libavutil/vulkan.c:1063`). Keeping both execs in one queue family avoids an ownership transfer even when they use different queues. This ordering needs no host wait. The exec reuse and teardown limits in decision 8 still apply.

Revisit the ring if upstream FFmpeg adds an internal or opaque side-data type or a reviewer rejects access to another filter's private state.

## 3B-3 — Deferred `meta=1` readback

With `meta=1`, `mc_vulkan_activate` submits a search before finishing the oldest frame in a FIFO. The `async_depth` option counts submitted frames awaiting emission. It defaults to 2, so the next search can run while the host prepares side data for the previous frame. The reference advances at submission. Each entry owns its input, search buffers and optional handoff grids and records the exec context, grid dimensions, block size and block count for that submission.

| Alternative | Decision |
| --- | --- |
| Wait immediately after each submission. | Keep this behaviour at `async_depth=1` for callers that need zero added latency. It prevents the host from submitting the next search before readback. |
| Wait on the frame's timeline semaphore. | A later submission can advance the frame's semaphore value when it uses that frame as a reference. Waiting on the current value can therefore wait for work beyond the search. Saving the original signal values would duplicate tracking already provided by the exec fence. |
| Wait on the held frame's exec fence. | Choose this fence because it identifies the submission that wrote the mapped buffers. `ff_vk_exec_wait` also releases the exec's dependencies while the FIFO retains the buffers needed for the copy. |
| Emit early and attach side data later. | This is impossible because the frame must carry its side data before `ff_filter_frame` transfers ownership downstream. |

`pel_vk_init_compute_exec` allocates 4 exec contexts per compute queue (`pelorus_vulkan_input.h`). FFmpeg n9.0.2 hands them out in round-robin order and resets a context's fence at the next start (`libavutil/vulkan.c:568-595`). Limiting the FIFO to 4 entries ensures that mc waits on the oldest fence before that slot can be reused, even with one queue. `mc_config_output` rejects a smaller pool with `AVERROR_BUG`.

A depth of D adds D minus 1 frames of latency. Between submissions mc keeps D distinct input frames: the D minus 1 held frames, of which the newest is also the next reference, and the reference frame that the oldest held frame's command buffer still reads. At depth 1 that is only the previous frame. A held frame is also the reference of the next search, which advances its timeline semaphore, so a downstream filter that reads the frame waits for that search on the GPU as well. With `meta=0` it ignores the depth and emits immediately. In both modes `mc_finish_oldest` publishes handoff entries in output order with the current link sequence. On input status, mc drains the FIFO before forwarding the status and its timestamp. On teardown, it frees the exec pool before releasing any remaining FIFO entries.

## Consequences

- **Positive**: `meta=0` eliminates the per-frame host wait, copy, and barrier (exec-context reuse can still block, decision 8). The host oracle `pel_mc_build_predictors` stays as the mc-stats fast test reference; `ffmpeg-patches/test/mc-predictor-ab.py` checks on a device that every frame's Pelorus blob is byte-identical to a build of master without the pass.
- **Negative**: the predictor pass adds one dispatch and a compute barrier per frame. With `meta=0` this replaces the host-read barrier. A registered denoise consumer adds a pack dispatch and two output buffers per frame. In-flight execs pin frames up to the exec pool size, so fixed decoder pools may need `-extra_hw_frames` (zero-copy audit G8 in [research 0172](../research/0172-zero-copy-audit.md)).
- **Neutral**: deferred readback changes when the host waits. Each `meta=1` output still requires the same motion and confidence data. `ffmpeg-patches/test/mc-readback-ab.py` compares the output rows and blobs against depth 1.

## References

- Source: `req` (paraphrased, 2026-12-07, controller order `rank-dispatch-20261207-0831-pelorus`, frontier rank): take issue #109 slice 3B-1, compute the motion-search predictors on the GPU so `meta=0` needs no per-frame host round trip.
- Issue #109.
- Controller decision (paraphrased), `pelorus-109-3b2-gpu-carrier`, 2026-12-16, direct-neighbour GPU handoff.
- [Research 0109](../research/0109-mc-gpu-predictors.md) covers pack arithmetic, the handoff A/B and the outstanding exec fence issue #666.
- [ADR-0222: device-local storage buffers](0222-device-local-storage-buffers.md).
- [ADR-0255: mapped-memory host reads](0255-mapped-memory-host-reads.md).
- [ADR-0143: FFmpeg 9 migration, build-time SPIR-V](0143-ffmpeg-9-migration.md).
- `scripts/test-mc-pred-arith.py` (arithmetic model check).
- `ffmpeg-patches/test/mc-predictor-ab.py` (device A/B).
