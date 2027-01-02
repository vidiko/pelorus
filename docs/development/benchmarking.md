<!-- markdownlint-disable MD013 -->
# Benchmarking — measuring BD-rate

## The grain axis (`--grain N`)

Reductive pre-encode filtering is the project's central claim, and ADR-0142's measured law
says its gain scales with how much removable impairment exists. Testing that needs a
*controlled* grain axis. `run-bench.py --grain N` provides one: it overlays seeded noise on
a **real** source and scores both arms against the clean original, so a denoiser is not
penalised for removing the impairment under test.

```bash
run-bench.py --src .bench-corpus/netflix-bar.yuv --grain 12 ... # implies --clean-reference
```

Verified monotonic and reproducible on `netflix-bar`:

| `--grain` | `grain_sigma` | `grain_flat` |
| --- | --- | --- |
| 0 | 0.0124 | 0.600 |
| 4 | 0.0125 | 0.593 |
| 8 | 0.0138 | 0.572 |
| 12 | 0.0151 | 0.535 |
| 20 | 0.0182 | 0.171 |

Same seed, same bytes.

**What `N` is worth physically** — and where to stop — is profiled against **752 real
titles across 2230 scenes** in [grain-ladder.md](grain-ladder.md). The short version: use
`netflix-bar` as the grain base and stay at or below `--grain 16`; `bbb` starts at only 33%
flat coverage and its axis goes non-monotonic past 16.

The single most useful line in that profile for choosing bench material: **1080p masters
are 2.2x grainier than 4K masters** (median 0.0072 vs 0.0032, like-for-like native crops).
4K releases are denoised hard enough to compress, so they carry little of the removable
impairment this project exists to exploit.

**Why not just use a grainy clip?** Because there isn't one to pin. Measured at the
640x360/48-frame corpus workload:

| source | `grain_sigma` | `grain_flat` |
| --- | --- | --- |
| real Blu-ray scan, 1994 remux | 0.0047–0.0101 | 0.96–0.98 |
| real Blu-ray scan, 2000 | 0.0079 | 0.94 |
| real film scan, 1971 | 0.0079 | 0.73 |
| `netflix-bar` (Chimera, VP9 webm) | 0.0124 | 0.60 |
| `bbb` (clean animation) | 0.0131 | 0.33 |

Real film scans measure **lower** grain than the public clips, not higher — modern Blu-ray
masters are frequently denoised, and any downscale to 640x360 attenuates what remains
(grain is a per-pixel high-frequency signal; averaging 3–6 pixels into one removes it).
The public 4K sets are all distribution re-encodes with the grain compressed out. So the
honest grain axis is injection, not selection.

**Why not `--synth noise`?** It noises a flat grey plate. That is the degenerate case: no
content to preserve, and the grain estimator starves on it (no 3x3 neighbourhood stays
under `edge_thr`, so `grain_flat` collapses to ~0 and the sigma reading becomes
meaningless). `--grain` keeps the estimate in the supported regime — see
[grain_estimate.md](../metrics/grain_estimate.md).

### What each corpus entry is for

| entry | source | what it exercises |
| --- | --- | --- |
| `bbb` | Big Buck Bunny (360p) | clean animation — the low-impairment end. Reductive filters are expected to show ~0 here (ADR-0142) |
| `netflix-bar` | Netflix Chimera *BarScene* via Xiph.Org | real camera content: **2.4x the texture, 3.1x the variance and 1.7x the banding** of `bbb` at the same workload |
| `synth-banding` | lavfi gradient | deband torture — a smooth dark gradient with nothing else in it |
| `bluesky` | TUM "Blue sky" (AOM CTC `a4_360p`, native 640x360) | real banding: a smooth blue sky behind two trees, rotating camera |
| `news-mixedcoding` | AOM CTC class E news excerpt | re-transcode: content that already carries coding artifacts |
| `glasshalf` | Blender Cloud "Glass Half" (AOM CTC `b1_syn`) | anime: flat fills and line art |
| `sintel-trailer` | Sintel trailer, 480p | multi-shot: two hard cuts inside the 2 s window (27.42 s and 28.00 s) |
| `svt-waterfall` | SVT Open Content 2022 "waterfall" proxy | high motion: falling water over the whole frame |

