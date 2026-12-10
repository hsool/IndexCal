(function (root) {
  'use strict';

  const stats = root.IndexCalStats;
  const MAX_RUNS = 100;
  const METHODS = Object.freeze([
    {key: 'index_original', label: 'Norm. RSF', color: '#64748b'},
    {key: 'index_k_adjusted', label: 'K 보정 RSF', color: '#2871ce'},
    {key: 'index_soft_k', label: 'Soft-K RSF', color: '#8b5cf6'},
    {key: 'index_t50', label: 'T50 지수', color: '#118578'},
  ]);
  const RESULT_FIELDS = Object.freeze([
    'run_id', 'source_id', 'batch_id', 'filename', 'serial', 'channel', 'concentration',
    'index_original', 'index_k_adjusted', 'index_soft_k', 'index_t50', 'raw_delta_t50',
    'soft_k_test', 'soft_k_ref', 'soft_min_r2', 'error',
  ]);

  const state = {
    selectedRows: [],
    selectionSignature: '',
    response: null,
    stale: false,
    busy: false,
    generation: 0,
    controller: null,
    requestError: '',
    resultSort: 'serial:asc',
  };
  let elements = {};

  function finite(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function formatNumber(value, digits) {
    if (!finite(value)) return '사용 불가';
    if (Object.is(value, -0)) value = 0;
    const absolute = Math.abs(value);
    if (absolute !== 0 && (absolute >= 1000000 || absolute < Math.pow(10, -digits))) {
      return value.toExponential(Math.max(1, digits - 1));
    }
    return value.toFixed(digits).replace(/(?:\.0+|(\.\d*?[1-9])0+)$/, '$1');
  }

  function displayText(value, fallback) {
    return value === undefined || value === null || value === '' ? fallback : String(value);
  }

  function makeCell(text, className) {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = text;
    return cell;
  }

  function metricCell(value, digits) {
    return makeCell(finite(value) ? formatNumber(value, digits) : '사용 불가', finite(value) ? 'num' : 'num scenario-unavailable');
  }

  function readSelectedRows() {
    const dashboard = root.IndexCalDashboard;
    if (!dashboard || typeof dashboard.selectedRows !== 'function') return [];
    const rows = dashboard.selectedRows();
    return Array.isArray(rows) ? rows.filter(row => row && typeof row === 'object') : [];
  }

  function selectedSignature(rows) {
    return JSON.stringify(rows.map(row => [row.run_id ?? null, row.source_id ?? null, row.item_id ?? null]));
  }

  function sourceKey(row) {
    if (row.source_id === undefined || row.source_id === null || row.source_id === '') return null;
    return `${typeof row.source_id}:${String(row.source_id)}`;
  }

  function selectionValidation() {
    if (!state.selectedRows.length) return '비교할 성공 결과를 선택하세요.';
    const runIds = new Set();
    const sources = new Set();
    for (const row of state.selectedRows) {
      if (!Number.isInteger(row.run_id) || row.run_id <= 0) {
        return '분석 번호가 없는 결과는 실험 지수를 계산할 수 없습니다.';
      }
      if (runIds.has(row.run_id)) {
        return '같은 분석 결과가 중복 선택되었습니다. 중복 선택을 해제하세요.';
      }
      runIds.add(row.run_id);
      const key = sourceKey(row);
      if (key !== null && sources.has(key)) {
        return '같은 원본의 여러 분석 버전이 선택되었습니다. 원본마다 한 버전만 선택하세요.';
      }
      if (key !== null) sources.add(key);
    }
    if (runIds.size > MAX_RUNS) return `한 번에 최대 ${MAX_RUNS}개의 고유 분석 결과를 계산할 수 있습니다.`;
    return '';
  }

  function parameterValues() {
    const gamma = elements.gamma.valueAsNumber;
    const softLambda = elements.softLambda.valueAsNumber;
    if (!finite(gamma) || gamma < 0 || gamma > 1) {
      throw new Error('γ는 0 이상 1 이하의 숫자여야 합니다.');
    }
    if (!finite(softLambda) || softLambda < 0 || softLambda > 10) {
      throw new Error('λ는 0 이상 10 이하의 숫자여야 합니다.');
    }
    return {gamma, soft_lambda: softLambda};
  }

  function setRequestStatus(message, isError) {
    elements.requestStatus.textContent = message || '';
    elements.requestStatus.classList.toggle('warn', Boolean(isError));
  }

  function invalidate(reason) {
    const wasBusy = state.busy;
    state.generation += 1;
    if (state.controller) state.controller.abort();
    state.controller = null;
    state.busy = false;
    state.requestError = '';
    if (state.response) state.stale = true;
    if (state.response) {
      setRequestStatus(`${reason} 변경으로 현재 미리보기가 만료되었습니다. 다시 계산하세요.`, false);
    } else if (wasBusy) {
      setRequestStatus(`${reason} 변경으로 계산을 취소했습니다.`, false);
    } else {
      setRequestStatus('', false);
    }
    renderAll();
  }

  function setNotice(message, style) {
    elements.message.hidden = !message;
    elements.message.textContent = message || '';
    elements.message.classList.toggle('error', style === 'error');
    elements.message.classList.toggle('readonly', style === 'readonly');
  }

  function renderNotice() {
    if (state.requestError) {
      setNotice(state.requestError, 'error');
      return;
    }
    if (state.response && state.stale) {
      setNotice('선택 결과 또는 계산 조건이 변경되어 아래 미리보기가 만료되었습니다. 현재 선택과 조건으로 다시 계산하세요.', 'readonly');
      return;
    }
    const validation = selectionValidation();
    if (validation) {
      setNotice(validation, state.selectedRows.length ? 'error' : 'normal');
      return;
    }
    setNotice('', 'normal');
  }

  function renderControls() {
    elements.selectionCount.textContent = `${state.selectedRows.length}개 선택`;
    elements.calculate.disabled = state.busy || !elements.url;
    elements.calculate.textContent = state.busy ? '계산 중…' : state.response ? '재계산' : '계산';
    elements.progress.hidden = !state.busy;
    elements.exportCsv.disabled = state.busy || state.stale || !state.response;
    if (!state.response) {
      elements.methodVersion.textContent = '계산 전';
      elements.methodVersion.classList.remove('warn');
      return;
    }
    const response = state.response;
    elements.methodVersion.textContent = `버전 ${response.method_version} · γ ${formatNumber(response.gamma, 6)} · λ ${formatNumber(response.soft_lambda, 6)}${state.stale ? ' · 만료됨' : ''}`;
    elements.methodVersion.classList.toggle('warn', state.stale);
  }

  function softKDiagnostic(result) {
    const parts = [];
    if (finite(result.soft_k_test) || finite(result.soft_k_ref)) {
      parts.push(`K ${finite(result.soft_k_test) ? formatNumber(result.soft_k_test, 5) : '—'} / ${finite(result.soft_k_ref) ? formatNumber(result.soft_k_ref, 5) : '—'}`);
    }
    if (finite(result.soft_k_test) && finite(result.soft_k_ref)) {
      parts.push(`ΔK ${formatNumber(result.soft_k_test - result.soft_k_ref, 5)}`);
    }
    if (finite(result.soft_min_r2)) parts.push(`최소 R² ${formatNumber(result.soft_min_r2, 5)}`);
    return parts.join(' · ');
  }

  function renderResults() {
    const dashboard = root.IndexCalDashboard;
    dashboard.updateSortHeaders(elements.resultHead, state.resultSort);
    const fragment = document.createDocumentFragment();
    if (!state.response) {
      const row = document.createElement('tr');
      const cell = makeCell(state.busy ? '선택 결과의 실험 지수를 계산하고 있습니다.' : '계산된 실험 지수가 없습니다.');
      cell.colSpan = 13;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      for (const [batchId, entries] of dashboard.groupResults(state.response.results, state.resultSort)) {
        fragment.appendChild(dashboard.batchHeader(batchId, entries, 13, 'comparison-batch-header'));
        for (const {row: result} of entries) {
          const row = document.createElement('tr');
          row.dataset.runId = String(result.run_id);
          row.dataset.batchId = batchId ?? '';
          row.appendChild(makeCell(Number.isInteger(result.run_id) ? `#${result.run_id}` : '사용 불가'));
          row.appendChild(makeCell(displayText(result.filename, '이름 없음')));
          const source = result.source_id === undefined || result.source_id === null ? '원본 —' : `원본 #${result.source_id}`;
          const batch = result.batch_id === undefined || result.batch_id === null ? '배치 —' : `배치 #${result.batch_id}`;
          row.appendChild(makeCell(`${source} · ${batch}`));
          row.appendChild(makeCell(displayText(result.serial, '—')));
          row.appendChild(makeCell(displayText(result.channel, '—')));
          row.appendChild(metricCell(result.concentration, 6));
          METHODS.forEach(method => row.appendChild(metricCell(result[method.key], 5)));
          row.appendChild(metricCell(result.raw_delta_t50, 5));
          const diagnostic = softKDiagnostic(result);
          row.appendChild(makeCell(diagnostic || '—', diagnostic ? '' : 'scenario-unavailable'));
          const primaryMissing = METHODS.some(method => !finite(result[method.key]));
          const error = typeof result.error === 'string' && result.error.trim() ? result.error.trim() : '';
          row.appendChild(makeCell(error || (primaryMissing ? '일부 지수 사용 불가' : '완료'), error || primaryMissing ? 'scenario-unavailable' : 'good'));
          fragment.appendChild(row);
        }
      }
    }
    elements.resultRows.replaceChildren(fragment);
  }

  function commonRows() {
    if (!state.response) return [];
    return state.response.results.filter(result => {
      const failed = typeof result.error === 'string' && result.error.trim();
      return !failed && finite(result.concentration) && METHODS.every(method => finite(result[method.key]));
    });
  }

  function sampleSummary(rows, key) {
    return stats.summarize(rows.map(row => row[key]));
  }

  function concentrationGroups(rows) {
    const grouped = new Map();
    for (const row of rows) {
      if (!grouped.has(row.concentration)) grouped.set(row.concentration, []);
      grouped.get(row.concentration).push(row);
    }
    return [...grouped.entries()]
      .sort(([left], [right]) => left - right)
      .map(([concentration, members]) => ({
        concentration,
        n: members.length,
        metrics: Object.fromEntries(METHODS.map(method => [method.key, sampleSummary(members, method.key)])),
      }));
  }

  function renderStatistics() {
    const common = commonRows();
    const total = state.response ? state.response.results.length : 0;
    const excluded = total - common.length;
    elements.commonCount.textContent = state.response
      ? `공통 유한 결과 ${common.length}개 · 제외 ${excluded}개${state.stale ? ' · 재계산 필요' : ''}`
      : '공통 유한 결과 0개';

    const groups = concentrationGroups(common);
    const fragment = document.createDocumentFragment();
    if (!groups.length) {
      const row = document.createElement('tr');
      const cell = makeCell('통계에 사용할 공통 유한 결과가 없습니다.');
      cell.colSpan = 10;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      for (const group of groups) {
        const row = document.createElement('tr');
        row.appendChild(makeCell(formatNumber(group.concentration, 6), 'num'));
        row.appendChild(makeCell(String(group.n), 'num'));
        METHODS.forEach(method => {
          const summary = group.metrics[method.key];
          row.appendChild(makeCell(formatNumber(summary.mean, 5), 'num'));
          row.appendChild(makeCell(finite(summary.sd) ? formatNumber(summary.sd, 5) : '—', 'num'));
        });
        fragment.appendChild(row);
      }
    }
    elements.statsRows.replaceChildren(fragment);
    const regressionRow = document.createElement('tr');
    const label = makeCell('농도별 평균 회귀 R²', 'num');
    label.colSpan = 2;
    regressionRow.appendChild(label);
    for (const method of METHODS) {
      // Reuse the dashboard's concentration-mean regression for each candidate.
      const projected = groups.map(group => ({concentration: group.concentration,
        metrics: {index_original: group.metrics[method.key]}}));
      const regression = stats.regression(projected, 'index_original');
      const cell = makeCell(finite(regression.r2) ? formatNumber(regression.r2, 4) : '—', 'num');
      cell.colSpan = 2;
      regressionRow.appendChild(cell);
    }
    elements.regressionRows.replaceChildren(regressionRow);
    renderChart(groups);
  }

  function chartLayout(title) {
    return {
      title: {text: title, font: {size: 15}},
      autosize: true,
      height: 340,
      margin: {l: 58, r: 22, t: 52, b: 75},
      paper_bgcolor: '#ffffff',
      plot_bgcolor: '#ffffff',
      font: {family: 'system-ui, sans-serif', size: 12, color: '#536174'},
      xaxis: {title: {text: '농도 (pg/mL)'}, type: 'category', automargin: true, gridcolor: '#eef1f4'},
      yaxis: {title: {text: 'Index'}, rangemode: 'tozero', automargin: true, gridcolor: '#e5e9ee'},
      legend: {orientation: 'h', y: 1.12, x: 1, xanchor: 'right'},
      barmode: 'group',
      shapes: [{
        type: 'line', xref: 'paper', x0: 0, x1: 1, yref: 'y', y0: 1, y1: 1,
        line: {color: '#64748b', width: 1, dash: 'dot'},
      }],
    };
  }

  function plotConfig() {
    return {responsive: true, displaylogo: false};
  }

  function renderNoData(message) {
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.barChart.textContent = message;
      return;
    }
    const layout = chartLayout('농도별 평균 ± 표본 SD');
    layout.xaxis.visible = false;
    layout.yaxis.visible = false;
    layout.shapes = [];
    layout.annotations = [{
      text: message, showarrow: false, x: 0.5, y: 0.5, xref: 'paper', yref: 'paper',
      font: {color: '#64748b', size: 14},
    }];
    root.Plotly.react(elements.barChart, [], layout, plotConfig());
  }

  function renderChart(groups) {
    if (!groups.length) {
      renderNoData('농도가 입력된 공통 유한 결과가 없습니다.');
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.barChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }
    const traces = METHODS.map(method => ({
      type: 'bar',
      name: method.label,
      x: groups.map(group => String(group.concentration)),
      y: groups.map(group => group.metrics[method.key].mean),
      marker: {color: method.color},
      error_y: {
        type: 'data', symmetric: true, visible: true,
        array: groups.map(group => finite(group.metrics[method.key].sd) ? group.metrics[method.key].sd : NaN),
        color: method.color, thickness: 1.2,
      },
      hovertemplate: `${method.label}<br>농도 %{x}<br>평균 %{y:.5f}<extra></extra>`,
    }));
    const title = `농도별 평균 ± 표본 SD${state.stale ? ' (만료된 미리보기)' : ''}`;
    root.Plotly.react(elements.barChart, traces, chartLayout(title), plotConfig());
  }

  function renderAll() {
    renderControls();
    renderNotice();
    renderResults();
    renderStatistics();
  }

  async function responsePayload(response) {
    const text = await response.text();
    if (!text) return null;
    try {
      return JSON.parse(text);
    } catch (_error) {
      return null;
    }
  }

  function normalizeResponse(payload, requestedRunIds) {
    if (!payload || typeof payload !== 'object' || !finite(payload.gamma) || !finite(payload.soft_lambda)
        || typeof payload.method_version !== 'string' || !payload.method_version.trim()
        || !Array.isArray(payload.results)) {
      throw new Error('서버의 실험 지수 응답 형식이 올바르지 않습니다.');
    }
    const requested = new Set(requestedRunIds);
    const seen = new Set();
    const results = payload.results.map(item => {
      if (!item || typeof item !== 'object' || !Number.isInteger(item.run_id)
          || !requested.has(item.run_id) || seen.has(item.run_id)
          || (item.error !== null && item.error !== undefined && typeof item.error !== 'string')) {
        throw new Error('서버의 실험 지수 결과가 요청한 분석 목록과 일치하지 않습니다.');
      }
      seen.add(item.run_id);
      return Object.fromEntries(RESULT_FIELDS.map(field => [field, item[field] ?? null]));
    });
    if (seen.size !== requested.size) {
      throw new Error('서버가 선택한 일부 분석 결과를 반환하지 않았습니다.');
    }
    return {
      gamma: payload.gamma,
      soft_lambda: payload.soft_lambda,
      method_version: payload.method_version,
      results,
    };
  }

  async function calculate(event) {
    event.preventDefault();
    if (state.busy) return;
    const validation = selectionValidation();
    if (validation) {
      state.requestError = validation;
      setRequestStatus(validation, true);
      renderAll();
      return;
    }
    let parameters;
    try {
      parameters = parameterValues();
    } catch (error) {
      state.requestError = error instanceof Error ? error.message : '계산 조건을 확인하세요.';
      setRequestStatus(state.requestError, true);
      renderAll();
      return;
    }

    const runIds = state.selectedRows.map(row => row.run_id);
    const payload = {run_ids: runIds, gamma: parameters.gamma, soft_lambda: parameters.soft_lambda};
    const token = ++state.generation;
    const controller = typeof root.AbortController === 'function' ? new root.AbortController() : null;
    state.controller = controller;
    state.busy = true;
    state.requestError = '';
    if (state.response) state.stale = true;
    setRequestStatus(`선택한 ${runIds.length}개 결과의 네 지수를 계산하고 있습니다.`, false);
    renderAll();

    try {
      const response = await root.fetch(elements.url, {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json',
          'X-CSRFToken': elements.csrf,
        },
        body: JSON.stringify(payload),
        signal: controller ? controller.signal : undefined,
      });
      const responseBody = await responsePayload(response);
      if (token !== state.generation) return;
      if (!response.ok) {
        const message = responseBody && typeof responseBody.error === 'string'
          ? responseBody.error : '실험 지수를 계산하지 못했습니다.';
        throw new Error(message);
      }
      state.response = normalizeResponse(responseBody, runIds);
      state.stale = false;
      state.requestError = '';
      const failed = state.response.results.filter(result => typeof result.error === 'string' && result.error.trim()).length;
      setRequestStatus(`${state.response.results.length}개 결과 계산을 완료했습니다.${failed ? ` 실패 ${failed}개를 확인하세요.` : ''}`, Boolean(failed));
    } catch (error) {
      if (token !== state.generation || (error && error.name === 'AbortError')) return;
      state.requestError = error instanceof Error ? error.message : '실험 지수를 계산하지 못했습니다.';
      setRequestStatus(state.requestError, true);
    } finally {
      if (token === state.generation) {
        state.busy = false;
        state.controller = null;
        renderAll();
      }
    }
  }

  function spreadsheetText(value) {
    const text = value === undefined || value === null ? '' : String(value);
    return /^(?:\s*[=+\-@]|[\t\r])/.test(text) ? `'${text}` : text;
  }

  function csvCell(value) {
    const text = typeof value === 'number' && Number.isFinite(value) ? String(value) : spreadsheetText(value);
    return `"${text.replace(/"/g, '""')}"`;
  }

  function exportCsv() {
    if (!state.response || state.stale || state.busy) return;
    const header = ['gamma', 'soft_lambda', 'method_version'].concat(RESULT_FIELDS);
    const rows = [header];
    for (const result of state.response.results) {
      rows.push([
        state.response.gamma,
        state.response.soft_lambda,
        state.response.method_version,
        ...RESULT_FIELDS.map(field => result[field]),
      ]);
    }
    const csv = `\uFEFF${rows.map(row => row.map(csvCell).join(',')).join('\r\n')}\r\n`;
    const url = URL.createObjectURL(new Blob([csv], {type: 'text/csv;charset=utf-8'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'indexcal-index-comparison.csv';
    document.body.appendChild(link);
    link.click();
    link.remove();
    root.setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  function onSelectionChanged() {
    const rows = readSelectedRows();
    const signature = selectedSignature(rows);
    state.selectedRows = rows;
    if (signature !== state.selectionSignature) {
      state.selectionSignature = signature;
      invalidate('선택 결과');
    } else {
      renderAll();
    }
  }

  function bindEvents() {
    elements.form.addEventListener('submit', calculate);
    elements.resultHead.addEventListener('click', event => {
      const button = event.target.closest('button[data-comparison-sort]');
      if (!button) return;
      state.resultSort = root.IndexCalDashboard.toggleSort(state.resultSort, button.dataset.comparisonSort);
      renderResults();
    });
    elements.dashboard.addEventListener('indexcal:selection', onSelectionChanged);
    elements.gamma.addEventListener('input', () => invalidate('γ'));
    elements.softLambda.addEventListener('input', () => invalidate('λ'));
    elements.exportCsv.addEventListener('click', exportCsv);
    elements.panel.addEventListener('toggle', () => {
      const plots = root.Plotly && root.Plotly.Plots;
      if (elements.panel.open && elements.barChart._fullLayout && elements.barChart.getClientRects().length
          && plots && typeof plots.resize === 'function') {
        plots.resize(elements.barChart);
      }
    });
  }

  function initialize() {
    elements = {
      panel: document.getElementById('index-comparison-panel'),
      dashboard: document.getElementById('dashboard'),
      form: document.getElementById('index-comparison-form'),
      gamma: document.getElementById('index-comparison-gamma'),
      softLambda: document.getElementById('index-comparison-soft-lambda'),
      calculate: document.getElementById('index-comparison-calculate'),
      progress: document.getElementById('index-comparison-progress'),
      requestStatus: document.getElementById('index-comparison-request-status'),
      message: document.getElementById('index-comparison-message'),
      selectionCount: document.getElementById('index-comparison-selection-count'),
      methodVersion: document.getElementById('index-comparison-method-version'),
      exportCsv: document.getElementById('index-comparison-export-csv'),
      resultHead: document.getElementById('index-comparison-result-head'),
      resultRows: document.getElementById('index-comparison-result-rows'),
      commonCount: document.getElementById('index-comparison-common-count'),
      barChart: document.getElementById('index-comparison-bar-chart'),
      statsRows: document.getElementById('index-comparison-stats-rows'),
      regressionRows: document.getElementById('index-comparison-regression-rows'),
      url: '',
      csrf: '',
    };
    if (!elements.panel || !elements.dashboard || !elements.form || !stats || typeof stats.summarize !== 'function') return;
    elements.url = elements.form.dataset.url || '';
    elements.csrf = (document.getElementById('dashboard-csrf') || {}).value || '';
    state.selectedRows = readSelectedRows();
    state.selectionSignature = selectedSignature(state.selectedRows);
    if (!elements.url) {
      state.requestError = '실험 지수 API 주소를 확인할 수 없습니다.';
      setRequestStatus(state.requestError, true);
    }
    bindEvents();
    renderAll();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true});
  else initialize();
}(window));
