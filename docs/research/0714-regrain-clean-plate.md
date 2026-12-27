<!-- markdownlint-disable MD013 MD060 -->
# Research 0714: putting film grain back after an edit

**Date:** 2026-12-26

**Decision:** a new filter, `pelorus_regrain_vulkan`, and a `cleanplate` preset for denoise and mc; issue [#714](https://github.com/vidiko/pelorus/issues/714). Nothing is built yet. An ADR follows with the first code.

**Scope:** a survey of known methods with their licences, a check of six methods, plus the grain left in place and a planted failure for comparison, on synthetic grain with known values, and a calculation of how much grain the averaging in `pelorus_denoise_vulkan` leaves. No Pelorus filter was run, and no GPU, encoder or real film grain was measured.

Script and output (local, not committed): `.workingdir/evidence/regrain-20261226/` (`sim4.py`, `out4.txt`, `denoise-floor.py`, `denoise-floor.txt`, `denoise-remedies.py`, `denoise-remedies.txt`, `two-pass.py`, `two-pass.txt`, `total-rest.py`, `total-rest.txt`, `total-region.py`, `total-region.txt`).

## Verdict

- **Method:** take the new grain from the plate itself, in overlapping cells, and scale it by a strength curve per channel. On synthetic grain and with a perfect clean plate, cells of 64 pixels came within 0.29 dB of the known spectrum and within 1.8 % of the known strength, in the worst of five runs.
- **Place:** a separate filter in the Pelorus patch set, not an addition to `pelorus_grain_estimate_vulkan`.
- **Limits for the test:** 1 dB for the spectrum, 5 % for the strength, 0.05 for the correlation between channels and between neighbouring frames. Each limit is broken by at least one of the compared cases. With a perfect clean plate, the spectrum, the strength and the neighbouring frames each have a case that breaks only that limit; for the neighbouring frames it is the planted failure. The channel limit is broken only by a method that also misses the spectrum.
- **The clean plate sets the bound.** What counts is how much grain stays in it, and up to which frequency. In the model used here, 5 % left is good enough at both grain sizes, unless the 5 % extend to high frequencies: then coarse grain misses the strength limit. 10 % is good enough only while it stays at low frequencies, and 30 % never is.
- **Today's denoise filter cannot make that clean plate.** One pass leaves at least about 17 % of the low-frequency grain, where 5 % is the target. The `cleanplate` preset therefore needs an extended filter, not only other settings. The regrain filter does not have to wait for it, because it also takes a clean plate from another tool.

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
| [DasGrain](https://www.nukepedia.com/tools/gizmos/other/dasgrain/) 1.8, Fabian Holtz (Nuke) | grain = plate − clean plate; strength curve per channel; cells of the plate's grain scattered into the edit | none named with the tool; the [site terms](https://www.nukepedia.com/terms-of-use/) set FreeBSD as default | method, with credit |
| [DasGrainFusion](https://github.com/andrewbry/DasGrainFusion) at `6198ca00` | the same for Fusion; its cell pattern goes back to Ivan Busquets | MIT | method, with credit |
| [libaom](https://aomedia.googlesource.com/aom/) `noise_model.c` | fits an autoregressive model and a strength curve for AV1 | BSD-2-Clause and AOM Patent License 1.0 | comparison only |
| [grav1synth](https://github.com/rust-av/grav1synth) | writes and compares AV1 grain tables | MIT | comparison only |
| [G'MIC](https://gmic.eu/) | general image filters, grain among them | CeCILL | none |
| [PGNM](https://arxiv.org/abs/2610.39868) (paper, 2026) | a Gaussian field filtered over pixels and channels, with a lookup by brightness | code CC BY-NC-ND 4.0 | paper as reference; its code cannot be used |

DasGrain works in these steps. It splits the brightness range into slices and measures the mean grain in each, which gives the strength curve. It divides the grain by that curve. It scatters the result in an irregular cell pattern with random offsets, and multiplies by the curve at the brightness of the edited picture. Outside the mask it keeps the original grain.

## Method of the check

1. **Clip.** 12 frames of 768×512, three channels, 10 bit, with a brightness ramp.
2. **Known grain.** Gaussian grain with a Gaussian spatial kernel of 0.8 or 1.5 pixels, channel correlations of 0.6, 0.4 and 0.5, and a strength that depends on brightness.
3. **Clean plate.** Either perfect, or with a low-pass share of the grain left in it. At the frequency `f`, in cycles per pixel, the share `left · exp(−(f / cutoff)²)` of the grain's amplitude stays. `left` is 5 %, 10 % or 30 %: the share that stays of the very lowest frequencies. `cutoff` is 0.05, 0.10 or 0.20 cycles per pixel; the higher it is, the more of the grain is affected. The clean plate is not rounded to whole code values, so that exactly this share stays.
4. **Edit.** A region of 320×320 gets another ramp.
5. **Score in the region.** Each score is the worst value over its parts:
   - radial spectrum in dB, over three channels and the bands above −20 dB of the peak, against a second sample of the known grain
   - strength in percent, over three channels and eight brightness steps, against the known strength
   - correlation error, over the three pairs of channels, against the known correlation
   - correlation between neighbouring frames, which has to be zero
6. **Repeat.** Every case runs with five seeds; the tables show the worst of the five.

The check is kinder than the filter's task in these points:

- It fits the strength curve against the true brightness, not against the imperfect clean plate.
- It fits over the whole picture, the changed region included.
- The picture stands still and has no texture, so the measured grain contains no picture detail.

One more difference can work either way. The edited region is made from the perfect picture, as if everything in it had been painted new, so no old grain is left under the new grain. In this model, old grain would add strength at the low frequencies: about 0.1 % with 5 % left, 0.6 % with 10 % and 9 % with 30 %. What it does after a real average over frames is calculated [below](#why-todays-filter-misses-the-target).

The methods:

- **Grain left in place:** the difference between plate and clean plate from before the edit, unscaled.
- **Cells:** squares from random places of the same frame, 32 or 64 pixels wide, with hard edges or an overlap of 8 pixels. The overlap uses weights whose squares add up to one. That keeps the strength only where the two blended samples are uncorrelated. The offsets were drawn at random, and pairs that lie close together were neither excluded nor tested on their own. The cell offsets are drawn once and used for all 12 frames, as in the design below.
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
| cells 32, hard edges | 1.40 / 1.2 / 0.002 / 0.001 | 1.38 / 1.8 / 0.002 / 0.001 | 1.37 / 2.9 / 0.002 / 0.001 | 2.36 / 6.5 / 0.002 / 0.001 |
| cells 32, overlap 8 | 0.26 / 1.1 / 0.004 / 0.002 | 0.46 / 1.7 / 0.003 / 0.002 | 0.80 / 2.7 / 0.003 / 0.002 | 2.28 / 6.3 / 0.003 / 0.002 |
| cells 64, hard edges | 0.85 / 0.9 / 0.003 / 0.002 | 0.84 / 1.9 / 0.003 / 0.002 | 0.89 / 2.8 / 0.003 / 0.002 | 2.35 / 6.5 / 0.003 / 0.002 |
| **cells 64, overlap 8** | 0.17 / 1.0 / 0.003 / 0.002 | 0.40 / 2.0 / 0.003 / 0.002 | 0.75 / 3.0 / 0.003 / 0.002 | 2.27 / 6.6 / 0.003 / 0.002 |
| spectrum model | 0.61 / 1.2 / 0.005 / 0.002 | 0.60 / 1.8 / 0.005 / 0.002 | 0.85 / 2.8 / 0.005 / 0.002 | 2.33 / 6.5 / 0.004 / 0.002 |
| lag-1 model | 4.19 / 1.7 / 0.599 / 0.004 | 4.03 / 2.7 / 0.599 / 0.004 | 3.87 / 3.6 / 0.599 / 0.003 | 3.98 / 7.1 / 0.599 / 0.003 |
| one frame's grain repeated | 0.45 / 3.7 / 0.009 / 1.000 | 0.57 / 4.7 / 0.009 / 1.000 | 0.92 / 5.7 / 0.009 / 1.000 | 2.46 / 9.3 / 0.010 / 1.000 |

Coarse grain, kernel of 1.5 pixels, cutoff 0.10:

| Method | perfect clean plate | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| known grain, other seed | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 | 0.13 / 1.8 / 0.004 / 0.006 |
| grain left in place | 0.63 / 27.6 / 0.005 / 0.003 | 0.56 / 25.1 / 0.005 / 0.003 | 0.54 / 21.7 / 0.005 / 0.003 | 2.01 / 16.7 / 0.005 / 0.003 |
| cells 32, hard edges | 1.14 / 2.4 / 0.004 / 0.004 | 1.07 / 3.6 / 0.004 / 0.004 | 1.24 / 5.9 / 0.004 / 0.003 | 2.75 / 14.8 / 0.005 / 0.003 |
| cells 32, overlap 8 | 0.53 / 2.0 / 0.006 / 0.007 | 0.57 / 3.7 / 0.006 / 0.007 | 0.92 / 6.0 / 0.006 / 0.006 | 2.46 / 14.8 / 0.006 / 0.005 |
| cells 64, hard edges | 0.77 / 1.9 / 0.004 / 0.005 | 0.72 / 4.1 / 0.004 / 0.005 | 1.06 / 6.3 / 0.004 / 0.004 | 2.60 / 14.9 / 0.003 / 0.004 |
| **cells 64, overlap 8** | 0.29 / 1.8 / 0.006 / 0.003 | 0.46 / 3.7 / 0.006 / 0.003 | 0.82 / 6.0 / 0.006 / 0.003 | 2.38 / 14.9 / 0.006 / 0.003 |
| spectrum model | 0.53 / 2.6 / 0.006 / 0.003 | 0.62 / 4.2 / 0.006 / 0.003 | 0.97 / 6.4 / 0.006 / 0.003 | 2.52 / 15.1 / 0.006 / 0.003 |
| lag-1 model | 6.64 / 7.4 / 0.611 / 0.011 | 6.74 / 9.5 / 0.610 / 0.010 | 6.84 / 11.5 / 0.610 / 0.010 | 7.23 / 19.3 / 0.606 / 0.008 |
| one frame's grain repeated | 0.41 / 4.8 / 0.014 / 1.000 | 0.63 / 6.9 / 0.014 / 1.000 | 0.98 / 9.0 / 0.013 / 1.000 | 2.55 / 17.6 / 0.011 / 1.000 |

The cutoff matters as well as the share. Cells of 64 pixels with overlap, spectrum error in dB / strength error in %:

| Grain | Cutoff | 5 % left | 10 % left | 30 % left |
| --- | --- | --- | --- | --- |
| fine | 0.05 | 0.24 / 1.3 | 0.40 / 1.6 | 1.08 / 2.7 |
| fine | 0.10 | 0.40 / 2.0 | 0.75 / 3.0 | 2.27 / 6.6 |
| fine | 0.20 | 0.49 / 3.5 | 0.92 / 6.0 | 2.91 / 15.5 |
| coarse | 0.05 | 0.30 / 2.3 | 0.48 / 3.2 | 1.21 / 6.5 |
| coarse | 0.10 | 0.46 / 3.7 | 0.82 / 6.0 | 2.38 / 14.9 |
| coarse | 0.20 | 0.54 / 5.2 | 0.98 / 9.1 | 2.98 / 24.3 |

The check does not test the filter's rule for unchanged pixels. The script has no step that copies the plate there, so the test of the filter has to prove it.

What the table shows:

- **Small cells need an overlap, large cells gain from it.** Cells of 32 pixels with hard edges meet all limits in none of the 20 cases. Cells of 64 pixels with hard edges meet them in the same 10 cases as those with overlap, but with less margin: with a perfect clean plate the spectrum error is 0.85 dB instead of 0.17 dB for fine grain, and 0.77 dB instead of 0.29 dB for coarse grain.
- **Coarse grain needs the cleaner plate.** With 10 % left at a cutoff of 0.10, the strength error of the 64-pixel cells is 3.0 % for fine grain and 6.0 % for coarse grain, where 5 % is the limit. With 5 % left it is 3.7 % for coarse grain, and 5.2 % at a cutoff of 0.20.
- **Strength has to follow brightness.** Grain left in place is up to 27.6 % off.
- **Grain has to change with every frame.** The repeated frame meets the other three limits with a perfect clean plate, at both grain sizes. Only the correlation of neighbouring frames, 1.000, shows it. For the cells that value is at most 0.007, although their offsets stay the same.
- **Luma alone is not enough.** The lag-1 model loses the relation between the channels.
- **The spectrum model does about as well as the cells.** It meets the limits in the same 10 cases as the 64-pixel cells. That is expected, because the test grain is Gaussian. Real grain need not be, and cells keep its shape. This is a reason, not a measurement.

## Why a separate filter

| | New filter | Addition to `pelorus_grain_estimate_vulkan` |
| --- | --- | --- |
| Inputs | three or four pictures | one |
| Output | a changed picture | the same picture and a parameter set |
| Grain model | the plate's own grain | limited to what AV1 or H.274 can carry |
| Channels | all three | luma |
| Risk for existing users | none | the estimator's configuration changes |

The filter ships with the Pelorus patch set. It is a new feature and not a fix to FFmpeg, so it does not belong in the shared fix series.

FFmpeg 9.0.2 has the parts it needs: `framesync.h` lines up several inputs, and `ff_vk_filter_process_Nin()` in `vulkan_filter.h` runs a shader over them. `vf_blend_vulkan.c` uses both.

## Design

1. **Measure.** One pass sums the squared grain and counts the pixels, per brightness step and channel, outside the changed area. The square root of sum divided by count is the strength of that step, with the mean of the grain taken as zero. Steps with no or few pixels take the value of their neighbours. The curve is smoothed over the frames of a shot.
2. **Decide per pixel.** With a mask, the mask decides. Without one, a pixel is changed when the edited shot and the clean plate differ in any channel.
3. **Unchanged:** copy the plate.
4. **Changed:** read the plate's grain at the offset of the cell, for all channels at the same place. Divide by the strength at the source and multiply by the strength at the edited brightness. Where cells overlap, blend them with weights whose squares add up to one. This keeps the strength only for uncorrelated samples: with a correlation of ρ between the two samples, equal weights change the strength by the factor √(1 + ρ), so two cells that read the same place make the grain up to 41 % too strong. Where four cells meet, it can be up to twice as strong. The offsets of every two cells that overlap, diagonal neighbours included, therefore have to differ by more than the distance over which the grain is correlated. Each offset itself also has to be longer than that distance, because old grain may still lie at the target. Offsets are drawn again until both hold. Add the result to the edited picture. Source cells stay out of the changed area.
5. **Time.** Cell offsets are fixed for a shot. The source grain changes with each frame, so the new grain does too. A frame that is repeated in the plate gets the same grain again.

Still open, to be measured with the first code:

- whether fixed cell borders become visible over time
- what to do when the changed area leaves too few source cells, or too few with offsets far enough apart
- what to do with old grain that is still in the edited shot: it adds to the new grain, in strength and in the link between frames
- the distance over which real grain is correlated, which sets how far apart the offsets have to be
- picture detail that the denoiser took out of the clean plate: it sits in plate minus clean plate, so a cell would carry it into the changed area
- subsampled chroma, where the grain of a chroma sample covers more than one luma pixel

## The `cleanplate` preset

The defaults of `pelorus_denoise_vulkan` are made for encoding ([options](../metrics/denoise.md#options)): `strength=0.30` and `strengthc=0.20` keep most of the grain. For a clean plate, the strength has to be 1 and the thresholds have to follow the noise of the shot. That alone is not enough, as the next section shows.

- **Measure:** noise strength per brightness step for all channels, from flat areas, once per shot. Shot borders come from the scene-cut detection.
- **Set:** `sigma`, `sigmac`, `sigmat` and `tcut` as multiples of that noise, `blend` and `tdecay` so that all frames count fully, and `prev` and `patch` for as many samples as possible. `lookahead` has no clear answer yet: by the calculation [below](#why-todays-filter-misses-the-target) it helps in some cases and hurts in others. One sweep on known grain finds the values.
- **Motion:** `pelorus_mc_vulkan` in front and `mc=1`, so that more frames can be averaged.
- **Texture protection:** `protect=0`. It is on by default. It lowers the strength where the standard deviation of a 3×3 window is above `sigma`, down to nothing at three times `sigma`, so strong grain would stay in the clean plate. For the colour channels, `sigmac` takes the place of `sigma`.
- **Target:** at every frequency `f`, at most `0.05 · exp(−(f / 0.10)²)` of the grain's amplitude is left. This curve met the limits at both grain sizes. With a cutoff of 0.20, coarse grain misses the strength limit. The curve covers only the grain of the current frame; what stays from the other frames is reported next to it.
- **How to measure it:** add known grain to a clean clip, run the preset, and subtract the clean clip from the result. Per frequency, the part of this rest that follows the known grain, divided by the grain itself, is the share that stayed. That curve is compared with the target. A real denoiser need not have the same shape, so the limits for the region decide in the end.
- **Loss:** detail removed from the clean plate is reported with every result. It is not lost where nothing was edited, since the plate is copied there.

### Why today's filter misses the target

The filter averages the current frame with up to four earlier frames (`prev`) and one later frame (`lookahead`). The current pixel always has the weight 1 and no other frame can have more. So the average over frames leaves at least 1/5 of the current grain, or 1/6 with the later frame. The filter also blurs within the frame, and `blend` sets the mix of the two. The blur removes fine grain but hardly touches the low frequencies, so there the 1/5 or 1/6 is the floor. This is the best case, on a still picture with thresholds so wide that they reject nothing. The first frames of a shot have fewer earlier frames to average, so there more of the grain stays.

Share of the grain's amplitude that stays after one pass, calculated on synthetic grain from the filter's weights with `prev=4`, `patch=3`, `strength=1`, `tdecay=1` and `protect=0`. The defaults of the filter remove less. Each column is the mean of a narrow band around its frequency. The rows with `blend=1` scatter by a few thousandths around the exact 1/5 and 1/6:

| Frequency in cycles per pixel | 0.01 | 0.03 | 0.05 | 0.10 | 0.15 |
| --- | --- | --- | --- | --- | --- |
| `blend=0.6` | 0.839 | 0.796 | 0.718 | 0.429 | 0.145 |
| `blend=1` | 0.203 | 0.198 | 0.199 | 0.201 | 0.200 |
| `blend=1`, `lookahead=1` | 0.169 | 0.163 | 0.167 | 0.168 | 0.167 |
| target | 0.050 | 0.046 | 0.039 | 0.018 | 0.005 |

At the low frequencies one pass misses the target by a factor of three or more. These changes lower the share, by the same calculation:

- **More frames:** an average over 20 frames, the current one included, leaves 5 % of the current frame's grain at every frequency. That meets the target only close to zero; at 0.01 cycles per pixel the target is already 4.95 %.
- **Two passes** with `blend=1` and without `lookahead` leave 4 % of it at every frequency. With `lookahead=1` in both passes it is 8.3 %, because the second pass brings current grain back in from the neighbouring frames. 4 % is enough at 0.03 cycles per pixel, but no longer at 0.05.
- **A wider blur within the frame** for the low frequencies; not calculated.

Which one to take is open, and the preset may need a combination: more frames or passes for the low frequencies, blur for the higher ones. Feeding the filtered frame back does not help by itself. The current frame keeps its weight of 1/5, so the same share stays; only the grain of the other frames gets weaker.

These shares count only the current frame's own grain. The clean plate also keeps some grain of the other frames in the average, so it is less clean than the share suggests:

| Change | Own grain left | All grain left |
| --- | --- | --- |
| One pass, `blend=1` | 20 % | 45 % |
| Two passes, `blend=1` | 4 % | 37 % |
| Average over 20 frames, with or without later frames | 5 % | 22 % |

What that means for the changed region depends on the edit:

- **Painted new:** the region holds no old grain, only the new grain. Its strength is that of the difference between plate and clean plate.
- **Clean plate kept,** for example with only its colour changed: the old grain is still there, and the new grain comes on top.

The next table gives the strength relative to the original grain, and the correlation between neighbouring frames, for both kinds of region. It is calculated for a still picture with independent grain in each frame, `blend=1`, and new grain read from a distant place. The limits are 95 to 105 % and ±0.05. Values outside them are bold:

| Change | Painted new: strength | Painted new: frames | Clean plate kept: strength | Clean plate kept: frames |
| --- | --- | --- | --- | --- |
| One pass | **89 %** | −0.050 | 100 % | **+0.120** |
| One pass, `lookahead=1` | **91 %** | **−0.233** | 100 % | **−0.056** |
| Two passes | 103 % | +0.045 | **109 %** | **+0.148** |
| Two passes, `lookahead=1` | 97 % | **−0.062** | 103 % | +0.047 |
| Current frame and 19 earlier ones | 97 % | −0.003 | 100 % | +0.045 |
| 20 frames, at least one of them earlier and one later | 97 % | **−0.055** | 100 % | −0.005 |

Only the average of the current frame and 19 earlier ones stays inside both limits in both kinds of region, and with old grain it does so narrowly. With a later frame in that average, a region that is painted new misses the limit between frames, though only just. So a window centred on the current frame, a natural choice for work on finished files, is not covered by this result. One pass fails in both. Two passes without `lookahead` fail where the clean plate is kept, and with `lookahead` they fail where the region is painted new. So a preset has to be tested on both kinds of region. This table does not cover the spectrum.

The filter has never been measured as a clean-plate tool.

## Test that fails first

Clean clip plus known grain, remove, change a region, put back. The limits and cases are the acceptance list of issue [#714](https://github.com/vidiko/pelorus/issues/714). VMAF and PSNR are not used, because they do not measure grain ([#186](https://github.com/vidiko/pelorus/issues/186)).

## Effort

| Step | Size | Content |
| --- | --- | --- |
| 1. Test | S | known grain, scores and planted failures, without a GPU |
| 2. Regrain filter | L | shader, host code with three or four inputs, options, documentation, ADR |
| 3. Preset | L | an extended denoise filter that can reach the target, noise measurement for all channels, sweep, scene-cut coupling |
| 4. Real grain | M | clips from the public corpus ([#135](https://github.com/vidiko/pelorus/issues/135)) |
| Later: OFX plug-in for Nuke and Resolve | L | host interface, frame transfer between the host and Vulkan, packages per system; needs its own decision |

Steps 1, 2 and 4 are one pull request each. Step 3 starts with a decision on how to extend the denoise filter.

## Limits of this digest

- The grain was synthetic, Gaussian and the same in every frame except for its seed. Real film grain has clumps and may depend on the picture.
- The remaining grain in the clean plate was modelled as a low-pass share, not made by a denoiser. It is not rounded; a clean plate stored in whole code values loses a rest that is smaller than half a value.
- The simulation behind the results tables has no grain of neighbouring frames in the clean plate and no old grain in the changed region. An average over several frames leaves both, which changes the strength and links the frames. That was calculated only for plain averages on a still picture, in the [table above](#why-todays-filter-misses-the-target).
- The scores do not say how visible a difference is.
- No commercial denoiser was tested, so this digest makes no statement about one.
- Patents were not reviewed; that is [#174](https://github.com/vidiko/pelorus/issues/174).
