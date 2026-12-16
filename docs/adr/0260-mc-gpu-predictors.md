<!-- markdownlint-disable MD013 MD060 -->
# ADR-0260: Compute the mc search predictors on the GPU

- **Status**: Proposed
- **Date**: 2026-12-09
- **Deciders**: Lusoris
- **Tags**: vulkan, mc, zero-copy
- **Implementation**: pending (#109)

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
8. `meta=0` incurs no host-read barrier, no per-frame host wait, and no copy; `meta=1` still waits once per frame for the side data. With `meta=0` the host can still block in `ff_vk_exec_start` when it reuses an exec context whose last submission is unfinished, and uninit drains pending work.
9. Frame ordering needs no per-frame host wait: frame N+1's exec waits on the timeline semaphore of its reference frame, frame N, which frame N's exec signals when it completes, after its predictor dispatch.
10. Each exec holds its own reference to the five buffers (`ff_vk_exec_add_dep_buf`, ref 1), released when the exec context is reused, waited, or freed.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Keep host predictors | No new shader | Every frame waits (status quo) | That wait is the problem |
| Atomic sums inside the search | No extra dispatch | Int32 overflows past about 2.09 million blocks (2^31/1026) | A fix needs 64-bit atomics (`shaderInt64` + `shaderBufferInt64Atomics`), a new device requirement |
| One-workgroup pass | Constant cost, no per-frame host wait, no new device requirement | One extra dispatch and one extra barrier per frame (with `meta=0` it takes the place of the host-read barrier) | Chosen |
| Fold the reduction into the next search | No extra dispatch | Every search workgroup re-reduces the whole field | Cost grows with blocks squared |

## Consequences

- **Positive**: `meta=0` eliminates the per-frame host wait, copy, and barrier (exec-context reuse can still block, decision 8). The host oracle `pel_mc_build_predictors` stays as the mc-stats fast test reference; `ffmpeg-patches/test/mc-predictor-ab.py` checks on a device that every frame's Pelorus blob is byte-identical to a build of master without the pass.
- **Negative**: one extra dispatch and one extra barrier per frame (with `meta=0` it takes the place of the host-read barrier); in-flight execs pin frames up to the exec pool size, so fixed decoder pools may need `-extra_hw_frames` (zero-copy audit G8 in [research 0172](../research/0172-zero-copy-audit.md)).
- **Neutral**: follow-ups 3B-2 (hand the field to `pelorus_denoise_vulkan=mc=1` on the GPU) and 3B-3 (deferred `meta=1` readback) remain open.

## References

- Source: `req` (paraphrased, 2026-12-07, controller order `rank-dispatch-20261207-0831-pelorus`, frontier rank): take issue #109 slice 3B-1, compute the motion-search predictors on the GPU so `meta=0` needs no per-frame host round trip.
- Issue #109.
- [ADR-0222: device-local storage buffers](0222-device-local-storage-buffers.md).
- [ADR-0255: mapped-memory host reads](0255-mapped-memory-host-reads.md).
- [ADR-0143: FFmpeg 9 migration, build-time SPIR-V](0143-ffmpeg-9-migration.md).
- `scripts/test-mc-pred-arith.py` (arithmetic model check).
- `ffmpeg-patches/test/mc-predictor-ab.py` (device A/B).
