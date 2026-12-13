(() => {
  'use strict';

  const workspace = document.getElementById('validation-workspace');
  if (!workspace) return;

  const csrf = document.getElementById('validation-csrf')?.value || '';
  const companyId = positiveId(workspace.dataset.companyId);
  const sharedScope = companyId === null;
  const handed = JSON.parse(document.getElementById('validation-handoff-data')?.textContent || 'null');
  const numberFormat = new Intl.NumberFormat('ko-KR', {maximumSignificantDigits: 8});
  const dateTimeFormat = new Intl.DateTimeFormat('ko-KR', {
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit', hour12: false,
  });
  const metricLabels = Object.freeze({
    index_original: 'NormRSF · 보존값',
    index_k_adjusted: 'K-adjusted RSF · gamma',
    index_soft_k: 'Soft-K RSF · soft lambda',
    index_t50: 'T50 · alpha 모드',
  });
  const jobStatusLabels = Object.freeze({
    pending: '대기',
    running: '진행',
    succeeded: '완료',
    failed: '실패',
    interrupted: '중단',
  });

  const elements = {
    companySelect: document.getElementById('company-select'),
    analyte: workspace.querySelector('[data-analyte]'),
    workspaceStatus: workspace.querySelector('[data-workspace-status]'),
    accessNote: workspace.querySelector('[data-access-note]'),
    memberRows: workspace.querySelector('[data-member-rows]'),
    memberEmpty: workspace.querySelector('[data-member-empty]'),
    selectionCount: workspace.querySelector('[data-selection-count]'),
    metric: workspace.querySelector('[data-metric]'),
    name: workspace.querySelector('[data-comparison-name]'),
    candidates: workspace.querySelector('[data-candidates]'),
    candidateHelp: workspace.querySelector('[data-candidate-help]'),
    addCandidate: workspace.querySelector('[data-add-candidate]'),
    preview: workspace.querySelector('[data-preview]'),
    save: workspace.querySelector('[data-save]'),
    actionStatus: workspace.querySelector('[data-action-status]'),
    previewState: workspace.querySelector('[data-preview-state]'),
    previewPanel: workspace.querySelector('[data-preview-panel]'),
    previewTitle: workspace.querySelector('[data-preview-title]'),
    previewOrigin: workspace.querySelector('[data-preview-origin]'),
    previewCreated: workspace.querySelector('[data-preview-created]'),
    previewMetric: workspace.querySelector('[data-preview-metric]'),
    previewRange: workspace.querySelector('[data-preview-range]'),
    previewCommon: workspace.querySelector('[data-preview-common]'),
    previewRangeMembers: workspace.querySelector('[data-preview-range-members]'),
    previewScopedCommon: workspace.querySelector('[data-preview-scoped-common]'),
    previewBaseline: workspace.querySelector('[data-preview-baseline]'),
    previewCandidateCount: workspace.querySelector('[data-preview-candidate-count]'),
    resultHead: workspace.querySelector('[data-result-head]'),
    resultRows: workspace.querySelector('[data-result-rows]'),
    statisticRows: workspace.querySelector('[data-statistic-rows]'),
    plot: workspace.querySelector('[data-preview-plot]'),
    recordActions: workspace.querySelector('[data-record-actions]'),
    confirmations: workspace.querySelector('[data-confirmations]'),
    comparisonCount: workspace.querySelector('[data-comparison-count]'),
    comparisonList: workspace.querySelector('[data-comparison-list]'),
    settingCount: workspace.querySelector('[data-setting-count]'),
    settingList: workspace.querySelector('[data-setting-list]'),
    applicationList: workspace.querySelector('[data-application-list]'),
    jobCount: workspace.querySelector('[data-job-count]'),
    jobSummary: workspace.querySelector('[data-job-summary]'),
    jobRows: workspace.querySelector('[data-job-rows]'),
    jobEmpty: workspace.querySelector('[data-job-empty]'),
    stepIndicators: Array.from(document.querySelectorAll('.validation-steps [data-step-indicator]')),
  };

  const state = {
    analyte: '',
    data: null,
    preview: null,
    record: null,
    loadGeneration: 0,
    previewGeneration: 0,
    recordGeneration: 0,
    jobGeneration: 0,
    loading: false,
    previewBusy: false,
    recordBusy: false,
    mutationBusy: false,
    pendingMemberIds: initialMemberIds(),
    exactHandoff: Boolean(handed?.member_ids?.length),
  };

  function positiveId(value) {
    if (value === null || value === undefined || value === '') return null;
    const parsed = Number(value);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }

  function initialMemberIds() {
    if (handed?.member_ids?.length) return handed.member_ids;
    const params = new URL(window.location.href).searchParams;
    const values = params.getAll('member_ids').flatMap(value => value.split(','));
    return Array.from(new Set(values.map(value => positiveId(value.trim())).filter(value => value !== null)));
  }

  function initialRecordId() {
    return positiveId(new URL(window.location.href).searchParams.get('record_id'));
  }

  function node(tag, text = '', className = '') {
    const item = document.createElement(tag);
    if (className) item.className = className;
    item.textContent = text;
    return item;
  }

  function button(text, className = '') {
    const item = node('button', text, className);
    item.type = 'button';
    return item;
  }

  function tableCell(text = '', className = '') {
    return node('td', text, className);
  }

  function display(value) {
    return value === null || value === undefined || value === '' ? '—' : String(value);
  }

  function formatNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) ? numberFormat.format(value) : '—';
  }

  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : dateTimeFormat.format(date);
  }

  function formatSetting(value) {
    try { return JSON.stringify(value); } catch { return '—'; }
  }

  function replaceId(template, id) {
    return template.replace(/\/0(?=\/|$)/, `/${id}`);
  }

  function setStatus(target, message, failed = false) {
    if (!target) return;
    target.textContent = message;
    target.classList.toggle('warn', failed);
  }

  function scopedUrl(base, extras = {}, requireAnalyte = true) {
    const url = new URL(base, window.location.origin);
    if (companyId !== null) url.searchParams.set('company_id', String(companyId));
    if (requireAnalyte) {
      if (!state.analyte) throw new Error('분석 대상을 먼저 선택하세요.');
      url.searchParams.set('analyte', state.analyte);
    }
    for (const [key, value] of Object.entries(extras)) {
      if (value !== null && value !== undefined && value !== '') url.searchParams.set(key, String(value));
    }
    return url.toString();
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {credentials: 'same-origin', ...options});
    const text = await response.text();
    let payload = null;
    if (text) {
      try { payload = JSON.parse(text); } catch { payload = null; }
    }
    if (!response.ok) throw new Error(payload?.error || `요청 실패 (${response.status})`);
    if (payload === null) throw new Error('서버 응답을 확인할 수 없습니다.');
    return payload;
  }

  function postJSON(url, payload) {
    return requestJSON(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(payload),
    });
  }

  function currentMemberIds() {
    return Array.from(elements.memberRows.querySelectorAll('input[type="checkbox"]:checked'))
      .map(input => positiveId(input.value)).filter(value => value !== null);
  }

  function updateUrl(recordId = null) {
    const url = new URL(window.location.href);
    if (state.analyte) url.searchParams.set('analyte', state.analyte);
    else url.searchParams.delete('analyte');
    url.searchParams.delete('member_ids');
    if (recordId === null) url.searchParams.delete('record_id');
    else url.searchParams.set('record_id', String(recordId));
    window.history.replaceState(null, '', url);
  }

  function clearRenderedSnapshot() {
    elements.previewPanel.hidden = true;
    elements.resultHead.replaceChildren();
    elements.resultRows.replaceChildren();
    elements.statisticRows.replaceChildren();
    elements.recordActions.replaceChildren();
    elements.confirmations.replaceChildren();
    if (window.Plotly && typeof window.Plotly.purge === 'function') window.Plotly.purge(elements.plot);
    else elements.plot.replaceChildren();
  }

  function invalidatePreview(message = '') {
    state.previewGeneration += 1;
    state.recordGeneration += 1;
    state.previewBusy = false;
    state.recordBusy = false;
    state.preview = null;
    state.record = null;
    updateUrl();
    elements.previewState.textContent = '미리보기 없음';
    elements.previewState.className = 'chip';
    clearRenderedSnapshot();
    if (message) setStatus(elements.actionStatus, message);
    updateControls();
  }

  function updateWorkflowProgress() {
    const hasResult = state.previewBusy || (!elements.previewPanel.hidden && Boolean(state.preview || state.record));
    const hasSelection = Boolean(state.analyte && currentMemberIds().length);
    const current = hasResult ? 'result' : (hasSelection ? 'settings' : 'selection');
    for (const indicator of elements.stepIndicators) {
      const step = indicator.dataset.stepIndicator;
      const complete = (step === 'selection' && (hasSelection || hasResult))
        || (step === 'settings' && hasResult);
      indicator.classList.toggle('is-complete', complete);
      indicator.classList.toggle('is-current', step === current);
      if (step === current) indicator.setAttribute('aria-current', 'step');
      else indicator.removeAttribute('aria-current');
    }
  }

  function updateControls() {
    const selected = currentMemberIds();
    const scopeLocked = state.loading || state.mutationBusy;
    const editLocked = scopeLocked || state.previewBusy || state.recordBusy;
    elements.selectionCount.textContent = `${selected.length}개 선택`;
    const hasScope = Boolean(state.analyte && state.data);
    elements.analyte.disabled = scopeLocked;
    if (elements.companySelect) elements.companySelect.disabled = scopeLocked;
    elements.metric.disabled = editLocked;
    elements.name.disabled = editLocked;
    elements.preview.disabled = editLocked || !hasScope || selected.length === 0 || !elements.metric.value;
    elements.save.disabled = editLocked || !state.preview || state.data?.writable !== true;
    elements.addCandidate.disabled = editLocked || !elements.metric.value || elements.metric.value === 'index_original';
    for (const input of elements.memberRows.querySelectorAll('input[type="checkbox"]')) input.disabled = editLocked;
    for (const input of elements.candidates.querySelectorAll('input, select, [data-candidate-edit]')) input.disabled = editLocked;
    for (const action of workspace.querySelectorAll('[data-open-record]')) {
      action.disabled = scopeLocked || state.previewBusy || state.recordBusy;
    }
    for (const action of workspace.querySelectorAll('[data-recalculate-setting]')) {
      action.disabled = editLocked || state.data?.confirmable !== true || selected.length === 0;
    }
    for (const action of workspace.querySelectorAll('[data-refresh-job]')) {
      action.disabled = scopeLocked;
    }
    for (const action of workspace.querySelectorAll('[data-retry-job]')) {
      action.disabled = editLocked || action.dataset.retryEligible !== 'true';
    }
    for (const action of workspace.querySelectorAll('[data-confirm-candidate]')) {
      action.disabled = scopeLocked || state.recordBusy || action.dataset.confirmEligible !== 'true';
    }
    for (const action of workspace.querySelectorAll('[data-record-read]')) {
      const disabled = scopeLocked || state.recordBusy;
      action.setAttribute('aria-disabled', disabled ? 'true' : 'false');
      action.tabIndex = disabled ? -1 : 0;
    }
    updateWorkflowProgress();
  }

  function setMutationBusy(busy) {
    state.mutationBusy = busy;
    if (busy) state.jobGeneration += 1;
    updateControls();
  }

  function populateAnalytes(analytes, selected) {
    elements.analyte.replaceChildren();
    const placeholder = node('option', '분석 대상을 선택하세요');
    placeholder.value = '';
    elements.analyte.append(placeholder);
    for (const value of Array.isArray(analytes) ? analytes : []) {
      if (typeof value !== 'string' || !value) continue;
      const option = node('option', value);
      option.value = value;
      elements.analyte.append(option);
    }
    elements.analyte.value = selected;
  }

  function memberLabel(member) {
    return `#${display(member.id)} · ${display(member.filename)}`;
  }

  function memberProvenance(member) {
    const parts = [`입력 판본 ${display(member?.version)}`];
    const runId = positiveId(member?.run_id);
    const sourceId = positiveId(member?.source_id);
    const copyId = positiveId(member?.copy_id);
    if (runId !== null) parts.push(`분석 기록 #${runId}`);
    if (sourceId !== null) parts.push(`원본 #${sourceId}`);
    if (copyId !== null) parts.push(`공동 사본 #${copyId}`);
    parts.push(`등록 ${formatTime(member?.registered_at)}`);
    return parts.join(' · ');
  }

  function renderMembers(members) {
    elements.memberRows.replaceChildren();
    const list = Array.isArray(members) ? members : [];
    elements.memberEmpty.hidden = list.length !== 0;
    for (const member of list) {
      const id = positiveId(member?.id);
      const sourceId = positiveId(member?.source_id);
      if (id === null || sourceId === null) continue;
      const row = node('tr');
      const selectCell = tableCell();
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.value = String(id);
      input.dataset.sourceId = String(sourceId);
      input.setAttribute('aria-label', `${memberLabel(member)} 선택`);
      input.addEventListener('change', () => {
        if (input.checked) {
          for (const peer of elements.memberRows.querySelectorAll('input[type="checkbox"]:checked')) {
            if (peer !== input && peer.dataset.sourceId === input.dataset.sourceId) peer.checked = false;
          }
        }
        invalidatePreview('선택이 변경되어 미리보기를 다시 계산해야 합니다.');
      });
      selectCell.append(input);
      const identity = tableCell();
      const provenance = node('details', '', 'validation-source-details');
      provenance.append(
        node('summary', '입력·출처 세부'),
        node('small', memberProvenance(member), 'muted'),
      );
      if (member.sample && ['sample_type', 'sample_id', 'sample_lot'].some(key => member[key])) {
        provenance.append(node('small', `이전 시료 기록: ${member.sample}`, 'muted validation-legacy-sample'));
      }
      identity.append(node('strong', `#${id}`), provenance);
      const scope = tableCell();
      scope.append(node('span', display(member.company_name)), node('small', `batch #${display(member.batch_id)}`, 'muted validation-block'));
      const file = tableCell(display(member.filename));
      const instrument = tableCell(`${display(member.serial)} · ${display(member.channel)}`);
      const sample = tableCell(display(member.sample_label));
      const concentration = tableCell(`${formatNumber(member.concentration)} ${display(member.unit)}`, 'num');
      row.append(selectCell, identity, scope, file, instrument, sample, concentration);
      elements.memberRows.append(row);
    }
    const selectionNotice = applyPendingMemberIds();
    updateControls();
    return selectionNotice;
  }

  function applyPendingMemberIds() {
    if (state.pendingMemberIds === null) return null;
    const requested = new Set(state.pendingMemberIds);
    if (state.exactHandoff) {
      state.exactHandoff = false;
      state.pendingMemberIds = null;
      const inputs = new Map([...elements.memberRows.querySelectorAll('input[type="checkbox"]')]
        .map(input => [positiveId(input.value), input]));
      const ordered = [...requested].map(id => inputs.get(id));
      if (ordered.some(input => !input) || new Set(ordered.map(input => input.dataset.sourceId)).size !== requested.size) {
        return {message: '전달된 파일 중 현재 범위에서 선택할 수 없는 결과가 있습니다. 자료를 다시 선택해 주세요.', failed: true};
      }
      elements.memberRows.prepend(...ordered.map(input => {
        input.checked = true;
        return input.closest('tr');
      }));
      return {message: `전달된 ${ordered.length}개 파일을 선택했습니다.`, failed: false};
    }
    const selectedSources = new Set();
    let selectedCount = 0;
    let ignored = 0;
    for (const input of elements.memberRows.querySelectorAll('input[type="checkbox"]')) {
      if (!requested.has(positiveId(input.value))) continue;
      if (selectedSources.has(input.dataset.sourceId)) {
        ignored += 1;
        continue;
      }
      input.checked = true;
      selectedSources.add(input.dataset.sourceId);
      selectedCount += 1;
    }
    ignored += requested.size - selectedCount - ignored;
    state.pendingMemberIds = null;
    if (requested.size && ignored > 0) {
      return {
        message: `${selectedCount}개를 미리 선택했습니다. 보이지 않거나 같은 출처인 ${ignored}개는 제외했습니다.`,
        failed: true,
      };
    } else if (selectedCount) {
      return {message: `${selectedCount}개 보관 측정값을 링크에서 선택했습니다.`, failed: false};
    }
    return null;
  }

  function renderAccess() {
    if (!state.data) return;
    if (state.data.writable) {
      elements.accessNote.textContent = state.data.confirmable
        ? '읽기 · 미리보기 · 비교 저장 · 설정 확정 · 이전 기록 적용 권한이 있습니다.'
        : '읽기 · 미리보기 · 비교 저장 권한이 있습니다. 공동 설정 확정과 이전 기록 적용은 운영자만 가능합니다.';
    } else {
      elements.accessNote.textContent = '방문자는 보관 자료 열람과 미리보기만 가능하며 비교를 저장하거나 설정을 바꿀 수 없습니다.';
    }
  }

  function renderComparisons() {
    const comparisons = Array.isArray(state.data?.comparisons) ? state.data.comparisons : [];
    elements.comparisonCount.textContent = `${comparisons.length}건`;
    elements.comparisonList.replaceChildren();
    if (!comparisons.length) {
      elements.comparisonList.append(node('p', state.analyte ? '저장한 비교가 없습니다.' : '분석 대상을 선택하세요.', 'muted'));
      return;
    }
    for (const record of comparisons) {
      const id = positiveId(record?.id);
      if (id === null || !record.payload) continue;
      const item = node('div', '', 'validation-history-item');
      const content = node('div');
      content.append(node('strong', display(record.payload.name)));
      content.append(node('small', `#${id} · ${display(metricLabels[record.payload.metric])} · ${formatTime(record.created_at)}`, 'muted validation-block'));
      const open = button('비교 열기', 'secondary mini');
      open.dataset.openRecord = String(id);
      open.addEventListener('click', () => openRecord(id));
      item.append(content, open);
      elements.comparisonList.append(item);
    }
  }

  function currentSettingIds() {
    const ids = new Map();
    for (const setting of Array.isArray(state.data?.settings) ? state.data.settings : []) {
      if (!setting || typeof setting.metric !== 'string') continue;
      const existing = ids.get(setting.metric);
      if (!existing || Number(setting.version) > Number(existing.version)) ids.set(setting.metric, setting);
    }
    return ids;
  }

  function renderSettings() {
    const settings = Array.isArray(state.data?.settings) ? state.data.settings : [];
    const current = currentSettingIds();
    elements.settingCount.textContent = `${settings.length}건`;
    elements.settingList.replaceChildren();
    if (!settings.length) {
      elements.settingList.append(node('p', state.analyte ? '확정된 설정 판본이 없습니다. 서버 기본값이 기준으로 표시됩니다.' : '분석 대상을 선택하세요.', 'muted'));
      return;
    }
    for (const setting of settings) {
      const id = positiveId(setting?.id);
      if (id === null) continue;
      const item = node('div', '', 'validation-history-item validation-setting-item');
      const content = node('div');
      const isCurrent = current.get(setting.metric)?.id === id;
      content.append(node('strong', `${display(metricLabels[setting.metric])} · v${display(setting.version)}`));
      content.append(node('code', formatSetting(setting.value), 'validation-setting-value'));
      content.append(node('small', `${display(setting.actor)} · ${formatTime(setting.created_at)}${isCurrent ? ' · 현재' : ''}`, 'muted validation-block'));
      item.append(content);
      elements.settingList.append(item);
    }
    updateControls();
  }

  function renderApplications() {
    elements.applicationList.replaceChildren();
    const settings = Array.from(currentSettingIds().values());
    if (!settings.length) {
      const message = state.analyte
        ? '적용할 수 있는 확정 설정이 없습니다.'
        : '분석 대상을 선택하세요.';
      elements.applicationList.append(node('p', message, 'muted'));
      return;
    }
    settings.sort((left, right) => display(metricLabels[left.metric]).localeCompare(display(metricLabels[right.metric]), 'ko'));
    for (const setting of settings) {
      const id = positiveId(setting?.id);
      if (id === null) continue;
      const item = node('div', '', 'validation-application-item');
      const content = node('div');
      content.append(
        node('strong', display(metricLabels[setting.metric])),
        node('small', `현재 설정 #${id} · v${display(setting.version)} · ${formatSetting(setting.value)}`, 'muted validation-block'),
      );
      item.append(content);
      if (state.data?.confirmable === true) {
        const apply = button('선택 자료에 적용', 'secondary mini');
        apply.dataset.recalculateSetting = String(id);
        apply.addEventListener('click', () => startJob(id));
        item.append(apply);
      } else {
        item.append(node('small', sharedScope ? '운영자 권한 필요' : '회사 쓰기 권한 필요', 'muted'));
      }
      elements.applicationList.append(item);
    }
    updateControls();
  }

  function jobCounts(job) {
    const counts = new Map();
    for (const item of Array.isArray(job?.items) ? job.items : []) {
      const status = typeof item?.status === 'string' ? item.status : 'unknown';
      counts.set(status, (counts.get(status) || 0) + 1);
    }
    return Array.from(counts.entries())
      .map(([status, count]) => `${jobStatusLabels[status] || status} ${count}`)
      .join(' · ') || '—';
  }

  function upsertJob(job) {
    if (!state.data || positiveId(job?.id) === null) return;
    const jobs = Array.isArray(state.data.jobs) ? state.data.jobs.slice() : [];
    const index = jobs.findIndex(candidate => candidate.id === job.id);
    if (index >= 0) jobs[index] = job;
    else jobs.unshift(job);
    state.data.jobs = jobs;
    renderJobs();
  }

  function renderJobs() {
    const jobs = Array.isArray(state.data?.jobs) ? state.data.jobs : [];
    elements.jobCount.textContent = `${jobs.length}건`;
    const activeCount = jobs.filter(job => ['pending', 'running'].includes(job?.status)).length;
    const failedCount = jobs.reduce((count, job) => count + (Array.isArray(job?.items)
      ? job.items.filter(item => ['failed', 'interrupted'].includes(item?.status)).length
      : 0), 0);
    if (!state.analyte) {
      setStatus(elements.jobSummary, '분석 대상 선택 필요');
    } else if (!jobs.length) {
      setStatus(elements.jobSummary, '실행 기록 없음');
    } else {
      const summary = [];
      if (activeCount) summary.push(`진행 ${activeCount}건`);
      if (failedCount) summary.push(`확인 필요 ${failedCount}건`);
      if (!summary.length) summary.push('진행·실패 없음');
      setStatus(elements.jobSummary, summary.join(' · '), failedCount > 0);
    }
    elements.jobRows.replaceChildren();
    elements.jobEmpty.hidden = jobs.length !== 0 || !state.analyte;
    for (const job of jobs) {
      const id = positiveId(job?.id);
      if (id === null) continue;
      const row = node('tr');
      row.append(tableCell(`#${id}`), tableCell(`#${display(job.setting_id)}`), tableCell(jobStatusLabels[job.status] || display(job.status)),
        tableCell(jobCounts(job)), tableCell(formatTime(job.created_at)));
      const actions = tableCell('', 'validation-job-actions');
      const refresh = button('상세 새로고침', 'secondary mini');
      refresh.dataset.refreshJob = String(id);
      refresh.addEventListener('click', () => refreshJob(id));
      actions.append(refresh);
      const currentSetting = Array.from(currentSettingIds().values()).some(setting => setting.id === job.setting_id);
      const settled = !['pending', 'running'].includes(job.status);
      const retryable = settled && currentSetting && Array.isArray(job.items)
        && job.items.some(item => ['failed', 'interrupted', 'pending'].includes(item?.status));
      if (retryable && state.data?.confirmable === true) {
        const retry = button('실패 항목 재시도', 'secondary mini');
        retry.dataset.retryJob = String(id);
        retry.dataset.retryEligible = 'true';
        retry.addEventListener('click', () => retryJob(id));
        actions.append(retry);
      }
      const errors = (Array.isArray(job.items) ? job.items : []).filter(item => item?.error);
      if (errors.length) {
        const details = node('details', '', 'validation-job-errors');
        details.append(node('summary', `오류 ${errors.length}건`));
        for (const item of errors) details.append(node('p', `자료 #${display(item.member_id)}: ${display(item.error)}`));
        actions.append(details);
      }
      row.append(actions);
      elements.jobRows.append(row);
    }
    updateControls();
  }

  function renderData() {
    renderAccess();
    const selectionNotice = renderMembers(state.data?.members);
    renderComparisons();
    renderSettings();
    renderApplications();
    renderJobs();
    updateControls();
    return selectionNotice;
  }

  function clearScopeView() {
    state.data = null;
    elements.accessNote.textContent = '범위 자료를 불러오는 중입니다.';
    elements.memberRows.replaceChildren();
    elements.memberEmpty.hidden = true;
    elements.selectionCount.textContent = '0개 선택';
    elements.comparisonCount.textContent = '0건';
    elements.comparisonList.replaceChildren(node('p', '저장된 비교 이력을 불러오는 중입니다.', 'muted'));
    elements.settingCount.textContent = '0건';
    elements.settingList.replaceChildren(node('p', '설정 판본 이력을 불러오는 중입니다.', 'muted'));
    elements.applicationList.replaceChildren(node('p', '확정 설정을 불러오는 중입니다.', 'muted'));
    elements.jobCount.textContent = '0건';
    setStatus(elements.jobSummary, '실행 기록을 불러오는 중입니다.');
    elements.jobRows.replaceChildren();
    elements.jobEmpty.hidden = true;
    clearRenderedSnapshot();
    setStatus(elements.actionStatus, '');
  }

  async function loadData(requestedAnalyte = state.analyte, requestedRecordId = null) {
    requestedAnalyte = requestedAnalyte.trim();
    const generation = ++state.loadGeneration;
    state.previewGeneration += 1;
    state.recordGeneration += 1;
    state.loading = true;
    state.previewBusy = false;
    state.recordBusy = false;
    state.preview = null;
    state.record = null;
    clearScopeView();
    elements.previewState.textContent = '미리보기 없음';
    elements.previewState.className = 'chip';
    setStatus(elements.workspaceStatus, '보관 자료와 이력을 불러오는 중입니다.');
    updateControls();
    try {
      const extras = requestedAnalyte ? {analyte: requestedAnalyte} : {};
      const data = await requestJSON(scopedUrl(workspace.dataset.dataUrl, extras, false));
      if (generation !== state.loadGeneration) return;
      const analytes = Array.isArray(data.analytes) ? data.analytes.filter(value => typeof value === 'string') : [];
      const accepted = requestedAnalyte && analytes.includes(requestedAnalyte) ? requestedAnalyte : '';
      state.analyte = accepted;
      state.data = accepted ? data : {...data, members: [], settings: [], comparisons: [], jobs: []};
      state.loading = false;
      populateAnalytes(analytes, accepted);
      const selectionNotice = renderData();
      updateUrl(accepted ? requestedRecordId : null);
      if (requestedAnalyte && !accepted) {
        setStatus(elements.workspaceStatus, '요청한 분석 대상은 현재 범위에서 사용할 수 없습니다.', true);
      } else if (selectionNotice) {
        setStatus(elements.workspaceStatus, selectionNotice.message, selectionNotice.failed);
      } else {
        setStatus(elements.workspaceStatus, accepted ? `${accepted} 보관 자료를 불러왔습니다.` : '분석 대상을 선택하세요.');
      }
      if (requestedRecordId !== null && accepted) {
        await openRecord(requestedRecordId, {internal: true});
      }
    } catch (error) {
      if (generation !== state.loadGeneration) return;
      state.data = null;
      state.analyte = '';
      state.loading = false;
      populateAnalytes([], '');
      elements.accessNote.textContent = '범위 자료를 불러오지 못했습니다.';
      elements.comparisonList.replaceChildren(node('p', '비교 이력을 불러오지 못했습니다.', 'muted'));
      elements.settingList.replaceChildren(node('p', '설정 이력을 불러오지 못했습니다.', 'muted'));
      setStatus(elements.workspaceStatus, error.message, true);
    } finally {
      if (generation === state.loadGeneration) {
        state.loading = false;
        updateControls();
      }
    }
  }

  function renumberCandidates() {
    Array.from(elements.candidates.children).forEach((row, index) => {
      const label = row.querySelector('[data-candidate-label]');
      if (label) label.textContent = `후보 ${index + 1}`;
    });
  }

  function makeNumberInput(labelText, options = {}) {
    const label = node('label', labelText);
    const input = document.createElement('input');
    input.type = 'number';
    input.step = 'any';
    input.required = true;
    if (options.min !== undefined) input.min = String(options.min);
    if (options.max !== undefined) input.max = String(options.max);
    input.placeholder = options.placeholder || '수치 입력';
    input.dataset.candidateNumber = '';
    input.addEventListener('input', () => invalidatePreview('후보 수치가 변경되어 미리보기를 다시 계산해야 합니다.'));
    label.append(input);
    return label;
  }

  function addCandidateRow() {
    if (state.loading || state.mutationBusy || state.previewBusy || state.recordBusy) return;
    const metric = elements.metric.value;
    if (!metric || metric === 'index_original') return;
    const row = node('div', '', 'validation-candidate-row');
    row.dataset.candidate = '';
    row.append(node('strong', '', 'validation-candidate-label'));
    row.lastChild.dataset.candidateLabel = '';
    if (metric === 'index_k_adjusted') {
      row.append(makeNumberInput('gamma (0–1)', {min: 0, max: 1, placeholder: '예: 0.5'}));
    } else if (metric === 'index_soft_k') {
      row.append(makeNumberInput('soft lambda (0–10)', {min: 0, max: 10, placeholder: '예: 1.0'}));
    } else if (metric === 'index_t50') {
      const modeLabel = node('label', 'T50 후보 모드');
      const mode = document.createElement('select');
      mode.dataset.candidateMode = '';
      for (const [value, text] of [['', '모드 선택'], ['manual', '수동 alpha'], ['off', 'alpha 보정 끄기'], ['stored', '보존된 과거 alpha']]) {
        const option = node('option', text);
        option.value = value;
        mode.append(option);
      }
      const alpha = makeNumberInput('alpha (양수)', {min: Number.MIN_VALUE, placeholder: '예: 0.4'});
      alpha.dataset.alphaField = '';
      alpha.hidden = true;
      mode.addEventListener('change', () => {
        alpha.hidden = mode.value !== 'manual';
        invalidatePreview('후보 모드가 변경되어 미리보기를 다시 계산해야 합니다.');
      });
      modeLabel.append(mode);
      row.append(modeLabel, alpha);
    }
    const remove = button('후보 삭제', 'secondary mini');
    remove.dataset.candidateEdit = '';
    remove.addEventListener('click', () => {
      row.remove();
      renumberCandidates();
      invalidatePreview('후보가 삭제되어 미리보기를 다시 계산해야 합니다.');
    });
    row.append(remove);
    elements.candidates.append(row);
    renumberCandidates();
    invalidatePreview('빈 후보가 추가되었습니다. 수치를 직접 입력하세요.');
  }

  function resetComparisonEditor() {
    elements.metric.value = '';
    elements.name.value = '';
    elements.candidates.replaceChildren();
    elements.candidateHelp.textContent = '지표를 선택한 뒤 비교할 수치를 직접 추가하세요.';
  }

  function configureMetric() {
    const metric = elements.metric.value;
    elements.candidates.replaceChildren();
    if (!metric) {
      elements.candidateHelp.textContent = '지표를 선택한 뒤 비교할 수치를 직접 추가하세요.';
    } else if (metric === 'index_original') {
      elements.candidateHelp.textContent = 'NormRSF는 보존된 계산값만 표시하며 수정 후보를 받지 않습니다. 기준선만 미리볼 수 있습니다.';
    } else if (metric === 'index_k_adjusted') {
      elements.candidateHelp.textContent = '비교할 gamma를 0에서 1 사이의 수치로 직접 입력하세요. 후보는 자동 생성되지 않습니다.';
    } else if (metric === 'index_soft_k') {
      elements.candidateHelp.textContent = '비교할 soft lambda를 0에서 10 사이의 수치로 직접 입력하세요. 후보는 자동 생성되지 않습니다.';
    } else {
      elements.candidateHelp.textContent = '수동 alpha, 보정 끄기, 과거 보존 alpha 중 모드를 직접 고르세요. 공동 범위의 과거 보존 후보는 설정으로 확정할 수 없습니다.';
    }
    invalidatePreview('지표가 변경되어 입력 후보와 미리보기를 초기화했습니다.');
  }

  function finiteInput(input, label, minimum = null, maximum = null) {
    const raw = input?.value.trim() || '';
    if (!raw) throw new Error(`${label} 수치를 입력하세요.`);
    const value = Number(raw);
    if (!Number.isFinite(value)) throw new Error(`${label}는 유한한 수치여야 합니다.`);
    if (minimum !== null && value < minimum) throw new Error(`${label}는 ${minimum} 이상이어야 합니다.`);
    if (maximum !== null && value > maximum) throw new Error(`${label}는 ${maximum} 이하여야 합니다.`);
    return value;
  }

  function candidateValues() {
    const metric = elements.metric.value;
    const values = [];
    for (const [index, row] of Array.from(elements.candidates.querySelectorAll('[data-candidate]')).entries()) {
      const label = `후보 ${index + 1}`;
      if (metric === 'index_k_adjusted') {
        values.push({gamma: finiteInput(row.querySelector('[data-candidate-number]'), `${label} gamma`, 0, 1)});
      } else if (metric === 'index_soft_k') {
        values.push({soft_lambda: finiteInput(row.querySelector('[data-candidate-number]'), `${label} soft lambda`, 0, 10)});
      } else if (metric === 'index_t50') {
        const mode = row.querySelector('[data-candidate-mode]')?.value || '';
        if (!mode) throw new Error(`${label} T50 모드를 선택하세요.`);
        if (mode === 'manual') {
          values.push({mode, alpha: finiteInput(row.querySelector('[data-candidate-number]'), `${label} alpha`, Number.MIN_VALUE)});
        } else {
          values.push({mode});
        }
      }
    }
    return values;
  }

  function previewRequest() {
    const metric = elements.metric.value;
    if (!metricLabels[metric]) throw new Error('계산 지표를 선택하세요.');
    const memberIds = currentMemberIds();
    if (!memberIds.length) throw new Error('보관 측정값을 하나 이상 선택하세요.');
    const candidates = candidateValues();
    if (memberIds.length * (candidates.length + 1) > 100) {
      throw new Error('선택 측정값과 기준·후보 조합은 100칸 이하여야 합니다.');
    }
    return {metric, member_ids: memberIds, candidates, name: elements.name.value.trim()};
  }

  function resultFor(variant, memberId) {
    return Array.isArray(variant?.results) ? variant.results.find(result => result?.member_id === memberId) : null;
  }

  function variantList(snapshot) {
    return [
      {label: '현재 기준', value: snapshot.baseline?.value, results: snapshot.baseline?.results || []},
      ...(Array.isArray(snapshot.candidates) ? snapshot.candidates.map((candidate, index) => ({
        label: `후보 ${index + 1}`, value: candidate?.value, results: candidate?.results || [], candidateIndex: index,
      })) : []),
    ];
  }

  function memberDescription(member) {
    return `${display(member.company_name)} · batch #${display(member.batch_id)} · ${display(member.filename)}`;
  }

  function hasConcentrationRange(snapshot) {
    return snapshot?.concentration_range !== null && snapshot?.concentration_range !== undefined;
  }

  function scopedCommonIds(snapshot) {
    return hasConcentrationRange(snapshot) ? snapshot.range_common_ids : snapshot.common_ids;
  }

  function idsLabel(ids) {
    const values = Array.isArray(ids) ? ids : [];
    return `${values.length}개${values.length ? ` · ${values.map(id => `#${id}`).join(', ')}` : ''}`;
  }

  function concentrationRangeLabel(snapshot) {
    if (!hasConcentrationRange(snapshot)) return '미지정 · 전체 농도';
    const bounds = snapshot.concentration_range;
    const minimum = bounds.minimum === null ? '하한 없음' : formatNumber(bounds.minimum);
    const maximum = bounds.maximum === null ? '상한 없음' : formatNumber(bounds.maximum);
    return `${minimum} – ${maximum}`;
  }

  function rangeStatus(member, rangeIds, hasRange) {
    if (!hasRange) return '범위 미지정';
    if (typeof member?.concentration !== 'number' || !Number.isFinite(member.concentration)) return '농도 없음';
    return rangeIds.has(member.id) ? '범위 내' : '범위 밖';
  }

  function renderResultTable(snapshot, variants) {
    elements.resultHead.replaceChildren();
    const header = node('tr');
    for (const text of [
      '측정값 · 입력 판본 · 출처',
      '농도',
      '농도 범위',
      '전체 공통 유효',
      '표시 통계 유효',
      ...variants.map(variant => `${variant.label} · ${formatSetting(variant.value)}`),
    ]) {
      header.append(node('th', text));
    }
    elements.resultHead.append(header);
    elements.resultRows.replaceChildren();
    const common = new Set(Array.isArray(snapshot.common_ids) ? snapshot.common_ids : []);
    const rangeIds = new Set(Array.isArray(snapshot.range_ids) ? snapshot.range_ids : []);
    const scopedCommon = new Set(scopedCommonIds(snapshot));
    const hasRange = hasConcentrationRange(snapshot);
    for (const member of Array.isArray(snapshot.members) ? snapshot.members : []) {
      const id = positiveId(member?.id);
      if (id === null) continue;
      const row = node('tr');
      const identity = tableCell();
      identity.append(
        node('strong', `#${id}`),
        node('small', memberDescription(member), 'muted validation-block'),
        node('small', memberProvenance(member), 'muted validation-block'),
      );
      row.append(
        identity,
        tableCell(`${formatNumber(member.concentration)} ${display(member.unit)}`),
        tableCell(rangeStatus(member, rangeIds, hasRange)),
        tableCell(common.has(id) ? '포함' : '계산 제외'),
        tableCell(scopedCommon.has(id) ? '포함' : '제외'),
      );
      for (const variant of variants) {
        const result = resultFor(variant, id);
        const cell = tableCell();
        if (result?.error) {
          cell.textContent = `오류: ${result.error}`;
          cell.classList.add('validation-error-cell');
        } else {
          cell.textContent = formatNumber(result?.value);
          cell.classList.add('num');
        }
        row.append(cell);
      }
      elements.resultRows.append(row);
    }
  }

  function renderStatistics(snapshot, variants) {
    elements.statisticRows.replaceChildren();
    const common = new Set(scopedCommonIds(snapshot));
    for (const variant of variants) {
      const values = (Array.isArray(variant.results) ? variant.results : [])
        .filter(result => common.has(result?.member_id) && !result?.error)
        .map(result => result.value);
      const summary = window.IndexCalStats?.summarize
        ? window.IndexCalStats.summarize(values)
        : {n: values.length, mean: null, sd: null, cv: null};
      const row = node('tr');
      row.append(tableCell(variant.label), tableCell(display(summary.n), 'num'), tableCell(formatNumber(summary.mean), 'num'),
        tableCell(formatNumber(summary.sd), 'num'), tableCell(formatNumber(summary.cv), 'num'));
      elements.statisticRows.append(row);
    }
  }

  function renderPlot(snapshot, variants) {
    const common = new Set(scopedCommonIds(snapshot));
    const members = (Array.isArray(snapshot.members) ? snapshot.members : []).filter(member => common.has(member?.id));
    if (!window.Plotly || typeof window.Plotly.react !== 'function') {
      elements.plot.textContent = '그래프를 표시할 수 없습니다.';
      return;
    }
    const traces = variants.map(variant => ({
      type: 'scatter', mode: 'lines+markers', name: variant.label,
      x: members.map(member => `#${member.id} ${display(member.filename)}`),
      y: members.map(member => {
        const result = resultFor(variant, member.id);
        return result && !result.error && typeof result.value === 'number' && Number.isFinite(result.value) ? result.value : null;
      }),
      hovertemplate: '%{x}<br>%{y:.8g}<extra>%{fullData.name}</extra>',
    }));
    window.Plotly.react(elements.plot, traces, {
      margin: {l: 58, r: 18, t: 20, b: 80},
      paper_bgcolor: 'transparent', plot_bgcolor: '#fff',
      xaxis: {title: hasConcentrationRange(snapshot) ? '기록된 농도 범위의 공통 유효 측정값' : '고정된 공통 유효 측정값', automargin: true},
      yaxis: {title: display(metricLabels[snapshot.metric]), automargin: true},
      legend: {orientation: 'h', y: 1.12},
      font: {family: 'system-ui, sans-serif', size: 11},
    }, {responsive: true, displaylogo: false, modeBarButtonsToRemove: ['select2d', 'lasso2d']});
  }

  function exportLink(recordId, format) {
    const link = node('a', format.toUpperCase(), 'button secondary mini');
    link.href = scopedUrl(replaceId(workspace.dataset.exportUrlTemplate, recordId), {format});
    link.dataset.recordRead = '';
    link.addEventListener('click', event => {
      if (state.loading || state.mutationBusy || state.recordBusy) event.preventDefault();
    });
    return link;
  }

  function baselineIsCurrent(snapshot) {
    const current = currentSettingIds().get(snapshot.metric);
    return (positiveId(current?.id) || null) === (positiveId(snapshot.baseline?.setting_id) || null);
  }

  function renderRecordActions(record) {
    elements.recordActions.replaceChildren();
    if (!record) {
      elements.recordActions.append(node('span', '미리보기는 아직 저장되지 않았습니다. 저장해도 설정은 변경되지 않습니다.', 'muted'));
      return;
    }
    elements.recordActions.append(node('strong', `저장한 비교 #${record.id}`), exportLink(record.id, 'csv'), exportLink(record.id, 'xlsx'));
  }

  function renderConfirmations(snapshot, record, variants) {
    elements.confirmations.replaceChildren();
    elements.confirmations.append(node('h3', '후보 설정 확정'));
    if (!record) {
      elements.confirmations.append(node('p', '후보를 확정하려면 먼저 표시된 결과를 저장해야 합니다.', 'muted'));
      return;
    }
    if (!Array.isArray(snapshot.candidates) || snapshot.candidates.length === 0) {
      elements.confirmations.append(node('p', '이 비교는 기준값만 보관하며 확정할 후보가 없습니다.', 'muted'));
      return;
    }
    const stale = !baselineIsCurrent(snapshot);
    for (const variant of variants.slice(1)) {
      const row = node('div', '', 'validation-confirm-row');
      row.append(node('span', `${variant.label} · ${formatSetting(variant.value)}`));
      const action = button('이 후보를 설정으로 확정', 'secondary');
      const storedShared = sharedScope && snapshot.metric === 'index_t50' && variant.value?.mode === 'stored';
      const eligible = state.data?.confirmable === true && !stale
        && snapshot.metric !== 'index_original' && !storedShared;
      action.dataset.confirmCandidate = String(variant.candidateIndex);
      action.dataset.confirmEligible = eligible ? 'true' : 'false';
      action.disabled = !eligible || state.loading || state.mutationBusy || state.recordBusy;
      if (storedShared) action.title = '공동 범위의 과거 보존 alpha는 새 설정으로 확정할 수 없습니다.';
      action.addEventListener('click', () => confirmCandidate(record, variant.candidateIndex));
      row.append(action);
      if (storedShared) row.append(node('small', '공동 과거 보존값은 열람 전용이며 설정 확정 대상이 아닙니다.', 'muted'));
      elements.confirmations.append(row);
    }
    if (state.data?.confirmable !== true) {
      elements.confirmations.append(node('p', sharedScope ? '공동 설정 확정은 운영자만 가능합니다.' : '이 회사의 쓰기 권한이 필요합니다.', 'muted'));
    } else if (stale) {
      elements.confirmations.append(node('p', '현재 설정이 저장한 비교의 기준 판본과 달라졌습니다. 새 미리보기를 저장한 뒤 확정하세요.', 'muted'));
    }
  }

  function renderSnapshot(snapshot, record = null) {
    const ranged = hasConcentrationRange(snapshot);
    if (!snapshot || !snapshot.baseline || !Array.isArray(snapshot.members) || !Array.isArray(snapshot.common_ids)
        || (ranged && (
          typeof snapshot.concentration_range !== 'object'
          || Array.isArray(snapshot.concentration_range)
          || !Object.hasOwn(snapshot.concentration_range, 'minimum')
          || !Object.hasOwn(snapshot.concentration_range, 'maximum')
          || !Array.isArray(snapshot.range_ids)
          || !Array.isArray(snapshot.range_common_ids)
        ))) {
      throw new Error('저장한 비교 형식이 올바르지 않습니다.');
    }
    const variants = variantList(snapshot);
    elements.previewPanel.hidden = false;
    elements.previewTitle.textContent = display(snapshot.name);
    elements.previewOrigin.textContent = record ? `저장한 비교 #${record.id}` : '저장 전 미리보기';
    elements.previewOrigin.className = `chip${record ? ' good' : ''}`;
    elements.previewCreated.textContent = formatTime(snapshot.created_at || record?.created_at);
    elements.previewMetric.textContent = display(metricLabels[snapshot.metric]);
    elements.previewRange.textContent = concentrationRangeLabel(snapshot);
    elements.previewCommon.textContent = idsLabel(snapshot.common_ids);
    elements.previewRangeMembers.textContent = idsLabel(ranged ? snapshot.range_ids : snapshot.member_ids);
    elements.previewScopedCommon.textContent = idsLabel(scopedCommonIds(snapshot));
    const baselineDetails = node('details', '', 'validation-baseline-details');
    baselineDetails.append(
      node('summary', '기준 설정 세부'),
      node('code', `설정 #${display(snapshot.baseline.setting_id)} · 판본 ${display(snapshot.baseline.version)} · ${formatSetting(snapshot.baseline.value)}`),
    );
    elements.previewBaseline.replaceChildren(baselineDetails);
    elements.previewCandidateCount.textContent = `${Math.max(0, variants.length - 1)}개`;
    renderResultTable(snapshot, variants);
    renderStatistics(snapshot, variants);
    renderRecordActions(record);
    renderConfirmations(snapshot, record, variants);
    renderPlot(snapshot, variants);
  }

  async function createPreview() {
    if (state.loading || state.mutationBusy || state.previewBusy || state.recordBusy) return;
    let payload;
    try { payload = previewRequest(); } catch (error) {
      setStatus(elements.actionStatus, error.message, true);
      return;
    }
    const generation = ++state.previewGeneration;
    state.recordGeneration += 1;
    state.previewBusy = true;
    state.recordBusy = false;
    state.preview = null;
    state.record = null;
    clearRenderedSnapshot();
    updateUrl();
    updateControls();
    setStatus(elements.actionStatus, '선택한 보관 측정값으로 미리보기를 계산하는 중입니다.');
    try {
      const preview = await postJSON(scopedUrl(workspace.dataset.previewUrl), payload);
      if (generation !== state.previewGeneration) return;
      state.preview = preview;
      elements.previewState.textContent = '표시 결과 고정됨';
      elements.previewState.className = 'chip good';
      renderSnapshot(preview);
      setStatus(elements.actionStatus, `표시 통계 공통 유효 측정값 ${scopedCommonIds(preview).length}개로 미리보기를 고정했습니다.`);
    } catch (error) {
      if (generation !== state.previewGeneration) return;
      clearRenderedSnapshot();
      elements.previewState.textContent = '미리보기 실패';
      elements.previewState.className = 'chip warn';
      setStatus(elements.actionStatus, error.message, true);
    } finally {
      if (generation === state.previewGeneration) {
        state.previewBusy = false;
        updateControls();
      }
    }
  }

  function payloadForDisplayedPreview(preview) {
    const payload = {
      name: preview.name,
      metric: preview.metric,
      member_ids: preview.member_ids.slice(),
      candidates: (Array.isArray(preview.candidates) ? preview.candidates : []).map(candidate => candidate.value),
      preview_token: preview.preview_token,
    };
    if (hasConcentrationRange(preview)) {
      payload.concentration_range = {
        minimum: preview.concentration_range.minimum,
        maximum: preview.concentration_range.maximum,
      };
    }
    return payload;
  }

  async function savePreview() {
    const preview = state.preview;
    if (!preview || state.data?.writable !== true || state.loading
        || state.previewBusy || state.recordBusy || state.mutationBusy) return;
    if (typeof preview.preview_token !== 'string' || !/^[0-9a-f]{64}$/.test(preview.preview_token)) {
      setStatus(elements.actionStatus, '표시된 미리보기 토큰이 올바르지 않습니다. 다시 계산하세요.', true);
      return;
    }
    const context = {analyte: state.analyte, token: preview.preview_token};
    setMutationBusy(true);
    setStatus(elements.actionStatus, '화면에 표시된 미리보기와 토큰을 그대로 저장하는 중입니다.');
    try {
      const record = await postJSON(scopedUrl(workspace.dataset.recordsUrl), payloadForDisplayedPreview(preview));
      if (context.analyte !== state.analyte || state.preview?.preview_token !== context.token) return;
      state.preview = null;
      state.record = record;
      const comparisons = Array.isArray(state.data.comparisons) ? state.data.comparisons.filter(item => item.id !== record.id) : [];
      state.data.comparisons = [record, ...comparisons];
      renderComparisons();
      renderSnapshot(record.payload, record);
      updateUrl(record.id);
      elements.previewState.textContent = `비교 #${record.id} 저장됨`;
      elements.previewState.className = 'chip good';
      setStatus(elements.actionStatus, `비교 #${record.id}을 저장했습니다. 기본 설정은 변경하지 않았습니다.`);
    } catch (error) {
      if (context.analyte === state.analyte) setStatus(elements.actionStatus, error.message, true);
    } finally {
      setMutationBusy(false);
    }
  }

  async function openRecord(recordId, options = {}) {
    if ((state.mutationBusy || state.loading) && options.internal !== true) return;
    const generation = ++state.recordGeneration;
    state.previewGeneration += 1;
    state.previewBusy = false;
    state.recordBusy = true;
    state.preview = null;
    state.record = null;
    clearRenderedSnapshot();
    updateControls();
    setStatus(elements.actionStatus, `저장한 비교 #${recordId}을 불러오는 중입니다.`);
    try {
      const record = await requestJSON(scopedUrl(replaceId(workspace.dataset.recordUrlTemplate, recordId)));
      if (generation !== state.recordGeneration) return;
      state.record = record;
      renderSnapshot(record.payload, record);
      updateUrl(record.id);
      elements.previewState.textContent = `저장한 비교 #${record.id}`;
      elements.previewState.className = 'chip good';
      setStatus(elements.actionStatus, `저장한 비교 #${record.id}을 열었습니다.`);
    } catch (error) {
      if (generation === state.recordGeneration) {
        elements.previewState.textContent = '저장한 비교 불러오기 실패';
        elements.previewState.className = 'chip warn';
        setStatus(elements.actionStatus, error.message, true);
      }
    } finally {
      if (generation === state.recordGeneration) {
        state.recordBusy = false;
        updateControls();
      }
    }
  }

  async function confirmCandidate(record, candidateIndex) {
    if (state.data?.confirmable !== true || state.loading || state.mutationBusy || state.recordBusy) return;
    const candidate = record?.payload?.candidates?.[candidateIndex];
    if (!candidate) return;
    const message = `저장한 비교 #${record.id}의 후보 ${candidateIndex + 1} ${formatSetting(candidate.value)}을 새 설정 판본으로 확정합니다. 비교 저장과 달리 이후 계산 기준이 바뀝니다. 계속하시겠습니까?`;
    if (!window.confirm(message)) return;
    const context = {analyte: state.analyte, recordId: record.id};
    setMutationBusy(true);
    setStatus(elements.actionStatus, '선택한 후보를 설정 판본으로 확정하는 중입니다.');
    try {
      const setting = await postJSON(scopedUrl(workspace.dataset.settingsUrl), {
        comparison_id: record.id,
        candidate_index: candidateIndex,
        expected_setting_id: record.payload.baseline.setting_id,
        confirm: true,
      });
      if (context.analyte !== state.analyte) return;
      await loadData(context.analyte);
      if (state.analyte === context.analyte) {
        await openRecord(context.recordId, {internal: true});
        setStatus(elements.actionStatus, `설정 #${setting.id} v${setting.version}을 확정했습니다. 이전 기록 적용은 별도로 실행해야 합니다.`);
      }
    } catch (error) {
      if (context.analyte === state.analyte) setStatus(elements.actionStatus, error.message, true);
    } finally {
      setMutationBusy(false);
    }
  }

  async function startJob(settingId) {
    const memberIds = currentMemberIds();
    if (!memberIds.length || state.data?.confirmable !== true || state.loading
        || state.previewBusy || state.recordBusy || state.mutationBusy) return;
    if (!window.confirm(`현재 설정 #${settingId}로 선택한 ${memberIds.length}개 자료에 새 파생 계산 결과를 추가합니다. 기존 기록은 바뀌지 않으며 비교 저장이나 설정 확정과는 별도 작업입니다. 계속하시겠습니까?`)) return;
    const context = {analyte: state.analyte, loadGeneration: state.loadGeneration};
    setMutationBusy(true);
    setStatus(elements.actionStatus, '이전 기록 적용 작업을 실행하는 중입니다.');
    try {
      const job = await postJSON(scopedUrl(workspace.dataset.jobsUrl), {setting_id: settingId, member_ids: memberIds});
      if (context.analyte !== state.analyte || context.loadGeneration !== state.loadGeneration) return;
      upsertJob(job);
      setStatus(elements.actionStatus, `이전 기록 적용 작업 #${job.id}: ${jobStatusLabels[job.status] || job.status}`);
    } catch (error) {
      if (context.analyte === state.analyte) setStatus(elements.actionStatus, error.message, true);
    } finally {
      setMutationBusy(false);
    }
  }

  async function refreshJob(jobId) {
    if (state.mutationBusy || state.loading) return;
    const context = {
      analyte: state.analyte,
      loadGeneration: state.loadGeneration,
      jobGeneration: ++state.jobGeneration,
    };
    setStatus(elements.actionStatus, `이전 기록 적용 작업 #${jobId} 상세를 불러오는 중입니다.`);
    try {
      const job = await requestJSON(scopedUrl(replaceId(workspace.dataset.jobUrlTemplate, jobId)));
      if (context.analyte !== state.analyte || context.loadGeneration !== state.loadGeneration
          || context.jobGeneration !== state.jobGeneration || state.mutationBusy) return;
      upsertJob(job);
      setStatus(elements.actionStatus, `이전 기록 적용 작업 #${job.id}: ${jobStatusLabels[job.status] || job.status}`);
    } catch (error) {
      if (context.analyte === state.analyte && context.loadGeneration === state.loadGeneration
          && context.jobGeneration === state.jobGeneration && !state.mutationBusy) {
        setStatus(elements.actionStatus, error.message, true);
      }
    }
  }

  async function retryJob(jobId) {
    if (state.data?.confirmable !== true || state.loading
        || state.previewBusy || state.recordBusy || state.mutationBusy) return;
    if (!window.confirm(`이전 기록 적용 작업 #${jobId}의 실패·중단 항목을 현재 권한으로 다시 실행합니다. 계속하시겠습니까?`)) return;
    setMutationBusy(true);
    const context = {
      analyte: state.analyte,
      loadGeneration: state.loadGeneration,
      jobGeneration: state.jobGeneration,
    };
    setStatus(elements.actionStatus, `이전 기록 적용 작업 #${jobId}을 재시도하는 중입니다.`);
    try {
      const job = await postJSON(scopedUrl(replaceId(workspace.dataset.retryUrlTemplate, jobId)), {});
      if (context.analyte !== state.analyte || context.loadGeneration !== state.loadGeneration
          || context.jobGeneration !== state.jobGeneration) return;
      upsertJob(job);
      setStatus(elements.actionStatus, `이전 기록 적용 작업 #${job.id} 재시도 결과: ${jobStatusLabels[job.status] || job.status}`);
    } catch (error) {
      if (context.analyte === state.analyte) setStatus(elements.actionStatus, error.message, true);
    } finally {
      setMutationBusy(false);
    }
  }

  elements.analyte.addEventListener('change', () => {
    if (state.mutationBusy || state.loading) return;
    state.pendingMemberIds = null;
    state.exactHandoff = false;
    state.analyte = elements.analyte.value;
    resetComparisonEditor();
    updateUrl();
    loadData(state.analyte);
  });
  elements.metric.addEventListener('change', configureMetric);
  elements.name.addEventListener('input', () => invalidatePreview('이름이 변경되어 미리보기를 다시 계산해야 합니다.'));
  elements.addCandidate.addEventListener('click', addCandidateRow);
  elements.preview.addEventListener('click', createPreview);
  elements.save.addEventListener('click', savePreview);
  document.addEventListener('indexcal:operator-change', () => {
    if (!sharedScope) return;
    const selected = currentMemberIds();
    if (selected.length) state.pendingMemberIds = selected;
    loadData(state.analyte || elements.analyte.value, state.record?.id ?? initialRecordId());
  });

  const initialAnalyte = handed?.analyte || new URL(window.location.href).searchParams.get('analyte') || '';
  const linkedRecordId = initialRecordId();
  loadData(initialAnalyte, linkedRecordId);
})();
