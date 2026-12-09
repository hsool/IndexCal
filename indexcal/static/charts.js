const palette = ['#2379e8', '#e07b39', '#18856c'];
const layout = (title, xtitle, ytitle) => ({title:{text:title, x:0.05}, height:400, xaxis:{title:{text:xtitle, standoff:12}, automargin:true}, yaxis:{title:{text:ytitle}, automargin:true}, margin:{l:60,r:24,t:55,b:135}, paper_bgcolor:'#ffffff', plot_bgcolor:'#ffffff', legend:{orientation:'h', x:0, xanchor:'left', y:-0.37, yanchor:'top'}, font:{family:'system-ui, sans-serif', color:'#263c50'}});
const config = {responsive:true, displaylogo:false};
const parse = id => JSON.parse(document.getElementById(id).textContent);
if (document.getElementById('plot-data')) {
  const data = parse('plot-data');
  const alpha = parse('plot-alpha');
  const series = (key, name, color, scale=1) => ({x:data[key].t.map(t=>t*scale), y:data[key].y, name, mode:'lines', line:{color,width:2}});
  const normalized = [series('test_processed','TEST 원시 시간축',palette[0]),series('ref_processed','Ref',palette[1]),series('test_processed','TEST α 보정',palette[2],alpha)];
  const dips = [];
  for (const [key, name, color] of [['test_processed','TEST',palette[0]],['ref_processed','Ref',palette[1]]]) {
    const {t, y} = data[key];
    let count = 0, largest = 0, index = 0;
    for (let i = 1; i < y.length; i++) {
      const drop = y[i-1] - y[i];
      if (drop > 0) { count++; if (drop > largest) {largest = drop; index = i;} }
    }
    dips.push(`${name}: ${count}회${count ? ` · 최대 감소 ${Number((largest*100).toPrecision(4))}%p (${t[index-1]}→${t[index]} s)` : ''}`);
    if (count) normalized.push({type:'scatter',mode:'markers',x:[t[index-1],t[index]],y:[y[index-1],y[index]],marker:{color,size:8,symbol:'circle-open',line:{width:2}},name:`${name} 최대 감소`,showlegend:false,hovertemplate:`${name} 최대 감소 구간<br>시간 %{x} s<br>정규화 신호 %{y:.6f}<extra></extra>`});
  }
  const summary = document.getElementById('signal-dip-summary');
  if (summary) summary.textContent = `${dips.join(' | ')}. 최대 감소 지점은 정규화 그래프의 원래 시간축에 원으로 표시합니다. (%p: 정규화 신호의 전체 범위 0~100% 기준)`;
  Plotly.newPlot('raw-plot', [series('test_raw','TEST',palette[0]),series('ref_raw','Ref',palette[1])],layout('원본 신호 (복구 시간축)','시간 (s)','신호'),config);
  Plotly.newPlot('normalized-plot',normalized, layout('정규화 반응곡선','시간 (s)','정규화 신호'),config);
}
if (document.getElementById('comparison-data')) {
  const data = parse('comparison-data');
  const traces = [['original','NormRSF'],['t50','ΔT50'],['auc','ΔAUC']].map(([key,name],i)=>({x:data.map(r=>r.concentration),y:data.map(r=>r[key]),mode:'markers',name,marker:{color:palette[i],size:9},text:data.map(r=>`#${r.id} ${r.filename}`),hovertemplate:'%{text}<br>농도 %{x}<br>Index %{y:.4f}<extra></extra>'}));
  Plotly.newPlot('comparison-plot',traces,layout('농도별 Index','농도 (pg/mL)','Index'),config);
}
