<!-- markdownlint-disable MD013 MD060 -->
# ADR-0262: Defer the `meta=1` motion readback of `pelorus_mc_vulkan`

- **Status**: Proposed
- **Date**: 2026-12-18
- **Deciders**: Lusoris
- **Tags**: vulkan, mc, zero-copy
- **Implementation**: pending (#109)

## Context

[ADR-0260](0260-mc-gpu-predictors.md) moved the mc search predictors and the motion handoff to the GPU. Its decision 8 kept one host wait per frame with `meta=1`: mc submitted a frame's search, waited on its fence at once, copied the motion field back and attached the side data before it accepted the next frame. The GPU then idled while the host built the side data. This ADR records issue #109 slice 3B-3 and replaces the `meta=1` sentence of ADR-0260 decision 8; the rest of ADR-0260 stands.

## Decision

With `meta=1`, `mc_vulkan_activate` submits a search before finishing the oldest frame in a FIFO. The new `async_depth` option (1 to 4, default 2) counts submitted frames awaiting emission, so at the default the next search runs while the host prepares the previous frame's side data. The reference advances at submission. Each FIFO entry owns its input, its search buffers and its optional handoff grids, and records the exec context, grid dimensions, block size and block count of that submission. Mc waits on the oldest entry's exec fence, copies its buffers, attaches the side data and emits it. `async_depth=1` keeps the ADR-0260 behaviour, and `meta=0` ignores the option and emits each frame right after submission.

`pel_vk_init_compute_exec` allocates 4 exec contexts per compute queue (`pelorus_vulkan_input.h`). FFmpeg n9.0.2 hands them out in round-robin order and resets a context's fence at its next start (`libavutil/vulkan.c:568-595`). A FIFO of at most 4 entries therefore waits on the oldest fence before that context can be reused, even with one queue. `mc_config_output` refuses a smaller pool with `AVERROR_BUG`.

In both modes `mc_finish_oldest` publishes handoff entries in output order with the current link sequence. On input status, mc drains the FIFO before it forwards the status and its timestamp. When mc refuses an input frame (interlaced input) or cannot submit it, it drains the FIFO in the same way and holds the error back, so every depth emits the same frames before it fails. Mc returns the error once its output asks for a frame and its input has a new frame or has ended. Simpler forms lose the emitted frames, because `ffmpeg` stops before it reads the sink if the running `av_buffersrc_add_frame_flags` call fails. An error returned at once fails that call directly. An error set as the link status fails it as soon as a filter with FFmpeg's default activation, such as `hwdownload`, receives it. An error returned at the next output request fails it if mc feeds `split` and one branch ends in `nullsink`, because `split` asks again within the same call. One case remains: the frames are still lost if, within that call, a filter after mc asks again and a filter before mc sends another frame, as `fps` does when it repeats one. With `fps=50` on a 25 fps source and a `nullsink` branch, `ffmpeg` writes 10, 9 and 7 of 10 frames at depths 1, 2 and 4. The error also waits as long as the source does: if a live source stalls without ending, mc reports nothing until it resumes or ends, so an application that restarts on errors needs its own timeout. On teardown it frees the exec pool before it releases any remaining FIFO entry.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Wait right after each submission (ADR-0260) | No added latency, one frame kept | The host cannot submit the next search before the readback, so the GPU idles | Kept as `async_depth=1` for callers that need zero added latency |
| Wait on the frame's timeline semaphore | No exec bookkeeping | A later submission that uses the frame as its reference advances the same semaphore, so waiting on its current value can wait for work beyond the search; keeping the original values duplicates what the exec fence already tracks | The fence names the exact submission |
| Wait on the held frame's exec fence (chosen) | Identifies the submission that wrote the mapped buffers; `ff_vk_exec_wait` also releases the exec's dependencies while the FIFO keeps the buffers it copies | Bounded by the exec pool size | Chosen |
| Emit early and attach side data later | No added latency | The frame must carry its side data before `ff_filter_frame` hands it downstream | Impossible |

## Consequences

- **Positive**: on an RTX 4090, depth 2 cuts wall time by 44 % at 1080p and 38 % at 2160p against depth 1; Arc A380 and a Radeon iGPU gain 1 % to 3 %, where the search dominates ([research 0109](../research/0109-mc-gpu-predictors.md)). Each `meta=1` output carries the same motion and confidence data as at depth 1; `ffmpeg-patches/test/mc-readback-ab.py` compares rows and blobs against depth 1.
- **Negative**: a depth of D adds D minus 1 frames of latency. Between submissions mc keeps D distinct input frames: the D minus 1 held frames, of which the newest is also the next reference, and the reference that the oldest held frame's command buffer still reads. That is D minus 1 frames more than before, so one at the default depth of 2. Decoders with a fixed surface pool need room for these frames, and raising `-extra_hw_frames` by D minus 1 adds it. Vulkan decode and VAAPI decode with current libva ignore the option ([frames the filters keep](../usage/ffmpeg.md#frames-the-filters-keep--extra_hw_frames)); there `scripts/check-doc-recipes.py` still requires the value in documented recipes (issue #667). A held frame is also the reference of the next search, so a downstream filter that reads it waits for that search on the GPU.
- **Negative**: when the readback or side-data allocation of the oldest held frame fails, `activate` returns that error without finishing the frames still held. If the graph is then torn down, those frames are freed without their side data and are never emitted. At depth 1 nothing is held, so only the failing frame is lost, as before. Issue #677 tracks the related exec-pool and scheduling follow-ups.
- **Neutral / follow-ups**: `ffmpeg-patches/AGENTS.md` invariant 17 states the FIFO rules; `docs/rebase-notes.md` lists what to recheck on an FFmpeg rebase. `pelorus_analyze_vulkan`, `pelorus_grain_estimate_vulkan` and `pelorus_denoise_vulkan` still wait for each frame (issue #109).

## References

- Source: `req` (paraphrased, 2026-12-17, controller order `pelorus-109-3b3-20261217`): implement issue #109 slice 3B-3, the deferred `meta=1` motion readback in `pelorus_mc_vulkan`, the last open slice of ADR-0260.
- [ADR-0260: mc predictors on the GPU and the motion handoff](0260-mc-gpu-predictors.md), decision 8 (replaced here for `meta=1`).
- [Research 0109](../research/0109-mc-gpu-predictors.md), 3B-3 section: method, results and the timing command.
- [Research 0172](../research/0172-zero-copy-audit.md), rows G7 and G8.
- `ffmpeg-patches/test/mc-readback-ab.py` (device A/B of depths 2 to 4 against depth 1).
