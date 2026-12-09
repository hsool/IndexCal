const palette = ['#2379e8', '#e07b39', '#18856c'];
const layout = (title, xtitle, ytitle) => ({title:{text:title, x:0.05}, height:400, xaxis:{title:{text:xtitle, standoff:12}, automargin:true}, yaxis:{title:{text:ytitle}, automargin:true}, margin:{l:60,r:24,t:55,b:135}, paper_bgcolor:'#ffffff', plot_bgcolor:'#ffffff', legend:{orientation:'h', x:0, xanchor:'left', y:-0.37, yanchor:'top'}, font:{family:'system-ui, sans-serif', color:'#263c50'}});
const config = {responsive:true, displaylogo:false};
const parse = id => JSON.parse(document.getElementById(id).textContent);
if (document.getElementById('plot-data')) {
  const data = parse('plot-data');
  const alpha = parse('plot-alpha');
  const series = (key, name, color, scale=1) => ({x:data[key].t.map(t=>t*scale), y:data[key].y, name, mode:'lines', line:{color,width:2}});
  Plotly.newPlot('raw-plot', [series('test_raw','TEST',palette[0]),series('ref_raw','Ref',palette[1])],layout('원본 신호 (복구 시간축)','시간 (s)','신호'),config);
  Plotly.newPlot('normalized-plot',[series('test_processed','TEST 원시 시간축',palette[0]),series('ref_processed','Ref',palette[1]),series('test_processed','TEST α 보정',palette[2],alpha)], layout('정규화 반응곡선','시간 (s)','정규화 신호'),config);
}
if (document.getElementById('comparison-data')) {
  const data = parse('comparison-data');
  const traces = [['original','NormRSF'],['t50','ΔT50'],['auc','ΔAUC']].map(([key,name],i)=>({x:data.map(r=>r.concentration),y:data.map(r=>r[key]),mode:'markers',name,marker:{color:palette[i],size:9},text:data.map(r=>`#${r.id} ${r.filename}`),hovertemplate:'%{text}<br>농도 %{x}<br>Index %{y:.4f}<extra></extra>'}));
  Plotly.newPlot('comparison-plot',traces,layout('농도별 Index','농도 (pg/mL)','Index'),config);
}
