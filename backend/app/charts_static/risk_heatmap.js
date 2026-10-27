// The catalog page's risk heat map (cHeat), reduced to the owner's 3 x 3: the zone rule tints each cell, one dot per risk.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, m = { top: 34, right: 16, bottom: 44, left: 72 };
  const fit = window.hoyackFit, svg = window.hoyackChart(s);
  const ZONE = [["good", "good", "warn"], ["good", "warn", "serious"], ["warn", "serious", "crit"]];   // [impact][likelihood]
  const cw = (s.width - m.left - m.right) / 3, ch = (s.height - m.top - m.bottom) / 3, levels = s.levels;
  for (let y = 0; y < 3; y++) for (let x = 0; x < 3; x++) {
    C.rect(svg, m.left + x * cw, m.top + (2 - y) * ch, cw, ch, P.status[ZONE[y][x]], { rx: 0, op: 0.26, st: "surface", sw: 2, c: "cell" });
  }
  levels.forEach((name, i) => {
    C.text(svg, m.left + i * cw + cw / 2, m.top + 3 * ch + 16, name, { c: "label", a: "middle" });
    C.text(svg, m.left - 8, m.top + (2 - i) * ch + ch / 2 + 3, name, { c: "label", a: "end" });
  });
  C.text(svg, m.left + 1.5 * cw, m.top + 3 * ch + 32, "Likelihood", { c: "label", a: "middle" });
  C.text(svg, 12, m.top + 1.5 * ch, "Impact", { c: "label", a: "middle", rot: -90 });
  const stacked = {};
  s.points.forEach(p => {
    const key = p.x + "," + p.y, k = stacked[key] = (stacked[key] || 0) + 1;
    const inCell = s.points.filter(q => q.x === p.x && q.y === p.y).length, step = Math.min(14, (ch - 20) / Math.max(inCell - 1, 1));
    const cx = m.left + p.x * cw + 12, cy = m.top + (2 - p.y) * ch + 14 + (k - 1) * step;
    C.circle(svg, cx, cy, 5, P.navy, { c: "risk" });
    C.text(svg, cx + 10, cy + 3, p.label, { c: "label" }).call(fit, cw - 8 - 22);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