`netflix-bar` is **not** a grain source, despite being real camera footage: the pinned
`.webm` is a VP9 distribution copy and the encode removed most of the grain (measured
`grain_sigma` 0.0124 vs `bbb`'s 0.0131 — marginally *lower*). The ungraded `.y4m` retains
grain but is 29.6 GB. For a grain axis use `run-bench.py --synth noise`, or inject seeded
noise into a real clip; both give a clean monotonic grain response.

> **`bbb` re-pin (2026-08-30).** The original `download.blender.org` URL returns 404,
> so `bbb` was re-pinned to `test-videos.co.uk` with the same 640x360 yuv420p
> 48-frame workload shape. The pixels changed, so `bbb` numbers recorded before that
> date are not comparable with later ones (header of `scripts/bench/corpus.lock`).

### Categories

Each proof item names the content class it needs; `scripts/bench/corpus.categories`
maps every class to the pinned sets that cover it ([ADR-0228](../adr/0228-bench-corpus-categories.md),
[#135](https://github.com/vidiko/pelorus/issues/135)). Every set is downloaded by the person
who runs the bench and checked against its sha256; the extracted YUV stays local and is
never redistributed. The licence column quotes the copyright file next to each download,
read on 2026-10-19 unless the row says otherwise.

| category | pinned set | licence (source) | used by |
| --- | --- | --- | --- |
| `noisy` | `chimera-dinner` | CC BY 4.0, Netflix (`aom_test_materials/creative-commons-attribution-4-intl-public-license.txt`, read 2026-12-29) | #198, denoise |
| `banding` | `synth-banding` | generated by lavfi, no licence | deband |
| `real-banding` | `bluesky` | "No restrictions", "No Copyright" (`BlueSky_360p25_Copyright.txt`, Taurus Media Technik) | #200, deband |
| `anime` | `glasshalf` | CC BY 4.0, Blender Cloud, author Ton Roosendaal (`GlassHalf_1920x1080p_24p_8bit_420_Copyright.txt`) | dehalo, aa |
| `clean-animation` | `bbb` | CC BY 3.0, Blender Foundation | baseline |
| `retranscode` | `news-mixedcoding` | CC BY-SA 4.0, Enlacetelevision (`MixedCoding_NewsIntroAnchor_1280x720_2997fps_Copyright.txt`) | deblock #202 |
| `multishot` | `sintel-trailer` | CC BY 3.0, Blender Foundation (durian.blender.org/sharing) | scenecut #202 |
| `highmotion` | `svt-waterfall` | CC BY 4.0, Sveriges Television (SVT Open Content Video Test Suite 2022 PDF) | mc #301 |

`netflix-bar` belongs to no category. Its copyright file
(`media.xiph.org/video/derf/Chimera/Netflix_BarScene_Copyright.txt`, read 2026-10-19) states
CC BY-NC-ND 4.0, (C) Netflix Inc. 2015. It is measured locally only: the lock pins its URL and
sha256, and nothing derived from it (extracted frames, crops, encodes, figures made of its
pixels) is committed or published. Numbers measured on it may be reported. The same rule holds
for every set, the CC BY-SA `news-mixedcoding` included.

Each line of `corpus.lock` ends in a `licence` column: an SPDX identifier, `no-copyright`
(the copyright file disclaims copyright, `bluesky`) or `generated` (`synth-banding`).
`fetch-corpus.sh` accepts only `CC-BY-3.0`, `CC-BY-4.0`, `CC-BY-SA-4.0`, `CC-BY-NC-ND-4.0`,
`no-copyright` and `generated`, and stops before the download on any other value. A new set
with another licence extends that list in the same change, after its terms are read.

`noisy` is covered by `chimera-dinner`, a dark interior with captured sensor noise
([ADR-0269](../adr/0269-noisy-corpus-byte-range.md)). A light temporal denoiser removes 42 % of its
estimated noise; real temporal noise loses at least 30 %, texture stays. The set needs two
forms of the lock syntax:

- **Byte range**: a `url` that ends in `#bytes=<first>-<last>` downloads only that range, and
  the sha256 pins the bytes of the range. It suits raw `.y4m` files, whose frames have a
  fixed size. A server that ignores the range fails the download.
- **Native crop**: a `scale` value of `<w>x<h>+<x>+<y>` crops that rectangle and does not
  scale, because scaling averages sensor noise away. A rectangle that leaves the frame, or
  that is not aligned to the chroma grid of the row's `pixfmt` (even values for `yuv420p`),
  fails the extraction. The clip is converted to `pixfmt` before the crop and written in `pixfmt`.

The download is 1.7 GB. On a link slower than about 23 Mbit/s, raise `CURL_MAX_TIME` (600 s per
attempt by default). The clips that did not qualify are listed in
[research 0135](../research/0135-corpus-categories.md) and
[research 0413](../research/0413-noisy-candidates.md).

`scripts/bench/fetch-corpus.sh --check-categories` reads `corpus.categories` (or
`$CORPUS_CATEGORIES`), prints `<category>: <clips>`,
`MISSING <category>: no pinned set (used by <x>)` or, for a row whose clips column reads
`parked #<issue>`, `PARKED <category>: no pinned set, #<issue> (used by <x>)` for every
row. It exits 1 when a category is missing or names a clip that is not in `corpus.lock`;
a parked row does not fail it. It downloads nothing.
A full fetch (no clip names) prints the same `MISSING` and `PARKED` lines on stderr after the fetch
and keeps its exit status, so the bench still runs with partial coverage; a fetch by
name prints none. Every fetch failure names the entry:
`DOWNLOAD FAILED`, `SHA MISMATCH`, `NO SHA PINNED`, `NO LICENCE PINNED`, `UNKNOWN LICENCE`,
`BAD RANGE`, `BAD GEOMETRY`,
`GENERATION FAILED` or `EXTRACT FAILED`, followed by `: <name> (<detail>)`.

Pelorus's whole premise is a **claim** until measured: that pre-filtering in
VRAM makes a *hardware* encode better. The bench proves (or disproves) it
honestly, and is **pinned + repeatable**.

## What is compared

The only variable is the Pelorus pre-pass. Both arms use the **same hardware
encoder, same preset, same CQ**:

- **baseline** — a *normal* GPU encode: `ffmpeg -i src -c:v hevc_nvenc -cq N`
  (no filter). This is the thing Pelorus must beat.
- **pelorus** — the same encode with the pre-filter in the zero-copy Vulkan
  pipeline: `ffmpeg -i src -init_hw_device vulkan -vf
  "format,hwupload,pelorus_deband_vulkan=…,hwdownload,format" -c:v hevc_nvenc -cq N`.

For each CQ in a **CQ-locked** ladder we record bitrate and **SSIMULACRA2** for both arms. We avoid `-b:v` VBR because the tuned NVENC multipass configuration overshoots the target by ~50%, making it hard to compare arms at equal bitrate. `scripts/bench/bd_rate.py` computes **BD-rate** (Bjøntegaard delta rate) from the two rate–distortion curves. A negative percentage means the filter saves bits at equal quality.

Each curve needs at least two points with strictly increasing bitrate and quality, and the curves must overlap in both dimensions. With four or more points, the cubic fit must also have a positive slope throughout the measured range. Two nearly equal scores can make the fit turn downward. Even well-spaced points can produce this effect when quality flattens out at high bitrates (saturation). If any check fails, the script returns NaN with a diagnostic.

**SSIMULACRA2 is the primary metric** (vmafx `--feature ssimulacra2`): it does not
saturate on clean content and is robust to sharpening-gaming, so it both *credits*
genuine AQ / bit-allocation gains *and* *catches* artifact-adding tricks. Regular
**VMAF** (v1.0.16, `-m path=…vmaf_v1.0.16_3d0h.json`) is a secondary cross-check —
a VMAF-up / SS2-down split is the gaming flag. **VMAF-NEG is retired** (it zeroes
the enhancement credit, blinding the metric to real AQ gains; see bench-results
v0.17). For deband also record **CAMBI** (lower = less banding). A CPU encode
(`x265 -preset slow` / `SVT-AV1 -preset 4`) is the gold-standard reference for the
GPU↔CPU gap — Pelorus' job is to close it **while staying faster than CPU**.

## Comparing debanders after the encoder (ADR-0271, #200)

`scripts/bench/deband-compare.py` answers a different question from `run-bench.py`: not whether Pelorus beats a plain encode, but how it compares with other debanders once the encoder has run. It takes each debanded clip as a raw file, so the tools can run in different hosts:

```bash
python3 scripts/bench/deband-compare.py \
  --ffmpeg /usr/bin/ffmpeg --vmaf /path/to/vmaf \
  --src clip.yuv --width 640 --height 360 --frames 48 --fps 30 --pixfmt yuv420p --bitdepth 8 \
  --clip bbb --encoder hevc_nvenc --preset p5 --cq 28 34 40 46 \
  --arm pelorus=pelorus.yuv --arm-info pelorus=pelorus.json \
  --arm libplacebo=libplacebo.yuv --arm-info libplacebo=libplacebo.json \
  --out deband-out
```

The only names accepted by `--arm` and `--arm-info` are `pelorus`, `libplacebo` and `neo_f3kdb`. The script reserves `baseline` for the unfiltered source supplied with `--src`.

Each `--arm-info` file states what made the arm: `{"tool": "libplacebo", "version": "7.387.0", "settings": "deband=1", "device": "NVIDIA GeForce RTX 4090"}`. The `vmaf` tool must provide the `ssimulacra2` and `cambi` features.

When measurement starts, the script removes any previous `REPORT.md` and `deband-record.json` from `--out`. It writes both files after the new results pass validation. Use `--check-record FILE` to validate a saved record. The script needs NumPy.

- The source and every arm use the same encoder, preset and CQ ladder, and are scored against the unfiltered source.
- Arms are compared at three bitrates all curves reach. `ss2-worse` and `cambi-worse` mark an arm whose mean change over the three goes in the wrong direction, however small, and a marked arm stays in the report.
- libplacebo's filter changes chroma even with `deband=0`. Render that as a control arm before reading a small libplacebo change as an effect of debanding.
- A refused BD-rate is reported with its reason. The reason calls the tested curve `pelorus`, whichever arm it is.
- Bitrate is the MKV file size over the clip length. On a very small encode the container is a visible share of that, which pulls differences at low rates toward zero.

Results: [research 0271](../research/0271-deband-encoder-in-loop.md).

## Noisy-source reference method (ADR-0223, #131)

- **Implementation**: partial: reference run done on an unpinned local clip (research [0131](../research/0131-noisy-source-reference-run.md)); the pinned noisy clip exists (`chimera-dinner`), the reference run on it is pending

For competitive claims comparing Pelorus against fixed-function hardware encoders
on noisy or grainy content, the benchmarking methodology enforces **source-referenced
scoring against the noisy source itself**:

1. **Source-referenced scoring**: The noisy source is the reference for quality
   scoring. Clean-referenced scoring (`--clean-reference` against synthetic noise)
   penalizes real capture grain and measures synthetic impairment removal rather than
   rate-distortion efficiency on real footage.
2. **Metric hierarchy**: **SSIMULACRA2 is the primary metric**, with standard **VMAF**
   and **CAMBI** as secondary cross-checks.
3. **CQ-locked iso-bitrate ladders**: Ladders must use constant quality (CQ) locked
   steps with **$\ge 4$ rate points per arm**. Single rate points and identical bitrates
   across arms are unusable for cubic Bjøntegaard delta (BD-rate) fitting and are
   rejected.
4. **Device attribution**: Hardware device identity (GPU model and driver) must be
   explicitly named per record and per arm.
5. **Four mandatory comparison arms**: Comparative hardware claims must evaluate all
   four arms under matching resolution, rate points, and clip conditions:
   - `nvenc-tuned` — tuned baseline (`-preset p7 -tune hq -spatial-aq 1 -temporal-aq 1 -aq-strength 8 -rc-lookahead 32 -multipass fullres -b_ref_mode middle -bf 4`; FFmpeg n9.0.2 refuses `-tf_level` with fewer than 4 B-frames, so every arm keeps the same GOP shape);
   - `nvenc-tflevel` — tuned baseline with hardware temporal filtering (`-tf_level 4`);
   - `nvenc-uhq` — tuned baseline with ultra-high-quality tuning (`-tune uhq`);
   - `pelorus-denoise+nvenc-tuned` — Pelorus pre-denoise Vulkan filter feeding the tuned baseline.
6. **Comparability rule**: Any benchmark claim that omits any of the baseline arms
   (`tfLevel` or `UHQ`), or that scores against a synthetic-clean reference, is marked
   **"not comparable (#131)"**.
7. **Validator & schema**: Benchmark records must validate against JSON Schema
   `scripts/bench/record.schema.json` via `python3 -I scripts/bench/check-record.py`
   and emitter `scripts/bench/make-record.py` (gated by `meson test --suite=fast`).
   Synthetic fixtures live in `scripts/bench/fixtures/record-four-arm.json` and
   `scripts/bench/fixtures/canned-run-bench.json`.

### Reference run command

The four-arm reference run on a noisy clip (`hevc_nvenc`, 4 CQ points: 22, 26, 30, 34) is executed with:

```text
python3 -I scripts/bench/run-bench.py \
  --ffmpeg /tmp/pel-ff-run/ffmpeg \
  --vmaf vmaf \
  --synth noise \
  --width 1280 \
  --height 720 \
  --frames 48 \
  --encoder hevc_nvenc \
  --filter "pelorus_denoise_vulkan" \
  --four-arm \
  --cambi \
  --device-name "NVIDIA GeForce RTX 4090" \
  --cq 22 26 30 34 \
  --out /tmp/bench/noisy_ref_hevc
```

This runs all four mandatory comparison arms, measures bitrate, SSIMULACRA2, VMAF, and CAMBI against the noisy source, writes `result.json` and `record.json`, and validates the record against `scripts/bench/record.schema.json`.

Each FFmpeg step (synthesis, grain overlay, pre-filter, encode, decode) runs under a deadline: `--ffmpeg-timeout SECONDS` (default 1800). A step still running at its deadline is killed and the run fails with `subprocess.TimeoutExpired`, so a hung encoder never stalls a benchmark lane. Raise it for long or high-resolution clips.

### Rendering a record into docs

`scripts/bench/make-record.py` renders validated benchmark records into deterministic Markdown tables and manages embedded blocks in documentation:

```bash
# Print rendered Markdown table to stdout
python3 -I scripts/bench/make-record.py --render-md RECORD.json

# Update an embedded block in a doc between markers
python3 -I scripts/bench/make-record.py --render-md RECORD.json --write-md DOC --block NAME

# Check an embedded block for drift (exit 0 up to date, 1 drifted)
python3 -I scripts/bench/make-record.py --render-md RECORD.json --check-md DOC --block NAME
```

`--write-md` and `--check-md` exit 2, writing nothing, when the begin or end marker is missing, duplicated or out of order, or when `NAME` does not match `[a-z0-9][a-z0-9-]{0,63}`. The rendered block sits directly between the marker lines:

```markdown
<!-- make-record:NAME begin -->
<!-- make-record:NAME end -->
```

## Pinned corpus

`scripts/bench/corpus.lock` pins each input by URL + **sha256** + segment +
scale + format + frame count. `fetch-corpus.sh` downloads (cached), verifies the
hash, and extracts the pinned segment to raw YUV — byte-reproducible from the
source. The generated `synth-banding` clip is pinned the same way: lavfi
`gradients` draws a random pattern unless seeded, so `fetch-corpus.sh` fixes
`seed=1` and refuses generated bytes that differ from the pinned sha256 (FFmpeg
n9.0.2). Before this pin, every run generated a new clip, so two bench runs did
not compare the same input on that clip. Current corpus:

| name | source | why |
| --- | --- | --- |
| `bbb` | Big Buck Bunny (Blender, CC-BY 3.0), pinned segment | real content — shows behavior on clean footage |
| `synth-banding` | lavfi dark gradient, `seed=1`, sha256-pinned | controlled banding torture — where deband is *designed* to help |

Real clean content (e.g. the pinned BBB segment) often has little banding
(CAMBI ≈ 0), so deband is roughly neutral there — it is *supposed* to be: it
helps **banded** content. The synthetic gradient is the controlled case that
isolates the banding win; both are pinned and repeatable.

## Reproduce

```bash
# build a runnable ffmpeg+pelorus (needs shaderc + a Vulkan GPU); install libpelorus
meson setup build --prefix=/usr && sudo ninja -C build install
cd ffmpeg-patches && ./generate.sh && ./test/build-and-run.sh   # or build manually

# run the pinned bench
FFMPEG=/path/to/ffmpeg+pelorus VMAF=$(command -v vmaf) DEVICE=vk:0 \
  scripts/bench/bench.sh
# -> bench-out/REPORT.md  (BD-rate + CAMBI per clip × encoder)
```

Pinned knobs (in `bench.sh`): encoders `hevc_nvenc`, `av1_nvenc`; preset `p5`;
CQ ladder `28 34 40 46`; deband `range=15:thry=0.012:dither=bayer8:grainy=0.012:dynamic=0:protect=1`
(static ordered dither; the hashed per-frame dither does not survive NVENC at these
rates, [ADR-0225](../adr/0225-deband-step-gated-dither.md)).
GPU encoders are not bit-exact across drivers, so the *methodology* is pinned;
the report records the ffmpeg/vmaf/GPU versions used.

## Results

Generated by `bench.sh` into `bench-out/REPORT.md`; the latest committed numbers
live in [docs/development/bench-results.md](bench-results.md). Read BD-rate as
"% bitrate Pelorus saves at equal VMAF" and CAMBI as the banding reduction.
