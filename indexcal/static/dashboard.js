(function (root) {
  'use strict';

  const stats = root.IndexCalStats;
  const DASHBOARD_METRICS = Object.freeze([
    'index_original',
    'index_k_adjusted',
    'index_soft_k',
    'index_t50',
  ]);
  const metricLabels = {
    index_original: 'NormRSF',
    index_k_adjusted: 'K-adj RSF',
    index_soft_k: 'Soft-K RSF',
    index_t50: 'ΔT50',
    index_auc: 'ΔAUC',
  };
  const metricColors = {
    index_original: '#64748b',
    index_k_adjusted: '#2871ce',
    index_soft_k: '#8b5cf6',
    index_t50: '#118578',
    index_auc: '#118578',
  };
  const state = {
    rows: [],
    selected: new Set(),
    metric: 'index_t50',
    resultView: 'raw',
    resultSort: 'original',
    concentrationScale: 'linear',
    initialized: false,
    externallyReplaced: false,
  };
  let elements = {};

  function rowKey(row, index) {
    if (row && row.item_id !== undefined && row.item_id !== null) {
      return `${typeof row.item_id}:${String(row.item_id)}`;
    }
    return `index:${index}`;
  }

  function isSucceeded(row) {
    return Boolean(row) && row.status === 'succeeded';
  }

  function allRows() {
    return state.rows.map(row => Object.assign({}, row));
  }

  function selectedRows() {
    return state.rows
      .map((row, index) => ({row, index, key: rowKey(row, index)}))
      .filter(entry => isSucceeded(entry.row) && state.selected.has(entry.key))
      .map(entry => Object.assign({}, entry.row));
  }

  function displayedRow(row) {
    if (state.resultView === 'stored') return {...row, warnings: row.display_warnings ?? row.warnings};
    if (!isSucceeded(row)) return row;
    return {...row, alpha: 1, index_t50: row.uncorrected_t50, index_auc: row.uncorrected_auc,
      warnings: row.uncorrected_t50 == null || row.uncorrected_auc == null ? ['RAW_VIEW_UNAVAILABLE'] : row.raw_warnings ?? [], alpha_mode:'off'};
  }

  function setRows(candidates) {
    const previousEligible = new Set();
    state.rows.forEach((row, index) => {
      if (isSucceeded(row)) previousEligible.add(rowKey(row, index));
    });
    const previousSelected = new Set(state.selected);

    state.rows = (Array.isArray(candidates) ? candidates : []).map(row => (
      row && typeof row === 'object' ? Object.assign({}, row) : {}
    ));
    state.selected.clear();

    state.rows.forEach((row, index) => {
      const key = rowKey(row, index);
      if (isSucceeded(row) && (!previousEligible.has(key) || previousSelected.has(key))) {
        state.selected.add(key);
      }
    });
  }

  function replaceRows(candidates) {
    state.externallyReplaced = true;
    setRows(candidates);
    if (state.initialized) renderAll(true);
  }

  root.IndexCalDashboard = Object.freeze({replaceRows, rows: allRows, selectedRows, resultView: () => state.resultView,
    groupResults, batchHeader, updateSortHeaders, toggleSort});

  function formatNumber(value, digits) {
    if (!stats || !stats.finiteNumber(value)) return '—';
    if (Object.is(value, -0)) value = 0;
    const absolute = Math.abs(value);
    if (absolute !== 0 && (absolute >= 1000000 || absolute < Math.pow(10, -digits))) {
      return value.toExponential(Math.max(1, digits - 1));
    }
    return value.toFixed(digits).replace(/(?:\.0+|(\.\d*?[1-9])0+)$/, '$1');
  }

  function formatConcentration(value) {
    return stats && stats.finiteNumber(value) ? formatNumber(value, 6) : '미입력';
  }

  function safeHref(value) {
    if (typeof value !== 'string' || value.trim() === '') return null;
    try {
      const url = new URL(value, document.baseURI);
      return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
    } catch (_error) {
      return null;
    }
  }

  function appendLinkOrText(parent, text, href) {
    const safe = safeHref(href);
    if (!safe) {
      const span = document.createElement('span');
      span.textContent = text;
      parent.appendChild(span);
      return;
    }
    const link = document.createElement('a');
    link.href = safe;
    link.textContent = text;
    parent.appendChild(link);
  }

  function warningParts(value) {
    if (Array.isArray(value)) return value.filter(item => item !== null && item !== '').map(String);
    if (value === undefined || value === null || value === '') return [];
    if (typeof value === 'object') {
      try {
        return [JSON.stringify(value)];
      } catch (_error) {
        return [String(value)];
      }
    }
    return [String(value)];
  }

  function qcCell(row) {
    const cell = makeCell('', 'qc-cell');
    const status = {succeeded: '완료', failed: '실패', interrupted: '중단', pending: '대기', running: '분석 중'};
    const parts = [];
    if (row.status !== 'succeeded') parts.push(status[row.status] || '상태 확인 필요');
    if (stats && stats.finiteNumber(row.repair_count) && row.repair_count > 0) {
      parts.push(`시간 복구 ${formatNumber(row.repair_count, 0)}`);
    }
    for (const text of parts) {
      const span = document.createElement('span');
      span.className = 'qc-tag'; span.textContent = text; cell.append(span);
    }
    for (const code of warningParts(row.warnings)) cell.append(root.IndexCalQC.badge(code));
    if (stats.finiteNumber(row.k_diff_percent)) {
      const k = document.createElement('small'); k.className = 'result-subtext';
      k.textContent = `K_Diff ${formatNumber(row.k_diff_percent, 2)}%`; cell.append(k);
    }
    if (row.error) {
      const span = document.createElement('span'); span.className = 'qc-error'; span.textContent = String(row.error); cell.append(span);
    }
    if (!cell.hasChildNodes()) cell.textContent = '완료';
    return cell;
  }

  function makeCell(text, className) {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = text;
    return cell;
  }

  function metricUnavailableReason(row, metric) {
    if (!isSucceeded(row)) return String(row.error || '분석이 완료되지 않았습니다.');
    if (metric === 'index_t50' && state.resultView === 'raw' && row.uncorrected_t50 == null) {
      return '보정 OFF T50 지수가 저장되지 않았습니다.';
    }
    if ((metric === 'index_k_adjusted' || metric === 'index_soft_k')
        && typeof row.experimental_error === 'string' && row.experimental_error.trim()) {
      const label = metric === 'index_k_adjusted' ? 'K-adjusted RSF:' : 'Soft-K:';
      const matching = row.experimental_error.split(';')
        .map(part => part.trim())
        .filter(part => part.startsWith(label));
      return matching.join('; ') || row.experimental_error.trim();
    }
    if (typeof row.error === 'string' && row.error.trim()) return row.error.trim();
    return `${metricLabels[metric]} 계산 결과가 저장되지 않았습니다.`;
  }

  function resultMetricCell(row, metric) {
    if (stats.finiteNumber(row[metric])) {
      const cell = makeCell(formatNumber(row[metric], 4), 'num');
      if (metric === 'index_soft_k' && stats.finiteNumber(row.soft_min_r2)) {
        const diagnostic = document.createElement('small');
        diagnostic.className = 'result-subtext';
        diagnostic.textContent = `최소 R² ${formatNumber(row.soft_min_r2, 4)}`;
        cell.appendChild(diagnostic);
      }
      const method = row.experimental_method_version;
      if ((metric === 'index_k_adjusted' || metric === 'index_soft_k')
          && typeof method === 'string' && method.trim()) {
        cell.title = `계산 방법 ${method.trim()}`;
      }
      return cell;
    }
    const cell = makeCell('이용 불가', 'num metric-unavailable');
    const reason = document.createElement('small');
    reason.className = 'result-unavailable-reason';
    reason.textContent = metricUnavailableReason(row, metric);
    cell.appendChild(reason);
    return cell;
  }

  const naturalOrder = new Intl.Collator('en', {numeric: true});
  function compareResultValues(a, b, field, direction = 1) {
    const numeric = field === 'concentration';
    const present = value => numeric ? stats.finiteNumber(value) : typeof value === 'string' && value !== '';
    // Missing values are always last, even for descending sorts.
    if (present(a) !== present(b)) return present(a) ? -1 : 1;
    if (!present(a)) return 0;
    const order = numeric ? a - b : naturalOrder.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0);
    return direction * order;
  }

  function compareResults(a, b, sort) {
    if (sort === 'original') return a.index - b.index;
    const [field, order] = sort.split(':');
    return compareResultValues(a.row[field], b.row[field], field, order === 'desc' ? -1 : 1)
      || compareResultValues(a.row.serial, b.row.serial, 'serial')
      || compareResultValues(a.row.channel, b.row.channel, 'channel')
      || compareResultValues(a.row.measurement_time, b.row.measurement_time, 'measurement_time')
      || a.index - b.index;
  }

  function groupResults(rows, sort) {
    const batches = new Map();
    rows.forEach((row, index) => {
      const batchId = row.batch_id ?? null;
      if (!batches.has(batchId)) batches.set(batchId, []);
      batches.get(batchId).push({row, index});
    });
    // Keep reanalysis results with their original batch, even when their run
    // IDs are newer than the other batches displayed on this screen.
    const groups = [...batches.entries()].sort(([a], [b]) => (b ?? -1) - (a ?? -1));
    for (const [, entries] of groups) entries.sort((a, b) => compareResults(a, b, sort));
    return groups;
  }

  function batchHeader(batchId, entries, columns, className) {
    const header = document.createElement('tr');
    header.className = className;
    const label = document.createElement('th');
    label.colSpan = columns;
    label.textContent = `${batchId === null ? '배치 정보 없음' : `배치 #${batchId}`} · ${entries.length}개 결과${entries.some(entry => entry.row.batch_visibility === 'hidden') ? ' · 숨김' : ''}`;
    header.appendChild(label);
    return header;
  }

  function toggleSort(sort, field) {
    return `${field}:${sort === `${field}:asc` ? 'desc' : 'asc'}`;
  }

  function updateSortHeaders(head, sort) {
    const [field, direction] = sort.split(':');
    for (const th of head.querySelectorAll('th[data-sort-field]')) {
      let button = th.querySelector('button[data-comparison-sort]');
      if (!button) {
        button = document.createElement('button');
        button.type = 'button';
        button.className = 'comparison-sort-button';
        button.dataset.comparisonSort = th.dataset.sortField;
        button.textContent = th.textContent;
        const arrow = document.createElement('span');
        arrow.className = 'comparison-sort-arrow';
        arrow.setAttribute('aria-hidden', 'true');
        button.appendChild(arrow);
        th.replaceChildren(button);
      }
      const active = th.dataset.sortField === field;
      th.setAttribute('aria-sort', active ? (direction === 'asc' ? 'ascending' : 'descending') : 'none');
      button.lastElementChild.textContent = active ? (direction === 'asc' ? '▲' : '▼') : '↕';
      button.title = active && direction === 'asc' ? '내림차순 정렬' : '오름차순 정렬';
    }
  }

  function renderResultRows() {
    if (!elements.resultRows) return;
    const fragment = document.createDocumentFragment();
    const groups = groupResults(state.rows, state.resultSort);
    const batches = new Map(groups);
    let previousBatch = undefined;
    for (const {row: storedRow, index} of groups.flatMap(([, entries]) => entries)) {
      const row = displayedRow(storedRow);
      const batchId = row.batch_id ?? null;
      if (batchId !== previousBatch) {
        fragment.appendChild(batchHeader(batchId, batches.get(batchId), 11, 'result-batch-header'));
        previousBatch = batchId;
      }
      const key = rowKey(row, index);
      const result = isSucceeded(row);
      const tableRow = document.createElement('tr');
      tableRow.dataset.itemId = row.item_id === undefined || row.item_id === null ? '' : String(row.item_id);
      tableRow.dataset.batchId = batchId === null ? '' : String(batchId);
      if (!result) tableRow.classList.add('result-failed');

      const selectCell = document.createElement('td');
      const select = document.createElement('input');
      select.type = 'checkbox';
      select.dataset.select = '';
      select.dataset.index = String(index);
      select.checked = result && state.selected.has(key);
      select.disabled = !result;
      select.setAttribute('aria-label', `${row.filename || `결과 ${index + 1}`} 선택`);
      selectCell.appendChild(select);
      tableRow.appendChild(selectCell);

      const filenameCell = document.createElement('td');
      const detail = safeHref(row.detail_url);
      const detailUrl = detail ? new URL(detail) : null;
      if (detailUrl) detailUrl.searchParams.set('view', state.resultView);
      appendLinkOrText(filenameCell, String(row.filename || '이름 없음'), detailUrl?.href);
      if (row.measurement_time) {
        const time = document.createElement('small');
        time.className = 'measurement-time';
        time.textContent = row.measurement_time;
        time.title = '측정 시작 시각 (기기 기록 현지 시각)';
        filenameCell.appendChild(time);
      }
      tableRow.appendChild(filenameCell);

      const device = [row.serial, row.channel]
        .map(value => value === undefined || value === null || value === '' ? '—' : String(value))
        .join(' / ');
      tableRow.appendChild(makeCell(device));

      tableRow.appendChild(makeCell(formatConcentration(row.concentration), 'num'));

      const alphaCell = makeCell(formatNumber(row.alpha, 6), 'num');
      if (result) {
        const mode = document.createElement('small'); mode.className = 'result-subtext';
        mode.textContent = state.resultView === 'raw' || row.alpha_mode === 'off' ? '보정 OFF' : '저장값';
        alphaCell.append(mode);
      }
      tableRow.appendChild(alphaCell);
      for (const metric of DASHBOARD_METRICS) {
        tableRow.appendChild(resultMetricCell(row, metric));
      }

      tableRow.appendChild(qcCell(row));

      const actionCell = document.createElement('td');
      const raw = safeHref(row.raw_url);
      if (detailUrl) appendLinkOrText(actionCell, '상세', detailUrl.href);
      if (detail && raw) actionCell.appendChild(document.createTextNode(' · '));
      if (raw) appendLinkOrText(actionCell, '원본', raw);
      if (!detail && !raw) actionCell.textContent = '—';
      tableRow.appendChild(actionCell);

      fragment.appendChild(tableRow);
    }

    elements.resultRows.replaceChildren(fragment);
  }

  function updateSelectionControls() {
    const eligible = state.rows
      .map((row, index) => isSucceeded(row) ? rowKey(row, index) : null)
      .filter(Boolean);
    const selectedCount = eligible.filter(key => state.selected.has(key)).length;
    if (elements.selectedCount) elements.selectedCount.textContent = `${selectedCount}개 선택`;
    if (!elements.selectAll) return;

    const allSelected = eligible.length > 0 && selectedCount === eligible.length;
    elements.selectAll.disabled = eligible.length === 0;
    if (elements.selectAll instanceof HTMLInputElement && elements.selectAll.type === 'checkbox') {
      elements.selectAll.checked = allSelected;
      elements.selectAll.indeterminate = selectedCount > 0 && !allSelected;
    } else {
      elements.selectAll.setAttribute('aria-pressed', String(allSelected));
    }
  }

  function chartLayout(title, xTitle, yTitle) {
    return {
      title: {text: title, x: 0.04, xanchor: 'left'},
      autosize: true,
      height: 340,
      margin: {l: 58, r: 22, t: 52, b: 75},
      paper_bgcolor: '#ffffff',
      plot_bgcolor: '#ffffff',
      font: {family: 'system-ui, sans-serif', color: '#263445'},
      legend: {orientation: 'h', y: 1.12, x: 1, xanchor: 'right'},
      xaxis: {title: {text: xTitle}, automargin: true},
      yaxis: {title: {text: yTitle}, automargin: true, zeroline: false},
      shapes: [{
        type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: 1, y1: 1,
        line: {color: '#64748b', width: 1, dash: 'dot'},
      }],
    };
  }

  function plotConfig() {
    return {responsive: true, displaylogo: false};
  }

  function renderNoData(element, title, message) {
    if (!element) return;
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      element.textContent = message;
      return;
    }
    const layout = chartLayout(title, '', '');
    layout.xaxis.visible = false;
    layout.yaxis.visible = false;
    layout.shapes = [];
    layout.annotations = [{
      text: message, showarrow: false, x: 0.5, y: 0.5, xref: 'paper', yref: 'paper',
      font: {color: '#64748b', size: 15},
    }];
    root.Plotly.react(element, [], layout, plotConfig());
  }

  function renderBarChart(grouped) {
    if (!elements.barChart) return;
    if (grouped.length === 0) {
      renderNoData(elements.barChart, 'Index 비교', '선택된 결과가 없습니다.');
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.barChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }

    const positions = grouped.map((_group, index) => index);
    const traces = DASHBOARD_METRICS.map(metric => ({
      type: 'bar',
      name: metricLabels[metric],
      x: positions,
      y: grouped.map(groupedRow => groupedRow.metrics[metric].mean),
      marker: {color: metricColors[metric]},
      error_y: {
        type: 'data',
        symmetric: true,
        visible: true,
        array: grouped.map(groupedRow => groupedRow.metrics[metric].sd ?? NaN),
        color: '#263445',
        thickness: 1.2,
      },
      hovertemplate: `${metricLabels[metric]}<br>Index %{y:.4f}<extra></extra>`,
    }));
    const layout = chartLayout('Index 비교', '농도', 'Index');
    layout.barmode = 'group';
    layout.xaxis.tickmode = 'array';
    layout.xaxis.tickvals = positions;
    layout.xaxis.ticktext = grouped.map(groupedRow => (
      groupedRow.concentration === null ? groupedRow.label : `${formatConcentration(groupedRow.concentration)} (n=${groupedRow.n})`
    ));
    root.Plotly.react(elements.barChart, traces, layout, plotConfig());
  }

  function regressionEquation(result) {
    if (result.slope === null || result.intercept === null) return '서로 다른 농도 3개 이상 필요';
    const sign = result.intercept < 0 ? '−' : '+';
    return `y = ${formatNumber(result.slope, 4)}x ${sign} ${formatNumber(Math.abs(result.intercept), 4)}`;
  }

  function renderLinearityChart(selected, grouped, result) {
    if (!elements.linearityChart) return;
    const logarithmic = state.concentrationScale === 'log';
    const finiteGroups = grouped.filter(groupedRow => (
      groupedRow.concentration !== null && groupedRow.metrics[state.metric].mean !== null
      && (!logarithmic || groupedRow.concentration > 0)
    ));
    if (finiteGroups.length === 0) {
      renderNoData(elements.linearityChart, '농도별 선형성', logarithmic ? '로그 축에 표시할 양수 농도가 없습니다.' : '회귀에 사용할 농도 입력 결과가 없습니다.');
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.linearityChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }

    const raw = selected.filter(row => (
      stats.finiteNumber(row.concentration) && stats.finiteNumber(row[state.metric])
      && (!logarithmic || row.concentration > 0)
    ));
    const traces = [{
      type: 'scatter',
      mode: 'markers',
      name: '개별 결과',
      x: raw.map(row => row.concentration),
      y: raw.map(row => row[state.metric]),
      marker: {color: metricColors[state.metric], opacity: 0.35, size: 7},
      hovertemplate: '농도 %{x}<br>Index %{y:.4f}<extra></extra>',
    }, {
      type: 'scatter',
      mode: 'markers',
      name: '농도별 평균 ± SD',
      x: finiteGroups.map(groupedRow => groupedRow.concentration),
      y: finiteGroups.map(groupedRow => groupedRow.metrics[state.metric].mean),
      marker: {color: metricColors[state.metric], size: 10, line: {color: '#ffffff', width: 1.5}},
      error_y: {
        type: 'data',
        symmetric: true,
        visible: true,
        array: finiteGroups.map(groupedRow => groupedRow.metrics[state.metric].sd ?? NaN),
        color: metricColors[state.metric],
        thickness: 1.5,
      },
      hovertemplate: '농도 %{x}<br>평균 %{y:.4f}<extra></extra>',
    }];

    if (result.slope !== null && result.intercept !== null && finiteGroups.length >= 2) {
      const xValues = finiteGroups.map(groupedRow => groupedRow.concentration);
      const minimum = Math.min(...xValues);
      const maximum = Math.max(...xValues);
      // The fit is always in the original concentration units. Sample the
      // same line in log space so it is drawn as a curve on a logarithmic axis.
      const lineX = logarithmic ? Array.from({length: 100}, (_, i) => Math.exp(Math.log(minimum) + (Math.log(maximum) - Math.log(minimum)) * i / 99)) : [minimum, maximum];
      traces.push({
        type: 'scatter',
        mode: 'lines',
        name: '평균 회귀',
        x: lineX,
        y: lineX.map(x => x * result.slope + result.intercept),
        line: {color: metricColors[state.metric], width: 2},
        hoverinfo: 'skip',
      });
    }

    const layout = chartLayout('농도별 선형성', '농도 (pg/mL)', metricLabels[state.metric]);
    layout.xaxis.type = logarithmic ? 'log' : 'linear';
    root.Plotly.react(elements.linearityChart, traces, layout, plotConfig());
  }

  function appendStatisticCell(row, value, digits, sampleNote = '', unavailable = false) {
    const cell = makeCell(value === null ? (unavailable ? '이용 불가' : '—') : formatNumber(value, digits), 'num');
    if (unavailable) cell.classList.add('metric-unavailable');
    if (sampleNote) {
      const note = document.createElement('small');
      note.className = 'result-subtext';
      note.textContent = sampleNote;
      cell.appendChild(note);
    }
    row.appendChild(cell);
  }

  function renderStatistics(grouped) {
    if (!elements.statsRows) return;
    const fragment = document.createDocumentFragment();
    const known = grouped.filter(groupedRow => groupedRow.concentration !== null);
    if (known.length === 0) {
      const row = document.createElement('tr');
      const cell = makeCell('통계를 계산할 농도 입력 결과가 없습니다.');
      cell.colSpan = 14;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      for (const groupedRow of known) {
        const row = document.createElement('tr');
        row.appendChild(makeCell(formatConcentration(groupedRow.concentration), 'num'));
        row.appendChild(makeCell(String(groupedRow.n), 'num'));
        for (const metric of DASHBOARD_METRICS) {
          const summary = groupedRow.metrics[metric];
          const finiteSampleNote = summary.n === groupedRow.n ? '' : `유효 n=${summary.n}`;
          appendStatisticCell(row, summary.mean, 4, finiteSampleNote, summary.n === 0);
          appendStatisticCell(row, summary.sd, 4);
          appendStatisticCell(row, summary.cv, 2);
        }
        fragment.appendChild(row);
      }
    }
    elements.statsRows.replaceChildren(fragment);
  }

  function renderMetricAvailability(selected) {
    if (!elements.metricAvailability) return;
    const messages = [];
    for (const metric of DASHBOARD_METRICS) {
      const missing = selected.filter(row => !stats.finiteNumber(row[metric]));
      if (missing.length === 0) continue;
      const reasons = [...new Set(missing.map(row => metricUnavailableReason(row, metric)))];
      messages.push(`${metricLabels[metric]} ${missing.length}개 이용 불가: ${reasons.join(' / ')}`);
    }
    elements.metricAvailability.hidden = messages.length === 0;
    elements.metricAvailability.textContent = messages.join(' · ');
  }

  function renderAnalysis() {
    if (!stats) return;
    const selected = selectedRows().map(displayedRow);
    const grouped = stats.group(selected);
    const result = stats.regression(grouped, state.metric);
    const lodResult = stats.lod(selected, state.metric, result);

    renderBarChart(grouped);
    renderLinearityChart(selected, grouped, result);
    renderStatistics(grouped);
    renderMetricAvailability(selected);

    if (elements.r2) elements.r2.textContent = result.r2 === null ? '—' : formatNumber(result.r2, 4);
    if (elements.regressionEquation) elements.regressionEquation.textContent = regressionEquation(result);
    if (elements.regressionN) elements.regressionN.textContent = String(result.n);
    if (elements.regressionLevels) elements.regressionLevels.textContent = String(result.levels);
    if (elements.regressionReplicates) {
      const counts = grouped.filter(group => group.concentration !== null && group.metrics[state.metric].mean !== null).map(group => group.metrics[state.metric].n);
      const min = Math.min(...counts), max = Math.max(...counts);
      elements.regressionReplicates.textContent = !counts.length ? '—' : min === max ? String(min) : `${min}–${max}`;
    }
    if (elements.axisNote) {
      const logarithmic = state.concentrationScale === 'log';
      const omitted = selected.filter(row => stats.finiteNumber(row.concentration) && row.concentration <= 0 && stats.finiteNumber(row[state.metric])).length;
      elements.axisNote.hidden = !logarithmic;
      elements.axisNote.textContent = logarithmic ? `로그 축에서는 0 이하 농도 ${omitted}개를 표시하지 않습니다. 회귀식·R²·통계는 원래 농도 기준으로 유지됩니다.` : '';
    }
    if (elements.lod) elements.lod.textContent = lodResult ? `${formatNumber(lodResult.value, 4)} pg/mL` : '—';
    if (elements.lodNote) {
      const count = selected.filter(row => row.concentration === 0 && stats.finiteNumber(row[state.metric])).length;
      elements.lodNote.textContent = lodResult
        ? `0 농도 Negative n=${lodResult.negativeN} · 기준 Index ${formatNumber(lodResult.threshold, 4)} (평균+3.3 SD) · 검증된 LOD가 아닙니다.`
        : `선택된 0 농도 Negative n=${count} · 반복 3개 이상, SD > 0 및 유효한 양의 회귀 기울기가 필요합니다.`;
    }
  }

  function dispatchSelection() {
    const target = elements.dashboard || document;
    const rows = selectedRows();
    target.dispatchEvent(new CustomEvent('indexcal:selection', {
      bubbles: true,
      detail: {rows, count: rows.length},
    }));
  }

  function renderAll(notify) {
    renderResultRows();
    updateSelectionControls();
    renderAnalysis();
    if (notify) dispatchSelection();
  }

  function onResultChange(event) {
    const control = event.target;
    const index = Number(control && control.dataset && control.dataset.index);
    if (!Number.isInteger(index) || index < 0 || index >= state.rows.length) return;
    const row = state.rows[index];
    const key = rowKey(row, index);

    if (control.matches('[data-select]')) {
      if (!isSucceeded(row)) return;
      if (control.checked) state.selected.add(key);
      else state.selected.delete(key);
    } else {
      return;
    }

    updateSelectionControls();
    renderAnalysis();
    dispatchSelection();
  }

  function selectAll(checked) {
    state.rows.forEach((row, index) => {
      if (!isSucceeded(row)) return;
      const key = rowKey(row, index);
      if (checked) state.selected.add(key);
      else state.selected.delete(key);
    });
    renderAll(true);
  }

  function bindEvents() {
    if (elements.resultRows) elements.resultRows.addEventListener('change', onResultChange);
    document.getElementById('result-view')?.addEventListener('change', event => {
      state.resultView = event.target.value === 'stored' ? 'stored' : 'raw';
      renderAll(true);
    });
    document.getElementById('open-scenarios')?.addEventListener('click', () => {
      const panel = document.getElementById('scenario-panel');
      if (panel) {
        panel.open = true;
        panel.scrollIntoView({block: 'start'});
      }
    });
    document.getElementById('open-experiment-parameters')?.addEventListener('click', () => {
      const panel = document.getElementById('index-comparison-panel');
      if (panel) {
        panel.open = true;
        panel.scrollIntoView({block: 'start'});
      }
    });
    if (elements.resultSort) elements.resultSort.addEventListener('change', () => {
      state.resultSort = elements.resultSort.value;
      renderResultRows();
    });
    if (elements.concentrationScale) elements.concentrationScale.addEventListener('change', () => {
      state.concentrationScale = elements.concentrationScale.value === 'log' ? 'log' : 'linear';
      renderAnalysis();
    });
    if (elements.selectAll) {
      if (elements.selectAll instanceof HTMLInputElement && elements.selectAll.type === 'checkbox') {
        elements.selectAll.addEventListener('change', () => selectAll(elements.selectAll.checked));
      } else {
        elements.selectAll.addEventListener('click', event => {
          event.preventDefault();
          selectAll(true);
        });
      }
    }
    if (elements.clearResults) {
      elements.clearResults.addEventListener('click', event => {
        event.preventDefault();
        selectAll(false);
      });
    }
    if (elements.metricPicker) {
      elements.metricPicker.addEventListener('click', event => {
        const button = event.target.closest('[data-metric]');
        if (!button || !elements.metricPicker.contains(button)) return;
        const metric = button.dataset.metric;
        if (!DASHBOARD_METRICS.includes(metric)) return;
        event.preventDefault();
        state.metric = metric;
        elements.metricPicker.querySelectorAll('[data-metric]').forEach(candidate => {
          const active = candidate === button;
          candidate.classList.toggle('active', active);
          candidate.setAttribute('aria-pressed', String(active));
        });
        renderAnalysis();
      });
    }
  }

  function parseInitialRows() {
    const data = document.getElementById('dashboard-data');
    if (!data) return [];
    try {
      const parsed = JSON.parse(data.textContent);
      return Array.isArray(parsed) ? parsed : [];
    } catch (_error) {
      return [];
    }
  }

  function initialize() {
    elements = {
      dashboard: document.getElementById('dashboard'),
      resultRows: document.getElementById('result-rows'),
      resultSort: document.getElementById('result-sort'),
      selectedCount: document.getElementById('selected-count'),
      selectAll: document.getElementById('select-all'),
      clearResults: document.getElementById('clear-results'),
      barChart: document.getElementById('bar-chart'),
      linearityChart: document.getElementById('linearity-chart'),
      statsRows: document.getElementById('stats-rows'),
      metricPicker: document.getElementById('metric-picker'),
      r2: document.getElementById('r2'),
      regressionEquation: document.getElementById('regression-equation'),
      regressionN: document.getElementById('regression-n'),
      regressionLevels: document.getElementById('regression-levels'),
      regressionReplicates: document.getElementById('regression-replicates'),
      concentrationScale: document.getElementById('concentration-scale'),
      axisNote: document.getElementById('axis-note'),
      lod: document.getElementById('lod'),
      lodNote: document.getElementById('lod-note'),
      metricAvailability: document.getElementById('metric-availability-note'),
    };
    if (!elements.dashboard) return;

    const experimentPanel = document.getElementById('index-comparison-panel');
    // Let the experiment module initialize its Plotly placeholders while the
    // panel is measurable, then collapse the optional controls by default.
    if (experimentPanel) {
      const collapseExperimentPanel = () => { experimentPanel.open = false; };
      if (document.readyState === 'complete') root.setTimeout(collapseExperimentPanel, 0);
      else root.addEventListener('load', collapseExperimentPanel, {once: true});
    }
    if (elements.resultSort) state.resultSort = elements.resultSort.value;
    if (!state.externallyReplaced) setRows(parseInitialRows());
    const activeMetric = elements.metricPicker && elements.metricPicker.querySelector('[data-metric].active');
    if (activeMetric && DASHBOARD_METRICS.includes(activeMetric.dataset.metric)) {
      state.metric = activeMetric.dataset.metric;
    }
    if (elements.metricPicker) {
      elements.metricPicker.querySelectorAll('[data-metric]').forEach(button => {
        const active = button.dataset.metric === state.metric;
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', String(active));
      });
    }
    state.initialized = true;
    bindEvents();
    renderAll(true);
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true});
  else initialize();
}(window));
