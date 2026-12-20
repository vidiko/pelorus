<!-- markdownlint-disable MD013 MD060 -->
# ADR-0263: Check hardware decode at the input to the zero-copy chain

- **Status**: Proposed
- **Implementation**: pending (#105)
- **Date**: 2026-12-20
- **Deciders**: Lusoris
- **Tags**: tester, zero-copy, vulkan, vaapi, nvdec, nvenc

## Context

Every vendor leg in [ADR-0209](0209-zero-copy-vendor-legs.md) starts with raw NV12 and one host upload. Rows K through N of [the hop matrix](../research/0172-zero-copy-audit.md#5-hop-matrix) label that input V (host upload). Those legs check the path from the Vulkan filters to the encoder. Issue #105 also calls for testing decoded device frames at the DRM modifier and `disable_multiplane=1` boundaries. An encoder can receive hardware frames even when the decoder produced software frames and the chain uploaded them.

## Decision

We will extend stage 7 (`zero_copy_chain`) with three device-input legs and check the debug log at both ends of each chain.

1. Keep the four existing vendor legs with `input=raw`. Append `h264_vaapi-intel-vaapi-in` and `h264_vaapi-amd-vaapi-in` with `input=vaapi`. They map VAAPI frames into Vulkan, run denoise, motion compensation and deband with `tiling=drm` on deband, then map back to VAAPI. Append `h264_nvenc-cuda-in` with `input=cuda` and require exactly one NVIDIA hardware Vulkan device for this leg. It uses NVDEC on CUDA device 0, initializes Vulkan separately with `disable_multiplane=1` and runs the same filters with hardware transfers in both directions before NVENC.
2. Encode the shared NV12 fixture to `zc-<name>-in.mkv` with the leg's own encoder, device and driver environment. Keep preparation outside the measured graph. Report preparation failures as `fail` with the prefix `input stream:`.
3. Check for the device, encoder and decode method in that order. Report missing prerequisites as `not_run` with `no_device:`, `encoder_absent:` or `hwaccel_absent:`, respectively. Cache the bounded output of `ffmpeg -hwaccels` with the other build capabilities.
4. Allow no host transfers on device input; hardware hops (credited by their surface-format lines) stay allowed. Keep the encoder frame check. Require `Configure hwmap vaapi -> vulkan.` or a CUDA surface line from `hwupload` under `zc_decoder_frames`. `--self-test --disable zc_decoder_frames` must exit 1, because the planted log without that evidence then passes.
5. Keep the stage verdict unchanged. Any failed leg fails the stage. Otherwise a native or vendor pass suffices, and a software-only pass leaves the stage `not_run`.
6. Bump the tester from 0.4.12 to 0.4.13. The existing report fields and schema accept the new leg names.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| Add device-input legs to `zero_copy_chain`. | The legs share device selection, transfer checks and verdicts. | Each available path needs a preparation encode. | We chose this option to check both boundaries within the existing report. |
| Add a separate stage. | Decode results would have a separate status. | A new stage changes the fixed stage order and report contract. | Per-leg results already identify the failing path. |
| Use only the native leg's Vulkan Video decode. | It already consumes a hardware stream. | It misses the common VAAPI and NVDEC decoders. | It cannot exercise either vendor handoff into Vulkan. |
| Derive Vulkan from CUDA with `vulkan=vk@cu`. | FFmpeg pairs the devices by UUID. | In a test on an RTX 4090, FFmpeg n9.0.2 rejected `vulkan=vk@cu,disable_multiplane=1` with `invalid source device name`. | Derivation alone worked but could not exercise the required `disable_multiplane=1` boundary. |
| Match CUDA and Vulkan device UUIDs in the tester. | This identifies the exact GPU even when several are available. | The tester would need device UUIDs. | The tester redacts these identifiers by design. |
| Accept a successful FFmpeg exit as proof of hardware decode. | The check needs no log parsing. | Software fallback can still exit 0 when the chain uploads host frames. | The exit code cannot establish where decoded frames reside. |

## Consequences

The report distinguishes a missing decode method from a runtime failure and identifies a missing device handoff even if encoding succeeds. The test depends on FFmpeg debug messages. A change to their wording requires checking the captured evidence again. On the NVIDIA leg both hops stay VRAM-to-VRAM copies (row Q of the hop matrix); removing them is gap G1, not this decision.

FFmpeg's `hwupload=derive_device=vulkan` derives the Vulkan device from the filter device (`-filter_hw_device vk`), not from the decoder's CUDA device, so the first hop imports CUDA device 0 frames into the chosen Vulkan device and the leg refuses ambiguous pairings because imports fail on a mismatched card (`cuImportExternalMemory` returned `CUDA_ERROR_UNKNOWN` on both the Arc A380 and Radeon Vulkan devices). With several NVIDIA hardware Vulkan devices, the tester reports `h264_nvenc-cuda-in` as `not_run` with a `no_device:` reason giving the count and explaining why it cannot pair CUDA device 0 without UUIDs. The raw `h264_nvenc` leg still selects the first matching device.

## References

- Issue #105 covers the vendor zero-copy boundaries.
- [ADR-0209](0209-zero-copy-vendor-legs.md) defines vendor legs and encoder frame evidence.
- [Research 0172](../research/0172-zero-copy-audit.md#5-hop-matrix) records the measurements in rows O through Q.
- Source: `req` (paraphrased, 2026-12-20, controller order `rank-dispatch-20261220-0915-pelorus`, frontier rank): take the next unit of milestone 0.5.0; issue #105 has its boundary item open.
