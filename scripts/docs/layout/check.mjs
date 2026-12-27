// Copyright 2026 Lusoris
// SPDX-License-Identifier: EUPL-1.2

import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const guide = new URL("../../../build-docs/site/usage/ffmpeg/index.html", import.meta.url);

function measureGuide() {
  const hardware = document.querySelector("#hardware-status-of-the-recipes");
  const article = hardware.closest("article");
  const intro = hardware.nextElementSibling;
  const results = [...article.querySelectorAll("#verified-hardware + ul > li")];
  const anchor = document.querySelector(
    '.md-sidebar--secondary a[href="#frames-the-filters-keep--extra_hw_frames"]',
  );
  const option = "-extra_hw_frames";
  const label = anchor.querySelector(".md-ellipsis");
  const node = [...label.childNodes].find((item) => item.textContent.includes(option));
  const start = node.textContent.indexOf(option);
  const range = new Range();
  range.setStart(node, start);
  range.setEnd(node, start + option.length);
  const lines = new Set([...range.getClientRects()].map((rect) => rect.top));
  return {
    longestParagraph: Math.max(...[...article.querySelectorAll(":scope > p")].map(
      (element) => element.innerText.trim().length,
    )),
    overflow: document.documentElement.scrollWidth - innerWidth,
    introRatio: intro.clientWidth / article.clientWidth,
    visibleResults: results.filter((item) =>
      item.clientWidth > 0 && item.scrollWidth <= item.clientWidth + 1 &&
      item.getBoundingClientRect().right <= innerWidth,
    ).length,
    hasTarget: Boolean(document.getElementById(anchor.hash.slice(1))),
    optionLines: label.clientWidth ? lines.size : null,
  };
}

const browser = await chromium.launch({ executablePath: process.env.CHROME, timeout: 30000 });
try {
  for (const width of [320, 390, 1280, 1440, 1584, 1920]) {
    const page = await browser.newPage({ viewport: { width, height: 1010 } });
    try {
      await page.route(/^https?:/, (route) => route.abort());
      await page.goto(guide.href, { timeout: 15000 });
      await page.evaluate(async () => { await document.fonts.ready; });
      const result = await page.evaluate(measureGuide);
      console.log(width, result);
      assert.ok(result.longestParagraph <= 550, "split long guide paragraphs at a change of topic");
      assert.equal(result.overflow, 0, "page needs horizontal scrolling");
      assert.equal(result.visibleResults, 3, "GPU results missing or clipped");
      assert.ok(result.hasTarget, "frame option link is broken");
      if (width >= 1280) {
        assert.equal(result.optionLines, 1, "frame option is split or hidden");
        assert.ok(result.introRatio >= 0.85, "guide prose leaves a wide gutter");
      }
    } finally {
      await page.close();
    }
  }
} finally {
  await browser.close();
}
