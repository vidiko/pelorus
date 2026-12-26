<!-- markdownlint-disable MD013 MD060 -->
# Research 0714: putting film grain back after an edit

**Date:** 2026-12-26

**Decision:** a new filter, `pelorus_regrain_vulkan`, and a `cleanplate` preset for denoise and mc; issue [#714](https://github.com/vidiko/pelorus/issues/714). Nothing is built yet. An ADR follows with the first code.

**Scope:** a survey of known methods with their licences, and a check of six methods on synthetic grain with known values. No Pelorus filter, GPU, encoder or real film grain was measured.

Script and output (local, not committed): `.workingdir/evidence/regrain-20261226/` (`sim2.py`, `out2.txt`).

## Verdict

- **Method:** take the new grain from the plate itself, in overlapping cells, and scale it by a strength curve per channel. On synthetic grain and with a perfect clean plate, cells of 64 pixels came within 0.20 dB of the known spectrum and within 1.4 % of the known strength.
- **Place:** a separate filter in the Pelorus patch set, not an addition to `pelorus_grain_estimate_vulkan`.
- **Limits for the test:** 1 dB for the spectrum, 5 % for the strength, 0.05 for the correlation between channels and between neighbouring frames. They separate the methods that work from those that do not.
- **The clean plate sets the bound.** With 5 % of the low frequencies of the grain left in it, overlapping cells meet the limits at both grain sizes. With 10 % they meet them for fine grain only, with 30 % never. That is why the preset belongs to the same issue.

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
3. **Clean plate.** Either perfect, or with 5 %, 10 % or 30 % of the low frequencies of the grain left in it.
4. **Edit.** A region of 320×320 gets another ramp.
5. **Score in the region.** The worst value over all channels and bands is taken: radial spectrum in dB (bands above −20 dB of the peak), strength in eight brightness steps, and the correlation between two channels.

The methods:

- **Grain left in place:** the grain that was there before the edit, unscaled.
- **Cells:** squares from random places of the same frame, 32 or 64 pixels wide, with hard edges or an overlap of 8 pixels. The overlap uses weights whose squares add up to one, so the strength stays the same. The cell offsets are drawn once and used for all 12 frames, as in the design below.
- **Spectrum model:** a Gaussian field with the measured spectrum of all channels.
- **Lag-1 model:** independent channels with a first-order model fitted to luma, the kind of model that `pelorus_grain_estimate_vulkan` writes.

## Results

Each cell holds spectrum error in dB / strength error in % / channel correlation error. Smaller is better. The first row is the same known grain with another seed, so it shows how exact the score is.

Fine grain, kernel of 0.8 pixels:

| Method | perfect clean plate | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| known grain, other seed | 0.05 / 0.6 / 0.001 | 0.05 / 0.6 / 0.001 | 0.05 / 0.6 / 0.001 | 0.05 / 0.6 / 0.001 |
| grain left in place | 0.56 / 25.7 / 0.002 | 0.55 / 25.4 / 0.002 | 0.55 / 23.3 / 0.002 | 1.98 / 18.5 / 0.002 |
| cells 32, hard edges | 1.34 / 0.7 / 0.003 | 1.33 / 1.0 / 0.003 | 1.30 / 2.5 / 0.003 | 2.45 / 6.3 / 0.003 |
| cells 32, overlap 8 | 0.25 / 0.8 / 0.002 | 0.25 / 0.7 / 0.002 | 0.73 / 2.2 / 0.002 | 2.29 / 6.0 / 0.002 |
| **cells 64, overlap 8** | 0.14 / 1.0 / 0.002 | 0.18 / 0.9 / 0.002 | 0.69 / 2.5 / 0.003 | 2.32 / 6.4 / 0.003 |
| spectrum model | 0.59 / 0.8 / 0.003 | 0.59 / 0.9 / 0.003 | 0.79 / 2.5 / 0.003 | 2.37 / 6.3 / 0.003 |
| lag-1 model | 4.14 / 1.1 / 0.598 | 4.12 / 1.3 / 0.598 | 3.86 / 2.9 / 0.598 | 3.96 / 6.6 / 0.598 |

Coarse grain, kernel of 1.5 pixels:

| Method | perfect clean plate | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| known grain, other seed | 0.06 / 1.4 / 0.001 | 0.06 / 1.4 / 0.001 | 0.06 / 1.4 / 0.001 | 0.06 / 1.4 / 0.001 |
| grain left in place | 0.57 / 25.9 / 0.005 | 0.51 / 23.4 / 0.005 | 0.49 / 20.0 / 0.005 | 2.02 / 16.7 / 0.005 |
| cells 32, hard edges | 1.08 / 1.6 / 0.006 | 1.01 / 3.0 / 0.006 | 1.34 / 5.8 / 0.006 | 2.85 / 14.6 / 0.006 |
| cells 32, overlap 8 | 0.43 / 1.6 / 0.004 | 0.50 / 3.3 / 0.004 | 0.93 / 5.9 / 0.004 | 2.47 / 14.6 / 0.003 |
| **cells 64, overlap 8** | 0.20 / 1.4 / 0.003 | 0.42 / 2.9 / 0.003 | 0.87 / 5.6 / 0.003 | 2.43 / 14.4 / 0.003 |
| spectrum model | 0.40 / 1.9 / 0.004 | 0.55 / 3.6 / 0.004 | 0.98 / 6.3 / 0.005 | 2.54 / 14.9 / 0.004 |
| lag-1 model | 6.59 / 6.6 / 0.586 | 6.67 / 5.6 / 0.586 | 6.77 / 8.0 / 0.586 | 7.16 / 16.2 / 0.587 |

Neighbouring frames of the new grain were not correlated (at most 0.001 for the cells), although the cell offsets stay the same.

The check says nothing about unchanged pixels. The script puts the same difference back that it took away, so that part cannot fail there. The test of the filter has to prove it.

What the table shows:

- **Cells need an overlap.** Hard edges fail the 1 dB limit in every run.
- **Coarse grain needs the cleaner plate.** With 10 % left, the strength error of the cells is up to 2.5 % for fine grain and 5.9 % for coarse grain, where 5 % is the limit. With 5 % left, it is at most 3.3 %.
- **Strength has to follow brightness.** Grain left in place is up to 25.9 % off.
- **Luma alone is not enough.** The lag-1 model loses the relation between the channels.
- **The spectrum model meets the limits in the same runs as the cells.** That is expected, because the test grain is Gaussian. Real grain need not be, and cells keep its shape. This is a reason, not a measurement.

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
4. **Changed:** read the plate's grain at the offset of the cell, for all channels at the same place. Divide by the strength at the source, multiply by the strength at the edited brightness, and add it to the edited picture. Source cells stay out of the changed area.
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
- **Target:** at most 5 % of the low frequencies left. This share meets the limits at both grain sizes, 10 % does not for coarse grain.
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
- The remaining grain in the clean plate was modelled as a low-pass share, not made by a denoiser.
- The scores do not say how visible a difference is.
- No commercial denoiser was tested, so this digest makes no statement about one.
- Patents were not reviewed; that is [#174](https://github.com/vidiko/pelorus/issues/174).
