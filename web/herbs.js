import { examples } from './examples.js';
import {
  $,
  readScope,
  showTab,
  visitView,
  readContext,
  contextUrl,
  node,
  appendTableRows,
  sourceLink,
  nextPage,
  guarded,
  pageBackend,
  initDatabase,
  initializePage
} from './ui.js';
import { entityLink, entityUrl } from './entity-links.js';
import { herbPicker } from './herb-picker.js';
import { drawGraph } from './local-graph.js';
import { formatActivity } from './evidence-ui.js';
import { openSourceDrawer, enableSourceDrawerDelegation } from './source-drawer.js';

// Preserve old bookmarks
if (location.hash === '#compare') {
  location.replace('/compare.html' + location.search);
}

enableSourceDrawerDelegation();

const VALID_VIEWS = new Set(Array.from(document.querySelectorAll('[data-view]'), (tab) => tab.dataset.view));
const urlView = new URLSearchParams(location.search).get('view');
const bodyDefault = document.body.dataset.defaultTab || 'compounds';
let activeView = VALID_VIEWS.has(urlView) ? urlView : bodyDefault;

let selected = null;
let generation = 0;
const queries = { compounds: readScope(), graph: readScope(), paths: readScope(), summary: readScope() };
const filters = new URLSearchParams(location.search);
let appliedSource = filters.get('source')?.slice(0, 100) || '';
$('#graph-source').value = $('#paths-source').value = appliedSource;
const loadedTabs = { compounds: null, graph: null, paths: null };

function viewParameters() {
  return { view: activeView !== bodyDefault ? activeView : '', source: appliedSource };
}

function updateViewTabs(view, userAction = false) {
  if (!VALID_VIEWS.has(view)) return;
  if (pageBackend === 'sqlite-baseline' && view !== 'compounds') view = 'compounds';
  activeView = view;
  if (userAction) {
    $('#graph-source').value = $('#paths-source').value = appliedSource;
    $('#error').hidden = true;
  }
  showTab($(`#tab-${view}`));
  const direct = $('#direct-page');
  if (direct) {
    direct.hidden = pageBackend === 'sqlite-baseline';
    direct.href = contextUrl('/graph.html', { q: selected?.id, source: appliedSource });
  }
  if (selected) {
    const url = contextUrl(location.pathname, { q: selected.id, ...viewParameters() });
    if (userAction) visitView(url);
    else history.replaceState(null, '', url);
  }
}

function reset() {
  generation++;
  Object.values(queries).forEach((query) => query.invalidate());
  selected = null;
  if ($('#direct-page')) $('#direct-page').href = contextUrl('/graph.html');
  loadedTabs.compounds = loadedTabs.graph = loadedTabs.paths = null;
  $('#explore-empty').hidden = false;
  $('#explore-content').hidden = true;
  $('#compounds-badge').hidden = true;
  $('#paths-badge').hidden = true;
  $('#compounds').replaceChildren();
  $('#local-graph').replaceChildren();
  $('#related').replaceChildren();
  $('#target-summary')?.replaceChildren();
}

const COMPOUND_HEADERS = ['化学成分', '编号', '收录来源', '依据溯源'];
const PATH_HEADERS = ['化学成分', '关联靶点', '来源数据库', '活性数据', '依据溯源'];

async function loadCompounds(serial) {
  const herb = selected;
  const request = queries.compounds.begin();
  const context = { ...readContext };
  $('#compounds').replaceChildren(node('p', '正在读取化学成分…', 'panel-description'));

  if (pageBackend === 'sqlite-baseline') {
    const detail = await request('/api/entities/herb/' + encodeURIComponent(herb.id));
    if (serial !== generation) return;
    $('#compounds-badge').textContent = String(detail.counts.compounds);
    $('#compounds-badge').hidden = false;
    $('#compounds').replaceChildren(
      node('div', `历史子集共收录 ${detail.counts.compounds} 个关联成分（展示前 20 项）。`, 'result-summary-bar')
    );
    appendTableRows(
      $('#compounds'),
      ['化学成分', '编号', '来源记录'],
      detail.related_items.map((r) => [entityLink('compound', r), r.id, r.relation_sources || r.sources]),
      true
    );
    loadedTabs.compounds = herb.id;
    return;
  }

  const out = await request(`/api/graph/herbs/${encodeURIComponent(herb.id)}/compounds`, { limit: 20 });
  if (serial !== generation) return;

  $('#compounds-badge').textContent = String(out.total);
  $('#compounds-badge').hidden = false;

  const summary = node('div', undefined, 'result-summary-bar');
  const sumText = node('span');
  sumText.append(
    document.createTextNode('共收录 '),
    node('strong', out.total.toLocaleString('zh-CN')),
    document.createTextNode(' 个关联化学成分')
  );
  summary.append(sumText);
  $('#compounds').replaceChildren(summary);

  const mapRow = (r, res) => {
    const ctx = res?.read_context || out.read_context || context;
    return [entityLink('compound', r.item, ctx), r.item.id, r.sources, sourceLink(r.relation_id, ctx, '查看依据')];
  };

  if (!out.items.length) {
    $('#compounds').append(node('p', '暂未收录该药材的化学成分记录。', 'panel-description'));
  } else {
    appendTableRows($('#compounds'), COMPOUND_HEADERS, out.items.map((r) => mapRow(r, out)), true);
    nextPage($('#compounds'), out, `/api/graph/herbs/${encodeURIComponent(herb.id)}/compounds`, { limit: 20 }, COMPOUND_HEADERS, mapRow);
  }
  loadedTabs.compounds = herb.id;
}

