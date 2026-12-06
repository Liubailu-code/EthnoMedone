// Home presents the project and sends each action to its own page.
const legacy={assistant:'/ask.html',method:'/sources.html',explore:'/herbs.html'};
const destination=legacy[location.hash.slice(1)];if(destination)location.replace(destination+location.search);
const $=s=>document.querySelector(s);
async function loadStats(){try{const r=await fetch('/api/stats',{signal:AbortSignal.timeout(15000)});const data=await r.json();if(!r.ok)throw new Error(data.detail||'数据服务不可用');const counts={...data.counts};if(data.evidence_snapshot)counts.source_records=JSON.parse(data.evidence_snapshot.counts_json).source_records;const format=new Intl.NumberFormat('zh-CN');document.querySelectorAll('[data-count]').forEach(n=>{const count=counts[n.dataset.count];n.textContent=Number.isFinite(count)?format.format(count):'—';});$('#snapshot-note').textContent=data.backend==='sqlite-baseline'?'显式历史 SQLite 子集；数量仅代表此子集。':data.snapshot?.data_kind==='synthetic'?'合成演示图 · 所有关系为构造数据。':'统计与各功能页面使用同一已发布图。';$('#footer-version').textContent=data.version||data.snapshot?.id||'已连接数据服务';}catch(e){$('#snapshot-note').textContent='数据服务暂不可用；可进入各功能页面查看连接状态。';$('#snapshot-note').title=e.message;}}
loadStats();
