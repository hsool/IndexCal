(() => {
  'use strict';

  const WELL_DEFINITIONS = [
    ['tip', '팁 보관웰'], ['1', '1'], ['2', '2'], ['3', '3'], ['4', '4'],
    ['5', '5'], ['6', '6'], ['7', 'TEST'], ['8', 'REF'],
  ];
  const APPENDABLE_WELLS = new Set(['1', '2', '3', '4', '5', '6', '7']);
  const SUGGESTED_STEPS = ['1', '2', '3', '4', '5', '6', '7'];
  const UPLOAD_GUIDANCE = '분석 대상 필수, 연구노트 선택';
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
        notebookVersion: null,
        batchLoadSequence: 0,
        pendingBatchLoad: null,
        batchLoadFailed: false,
        saveSequence: 0,
        pendingSave: null,
        profileSaveSequence: 0,
        pendingProfileSave: null,
        creatingBatch: false,
        uploadLocked: false,
        baseRecord: null,
        memoBaseline: '',
        memoBaselineBatchId: null,
        memoVersion: null,
        notebookBaseline: '',
        defaultMemoLimit: 8002,
        memoLimit: 8002,
        editedVolumeWells: new Set(),
        suggestionEligible: false,
        recentRecord: null,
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
        '[data-notebook-save-record], [data-record-field], [data-well-field], ' +
        '[data-notebook-apply-recent], [data-notebook-apply-suggestion], ' +
        '[data-notebook-append-step], [data-step-row] button'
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
      sample_type: '',
      sample_id: '',
      sample_lot: '',
      detector: '',
      detector_concentration: null,
      detector_unit: 'µg/mL',
      program: '',
      wells: WELL_DEFINITIONS.map(([well]) => ({
        well, content: '', volume: null, unit: '', notes: '', mix_speed: null, mix_count: null,
      })),
      steps: [],
    };
  }

  function cloneRecord(source) {
    const fallback = emptyRecord();
    const record = source && typeof source === 'object' ? source : {};
    const sourceWells = new Map(
      (Array.isArray(record.wells) ? record.wells : [])
        .filter(well => well && typeof well === 'object')
        .map(well => [String(well.well), well])
    );
    const text = (value, defaultValue = '') => typeof value === 'string' ? value : defaultValue;
    const number = value => typeof value === 'number' && Number.isFinite(value) ? value : null;
    return {
      sample: text(record.sample),
      sample_type: text(record.sample_type),
      sample_id: text(record.sample_id),
      sample_lot: text(record.sample_lot),
      detector: text(record.detector),
      detector_concentration: number(record.detector_concentration),
      detector_unit: text(record.detector_unit, fallback.detector_unit),
      program: text(record.program),
      wells: WELL_DEFINITIONS.map(([well]) => {
        const data = sourceWells.get(well) || {};
        return {
          well,
          content: text(data.content),
          volume: number(data.volume),
          unit: text(data.unit),
          notes: text(data.notes),
          mix_speed: number(data.mix_speed),
          mix_count: number(data.mix_count),
        };
      }),
      steps: (Array.isArray(record.steps) ? record.steps : [])
        .filter(step => step && typeof step === 'object')
        .map(step => ({well: text(step.well), notes: text(step.notes)})),
    };
  }

  function setReadableText(element, value, emptyLabel = '기록 없음') {
    if (!element) return;
    element.textContent = value === '' || value == null ? emptyLabel : String(value);
    element.classList.toggle('is-empty', value === '' || value == null);
  }

  function setVolumeUnitText(element, savedWell, volume, unit) {
    if (!element) return;
    if (unit) {
      setReadableText(element, unit);
      return;
    }
    const writable = element.closest('[data-notebook-editor]')?.dataset.writable === 'true';
    const isNewEmptyInput = writable && savedWell?.volume == null && !savedWell?.unit && volume == null;
    element.textContent = isNewEmptyInput ? '새 입력은 µL로 저장' : '단위 기록 없음';
    element.classList.add('is-empty');
  }

  function volumeUnit(state, well, volume) {
    if (well.unit || well.volume != null || volume == null || !state.editedVolumeWells.has(well.well)) {
      return well.unit;
    }
    return 'µL';
  }

  function recordFromEditor(editor) {
    const state = editorState(editor);
    const record = cloneRecord(state.baseRecord || emptyRecord());
    const value = name => editor.querySelector(`[data-record-field="${name}"]`)?.value || '';
    for (const name of ['sample_type', 'sample_id', 'sample_lot', 'detector', 'detector_unit']) {
      record[name] = value(name);
    }
    record.detector_concentration = numericValue(
      editor.querySelector('[data-record-field="detector_concentration"]')
    );
    for (const well of record.wells) {
      const card = editor.querySelector(`[data-well-row="${well.well}"]`);
      const field = name => card.querySelector(`[data-well-field="${name}"]`);
      well.content = field('content').value;
      const volume = numericValue(field('volume'));
      well.unit = volumeUnit(state, well, volume);
      well.volume = volume;
      well.mix_speed = numericValue(field('mix_speed'));
      well.mix_count = numericValue(field('mix_count'));
    }
    record.steps = [...editor.querySelectorAll('[data-step-row]')].map(row => ({
      well: row.dataset.stepWell,
      notes: row.querySelector('[data-step-notes]').textContent,
    }));
    return record;
  }

  function stepRow(editor, step, index) {
    const writable = editor.dataset.writable === 'true';
    const row = document.createElement('li');
    row.dataset.stepRow = '';
    row.dataset.stepWell = step?.well || '';
    row.className = 'notebook-archive__step';

    const order = document.createElement('span');
    order.className = 'notebook-archive__step-order';
    order.textContent = String(index + 1);
    order.setAttribute('aria-label', `${index + 1}번째`);
    row.append(order);

    const well = document.createElement('strong');
    well.className = 'notebook-archive__step-well';
    well.textContent = WELL_DEFINITIONS.find(([key]) => key === step?.well)?.[1] || step?.well || '웰 기록 없음';
    row.append(well);

    const noteText = step?.notes || '';
    const notes = document.createElement(noteText ? 'div' : 'span');
    notes.dataset.stepNotes = '';
    notes.className = 'notebook-archive__step-note';
    notes.textContent = noteText;
    if (noteText) {
      const noteDetails = document.createElement('details');
      noteDetails.className = 'notebook-archive__step-note-details';
      const noteSummary = document.createElement('summary');
      noteSummary.textContent = '메모';
      noteSummary.setAttribute('aria-label', `${index + 1}번째 수행 기록 메모 펼쳐보기`);
      noteDetails.append(noteSummary, notes);
      row.append(noteDetails);
    } else {
      notes.hidden = true;
      row.append(notes);
    }

    if (writable) {
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'mini secondary notebook-archive__step-delete';
      remove.textContent = '삭제';
      remove.setAttribute('aria-label', `${index + 1}번째 수행 기록 삭제`);
      remove.addEventListener('click', () => {
        const steps = recordFromEditor(editor).steps;
        steps.splice(index, 1);
        renderSteps(editor, steps);
      });
      row.append(remove);
    }
    return row;
  }

  function renderSteps(editor, steps) {
    const body = editor.querySelector('[data-notebook-steps]');
    body.replaceChildren();
    const suggestion = editor.querySelector('[data-notebook-suggestion]');
    if (suggestion) {
      suggestion.hidden = !editorState(editor).suggestionEligible || Boolean(steps?.length);
    }
    if (!steps?.length) {
      const empty = document.createElement('li');
      empty.className = 'muted notebook-archive__steps-empty';
      empty.textContent = '기록된 수행 이력이 없습니다.';
      body.append(empty);
      return;
    }
    steps.forEach((step, index) => body.append(stepRow(editor, step, index)));
  }

  function applyRecord(editor, source) {
    const record = cloneRecord(source);
    const state = editorState(editor);
    state.baseRecord = record;
    state.editedVolumeWells.clear();
    state.suggestionEligible = recordIsEmptyDraft(record);
    for (const name of ['sample_type', 'sample_id', 'sample_lot', 'detector', 'detector_concentration', 'detector_unit']) {
      const field = editor.querySelector(`[data-record-field="${name}"]`);
      if (field) field.value = record[name] == null ? '' : String(record[name]);
    }
    setReadableText(editor.querySelector('[data-record-readonly="sample"]'), record.sample);
    setReadableText(editor.querySelector('[data-record-readonly="program"]'), record.program);
    const legacy = editor.querySelector('[data-record-legacy]');
    if (legacy) legacy.hidden = !record.sample && !record.program;
    for (const data of record.wells) {
      const card = editor.querySelector(`[data-well-row="${data.well}"]`);
      for (const name of ['content', 'volume', 'mix_speed', 'mix_count']) {
        const field = card.querySelector(`[data-well-field="${name}"]`);
        field.value = data[name] == null ? '' : String(data[name]);
      }
      setVolumeUnitText(card.querySelector('[data-well-readonly="unit"]'), data, data.volume, data.unit);
      setReadableText(card.querySelector('[data-well-readonly="notes"]'), data.notes);
      const note = card.querySelector('[data-well-note]');
      if (note) note.hidden = !data.notes;
    }
    renderSteps(editor, record.steps);
  }

  function codePointLength(value) {
    return [...value].length;
  }

  function validateMemo(editor) {
    const textarea = editor.querySelector('[data-batch-memo]');
    if (!textarea) return true;
    const state = editorState(editor);
    const length = codePointLength(textarea.value);
    const valid = length <= state.memoLimit;
    textarea.setCustomValidity(valid ? '' : `배치 자유 메모는 ${state.memoLimit}자 이하여야 합니다.`);
    const count = editor.querySelector('[data-memo-count]');
    if (count) {
      count.textContent = `${length.toLocaleString('ko-KR')} / ${state.memoLimit.toLocaleString('ko-KR')}자`;
      count.classList.toggle('warn', !valid);
    }
    return valid;
  }

  function resizeReadonlyMemo(editor) {
    const textarea = editor.querySelector('[data-batch-memo][readonly]');
    if (!textarea) return;
    textarea.style.height = 'auto';
    if (textarea.scrollHeight > 0) textarea.style.height = `${textarea.scrollHeight}px`;
  }

  function assignMemo(editor, value, limit) {
    const state = editorState(editor);
    state.memoLimit = typeof limit === 'number' && Number.isSafeInteger(limit) && limit > 0
      ? limit
      : state.defaultMemoLimit;
    editor.dataset.memoLimit = String(state.memoLimit);
    const textarea = editor.querySelector('[data-batch-memo]');
    if (textarea) textarea.value = typeof value === 'string' ? value : '';
    validateMemo(editor);
    resizeReadonlyMemo(editor);
  }

  function setMemoBaseline(editor, batchId) {
    const state = editorState(editor);
    const textarea = editor.querySelector('[data-batch-memo]');
    state.memoBaseline = textarea?.value || '';
    state.memoBaselineBatchId = String(batchId);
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

  function renderRecentPreview(editor, source) {
    const panel = editor.querySelector('[data-notebook-recent]');
    if (!panel) return;
    const state = editorState(editor);
    const record = source && typeof source === 'object' ? cloneRecord(source) : null;
    state.recentRecord = record;
    panel.hidden = record === null;
    const preview = panel.querySelector('[data-notebook-recent-preview]');
    preview.replaceChildren();
    if (!record) return;

    const facts = document.createElement('dl');
    facts.className = 'notebook-archive__recent-facts';
    const appendFact = (label, value) => {
      if (value === '' || value == null) return;
      const item = document.createElement('div');
      const term = document.createElement('dt');
      const detail = document.createElement('dd');
      term.textContent = label;
      detail.textContent = String(value);
      item.append(term, detail);
      facts.append(item);
    };
    appendFact('시료 종류', record.sample_type);
    appendFact('시료 ID', record.sample_id);
    appendFact('시료 로트', record.sample_lot);
    appendFact('검출용 항체', record.detector);
    appendFact('검출용 항체 농도', record.detector_concentration);
    appendFact('검출용 항체 농도 단위', record.detector_unit);
    appendFact('이전 시료 기록', record.sample);
    appendFact('이전 프로그램 기록', record.program);
    if (facts.childElementCount) preview.append(facts);

    const wells = record.wells.filter(well => (
      well.content || well.volume !== null || well.unit || well.notes ||
      well.mix_speed !== null || well.mix_count !== null
    ));
    if (wells.length) {
      const group = document.createElement('div');
      group.className = 'notebook-archive__recent-group';
      const heading = document.createElement('strong');
      heading.textContent = '웰 기록';
      const list = document.createElement('ul');
      for (const well of wells) {
        const label = WELL_DEFINITIONS.find(([key]) => key === well.well)?.[1] || well.well;
        const values = [];
        if (well.content) values.push(`내용: ${well.content}`);
        if (well.volume !== null || well.unit) {
          values.push(`볼륨: ${well.volume === null ? '—' : well.volume}${well.unit ? ` ${well.unit}` : ''}`);
        }
        if (well.mix_speed !== null) values.push(`Mix Speed: ${well.mix_speed}%`);
        if (well.mix_count !== null) values.push(`Mix Count: ${well.mix_count}`);
        if (well.notes) values.push(`이전 메모: ${well.notes}`);
        const item = document.createElement('li');
        item.textContent = `${label} · ${values.join(' · ')}`;
        list.append(item);
      }
      group.append(heading, list);
      preview.append(group);
    }

    if (record.steps.length) {
      const group = document.createElement('div');
      group.className = 'notebook-archive__recent-group';
      const heading = document.createElement('strong');
      heading.textContent = '수행 순서';
      const sequence = record.steps.map((step, index) => {
        const label = WELL_DEFINITIONS.find(([key]) => key === step.well)?.[1] || step.well;
        return `${index + 1}. ${label}${step.notes ? ` (${step.notes})` : ''}`;
      });
      const content = document.createElement('p');
      content.textContent = sequence.join(' → ');
      group.append(heading, content);
      preview.append(group);
    }

    if (!preview.childElementCount) {
      const empty = document.createElement('p');
      empty.className = 'muted';
      empty.textContent = '최근 배치에 기록된 연구노트 값이 없습니다.';
      preview.append(empty);
    }
  }

  async function requestJSON(url, options = {}) {
    const response = await fetch(url, {credentials: 'same-origin', ...options});
    const text = await response.text();
    let data = null;
    if (text) {
      try { data = JSON.parse(text); } catch { data = null; }
    }
    if (!response.ok) {
      const error = new Error(data?.error || `요청 실패 (${response.status})`);
      error.status = response.status;
      error.payload = data;
      throw error;
    }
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

  async function loadCompanyNotebook(editor, analyte, previewRecent = false, selectedId = null) {
    const state = editorState(editor);
    const sequence = ++state.loadSequence;
    populateProfiles(editor, []);
    if (previewRecent) renderRecentPreview(editor, null);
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
    if (previewRecent) renderRecentPreview(editor, data?.recent);
    return true;
  }

  function validEditor(editor, includeMemo = true) {
    for (const field of editor.querySelectorAll('input, select, textarea')) {
      if (!includeMemo && field.matches('[data-batch-memo]')) continue;
      if (!field.disabled && !field.reportValidity()) return false;
    }
    return true;
  }

  function recordHasMeaningfulData(record) {
    if (['sample_type', 'sample_id', 'sample_lot', 'detector'].some(name => record[name]?.trim())) return true;
    if (record.detector_concentration !== null) return true;
    if (record.detector_unit?.trim() && record.detector_unit.trim() !== 'µg/mL') return true;
    if (record.steps.length) return true;
    return record.wells.some(well => (
      well.content?.trim() ||
      well.volume !== null || well.mix_speed !== null || well.mix_count !== null
    ));
  }

  function recordIsEmptyDraft(record) {
    return !recordHasMeaningfulData(record) &&
      !record.sample?.trim() &&
      !record.program?.trim() &&
      record.wells.every(well => !well.unit?.trim() && !well.notes?.trim());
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

  function notebookFingerprint(editor) {
    const payload = notebookPayload(editor);
    return JSON.stringify(payload || {
      analyte: null,
      profile_id: null,
      record: recordFromEditor(editor),
    });
  }

  async function saveRecord(editor) {
    validateMemo(editor);
    if (!validEditor(editor)) return;
    const batchId = editor.dataset.batchId;
    if (!batchId) return;
    const state = editorState(editor);
    if (state.memoBaselineBatchId !== batchId) {
      setStatus(editor, '현재 배치 기록을 다시 불러온 후 저장하세요.', true);
      return;
    }
    const notebook = notebookPayload(editor);
    const notebookChanged = notebookFingerprint(editor) !== state.notebookBaseline;
    const memo = editor.querySelector('[data-batch-memo]')?.value || '';
    const memoChanged = memo !== state.memoBaseline;
    if (notebookChanged && !notebook) {
      setStatus(editor, '연구노트 기록을 바꾸려면 분석 대상을 선택하거나 직접 입력하세요.', true);
      return;
    }
    if (state.memoVersion === null) {
      setStatus(editor, '현재 배치 판본을 다시 불러온 후 저장하세요.', true);
      return;
    }
    const payload = {
      notebook_version: state.notebookVersion,
      memo_version: state.memoVersion,
    };
    if (notebookChanged) Object.assign(payload, notebook);
    if (memoChanged) payload.memo = memo;
    if (!notebookChanged && !memoChanged) {
      setStatus(editor, '변경된 내용이 없습니다.');
      return;
    }
    const sequence = ++state.saveSequence;
    const batchGeneration = state.batchLoadSequence;
    const batchUrl = editor.dataset.batchUrl;
    state.pendingSave = sequence;
    updateCurrentLock(editor);
    setStatus(editor, '변경 내용을 저장하는 중입니다.');
    reviewChange(batchId, true);
    try {
      await postJSON(batchUrl, payload);
      if (
        sequence !== state.saveSequence ||
        state.batchLoadSequence !== batchGeneration ||
        editor.dataset.batchId !== batchId
      ) return;
      if (await reloadBatch(batchId) && sequence === state.saveSequence && editor.dataset.batchId === batchId) {
        setStatus(editor, '변경 내용을 저장했습니다.');
      }
    } catch (error) {
      if (sequence === state.saveSequence && editor.dataset.batchId === batchId) {
        setStatus(
          editor,
          error.status === 409
            ? `${error.message} 현재 입력한 초안은 유지되었습니다. 최신 판본을 확인한 뒤 다시 반영하세요.`
            : error.message,
          true
        );
      }
    } finally {
      reviewChange(batchId, false);
      if (state.pendingSave === sequence) state.pendingSave = null;
      updateCurrentLock(editor);
    }
  }

  async function saveProfile(editor) {
    if (!validEditor(editor, false)) return;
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
      const response = await postJSON(editor.dataset.profilesUrl, {
        analyte,
        name,
        record: recordFromEditor(editor),
      });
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
      applyRecord(editor, created.record);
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

  async function reloadBatch(batchId, {preserveMemo = false} = {}) {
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
      const data = response || {};
      state.notebookVersion = data.notebook_version ?? null;
      setAnalyte(editor, data.analyte || '');
      applyRecord(editor, data.id == null ? emptyRecord() : data.record);
      const refreshMemo = !preserveMemo || state.memoBaselineBatchId !== requestedBatchId;
      if (refreshMemo) {
        assignMemo(editor, data.memo, data.memo_limit);
        state.memoVersion = typeof data.memo_version === 'string' ? data.memo_version : null;
      }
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
      if (refreshMemo) setMemoBaseline(editor, requestedBatchId);
      state.notebookBaseline = notebookFingerprint(editor);
      const message = data.id != null
        ? (editor.dataset.writable === 'true' ? '저장된 배치 기록입니다. 수정 후 새 판본으로 저장할 수 있습니다.' : '저장된 배치 기록입니다.')
        : (data.memo ? '이 배치에는 자유 메모만 저장되어 있습니다.' : '이 배치에 저장된 연구노트가 없습니다.');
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
    const preserveDraft = isUpload && recordHasMeaningfulData(recordFromEditor(editor));
    state.loadFailed = false;
    state.profileSaveSequence += 1;
    setStatus(editor, analyte ? '분석 대상 기록을 불러오는 중입니다.' : UPLOAD_GUIDANCE);
    const pending = loadCompanyNotebook(editor, analyte, isUpload);
    state.pendingLoad = pending;
    setProfileLoadPending(editor, true);
    try {
      const applied = await pending;
      if (state.pendingLoad !== pending || !applied) return;
      if (isUpload) {
        if (!analyte) {
          setStatus(editor, UPLOAD_GUIDANCE);
        } else if (state.recentRecord) {
          setStatus(
            editor,
            preserveDraft
              ? '입력한 연구노트 초안을 유지했습니다. 최근 기록은 미리보기에서 명시적으로 적용할 수 있습니다.'
              : '최근 실제 배치 기록을 미리보기에 불러왔습니다. 최근 기록 적용을 누르기 전에는 새 배치에 포함되지 않습니다.'
          );
        } else {
          setStatus(
            editor,
            preserveDraft
              ? '입력한 연구노트 초안을 유지했습니다. 이 분석 대상의 최근 실제 배치 기록은 없습니다.'
              : '이 분석 대상의 최근 실제 배치 기록이 없습니다. 빈 연구노트에서 직접 입력하세요.'
          );
        }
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
    const state = editorState(editor);
    const configuredLimit = Number(editor.dataset.memoLimit);
    if (Number.isSafeInteger(configuredLimit) && configuredLimit > 0) {
      state.defaultMemoLimit = configuredLimit;
      state.memoLimit = configuredLimit;
    }
    applyRecord(editor, emptyRecord());
    assignMemo(editor, '', state.defaultMemoLimit);
    updateAnalyteOther(editor);
    if (editor.dataset.notebookEditor === 'upload') setStatus(editor, UPLOAD_GUIDANCE);
    editor.querySelector('[data-batch-memo]')?.addEventListener('input', () => validateMemo(editor));
    const panel = editor.closest('details');
    panel?.addEventListener('toggle', () => {
      if (panel.open) resizeReadonlyMemo(editor);
    });
    if (editor.querySelector('[data-batch-memo][readonly]')) {
      window.addEventListener('resize', () => resizeReadonlyMemo(editor));
    }
    editor.querySelector('[data-notebook-analyte]').addEventListener('change', () => {
      updateAnalyteOther(editor);
      refreshAnalyte(editor);
    });
    editor.querySelector('[data-notebook-analyte-other]').addEventListener('change', () => refreshAnalyte(editor));
    editor.querySelector('[data-notebook-profile]').addEventListener('change', event => {
      const record = editorState(editor).profiles.get(event.target.value);
      if (record) {
        const preset = cloneRecord(record);
        if (editor.dataset.notebookEditor === 'current') {
          const archived = recordFromEditor(editor);
          for (const field of ['sample', 'program', 'steps']) preset[field] = archived[field];
          for (const [index, well] of preset.wells.entries()) {
            const existing = archived.wells[index];
            if (well.unit !== existing.unit && existing.unit) well.volume = existing.volume;
            well.unit = existing.unit;
            well.notes = existing.notes;
          }
        }
        applyRecord(editor, preset);
        setStatus(editor, '선택한 프로파일 판본의 저장 값을 불러왔습니다.');
      }
    });
    editor.querySelector('[data-notebook-apply-recent]')?.addEventListener('click', () => {
      if (!state.recentRecord) return;
      applyRecord(editor, state.recentRecord);
      setStatus(editor, '최근 실제 배치 기록을 현재 입력값에 적용했습니다.');
    });
    for (const input of editor.querySelectorAll('[data-well-field="volume"]')) {
      input.addEventListener('input', () => {
        const well = input.closest('[data-well-row]')?.dataset.wellRow;
        if (!well) return;
        state.editedVolumeWells.add(well);
        const saved = state.baseRecord?.wells.find(item => item.well === well);
        const volume = numericValue(input);
        const unit = volumeUnit(state, saved, volume);
        setVolumeUnitText(input.closest('[data-well-row]').querySelector('[data-well-readonly="unit"]'), saved, volume, unit);
      });
    }
    editor.querySelector('[data-notebook-apply-suggestion]')?.addEventListener('click', () => {
      const steps = recordFromEditor(editor).steps;
      if (steps.length) return;
      renderSteps(editor, SUGGESTED_STEPS.map(well => ({well, notes: ''})));
      setStatus(editor, '제안 순서를 실제 수행 기록에 적용했습니다.');
    });
    for (const button of editor.querySelectorAll('[data-notebook-append-step]')) {
      button.addEventListener('click', () => {
        const well = button.dataset.notebookAppendStep;
        if (!APPENDABLE_WELLS.has(well)) return;
        const steps = recordFromEditor(editor).steps;
        if (steps.length >= 1000) {
          setStatus(editor, '수행 이력은 최대 1000개까지 기록할 수 있습니다.', true);
          return;
        }
        steps.push({well, notes: ''});
        renderSteps(editor, steps);
      });
    }
    editor.querySelector('[data-notebook-save-record]')?.addEventListener('click', () => saveRecord(editor));
    editor.querySelector('[data-notebook-save-profile]')?.addEventListener('click', () => saveProfile(editor));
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
        if (current && batchIds.includes(Number(current))) await reloadBatch(current, {preserveMemo: true});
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
      if (!editor) return {memo: '', notebook: null};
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
      validateMemo(editor);
      if (!validEditor(editor)) throw new Error('새 배치 연구노트 입력값을 확인하세요.');
      const notebook = notebookPayload(editor);
      if (!notebook && recordHasMeaningfulData(recordFromEditor(editor))) {
        setStatus(editor, '기록을 보관하려면 분석 대상을 선택하거나 직접 입력하세요.', true);
        throw new Error('연구노트 기록의 분석 대상을 선택하세요.');
      }
      return {
        memo: editor.querySelector('[data-batch-memo]')?.value || '',
        notebook,
      };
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
      state.notebookVersion = null;
      state.loadSequence += 1;
      state.profileSaveSequence += 1;
      state.pendingLoad = null;
      state.loadFailed = false;
      state.uploadLocked = false;
      state.creatingBatch = false;
      state.pendingProfileSave = null;
      setProfileLoadPending(editor, false);
      editor.querySelector('[data-notebook-controls]').disabled = false;
      setAnalyte(editor, '');
      populateProfiles(editor, []);
      renderRecentPreview(editor, null);
      applyRecord(editor, emptyRecord());
      assignMemo(editor, '', state.defaultMemoLimit);
      state.memoBaseline = '';
      state.memoBaselineBatchId = null;
      state.memoVersion = null;
      state.notebookBaseline = '';
      const name = editor.querySelector('[data-notebook-profile-name]');
      if (name) name.value = '';
      setStatus(editor, UPLOAD_GUIDANCE);
    },
  };
})();
