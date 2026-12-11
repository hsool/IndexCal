(() => {
  const form = document.querySelector('#upload-form');
  if (!form) return;
  const input = document.querySelector('#log-files');
  const table = document.querySelector('#file-options');
  const template = document.querySelector('#file-option-template');
  const drop = document.querySelector('#drop-zone');
  const count = document.querySelector('#upload-count');
  const progress = document.querySelector('#upload-progress');
  const status = document.querySelector('#upload-status');
  const retry = document.querySelector('#retry-failed');
  const submit = document.querySelector('#analysis-submit');
  const reset = document.querySelector('#new-upload');
  const sortQueue = document.querySelector('#sort-queue');
  const csrf = form.querySelector('input[name=csrf_token]').value;
  const memoForm = document.querySelector('#batch-memo-form');
  const visibilityForm = document.querySelector('#batch-visibility-form');
  const visibilityToggle = document.querySelector('#batch-visibility-toggle');
  const newMemo = document.querySelector('#new-batch-memo');
  const savedMemo = document.querySelector('#saved-memo');
  const memoStatus = document.querySelector('#memo-status');
  const maxFile = 2 * 1024 * 1024, maxBytes = 20 * 1024 * 1024, maxFiles = 20, maxItems = 500;
  const queue = [];
  let busy = false, uncertain = false, activeBatchId = null;
  let savingMemo = false;
  let displayedBatchId = Number(form.dataset.batchId) || null;
  const labels = {pending:'대기',running:'분석 중',succeeded:'완료',failed:'실패',interrupted:'중단',uncertain:'상태 확인 필요'};
  const retryable = item => ['failed','interrupted'].includes(item.state) && item.itemId;
  const itemUrl = bid => form.dataset.itemsUrlTemplate.replace(/\/0\//, `/${bid}/`);
  input.required = false;
  const setStatus = text => { status.textContent = text; };
  const reviewChange = (batchId, pending) => {
    const id = Number(batchId);
    if (Number.isSafeInteger(id) && id > 0) {
      document.dispatchEvent(new CustomEvent('indexcal:review-change', {detail: {batchId: id, pending}}));
    }
  };
  const canEdit = item => !busy && ['pending','failed','interrupted'].includes(item.state);
  const control = (row, key) => row.querySelector(`[data-option="${key}"]`);
  const filenameOrder = new Intl.Collator('en', {numeric: true});
  const logName = /^LOG_(\d+)_CH(\d+)_(\d{8}_\d{6})\.csv$/;
  const compareText = (a,b) => filenameOrder.compare(a,b) || (a < b ? -1 : a > b ? 1 : 0);
  function compareFilenames(a, b) {
    const matchA = logName.exec(a), matchB = logName.exec(b);
    if (Boolean(matchA) !== Boolean(matchB)) return matchA ? -1 : 1;
    if (matchA && matchB) {
      return compareText(matchA[1],matchB[1]) || compareText(matchA[2],matchB[2]) || compareText(matchA[3],matchB[3]);
    }
    return compareText(a,b);
  }
  function options(item) {
    const row = item.element;
    const mode = control(row,'alpha_mode'), revision = control(row,'revision_id'), alpha = control(row,'alpha');
    const enabled = canEdit(item);
    mode.disabled = !enabled;
    control(row,'concentration').disabled = !enabled;
    revision.disabled = !enabled || mode.value !== 'history';
    revision.required = enabled && mode.value === 'history';
    alpha.disabled = !enabled || mode.value !== 'manual';
    alpha.required = enabled && mode.value === 'manual';
    revision.hidden = mode.value !== 'history';
    alpha.hidden = mode.value !== 'manual';
  }
  function identify(item) {
    const match = /^LOG_(\d+)_(CH\d+)_/.exec(item.file?.name || item.filename);
    const key = match ? `${match[1]}_${match[2]}` : '';
    item.element.querySelector('[data-filename]').textContent = item.file?.name || item.filename;
    item.element.querySelector('[data-device]').textContent = match ? `${match[1]} / ${match[2]}` : '—';
    item.element.querySelector('[data-size]').textContent = item.file ? `${(item.file.size/1024).toFixed(1)} KiB` : '—';
    const select = control(item.element,'revision_id');
    for (const option of select.querySelectorAll('[data-channel]')) {
      option.hidden = option.dataset.channel !== key;
      option.disabled = option.hidden;
      if (option.selected && option.hidden) select.value = '';
    }
  }
  function refresh() {
    const finished = queue.filter(i=>['succeeded','failed','interrupted'].includes(i.state)).length;
    const succeeded = queue.filter(i=>i.state==='succeeded').length;
    count.textContent = `${queue.length}개 파일 · 최대 ${maxItems}개/작업`;
    progress.max = Math.max(1, queue.length); progress.value = finished;
    progress.setAttribute('aria-label', `${finished}/${queue.length} 처리 · 성공 ${succeeded}`);
    submit.disabled = busy || savingMemo || uncertain || !queue.some(i=>i.state==='pending' && i.file);
    newMemo.disabled = busy || activeBatchId !== null;
    savedMemo.readOnly = busy || savingMemo;
    memoForm.querySelector('button').disabled = busy || savingMemo;
    visibilityForm.querySelectorAll('button').forEach(button => {button.disabled = busy || savingMemo || !displayedBatchId;});
    const hasRetry = queue.some(retryable) || (queue.length===0&&displayedBatchId&&window.IndexCalDashboard.rows().some(r=>['failed','interrupted'].includes(r.status)));
    retry.hidden = !hasRetry;
    retry.disabled = busy || uncertain || !hasRetry;
    if (reset) reset.disabled = busy;
    input.disabled = busy || uncertain;
    sortQueue.disabled = busy || uncertain || queue.length < 2;
    const bulk = document.querySelector('#bulk-concentration'), apply = document.querySelector('#apply-concentration');
    const editableCount=queue.filter(canEdit).length;
    if(bulk) bulk.disabled=busy || editableCount===0;
    if(apply){apply.disabled=busy || editableCount===0;apply.textContent=`편집 가능한 ${editableCount}개 전체에 적용`;}
    for(const item of queue){
      options(item);
      const cell=item.element.querySelector('[data-status]');
      cell.textContent=labels[item.state] + (item.error ? ` · ${item.error}` : '');
      cell.className=item.state==='succeeded'?'good':item.state==='failed'||item.state==='uncertain'||item.state==='interrupted'?'warn':'muted';
      const remove=item.element.querySelector('[data-remove]');
      remove.hidden=!canEdit(item); remove.disabled=busy; remove.textContent=item.itemId?'파일 교체':'제거';
    }
  }
  function addItem(file, previous=null) {
    const node=template.content.cloneNode(true), row=node.querySelector('tr');
    const item={file,filename:file?.name||previous.filename,element:row,state:previous?previous.status:'pending',itemId:previous?.item_id||null,error:previous?.error||null};
    const concentration=control(row,'concentration'),mode=control(row,'alpha_mode'),revision=control(row,'revision_id'),alpha=control(row,'alpha');
    if(previous){
      concentration.value=previous.concentration??'';
      if(previous.alpha_mode==null){const choice=document.createElement('option');choice.value='';choice.textContent='보정 방식 다시 선택';mode.prepend(choice);mode.required=true;mode.value='';}
      else mode.value=['off','latest','manual','history'].includes(previous.alpha_mode)?previous.alpha_mode:'off';
      revision.value=previous.revision_id??'';alpha.value=previous.alpha??'';
    }
    identify(item);
    mode.addEventListener('change',()=>options(item));
    row.querySelector('[data-remove]').addEventListener('click',()=>{
      if(!canEdit(item))return;
      if(item.itemId){
        const replacement=document.createElement('input');replacement.type='file';replacement.accept='.csv';
        replacement.addEventListener('change',()=>{const f=replacement.files[0];if(!f)return;if(f.size>maxFile){setStatus('파일당 2 MiB까지 지원합니다.');return;}item.file=f;identify(item);refresh();});replacement.click();
      }else{queue.splice(queue.indexOf(item),1);row.remove();refresh();}
    });
    table.append(node);queue.push(item);options(item);
  }
  function addFiles(files) {
    if(busy||uncertain)return;
    let skipped=0;
    for(const file of [...files].sort((a,b)=>compareFilenames(a.name,b.name))){
      if(queue.length>=maxItems||file.size>maxFile||!file.name.toLowerCase().endsWith('.csv')||queue.some(i=>i.file&&i.file.name===file.name&&i.file.size===file.size&&i.file.lastModified===file.lastModified)){skipped++;continue;}
      addItem(file);
    }
    setStatus(skipped?`추가 완료 · 중복, 용량, 형식 또는 작업 한도로 제외된 파일 ${skipped}개`:'파일을 선택했습니다. 농도와 보정치를 확인하세요.');refresh();
  }
  input.addEventListener('change',()=>{addFiles(input.files);input.value='';});
  drop.addEventListener('dragover',event=>event.preventDefault());
  drop.addEventListener('drop',event=>{event.preventDefault();addFiles(event.dataTransfer.files);});
  sortQueue.addEventListener('click',()=>{
    if(busy||uncertain)return;
    queue.sort((a,b)=>compareFilenames(a.file?.name||a.filename,b.file?.name||b.filename));
    for(const item of queue)table.append(item.element);
    setStatus('전체 대기열을 기기 번호 → 채널 → 파일 시각 순으로 정렬했습니다. 입력값은 그대로 유지됩니다.');
    refresh();
  });
  document.querySelector('#apply-concentration')?.addEventListener('click',()=>{
    const bulk=document.querySelector('#bulk-concentration');if(!bulk.validity.valid)return;
    queue.filter(canEdit).forEach(item=>{control(item.element,'concentration').value=bulk.value;});refresh();
  });
  function valid(items){
    for(const item of items){
      if(!item.file){setStatus('원본이 없는 실패 항목은 파일 교체 후 재시도하세요.');return false;}
      for(const field of item.element.querySelectorAll('input,select'))if(!field.disabled&&!field.reportValidity())return false;
    }
    return true;
  }
  function chunks(items){
    const list=[];let chunk=[],bytes=0;
    for(const item of items){if(chunk.length&&(chunk.length===maxFiles||bytes+item.file.size>maxBytes)){list.push(chunk);chunk=[];bytes=0;}chunk.push(item);bytes+=item.file.size;}
    if(chunk.length)list.push(chunk);return list;
  }
  async function jsonRequest(url,body){
    const response=await fetch(url,{method:'POST',body,credentials:'same-origin'});
    let json=null;try{json=await response.json();}catch{}
    if(!response.ok)throw new Error(json?.error||`요청 실패 (${response.status})`);
    if(!json)throw new Error('서버 응답을 확인할 수 없습니다.');return json;
  }
  function updateBatch(bid,url,memo,displayTime){
    activeBatchId=displayedBatchId=bid;
    window.IndexCalNotebook?.lockUpload();
    if(url)history.replaceState(null,'',url);
    const label=document.querySelector('#batch-label');if(label)label.textContent=`배치 #${bid}`;
    const historySelect=document.querySelector('#batch-history');if(historySelect&&url){let option=[...historySelect.options].find(o=>o.value===String(bid));if(!option){option=document.createElement('option');option.value=String(bid);option.dataset.url=url;option.textContent=`배치 #${bid} · ${displayTime}`;historySelect.prepend(option);}historySelect.value=String(bid);}
    savedMemo.value=memo;
    memoForm.action=memoForm.dataset.urlTemplate.replace(/\/0\//,`/${bid}/`);
    visibilityForm.action=visibilityForm.dataset.urlTemplate.replace(/\/0\//,`/${bid}/`);
    visibilityToggle.value='hidden';visibilityToggle.textContent='배치 숨기기';
    const visibilityStatus=document.querySelector('#batch-visibility-status');visibilityStatus.textContent='공개';visibilityStatus.classList.remove('warn');
    memoStatus.textContent='';
    document.querySelector('#batch-memo-panel').hidden=false;
    document.querySelectorAll('[data-batch-export]').forEach(link=>{const href=new URL(link.getAttribute('href'),location.href);href.searchParams.delete('company_id');href.searchParams.set('batch_id',bid);href.searchParams.set('view',window.IndexCalDashboard.resultView());link.href=href.toString();link.hidden=false;});
    window.IndexCalNotebook?.reloadBatch(bid);
  }
  async function run(items) {
    if(busy||savingMemo||uncertain||!items.length||!valid(items))return;
    let reviewBatchId = null;
    busy=true;refresh();
    try{
      if(activeBatchId===null){
        const body=new FormData();body.set('csrf_token',csrf);body.set('memo',newMemo.value);
        const notebook=await window.IndexCalNotebook?.serializeUpload();
        if(notebook)body.set('notebook',JSON.stringify(notebook));
        window.IndexCalNotebook?.setCreatingBatch(true);
        try {
          const created=await jsonRequest(form.dataset.createUrl,body);updateBatch(created.batch_id,created.url,created.memo,created.display_time);window.IndexCalDashboard.replaceRows([]);
        } finally { window.IndexCalNotebook?.setCreatingBatch(false); }
      }
      reviewBatchId = Number(activeBatchId);
      reviewChange(reviewBatchId, true);
      const parts=chunks(items);
      for(const [index,chunk] of parts.entries()){
        const payload=new FormData();payload.set('csrf_token',csrf);
        chunk.forEach((item,i)=>{
          payload.append('files',item.file,item.file.name);
          for(const key of ['concentration','alpha_mode','revision_id','alpha']){
            const field=control(item.element,key);if(key==='concentration'||key==='alpha_mode'||(key==='revision_id'&&control(item.element,'alpha_mode').value==='history')||(key==='alpha'&&control(item.element,'alpha_mode').value==='manual'))payload.set(`${key}_${i}`,field.value);
          }
          if(item.itemId)payload.set(`retry_item_id_${i}`,String(item.itemId));
          item.state='running';item.error=null;
        });
        refresh();setStatus(`${index+1} / ${parts.length} 묶음 분석 중 · ${chunk.length}개 파일`);
        let result;
        try{result=await jsonRequest(itemUrl(activeBatchId),payload);}catch(error){
          chunk.forEach(item=>{item.state='uncertain';item.error=error.message;});uncertain=true;throw error;
        }
        if(result.item_ids.length!==chunk.length){chunk.forEach(item=>item.state='uncertain');uncertain=true;throw new Error('파일별 저장 결과를 확인할 수 없습니다.');}
        const saved=new Map(result.rows.map(r=>[r.item_id,r]));
        chunk.forEach((item,i)=>{const data=saved.get(result.item_ids[i]);if(!data){item.state='uncertain';uncertain=true;return;}item.itemId=data.item_id;item.state=data.status;item.error=data.error||null;});
        window.IndexCalDashboard.replaceRows(result.rows);refresh();
        if(uncertain)throw new Error('파일별 저장 결과를 확인할 수 없습니다.');
      }
      const succeeded=queue.filter(i=>i.state==='succeeded').length, failed=queue.filter(i=>retryable(i)).length;
      setStatus(`분석 완료 · 성공 ${succeeded}개 · 실패/중단 ${failed}개`);
    }catch(error){
      setStatus(`${error.message} · ${uncertain?'중복 저장을 막기 위해 자동 재전송하지 않습니다. 페이지를 다시 열어 저장 상태를 확인하세요.':'새 작업 상태를 확인하세요.'}`);
      if(uncertain&&activeBatchId){try{const response=await fetch(itemUrl(activeBatchId));if(response.ok)window.IndexCalDashboard.replaceRows((await response.json()).rows);}catch{}}
    }finally{
      if(reviewBatchId)reviewChange(reviewBatchId, false);
      busy=false;refresh();
    }
  }
  form.addEventListener('submit',event=>{event.preventDefault();run(queue.filter(i=>i.state==='pending'));});
  retry.addEventListener('click',async()=>{
    if(busy||uncertain)return;
    if(queue.length===0&&displayedBatchId){
      activeBatchId=displayedBatchId;window.IndexCalNotebook?.lockUpload();busy=true;refresh();
      try{for(const old of window.IndexCalDashboard.rows().filter(r=>['failed','interrupted'].includes(r.status))){let file=null;if(old.raw_url){try{const response=await fetch(old.raw_url);if(response.ok)file=new File([await response.blob()],old.filename,{type:'text/csv'});}catch{}}addItem(file,old);}}
      finally{busy=false;refresh();}
      setStatus('저장된 실패 항목을 복구했습니다. 필요한 경우 파일 교체 또는 옵션 수정 후 재시도하세요.');return;
    }
    run(queue.filter(retryable));
  });
  memoForm.addEventListener('submit',async event=>{
    event.preventDefault();
    if(busy||savingMemo||!displayedBatchId)return;
    savingMemo=true;refresh();
    try{
      const result=await jsonRequest(memoForm.dataset.urlTemplate.replace(/\/0\//,`/${displayedBatchId}/`),new FormData(memoForm));
      savedMemo.value=result.memo;memoStatus.textContent='저장되었습니다.';
    }catch(error){memoStatus.textContent=error.message;}
    finally{savingMemo=false;refresh();}
  });
  visibilityForm.addEventListener('submit',event=>{
    if(busy||savingMemo||!displayedBatchId){event.preventDefault();return;}
    if(event.submitter?.value==='deleted'&&!window.confirm('이 배치를 작업 이력에서 삭제할까요? 모든 조회 및 내보내기에서 제거되며 웹에서는 되돌릴 수 없습니다. 원본은 관리자 백업용으로 보존됩니다.'))event.preventDefault();
  });
  reset?.addEventListener('click',()=>{if(busy)return;document.querySelector('#upload-panel').open=true;queue.length=0;table.replaceChildren();activeBatchId=null;newMemo.value='';window.IndexCalNotebook?.resetUpload();uncertain=false;setStatus('새 분석 작업 · LOG 파일을 추가하세요.');refresh();});
  refresh();
  document.addEventListener('indexcal:selection',refresh);
  window.addEventListener('indexcal:selection',refresh);
  form.dataset.ready = 'true';
})();
