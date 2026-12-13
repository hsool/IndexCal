(function (root) {
  'use strict';

  const panel = document.querySelector('#shared-comparison');
  if (!panel) return;

  const csrf = document.querySelector('#shared-csrf')?.value || '';
  const metricLabels = Object.freeze({
    index_original: 'NormRSF',
    index_k_adjusted: 'K-adj RSF',
    index_soft_k: 'Soft-K RSF',
    index_t50: 'T50',
  });
  const colors = ['#2871ce', '#118578', '#8b5cf6', '#b26a20', '#a23a35', '#536174'];
  const numberFormat = new Intl.NumberFormat('ko-KR', {maximumFractionDigits: 6});
  const dateTimeFormat = new Intl.DateTimeFormat('ko-KR', {
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  });
  const elements = {
    selection: panel.querySelector('[data-comparison-selection]'),
    status: panel.querySelector('[data-comparison-status]'),
    metric: panel.querySelector('[data-comparison-metric]'),
    name: panel.querySelector('[data-comparison-name]'),
    minimum: panel.querySelector('[data-comparison-min]'),
    maximum: panel.querySelector('[data-comparison-max]'),
    previewButton: panel.querySelector('[data-comparison-preview]'),
    saveButton: panel.querySelector('[data-comparison-save]'),
    access: panel.querySelector('[data-comparison-access]'),
    results: panel.querySelector('[data-comparison-results]'),
    analyte: panel.querySelector('[data-comparison-analyte]'),
    baseline: panel.querySelector('[data-comparison-baseline]'),
    range: panel.querySelector('[data-comparison-range]'),
    units: panel.querySelector('[data-comparison-units]'),
    common: panel.querySelector('[data-comparison-common]'),
    calculationValid: panel.querySelector('[data-comparison-calculation-valid]'),
    reference: panel.querySelector('[data-comparison-reference]'),
    levels: panel.querySelector('[data-comparison-levels]'),
    created: panel.querySelector('[data-comparison-created]'),
    chart: panel.querySelector('[data-comparison-chart]'),
    groupRows: panel.querySelector('[data-comparison-groups]'),
    levelRows: panel.querySelector('[data-comparison-levels-table]'),
    memberRows: panel.querySelector('[data-comparison-members]'),
    saved: panel.querySelector('[data-comparison-saved]'),
    savedLabel: panel.querySelector('[data-comparison-saved-label]'),
    csv: panel.querySelector('[data-comparison-csv]'),
    xlsx: panel.querySelector('[data-comparison-xlsx]'),
    workspace: panel.querySelector('[data-comparison-workspace]'),
  };
  const state = {
    analyte: '',
    visibleCopyIds: [],
    selectedCopyIds: [],
    archiveReady: false,
    accessReady: false,
    writable: false,
    allowedCopyIds: new Set(),
    generation: 0,
    accessSequence: 0,
    busy: false,
    preview: null,
    previewRequest: null,
    savedId: null,
  };
  let previewController = null;
  let accessController = null;

  function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value);
  }

  function positiveId(value) {
    const id = Number(value);
    return Number.isSafeInteger(id) && id > 0 ? id : null;
  }

  function displayValue(value) {
    return value === null || value === undefined || value === '' ? '—' : String(value);
  }

  function formatNumber(value) {
    return finiteNumber(value) ? numberFormat.format(value) : '—';
  }

  function formatSigned(value) {
    if (!finiteNumber(value)) return '—';
    if (Object.is(value, -0) || value === 0) return '+0';
    return `${value > 0 ? '+' : ''}${numberFormat.format(value)}`;
  }

  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : dateTimeFormat.format(date);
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

  function setStatus(message, failed = false) {
    elements.status.textContent = message;
    elements.status.classList.toggle('warn', failed);
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {credentials: 'same-origin', ...options});
    const text = await response.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    if (!response.ok) throw new Error(data?.error || `요청 실패 (${response.status})`);
    if (data === null) throw new Error('서버 응답을 확인할 수 없습니다.');
    return data;
  }

  function postJSON(url, payload, signal) {
    return requestJSON(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(payload),
      signal,
    });
  }

  function sameIds(left, right) {
    return left.length === right.length && left.every((id, index) => id === right[index]);
  }

  function updateButtons() {
    const selectedAllowed = state.selectedCopyIds.length > 0 &&
      state.selectedCopyIds.every(id => state.allowedCopyIds.has(id));
    elements.previewButton.disabled = state.busy || !state.archiveReady || !state.accessReady ||
      !state.analyte || !selectedAllowed;
    elements.saveButton.disabled = state.busy || !state.writable || !state.preview || state.savedId !== null;
    elements.metric.disabled = state.busy;
    elements.name.disabled = state.busy;
    elements.minimum.disabled = state.busy;
    elements.maximum.disabled = state.busy;
    root.IndexCalSharedRecords?.setSelectionDisabled(state.busy);
    const reference = state.selectedCopyIds[0];
    elements.selection.textContent = reference
      ? `${state.selectedCopyIds.length}개 선택 · 첫 사본 #${reference}`
      : '0개 선택';
  }

  function clearRenderedResults() {
    state.preview = null;
    state.previewRequest = null;
    state.savedId = null;
    elements.results.hidden = true;
    elements.saved.hidden = true;
    elements.groupRows.replaceChildren();
    elements.levelRows.replaceChildren();
    elements.memberRows.replaceChildren();
    if (root.Plotly && typeof root.Plotly.purge === 'function') root.Plotly.purge(elements.chart);
    elements.chart.replaceChildren();
  }

  function invalidatePreview(message = '') {
    state.generation += 1;
    if (previewController) previewController.abort();
    previewController = null;
    state.busy = false;
    clearRenderedResults();
    if (message) setStatus(message);
    updateButtons();
  }

  function readRange() {
    if (elements.minimum.validity.badInput || elements.maximum.validity.badInput) {
      throw new Error('농도 범위에는 유한한 숫자를 입력하세요.');
    }
    const minimumText = elements.minimum.value.trim();
    const maximumText = elements.maximum.value.trim();
    const minimum = minimumText === '' ? null : Number(minimumText);
    const maximum = maximumText === '' ? null : Number(maximumText);
    if ((minimum !== null && !finiteNumber(minimum)) || (maximum !== null && !finiteNumber(maximum))) {
      throw new Error('농도 범위에는 유한한 숫자를 입력하세요.');
    }
    if (minimum !== null && maximum !== null && minimum > maximum) {
      throw new Error('농도 최솟값은 최댓값보다 클 수 없습니다.');
    }
    return {minimum, maximum};
  }

  function groupKey(member) {
    return `${displayValue(member.company_id)}\u0000${displayValue(member.batch_id)}`;
  }

  function groupLabel(member) {
    const company = member.company_name || `회사 #${displayValue(member.company_id)}`;
    return `${company} · batch #${displayValue(member.batch_id)}`;
  }

  function unitKey(unit) {
    return unit === null || unit === undefined || unit === '' ? '' : String(unit);
  }

  function levelKey(concentration, unit) {
    return `${unitKey(unit)}\u0000${concentration}`;
  }

  function compareLevels(left, right) {
    if (left.concentration !== right.concentration) return left.concentration - right.concentration;
    return unitKey(left.unit).localeCompare(unitKey(right.unit), 'ko');
  }

  function memberRecord(member) {
    const notebook = member?.notebook;
    return notebook && typeof notebook === 'object' && notebook.record && typeof notebook.record === 'object'
      ? notebook.record : {};
  }

  function sampleDescription(member) {
    const record = memberRecord(member);
    const parts = [];
    const {label} = window.IndexCalSharedSample(record);
    parts.push(`시료 ${label}`);
    if (record.detector) parts.push(`검출 물질 ${record.detector}`);
    if (record.detector_concentration !== null && record.detector_concentration !== undefined && record.detector_concentration !== '') {
      parts.push(`검출 물질 농도 ${record.detector_concentration} ${displayValue(record.detector_unit)}`);
    }
    if (record.program) parts.push(`프로그램 ${record.program}`);
    if (record.notes) parts.push(`메모 ${record.notes}`);
    return parts.length ? parts.join(' · ') : '기록 없음';
  }

  function buildRows(snapshot) {
    const results = new Map();
    for (const candidate of Array.isArray(snapshot.baseline?.results) ? snapshot.baseline.results : []) {
      const id = positiveId(candidate?.member_id);
      if (!id) continue;
      results.set(id, {
        value: finiteNumber(candidate.value) ? candidate.value : null,
        error: typeof candidate.error === 'string' && candidate.error ? candidate.error : null,
        details: candidate.details && typeof candidate.details === 'object' ? candidate.details : {},
      });
    }
    const common = new Set(Array.isArray(snapshot.common_ids) ? snapshot.common_ids.map(positiveId).filter(Boolean) : []);
    const rangeIds = new Set(Array.isArray(snapshot.range_ids) ? snapshot.range_ids.map(positiveId).filter(Boolean) : []);
    const rangeCommon = new Set(Array.isArray(snapshot.range_common_ids)
      ? snapshot.range_common_ids.map(positiveId).filter(Boolean) : []);
    return (Array.isArray(snapshot.members) ? snapshot.members : []).map(member => {
      const id = positiveId(member?.id);
      const calculated = results.get(id) || {value: null, error: '계산 결과가 없습니다.', details: {}};
      const concentration = finiteNumber(member?.concentration) ? member.concentration : null;
      const scoped = rangeIds.has(id);
      const valid = common.has(id);
      return {
        member,
        id,
        concentration,
        unit: unitKey(member?.unit),
        value: calculated.value,
        error: calculated.error,
        details: calculated.details,
        groupKey: groupKey(member),
        groupLabel: groupLabel(member),
        scoped,
        valid,
        included: rangeCommon.has(id),
      };
    });
  }

  function groupedRows(rows) {
    const groups = new Map();
    for (const row of rows) {
      if (!groups.has(row.groupKey)) {
        groups.set(row.groupKey, {key: row.groupKey, label: row.groupLabel, rows: [], firstId: row.id});
      }
      groups.get(row.groupKey).rows.push(row);
    }
    return [...groups.values()];
  }

  function buildStatistics(rows, metric, referenceGroupKey) {
    const stats = root.IndexCalStats;
    const groups = groupedRows(rows);
    const groupLevels = new Map();
    for (const group of groups) {
      const levels = new Set(group.rows.filter(row => row.included)
        .map(row => levelKey(row.concentration, row.unit)));
      groupLevels.set(group.key, levels);
    }
    let commonLevels = null;
    for (const levels of groupLevels.values()) {
      commonLevels = commonLevels === null
        ? new Set(levels)
        : new Set([...commonLevels].filter(key => levels.has(key)));
    }
    commonLevels = commonLevels || new Set();

    const groupStats = [];
    const levelStats = [];
    for (const group of groups) {
      const units = new Map();
      for (const row of group.rows) {
        if (!units.has(row.unit)) units.set(row.unit, []);
        units.get(row.unit).push(row);
      }
      for (const [unit, unitRows] of units) {
        const included = unitRows.filter(row => row.included)
          .map(row => ({concentration: row.concentration, [metric]: row.value}));
        const levels = stats ? stats.group(included) : [];
        const regression = stats ? stats.regression(levels, metric) : {
          slope: null, intercept: null, r2: null, n: 0, levels: 0,
        };
        const lod = stats ? stats.lod(included, metric, regression) : null;
        const entry = {group, unit, rows: unitRows, included, levels, regression, lod};
        groupStats.push(entry);
        for (const level of levels) {
          const summary = level.metrics?.[metric] || {n: 0, mean: null, sd: null, cv: null};
          levelStats.push({
            group,
            unit,
            concentration: level.concentration,
            summary,
            common: commonLevels.has(levelKey(level.concentration, unit)),
          });
        }
      }
    }

    levelStats.sort((left, right) => {
      const groupOrder = groups.indexOf(left.group) - groups.indexOf(right.group);
      return groupOrder || compareLevels(left, right);
    });
    const referenceMeans = new Map();
    for (const level of levelStats) {
      if (level.group.key === referenceGroupKey && finiteNumber(level.summary.mean)) {
        referenceMeans.set(levelKey(level.concentration, level.unit), level.summary.mean);
      }
    }
    for (const level of levelStats) {
      const reference = referenceMeans.get(levelKey(level.concentration, level.unit));
      level.difference = level.common && finiteNumber(level.summary.mean) && finiteNumber(reference)
        ? level.summary.mean - reference : null;
    }
    return {groups, groupStats, levelStats, commonLevels};
  }

  function renderChart(statistics, metric) {
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.chart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }
    const units = new Set(statistics.groupStats.map(group => group.unit));
    const categorical = units.size > 1;
    const traces = [];
    statistics.groupStats.forEach((entry, index) => {
      const color = colors[index % colors.length];
      const points = entry.rows.filter(row => row.scoped && row.concentration !== null);
      const xValue = concentration => categorical
        ? `${formatNumber(concentration)} ${entry.unit || '단위 미입력'}`
        : concentration;
      traces.push({
        type: 'scatter',
        mode: 'markers',
        name: `${entry.group.label}${units.size > 1 ? ` [${entry.unit || '단위 미입력'}]` : ''} · 개별`,
        x: points.map(row => xValue(row.concentration)),
        y: points.map(row => row.valid ? row.value : null),
        text: points.map(row => `사본 #${row.id} · ${displayValue(row.member.filename)}<br>${sampleDescription(row.member)}`),
        marker: {color, size: 8, opacity: 0.72},
        hovertemplate: '%{text}<br>농도 %{x}<br>값 %{y:.6g}<extra></extra>',
      });
      const levels = entry.levels.filter(level => finiteNumber(level.concentration));
      traces.push({
        type: 'scatter',
        mode: 'lines+markers',
        name: `${entry.group.label}${units.size > 1 ? ` [${entry.unit || '단위 미입력'}]` : ''} · 평균`,
        x: levels.map(level => xValue(level.concentration)),
        y: levels.map(level => finiteNumber(level.metrics?.[metric]?.mean) ? level.metrics[metric].mean : null),
        error_y: {
          type: 'data',
          array: levels.map(level => finiteNumber(level.metrics?.[metric]?.sd) ? level.metrics[metric].sd : NaN),
          visible: true,
          color,
        },
        marker: {color, size: 11, symbol: 'diamond'},
        line: {color, width: 2},
        hovertemplate: '농도 %{x}<br>평균 %{y:.6g}<extra></extra>',
      });
      if (finiteNumber(entry.regression.slope) && finiteNumber(entry.regression.intercept) && levels.length >= 2) {
        const first = levels[0].concentration;
        const last = levels[levels.length - 1].concentration;
        traces.push({
          type: 'scatter',
          mode: 'lines',
          name: `${entry.group.label}${units.size > 1 ? ` [${entry.unit || '단위 미입력'}]` : ''} · 회귀`,
          x: [xValue(first), xValue(last)],
          y: [
            entry.regression.slope * first + entry.regression.intercept,
            entry.regression.slope * last + entry.regression.intercept,
          ],
          line: {color, width: 1.5, dash: 'dash'},
          hovertemplate: '회귀값 %{y:.6g}<extra></extra>',
        });
      }
    });
    root.Plotly.react(elements.chart, traces, {
      margin: {l: 58, r: 20, t: 42, b: 56},
      title: {text: `${metricLabels[metric] || metric} · 공통 계산 개별값과 평균`, font: {size: 14}},
      xaxis: {title: units.size === 1 ? `농도 (${[...units][0] || '단위 미입력'})` : '농도 · 단위', type: categorical ? 'category' : 'linear'},
      yaxis: {title: metricLabels[metric] || metric},
      legend: {orientation: 'h', y: -0.24},
      hovermode: 'closest',
      paper_bgcolor: '#fff',
      plot_bgcolor: '#fff',
      uirevision: state.preview?.preview_token || 'shared-comparison',
    }, {responsive: true, displaylogo: false, modeBarButtonsToRemove: ['lasso2d', 'select2d']});
  }

  function renderGroupTable(statistics) {
    elements.groupRows.replaceChildren();
    if (!statistics.groupStats.length) {
      const row = document.createElement('tr');
      const cell = appendCell(row, '선택 범위에 계산 가능한 숫자 농도가 없습니다.');
      cell.colSpan = 8;
      elements.groupRows.append(row);
      return;
    }
    for (const entry of statistics.groupStats) {
      const row = document.createElement('tr');
      appendCell(row, entry.group.label);
      appendCell(row, entry.unit || '미입력');
      appendCell(row, String(entry.regression.n || 0), 'num');
      appendCell(row, String(entry.regression.levels || 0), 'num');
      appendCell(row, formatNumber(entry.regression.slope), 'num');
      appendCell(row, formatNumber(entry.regression.intercept), 'num');
      appendCell(row, formatNumber(entry.regression.r2), 'num');
      const lodCell = appendCell(row, formatNumber(entry.lod?.value), 'num');
      if (entry.lod) {
        lodCell.title = `0농도 n=${entry.lod.negativeN}, 평균 ${formatNumber(entry.lod.negativeMean)}, 표본 SD ${formatNumber(entry.lod.negativeSd)}, 계수 ${entry.lod.factor}`;
      } else {
        lodCell.title = '서로 다른 농도 3개, 양의 기울기, 0농도 반복 n≥3 및 양의 표본 SD가 필요합니다.';
      }
      elements.groupRows.append(row);
    }
  }

  function renderLevelTable(statistics) {
    elements.levelRows.replaceChildren();
    if (!statistics.levelStats.length) {
      const row = document.createElement('tr');
      const cell = appendCell(row, '선택 범위에 요약할 유효값이 없습니다.');
      cell.colSpan = 8;
      elements.levelRows.append(row);
      return;
    }
    for (const level of statistics.levelStats) {
      const row = document.createElement('tr');
      appendCell(row, level.group.label);
      appendCell(row, formatNumber(level.concentration), 'num');
      appendCell(row, level.unit || '미입력');
      appendCell(row, String(level.summary.n || 0), 'num');
      appendCell(row, formatNumber(level.summary.mean), 'num');
      appendCell(row, formatNumber(level.summary.sd), 'num');
      appendCell(row, formatNumber(level.summary.cv), 'num');
      const difference = appendCell(row, level.common ? formatSigned(level.difference) : '비공통 수준', 'num');
      difference.title = level.common
        ? '같은 농도와 단위에서 참조 그룹 평균을 뺀 부호 있는 차이입니다.'
        : '모든 연구실·배치 그룹에 공통인 농도와 단위가 아니므로 차이를 계산하지 않습니다.';
      elements.levelRows.append(row);
    }
  }

  function renderMemberTable(rows) {
    elements.memberRows.replaceChildren();
    for (const rowData of rows) {
      const member = rowData.member;
      const row = document.createElement('tr');
      appendCell(row, `#${rowData.id}`);
      appendCell(row, rowData.groupLabel);
      appendCell(row, `${displayValue(member.filename)} · source #${displayValue(member.source_id)} · run #${displayValue(member.run_id)} · 입력 판본 ${displayValue(member.version)}`);
      const sample = appendCell(row, sampleDescription(member), 'shared-member-sample');
      sample.title = sample.textContent;
      appendCell(row, rowData.concentration === null ? 'null' : formatNumber(rowData.concentration), 'num');
      appendCell(row, rowData.unit || '미입력');
      appendCell(row, rowData.value === null ? 'null' : formatNumber(rowData.value), 'num');
      const notes = [];
      if (rowData.concentration === null) notes.push('농도 누락 · 통계/그래프 제외');
      else if (!rowData.scoped) notes.push('입력 범위 제외');
      else notes.push('입력 범위 포함');
      if (rowData.error) notes.push(rowData.error);
      else if (!rowData.valid) notes.push('공통 유효 집합 제외');
      appendCell(row, notes.join(' · '), rowData.error ? 'warn' : '');
      elements.memberRows.append(row);
    }
  }

  function rangeLabel(range) {
    if (range.minimum === null && range.maximum === null) return '전체 숫자 농도 (농도 누락 제외)';
    if (range.minimum === null) return `${formatNumber(range.maximum)} 이하 (농도 누락 제외)`;
    if (range.maximum === null) return `${formatNumber(range.minimum)} 이상 (농도 누락 제외)`;
    return `${formatNumber(range.minimum)}–${formatNumber(range.maximum)} (농도 누락 제외)`;
  }

  function baselineLabel(baseline) {
    const source = baseline.setting_id === null || baseline.setting_id === undefined
      ? '기존 기본값'
      : `공통 설정 #${baseline.setting_id} · v${displayValue(baseline.version)}`;
    return `${source} · ${JSON.stringify(baseline.value)}`;
  }

  function renderPreview(snapshot, request) {
    const rows = buildRows(snapshot);
    const referenceId = request.member_ids[0];
    const referenceRow = rows.find(row => row.id === referenceId) || rows[0];
    const referenceGroupKey = referenceRow?.groupKey || '';
    const statistics = buildStatistics(rows, request.metric, referenceGroupKey);
    const units = [...new Set(rows.map(row => row.unit || '미입력'))].sort((a, b) => a.localeCompare(b, 'ko'));
    const commonIds = Array.isArray(snapshot.common_ids) ? snapshot.common_ids.map(positiveId).filter(Boolean) : [];
    const rangeIds = Array.isArray(snapshot.range_ids) ? snapshot.range_ids.map(positiveId).filter(Boolean) : [];
    const rangeCommonIds = Array.isArray(snapshot.range_common_ids)
      ? snapshot.range_common_ids.map(positiveId).filter(Boolean) : [];
    const commonLevelLabels = [];
    for (const key of statistics.commonLevels) {
      const [unit, concentration] = key.split('\u0000');
      commonLevelLabels.push({unit, concentration: Number(concentration)});
    }
    commonLevelLabels.sort(compareLevels);

    elements.analyte.textContent = state.analyte;
    elements.baseline.textContent = baselineLabel(snapshot.baseline || {});
    elements.range.textContent = rangeLabel(snapshot.concentration_range);
    elements.units.textContent = units.join(', ') || '미입력';
    elements.common.textContent = `${rangeCommonIds.length}/${rangeIds.length}개 · 범위 내 계산 제외 ${rangeIds.length - rangeCommonIds.length}개`;
    elements.calculationValid.textContent = `${commonIds.length}/${rows.length}개 · 전체 계산 제외 ${rows.length - commonIds.length}개`;
    elements.reference.textContent = referenceRow
      ? `${referenceRow.groupLabel} (첫 선택 사본 #${referenceRow.id})`
      : '—';
    elements.levels.textContent = commonLevelLabels.length
      ? commonLevelLabels.map(level => `${formatNumber(level.concentration)} ${level.unit || '단위 미입력'}`).join(', ')
      : '없음';
    elements.created.textContent = `${formatTime(snapshot.created_at)} (KST 표시)`;
    elements.results.hidden = false;
    renderChart(statistics, request.metric);
    renderGroupTable(statistics);
    renderLevelTable(statistics);
    renderMemberTable(rows);
  }

  function exportURL(recordId, format) {
    const template = panel.dataset.exportUrlTemplate;
    const path = template.replace(/\/0(?=\/|$)/, `/${recordId}`);
    const url = new URL(path, window.location.href);
    url.searchParams.set('analyte', state.analyte);
    url.searchParams.set('format', format);
    return url.toString();
  }

  function workspaceURL(recordId) {
    const url = new URL(panel.dataset.workspaceUrl, window.location.href);
    url.searchParams.set('analyte', state.analyte);
    url.searchParams.set('record_id', String(recordId));
    return url.toString();
  }

  async function loadAccess(analyte) {
    const sequence = ++state.accessSequence;
    if (accessController) accessController.abort();
    accessController = new AbortController();
    state.accessReady = false;
    state.writable = false;
    state.allowedCopyIds = new Set();
    elements.access.textContent = '공동 비교 접근 권한을 확인하는 중입니다.';
    updateButtons();
    if (!analyte) {
      state.accessReady = true;
      elements.access.textContent = '분석 대상을 선택하세요.';
      updateButtons();
      return;
    }
    const url = new URL(panel.dataset.dataUrl, window.location.href);
    url.searchParams.set('analyte', analyte);
    try {
      const data = await requestJSON(url.toString(), {signal: accessController.signal});
      if (sequence !== state.accessSequence || analyte !== state.analyte) return;
      const members = Array.isArray(data.members) ? data.members : [];
      state.allowedCopyIds = new Set(members.map(member => positiveId(member?.id)).filter(Boolean));
      state.writable = data.writable === true;
      state.accessReady = true;
      elements.access.textContent = state.writable
        ? '현재 인증된 사용자는 미리보기를 별도 비교 기록으로 저장할 수 있습니다.'
        : '방문자는 공통 계산 미리보기만 사용할 수 있으며 비교 기록을 저장할 수 없습니다.';
    } catch (error) {
      if (error.name === 'AbortError' || sequence !== state.accessSequence) return;
      state.accessReady = false;
      elements.access.textContent = `접근 정보 확인 실패: ${error.message}`;
      setStatus(error.message, true);
    } finally {
      if (sequence === state.accessSequence) {
        accessController = null;
        updateButtons();
      }
    }
  }

  function handleArchiveState(detail) {
    if (!detail || typeof detail !== 'object') return;
    const analyte = typeof detail.analyte === 'string' ? detail.analyte : '';
    const visible = Array.isArray(detail.visibleCopyIds)
      ? detail.visibleCopyIds.map(positiveId).filter(Boolean) : [];
    const selected = Array.isArray(detail.selectedCopyIds)
      ? detail.selectedCopyIds.map(positiveId).filter(id => id && visible.includes(id)) : [];
    const changed = analyte !== state.analyte || !sameIds(visible, state.visibleCopyIds) ||
      !sameIds(selected, state.selectedCopyIds);
    state.analyte = analyte;
    state.visibleCopyIds = visible;
    state.selectedCopyIds = selected;
    state.archiveReady = detail.phase !== 'loading';
    if (changed || detail.phase === 'loading' || detail.phase === 'error') {
      let message = selected.length ? '선택이 변경되었습니다. 다시 비교하세요.' : '비교할 공동 사본을 체크하세요.';
      if (detail.phase === 'loading') message = '분석 대상의 공동 사본을 불러오는 중입니다.';
      if (detail.phase === 'error') message = '공동 사본 목록을 불러오지 못해 비교할 수 없습니다.';
      invalidatePreview(message);
    } else {
      updateButtons();
    }
    if (detail.phase === 'ready') loadAccess(analyte);
  }

  async function previewComparison() {
    let range;
    try {
      range = readRange();
    } catch (error) {
      setStatus(error.message, true);
      return;
    }
    const memberIds = [...state.selectedCopyIds];
    const payload = {
      metric: elements.metric.value,
      member_ids: memberIds,
      candidates: [],
      name: elements.name.value.trim(),
      concentration_range: range,
    };
    invalidatePreview();
    const generation = state.generation;
    state.busy = true;
    previewController = new AbortController();
    updateButtons();
    setStatus(`선택 사본 ${memberIds.length}개의 공통 계산 미리보기를 만드는 중입니다.`);
    const url = new URL(panel.dataset.previewUrl, window.location.href);
    url.searchParams.set('analyte', state.analyte);
    try {
      const data = await postJSON(url.toString(), payload, previewController.signal);
      if (generation !== state.generation || !sameIds(memberIds, state.selectedCopyIds)) return;
      if (!data || !data.baseline || !Array.isArray(data.members) ||
          !Array.isArray(data.common_ids) || !Array.isArray(data.range_ids) ||
          !Array.isArray(data.range_common_ids) || !data.concentration_range ||
          typeof data.concentration_range !== 'object' || typeof data.preview_token !== 'string') {
        throw new Error('공통 계산 미리보기 응답이 올바르지 않습니다.');
      }
      state.preview = data;
      state.previewRequest = {...payload, preview_token: data.preview_token};
      state.busy = false;
      renderPreview(data, payload);
      setStatus(`공통 계산 미리보기 ${data.members.length}개 사본을 표시했습니다.`);
    } catch (error) {
      if (error.name === 'AbortError' || generation !== state.generation) return;
      state.busy = false;
      clearRenderedResults();
      setStatus(error.message, true);
    } finally {
      if (generation === state.generation) {
        previewController = null;
        updateButtons();
      }
    }
  }

  async function saveComparison() {
    if (!state.preview || !state.previewRequest || !state.writable || state.savedId !== null) return;
    const generation = state.generation;
    const payload = {...state.previewRequest};
    state.busy = true;
    updateButtons();
    setStatus('현재 미리보기를 재현 가능한 비교 기록으로 저장하는 중입니다.');
    const url = new URL(panel.dataset.recordsUrl, window.location.href);
    url.searchParams.set('analyte', state.analyte);
    try {
      const data = await postJSON(url.toString(), payload);
      if (generation !== state.generation) return;
      const recordId = positiveId(data?.id);
      if (!recordId) throw new Error('저장된 비교 기록 ID를 확인할 수 없습니다.');
      state.savedId = recordId;
      elements.savedLabel.textContent = `비교 기록 #${recordId} 저장 완료`;
      elements.csv.href = exportURL(recordId, 'csv');
      elements.xlsx.href = exportURL(recordId, 'xlsx');
      elements.workspace.href = workspaceURL(recordId);
      elements.saved.hidden = false;
      setStatus(`비교 기록 #${recordId}을 저장했습니다.`);
    } catch (error) {
      if (generation !== state.generation) return;
      setStatus(error.message, true);
    } finally {
      if (generation === state.generation) {
        state.busy = false;
        updateButtons();
      }
    }
  }

  document.addEventListener('indexcal:shared-records', event => handleArchiveState(event.detail));
  elements.metric.addEventListener('change', () => invalidatePreview('지표가 변경되었습니다. 다시 비교하세요.'));
  elements.name.addEventListener('input', () => invalidatePreview('비교 기록 이름이 변경되었습니다. 다시 비교하세요.'));
  elements.minimum.addEventListener('input', () => invalidatePreview('농도 범위가 변경되었습니다. 다시 비교하세요.'));
  elements.maximum.addEventListener('input', () => invalidatePreview('농도 범위가 변경되었습니다. 다시 비교하세요.'));
  elements.previewButton.addEventListener('click', previewComparison);
  elements.saveButton.addEventListener('click', saveComparison);

  const archiveAPI = root.IndexCalSharedRecords;
  if (archiveAPI) {
    handleArchiveState({
      phase: 'ready',
      analyte: archiveAPI.getAnalyte(),
      visibleCopyIds: archiveAPI.getVisibleCopyIds(),
      selectedCopyIds: archiveAPI.getSelectedCopyIds(),
    });
  } else {
    elements.access.textContent = '공동 자료 목록을 불러오는 중입니다.';
    updateButtons();
  }
}(window));
