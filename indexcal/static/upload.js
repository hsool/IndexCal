(() => {
  function labelStoredAnalysisView() {
    const stored = document.querySelector('#result-view option[value="stored"]');
    if (stored) stored.textContent = '당시 실제 적용값';
  }

  function labelAnalysisAvailability(resultRows) {
    for (const cell of resultRows.querySelectorAll('.metric-unavailable')) {
      const label = cell.closest('tr')?.classList.contains('result-failed')
        ? '실패'
        : '미산출';
      if (cell.firstChild?.nodeType === Node.TEXT_NODE) {
        cell.firstChild.nodeValue = label;
      }
    }
  }

  function batchContractLabel(rows) {
    const row = rows[0];
    if (!row || typeof row !== 'object') return '';
    const analyte = typeof row.analyte === 'string' && row.analyte.trim()
      ? row.analyte.trim()
      : '분석 대상 기록 없음';
    const units = new Set(rows.map(candidate => candidate.concentration_unit?.trim() || ''));
    const unit = units.size > 1 ? '혼재' : [...units][0] || '기록 없음';
    const basis = Number.isSafeInteger(row.basis_id) && row.basis_id > 0
      ? `당시 기준 #${row.basis_id}`
      : '당시 기준 기록 없음';
    return `${analyte} · 농도 단위 ${unit} · ${basis}`;
  }

  function observedStartOrderKey(value) {
    if (typeof value !== 'string') return null;
    const raw = value.trim();
    const match = /^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(?:Z|[+-]\d{2}:\d{2})?$/.exec(raw);
    if (!match) return null;
    const [, year, month, day, hour, minute, second = '00', fraction = ''] = match;
    return `${year}-${month}-${day}T${hour}:${minute}:${second}.${fraction.padEnd(9, '0')}`;
  }

  function labelBatchContracts(resultRows) {
    const rows = window.IndexCalDashboard?.rows?.() || [];
    const current = rows[0];
    const batchLabel = document.querySelector('#batch-label');
    if (batchLabel && current) {
      const observed = rows
        .map(row => {
          const raw = typeof row?.observed_start === 'string' ? row.observed_start.trim() : '';
          const order = observedStartOrderKey(raw);
          return order
            ? {raw, order, label: row.measurement_time || raw}
            : null;
        })
        .filter(Boolean)
        .sort((left, right) => left.order < right.order ? -1 : left.order > right.order ? 1 : 0)[0] || null;
      const batchId = current.batch_id;
      const batchName = batchId === undefined || batchId === null
        ? '배치 정보 없음'
        : `배치 #${batchId}`;
      const base = `${batchName} · 대표 원본 시작 ${observed ? observed.label : '미상'}`;
      const contract = batchContractLabel(rows);
      batchLabel.dataset.contractBase = base;
      batchLabel.dataset.observedStart = observed?.raw || '';
      if (batchLabel.dataset.contractLabel !== contract) {
        batchLabel.dataset.contractLabel = contract;
        batchLabel.textContent = `${base} · ${contract}`;
      } else if (!batchLabel.textContent.startsWith(base)) {
        batchLabel.textContent = `${base} · ${contract}`;
      }
    }

    for (const header of resultRows?.querySelectorAll('.result-batch-header') || []) {
      const batchId = header.nextElementSibling?.dataset.batchId;
      const batchRows = rows.filter(candidate => String(candidate?.batch_id ?? '') === batchId);
      const label = header.querySelector('.batch-result-label');
      if (!label || !batchRows.length) continue;
      const base = label.dataset.contractBase || label.textContent;
      const contract = batchContractLabel(batchRows);
      label.dataset.contractBase = base;
      if (label.dataset.contractLabel !== contract) {
        label.dataset.contractLabel = contract;
        label.textContent = `${base} · ${contract}`;
      }
    }
  }

  function initializeAnalysisWorkspace() {
    if (!document.querySelector('.analysis-workspace')) return;
    const correctionPlot = document.querySelector('#focus-normalized-plot');
    if (correctionPlot) correctionPlot.hidden = true;
    const resultView = document.querySelector('#result-view');
    const resultRows = document.querySelector('#result-rows');
    labelBatchContracts(resultRows);
    if (!resultView?.querySelector('option[value="stored"]')) return;
    labelStoredAnalysisView();
    if (resultRows) {
      labelAnalysisAvailability(resultRows);
      new MutationObserver(() => {
        labelAnalysisAvailability(resultRows);
        labelBatchContracts(resultRows);
      }).observe(
        resultRows,
        {childList: true, subtree: true},
      );
    }
    if (resultView.value !== 'stored') {
      resultView.value = 'stored';
      resultView.dispatchEvent(new Event('change', {bubbles: true}));
    }
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initializeAnalysisWorkspace, {once: true});
  } else {
    initializeAnalysisWorkspace();
  }

  const form = document.querySelector('#upload-form');
  if (!form) return;

  const input = document.querySelector('#log-files');
  const table = document.querySelector('#file-options');
  const template = document.querySelector('#file-option-template');
  const drop = document.querySelector('#drop-zone');
  const count = document.querySelector('#upload-count');
  const progress = document.querySelector('#upload-progress');
  const status = document.querySelector('#upload-status');
  const retryFailed = document.querySelector('#retry-failed');
  const submit = document.querySelector('#analysis-submit');
  const reset = document.querySelector('#new-upload');
  const sortQueue = document.querySelector('#sort-queue');
  const unit = document.querySelector('#concentration-unit');
  const csrf = form.querySelector('input[name=csrf_token]').value;
  const visibilityForm = document.querySelector('#batch-visibility-form');
  const visibilityToggle = document.querySelector('#batch-visibility-toggle');
  const reflectionForm = document.querySelector('#batch-reflection form');
  const backfillRows = document.querySelector('#backfill-result-rows');
  const companyId = Number(form.dataset.companyId);
  const acceptanceStorageKey = `indexcal:manifest-acceptance:${companyId}`;
  const retryStorageKey = `indexcal:manifest-retries:${companyId}`;
  const maxFile = 2 * 1024 * 1024;
  const maxItems = 500;
  const queue = [];
  const labels = {
    pending: '대기',
    reserved: '접수됨 · 파일 대기',
    running: '분석 중',
    succeeded: '완료',
    failed: '실패',
    interrupted: '중단',
    uncertain: '상태 확인 필요',
  };
  const filenameOrder = new Intl.Collator('en', {numeric: true});
  const logName = /^LOG_(\d+)_CH(\d+)_(\d{8}_\d{6})\.csv$/;
  let busy = false;
  let uncertain = false;
  let activeBatchId = Number(form.dataset.batchId) || null;
  let displayedBatchId = activeBatchId;
  let manifestRequestKey = null;
  let pendingAcceptancePayload = null;

  class RequestError extends Error {
    constructor(message, {status = null, payload = null, uncertainResponse = false} = {}) {
      super(message);
      this.status = status;
      this.payload = payload;
      this.uncertainResponse = uncertainResponse;
    }
  }

  const setStatus = text => { status.textContent = text; };
  const control = (row, key) => row.querySelector(`[data-option="${key}"]`);
  const endpoint = (templateUrl, batchId) => templateUrl.replace(/\/0\//, `/${batchId}/`);
  const manifestUrl = batchId => endpoint(form.dataset.manifestUrlTemplate, batchId);
  const fillUrl = batchId => endpoint(form.dataset.fillUrlTemplate, batchId);
  const retryUrl = batchId => endpoint(form.dataset.retryUrlTemplate, batchId);
  const retryable = item => item.retryPermitted && item.permitAttemptId;

  function readStorage(key, fallback) {
    try {
      const value = sessionStorage.getItem(key);
      return value === null ? fallback : JSON.parse(value);
    } catch {
      return fallback;
    }
  }

  function writeStorage(key, value) {
    try {
      sessionStorage.setItem(key, JSON.stringify(value));
      return true;
    } catch {
      return false;
    }
  }

  function removeStorage(key) {
    try {
      sessionStorage.removeItem(key);
    } catch {
      // Storage failure cannot make an uncertain write safe to repeat.
    }
  }

  function retryCommands() {
    const value = readStorage(retryStorageKey, {});
    return value && typeof value === 'object' && !Array.isArray(value) ? value : {};
  }

  function retryCommandId(batchId, slotKey) {
    return `${batchId}:${slotKey}`;
  }

  function saveRetryCommand(command) {
    const commands = retryCommands();
    commands[retryCommandId(command.batchId, command.slotKey)] = command;
    if (!writeStorage(retryStorageKey, commands)) {
      throw new RequestError('재시도 키를 브라우저에 보존할 수 없어 요청하지 않았습니다.');
    }
  }

  function clearRetryCommand(batchId, slotKey) {
    const commands = retryCommands();
    delete commands[retryCommandId(batchId, slotKey)];
    if (Object.keys(commands).length) writeStorage(retryStorageKey, commands);
    else removeStorage(retryStorageKey);
  }

  function requestKey(prefix) {
    if (globalThis.crypto?.randomUUID) return `${prefix}-${globalThis.crypto.randomUUID()}`;
    const bytes = new Uint8Array(16);
    globalThis.crypto.getRandomValues(bytes);
    return `${prefix}-${[...bytes].map(value => value.toString(16).padStart(2, '0')).join('')}`;
  }

  async function sha256(file) {
    if (!globalThis.IndexCalSHA256?.digest) {
      throw new Error('SHA-256 모듈을 불러오지 못했습니다.');
    }
    return globalThis.IndexCalSHA256.digest(file);
  }

  async function requestJSON(url, options = {}) {
    let response;
    try {
      response = await fetch(url, {credentials: 'same-origin', ...options});
    } catch (error) {
      throw new RequestError(error.message || '네트워크 요청에 실패했습니다.', {uncertainResponse: true});
    }
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      throw new RequestError('서버 응답을 확인할 수 없습니다.', {
        status: response.status,
        uncertainResponse: true,
      });
    }
    if (!response.ok) {
      throw new RequestError(payload?.error || `요청 실패 (${response.status})`, {
        status: response.status,
        payload,
        uncertainResponse: response.status >= 500,
      });
    }
    if (!payload) throw new RequestError('서버 응답을 확인할 수 없습니다.', {uncertainResponse: true});
    return payload;
  }

  function confirmedMissingKey(error) {
    return !error.uncertainResponse && error.status === 404 &&
      error.payload?.code === 'request_key_not_found';
  }

  function postJSON(url, payload) {
    return requestJSON(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(payload),
    });
  }

  function lookupManifest(batchId = null, key = null) {
    const url = batchId ? new URL(manifestUrl(batchId), window.location.href) : new URL(form.dataset.lookupUrl, window.location.href);
    if (key) url.searchParams.set('request_key', key);
    return requestJSON(url);
  }

  function lookupRetry(batchId, slotKey, requestKeyValue) {
    const url = new URL(retryUrl(batchId), window.location.href);
    url.searchParams.set('slot_key', slotKey);
    url.searchParams.set('request_key', requestKeyValue);
    return requestJSON(url);
  }

  const compareText = (a, b) => filenameOrder.compare(a, b) || (a < b ? -1 : a > b ? 1 : 0);
  function compareFilenames(a, b) {
    const matchA = logName.exec(a), matchB = logName.exec(b);
    if (Boolean(matchA) !== Boolean(matchB)) return matchA ? -1 : 1;
    if (matchA && matchB) {
      return compareText(matchA[1], matchB[1]) || compareText(matchA[2], matchB[2]) || compareText(matchA[3], matchB[3]);
    }
    return compareText(a, b);
  }

  function identify(item) {
    const filename = item.file?.name || item.filename;
    const match = /^LOG_(\d+)_(CH\d+)_/.exec(filename);
    item.element.querySelector('[data-filename]').textContent = filename;
    item.element.querySelector('[data-device]').textContent = match ? `${match[1]} / ${match[2]}` : '—';
    item.element.querySelector('[data-size]').textContent = item.file ? `${(item.file.size / 1024).toFixed(1)} KiB` : '—';
  }

  function canEdit(item) {
    return !busy && item.state === 'pending';
  }

  function refresh() {
    const finished = queue.filter(item => ['succeeded', 'failed', 'interrupted'].includes(item.state)).length;
    const succeeded = queue.filter(item => item.state === 'succeeded').length;
    count.textContent = `${queue.length}개 파일 · 최대 ${maxItems}개/배치`;
    progress.max = Math.max(1, queue.length);
    progress.value = finished;
    progress.setAttribute('aria-label', `${finished}/${queue.length} 처리 · 성공 ${succeeded}`);
    submit.disabled = busy || uncertain || (
      pendingAcceptancePayload === null &&
      !queue.some(item => (
        item.file &&
        (
          item.state === 'pending' ||
          (item.state === 'reserved' && item.permitAttemptId)
        )
      ))
    );
    submit.textContent = pendingAcceptancePayload === null
      ? '분석 실행'
      : '기존 접수 다시 확인·전송';
    retryFailed.hidden = !queue.some(retryable);
    retryFailed.disabled = busy || uncertain || !queue.some(retryable);
    input.disabled = busy || uncertain || activeBatchId !== null || pendingAcceptancePayload !== null;
    unit.disabled = busy || uncertain || activeBatchId !== null || pendingAcceptancePayload !== null;
    sortQueue.disabled = busy || uncertain || activeBatchId !== null || pendingAcceptancePayload !== null || queue.length < 2;
    if (reset) reset.disabled = busy || uncertain || pendingAcceptancePayload !== null;
    if (visibilityForm) {
      visibilityForm.querySelectorAll('button').forEach(button => { button.disabled = busy || !displayedBatchId; });
    }
    if (reflectionForm) {
      reflectionForm.querySelectorAll('button[type="submit"]').forEach(button => {
        button.disabled = busy;
      });
    }
    for (const item of queue) {
      control(item.element, 'concentration').disabled = !canEdit(item);
      const cell = item.element.querySelector('[data-status]');
      cell.textContent = `${labels[item.state] || item.state}${item.error ? ` · ${item.error}` : ''}`;
      cell.className = item.state === 'succeeded' ? 'good' : ['failed', 'interrupted', 'uncertain'].includes(item.state) ? 'warn' : 'muted';
      const remove = item.element.querySelector('[data-remove]');
      remove.hidden = !canEdit(item) && !retryable(item);
      remove.disabled = busy;
      remove.textContent = retryable(item) ? '파일 교체' : '제거';
    }
  }

  function addItem(file) {
    const node = template.content.cloneNode(true);
    const row = node.querySelector('tr');
    const item = {
      file,
      filename: file.name,
      element: row,
      slotKey: requestKey('slot'),
      state: 'pending',
      permitAttemptId: null,
      observedAttemptId: null,
      retryPermitted: false,
      retryRequestKey: null,
      error: null,
    };
    identify(item);
    row.querySelector('[data-remove]').addEventListener('click', () => {
      if (retryable(item)) {
        const replacement = document.createElement('input');
        replacement.type = 'file';
        replacement.accept = '.csv,text/csv';
        replacement.addEventListener('change', () => {
          const selected = replacement.files[0];
          if (!selected) return;
          if (selected.size > maxFile) {
            setStatus('파일당 2 MiB까지 지원합니다.');
            return;
          }
          item.file = selected;
          identify(item);
          refresh();
        });
        replacement.click();
        return;
      }
      if (!canEdit(item)) return;
      queue.splice(queue.indexOf(item), 1);
      row.remove();
      refresh();
    });
    table.append(node);
    queue.push(item);
  }

  function addFiles(files) {
    if (busy || uncertain || activeBatchId !== null || pendingAcceptancePayload !== null) return;
    let skipped = 0;
    for (const file of [...files].sort((a, b) => compareFilenames(a.name, b.name))) {
      const duplicate = queue.some(item => item.file.name === file.name && item.file.size === file.size && item.file.lastModified === file.lastModified);
      if (queue.length >= maxItems || file.size > maxFile || !file.name.toLowerCase().endsWith('.csv') || duplicate) {
        skipped += 1;
        continue;
      }
      addItem(file);
    }
    setStatus(skipped ? `추가 완료 · 중복, 용량, 형식 또는 배치 한도로 제외된 파일 ${skipped}개` : '파일을 선택했습니다. 농도와 단위를 확인하세요.');
    refresh();
  }

  function valid(items) {
    if (!items.length) return false;
    unit.setCustomValidity('');
    const normalizedUnit = unit.value.normalize('NFC').trim();
    if (!normalizedUnit) {
      unit.setCustomValidity('농도 단위를 입력하세요.');
    }
    if (!unit.reportValidity()) return false;
    unit.value = normalizedUnit;
    for (const item of items) {
      if (!item.file) {
        setStatus('원본 또는 교체 파일을 선택하세요.');
        return false;
      }
      const concentration = control(item.element, 'concentration');
      if (!concentration.reportValidity()) return false;
    }
    return true;
  }

  function acceptanceMatches(data, payload) {
    const canonical = value => {
      if (Array.isArray(value)) return value.map(canonical);
      if (value && typeof value === 'object') {
        return Object.fromEntries(
          Object.keys(value).sort().map(
            key => [key, canonical(value[key])],
          ),
        );
      }
      return value;
    };
    const expectedNotebook = payload.notebook === null ? null : {
      ...payload.notebook,
      analyte: payload.notebook.analyte.normalize('NFC').trim(),
      record: {
        ...payload.notebook.record,
        notes: payload.notebook.record?.notes ?? '',
      },
    };
    if (
      data?.request_key !== payload.request_key ||
      data?.analyte !== payload.analyte.normalize('NFC').trim() ||
      data?.initial_memo !== payload.memo ||
      JSON.stringify(canonical(data?.initial_notebook)) !==
        JSON.stringify(canonical(expectedNotebook)) ||
      !Array.isArray(data?.slots) ||
      data.slots.length !== payload.slots.length
    ) return false;
    return payload.slots.every((expected, index) => {
      const actual = data.slots[index];
      return (
        actual?.slot_key === expected.slot_key &&
        actual?.filename === expected.filename
          .replaceAll('\\', '/')
          .split('/')
          .pop()
          .normalize('NFC')
          .trim() &&
        actual?.size === expected.size &&
        actual?.sha256 === expected.sha256.toLowerCase() &&
        Number(actual?.concentration) === Number(expected.concentration) &&
        actual?.unit === expected.unit.normalize('NFC').trim()
      );
    });
  }

  function confirmAcceptance(data, payload) {
    if (!acceptanceMatches(data, payload)) {
      throw new RequestError(
        '요청 키 조회 결과가 현재 배치 정의와 일치하지 않습니다. 자동 전송하지 않습니다.',
        {uncertainResponse: true},
      );
    }
    return data;
  }

  async function acceptManifest(payload) {
    try {
      return confirmAcceptance(
        await postJSON(form.dataset.acceptUrl, payload),
        payload,
      );
    } catch (error) {
      if (!error.uncertainResponse) throw error;
    }

    let lookup;
    try {
      lookup = await lookupManifest(null, payload.request_key);
    } catch (error) {
      if (!confirmedMissingKey(error)) {
        throw new RequestError('접수 응답이 유실되었고 요청 키 상태를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
      }
      try {
        return confirmAcceptance(
          await postJSON(form.dataset.acceptUrl, payload),
          payload,
        );
      } catch (retryError) {
        if (!retryError.uncertainResponse) throw retryError;
        try {
          return confirmAcceptance(
            await lookupManifest(null, payload.request_key),
            payload,
          );
        } catch {
          throw new RequestError('재접수 결과를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
        }
      }
    }
    return confirmAcceptance(lookup, payload);
  }

  function reviewChange(batchId, pending) {
    const id = Number(batchId);
    if (Number.isSafeInteger(id) && id > 0) {
      document.dispatchEvent(new CustomEvent('indexcal:review-change', {detail: {batchId: id, pending}}));
    }
  }

  function renderBackfillRows(rows) {
    if (!backfillRows || !Array.isArray(rows)) return;
    const fragment = document.createDocumentFragment();
    for (const result of rows) {
      const row = document.createElement('tr');
      row.dataset.itemId = result.item_id == null ? '' : String(result.item_id);
      for (const value of [
        result.filename || '이름 없음',
        labels[result.status] || result.status || '상태 없음',
      ]) {
        const cell = document.createElement('td');
        cell.textContent = value;
        row.appendChild(cell);
      }
      for (const [href, label] of [
        [result.detail_url, '상세'],
        [result.raw_url, '원본 CSV'],
      ]) {
        const cell = document.createElement('td');
        if (typeof href === 'string' && href) {
          const link = document.createElement('a');
          link.href = href;
          link.textContent = label;
          cell.appendChild(link);
        } else {
          cell.textContent = '—';
        }
        row.appendChild(cell);
      }
      fragment.appendChild(row);
    }
    if (!fragment.childNodes.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = 4;
      cell.textContent = '표시할 당시 분석 이력이 없습니다.';
      row.appendChild(cell);
      fragment.appendChild(row);
    }
    backfillRows.replaceChildren(fragment);
  }

  function updateBatch(data) {
    activeBatchId = displayedBatchId = Number(data.batch_id);
    window.IndexCalNotebook?.lockUpload();
    if (data.url) history.replaceState(null, '', data.url);
    const label = document.querySelector('#batch-label');
    if (label) {
      label.dataset.contractBase = `배치 #${data.batch_id}`;
      label.dataset.contractLabel = '';
      label.textContent = label.dataset.contractBase;
    }
    const historySelect = document.querySelector('#batch-history');
    if (historySelect && data.url) {
      let option = [...historySelect.options].find(value => value.value === String(data.batch_id));
      if (!option) {
        option = document.createElement('option');
        option.value = String(data.batch_id);
        option.dataset.url = data.url;
        option.textContent = `배치 #${data.batch_id} · ${data.display_time}`;
        historySelect.prepend(option);
      }
      historySelect.value = String(data.batch_id);
    }
    if (visibilityForm) {
      visibilityForm.action = visibilityForm.dataset.urlTemplate.replace(/\/0\//, `/${data.batch_id}/`);
      if (visibilityToggle) {
        visibilityToggle.value = 'hidden';
        visibilityToggle.textContent = '배치 숨기기';
      }
      const visibilityStatus = document.querySelector('#batch-visibility-status');
      if (visibilityStatus) {
        visibilityStatus.textContent = '공개';
        visibilityStatus.classList.remove('warn');
      }
      const visibilityPanel = document.querySelector('#batch-visibility-panel');
      if (visibilityPanel) visibilityPanel.hidden = false;
    }
    const reflectionPanel = document.querySelector('#batch-reflection');
    const reflectionForm = reflectionPanel?.querySelector('form');
    if (reflectionForm) {
      reflectionForm.action = endpoint(reflectionForm.dataset.urlTemplate, data.batch_id);
      reflectionForm.querySelector('[name="version"]').value = '0';
      reflectionForm.querySelector('[name="text"]').value = '';
      reflectionPanel.hidden = false;
    }
    const dashboard = document.querySelector('#dashboard');
    if (dashboard?.hasAttribute('data-analysis-batch-id')) {
      dashboard.dataset.analysisBatchId = String(data.batch_id);
      const exportUrl = new URL(dashboard.dataset.exportUrl, location.href);
      exportUrl.searchParams.set('analysis_batch_id', data.batch_id);
      dashboard.dataset.exportUrl = exportUrl.toString();
      dashboard.querySelectorAll('button[data-analysis-export]').forEach(control => {
        control.hidden = false;
      });
    }
    document.querySelectorAll('[data-batch-export]').forEach(link => {
      const href = new URL(link.getAttribute('href'), location.href);
      href.searchParams.delete('company_id');
      href.searchParams.delete('batch_id');
      href.searchParams.set('analysis_batch_id', data.batch_id);
      href.searchParams.set('view', window.IndexCalDashboard.resultView());
      link.href = href.toString();
      link.hidden = true;
    });
    window.IndexCalNotebook?.reloadBatch(data.batch_id);
  }

  function applyManifest(data, {bindInitialPermits = false} = {}) {
    const slots = new Map(data.slots.map(slot => [slot.slot_key, slot]));
    for (const item of queue) {
      const slot = slots.get(item.slotKey);
      if (!slot) continue;
      item.filename = slot.filename;
      item.observedAttemptId = slot.current_attempt_id;
      if (bindInitialPermits) {
        item.permitAttemptId = (
          slot.attempt_generation === 1 &&
          slot.attempt_request_key === null
        ) ? slot.current_attempt_id : null;
        if (item.permitAttemptId === null) {
          item.error = '접수 뒤 현재 시도가 변경되어 자동 전송에서 제외했습니다.';
        }
      } else if (
        item.permitAttemptId !== null &&
        item.permitAttemptId !== slot.current_attempt_id
      ) {
        item.permitAttemptId = null;
        item.error = '현재 시도가 변경되어 자동 전송에서 제외했습니다.';
      }
      item.state = slot.status;
      item.retryPermitted = Boolean(slot.retry_permitted);
      item.error ||= slot.error || null;
    }
    if (Array.isArray(data.rows) && window.IndexCalDashboard?.replaceRows) {
      window.IndexCalDashboard.replaceRows(data.rows);
      labelStoredAnalysisView();
      labelBatchContracts(document.querySelector('#result-rows'));
    }
    renderBackfillRows(data.rows);
  }

  async function fillItem(item, batchId) {
    const expectedAttemptId = item.permitAttemptId;
    if (!expectedAttemptId) {
      throw new RequestError(
        '조회에서 관찰한 시도에는 파일 전송 권한이 없습니다.',
        {uncertainResponse: true},
      );
    }
    const payload = new FormData();
    payload.set('csrf_token', csrf);
    payload.set('slot_key', item.slotKey);
    payload.set('attempt_id', String(expectedAttemptId));
    payload.set('file', item.file, item.file.name);
    item.state = 'running';
    item.error = null;
    refresh();
    try {
      const data = await requestJSON(fillUrl(batchId), {method: 'POST', body: payload});
      applyManifest(data);
      const result = data.slots.find(slot => slot.slot_key === item.slotKey);
      if (result && result.current_attempt_id === expectedAttemptId) {
        item.state = result.status;
        item.retryPermitted = Boolean(result.retry_permitted);
      }
      clearRetryCommand(batchId, item.slotKey);
      item.retryRequestKey = null;
      return data;
    } catch (error) {
      if (error.payload?.manifest) {
        applyManifest(error.payload.manifest);
        const current = error.payload.manifest.slots.find(slot => slot.slot_key === item.slotKey);
        if (current && current.status !== 'reserved') {
          clearRetryCommand(batchId, item.slotKey);
          item.retryRequestKey = null;
          return error.payload.manifest;
        }
      }
      if (!error.uncertainResponse) throw error;
      let state;
      try {
        state = await lookupManifest(batchId);
      } catch {
        throw new RequestError('파일 수신 응답이 유실되었고 슬롯 상태를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
      }
      applyManifest(state);
      const slot = state.slots.find(value => value.slot_key === item.slotKey);
      if (!slot || slot.current_attempt_id !== expectedAttemptId) {
        throw new RequestError('파일 수신 중 현재 시도가 변경되었습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
      }
      if (slot.status !== 'reserved') {
        clearRetryCommand(batchId, item.slotKey);
        item.retryRequestKey = null;
        return state;
      }
      if (!slot.fill_permitted) {
        throw new RequestError(
          '예약 수신 기한이 만료되어 자동 재전송하지 않습니다.',
          {uncertainResponse: true},
        );
      }
      try {
        const data = await requestJSON(fillUrl(batchId), {method: 'POST', body: payload});
        applyManifest(data);
        return data;
      } catch (retryError) {
        if (!retryError.uncertainResponse) throw retryError;
        const finalState = await lookupManifest(batchId);
        applyManifest(finalState);
        const finalSlot = finalState.slots.find(value => value.slot_key === item.slotKey);
        if (
          !finalSlot ||
          finalSlot.current_attempt_id !== expectedAttemptId ||
          finalSlot.status === 'reserved'
        ) {
          throw new RequestError('파일 수신 결과를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
        }
        clearRetryCommand(batchId, item.slotKey);
        item.retryRequestKey = null;
        return finalState;
      }
    }
  }

  async function reserveRetry(item, batchId) {
    const expectedAttemptId = item.permitAttemptId;
    if (!expectedAttemptId || !item.retryPermitted) {
      throw new RequestError('현재 실패/중단 시도에는 재시도 권한이 없습니다.');
    }
    item.retryRequestKey ||= requestKey('retry');
    const command = {
      batchId,
      slotKey: item.slotKey,
      requestKey: item.retryRequestKey,
      expectedAttemptId,
    };
    saveRetryCommand(command);
    const payload = {
      slot_key: item.slotKey,
      request_key: item.retryRequestKey,
      expected_attempt_id: expectedAttemptId,
    };
    let result;
    try {
      result = await postJSON(retryUrl(batchId), payload);
    } catch (error) {
      if (!error.uncertainResponse) throw error;
      try {
        result = await lookupRetry(
          batchId, item.slotKey, item.retryRequestKey
        );
      } catch (lookupError) {
        if (!confirmedMissingKey(lookupError)) {
          throw new RequestError('재시도 예약 응답이 유실되었고 요청 키 상태를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
        }
        let state;
        try {
          state = await lookupManifest(batchId);
        } catch {
          throw new RequestError('재시도 예약 응답이 유실되었고 슬롯 상태를 확인할 수 없습니다. 자동 재전송하지 않습니다.', {uncertainResponse: true});
        }
        const slot = state.slots.find(value => value.slot_key === item.slotKey);
        if (
          !slot ||
          slot.current_attempt_id !== expectedAttemptId ||
          !slot.retry_permitted
        ) {
          throw new RequestError('재시도 미수락을 증명할 수 없어 자동 재전송하지 않습니다.', {uncertainResponse: true});
        }
        try {
          result = await postJSON(retryUrl(batchId), payload);
        } catch (retryError) {
          if (!retryError.uncertainResponse) throw retryError;
          try {
            result = await lookupRetry(
              batchId, item.slotKey, item.retryRequestKey
            );
          } catch {
            throw new RequestError(
              '재시도 예약 결과를 확인할 수 없어 자동 재전송하지 않습니다.',
              {uncertainResponse: true},
            );
          }
        }
      }
    }
    if (
      result.request_key !== item.retryRequestKey ||
      result.previous_attempt_id !== expectedAttemptId ||
      !result.is_current ||
      !result.fill_permitted
    ) {
      item.permitAttemptId = null;
      throw new RequestError(
        '재시도 키에 결합된 현재 예약을 확인할 수 없어 파일을 전송하지 않습니다.',
        {uncertainResponse: true},
      );
    }
    item.permitAttemptId = result.attempt_id;
    item.observedAttemptId = result.attempt_id;
    item.state = result.status;
    item.retryPermitted = Boolean(result.retry_permitted);
    item.error = null;
    return result;
  }

  function hasNotebookSelection(notebook) {
    if (notebook.profile_id !== null) return true;
    const record = notebook.record || {};
    if (
      [
        'sample', 'sample_type', 'sample_id', 'sample_lot',
        'detector', 'program',
      ].some(key => typeof record[key] === 'string' && record[key] !== '')
    ) return true;
    if (record.detector_concentration !== null) return true;
    if (
      typeof record.detector_unit === 'string' &&
      record.detector_unit !== 'µg/mL'
    ) return true;
    if (Array.isArray(record.steps) && record.steps.length) return true;
    return Array.isArray(record.wells) && record.wells.some(well => (
      ['content', 'unit', 'notes'].some(
        key => typeof well[key] === 'string' && well[key] !== '',
      ) ||
      well.volume !== null ||
      well.mix_speed !== null ||
      well.mix_count !== null
    ));
  }

  async function mapWithConcurrency(values, limit, operation) {
    const results = new Array(values.length);
    let next = 0;
    async function worker() {
      while (next < values.length) {
        const index = next;
        next += 1;
        results[index] = await operation(values[index], index);
      }
    }
    await Promise.all(
      Array.from(
        {length: Math.min(limit, values.length)},
        () => worker(),
      ),
    );
    return results;
  }

  async function resumePendingAcceptance() {
    const payload = pendingAcceptancePayload;
    if (busy || uncertain || payload === null) return;
    busy = true;
    refresh();
    setStatus('저장된 요청 키를 다시 조회하는 중입니다.');
    try {
      let accepted;
      try {
        accepted = confirmAcceptance(
          await lookupManifest(null, payload.request_key),
          payload,
        );
      } catch (error) {
        if (!confirmedMissingKey(error)) {
          throw new RequestError(
            '기존 접수 상태를 확인할 수 없어 재전송하지 않습니다.',
            {uncertainResponse: true},
          );
        }
        setStatus('같은 정의와 요청 키로 접수를 다시 전송하는 중입니다.');
        accepted = await acceptManifest(payload);
      }
      removeStorage(acceptanceStorageKey);
      pendingAcceptancePayload = null;
      manifestRequestKey = payload.request_key;
      uncertain = false;
      window.location.replace(accepted.url);
    } catch (error) {
      uncertain = true;
      setStatus(`${error.message} 저장된 정의와 요청 키를 유지합니다.`);
    } finally {
      busy = false;
      refresh();
    }
  }

  async function runNewBatch() {
    if (pendingAcceptancePayload !== null) {
      await resumePendingAcceptance();
      return;
    }
    if (busy || uncertain || !valid(queue)) return;
    busy = true;
    let reviewBatchId = null;
    refresh();
    try {
      if (activeBatchId === null) {
        const {memo, notebook} = await window.IndexCalNotebook.serializeUpload();
        if (!notebook?.analyte) throw new Error('분석 대상을 선택하거나 입력하세요.');
        manifestRequestKey ||= requestKey('manifest');
        setStatus('파일 해시와 전체 메타데이터를 확인하는 중입니다.');
        const slots = await mapWithConcurrency(queue, 2, async item => ({
          slot_key: item.slotKey,
          filename: item.file.name,
          size: item.file.size,
          sha256: await sha256(item.file),
          concentration: control(item.element, 'concentration').value,
          unit: unit.value,
        }));
        const payload = {
          request_key: manifestRequestKey,
          analyte: notebook.analyte.normalize('NFC').trim(),
          memo,
          notebook: hasNotebookSelection(notebook) ? {
            ...notebook,
            analyte: notebook.analyte.normalize('NFC').trim(),
          } : null,
          slots,
        };
        if (!writeStorage(acceptanceStorageKey, {payload})) {
          throw new Error('접수 키를 브라우저에 보존할 수 없어 요청하지 않았습니다.');
        }
        window.IndexCalNotebook?.setCreatingBatch(true);
        let accepted;
        try {
          accepted = await acceptManifest(payload);
        } catch (error) {
          if (!error.uncertainResponse) {
            removeStorage(acceptanceStorageKey);
            manifestRequestKey = null;
          }
          throw error;
        } finally {
          window.IndexCalNotebook?.setCreatingBatch(false);
        }
        updateBatch(accepted);
        applyManifest(accepted, {bindInitialPermits: true});
        removeStorage(acceptanceStorageKey);
      }
      const writingBatchId = activeBatchId;
      reviewBatchId = writingBatchId;
      reviewChange(reviewBatchId, true);
      const reserved = queue.filter(
        item => item.state === 'reserved' && item.permitAttemptId,
      );
      for (const [index, item] of reserved.entries()) {
        setStatus(`${index + 1} / ${reserved.length} 예약 파일 분석 중`);
        await fillItem(item, writingBatchId);
      }
      const succeeded = queue.filter(item => item.state === 'succeeded').length;
      const failed = queue.filter(retryable).length;
      setStatus(`분석 완료 · 성공 ${succeeded}개 · 실패/중단 ${failed}개`);
    } catch (error) {
      if (error.uncertainResponse) uncertain = true;
      setStatus(`${error.message}${error.uncertainResponse ? ' 페이지를 다시 열어 현재 상태를 확인하세요.' : ''}`);
    } finally {
      if (reviewBatchId) reviewChange(reviewBatchId, false);
      busy = false;
      refresh();
    }
  }

  async function retryQueueItems() {
    if (busy || uncertain || !activeBatchId) return;
    const batchId = activeBatchId;
    const items = queue.filter(retryable);
    if (!valid(items)) return;
    busy = true;
    reviewChange(batchId, true);
    refresh();
    try {
      for (const item of items) {
        await reserveRetry(item, batchId);
        await fillItem(item, batchId);
      }
      setStatus('실패/중단 슬롯 재시도를 완료했습니다.');
    } catch (error) {
      if (error.uncertainResponse) uncertain = true;
      setStatus(error.message);
    } finally {
      reviewChange(batchId, false);
      busy = false;
      refresh();
    }
  }

  async function runManifestRow(row, retry) {
    if (busy || uncertain) return;
    const batchId = Number(activeBatchId);
    if (!batchId) return;
    const file = row.querySelector('[data-slot-file]')?.files[0];
    const message = row.querySelector('[data-slot-message]');
    if (!file) {
      message.textContent = '원 파일 또는 교체 파일을 선택하세요.';
      return;
    }
    if (file.size > maxFile) {
      message.textContent = '파일당 2 MiB까지 지원합니다.';
      return;
    }
    const observedAttemptId = Number(row.dataset.attemptId);
    const generation = Number(row.dataset.attemptGeneration);
    const confirmedPermitId = Number(row.dataset.permitAttemptId) || null;
    const confirmedPermitKey = row.dataset.permitRequestKey || null;
    const observedRequestKey = row.dataset.attemptRequestKey || null;
    if (
      !retry &&
      generation > 1 &&
      (
        confirmedPermitId !== observedAttemptId ||
        confirmedPermitKey === null ||
        confirmedPermitKey !== observedRequestKey
      )
    ) {
      message.textContent = '이 재시도 키에 결합된 예약인지 확인되지 않아 전송하지 않습니다.';
      return;
    }
    const item = {
      file,
      filename: file.name,
      slotKey: row.dataset.slotKey,
      permitAttemptId: retry ? observedAttemptId : (
        generation === 1 ? observedAttemptId : confirmedPermitId
      ),
      observedAttemptId,
      retryPermitted: row.dataset.retryPermitted === 'true',
      retryRequestKey: row.dataset.retryRequestKey || null,
      state: row.dataset.slotStatus,
      error: null,
    };
    busy = true;
    refresh();
    row.querySelectorAll('button,input').forEach(element => { element.disabled = true; });
    message.textContent = retry ? '재시도 예약 중' : '예약 파일 분석 중';
    try {
      if (retry) {
        const reserved = await reserveRetry(item, batchId);
        row.dataset.retryRequestKey = item.retryRequestKey;
        row.dataset.localPermit = 'true';
        row.dataset.attemptId = String(reserved.attempt_id);
        row.dataset.attemptRequestKey = reserved.request_key;
        row.dataset.permitAttemptId = String(reserved.attempt_id);
        row.dataset.permitRequestKey = reserved.request_key;
      }
      const result = await fillItem(item, batchId);
      const slot = result.slots?.find(value => value.slot_key === item.slotKey);
      if (slot) {
        const samePermittedAttempt = (
          slot.current_attempt_id === item.permitAttemptId
        );
        row.dataset.slotStatus = slot.status;
        row.dataset.attemptId = String(slot.current_attempt_id);
        row.dataset.attemptGeneration = String(slot.attempt_generation);
        row.dataset.attemptRequestKey = slot.attempt_request_key || '';
        row.dataset.fillPermitted = String(slot.fill_permitted);
        row.dataset.retryPermitted = String(slot.retry_permitted);
        row.querySelector('[data-manifest-status]').textContent = slot.status;
        if (!samePermittedAttempt || !slot.fill_permitted) {
          row.dataset.localPermit = 'false';
          row.dataset.permitAttemptId = '';
          row.dataset.permitRequestKey = '';
          row.dataset.retryRequestKey = '';
          clearRetryCommand(batchId, item.slotKey);
          if (!samePermittedAttempt) {
            message.textContent = '현재 시도가 바뀌어 관찰 상태만 갱신했으며 새 시도에는 파일을 전송하지 않습니다.';
          }
        }
      }
      if (!slot || slot.current_attempt_id === item.permitAttemptId) {
        message.textContent = '현재 상태를 저장했습니다. 추가 복구가 필요하면 페이지를 새로고침하세요.';
      }
    } catch (error) {
      if (error.uncertainResponse) uncertain = true;
      row.dataset.retryRequestKey = item.retryRequestKey || row.dataset.retryRequestKey || '';
      message.textContent = error.message;
    } finally {
      busy = false;
      refresh();
      row.querySelectorAll('button,input').forEach(element => {
        if (element.matches('[data-fill-reserved]')) {
          element.disabled = uncertain || row.dataset.fillPermitted !== 'true';
        } else if (element.matches('[data-fill-retry]')) {
          element.disabled = (
            uncertain ||
            row.dataset.fillPermitted !== 'true' ||
            Number(row.dataset.permitAttemptId) !== Number(row.dataset.attemptId) ||
            !row.dataset.permitRequestKey ||
            row.dataset.permitRequestKey !== row.dataset.attemptRequestKey
          );
        } else if (element.matches('[data-retry-slot]')) {
          element.disabled = uncertain || row.dataset.retryPermitted !== 'true';
        } else {
          element.disabled = uncertain || (
            row.dataset.fillPermitted !== 'true' &&
            row.dataset.retryPermitted !== 'true'
          );
        }
      });
    }
  }

  function enableConfirmedRetryRow(row, result, command) {
    if (
      result.request_key !== command.requestKey ||
      result.previous_attempt_id !== command.expectedAttemptId ||
      !result.is_current ||
      !result.fill_permitted
    ) return false;
    row.dataset.attemptId = String(result.attempt_id);
    row.dataset.attemptGeneration = String(result.generation);
    row.dataset.attemptRequestKey = result.request_key;
    row.dataset.previousAttemptId = String(result.previous_attempt_id);
    row.dataset.slotStatus = result.status;
    row.dataset.fillPermitted = 'true';
    row.dataset.retryPermitted = String(result.retry_permitted);
    row.dataset.retryRequestKey = command.requestKey;
    row.dataset.permitAttemptId = String(result.attempt_id);
    row.dataset.permitRequestKey = command.requestKey;
    row.dataset.localPermit = 'true';
    const button = row.querySelector('[data-fill-retry]');
    if (button) button.disabled = false;
    const file = row.querySelector('[data-slot-file]');
    if (file) file.disabled = false;
    const message = row.querySelector('[data-slot-message]');
    if (message) message.textContent = '이 브라우저의 재시도 키와 현재 예약이 일치합니다.';
    return true;
  }

  async function reconcileRetryRows() {
    if (!activeBatchId) return;
    const commands = retryCommands();
    for (const row of document.querySelectorAll('[data-manifest-slot]')) {
      const id = retryCommandId(activeBatchId, row.dataset.slotKey);
      const command = commands[id];
      if (!command) continue;
      row.querySelectorAll('button,input').forEach(
        element => { element.disabled = true; },
      );
      try {
        let result;
        try {
          result = await lookupRetry(
            activeBatchId, command.slotKey, command.requestKey
          );
        } catch (error) {
          if (!confirmedMissingKey(error)) throw error;
          const state = await lookupManifest(activeBatchId);
          const slot = state.slots.find(
            value => value.slot_key === command.slotKey
          );
          if (
            !slot ||
            slot.current_attempt_id !== command.expectedAttemptId ||
            !slot.retry_permitted
          ) {
            throw new RequestError(
              '재시도 미수락을 증명할 수 없어 자동 재전송하지 않습니다.',
              {uncertainResponse: true},
            );
          }
          const item = {
            slotKey: command.slotKey,
            permitAttemptId: command.expectedAttemptId,
            observedAttemptId: command.expectedAttemptId,
            retryPermitted: true,
            retryRequestKey: command.requestKey,
            state: slot.status,
            error: null,
          };
          result = await reserveRetry(item, activeBatchId);
        }
        if (!enableConfirmedRetryRow(row, result, command)) {
          clearRetryCommand(activeBatchId, command.slotKey);
          row.dataset.localPermit = 'false';
          row.dataset.permitAttemptId = '';
          row.dataset.permitRequestKey = '';
          row.dataset.retryRequestKey = '';
          row.querySelector('[data-slot-message]').textContent =
            '재시도 예약이 더 이상 현재 시도가 아니므로 자동 전송하지 않습니다.';
        }
      } catch (error) {
        row.querySelector('[data-slot-message]').textContent = error.message;
      }
    }
  }

  async function reconcilePendingAcceptance() {
    const pending = readStorage(acceptanceStorageKey, null);
    const payload = pending?.payload;
    if (!payload?.request_key) return;
    pendingAcceptancePayload = payload;
    manifestRequestKey = payload.request_key;
    uncertain = true;
    refresh();
    setStatus('이전 접수 키의 확정 결과를 확인하는 중입니다.');
    try {
      const accepted = confirmAcceptance(
        await lookupManifest(null, payload.request_key),
        payload,
      );
      removeStorage(acceptanceStorageKey);
      pendingAcceptancePayload = null;
      uncertain = false;
      if (activeBatchId === Number(accepted.batch_id)) {
        setStatus('이전 접수의 확정 결과를 확인했습니다.');
        return;
      }
      window.location.replace(accepted.url);
    } catch (error) {
      if (confirmedMissingKey(error)) {
        uncertain = false;
        setStatus('이전 접수는 아직 확인되지 않았습니다. 같은 정의와 요청 키만 다시 확인·전송할 수 있습니다.');
      } else {
        setStatus('이전 접수 상태를 확인할 수 없습니다. 새 요청을 전송하지 않습니다.');
      }
    } finally {
      refresh();
    }
  }

  input.addEventListener('change', () => {
    addFiles(input.files);
    input.value = '';
  });
  unit.addEventListener('input', () => unit.setCustomValidity(''));
  drop.addEventListener('dragover', event => event.preventDefault());
  drop.addEventListener('drop', event => {
    event.preventDefault();
    addFiles(event.dataTransfer.files);
  });
  sortQueue.addEventListener('click', () => {
    if (busy || uncertain || activeBatchId !== null) return;
    queue.sort((a, b) => compareFilenames(a.file.name, b.file.name));
    for (const item of queue) table.append(item.element);
    setStatus('전체 대기열을 기기 번호 → 채널 → 파일 시각 순으로 정렬했습니다. 입력값은 그대로 유지됩니다.');
    refresh();
  });
  form.addEventListener('submit', event => {
    event.preventDefault();
    runNewBatch();
  });
  retryFailed.addEventListener('click', retryQueueItems);
  document.querySelectorAll('[data-manifest-slot]').forEach(row => {
    row.querySelector('[data-fill-reserved]')?.addEventListener('click', () => runManifestRow(row, false));
    row.querySelector('[data-fill-retry]')?.addEventListener('click', () => runManifestRow(row, false));
    row.querySelector('[data-retry-slot]')?.addEventListener('click', () => runManifestRow(row, true));
  });
  visibilityForm?.addEventListener('submit', event => {
    if (busy || !displayedBatchId) {
      event.preventDefault();
      return;
    }
    if (event.submitter?.value === 'deleted' && !window.confirm('이 배치를 작업 이력에서 삭제할까요? 모든 조회 및 내보내기에서 제거되며 웹에서는 되돌릴 수 없습니다. 원본은 관리자 백업용으로 보존됩니다.')) event.preventDefault();
  });
  reflectionForm?.addEventListener('submit', event => {
    if (!busy) return;
    event.preventDefault();
    setStatus('파일 전송이 끝난 뒤 고찰을 저장하세요.');
  });
  reset?.addEventListener('click', () => {
    if (busy || uncertain) return;
    window.location.assign(reset.dataset.newUrl);
  });

  refresh();
  reconcilePendingAcceptance().then(() => reconcileRetryRows());
  form.dataset.ready = 'true';
})();