async function loadGraph(serial, force = false) {
  if (!selected || pageBackend === 'sqlite-baseline') return;
  const source = appliedSource;
  const cacheKey = `${selected.id}|${source}`;
  if (!force && loadedTabs.graph === cacheKey) return;
  const request = queries.graph.begin();
  loadedTabs.graph = null;

  $('#local-graph').replaceChildren(node('p', '正在绘制关联图谱…', 'panel-description'));
  const data = await request(`/api/graph/herbs/${encodeURIComponent(selected.id)}/subgraph`, {
    source,
    node_limit: 32,
    edge_limit: 60
  });
  if (serial !== generation) return;

  drawGraph(
    $('#local-graph'),
    data,
    (edge) => openSourceDrawer(edge.id, data.read_context),
    (item) => location.assign(entityUrl(item.kind.toLowerCase(), item.id, data.read_context))
  );
  loadedTabs.graph = cacheKey;
}

async function loadPaths(serial, force = false) {
  if (!selected || pageBackend === 'sqlite-baseline') return;
  const source = appliedSource;
  const cacheKey = `${selected.id}|${source}`;
  if (!force && loadedTabs.paths === cacheKey) return;
  const request = queries.paths.begin();
  loadedTabs.paths = null;
  $('#paths-badge').hidden = true;

  $('#related').replaceChildren(node('p', '正在查询靶点路径…', 'panel-description'));
  const out = await request(`/api/graph/herbs/${encodeURIComponent(selected.id)}/paths`, { limit: 20, source });
  if (serial !== generation) return;

  $('#paths-badge').textContent = String(out.distinct_targets);
  $('#paths-badge').hidden = false;

  const summary = node('div', undefined, 'result-summary-bar');
  const sumText = node('span');
  sumText.append(
    document.createTextNode('共找到 '),
    node('strong', out.total.toLocaleString('zh-CN')),
    document.createTextNode(' 条关联路径，涉及 '),
    node('strong', out.distinct_targets.toLocaleString('zh-CN')),
    document.createTextNode(' 个靶点')
  );
  summary.append(sumText);
  $('#related').replaceChildren(summary);

  const mapRow = (r, res) => {
    const ctx = res?.read_context || out.read_context;
    const sourcesCell = node('div', undefined, 'source-trigger-pair');
    sourcesCell.append(
      sourceLink(r.hc_relation_id, ctx, '药材—成分'),
      sourceLink(r.association.id, ctx, '成分—靶点')
    );
    return [
      entityLink('compound', { id: r.compound_id, name: r.compound_name }, ctx),
      entityLink('target', { id: r.target_id, name: r.gene_symbol || r.target_name }, ctx),
      r.association.source,
      formatActivity(r.association) || '—',
      sourcesCell
    ];
  };

  if (!out.items.length) {
    $('#related').append(node('p', source ? `来源“${source}”下暂无关联靶点路径。` : '暂未收录该药材的靶点路径。', 'panel-description'));
  } else {
    appendTableRows($('#related'), PATH_HEADERS, out.items.map((r) => mapRow(r, out)), true);
    nextPage(
      $('#related'),
      out,
      `/api/graph/herbs/${encodeURIComponent(selected.id)}/paths`,
      { limit: 20, source },
      PATH_HEADERS,
      mapRow
    );
  }
  loadedTabs.paths = cacheKey;
}

