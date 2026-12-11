(() => {
  const dashboard=document.querySelector('#dashboard');
  if(!dashboard)return;
  const buttons=[['csv',document.querySelector('#export-selected-csv')],['xlsx',document.querySelector('#export-selected-xlsx')]];
  function selected(){return window.IndexCalDashboard.selectedRows();}
  function refresh(){const rows=selected(),view=window.IndexCalDashboard.resultView();for(const [,button] of buttons)if(button){button.disabled=!rows.length||rows.length>2000;button.dataset.exportView=view;}
    for(const link of dashboard.querySelectorAll('[data-batch-export]')){
      const href=new URL(link.href,location.href);href.searchParams.set('view',view);link.href=href;link.dataset.exportView=view;
    }
  }
  for(const [format,button] of buttons){
    if(!button)continue;
    button.addEventListener('click',()=>{
      const rows=selected();if(!rows.length||rows.length>2000)return;
      const form=document.createElement('form');form.method='POST';form.action=dashboard.dataset.exportUrl;form.hidden=true;
      function field(name,value){const input=document.createElement('input');input.type='hidden';input.name=name;input.value=value;form.append(input);}
      field('csrf_token',document.querySelector('#dashboard-csrf').value);field('company_id',dashboard.dataset.companyId);field('format',format);
      field('view',window.IndexCalDashboard.resultView());
      const byItem=rows.every(row=>row.item_id!=null);
      for(const row of rows){const id=byItem?row.item_id:row.run_id;if(id!=null)field(byItem?'item_ids':'run_ids',String(id));}
      document.body.append(form);form.submit();form.remove();
    });
  }
  document.addEventListener('indexcal:selection',refresh);window.addEventListener('indexcal:selection',refresh);
  document.querySelector('#result-view')?.addEventListener('change',refresh);refresh();
})();
