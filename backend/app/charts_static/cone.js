(function () {
  const s = window.CHART_SPEC, m = { top: 34, right: 24, bottom: 52, left: 52 };
  const parse = d3.utcParse("%Y-%m-%d"), fmt = d3.utcFormat("%b %Y"), num = d3.format(",.0f");
  const svg = d3.select("#chart").append("svg").attr("xmlns", "http://www.w3.org/2000/svg")
    .attr("width", s.width).attr("height", s.height).attr("viewBox", `0 0 ${s.width} ${s.height}`)
    .attr("font-family", "Arial, 'Liberation Sans', Helvetica, sans-serif");
  svg.append("title").text(s.title); svg.append("desc").text(s.alt);
  svg.append("text").attr("class", "title").attr("x", 0).attr("y", 14).text(s.title);
  const pts = s.points.map(p => ({ p: p.p, h: +p.hours, y: p.p / 100, date: p.date, marked: p.marked }));
  const lo = pts[0].h, hi = pts[pts.length - 1].h, pad = (hi - lo) * 0.08;
  const x = d3.scaleLinear().domain([Math.max(0, lo - pad), hi + pad]).range([m.left, s.width - m.right]);
  const y = d3.scaleLinear().domain([0, 1]).range([s.height - m.bottom, m.top]);
  svg.append("g").attr("class", "grid").selectAll("line").data([0.25, 0.5, 0.75, 1]).join("line")
    .attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", d => y(d)).attr("y2", d => y(d));
  const p10 = pts.find(p => p.p === 10), p90 = pts.find(p => p.p === 90);
  svg.append("rect").attr("class", "band").attr("x", x(p10.h)).attr("y", m.top).attr("width", x(p90.h) - x(p10.h))
    .attr("height", y(0) - m.top).attr("fill", "#EEF1FE");
  svg.append("text").attr("class", "label").attr("x", x(p10.h) + 6).attr("y", m.top + 12)
    .attr("text-anchor", "start").style("fill", "#6B7280").text("Likely range (10%–90%)");
  const ax = svg.append("g").attr("class", "axis").attr("transform", `translate(0,${y(0)})`)
    .call(d3.axisBottom(x).ticks(6).tickFormat(num).tickSizeOuter(0));
  ax.selectAll("text").attr("font-size", 10);
  const ay = svg.append("g").attr("class", "axis").attr("transform", `translate(${m.left},0)`)
    .call(d3.axisLeft(y).ticks(4).tickFormat(d3.format(".0%")).tickSizeOuter(0));
  ay.selectAll("text").attr("font-size", 10);
  svg.append("text").attr("class", "label").attr("x", (m.left + s.width - m.right) / 2).attr("y", s.height - 20)
    .attr("text-anchor", "middle").text("Total effort (hours)");
  svg.append("text").attr("class", "label").attr("transform", `translate(12,${(m.top + y(0)) / 2}) rotate(-90)`)
    .attr("text-anchor", "middle").text("Chance of finishing");
  svg.append("path").datum(pts).attr("fill", "none").attr("stroke", "#4463F4").attr("stroke-width", 2)
    .attr("d", d3.line().x(d => x(d.h)).y(d => y(d.y)).curve(d3.curveMonotoneX));
  const names = { 50: "50%", 70: "70% (priced)", 80: "80%" };
  pts.filter(p => p.marked).forEach(p => {
    const priced = p.p === s.priced;
    svg.append("line").attr("x1", x(p.h)).attr("x2", x(p.h)).attr("y1", y(p.y)).attr("y2", y(0))
      .attr("stroke", priced ? "#111827" : "#D1D5DB").attr("stroke-dasharray", "3 3");
    svg.append("circle").attr("class", "marker").attr("cx", x(p.h)).attr("cy", y(p.y)).attr("r", priced ? 5 : 4)
      .attr("fill", priced ? "#111827" : "#4463F4").attr("stroke", "#ffffff").attr("stroke-width", 1.5);
    svg.append("text").attr("class", "label").attr("x", x(p.h) - 8).attr("y", y(p.y) + 4).attr("text-anchor", "end")
      .attr("font-weight", priced ? 700 : null).text(`${names[p.p] || p.p + "%"} · ${fmt(parse(p.date))}`);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
