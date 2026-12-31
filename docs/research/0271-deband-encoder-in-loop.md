<!-- markdownlint-disable MD013 -->
# Pelorus, libplacebo and neo_f3kdb deband with NVENC in the loop

**Date:** 2026-12-30

**Decision:** [ADR-0271](../adr/0271-deband-comparison-method.md). Issue [#200](https://github.com/vidiko/pelorus/issues/200).

**Scope:** four pinned 8-bit clips at 640x360, `hevc_nvenc` and `av1_nvenc`, preset p5, CQ 28, 34, 40 and 46, on one NVIDIA GeForce RTX 4090. There is no 10-bit banding clip in the corpus yet ([#135](https://github.com/vidiko/pelorus/issues/135)), so this does not answer the 10-bit question of the issue.

## Verdict

With default settings, Pelorus deband is no overall win over libplacebo or neo_f3kdb after the encoder: of the three it keeps the most SSIMULACRA2 in two of the eight clip and encoder pairs and the least in three. On these clips none of the three is a reliable gain over encoding the source as it is.

- **Natural clips, SSIMULACRA2**: at equal bitrate every default arm loses against the unfiltered source, with one exception: neo_f3kdb on `bluesky` with HEVC (+0.11). Pelorus loses 0.03 to 0.98.
- **Banding, CAMBI (lower is better)**: Pelorus raises it in all eight clip and encoder pairs, and by the most of the three in five of them. neo_f3kdb changes it most favourably in five of the eight.
- **Synthetic gradient, HEVC**: all three gain SSIMULACRA2 (+1.23 to +1.64), Pelorus the least, and all three raise CAMBI.
- **Pelorus with the bench settings** reduces banding after encoding on the two clips that band. The CAMBI changes are -1.30 (HEVC) and -2.12 (AV1) on `news-mixedcoding`, and -1.18 (HEVC) and -1.99 (AV1) on `synth-banding`. Pelorus loses 1.4 to 4.8 points of SSIMULACRA2 on these clips. On `news-mixedcoding`, BD-rate is +4.87 % (HEVC) and +16.15 % (AV1).

The deband filter keeps its `experimental` stance.

## Measurements

In the arm tables, SSIMULACRA2, VMAF and CAMBI show the mean change from the unfiltered encode at three matched bitrates. BD-rate comes from integrating the fitted log-bitrate curves over their shared quality range. [The unfiltered source](#the-unfiltered-source) lists absolute bitrates and scores. All encodes are scored against the unfiltered source.

### Default settings

| Clip | Encoder | Arm | SSIMULACRA2 | VMAF | CAMBI | BD-rate (SSIMULACRA2) |
| --- | --- | --- | --- | --- | --- | --- |
| bbb | `hevc_nvenc` | Pelorus | -0.03 | +0.08 | +0.011 | +0.31 % |
| bbb | `hevc_nvenc` | libplacebo | -0.00 | +0.13 | +0.0021 | +0.09 % |
| bbb | `hevc_nvenc` | neo_f3kdb | -0.23 | -0.17 | +0.0076 | +0.53 % |
| bbb | `av1_nvenc` | Pelorus | -0.15 | -0.23 | +0.0010 | +0.70 % |
| bbb | `av1_nvenc` | libplacebo | -0.52 | -0.44 | -0.0008 | +1.97 % |
| bbb | `av1_nvenc` | neo_f3kdb | -0.38 | -0.32 | +0.0017 | +1.60 % |
| bluesky | `hevc_nvenc` | Pelorus | -0.05 | -0.57 | +0.035 | +0.18 % |
| bluesky | `hevc_nvenc` | libplacebo | -0.17 | -0.58 | +0.033 | +0.38 % |
| bluesky | `hevc_nvenc` | neo_f3kdb | +0.11 | +0.10 | +0.0099 | -0.63 % |
| bluesky | `av1_nvenc` | Pelorus | -0.27 | -0.16 | +0.037 | +1.27 % |
| bluesky | `av1_nvenc` | libplacebo | -0.69 | -0.44 | +0.058 | +2.96 % |
| bluesky | `av1_nvenc` | neo_f3kdb | -0.15 | -0.14 | +0.021 | +0.50 % |
| news-mixedcoding | `hevc_nvenc` | Pelorus | -0.60 | -0.17 | +0.071 | +1.92 % |
| news-mixedcoding | `hevc_nvenc` | libplacebo | -0.38 | -0.30 | -0.0047 | +1.27 % |
| news-mixedcoding | `hevc_nvenc` | neo_f3kdb | -0.47 | +0.09 | -0.145 | +1.53 % |
| news-mixedcoding | `av1_nvenc` | Pelorus | -0.98 | -0.20 | +0.162 | +5.14 % |
| news-mixedcoding | `av1_nvenc` | libplacebo | -0.61 | -0.19 | +0.032 | +3.23 % |
| news-mixedcoding | `av1_nvenc` | neo_f3kdb | -0.56 | -0.15 | +0.053 | +2.74 % |
| synth-banding | `hevc_nvenc` | Pelorus | +1.23 | -0.19 | +0.378 | refused |
| synth-banding | `hevc_nvenc` | libplacebo | +1.64 | +0.56 | +0.147 | refused |
| synth-banding | `hevc_nvenc` | neo_f3kdb | +1.56 | +0.63 | +0.015 | refused |
| synth-banding | `av1_nvenc` | Pelorus | -0.58 | -2.31 | +0.371 | refused |
| synth-banding | `av1_nvenc` | libplacebo | -0.80 | -2.35 | +0.400 | refused |
| synth-banding | `av1_nvenc` | neo_f3kdb | -0.80 | -1.81 | +0.152 | refused |

"Refused" means the BD-rate fit is not usable: the cubic through the four points falls somewhere between them, although the measured scores rise. It happens on the synthetic clip only. The equal-bitrate columns do not use that fit.

### Pelorus with the bench settings

`range=15:thry=0.012:dither=bayer8:grainy=0.012:dynamic=0:protect=1`. The other two tools were not tuned, so this table does not rank the tools.

| Clip | Encoder | Arm | SSIMULACRA2 | VMAF | CAMBI | BD-rate (SSIMULACRA2) |
| --- | --- | --- | --- | --- | --- | --- |
| bbb | `hevc_nvenc` | Pelorus, bench settings | +0.05 | +0.14 | +0.0061 | -0.14 % |
| bbb | `av1_nvenc` | Pelorus, bench settings | -0.33 | -0.42 | +0.0010 | +1.38 % |
| bluesky | `hevc_nvenc` | Pelorus, bench settings | -0.34 | -0.01 | +0.030 | +0.49 % |
| bluesky | `av1_nvenc` | Pelorus, bench settings | -0.59 | -0.29 | +0.044 | +2.71 % |
| news-mixedcoding | `hevc_nvenc` | Pelorus, bench settings | -1.41 | +0.54 | -1.299 | +4.87 % |
| news-mixedcoding | `av1_nvenc` | Pelorus, bench settings | -3.04 | +1.19 | -2.121 | +16.15 % |
| synth-banding | `hevc_nvenc` | Pelorus, bench settings | -4.80 | -3.96 | -1.184 | refused |
| synth-banding | `av1_nvenc` | Pelorus, bench settings | -4.38 | -3.81 | -1.994 | refused |

### Control: libplacebo with debanding off

The libplacebo filter is not an identity with `deband=0`: it changes chroma samples. Its default arm contains this offset, so a libplacebo change of this size is not evidence of debanding.

| Clip | Encoder | Arm | SSIMULACRA2 | VMAF | CAMBI | BD-rate (SSIMULACRA2) |
| --- | --- | --- | --- | --- | --- | --- |
| bbb | `hevc_nvenc` | libplacebo, `deband=0` | +0.19 | +0.38 | +0.0086 | -0.11 % |
| bbb | `av1_nvenc` | libplacebo, `deband=0` | -0.33 | -0.36 | +0.0012 | +1.28 % |
| bluesky | `hevc_nvenc` | libplacebo, `deband=0` | +0.17 | -0.27 | +0.0070 | -0.30 % |
| bluesky | `av1_nvenc` | libplacebo, `deband=0` | -0.49 | -0.37 | +0.033 | +2.22 % |
| news-mixedcoding | `hevc_nvenc` | libplacebo, `deband=0` | -0.08 | -0.41 | -0.070 | +0.14 % |
| news-mixedcoding | `av1_nvenc` | libplacebo, `deband=0` | -0.09 | -0.24 | +0.026 | +0.40 % |
| synth-banding | `hevc_nvenc` | libplacebo, `deband=0` | +0.22 | +0.17 | +0.079 | refused |
| synth-banding | `av1_nvenc` | libplacebo, `deband=0` | +0.44 | +0.17 | -0.030 | refused |

### The unfiltered source

| Clip | Encoder | Bitrates (kbit/s) | SSIMULACRA2 | CAMBI |
| --- | --- | --- | --- | --- |
| bbb | `hevc_nvenc` | 102 / 185 / 333 | -5.9 / 23.4 / 47.5 | 0.083 / 0.006 / 0.000 |
| bbb | `av1_nvenc` | 316 / 491 / 761 | 45.2 / 58.7 / 69.1 | 0.007 / 0.001 / 0.000 |
| bluesky | `hevc_nvenc` | 150 / 258 / 443 | 11.9 / 35.9 / 53.9 | 0.181 / 0.131 / 0.089 |
| bluesky | `av1_nvenc` | 375 / 553 / 816 | 50.2 / 60.2 / 68.2 | 0.388 / 0.325 / 0.252 |
| news-mixedcoding | `hevc_nvenc` | 137 / 238 / 416 | 21.1 / 38.0 / 52.3 | 3.103 / 2.940 / 2.664 |
| news-mixedcoding | `av1_nvenc` | 320 / 494 / 762 | 50.5 / 59.8 / 68.0 | 3.221 / 3.190 / 3.093 |
| synth-banding | `hevc_nvenc` | 22 / 24 / 27 | 84.2 / 86.7 / 88.9 | 3.594 / 3.164 / 2.648 |
| synth-banding | `av1_nvenc` | 24 / 26 / 29 | 91.1 / 92.3 / 92.8 | 2.512 / 2.458 / 2.316 |

## The clip without banding

`bbb` stands for the clip without banding: CAMBI of its encodes is 0.083 or less at the compared bitrates. Issue #200 asks for no CAMBI regression there. Read without a tolerance, that is **not met**: Pelorus adds 0.0112 with HEVC and 0.0010 with AV1. For scale, libplacebo with debanding off adds 0.0086 and 0.0012. All of these are small next to the 2.3 to 3.6 of the clips that do band. No tolerance was chosen after seeing the numbers.

## Method

| Arm | Tool | Device | Settings |
| --- | --- | --- | --- |
| Pelorus | `pelorus_deband_vulkan`, FFmpeg n9.0.2 with the patch stack | RTX 4090, Vulkan | filter defaults |
| libplacebo | libplacebo 7.387.0, FFmpeg n9.1 | RTX 4090, Vulkan | `deband=1:upscaler=none:downscaler=none` |
| neo_f3kdb | r12-beta.1, commit `a3d5c29d4e6f55b4ab0da5b3fa4314b023fbe708`, VapourSynth R81 | CPU | plugin defaults |

- neo_f3kdb r12-beta.1 stands in for the release r11, which VapourSynth R81 refuses because it uses the old plugin interface. The source difference between the two is the host wrapper, the version number and method signatures; the filter code is the same.
- FFmpeg n9.1 encoded every arm with the same command. Scores come from the vmafx v0.1.2 image, digest `sha256:20561f51a19ebc25a08898a511a4f68544d410a6fadc0873ccdbed31beb6994b`.
- A second full run of the default arms gave the same Pelorus and libplacebo numbers.

One run, with the arms rendered beforehand as raw files:

```bash
python3 scripts/bench/deband-compare.py \
  --ffmpeg /usr/bin/ffmpeg --vmaf /path/to/vmaf \
  --src bbb.yuv --width 640 --height 360 --frames 48 --fps 30 --pixfmt yuv420p --bitdepth 8 \
  --clip bbb --encoder hevc_nvenc --preset p5 --cq 28 34 40 46 \
  --arm pelorus=pelorus.yuv --arm-info pelorus=pelorus.json \
  --arm libplacebo=libplacebo.yuv --arm-info libplacebo=libplacebo.json \
  --arm neo_f3kdb=neo_f3kdb.yuv --arm-info neo_f3kdb=neo_f3kdb.json \
  --out deband-out
```

## Limits

- Four clips of 24 or 48 frames at 640x360. The result does not carry over to other sizes, content or encoders without a new run.
- Defaults are not equal strength: each tool has its own idea of a default threshold and grain level. Only Pelorus was measured with a second setting.
- Bitrate is the file size divided by the clip length. We estimated the container share from overhead measured in a separate run of `constqp` encodes of these clips. At the compared bitrates, the container accounts for 21 to 39 % of the file on `synth-banding` and at most 5.1 % on `bbb`, which pulls bitrate differences toward zero. At the lowest measured point on `bbb` (HEVC, CQ 46), the share reaches up to 9.2 %.
- With HEVC the lowest compared bitrate of `bbb` scores below zero on SSIMULACRA2. That point is far below any useful quality.
- Speed was not measured.
- The banding detector was not changed or tested here; this run measures CAMBI after the encoder. As a follow-up to [ADR-0133](../adr/0133-analyze-coarse-banding-cambi.md): the full multi-scale alignment stays deferred, and a comparison of flagged tiles with CAMBI still needs the 10-bit banding clips of [#135](https://github.com/vidiko/pelorus/issues/135).
