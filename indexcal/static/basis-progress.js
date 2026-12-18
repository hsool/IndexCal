(() => {
  'use strict';

  const root = document.querySelector('[data-basis-progress-root]');
  if (!root) return;

  const elements = {
    trigger: root.querySelector('[data-basis-progress]'),
    summary: root.querySelector('[data-basis-progress-summary]'),
    panel: root.querySelector('[data-basis-progress-panel]'),
    scope: root.querySelector('[data-basis-progress-scope]'),
    status: root.querySelector('[data-basis-progress-status]'),
    announcement: root.querySelector('[data-basis-progress-announcement]'),
    details: root.querySelector('[data-basis-progress-details]'),
    counts: root.querySelector('[data-basis-progress-counts]'),
    failures: root.querySelector('[data-basis-progress-failures]'),
    failureList: root.querySelector('[data-basis-progress-failure-list]'),
    cutover: root.querySelector('[data-basis-progress-cutover]'),
    lastSuccess: root.querySelector('[data-basis-progress-last-success]'),
    lastChange: root.querySelector('[data-basis-progress-last-change]'),
    refreshNotice: root.querySelector('[data-basis-progress-refresh-notice]'),
    refreshMessage: root.querySelector('[data-basis-progress-refresh-message]'),
    refresh: root.querySelector('[data-basis-progress-refresh]'),
  };
  if (Object.values(elements).some(element => !element)) return;

  const POLL_INTERVAL_MS = 3000;
  const REQUEST_TIMEOUT_MS = 5000;
  const companyId = parsePositiveInteger(root.dataset.companyId);
  const renderedBasisId = parsePositiveInteger(root.dataset.renderedBasisId);
  const renderedComparisonReady = parseBoolean(root.dataset.renderedComparisonReady);
  const initialSummary = elements.summary.textContent.trim();
  const initialState = root.dataset.initialState || 'unknown';
  const operatorMenu = document.querySelector('[data-operator-menu]');

  let generation = 0;
  let requestController = null;
  let pollTimer = null;
  let activeScope = null;
  let previousSignature = null;
  let lastSuccessfulLookup = null;
  let lastObservedChange = null;
  let lastAnnouncementKey = null;

  elements.summary.textContent = initialSummary;
  elements.refresh.href = window.location.href;

  function parsePositiveInteger(value) {
    if (value === undefined || value === null || value === '') return null;
    const parsed = Number(value);
    return Number.isSafeInteger(parsed) && parsed > 0 ? parsed : null;
  }

  function parseBoolean(value) {
    if (value === 'true') return true;
    if (value === 'false') return false;
    return null;
  }

  function isCount(value) {
    return Number.isSafeInteger(value) && value >= 0;
  }

  function isNullableCount(value) {
    return value === null || isCount(value);
  }

  function validatePayload(payload) {
    if (!payload || typeof payload !== 'object' || Array.isArray(payload)) return null;
    if (payload.company_id !== companyId) return null;
    if (!Number.isSafeInteger(payload.confirmed_basis_id) || payload.confirmed_basis_id <= 0) return null;
    if (typeof payload.comparison_ready !== 'boolean') return null;
    if (!['public', 'editable'].includes(payload.scope)) return null;
    if (![null, 'initial', 'candidate'].includes(payload.kind)) return null;
    if (payload.target_basis_id !== null &&
        (!Number.isSafeInteger(payload.target_basis_id) || payload.target_basis_id <= 0)) return null;
    if (!['idle', 'enumerating', 'calculating', 'finalizing'].includes(payload.phase)) return null;
    if (!['discovered', 'total', 'completed', 'remaining', 'failed', 'retrying']
      .every(key => isNullableCount(payload[key]))) return null;
    if (!Array.isArray(payload.failure_counts) || !payload.failure_counts.every(item => (
      item &&
      typeof item === 'object' &&
      !Array.isArray(item) &&
      typeof item.code === 'string' &&
      item.code.length > 0 &&
      typeof item.label === 'string' &&
      item.label.length > 0 &&
      isCount(item.count)
    ))) return null;
    if (payload.cutover_at !== null && typeof payload.cutover_at !== 'string') return null;
    return payload;
  }

  function endpointURL() {
    const url = new URL(root.dataset.progressUrl || '', window.location.href);
    if (!root.dataset.progressUrl || url.origin !== window.location.origin) {
      throw new Error('invalid progress endpoint');
    }
    return url.toString();
  }

  function formatTimestamp(value) {
    const date = value instanceof Date ? value : new Date(value);
    if (Number.isNaN(date.getTime())) return String(value);
    return new Intl.DateTimeFormat('ko-KR', {
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    }).format(date);
  }

  function stateSignature(data) {
    const failureCounts = data.failure_counts
      .map(item => [item.code, item.label, item.count])
      .sort((left, right) => left[0].localeCompare(right[0]));
    return JSON.stringify({
      confirmed_basis_id: data.confirmed_basis_id,
      comparison_ready: data.comparison_ready,
      kind: data.kind,
      target_basis_id: data.target_basis_id,
      phase: data.phase,
      discovered: data.discovered,
      total: data.total,
      completed: data.completed,
      remaining: data.remaining,
      failed: data.failed,
      retrying: data.retrying,
      failure_counts: failureCounts,
      cutover_at: data.cutover_at,
    });
  }

  function cancelPolling() {
    generation += 1;
    if (pollTimer !== null) window.clearTimeout(pollTimer);
    pollTimer = null;
    if (requestController) requestController.abort();
    requestController = null;
    elements.panel.setAttribute('aria-busy', 'false');
  }

  function resetTracking() {
    activeScope = null;
    previousSignature = null;
    lastSuccessfulLookup = null;
    lastObservedChange = null;
    lastAnnouncementKey = null;
  }

  function clearProgressDetails() {
    elements.details.hidden = true;
    elements.counts.hidden = true;
    elements.counts.textContent = '';
    elements.failures.hidden = true;
    elements.failureList.replaceChildren();
    elements.cutover.hidden = true;
    elements.cutover.textContent = '';
  }

  function resetView(message = '열면 최신 상태를 확인합니다.') {
    root.dataset.state = initialState;
    elements.summary.textContent = initialSummary;
    elements.scope.textContent = '';
    elements.status.textContent = message;
    clearProgressDetails();
    elements.lastSuccess.textContent = '마지막 정상 조회: 없음';
    elements.lastChange.textContent = '';
    elements.lastChange.hidden = true;
    elements.announcement.textContent = '';
    elements.refreshNotice.hidden = true;
    elements.refreshMessage.textContent = '';
  }

  function summaryFor(data) {
    if (data.kind === 'initial' || !data.comparison_ready) return '기존 결과 준비 중';
    if (data.kind === 'candidate') return '새 기준으로 계산 중';
    return '계산 상태';
  }

  function statusFor(data) {
    if (data.phase === 'enumerating') {
      const label = data.kind === 'candidate'
        ? '새 기준 적용 대상 이력 확인 중입니다.'
        : '기존 결과 이력 확인 중입니다.';
      return data.discovered === null ? label : `${label} · ${data.discovered}건 찾음`;
    }
    if (data.phase === 'calculating') {
      return data.kind === 'candidate'
        ? '새 기준으로 계산하고 있습니다.'
        : '기존 결과를 계산하고 있습니다.';
    }
    if (data.phase === 'finalizing') {
      return '비교 결과 반영 대기 중입니다.';
    }
    return '진행 중인 기준 재계산이 없습니다.';
  }

  function renderCounts(data) {
    if (data.phase === 'enumerating' && data.discovered !== null) {
      elements.counts.textContent = '전체·완료·잔여 건수는 이력 확인 뒤 표시됩니다.';
      elements.counts.hidden = false;
      return true;
    }
    if (data.phase !== 'idle' && data.total !== null) {
      const parts = [
        `전체 ${data.total}건`,
        `완료 ${data.completed}건`,
        `남음 ${data.remaining}건`,
        `처리 불가 ${data.failed}건`,
      ];
      if (data.retrying !== null) parts.push(`재시도 ${data.retrying}건`);
      elements.counts.textContent = parts.join(' · ');
      elements.counts.hidden = false;
      return true;
    }
    elements.counts.textContent = '';
    elements.counts.hidden = true;
    return false;
  }

  function renderFailures(data) {
    elements.failureList.replaceChildren();
    if (data.failure_counts.length === 0) {
      elements.failures.hidden = true;
      return false;
    }
    for (const failure of data.failure_counts) {
      const item = document.createElement('li');
      item.textContent = `${failure.label} (${failure.code}) · ${failure.count}건`;
      elements.failureList.append(item);
    }
    elements.failures.hidden = false;
    return true;
  }

  function renderCutover(data) {
    if (!data.cutover_at) {
      elements.cutover.textContent = '';
      elements.cutover.hidden = true;
      return false;
    }
    elements.cutover.textContent = `실제 전환 시각: ${formatTimestamp(data.cutover_at)}`;
    elements.cutover.hidden = false;
    return true;
  }

  function renderRefreshNotice(data) {
    const comparable = renderedBasisId !== null && renderedComparisonReady !== null;
    const changed = comparable && (
      renderedBasisId !== data.confirmed_basis_id ||
      renderedComparisonReady !== data.comparison_ready
    );
    if (!changed) {
      elements.refreshNotice.hidden = true;
      elements.refreshMessage.textContent = '';
      return false;
    }
    const renderedReady = renderedComparisonReady ? '비교 준비 완료' : '비교 준비 전';
    const currentReady = data.comparison_ready ? '비교 준비 완료' : '비교 준비 전';
    elements.refreshMessage.textContent =
      `결과가 갱신되었습니다. 이 페이지는 확정 판본 #${renderedBasisId} · ${renderedReady} 기준이며 ` +
      `현재 상태는 확정 판본 #${data.confirmed_basis_id} · ${currentReady}입니다.`;
    elements.refreshNotice.hidden = false;
    return true;
  }

  function announce(key, message) {
    if (lastAnnouncementKey === key) return;
    lastAnnouncementKey = key;
    elements.announcement.textContent = message;
  }

  function progressAnnouncement(data, refreshRequired) {
    const parts = [statusFor(data)];
    if (data.phase !== 'enumerating' && data.phase !== 'idle' && data.total !== null) {
      parts.push(
        `전체 ${data.total}건, 완료 ${data.completed}건, 남음 ${data.remaining}건, 처리 불가 ${data.failed}건.`,
      );
      if (data.retrying !== null) parts.push(`재시도 ${data.retrying}건.`);
    }
    if (data.failure_counts.length > 0) {
      parts.push(data.failure_counts
        .map(item => `${item.label} ${item.count}건`)
        .join(', '));
    }
    if (refreshRequired) parts.push('결과가 갱신되었습니다. 페이지를 갱신해야 합니다.');
    return parts.join(' ');
  }

  function renderSuccess(data) {
    const observedAt = new Date();
    const signature = stateSignature(data);
    if (activeScope !== data.scope) {
      activeScope = data.scope;
      previousSignature = null;
      lastObservedChange = null;
    } else if (previousSignature !== null && previousSignature !== signature) {
      lastObservedChange = observedAt;
    }
    previousSignature = signature;
    lastSuccessfulLookup = observedAt;

    const summary = summaryFor(data);
    elements.summary.textContent = summary;
    root.dataset.state = summary === '기존 결과 준비 중'
      ? 'initial'
      : (summary === '새 기준으로 계산 중' ? 'candidate' : 'idle');
    elements.scope.textContent = data.scope === 'editable' ? '현재 수정 권한 범위' : '현재 공개 범위';
    elements.status.textContent = statusFor(data);

    const hasCounts = renderCounts(data);
    const hasFailures = renderFailures(data);
    const hasCutover = renderCutover(data);
    elements.details.hidden = !(hasCounts || hasFailures || hasCutover);

    elements.lastSuccess.textContent = `마지막 정상 조회: ${formatTimestamp(lastSuccessfulLookup)}`;
    elements.lastChange.hidden = false;
    elements.lastChange.textContent = lastObservedChange
      ? `이 브라우저에서 변화 확인: ${formatTimestamp(lastObservedChange)}`
      : '이 브라우저에서 변화 확인: 아직 없음';
    const refreshRequired = renderRefreshNotice(data);
    announce(`success:${data.scope}:${signature}`, progressAnnouncement(data, refreshRequired));
  }

  function clearUnverifiedDetails(message) {
    elements.scope.textContent = '';
    elements.status.textContent = message;
    elements.announcement.textContent = '';
    lastAnnouncementKey = null;
    clearProgressDetails();
    elements.lastChange.hidden = true;
    elements.lastChange.textContent = '';
    elements.refreshNotice.hidden = true;
    elements.refreshMessage.textContent = '';
  }

  function renderFailure() {
    root.dataset.state = 'error';
    clearUnverifiedDetails('상태를 확인하지 못했습니다.');
    elements.lastSuccess.textContent = lastSuccessfulLookup
      ? `마지막 정상 조회: ${formatTimestamp(lastSuccessfulLookup)}`
      : '마지막 정상 조회: 없음';
    announce('failure', '상태를 확인하지 못했습니다.');
  }

  async function poll(token) {
    if (token !== generation || elements.panel.hidden) return;
    const controller = new AbortController();
    requestController = controller;
    let timeout = null;
    elements.panel.setAttribute('aria-busy', 'true');
    try {
      const request = (async () => {
        const response = await fetch(endpointURL(), {
          method: 'GET',
          headers: {'Accept': 'application/json'},
          cache: 'no-store',
          credentials: 'same-origin',
          redirect: 'error',
          referrerPolicy: 'same-origin',
          signal: controller.signal,
        });
        if (!response.ok) throw new Error('progress request failed');
        return validatePayload(await response.json());
      })();
      const timeoutRequest = new Promise((_, reject) => {
        timeout = window.setTimeout(() => {
          controller.abort();
          const error = new Error('progress request timed out');
          error.name = 'TimeoutError';
          reject(error);
        }, REQUEST_TIMEOUT_MS);
      });
      const data = await Promise.race([request, timeoutRequest]);
      if (!data) throw new Error('invalid progress response');
      if (token !== generation || elements.panel.hidden) return;
      renderSuccess(data);
    } catch (error) {
      if (error.name === 'AbortError' ||
          token !== generation ||
          elements.panel.hidden) return;
      renderFailure();
    } finally {
      window.clearTimeout(timeout);
      if (requestController === controller) requestController = null;
      if (token === generation && !elements.panel.hidden) {
        elements.panel.setAttribute('aria-busy', 'false');
        pollTimer = window.setTimeout(() => poll(token), POLL_INTERVAL_MS);
      }
    }
  }

  function startPolling(message = '최신 계산 상태를 확인하고 있습니다.') {
    cancelPolling();
    clearUnverifiedDetails(message);
    const token = generation;
    poll(token);
  }

  function openPanel() {
    if (operatorMenu && operatorMenu.open) operatorMenu.open = false;
    elements.panel.hidden = false;
    elements.trigger.setAttribute('aria-expanded', 'true');
    startPolling();
    elements.panel.focus();
  }

  function closePanel(returnFocus) {
    if (elements.panel.hidden) return;
    elements.panel.hidden = true;
    elements.trigger.setAttribute('aria-expanded', 'false');
    cancelPolling();
    clearUnverifiedDetails('열면 최신 상태를 확인합니다.');
    if (returnFocus) elements.trigger.focus();
  }

  function discardForContextChange() {
    elements.panel.hidden = true;
    elements.trigger.setAttribute('aria-expanded', 'false');
    cancelPolling();
    resetTracking();
    resetView();
  }

  elements.trigger.addEventListener('click', () => {
    if (elements.panel.hidden) {
      openPanel();
    } else {
      closePanel(true);
    }
  });

  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || elements.panel.hidden) return;
    event.preventDefault();
    closePanel(true);
  });

  document.addEventListener('pointerdown', event => {
    if (!elements.panel.hidden && !root.contains(event.target)) closePanel(false);
  });

  if (operatorMenu) {
    operatorMenu.addEventListener('toggle', () => {
      if (operatorMenu.open) closePanel(false);
    });
  }

  document.addEventListener('indexcal:operator-change', () => {
    const wasOpen = !elements.panel.hidden;
    cancelPolling();
    resetTracking();
    resetView(wasOpen ? '권한 범위가 변경되어 상태를 다시 확인하고 있습니다.' : undefined);
    if (wasOpen) poll(generation);
  });

  const companySelect = document.querySelector('#company-select[data-navigate]');
  if (companySelect) {
    companySelect.addEventListener('change', () => {
      if (parsePositiveInteger(companySelect.value) !== companyId) {
        discardForContextChange();
      }
    });
  }
  elements.refresh.addEventListener('click', event => {
    event.preventDefault();
    cancelPolling();
    window.location.reload();
  });
  window.addEventListener('pagehide', discardForContextChange);

  resetView();
})();
