import {$,api,readContext,pin,contextUrl,node,version,guarded} from './ui.js';
import {entityLink} from './entity-links.js';
/** Shared candidate selection; a unique exact match may open automatically. */
export function herbPicker(onSelect,onReset=()=>{},historical=()=>false){
 let serial=0;
 async function choose(herb,context,generation){if(generation!==serial)return;pin(context);document.querySelectorAll('#herbs .herb').forEach(n=>n.classList.toggle('selected',n.dataset.herbId===herb.id));history.replaceState(null,'',contextUrl(location.pathname,{q:herb.id}));await onSelect(herb);}
 async function search(query){const generation=++serial;onReset();$('#herbs').replaceChildren(node('p','正在检索药材…','panel-description'));const out=await api(historical()?'/api/search':'/api/graph/herbs',{q:query,limit:20});if(historical()){out.items=out.items.map(item=>({item}));out.read_context={};out.release_id='显式历史 SQLite 子集';const exact=out.items.filter(({item})=>item.id===query||item.name===query||item.latin_name?.toLowerCase()===query.toLowerCase());out.resolution=out.items.length===1&&exact.length===1?'unique_exact':out.items.length>1?'ambiguous':'partial';}if(generation!==serial)return;pin(out.read_context);history.replaceState(null,'',contextUrl(location.pathname,{q:query}));$('#herbs').replaceChildren(version(out.release_id));
 if(!out.items.length){$('#herbs').append(node('p','当前版本未找到匹配，试试其他名称或 ID。','panel-description'));return;}
 if(out.resolution==='ambiguous')$('#herbs').append(node('p','名称有多个候选，请选择明确的药材。','panel-description'));
 for(const row of out.items){const h=row.item,button=node('button',(h.name||h.id)+' · '+h.id,'herb');button.type='button';button.dataset.herbId=h.id;if(h.latin_name)button.append(node('small',h.latin_name));button.addEventListener('click',()=>guarded(button,()=>choose(h,out.read_context,generation)));const entry=node('div',undefined,'herb-result');entry.append(button,entityLink('herb',h,out.read_context,'查看药材详情 ↗'));$('#herbs').append(entry);}
 if(out.resolution==='unique_exact')await choose(out.items[0].item,out.read_context,generation);
 }
 $('#search-form').addEventListener('submit',e=>{e.preventDefault();const q=$('#query').value.trim();if(q)guarded(e.submitter,()=>search(q));});
 document.querySelectorAll('[data-graph-query]').forEach(b=>b.addEventListener('click',()=>{const q=b.dataset.graphQuery;$('#query').value=q;guarded(b,()=>search(q));}));
 return {async initialize(){const q=new URLSearchParams(location.search).get('q')?.trim().slice(0,120);if(q){$('#query').value=q;await search(q);}}};
}
