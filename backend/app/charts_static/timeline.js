(function () {
  const s = window.CHART_SPEC, m = { top: 34, right: 16, bottom: 36, left: 200 }, rowH = 30;
  const parse = d3.utcParse("%Y-%m-%d"), fmt = d3.utcFormat("%b %Y");
  const svg = d3.select("#chart").append("svg").attr("xmlns", "http://www.w3.org/2000/svg")
    .attr("width", s.width).attr("height", s.height).attr("viewBox", `0 0 ${s.width} ${s.height}`)
    .attr("font-family", "Arial, 'Liberation Sans', Helvetica, sans-serif");
  svg.append("title").text(s.title); svg.append("desc").text(s.alt);
  svg.append("text").attr("class", "title").attr("x", 0).attr("y", 14).text(s.title);
  const start = parse(s.start), final = parse(s.final), target = s.target ? parse(s.target) : null;
  const last = d3.max([final, target].concat(s.bars.map(b => parse(b.end))).filter(Boolean));
  const x = d3.scaleUtc().domain([start, last]).range([m.left, s.width - m.right]);
  const plotBottom = m.top + s.bars.length * rowH;
  const months = d3.utcMonth.range(d3.utcMonth.ceil(start), last);
  const every = Math.max(1, Math.ceil(months.length / 7));
  const ticks = months.length ? months.filter((_, i) => i % every === 0) : [start];
  const axis = svg.append("g").attr("class", "axis").attr("transform", `translate(0,${plotBottom + 4})`)
    .call(d3.axisBottom(x).tickValues(ticks).tickFormat(fmt).tickSizeOuter(0));
  axis.selectAll("text").attr("font-size", 10);
  svg.append("g").attr("class", "grid").selectAll("line").data(ticks).join("line")
    .attr("x1", d => x(d)).attr("x2", d => x(d)).attr("y1", m.top).attr("y2", plotBottom);
  s.bars.forEach((b, i) => {
    const y = m.top + i * rowH, x0 = x(parse(b.begin)), x1 = x(parse(b.end));
    svg.append("text").attr("class", "label").attr("x", m.left - 8).attr("y", y + rowH / 2 + 3)
      .attr("text-anchor", "end").text(b.label.length > 34 ? b.label.slice(0, 33) + "…" : b.label);
    svg.append("rect").attr("class", "bar").attr("x", x0).attr("y", y + 6).attr("width", Math.max(2, x1 - x0))
      .attr("height", rowH - 12).attr("rx", 2).attr("fill", "#4463F4");
  });
  const marks = [{ date: final, label: "Completion", dashed: false }];
  if (target) marks.push({ date: target, label: "Target", dashed: true });
  marks.sort((a, b) => b.date - a.date);  // latest first; earlier labels shift left to avoid overlap
  let limit = s.width - m.right;
  marks.forEach(mk => {
    const lx = x(mk.date);
    svg.append("line").attr("x1", lx).attr("x2", lx).attr("y1", m.top - 6).attr("y2", plotBottom)
      .attr("stroke", "#111827").attr("stroke-width", 1.5).attr("stroke-dasharray", mk.dashed ? "4 3" : null);
    // Each label carries a sample of its line, so it stays readable when shifted left to clear the other label.
    const g = svg.append("g").attr("class", "marker-label");
    const t = g.append("text").attr("class", "label").attr("x", 18).attr("y", m.top - 9).text(mk.label);
    g.append("line").attr("x1", 0).attr("x2", 14).attr("y1", m.top - 12.5).attr("y2", m.top - 12.5)
      .attr("stroke", "#111827").attr("stroke-width", 1.5).attr("stroke-dasharray", mk.dashed ? "3 2" : null);
    const width = 18 + t.node().getComputedTextLength();
    const right = Math.max(m.left + width, Math.min(lx - 4, limit));
    g.attr("transform", `translate(${right - width},0)`);
    limit = right - width - 10;
  });
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
