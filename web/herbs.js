import {$,api,readContext,contextUrl,node,table,version,sourceLink,guarded,pageBackend,initDatabase,initializePage} from './ui.js';
import {entityLink} from './entity-links.js';
import {herbPicker} from './herb-picker.js';
let selected=null,cursor='',generation=0;
function reset(){generation++;selected=null;cursor='';$('#more').hidden=true;$('#open-graph').hidden=true;$('#herb-detail-link').hidden=true;$('#detail-title').textContent='关联成分';$('#compounds').replaceChildren(node('p','选择药材后查看关联成分。','panel-description'));}
async function compounds(append=false){const herb=selected,serial=++generation;const context={...readContext};if(pageBackend==='sqlite-baseline'){const detail=await api('/api/entities/herb/'+encodeURIComponent(herb.id));if(serial!==generation)return;$('#detail-title').textContent=herb.name+' · 历史子集成分';$('#herb-detail-link').replaceChildren(entityLink('herb',herb,{},'查看药材详细资料 ↗'));$('#herb-detail-link').hidden=false;$('#compounds').replaceChildren(node('p',`历史子集共 ${detail.counts.compounds} 条关联，最多展示20条。`,'panel-description'),table(['成分详情','ID','原子集来源字段'],detail.related_items.map(r=>[entityLink('compound',r),r.id,r.relation_sources||r.sources])));return;}const out=await api(`/api/graph/herbs/${encodeURIComponent(herb.id)}/compounds`,{after:append?cursor:'',limit:20});if(serial!==generation)return;
 $('#detail-title').replaceChildren(entityLink('herb',herb,context),document.createTextNode(' · 成分'));$('#herb-detail-link').replaceChildren(entityLink('herb',herb,context,'查看药材详细资料 ↗'));$('#herb-detail-link').hidden=false;
 if(!append)$('#compounds').replaceChildren(node('p',`共 ${out.total} 条关联成分，每页最多20条。`,'panel-description'),version(out.release_id));
 $('#compounds').append(table(['成分详情','ID','来源数据库','来源定位'],out.items.map(r=>[entityLink('compound',r.item,context),r.item.id,r.sources,sourceLink(r.relation_id,context)])));
 cursor=out.next_cursor;$('#more').hidden=!cursor;$('#open-graph').href=contextUrl('/graph.html',{q:herb.id},context);$('#open-graph').hidden=false;}
const picker=herbPicker(async herb=>{selected=herb;cursor='';await compounds();},reset,()=>pageBackend==='sqlite-baseline');
$('#more').addEventListener('click',e=>guarded(e.target,()=>compounds(true)));
initializePage(async()=>{await initDatabase();await picker.initialize();});
