(function (root) {
  'use strict';

  const panel = document.querySelector('#shared-comparison');
  if (!panel) return;

  const metricLabels = Object.freeze({
    index_original: 'NormRSF',
    index_k_adjusted: 'K-adj RSF',
    index_soft_k: 'Soft-K RSF',
    index_t50: 'ΔT50',
  });
  const colors = ['#2871ce', '#118578', '#8b5cf6', '#b26a20', '#a23a35', '#536174'];
  const numberFormat = new Intl.NumberFormat('ko-KR', {maximumFractionDigits: 6});
  const elements = {
    count: panel.querySelector('[data-comparison-count]'),
    status: panel.querySelector('[data-comparison-status]'),
    metric: panel.querySelector('[data-comparison-metric]'),
    analyte: panel.querySelector('[data-comparison-analyte]'),
    units: panel.querySelector('[data-comparison-units]'),
    valid: panel.querySelector('[data-comparison-valid]'),
    unknown: panel.querySelector('[data-comparison-unknown]'),
    empty: panel.querySelector('[data-comparison-empty]'),
    charts: panel.querySelector('[data-comparison-charts]'),
    series: panel.querySelector('[data-comparison-series]'),
  };
  const state = {phase: 'loading', analyte: '', rows: [], filters: {}};

  function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function positiveId(value) {
    const id = Number(value);
    return Number.isSafeInteger(id) && id > 0 ? id : null;
  }

  function formatNumber(value) {
    return finiteNumber(value) ? numberFormat.format(value) : '—';
  }

  function element(tag, text = '', className = '') {
    const item = document.createElement(tag);
    if (className) item.className = className;
    item.textContent = text;
    return item;
  }

  function appendCell(row, text, className = '') {
    const cell = element('td', text, className);
    row.append(cell);
    return cell;
  }

  function snapshotOf(row) {
    return row?.snapshot && typeof row.snapshot === 'object' ? row.snapshot : {};
  }

  function metricValue(snapshot, metric) {
    const result = snapshot.result && typeof snapshot.result === 'object' ? snapshot.result : {};
    const experimental = snapshot.experimental && typeof snapshot.experimental === 'object'
      ? snapshot.experimental : {};
    if (metric === 'index_original' || metric === 'index_t50') return result[metric];
    return experimental[metric];
  }

  function frozenBasis(snapshot) {
    const basisId = positiveId(snapshot.basis_id);
    const method = typeof snapshot.method_version === 'string' ? snapshot.method_version.trim() : '';
    const analysisVersion = typeof snapshot.version === 'string' ? snapshot.version.trim() : '';
    const frozenParameters = snapshot.shared_snapshot_version === 2 &&
      finiteNumber(snapshot.alpha) && finiteNumber(snapshot.gamma) &&
      finiteNumber(snapshot.soft_lambda) && Boolean(method) && Boolean(analysisVersion);
    const known = frozenParameters && basisId !== null;
    if (frozenParameters && !known) {
      const label = `기준 ID 미상 · α ${formatNumber(snapshot.alpha)} · γ ${formatNumber(snapshot.gamma)} · λ ${formatNumber(snapshot.soft_lambda)} · 계산 ${method} · 분석 ${analysisVersion} · 회귀 제외`;
      return {
        known: false,
        key: ['unknown', snapshot.alpha, snapshot.gamma, snapshot.soft_lambda, method, analysisVersion].join('\u0000'),
        label,
      };
    }
    if (!known) return {known: false, key: 'unknown', label: '계산 기준 미상 · 회귀 제외'};
    const label = `기준 #${basisId} · α ${formatNumber(snapshot.alpha)} · γ ${formatNumber(snapshot.gamma)} · λ ${formatNumber(snapshot.soft_lambda)} · 계산 ${method} · 분석 ${analysisVersion}`;
    return {
      known: true,
      key: [basisId, snapshot.alpha, snapshot.gamma, snapshot.soft_lambda, method, analysisVersion].join('\u0000'),
      label,
    };
  }

  function laboratory(row, snapshot) {
    const companyId = positiveId(row.company_id);
    return {
      id: companyId,
      key: companyId === null ? `name:${snapshot.company_name || ''}` : `id:${companyId}`,
      label: typeof snapshot.company_name === 'string' && snapshot.company_name
        ? snapshot.company_name : `회사 #${companyId || '미상'}`,
    };
  }

  function unitValue(snapshot) {
    return typeof snapshot.unit === 'string' && snapshot.unit ? snapshot.unit : '';
  }

  function buildSeries(rows, metric) {
    const grouped = new Map();
    for (const row of rows) {
      const snapshot = snapshotOf(row);
      const value = metricValue(snapshot, metric);
      if (!finiteNumber(value)) continue;
      const basis = frozenBasis(snapshot);
      const lab = laboratory(row, snapshot);
      const unit = unitValue(snapshot);
      const key = [lab.key, unit, basis.key].join('\u0001');
      if (!grouped.has(key)) {
        grouped.set(key, {key, lab, unit, basis, points: []});
      }
      grouped.get(key).points.push({
        id: positiveId(row.id),
        concentration: finiteNumber(snapshot.concentration) ? snapshot.concentration : null,
        value,
        filename: typeof snapshot.filename === 'string' ? snapshot.filename : '',
      });
    }
    return [...grouped.values()].sort((left, right) =>
      left.unit.localeCompare(right.unit, 'ko') ||
      left.lab.label.localeCompare(right.lab.label, 'ko') ||
      left.basis.label.localeCompare(right.basis.label, 'ko'));
  }

  function seriesRegression(series, metric) {
    const usable = series.points
      .filter(point => point.concentration !== null)
      .map(point => ({concentration: point.concentration, [metric]: point.value}));
    const statisticsAvailable = typeof root.IndexCalStats?.group === 'function' &&
      typeof root.IndexCalStats?.regression === 'function';
    const levels = statisticsAvailable ? root.IndexCalStats.group(usable) : [];
    const distinctLevels = new Set(usable.map(point => point.concentration)).size;
    const regression = series.basis.known && statisticsAvailable
      ? root.IndexCalStats.regression(levels, metric)
      : {slope: null, intercept: null, r2: null, n: usable.length, levels: distinctLevels};
    return {usable, levels, distinctLevels, regression, statisticsAvailable};
  }

  function clearCharts() {
    for (const chart of elements.charts.querySelectorAll('[data-unit-chart]')) {
      if (root.Plotly && typeof root.Plotly.purge === 'function') root.Plotly.purge(chart);
    }
    elements.charts.replaceChildren();
  }

  function renderSeriesTable(series, metric) {
    elements.series.replaceChildren();
    if (!series.length) {
      const row = document.createElement('tr');
      const cell = appendCell(row, '현재 필터에 숫자 지표가 없습니다.');
      cell.colSpan = 8;
      elements.series.append(row);
      return;
    }
    for (const entry of series) {
      const statistics = seriesRegression(entry, metric);
      const row = document.createElement('tr');
      row.dataset.basisStatus = entry.basis.known ? 'known' : 'unknown';
      appendCell(row, entry.lab.label);
      appendCell(row, entry.basis.label, entry.basis.known ? '' : 'shared-basis-unknown');
      appendCell(row, entry.unit || '단위 미상');
      appendCell(row, String(statistics.usable.length), 'num');
      appendCell(row, String(statistics.distinctLevels), 'num');
      if (!entry.basis.known) {
        appendCell(row, '회귀 제외', 'num shared-basis-unknown');
        appendCell(row, '회귀 제외', 'num shared-basis-unknown');
        appendCell(row, '회귀 제외', 'num shared-basis-unknown');
      } else if (!statistics.statisticsAvailable) {
        appendCell(row, '통계 기능 없음', 'num');
        appendCell(row, '통계 기능 없음', 'num');
        appendCell(row, '통계 기능 없음', 'num');
      } else if (!finiteNumber(statistics.regression.slope) || !finiteNumber(statistics.regression.intercept)) {
        appendCell(row, '자료 부족', 'num');
        appendCell(row, '자료 부족', 'num');
        appendCell(row, '자료 부족', 'num');
      } else {
        appendCell(row, formatNumber(statistics.regression.slope), 'num');
        appendCell(row, formatNumber(statistics.regression.intercept), 'num');
        appendCell(row, formatNumber(statistics.regression.r2), 'num');
      }
      elements.series.append(row);
    }
  }

  function renderCharts(series, metric) {
    clearCharts();
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.empty.hidden = false;
      elements.empty.textContent = '차트를 표시할 수 없습니다.';
      return;
    }
    const byUnit = new Map();
    for (const entry of series) {
      const usable = entry.points.filter(point => point.concentration !== null);
      if (!usable.length) continue;
      if (!byUnit.has(entry.unit)) byUnit.set(entry.unit, []);
      byUnit.get(entry.unit).push(entry);
    }
    elements.empty.hidden = byUnit.size !== 0;
    elements.empty.textContent = '표시할 등록 지표가 없습니다.';
    let colorIndex = 0;
    let chartIndex = 0;
    for (const [unit, entries] of [...byUnit.entries()].sort((a, b) => a[0].localeCompare(b[0], 'ko'))) {
      const section = element('section', '', 'shared-unit-chart-panel');
      const title = element(
        'h3',
        `${unit ? `${unit} 단위` : '단위 미상'} · ${metricLabels[metric] || metric}`,
      );
      const titleId = `shared-unit-chart-title-${chartIndex}`;
      const legendId = `shared-unit-chart-legend-${chartIndex}`;
      chartIndex += 1;
      title.id = titleId;
      section.append(title);
      const chart = element('div', '', 'shared-comparison-chart');
      chart.dataset.unitChart = unit || '__unknown__';
      chart.setAttribute('aria-labelledby', titleId);
      chart.setAttribute('aria-describedby', legendId);
      section.append(chart);
      const legend = element('ul', '', 'shared-chart-legend');
      legend.id = legendId;
      legend.setAttribute('aria-label', `${unit || '단위 미상'} 그래프 계열`);
      section.append(legend);
      elements.charts.append(section);
      const traces = [];
      for (const entry of entries) {
        const color = colors[colorIndex % colors.length];
        colorIndex += 1;
        const points = entry.points.filter(point => point.concentration !== null)
          .sort((left, right) => left.concentration - right.concentration);
        const statistics = seriesRegression(entry, metric);
        const regression = statistics.regression;
        const hasRegression = entry.basis.known &&
          finiteNumber(regression.slope) && finiteNumber(regression.intercept);
        const traceName = `연구실 ${entry.lab.label} · 단위 ${entry.unit || '미상'} · ${entry.basis.label}`;
        const legendItem = element('li', '', 'shared-chart-legend-item');
        legendItem.style.setProperty('--series-color', color);
        const markerSwatch = element('span', '', 'shared-chart-legend-marker');
        markerSwatch.setAttribute('aria-hidden', 'true');
        if (!entry.basis.known) markerSwatch.classList.add('unknown');
        const lineSwatch = element('span', '', 'shared-chart-legend-line');
        lineSwatch.setAttribute('aria-hidden', 'true');
        lineSwatch.hidden = !hasRegression;
        legendItem.append(markerSwatch, lineSwatch, element('span', traceName));
        legend.append(legendItem);
        traces.push({
          type: 'scatter',
          mode: 'markers',
          name: traceName,
          showlegend: false,
          x: points.map(point => point.concentration),
          y: points.map(point => point.value),
          customdata: points.map(point => [`사본 #${point.id || '미상'}`, point.filename]),
          marker: {
            color,
            size: entry.basis.known ? 9 : 11,
            symbol: entry.basis.known ? 'circle' : 'x',
            opacity: entry.basis.known ? 0.8 : 1,
          },
          hovertemplate: '%{customdata[0]} · %{customdata[1]}<br>농도 %{x}<br>등록값 %{y:.6g}<extra></extra>',
        });
        if (hasRegression) {
          const concentrations = points.map(point => point.concentration);
          const minimum = Math.min(...concentrations);
          const maximum = Math.max(...concentrations);
          traces.push({
            type: 'scatter',
            mode: 'lines',
            name: `${entry.lab.label} · ${entry.basis.label} · 회귀`,
            showlegend: false,
            x: [minimum, maximum],
            y: [
              regression.slope * minimum + regression.intercept,
              regression.slope * maximum + regression.intercept,
            ],
            line: {color, width: 1.5, dash: 'dash'},
            hovertemplate: '회귀값 %{y:.6g}<extra></extra>',
          });
        }
      }
      root.Plotly.react(chart, traces, {
        margin: {l: 58, r: 20, t: 16, b: 58},
        xaxis: {title: `농도 (${unit || '단위 미상'})`, type: 'linear'},
        yaxis: {title: metricLabels[metric] || metric},
        showlegend: false,
        hovermode: 'closest',
        paper_bgcolor: '#fff',
        plot_bgcolor: '#fff',
        uirevision: `${state.analyte}\u0000${metric}\u0000${unit}`,
      }, {responsive: true, displaylogo: false, modeBarButtonsToRemove: ['lasso2d', 'select2d']});
    }
  }

  function render() {
    const rows = Array.isArray(state.rows) ? state.rows : [];
    const metric = elements.metric.value;
    const series = buildSeries(rows, metric);
    const units = [...new Set(rows.map(row => unitValue(snapshotOf(row)) || '단위 미상'))]
      .sort((left, right) => left.localeCompare(right, 'ko'));
    const validCount = rows.filter(row => finiteNumber(metricValue(snapshotOf(row), metric))).length;
    const graphCount = rows.filter(row => {
      const snapshot = snapshotOf(row);
      return finiteNumber(metricValue(snapshot, metric)) && finiteNumber(snapshot.concentration);
    }).length;
    const unknownCount = rows.filter(row => !frozenBasis(snapshotOf(row)).known).length;

    elements.count.textContent = `${rows.length}개 사본`;
    elements.analyte.textContent = state.analyte || '—';
    elements.units.textContent = units.join(', ') || '—';
    elements.valid.textContent = `${validCount}/${rows.length}개 · 그래프 ${graphCount}개`;
    elements.unknown.textContent = `${unknownCount}개 · 회귀 제외`;
    renderCharts(series, metric);
    renderSeriesTable(series, metric);
    elements.status.textContent = state.phase === 'error'
      ? '목록을 불러오지 못해 그래프를 표시할 수 없습니다.'
      : (rows.length ? '' : '현재 필터 결과가 없습니다.');
  }

  function handleArchiveState(detail) {
    if (!detail || typeof detail !== 'object') return;
    state.phase = detail.phase || 'ready';
    state.analyte = typeof detail.analyte === 'string' ? detail.analyte : '';
    state.rows = Array.isArray(detail.rows) ? detail.rows : [];
    state.filters = detail.filters && typeof detail.filters === 'object' ? detail.filters : {};
    if (state.phase === 'loading') {
      elements.count.textContent = '불러오는 중';
      elements.status.textContent = '목록과 같은 필터 결과를 불러오는 중입니다.';
      elements.metric.disabled = true;
      clearCharts();
      elements.series.replaceChildren();
      elements.empty.hidden = false;
      elements.empty.textContent = '불러오는 중입니다.';
      return;
    }
    elements.metric.disabled = false;
    render();
  }

  document.addEventListener('indexcal:shared-records', event => handleArchiveState(event.detail));
  elements.metric.addEventListener('change', render);

  const archiveState = root.IndexCalSharedRecords?.getState();
  if (archiveState) handleArchiveState(archiveState);
}(window));
