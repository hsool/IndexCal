// Synthetic values for the design prototype only, not instrument measurements.
const keys = ['rsf', 't50', 'auc'];
const colors = {rsf:'#718096', t50:'#2871ce', auc:'#118578'};
const basicRows = [0, .5, 1, 2].flatMap((c, level) => [-1, 0, 1].map((r, j) => ({
  name:`Sample ${level+1}-${j+1}`, file:`LOG_…_CH${j+1}_${level+1}0${j+1}.csv`,
  device:`000${j+1} / CH${j+1}`, c, alpha:1.017+j*.011,
  rsf:[1.02,.98,1.29,1.50][level]+r*.028,
  t50:[1.01,1.18,1.39,1.73][level]+r*.019,
  auc:[1.00,1.20,1.36,1.70][level]+r*.023,
  blank:c===0, qc:level===1&&j===0?'시간 복구 1':'정상'
})));
let rows = [...basicRows];
let demoQueue = [];
let demoRunning = false;
const refreshResults = [];
const text = (x,y,value,attrs='')=>`<text x="${x}" y="${y}" ${attrs}>${value}</text>`;
const line = (x1,y1,x2,y2,cls)=>`<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" class="${cls}"/>`;
const y = value=>188-value*82;
const mean = values=>values.reduce((sum,value)=>sum+value,0)/values.length;
function stats(values) {
  const avg=mean(values), n=values.length;
  const sd=n>1?Math.sqrt(values.reduce((sum,v)=>sum+(v-avg)**2,0)/(n-1)):null;
  return {mean:avg,sd,cv:sd!==null&&avg>0?100*sd/avg:null,n};
}
function groups(selected) {
  const byConcentration=new Map(), unknown=[];
  selected.forEach(r=>{
    if(r.c===null) {unknown.push({c:null,label:r.name,rows:[r]});return;}
    if(!byConcentration.has(r.c)) byConcentration.set(r.c,[]);
    byConcentration.get(r.c).push(r);
  });
  return [...[...byConcentration].sort((a,b)=>a[0]-b[0]).map(([c,rows])=>({c,label:`${c} pg/mL`,rows})),...unknown]
    .map(g=>({...g,n:g.rows.length,metrics:Object.fromEntries(keys.map(k=>[k,stats(g.rows.map(r=>r[k]))]))}));
}
function axes(width) {
  let html='';for(const v of [0,.5,1,1.5,2])html+=line(44,y(v),width-12,y(v),'gridline')+text(36,y(v)+3,v.toFixed(1),'text-anchor="end"');
  return html+line(44,24,44,188,'axis')+line(44,188,width-12,188,'axis')+line(44,y(1),width-12,y(1),'baseline');
}
function errorBar(x,s,color) {
  if(s.sd===null)return '';
  const top=y(s.mean+s.sd), bottom=y(s.mean-s.sd);
  return `<g class="error-bar" stroke="${color}" stroke-width="1.5"><line x1="${x}" y1="${top}" x2="${x}" y2="${bottom}"/><line x1="${x-4}" y1="${top}" x2="${x+4}" y2="${top}"/><line x1="${x-4}" y1="${bottom}" x2="${x+4}" y2="${bottom}"/></g>`;
}
function bars(el,grouped) {
  let html=axes(550);
  grouped.forEach((g,i)=>{
    const cx=44+(i+.5)*494/grouped.length;
    keys.forEach((k,j)=>{
      const s=g.metrics[k],bw=Math.min(23,494/grouped.length/4),x=cx+(j-1)*bw*1.2;
      html+=`<rect x="${x-bw/2}" y="${y(s.mean)}" width="${bw}" height="${188-y(s.mean)}" rx="1" fill="${colors[k]}"><title>${g.label}: ${s.mean.toFixed(4)} (n=${s.n})</title></rect>`+errorBar(x,s,'#263445');
    });
    html+=text(cx,204,g.label,'text-anchor="middle"')+text(cx,216,`n=${g.n}`,'text-anchor="middle"');
  });
  if(!grouped.length)html+=text(275,105,'선택된 결과 없음','text-anchor="middle"');
  el.innerHTML=html;
}
function regression(area,key,selected,grouped) {
  const data=grouped.filter(g=>g.c!==null), svg=area.querySelector('.regression');
  const maxConcentration=Math.max(2,...data.map(g=>g.c));
  let html=axes(480);const x=v=>44+v/maxConcentration*424;
  for(const v of [0,.25,.5,.75,1].map(f=>f*maxConcentration))html+=line(x(v),188,x(v),192,'axis')+text(x(v),205,Number(v.toPrecision(4)),'text-anchor="middle"');
  html+=text(258,222,'농도 (pg/mL)','text-anchor="middle"');
  area.querySelector('[data-n]').textContent=data.reduce((sum,g)=>sum+g.n,0);
  area.querySelector('[data-levels]').textContent=data.length;
  let r2='—',eq='서로 다른 농도 3점 이상 필요',lod='—',lodNote='명시적 Blank 반복 측정 및 유효한 양의 기울기 필요';
  if(data.length>=3){
    const mx=mean(data.map(g=>g.c)),my=mean(data.map(g=>g.metrics[key].mean));
    const m=data.reduce((sum,g)=>sum+(g.c-mx)*(g.metrics[key].mean-my),0)/data.reduce((sum,g)=>sum+(g.c-mx)**2,0),b=my-m*mx;
    const sst=data.reduce((sum,g)=>sum+(g.metrics[key].mean-my)**2,0),sse=data.reduce((sum,g)=>sum+(g.metrics[key].mean-(m*g.c+b))**2,0);
    if(sst>0)r2=(1-sse/sst).toFixed(4);
    eq=`y = ${m.toFixed(3)}x ${b<0?'−':'+'} ${Math.abs(b).toFixed(3)}`;
    const lo=data[0].c,hi=data[data.length-1].c;
    html+=`<line x1="${x(lo)}" y1="${y(m*lo+b)}" x2="${x(hi)}" y2="${y(m*hi+b)}" stroke="${colors[key]}" stroke-width="2"/>`;
    const blanks=selected.filter(r=>r.blank&&r.c===0);
    // Illustrative analytical estimate, not a validated detection limit.
    if(blanks.length>=3&&data.filter(g=>g.c>0).length>=2&&m>0&&sst>0){
      const sd=stats(blanks.map(r=>r[key])).sd;
      if(sd>0){lod=(3.3*sd/m).toFixed(3)+' pg/mL';lodNote=`예시 추정치 · Blank n=${blanks.length} · 검증된 LOD 아님`;}
    }
  }
  for(const g of data){
    for(const [i,r] of g.rows.entries())html+=`<circle cx="${x(g.c)+(i-(g.n-1)/2)*3}" cy="${y(r[key])}" r="3" fill="${colors[key]}" opacity=".35"/>`;
    html+=errorBar(x(g.c),g.metrics[key],colors[key])+`<circle cx="${x(g.c)}" cy="${y(g.metrics[key].mean)}" r="5" fill="${colors[key]}" stroke="white" stroke-width="1.5"/>`;
  }
  svg.innerHTML=html;area.querySelector('[data-r2]').textContent=r2;area.querySelector('[data-equation]').textContent=eq;
  area.querySelector('[data-lod]').textContent=lod;area.querySelector('[data-lod-note]').textContent=lodNote;
}
const fmt=(value,d=4)=>value===null?'—':value.toFixed(d);
function summary(area,grouped){
  area.querySelector('[data-statistics]').innerHTML=grouped.filter(g=>g.c!==null).map(g=>`<tr><td>${g.c}</td><td>${g.n}</td>${keys.map(k=>`<td>${fmt(g.metrics[k].mean)}</td><td>${fmt(g.metrics[k].sd)}</td><td>${fmt(g.metrics[k].cv,2)}</td>`).join('')}</tr>`).join('');
}
function fill(){
  for(const context of ['analysis','compare']){
    const body=document.querySelector(`#${context}-results`);
    const area=document.querySelector(`.chart-area[data-context="${context}"]`);area.append(document.querySelector('#charts-template').content.cloneNode(true));let key='t50';
    const render=()=>{const selected=[...body.querySelectorAll('input:checked')].map(c=>rows[Number(c.dataset.index)]),grouped=groups(selected);bars(area.querySelector('.bars'),grouped);regression(area,key,selected,grouped);summary(area,grouped);document.querySelector(`#${context}-count`).textContent=`${selected.length}개 선택`;};
    const refresh=()=>{body.innerHTML=rows.map((r,i)=>`<tr><td><input type="checkbox" checked data-index="${i}" aria-label="${r.name} 선택"></td><td><b>${r.name}</b> <span class="muted file">${r.device}</span>${r.blank?' <span class="chip">Blank 예시</span>':''}</td><td class="num">${r.c??'미입력'}</td><td class="num">${r.alpha.toFixed(5)}</td><td class="num">${r.rsf.toFixed(4)}</td><td class="num metric-t50">${r.t50.toFixed(4)}</td><td class="num metric-auc">${r.auc.toFixed(4)}</td><td class="${r.qc==='정상'?'good':'warn'}">${r.qc}</td><td><button class="mini">상세</button></td></tr>`).join('');render();};
    body.addEventListener('change',render);
    if(context==='compare')document.querySelector('#clear-selection').addEventListener('click',()=>{body.querySelectorAll('input').forEach(c=>c.checked=false);render();});
    area.querySelectorAll('[data-key]').forEach(btn=>btn.addEventListener('click',()=>{key=btn.dataset.key;area.querySelectorAll('[data-key]').forEach(b=>b.classList.toggle('active',b===btn));render();}));refreshResults.push(refresh);refresh();
  }
}
fill();
for(const context of ['analysis','compare'])document.querySelector(`#tab-${context}`).addEventListener('click',()=>{for(const c of ['analysis','compare']){document.querySelector(`#${c}`).hidden=c!==context;document.querySelector(`#tab-${c}`).classList.toggle('active',c===context);}});
const settings=document.querySelector('#settings-button');settings.addEventListener('click',()=>{const menu=document.querySelector('#settings');menu.hidden=!menu.hidden;settings.setAttribute('aria-expanded',String(!menu.hidden));});
const fileInput=document.querySelector('#upload-files'),drop=document.querySelector('#drop');
let selectedFiles=0;
function appendFiles(files){selectedFiles+=[...files].filter(f=>/\.csv$/i.test(f.name)).length;document.querySelector('#queue-count').textContent=`실제 CSV ${selectedFiles}개 선택 · 전송하지 않음 (모의 실행은 별도)`;}
document.querySelector('#pick-files').addEventListener('click',()=>fileInput.click());fileInput.addEventListener('change',()=>{appendFiles(fileInput.files);fileInput.value='';});drop.addEventListener('dragover',e=>e.preventDefault());drop.addEventListener('drop',e=>{e.preventDefault();appendFiles(e.dataTransfer.files);});

