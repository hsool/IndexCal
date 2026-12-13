(function (root) {
  'use strict';

  const stats = root.IndexCalStats;
  const MAX_CONDITIONS = 5;
  const METRIC_LABELS = Object.freeze({
    index_original: 'Norm. RSF',
    index_t50: 'ΔT50',
    index_auc: 'ΔAUC',
  });
  const MODE_LABELS = Object.freeze({
    stored: '현재 저장값',
    uncorrected: '무보정 α=1',
    unregistered: '보정 미적용 α=1',
    latest: '최신 보정',
    history: '이력 지정',
    manual: '공통 수동 α',
    per_channel: '채널별 수동 α',
  });
  const COLORS = Object.freeze(['#2871ce', '#118578', '#8b5cf6', '#d97706', '#c2416c']);

  const state = {
    selectedRows: [],
    conditions: [],
    revisions: [],
    scenarios: [],
    channelPairs: [],
    metric: 'index_t50',
    catalogLoaded: false,
    catalogLoading: false,
    requestBusy: false,
    renderedChannelMode: '',
    writable: false,
    nextCondition: 1,
    resultSort: 'serial:asc',
  };
  let elements = {};

  function finite(value) {
    return Boolean(stats && stats.finiteNumber(value));
  }

  function makeCell(text, className) {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = text;
    return cell;
  }

  function makeHeader(text, className) {
    const cell = document.createElement('th');
    if (className) cell.className = className;
    cell.textContent = text;
    return cell;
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

  function formatConcentration(value) {
    return finite(value) ? formatNumber(value, 6) : '미입력';
  }

  function readSelectedRows() {
    const rows = root.IndexCalSelectedFiles.selectedRows();
    return Array.isArray(rows) ? rows.filter(row => row && typeof row === 'object') : [];
  }

  function sourceKey(row) {
    if (row.source_id === undefined || row.source_id === null || row.source_id === '') return null;
    return `${typeof row.source_id}:${String(row.source_id)}`;
  }

  function duplicateSources(rows) {
    const counts = new Map();
    for (const row of rows) {
      const key = sourceKey(row);
      if (key !== null) counts.set(key, (counts.get(key) || 0) + 1);
    }
    return new Set([...counts.entries()].filter(([, count]) => count > 1).map(([key]) => key));
  }

  function hasDuplicateRunIds(rows) {
    const seen = new Set();
    for (const row of rows) {
      if (!Number.isInteger(row.run_id)) continue;
      const key = String(row.run_id);
      if (seen.has(key)) return true;
      seen.add(key);
    }
    return false;
  }

  function baseResults() {
    return state.selectedRows.map(row => Object.assign({}, row));
  }

  function uncorrectedResults() {
    return state.selectedRows.map(row => Object.assign({}, row, {
      alpha: 1,
      revision_id: null,
      alpha_mode: 'uncorrected',
      index_original: finite(row.index_original) ? row.index_original : null,
      index_t50: finite(row.uncorrected_t50) ? row.uncorrected_t50 : null,
      index_auc: finite(row.uncorrected_auc) ? row.uncorrected_auc : null,
    }));
  }

  function activeConditions() {
    return [{
      key: 'builtin:stored', id: null, idLabel: '기준', name: '현재 저장값',
      mode: 'stored', fixed: true, results: baseResults(),
    }, {
      key: 'builtin:uncorrected', id: null, idLabel: 'α=1', name: '무보정 α=1',
      mode: 'uncorrected', fixed: true, results: uncorrectedResults(),
    }].concat(state.conditions);
  }

  function conditionName(condition) {
    return condition.name || MODE_LABELS[condition.mode] || '이름 없는 조건';
  }

  function chartLabel(condition) {
    return conditionName(condition).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function conditionIdLabel(condition) {
    if (condition.idLabel) return condition.idLabel;
    if (Number.isInteger(condition.id)) return `#${condition.id}`;
    return condition.previewLabel || '미저장';
  }

  function conditionMap(condition) {
    const mapped = new Map();
    for (const row of condition.results || []) {
      if (!row || !Number.isInteger(row.run_id)) continue;
      const key = String(row.run_id);
      if (!mapped.has(key)) mapped.set(key, row);
    }
    return mapped;
  }

  function normalizeCondition(payload) {
    if (!payload || typeof payload !== 'object' || !Array.isArray(payload.results)) {
      throw new Error('조건 응답 형식을 확인할 수 없습니다.');
    }
    const seen = new Set();
    const results = [];
    for (const candidate of payload.results) {
      if (!candidate || typeof candidate !== 'object' || !Number.isInteger(candidate.run_id)) {
        throw new Error('조건 결과의 기준 분석 번호를 확인할 수 없습니다.');
      }
      const key = String(candidate.run_id);
      if (seen.has(key)) throw new Error('조건 결과에 같은 기준 분석이 중복되어 있습니다.');
      seen.add(key);
      results.push(Object.assign({}, candidate));
    }
    const sequence = state.nextCondition++;
    return {
      key: `condition:${sequence}`,
      id: Number.isInteger(payload.id) ? payload.id : null,
      previewLabel: `미저장 P${sequence}`,
      name: typeof payload.name === 'string' ? payload.name : '',
      mode: typeof payload.mode === 'string' ? payload.mode : '',
      created_at: typeof payload.created_at === 'string' ? payload.created_at : '',
      fixed: false,
      results,
    };
  }

  function selectedPairs() {
    const pairs = new Map();
    for (const row of state.selectedRows) {
      const serial = row.serial === undefined || row.serial === null ? '' : String(row.serial);
      const channel = row.channel === undefined || row.channel === null ? '' : String(row.channel);
      const key = `${serial}\u0000${channel}`;
      if (!pairs.has(key)) pairs.set(key, {serial, channel});
    }
    return [...pairs.values()];
  }

  function setRequestStatus(message, error) {
    if (!elements.requestStatus) return;
    elements.requestStatus.textContent = message || '';
    elements.requestStatus.classList.toggle('qc-error', Boolean(error));
    elements.requestStatus.classList.toggle('muted', !error);
  }

  function setMessage(message, error) {
    if (!elements.message) return;
    elements.message.hidden = !message;
    elements.message.textContent = message || '';
    elements.message.classList.toggle('error', Boolean(error));
  }

  function renderSavedOptions() {
    if (!elements.saved) return;
    const previous = elements.saved.value;
    const fragment = document.createDocumentFragment();
    const initial = document.createElement('option');
    initial.value = '';
    initial.textContent = state.scenarios.length ? '저장된 조건 선택' : '저장된 조건 없음';
    fragment.appendChild(initial);
    for (const scenario of state.scenarios) {
      if (!scenario || !Number.isInteger(scenario.id)) continue;
      const option = document.createElement('option');
      option.value = String(scenario.id);
      const name = typeof scenario.name === 'string' && scenario.name ? scenario.name : MODE_LABELS[scenario.mode] || '이름 없는 조건';
      option.textContent = `#${scenario.id} · ${name}`;
      fragment.appendChild(option);
    }
    elements.saved.replaceChildren(fragment);
    if ([...elements.saved.options].some(option => option.value === previous)) elements.saved.value = previous;
    if (elements.load) elements.load.disabled = state.requestBusy || !elements.saved.value;
  }

  async function responsePayload(response) {
    try {
      return await response.json();
    } catch (_error) {
      return null;
    }
  }

  async function fetchCatalog(force) {
    if (!elements.url || state.catalogLoading || (state.catalogLoaded && !force)) return;
    state.catalogLoading = true;
    setRequestStatus('저장된 조건과 보정 이력을 불러오는 중입니다.', false);
    try {
      const response = await root.fetch(elements.url, {headers: {Accept: 'application/json'}});
      const payload = await responsePayload(response);
      if (!response.ok) throw new Error(payload && typeof payload.error === 'string' ? payload.error : '조건 목록을 불러오지 못했습니다.');
      state.scenarios = payload && Array.isArray(payload.scenarios) ? payload.scenarios.slice() : [];
      state.revisions = payload && Array.isArray(payload.revisions) ? payload.revisions.slice() : [];
      state.catalogLoaded = true;
      renderSavedOptions();
      renderChannelFields();
      setRequestStatus('', false);
    } catch (error) {
      state.catalogLoaded = false;
      setRequestStatus(error instanceof Error ? error.message : '조건 목록을 불러오지 못했습니다.', true);
    } finally {
      state.catalogLoading = false;
    }
  }

  function revisionMatches(revision, pair) {
    return revision && String(revision.serial ?? '') === pair.serial && String(revision.channel ?? '') === pair.channel;
  }

  function pairKey(pair) {
    return `${pair.serial}\u0000${pair.channel}`;
  }

  function renderChannelFields() {
    if (!elements.mode || !elements.channelFields || !elements.manualField) return;
    const mode = elements.mode.value;
    const preserved = new Map();
    if (state.renderedChannelMode === mode) {
      elements.channelFields.querySelectorAll('[data-scenario-channel]').forEach(control => {
        const pair = state.channelPairs[Number(control.dataset.scenarioChannel)];
        if (pair) preserved.set(pairKey(pair), control.value);
      });
    }
    elements.manualField.hidden = mode !== 'manual';
    elements.channelFields.replaceChildren();
    state.channelPairs = selectedPairs();
    state.renderedChannelMode = mode;

    if (mode !== 'history' && mode !== 'per_channel') {
      elements.channelFields.hidden = true;
      return;
    }
    elements.channelFields.hidden = false;
    if (!state.channelPairs.length) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = '먼저 비교할 성공 결과를 선택하세요.';
      elements.channelFields.appendChild(empty);
      return;
    }

    const heading = document.createElement('p');
    heading.className = 'scenario-field-heading';
    heading.textContent = mode === 'history' ? '기기 · 채널별 보정 이력' : '기기 · 채널별 수동 α';
    elements.channelFields.appendChild(heading);

    for (const [index, pair] of state.channelPairs.entries()) {
      const label = document.createElement('label');
      label.textContent = `${pair.serial || '기기 미입력'} / ${pair.channel || '채널 미입력'}`;
      if (mode === 'history') {
        const select = document.createElement('select');
        select.dataset.scenarioChannel = String(index);
        const revisions = state.revisions.filter(revision => revisionMatches(revision, pair));
        const placeholder = document.createElement('option');
        placeholder.value = '';
        placeholder.textContent = state.catalogLoaded
          ? (revisions.length ? '보정 이력 선택' : '사용 가능한 이력 없음')
          : '보정 이력 불러오기 필요';
        select.appendChild(placeholder);
        for (const revision of revisions) {
          if (!Number.isInteger(revision.id)) continue;
          const option = document.createElement('option');
          option.value = String(revision.id);
          const version = revision.revision === undefined || revision.revision === null ? '버전 미상' : `v${String(revision.revision)}`;
          option.textContent = `${version} · α ${finite(revision.alpha) ? formatNumber(revision.alpha, 6) : '사용 불가'}`;
          select.appendChild(option);
        }
        if (preserved.has(pairKey(pair))) select.value = preserved.get(pairKey(pair));
        label.appendChild(select);
      } else {
        const input = document.createElement('input');
        input.type = 'number';
        input.min = '0.000001';
        input.step = 'any';
        input.inputMode = 'decimal';
        input.dataset.scenarioChannel = String(index);
        input.setAttribute('aria-label', `${pair.serial} ${pair.channel} 수동 알파`);
        if (preserved.has(pairKey(pair))) input.value = preserved.get(pairKey(pair));
        label.appendChild(input);
      }
      elements.channelFields.appendChild(label);
    }
  }

  function renderConditions(conditions) {
    if (!elements.conditionList) return;
    const fragment = document.createDocumentFragment();
    conditions.forEach(condition => {
      const card = document.createElement('div');
      card.className = 'scenario-condition';

      const title = document.createElement('strong');
      title.textContent = conditionName(condition);
      card.appendChild(title);

      const id = document.createElement('span');
      id.className = 'chip';
      id.textContent = conditionIdLabel(condition);
      card.appendChild(id);

      const detail = document.createElement('span');
      detail.className = 'muted';
      const mode = MODE_LABELS[condition.mode] || condition.mode || '방식 미상';
      detail.textContent = `${mode} · ${condition.results.length}개 결과`;
      card.appendChild(detail);

      if (condition.fixed) {
        const fixed = document.createElement('span');
        fixed.className = 'scenario-fixed';
        fixed.textContent = '고정 조건';
        card.appendChild(fixed);
      } else {
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'icon-button';
        remove.textContent = '제거';
        remove.setAttribute('aria-label', `${conditionName(condition)} 조건 제거`);
        remove.addEventListener('click', () => {
          state.conditions = state.conditions.filter(candidate => candidate.key !== condition.key);
          setRequestStatus('', false);
          renderAll();
        });
        card.appendChild(remove);
      }
      fragment.appendChild(card);
    });
    elements.conditionList.replaceChildren(fragment);
    if (elements.conditionCount) elements.conditionCount.textContent = `${conditions.length} / ${MAX_CONDITIONS}`;
  }

  function appendValueCell(row, value, digits) {
    const available = finite(value);
    const cell = makeCell(available ? formatNumber(value, digits) : '사용 불가', available ? 'num' : 'num scenario-unavailable');
    row.appendChild(cell);
  }

  function appendAlphaCell(row, result, mode) {
    if (!result || !finite(result.alpha)) {
      row.appendChild(makeCell('사용 불가', 'num scenario-unavailable'));
      return;
    }
    const cell = makeCell('', 'num scenario-alpha-cell');
    if (mode === 'unregistered') {
      cell.textContent = `${formatNumber(result.alpha, 6)} (보정 미적용)`;
      cell.title = '등록 여부와 관계없이 보정을 적용하지 않았습니다.';
    } else if (result.alpha_mode === 'unregistered') {
      cell.textContent = `${formatNumber(result.alpha, 6)} (미등록)`;
      cell.title = '등록된 보정값이 없어 α=1을 적용했습니다.';
    } else if (result.revision_id !== undefined && result.revision_id !== null) {
      cell.textContent = `${formatNumber(result.alpha, 6)} · 보정 #${String(result.revision_id)}`;
      cell.title = `보정 이력 ID #${String(result.revision_id)}`;
    } else {
      cell.textContent = formatNumber(result.alpha, 6);
    }
    row.appendChild(cell);
  }

  function renderResultHead(conditions) {
    const first = document.createElement('tr');
    const file = makeHeader('파일');
    file.rowSpan = 2;
    first.appendChild(file);
    const run = makeHeader('기준 분석');
    run.rowSpan = 2;
    first.appendChild(run);
    const device = makeHeader('기기');
    device.rowSpan = 2;
    device.dataset.sortField = 'serial';
    first.appendChild(device);
    const channel = makeHeader('채널');
    channel.rowSpan = 2;
    channel.dataset.sortField = 'channel';
    first.appendChild(channel);
    const concentration = makeHeader('농도', 'num');
    concentration.rowSpan = 2;
    concentration.dataset.sortField = 'concentration';
    first.appendChild(concentration);
    const original = makeHeader('Norm. RSF', 'num');
    original.rowSpan = 2;
    first.appendChild(original);
    for (const condition of conditions) {
      const group = makeHeader(`${conditionName(condition)} · ${conditionIdLabel(condition)}`, 'scenario-condition-heading');
      group.colSpan = 3;
      group.scope = 'colgroup';
      first.appendChild(group);
    }

    const second = document.createElement('tr');
    for (let index = 0; index < conditions.length; index += 1) {
      second.appendChild(makeHeader('α', 'num'));
      second.appendChild(makeHeader('ΔT50', 'num'));
      second.appendChild(makeHeader('ΔAUC', 'num'));
    }
    elements.resultHead.replaceChildren(first, second);
  }

  function renderResultTable(conditions, rebuildHead = true) {
    if (!elements.resultHead || !elements.resultRows) return;
    const dashboard = root.IndexCalDashboard;
    if (rebuildHead) renderResultHead(conditions);
    dashboard.updateSortHeaders(elements.resultHead, state.resultSort);
    const columns = 6 + conditions.length * 3;
    const maps = conditions.map(conditionMap);
    const duplicates = duplicateSources(state.selectedRows);
    const fragment = document.createDocumentFragment();
    if (!state.selectedRows.length) {
      const row = document.createElement('tr');
      const cell = makeCell('선택된 성공 결과가 없습니다.');
      cell.colSpan = columns;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      for (const [batchId, entries] of dashboard.groupResults(state.selectedRows, state.resultSort)) {
        fragment.appendChild(dashboard.batchHeader(batchId, entries, columns, 'comparison-batch-header'));
        for (const {row: base} of entries) {
          const row = document.createElement('tr');
          row.dataset.runId = String(base.run_id);
          row.dataset.batchId = batchId ?? '';
          if (duplicates.has(sourceKey(base))) row.classList.add('scenario-duplicate-source');
          row.appendChild(makeCell(base.filename ? String(base.filename) : '이름 없음'));
          row.appendChild(makeCell(Number.isInteger(base.run_id) ? `#${base.run_id}` : '사용 불가'));
          const serial = base.serial === undefined || base.serial === null || base.serial === '' ? '미입력' : String(base.serial);
          const channel = base.channel === undefined || base.channel === null || base.channel === '' ? '미입력' : String(base.channel);
          row.appendChild(makeCell(serial));
          row.appendChild(makeCell(channel));
          row.appendChild(makeCell(formatConcentration(base.concentration), 'num'));
          appendValueCell(row, base.index_original, 4);
          maps.forEach((map, index) => {
            const result = Number.isInteger(base.run_id) ? map.get(String(base.run_id)) : null;
            appendAlphaCell(row, result, conditions[index].mode);
            appendValueCell(row, result && result.index_t50, 4);
            appendValueCell(row, result && result.index_auc, 4);
          });
          fragment.appendChild(row);
        }
      }
    }
    elements.resultRows.replaceChildren(fragment);
  }

  function commonSelection(conditions) {
    const duplicateSourceIds = duplicateSources(state.selectedRows);
    if (duplicateSourceIds.size || hasDuplicateRunIds(state.selectedRows)) {
      return {rows: [], excluded: state.selectedRows.length, invalidDuplicate: true};
    }
    const maps = conditions.map(conditionMap);
    const common = [];
    for (const row of state.selectedRows) {
      if (!Number.isInteger(row.run_id)) continue;
      const key = String(row.run_id);
      if (maps.every(map => {
        const result = map.get(key);
        return result && finite(result[state.metric]);
      })) common.push(row);
    }
    return {rows: common, excluded: state.selectedRows.length - common.length, invalidDuplicate: false};
  }

  function renderComparisonNotice(common) {
    const selected = state.selectedRows.length;
    if (!selected) {
      setMessage('비교할 성공 결과를 선택하세요.', false);
    } else if (common.invalidDuplicate) {
      setMessage('같은 원본의 여러 분석 버전이 선택되었습니다. 중복 계산하지 않으므로 원본마다 비교할 버전을 하나만 선택하세요.', true);
    } else if (common.excluded > 0) {
      setMessage(`선택 ${selected}개 중 모든 활성 조건에 ${METRIC_LABELS[state.metric]} 값이 있는 정확한 공통 기준 분석은 ${common.rows.length}개입니다. ${common.excluded}개는 그래프와 통계에서 제외되며 표에는 사용 불가로 표시됩니다.`, false);
    } else {
      setMessage(`선택 ${selected}개 모두 활성 조건의 정확한 공통 기준 분석으로 비교합니다.`, false);
    }
    if (elements.commonCount) {
      elements.commonCount.textContent = `공통 ${common.rows.length}개 · 제외 ${common.excluded}개`;
    }
  }

  function rowsForCondition(condition, commonRows) {
    const map = conditionMap(condition);
    return commonRows.map(base => map.get(String(base.run_id))).filter(Boolean);
  }

  function chartLayout(title, yTitle) {
    return {
      title: {text: title, x: 0.04, xanchor: 'left'},
      autosize: true,
      height: 340,
      margin: {l: 58, r: 22, t: 58, b: 70},
      paper_bgcolor: '#ffffff',
      plot_bgcolor: '#ffffff',
      font: {family: 'system-ui, sans-serif', color: '#263445'},
      legend: {orientation: 'h', y: 1.17, x: 1, xanchor: 'right'},
      xaxis: {title: {text: '농도 (pg/mL)'}, automargin: true},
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
    const layout = chartLayout(title, '');
    layout.xaxis.visible = false;
    layout.yaxis.visible = false;
    layout.shapes = [];
    layout.annotations = [{
      text: message, showarrow: false, x: 0.5, y: 0.5, xref: 'paper', yref: 'paper',
      font: {color: '#64748b', size: 14},
    }];
    root.Plotly.react(element, [], layout, plotConfig());
  }

  function groupedForCondition(condition, commonRows) {
    const rows = rowsForCondition(condition, commonRows);
    return {rows, grouped: stats.group(rows)};
  }

  function renderBarChart(conditions, common) {
    if (!elements.barChart) return;
    if (!common.rows.length) {
      renderNoData(elements.barChart, '농도별 조건 비교', '공통으로 비교할 유효한 결과가 없습니다.');
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.barChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }
    const traces = [];
    conditions.forEach((condition, index) => {
      const known = groupedForCondition(condition, common.rows).grouped.filter(group => (
        group.concentration !== null && finite(group.metrics[state.metric].mean)
      ));
      if (!known.length) return;
      traces.push({
        type: 'bar',
        name: `${chartLabel(condition)} · ${conditionIdLabel(condition)}`,
        x: known.map(group => String(group.concentration)),
        y: known.map(group => group.metrics[state.metric].mean),
        marker: {color: COLORS[index % COLORS.length]},
        error_y: {
          type: 'data', symmetric: true, visible: true,
          array: known.map(group => finite(group.metrics[state.metric].sd) ? group.metrics[state.metric].sd : NaN),
          color: COLORS[index % COLORS.length], thickness: 1.2,
        },
        hovertemplate: '농도 %{x}<br>평균 %{y:.4f}<extra></extra>',
      });
    });
    if (!traces.length) {
      renderNoData(elements.barChart, '농도별 조건 비교', '농도가 입력된 공통 결과가 없습니다.');
      return;
    }
    const layout = chartLayout('농도별 평균 ± 표본 SD', METRIC_LABELS[state.metric]);
    layout.barmode = 'group';
    layout.xaxis.type = 'category';
    root.Plotly.react(elements.barChart, traces, layout, plotConfig());
  }

  function renderLineChart(conditions, common) {
    if (!elements.lineChart) return;
    if (!common.rows.length) {
      renderNoData(elements.lineChart, '조건별 선형 회귀', '공통으로 비교할 유효한 결과가 없습니다.');
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.lineChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }
    const traces = [];
    conditions.forEach((condition, index) => {
      const data = groupedForCondition(condition, common.rows);
      const known = data.grouped.filter(group => group.concentration !== null && finite(group.metrics[state.metric].mean));
      if (!known.length) return;
      const regression = stats.regression(data.grouped, state.metric);
      const r2 = regression.r2 === null ? '—' : formatNumber(regression.r2, 4);
      const color = COLORS[index % COLORS.length];
      traces.push({
        type: 'scatter', mode: 'markers',
        name: `${chartLabel(condition)} · R² ${r2}`,
        x: known.map(group => group.concentration),
        y: known.map(group => group.metrics[state.metric].mean),
        marker: {color, size: 9},
        error_y: {
          type: 'data', symmetric: true, visible: true,
          array: known.map(group => finite(group.metrics[state.metric].sd) ? group.metrics[state.metric].sd : NaN),
          color, thickness: 1.2,
        },
        hovertemplate: '농도 %{x}<br>평균 %{y:.4f}<extra></extra>',
      });
      if (finite(regression.slope) && finite(regression.intercept) && known.length >= 2) {
        const values = known.map(group => group.concentration);
        const minimum = Math.min(...values);
        const maximum = Math.max(...values);
        traces.push({
          type: 'scatter', mode: 'lines', showlegend: false,
          x: [minimum, maximum],
          y: [minimum, maximum].map(value => value * regression.slope + regression.intercept),
          line: {color, width: 2}, hoverinfo: 'skip',
        });
      }
    });
    if (!traces.length) {
      renderNoData(elements.lineChart, '조건별 선형 회귀', '농도가 입력된 공통 결과가 없습니다.');
      return;
    }
    root.Plotly.react(elements.lineChart, traces, chartLayout('농도별 평균 회귀', METRIC_LABELS[state.metric]), plotConfig());
  }

  function renderStatistics(conditions, common) {
    if (!elements.statsRows || !elements.summaryRows) return;
    const statisticsFragment = document.createDocumentFragment();
    const summaryFragment = document.createDocumentFragment();
    let statisticCount = 0;

    conditions.forEach(condition => {
      const data = groupedForCondition(condition, common.rows);
      const known = data.grouped.filter(group => group.concentration !== null && group.metrics[state.metric].n > 0);
      for (const group of known) {
        const summary = group.metrics[state.metric];
        const row = document.createElement('tr');
        row.appendChild(makeCell(`${conditionName(condition)} · ${conditionIdLabel(condition)}`));
        row.appendChild(makeCell(formatConcentration(group.concentration), 'num'));
        row.appendChild(makeCell(String(summary.n), 'num'));
        appendValueCell(row, summary.mean, 4);
        appendValueCell(row, summary.sd, 4);
        appendValueCell(row, summary.cv, 2);
        statisticsFragment.appendChild(row);
        statisticCount += 1;
      }

      const regression = stats.regression(data.grouped, state.metric);
      const negative = stats.summarize(data.rows.filter(row => row.concentration === 0).map(row => row[state.metric]));
      const lod = stats.lod(data.rows, state.metric, regression);
      const summaryRow = document.createElement('tr');
      summaryRow.appendChild(makeCell(`${conditionName(condition)} · ${conditionIdLabel(condition)}`));
      summaryRow.appendChild(makeCell(String(data.rows.length), 'num'));
      appendValueCell(summaryRow, regression.r2, 4);
      appendValueCell(summaryRow, negative.mean, 4);
      appendValueCell(summaryRow, lod && lod.value, 4);
      summaryFragment.appendChild(summaryRow);
    });

    if (!statisticCount) {
      const row = document.createElement('tr');
      const cell = makeCell('통계를 계산할 농도 입력 공통 결과가 없습니다.');
      cell.colSpan = 6;
      row.appendChild(cell);
      statisticsFragment.appendChild(row);
    }
    elements.statsRows.replaceChildren(statisticsFragment);
    elements.summaryRows.replaceChildren(summaryFragment);
  }

  function renderCharts(conditions, common) {
    if (!elements.panel || !elements.panel.open || !stats) return;
    renderBarChart(conditions, common);
    renderLineChart(conditions, common);
  }

  function renderAll() {
    const conditions = activeConditions();
    const common = commonSelection(conditions);
    renderConditions(conditions);
    renderResultTable(conditions);
    renderComparisonNotice(common);
    renderStatistics(conditions, common);
    renderCharts(conditions, common);
    if (elements.exportCsv) elements.exportCsv.disabled = !state.selectedRows.length;
  }

  function requestValidationMessage() {
    if (!state.selectedRows.length) return '먼저 비교할 성공 결과를 선택하세요.';
    if (duplicateSources(state.selectedRows).size || hasDuplicateRunIds(state.selectedRows)) {
      return '같은 원본의 여러 버전이 선택되었습니다. 원본마다 한 버전만 선택하세요.';
    }
    if (state.selectedRows.some(row => !Number.isInteger(row.run_id))) return '기준 분석 번호가 없는 결과는 시나리오를 계산할 수 없습니다.';
    if (activeConditions().length >= MAX_CONDITIONS) return `활성 조건은 기준과 무보정을 포함해 최대 ${MAX_CONDITIONS}개입니다.`;
    return '';
  }

  function positiveNumber(input) {
    const value = Number(input && input.value);
    return Number.isFinite(value) && value > 0 ? value : null;
  }

  function buildPayload(save) {
    const validation = requestValidationMessage();
    if (validation) throw new Error(validation);
    const mode = elements.mode.value;
    if (!Object.prototype.hasOwnProperty.call(MODE_LABELS, mode) || mode === 'stored' || mode === 'uncorrected') {
      throw new Error('보정 방식을 확인하세요.');
    }
    const payload = {
      mode,
      run_ids: state.selectedRows.map(row => row.run_id),
      save: Boolean(save),
    };
    const name = elements.name.value.trim();
    payload.name = name || MODE_LABELS[mode];
    if (mode === 'manual') {
      const alpha = positiveNumber(elements.alpha);
      if (alpha === null) throw new Error('0보다 큰 공통 수동 α를 입력하세요.');
      payload.alpha = alpha;
      if (!name) payload.name += `=${alpha}`;
    } else if (mode === 'history' || mode === 'per_channel') {
      const controls = [...elements.channelFields.querySelectorAll('[data-scenario-channel]')];
      if (controls.length !== state.channelPairs.length) throw new Error('모든 기기 · 채널의 보정값을 지정하세요.');
      payload.channels = controls.map(control => {
        const index = Number(control.dataset.scenarioChannel);
        const pair = state.channelPairs[index];
        if (!pair) throw new Error('기기 · 채널 선택을 확인하세요.');
        if (mode === 'history') {
          const revisionId = Number(control.value);
          if (!Number.isInteger(revisionId) || revisionId <= 0) throw new Error(`${pair.serial} / ${pair.channel}의 보정 이력을 선택하세요.`);
          return {serial: pair.serial, channel: pair.channel, revision_id: revisionId};
        }
        const alpha = positiveNumber(control);
        if (alpha === null) throw new Error(`${pair.serial} / ${pair.channel}에 0보다 큰 α를 입력하세요.`);
        return {serial: pair.serial, channel: pair.channel, alpha};
      });
    }
    return payload;
  }

  function setRequestDisabled(disabled) {
    if (elements.preview) elements.preview.disabled = disabled;
    if (elements.save) elements.save.disabled = disabled;
    if (elements.load) elements.load.disabled = disabled || !elements.saved.value;
  }

  async function submitCondition(save) {
    if (state.requestBusy || (save && !state.writable)) return;
    let payload;
    try {
      payload = buildPayload(save);
    } catch (error) {
      setRequestStatus(error instanceof Error ? error.message : '조건 입력을 확인하세요.', true);
      return;
    }
    state.requestBusy = true;
    setRequestDisabled(true);
    setRequestStatus(save ? '조건을 저장하고 계산하는 중입니다.' : '조건을 계산하는 중입니다.', false);
    try {
      const response = await root.fetch(elements.url, {
        method: 'POST',
        headers: {
          Accept: 'application/json',
          'Content-Type': 'application/json',
          'X-CSRFToken': elements.csrf,
        },
        body: JSON.stringify(payload),
      });
      const result = await responsePayload(response);
      if (!response.ok) throw new Error(result && typeof result.error === 'string' ? result.error : '조건을 계산하지 못했습니다.');
      const condition = normalizeCondition(result);
      state.conditions.push(condition);
      setRequestStatus(save ? `저장된 조건 ${conditionIdLabel(condition)}을 추가했습니다.` : `${conditionIdLabel(condition)} 조건을 추가했습니다.`, false);
      renderAll();
      if (save) await fetchCatalog(true);
    } catch (error) {
      setRequestStatus(error instanceof Error ? error.message : '조건을 계산하지 못했습니다.', true);
    } finally {
      state.requestBusy = false;
      setRequestDisabled(false);
    }
  }

  async function loadSavedCondition() {
    if (state.requestBusy) return;
    const id = Number(elements.saved && elements.saved.value);
    if (!Number.isInteger(id) || id <= 0) {
      setRequestStatus('추가할 저장 조건을 선택하세요.', true);
      return;
    }
    const validation = requestValidationMessage();
    if (validation) {
      setRequestStatus(validation, true);
      return;
    }
    state.requestBusy = true;
    setRequestDisabled(true);
    setRequestStatus('저장된 조건을 불러오는 중입니다.', false);
    try {
      const response = await root.fetch(`${elements.url}/${encodeURIComponent(String(id))}`, {headers: {Accept: 'application/json'}});
      const payload = await responsePayload(response);
      if (!response.ok) throw new Error(payload && typeof payload.error === 'string' ? payload.error : '저장된 조건을 불러오지 못했습니다.');
      const condition = normalizeCondition(payload);
      state.conditions.push(condition);
      setRequestStatus(`저장된 조건 ${conditionIdLabel(condition)}을 추가했습니다.`, false);
      renderAll();
    } catch (error) {
      setRequestStatus(error instanceof Error ? error.message : '저장된 조건을 불러오지 못했습니다.', true);
    } finally {
      state.requestBusy = false;
      setRequestDisabled(false);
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
    const conditions = activeConditions();
    const maps = conditions.map(conditionMap);
    const commonIds = new Set(commonSelection(conditions).rows.map(row => row.run_id));
    const rows = [[
      'condition_id', 'condition_name', 'base_run_id', 'source_id', 'batch_id', 'file',
      'serial', 'channel', 'concentration', 'alpha', 'alpha_mode', 'revision', 'calculation_version',
      'index_original', 'index_t50', 'index_auc', 'comparison_metric', 'included_in_common_set',
    ]];
    for (const base of state.selectedRows) {
      conditions.forEach((condition, index) => {
        const result = Number.isInteger(base.run_id) ? maps[index].get(String(base.run_id)) : null;
        rows.push([
          conditionIdLabel(condition),
          conditionName(condition),
          Number.isInteger(base.run_id) ? base.run_id : '',
          base.source_id ?? '',
          base.batch_id ?? '',
          base.filename === undefined || base.filename === null ? '' : base.filename,
          base.serial ?? '',
          base.channel ?? '',
          finite(base.concentration) ? base.concentration : '',
          result && finite(result.alpha) ? result.alpha : '',
          result?.alpha_mode ?? '',
          result && result.revision_id !== undefined && result.revision_id !== null ? result.revision_id : '',
          result?.version ?? '',
          result && finite(result.index_original) ? result.index_original : '',
          result && finite(result.index_t50) ? result.index_t50 : '',
          result && finite(result.index_auc) ? result.index_auc : '',
          state.metric,
          commonIds.has(base.run_id) ? 'yes' : 'no',
        ]);
      });
    }
    const csv = `\uFEFF${rows.map(row => row.map(csvCell).join(',')).join('\r\n')}\r\n`;
    const url = URL.createObjectURL(new Blob([csv], {type: 'text/csv;charset=utf-8'}));
    const link = document.createElement('a');
    link.href = url;
    link.download = 'indexcal-scenario-comparison.csv';
    document.body.appendChild(link);
    link.click();
    link.remove();
    root.setTimeout(() => URL.revokeObjectURL(url), 0);
  }

  function updateMetric(button) {
    const metric = button && button.dataset.scenarioMetric;
    if (!stats || !stats.METRICS.includes(metric)) return;
    state.metric = metric;
    elements.metricPicker.querySelectorAll('[data-scenario-metric]').forEach(candidate => {
      const active = candidate === button;
      candidate.classList.toggle('active', active);
      candidate.setAttribute('aria-pressed', String(active));
    });
    renderAll();
  }

  function onSelectionChanged() {
    state.selectedRows = readSelectedRows();
    renderChannelFields();
    renderAll();
  }

  function bindEvents() {
    elements.panel.addEventListener('toggle', () => {
      if (!elements.panel.open) return;
      fetchCatalog(false);
      renderAll();
    });
    if (elements.dashboard) elements.dashboard.addEventListener('indexcal:selection', onSelectionChanged);
    elements.mode.addEventListener('change', () => {
      renderChannelFields();
      if (elements.mode.value === 'history' && elements.panel.open) fetchCatalog(false);
    });
    elements.form.addEventListener('submit', event => {
      event.preventDefault();
      submitCondition(false);
    });
    elements.save.addEventListener('click', () => submitCondition(true));
    elements.saved.addEventListener('change', () => {
      elements.load.disabled = state.requestBusy || !elements.saved.value;
    });
    elements.load.addEventListener('click', loadSavedCondition);
    elements.resultHead.addEventListener('click', event => {
      const button = event.target.closest('button[data-comparison-sort]');
      if (!button) return;
      state.resultSort = root.IndexCalDashboard.toggleSort(state.resultSort, button.dataset.comparisonSort);
      renderResultTable(activeConditions(), false);
    });
    elements.metricPicker.addEventListener('click', event => {
      const button = event.target.closest('[data-scenario-metric]');
      if (!button || !elements.metricPicker.contains(button)) return;
      event.preventDefault();
      updateMetric(button);
    });
    elements.exportCsv.addEventListener('click', exportCsv);
  }

  function initialize() {
    elements = {
      panel: document.getElementById('scenario-panel'),
      dashboard: document.getElementById('validation-selected-tools'),
      form: document.getElementById('scenario-form'),
      name: document.getElementById('scenario-name'),
      mode: document.getElementById('scenario-mode'),
      manualField: document.getElementById('scenario-manual-field'),
      alpha: document.getElementById('scenario-alpha'),
      channelFields: document.getElementById('scenario-channel-fields'),
      preview: document.getElementById('scenario-preview'),
      save: document.getElementById('scenario-save'),
      requestStatus: document.getElementById('scenario-request-status'),
      saved: document.getElementById('scenario-saved'),
      load: document.getElementById('scenario-load'),
      message: document.getElementById('scenario-message'),
      conditionList: document.getElementById('scenario-condition-list'),
      conditionCount: document.getElementById('scenario-condition-count'),
      commonCount: document.getElementById('scenario-common-count'),
      resultHead: document.getElementById('scenario-result-head'),
      resultRows: document.getElementById('scenario-result-rows'),
      metricPicker: document.getElementById('scenario-metric-picker'),
      barChart: document.getElementById('scenario-bar-chart'),
      lineChart: document.getElementById('scenario-line-chart'),
      statsRows: document.getElementById('scenario-stats-rows'),
      summaryRows: document.getElementById('scenario-summary-rows'),
      exportCsv: document.getElementById('scenario-export-csv'),
      url: '',
      csrf: '',
    };
    if (!elements.panel || !elements.dashboard || !elements.form || !stats) return;
    elements.url = elements.dashboard.dataset.scenarioUrl || '';
    elements.csrf = document.getElementById('validation-csrf').value;
    state.writable = elements.dashboard.dataset.scenarioWritable === 'true';
    elements.save.hidden = !state.writable;
    elements.load.disabled = true;
    if (!elements.url) {
      setRequestStatus('시나리오 API 주소를 확인할 수 없습니다.', true);
      elements.preview.disabled = true;
      elements.save.disabled = true;
      elements.load.disabled = true;
    }
    state.selectedRows = readSelectedRows();
    renderChannelFields();
    bindEvents();
    updateMetric(elements.metricPicker.querySelector('[data-scenario-metric].active'));
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true});
  else initialize();
}(window));
