<!-- markdownlint-disable MD013 MD060 -->
# Research 0714: putting film grain back after an edit

**Date:** 2026-12-26

**Decision:** a new filter, `pelorus_regrain_vulkan`, and a `cleanplate` preset for denoise and mc; issue [#714](https://github.com/vidiko/pelorus/issues/714). Nothing is built yet. An ADR follows with the first code.

**Scope:** a survey of known methods with their licences, and a check of six methods on synthetic grain with known values. No Pelorus filter, GPU, encoder or real film grain was measured.

Script and output (local, not committed): `.workingdir/evidence/regrain-20261226/` (`sim3.py`, `out3.txt`).

## Verdict

- **Method:** take the new grain from the plate itself, in overlapping cells, and scale it by a strength curve per channel. On synthetic grain and with a perfect clean plate, cells of 64 pixels came within 0.29 dB of the known spectrum and within 1.8 % of the known strength, in the worst of five runs.
- **Place:** a separate filter in the Pelorus patch set, not an addition to `pelorus_grain_estimate_vulkan`.
- **Limits for the test:** 1 dB for the spectrum, 5 % for the strength, 0.05 for the correlation between channels and between neighbouring frames. Each of them is needed: every limit is broken by a method that is wrong in that way.
- **The clean plate sets the bound.** What counts is how much grain stays in it, and up to which frequency. In the model used here, 5 % left is good enough at both grain sizes, but coarse grain reaches the strength limit when the 5 % extend to high frequencies. 10 % is good enough only while it stays at low frequencies, and 30 % never is. That is why the preset belongs to the same issue.

## The task

An editor retouches a grain-free version of a shot, the clean plate. Afterwards the grain goes back on. There are three pictures and an optional mask:

| Input | Content |
| --- | --- |
| plate | the original shot with its grain |
| clean plate | the same shot with the grain removed |
| edited shot | the clean plate with the edit |
| mask (optional) | where the edit is |

Unchanged pixels must be the plate again, bit for bit. Changed pixels need grain that matches in size, strength and colour.

## Prior art

Only methods were read for this digest. No code was taken.

| Source | What it does | Licence | Use here |
| --- | --- | --- | --- |
| DasGrain 1.8, Fabian Holtz (Nuke, [Nukepedia](https://www.nukepedia.com/)) | grain = plate − clean plate; strength curve per channel; cells of the plate's grain scattered into the edit | none named with the tool; the [site terms](https://www.nukepedia.com/terms-of-use/) set FreeBSD as default | method, with credit |
| [DasGrainFusion](https://github.com/andrewbry/DasGrainFusion) at `6198ca00` | the same for Fusion; its cell pattern goes back to Ivan Busquets | MIT | method, with credit |
| [libaom](https://aomedia.googlesource.com/aom/) `noise_model.c` | fits an autoregressive model and a strength curve for AV1 | BSD-2-Clause and AOM Patent License 1.0 | comparison only |
| [grav1synth](https://github.com/rust-av/grav1synth) | writes and compares AV1 grain tables | MIT | comparison only |
| [G'MIC](https://gmic.eu/) | general image filters, grain among them | CeCILL | none |
| [PGNM](https://arxiv.org/abs/2610.39868) (paper, 2026) | a Gaussian field filtered over pixels and channels, with a lookup by brightness | code CC BY-NC-ND 4.0 | paper as reference; its code cannot be used |

DasGrain works in these steps. It splits the brightness range into slices and measures the mean grain in each, which gives the strength curve. It divides the grain by that curve. It scatters the result in an irregular cell pattern with random offsets, and multiplies by the curve at the brightness of the edited picture. Outside the mask it keeps the original grain.

## Method of the check

1. **Clip.** 12 frames of 768×512, three channels, 10 bit, with a brightness ramp.
2. **Known grain.** Gaussian grain with a Gaussian spatial kernel of 0.8 or 1.5 pixels, channel correlations of 0.6, 0.4 and 0.5, and a strength that depends on brightness.
3. **Clean plate.** Either perfect, or with a low-pass share of the grain left in it. At the frequency `f`, in cycles per pixel, the share `left · exp(−(f / cutoff)²)` of the grain's amplitude stays. `left` is 5 %, 10 % or 30 %: the share that stays of the very lowest frequencies. `cutoff` is 0.05, 0.10 or 0.20 cycles per pixel; the higher it is, the more of the grain is affected.
4. **Edit.** A region of 320×320 gets another ramp.
5. **Score in the region.** Each score is the worst value over its parts:
   - radial spectrum in dB, over three channels and the bands above −20 dB of the peak, against a second sample of the known grain
   - strength in percent, over three channels and eight brightness steps, against the known strength
   - correlation error, over the three pairs of channels, against the known correlation
   - correlation between neighbouring frames, which has to be zero
6. **Repeat.** Every case runs with five seeds; the tables show the worst of the five.

The check is kinder than the filter's task in two points: it fits the strength curve against the true brightness, not against the imperfect clean plate, and it fits over the whole picture, the changed region included.

The methods:

- **Grain left in place:** the grain that was there before the edit, unscaled.
- **Cells:** squares from random places of the same frame, 32 or 64 pixels wide, with hard edges or an overlap of 8 pixels. The overlap uses weights whose squares add up to one, so the strength stays the same. The cell offsets are drawn once and used for all 12 frames, as in the design below.
- **Spectrum model:** a Gaussian field with the measured spectrum of all channels.
- **Lag-1 model:** independent channels with a first-order model fitted to luma, the kind of model that `pelorus_grain_estimate_vulkan` writes.
- **One frame's grain repeated:** a planted failure. The cells of the first frame are used for all 12 frames.

## Results

Each cell holds spectrum error in dB / strength error in % / channel correlation error / correlation of neighbouring frames, each the worst of five seeds. Smaller is better. The limits are 1 / 5 / 0.05 / 0.05. The first row is the same known grain with another seed, so it shows how exact the score is.

Fine grain, kernel of 0.8 pixels, cutoff 0.10:

| Method | perfect clean plate | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| known grain, other seed | 0.13 / 1.0 / 0.003 / 0.003 | 0.13 / 1.0 / 0.003 / 0.003 | 0.13 / 1.0 / 0.003 / 0.003 | 0.13 / 1.0 / 0.003 / 0.003 |
| grain left in place | 0.63 / 26.6 / 0.002 / 0.002 | 0.58 / 26.2 / 0.002 / 0.002 | 0.58 / 24.2 / 0.003 / 0.002 | 1.96 / 19.2 / 0.002 / 0.002 |
| cells 32, hard edges | 1.40 / 1.2 / 0.002 / 0.001 | 1.39 / 1.1 / 0.002 / 0.001 | 1.36 / 2.7 / 0.002 / 0.001 | 2.36 / 6.6 / 0.003 / 0.001 |
| cells 32, overlap 8 | 0.26 / 1.1 / 0.004 / 0.002 | 0.26 / 1.0 / 0.003 / 0.002 | 0.70 / 2.5 / 0.003 / 0.002 | 2.28 / 6.3 / 0.003 / 0.002 |
| **cells 64, overlap 8** | 0.17 / 1.0 / 0.003 / 0.002 | 0.17 / 1.2 / 0.003 / 0.002 | 0.64 / 2.8 / 0.004 / 0.002 | 2.27 / 6.6 / 0.003 / 0.002 |
| spectrum model | 0.61 / 1.2 / 0.005 / 0.002 | 0.60 / 1.1 / 0.005 / 0.002 | 0.75 / 2.6 / 0.004 / 0.002 | 2.33 / 6.4 / 0.004 / 0.002 |
| lag-1 model | 4.19 / 1.7 / 0.599 / 0.004 | 4.16 / 1.8 / 0.599 / 0.004 | 3.90 / 3.2 / 0.599 / 0.003 | 3.97 / 7.0 / 0.599 / 0.003 |
| one frame's grain repeated | 0.45 / 3.7 / 0.009 / 1.000 | 0.40 / 4.0 / 0.009 / 1.000 | 0.81 / 5.5 / 0.009 / 1.000 | 2.46 / 9.2 / 0.010 / 1.000 |

Coarse grain, kernel of 1.5 pixels, cutoff 0.10:

| Method | perfect clean plate | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| known grain, other seed | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 |
| grain left in place | 0.63 / 27.6 / 0.005 / 0.003 | 0.56 / 25.1 / 0.005 / 0.003 | 0.54 / 21.7 / 0.005 / 0.003 | 2.01 / 16.7 / 0.005 / 0.003 |
| cells 32, hard edges | 1.14 / 2.4 / 0.004 / 0.004 | 1.09 / 3.1 / 0.004 / 0.004 | 1.24 / 5.8 / 0.004 / 0.004 | 2.75 / 14.7 / 0.004 / 0.003 |
| cells 32, overlap 8 | 0.53 / 2.0 / 0.006 / 0.007 | 0.50 / 3.0 / 0.006 / 0.007 | 0.92 / 5.9 / 0.006 / 0.006 | 2.46 / 14.8 / 0.006 / 0.005 |
| **cells 64, overlap 8** | 0.29 / 1.8 / 0.006 / 0.003 | 0.38 / 3.1 / 0.006 / 0.003 | 0.83 / 5.9 / 0.006 / 0.003 | 2.38 / 14.8 / 0.006 / 0.003 |
| spectrum model | 0.53 / 2.6 / 0.006 / 0.003 | 0.53 / 3.6 / 0.006 / 0.003 | 0.97 / 6.3 / 0.006 / 0.003 | 2.52 / 15.1 / 0.006 / 0.003 |
| lag-1 model | 6.64 / 7.4 / 0.611 / 0.011 | 6.72 / 8.6 / 0.611 / 0.010 | 6.82 / 11.4 / 0.609 / 0.010 | 7.20 / 19.2 / 0.606 / 0.008 |
| one frame's grain repeated | 0.41 / 4.8 / 0.014 / 1.000 | 0.55 / 6.3 / 0.014 / 1.000 | 0.99 / 8.9 / 0.013 / 1.000 | 2.55 / 17.5 / 0.012 / 1.000 |

The cutoff matters as well as the share. Cells of 64 pixels with overlap, spectrum error in dB / strength error in %:

| Grain | Cutoff | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| fine | 0.05 | 0.17 / 1.0 | 0.17 / 1.1 | 1.07 / 2.6 |
| fine | 0.10 | 0.17 / 1.2 | 0.64 / 2.8 | 2.27 / 6.6 |
| fine | 0.20 | 0.41 / 3.0 | 0.93 / 5.9 | 2.91 / 15.4 |
| coarse | 0.05 | 0.28 / 1.7 | 0.42 / 2.8 | 1.21 / 6.5 |
| coarse | 0.10 | 0.38 / 3.1 | 0.83 / 5.9 | 2.38 / 14.8 |
| coarse | 0.20 | 0.54 / 5.0 | 0.99 / 9.0 | 2.99 / 24.2 |

The check says nothing about unchanged pixels. The script puts the same difference back that it took away, so that part cannot fail there. The test of the filter has to prove it.

What the table shows:

- **Cells need an overlap.** Hard edges miss the 1 dB limit in 19 of the 20 cases. In the last one, coarse grain with 5 % left at a cutoff of 0.20, they sit just below it with 0.97 dB.
- **Coarse grain needs the cleaner plate.** With 10 % left at a cutoff of 0.10, the strength error of the 64-pixel cells is 2.8 % for fine grain and 5.9 % for coarse grain, where 5 % is the limit. With 5 % left it is 3.1 % for coarse grain, and 5.0 % at a cutoff of 0.20: no margin.
- **Strength has to follow brightness.** Grain left in place is up to 27.6 % off.
- **Grain has to change with every frame.** The repeated frame meets the other three limits with a perfect clean plate, at both grain sizes. Only the correlation of neighbouring frames, 1.000, shows it. For the cells that value is at most 0.007, although their offsets stay the same.
- **Luma alone is not enough.** The lag-1 model loses the relation between the channels.
- **The spectrum model does about as well as the cells.** It meets the limits in the same cases as the 64-pixel cells but one, coarse grain with 5 % left at a cutoff of 0.20, where its strength error is 5.6 %. That is expected, because the test grain is Gaussian. Real grain need not be, and cells keep its shape. This is a reason, not a measurement.

## Why a separate filter

| | New filter | Addition to `pelorus_grain_estimate_vulkan` |
| --- | --- | --- |
| Inputs | three or four pictures | one |
| Output | a changed picture | the same picture and a parameter set |
| Grain model | the plate's own grain | limited to what AV1 or H.274 can carry |
| Channels | all three | luma |
| Risk for existing users | none | the estimator's configuration changes |

The filter ships with the Pelorus patch set. It is a new feature and not a fix to FFmpeg, so it does not belong into the shared fix series.

FFmpeg 9.0.2 has the parts it needs: `framesync.h` lines up several inputs, and `ff_vk_filter_process_Nin()` in `vulkan_filter.h` runs a shader over them. `vf_blend_vulkan.c` uses both.

## Design

1. **Measure.** One pass sums the squared grain per brightness step and channel, outside the changed area. This gives the strength curve; steps with few pixels take the value of their neighbours. The curve is smoothed over the frames of a shot.
2. **Decide per pixel.** With a mask, the mask decides. Without one, a pixel is changed when the edited shot and the clean plate differ in any channel.
3. **Unchanged:** copy the plate.
4. **Changed:** read the plate's grain at the offset of the cell, for all channels at the same place. Divide by the strength at the source and multiply by the strength at the edited brightness. Where cells overlap, blend them with weights whose squares add up to one. Add the result to the edited picture. Source cells stay out of the changed area.
5. **Time.** Cell offsets are fixed for a shot. The source grain changes with each frame, so the new grain does too. A frame that is repeated in the plate gets the same grain again.

Still open, to be measured with the first code:

- whether fixed cell borders become visible over time
- what to do when the changed area leaves too few source cells
- subsampled chroma, where the grain of a chroma sample covers more than one luma pixel

## The `cleanplate` preset

The defaults of `pelorus_denoise_vulkan` are made for encoding ([options](../metrics/denoise.md#options)): `strength=0.30` and `strengthc=0.20` keep most of the grain. For a clean plate, the strength has to be 1 and the thresholds have to follow the noise of the shot.

- **Measure:** noise strength per brightness step for all channels, from flat areas, once per shot. Shot borders come from the scene-cut detection.
- **Set:** `sigma`, `sigmac`, `sigmat` and `tcut` as multiples of that noise. One sweep on known grain finds the multiples.
- **Motion:** `pelorus_mc_vulkan` in front and `mc=1`, so that more frames can be averaged.
- **Texture protection:** `protect=0`. It is on by default and lowers the strength where neighbouring pixels differ by more than `sigma`, so grain that looks like texture would stay in the clean plate.
- **Target:** at every frequency `f`, at most `0.05 · exp(−(f / 0.10)²)` of the grain's amplitude is left. This curve met the limits at both grain sizes with a margin. A cutoff of 0.20 left none for coarse grain.
- **How to measure it:** add known grain to a clean clip, run the preset, and subtract the clean clip from the result. Per frequency, the part of this rest that follows the known grain, divided by the grain itself, is the share that stayed. That curve is compared with the target. A real denoiser need not have the same shape, so the limits for the region decide in the end.
- **Loss:** detail removed from the clean plate is reported with every result. It is not lost where nothing was edited, since the plate is copied there.

Whether denoise can reach the target is unknown. It has never been measured as a clean-plate tool.

## Test that fails first

Clean clip plus known grain, remove, change a region, put back. The limits and cases are the acceptance list of issue [#714](https://github.com/vidiko/pelorus/issues/714). VMAF and PSNR are not used, because they do not measure grain ([#186](https://github.com/vidiko/pelorus/issues/186)).

## Effort

| Step | Size | Content |
| --- | --- | --- |
| 1. Test | S | known grain, scores and planted failures, without a GPU |
| 2. Regrain filter | L | shader, host code with three or four inputs, options, documentation, ADR |
| 3. Preset | M | noise measurement for all channels, sweep, scene-cut coupling |
| 4. Real grain | M | clips from the public corpus ([#135](https://github.com/vidiko/pelorus/issues/135)) |
| Later: OFX plug-in for Nuke and Resolve | L | host interface, frame transfer between the host and Vulkan, packages per system; needs its own decision |

Each of the steps 1 to 4 is one pull request.

## Limits of this digest

- The grain was synthetic, Gaussian and the same in every frame except for its seed. Real film grain has clumps and may depend on the picture.
- The remaining grain in the clean plate was modelled as a low-pass share, not made by a denoiser. The picture has whole code values, so a rest below half a value vanishes: with 5 % left at a cutoff of 0.05, fine grain scores the same as with a perfect clean plate.
- The scores do not say how visible a difference is.
- No commercial denoiser was tested, so this digest makes no statement about one.
- Patents were not reviewed; that is [#174](https://github.com/vidiko/pelorus/issues/174).
