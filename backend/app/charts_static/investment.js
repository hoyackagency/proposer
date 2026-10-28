// The catalog's payment schedule: amounts, fee shares and due triggers from the Pricing table.
(function () {
  const P = window.hoyackPalette, C = window.hoyackCatalog, fit = window.hoyackFit;
  const s = window.CHART_SPEC, svg = window.hoyackChart(s), m = { top: 40, right: 16, bottom: 44, left: 64 };
  const pts = s.points;
  const money = v => v >= 1e6 ? "$" + Math.round(v / 1e4) / 100 + "M"
    : v >= 1e3 ? "$" + Math.round(v / 100) / 10 + "k" : "$" + Math.round(v);
  const x = d3.scaleBand().domain(pts.map((_, i) => i)).range([m.left, s.width - m.right]).padding(0.3);
  const y = d3.scaleLinear().domain([0, d3.max(pts, p => p.amount)]).nice().range([s.height - m.bottom, m.top + 14]);
  const yTicks = s.height < 160 ? 2 : 4;
  svg.append("g").attr("class", "grid").selectAll("line").data(y.ticks(yTicks)).join("line")
    .attr("x1", m.left).attr("x2", s.width - m.right).attr("y1", d => y(d)).attr("y2", d => y(d));
  svg.append("g").attr("class", "axis").attr("transform", `translate(${m.left},0)`)
    .call(d3.axisLeft(y).ticks(yTicks).tickFormat(money).tickSizeOuter(0)).selectAll("text").attr("font-size", 10);
  const boxes = [], hit = (a, b) => a[0] < b[2] && b[0] < a[2] && a[1] < b[3] && b[1] < a[3];
  const boxOf = t => {
    const b = t.node().getBBox();
    return [b.x, b.y, b.x + b.width, b.y + b.height];
  };
  const record = (t, box) => { t.attr("data-bbox", box.map(v => v.toFixed(1)).join(",")); boxes.push(box); };
  const total = svg.append("text").attr("class", "label total").attr("text-anchor", "end")
    .attr("x", s.width - m.right).attr("y", m.top - 8).text("Total " + s.total_label);
  // Measure the full table string; it must never be abbreviated or fitted away.
  const totalBox = boxOf(total);
  totalBox[0] = s.width - m.right - total.node().getComputedTextLength();
  record(total, totalBox);
  pts.forEach((p, i) => {
    const cx = x(i) + x.bandwidth() / 2;
    C.rect(svg, x(i), y(p.amount), x.bandwidth(), y(0) - y(p.amount),
      s.holdback && i === pts.length - 1 ? P.series[1] : P.series[0], { rx: 2, c: "bar" });
    let ly = y(p.amount) - 5;
    const t = svg.append("text").attr("class", "label amount").attr("text-anchor", "middle").attr("x", cx).attr("y", ly);
    t.append("tspan").text(p.amount_label);
    const percent = t.append("tspan").text(" · " + p.share + "%");
    if (t.node().getComputedTextLength() > x.step() - 4) {
      percent.attr("x", cx).attr("dy", 12).text(p.share + "%");
      ly -= 12;
      t.attr("y", ly);
    }
    let box = boxOf(t);
    // Edge bands may carry wider exact money strings than the band itself.
    const shift = Math.max(0, -box[0]) - Math.max(0, box[2] - s.width);
    if (shift) {
      t.attr("x", cx + shift);
      if (percent.attr("x") !== null) percent.attr("x", cx + shift);
      box = boxOf(t);
    }
    while (boxes.some(b => hit(box, b))) {
      const height = box[3] - box[1];
      if (box[1] - height < 18) {
        // A two-line large final payment can meet the total. Move beside it rather than above the SVG/title.
        const width = box[2] - box[0];
        const sides = boxes.flatMap(b => [b[0] - width - 2, b[2] + 2]);
        const left = sides.find(l => l >= 0 && l + width <= s.width &&
          !boxes.some(b => hit([l, box[1], l + width, box[3]], b)));
        if (left === undefined) throw new Error("Payment labels do not fit");
        const dx = left - box[0];
        t.attr("x", +t.attr("x") + dx);
        if (percent.attr("x") !== null) percent.attr("x", +percent.attr("x") + dx);
      } else {
        ly -= height;
        t.attr("y", ly);
      }
      box = boxOf(t);
    }
    record(t, box);
    [p.when_label, p.trigger].forEach((label, line) => {
      svg.append("text").attr("class", "label").attr("x", cx).attr("y", y(0) + 12 + line * 12)
        .attr("text-anchor", "middle").text(label).call(fit, x.step() - 4);
    });
  });
  svg.append("text").attr("class", "source").attr("x", s.width - m.right).attr("y", s.height - 4)
    .attr("text-anchor", "end").text(s.source);
  document.body.dataset.ready = "1";
})();
