/* Native SVG knowledge graph viewer — zero CDN dependencies, CSP-safe, interactive hover highlighting. */
const NS = 'http://www.w3.org/2000/svg';

function svg(tag, attrs = {}) {
  const n = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs)) n.setAttribute(k, v);
  return n;
}

function download(blob, name) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement('a');
  a.href = url;
  a.download = name;
  a.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

const NODE_COLORS = {
  Herb: { fill: '#8c4c46', halo: '#8c4c46', stroke: '#fffdf9', label: '药材' },
  Compound: { fill: '#a89368', halo: '#a89368', stroke: '#fffdf9', label: '化学成分' },
  Target: { fill: '#4a728e', halo: '#4a728e', stroke: '#fffdf9', label: '关联靶点' }
};

const EDGE_TYPES = new Map([
  ['CONTAINS', { label: '药材—成分', stroke: '#876228', dash: 'none' }],
  ['HAS_TARGET_ASSOCIATION', { label: '成分—靶点', stroke: '#416b87', dash: '8 5' }]
]);
const UNKNOWN_EDGE = { label: '关系待识别', stroke: '#69615c', dash: '2 5' };
const HINT = '悬停或聚焦可高亮关联。点击节点查看档案，选择连线或在关系列表中核查依据。';

export function drawGraph(container, data, onEdge, onNode) {
  container.replaceChildren();

  const herbs = data.nodes.filter((n) => n.kind === 'Herb');
  const compounds = data.nodes.filter((n) => n.kind === 'Compound');
  const targets = data.nodes.filter((n) => n.kind === 'Target');

  // Clean toolbar: legend + concise summary + export actions
  const toolbar = document.createElement('div');
  toolbar.className = 'graph-toolbar';

  const legend = document.createElement('div');
  legend.className = 'graph-legend';
  for (const [kind, meta] of Object.entries(NODE_COLORS)) {
    const item = document.createElement('span');
    item.className = `legend-chip legend-${kind.toLowerCase()}`;
    item.textContent = meta.label;
    legend.append(item);
  }
  for (const meta of new Set(data.edges.map((e) => EDGE_TYPES.get(e.kind) || UNKNOWN_EDGE))) {
    const item = document.createElement('span');
    item.className = 'edge-key';
    const key = svg('svg', { width: 26, height: 8, 'aria-hidden': 'true' });
    key.append(svg('line', { x1: 0, y1: 4, x2: 26, y2: 4, stroke: meta.stroke, 'stroke-width': 3, 'stroke-dasharray': meta.dash }));
    item.append(key, meta.label);
    legend.append(item);
  }
  const summary = document.createElement('span');
  summary.className = 'graph-summary-text';
  summary.textContent = `共展示 ${data.nodes.length} 个节点、${data.edges.length} 条关联${data.truncated ? '（局部核心视图）' : ''}`;
  legend.append(summary);

  const exportBar = document.createElement('div');
  exportBar.className = 'graph-export-actions';

  const csvBtn = document.createElement('button');
  csvBtn.type = 'button';
  csvBtn.className = 'graph-tool-btn';
  csvBtn.textContent = '导出 CSV';

  const pngBtn = document.createElement('button');
  pngBtn.type = 'button';
  pngBtn.className = 'graph-tool-btn';
  pngBtn.textContent = '保存图片';

  exportBar.append(csvBtn, pngBtn);
  toolbar.append(legend, exportBar);

  const hint = document.createElement('p');
  hint.className = 'graph-legend-note';
  hint.setAttribute('aria-live', 'polite');
  hint.textContent = HINT;

  const frame = document.createElement('div');
  frame.className = 'graph-canvas';

  // Cleaner 2-column grid for targets so labels have generous breathing room
  const targetCols = targets.length > 10 ? 2 : 1;
  const targetRows = Math.ceil(targets.length / targetCols);
  const height = Math.max(460, targetRows * 48 + 110, compounds.length * 44 + 110);
  const width = targetCols === 2 ? 1060 : 920;

  const drawing = svg('svg', {
    viewBox: `0 0 ${width} ${height}`,
    width,
    height,
    role: 'group',
    'aria-label': '药材、成分与靶点关联图谱',
    xmlns: NS
  });

  const defs = svg('defs');
  const bgGrad = svg('linearGradient', { id: 'em-graph-bg', x1: '0%', y1: '0%', x2: '100%', y2: '100%' });
  bgGrad.append(
    svg('stop', { offset: '0%', 'stop-color': '#fbf9f4' }),
    svg('stop', { offset: '100%', 'stop-color': '#f4efe5' })
  );
  const shadow = svg('filter', { id: 'em-node-shadow', x: '-40%', y: '-40%', width: '180%', height: '180%' });
  shadow.append(svg('feDropShadow', { dx: '0', dy: '2', stdDeviation: '2.5', 'flood-color': '#332c27', 'flood-opacity': '0.16' }));
  defs.append(bgGrad, shadow);
  drawing.append(defs);

  drawing.append(svg('rect', { x: 0, y: 0, width, height, fill: 'url(#em-graph-bg)' }));

  const lanes = [
    { x: 64, title: '药材', color: '#8c4c46' },
    { x: 310, title: `化学成分 (${compounds.length})`, color: '#8d764d' },
    { x: 600, title: `关联靶点 (${targets.length})`, color: '#4a728e' }
  ];
  drawing.append(
    svg('line', { x1: 248, y1: 48, x2: 248, y2: height - 24, stroke: '#e2dacb', 'stroke-dasharray': '4 5', 'stroke-width': 1 }),
    svg('line', { x1: 556, y1: 48, x2: 556, y2: height - 24, stroke: '#e2dacb', 'stroke-dasharray': '4 5', 'stroke-width': 1 })
  );
  for (const lane of lanes) {
    const label = svg('text', {
      x: lane.x,
      y: 30,
      fill: lane.color,
      'font-size': 12,
      'font-weight': 600,
      'letter-spacing': '0.8',
      'font-family': 'system-ui, sans-serif'
    });
    label.textContent = lane.title;
    drawing.append(label);
  }

  const positions = new Map();
  herbs.forEach((n, i) => {
    positions.set(n.id, { x: 86, y: 60 + ((i + 1) * (height - 96)) / (herbs.length + 1) });
  });
  compounds.forEach((n, i) => {
    positions.set(n.id, { x: 326, y: 60 + ((i + 1) * (height - 96)) / (compounds.length + 1) });
  });
  targets.forEach((n, i) => {
    const col = targetCols === 2 ? i % 2 : 0;
    const row = targetCols === 2 ? Math.floor(i / 2) : i;
    const stepY = targetRows > 1 ? (height - 120) / (targetRows - 1) : 0;
    positions.set(n.id, {
      x: 616 + col * 214,
      y: targetRows === 1 ? height / 2 : 76 + row * Math.min(54, Math.max(40, stepY))
    });
  });

  // Build adjacency for hover focus highlighting
  const neighbors = new Map();
  for (const n of data.nodes) neighbors.set(n.id, new Set([n.id]));
  for (const e of data.edges) {
    neighbors.get(e.source)?.add(e.target);
    neighbors.get(e.target)?.add(e.source);
  }

  const nodeEls = new Map();
  const edgeEls = [];

  function setFocus(activeNodeIds, activeEdgeIds = null) {
    if (!activeNodeIds) {
      nodeEls.forEach((el) => el.classList.remove('is-dimmed', 'is-active'));
      edgeEls.forEach(({ el }) => el.classList.remove('is-dimmed', 'is-active'));
      return;
    }
    nodeEls.forEach((el, id) => {
      const hit = activeNodeIds.has(id);
      el.classList.toggle('is-active', hit);
      el.classList.toggle('is-dimmed', !hit);
    });
    edgeEls.forEach(({ el, edge }) => {
      const hit = activeEdgeIds ? activeEdgeIds.has(edge.id) : activeNodeIds.has(edge.source) && activeNodeIds.has(edge.target);
      el.classList.toggle('is-active', hit);
      el.classList.toggle('is-dimmed', !hit);
    });
  }

  // The list exposes even exactly overlapping edges with distinct IDs.
  const edgeList = document.createElement('details');
  edgeList.className = 'graph-edge-list';
  const toggle = document.createElement('summary');
  toggle.textContent = `关系列表（${data.edges.length}）`;
  const rows = document.createElement('div');
  edgeList.append(toggle, rows);
  const names = new Map(data.nodes.map((n) => [n.id, n.name || n.id]));
  const hitLayer = svg('g', { 'aria-hidden': 'true' });
  const edgeLayer = svg('g', { class: 'graph-edges' });
  for (const edge of data.edges) {
    const a = positions.get(edge.source);
    const b = positions.get(edge.target);
    if (!a || !b) continue;
    const dx = Math.max(54, Math.abs(b.x - a.x) * 0.45);
    const d = `M ${a.x} ${a.y} C ${a.x + dx} ${a.y}, ${b.x - dx} ${b.y}, ${b.x} ${b.y}`;
    const { stroke, dash, label } = EDGE_TYPES.get(edge.kind) || UNKNOWN_EDGE;
    const description = `${label} · ${names.get(edge.source)} → ${names.get(edge.target)}`;
    const hit = svg('path', {
      d, fill: 'none', stroke: 'transparent', 'stroke-width': 16, 'pointer-events': 'stroke', class: 'graph-edge-hit'
    });
    const path = svg('path', {
      d,
      fill: 'none',
      stroke,
      'stroke-dasharray': dash,
      'stroke-width': '2.4',
      'stroke-linecap': 'round',
      class: 'graph-edge',
      tabindex: 0,
      role: 'button',
      'aria-label': `查看依据 · ${description} · ${edge.id}`
    });
    const button = document.createElement('button');
    button.type = 'button';
    const id = document.createElement('small');
    id.textContent = edge.id;
    button.append(description, id);
    rows.append(button);
    const highlight = () => {
      setFocus(new Set([edge.source, edge.target]), new Set([edge.id]));
      hint.textContent = description;
    };
    const reset = () => {
      setFocus(null);
      hint.textContent = HINT;
    };
    for (const element of [hit, path, button]) {
      if (element !== button) {
        const title = svg('title');
        title.textContent = `查看依据 · ${description}`;
        element.append(title);
      }
      element.addEventListener('mouseenter', highlight);
      element.addEventListener('mouseleave', reset);
      element.addEventListener('focus', highlight);
      element.addEventListener('blur', reset);
      element.addEventListener('click', () => onEdge(edge));
    }
    path.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        onEdge(edge);
      }
    });
    hitLayer.append(hit);
    edgeLayer.append(path);
    edgeEls.push({ el: path, edge });
  }
  drawing.append(hitLayer, edgeLayer);

  const nodeLayer = svg('g', { class: 'graph-nodes' });
  for (const n of data.nodes) {
    const p = positions.get(n.id);
    if (!p) continue;
    const style = NODE_COLORS[n.kind] || NODE_COLORS.Compound;
    const g = svg('g', {
      class: 'graph-node',
      tabindex: 0,
      role: 'button',
      'aria-label': `${style.label}：${n.name || n.id}`
    });
    const halo = svg('circle', {
      class: 'node-halo',
      cx: p.x,
      cy: p.y,
      r: n.kind === 'Herb' ? 21 : 16,
      fill: style.halo,
      'fill-opacity': '0.14'
    });
    const circle = svg('circle', {
      cx: p.x,
      cy: p.y,
      r: n.kind === 'Herb' ? 13 : 10,
      fill: style.fill,
      stroke: style.stroke,
      'stroke-width': 2.2,
      filter: 'url(#em-node-shadow)'
    });
    const rawLabel = n.name || n.id;
    const maxLen = n.kind === 'Target' ? 14 : n.kind === 'Compound' ? 18 : 16;
    const text = svg('text', {
      x: p.x + (n.kind === 'Herb' ? 20 : 16),
      y: p.y + 4.5,
      fill: '#332c27',
      'font-size': n.kind === 'Herb' ? 14 : 12.5,
      'font-weight': n.kind === 'Herb' ? 600 : 400,
      'font-family': 'system-ui, sans-serif'
    });
    text.textContent = rawLabel.length > maxLen ? `${rawLabel.slice(0, maxLen - 1)}…` : rawLabel;

    const title = svg('title');
    title.textContent = `${style.label} · ${rawLabel} (${n.id}) — 点击打开详情`;

    const select = () => {
      if (onNode) {
        onNode(n);
        return;
      }
      hint.textContent = `${style.label}：${rawLabel} (${n.id})`;
    };
    const highlight = () => {
      setFocus(neighbors.get(n.id));
      hint.textContent = `${style.label}：${rawLabel} (${n.id}) — 点击查看详情档案`;
    };
    const reset = () => {
      setFocus(null);
      hint.textContent = HINT;
    };
    g.addEventListener('mouseenter', highlight);
    g.addEventListener('focus', highlight);
    g.addEventListener('mouseleave', reset);
    g.addEventListener('blur', reset);
    g.addEventListener('click', select);
    g.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        select();
      }
    });
    g.append(halo, circle, text, title);
    nodeLayer.append(g);
    nodeEls.set(n.id, g);
  }
  drawing.append(nodeLayer);

  frame.append(drawing);
  container.append(toolbar, hint);
  if (data.edges.length) container.append(edgeList);
  container.append(frame);

  csvBtn.addEventListener('click', () => {
    const rows = [
      ['record_kind', 'id', 'label_or_type', 'source', 'target', 'seed', 'core_release_id', 'evidence_release_id', 'truncated'],
      ...data.nodes.map((n) => ['node', n.id, n.name || n.kind, '', '', data.seed, data.release_id, data.read_context.evidence_release_id, data.truncated]),
      ...data.edges.map((e) => ['edge', e.id, e.kind, e.source, e.target, data.seed, data.release_id, data.read_context.evidence_release_id, data.truncated])
    ];
    const escape = (x) => '"' + String(x ?? '').replace(/"/g, '""').replace(/^\s*[=+@-]/, "'$&") + '"';
    download(
      new Blob(['\ufeff' + rows.map((r) => r.map(escape).join(',')).join('\r\n')], { type: 'text/csv;charset=utf-8' }),
      'ethnomedone-local-graph.csv'
    );
  });

  pngBtn.addEventListener('click', () => {
    const image = new Image();
    const url = URL.createObjectURL(new Blob([new XMLSerializer().serializeToString(drawing)], { type: 'image/svg+xml' }));
    image.onload = () => {
      const canvas = document.createElement('canvas');
      canvas.width = width;
      canvas.height = height + 64;
      const ctx = canvas.getContext('2d');
      ctx.fillStyle = '#f7f5f0';
      ctx.fillRect(0, 0, canvas.width, canvas.height);
      ctx.drawImage(image, 0, 64);
      ctx.fillStyle = '#332c27';
      ctx.font = '13px sans-serif';
      ctx.fillText(`EthnoMedOne 关联图谱 · 起点 ${data.seed} · 版本 ${data.release_id}`, 16, 26);
      ctx.fillStyle = '#7a7065';
      ctx.font = '12px sans-serif';
      ctx.fillText(`证据版本：${data.read_context.evidence_release_id || '未指定'} · 局部图${data.truncated ? '（已截断）' : ''} · ${data.nodes.length} 节点 / ${data.edges.length} 关联`, 16, 48);
      canvas.toBlob((blob) => download(blob, 'ethnomedone-local-graph.png'));
      URL.revokeObjectURL(url);
    };
    image.onerror = () => {
      hint.textContent = '图片导出失败，请重试或改用 CSV 导出。';
      URL.revokeObjectURL(url);
    };
    image.src = url;
  });
}
