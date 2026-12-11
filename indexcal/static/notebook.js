(() => {
  'use strict';

  const WELL_DEFINITIONS = [
    ['tip', '팁 보관'], ['1', '1'], ['2', '2'], ['3', '3'], ['4', '4'],
    ['5', '5'], ['6', '6'], ['7', '7 TEST'], ['8', '8 REF'],
  ];
  const editors = new Map();
  const csrf = document.querySelector('#notebook-csrf')?.value || '';

  function editorState(editor) {
    if (!editors.has(editor)) {
      editors.set(editor, {
        profiles: new Map(),
        loadSequence: 0,
        pendingLoad: null,
        loadFailed: false,
        loadDisabled: null,
        recordId: null,
        batchLoadSequence: 0,
        pendingBatchLoad: null,
        batchLoadFailed: false,
        saveSequence: 0,
        pendingSave: null,
        profileSaveSequence: 0,
        pendingProfileSave: null,
        previousAnalyte: '',
        creatingBatch: false,
        uploadLocked: false,
      });
    }
    return editors.get(editor);
  }

  function setStatus(editor, message, failed = false) {
    const output = editor.querySelector('[data-notebook-status]');
    if (!output) return;
    output.textContent = message;
    output.classList.toggle('warn', failed);
  }

  function numericValue(input) {
    if (!input || input.value === '') return null;
    const value = Number(input.value);
    return Number.isFinite(value) ? value : null;
  }

  function updateSubmissionAvailability(editor) {
    const state = editorState(editor);
    const unavailable = state.loadFailed || state.pendingLoad !== null;
    editor.querySelector('[data-notebook-save-record]')?.toggleAttribute('disabled', unavailable);
    editor.querySelector('[data-notebook-save-profile]')?.toggleAttribute('disabled', unavailable);
  }

  function setProfileLoadPending(editor, pending) {
    const state = editorState(editor);
    if (pending && !state.loadDisabled) {
      state.loadDisabled = new Map();
      for (const field of editor.querySelectorAll(
        '[data-notebook-profile], [data-notebook-profile-name], [data-notebook-save-profile], ' +
        '[data-notebook-save-record], [data-record-field], [data-well-field], [data-step-well], ' +
        '[data-step-notes], [data-notebook-add-step], [data-step-row] button'
      )) {
        state.loadDisabled.set(field, field.disabled);
        field.disabled = true;
      }
    } else if (!pending && state.loadDisabled) {
      for (const [field, disabled] of state.loadDisabled) {
        if (field.isConnected) field.disabled = disabled;
      }
      state.loadDisabled = null;
    }
    updateSubmissionAvailability(editor);
  }

  function updateCurrentLock(editor) {
    const state = editorState(editor);
    const controls = editor.querySelector('[data-notebook-controls]');
    if (!controls) return;
    controls.disabled = state.pendingBatchLoad !== null || state.pendingSave !== null || state.batchLoadFailed ||
      state.pendingProfileSave !== null || state.uploadLocked || state.creatingBatch;
  }

  function emptyRecord() {
    return {
      sample: '',
      detector: '',
      detector_concentration: null,
      detector_unit: 'µg/mL',
      notes: '',
      program: '',
      wells: WELL_DEFINITIONS.map(([well]) => ({
        well, content: '', volume: null, unit: '', notes: '', mix_speed: null, mix_count: null,
      })),
      steps: [],
    };
  }

  function recordFromEditor(editor) {
    const value = name => editor.querySelector(`[data-record-field="${name}"]`)?.value || '';
    return {
      sample: value('sample'),
      detector: value('detector'),
      detector_concentration: numericValue(editor.querySelector('[data-record-field="detector_concentration"]')),
      detector_unit: value('detector_unit'),
      notes: value('notes'),
      program: value('program'),
      wells: WELL_DEFINITIONS.map(([well]) => {
        const row = editor.querySelector(`[data-well-row="${well}"]`);
        const field = name => row.querySelector(`[data-well-field="${name}"]`);
        return {
          well,
          content: field('content').value,
          volume: numericValue(field('volume')),
          unit: field('unit').value,
          notes: field('notes').value,
          mix_speed: numericValue(field('mix_speed')),
          mix_count: numericValue(field('mix_count')),
        };
      }),
      steps: [...editor.querySelectorAll('[data-step-row]')].map(row => ({
        well: row.querySelector('[data-step-well]').value,
        notes: row.querySelector('[data-step-notes]').value,
      })),
    };
  }

  function stepRow(editor, step, index, total) {
    const writable = editor.dataset.writable === 'true';
    const row = document.createElement('tr');
    row.dataset.stepRow = '';

    const order = document.createElement('td');
    order.className = 'num';
    order.textContent = String(index + 1);
    row.append(order);

    const wellCell = document.createElement('td');
    const well = document.createElement('select');
    well.dataset.stepWell = '';
    well.setAttribute('aria-label', `${index + 1}단계 웰`);
    well.append(new Option('웰 선택', ''));
    for (const [key, label] of WELL_DEFINITIONS) well.append(new Option(label, key));
    well.value = step?.well || '';
    well.required = writable;
    well.disabled = !writable;
    wellCell.append(well);
    row.append(wellCell);

    const notesCell = document.createElement('td');
    const notes = document.createElement('textarea');
    notes.dataset.stepNotes = '';
    notes.rows = 1;
    notes.maxLength = 4000;
    notes.setAttribute('aria-label', `${index + 1}단계 메모`);
    notes.value = step?.notes || '';
    notes.readOnly = !writable;
    notesCell.append(notes);
    row.append(notesCell);

    if (writable) {
      const actions = document.createElement('td');
      actions.className = 'notebook-step-actions';
      const move = direction => {
        const steps = recordFromEditor(editor).steps;
        const destination = index + direction;
        if (destination < 0 || destination >= steps.length) return;
        [steps[index], steps[destination]] = [steps[destination], steps[index]];
        renderSteps(editor, steps);
      };
      const up = document.createElement('button');
      up.type = 'button';
      up.className = 'mini secondary';
      up.textContent = '위';
      up.disabled = index === 0;
      up.setAttribute('aria-label', `${index + 1}단계 위로 이동`);
      up.addEventListener('click', () => move(-1));
      const down = document.createElement('button');
      down.type = 'button';
      down.className = 'mini secondary';
      down.textContent = '아래';
      down.disabled = index === total - 1;
      down.setAttribute('aria-label', `${index + 1}단계 아래로 이동`);
      down.addEventListener('click', () => move(1));
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'mini icon-button';
      remove.textContent = '삭제';
      remove.setAttribute('aria-label', `${index + 1}단계 삭제`);
      remove.addEventListener('click', () => {
        const steps = recordFromEditor(editor).steps;
        steps.splice(index, 1);
        renderSteps(editor, steps);
      });
      actions.append(up, down, remove);
      row.append(actions);
    }
    return row;
  }

  function renderSteps(editor, steps) {
    const body = editor.querySelector('[data-notebook-steps]');
    body.replaceChildren();
    if (!steps?.length) {
      const row = document.createElement('tr');
      const cell = document.createElement('td');
      cell.colSpan = editor.dataset.writable === 'true' ? 4 : 3;
      cell.className = 'muted notebook-empty-steps';
      cell.textContent = '기록된 수행 단계가 없습니다.';
      row.append(cell);
      body.append(row);
      return;
    }
    steps.forEach((step, index) => body.append(stepRow(editor, step, index, steps.length)));
  }

  function applyRecord(editor, source) {
    const record = source || emptyRecord();
    for (const name of ['sample', 'detector', 'detector_concentration', 'detector_unit', 'notes', 'program']) {
      const field = editor.querySelector(`[data-record-field="${name}"]`);
      if (field) field.value = record[name] == null ? '' : String(record[name]);
    }
    const byWell = new Map((Array.isArray(record.wells) ? record.wells : []).map(well => [String(well.well), well]));
    for (const [well] of WELL_DEFINITIONS) {
      const row = editor.querySelector(`[data-well-row="${well}"]`);
      const data = byWell.get(well) || {};
      for (const name of ['content', 'volume', 'unit', 'notes', 'mix_speed', 'mix_count']) {
        const field = row.querySelector(`[data-well-field="${name}"]`);
        field.value = data[name] == null ? '' : String(data[name]);
      }
    }
    renderSteps(editor, Array.isArray(record.steps) ? record.steps : []);
  }

  function updateAnalyteOther(container) {
    const select = container.querySelector('[data-notebook-analyte]');
    const wrap = container.querySelector('[data-notebook-analyte-other-wrap]');
    if (!select || !wrap) return;
    wrap.hidden = select.value !== '__other__';
    const input = container.querySelector('[data-notebook-analyte-other]');
    if (input) input.required = select.value === '__other__' && !input.disabled;
  }

  function readAnalyte(container) {
    const select = container.querySelector('[data-notebook-analyte]');
    if (!select) return '';
    if (select.value === '__other__') return container.querySelector('[data-notebook-analyte-other]')?.value.trim() || '';
    return select.value.trim();
  }

  function setAnalyte(container, analyte) {
    const select = container.querySelector('[data-notebook-analyte]');
    const other = container.querySelector('[data-notebook-analyte-other]');
    if (!select) return;
    const value = analyte || '';
    if ([...select.options].some(option => option.value === value)) {
      select.value = value;
      if (other) other.value = '';
    } else if (value) {
      select.value = '__other__';
      if (other) other.value = value;
    } else {
      select.value = '';
      if (other) other.value = '';
    }
    updateAnalyteOther(container);
  }

  function populateProfiles(editor, profiles, selectedId = null) {
    const select = editor.querySelector('[data-notebook-profile]');
    const state = editorState(editor);
    state.profiles.clear();
    select.replaceChildren(new Option('프로파일 선택 안 함', ''));
    for (const profile of Array.isArray(profiles) ? profiles : []) {
      if (profile?.id == null) continue;
      const id = String(profile.id);
      state.profiles.set(id, profile.record || emptyRecord());
      const revision = profile.revision == null ? '' : ` · v${profile.revision}`;
      const option = new Option(`${profile.name || `프로파일 #${id}`}${revision}`, id);
      option.dataset.profileName = profile.name || '';
      select.append(option);
    }
    if (selectedId != null && [...select.options].some(option => option.value === String(selectedId))) {
      select.value = String(selectedId);
    }
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {credentials: 'same-origin', ...options});
    const text = await response.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    if (!response.ok) throw new Error(data?.error || `요청 실패 (${response.status})`);
    return data;
  }

  async function postJSON(url, payload) {
    return requestJSON(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(payload),
    });
  }

  function reviewChange(batchId, pending) {
    const id = Number(batchId);
    if (Number.isSafeInteger(id) && id > 0) {
      document.dispatchEvent(new CustomEvent('indexcal:review-change', {detail: {batchId: id, pending}}));
    }
  }

  async function loadCompanyNotebook(editor, analyte, useRecent = false, selectedId = null) {
    const state = editorState(editor);
    const sequence = ++state.loadSequence;
    populateProfiles(editor, []);
    if (useRecent) applyRecord(editor, emptyRecord());
    if (!analyte) {
      return true;
    }
    const url = new URL(editor.dataset.companyNotebookUrl, window.location.href);
    url.searchParams.set('analyte', analyte);
    let data;
    try {
      data = await requestJSON(url);
    } catch (error) {
      if (sequence !== state.loadSequence || readAnalyte(editor) !== analyte) return false;
      throw error;
    }
    if (sequence !== state.loadSequence || readAnalyte(editor) !== analyte) return false;
    populateProfiles(editor, data?.profiles, selectedId);
    if (useRecent) applyRecord(editor, data?.recent?.record || data?.recent || emptyRecord());
    return true;
  }

  function validEditor(editor) {
    for (const field of editor.querySelectorAll('input, select, textarea')) {
      if (!field.disabled && !field.reportValidity()) return false;
    }
    return true;
  }

  function recordHasMeaningfulData(record) {
    if (['sample', 'detector', 'notes', 'program'].some(name => record[name]?.trim())) return true;
    if (record.detector_concentration !== null) return true;
    if (record.detector_unit?.trim() && record.detector_unit.trim() !== 'µg/mL') return true;
    if (record.steps.length) return true;
    return record.wells.some(well => (
      ['content', 'unit', 'notes'].some(name => well[name]?.trim()) ||
      well.volume !== null || well.mix_speed !== null || well.mix_count !== null
    ));
  }

  function notebookPayload(editor) {
    const analyte = readAnalyte(editor);
    if (!analyte) return null;
    const select = editor.querySelector('[data-notebook-profile]');
    const profile = select?.value || '';
    const historical = select?.selectedOptions[0]?.dataset.historicalProfile;
    const payload = {
      analyte,
      profile_id: historical ? Number(historical) : (editorState(editor).profiles.has(profile) ? Number(profile) : null),
      record: recordFromEditor(editor),
    };
    return payload;
  }

  async function saveRecord(editor) {
    if (!validEditor(editor)) return;
    const payload = notebookPayload(editor);
    if (!payload) {
      setStatus(editor, '분석 대상을 선택하거나 직접 입력하세요.', true);
      return;
    }
    const batchId = editor.dataset.batchId;
    if (!batchId) return;
    const state = editorState(editor);
    const sequence = ++state.saveSequence;
    const batchGeneration = state.batchLoadSequence;
    const batchUrl = editor.dataset.batchUrl;
    state.pendingSave = sequence;
    updateCurrentLock(editor);
    setStatus(editor, '배치 기록을 저장하는 중입니다.');
    reviewChange(batchId, true);
    try {
      await postJSON(batchUrl, payload);
      if (
        sequence !== state.saveSequence ||
        state.batchLoadSequence !== batchGeneration ||
        editor.dataset.batchId !== batchId
      ) return;
      if (await reloadBatch(batchId) && sequence === state.saveSequence && editor.dataset.batchId === batchId) {
        setStatus(editor, '배치 기록을 저장했습니다.');
      }
    } catch (error) {
      if (sequence === state.saveSequence && editor.dataset.batchId === batchId) {
        setStatus(editor, error.message, true);
      }
    } finally {
      reviewChange(batchId, false);
      if (state.pendingSave === sequence) state.pendingSave = null;
      updateCurrentLock(editor);
    }
  }

  async function saveProfile(editor) {
    if (!validEditor(editor)) return;
    const analyte = readAnalyte(editor);
    const name = editor.querySelector('[data-notebook-profile-name]')?.value.trim() || '';
    if (!analyte || !name) {
      setStatus(editor, '분석 대상과 프로파일 이름을 입력하세요.', true);
      return;
    }
    const state = editorState(editor);
    const sequence = ++state.profileSaveSequence;
    const batchGeneration = state.batchLoadSequence;
    const current = () => sequence === state.profileSaveSequence && batchGeneration === state.batchLoadSequence && readAnalyte(editor) === analyte;
    state.pendingProfileSave = sequence;
    updateCurrentLock(editor);
    setStatus(editor, '프로파일을 저장하는 중입니다.');
    try {
      const response = await postJSON(editor.dataset.profilesUrl, {analyte, name, record: recordFromEditor(editor)});
      if (!current()) return;
      const created = response?.profile || response;
      const select = editor.querySelector('[data-notebook-profile]');
      for (const option of [...select.options]) {
        if (option.dataset.profileName === created.name || option.dataset.historicalProfile) {
          state.profiles.delete(option.value);
          option.remove();
        }
      }
      const id = String(created.id);
      const option = new Option(`${created.name} · v${created.revision}`, id, false, true);
      option.dataset.profileName = created.name;
      state.profiles.set(id, created.record);
      select.append(option);
      select.value = id;
      editor.querySelector('[data-notebook-profile-name]').value = '';
      setStatus(editor, '현재 값을 새 프로파일 판본으로 저장했습니다.');
    } catch (error) {
      if (current()) {
        setStatus(editor, error.message, true);
      }
    } finally {
      if (state.pendingProfileSave === sequence) {
        state.pendingProfileSave = null;
        updateCurrentLock(editor);
        updateSubmissionAvailability(editor);
      }
    }
  }

  async function reloadBatch(batchId) {
    const editor = document.querySelector('[data-notebook-editor="current"]');
    if (!editor || !batchId) return false;
    const requestedBatchId = String(batchId);
    const state = editorState(editor);
    const sequence = ++state.batchLoadSequence;
    state.profileSaveSequence += 1;
    state.pendingProfileSave = null;
    state.loadSequence += 1;
    state.pendingBatchLoad = sequence;
    state.batchLoadFailed = false;
    state.loadFailed = false;
    const panel = document.querySelector('#batch-notebook-panel');
    panel.hidden = false;
    editor.dataset.batchId = requestedBatchId;
    editor.dataset.batchUrl = editor.dataset.batchUrlTemplate.replace('/0/notebook', `/${requestedBatchId}/notebook`);
    const requestedUrl = editor.dataset.batchUrl;
    updateCurrentLock(editor);
    setStatus(editor, '배치 기록을 불러오는 중입니다.');
    try {
      const response = await requestJSON(requestedUrl);
      if (sequence !== state.batchLoadSequence || editor.dataset.batchId !== requestedBatchId) return false;
      const data = response?.notebook || response || {};
      state.recordId = data.id ?? null;
      setAnalyte(editor, data.analyte || '');
      applyRecord(editor, data.id == null ? emptyRecord() : data.record);
      if (!await loadCompanyNotebook(editor, readAnalyte(editor), false, data.profile_id)) return false;
      if (sequence !== state.batchLoadSequence || editor.dataset.batchId !== requestedBatchId) return false;
      if (data.profile_id != null) {
        const select = editor.querySelector('[data-notebook-profile]');
        if (![...select.options].some(option => option.value === String(data.profile_id))) {
          const historical = new Option(`참조했던 프로파일 #${data.profile_id} · 현재 목록 없음`, `historical:${data.profile_id}`);
          historical.disabled = true;
          historical.selected = true;
          historical.dataset.historicalProfile = String(data.profile_id);
          select.append(historical);
        }
      }
      const message = data.id != null
        ? (editor.dataset.writable === 'true' ? '저장된 배치 기록입니다. 수정 후 새 판본으로 저장할 수 있습니다.' : '저장된 배치 기록입니다.')
        : '이 배치에 저장된 연구노트가 없습니다.';
      setStatus(editor, message);
      return true;
    } catch (error) {
      if (sequence !== state.batchLoadSequence || editor.dataset.batchId !== requestedBatchId) return false;
      state.batchLoadFailed = true;
      setStatus(editor, `${error.message} 기록을 다시 불러오기 전에는 저장할 수 없습니다.`, true);
      return false;
    } finally {
      if (state.pendingBatchLoad === sequence) state.pendingBatchLoad = null;
      updateCurrentLock(editor);
      updateSubmissionAvailability(editor);
    }
  }

  async function refreshAnalyte(editor) {
    const state = editorState(editor);
    const analyte = readAnalyte(editor);
    const isUpload = editor.dataset.notebookEditor === 'upload';
    const preserveDraft = isUpload && !state.previousAnalyte && recordHasMeaningfulData(recordFromEditor(editor));
    const useRecent = isUpload && !preserveDraft;
    state.previousAnalyte = analyte;
    state.loadFailed = false;
    state.profileSaveSequence += 1;
    setStatus(editor, analyte ? '분석 대상 기록을 불러오는 중입니다.' : '분석 대상과 기록은 선택 사항입니다.');
    const pending = loadCompanyNotebook(editor, analyte, useRecent);
    state.pendingLoad = pending;
    setProfileLoadPending(editor, true);
    try {
      const applied = await pending;
      if (state.pendingLoad !== pending || !applied) return;
      if (isUpload) {
        setStatus(editor, analyte ? (preserveDraft ? '입력한 연구노트 기록을 유지했습니다.' : '최근 실제 배치 기록을 불러왔습니다. 필요한 값만 수정하세요.') : '분석 대상과 기록은 선택 사항입니다.');
      }
    } catch (error) {
      if (state.pendingLoad !== pending) return;
      state.loadFailed = true;
      setStatus(editor, `${error.message} 분석 대상을 다시 선택해 기록을 불러오세요.`, true);
    } finally {
      if (state.pendingLoad === pending) {
        state.pendingLoad = null;
        setProfileLoadPending(editor, false);
      }
    }
  }

  function initializeEditor(editor) {
    editorState(editor);
    applyRecord(editor, emptyRecord());
    updateAnalyteOther(editor);
    if (editor.dataset.notebookEditor === 'upload') setStatus(editor, '분석 대상과 기록은 선택 사항입니다.');
    editor.querySelector('[data-notebook-analyte]').addEventListener('change', () => {
      updateAnalyteOther(editor);
      refreshAnalyte(editor);
    });
    editor.querySelector('[data-notebook-analyte-other]').addEventListener('change', () => refreshAnalyte(editor));
    editor.querySelector('[data-notebook-profile]').addEventListener('change', event => {
      const record = editorState(editor).profiles.get(event.target.value);
      if (record) {
        applyRecord(editor, record);
        setStatus(editor, '선택한 프로파일 판본의 저장 값을 불러왔습니다.');
      }
    });
    editor.querySelector('[data-notebook-add-step]')?.addEventListener('click', () => {
      const steps = recordFromEditor(editor).steps;
      if (steps.length >= 1000) {
        setStatus(editor, '수행 단계는 최대 1000개까지 기록할 수 있습니다.', true);
        return;
      }
      steps.push({well: '', notes: ''});
      renderSteps(editor, steps);
    });
    editor.querySelector('[data-notebook-save-record]')?.addEventListener('click', () => saveRecord(editor));
    editor.querySelector('[data-notebook-save-profile]')?.addEventListener('click', () => saveProfile(editor));
    for (const button of editor.querySelectorAll('[data-well-focus]')) {
      button.addEventListener('click', () => {
        const well = button.dataset.wellFocus;
        for (const item of editor.querySelectorAll('[data-well-focus]')) item.setAttribute('aria-pressed', String(item === button));
        for (const row of editor.querySelectorAll('[data-well-row]')) row.classList.toggle('focused', row.dataset.wellRow === well);
        editor.querySelector(`[data-well-row="${well}"]`)?.scrollIntoView({block: 'nearest', behavior: 'smooth'});
      });
    }
  }

  function initializeClassify() {
    const panel = document.querySelector('[data-notebook-classify]');
    if (!panel) return;
    updateAnalyteOther(panel);
    panel.querySelector('[data-notebook-analyte]').addEventListener('change', () => updateAnalyteOther(panel));
    const checkboxes = [...panel.querySelectorAll('[data-classify-batch]')];
    const selectAll = panel.querySelector('[data-classify-all]');
    const save = panel.querySelector('[data-classify-save]');
    const status = panel.querySelector('[data-classify-status]');
    selectAll.addEventListener('click', () => {
      const next = !checkboxes.length || checkboxes.some(box => !box.checked);
      checkboxes.forEach(box => { box.checked = next; });
      selectAll.textContent = next ? '전체 해제' : '전체 선택';
    });
    save.addEventListener('click', async () => {
      const batchIds = checkboxes.filter(box => box.checked).map(box => Number(box.value));
      const analyte = readAnalyte(panel);
      if (!batchIds.length || !analyte) {
        status.textContent = '배치와 분석 대상을 선택하세요.';
        status.classList.add('warn');
        return;
      }
      save.disabled = true;
      status.textContent = '선택 배치를 분류하는 중입니다.';
      status.classList.remove('warn');
      batchIds.forEach(batchId => reviewChange(batchId, true));
      try {
        await postJSON(panel.dataset.classifyUrl, {batch_ids: batchIds, analyte});
        checkboxes.forEach(box => { if (box.checked) box.checked = false; });
        selectAll.textContent = '전체 선택';
        status.textContent = `${batchIds.length}개 배치를 분류했습니다.`;
        const current = document.querySelector('[data-notebook-editor="current"]')?.dataset.batchId;
        if (current && batchIds.includes(Number(current))) await reloadBatch(current);
      } catch (error) {
        status.textContent = error.message;
        status.classList.add('warn');
      } finally {
        batchIds.forEach(batchId => reviewChange(batchId, false));
        save.disabled = false;
      }
    });
  }

  document.querySelectorAll('[data-notebook-editor]').forEach(initializeEditor);
  initializeClassify();

  const current = document.querySelector('[data-notebook-editor="current"]');
  if (current?.dataset.batchId) reloadBatch(current.dataset.batchId);

  window.IndexCalNotebook = {
    reloadBatch,
    async serializeUpload() {
      const editor = document.querySelector('[data-notebook-editor="upload"]');
      if (!editor) return null;
      const state = editorState(editor);
      while (state.pendingLoad) {
        try {
          await state.pendingLoad;
        } catch {
          break;
        }
      }
      if (state.uploadLocked) throw new Error('새 분석을 눌러 연구노트 입력을 다시 활성화하세요.');
      if (state.pendingProfileSave !== null) throw new Error('프로파일 저장이 끝난 후 분석하세요.');
      if (state.loadFailed) throw new Error('연구노트 기록을 불러오지 못했습니다. 분석 대상을 다시 선택하세요.');
      if (!validEditor(editor)) throw new Error('새 배치 연구노트 입력값을 확인하세요.');
      const payload = notebookPayload(editor);
      if (!payload && recordHasMeaningfulData(recordFromEditor(editor))) {
        setStatus(editor, '기록을 보관하려면 분석 대상을 선택하거나 직접 입력하세요.', true);
        throw new Error('연구노트 기록의 분석 대상을 선택하세요.');
      }
      return payload;
    },
    setCreatingBatch(creating) {
      const editor = document.querySelector('[data-notebook-editor="upload"]');
      if (!editor) return;
      editorState(editor).creatingBatch = creating;
      updateCurrentLock(editor);
    },
    lockUpload() {
      const editor = document.querySelector('[data-notebook-editor="upload"]');
      if (!editor) return;
      const state = editorState(editor);
      state.uploadLocked = true;
      editor.querySelector('[data-notebook-controls]').disabled = true;
      setStatus(editor, '현재 배치에는 생성할 때의 연구노트가 적용되었습니다. 새 분석을 눌러 새 기록을 입력하세요.');
    },
    resetUpload() {
      const editor = document.querySelector('[data-notebook-editor="upload"]');
      if (!editor) return;
      const state = editorState(editor);
      state.recordId = null;
      state.loadSequence += 1;
      state.profileSaveSequence += 1;
      state.pendingLoad = null;
      state.loadFailed = false;
      state.uploadLocked = false;
      state.creatingBatch = false;
      state.pendingProfileSave = null;
      state.previousAnalyte = '';
      setProfileLoadPending(editor, false);
      editor.querySelector('[data-notebook-controls]').disabled = false;
      setAnalyte(editor, '');
      populateProfiles(editor, []);
      applyRecord(editor, emptyRecord());
      const name = editor.querySelector('[data-notebook-profile-name]');
      if (name) name.value = '';
      setStatus(editor, '분석 대상과 기록은 선택 사항입니다.');
    },
  };
})();
