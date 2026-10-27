(function () {
  const P = window.hoyackPalette;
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
  // The 10 px axis labels need a 12 px line each: a chart under 160 px tall (the glance fit's) has a plot too short for four ticks.
  const yTicks = s.height < 160 ? 2 : 4;
  svg.append("g").attr("class", "grid").selectAll("line").data(y.ticks(yTicks)).join("line")
    .attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", d => y(d)).attr("y2", d => y(d));
  const xa = d3.axisBottom(x).tickSizeOuter(0);
  if (dated) xa.ticks(6).tickFormat(fmtDate); else xa.ticks(Math.min(8, Math.ceil(s.total_weeks))).tickFormat(d3.format("d"));
  svg.append("g").attr("class", "axis").attr("transform", `translate(0,${y(0)})`).call(xa).selectAll("text").attr("font-size", 10);
  svg.append("g").attr("class", "axis").attr("transform", `translate(${m.left},0)`)
    .call(d3.axisLeft(y).ticks(yTicks).tickFormat(money).tickSizeOuter(0)).selectAll("text").attr("font-size", 10);
  svg.append("text").attr("class", "label").attr("x", (m.left + s.width - m.right) / 2).attr("y", s.height - 14)
    .attr("text-anchor", "middle").text(dated ? "Invoice date" : "Weeks from kickoff");
  svg.append("line").attr("class", "total").attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", y(s.total)).attr("y2", y(s.total))
    .attr("stroke", P.navy).attr("stroke-width", 1.5).attr("stroke-dasharray", "4 3");
  svg.append("text").attr("class", "label").attr("x", m.left + 4).attr("y", y(s.total) - 5).text("Total " + money(s.total));
  // Step line: the running total jumps at each invoice and holds until the next.
  const steps = [{ x: first, v: 0 }].concat(pts.map(p => ({ x: at(p), v: p.cumulative })));
  steps.push({ x: lastX, v: s.total });
  svg.append("path").attr("class", "steps").attr("fill", "none").attr("stroke", P.blue).attr("stroke-width", 2)
    .attr("d", d3.line().x(d => x(d.x)).y(d => y(d.v)).curve(d3.curveStepAfter)(steps));
  // Label placement: every amount takes the first candidate position whose box clears the step segments, the dashed total
  // line, the "Total" label, the dots and the labels already placed. Boxes are emitted as data-bbox (x0,y0,x1,y1).
  const rect = (x0, y0, x1, y1) => ({ x0: Math.min(x0, x1), y0: Math.min(y0, y1), x1: Math.max(x0, x1), y1: Math.max(y0, y1) });
  const hit = (a, b) => a.x0 < b.x1 && b.x0 < a.x1 && a.y0 < b.y1 && b.y0 < a.y1;
  const pad = 2, obstacles = [rect(m.left, y(s.total) - 1.5, s.width - m.right, y(s.total) + 1.5),
    rect(m.left + 4, y(s.total) - 15, m.left + 4 + 70, y(s.total) - 3)];
  steps.forEach((d, i) => {
    const n = steps[i + 1];
    if (!n) return;
    obstacles.push(rect(x(d.x), y(d.v) - 1 - pad, x(n.x), y(d.v) + 1 + pad));      // horizontal run
    obstacles.push(rect(x(n.x) - 1 - pad, y(d.v), x(n.x) + 1 + pad, y(n.v)));      // vertical jump
  });
  pts.forEach(p => obstacles.push(rect(x(at(p)) - 5, y(p.cumulative) - 5, x(at(p)) + 5, y(p.cumulative) + 5)));
  const inside = r => r.x0 >= 0 && r.x1 <= s.width && r.y0 >= m.top - 14 && r.y1 <= y(0) - 2;
  pts.forEach((p, i) => {
    const cx = x(at(p)), cy = y(p.cumulative), last = i === pts.length - 1;
    svg.append("circle").attr("class", "point").attr("cx", cx).attr("cy", cy).attr("r", 3.5).attr("fill", P.blue);
    const t = svg.append("text").attr("class", "label amount").text(money(p.amount)), w = t.node().getComputedTextLength();
    const aboveRight = [cx + 7, cy - 7, "start"], aboveLeft = [cx - 7, cy - 7, "end"], belowRight = [cx + 7, cy + 16, "start"],
      belowLeft = [cx - 7, cy + 16, "end"], left = [cx - 8, cy + 4, "end"], right = [cx + 8, cy + 4, "start"];
    const order = last ? [aboveLeft, left, belowLeft, aboveRight] : [aboveRight, left, belowRight, aboveLeft, belowLeft, right];
    const boxOf = ([lx, ly, anchor]) => anchor === "end" ? rect(lx - w, ly - 9, lx, ly + 2) : rect(lx, ly - 9, lx + w, ly + 2);
    const pick = order.find(c => inside(boxOf(c)) && !obstacles.some(o => hit(boxOf(c), o))) || order[0];
    const box = boxOf(pick);
    t.attr("x", pick[0]).attr("y", pick[1]).attr("text-anchor", pick[2])
      .attr("data-bbox", [box.x0, box.y0, box.x1, box.y1].map(v => v.toFixed(1)).join(","));
    obstacles.push(box);
  });
  svg.append("text").attr("class", "source").attr("x", s.width - 16).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
