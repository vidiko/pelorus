<!-- markdownlint-disable MD013 MD060 -->
# QSV rectangle ROI at equal bitrate on Arc B580 and UHD 770

**Date:** 2026-12-30

**Issue:** [#204](https://github.com/vidiko/pelorus/issues/204).

**Scope:** Rectangle ROI (`mfxExtEncoderROI`) of `hevc_qsv` on Windows. Dense ROI (`mfxExtMBQP`) is not measured: the Windows runtime switches it off.

## Verdict

- **The bar of [#204](https://github.com/vidiko/pelorus/issues/204) (at least −11% CAMBI at equal bitrate, SSIMULACRA2 not worse) is met at two points only:** B580, `qoffset=-0.1`, synthetic clip, at 1925 kbps (CAMBI −15.5%, SSIMULACRA2 +0.06) and 2379 kbps (CAMBI −32.2%, SSIMULACRA2 +0.35).
- The three B580 points between them cut CAMBI by 15% to 26% but do not meet the bar. The one at 1942 kbps loses 0.09 SSIMULACRA2. The ones at 2071 and 2165 kbps are not matched in bitrate: the ROI arm has 3.2% fewer and 1.2% more bits.
- It is not met on the B580 at 0.5 and 1 Mbps, on the real clip `bluesky`, or on the UHD 770.
- `qoffset=-0.3` fails at every point. It costs 8 to 27 SSIMULACRA2 points.
- The Windows runtime still clears `EnableMBQP` on both GPUs, and the patch 0005 warning appears.

## Which QSV encoders act on ROI

Same input and settings with no ROI, `qoffset=-0.1` and `qoffset=-0.3` on the top half, 60 frames. "Ignored" means all three streams are byte-identical. FFmpeg logs no warning in that case.

| Encoder | B580, constant QP | B580, VBR | UHD 770, constant QP | UHD 770, VBR |
| --- | --- | --- | --- | --- |
| `h264_qsv` | acts | acts | acts | acts |
| `hevc_qsv` | acts | acts | **ignored** without VDENC, acts with `-low_power 1` | acts |
| `av1_qsv` | ignored | ignored | no AV1 encoder | no AV1 encoder |
| `vp9_qsv` | ignored | ignored | ignored | ignored |
| `mpeg2_qsv` | no MPEG-2 encoder | no MPEG-2 encoder | ignored | ignored |

`av1_qsv`, `vp9_qsv` and `mpeg2_qsv` are ignored by FFmpeg itself: `set_roi_encode_ctrl()` in `libavcodec/qsvenc.c` returns early for every codec except H.264 and HEVC. `mjpeg_qsv` takes the same early return and was not run. `hevc_qsv` at constant QP on the UHD 770 is different: FFmpeg attaches the rectangles and the runtime does not use them.

## Method

- Host: Windows 11, Intel Core i9-12900K. Arc B580 driver 32.0.101.9261 (oneVPL implementation 2.17), UHD Graphics 770 driver 32.0.101.7095 (implementation 2.15).
- FFmpeg n9.0.2 (`946fcce`) with patches 0004 and 0005, `--enable-libvpl --enable-d3d11va`.
- Scorer: vmafx `546eae392`, CPU backend, `vmaf_v0.6.1`, `--feature ssimulacra2 --feature cambi`, against the source clip.
- Encode: `hevc_qsv`, `-maxrate` 1.5 times and `-bufsize` 2 times the target. The log of each run was checked for the GPU, VBR and the VDENC state. A repeated run gives the same bytes.
- Equal bitrate: `-b:v` of the ROI arm is searched until the stream size is within 0.5% of the arm without ROI, 12 tries at most. Rate control moves in steps, so some rows stay further apart. The tables show both real bitrates, and † marks each row where they differ by more than 0.5% (up to 4.9%). A marked row is an approximate comparison and does not count as equal bitrate.
- `qoffset` maps to a QP change of `qoffset * 51`: −0.1 is −5, −0.3 is −15.

One encode on the B580 (adapter 0; the UHD 770 is adapter 1):

```bash
ffmpeg -init_hw_device d3d11va=dx:0 -init_hw_device qsv=hw@dx \
  -f rawvideo -s 1280x720 -r 25 -pix_fmt yuv420p -i composite.yuv \
  -vf "addroi=0:0:iw:ih/2:-0.1,format=nv12" \
  -c:v hevc_qsv -low_power 1 -b:v 1900k -maxrate 2850k -bufsize 3800k out.hevc
```

Clips:

| Clip | Content | ROI | Source CAMBI |
| --- | --- | --- | ---: |
| composite | 1280x720, 200 frames: dark gradient above, noisy test pattern below | top half | 2.69 (every 4th frame) |
| `bluesky` | pinned real-banding clip, 640x360, 48 frames | right 7/16, the sky | 0.00 (every 4th frame) |

The composite clip is generated. The gradient is made at 16 bits and dithered to 8 bits; an 8-bit gradient is already banded in the source (CAMBI 10.0) and hides what the encoder adds.

```bash
ffmpeg -f lavfi -i "gradients=s=1280x360:c0=0x101418:c1=0x2a3038:x0=0:y0=0:x1=1279:y1=359:speed=0.005:d=8:r=25:seed=1,format=rgba64le,scale=sws_dither=ed:flags=bicubic+accurate_rnd,format=yuv420p" \
  -f lavfi -i "testsrc2=s=1280x360:r=25:d=8,noise=alls=18:allf=t:all_seed=7,format=yuv420p" \
  -filter_complex "[0][1]vstack" -frames:v 200 -pix_fmt yuv420p -f rawvideo composite.yuv
```

## Results: composite

| Encoder path | `qoffset` | kbps off → on | CAMBI off → on | CAMBI change | SSIMULACRA2 change | VMAF change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| B580 (VDENC) | −0.1 | 503 → 501 | 12.68 → 12.61 | −0.5% | +0.24 | −0.71 |
| B580 (VDENC) | −0.1 | 1015 → 1016 | 12.29 → 12.33 | +0.3% | +0.13 | +0.13 |
| B580 (VDENC) | −0.1 | 1925 → 1927 | 13.14 → 11.11 | −15.5% | +0.06 | −0.13 |
| B580 (VDENC) | −0.1 | 1942 → 1939 | 13.19 → 11.24 | −14.7% | −0.09 | −0.13 |
| B580 (VDENC) | −0.1 | 2071 → 2004 † | 13.91 → 11.05 | −20.6% | +0.07 | −0.18 |
| B580 (VDENC) | −0.1 | 2165 → 2190 † | 14.07 → 10.43 | −25.9% | +0.04 | −0.15 |
| B580 (VDENC) | −0.1 | 2379 → 2381 | 15.30 → 10.37 | −32.2% | +0.35 | +0.10 |
| B580 (VDENC) | −0.3 | 503 → 501 | 12.68 → 12.68 | 0.0% | −14.17 | −7.07 |
| B580 (VDENC) | −0.3 | 1015 → 1015 | 12.29 → 11.12 | −9.6% | −11.38 | −5.24 |
| B580 (VDENC) | −0.3 | 2071 → 2065 | 13.91 → 10.57 | −24.0% | −8.25 | −4.87 |
| UHD 770 | −0.1 | 495 → 496 | 13.05 → 13.02 | −0.2% | +0.67 | +0.45 |
| UHD 770 | −0.1 | 1025 → 1029 | 12.48 → 12.98 | +4.0% | −0.47 | −0.03 |
| UHD 770 | −0.1 | 1869 → 1866 | 12.56 → 12.56 | +0.1% | −0.95 | +0.10 |
| UHD 770 | −0.1 | 1951 → 1961 † | 12.72 → 12.59 | −1.0% | −1.10 | +0.13 |
| UHD 770 | −0.1 | 2091 → 2088 | 12.43 → 12.32 | −0.9% | −1.41 | −0.04 |
| UHD 770 | −0.1 | 2202 → 2197 | 12.35 → 11.70 | −5.3% | −1.41 | +0.10 |
| UHD 770 | −0.1 | 2280 → 2270 | 12.48 → 12.36 | −0.9% | −1.27 | +0.15 |
| UHD 770 | −0.3 | 495 → 495 | 13.05 → 11.07 | −15.1% | −15.04 | −7.28 |
| UHD 770 | −0.3 | 1025 → 1023 | 12.48 → 11.16 | −10.5% | −12.23 | −7.38 |
| UHD 770 | −0.3 | 2091 → 2089 | 12.43 → 8.18 | −34.2% | −7.85 | −4.38 |
| UHD 770 (VDENC) | −0.1 | 488 → 486 | 11.80 → 11.12 | −5.8% | −0.70 | −0.21 |
| UHD 770 (VDENC) | −0.1 | 984 → 989 † | 11.94 → 11.83 | −0.9% | −1.32 | −0.79 |
| UHD 770 (VDENC) | −0.1 | 1759 → 1751 | 12.56 → 11.78 | −6.3% | −0.04 | +0.25 |
| UHD 770 (VDENC) | −0.1 | 1867 → 1863 | 12.44 → 11.93 | −4.1% | −0.66 | −0.14 |
| UHD 770 (VDENC) | −0.1 | 1940 → 1931 | 12.52 → 12.00 | −4.1% | −0.70 | +0.01 |
| UHD 770 (VDENC) | −0.1 | 2070 → 2085 † | 12.42 → 11.89 | −4.3% | −1.66 | −0.94 |
| UHD 770 (VDENC) | −0.1 | 2154 → 2136 † | 12.43 → 10.85 | −12.7% | −0.93 | −0.31 |
| UHD 770 (VDENC) | −0.3 | 488 → 488 | 11.80 → 11.09 | −6.1% | −10.25 | −5.76 |
| UHD 770 (VDENC) | −0.3 | 984 → 983 | 11.94 → 10.20 | −14.6% | −11.04 | −5.06 |
| UHD 770 (VDENC) | −0.3 | 1940 → 1944 | 12.52 → 10.21 | −18.4% | −8.37 | −3.85 |

## Results: bluesky

CAMBI is at most 0.3 in every row, so its percentages are changes of a few hundredths.

| Encoder path | `qoffset` | kbps off → on | CAMBI off → on | CAMBI change | SSIMULACRA2 change | VMAF change |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| B580 (VDENC) | −0.1 | 94 → 94 | 0.232 → 0.219 | −5.7% | −3.34 | −2.15 |
| B580 (VDENC) | −0.1 | 225 → 225 | 0.133 → 0.157 | +18.1% | −1.53 | −1.10 |
| B580 (VDENC) | −0.1 | 437 → 435 | 0.086 → 0.080 | −7.4% | −1.86 | −0.89 |
| B580 (VDENC) | −0.3 | 94 → 95 † | 0.232 → 0.295 | +27.3% | −27.22 | −20.34 |
| B580 (VDENC) | −0.3 | 225 → 214 † | 0.133 → 0.132 | −1.3% | −24.01 | −14.27 |
| B580 (VDENC) | −0.3 | 437 → 443 † | 0.086 → 0.095 | +10.1% | −15.66 | −8.00 |
| UHD 770 | −0.1 | 89 → 89 | 0.146 → 0.139 | −4.7% | −5.20 | −0.90 |
| UHD 770 | −0.1 | 190 → 192 † | 0.220 → 0.123 | −44.4% | −1.27 | −1.30 |
| UHD 770 | −0.1 | 435 → 441 † | 0.149 → 0.114 | −23.8% | −2.76 | −1.21 |
| UHD 770 | −0.3 | 89 → 90 † | 0.146 → 0.123 | −15.6% | −20.43 | −13.35 |
| UHD 770 | −0.3 | 190 → 193 † | 0.220 → 0.145 | −34.2% | −21.31 | −13.95 |
| UHD 770 | −0.3 | 435 → 437 | 0.149 → 0.091 | −39.0% | −15.06 | −7.78 |
| UHD 770 (VDENC) | −0.1 | 91 → 92 † | 0.185 → 0.194 | +4.9% | +4.89 | +2.16 |
| UHD 770 (VDENC) | −0.1 | 191 → 184 † | 0.097 → 0.097 | +0.4% | −0.75 | −0.11 |
| UHD 770 (VDENC) | −0.1 | 365 → 365 | 0.063 → 0.077 | +22.5% | −2.36 | −0.72 |
| UHD 770 (VDENC) | −0.3 | 91 → 91 | 0.185 → 0.232 | +25.4% | −26.35 | −19.12 |
| UHD 770 (VDENC) | −0.3 | 191 → 194 † | 0.097 → 0.203 | +109.2% | −22.60 | −12.93 |
| UHD 770 (VDENC) | −0.3 | 365 → 368 † | 0.063 → 0.219 | +247.9% | −17.45 | −8.05 |

## Limits

- The rectangle is placed by hand. `vf_pelorus_analyze_vulkan` was not in this build.
- The composite gain comes from one synthetic clip. No real clip with strong banding was measured.
- On the B580 without ROI, CAMBI rises with the bitrate above 2 Mbps (13.1 to 15.3). The cause is not known, and part of the gain comes from that rise.
- Dense ROI needs the Linux iHD driver on an Intel GPU and stays open in [#204](https://github.com/vidiko/pelorus/issues/204).