async function loadTargetSummary(serial) {
  if (!selected || pageBackend === 'sqlite-baseline') return;
  const request = queries.summary.begin();
  $('#target-summary').replaceChildren();
  const source = $('#paths-source').value.trim();
  if (appliedSource !== source) {
    throw new Error('请先应用路径来源筛选，再汇总靶点。');
  }
  const activity_type = $('#target-activity').value.trim();
  const threshold = $('#target-threshold').value.trim();
  if (threshold && !activity_type) throw new Error('填写 nM 阈值时请同时填写活性类型。');
  const params = { herb_id: selected.id, source, activity_type, limit: 20 };
  if (threshold) params.max_exact_value_nm = threshold;
  $('#target-summary').replaceChildren(node('p', '正在汇总靶点与来源…', 'panel-description'));
  const out = await request('/api/graph/target-summary', params);
  if (serial !== generation) return;
  const summary = node('div', undefined, 'result-summary-bar');
  const shown = out.truncated || out.items.length < out.distinct_targets
    ? `，按关联记录数显示前 ${out.items.length} 个靶点` : '';
  summary.append(node('span', `${source ? source + ' · ' : ''}涉及 ${out.distinct_targets} 个靶点，${out.total} 条成分—靶点关联，来自 ${out.distinct_sources} 个来源${shown}`));
  $('#target-summary').replaceChildren(summary);
  if (!out.items.length) {
    $('#target-summary').append(node('p', '当前筛选条件下暂无关联记录。', 'panel-description'));
    return;
  }
  appendTableRows($('#target-summary'), ['靶点', '关联成分数', '关联记录数'], out.items.map((item) => [entityLink('target', item, out.read_context), item.distinct_compounds, item.associations]), true);
}

async function ensureActiveTabLoaded(serial) {
  if (!selected) return;
  if (activeView === 'compounds' && loadedTabs.compounds !== selected.id) {
    await loadCompounds(serial);
  } else if (activeView === 'graph') {
    await loadGraph(serial);
  } else if (activeView === 'paths') {
    await loadPaths(serial);
  }
}

async function onSelectHerb(herb) {
  reset();
  const serial = generation;
  selected = herb;
  $('#explore-empty').hidden = true;
  $('#explore-content').hidden = false;
  $('#detail-title').textContent = herb.name || herb.id;
  $('#selected-herb-sub').textContent = [herb.latin_name, herb.id].filter(Boolean).join(' · ');

  $('#herb-profile-link').href = entityUrl('herb', herb.id, readContext);
  $('#herb-compare-link').href = contextUrl('/compare.html', { first: herb.id }, readContext);
  $('#herb-compare-link').hidden = pageBackend === 'sqlite-baseline';

  updateViewTabs(activeView);
  await ensureActiveTabLoaded(serial);
}

document.querySelectorAll('.workspace-tab').forEach((btn) => {
  btn.addEventListener('click', () => {
    const view = btn.dataset.view;
    updateViewTabs(view, true);
    if (selected) {
      const serial = generation;
      guarded(null, () => ensureActiveTabLoaded(serial));
    }
  });
});

function clearSummary() {
  queries.summary.invalidate();
  $('#target-summary')?.replaceChildren();
}

function applySource(value) {
  clearSummary();
  appliedSource = value.trim();
  $('#graph-source').value = $('#paths-source').value = appliedSource;
  updateViewTabs(activeView);
}

for (const id of ['graph-source', 'paths-source', 'target-activity', 'target-threshold']) {
  $('#' + id)?.addEventListener('input', clearSummary);
}

$('#graph-options').addEventListener('submit', (e) => {
  e.preventDefault();
  if (!selected) return;
  const serial = generation;
  applySource($('#graph-source').value);
  guarded(e.submitter, () => loadGraph(serial, true));
});

$('#paths-options').addEventListener('submit', (e) => {
  e.preventDefault();
  if (!selected) return;
  const serial = generation;
  applySource($('#paths-source').value);
  guarded(e.submitter, () => loadPaths(serial, true));
});

$('#target-summary-options')?.addEventListener('submit', (e) => {
  e.preventDefault();
  if (!selected) return;
  guarded(e.submitter, () => loadTargetSummary(generation));
});

const picker = herbPicker(
  onSelectHerb,
  reset,
  () => pageBackend === 'sqlite-baseline',
  viewParameters
);

initializePage(async () => {
  const data = await initDatabase();
  const { names, demoGraph } = examples(data);
  document.querySelectorAll('[data-graph-query]').forEach((button, index) => {
    if (!names[index]) button.hidden = true;
    else button.dataset.graphQuery = button.textContent = names[index];
  });
  if (demoGraph) {
    $('#query').placeholder = '如合成甲药、H0000001';
    $('#graph-source').placeholder = $('#paths-source').placeholder = '如 TEST，留空显示全部';
  }
  if (pageBackend === 'sqlite-baseline') {
    $('.page-intro .intro').textContent = '当前 SQLite 子集提供药材与成分检索。图谱和靶点路径需启用 Neo4j。';
    $('#tab-graph').hidden = true;
    $('#tab-paths').hidden = true;
    updateViewTabs('compounds');
  } else {
    updateViewTabs(activeView);
  }
  await picker.initialize();
});
