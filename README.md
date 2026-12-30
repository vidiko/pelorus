<!-- markdownlint-disable MD013 MD060 -->
# Pelorus

Pelorus is a set of FFmpeg filters that clean up video on the graphics card before a hardware encoder compresses it.

[![Release](https://img.shields.io/static/v1?label=release&message=v0.4.2&color=3b82f6&labelColor=111a35)](https://github.com/vidiko/pelorus/releases)
[![CI](https://img.shields.io/github/actions/workflow/status/vidiko/pelorus/ci.yml?branch=master&label=CI&labelColor=111a35)](https://github.com/vidiko/pelorus/actions/workflows/ci.yml)
[![Licence](https://img.shields.io/badge/licence-EUPL--1.2-3b82f6?labelColor=111a35)](LICENSE)

<!-- markdownlint-disable MD033 -->
<picture>
  <source media="(max-width: 600px)" srcset="docs/assets/readme-phone.png">
  <img src="docs/assets/readme.png" width="100%" alt="Pelorus. A dolphin leaps beside a compass on a pier.">
</picture>
<!-- markdownlint-enable MD033 -->

**[Read the documentation](https://vidiko.github.io/pelorus/)** · [Try a GPU pipeline](https://vidiko.github.io/pelorus/usage/ffmpeg/#hardware-status-of-the-recipes)

You may want it if you encode with NVENC, QSV, VAAPI or Vulkan Video. Those
encoders are fast, but dark scenes can come out banded, and noise eats up bit
rate. Pelorus works on such flaws first, while the frames are still in graphics
memory.

All filters are experimental: the examples in the guide run on NVIDIA, AMD and
Intel GPUs, but no filter has yet shown smaller files at the same quality on a
fixed set of clips, so [look at the measurements](docs/development/bench-results.md)
and try them on your own footage.

## Get started

Build the library and run the quick tests. You need Git, a C compiler, Python,
[Meson, Ninja and glslang](docs/development/build.md):

```bash
git clone https://github.com/vidiko/pelorus && cd pelorus
meson setup build && ninja -C build
python3 scripts/run-meson-test.py -C build --suite=fast
```

The last lines count the tests that passed. `Fail: 0` and no timeouts mean that all is well.
On a slow or busy machine, add `-t 3` to give each test more time. Some tests need extra tools;
without them they are counted as skipped. Meson writes your shell's variables to its logs. The script
first drops those named like credentials, such as `GH_TOKEN`; unset others yourself, such as `MYSQL_PWD`.

## Use the filters

The filters are patches for FFmpeg. One script builds an FFmpeg with them and
leaves your system FFmpeg alone. You need Linux with a Vulkan driver, the
Vulkan headers and loader, and the [build tools](docs/development/build.md), plus
`make`, `pkg-config`, `nasm`, `glslc`, `glslangValidator`, `curl`, `cosign`, and
the GitHub CLI signed in with `gh auth login`. Each encoder except Vulkan Video
also needs its [development package](docs/getting-started.md#what-you-need), or
the script leaves it out; x265 is never part of this build. The tests after the
build use `clang-tidy` and the development packages of oneVPL and dav1d. Run this
in the `pelorus` folder:

```bash
git clone https://github.com/FFmpeg/FFmpeg.git ../ffmpeg
FFMPEG_REPO="$PWD/../ffmpeg" KEEP_DIR="$PWD/../pelorus-ffmpeg" \
  ffmpeg-patches/test/build-and-run.sh
```

The script tests what it built. A test that cannot run on your computer prints
`SKIP:` and a reason, and the script stops with an error that names a variable.
To accept the skip, set that variable to a part of the reason that holds no path,
and start again. `KEEP_DIR` must be a folder that does not exist yet. Then decode,
deband and encode on one GPU:

```bash
export LD_LIBRARY_PATH="$PWD/../pelorus-ffmpeg/lib"
../pelorus-ffmpeg/ffmpeg -init_hw_device vulkan=vk:0 -filter_hw_device vk \
  -hwaccel vulkan -hwaccel_device vk \
  -hwaccel_output_format vulkan -i input.mkv \
  -vf "pelorus_deband_vulkan=range=15:thry=0.012" \
  -c:v hevc_vulkan -pix_fmt vulkan -qp 28 out.mkv
```

This needs Vulkan Video decode for your input and HEVC encode. For AV1, write
`av1_vulkan` instead, but play the result: on an RTX 4090 with driver 615.71.09
it made files that [did not fully decode](docs/usage/ffmpeg.md#cross-vendor-via-vulkan-adr-0114-tier-2).
Every other encoder takes the frames in its own way:

| Encoder | How the frames get there | Recipe |
| --- | --- | --- |
| Vulkan Video | directly | [Vulkan](docs/usage/ffmpeg.md#full-zero-copy-vulkan-decode--filters--vulkan-hw-encode) |
| NVENC | copied inside GPU memory | [NVENC](docs/usage/ffmpeg.md#nvenc-nvdec--vulkan-filters--nvenc) |
| VAAPI, QSV on Linux | mapped, no copy | [VAAPI and QSV](docs/usage/ffmpeg.md#zero-copy-into-vaapi-and-qsv-encoders-linux) |
| libaom, SVT-AV1, x265 | through system memory, which these encoders read | [Software encoders](docs/usage/ffmpeg.md#software-encoders-hwdownload-is-inherent) |
| AMF | no path from Vulkan in FFmpeg n9.0.2 | [AMF](docs/usage/ffmpeg.md#amf-and-windows) |

The [tester images](docs/usage/tester.md#tester-images) check in a container what
works on your GPU, and write a report. They do not convert your videos.

## Architecture

```mermaid
%%{init: {'theme': 'base', 'themeVariables': {'fontFamily': 'ui-sans-serif, Segoe UI, Helvetica, Arial, sans-serif', 'fontSize': '15px', 'primaryColor': '#111a35', 'primaryTextColor': '#e2e8f0', 'primaryBorderColor': '#3b82f6', 'lineColor': '#3b82f6', 'edgeLabelBackground': '#111a35', 'tertiaryColor': '#0b1020'}}}%%
flowchart TD
  src["Source video"]:::input --> dec["Hardware decoder"]:::step
  dec -->|frames in GPU memory| filt["Pelorus filters<br/>Vulkan compute"]:::gpu
  filt -->|frames in GPU memory| enc["Hardware encoder<br/>Vulkan Video, NVENC, QSV, VAAPI"]:::step
  filt -.->|side data| vmafx["vmafx<br/>quality measurement"]:::cpu
  enc --> out["Encoded video"]:::input
  out --> vmafx
  classDef input fill:#0b1020,stroke:#06b6d4,stroke-width:2px,color:#e2e8f0
  classDef step fill:#111a35,stroke:#3b82f6,stroke-width:2px,color:#e2e8f0
  classDef gpu fill:#06b6d4,stroke:#0b1020,stroke-width:2px,color:#0b1020
  classDef cpu fill:#7c3aed,stroke:#0b1020,stroke-width:2px,color:#f8fafc
```

What the filters measure travels with each frame as side data: banding, motion
and grain. Patched encoders can use it to place bits, and the sibling project
[vmafx](https://github.com/vidiko/vmafx) reads it when it scores the result. The
[architecture overview](docs/architecture/overview.md) has the details.

## Modules

### Filters

For animation, the [anime tune](docs/usage/anime.md) chains the filters in the
recommended order. "Stance" says how far a filter is proven.

<!-- gate: filter-stance -->
| Filter | Purpose | Stance | Evidence / what promotes it |
|---|---|---|---|
| `pelorus_deband_vulkan` | Smart deband (f3kdb): flatten banding + TPDF/blue-noise dither, detail-protected, zero-copy | `experimental` | Available for smart debanding today; promotion requires pinned-corpus BD-rate evidence that survives encoding ([bench #200](https://github.com/vidiko/pelorus/issues/200)). |
| `pelorus_dehalo_vulkan` | Anime/2D dehalo + dering: single-pass GPU port of DeHalo_alpha + FineDehalo, removes the ring next to line-art (luma by default; optional selected chroma); foundation of `tune=anime` | `experimental` | Available for anime/2D halo and ringing cleanup today; promotion requires pinned-corpus halo-energy and BD-rate evidence ([bench #201](https://github.com/vidiko/pelorus/issues/201)). |
| `pelorus_denoise_vulkan` | Edge-preserving spatio-temporal denoise (the biggest BD-rate lever): NLM-lite joint bilateral + gated temporal averaging over a causal window, with optional motion-compensated warp | `experimental` | Available for edge-preserving temporal denoise today; promotion requires a pinned-corpus four-arm comparison against encoder temporal filtering ([bench #198](https://github.com/vidiko/pelorus/issues/198); historical claims not comparable (ADR-0223, #131)). |
| `pelorus_analyze_vulkan` | Measured banding/variance/edge stats and per-cell maps → interop side data (GPU reduction + readback) | `experimental` | Available for banding, variance, edge, and ROI measurement today; promotion requires pinned-corpus ROI gains across every capable encoder ([bench #204](https://github.com/vidiko/pelorus/issues/204)). |
| `pelorus_grain_estimate_vulkan` | Film-grain param estimation (GPU per-band HF-residual) → PEL_SEC_FILMGRAIN + native AV1 side data | `experimental` | Available to estimate film-grain parameters today; on synthetic AV1 grain its error is within that of noise_model and grav1synth at about 50 times their speed ([bench #203](https://github.com/vidiko/pelorus/issues/203)); promotion requires pinned-corpus BD-rate evidence on real film grain ([milestone 14](https://github.com/vidiko/pelorus/milestone/14)). |
| `pelorus_mc_vulkan` | Block matching sends motion and confidence to an adjacent `pelorus_denoise_vulkan=mc=1` in GPU buffers. With `meta=1`, it also exports side data for encoder hints, `pelorus_scenecut` and non-adjacent denoise. | `experimental` | Available for motion side data and denoise warping today; promotion requires pinned-corpus MC-denoise evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)). |
| `pelorus_fgs` (BSF) | Inserts an H.274 FGC SEI into HEVC so a decoder re-synthesizes grain: a static AVOption model by default, or per frame from the estimator's `PEL_SEC_FILMGRAIN` carried in the encoder's user data SEI (`source=sidedata`, 8-bit, ADR-0206) | `experimental` | Available to insert static or per-frame H.274 film-grain metadata today; promotion requires pinned-corpus grain-synthesis BD-rate evidence ([bench #197](https://github.com/vidiko/pelorus/issues/197)). |
| `pelorus_scenecut` | Scene-cut → forced IDR: metadata-only consumer (NOT a Vulkan filter) that reads `mc`'s `PEL_SEC_MOTION.has_scene_cut` and sets `pict_type=I` so the encoder opens a fresh GOP at the cut — vendor-neutral, no per-encoder patch; the `ffmpeg` CLI needs `-force_key_frames source` | `experimental` | Available to force IDRs from Pelorus scene-cut metadata today; promotion requires pinned-corpus scene-cut BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)). |
| `pelorus_aa_vulkan` | Anime warp anti-aliasing (awarpsharp2) + optional line-darkening (FastLineDarken): de-jaggies line-art via blurred-edge-map gradient warp, luma by default with optional selected chroma, no side data; 2nd stage of the anime `tune` chain | `experimental` | Available for anime line-art anti-aliasing today; promotion requires pinned-corpus anti-aliasing quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)). |
| `pelorus_deblock_vulkan` | Re-encode deblock/dering: gated `[1 2 1]` low-pass across the prior codec's DCT block grid, smooths blocking so the new encoder skips it as false residual (luma by default; optional selected chroma); runs early, before deband | `experimental` | Available for prior-codec block-grid cleanup today; promotion requires pinned-corpus deblocking quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)). |
| `pelorus_borderfix_vulkan` | Dirty-line / border repair: clamp the dirty edge band onto the clean interior rect (the zero-copy GPU equivalent of `fillborders=smear`); all planes, per-plane-pixel widths; runs first, before any other stage | `experimental` | Available for deterministic dirty-border repair today; promotion requires pinned-corpus border-repair quality and BD-rate evidence ([bench #202](https://github.com/vidiko/pelorus/issues/202)). |

The stack is 23 patches against FFmpeg n9.0.2, on top of the
[shared FFmpeg fixes](docs/development/build.md#the-shared-ffmpeg-fix-series-comes-first).

### Core library in `libpelorus/`

| Module | Purpose | Key dep |
|---|---|---|
| `include/pelorus/interop.h` + `src/interop.c` | The Pelorus⇄vmafx side-data ABI (pack/parse, append-only, vendored by vmafx) | — |
| `include/pelorus/telemetry.h` + `src/telemetry*.c` | FFmpeg-free encoder telemetry records, validation, normalisation, and x264/x265/SVT-AV1/VVenC/FFmpeg/libaom adapters | libm |
| `include/pelorus/quality.h` + `src/quality.c` | Time-aligned quality window section (ABI 1.6), rational PTS alignment, and x265/SVT-AV1/libaom zone emitters | libm |
| `include/pelorus/deband.h` + `src/deband_params.c` | Smart-deband parameter contract (shared by filter + autotune) | — |
| `shaders/pelorus_deband.comp` | Standalone reference deband shader (f3kdb) | glslang |
| `test/interop_test.c` | Shared ABI conformance fixture | — |

## Contribute

[CONTRIBUTING.md](CONTRIBUTING.md) has the rules, and
[docs/principles.md](docs/principles.md) the engineering contract. Agents read
[AGENTS.md](AGENTS.md) first. Most useful from outside: run the
[tester kit](docs/usage/tester.md) on a
[GPU the project does not own](docs/usage/hardware-we-need.md) and send the report.

```bash
meson setup build && ninja -C build
python3 scripts/run-meson-test.py -C build --suite=fast --print-errorlogs
make verify-all
```

## Support

Questions and bugs: [open an issue](https://github.com/vidiko/pelorus/issues) or
ask on [Discord](https://discord.gg/xrNmh56vb7). If Pelorus is useful to you, you
can support it through [GitHub Sponsors](https://github.com/sponsors/lusoris) or
[Ko-fi](https://ko-fi.com/lusoris). Report security bugs [in private](SECURITY.md).

## Roadmap and releases

Pre-1.0 (`v0.4.0`). That is the version in the build files on `master`; the
latest release is v0.4.2. A release holds the signed patch stack, not a prebuilt
FFmpeg. Options and the C API may change before 1.0 ([tunable options](docs/api/control-plane.md):
breaking changes only together with VMAFx); side data only ever gains fields and sections.

- [Roadmap](docs/roadmap.md): the next milestone is 0.5, zero-copy and live
  integration.
- [Landed so far](docs/development/landed.md): what each build step delivered.
- [Changelog](CHANGELOG.md).

## Upstream and licence

Pelorus builds on [FFmpeg](https://ffmpeg.org/). Its own code is under the
[EUPL-1.2](LICENSE), a reciprocal licence; what it adds to FFmpeg stays under
FFmpeg's terms:

| Code | Licence | Text |
| --- | --- | --- |
| `libpelorus`, tools, scripts, docs, build and CI | EUPL-1.2, except parts marked otherwise in the file or in [`REUSE.toml`](REUSE.toml) | [`LICENSE`](LICENSE) |
| Filters, bitstream filter, headers and shaders added to FFmpeg (`ffmpeg-patches/files/`), and the patches | LGPL-2.1-or-later | [`LICENSES/LGPL-2.1-or-later.txt`](LICENSES/LGPL-2.1-or-later.txt) |
| Vendored superpowers skills and Praetor's interfig figure engine | MIT | [`LICENSES/MIT.txt`](LICENSES/MIT.txt) |

[docs/licensing.md](docs/licensing.md) explains what this asks of a product that
ships Pelorus. [`REUSE.toml`](REUSE.toml) records the licence of every file.
Releases up to `v0.2.2` stay available under BSD-2-Clause-Patent.

## The name

A [pelorus](https://en.wikipedia.org/wiki/Pelorus_(instrument))
(say "pih-LOR-us", [/pɪˈlɔːɹəs/](https://en.wiktionary.org/wiki/pelorus)) is a
sighting instrument for taking bearings at sea, reportedly named after Hannibal's
pilot. Pelorus takes its bearings from the picture before the encoder sets off.

## Standards & Governance

Pelorus adopts the Praetor/HISS policy. Findings in its debt baseline: <!-- gen:baseline-count -->0<!-- /gen:baseline-count -->.
[Governance](docs/development/governance.md) describes the checks and how they run.

| Gate | Command | Description |
| :--- | :--- | :--- |
| **Full verification** | `make verify-all` | Builds and tests, and checks the documentation, the agent files and the HISS policy |
| **HISS audit** | `make audit` | Applies the pinned <!-- gen:baseline-count -->0<!-- /gen:baseline-count -->-finding baseline ratchet |

<!-- praetor:readme-governance:start -->
[![HISS Adopted][praetor-hiss-badge]][praetor-hiss-agents]
[![Documentation Governance][praetor-docs-badge]][praetor-docs-runs]

Praetor manages this repository's declared governance policy. This managed
block records adoption state; it is not a verification certificate.

**Verification**: `make verify-all` runs the repository's configured
verification cascade.

**HISS Audit**: `praetorctl audit` enforces policy, generated-surface
integrity, and the debt ratchet.

**Context Sync**: `praetorctl compile-context --verify` verifies every
generated agent context against `AGENTS.md`.

**Documentation**: `make docs-lint` enforces locked Markdown style and the
private scratch-link policy.

**Debt Baseline**: `.standards-baseline.json` anchors the debt ratchet at
0 recorded infractions; audit forbids growth.

[praetor-hiss-badge]: https://img.shields.io/badge/Standards-HISS%20Adopted-blue
[praetor-hiss-agents]: https://github.com/vidiko/pelorus/blob/HEAD/AGENTS.md
[praetor-docs-badge]: https://github.com/vidiko/pelorus/actions/workflows/praetor-docs.yml/badge.svg
[praetor-docs-runs]: https://github.com/vidiko/pelorus/actions/workflows/praetor-docs.yml
<!-- praetor:readme-governance:end -->
