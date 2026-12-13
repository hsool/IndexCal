(() => {
  'use strict';

  const tools = document.getElementById('validation-selected-tools');
  if (!tools) return;
  const workspace = document.getElementById('validation-workspace');
  const steps = document.querySelector('.validation-steps');
  const picker = tools.querySelector('[data-file-picker]');
  const status = tools.querySelector('[data-file-status]');
  const table = tools.querySelector('[data-file-rows]');
  const count = tools.querySelector('[data-selected-count]');
  const initial = JSON.parse(document.getElementById('validation-selected-data').textContent);
  const selected = new Map(initial.map(row => [row.run_id, row]));
  let loading = false;

  window.IndexCalSelectedFiles = {selectedRows: () => [...selected.values()]};

  function announceSelection() {
    count.textContent = `${selected.size}개 파일 선택 · 일반 설정 비교의 자료 선택과 별개입니다.`;
    tools.dispatchEvent(new CustomEvent('indexcal:selection'));
  }

  function showMode(mode) {
    for (const button of tools.querySelectorAll('[data-file-mode]')) {
      button.setAttribute('aria-pressed', String(button.dataset.fileMode === mode));
    }
    for (const pane of tools.querySelectorAll('[data-file-pane]')) {
      const active = pane.dataset.filePane === mode;
      pane.hidden = !active;
      pane.querySelector('details').open = active;
    }
  }

  function closeOtherPanels() {
    workspace.hidden = tools.open;
    steps.hidden = tools.open;
    if (!tools.open) showMode(null);
  }

  function renderRows(rows) {
    const fragment = document.createDocumentFragment();
    const available = new Set(rows.map(row => row.run_id));
    const unavailable = [...selected.keys()].filter(id => !available.has(id));
    for (const row of rows) {
      const tr = document.createElement('tr');
      const field = tr.insertCell();
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.checked = selected.has(row.run_id);
      input.setAttribute('aria-label', `결과 #${row.run_id} ${row.filename} 선택`);
      input.addEventListener('change', () => {
        if (input.checked) {
          if ([...selected.values()].some(peer => peer.source_id === row.source_id)) {
            input.checked = false;
            status.textContent = '같은 원본의 다른 결과를 먼저 해제하세요.';
            return;
          }
          if (selected.size >= 500) {
            input.checked = false;
            status.textContent = '최대 500개 파일을 선택할 수 있습니다.';
            return;
          }
          selected.set(row.run_id, row);
        } else selected.delete(row.run_id);
        status.textContent = '';
        announceSelection();
      });
      field.append(input);
      for (const text of [`#${row.run_id} · 배치 #${row.batch_id}`, row.filename, `${row.serial} · ${row.channel}`, row.concentration ?? '미입력']) {
        tr.insertCell().textContent = text;
      }
      fragment.append(tr);
    }
    for (const id of unavailable) {
      const tr = document.createElement('tr');
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'secondary mini';
      remove.textContent = '선택 해제';
      remove.setAttribute('aria-label', `볼 수 없는 결과 #${id} 선택 해제`);
      remove.addEventListener('click', () => {
        selected.delete(id);
        renderRows(rows);
        announceSelection();
      });
      tr.insertCell().append(remove);
      const message = tr.insertCell();
      message.colSpan = 4;
      message.textContent = `결과 #${id} · 현재 볼 수 없습니다.`;
      fragment.append(tr);
    }
    table.replaceChildren(fragment);
    status.textContent = unavailable.length
      ? '현재 볼 수 없는 선택이 있습니다. 해당 파일을 해제하고 다시 비교하세요.'
      : rows.length ? '' : '선택할 수 있는 파일이 없습니다.';
  }

  picker.addEventListener('toggle', async () => {
    if (!picker.open || loading) return;
    loading = true;
    table.replaceChildren();
    status.textContent = '파일을 불러오는 중입니다.';
    try {
      const response = await fetch(tools.dataset.filesUrl, {cache: 'no-store'});
      if (!response.ok) throw new Error('파일을 불러오지 못했습니다. 접었다가 다시 열어 주세요.');
      const {rows} = await response.json();
      renderRows(rows);
    } catch (error) {
      status.textContent = error.message;
    } finally {
      loading = false;
    }
  });

  for (const button of tools.querySelectorAll('[data-file-mode]')) {
    button.addEventListener('click', () => showMode(button.dataset.fileMode));
  }
  tools.addEventListener('toggle', closeOtherPanels);
  const calibration = document.getElementById('channel-calibrations');
  function openLinkedCalibration() {
    if (location.hash === '#channel-calibrations') calibration.open = true;
  }
  window.addEventListener('hashchange', openLinkedCalibration);
  openLinkedCalibration();
  closeOtherPanels();
  announceSelection();
})();
