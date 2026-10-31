(function () {
  const s = window.CHART_SPEC, p = window.hoyackPalette;
  const svg = window.hoyackChart(s);
  const m = {left: 70, right: 35, top: 42, bottom: 55};
  const x = d3.scaleLinear().domain([0, s.hours]).range([m.left, s.width - m.right]);
  const y = d3.scaleLinear().domain([0, s.fee]).range([s.height - m.bottom, m.top]);
  svg.append('g').attr('class', 'axis').attr('transform', `translate(0,${s.height-m.bottom})`)
    .call(d3.axisBottom(x).tickValues(s.points.map(d => d.hours)).tickFormat(d3.format('~g')));
  svg.append('g').attr('class', 'axis').attr('transform', `translate(${m.left},0)`)
    .call(d3.axisLeft(y).ticks(4).tickFormat(d => '$' + d3.format(',')(d)));
  svg.append('path').datum(s.points).attr('fill', 'none').attr('stroke', p.blue).attr('stroke-width', 3)
    .attr('d', d3.line().x(d => x(d.hours)).y(d => y(d.value)));
  svg.selectAll('circle').data(s.points).enter().append('circle')
    .attr('cx', d => x(d.hours)).attr('cy', d => y(d.value)).attr('r', 4).attr('fill', p.blue);
  svg.append('text').attr('class', 'label').attr('x', (m.left+s.width-m.right)/2)
    .attr('y', s.height-22).attr('text-anchor', 'middle').text('Advisory hours');
  svg.append('text').attr('class', 'source').attr('x', s.width-16).attr('y', s.height-4)
    .attr('text-anchor', 'end').text(s.source);
  document.body.dataset.ready = '1';
})();
