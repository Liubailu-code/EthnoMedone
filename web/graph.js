import {$,api,readContext,contextUrl,node,table,version,sourceLink,nextPage,guarded,initGraph,initializePage} from './ui.js';
import {entityLink,entityUrl} from './entity-links.js';
import {herbPicker} from './herb-picker.js';
import {drawGraph} from './local-graph.js';
// Preserve old bookmarks while each feature now has its own document.
if(location.hash==='#compare'||location.hash==='#search')location.replace((location.hash==='#compare'?'/compare.html':'/herbs.html')+location.search);
let selected=null,generation=0;
function reset(){generation++;selected=null;$('#local-graph-button').disabled=true;$('#paths-button').disabled=true;$('#open-herb').hidden=true;$('#related-panel').hidden=true;$('#selected-herb').textContent='从左侧检索并选择一味药材。';$('#local-graph').replaceChildren(node('p','选定药材后展示局部关联图。','panel-description'));}
async function showGraph(){if(!selected)return;const serial=++generation,herb=selected,context={...readContext};const data=await api(`/api/graph/herbs/${encodeURIComponent(herb.id)}/subgraph`,{source:$('#graph-source').value.trim(),node_limit:32,edge_limit:60});if(serial!==generation)return;
 drawGraph($('#local-graph'),data,edge=>location.assign(contextUrl('/sources.html',{relation_id:edge.id},data.read_context)),item=>location.assign(entityUrl(item.kind.toLowerCase(),item.id,data.read_context)));
 $('#selected-herb').replaceChildren(entityLink('herb',herb,context),document.createTextNode(' · '+herb.id));$('#open-herb').href=contextUrl('/herbs.html',{q:herb.id},context);$('#open-herb').hidden=false;}
function pathRows(rows,context){return table(['成分详情','靶点详情','来源数据库','原始活性','药材—成分来源','成分—靶点来源'],rows.map(r=>[entityLink('compound',{id:r.compound_id,name:r.compound_name},context),entityLink('target',{id:r.target_id,name:r.gene_symbol||r.target_name},context),r.association.source,[r.association.activity_type,r.association.activity_relation,r.association.activity_value,r.association.activity_unit].filter(v=>v!==undefined&&v!==null).join(' '),sourceLink(r.hc_relation_id,context),sourceLink(r.association.id,context)]));}
async function showPaths(){if(!selected)return;const serial=generation,herb=selected,source=$('#graph-source').value.trim();const out=await api(`/api/graph/herbs/${encodeURIComponent(herb.id)}/paths`,{limit:10,source});if(serial!==generation)return;$('#related-panel').hidden=false;$('#related-title').textContent=herb.name+' · 靶点路径';$('#related').replaceChildren(node('p',`共 ${out.total} 条来源关联路径，涉及 ${out.distinct_targets} 个不同靶点。`),node('p',out.limitation),version(out.release_id),pathRows(out.items,out.read_context));nextPage($('#related'),out,`/api/graph/herbs/${encodeURIComponent(herb.id)}/paths`,{limit:10,source},rows=>pathRows(rows,out.read_context));$('#related-panel').scrollIntoView({block:'start'});}
const picker=herbPicker(async herb=>{selected=herb;$('#local-graph-button').disabled=false;$('#paths-button').disabled=false;await showGraph();},reset);
$('#graph-options').addEventListener('submit',e=>{e.preventDefault();guarded(e.submitter,async()=>{$('#related-panel').hidden=true;await showGraph();});});
$('#paths-button').addEventListener('click',e=>guarded(e.target,showPaths));
initializePage(async()=>{await initGraph();await picker.initialize();if(new URLSearchParams(location.search).get('view')==='paths'&&selected)await showPaths();});
