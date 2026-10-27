// The catalog page's milestone timeline (cMilestone): a spine in weeks with one dot per milestone at its estimated completion week.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog;
  const s = window.CHART_SPEC, fit = window.hoyackFit, svg = window.hoyackChart(s);
  const x0 = 40, x1 = s.width - 40, y = 72, last = s.points.length - 1;
  const xs = d3.scaleLinear().domain([0, s.weeks]).range([x0, x1]);
  C.line(svg, x0, y, x1, y, "spine");
  for (let wk = 0; wk <= s.weeks; wk += 4) {
    C.line(svg, xs(wk), y - 5, xs(wk), y + 5, "axis");
    C.text(svg, xs(wk), s.height - 20, "W" + wk, { c: "label", a: "middle" });
  }
  s.points.forEach((p, i) => {
    const x = xs(p.week), anchor = i === 0 ? "start" : i === last ? "end" : "middle", ax = i === 0 ? x - 8 : i === last ? x + 8 : x;
    const gap = Math.min(i ? x - xs(s.points[i - 1].week) : 1e9, i < last ? xs(s.points[i + 1].week) - x : 1e9);
    C.circle(svg, x, y, p.key ? 9 : 7, p.key ? P.navy : P.blue, { st: "surface", sw: 3, c: "milestone" });
    C.text(svg, ax, y - 20, "W" + Math.round(p.week), { c: "label", a: anchor });
    C.text(svg, ax, y + 30, p.label, { c: "label", a: anchor }).call(fit, Math.max(60, Math.min(gap - 6, 150)));
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4).attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
