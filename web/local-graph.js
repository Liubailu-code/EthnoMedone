/* Native SVG keeps the complete graph viewer available without CDN dependencies. */
const NS='http://www.w3.org/2000/svg';
function svg(tag,attrs={}){const n=document.createElementNS(NS,tag);for(const [k,v]of Object.entries(attrs))n.setAttribute(k,v);return n;}
function download(blob,name){const url=URL.createObjectURL(blob);const a=document.createElement('a');a.href=url;a.download=name;a.click();setTimeout(()=>URL.revokeObjectURL(url),1000);}
export function drawGraph(container,data,onEdge,onNode){
  container.replaceChildren();
  const note=document.createElement('p');note.textContent=`${data.nodes.length} 节点 / ${data.edges.length} 边 · 最多两跳 · ${data.truncated?'已截断，当前显示部分路径':'当前候选范围完整'} · 种子 ${data.seed} · ${data.release_id}`;
  const info=document.createElement('p');info.setAttribute('aria-live','polite');info.textContent='点击节点看实体，点击连线读来源。药材为朱砂色，成分为暖金色，靶点为黛蓝色。';
  const frame=document.createElement('div');frame.className='graph-canvas';
  const height=Math.max(440,Math.ceil(data.nodes.filter(n=>n.kind==='Target').length/3)*48+100);
  const drawing=svg('svg',{viewBox:`0 0 1000 ${height}`,width:1000,height,role:'img','aria-label':'已发布版本的局部关联图',xmlns:NS});
  const bg=svg('rect',{x:0,y:0,width:1000,height,fill:'#f7f5f0'});drawing.append(bg);
  const positions=new Map();
  for(const [column,kind]of ['Herb','Compound','Target'].entries()){
    const items=data.nodes.filter(n=>n.kind===kind);
    items.forEach((n,i)=>positions.set(n.id,kind==='Target'?{x:560+(i%3)*145,y:75+Math.floor(i/3)*48}:{x:85+column*250,y:50+(i+1)*(height-80)/(items.length+1)}));
  }
  for(const edge of data.edges){
    const a=positions.get(edge.source),b=positions.get(edge.target);
    const line=svg('line',{x1:a.x,y1:a.y,x2:b.x,y2:b.y,stroke:'#a89368','stroke-width':3,tabindex:0,role:'button','aria-label':edge.kind+' '+edge.source+' '+edge.target});
    const title=svg('title');title.textContent=edge.id;line.append(title);
    line.addEventListener('click',()=>onEdge(edge));line.addEventListener('keydown',e=>{if(e.key==='Enter'||e.key===' '){e.preventDefault();onEdge(edge);}});drawing.append(line);
  }
  for(const n of data.nodes){
    const p=positions.get(n.id),g=svg('g',{tabindex:0,role:'button','aria-label':`${n.kind} ${n.name||n.id}`});
    const circle=svg('circle',{cx:p.x,cy:p.y,r:12,fill:{Herb:'#8c4c46',Compound:'#a89368',Target:'#4a728e'}[n.kind]});
    const text=svg('text',{x:p.x+18,y:p.y+5,fill:'#332c27','font-size':13,'font-family':'sans-serif'});text.textContent=(n.name||n.id).slice(0,n.kind==='Target'?10:20);
    const title=svg('title');title.textContent=`${n.kind} · ${n.id} · ${n.name||''}`;
    const select=()=>{if(onNode){onNode(n);return;}info.textContent=`${n.kind} · ${n.id} · ${n.name||'未提供名称'} · 核心版本 ${data.release_id}`;};
    g.addEventListener('click',select);g.addEventListener('keydown',e=>{if(e.key==='Enter')select();});g.append(circle,text,title);drawing.append(g);
  }
  frame.append(drawing);container.append(note,info,frame);
  const csv=document.createElement('button');csv.type='button';csv.textContent='导出当前图 CSV';csv.addEventListener('click',()=>{
    const rows=[['record_kind','id','label_or_type','source','target','seed','core_release_id','evidence_release_id','truncated'],...data.nodes.map(n=>['node',n.id,n.name||n.kind,'','',data.seed,data.release_id,data.read_context.evidence_release_id,data.truncated]),...data.edges.map(e=>['edge',e.id,e.kind,e.source,e.target,data.seed,data.release_id,data.read_context.evidence_release_id,data.truncated])];
    const escape=x=>'"'+String(x??'').replace(/"/g,'""').replace(/^\s*[=+@-]/,"'$&")+'"';
    download(new Blob(['\ufeff'+rows.map(r=>r.map(escape).join(',')).join('\r\n')],{type:'text/csv;charset=utf-8'}),'ethnomedone-local-graph.csv');
  });
  const png=document.createElement('button');png.type='button';png.textContent='导出当前图 PNG';png.addEventListener('click',()=>{
    const image=new Image();const url=URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(drawing)],{type:'image/svg+xml'}));
    image.onload=()=>{const canvas=document.createElement('canvas');canvas.width=1000;canvas.height=height+66;const ctx=canvas.getContext('2d');ctx.fillStyle='#f7f5f0';ctx.fillRect(0,0,canvas.width,canvas.height);ctx.drawImage(image,0,66);ctx.fillStyle='#332c27';ctx.font='13px sans-serif';ctx.fillText(`${data.seed} · ${data.release_id} · truncated=${data.truncated}`,12,22);ctx.fillText(data.read_context.evidence_release_id||'no evidence',12,44);canvas.toBlob(blob=>download(blob,'ethnomedone-local-graph.png'));URL.revokeObjectURL(url);};image.onerror=()=>{info.textContent='PNG 导出失败，请重试或导出 CSV。';URL.revokeObjectURL(url);};image.src=url;
  });container.append(csv,png);
}
