// The expanding cone: how far the running total of hours could end up above or below what we expect, milestone by milestone.
// Every width is a figure from the spec; nothing here widens or smooths the band.
(function () {
  const P = window.hoyackPalette, fit = window.hoyackFit, s = window.CHART_SPEC, notes = s.notes, INK = "#374151";
  const svg = window.hoyackChart(s), m = { top: 40 + 14 * notes.length, right: 122, left: 52 };
  const guide = s.basis === "whole" || s.basis === "published";   // one range for the whole job: only its end is a known figure
  const round = s.steps[s.steps.length - 1].likely >= 20 ? d3.format(",.0f") : d3.format(",.1~f"), whole = v => +round(v).replace(/,/g, "");
  const steps = s.steps.map(d => ({ ...d, up: d.high - d.likely, down: d.likely - d.low }));
  const last = steps[steps.length - 1], n = steps.length, right = s.width - m.right;
  const list = s.names === "list", rows = Math.ceil(n / 2), under = Math.max(...steps.map(d => (d.lines || [""]).length));
  const bottom = s.height - 24 - (list ? 26 + rows * 15 : 14 + under * 13 + (s.weeks ? 13 : 0));

  // Along the bottom: weeks when the plan has them, otherwise even steps in milestone order.
  const x = d3.scaleLinear().domain([0, s.weeks ? last.week : n]).range([m.left, right]);
  steps.forEach((d, i) => { d.x = x(s.weeks ? d.week : i + 1); });
  // Up and down: hours above or below what we expect. A job that is nearly certain stays a thin cone.
  const y = d3.scaleLinear().domain([-Math.max(last.down * 1.12, last.likely * 0.3), Math.max(last.up * 1.08, last.likely * 0.5)]).range([bottom - 6, m.top]);
  const text = (g, at, line, cls = "label") => g.append("text").attr("class", cls).attr("x", at[0]).attr("y", at[1]).style("font-size", "11px").style("fill", INK).text(line);

  const ticks = y.ticks(5), quiet = svg.append("g").attr("class", "grid"), axis = svg.append("g").attr("class", "axis");
  quiet.selectAll("line").data(ticks.filter(d => d)).join("line").attr("x1", m.left).attr("x2", right).attr("y1", d => y(d)).attr("y2", d => y(d)).attr("stroke-dasharray", "1 3");
  ticks.filter(d => d).forEach(d => text(axis, [m.left - 8, y(d) + 4], (d > 0 ? "+" : "−") + d3.format(",")(Math.abs(d))).attr("text-anchor", "end"));
  axis.append("line").attr("x1", m.left).attr("x2", right).attr("y1", bottom).attr("y2", bottom);

  // The band starts at a point: at the start no hours are spent, so none can be over or under.
  const pts = [{ x: m.left, up: 0, down: 0 }].concat(steps);
  svg.append("path").datum(pts).attr("class", "band").attr("fill", d3.interpolateRgb("#ffffff", P.blue)(0.32))
    .attr("d", d3.area().x(d => d.x).y0(d => y(-d.down)).y1(d => y(d.up)));
  [d => d.up, d => -d.down].forEach(v => svg.append("path").datum(pts).attr("class", "edge").attr("fill", "none").attr("stroke", P.blue)
    .attr("stroke-width", 1.5).attr("stroke-dasharray", guide ? "5 3" : null).attr("d", d3.line().x(d => d.x).y(d => y(v(d)))));
  // An upright where the range is a figure of its own; with one range for the whole job, only at the end.
  svg.append("g").attr("class", "uprights").selectAll("line").data(guide ? [last] : steps).join("line").attr("x1", d => d.x).attr("x2", d => d.x)
    .attr("y1", d => y(d.up)).attr("y2", d => y(-d.down)).attr("stroke", P.blue).attr("stroke-width", d => d === last ? 2.5 : 1);
  svg.append("line").attr("class", "middle").attr("x1", m.left).attr("x2", right).attr("y1", y(0)).attr("y2", y(0)).attr("stroke", P.navy).attr("stroke-width", 2);
  svg.append("g").selectAll("circle").data(pts).join("circle").attr("cx", d => d.x).attr("cy", y(0)).attr("r", 4).attr("fill", P.navy)
    .attr("stroke", "#ffffff").attr("stroke-width", 1.5);

  // Milestones: names under the axis when they fit (the server decides), otherwise numbers there and the names listed below.
  const tick = at => axis.append("line").attr("x1", at).attr("x2", at).attr("y1", bottom).attr("y2", bottom + 5);
  const week = d => "week " + Math.ceil(d.week - 1e-9);
  tick(m.left); text(axis, [m.left + (list ? 2 : 0), bottom + 17], "Start").attr("text-anchor", list ? "end" : "middle");
  steps.forEach(d => tick(d.x));
  if (!list) steps.forEach(d => [...d.lines, ...(s.weeks ? [week(d)] : [])].forEach((line, i) =>
    text(axis, [d.x, bottom + 17 + i * 13], line).attr("text-anchor", "middle")));
  else {
    const groups = [];   // numbers closer than 12 px share one label, such as "3, 4"
    steps.forEach((d, i) => { const g = groups[groups.length - 1]; if (g && d.x - g.to < 12) { g.to = d.x; g.names.push(i + 1); } else groups.push({ from: d.x, to: d.x, names: [i + 1] }); });
    groups.forEach(g => text(axis, [Math.max((g.from + g.to) / 2, m.left + 5 + 5 * g.names.length), bottom + 17], g.names.join(", ")).attr("text-anchor", "middle").style("font-weight", 700));
    steps.forEach((d, i) => {
      const at = [i < rows ? 0 : s.width / 2 + 6, bottom + 40 + (i % rows) * 15];
      text(svg, at, i + 1 + "").style("font-weight", 700);
      const name = text(svg, [at[0] + 18, at[1]], d.label).call(fit, s.width / 2 - 28 - (s.weeks ? 50 : 0));
      if (s.weeks) name.text(name.text() + ", " + week(d));   // a long name is cut, its week never
    });
  }

  // Figures at the end, pushed apart when they would touch. They are taken from the rounded totals, so they add up by hand.
  const mid = whole(last.likely), tags = [[last.up, round(whole(last.high) - mid) + " h", "more"], [0, round(mid) + " h", s.middle], [-last.down, round(mid - whole(last.low)) + " h", "less"]]
    .map(d => ({ at: y(d[0]), y: y(d[0]), value: d[1], word: d[2] }));
  tags[0].y = Math.min(tags[0].y, tags[1].y - 16); tags[2].y = Math.max(tags[2].y, tags[1].y + 16);
  tags.forEach(t => {
    if (Math.abs(t.y - t.at) > 2) svg.append("line").attr("x1", right + 5).attr("x2", right + 11).attr("y1", t.at).attr("y2", t.y).attr("stroke", INK).attr("stroke-width", 0.75);
    const v = text(svg, [right + 13, t.y + 4], t.value).style("font-size", "12px").style("font-weight", 700).style("fill", P.ink);
    text(svg, [right + 13 + v.node().getComputedTextLength() + 4, t.y + 4], t.word).style("font-size", "12px");
  });

  // What the picture must say even when it is copied without its caption: under the title, where nothing can cross it.
  notes.forEach((line, i) => text(svg, [0, 31 + i * 14], line).attr("class", "label note"));
  text(svg, [s.width, s.height - 5], s.source, "source").attr("text-anchor", "end").style("font-size", "10px");
  document.body.dataset.ready = "1";
})();
