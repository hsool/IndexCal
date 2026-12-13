(() => {
  'use strict';

  const menu = document.querySelector('[data-operator-menu]');
  if (!menu) return;

  const elements = {
    summary: menu.querySelector(':scope > summary'),
    access: menu.querySelector('.operator-menu__access'),
    form: menu.querySelector('[data-operator-form]'),
    csrf: menu.querySelector('[data-operator-csrf]'),
    password: menu.querySelector('[data-operator-password]'),
    unlock: menu.querySelector('[data-operator-unlock]'),
    lock: menu.querySelector('[data-operator-lock]'),
    state: menu.querySelector('[data-operator-state]'),
    status: menu.querySelector('[data-operator-status]'),
  };
  if (Object.values(elements).some(element => !element)) return;

  const endpoints = {
    status: menu.dataset.operatorStatusUrl || '',
    unlock: menu.dataset.operatorUnlockUrl || '',
    lock: menu.dataset.operatorLockUrl || '',
  };
  const csrf = elements.csrf.value || '';
  const configured = Boolean(csrf && endpoints.status && endpoints.unlock && endpoints.lock);
  let operator = null;
  let statusFailed = false;
  let statusBusy = false;
  let mutationBusy = false;
  let statusController = null;
  let refreshAfterMutation = false;

  function setMessage(message, failed = false) {
    elements.status.textContent = message;
    elements.status.dataset.error = failed ? 'true' : 'false';
  }

  function render() {
    const busy = statusBusy || mutationBusy;
    if (operator === true) {
      elements.state.textContent = '잠금 해제됨';
    } else if (operator === false) {
      elements.state.textContent = '잠김';
    } else if (statusBusy) {
      elements.state.textContent = '확인 중';
    } else if (statusFailed) {
      elements.state.textContent = '확인 실패';
    } else {
      elements.state.textContent = '상태 확인 전';
    }
    elements.state.classList.toggle('is-active', operator === true);
    elements.password.disabled = !configured || busy || operator !== false;
    elements.unlock.disabled = !configured || busy || operator !== false || elements.password.value.length === 0;
    elements.lock.disabled = !configured || busy || operator !== true;
    elements.access.setAttribute('aria-busy', busy ? 'true' : 'false');
  }

  function endpointURL(value) {
    if (!value) throw new Error('missing endpoint');
    const url = new URL(value, window.location.href);
    if (url.origin !== window.location.origin) throw new Error('invalid endpoint');
    return url.toString();
  }

  async function requestOperator(endpoint, options = {}) {
    const headers = new Headers(options.headers || {});
    headers.set('Accept', 'application/json');
    const response = await fetch(endpointURL(endpoint), {
      ...options,
      headers,
      cache: 'no-store',
      credentials: 'same-origin',
      redirect: 'error',
      referrerPolicy: 'same-origin',
    });
    let payload = null;
    try {
      payload = await response.json();
    } catch {
      payload = null;
    }
    if (!response.ok) {
      const error = new Error('operator request failed');
      error.status = response.status;
      throw error;
    }
    if (!payload || typeof payload.operator !== 'boolean') {
      throw new Error('invalid operator response');
    }
    return payload.operator;
  }

  function abortStatusRequest() {
    if (statusController) statusController.abort();
    statusController = null;
    statusBusy = false;
  }

  async function refreshStatus() {
    if (!configured) {
      statusFailed = true;
      setMessage('운영자 권한 기능을 불러오지 못했습니다.', true);
      render();
      return;
    }
    if (mutationBusy) {
      refreshAfterMutation = true;
      return;
    }
    abortStatusRequest();
    const controller = new AbortController();
    statusController = controller;
    statusBusy = true;
    statusFailed = false;
    operator = null;
    setMessage('운영자 상태를 확인하는 중입니다.');
    render();
    try {
      operator = await requestOperator(endpoints.status, {signal: controller.signal});
      setMessage(operator ? '운영자 권한이 잠금 해제되어 있습니다.' : '운영자 권한이 잠겨 있습니다.');
    } catch (error) {
      if (error.name === 'AbortError') return;
      statusFailed = true;
      operator = null;
      setMessage('운영자 상태를 확인하지 못했습니다. 메뉴를 닫았다 다시 여세요.', true);
    } finally {
      if (statusController === controller) {
        statusController = null;
        statusBusy = false;
        render();
      }
    }
  }

  function announceOperatorChange(value) {
    document.dispatchEvent(new CustomEvent('indexcal:operator-change', {
      detail: {operator: value},
    }));
  }

  async function unlockOperator() {
    if (operator !== false || statusBusy || mutationBusy) return;
    let password = elements.password.value;
    if (!password || password.length > 256) {
      setMessage('운영자 비밀번호를 입력하세요.', true);
      elements.password.focus();
      return;
    }
    let body = JSON.stringify({password});
    password = '';
    elements.password.value = '';
    abortStatusRequest();
    mutationBusy = true;
    statusFailed = false;
    setMessage('운영자 권한을 확인하는 중입니다.');
    render();
    let failed = false;
    try {
      const nextOperator = await requestOperator(endpoints.unlock, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body,
      });
      if (nextOperator !== true) throw new Error('invalid unlock response');
      operator = true;
      setMessage('운영자 잠금을 해제했습니다.');
      announceOperatorChange(true);
    } catch (error) {
      failed = true;
      setMessage(
        error.status === 403
          ? '운영자 비밀번호가 올바르지 않습니다.'
          : '운영자 잠금 해제에 실패했습니다.',
        true,
      );
    } finally {
      body = '';
      mutationBusy = false;
      render();
      if (failed && menu.open) elements.password.focus();
      if (refreshAfterMutation && menu.open) {
        refreshAfterMutation = false;
        refreshStatus();
      }
    }
  }

  async function lockOperator() {
    if (operator !== true || statusBusy || mutationBusy) return;
    abortStatusRequest();
    mutationBusy = true;
    statusFailed = false;
    setMessage('운영자 권한을 잠그는 중입니다.');
    render();
    try {
      const nextOperator = await requestOperator(endpoints.lock, {
        method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
        body: '{}',
      });
      if (nextOperator !== false) throw new Error('invalid lock response');
      operator = false;
      setMessage('운영자 권한을 잠갔습니다.');
      announceOperatorChange(false);
    } catch {
      setMessage('운영자 잠금에 실패했습니다.', true);
    } finally {
      mutationBusy = false;
      render();
      if (refreshAfterMutation && menu.open) {
        refreshAfterMutation = false;
        refreshStatus();
      }
    }
  }

  elements.form.addEventListener('submit', event => {
    event.preventDefault();
    unlockOperator();
  });
  elements.password.addEventListener('input', render);
  elements.lock.addEventListener('click', lockOperator);
  menu.addEventListener('toggle', () => {
    if (menu.open) {
      refreshStatus();
    } else {
      refreshAfterMutation = false;
      elements.password.value = '';
      abortStatusRequest();
      render();
    }
  });
  document.addEventListener('keydown', event => {
    if (event.key !== 'Escape' || !menu.open) return;
    event.preventDefault();
    menu.open = false;
    elements.summary.focus();
  });

  if (!configured) {
    statusFailed = true;
    setMessage('운영자 권한 기능을 불러오지 못했습니다.', true);
  }
  render();
})();
