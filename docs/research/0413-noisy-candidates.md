<!-- markdownlint-disable MD013 MD060 -->
# Real-noise candidates for the bench `noisy` category

**Date:** 2026-10-19

**Decision:** [ADR-0232](../adr/0232-bench-corpus-parked-category.md), issue [#413](https://github.com/VMAFx/pelorus/issues/413).

**Scope:** `vf_pelorus_grain_estimate_vulkan` (median per-frame `sigma` over a 2 s window from `-ss 1`) on the FFmpeg `n9.0.2` build with the Pelorus stack, FFmpeg's default Vulkan device. Every candidate was downloaded and measured locally; no frame, crop or encode of any clip is committed.

Raw logs and the harness (local, not committed): `.workingdir/evidence/413-noisy/` (`measure.sh`, `temporal.sh`, `crop.sh`, `crop-tdn.sh`, `posctl.sh`, `median.py`, the SVT scripts and every `.meta` / `.err` file).

## Verdict

No permissive candidate carries temporal noise that survives into the bench workload. The best drop under a temporal denoiser is −23 % (SVT 2006 `in_to_tree`, 640x360 crop), against −38 % for the noisy control and the 30 % bar set for a real-noise set. The `noisy` category is parked on #413 until a source passes.

**Update 2026-12-29:** a second search found a passing set, `chimera-dinner`; see [Second search](#second-search-2026-12-29).

## Method

High `sigma` alone does not separate noise from fine texture: both raise the estimator's flat-area residual. Real sensor or film noise is uncorrelated from frame to frame, so a light temporal denoiser removes it while texture stays. Each clip runs four ways: scaled to 640x360 (the bench workload), the same with `atadenoise=0a=0.1:0b=0.2:1a=0.1:1b=0.2:2a=0.1:2b=0.2` before the estimator, a 640x360 crop at native resolution (no scaling, so noise is not averaged away), and the crop with the denoiser. A drop of at least 30 % counts as real noise.

Controls: `bbb` (clean animation) drops from 0.0131 to 0.0128 (−2 %); `bbb` with synthetic temporal noise drops from 0.0183 to 0.0114 (−38 %).

## Results

| set | clip | licence | scale | +denoise | crop | +denoise | best drop |
| --- | --- | --- | --- | --- | --- | --- | --- |
| AOM CTC a4 | SnowMountain | NTIA, research use only | 0.0163 | 0.0169 | 0.0163 | 0.0169 | +4 % |
| AOM CTC a4 | RedKayak | NTIA, research use only | 0.0153 | 0.0150 | 0.0153 | 0.0150 | −2 % |
| AOM CTC a4 | SpeedBag | NTIA, research use only | 0.0083 | 0.0078 | 0.0083 | 0.0078 | −6 % |
| AOM CTC a4 | TouchdownPass | NTIA, research use only | 0.0137 | 0.0128 | 0.0137 | 0.0128 | −7 % |
| AOM CTC a3 | ControlledBurn | NTIA, research use only | 0.0107 | 0.0106 | 0.0091 | 0.0080 | −12 % |
| AOM CTC a3 | WestWindEasy | NTIA, research use only | 0.0129 | 0.0121 | 0.0128 | 0.0134 | −6 % |
| AOM CTC a2 | TreesAndGrass | CC BY-SA 4.0 | 0.0150 | 0.0151 | 0.0136 | 0.0146 | +1 % |
| AOM CTC a2 | WalkingInStreet | CC BY-SA 4.0 | 0.0114 | 0.0105 | 0.0103 | 0.0103 | −8 % |
| SVT 2006 (65 mm film scan) | park_joy 720p50 | free distribution, standards work only | 0.0161 | 0.0127 | 0.0174 | 0.0143 | −21 % |
| SVT 2006 | ducks_take_off 720p50 | same | 0.0141 | 0.0138 | 0.0154 | 0.0142 | −8 % |
| SVT 2006 | in_to_tree 720p50 | same | 0.0110 | 0.0089 | 0.0134 | 0.0103 | −23 % |
| SVT 2006 | old_town_cross 720p50 | same | 0.0122 | 0.0105 | 0.0124 | 0.0098 | −21 % |
| SVT 2006 | crowd_run 1080p50 | same | 0.0133 | 0.0115 | 0.0134 | 0.0120 | −14 % |
| SVT 2022 (low light, lossless 12-bit master) | smoke_sauna | CC BY 4.0 | 0.0122 | 0.0133 | 0.0021 | 0.0017 | −19 % |

The licence column quotes the terms read on 2026-10-19: the copyright file next to each AOM CTC download, the SVT 2006 terms page (svt.github.io), and the SVT Open Content Video Test Suite 2022 PDF. `smoke_sauna` was measured on the first 4 GB of its 42.7 GB master; its crop has almost no flat-area residual, so the noise in the scaled run is texture brought into flat areas by scaling. The AOM CTC noise classes (`Noise_Ocean`, `Noise_Soccer`, `Noise_Animation*`) were left out: they are game captures and animation, not camera noise.

Even a passing SVT 2006 clip could not be pinned: its terms limit use to developing and testing standards. Netflix Open Content masters (CC BY 4.0; Sparks, low light, is CC BY-NC-ND 4.0) were not measured: each is several gigabytes or more, and Nocturne's grain is added in post, not captured.

## Reproduce

```bash
bash scripts/bench/fetch-corpus.sh --check-categories   # printed PARKED noisy at the time, exits 0
python3 -I scripts/test-fetch-corpus.py
```

The measurements need the local harness above and a Vulkan device; the clips download from `media.xiph.org/video/aomctc/test_set`, `media.xiph.org/video/derf/y4m` and `svtopencontent.svt.se`.

## Second search (2026-12-29)

**Decision:** [ADR-0269](../adr/0269-noisy-corpus-byte-range.md).

The first search left out the Netflix Open Content masters because of their size. A raw `.y4m` stores frames of a fixed size one after another, and the host answers HTTP range requests, so a window of frames can be fetched alone. The search fetched 8 to 48 frames per clip and looked at native 640x360 crops, with the denoiser settings and the 30 % bar of the first search.

`Chimera-ep02`, frames 0 to 47, passes with a crop at 200,300: 0.0114 to 0.0066 (−42 %). It is pinned as `chimera-dinner`. The runs in this section cropped the 4:2:2 source before the conversion to 4:2:0, while `fetch-corpus.sh` converts first. The luma of the pinned clip is the same in both orders; chroma differs by at most 2 code values.

### Selection

A CPU estimate of flat-area noise ranked the native tiles of the fetched windows. It served as a ranking only: a first version of it also gave the clean `bbb` control a drop of 31 %, so it cannot accept a clip. The best tiles then ran through `pelorus_grain_estimate_vulkan`.

| clip | licence text | crop | frames | sigma | +denoise | drop |
| --- | --- | --- | --- | --- | --- | --- |
| `bbb` (clean control) | corpus | scaled | 0-47 | 0.0131 | 0.0128 | −2 % |
| `bbb` + synthetic noise (control) | corpus | scaled | 0-47 | 0.0273 | 0.0114 | −58 % |
| `Chimera-ep02` | CC BY 4.0 | 200,300 | 0-47 | 0.0114 | 0.0066 | −42 % |
| `Chimera-ep02` | CC BY 4.0 | 560,160 | 0-47 | 0.0119 | 0.0095 | −20 % |
| `Chimera-ep02` | CC BY 4.0 | 640,0 | 0-47 | 0.0119 | 0.0101 | −16 % |
| `Chimera-ep02` | CC BY 4.0 | 720,640 | 0-47 | 0.0117 | 0.0112 | −4 % |
| `Chimera-ep02` | CC BY 4.0 | 0,0 | 0-47 | 0.0112 | 0.0051 | −54 % |
| `Chimera-ep02` | CC BY 4.0 | scaled | 0-47 | 0.0068 | 0.0051 | −25 % |
| `Chimera-ep02` | CC BY 4.0 | 200,300 | 100-107 | 0.0114 | 0.0068 | −41 % |
| `Chimera-ep02` | CC BY 4.0 | 0,0 | 0-7 | 0.0114 | 0.0065 | −42 % |
| `Chimera-ep02` | CC BY 4.0 | 0,0 | 40-47 | 0.0112 | 0.0064 | −43 % |
| `Chimera-ep02` | CC BY 4.0 | 0,0 | 100-107 | 0.0114 | 0.0065 | −43 % |
| `FoodMarket` | CC BY 4.0 | 3200,1440 | 0-47 | 0.0099 | 0.0067 | −33 % |
| `FoodMarket` | CC BY 4.0 | 3200,1800 | 0-47 | 0.0097 | 0.0077 | −21 % |
| `FoodMarket` | CC BY 4.0 | 2560,1800 | 0-47 | 0.0118 | 0.0120 | +1 % |
| `FoodMarket` | CC BY 4.0 | 1920,1800 | 0-47 | 0.0092 | 0.0091 | −1 % |
| `FoodMarket` | CC BY 4.0 | 0,1440 | 0-47 | 0.0092 | 0.0094 | +2 % |
| `FoodMarket` | CC BY 4.0 | 0,1800 | 0-47 | 0.0085 | 0.0091 | +7 % |
| `FoodMarket` | CC BY 4.0 | 2560,1440 | 0-47 | 0.0120 | 0.0129 | +7 % |
| `FoodMarket` | CC BY 4.0 | 640,1800 | 0-47 | 0.0092 | 0.0096 | +4 % |
| `FoodMarket` | CC BY 4.0 | 3200,1440 | 150-161 | 0.0087 | 0.0088 | +1 % |
| `FoodMarket` | CC BY 4.0 | 3200,1440 | 300-311 | 0.0088 | 0.0093 | +7 % |
| `FoodMarket` | CC BY 4.0 | 3200,1440 | 450-461 | 0.0100 | 0.0103 | +4 % |
| `Dancers` | CC BY-NC-ND 4.0 | 2560,1800 | 12 frames | 0.0122 | 0.0060 | −51 % |
| `Dancers` | CC BY-NC-ND 4.0 | 1920,1800 | 12 frames | 0.0127 | 0.0059 | −54 % |
| `DinnerScene` | CC BY-NC-ND 4.0 | 3200,0 | 12 frames | 0.0118 | 0.0064 | −46 % |

Each sigma is the median over the frames of the row. The drop comes from the unrounded medians, so it can differ by a point or two from the rounded sigmas shown.

- **The build matters for the noisy control.** All rows use the patch stack of `66884ca`. The first search used a build of 2026-10-17, before the grain fixes [#410](https://github.com/VMAFx/pelorus/pull/410), [#415](https://github.com/VMAFx/pelorus/pull/415) and [#416](https://github.com/VMAFx/pelorus/pull/416), where the noisy control dropped by 38 %. The pinned crop gives −42 % on both builds. The clips of the first search were not measured again.
- **`FoodMarket` was rejected although one crop passed.** Eight crops were tried on frames 0 to 47 and one reached −33 %. On three windows that were not used for the choice, the same crop at 3200,1440 moved by +1 %, +7 %, +4 % (12 frames each from frame 150, 300 and 450; rows above).
- **`Chimera-ep02` repeats.** The crop at 0,0 was chosen on frames 100 to 107 (−43 %) and then measured on frames 0 to 7 (−42 %) and 40 to 47 (−43 %). The pinned crop at 200,300 was chosen on frames 0 to 47 and gives −41 % on frames 100 to 107.
- **The pinned crop was chosen for its content.** The crop at 0,0 shows almost only wall. Four crops with visible content were measured on the pinned range; the one with a face, hair and wall has the largest drop. The scene pans slowly, which weakens a temporal denoiser on the detailed crops.
- **Scaling still removes the noise.** The same 48 frames scaled to 640x360 give a sigma of 0.0068 to 0.0051 (−25 %), so the set needs the native crop.

### Licence

`aom_test_materials/`, the directory that serves the file, holds `creative-commons-attribution-4-intl-public-license.txt`: "Our open source content is available under the Creative Commons Attribution 4.0 International Public License." The Netflix Open Content site says the same. The README of that directory names CC BY-NC-ND 4.0 for Sparks, Meridian, Sol Levante and Nocturne; it does not list Chimera.

Other copies of Chimera scenes carry an older notice: the Xiph collection and `Netflix_test_conditions/` state CC BY-NC-ND 4.0, dated 2015. The set is measured locally and nothing made from it is published, which both texts allow.

The first search had recorded Sparks as CC BY 4.0. The README lists it under CC BY-NC-ND 4.0, and the text above is corrected.

### Reproduce the set

```bash
bash scripts/bench/fetch-corpus.sh --check-categories   # prints "noisy: chimera-dinner", exits 0
bash scripts/bench/fetch-corpus.sh chimera-dinner       # downloads 1.7 GB
```

Local harness and logs (not committed): `.workingdir/evidence/413-range/`.