function loadDemo(count){
  if(demoRunning)return;
  demoQueue=Array.from({length:count},(_,i)=>{
    const base=basicRows[i%basicRows.length],device=Math.floor(i/2)+1,channel=i%2+1;
    return {...base,name:`Sample ${String(i+1).padStart(2,'0')}`,file:`LOG_…${String(device).padStart(4,'0')}_CH${channel}_${String(i+1).padStart(3,'0')}.csv`,device:`${String(device).padStart(4,'0')} / CH${channel}`,qc:i===4?'시간 복구 1':'정상',state:'pending',willFail:count===64&&(i===22||i===47)};
  });
  refreshQueue();
}
function refreshQueue(){
  const states={pending:'대기',running:'분석 중',succeeded:'완료',failed:'실패 · 예시 CSV 오류'};
  const done=demoQueue.filter(r=>r.state==='succeeded').length,failed=demoQueue.filter(r=>r.state==='failed').length,total=demoQueue.length;
  const body=document.querySelector('#upload-rows');
  body.innerHTML=demoQueue.map((r,i)=>`<tr><td class="file">${r.file}</td><td>${r.device}</td><td><input type="number" min="0" step="any" data-index="${i}" aria-label="농도 ${i+1}" value="${r.c??''}" style="width:65px" ${demoRunning||r.state!=='pending'?'disabled':''}></td><td>${r.alpha.toFixed(5)}</td><td>자동</td><td class="${r.state==='failed'?'warn':r.state==='succeeded'?'good':'muted'}">${states[r.state]}</td></tr>`).join('');
  const progress=document.querySelector('#demo-progress');progress.max=total;progress.value=done+failed;
  document.querySelector('#progress-label').textContent=`${done+failed} / ${total} 처리 · 성공 ${done} · 실패 ${failed}`;
  document.querySelector('#queue-status').textContent=demoRunning?'모의 분석 중':done+failed===total?'처리 완료':'대기';
  document.querySelector('#retry-demo').disabled=demoRunning||failed===0;
  document.querySelector('#run-demo').disabled=demoRunning||!demoQueue.some(r=>r.state==='pending');
  for(const id of ['demo-12','demo-64'])document.querySelector(`#${id}`).disabled=demoRunning;
}
document.querySelector('#upload-rows').addEventListener('change',event=>{const input=event.target;if(!input.matches('input[data-index]'))return;const r=demoQueue[Number(input.dataset.index)];if(!input.validity.valid){input.value=r.c??'';return;}r.c=input.value===''?null:Number(input.value);r.blank=r.blank&&r.c===0;});
const pause=ms=>new Promise(resolve=>setTimeout(resolve,ms));
async function simulate(retry=false){
  if(demoRunning)return;
  const pending=demoQueue.filter(r=>r.state===(retry?'failed':'pending'));if(!pending.length)return;
  demoRunning=true;
  for(let offset=0;offset<pending.length;offset+=20){
    const chunk=pending.slice(offset,offset+20);chunk.forEach(r=>r.state='running');refreshQueue();await pause(350);
    chunk.forEach(r=>r.state=r.willFail&&!retry?'failed':'succeeded');refreshQueue();
  }
  demoRunning=false;refreshQueue();
  rows=demoQueue.filter(r=>r.state==='succeeded');refreshResults.forEach(refresh=>refresh());
  document.querySelector('#result-status').textContent=`${rows.length} / ${demoQueue.length} 완료 (예시)`;
  document.querySelector('#repair-status').textContent=`시간 복구 ${rows.filter(r=>r.qc!=='정상').length}건`;
}
document.querySelector('#demo-12').addEventListener('click',()=>loadDemo(12));
document.querySelector('#demo-64').addEventListener('click',()=>loadDemo(64));
document.querySelector('#run-demo').addEventListener('click',()=>simulate());
document.querySelector('#retry-demo').addEventListener('click',()=>simulate(true));
document.querySelector('#add-comparison').addEventListener('click',()=>document.querySelector('#tab-compare').click());
loadDemo(12);
