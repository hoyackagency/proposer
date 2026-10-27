// The owner's chart catalog page draws every chart from a few SVG string builders; these are the same primitives as D3 builders for
// the print charts (design §5.11). Each takes a D3 parent selection, appends the element and returns it, keeping the page's option
// names (rx, op, st, sw, dash, c, a, f, rot, lh). A colour resolves through the theme: q1-q5 are the blue ramp, good / warn / serious /
// crit the status colours, s1 / s2 the two house series, ink the navy, surface white; a literal hex or rgba passes through.
// The page's hover tooltips are not ported (print has no hover), and D3 .text() already encodes what it prints.
(function () {
  const P = window.hoyackPalette;
  const r1 = v => Math.round(v * 10) / 10;
  function col(f) {
    if (f == null || /^(#|rgba|transparent|none)/.test(f)) return f;
    const q = /^q([1-5])$/.exec(f);
    if (q) return (P.ramp || [])[+q[1] - 1] || P.blue;
    if (P.status && P.status[f]) return P.status[f];
    return { s1: P.blue, s2: P.navy, ink: P.navy, surface: "#FFFFFF" }[f] || f;
  }
  function rect(parent, x, y, w, h, fill, o = {}) {
    const r = parent.append("rect").attr("x", r1(x)).attr("y", r1(y)).attr("width", r1(Math.max(0, w))).attr("height", r1(Math.max(0, h)))
      .attr("rx", o.rx ?? 3).attr("fill", col(fill));
    if (o.op != null) r.attr("fill-opacity", o.op);
    if (o.st) r.attr("stroke", col(o.st)).attr("stroke-width", o.sw || 1);
    if (o.dash) r.attr("stroke-dasharray", o.dash);
    if (o.c) r.attr("class", o.c);
    return r;
  }
  // A box styled by class (the page's B): a rect with its own class, fill and stroke options.
  function bar(parent, x, y, w, h, c, o = {}) {
    const r = rect(parent, x, y, w, h, o.f ?? "none", { rx: o.rx ?? 4, st: o.st, sw: o.sw, dash: o.dash });
    return r.attr("class", c);
  }
  function text(parent, x, y, str, o = {}) {
    const t = parent.append("text").attr("x", r1(x)).attr("y", r1(y)).attr("class", o.c || "label").text(str);
    if (o.a) t.attr("text-anchor", o.a);
    if (o.f) t.style("fill", col(o.f));
    if (o.rot) t.attr("transform", `rotate(${o.rot} ${r1(x)} ${r1(y)})`);
    return t;
  }
  function textLines(parent, x, y, lines, o = {}) {
    const t = parent.append("text").attr("x", r1(x)).attr("y", r1(y)).attr("class", o.c || "label");
    if (o.a) t.attr("text-anchor", o.a);
    if (o.f) t.style("fill", col(o.f));
    lines.forEach((l, i) => t.append("tspan").attr("x", r1(x)).attr("dy", i ? (o.lh || 13) : 0).text(l));
    return t;
  }
  function line(parent, x1, y1, x2, y2, c = "grid", o = {}) {
    const l = parent.append("line").attr("x1", r1(x1)).attr("y1", r1(y1)).attr("x2", r1(x2)).attr("y2", r1(y2)).attr("class", c)
      .attr("stroke", col(o.st) || P.axis).attr("stroke-width", o.sw || (c === "spine" ? 2 : 1));
    if (o.dash) l.attr("stroke-dasharray", o.dash);
    return l;
  }
  function circle(parent, cx, cy, r, fill, o = {}) {
    const c = parent.append("circle").attr("cx", r1(cx)).attr("cy", r1(cy)).attr("r", r).attr("fill", col(fill));
    if (o.st) c.attr("stroke", col(o.st)).attr("stroke-width", o.sw || 2);
    if (o.c) c.attr("class", o.c);
    return c;
  }
  function path(parent, d, c, o = {}) {
    const p = parent.append("path").attr("d", d).attr("class", c);
    if (o.f) p.attr("fill", col(o.f));
    if (o.st) p.attr("stroke", col(o.st)).attr("stroke-width", o.sw || 1);
    return p;
  }
  // A horizontal key: items are [name, fill, stroke?]; o.a "end" right-aligns it at x, o.gap is the space between items.
  function legend(parent, x, y, items, o = {}) {
    const g = parent.append("g").attr("class", "legend"), gap = o.gap || 14;
    let at = 0;
    items.forEach(([name, fill, st]) => {
      rect(g, at, -9, 10, 10, fill, { rx: 2, st, c: "swatch" });
      at += 14 + text(g, at + 14, 0, name, { c: "label" }).node().getComputedTextLength() + gap;
    });
    return g.attr("transform", `translate(${r1(o.a === "end" ? x - (at - gap) : x)},${r1(y)})`);
  }
  window.hoyackCatalog = {rect: rect, bar: bar, text: text, textLines: textLines, line: line, circle: circle, path: path, legend: legend,
    color: col};
})();
