<!-- markdownlint-disable MD013 MD060 -->
# ADR-0269: The `noisy` corpus set is a byte range of a raw master, cropped at native resolution

- **Status**: Accepted
- **Date**: 2026-12-29
- **Deciders**: Lusoris
- **Tags**: `bench`, `corpus`, `quality`, `licence`
- **Related**: [ADR-0228](0228-bench-corpus-categories.md), [ADR-0232](0232-bench-corpus-parked-category.md), [ADR-0223](0223-noisy-source-bench-method.md)

## Context

[ADR-0232](0232-bench-corpus-parked-category.md) parked the `noisy` category on [#413](https://github.com/VMAFx/pelorus/issues/413): no measured clip lost 30 % of its estimated noise under a temporal denoiser, and the Netflix masters were left out because each file is several gigabytes or more. Two properties of the fetch step kept those masters out of reach. It downloads whole files, and it scales every clip to 640x360, which averages sensor noise away.

A raw `.y4m` file stores its frames one after another at a fixed size, so its first 48 frames are one byte range. The host of the Netflix masters answers range requests. A second search measured such ranges ([research 0413](../research/0413-noisy-candidates.md), "Second search").

## Decision

1. The `url` column of `corpus.lock` may end in `#bytes=<first>-<last>`. `fetch-corpus.sh` then requests only that range, and the sha256 column pins the bytes of the range. A server that ignores the range fails the download.
2. The `scale` column may read `<w>x<h>+<x>+<y>`. The clip is then converted to the output format, cropped to that rectangle at native resolution, and not scaled. A rectangle outside the frame or off the chroma grid of the output format fails the extraction, because ffmpeg would otherwise move or round it without an error.
3. `noisy` is covered by `chimera-dinner`: frames 0 to 47 of `Chimera-ep02` from Netflix Open Content, cropped to 640x360 at 200,300. Its estimated noise drops by 42 % under the temporal denoiser. This ends the parked state set in ADR-0232, decision 3; the `parked #<issue>` syntax stays.
4. The licence column records `CC-BY-4.0`, from the licence text in the directory that serves the file. Another directory on the same host (`Netflix_test_conditions/`) and the Xiph collection serve Chimera scenes with a 2015 notice that says CC BY-NC-ND 4.0. The bench rule of ADR-0228 satisfies both: the clip is measured locally, and no frame, crop or encode of it is committed or published.

## Alternatives considered

| Option | Pros | Cons | Why not chosen |
| --- | --- | --- | --- |
| `Dancers` or `DinnerScene` from the Xiph collection | Drops of −54 % and −46 % on 12 frames | Copyright files state CC BY-NC-ND 4.0 | A set of equal strength exists under CC BY 4.0 |
| `FoodMarket` from the Netflix `ElFuente` directory | CC BY 4.0, daylight content | One crop of eight reached −33 %; the same crop gave +1 %, +7 %, +4 % on three other windows (tabulated in research 0413) | The pass does not repeat |
| The crop at 0,0 of the same range | Largest drop, −54 % | Almost only bare wall | Cannot show whether a denoiser removes detail |
| Request only the rows of the crop | About 0.3 GB instead of 1.7 GB | 144 requests per clip and a frame layout in the fetch script | Complexity |
| Keep the category parked | No download cost | The denoise proof on real noise stays blocked | A passing set exists |

## Consequences

- **Positive**: every category has a pinned set, so the denoise proof ([#198](https://github.com/VMAFx/pelorus/issues/198)) and the rest of ADR-0223 can run on captured noise.
- **Negative**: a cold full fetch grows from 0.7 GB to 2.4 GB. Within the default 600 s limit per attempt, this set needs about 23 Mbit/s; a slower link needs a higher `CURL_MAX_TIME`.
- **Neutral / follow-ups**: a range pin covers only uncompressed files whose frames have a fixed size. The scene is a dark interior with a slow pan, so the set says nothing about noise in daylight.

## References

- Issue: VMAFx/pelorus#413; milestone item VMAFx/pelorus#135.
- Research: [docs/research/0413-noisy-candidates.md](../research/0413-noisy-candidates.md).
- Tests: `scripts/test-fetch-corpus.py` (range, ignored range, short range, crop and refused syntax).
- Source: `req` (paraphrased, 2026-12-29, controller order `rank-dispatch-20261229-0910-pelorus`): take the next unit of the milestone "Ongoing — Proven filters"; issue #413 has the open item for a captured-noise set.
