// Copyright 2026 Lusoris
// SPDX-License-Identifier: EUPL-1.2

import assert from "node:assert/strict";
import { chromium } from "playwright-core";

const site = process.env.PAGES_SITE_URL;
const guide = site === undefined
  ? new URL("../../../build-docs/site/usage/ffmpeg/index.html", import.meta.url)
  : new URL("usage/ffmpeg/", new URL(site.endsWith("/") ? site : site + "/"));
if (site !== undefined) assert.equal(guide.protocol, "https:");

function measureGuide() {
  const hardware = document.querySelector("#hardware-status-of-the-recipes");
  const article = hardware.closest("article");
  const intro = hardware.nextElementSibling;
  const results = [...article.querySelectorAll("#verified-hardware + ul > li")];
  // Instant navigation expands fragment links into absolute URLs.
  const target = new URL("#frames-the-filters-keep--extra_hw_frames", location.href);
  const links = document.querySelectorAll(".md-sidebar--secondary a[href]");
  const anchor = [...links].find((link) => link.href === target.href);
  if (!anchor) throw new Error("Missing same-page frame option link");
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
      if (site === undefined) await page.route(/^https?:/, (route) => route.abort());
      const response = await page.goto(guide.href, { timeout: 30000 });
      if (site !== undefined) {
        assert.equal(response?.status(), 200);
        assert.equal(page.url(), guide.href);
      }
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
