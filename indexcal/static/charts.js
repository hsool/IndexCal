(function (root) {
  'use strict';

  const palette = ['#2379e8', '#e07b39', '#18856c'];
  const config = {responsive: true, displaylogo: false};
  const parse = id => JSON.parse(document.getElementById(id).textContent);

  function layout(title, xtitle, ytitle, compact = false) {
    return {
      title: {text: title, x: 0.05},
      height: compact ? 300 : 400,
      xaxis: {title: {text: xtitle, standoff: 12}, automargin: true},
      yaxis: {title: {text: ytitle}, automargin: true},
      margin: compact ? {l: 55, r: 18, t: 50, b: 80} : {l: 60, r: 24, t: 55, b: 135},
      paper_bgcolor: '#ffffff',
      plot_bgcolor: '#ffffff',
      legend: compact
        ? {orientation: 'h', x: 0, xanchor: 'left', y: -0.25, yanchor: 'top'}
        : {orientation: 'h', x: 0, xanchor: 'left', y: -0.37, yanchor: 'top'},
      font: {family: 'system-ui, sans-serif', color: '#263c50'},
    };
  }

  function curveSeries(curves, key, name, color, scale = 1) {
    const source = curves && curves[key];
    if (!source || !Array.isArray(source.t) || !Array.isArray(source.y)) return null;
    const length = Math.min(source.t.length, source.y.length);
    return {
      type: 'scatter',
      x: source.t.slice(0, length).map(value => value * scale),
      y: source.y.slice(0, length),
      name,
      mode: 'lines',
      line: {color, width: 2},
    };
  }

  function curveTraces(curves, alpha, options = {}) {
    const displayAlpha = typeof alpha === 'number' && Number.isFinite(alpha) && alpha > 0 ? alpha : null;
    const appliedOnly = Boolean(options.appliedOnly);
    const hasCorrection = displayAlpha !== null && displayAlpha !== 1;
    const raw = [
      curveSeries(curves, 'test_raw', 'TEST', palette[0]),
      curveSeries(curves, 'ref_raw', 'Ref', palette[1]),
    ].filter(Boolean);
    const normalized = (appliedOnly ? [
      hasCorrection ? curveSeries(curves, 'test_processed', `TEST 실제 α ${displayAlpha} 적용`, palette[2], displayAlpha) : null,
      hasCorrection ? curveSeries(curves, 'ref_processed', 'Ref', palette[1]) : null,
    ] : [
      curveSeries(curves, 'test_processed', 'TEST 원시 시간축', palette[0]),
      curveSeries(curves, 'ref_processed', 'Ref', palette[1]),
      displayAlpha === null ? null : curveSeries(curves, 'test_processed', 'TEST α 보정', palette[2], displayAlpha),
    ]).filter(Boolean);
    const dips = [];

    for (const [key, name, color] of [
      ['test_processed', 'TEST', palette[0]],
      ['ref_processed', 'Ref', palette[1]],
    ]) {
      const source = curves && curves[key];
      if (!source || !Array.isArray(source.t) || !Array.isArray(source.y)) {
        dips.push(`${name}: 데이터 없음`);
        continue;
      }
      const length = Math.min(source.t.length, source.y.length);
      let count = 0;
      let largest = 0;
      let index = 0;
      for (let i = 1; i < length; i += 1) {
        const drop = source.y[i - 1] - source.y[i];
        if (drop > 0) {
          count += 1;
          if (drop > largest) {
            largest = drop;
            index = i;
          }
        }
      }
      dips.push(`${name}: ${count}회${count ? ` · 최대 감소 ${Number((largest * 100).toPrecision(4))}%p (${source.t[index - 1]}→${source.t[index]} s)` : ''}`);
      if (count && (!appliedOnly || hasCorrection)) {
        const markerScale = appliedOnly && key === 'test_processed' ? displayAlpha : 1;
        normalized.push({
          type: 'scatter',
          mode: 'markers',
          x: [source.t[index - 1] * markerScale, source.t[index] * markerScale],
          y: [source.y[index - 1], source.y[index]],
          marker: {color, size: 8, symbol: 'circle-open', line: {width: 2}},
          name: `${name} 최대 감소`,
          showlegend: false,
          hovertemplate: `${name} 최대 감소 구간<br>시간 %{x} s<br>정규화 신호 %{y:.6f}<extra></extra>`,
        });
      }
    }
    return {raw, normalized, dips, hasCorrection};
  }

  function renderCurvePair(rawTarget, normalizedTarget, curves, alpha, options = {}) {
    if (!root.Plotly || typeof root.Plotly.react !== 'function') return null;
    const rawElement = typeof rawTarget === 'string' ? document.getElementById(rawTarget) : rawTarget;
    const normalizedElement = typeof normalizedTarget === 'string'
      ? document.getElementById(normalizedTarget)
      : normalizedTarget;
    const appliedOnly = options.appliedOnly === undefined
      ? Boolean(rawElement?.closest('.analysis-workspace'))
      : Boolean(options.appliedOnly);
    const traces = curveTraces(curves, alpha, {...options, appliedOnly});
    root.Plotly.react(
      rawTarget,
      traces.raw,
      layout(options.rawTitle || '원본 신호 (복구 시간축)', '시간 (s)', '신호', Boolean(options.compact)),
      config,
    );
    if (appliedOnly && !traces.hasCorrection) {
      if (normalizedElement) {
        if (typeof root.Plotly.purge === 'function') root.Plotly.purge(normalizedElement);
        normalizedElement.hidden = true;
      }
    } else {
      if (normalizedElement) {
        normalizedElement.hidden = false;
        normalizedElement.setAttribute(
          'aria-label',
          appliedOnly ? `실제 적용 보정 곡선 α ${alpha}` : '선택 파일 TEST 및 Ref 정규화 반응곡선',
        );
      }
      const normalizedTitle = appliedOnly
        ? `실제 적용 보정 곡선 (α ${alpha})`
        : '정규화 반응곡선';
      root.Plotly.react(
        normalizedTarget,
        traces.normalized,
        layout(options.normalizedTitle || normalizedTitle, '시간 (s)', '정규화 신호', Boolean(options.compact)),
        config,
      );
    }
    return traces;
  }

  root.IndexCalCharts = Object.freeze({curveTraces, renderCurvePair});

  if (document.getElementById('plot-data')) {
    const data = parse('plot-data');
    const alpha = parse('plot-alpha');
    const traces = renderCurvePair('raw-plot', 'normalized-plot', data, alpha);
    const summary = document.getElementById('signal-dip-summary');
    if (summary && traces) {
      summary.textContent = `${traces.dips.join(' | ')}. 최대 감소 지점은 정규화 그래프의 원래 시간축에 원으로 표시합니다. (%p: 정규화 신호의 전체 범위 0~100% 기준)`;
    }
  }

  if (document.getElementById('comparison-data')) {
    const data = parse('comparison-data');
    const traces = [['original', 'NormRSF'], ['t50', 'ΔT50'], ['auc', 'ΔAUC']].map(([key, name], i) => ({
      x: data.map(row => row.concentration),
      y: data.map(row => row[key]),
      mode: 'markers',
      name,
      marker: {color: palette[i], size: 9},
      text: data.map(row => `#${row.id} ${row.filename}`),
      hovertemplate: '%{text}<br>농도 %{x}<br>Index %{y:.4f}<extra></extra>',
    }));
    root.Plotly.newPlot('comparison-plot', traces, layout('농도별 Index', '농도 (pg/mL)', 'Index'), config);
  }
}(window));
