(function () {
  'use strict';

  const root = document.getElementById('comparison-workspace');
  const dataElement = document.getElementById('dashboard-data');
  if (!root || !dataElement) return;

  const metricLabels = Object.freeze({
    index_original: 'NormRSF',
    index_k_adjusted: 'K-adj RSF',
    index_soft_k: 'Soft-K RSF',
    index_t50: 'ΔT50',
  });
  const metrics = Object.keys(metricLabels);
  const stats = window.IndexCalStats;
  const elements = {
    groups: document.getElementById('comparison-groups'),
    selectedCount: document.getElementById('comparison-selected-count'),
    selectAll: document.getElementById('comparison-select-all'),
    exportCsv: document.getElementById('comparison-export-csv'),
    exportXlsx: document.getElementById('comparison-export-xlsx'),
    exportStatus: document.getElementById('comparison-export-status'),
    selectionStatus: document.getElementById('comparison-selection-status'),
    refresh: document.getElementById('comparison-refresh'),
    detailPanel: document.getElementById('comparison-current-detail'),
    detailContent: document.getElementById('comparison-current-detail-content'),
    detailClose: document.getElementById('comparison-current-detail-close'),
    metricPicker: document.getElementById('comparison-metric-picker'),
    linearity: document.getElementById('comparison-linearity-plots'),
    statistics: document.getElementById('comparison-statistics'),
    exclusions: document.getElementById('comparison-exclusion-reasons'),
    csrf: document.getElementById('comparison-csrf'),
  };

  let workspace;
  try {
    workspace = JSON.parse(dataElement.textContent);
  } catch (_error) {
    elements.groups.textContent = '비교 자료 계약을 읽을 수 없습니다. 전체 자료를 갱신하세요.';
    return;
  }
  const rows = Array.isArray(workspace) ? workspace : [];
  const selectionLimit = Number(root.dataset.selectionLimit);
  if (!Number.isInteger(selectionLimit) || selectionLimit < 1) {
    elements.groups.textContent = '비교 선택 한도 계약을 읽을 수 없습니다. 전체 자료를 갱신하세요.';
    return;
  }
  const rowByKey = new Map();
  let invalidSelectionCount = 0;
  for (const [index, row] of rows.entries()) {
    const key = rowKey(row, index);
    if (validSelection(row) && !rowByKey.has(key)) {
      rowByKey.set(key, row);
    } else {
      invalidSelectionCount += 1;
    }
  }
  const state = {
    selected: rowByKey.size <= selectionLimit ? new Set(rowByKey.keys()) : new Set(),
    metric: 'index_t50',
    exportBusy: false,
    refreshRequired: false,
    selectionNotice: '',
  };
  const disclosureLoads = new Map();
  let detailLoad = null;

  function validSelection(row) {
    const selection = row && row.selection;
    return (
      row.comparison_contract_version === 2
      && selection && typeof selection === 'object'
      && selection.contract_version === 2
      && typeof selection.projection_key === 'string'
      && /^[0-9a-f]{64}$/.test(selection.projection_key)
    );
  }

  function rowKey(row, index) {
    if (row && typeof row.selection_key === 'string' && row.selection_key) {
      return `${row.batch_id}:${row.selection_key}`;
    }
    return `${row && row.batch_id}:${row && row.evidence_kind}:${row && row.evidence_id}:${index}`;
  }

  function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function text(value, fallback) {
    return value === null || value === undefined || value === '' ? fallback : String(value);
  }

  function formatNumber(value, digits = 4) {
    if (!finiteNumber(value)) return '미산출';
    if (Object.is(value, -0)) return '0';
    return new Intl.NumberFormat('ko-KR', {
      maximumFractionDigits: digits,
      maximumSignificantDigits: 7,
    }).format(value);
  }

  function makeCell(value, className) {
    const cell = document.createElement('td');
    if (className) cell.className = className;
    cell.textContent = value;
    return cell;
  }

  function measurementSummary(groupRows) {
    const values = [...new Set(groupRows.map(row => row.measurement_time).filter(Boolean))];
    if (!values.length) return {label: '측정 시각 미상', title: '측정 시각 미상'};
    return {
      label: values.length === 1 ? values[0] : `${values[0]} 외 ${values.length - 1}개 시각`,
      title: values.join('\n'),
    };
  }

  function batchGroups() {
    const grouped = new Map();
    for (const row of rows) {
      const key = String(row.batch_id);
      if (!grouped.has(key)) grouped.set(key, []);
      grouped.get(key).push(row);
    }
    return grouped;
  }

  function renderDisclosure(kind, batchId, label) {
    const disclosure = document.createElement('details');
    disclosure.className = `comparison-reading comparison-${kind}`;
    disclosure.dataset.batchId = String(batchId);
    disclosure.dataset.kind = kind;

    const summary = document.createElement('summary');
    summary.textContent = label;
    summary.setAttribute('aria-label', `배치 #${batchId} ${label}`);
    disclosure.appendChild(summary);

    const content = document.createElement('div');
    content.className = 'comparison-reading-content';
    content.textContent = `${label}를 열면 불러옵니다.`;
    disclosure.appendChild(content);

    disclosure.addEventListener('toggle', () => {
      const active = disclosureLoads.get(disclosure);
      if (!disclosure.open) {
        if (active) active.controller.abort();
        return;
      }
      loadDisclosure(disclosure, content, kind, batchId);
    });
    return disclosure;
  }

  async function loadDisclosure(disclosure, content, kind, batchId) {
    const previous = disclosureLoads.get(disclosure);
    if (previous) previous.controller.abort();
    const controller = new AbortController();
    const token = Symbol(kind);
    disclosureLoads.set(disclosure, {controller, token, batchId});
    content.textContent = '불러오는 중…';

    const template = kind === 'notebook' ? root.dataset.notebookUrl : root.dataset.reflectionUrl;
    const suffix = kind === 'notebook' ? '/notebook' : '/reflection';
    const url = template.replace(`/0${suffix}`, `/${batchId}${suffix}`);
    try {
      const response = await fetch(url, {cache: 'no-store', signal: controller.signal});
      if (!response.ok) throw new Error(kind === 'notebook'
        ? '현재 이 연구노트를 볼 수 없습니다.' : '현재 이 고찰을 볼 수 없습니다.');
      const current = disclosureLoads.get(disclosure);
      if (!current || current.token !== token || current.batchId !== batchId || !disclosure.open) return;

      if (kind === 'notebook') {
        const markup = await response.text();
        const latest = disclosureLoads.get(disclosure);
        if (!latest || latest.token !== token || latest.batchId !== batchId || !disclosure.open) return;
        content.innerHTML = markup;
        return;
      }

      const payload = await response.json();
      if (
        !payload || typeof payload.text !== 'string'
        || !Number.isInteger(payload.version) || payload.version < 0
      ) {
        throw new Error('고찰 응답 형식을 확인할 수 없습니다.');
      }
      const latest = disclosureLoads.get(disclosure);
      if (!latest || latest.token !== token || latest.batchId !== batchId || !disclosure.open) return;
      const version = document.createElement('p');
      version.className = 'muted comparison-reflection-version';
      version.textContent = payload.version === 0 ? '저장된 판본 없음' : `판본 ${payload.version}`;
      const body = document.createElement('pre');
      body.className = 'comparison-reflection-text';
      body.textContent = payload.text || '작성된 고찰이 없습니다.';
      content.replaceChildren(version, body);
    } catch (error) {
      if (error && error.name === 'AbortError') return;
      const current = disclosureLoads.get(disclosure);
      if (!current || current.token !== token || current.batchId !== batchId || !disclosure.open) return;
      content.textContent = error instanceof Error ? error.message : '자료를 불러오지 못했습니다.';
    }
  }

  function renderRow(row, index) {
    const key = rowKey(row, index);
    const tr = document.createElement('tr');
    tr.dataset.selectionKey = key;

    const selectCell = makeCell('', 'comparison-select-cell');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox';
    checkbox.dataset.rowSelect = key;
    checkbox.checked = state.selected.has(key);
    checkbox.disabled = !rowByKey.has(key);
    checkbox.setAttribute('aria-label', `${text(row.filename, `자료 ${index + 1}`)} 선택`);
    selectCell.appendChild(checkbox);
    tr.appendChild(selectCell);

    const measured = makeCell(text(row.measurement_time, '측정 시각 미상'), 'comparison-measurement-time');
    tr.appendChild(measured);
    tr.appendChild(makeCell(text(row.filename, '파일명 미상'), 'comparison-file'));
    tr.appendChild(makeCell(text(row.analyte, '대상 미입력'), row.analyte ? '' : 'metric-unavailable'));

    const concentration = finiteNumber(row.concentration)
      ? `${formatNumber(row.concentration, 8)} ${text(row.concentration_unit, '단위 미입력')}`
      : '농도 미입력';
    tr.appendChild(makeCell(concentration, `num${finiteNumber(row.concentration) ? '' : ' metric-unavailable'}`));

    for (const metric of metrics) {
      const cell = makeCell(formatNumber(row[metric]), 'num');
      if (!finiteNumber(row[metric])) cell.classList.add('metric-unavailable');
      tr.appendChild(cell);
    }

    const actions = makeCell('', 'comparison-actions');
    if (typeof row.detail_url === 'string' && row.detail_url) {
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'mini secondary comparison-current-detail-button';
      button.dataset.currentDetailUrl = row.detail_url;
      button.textContent = '현재 확정 상세';
      actions.appendChild(button);
    }
    for (const [url, label, className] of [
      [row.historical_detail_url, '당시 저장 상세', 'comparison-historical-detail'],
      [row.raw_url, '원본', 'comparison-raw-link'],
    ]) {
      if (typeof url !== 'string' || !url) continue;
      const link = document.createElement('a');
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = label;
      link.className = className;
      actions.appendChild(link);
    }
    if (!actions.childNodes.length) actions.textContent = '열람 경로 없음';
    tr.appendChild(actions);
    return tr;
  }

  function renderBatch(batchId, groupRows, offset) {
    const section = document.createElement('section');
    section.className = 'comparison-batch-group';
    section.dataset.batchId = String(batchId);

    const header = document.createElement('div');
    header.className = 'comparison-batch-head';
    const batchSelect = document.createElement('input');
    batchSelect.type = 'checkbox';
    batchSelect.dataset.batchSelect = String(batchId);
    batchSelect.setAttribute('aria-label', `배치 #${batchId} 전체 선택`);
    header.appendChild(batchSelect);

    const heading = document.createElement('h3');
    const measurement = measurementSummary(groupRows);
    heading.textContent = `${measurement.label} · 배치 #${batchId}`;
    heading.title = measurement.title;
    header.appendChild(heading);

    const visibility = groupRows[0] && groupRows[0].batch_visibility;
    if (visibility === 'hidden') {
      const badge = document.createElement('span');
      badge.className = 'chip warn';
      badge.textContent = '숨김';
      header.appendChild(badge);
    }
    section.appendChild(header);

    const memo = document.createElement('p');
    memo.className = 'comparison-batch-memo';
    memo.textContent = `노트 요약 · ${text(groupRows[0] && groupRows[0].batch_memo, '등록된 메모 없음')}`;
    section.appendChild(memo);

    const reading = document.createElement('div');
    reading.className = 'comparison-batch-reading';
    reading.appendChild(renderDisclosure('notebook', batchId, '연구노트'));
    reading.appendChild(renderDisclosure('reflection', batchId, '고찰 보기'));
    section.appendChild(reading);

    const wrap = document.createElement('div');
    wrap.className = 'table-wrap comparison-selection-table';
    const table = document.createElement('table');
    const head = document.createElement('thead');
    const headerRow = document.createElement('tr');
    for (const [label, className] of [
      ['선택', ''], ['측정 시간', ''], ['파일', ''], ['대상', ''], ['농도', 'num'],
      ['NormRSF', 'num'], ['K-adj RSF', 'num'], ['Soft-K RSF', 'num'], ['ΔT50', 'num'],
      ['상세 · 원본', ''],
    ]) {
      const th = document.createElement('th');
      th.textContent = label;
      if (className) th.className = className;
      headerRow.appendChild(th);
    }
    head.appendChild(headerRow);
    table.appendChild(head);

    const body = document.createElement('tbody');
    const deviceGroups = new Map();
    for (const [localIndex, row] of groupRows.entries()) {
      const deviceKey = `${text(row.serial, '기기 미상')}\u0000${text(row.channel, '채널 미상')}`;
      if (!deviceGroups.has(deviceKey)) deviceGroups.set(deviceKey, []);
      deviceGroups.get(deviceKey).push({row, index: offset + localIndex});
    }
    for (const [deviceKey, deviceRows] of deviceGroups) {
      const [serial, channel] = deviceKey.split('\u0000');
      const deviceHeader = document.createElement('tr');
      deviceHeader.className = 'comparison-device-header';
      const deviceCell = document.createElement('th');
      deviceCell.colSpan = 10;
      deviceCell.scope = 'rowgroup';
      deviceCell.textContent = `${serial} · ${channel} · 파일 ${deviceRows.length}개`;
      deviceHeader.appendChild(deviceCell);
      body.appendChild(deviceHeader);
      for (const {row, index} of deviceRows) body.appendChild(renderRow(row, index));
    }
    table.appendChild(body);
    wrap.appendChild(table);
    section.appendChild(wrap);
    return section;
  }

  function renderGroups() {
    elements.groups.replaceChildren();
    if (!rows.length) {
      const empty = document.createElement('p');
      empty.className = 'notice';
      empty.textContent = '현재 필터에 해당하는 확정 비교 자료가 없습니다.';
      elements.groups.appendChild(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    let offset = 0;
    for (const [batchId, groupRows] of batchGroups()) {
      fragment.appendChild(renderBatch(batchId, groupRows, offset));
      offset += groupRows.length;
    }
    elements.groups.appendChild(fragment);
  }

  function selectedRows() {
    const selected = [];
    for (const [key, row] of rowByKey) {
      if (state.selected.has(key)) selected.push(row);
    }
    return selected;
  }

  function aggregateBuckets(candidates) {
    const buckets = new Map();
    for (const row of candidates) {
      if (typeof row.analyte !== 'string' || !row.analyte.trim()) continue;
      if (typeof row.concentration_unit !== 'string' || !row.concentration_unit.trim()) continue;
      const key = `${row.analyte.trim()}\u0000${row.concentration_unit.trim()}`;
      if (!buckets.has(key)) {
        buckets.set(key, {
          analyte: row.analyte.trim(),
          unit: row.concentration_unit.trim(),
          rows: [],
        });
      }
      buckets.get(key).rows.push(row);
    }
    return buckets;
  }

  function statisticsTable(bucket) {
    const section = document.createElement('section');
    section.className = 'comparison-statistics-series';
    const heading = document.createElement('h3');
    heading.textContent = `${bucket.analyte} · ${bucket.unit}`;
    section.appendChild(heading);

    const groups = stats.group(bucket.rows).filter(group => finiteNumber(group.concentration));
    if (!groups.length) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = '집계할 유효 농도가 없습니다.';
      section.appendChild(empty);
      return section;
    }

    const wrap = document.createElement('div');
    wrap.className = 'table-wrap';
    const table = document.createElement('table');
    table.className = 'comparison-statistics-table';
    const thead = document.createElement('thead');
    const metricRow = document.createElement('tr');
    for (const [label, rowSpan] of [['농도', 2], ['전체 n', 2]]) {
      const th = document.createElement('th');
      th.textContent = label;
      th.rowSpan = rowSpan;
      metricRow.appendChild(th);
    }
    for (const metric of metrics) {
      const th = document.createElement('th');
      th.colSpan = 4;
      th.scope = 'colgroup';
      th.textContent = metricLabels[metric];
      metricRow.appendChild(th);
    }
    thead.appendChild(metricRow);
    const labels = document.createElement('tr');
    for (let index = 0; index < metrics.length; index += 1) {
      for (const label of ['n', '평균', '표본 SD', 'CV (%)']) {
        const th = document.createElement('th');
        th.textContent = label;
        labels.appendChild(th);
      }
    }
    thead.appendChild(labels);
    table.appendChild(thead);

    const tbody = document.createElement('tbody');
    for (const group of groups) {
      const tr = document.createElement('tr');
      tr.appendChild(makeCell(`${formatNumber(group.concentration, 8)} ${bucket.unit}`));
      tr.appendChild(makeCell(String(group.n), 'num'));
      for (const metric of metrics) {
        const summary = group.metrics[metric];
        tr.appendChild(makeCell(String(summary.n), 'num'));
        tr.appendChild(makeCell(formatNumber(summary.mean), 'num'));
        tr.appendChild(makeCell(formatNumber(summary.sd), 'num'));
        tr.appendChild(makeCell(formatNumber(summary.cv, 3), 'num'));
      }
      tbody.appendChild(tr);
    }
    table.appendChild(tbody);
    wrap.appendChild(table);
    section.appendChild(wrap);
    return section;
  }

  function renderStatistics(candidates) {
    elements.statistics.replaceChildren();
    const buckets = aggregateBuckets(candidates);
    if (!buckets.size) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = candidates.length ? '대상과 농도 단위가 있는 선택 자료가 없습니다.' : '자료를 선택하세요.';
      elements.statistics.appendChild(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const bucket of buckets.values()) fragment.appendChild(statisticsTable(bucket));
    elements.statistics.appendChild(fragment);
  }

  function linearitySeries(bucket) {
    const section = document.createElement('section');
    section.className = 'comparison-linearity-series';
    const heading = document.createElement('h3');
    heading.textContent = `${bucket.analyte} · ${bucket.unit}`;
    section.appendChild(heading);
    const plot = document.createElement('div');
    plot.className = 'comparison-linearity-plot';
    plot.setAttribute('role', 'img');
    plot.setAttribute('aria-label', `${bucket.analyte} ${bucket.unit} ${metricLabels[state.metric]} 농도별 선형성`);
    section.appendChild(plot);
    const summary = document.createElement('p');
    summary.className = 'note comparison-regression-summary';
    section.appendChild(summary);

    const groups = stats.group(bucket.rows).filter(group => finiteNumber(group.concentration));
    const points = groups.filter(group => finiteNumber(group.metrics[state.metric].mean));
    const regression = stats.regression(groups, state.metric);
    if (!points.length) {
      plot.textContent = '선택한 지표의 유효한 농도별 값이 없습니다.';
      summary.textContent = '회귀 미산출 · 유효값 없음';
      return section;
    }
    if (!window.Plotly || typeof window.Plotly.react !== 'function') {
      plot.textContent = '차트 라이브러리를 불러오지 못했습니다.';
    } else {
      const traces = [{
        type: 'scatter',
        mode: 'markers',
        name: metricLabels[state.metric],
        x: points.map(group => group.concentration),
        y: points.map(group => group.metrics[state.metric].mean),
        error_y: {
          type: 'data',
          array: points.map(group => group.metrics[state.metric].sd),
          visible: points.some(group => group.metrics[state.metric].sd !== null),
        },
        marker: {color: '#2379e8', size: 9},
        text: points.map(group => `n=${group.metrics[state.metric].n}`),
        hovertemplate: `농도 %{x} ${bucket.unit}<br>${metricLabels[state.metric]} %{y:.6g}<br>%{text}<extra></extra>`,
      }];
      if (finiteNumber(regression.slope) && finiteNumber(regression.intercept)) {
        const concentrations = points.map(group => group.concentration);
        const minimum = Math.min(...concentrations);
        const maximum = Math.max(...concentrations);
        traces.push({
          type: 'scatter',
          mode: 'lines',
          name: '농도 수준 평균 회귀',
          x: [minimum, maximum],
          y: [
            regression.slope * minimum + regression.intercept,
            regression.slope * maximum + regression.intercept,
          ],
          line: {color: '#18856c', dash: 'dash'},
          hoverinfo: 'skip',
        });
      }
      window.Plotly.react(plot, traces, {
        height: 330,
        margin: {l: 58, r: 18, t: 25, b: 55},
        paper_bgcolor: '#ffffff',
        plot_bgcolor: '#ffffff',
        font: {family: 'system-ui, sans-serif', color: '#263c50'},
        xaxis: {title: {text: `농도 (${bucket.unit})`}, automargin: true},
        yaxis: {title: {text: metricLabels[state.metric]}, automargin: true},
        legend: {orientation: 'h', x: 0, y: -0.24},
      }, {responsive: true, displaylogo: false});
    }

    const r2 = finiteNumber(regression.r2) ? formatNumber(regression.r2, 5) : '미산출';
    summary.textContent = finiteNumber(regression.slope)
      ? `R² ${r2} · 농도 수준 ${regression.levels}개 · 유효 n ${regression.n}`
      : `회귀 미산출 · 농도 수준 ${regression.levels}개 · 유효 n ${regression.n} (최소 3개 농도 수준 필요)`;
    return section;
  }

  function renderLinearity(candidates) {
    if (window.Plotly && typeof window.Plotly.purge === 'function') {
      for (const plot of elements.linearity.querySelectorAll('.comparison-linearity-plot')) {
        window.Plotly.purge(plot);
      }
    }
    elements.linearity.replaceChildren();
    const buckets = aggregateBuckets(candidates);
    if (!buckets.size) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = candidates.length ? '대상과 농도 단위가 있는 선택 자료가 없습니다.' : '자료를 선택하세요.';
      elements.linearity.appendChild(empty);
      return;
    }
    const fragment = document.createDocumentFragment();
    for (const bucket of buckets.values()) fragment.appendChild(linearitySeries(bucket));
    elements.linearity.appendChild(fragment);
  }

  function countBy(candidates, value) {
    return candidates.reduce((count, candidate) => count + (value(candidate) ? 1 : 0), 0);
  }

  function renderExclusions(candidates) {
    if (!candidates.length) {
      elements.exclusions.textContent = '자료를 선택하면 누락 사유를 표시합니다.';
      return;
    }
    const reasons = [];
    const missingAnalyte = countBy(candidates, row => typeof row.analyte !== 'string' || !row.analyte.trim());
    const missingUnit = countBy(candidates, row => typeof row.concentration_unit !== 'string' || !row.concentration_unit.trim());
    const missingConcentration = countBy(candidates, row => !finiteNumber(row.concentration));
    if (missingAnalyte) reasons.push(`대상 미입력 ${missingAnalyte}개: 대상별 집계 제외`);
    if (missingUnit) reasons.push(`농도 단위 미입력 ${missingUnit}개: 단위별 집계 제외`);
    if (missingConcentration) reasons.push(`농도 미입력 ${missingConcentration}개: 농도별 계산 제외`);

    const unavailable = new Map();
    for (const row of candidates) {
      if (row.result_state === 'ready') continue;
      const reason = text(row.unavailable_reason, text(row.result_state, '결과 미준비'));
      unavailable.set(reason, (unavailable.get(reason) || 0) + 1);
    }
    for (const [reason, count] of unavailable) reasons.push(`현재 결과 ${reason} ${count}개`);
    for (const metric of metrics) {
      const missing = countBy(candidates, row => !finiteNumber(row[metric]));
      if (missing) reasons.push(`${metricLabels[metric]} 미산출 ${missing}개: 해당 지표 계산에서만 제외`);
    }
    const bucketCount = aggregateBuckets(candidates).size;
    if (bucketCount > 1) reasons.push(`대상·단위가 다른 ${bucketCount}개 계열을 서로 분리 집계`);
    if (!reasons.length) reasons.push('집계 제외 없음');
    reasons.push('농도 0은 유효한 농도 수준으로 집계');
    elements.exclusions.textContent = reasons.join(' · ');
  }

  function detailValue(value) {
    if (finiteNumber(value)) return formatNumber(value, 8);
    if (typeof value === 'boolean') return value ? '예' : '아니요';
    if (typeof value === 'string' && value) return value;
    if (Array.isArray(value)) return value.length ? value.map(item => text(item, '—')).join(' · ') : '없음';
    return '미제공';
  }

  function appendDetailFacts(parent, facts) {
    const list = document.createElement('dl');
    list.className = 'comparison-current-detail-facts';
    for (const [label, value] of facts) {
      const wrapper = document.createElement('div');
      const term = document.createElement('dt');
      term.textContent = label;
      const description = document.createElement('dd');
      description.textContent = detailValue(value);
      wrapper.append(term, description);
      list.appendChild(wrapper);
    }
    parent.appendChild(list);
  }

  function appendDetailMetrics(parent, title, source, fields) {
    const heading = document.createElement('h3');
    heading.textContent = title;
    parent.appendChild(heading);
    const wrap = document.createElement('div');
    wrap.className = 'table-wrap';
    const table = document.createElement('table');
    table.className = 'comparison-current-detail-table';
    const body = document.createElement('tbody');
    for (const [key, label] of fields) {
      const tr = document.createElement('tr');
      const th = document.createElement('th');
      th.scope = 'row';
      th.textContent = label;
      const td = document.createElement('td');
      td.className = 'num';
      td.textContent = detailValue(source[key]);
      tr.append(th, td);
      body.appendChild(tr);
    }
    table.appendChild(body);
    wrap.appendChild(table);
    parent.appendChild(wrap);
  }

  function renderCurrentDetail(detail) {
    if (
      !detail || detail.detail_kind !== 'current_confirmed'
      || !detail.basis || typeof detail.basis !== 'object'
      || !detail.result || typeof detail.result !== 'object'
      || !detail.experimental || typeof detail.experimental !== 'object'
      || !detail.calculation || typeof detail.calculation !== 'object'
    ) {
      throw new Error('현재 확정 상세 응답 형식을 확인할 수 없습니다.');
    }
    const fragment = document.createDocumentFragment();
    const heading = document.createElement('h3');
    heading.textContent = text(detail.filename, '파일명 미상');
    fragment.appendChild(heading);
    appendDetailFacts(fragment, [
      ['구분', '현재 확정 결과'],
      ['분석 대상', detail.analyte],
      ['농도', finiteNumber(detail.concentration)
        ? `${formatNumber(detail.concentration, 8)} ${text(detail.concentration_unit, '단위 미입력')}`
        : '농도 미입력'],
      ['확정 판본', `#${text(detail.basis.id, '미상')} · r${text(detail.basis.revision, '미상')}`],
      ['계산법 판본', detail.basis.method_version || detail.calculation.method_version],
      ['실효 α', detail.calculation.alpha],
      ['α 적용 방식', detail.calculation.alpha_mode],
      ['α 판본', detail.calculation.calibration_revision_id],
      ['γ', detail.calculation.gamma],
      ['λ', detail.calculation.soft_lambda],
      ['결과 키', detail.calculation.result_key],
      ['입력 판본', detail.calculation.input_version],
    ]);
    const metricGrid = document.createElement('div');
    metricGrid.className = 'comparison-current-detail-grid';
    const standard = document.createElement('section');
    appendDetailMetrics(standard, '현재 확정 기본 지표', detail.result, [
      ['index_original', 'NormRSF'],
      ['index_t50', 'ΔT50'],
      ['index_auc', 'ΔAUC'],
      ['t50_test', 'TEST T50'],
      ['t50_ref', 'Ref T50'],
      ['raw_delta_t50', '원시 ΔT50'],
      ['net_delta_t50', '순 ΔT50'],
      ['raw_delta_auc', '원시 ΔAUC'],
      ['net_delta_auc', '순 ΔAUC'],
      ['min_r2', '최소 R²'],
    ]);
    const experimental = document.createElement('section');
    appendDetailMetrics(experimental, '현재 확정 실험 지표', detail.experimental, [
      ['index_k_adjusted', 'K-adj RSF'],
      ['index_soft_k', 'Soft-K RSF'],
      ['soft_k_test', 'Soft-K TEST K'],
      ['soft_k_ref', 'Soft-K Ref K'],
      ['soft_min_r2', 'Soft-K 최소 R²'],
      ['error', '실험 지표 오류'],
    ]);
    metricGrid.append(standard, experimental);
    fragment.appendChild(metricGrid);

    const links = document.createElement('p');
    links.className = 'comparison-current-detail-links';
    const context = document.createElement('strong');
    context.textContent = '별도 보존 자료: ';
    links.appendChild(context);
    for (const [url, label] of [
      [detail.historical_detail_url, '당시 저장 상세'],
      [detail.raw_url, '원본'],
    ]) {
      if (typeof url !== 'string' || !url) continue;
      const link = document.createElement('a');
      link.href = url;
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = label;
      links.appendChild(link);
    }
    fragment.appendChild(links);
    elements.detailContent.replaceChildren(fragment);
  }

  function markRefreshRequired(message, target) {
    state.refreshRequired = true;
    elements.refresh.hidden = false;
    const output = target || elements.exportStatus;
    output.textContent = `${message} 선택 상태는 유지되며 전체 자료 갱신이 필요합니다.`;
    updateControls();
  }

  async function loadCurrentDetail(url) {
    if (detailLoad) detailLoad.controller.abort();
    const controller = new AbortController();
    const token = Symbol('current-detail');
    detailLoad = {controller, token};
    elements.detailPanel.hidden = false;
    elements.detailContent.textContent = '현재 확정 상세를 불러오는 중…';
    elements.detailPanel.scrollIntoView({block: 'start'});
    elements.detailPanel.focus({preventScroll: true});
    try {
      const response = await fetch(url, {cache: 'no-store', signal: controller.signal});
      if (response.status === 409) {
        let payload = null;
        try { payload = await response.json(); } catch (_error) { /* use the fixed fallback */ }
        if (!detailLoad || detailLoad.token !== token) return;
        markRefreshRequired(
          parseError(payload, '선택한 비교 자료가 변경되었습니다.'),
          elements.detailContent,
        );
        return;
      }
      if (!response.ok) throw new Error('현재 확정 상세를 불러오지 못했습니다.');
      const payload = await response.json();
      if (!detailLoad || detailLoad.token !== token) return;
      renderCurrentDetail(payload);
    } catch (error) {
      if (error && error.name === 'AbortError') return;
      if (!detailLoad || detailLoad.token !== token) return;
      elements.detailContent.textContent = error instanceof Error
        ? error.message
        : '현재 확정 상세를 불러오지 못했습니다.';
    }
  }

  function baseSelectionStatus() {
    const total = rowByKey.size;
    const formattedLimit = selectionLimit.toLocaleString('ko-KR');
    const invalid = invalidSelectionCount
      ? ` · 선택 v2 토큰 오류 ${invalidSelectionCount.toLocaleString('ko-KR')}개는 선택 불가`
      : '';
    if (total > selectionLimit) {
      return `현재 자료 ${total.toLocaleString('ko-KR')}개가 선택 한도 ${formattedLimit}개를 초과하여 자동 선택하지 않았습니다. 배치 또는 개별 자료를 ${formattedLimit}개까지 선택하세요.${invalid}`;
    }
    return `현재 자료 ${total.toLocaleString('ko-KR')}개 · 한 번에 최대 ${formattedLimit}개 선택${invalid}`;
  }

  function updateSelectionStatus() {
    elements.selectionStatus.textContent = state.selectionNotice || baseSelectionStatus();
  }

  function updateGroupSelections() {
    for (const [batchId, groupRows] of batchGroups()) {
      const checkbox = elements.groups.querySelector(`[data-batch-select="${CSS.escape(batchId)}"]`);
      if (!checkbox) continue;
      const keys = groupRows.map((row, index) => rowKey(row, rows.indexOf(row) === -1 ? index : rows.indexOf(row))).filter(key => rowByKey.has(key));
      const count = keys.filter(key => state.selected.has(key)).length;
      checkbox.checked = keys.length > 0 && count === keys.length;
      checkbox.indeterminate = count > 0 && count < keys.length;
      checkbox.disabled = keys.length === 0 || (
        count === 0 && state.selected.size + keys.length > selectionLimit
      );
      checkbox.title = checkbox.disabled && keys.length > 0
        ? `이 배치 전체를 선택하면 최대 ${selectionLimit.toLocaleString('ko-KR')}개를 초과합니다.`
        : '';
    }
  }

  function updateControls() {
    const count = state.selected.size;
    elements.selectedCount.textContent = `${count}개 선택`;
    elements.selectAll.checked = rowByKey.size > 0 && count === rowByKey.size;
    elements.selectAll.indeterminate = count > 0 && count < rowByKey.size;
    elements.selectAll.disabled = rowByKey.size === 0 || rowByKey.size > selectionLimit;
    elements.selectAll.title = rowByKey.size > selectionLimit
      ? `전체 자료가 최대 ${selectionLimit.toLocaleString('ko-KR')}개 선택 한도를 초과합니다.`
      : '';
    updateGroupSelections();
    updateSelectionStatus();
    const disabled = count === 0 || state.exportBusy || state.refreshRequired;
    elements.exportCsv.disabled = disabled;
    elements.exportXlsx.disabled = disabled;
  }

  function renderAnalysis() {
    const candidates = selectedRows();
    renderLinearity(candidates);
    renderStatistics(candidates);
    renderExclusions(candidates);
    updateControls();
  }

  function setRowSelection(key, checked) {
    if (!rowByKey.has(key)) return false;
    if (checked && !state.selected.has(key) && state.selected.size >= selectionLimit) {
      state.selectionNotice = `최대 ${selectionLimit.toLocaleString('ko-KR')}개까지만 선택할 수 있습니다. 기존 선택은 유지했습니다.`;
      const checkbox = elements.groups.querySelector(`[data-row-select="${CSS.escape(key)}"]`);
      if (checkbox) checkbox.checked = false;
      return false;
    }
    if (checked) state.selected.add(key);
    else state.selected.delete(key);
    state.selectionNotice = '';
    const checkbox = elements.groups.querySelector(`[data-row-select="${CSS.escape(key)}"]`);
    if (checkbox) checkbox.checked = checked;
    return true;
  }

  function parseError(payload, fallback) {
    return payload && typeof payload.error === 'string' && payload.error ? payload.error : fallback;
  }

  async function exportSelection(format) {
    if (state.exportBusy || state.refreshRequired) return;
    const candidates = selectedRows();
    if (!candidates.length) {
      elements.exportStatus.textContent = '내보낼 자료를 선택하세요.';
      return;
    }
    state.exportBusy = true;
    elements.exportStatus.textContent = `${format.toUpperCase()} 파일을 준비하는 중…`;
    updateControls();
    try {
      const response = await fetch(root.dataset.exportUrl, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRFToken': elements.csrf.value,
        },
        body: JSON.stringify({
          format,
          selections: candidates.map(row => row.selection),
        }),
      });
      if (response.status === 409) {
        let payload = null;
        try { payload = await response.json(); } catch (_error) { /* use the fixed fallback */ }
        markRefreshRequired(
          parseError(payload, '선택한 비교 자료가 변경되었습니다.'),
          elements.exportStatus,
        );
        return;
      }
      if (!response.ok) {
        let payload = null;
        try { payload = await response.json(); } catch (_error) { /* use the fixed fallback */ }
        throw new Error(parseError(payload, '비교 자료를 내보내지 못했습니다.'));
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = `indexcal-comparison-${root.dataset.companyId}.${format}`;
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 0);
      elements.exportStatus.textContent = `선택한 ${candidates.length}개 자료를 ${format.toUpperCase()}로 내보냈습니다.`;
    } catch (error) {
      elements.exportStatus.textContent = error instanceof Error ? error.message : '비교 자료를 내보내지 못했습니다.';
    } finally {
      state.exportBusy = false;
      updateControls();
    }
  }

  elements.groups.addEventListener('change', event => {
    const control = event.target;
    if (!(control instanceof HTMLInputElement) || control.type !== 'checkbox') return;
    if (control.dataset.rowSelect) {
      setRowSelection(control.dataset.rowSelect, control.checked);
      renderAnalysis();
      return;
    }
    if (control.dataset.batchSelect) {
      const groupRows = batchGroups().get(control.dataset.batchSelect) || [];
      const keys = groupRows.map(row => rowKey(row, rows.indexOf(row))).filter(key => rowByKey.has(key));
      const additions = keys.filter(key => !state.selected.has(key)).length;
      if (control.checked && state.selected.size + additions > selectionLimit) {
        state.selectionNotice = `배치 #${control.dataset.batchSelect} 전체 ${keys.length.toLocaleString('ko-KR')}개를 선택하면 최대 ${selectionLimit.toLocaleString('ko-KR')}개를 초과합니다. 기존 선택은 유지했습니다.`;
        updateControls();
        return;
      }
      for (const row of groupRows) {
        const index = rows.indexOf(row);
        setRowSelection(rowKey(row, index), control.checked);
      }
      renderAnalysis();
    }
  });

  elements.groups.addEventListener('click', event => {
    const button = event.target.closest('[data-current-detail-url]');
    if (!button || !elements.groups.contains(button)) return;
    loadCurrentDetail(button.dataset.currentDetailUrl);
  });

  elements.selectAll.addEventListener('change', () => {
    if (elements.selectAll.checked && rowByKey.size > selectionLimit) {
      elements.selectAll.checked = false;
      state.selectionNotice = `전체 자료 ${rowByKey.size.toLocaleString('ko-KR')}개가 최대 ${selectionLimit.toLocaleString('ko-KR')}개를 초과합니다. 기존 선택은 유지했습니다.`;
      updateControls();
      return;
    }
    state.selected = elements.selectAll.checked ? new Set(rowByKey.keys()) : new Set();
    state.selectionNotice = '';
    for (const checkbox of elements.groups.querySelectorAll('[data-row-select]')) {
      checkbox.checked = state.selected.has(checkbox.dataset.rowSelect);
    }
    renderAnalysis();
  });

  elements.metricPicker.addEventListener('click', event => {
    const button = event.target.closest('[data-metric]');
    if (!button || !metricLabels[button.dataset.metric]) return;
    state.metric = button.dataset.metric;
    for (const candidate of elements.metricPicker.querySelectorAll('[data-metric]')) {
      const active = candidate.dataset.metric === state.metric;
      candidate.classList.toggle('active', active);
      candidate.setAttribute('aria-pressed', String(active));
    }
    renderLinearity(selectedRows());
  });
  elements.exportCsv.addEventListener('click', () => exportSelection('csv'));
  elements.exportXlsx.addEventListener('click', () => exportSelection('xlsx'));
  elements.refresh.addEventListener('click', () => window.location.reload());
  elements.detailClose.addEventListener('click', () => {
    if (detailLoad) detailLoad.controller.abort();
    detailLoad = null;
    elements.detailPanel.hidden = true;
    elements.detailContent.replaceChildren();
  });
  window.addEventListener('pagehide', () => {
    for (const load of disclosureLoads.values()) load.controller.abort();
    if (detailLoad) detailLoad.controller.abort();
  });

  if (!stats || typeof stats.group !== 'function' || typeof stats.regression !== 'function') {
    elements.groups.textContent = '통계 모듈을 불러오지 못했습니다. 전체 자료를 갱신하세요.';
    return;
  }
  renderGroups();
  renderAnalysis();
}());
