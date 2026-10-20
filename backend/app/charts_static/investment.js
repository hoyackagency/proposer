(function () {
  const s = window.CHART_SPEC, m = { top: 40, right: 36, bottom: 56, left: 64 };
  const svg = window.hoyackChart(s), parse = d3.utcParse("%Y-%m-%d"), fmtDate = d3.utcFormat("%b %Y");
  const dated = s.axis === "dates";
  const money = v => v >= 1e6 ? "$" + +(v / 1e6).toFixed(2) + "M" : v >= 1e4 ? "$" + Math.round(v / 1e3) + "k"
    : v >= 1e3 ? "$" + +(v / 1e3).toFixed(1) + "k" : "$" + Math.round(v);
  const at = p => dated ? parse(p.date) : p.week;
  const pts = s.points, first = dated ? parse(s.start) : 0;
  const lastX = dated ? d3.max(pts.map(at)) : Math.max(s.total_weeks, d3.max(pts.map(at)));
  const x = (dated ? d3.scaleUtc() : d3.scaleLinear()).domain([first, lastX]).range([m.left, s.width - m.right]);
  const y = d3.scaleLinear().domain([0, s.total]).nice().range([s.height - m.bottom, m.top]);
  svg.append("g").attr("class", "grid").selectAll("line").data(y.ticks(4)).join("line")
    .attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", d => y(d)).attr("y2", d => y(d));
  const xa = d3.axisBottom(x).tickSizeOuter(0);
  if (dated) xa.ticks(6).tickFormat(fmtDate); else xa.ticks(Math.min(8, Math.ceil(s.total_weeks))).tickFormat(d3.format("d"));
  svg.append("g").attr("class", "axis").attr("transform", `translate(0,${y(0)})`).call(xa).selectAll("text").attr("font-size", 10);
  svg.append("g").attr("class", "axis").attr("transform", `translate(${m.left},0)`)
    .call(d3.axisLeft(y).ticks(4).tickFormat(money).tickSizeOuter(0)).selectAll("text").attr("font-size", 10);
  svg.append("text").attr("class", "label").attr("x", (m.left + s.width - m.right) / 2).attr("y", s.height - 14)
    .attr("text-anchor", "middle").text(dated ? "Invoice date" : "Weeks from kickoff");
  svg.append("line").attr("class", "total").attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", y(s.total)).attr("y2", y(s.total))
    .attr("stroke", "#111827").attr("stroke-width", 1.5).attr("stroke-dasharray", "4 3");
  svg.append("text").attr("class", "label").attr("x", m.left + 4).attr("y", y(s.total) - 5).text("Total " + money(s.total));
  // Step line: the running total jumps at each invoice and holds until the next.
  const steps = [{ x: first, v: 0 }].concat(pts.map(p => ({ x: at(p), v: p.cumulative })));
  steps.push({ x: lastX, v: s.total });
  svg.append("path").attr("class", "steps").attr("fill", "none").attr("stroke", "#4463F4").attr("stroke-width", 2)
    .attr("d", d3.line().x(d => x(d.x)).y(d => y(d.v)).curve(d3.curveStepAfter)(steps));
  pts.forEach((p, i) => {
    const cx = x(at(p)), cy = y(p.cumulative), next = pts[i + 1];
    svg.append("circle").attr("class", "point").attr("cx", cx).attr("cy", cy).attr("r", 3.5).attr("fill", "#4463F4");
    // Each amount sits beside its dot, clear of the steps: left of a dot whose next invoice falls on the same date,
    // under the line's right end for the last one, and above-right otherwise (below-right when the dashed total line is just above).
    const stacked = next && Math.abs(x(at(next)) - cx) < 3, rightEdge = cx > s.width - m.right - 30;
    const [lx, ly, anchor] = stacked ? [cx - 7, cy + 4, "end"] : rightEdge ? [cx - 6, cy + 16, "end"] : [cx + 7, cy - y(s.total) < 22 && cy > y(s.total) ? cy + 16 : cy - 7, "start"];
    svg.append("text").attr("class", "label").attr("x", lx).attr("y", ly).attr("text-anchor", anchor).text(money(p.amount));
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
