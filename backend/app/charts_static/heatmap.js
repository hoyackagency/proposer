(function () {
  const s = window.CHART_SPEC, m = { top: 34, right: 12, bottom: 22, left: 210 };
  const svg = d3.select("#chart").append("svg").attr("xmlns", "http://www.w3.org/2000/svg")
    .attr("width", s.width).attr("height", s.height).attr("viewBox", `0 0 ${s.width} ${s.height}`)
    .attr("font-family", "Arial, 'Liberation Sans', Helvetica, sans-serif");
  svg.append("title").text(s.title); svg.append("desc").text(s.alt);
  svg.append("text").attr("class", "title").attr("x", 0).attr("y", 14).text(s.title);
  const w = s.width - m.left - m.right, rowH = 34;
  const x = d3.scaleBand().domain(d3.range(s.months.length)).range([m.left, m.left + w]).padding(0.04);
  const color = d3.scaleLinear().domain([0, 1]).range(["#EEF1FE", "#4463F4"]);
  const g = svg.append("g");
  s.rows.forEach((row, i) => {
    const y = m.top + i * rowH;
    const lab = g.append("text").attr("class", "label").attr("x", 0).attr("y", y + rowH / 2 + 3).text(`${row.label} · ${row.price}`);
    if (lab.node().getComputedTextLength() > m.left - 8) {  // too wide for one line: team on top, price below
      lab.text(null).attr("y", y + rowH / 2 - 2);
      lab.append("tspan").attr("x", 0).text(row.label);
      lab.append("tspan").attr("x", 0).attr("dy", 12).text(row.price);
    }
    row.cells.forEach((v, j) => {
      g.append("rect").attr("class", "cell").attr("x", x(j)).attr("y", y + 2).attr("width", x.bandwidth())
        .attr("height", rowH - 4).attr("fill", color(v));
      if (x.bandwidth() >= 28) g.append("text").attr("class", "pct").attr("x", x(j) + x.bandwidth() / 2)
        .attr("y", y + rowH / 2 + 3).attr("text-anchor", "middle").attr("fill", v > 0.55 ? "#ffffff" : "#111827")
        .text(`${Math.round(v * 100)}%`);
    });
    if (row.offer) g.append("rect").attr("x", m.left - 2).attr("y", y + 1).attr("width", w + 4).attr("height", rowH - 2)
      .attr("fill", "none").attr("stroke", "#111827").attr("stroke-width", 2);
  });
  const axisY = m.top + s.rows.length * rowH + 12;
  const step = Math.max(Math.ceil(s.months.length / 12), Math.ceil(52 / x.step()));  // "Mmm YYYY" needs ~50 px
  s.months.forEach((mo, j) => { if (j % step === 0) svg.append("text").attr("class", "label")
    .attr("x", x(j) + x.bandwidth() / 2).attr("y", axisY).attr("text-anchor", "middle").text(mo.label); });
  if (s.target_index !== null && s.target_index !== undefined) svg.append("line").attr("x1", x(s.target_index) + x.bandwidth())
    .attr("x2", x(s.target_index) + x.bandwidth()).attr("y1", m.top - 4).attr("y2", axisY - 10).attr("stroke", "#111827")
    .attr("stroke-dasharray", "4 3");
  if (s.target_index !== null && s.target_index !== undefined) svg.append("text").attr("class", "label")
    .attr("x", Math.min(x(s.target_index) + x.bandwidth(), s.width - m.right - 16)).attr("y", m.top - 7)
    .attr("text-anchor", "middle").text("Target");
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
