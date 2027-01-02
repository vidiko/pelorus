<!-- markdownlint-disable MD013 -->
# Status

Pelorus is usable for testing and not yet proven as a quality win. This page
says what works, what is measured and what is missing.

## Release

| Item | Value |
| --- | --- |
| Latest release | [v0.4.2](https://github.com/vidiko/pelorus/releases/tag/v0.4.2), 2026-12-24 |
| What a release contains | the FFmpeg patch stack with checksums, signatures, an SBOM and provenance; no prebuilt FFmpeg |
| Interop ABI | 1.5 in v0.4.2, 1.6 on `master`; fields are only ever added ([interop ABI](api/interop-abi.md)) |
| FFmpeg | n9.1 on `master`, n9.0.2 in v0.4.2 |

## What works

- The filters keep frames in GPU memory from decoder to hardware encoder. The
  last full recipe run, on 2026-11-02, passed on an RTX 4090, an Arc A380 and a
  Radeon iGPU; see
  [hardware status of the recipes](usage/ffmpeg.md#hardware-status-of-the-recipes).
- NVENC and QSV can take per-region quality hints from Pelorus, and NVENC can
  take motion hints ([encoder steering](usage/ffmpeg.md#encoder-roi-steering-nvenc--qsv)).
- Film grain can be estimated on the GPU and written as AV1 or H.274 grain
  parameters ([grain estimate](metrics/grain_estimate.md)).

## What is not proven

- **Every filter is `experimental`.** None has yet shown the bitrate saving at
  equal quality, on a fixed set of clips, that would promote it. The
  [filter table](../README.md#modules) names what each one still needs.
- Several measurements came out negative or mixed, and they are published as
  they are. Debanding at the default settings loses to the plain encode through
  NVENC at the measured rates, in a test on one short synthetic clip. See
  [benchmark results](development/bench-results.md).
- NVENC motion hints work but brought no speed gain in the benchmark.

## What is missing

- AMD's AMF encoder has no zero-copy path from Vulkan in FFmpeg n9.1.
- Software encoders (libaom, SVT-AV1, x265) read system memory, so those
  recipes have to copy the frames out of GPU memory.
- No outside hardware report has arrived yet. The [tester kit](usage/tester.md)
  explains how to send one.

## What comes next

The next milestone is 0.5, zero-copy and live integration. The
[roadmap](roadmap.md) lists every milestone with its exit criteria.
