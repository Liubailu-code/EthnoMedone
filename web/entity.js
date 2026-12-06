import {sourceLink as sourceAnchor} from './ui.js';
import {entityLink,entityUrl} from './entity-links.js';
const $=selector=>document.querySelector(selector);
const input=new URLSearchParams(location.search);
const kind=input.get('type'),id=input.get('id');
let context={},data,nextCursor=null,targetCursor=null;
for(const key of ['core_release_id','evidence_release_id','identity_release_id','profile_release_id'])if(input.get(key))context[key]=input.get(key);
const labels={herb:'药材',compound:'成分',target:'靶点'};
const fieldLabels={id:'业务 ID',name:'名称',latin_name:'拉丁名',latin_name_binomial:'拉丁双名',pinyin:'拼音',
 family:'科属',family_cn:'中文科名',species_cn:'中文种名',herb_key:'药材身份键',compound_key:'成分身份键',
 ethnic_names_native:'民族语名称',ethnic_names_cn:'民族药中文名',ethnic_names_pinyin:'民族药名拼音',ethnic_group:'民族归属',ethnic_group_en:'民族归属英文',
 aliases_cn:'中文别名',latin_synonyms_raw:'拉丁异名',drug_category:'药材类别',use_part:'使用部位',habitat:'生境与分布',
 cultivation:'栽培资料',harvesting:'采集资料',processing:'加工资料',morphology:'形态特征',physicochemical:'理化特征',theoretical_class:'传统分类',
 nature:'性味资料：性',flavor:'性味资料：味',characteristics:'特征资料',standard_inclusion:'标准收录',conservation_status:'保护状态',resource_sustainability:'资源持续性',source_books:'来源书目',
 molecular_formula:'分子式',molecular_weight:'分子量',canonical_smiles:'Canonical SMILES',smiles:'SMILES',inchikey:'InChIKey',
 pubchem_cid:'PubChem CID',cas_no:'CAS 号',chembl_id:'ChEMBL ID',drugbank_id:'DrugBank ID',n_sources:'来源数',
 sources:'来源数据库',source_dbs:'来源数据库',source_comp_ids:'来源成分标识',identity_level:'实体身份匹配等级',evidence_level:'来源身份匹配等级',gene_symbol:'基因符号',uniprot_id:'UniProt ID',organism:'物种',description:'资料说明'};
function node(tag,text,className){const n=document.createElement(tag);if(text!==undefined)n.textContent=String(text??'未提供');if(className)n.className=className;return n;}
async function api(path,params={}){const r=await fetch(path+'?'+new URLSearchParams({...context,...params}),{signal:AbortSignal.timeout(15000)});const out=await r.json();if(!r.ok)throw new Error(typeof out.detail==='string'?out.detail:'详情请求未完成');return out;}
function table(headers,rows){const wrap=node('div',undefined,'table-wrap'),t=document.createElement('table');const head=t.createTHead().insertRow();headers.forEach(h=>head.append(node('th',h)));const body=t.createTBody();for(const values of rows){const row=body.insertRow();for(const value of values){const cell=row.insertCell();value instanceof Node?cell.append(value):cell.append(node('span',value));}}wrap.append(t);return wrap;}
function fields(container,items){for(const [title,value]of items)container.append(node('dt',title),node('dd',value));}
function action(text,url){const a=node('a',text,'button secondary');a.href=url;return a;}
function sourceButton(relationId){const link=sourceAnchor(relationId,context);link.classList.add('entity-link');return link;}
function renderCollections(key){const collection=data[key];$(`#${key}-count`).textContent=`共 ${collection.total} 条${collection.truncated?'，显示前30条':''}。`;if(!collection.items.length){$('#'+key).textContent='当前版本未收录。';return;}$('#'+key).append(table(['名称或标识','来源类型 / 命名空间','源表'],collection.items.map(r=>[r.value,r.namespace,r.source_table])));}
async function related(append=false){
 const path=kind==='herb'?`/api/graph/herbs/${encodeURIComponent(id)}/compounds`:kind==='compound'?`/api/graph/compounds/${encodeURIComponent(id)}/herbs`:`/api/graph/targets/${encodeURIComponent(id)}/herbs`;
 const out=await api(path,{limit:20,after:append?nextCursor||'':''});
 if(!append)$('#related').replaceChildren();
 $('#related-title').textContent=kind==='herb'?'关联成分':'关联药材';$('#related-count').textContent=`共 ${out.total} ${kind==='target'?'条反向关联路径':'条关联'}；每页最多20条。`;
 const rows=out.items.map(r=>kind==='target'?[entityLink('herb',{id:r.herb_id,name:r.herb_name},context),entityLink('compound',{id:r.compound_id,name:r.compound_name},context),sourceButton(r.hc_relation_id),sourceButton(r.association.id)]:[entityLink(kind==='herb'?'compound':'herb',r.item,context),r.item.id,r.sources,sourceButton(r.relation_id)]);
 $('#related').append(table(kind==='target'?['药材详情','成分详情','HC 来源','CT 来源']:[kind==='herb'?'成分详情':'药材详情','ID','数据库来源','来源定位'],rows));
 nextCursor=out.next_cursor;$('#more').hidden=!nextCursor;
}
async function targets(append=false){const out=await api(`/api/graph/compounds/${encodeURIComponent(id)}/targets`,{limit:20,after:append?targetCursor||'':''});if(!append)$('#targets').replaceChildren();$('#targets-count').textContent=`共 ${out.total} 条来源关联记录，涉及 ${data.counts.targets} 个不同靶点。`;
 $('#targets').append(table(['靶点详情','ID','来源','原始活性','定位'],out.items.map(r=>[entityLink('target',r.item,context,r.item.gene_symbol||r.item.name||r.item.id),r.item.id,r.association.source,[r.association.activity_type,r.association.activity_relation,r.association.activity_value,r.association.activity_unit].filter(v=>v!==undefined&&v!==null).join(' '),sourceButton(r.association.id)])));targetCursor=out.next_cursor;$('#more-targets').hidden=!targetCursor;}
