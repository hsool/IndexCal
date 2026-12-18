(() => {
  'use strict';

  const csrf = document.querySelector('#shared-csrf, #notebook-csrf')?.value || '';
  const reviewPanel = document.querySelector('#batch-review-panel');
  const archive = document.querySelector('#shared-archive');
  const numberFormat = new Intl.NumberFormat('ko-KR', {maximumFractionDigits: 4});
  const dateTimeFormat = new Intl.DateTimeFormat('ko-KR', {
    timeZone: 'Asia/Seoul', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  });

  function element(tag, text = '', className = '') {
    const item = document.createElement(tag);
    if (className) item.className = className;
    item.textContent = text;
    return item;
  }

  function replaceId(template, id) {
    return template.replace(/\/0(?=\/|$)/, `/${id}`);
  }

  function positiveId(value) {
    const id = Number(value);
    return Number.isSafeInteger(id) && id > 0 ? id : null;
  }

  function displayValue(value) {
    if (value === null || value === undefined || value === '') return '—';
    return String(value);
  }

  function sampleSummary(record) {
    const parts = [['sample_type', '종류'], ['sample_id', 'ID'], ['sample_lot', '로트']]
      .filter(([key]) => typeof record[key] === 'string' && record[key])
      .map(([key, label]) => `${label}: ${record[key]}`);
    const original = typeof record.sample === 'string' ? record.sample : '';
    return {label: parts.join(' · ') || original || '기록 없음', legacy: parts.length ? original : ''};
  }

  window.IndexCalSharedSample = sampleSummary;

  function formatNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) ? numberFormat.format(value) : '—';
  }

  function formatConcentration(value) {
    return typeof value === 'number' && Number.isFinite(value) ? String(value) : '—';
  }

  function formatTime(value) {
    if (!value) return '—';
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? String(value) : dateTimeFormat.format(date);
  }

  function setStatus(output, message, failed = false) {
    if (!output) return;
    output.textContent = message;
    output.classList.toggle('warn', failed);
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

  function postJSON(url, payload) {
    return requestJSON(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
      body: JSON.stringify(payload),
    });
  }

  if (reviewPanel) {
    const itemsBody = reviewPanel.querySelector('[data-review-items]');
    const stateChip = reviewPanel.querySelector('[data-review-state]');
    const analyteLabel = reviewPanel.querySelector('[data-review-analyte]');
    const status = reviewPanel.querySelector('[data-review-status]');
    const reviewButton = reviewPanel.querySelector('[data-review-submit]');
    const shareButton = reviewPanel.querySelector('[data-share-submit]');
    const refreshButton = reviewPanel.querySelector('[data-review-refresh]');
    const activeSection = reviewPanel.querySelector('[data-active-copy-section]');
    const activeCopies = reviewPanel.querySelector('[data-active-copies]');
    let reviewData = null;
    let loadSequence = 0;
    let busy = false;
    let loading = false;
    let reviewDirty = false;
    let pendingChangeBatchId = null;
    let pendingChangeCount = 0;

    function updateReviewButtons() {
      const succeeded = reviewData?.items?.some(item => item.status === 'succeeded') || false;
      const locked = busy || loading || reviewData?.busy === true;
      for (const input of itemsBody.querySelectorAll('[data-review-include]')) {
        input.disabled = locked || input.dataset.reviewEligible !== 'true';
      }
      for (const input of itemsBody.querySelectorAll('[data-review-reason]')) {
        const include = input.closest('tr')?.querySelector('[data-review-include]');
        input.disabled = locked || include?.checked === true;
      }
      for (const input of itemsBody.querySelectorAll('[data-share-item]')) {
        input.disabled = locked || reviewDirty || input.dataset.shareEligible !== 'true';
      }
      const selected = itemsBody.querySelector('[data-share-item]:checked:not(:disabled)');
      reviewButton.disabled = locked || !reviewData?.analyte || !succeeded;
      shareButton.disabled = locked || reviewDirty || reviewData?.visibility !== 'public' ||
        !reviewData?.current || !selected;
      refreshButton.disabled = busy || loading;
      for (const button of activeCopies.querySelectorAll('[data-withdraw-submit]')) {
        button.disabled = busy || loading;
      }
    }

    function currentBatchId() {
      return positiveId(reviewPanel.dataset.batchId);
    }

    function mutationContext() {
      const batchId = currentBatchId();
      return batchId ? {batchId, generation: loadSequence} : null;
    }

    function mutationIsCurrent(context) {
      return context && currentBatchId() === context.batchId && loadSequence === context.generation;
    }

    function finishMutation(context, refreshed = false) {
      if (mutationIsCurrent(context)) {
        busy = false;
        updateReviewButtons();
      } else if (!refreshed && currentBatchId() === context.batchId && pendingChangeCount === 0) {
        loadReview(context.batchId);
      }
    }

    function markReviewDirty() {
      if (!reviewData || busy || loading || reviewDirty) return;
      reviewDirty = true;
      stateChip.textContent = reviewData.review_id
        ? `검토 #${reviewData.review_id} · 변경 저장 안 됨`
        : '검토 변경 · 저장 안 됨';
      stateChip.className = 'chip warn';
      setStatus(status, '검토 승인 또는 제외 사유 변경 사항이 저장되지 않았습니다. 검토 완료 후 등록하세요.', true);
      updateReviewButtons();
    }

    function makeReviewCell(item, data) {
      const cell = element('td');
      const input = document.createElement('input');
      input.type = 'checkbox';
      input.dataset.reviewInclude = '';
      input.dataset.reviewEligible = String(item.status === 'succeeded');
      input.value = item.item_id;
      input.setAttribute('aria-label', `${displayValue(item.filename)} 검토 승인`);
      input.disabled = item.status !== 'succeeded';
      input.checked = item.status === 'succeeded' && (data.review_id ? item.approved === true : true);
      cell.append(input);
      return {cell, input};
    }

    function renderActiveCopies(copies) {
      activeCopies.replaceChildren();
      const rows = Array.isArray(copies)
        ? copies.filter(copy => positiveId(copy?.id))
        : [];
      activeSection.hidden = rows.length === 0;
      for (const copy of rows) {
        const id = positiveId(copy.id);
        const row = element('div', '', 'shared-copy-withdraw');
        const identity = element('div', '', 'shared-copy-identity');
        identity.append(element('strong', `공동 사본 #${id} · ${displayValue(copy.filename)}`));
        identity.append(element(
          'small',
          `source #${displayValue(copy.source_id)} · run #${displayValue(copy.run_id)}`,
          'muted',
        ));
        row.append(identity);
        const reason = document.createElement('input');
        reason.type = 'text';
        reason.maxLength = 4000;
        reason.placeholder = '철회 사유';
        reason.setAttribute('aria-label', `공동 사본 #${id} ${displayValue(copy.filename)} 철회 사유`);
        const button = element('button', '사본 철회', 'danger-button');
        button.type = 'button';
        button.dataset.withdrawSubmit = String(id);
        button.addEventListener('click', async () => {
          const message = reason.value.trim();
          if (!message) {
            setStatus(status, '철회 사유를 입력하세요.', true);
            reason.focus();
            return;
          }
          const context = mutationContext();
          if (busy || loading || !context) return;
          busy = true;
          updateReviewButtons();
          setStatus(status, `공동 사본 #${id}을 철회하는 중입니다.`);
          let refreshed = false;
          try {
            await postJSON(replaceId(reviewPanel.dataset.withdrawUrlTemplate, id), {reason: message});
            if (!mutationIsCurrent(context)) return;
            busy = false;
            refreshed = true;
            await loadReview(context.batchId, `공동 사본 #${id}을 철회했습니다.`);
          } catch (error) {
            if (mutationIsCurrent(context)) setStatus(status, error.message, true);
          } finally {
            finishMutation(context, refreshed);
          }
        });
        row.append(reason, button);
        activeCopies.append(row);
      }
    }

    function renderReview(data, message = '') {
      reviewData = data;
      reviewDirty = false;
      itemsBody.replaceChildren();
      stateChip.className = 'chip';
      if (data.review_id && data.current) {
        stateChip.textContent = `검토 #${data.review_id} · 최신`;
        stateChip.classList.add('good');
      } else if (data.review_id) {
        stateChip.textContent = `검토 #${data.review_id} · 재검토 필요`;
        stateChip.classList.add('warn');
      } else {
        stateChip.textContent = '검토 전';
      }
      analyteLabel.textContent = data.analyte ? `분석 대상 · ${data.analyte}` : '분석 대상 미분류';
      reviewButton.textContent = data.review_id ? '현재 목록 다시 검토' : '현재 목록 검토 완료';

      const items = Array.isArray(data.items) ? data.items : [];
      const activeSourceIds = new Set(
        (Array.isArray(data.active_copies) ? data.active_copies : [])
          .map(copy => positiveId(copy?.source_id))
          .filter(Boolean),
      );
      if (!items.length) {
        const row = document.createElement('tr');
        const cell = element('td', '검토할 분석 파일이 없습니다.', 'shared-empty');
        cell.colSpan = 6;
        row.append(cell);
        itemsBody.append(row);
      }

      for (const item of items) {
        const row = document.createElement('tr');
        row.dataset.itemId = item.item_id;
        const approval = makeReviewCell(item, data);
        row.append(approval.cell);
        row.append(element('td', displayValue(item.filename), 'shared-filename'));
        row.append(element('td', `source #${displayValue(item.source_id)} · run #${displayValue(item.run_id)}`));
        const state = item.status === 'succeeded' ? '완료' : displayValue(item.status);
        const stateCell = element('td');
        const stateLabel = element('span', state, `chip ${item.status === 'succeeded' ? 'good' : 'warn'}`);
        stateCell.append(stateLabel);
        row.append(stateCell);

        const reasonCell = element('td');
        if (item.status === 'succeeded') {
          const reason = document.createElement('input');
          reason.type = 'text';
          reason.maxLength = 4000;
          reason.dataset.reviewReason = '';
          reason.value = item.reason || '';
          reason.placeholder = '제외할 때 사유 입력';
          reason.setAttribute('aria-label', `${displayValue(item.filename)} 제외 사유`);
          reason.disabled = approval.input.checked;
          approval.input.addEventListener('change', () => {
            reason.disabled = approval.input.checked;
            if (!approval.input.checked) reason.focus();
            markReviewDirty();
          });
          reason.addEventListener('input', markReviewDirty);
          reasonCell.append(reason);
        } else {
          reasonCell.textContent = displayValue(item.reason);
        }
        row.append(reasonCell);

        const shareCell = element('td');
        const share = document.createElement('input');
        share.type = 'checkbox';
        share.dataset.shareItem = '';
        share.value = item.item_id;
        const activeSource = activeSourceIds.has(positiveId(item.source_id));
        share.dataset.shareEligible = String(
          data.current && item.approved === true && !activeSource && data.visibility === 'public',
        );
        share.disabled = share.dataset.shareEligible !== 'true';
        if (activeSource) share.title = '같은 원본의 활성 공동 사본이 이미 등록되어 있습니다.';
        share.setAttribute('aria-label', `${displayValue(item.filename)} 공동 등록 선택`);
        share.addEventListener('change', updateReviewButtons);
        shareCell.append(share);
        row.append(shareCell);
        itemsBody.append(row);
      }

      renderActiveCopies(data.active_copies);
      if (data.busy) {
        setStatus(status, '분석 작업이 진행 중입니다. 작업이 끝난 뒤 새로고침하여 검토하세요.', true);
      } else if (data.visibility !== 'public') {
        setStatus(status, '숨긴 배치는 공동 자료로 등록할 수 없습니다. 배치를 공개한 뒤 새로고침하세요.', true);
      } else if (message) {
        setStatus(status, message);
      } else if (!data.analyte) {
        setStatus(status, '배치 연구노트에서 분석 대상을 저장한 뒤 검토하세요.', true);
      } else if (data.review_id && !data.current) {
        setStatus(status, '배치 내용이 변경되었습니다. 현재 목록을 다시 검토해야 등록할 수 있습니다.', true);
      } else if (!items.length) {
        setStatus(status, '분석 완료 파일이 생기면 새로고침하세요.');
      } else {
        setStatus(status, '');
      }
      updateReviewButtons();
    }

    function clearRenderedReview(stateText) {
      reviewData = null;
      reviewDirty = false;
      itemsBody.replaceChildren();
      const row = document.createElement('tr');
      const cell = element('td', stateText, 'shared-empty');
      cell.colSpan = 6;
      row.append(cell);
      itemsBody.append(row);
      stateChip.className = 'chip';
      stateChip.textContent = stateText;
      analyteLabel.textContent = '';
      reviewButton.textContent = '현재 목록 검토 완료';
      activeCopies.replaceChildren();
      activeSection.hidden = true;
    }

    async function loadReview(batchValue, message = '') {
      const batchId = positiveId(batchValue);
      const sequence = ++loadSequence;
      busy = false;
      loading = Boolean(batchId);
      if (pendingChangeBatchId !== batchId) {
        pendingChangeBatchId = null;
        pendingChangeCount = 0;
      }
      if (!batchId) {
        clearRenderedReview('불러올 배치가 없습니다.');
        reviewPanel.dataset.batchId = '';
        reviewPanel.hidden = true;
        loading = false;
        return;
      }
      reviewPanel.dataset.batchId = String(batchId);
      reviewPanel.hidden = false;
      clearRenderedReview('불러오는 중');
      setStatus(status, `배치 #${batchId} 검토 상태를 불러오는 중입니다.`);
      updateReviewButtons();
      try {
        const data = await requestJSON(replaceId(reviewPanel.dataset.reviewUrlTemplate, batchId));
        if (sequence !== loadSequence || reviewPanel.dataset.batchId !== String(batchId)) return;
        renderReview(data, message);
      } catch (error) {
        if (sequence !== loadSequence || currentBatchId() !== batchId) return;
        stateChip.className = 'chip warn';
        stateChip.textContent = '불러오기 실패';
        setStatus(status, error.message, true);
      } finally {
        if (sequence === loadSequence && currentBatchId() === batchId) {
          loading = false;
          updateReviewButtons();
        }
      }
    }

    refreshButton.addEventListener('click', () => loadReview(reviewPanel.dataset.batchId));

    reviewButton.addEventListener('click', async () => {
      const context = mutationContext();
      if (busy || loading || reviewData?.busy || !reviewData || !context) return;
      const excluded = [];
      let approvedCount = 0;
      for (const row of itemsBody.querySelectorAll('tr[data-item-id]')) {
        const include = row.querySelector('[data-review-include]');
        if (!include || include.disabled) continue;
        if (include.checked) {
          approvedCount += 1;
          continue;
        }
        const reason = row.querySelector('[data-review-reason]');
        const text = reason?.value.trim() || '';
        if (!text) {
          setStatus(status, '제외한 파일마다 사유를 입력하세요.', true);
          reason?.focus();
          return;
        }
        excluded.push({item_id: positiveId(row.dataset.itemId), reason: text});
      }
      if (!approvedCount) {
        setStatus(status, '공동 등록 검토에는 승인된 성공 파일이 하나 이상 필요합니다.', true);
        return;
      }
      busy = true;
      updateReviewButtons();
      setStatus(status, '현재 배치 목록을 검토 완료하는 중입니다.');
      try {
        const data = await postJSON(
          replaceId(reviewPanel.dataset.reviewUrlTemplate, context.batchId),
          {excluded, review_token: reviewData.review_token},
        );
        if (!mutationIsCurrent(context)) return;
        renderReview(data, '현재 배치 목록의 검토를 완료했습니다. 등록할 승인 자료를 선택하세요.');
      } catch (error) {
        if (mutationIsCurrent(context)) setStatus(status, error.message, true);
      } finally {
        finishMutation(context);
      }
    });

    shareButton.addEventListener('click', async () => {
      const context = mutationContext();
      if (
        busy || loading || reviewDirty || reviewData?.busy || reviewData?.visibility !== 'public' ||
        !reviewData?.current || !context
      ) return;
      const itemIds = [...itemsBody.querySelectorAll('[data-share-item]:checked:not(:disabled)')]
        .map(input => positiveId(input.value)).filter(Boolean);
      if (!itemIds.length) {
        setStatus(status, '등록할 승인 자료를 선택하세요.', true);
        return;
      }
      busy = true;
      updateReviewButtons();
      setStatus(status, `승인 자료 ${itemIds.length}개를 공동 자료로 등록하는 중입니다.`);
      let refreshed = false;
      try {
        await postJSON(replaceId(reviewPanel.dataset.shareUrlTemplate, context.batchId), {
          review_id: positiveId(reviewData.review_id), item_ids: itemIds,
        });
        if (!mutationIsCurrent(context)) return;
        busy = false;
        refreshed = true;
        await loadReview(context.batchId, `승인 자료 ${itemIds.length}개를 공동 자료로 등록했습니다.`);
      } catch (error) {
        if (mutationIsCurrent(context)) setStatus(status, error.message, true);
      } finally {
        finishMutation(context, refreshed);
      }
    });

    const currentEditor = document.querySelector('[data-notebook-editor="current"]');
    document.addEventListener('indexcal:review-change', event => {
      const batchId = positiveId(event.detail?.batchId);
      const pending = event.detail?.pending;
      const displayedBatchId = positiveId(currentEditor?.dataset.batchId) || currentBatchId();
      if (!batchId || displayedBatchId !== batchId || typeof pending !== 'boolean') return;
      if (pending) {
        reviewPanel.dataset.batchId = String(batchId);
        reviewPanel.hidden = false;
        if (pendingChangeBatchId !== batchId) {
          pendingChangeBatchId = batchId;
          pendingChangeCount = 0;
        }
        pendingChangeCount += 1;
        loadSequence += 1;
        busy = false;
        loading = true;
        clearRenderedReview('변경 중');
        setStatus(status, `배치 #${batchId} 내용이 변경되는 중입니다. 완료 후 검토 상태를 다시 불러옵니다.`);
        updateReviewButtons();
        return;
      }
      if (pendingChangeBatchId === batchId && pendingChangeCount > 0) {
        pendingChangeCount -= 1;
        if (pendingChangeCount > 0) return;
      }
      pendingChangeBatchId = null;
      pendingChangeCount = 0;
      loadReview(batchId);
    });

    if (currentEditor) {
      const syncBatch = () => {
        const editorBatch = currentEditor.dataset.batchId || '';
        if (editorBatch !== reviewPanel.dataset.batchId) loadReview(editorBatch);
      };
      new MutationObserver(syncBatch).observe(currentEditor, {
        attributes: true, attributeFilter: ['data-batch-id'],
      });
      loadReview(currentEditor.dataset.batchId || reviewPanel.dataset.batchId);
    } else {
      loadReview(reviewPanel.dataset.batchId);
    }
  }

  if (archive) {
    const analyteFilter = document.querySelector('#shared-analyte-filter');
    const concentrationFilter = document.querySelector('#shared-concentration-filter');
    const laboratoryFilter = document.querySelector('#shared-laboratory-filter');
    const count = archive.querySelector('[data-shared-count]');
    const status = archive.querySelector('[data-shared-status]');
    const rowsBody = archive.querySelector('[data-shared-rows]');
    const empty = archive.querySelector('[data-shared-empty]');
    const detail = archive.querySelector('[data-shared-detail]');
    const detailTitle = archive.querySelector('[data-detail-title]');
    const detailAnalyte = archive.querySelector('[data-detail-analyte]');
    const detailDownload = archive.querySelector('[data-detail-download]');
    const detailSummary = archive.querySelector('[data-detail-summary]');
    const detailMetrics = archive.querySelector('[data-detail-metrics]');
    const detailNotebook = archive.querySelector('[data-detail-notebook]');
    const detailResult = archive.querySelector('[data-detail-result]');
    const detailProvenance = archive.querySelector('[data-detail-provenance]');
    const initialAnalyte = new URL(window.location.href).searchParams.get('analyte') || '';
    let listSequence = 0;
    let detailSequence = 0;
    let selectedId = null;
    let listLoading = false;
    let listPhase = 'loading';
    let visibleRows = [];

    function measurementPresentation(snapshot) {
      const measurementTime = typeof snapshot?.measurement_time === 'string'
        ? snapshot.measurement_time.trim() : '';
      if (snapshot?.measurement_time_status === 'known' && measurementTime) {
        const timezone = typeof snapshot.measurement_timezone === 'string' && snapshot.measurement_timezone
          ? `시간대 ${snapshot.measurement_timezone}` : '시간대 기록됨';
        return {value: measurementTime.replace('T', ' '), state: timezone, status: 'known'};
      }
      if (snapshot?.measurement_time_status === 'timezone_unknown' && measurementTime) {
        return {value: measurementTime.replace('T', ' '), state: '시간대 미상', status: 'timezone_unknown'};
      }
      return {value: '측정 시각 미상', state: '', status: 'time_unknown'};
    }

    function frozenBasis(snapshot) {
      const method = typeof snapshot?.method_version === 'string' ? snapshot.method_version.trim() : '';
      const frozenParameters = snapshot?.shared_snapshot_version === 2 &&
        typeof snapshot.alpha === 'number' && Number.isFinite(snapshot.alpha) &&
        typeof snapshot.gamma === 'number' && Number.isFinite(snapshot.gamma) &&
        typeof snapshot.soft_lambda === 'number' && Number.isFinite(snapshot.soft_lambda) && Boolean(method);
      const known = frozenParameters && positiveId(snapshot.basis_id) !== null;
      if (frozenParameters && !known) {
        return {
          known: false,
          label: `기준 ID 미상 · α ${formatNumber(snapshot.alpha)} · γ ${formatNumber(snapshot.gamma)} · λ ${formatNumber(snapshot.soft_lambda)} · ${method}`,
        };
      }
      if (!known) return {known: false, label: '계산 기준 미상'};
      return {
        known: true,
        label: `기준 #${snapshot.basis_id} · α ${formatNumber(snapshot.alpha)} · γ ${formatNumber(snapshot.gamma)} · λ ${formatNumber(snapshot.soft_lambda)} · ${method}`,
      };
    }

    function publishArchiveState(phase = 'ready') {
      listPhase = phase;
      document.dispatchEvent(new CustomEvent('indexcal:shared-records', {
        detail: {
          phase,
          analyte: analyteFilter.value,
          rows: [...visibleRows],
          filters: currentFilters(),
        },
      }));
    }

    function addDefinition(container, label, value) {
      const group = document.createElement('dl');
      group.append(element('dt', label), element('dd', displayValue(value)));
      container.append(group);
    }

    function addMetric(label, value, information = '') {
      const row = document.createElement('tr');
      const heading = element('th', label);
      heading.scope = 'row';
      row.append(heading, element('td', formatNumber(value), 'num'), element('td', information || '—', 'muted'));
      detailMetrics.append(row);
    }

    function updateSelectedRow() {
      for (const row of rowsBody.querySelectorAll('tr[data-copy-id]')) {
        row.classList.toggle('selected', positiveId(row.dataset.copyId) === selectedId);
      }
    }

    function closeDetail() {
      selectedId = null;
      detailSequence += 1;
      detail.hidden = true;
      updateSelectedRow();
    }

    function renderDetail(row, snapshot) {
      const copyId = positiveId(row.id);
      const result = snapshot?.result && typeof snapshot.result === 'object' ? snapshot.result : {};
      const experimental = snapshot?.experimental && typeof snapshot.experimental === 'object' ? snapshot.experimental : {};
      const notebook = snapshot?.notebook && typeof snapshot.notebook === 'object' ? snapshot.notebook : {};
      const record = notebook.record && typeof notebook.record === 'object' ? notebook.record : {};
      const measurement = measurementPresentation(snapshot);
      const basis = frozenBasis(snapshot);
      const hasFrozenParameters = snapshot.shared_snapshot_version === 2 &&
        typeof snapshot.alpha === 'number' && Number.isFinite(snapshot.alpha) &&
        typeof snapshot.gamma === 'number' && Number.isFinite(snapshot.gamma) &&
        typeof snapshot.soft_lambda === 'number' && Number.isFinite(snapshot.soft_lambda) &&
        typeof snapshot.method_version === 'string' && Boolean(snapshot.method_version.trim());

      detailTitle.textContent = `등록 사본 #${copyId} · ${displayValue(snapshot.filename)}`;
      detailAnalyte.textContent = displayValue(row.analyte || notebook.analyte);
      detailDownload.href = replaceId(archive.dataset.downloadUrlTemplate, copyId);
      detailSummary.replaceChildren();
      addDefinition(detailSummary, '분석 대상', row.analyte || notebook.analyte);
      addDefinition(detailSummary, '측정 시각', `${measurement.value}${measurement.state ? ` · ${measurement.state}` : ''}`);
      addDefinition(detailSummary, '연구실', snapshot.company_name || `회사 #${row.company_id}`);
      addDefinition(detailSummary, '출처', `batch #${displayValue(snapshot.batch_id)} · source #${displayValue(snapshot.source_id)} · run #${displayValue(snapshot.run_id)}`);
      addDefinition(detailSummary, '파일', snapshot.filename);
      addDefinition(detailSummary, 'SHA-256', row.sha256);
      addDefinition(detailSummary, '기기 · 채널', `${displayValue(snapshot.serial)} · ${displayValue(snapshot.channel)}`);
      addDefinition(detailSummary, '농도', `${formatConcentration(snapshot.concentration)} ${displayValue(snapshot.unit)}`);
      addDefinition(detailSummary, '등록 시각 (KST)', formatTime(snapshot.registered_at || row.created_at));
      addDefinition(detailSummary, '분석 판본', snapshot.version);
      addDefinition(detailSummary, '등록 계산 기준', basis.label);

      detailMetrics.replaceChildren();
      addMetric('NormRSF', result.index_original, `등록 당시 분석 ${displayValue(snapshot.version)}`);
      addMetric('K-adj RSF', experimental.index_k_adjusted, hasFrozenParameters
        ? `등록 당시 γ ${formatNumber(snapshot.gamma)} · ${displayValue(snapshot.method_version)}` : '등록 계산 기준 미상');
      addMetric('Soft-K RSF', experimental.index_soft_k, hasFrozenParameters
        ? `등록 당시 λ ${formatNumber(snapshot.soft_lambda)} · ${displayValue(snapshot.method_version)}` : '등록 계산 기준 미상');
      addMetric('ΔT50', result.index_t50, hasFrozenParameters
        ? `등록 당시 α ${formatNumber(snapshot.alpha)} · ${displayValue(snapshot.alpha_mode)}` : '등록 계산 기준 미상');
      addMetric('ΔAUC', result.index_auc, '등록 당시 참고 지표');

      detailNotebook.replaceChildren();
      const {label, legacy} = sampleSummary(record);
      addDefinition(detailNotebook, '시료 종류 · ID · 로트', label);
      if (legacy) addDefinition(detailNotebook, '이전 시료 기록', legacy);
      addDefinition(detailNotebook, '검출용 항체', record.detector);
      const detectorConcentration = record.detector_concentration === null || record.detector_concentration === undefined
        ? '—' : `${record.detector_concentration} ${displayValue(record.detector_unit)}`;
      addDefinition(detailNotebook, '검출용 항체 농도', detectorConcentration);
      addDefinition(detailNotebook, '프로그램 명칭 · 버전', record.program);
      addDefinition(detailNotebook, '공개 메모', snapshot.batch_memo);

      detailResult.textContent = JSON.stringify(result, null, 2);
      detailProvenance.textContent = JSON.stringify({
        shared_snapshot_version: snapshot.shared_snapshot_version,
        alpha: snapshot.alpha,
        alpha_mode: snapshot.alpha_mode,
        gamma: snapshot.gamma,
        soft_lambda: snapshot.soft_lambda,
        method_version: snapshot.method_version,
        basis_id: snapshot.basis_id,
        revision_id: snapshot.revision_id,
        version: snapshot.version,
        measurement_time: snapshot.measurement_time,
        measurement_timezone: snapshot.measurement_timezone,
        measurement_time_status: snapshot.measurement_time_status,
        repairs: snapshot.repairs,
        registered_at: snapshot.registered_at,
      }, null, 2);
      detail.hidden = false;
      detail.scrollIntoView({block: 'nearest'});
    }

    async function openDetail(row) {
      const copyId = positiveId(row.id);
      if (!copyId) return;
      const sequence = ++detailSequence;
      selectedId = copyId;
      detail.hidden = true;
      updateSelectedRow();
      setStatus(status, `공동 사본 #${copyId} 상세를 불러오는 중입니다.`);
      try {
        const snapshot = await requestJSON(replaceId(archive.dataset.copyUrlTemplate, copyId));
        if (sequence !== detailSequence || selectedId !== copyId) return;
        renderDetail(row, snapshot);
        setStatus(status, '');
      } catch (error) {
        if (sequence !== detailSequence) return;
        setStatus(status, error.message, true);
      }
    }

    function appendMetricSummary(container, label, value) {
      container.append(element('small', `${label} ${formatNumber(value)}`));
    }

    function renderRows(rows) {
      rowsBody.replaceChildren();
      visibleRows = rows;
      empty.hidden = rows.length !== 0;
      for (const row of rows) {
        const snapshot = row.snapshot && typeof row.snapshot === 'object' ? row.snapshot : {};
        const result = snapshot.result && typeof snapshot.result === 'object' ? snapshot.result : {};
        const experimental = snapshot.experimental && typeof snapshot.experimental === 'object' ? snapshot.experimental : {};
        const record = snapshot.notebook?.record && typeof snapshot.notebook.record === 'object'
          ? snapshot.notebook.record : {};
        const measurement = measurementPresentation(snapshot);
        const basis = frozenBasis(snapshot);
        const tableRow = document.createElement('tr');
        tableRow.dataset.copyId = row.id;
        tableRow.append(element('td', displayValue(row.analyte)));

        const measuredAt = element('td');
        measuredAt.dataset.measurementStatus = measurement.status;
        measuredAt.append(element('span', measurement.value));
        if (measurement.state) measuredAt.append(element('small', measurement.state, 'muted'));
        tableRow.append(measuredAt);

        const laboratory = element('td');
        laboratory.append(element('span', displayValue(snapshot.company_name || `회사 #${row.company_id}`)));
        laboratory.append(element('small', `회사 #${displayValue(row.company_id)} · 사본 #${displayValue(row.id)}`, 'muted'));
        tableRow.append(laboratory);

        const notebookSummary = element('td', '', 'shared-notebook-cell');
        const {label} = sampleSummary(record);
        notebookSummary.append(element('span', label));
        if (snapshot.batch_memo) notebookSummary.append(element('small', snapshot.batch_memo, 'muted'));
        tableRow.append(notebookSummary);

        const concentration = element('td', formatConcentration(snapshot.concentration), 'num');
        concentration.append(element('small', displayValue(snapshot.unit), 'muted'));
        tableRow.append(concentration);

        const metrics = element('td', '', 'shared-metrics-cell');
        appendMetricSummary(metrics, 'NormRSF', result.index_original);
        appendMetricSummary(metrics, 'K-adj', experimental.index_k_adjusted);
        appendMetricSummary(metrics, 'Soft-K', experimental.index_soft_k);
        appendMetricSummary(metrics, 'ΔT50', result.index_t50);
        tableRow.append(metrics);

        const basisCell = element('td', basis.label, basis.known ? '' : 'shared-basis-unknown');
        basisCell.dataset.basisStatus = basis.known ? 'known' : 'unknown';
        tableRow.append(basisCell);

        const action = element('td');
        const button = element('button', '상세 · 원본', 'secondary mini');
        button.type = 'button';
        button.addEventListener('click', () => openDetail(row));
        action.append(button);
        tableRow.append(action);
        rowsBody.append(tableRow);
      }
      updateSelectedRow();
      publishArchiveState();
    }

    function concentrationToken(value, unit) {
      return JSON.stringify([value, unit === null || unit === undefined ? null : String(unit)]);
    }

    function selectedConcentration() {
      if (!concentrationFilter.value) return null;
      try {
        const parsed = JSON.parse(concentrationFilter.value);
        if (!Array.isArray(parsed) || parsed.length !== 2 || typeof parsed[0] !== 'number' || !Number.isFinite(parsed[0])) return null;
        return {value: parsed[0], unit: typeof parsed[1] === 'string' && parsed[1] ? parsed[1] : null};
      } catch {
        return null;
      }
    }

    function currentFilters() {
      const concentration = selectedConcentration();
      return {
        analyte: analyteFilter.value,
        concentration: concentration?.value ?? null,
        unit: concentration?.unit ?? null,
        company_id: positiveId(laboratoryFilter.value),
      };
    }

    function populateAnalytes(analytes, preferred) {
      analyteFilter.replaceChildren(new Option('분석 대상 선택', ''));
      for (const analyte of analytes) {
        if (typeof analyte === 'string' && analyte) analyteFilter.append(new Option(analyte, analyte));
      }
      const selected = preferred || initialAnalyte;
      if (selected && [...analyteFilter.options].some(option => option.value === selected)) {
        analyteFilter.value = selected;
      } else if (analyteFilter.options.length > 1) {
        analyteFilter.selectedIndex = 1;
      }
      return analyteFilter.value;
    }

    function populateConcentrations(options, preferred) {
      concentrationFilter.replaceChildren(new Option('전체 농도', ''));
      for (const option of options) {
        if (!option || typeof option.value !== 'number' || !Number.isFinite(option.value)) continue;
        const unit = typeof option.unit === 'string' && option.unit ? option.unit : null;
        const label = `${formatConcentration(option.value)} ${unit || '단위 미상'}`;
        concentrationFilter.append(new Option(label, concentrationToken(option.value, unit)));
      }
      const preferredAvailable = !preferred ||
        [...concentrationFilter.options].some(option => option.value === preferred);
      if (preferred && preferredAvailable) {
        concentrationFilter.value = preferred;
      }
      concentrationFilter.disabled = listLoading || concentrationFilter.options.length <= 1;
      return preferredAvailable;
    }

    function populateLaboratories(laboratories, preferred) {
      laboratoryFilter.replaceChildren(new Option('전체 연구실', ''));
      for (const laboratory of laboratories) {
        const companyId = positiveId(laboratory?.company_id);
        if (!companyId) continue;
        const name = typeof laboratory.name === 'string' && laboratory.name
          ? laboratory.name : `회사 #${companyId}`;
        laboratoryFilter.append(new Option(name, String(companyId)));
      }
      const preferredAvailable = !preferred ||
        [...laboratoryFilter.options].some(option => option.value === preferred);
      if (preferred && preferredAvailable) {
        laboratoryFilter.value = preferred;
      }
      laboratoryFilter.disabled = listLoading || laboratoryFilter.options.length <= 1;
      return preferredAvailable;
    }

    function updateAddress(filters) {
      const url = new URL(window.location.href);
      for (const key of ['analyte', 'concentration', 'unit', 'company_id']) url.searchParams.delete(key);
      if (filters.analyte) url.searchParams.set('analyte', filters.analyte);
      if (filters.concentration !== null) url.searchParams.set('concentration', String(filters.concentration));
      if (filters.unit) url.searchParams.set('unit', filters.unit);
      if (filters.company_id) url.searchParams.set('company_id', String(filters.company_id));
      history.replaceState(null, '', url);
    }

    async function loadRecords({resetConcentration = false, resetLaboratory = false} = {}) {
      const sequence = ++listSequence;
      const requestedAnalyte = analyteFilter.value;
      const requestedConcentration = resetConcentration ? '' : concentrationFilter.value;
      const requestedLaboratory = resetConcentration || resetLaboratory ? '' : laboratoryFilter.value;
      const concentration = requestedConcentration ? selectedConcentration() : null;
      const url = new URL(archive.dataset.recordsUrl, window.location.href);
      if (requestedAnalyte) url.searchParams.set('analyte', requestedAnalyte);
      if (concentration) {
        url.searchParams.set('concentration', String(concentration.value));
        if (concentration.unit) url.searchParams.set('unit', concentration.unit);
      }
      const companyId = positiveId(requestedLaboratory);
      if (companyId) url.searchParams.set('company_id', String(companyId));

      closeDetail();
      rowsBody.replaceChildren();
      visibleRows = [];
      empty.hidden = true;
      count.textContent = '불러오는 중';
      setStatus(status, '공동 자료를 불러오는 중입니다.');
      listLoading = true;
      analyteFilter.disabled = true;
      concentrationFilter.disabled = true;
      laboratoryFilter.disabled = true;
      publishArchiveState('loading');
      try {
        const data = await requestJSON(url.toString());
        if (sequence !== listSequence) return;
        const analytes = Array.isArray(data.analytes) ? data.analytes : [];
        const resolvedAnalyte = populateAnalytes(analytes, requestedAnalyte);
        if (resolvedAnalyte && resolvedAnalyte !== requestedAnalyte) {
          loadRecords({resetConcentration: true, resetLaboratory: true});
          return;
        }
        const concentrationAvailable = populateConcentrations(
          Array.isArray(data.concentrations) ? data.concentrations : [],
          requestedConcentration,
        );
        if (!concentrationAvailable) {
          laboratoryFilter.value = '';
          updateAddress(currentFilters());
          loadRecords({resetConcentration: true, resetLaboratory: true});
          return;
        }
        const laboratoryAvailable = populateLaboratories(
          Array.isArray(data.laboratories) ? data.laboratories : [],
          requestedLaboratory,
        );
        if (!laboratoryAvailable) {
          updateAddress(currentFilters());
          loadRecords({resetLaboratory: true});
          return;
        }
        const rows = Array.isArray(data.rows) ? data.rows : [];
        renderRows(rows);
        count.textContent = `${rows.length}개 사본`;
        setStatus(status, rows.length ? '' : '선택한 필터에 등록된 자료가 없습니다.');
        updateAddress(currentFilters());
      } catch (error) {
        if (sequence !== listSequence) return;
        rowsBody.replaceChildren();
        visibleRows = [];
        empty.hidden = true;
        count.textContent = '불러오기 실패';
        setStatus(status, error.message, true);
        publishArchiveState('error');
      } finally {
        if (sequence === listSequence) {
          listLoading = false;
          analyteFilter.disabled = false;
          concentrationFilter.disabled = concentrationFilter.options.length <= 1;
          laboratoryFilter.disabled = laboratoryFilter.options.length <= 1;
        }
      }
    }

    analyteFilter.addEventListener('change', () => loadRecords({resetConcentration: true, resetLaboratory: true}));
    concentrationFilter.addEventListener('change', () => loadRecords({resetLaboratory: true}));
    laboratoryFilter.addEventListener('change', () => loadRecords());
    archive.querySelector('[data-detail-close]').addEventListener('click', closeDetail);
    window.IndexCalSharedRecords = Object.freeze({
      getState: () => ({
        phase: listPhase,
        analyte: analyteFilter.value,
        rows: [...visibleRows],
        filters: currentFilters(),
      }),
    });
    loadRecords({resetConcentration: true, resetLaboratory: true});
  }
})();
