/** Shared, version-bound reads and plain DOM rendering for focused feature pages. */
export const $=selector=>document.querySelector(selector);
const versions=['core_release_id','evidence_release_id','identity_release_id','profile_release_id'];
const incoming=new URLSearchParams(location.search);
export let pageBackend='neo4j';
export let readContext=Object.fromEntries(versions.filter(key=>incoming.get(key)).map(key=>[key,incoming.get(key)]));
export function pin(context){const previous=readContext;readContext={...context};if(previous.core_release_id===context.core_release_id&&previous.profile_release_id)readContext.profile_release_id=previous.profile_release_id;}
export function contextUrl(path,parameters={},context=readContext){return path+'?'+new URLSearchParams({...context,...parameters});}
export function node(tag,text,className){const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text??'未提供');if(className)n.className=className;return n;}
export async function api(path,parameters={}){
 let response;try{response=await fetch(contextUrl(path,parameters),{signal:AbortSignal.timeout(15000)});}catch(e){throw new Error(e.name==='TimeoutError'?'数据请求超时，请稍后重试。':'无法连接数据服务，请检查本地服务。');}
 let data;try{data=await response.json();}catch{throw new Error('服务返回格式有误，请检查项目后端。');}
 if(!response.ok)throw new Error(typeof data.detail==='string'?data.detail:'请求未完成，请检查查询条件或服务状态。');return data;
}
export function table(headers,rows){const wrap=node('div',undefined,'table-wrap'),t=document.createElement('table');const head=t.createTHead().insertRow();headers.forEach(h=>head.append(node('th',h)));const body=t.createTBody();for(const row of rows){const tr=body.insertRow();for(const value of row){const td=tr.insertCell();value instanceof Node?td.append(value):td.append(node('span',value));}}wrap.append(t);return wrap;}
export function version(release){return node('p','数据版本：'+release,'version');}
export function sourceLink(relationId,context=readContext){const a=node('a','查看来源 ↗','compound-link');a.href=contextUrl('/sources.html',{relation_id:relationId},context);return a;}
export async function guarded(button,fn){if($('#error'))$('#error').hidden=true;if(button)button.disabled=true;try{if(button&&pageBackend!=='sqlite-baseline'&&!readContext.core_release_id)await initGraph();return await fn();}catch(e){if($('#error')){$('#error').textContent=e.message;$('#error').hidden=false;}else throw e;}finally{if(button)button.disabled=false;}}
export function nextPage(container,result,path,parameters,renderRows){if(!result.next_cursor)return;const more=node('button','继续查看关联记录');more.type='button';let cursor=result.next_cursor;more.addEventListener('click',()=>guarded(more,async()=>{const out=await api(path,{...parameters,...result.read_context,after:cursor});more.before(renderRows(out.items,out));cursor=out.next_cursor;more.hidden=!cursor;}));container.append(more);}
export function candidates(container,result,onChoose){container.replaceChildren(node('p',result.items.length?'匹配到多个候选，请选择明确实体。':'当前版本未匹配到该实体。','panel-description'));for(const row of result.items){const h=row.item;const button=node('button',(h.name||h.gene_symbol||h.id)+' · '+h.id,'candidate-choice');button.type='button';button.addEventListener('click',()=>onChoose(h));container.append(button);}}
export async function initGraph(){
 const requested={...readContext};const data=await api('/api/graph/status');pin(Object.keys(requested).length?{...data.read_context,...requested}:data.read_context);
 if(!data.ready)throw new Error('已发布图尚未就绪，请检查数据版本与索引。');
 if($('#status')){$('#status').textContent=data.data_mode==='synthetic'?'合成图演示 · 全部关系为构造数据':'已连接已发布研究图';$('#status').title=readContext.core_release_id;}
 if($('#footer-version'))$('#footer-version').textContent='当前查询：'+readContext.core_release_id;
 return data;
}
export function initializePage(fn){const controls=[...document.querySelectorAll('main button:not(:disabled)')];controls.forEach(b=>b.disabled=true);guarded(null,fn).finally(()=>{controls.forEach(b=>b.disabled=false);if($('#error')&&!$('#error').hidden&&$('#status'))$('#status').textContent='查询未完成，请查看下方提示。';});}

/** Explicit historical mode stays available in the database page; no failure fallback. */
export async function initDatabase(){const data=await api('/api/stats');pageBackend=data.backend;if(data.backend!=='sqlite-baseline')return initGraph();pin({});$('#status').textContent='显式历史 SQLite 子集 · 仅展示已保留字段';if($('#footer-version'))$('#footer-version').textContent='显式历史 SQLite 子集';return data;}
