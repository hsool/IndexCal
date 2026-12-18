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
    regressionMin: null,
    regressionMax: null,
    regressionRangeValid: true,
    focusedRunId: null,
    focusRequest: 0,
    focusController: null,
    initialized: false,
    externallyReplaced: false,
  };
  let elements = {};
  const notebookLoaders = new WeakMap();

  function rowKey(row, index) {
    if (row && row.item_id !== undefined && row.item_id !== null) {
      return `${typeof row.item_id}:${String(row.item_id)}`;
    }
    return `index:${index}`;
  }

  function isSucceeded(row) {
    return Boolean(row) && row.status === 'succeeded';
  }

  function isAnalysisDashboard() {
    return Boolean(elements.dashboard?.hasAttribute('data-analysis-batch-id'));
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

  function rawRow(row) {
    if (!isSucceeded(row)) return Object.assign({}, row);
    return {
      ...row,
      alpha: 1,
      index_t50: row.uncorrected_t50,
      index_auc: row.uncorrected_auc,
      warnings: row.uncorrected_t50 == null || row.uncorrected_auc == null
        ? ['RAW_VIEW_UNAVAILABLE']
        : row.raw_warnings ?? [],
      alpha_mode: 'off',
    };
  }

  function derivedVersions(row) {
    return Array.isArray(row && row.derived_versions)
      ? row.derived_versions.filter(version => version && typeof version === 'object')
      : [];
  }

  function selectedDerivedSettingId() {
    return state.resultView.startsWith('derived:') ? state.resultView.slice('derived:'.length) : null;
  }

  function derivedEntry(row, settingId = selectedDerivedSettingId()) {
    if (settingId === null) return null;
    return derivedVersions(row).find(version => String(version.setting_id) === settingId) || null;
  }

  function derivedMetric(settingId = selectedDerivedSettingId()) {
    if (settingId === null) return null;
    for (const row of state.rows) {
      const version = derivedEntry(row, settingId);
      if (version && DASHBOARD_METRICS.includes(version.metric)) return version.metric;
    }
    return null;
  }

  function derivedAlpha(version, metric) {
    if (metric !== 'index_t50') return 1;
    if (!version || version.error || !stats.finiteNumber(version.value)) return null;
    const actual = version.details && typeof version.details === 'object' ? version.details.alpha : null;
    if (stats.finiteNumber(actual) && actual > 0) return actual;
    return null;
  }

  function displayedRow(row) {
    if (state.resultView === 'stored') return {...row, warnings: row.display_warnings ?? row.warnings};
    const displayed = rawRow(row);
    const settingId = selectedDerivedSettingId();
    if (settingId === null || !isSucceeded(row)) return displayed;

    const version = derivedEntry(row, settingId);
    const metric = version && DASHBOARD_METRICS.includes(version.metric)
      ? version.metric
      : derivedMetric(settingId);
    if (metric) {
      displayed[metric] = version && !version.error && stats.finiteNumber(version.value)
        ? version.value
        : null;
    }
    const details = version && version.details && typeof version.details === 'object'
      ? version.details
      : {};
    displayed.alpha = derivedAlpha(version, metric);
    displayed.alpha_mode = version && version.metric === 'index_t50'
      ? (typeof details.mode === 'string' ? details.mode : null)
      : 'off';
    displayed.derived_view = version;
    displayed.derived_metric = metric;
    displayed.qc_basis = metric === 'index_t50' ? 'raw' : null;
    displayed.derived_error = version
      ? (version.error || (stats.finiteNumber(version.value) ? null : '계산값이 저장되지 않았습니다.'))
      : '이 결과에는 선택한 설정의 계산값이 없습니다.';
    return displayed;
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

    const focusedStillPresent = state.rows.some(row => (
      row.run_id !== undefined && row.run_id !== null && String(row.run_id) === String(state.focusedRunId)
    ));
    if (!focusedStillPresent) {
      const first = state.rows.find(row => isSucceeded(row) && row.run_id !== undefined && row.run_id !== null);
      state.focusedRunId = first ? first.run_id : null;
    }
  }

  function replaceRows(candidates) {
    state.externallyReplaced = true;
    setRows(candidates);
    if (state.initialized) {
      renderResultViewOptions();
      renderAll(true);
      loadFocusedRun();
    }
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

  function analysisConcentrationUnit() {
    if (!elements.dashboard?.hasAttribute('data-analysis-batch-id')) return null;
    const units = new Set(state.rows.map(row => (
      typeof row.concentration_unit === 'string' ? row.concentration_unit.trim() : ''
    )));
    return units.size === 1 ? [...units][0] || null : null;
  }

  function concentrationAxisTitle() {
    const unit = analysisConcentrationUnit();
    if (unit) return `농도 (${unit})`;
    return elements.dashboard?.hasAttribute('data-analysis-batch-id')
      ? '농도'
      : '농도 (pg/mL)';
  }

  function renderConcentrationUnit() {
    if (!isAnalysisDashboard()) return;
    const label = concentrationAxisTitle();
    if (elements.statisticsConcentrationHeading) {
      elements.statisticsConcentrationHeading.textContent = '농도';
    }
    if (elements.resultConcentrationHeading) {
      elements.resultConcentrationHeading.textContent = label;
    }
  }

  function renderAnalysisExportLinks() {
    if (!elements.dashboard?.hasAttribute('data-analysis-batch-id')) return;
    const batchId = Number(elements.dashboard.dataset.analysisBatchId);
    for (const link of elements.dashboard.querySelectorAll('[data-batch-export]')) {
      const href = new URL(link.href, document.baseURI);
      href.searchParams.delete('batch_id');
      href.searchParams.delete('company_id');
      href.searchParams.delete('analysis_batch_id');
      href.searchParams.delete('item_ids');
      if (Number.isSafeInteger(batchId) && batchId > 0) {
        href.searchParams.set('analysis_batch_id', String(batchId));
      }
      link.href = href.toString();
      link.hidden = !Number.isSafeInteger(batchId) || batchId <= 0 || state.rows.length === 0;
    }
  }

  function metricLabel(metric) {
    return metricLabels[metric] || String(metric || '지표');
  }

  function settingSummary(version) {
    if (!version) return '';
    const setting = version.setting && typeof version.setting === 'object' ? version.setting : {};
    const values = Object.entries(setting).map(([key, value]) => `${key}=${String(value)}`);
    return values.join(' · ');
  }

  function derivedOptionLabel(version) {
    const analyte = typeof version.analyte === 'string' && version.analyte.trim()
      ? `${version.analyte.trim()} · `
      : '';
    const revision = version.version === undefined || version.version === null ? '' : ` v${version.version}`;
    const setting = settingSummary(version);
    return `${analyte}${metricLabel(version.metric)}${revision}${setting ? ` · 요청 ${setting}` : ''}`;
  }

  function renderMethodNote(version) {
    if (!elements.methodNote) return;
    if (!version || state.resultView === 'raw' || state.resultView === 'stored') {
      elements.methodNote.textContent = 'K-adj RSF와 Soft-K RSF는 기본 저장 계산값이며 현재 표시 기준과 독립적입니다.';
      return;
    }
    if (version.metric === 'index_k_adjusted') {
      elements.methodNote.textContent = '선택한 파생 K-adj RSF의 실제 γ는 계수 열에, 계산 방법은 각 행의 파일·상태·상세에 표시합니다. Soft-K RSF는 기본 저장 계산값입니다.';
      return;
    }
    if (version.metric === 'index_soft_k') {
      elements.methodNote.textContent = '선택한 파생 Soft-K RSF의 실제 λ는 계수 열에, TEST/Ref K·최소 R²·계산 방법은 각 행의 파일·상태·상세에 표시합니다. K-adj RSF는 기본 저장 계산값입니다.';
      return;
    }
    elements.methodNote.textContent = '선택한 파생 지표만 교체합니다. K-adj RSF와 Soft-K RSF는 기본 저장 계산값입니다.';
  }

  function renderResultViewOptions() {
    if (!elements.resultView) return;
    const catalog = new Map();
    for (const row of state.rows) {
      for (const version of derivedVersions(row)) {
        if (version.setting_id === undefined || version.setting_id === null) continue;
        const key = String(version.setting_id);
        if (!catalog.has(key)) catalog.set(key, version);
      }
    }
    const current = state.resultView;
    const options = [
      {value: 'raw', label: '보정 OFF (α=1)'},
      {value: 'stored', label: '기존 저장값'},
      ...[...catalog.entries()].map(([settingId, version]) => ({
        value: `derived:${settingId}`,
        label: derivedOptionLabel(version),
      })),
    ];
    elements.resultView.replaceChildren(...options.map(option => {
      const element = document.createElement('option');
      element.value = option.value;
      element.textContent = option.label;
      return element;
    }));
    state.resultView = options.some(option => option.value === current) ? current : 'raw';
    elements.resultView.value = state.resultView;
    renderViewProvenance(catalog.get(selectedDerivedSettingId()));
  }

  function renderViewProvenance(version) {
    if (!elements.viewProvenance) return;
    renderMethodNote(version);
    if (state.resultView === 'raw') {
      elements.viewProvenance.textContent = '보정 OFF (α=1) 기준을 표시합니다. K-adj RSF와 Soft-K RSF는 저장된 기본 계산값입니다.';
      return;
    }
    if (state.resultView === 'stored') {
      elements.viewProvenance.textContent = '각 분석 실행에 저장된 값과 α를 표시하고 내보냅니다.';
      return;
    }
    if (!version) {
      elements.viewProvenance.textContent = '선택한 파생 설정 정보를 찾을 수 없습니다.';
      return;
    }
    elements.viewProvenance.textContent = `파생 설정 #${version.setting_id} · ${derivedOptionLabel(version)} · 원본 기준에서 ${metricLabel(version.metric)}만 교체합니다. 누락 또는 실패 값과 실제 계산 메타데이터는 이전 값이나 요청 설정으로 대체하지 않습니다.`;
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

  function reviewedWarningParts(payload, result) {
    const supplied = payload && payload.display_warnings !== undefined
      ? payload.display_warnings
      : result.display_warnings;
    const warnings = warningParts(supplied !== undefined ? supplied : result.warnings);
    if (supplied !== undefined || (payload && payload.derived && payload.derived.metric === 'index_t50')) {
      return warnings;
    }
    if (stats.finiteNumber(result.index_original) && stats.finiteNumber(result.index_t50)) {
      if ((result.index_original < 0.99 && result.index_t50 >= 1.05)
          || (result.index_t50 < 0.99 && result.index_original >= 1.05)) {
        if (!warnings.includes('INDEX_DIRECTION_MISMATCH')) warnings.push('INDEX_DIRECTION_MISMATCH');
      }
      if (stats.finiteNumber(result.k_diff_percent) && Math.abs(result.k_diff_percent) > 5) {
        if (!warnings.includes('K_DIFF_HIGH')) warnings.push('K_DIFF_HIGH');
      }
    }
    return warnings;
  }

  function qcCell(row) {
    const cell = makeCell('', 'qc-cell');
    const status = {succeeded: '완료', failed: '실패', interrupted: '중단', pending: '대기', running: '분석 중'};
    const parts = [];
    if (row.status !== 'succeeded') parts.push(status[row.status] || '상태 확인 필요');
    if (stats && stats.finiteNumber(row.repair_count) && row.repair_count > 0) {
      parts.push(`시간 복구 ${formatNumber(row.repair_count, 0)}`);
    }
    if (row.qc_basis === 'raw') {
      parts.push('원본 기준 QC (파생 ΔT50 재계산 아님)');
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
      const span = document.createElement('span'); span.className = 'qc-error'; span.textContent = String(row.error); span.title = span.textContent; cell.append(span);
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
    if (row.derived_metric === metric && row.derived_error) return String(row.derived_error);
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
      const selected = row.derived_metric === metric && row.derived_view
        && !row.derived_view.error && stats.finiteNumber(row.derived_view.value);
      const details = selected && row.derived_view.details && typeof row.derived_view.details === 'object'
        ? row.derived_view.details
        : {};
      const diagnostics = [];
      const summary = [];
      const basis = selected ? '선택 실제' : '기본 저장';
      if (metric === 'index_k_adjusted') {
        const gamma = selected ? details.gamma : row.experimental_gamma;
        const method = selected ? details.method_version : row.experimental_method_version;
        if (stats.finiteNumber(gamma)) summary.push(`γ ${formatNumber(gamma, 6)}`);
        diagnostics.push(...summary);
        if (typeof method === 'string' && method.trim()) diagnostics.push(`방법 ${method.trim()}`);
      }
      if (metric === 'index_soft_k') {
        const lambda = selected ? details.soft_lambda : row.experimental_soft_lambda;
        const testK = selected ? details.soft_k_test : null;
        const refK = selected ? details.soft_k_ref : null;
        const minimumR2 = selected ? details.soft_min_r2 : row.soft_min_r2;
        const method = selected ? details.method_version : row.experimental_method_version;
        if (stats.finiteNumber(lambda)) summary.push(`λ ${formatNumber(lambda, 6)}`);
        diagnostics.push(...summary);
        if (stats.finiteNumber(testK)) diagnostics.push(`TEST K ${formatNumber(testK, 8)}`);
        if (stats.finiteNumber(refK)) diagnostics.push(`Ref K ${formatNumber(refK, 8)}`);
        if (stats.finiteNumber(minimumR2)) diagnostics.push(`최소 R² ${formatNumber(minimumR2, 4)}`);
        if (typeof method === 'string' && method.trim()) diagnostics.push(`방법 ${method.trim()}`);
      }
      if (diagnostics.length) {
        const title = `${basis} · ${diagnostics.join(' · ')}`;
        if (isAnalysisDashboard()) {
          cell.title = title;
        } else {
          const diagnostic = document.createElement('small');
          diagnostic.className = 'result-subtext';
          diagnostic.textContent = `${selected ? '선택' : '기본'}${summary.length ? ` · ${summary.join(' · ')}` : ''}`;
          diagnostic.title = title;
          cell.appendChild(diagnostic);
          cell.title = diagnostic.title;
        }
      }
      return cell;
    }
    const cell = makeCell('이용 불가', 'num metric-unavailable');
    const reason = document.createElement('small');
    reason.className = 'result-unavailable-reason';
    reason.textContent = metricUnavailableReason(row, metric);
    cell.title = reason.textContent;
    cell.appendChild(reason);
    return cell;
  }

  function projectedCoefficientTrace(row, name) {
    const metric = {
      gamma: 'index_k_adjusted',
      lambda: 'index_soft_k',
    }[name];
    if (row.derived_metric === metric) {
      const details = row.derived_view?.details;
      if (!details || typeof details !== 'object' || row.derived_view?.error
          || !stats.finiteNumber(row.derived_view?.value)) {
        return {value: null, source: '선택 설정 미산출', applied: false};
      }
      const value = name === 'gamma' ? details.gamma : details.soft_lambda;
      return {
        value: stats.finiteNumber(value) ? value : null,
        source: stats.finiteNumber(value) ? '선택 설정 실제값' : '선택 설정 실제값 없음',
        applied: true,
      };
    }
    const value = name === 'gamma' ? row.experimental_gamma : row.experimental_soft_lambda;
    if (!stats.finiteNumber(row[metric])) {
      return {value: null, source: `${metricLabels[metric]} 미산출`, applied: false};
    }
    return {
      value: stats.finiteNumber(value) ? value : null,
      source: stats.finiteNumber(value) ? '기본 저장 계산값' : '기본 저장 계산값 없음',
      applied: true,
    };
  }

  function coefficientProjection(row) {
    if (!isSucceeded(row)) {
      return ['α', 'γ', 'λ'].map(symbol => ({
        symbol, value: null, source: '분석 미완료', applied: false,
      }));
    }
    let alphaSource = '보정 OFF 표시';
    if (state.resultView === 'stored') {
      alphaSource = '기존 저장값';
    } else if (state.resultView.startsWith('derived:') && row.derived_metric === 'index_t50') {
      alphaSource = stats.finiteNumber(row.alpha) ? '선택 설정 실제값' : '선택 설정 미산출';
    }
    const gamma = projectedCoefficientTrace(row, 'gamma');
    const lambda = projectedCoefficientTrace(row, 'lambda');
    const alphaApplied = stats.finiteNumber(row.index_t50)
      || (row.derived_metric !== 'index_t50' && stats.finiteNumber(row.index_auc));
    const alphaKnown = stats.finiteNumber(row.alpha);
    return [
      {
        symbol: 'α',
        value: alphaApplied && alphaKnown ? row.alpha : null,
        source: !alphaApplied ? 'ΔT50·AUC 적용값 없음' : alphaKnown
          ? alphaSource
          : alphaSource === '선택 설정 미산출' ? alphaSource : `${alphaSource} 없음`,
        applied: alphaApplied,
      },
      {symbol: 'γ', ...gamma},
      {symbol: 'λ', ...lambda},
    ];
  }

  function coefficientProjectionText(row) {
    return coefficientProjection(row).map(entry => (
      `${entry.symbol} ${entry.applied ? entry.value === null ? '미상' : formatNumber(entry.value, 6) : '미적용'} (${entry.source})`
    )).join(' · ');
  }

  function batchCoefficientSummary(entries) {
    const projected = entries
      .map(entry => displayedRow(entry.row))
      .filter(isSucceeded)
      .map(coefficientProjection);
    const incomplete = entries.length - projected.length;
    if (!projected.length) return '완료 표시 투영 계수 미적용';
    const reference = projected[0];
    const allKnown = projected.every(values => values.every(entry => entry.value !== null));
    const allEqual = allKnown && projected.every(values => values.every((entry, index) => (
      entry.value === reference[index].value
    )));
    const summary = allEqual
      ? `완료 표시 투영 ${reference.map(entry => `${entry.symbol} ${formatNumber(entry.value, 6)}`).join(' · ')}`
      : '완료 표시 투영 계수 혼재/미상';
    return incomplete ? `${summary} · 미완료 ${incomplete}개 미적용` : summary;
  }

  function resultStatusLabel(row) {
    return {
      succeeded: '완료',
      failed: '실패',
      interrupted: '중단',
      pending: '대기',
      running: '분석 중',
      reserved: '파일 대기',
    }[row.status] || '상태 미상';
  }

  function appendResultFact(list, term, value, className = '') {
    const name = document.createElement('dt');
    name.textContent = term;
    const detail = document.createElement('dd');
    if (className) detail.className = className;
    detail.textContent = value;
    list.append(name, detail);
    return detail;
  }

  function projectionDiagnostics(row) {
    if (!isSucceeded(row)) return '분석 미완료 · 표시 투영 계수 미적용';
    const diagnostics = [];
    const selected = row.derived_view && !row.derived_view.error
      && stats.finiteNumber(row.derived_view.value);
    const details = selected && row.derived_view.details
      && typeof row.derived_view.details === 'object'
      ? row.derived_view.details
      : {};
    if (row.derived_metric && row.derived_error) {
      diagnostics.push(`선택 파생 미산출: ${String(row.derived_error)}`);
    }
    if (row.derived_metric === 'index_k_adjusted' && selected) {
      if (stats.finiteNumber(details.gamma)) diagnostics.push(`선택 실제 γ ${formatNumber(details.gamma, 6)}`);
      if (typeof details.method_version === 'string' && details.method_version.trim()) {
        diagnostics.push(`방법 ${details.method_version.trim()}`);
      }
    } else if (row.derived_metric === 'index_soft_k' && selected) {
      if (stats.finiteNumber(details.soft_lambda)) diagnostics.push(`선택 실제 λ ${formatNumber(details.soft_lambda, 6)}`);
      if (stats.finiteNumber(details.soft_k_test)) diagnostics.push(`TEST K ${formatNumber(details.soft_k_test, 8)}`);
      if (stats.finiteNumber(details.soft_k_ref)) diagnostics.push(`Ref K ${formatNumber(details.soft_k_ref, 8)}`);
      if (stats.finiteNumber(details.soft_min_r2)) diagnostics.push(`최소 R² ${formatNumber(details.soft_min_r2, 4)}`);
      if (typeof details.method_version === 'string' && details.method_version.trim()) {
        diagnostics.push(`방법 ${details.method_version.trim()}`);
      }
    }
    if (!diagnostics.length) {
      if (stats.finiteNumber(row.experimental_gamma)) diagnostics.push(`기본 저장 γ ${formatNumber(row.experimental_gamma, 6)}`);
      if (stats.finiteNumber(row.experimental_soft_lambda)) diagnostics.push(`기본 저장 λ ${formatNumber(row.experimental_soft_lambda, 6)}`);
      if (typeof row.experimental_method_version === 'string' && row.experimental_method_version.trim()) {
        diagnostics.push(`방법 ${row.experimental_method_version.trim()}`);
      }
    }
    return diagnostics.length ? diagnostics.join(' · ') : '실제 계산 진단 기록 없음';
  }

  function analysisResultDetails(row, detailUrl) {
    const details = document.createElement('details');
    details.className = 'result-row-details';
    const summary = document.createElement('summary');
    const status = document.createElement('span');
    status.className = `result-summary-status ${isSucceeded(row) ? 'ok' : 'warn'}`;
    status.textContent = `상세 보기 · ${resultStatusLabel(row)}`;
    summary.append(status);
    const facts = document.createElement('dl');
    appendResultFact(facts, '파일', String(row.filename || '파일명 기록 없음'), 'result-detail-filename');
    appendResultFact(facts, '상태', resultStatusLabel(row));
    appendResultFact(facts, '오류', row.error ? String(row.error) : '없음', row.error ? 'qc-error' : '');
    appendResultFact(facts, '측정 시작', row.measurement_time || '미상');
    appendResultFact(facts, '실제 적용 계수', coefficientProjectionText(row), 'result-coefficient-trace');
    appendResultFact(facts, '표시 투영', projectionDiagnostics(row), 'result-projection-diagnostics');

    const qc = appendResultFact(facts, '품질 확인', '');
    const warnings = warningParts(row.warnings);
    if (!warnings.length) {
      qc.textContent = isSucceeded(row) ? '추가 경고 없음' : '실행 결과 없음';
    } else {
      for (const warning of warnings) {
        if (root.IndexCalQC && typeof root.IndexCalQC.badge === 'function') {
          qc.appendChild(root.IndexCalQC.badge(warning));
        } else {
          qc.appendChild(document.createTextNode(warning));
        }
      }
    }

    const links = document.createElement('div');
    links.className = 'result-detail-links';
    const raw = safeHref(row.raw_url);
    if (detailUrl) appendLinkOrText(links, '실행 상세', detailUrl.href);
    else {
      const unavailable = document.createElement('span');
      unavailable.textContent = '실행 상세 없음';
      links.appendChild(unavailable);
    }
    links.appendChild(document.createTextNode(' · '));
    if (raw) appendLinkOrText(links, '원본', raw);
    else {
      const unavailable = document.createElement('span');
      unavailable.textContent = '원본 없음';
      links.appendChild(unavailable);
    }
    details.append(summary, facts, links);
    return details;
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

  function observedStartOrderKey(value) {
    if (typeof value !== 'string') return null;
    const raw = value.trim();
    const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(?:Z|[+-]\d{2}:\d{2})?$/.exec(raw);
    if (!match) return null;
    const [, year, month, day, hour, minute, second = '00', fraction = ''] = match;
    return `${year}-${month}-${day}T${hour}:${minute}:${second}.${fraction.padEnd(9, '0')}`;
  }

  function earliestObservedStart(entries) {
    const observed = entries
      .map(entry => {
        const raw = typeof entry.row.observed_start === 'string'
          ? entry.row.observed_start.trim()
          : '';
        const order = observedStartOrderKey(raw);
        return order
          ? {raw, order, label: entry.row.measurement_time || raw}
          : null;
      })
      .filter(Boolean)
      .sort((left, right) => left.order < right.order ? -1 : left.order > right.order ? 1 : 0);
    return observed[0] || null;
  }

  function batchHeader(batchId, entries, columns, className, includeObserved = false) {
    const header = document.createElement('tr');
    header.className = className;
    const label = document.createElement('th');
    label.colSpan = columns;
    const title = document.createElement('span');
    title.className = 'batch-result-label';
    const observed = includeObserved ? earliestObservedStart(entries) : null;
    if (includeObserved) title.dataset.observedStart = observed?.raw || '';
    const observedLabel = !includeObserved
      ? ''
      : observed
        ? ` · 대표 원본 시작 ${observed.label}`
        : ' · 대표 원본 시작 미상';
    title.textContent = batchId === null ? '배치 정보 없음' : `배치 #${batchId}`;
    title.appendChild(document.createTextNode(
      `${observedLabel} · ${entries.length}개 결과${entries.some(entry => entry.row.batch_visibility === 'hidden') ? ' · 숨김' : ''}`,
    ));
    label.append(title);
    if (includeObserved) {
      const coefficient = document.createElement('span');
      coefficient.className = 'batch-coefficient-summary';
      coefficient.textContent = ` · ${batchCoefficientSummary(entries)}`;
      label.append(coefficient);
    }
    header.appendChild(label);
    return header;
  }

  function resultColumnCount() {
    const cells = elements.resultTableHead?.rows?.[0]?.cells;
    if (!cells) return 0;
    return [...cells].reduce((total, cell) => total + Math.max(1, cell.colSpan || 1), 0);
  }

  function addNotebookDisclosure(header, batchId) {
    const template = elements.dashboard.dataset.notebookUrl;
    if (!template || batchId === null) return;
    const disclosure = document.createElement('details');
    disclosure.className = 'batch-notebook-disclosure';
    const summary = document.createElement('summary');
    summary.textContent = '연구노트 보기';
    summary.setAttribute('aria-label', `배치 #${batchId} 연구노트 보기`);
    const body = document.createElement('div');
    disclosure.append(summary, body);
    header.firstElementChild.append(disclosure);
    let request = null;
    async function refresh(visible) {
      request?.abort();
      request = null;
      body.textContent = '';
      if (!visible || !disclosure.open) return;
      const controller = new AbortController();
      request = controller;
      body.textContent = '연구노트를 불러오는 중입니다.';
      const current = () => request === controller && disclosure.isConnected && disclosure.open;
      try {
        const response = await fetch(template.replace('/0/notebook', `/${batchId}/notebook`), {
          cache: 'no-store', signal: controller.signal,
        });
        if (!response.ok) throw new Error('현재 이 연구노트를 볼 수 없습니다.');
        const html = await response.text();
        if (current()) body.innerHTML = html;
      } catch (error) {
        if (current()) body.textContent = error.message;
      }
    }
    notebookLoaders.set(disclosure, refresh);
    disclosure.addEventListener('toggle', () => refresh(!document.hidden));
  }

  function refreshOpenNotebooks(visible) {
    for (const disclosure of elements.resultRows.querySelectorAll('.batch-notebook-disclosure[open]')) {
      notebookLoaders.get(disclosure)(visible);
    }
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
    const analysis = isAnalysisDashboard();
    const commonUnit = analysis ? analysisConcentrationUnit() : null;
    const columns = resultColumnCount() || (analysis ? 7 : 11);
    let previousBatch = undefined;
    for (const {row: storedRow, index} of groups.flatMap(([, entries]) => entries)) {
      const row = displayedRow(storedRow);
      const batchId = row.batch_id ?? null;
      if (batchId !== previousBatch) {
        const header = batchHeader(batchId, batches.get(batchId), columns, 'result-batch-header', analysis);
        addNotebookDisclosure(header, batchId);
        fragment.appendChild(header);
        previousBatch = batchId;
      }
      const key = rowKey(row, index);
      const result = isSucceeded(row);
      const tableRow = document.createElement('tr');
      tableRow.dataset.itemId = row.item_id === undefined || row.item_id === null ? '' : String(row.item_id);
      tableRow.dataset.runId = row.run_id === undefined || row.run_id === null ? '' : String(row.run_id);
      tableRow.dataset.index = String(index);
      tableRow.dataset.batchId = batchId === null ? '' : String(batchId);
      tableRow.dataset.status = String(row.status || 'unknown');
      if (!result) tableRow.classList.add('result-failed');
      if (result && tableRow.dataset.runId) tableRow.tabIndex = 0;
      if (tableRow.dataset.runId && tableRow.dataset.runId === String(state.focusedRunId)) {
        tableRow.classList.add('focused');
        tableRow.setAttribute('aria-current', 'true');
      }

      const selectCell = document.createElement('td');
      selectCell.className = 'result-select-cell';
      const select = document.createElement('input');
      select.type = 'checkbox';
      select.dataset.select = '';
      select.dataset.index = String(index);
      select.checked = result && state.selected.has(key);
      select.disabled = !result;
      select.setAttribute('aria-label', `${row.filename || `결과 ${index + 1}`} 선택`);
      selectCell.appendChild(select);
      tableRow.appendChild(selectCell);

      const detail = safeHref(row.detail_url);
      const detailUrl = detail ? new URL(detail) : null;
      if (detailUrl) detailUrl.searchParams.set('view', state.resultView);
      if (!analysis) {
        const filenameCell = document.createElement('td');
        filenameCell.className = 'result-filename';
        filenameCell.title = String(row.filename || '이름 없음');
        appendLinkOrText(filenameCell, String(row.filename || '이름 없음'), detailUrl?.href);
        if (row.measurement_time) {
          const time = document.createElement('small');
          time.className = 'measurement-time';
          time.textContent = row.measurement_time;
          time.title = '측정 시작 시각 (기기 기록 현지 시각)';
          filenameCell.appendChild(time);
        }
        tableRow.appendChild(filenameCell);
      }

      const serialKnown = row.serial !== undefined && row.serial !== null && row.serial !== '';
      const channelKnown = row.channel !== undefined && row.channel !== null && row.channel !== '';
      const resultIdentifier = row.run_id ?? row.item_id ?? index + 1;
      const serial = serialKnown
        ? String(row.serial)
        : result
          ? '기기 불명'
          : `기기 불명 · ${resultStatusLabel(row)} #${resultIdentifier}`;
      const channel = channelKnown ? String(row.channel) : '채널 미상';
      const deviceCell = makeCell(serial, 'result-device');
      if (!serialKnown) deviceCell.classList.add('device-unknown');
      const channelLabel = document.createElement('small');
      channelLabel.className = analysis ? 'result-subtext result-channel' : 'result-subtext';
      channelLabel.textContent = channel;
      deviceCell.appendChild(channelLabel);
      if (analysis) {
        const time = document.createElement('small');
        time.className = 'measurement-time';
        time.textContent = row.measurement_time || '측정 시각 미상';
        time.title = '현재 대표 원본의 측정 시작 시각 (기기 기록 현지 시각)';
        deviceCell.appendChild(time);
        deviceCell.appendChild(analysisResultDetails(row, detailUrl));
      }
      deviceCell.title = `${serial} / ${channel}`;
      tableRow.appendChild(deviceCell);

      const concentrationCell = makeCell(formatConcentration(row.concentration), 'num');
      if (analysis && !commonUnit) {
        const unit = document.createElement('small');
        unit.className = 'result-subtext';
        unit.textContent = row.concentration_unit?.trim() || '단위 미상';
        concentrationCell.appendChild(unit);
      }
      tableRow.appendChild(concentrationCell);

      if (!analysis) {
        const alphaCell = makeCell(formatNumber(row.alpha, 6), 'num');
        if (result) {
          const mode = document.createElement('small'); mode.className = 'result-subtext';
          mode.textContent = state.resultView.startsWith('derived:')
            ? (row.derived_metric === 'index_t50'
                ? (stats.finiteNumber(row.alpha) ? '선택 실제값' : '실제값 없음')
                : '원본 기준 (α=1)')
            : state.resultView === 'raw' || row.alpha_mode === 'off' ? '보정 OFF' : '저장값';
          alphaCell.append(mode);
        }
        tableRow.appendChild(alphaCell);
      }
      for (const metric of DASHBOARD_METRICS) {
        tableRow.appendChild(resultMetricCell(row, metric));
      }

      if (!analysis) tableRow.appendChild(qcCell(row));

      if (!analysis) {
        const actionCell = document.createElement('td');
        actionCell.className = 'result-actions';
        const raw = safeHref(row.raw_url);
        if (detailUrl) appendLinkOrText(actionCell, '상세', detailUrl.href);
        if (detail && raw) actionCell.appendChild(document.createTextNode(' · '));
        if (raw) appendLinkOrText(actionCell, '원본', raw);
        if (!detail && !raw) actionCell.textContent = '—';
        tableRow.appendChild(actionCell);
      }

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
    if (elements.validationHandoff) elements.validationHandoff.querySelector('button').disabled = !selectedCount;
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
    const layout = chartLayout('Index 비교', concentrationAxisTitle(), 'Index');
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

  function readRegressionRange() {
    const readBound = input => {
      if (input && input.validity && input.validity.badInput) return {value: null, valid: false};
      if (!input || input.value.trim() === '') return {value: null, valid: true};
      return {value: input.valueAsNumber, valid: Number.isFinite(input.valueAsNumber)};
    };
    const minimum = readBound(elements.regressionMin);
    const maximum = readBound(elements.regressionMax);
    const ordered = minimum.value === null || maximum.value === null || minimum.value <= maximum.value;
    state.regressionRangeValid = minimum.valid && maximum.valid && ordered;
    state.regressionMin = minimum.valid ? minimum.value : null;
    state.regressionMax = maximum.valid ? maximum.value : null;
    for (const input of [elements.regressionMin, elements.regressionMax]) {
      if (!input) continue;
      input.setAttribute('aria-invalid', String(!state.regressionRangeValid));
    }
  }

  function withinRegressionRange(row) {
    if (!state.regressionRangeValid || !stats.finiteNumber(row.concentration)) return false;
    if (state.regressionMin !== null && row.concentration < state.regressionMin) return false;
    if (state.regressionMax !== null && row.concentration > state.regressionMax) return false;
    return true;
  }

  function hasRegressionRange() {
    return state.regressionMin !== null || state.regressionMax !== null;
  }

  function renderLinearityChart(selected, regressionSelected, grouped, result) {
    if (!elements.linearityChart) return;
    const logarithmic = state.concentrationScale === 'log';
    const finiteGroups = grouped.filter(groupedRow => (
      groupedRow.concentration !== null && groupedRow.metrics[state.metric].mean !== null
      && (!logarithmic || groupedRow.concentration > 0)
    ));
    const excluded = state.regressionRangeValid && hasRegressionRange()
      ? selected.filter(row => (
        stats.finiteNumber(row.concentration) && stats.finiteNumber(row[state.metric])
        && !withinRegressionRange(row) && (!logarithmic || row.concentration > 0)
      ))
      : [];
    if (finiteGroups.length === 0 && excluded.length === 0) {
      const message = !state.regressionRangeValid
        ? '회귀 범위의 최소값과 최대값을 확인하세요.'
        : logarithmic
          ? '선택한 회귀 범위에 로그 축으로 표시할 양수 농도가 없습니다.'
          : '선택한 회귀 범위에 사용할 농도 입력 결과가 없습니다.';
      renderNoData(elements.linearityChart, '농도별 선형성', message);
      return;
    }
    if (!root.Plotly || typeof root.Plotly.react !== 'function') {
      elements.linearityChart.textContent = '차트를 표시할 수 없습니다.';
      return;
    }

    const raw = regressionSelected.filter(row => (
      stats.finiteNumber(row.concentration) && stats.finiteNumber(row[state.metric])
      && (!logarithmic || row.concentration > 0)
    ));
    const traces = [];
    if (raw.length) {
      traces.push({
        type: 'scatter',
        mode: 'markers',
        name: '개별 결과',
        x: raw.map(row => row.concentration),
        y: raw.map(row => row[state.metric]),
        customdata: raw.map(row => row.run_id),
        marker: {color: metricColors[state.metric], opacity: 0.35, size: 7},
        hovertemplate: '농도 %{x}<br>Index %{y:.4f}<br>결과 #%{customdata}<extra></extra>',
      });
    }
    if (excluded.length) {
      traces.push({
        type: 'scatter',
        mode: 'markers',
        name: '회귀 범위 밖',
        x: excluded.map(row => row.concentration),
        y: excluded.map(row => row[state.metric]),
        customdata: excluded.map(row => row.run_id),
        marker: {color: '#94a3b8', opacity: 0.45, size: 7, symbol: 'circle-open'},
        hovertemplate: '회귀 범위 밖<br>농도 %{x}<br>Index %{y:.4f}<br>결과 #%{customdata}<extra></extra>',
      });
    }
    if (finiteGroups.length) {
      traces.push({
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
      });
    }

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

    const layout = chartLayout('농도별 선형성', concentrationAxisTitle(), metricLabels[state.metric]);
    layout.xaxis.type = logarithmic ? 'log' : 'linear';
    root.Plotly.react(elements.linearityChart, traces, layout, plotConfig());
    if (typeof elements.linearityChart.on === 'function' && elements.linearityChart.dataset.focusBound !== 'true') {
      elements.linearityChart.on('plotly_click', event => {
        const runId = event && event.points && event.points[0] && event.points[0].customdata;
        if (runId !== undefined && runId !== null && runId !== '') focusRun(runId);
      });
      elements.linearityChart.dataset.focusBound = 'true';
    }
  }

  function appendStatisticCell(row, value, digits, sampleNote = '', unavailable = false, headers = '') {
    const cell = makeCell(value === null ? (unavailable ? '이용 불가' : '—') : formatNumber(value, digits), 'num');
    if (unavailable) cell.classList.add('metric-unavailable');
    if (headers) cell.setAttribute('headers', headers);
    if (sampleNote) {
      const note = document.createElement('small');
      note.className = 'result-subtext';
      note.textContent = sampleNote;
      cell.appendChild(note);
    }
    row.appendChild(cell);
  }

  function batchStatisticsGroups(rows) {
    const groups = new Map();
    let missingConcentration = 0;
    let missingUnit = 0;
    for (const row of rows) {
      if (!stats.finiteNumber(row.concentration)) {
        missingConcentration += 1;
        continue;
      }
      const unit = typeof row.concentration_unit === 'string' && row.concentration_unit.trim()
        ? row.concentration_unit.trim()
        : null;
      if (!unit) {
        missingUnit += 1;
        continue;
      }
      const key = JSON.stringify([row.concentration, unit]);
      if (!groups.has(key)) {
        groups.set(key, {concentration: row.concentration, unit, rows: []});
      }
      groups.get(key).rows.push(row);
    }
    const values = [...groups.values()].sort((left, right) => (
      naturalOrder.compare(left.unit || '', right.unit || '')
      || left.concentration - right.concentration
    ));
    for (const group of values) {
      group.metrics = Object.fromEntries(DASHBOARD_METRICS.map(metric => [
        metric,
        stats.summarize(group.rows.map(row => row[metric])),
      ]));
    }
    return {groups: values, missingConcentration, missingUnit};
  }

  function renderStatisticsMetricHeading() {
    if (!elements.statisticsMetricHeading) return;
    elements.statisticsMetricHeading.textContent = metricLabels[state.metric];
    elements.statisticsMetricHeading.classList.remove(
      'rsf-heading', 'k-adjusted-heading', 'soft-k-heading', 't50-heading',
    );
    elements.statisticsMetricHeading.classList.add({
      index_original: 'rsf-heading',
      index_k_adjusted: 'k-adjusted-heading',
      index_soft_k: 'soft-k-heading',
      index_t50: 't50-heading',
    }[state.metric]);
  }

  function appendStatisticsGroups(fragment, groups) {
    let currentUnit = null;
    let unitIndex = 0;
    let unitHeading = '';
    for (const group of groups) {
      if (group.unit !== currentUnit) {
        currentUnit = group.unit;
        const unitRow = document.createElement('tr');
        unitRow.className = 'statistics-unit-row';
        const unit = document.createElement('th');
        unit.colSpan = 5;
        unitHeading = `statistics-unit-group-${++unitIndex}`;
        unit.id = unitHeading;
        unit.textContent = `농도 단위 · ${currentUnit}`;
        unitRow.appendChild(unit);
        fragment.appendChild(unitRow);
      }

      const row = document.createElement('tr');
      const concentration = makeCell(formatConcentration(group.concentration), 'num');
      concentration.setAttribute('headers', `${unitHeading} statistics-concentration-heading`);
      row.appendChild(concentration);
      const resultCount = makeCell(String(group.rows.length), 'num');
      resultCount.setAttribute('headers', `${unitHeading} statistics-result-count-heading`);
      row.appendChild(resultCount);

      const summary = group.metrics[state.metric];
      const missing = group.rows.filter(candidate => !stats.finiteNumber(candidate[state.metric]));
      const reasons = [...new Set(missing.map(candidate => metricUnavailableReason(candidate, state.metric)))];
      const validNote = missing.length
        ? `유효 n ${summary.n} / 전체 n ${group.rows.length} · 누락: ${reasons.join(' / ')}`
        : '';
      appendStatisticCell(
        row, summary.mean, 4, validNote, summary.n === 0,
        `${unitHeading} statistics-metric-heading statistics-metric-mean-heading`,
      );
      appendStatisticCell(
        row, summary.sd, 4, summary.n < 2 ? '유효 n < 2' : '', false,
        `${unitHeading} statistics-metric-heading statistics-metric-sd-heading`,
      );
      const cvReason = summary.n < 2
        ? '유효 n < 2'
        : summary.mean <= 0
          ? '평균 ≤ 0'
          : '';
      appendStatisticCell(
        row, summary.cv, 2, cvReason, false,
        `${unitHeading} statistics-metric-heading statistics-metric-cv-heading`,
      );
      fragment.appendChild(row);
    }
  }

  function renderBatchStatistics(rows) {
    if (!elements.statsRows) return;
    const fragment = document.createDocumentFragment();
    const {groups, missingConcentration, missingUnit} = batchStatisticsGroups(rows);
    renderStatisticsMetricHeading();
    if (elements.statisticsDetails) {
      elements.statisticsDetails.dataset.autoMode = 'batch';
      elements.statisticsDetails.classList.remove('statistics-singletons');
    }
    if (elements.statisticsSummary) {
      elements.statisticsSummary.textContent = `전체 완료 ${rows.length}개 · ${metricLabels[state.metric]} · 농도·단위 ${groups.length}개 그룹`;
    }
    if (elements.statisticsNote) {
      const excluded = [];
      if (missingConcentration) excluded.push(`농도 미입력 ${missingConcentration}개`);
      if (missingUnit) excluded.push(`단위 미상 ${missingUnit}개`);
      const exclusion = excluded.length ? ` 집계 제외: ${excluded.join(' · ')}.` : '';
      elements.statisticsNote.textContent = `현재 표시 투영의 전체 완료 결과에서 선형성 선택 지표 ${metricLabels[state.metric]}를 집계합니다. 선택 체크와 회귀 범위는 적용하지 않습니다. 0은 유효값입니다. CV = 표본 SD / 평균 × 100이며 유효 n ≥ 2, 평균 > 0일 때만 표시합니다.${exclusion}`;
    }
    if (groups.length === 0) {
      const row = document.createElement('tr');
      const cell = makeCell('농도와 단위가 기록된 완료 결과가 없습니다.');
      cell.colSpan = 5;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      appendStatisticsGroups(fragment, groups);
    }
    elements.statsRows.replaceChildren(fragment);
  }

  function renderStatistics(rows) {
    if (!elements.statsRows) return;
    const fragment = document.createDocumentFragment();
    const {groups, missingConcentration, missingUnit} = batchStatisticsGroups(rows);
    const singletonOnly = groups.length > 0 && groups.every(group => group.rows.length === 1);
    renderStatisticsMetricHeading();
    if (elements.statisticsDetails) {
      const mode = singletonOnly ? 'singletons' : 'repeats';
      if (elements.statisticsDetails.dataset.autoMode !== mode) {
        elements.statisticsDetails.open = !singletonOnly;
        elements.statisticsDetails.dataset.autoMode = mode;
      }
      elements.statisticsDetails.classList.toggle('statistics-singletons', singletonOnly);
    }
    if (elements.statisticsSummary) {
      elements.statisticsSummary.textContent = singletonOnly
        ? `${metricLabels[state.metric]} · 모든 농도·단위가 n=1입니다 · ${groups.length}개 펼쳐 보기`
        : `${metricLabels[state.metric]} 반복 측정 통계 · 농도·단위 ${groups.length}개 그룹`;
    }
    if (elements.statisticsNote) {
      const excluded = [];
      if (missingConcentration) excluded.push(`농도 미입력 ${missingConcentration}개`);
      if (missingUnit) excluded.push(`단위 미상 ${missingUnit}개`);
      const exclusion = excluded.length ? ` 집계 제외: ${excluded.join(' · ')}.` : '';
      elements.statisticsNote.textContent = `선택한 완료 결과에서 선형성 선택 지표 ${metricLabels[state.metric]}를 집계합니다. CV = 표본 SD / 평균 × 100이며 유효 n ≥ 2, 평균 > 0일 때만 표시합니다.${exclusion}`;
    }
    if (groups.length === 0) {
      const row = document.createElement('tr');
      const cell = makeCell('통계를 계산할 농도와 단위가 기록된 선택 결과가 없습니다.');
      cell.colSpan = 5;
      row.appendChild(cell);
      fragment.appendChild(row);
    } else {
      appendStatisticsGroups(fragment, groups);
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
    renderAnalysisExportLinks();
    if (!stats) return;
    renderConcentrationUnit();
    const selected = selectedRows().map(displayedRow);
    const grouped = stats.group(selected);
    const regressionSelected = state.regressionRangeValid
      ? selected.filter(withinRegressionRange)
      : [];
    const regressionGrouped = stats.group(regressionSelected);
    const result = stats.regression(regressionGrouped, state.metric);
    const lodResult = stats.lod(selected, state.metric, result);

    renderBarChart(grouped);
    renderLinearityChart(selected, regressionSelected, regressionGrouped, result);
    if (isAnalysisDashboard()) {
      renderBatchStatistics(state.rows.filter(isSucceeded).map(displayedRow));
    } else {
      renderStatistics(selected);
    }
    renderMetricAvailability(selected);

    if (elements.r2) elements.r2.textContent = result.r2 === null ? '—' : formatNumber(result.r2, 4);
    if (elements.regressionEquation) elements.regressionEquation.textContent = regressionEquation(result);
    if (elements.regressionN) elements.regressionN.textContent = String(result.n);
    if (elements.regressionLevels) elements.regressionLevels.textContent = String(result.levels);
    if (elements.regressionReplicates) {
      const counts = regressionGrouped.filter(group => group.concentration !== null && group.metrics[state.metric].mean !== null).map(group => group.metrics[state.metric].n);
      const min = Math.min(...counts), max = Math.max(...counts);
      elements.regressionReplicates.textContent = !counts.length ? '—' : min === max ? String(min) : `${min}–${max}`;
    }
    if (elements.regressionRangeStatus) {
      const minimum = state.regressionMin === null ? '하한 없음' : formatConcentration(state.regressionMin);
      const maximum = state.regressionMax === null ? '상한 없음' : formatConcentration(state.regressionMax);
      elements.regressionRangeStatus.classList.toggle('error', !state.regressionRangeValid);
      elements.regressionRangeStatus.textContent = state.regressionRangeValid
        ? `${hasRegressionRange() ? `${minimum} – ${maximum}` : '전체 농도 범위'} · 포함 ${result.n}개 / ${result.levels}개 농도`
        : '최소 농도는 최대 농도보다 클 수 없으며 두 값은 유한한 숫자여야 합니다.';
    }
    if (elements.axisNote) {
      const logarithmic = state.concentrationScale === 'log';
      const omitted = regressionSelected.filter(row => stats.finiteNumber(row.concentration) && row.concentration <= 0 && stats.finiteNumber(row[state.metric])).length;
      elements.axisNote.hidden = !logarithmic;
      elements.axisNote.textContent = logarithmic ? `로그 축에서는 0 이하 농도 ${omitted}개를 표시하지 않습니다. 회귀식·R²·통계는 원래 농도 기준으로 유지됩니다.` : '';
    }
    if (elements.lod) {
      const unit = analysisConcentrationUnit();
      const suffix = unit || !elements.dashboard?.hasAttribute('data-analysis-batch-id')
        ? ` ${unit || 'pg/mL'}`
        : '';
      elements.lod.textContent = lodResult ? `${formatNumber(lodResult.value, 4)}${suffix}` : '—';
    }
    if (elements.lodNote) {
      const count = selected.filter(row => row.concentration === 0 && stats.finiteNumber(row[state.metric])).length;
      elements.lodNote.textContent = lodResult
        ? `0 농도 Negative n=${lodResult.negativeN} · 기준 Index ${formatNumber(lodResult.threshold, 4)} (평균+3.3 SD) · 검증된 LOD가 아닙니다.`
        : `선택된 0 농도 Negative n=${count} · 반복 3개 이상, SD > 0 및 유효한 양의 회귀 기울기가 필요합니다.`;
    }
  }

  function focusedStoredRow() {
    return state.rows.find(row => (
      row.run_id !== undefined && row.run_id !== null
      && String(row.run_id) === String(state.focusedRunId)
    )) || null;
  }

  function updateFocusedRows() {
    if (!elements.resultRows) return;
    for (const row of elements.resultRows.querySelectorAll('tr[data-run-id]')) {
      const focused = row.dataset.runId !== ''
        && row.dataset.runId === String(state.focusedRunId);
      row.classList.toggle('focused', focused);
      if (focused) row.setAttribute('aria-current', 'true');
      else row.removeAttribute('aria-current');
    }
  }

  function focusRun(runId) {
    if (runId === undefined || runId === null || runId === '') return;
    const row = state.rows.find(candidate => (
      candidate.run_id !== undefined && candidate.run_id !== null
      && String(candidate.run_id) === String(runId)
    ));
    if (!row || !isSucceeded(row)) return;
    state.focusedRunId = row.run_id;
    updateFocusedRows();
    loadFocusedRun();
  }

  function focusViewLabel(view) {
    if (view === 'raw') return '보정 OFF';
    if (view === 'stored') return '저장값';
    if (typeof view === 'string' && view.startsWith('derived:')) {
      return `파생 설정 #${view.slice('derived:'.length)}`;
    }
    return String(view || '표시 기준');
  }

  function focusLink(text, href) {
    const safe = safeHref(href);
    if (!safe) return null;
    const link = document.createElement('a');
    link.href = safe;
    link.className = 'button mini secondary';
    link.textContent = text;
    return link;
  }

  function renderFocusLinks(row) {
    if (!elements.focusLinks) return;
    const links = [];
    const detail = safeHref(row && row.detail_url);
    if (detail) {
      const detailUrl = new URL(detail);
      detailUrl.searchParams.set('view', state.resultView);
      links.push(focusLink('상세', detailUrl.href));
    }
    const raw = focusLink('원본', row && row.raw_url);
    if (raw) links.push(raw);
    elements.focusLinks.replaceChildren(...links.filter(Boolean));
  }

  function appendDefinition(list, label, value) {
    const term = document.createElement('dt');
    term.textContent = label;
    const detail = document.createElement('dd');
    detail.textContent = stats.finiteNumber(value) ? formatNumber(value, 8)
      : value === true ? 'true'
        : value === false ? 'false'
          : value === undefined || value === null || value === '' ? '—' : String(value);
    list.append(term, detail);
  }

  function renderFocusFit(result) {
    if (!elements.focusFitRows) return;
    const fragment = document.createDocumentFragment();
    const test = result && result.fit_test && typeof result.fit_test === 'object' ? result.fit_test : {};
    const reference = result && result.fit_ref && typeof result.fit_ref === 'object' ? result.fit_ref : {};
    for (const key of ['Bottom', 'AR', 'RSF', 'K', 'NormRSF', 'R2']) {
      const row = document.createElement('tr');
      row.append(makeCell(key), makeCell(formatNumber(test[key], 8), 'num'), makeCell(formatNumber(reference[key], 8), 'num'));
      fragment.appendChild(row);
    }
    elements.focusFitRows.replaceChildren(fragment);
  }

  function renderFocusIntermediate(result, experimental, derived) {
    if (!elements.focusIntermediate) return;
    elements.focusIntermediate.replaceChildren();
    const values = [
      ['t50_test', result && result.t50_test],
      ['t50_ref', result && result.t50_ref],
      ['raw_delta_t50', result && result.raw_delta_t50],
      ['net_delta_t50', result && result.net_delta_t50],
      ['raw_delta_auc', result && result.raw_delta_auc],
      ['net_delta_auc', result && result.net_delta_auc],
      ['k_diff_percent', result && result.k_diff_percent],
      ['min_r2', result && result.min_r2],
      ['peak_test', result && result.peak_test],
      ['peak_ref', result && result.peak_ref],
    ];
    if (experimental && typeof experimental === 'object') {
      const kBasis = derived?.metric === 'index_k_adjusted' ? '선택 실제' : '기본 저장';
      const softBasis = derived?.metric === 'index_soft_k' ? '선택 실제' : '기본 저장';
      const basis = derived && ['index_k_adjusted', 'index_soft_k'].includes(derived.metric) ? '선택 실제' : '기본 저장';
      for (const [label, value] of [
        [`${kBasis} K-adj RSF`, experimental.index_k_adjusted],
        [`${kBasis} K-adj γ`, experimental.gamma],
        [`${softBasis} Soft-K RSF`, experimental.index_soft_k],
        [`${softBasis} Soft-K λ`, experimental.soft_lambda],
        [`${softBasis} Soft-K TEST K`, experimental.soft_k_test],
        [`${softBasis} Soft-K Ref K`, experimental.soft_k_ref],
        [`${softBasis} Soft-K 최소 R²`, experimental.soft_min_r2],
        [`${basis} 계산 방법`, experimental.method_version],
      ]) {
        if (value !== undefined && value !== null && value !== '') values.push([label, value]);
      }
    }
    for (const [label, value] of values) appendDefinition(elements.focusIntermediate, label, value);
  }

  function renderFocusWarnings(payload) {
    if (!elements.focusWarnings) return;
    const result = payload && payload.result && typeof payload.result === 'object' ? payload.result : {};
    const warnings = reviewedWarningParts(payload, result);
    const messages = [
      payload && payload.error,
      payload && payload.experimental && payload.experimental.error,
      payload && payload.derived && payload.derived.error,
    ].filter(value => typeof value === 'string' && value.trim());
    const fragment = document.createDocumentFragment();
    const rawBasis = payload && payload.derived && payload.derived.metric === 'index_t50';
    if (rawBasis) {
      const basis = document.createElement('span');
      basis.className = 'qc-tag qc-neutral';
      basis.textContent = '원본 기준 QC (파생 ΔT50 재계산 아님)';
      fragment.appendChild(basis);
    }
    for (const warning of warnings) {
      if (root.IndexCalQC && typeof root.IndexCalQC.badge === 'function') {
        fragment.appendChild(root.IndexCalQC.badge(warning));
      } else {
        const tag = document.createElement('span');
        tag.className = 'qc-tag';
        tag.textContent = warning;
        fragment.appendChild(tag);
      }
    }
    for (const message of [...new Set(messages)]) {
      const error = document.createElement('span');
      error.className = 'qc-error';
      error.textContent = message;
      fragment.appendChild(error);
    }
    const repairs = payload && payload.repairs;
    const count = document.createElement('span');
    count.className = 'qc-tag qc-neutral';
    count.textContent = Array.isArray(repairs)
      ? (repairs.length ? `시간 복구 ${repairs.length}건` : '시간 복구 없음')
      : '시간 복구 이력 확인 불가';
    fragment.appendChild(count);
    if (!warnings.length && !messages.length) {
      const clear = document.createElement('span');
      clear.className = 'qc-tag qc-neutral';
      clear.textContent = rawBasis ? '원본 기준 QC 경고 없음' : '추가 경고 없음';
      fragment.prepend(clear);
    }
    elements.focusWarnings.replaceChildren(fragment);
  }

  function renderFocusRepairs(repairs) {
    if (!elements.focusRepairs) return;
    if (repairs === undefined) {
      elements.focusRepairs.textContent = '시간 복구 이력을 불러오는 중…';
      return;
    }
    if (!Array.isArray(repairs)) {
      elements.focusRepairs.textContent = '시간 복구 이력을 불러오지 못했습니다.';
      return;
    }
    if (repairs.length === 0) {
      elements.focusRepairs.textContent = '복구된 행 없음';
      return;
    }
    const wrap = document.createElement('div');
    wrap.className = 'table-wrap';
    const table = document.createElement('table');
    const head = document.createElement('thead');
    const heading = document.createElement('tr');
    for (const label of ['CSV 행', '원래 시각', '복구 시각', '초 보정', '사유']) {
      const cell = document.createElement('th');
      cell.textContent = label;
      heading.appendChild(cell);
    }
    head.appendChild(heading);
    const body = document.createElement('tbody');
    for (const repair of repairs) {
      const row = document.createElement('tr');
      const item = repair && typeof repair === 'object' ? repair : {};
      for (const value of [item.row, item.original, item.corrected, item.offset_seconds, item.reason]) {
        row.appendChild(makeCell(value === undefined || value === null ? '—' : String(value)));
      }
      body.appendChild(row);
    }
    table.append(head, body);
    wrap.appendChild(table);
    elements.focusRepairs.replaceChildren(wrap);
  }

  function renderFocusProvenance(payload) {
    if (!elements.focusProvenance) return;
    const derived = payload && payload.derived;
    if (!derived || typeof derived !== 'object') {
      elements.focusProvenance.hidden = true;
      elements.focusProvenance.textContent = '';
      return;
    }
    const created = derived.created_at ? ` · 계산 ${derived.created_at}` : '';
    const source = derived.version === undefined || derived.version === null ? '' : ` · 설정 v${derived.version}`;
    const setting = settingSummary(derived);
    const details = derived.details && typeof derived.details === 'object' && Object.keys(derived.details).length
      ? ` · 실제 산출 정보 ${JSON.stringify(derived.details)}`
      : '';
    const reference = derived.metric === 'index_t50' ? ' · ΔAUC는 보정 OFF 원본 기준 유지' : '';
    elements.focusProvenance.textContent = `파생 결과 #${derived.id ?? '—'} · 설정 #${derived.setting_id} · ${metricLabel(derived.metric)}${source}${setting ? ` · 요청 설정 ${setting}` : ''}${created}${details}${reference}`;
    elements.focusProvenance.hidden = false;
  }

  function renderFocusPayload(payload, row) {
    const result = payload && payload.result && typeof payload.result === 'object' ? payload.result : null;
    const analysisCurve = elements.dashboard?.hasAttribute('data-analysis-batch-id');
    const curves = analysisCurve ? payload.stored_curves : result?.curves;
    const curveAlpha = analysisCurve ? payload.stored_alpha : payload.alpha;
    if (elements.focusRun) {
      elements.focusRun.textContent = `${payload.filename || row.filename || '이름 없음'} · 결과 #${payload.run_id ?? row.run_id}`;
    }
    if (elements.focusView) elements.focusView.textContent = focusViewLabel(payload.view || state.resultView);
    renderFocusLinks(row);
    renderFocusProvenance(payload);
    renderFocusWarnings(payload);
    renderFocusFit(result);
    renderFocusIntermediate(result, payload.experimental, payload.derived);
    renderFocusRepairs(payload.repairs);

    if (!result && !curves) {
      const message = payload.error || '반응곡선 결과를 불러올 수 없습니다.';
      if (elements.focusStatus) elements.focusStatus.textContent = message;
      renderNoData(elements.focusRawPlot, '원본 신호', message);
      renderNoData(elements.focusNormalizedPlot, '정규화 반응곡선', message);
      return;
    }

    const charts = root.IndexCalCharts;
    if (charts && typeof charts.renderCurvePair === 'function' && curves) {
      const rendered = charts.renderCurvePair(
        elements.focusRawPlot,
        elements.focusNormalizedPlot,
        curves,
        curveAlpha,
        {compact: true},
      );
      if (elements.focusStatus) {
        const dipText = rendered ? rendered.dips.join(' | ') : '';
        const alpha = stats.finiteNumber(curveAlpha) && curveAlpha > 0
          ? formatNumber(curveAlpha, 6)
          : '이용 불가';
        const alphaLabel = analysisCurve ? '당시 실제 적용 α' : '표시 α';
        elements.focusStatus.textContent = `${focusViewLabel(payload.view)} · ${alphaLabel} ${alpha}${dipText ? ` · ${dipText}` : ''}`;
      }
    } else {
      const message = '반응곡선 데이터가 없습니다.';
      if (elements.focusStatus) elements.focusStatus.textContent = message;
      renderNoData(elements.focusRawPlot, '원본 신호', message);
      renderNoData(elements.focusNormalizedPlot, '정규화 반응곡선', message);
    }
  }

  async function loadFocusedRun() {
    const row = focusedStoredRow();
    const requestId = ++state.focusRequest;
    if (state.focusController) state.focusController.abort();
    state.focusController = null;
    if (!row) {
      if (elements.focusRun) elements.focusRun.textContent = '결과 행이나 개별 측정점을 선택하세요.';
      if (elements.focusStatus) elements.focusStatus.textContent = '표시할 완료 결과가 없습니다.';
      renderFocusLinks(null);
      renderFocusProvenance({});
      if (elements.focusWarnings) elements.focusWarnings.replaceChildren();
      renderFocusFit(null);
      renderFocusIntermediate(null, null, null);
      renderFocusRepairs([]);
      renderNoData(elements.focusRawPlot, '원본 신호', '표시할 완료 결과가 없습니다.');
      renderNoData(elements.focusNormalizedPlot, '정규화 반응곡선', '표시할 완료 결과가 없습니다.');
      return;
    }

    const controller = new AbortController();
    state.focusController = controller;
    if (elements.focusRun) elements.focusRun.textContent = `${row.filename || '이름 없음'} · 결과 #${row.run_id}`;
    if (elements.focusView) elements.focusView.textContent = focusViewLabel(state.resultView);
    if (elements.focusStatus) elements.focusStatus.textContent = '반응곡선과 계산 정보를 불러오는 중…';
    renderFocusLinks(row);
    renderFocusProvenance({});
    if (elements.focusWarnings) elements.focusWarnings.replaceChildren();
    renderFocusFit(null);
    renderFocusIntermediate(null, null, null);
    renderFocusRepairs(undefined);
    renderNoData(elements.focusRawPlot, '원본 신호', '불러오는 중…');
    renderNoData(elements.focusNormalizedPlot, '정규화 반응곡선', '불러오는 중…');
    try {
      const url = new URL(`/runs/${encodeURIComponent(row.run_id)}/focus`, document.baseURI);
      url.searchParams.set('view', state.resultView);
      const response = await fetch(url, {
        signal: controller.signal,
        headers: {Accept: 'application/json'},
      });
      const payload = await response.json().catch(() => null);
      if (requestId !== state.focusRequest || String(row.run_id) !== String(state.focusedRunId)) return;
      if (!response.ok || !payload || typeof payload !== 'object') {
        throw new Error(payload && payload.error || `불러오기 실패 (${response.status})`);
      }
      renderFocusPayload(payload, row);
    } catch (error) {
      if (error && error.name === 'AbortError') return;
      if (requestId !== state.focusRequest) return;
      const message = error instanceof Error ? error.message : '선택 결과를 불러오지 못했습니다.';
      if (elements.focusStatus) elements.focusStatus.textContent = message;
      renderFocusWarnings({error: message, repairs: null});
      renderFocusFit(null);
      renderFocusIntermediate(null, null, null);
      renderFocusRepairs(null);
      renderNoData(elements.focusRawPlot, '원본 신호', message);
      renderNoData(elements.focusNormalizedPlot, '정규화 반응곡선', message);
    } finally {
      if (requestId === state.focusRequest) state.focusController = null;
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

  function onResultClick(event) {
    if (event.target.closest('input, button, a, .result-actions, .result-row-details')) return;
    const tableRow = event.target.closest('tr[data-run-id]');
    if (!tableRow || !elements.resultRows.contains(tableRow) || !tableRow.dataset.runId) return;
    focusRun(tableRow.dataset.runId);
  }

  function onResultKeydown(event) {
    const tableRow = event.target.closest('tr[data-run-id]');
    if (!tableRow || event.target !== tableRow || !tableRow.dataset.runId || !['Enter', ' '].includes(event.key)) return;
    event.preventDefault();
    focusRun(tableRow.dataset.runId);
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
    if (elements.resultRows) {
      elements.resultRows.addEventListener('change', onResultChange);
      elements.resultRows.addEventListener('click', onResultClick);
      elements.resultRows.addEventListener('keydown', onResultKeydown);
    }
    elements.resultView?.addEventListener('change', event => {
      const requested = event.target.value;
      state.resultView = requested === 'stored' || requested === 'raw' || requested.startsWith('derived:')
        ? requested
        : 'raw';
      const version = selectedDerivedSettingId() === null
        ? null
        : state.rows.flatMap(derivedVersions).find(item => String(item.setting_id) === selectedDerivedSettingId());
      renderViewProvenance(version);
      renderAll(true);
      loadFocusedRun();
    });
    elements.validationHandoff?.addEventListener('submit', event => {
      const ids = selectedRows().map(row => row.run_id);
      if (!ids.length) event.preventDefault();
      else elements.validationHandoff.elements.run_ids.value = JSON.stringify(ids);
    });
    if (elements.resultSort) elements.resultSort.addEventListener('change', () => {
      state.resultSort = elements.resultSort.value;
      renderResultRows();
    });
    if (elements.concentrationScale) elements.concentrationScale.addEventListener('change', () => {
      state.concentrationScale = elements.concentrationScale.value === 'log' ? 'log' : 'linear';
      renderAnalysis();
    });
    for (const input of [elements.regressionMin, elements.regressionMax]) {
      input?.addEventListener('input', () => {
        readRegressionRange();
        renderAnalysis();
      });
    }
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
      validationHandoff: document.getElementById('validation-handoff'),
      resultRows: document.getElementById('result-rows'),
      resultTableHead: document.getElementById('result-table-head'),
      resultConcentrationHeading: document.getElementById('result-concentration-heading'),
      resultView: document.getElementById('result-view'),
      viewProvenance: document.getElementById('result-view-provenance'),
      methodNote: document.getElementById('dashboard-method-note-text'),
      resultSort: document.getElementById('result-sort'),
      selectedCount: document.getElementById('selected-count'),
      selectAll: document.getElementById('select-all'),
      clearResults: document.getElementById('clear-results'),
      barChart: document.getElementById('bar-chart'),
      linearityChart: document.getElementById('linearity-chart'),
      statsRows: document.getElementById('stats-rows'),
      statisticsConcentrationHeading: document.getElementById('statistics-concentration-heading'),
      metricPicker: document.getElementById('metric-picker'),
      r2: document.getElementById('r2'),
      regressionEquation: document.getElementById('regression-equation'),
      regressionN: document.getElementById('regression-n'),
      regressionLevels: document.getElementById('regression-levels'),
      regressionReplicates: document.getElementById('regression-replicates'),
      regressionMin: document.getElementById('regression-min'),
      regressionMax: document.getElementById('regression-max'),
      regressionRangeStatus: document.getElementById('regression-range-status'),
      concentrationScale: document.getElementById('concentration-scale'),
      axisNote: document.getElementById('axis-note'),
      lod: document.getElementById('lod'),
      lodNote: document.getElementById('lod-note'),
      metricAvailability: document.getElementById('metric-availability-note'),
      statisticsDetails: document.getElementById('statistics-details'),
      statisticsSummary: document.getElementById('statistics-summary'),
      statisticsMetricHeading: document.getElementById('statistics-metric-heading'),
      statisticsNote: document.getElementById('batch-statistics-note')
        || document.getElementById('statistics-note'),
      focusRun: document.getElementById('focus-run'),
      focusView: document.getElementById('focus-view'),
      focusLinks: document.getElementById('focus-links'),
      focusStatus: document.getElementById('focus-status'),
      focusProvenance: document.getElementById('focus-provenance'),
      focusRawPlot: document.getElementById('focus-raw-plot'),
      focusNormalizedPlot: document.getElementById('focus-normalized-plot'),
      focusWarnings: document.getElementById('focus-warnings'),
      focusFitRows: document.getElementById('focus-fit-rows'),
      focusIntermediate: document.getElementById('focus-intermediate'),
      focusRepairs: document.getElementById('focus-repairs'),
    };
    if (!elements.dashboard) return;

    if (elements.dashboard.hasAttribute('data-notebook-url')) {
      document.addEventListener('visibilitychange', () => refreshOpenNotebooks(!document.hidden));
      window.addEventListener('pagehide', () => refreshOpenNotebooks(false));
      window.addEventListener('focus', () => refreshOpenNotebooks(!document.hidden));
      window.addEventListener('pageshow', event => {
        if (event.persisted) refreshOpenNotebooks(!document.hidden);
      });
    }

    if (elements.resultSort) state.resultSort = elements.resultSort.value;
    if (!state.externallyReplaced) setRows(parseInitialRows());
    renderResultViewOptions();
    readRegressionRange();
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
    loadFocusedRun();
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', initialize, {once: true});
  else initialize();
}(window));