async function guarded(button,fn){button.disabled=true;try{await fn();}catch(e){$('#error').textContent=e.message;$('#error').hidden=false;}finally{button.disabled=false;}}
async function initialize(){
 if(!labels[kind]||!id||!/^[HCT]\d{7}$/.test(id))throw new Error('详情链接无效，请从检索结果选择实体。');
 data=await api(`/api/entities/${kind}/${encodeURIComponent(id)}`);context=data.read_context||{};if(data.profile?.release_id)context.profile_release_id=data.profile.release_id;
 history.replaceState(null,'',entityUrl(kind,id,context));document.title=(data.item.name||id)+' · '+labels[kind]+'详情 · EthnoMedOne';
 const parent=kind==='target'?'/reverse.html':'/herbs.html';$('#entity-parent').href=parent;$('#entity-parent').textContent=kind==='target'?'靶点反查':'药材数据库';document.querySelectorAll('.site-nav a').forEach(a=>{const active=a.getAttribute('href')===parent;a.classList.toggle('active',active);if(active)a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});$('#entity-kind').textContent=labels[kind]+'详情';$('#kind-label').textContent=labels[kind]+'资料';$('#entity-name').textContent=data.item.name||id;$('#entity-id').textContent=id+(data.item.latin_name?' · '+data.item.latin_name:'');
 $('#scope').textContent=(data.backend==='sqlite-baseline'?'显式历史SQLite子集':data.data_mode==='synthetic'?'合成演示数据':'已发布研究图')+(context.core_release_id?' · '+context.core_release_id:'');$('#limitation').textContent=data.limitation;
 const rows=Object.entries(fieldLabels).filter(([k])=>data.item[k]!==undefined&&data.item[k]!==null&&data.item[k]!=='').map(([k,label])=>[label,data.item[k]]);
 fields($('#fields'),rows.length?rows:[['资料','当前版本未提供更多字段']]);renderCollections('aliases');renderCollections('identifiers');
 if(data.backend==='neo4j'){
  const graphParams=new URLSearchParams({q:kind==='herb'?id:'',...context});if(kind==='herb')$('#actions').append(action('在图谱中探索','/graph.html?'+graphParams));if(kind==='target')$('#actions').append(action('反查关联药材','/reverse.html?'+new URLSearchParams({q:id,...context})));if(kind==='compound')$('#actions').append(action('前往药材数据库','/herbs.html?'+new URLSearchParams(context))); 
  if(kind==='herb')$('#actions').append(action('查看药材成分列表','/herbs.html?'+new URLSearchParams({q:id,...context})));
  if(kind==='herb')$('#actions').append(action('向证据提问','/ask.html?'+new URLSearchParams({q:id+'有哪些成分？'})));
 }else{$('#related-title').textContent=kind==='herb'?'关联成分':'关联药材';$('#related-count').textContent='当前历史子集最多显示20条。';$('#related').append(table(['名称','ID'],(data.related_items||[]).map(r=>[entityLink(kind==='herb'?'compound':'herb',r,context),r.id])));}
 fields($('#origin'),[['核心版本',context.core_release_id||'历史子集'],['证据版本',context.evidence_release_id||'未提供'],['名称解析版本',context.identity_release_id||'未提供'],['详情版本',data.profile?.release_id||'尚未导入结构化扩展，仅展示已接入字段'],['详情源表',data.profile?.source_table||'核心图投影'],['来源 SHA256',data.profile?.source_sha256||'未提供'],['字段范围','结构化身份、植物资料和化学属性；原始书籍、长篇文献正文及用量指示未导入。']]);
 $('#entity').hidden=false;$('#loading').hidden=true;
 if(data.backend==='neo4j'){
  const jobs=[related()];if(kind==='compound'){$('#targets-panel').hidden=false;jobs.push(targets());}await Promise.all(jobs);
 }
}
$('#more').addEventListener('click',e=>guarded(e.target,()=>related(true)));$('#more-targets').addEventListener('click',e=>guarded(e.target,()=>targets(true)));
initialize().catch(e=>{$('#loading').hidden=true;$('#error').hidden=false;$('#error').textContent=e.message;});
