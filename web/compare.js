import {
  $,
  api,
  readScope,
  showTab,
  visitView,
  contextUrl,
  node,
  appendTableRows,
  candidates,
  sourceLink,
  nextPage,
  guarded,
  initDatabase,
  initializePage
} from './ui.js';
import { entityLink } from './entity-links.js';
import { enableSourceDrawerDelegation } from './source-drawer.js';

enableSourceDrawerDelegation();

const params = new URLSearchParams(location.search);
const requestedTab = params.get('tab');
const defaultMode = document.body.dataset.defaultMode || 'compare';
const availableModes = new Set(Array.from(document.querySelectorAll('[data-mode]'), (button) => button.dataset.mode));
let activeMode = availableModes.has(requestedTab) ? requestedTab : defaultMode;

const scopes = { compare: readScope(), many: readScope(), compound: readScope(), reverse: readScope() };
const applied = {};
function remember(mode, fields, userAction = false) {
  applied[mode] = fields;
  if (mode === 'reverse' && $('#direct-page')) $('#direct-page').href = contextUrl('/reverse.html', fields);
  if (mode !== activeMode) return;
  const url = contextUrl(location.pathname, { tab: mode !== defaultMode ? mode : '', ...fields });
  if (userAction) visitView(url);
  else history.replaceState(null, '', url);
}

function setMode(mode, updateHistory = true) {
  activeMode = mode;
  showTab($(`#mode-${mode}`));
  if ($('#error')) $('#error').hidden = true;
  if (updateHistory) {
    remember(mode, applied[mode] || {}, true);
  }
}

document.querySelectorAll('.mode-tab').forEach((btn) => {
  btn.addEventListener('click', () => setMode(btn.dataset.mode));
});

/* ===== Mode 1: Herb Shared Compound Comparison ===== */
function setHerbField(field, id, name) {
  const input = $('#' + field);
  input.value = name || id;
  input.dataset.resolvedId = id || '';
  input.dataset.resolvedName = name || '';
  $('#' + field + '-help').textContent = id ? `已选：${name || id}（${id}）` : '请输入药材名称或编号';
  $('#' + field + '-candidates').replaceChildren();
}

for (const field of ['first', 'second']) {
  $('#' + field).addEventListener('input', () => {
    scopes.compare.invalidate();
    $('#comparison').replaceChildren();
    $('#' + field + '-candidates').replaceChildren();
    const input = $('#' + field);
    input.dataset.resolvedId = '';
    input.dataset.resolvedName = '';
    $('#' + field + '-help').textContent = '提交后将自动匹配药材实体';
  });
}

async function resolveHerb(field, request) {
  const input = $('#' + field);
  const presetId = input.dataset.resolvedId;
  const queryValue = presetId || input.value.trim();
  if (!queryValue) return null;

  const out = await request('/api/graph/herbs', { q: queryValue, limit: 20 });
  const box = $('#' + field + '-candidates');
  box.replaceChildren();

  if (out.resolution !== 'unique_exact') {
    candidates(
      box,
      out,
      (h) => {
        setHerbField(field, h.id, h.name || h.id);
        // Auto-run comparison if both sides are now resolved
        if ($('#first').dataset.resolvedId && $('#second').dataset.resolvedId) {
          guarded(null, runCompare);
        }
      },
      '药材'
    );
    return null;
  }
  const herb = out.items[0].item;
  setHerbField(field, herb.id, herb.name || herb.id);
  return herb;
}

const COMPARE_HEADERS = ['化学成分', '编号'];

async function runCompare() {
  $('#comparison').replaceChildren();
  const request = scopes.compare.begin();
  const [first, second] = await Promise.all([resolveHerb('first', request), resolveHerb('second', request)]);
  if (!first || !second) {
    remember('compare', { first: first?.id || $('#first').value, second: second?.id || $('#second').value });
    return;
  }
  if (first.id === second.id) {
    throw new Error('请选择两味不同的药材进行对比。');
  }
  const out = await request('/api/graph/compare', { first_id: first.id, second_id: second.id, limit: 100 });
  remember('compare', { first: first.id, second: second.id });

  const summary = node('div', undefined, 'result-summary-bar');
  const sumText = node('span');
  sumText.append(
    node('strong', first.name || first.id),
    document.createTextNode(' 与 '),
    node('strong', second.name || second.id),
    document.createTextNode(' 共收录 '),
    node('strong', out.total.toLocaleString('zh-CN')),
    document.createTextNode(' 个共同化学成分')
  );
  summary.append(sumText);
  $('#comparison').replaceChildren(summary);

  if (!out.items.length) {
    $('#comparison').append(node('p', '当前数据库中未发现这两味药材的共同成分记录。', 'panel-description'));
    return;
  }

  const mapRow = (r, res) => {
    const ctx = res?.read_context || out.read_context;
    return [entityLink('compound', r, ctx), r.id];
  };
  appendTableRows($('#comparison'), COMPARE_HEADERS, out.items.map((r) => mapRow(r, out)), true);
  nextPage(
    $('#comparison'),
    out,
    '/api/graph/compare',
    { first_id: first.id, second_id: second.id, limit: 100 },
    COMPARE_HEADERS,
    mapRow
  );
}

$('#compare-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, runCompare);
});

async function runMany() {
  const request = scopes.many.begin();
  $('#many-result').replaceChildren();
  const values = $('#many-herbs').value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
  if (values.length < 2 || values.length > 5) throw new Error('请填写 2–5 味不同药材，每行一味。');
  const resolved = [];
  for (const value of values) {
    const out = await request('/api/graph/herbs', { q: value, limit: 20 });
    if (out.resolution !== 'unique_exact') throw new Error(`“${value}”未唯一匹配，请先使用明确的药材编号。`);
    resolved.push(out.items[0].item);
  }
  const herb_ids = resolved.map((item) => item.id);
  if (new Set(herb_ids).size !== herb_ids.length) throw new Error('药材重复，请选择不同药材。');
  const out = await request('/api/graph/compare-many', { herb_ids });
  remember('many', { herb_ids });
  const summary = node('div', undefined, 'result-summary-bar');
  const shown = out.truncated ? `（显示前 ${out.items.length} 项）` : '';
  summary.append(node('span', `${resolved.map((item) => item.name || item.id).join('、')} 共收录 ${out.total} 个共同成分${shown}`));
  $('#many-result').replaceChildren(summary);
  if (!out.items.length) {
    $('#many-result').append(node('p', '当前发布版本中未发现全部药材共有的成分记录。', 'panel-description'));
    return;
  }
  appendTableRows($('#many-result'), ['化学成分', '编号'], out.items.map((item) => [entityLink('compound', item, out.read_context), item.id]), true);
}

if ($('#many-form')) $('#many-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, runMany);
});

async function runCompound() {
  const query = $('#compound-query').value.trim();
  const request = scopes.compound.begin();
  $('#compound-candidates').replaceChildren();
  $('#compound-result').replaceChildren();
  const out = await request('/api/graph/resolve', { q: query, entity_type: 'Compound', limit: 20 });
  remember('compound', { q: query });
  if (out.resolution !== 'unique_exact') {
    candidates($('#compound-candidates'), out, (item) => {
      $('#compound-query').value = item.id;
      guarded(null, runCompound);
    }, '化合物');
    return;
  }
  const compound = out.items[0].item;
  const path = `/api/graph/compounds/${encodeURIComponent(compound.id)}/herbs`;
  const related = await request(path, { limit: 100 });
  remember('compound', { q: compound.id });
  $('#compound-result').append(node('div', `${compound.name || compound.id} 当前版本关联 ${related.total} 味药材`, 'result-summary-bar'));
  if (!related.items.length) {
    $('#compound-result').append(node('p', '当前版本暂未收录该成分的药材关联。', 'panel-description'));
    return;
  }
  const headers = ['药材', '编号', '来源', '依据溯源'];
  const mapRow = (row, page) => [
    entityLink('herb', row.item, page.read_context), row.item.id, row.sources,
    sourceLink(row.relation_id, page.read_context)
  ];
  const container = $('#compound-result');
  appendTableRows(container, headers, related.items.map((row) => mapRow(row, related)), true);
  nextPage(container, related, path, { limit: 100 }, headers, mapRow);
}

if ($('#compound-form')) $('#compound-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, runCompound);
});

$('#swap-herbs').addEventListener('click', () => {
  scopes.compare.invalidate();
  $('#comparison').replaceChildren();
  const f = $('#first');
  const s = $('#second');
  const temp = { val: f.value, id: f.dataset.resolvedId, name: f.dataset.resolvedName };
  setHerbField('first', s.dataset.resolvedId, s.dataset.resolvedName || s.value);
  setHerbField('second', temp.id, temp.name || temp.val);
  remember('compare', { first: f.dataset.resolvedId || f.value, second: s.dataset.resolvedId || s.value });
});

const pairIds = [['H0003668', 'H0001115'], ['H0001882', 'H0003799'], ['H0002463', 'H0001779']];

async function initPairs(synthetic, prefill) {
  const presets = $('#compare-presets');
  const pairs = synthetic ? [['H0000001', 'H0000002']] : pairIds;
  const resolved = await Promise.allSettled(pairs.map((ids) => Promise.all(ids.map(async (id) => {
    const out = await api('/api/graph/herbs', { q: id, limit: 1 });
    const herb = out.items[0]?.item;
    return out.resolution === 'unique_exact' && herb?.id === id && herb.name ? herb : null;
  }))));
  let count = 0;
  for (const result of resolved) {
    if (result.status !== 'fulfilled' || !result.value.every(Boolean)) continue;
    const [a, b] = result.value;
    const fill = () => {
      setHerbField('first', a.id, a.name);
      setHerbField('second', b.id, b.name);
    };
    const button = node('button', `${a.name} × ${b.name}`, 'preset-chip');
    button.type = 'button';
    button.dataset.pair = [a.id, b.id].join('|');
    button.addEventListener('click', () => {
      fill();
      guarded(button, runCompare);
    });
    presets.append(button);
    if (prefill && !count && !$('#first').value && !$('#second').value) fill();
    count++;
  }
  presets.hidden = !count;
}

for (const [mode, fields] of Object.entries({
  many: ['many-herbs'], compound: ['compound-query'], reverse: ['target-query', 'target-source']
})) {
  for (const field of fields) {
    $('#' + field)?.addEventListener('input', () => {
      scopes[mode].invalidate();
      $('#' + mode + '-result').replaceChildren();
      if (mode !== 'many') $(mode === 'reverse' ? '#target-candidates' : '#compound-candidates').replaceChildren();
    });
  }
}

/* ===== Mode 2: Target Reverse Lookup ===== */
const REVERSE_HEADERS = ['关联药材', '桥梁成分', '依据溯源'];

async function runReverse() {
  const q = $('#target-query').value.trim();
  const source = $('#target-source').value.trim();
  if (!q) return;

  const request = scopes.reverse.begin();
  $('#target-candidates').replaceChildren();
  $('#reverse-result').replaceChildren();

  const resolved = await request('/api/graph/resolve', { q, entity_type: 'Target', limit: 20 });
  remember('reverse', { q, source });
  if (resolved.resolution !== 'unique_exact') {
    candidates(
      $('#target-candidates'),
      resolved,
      (t) => {
        $('#target-query').value = t.id;
        $('#target-candidates').replaceChildren();
        guarded(null, runReverse);
      },
      '靶点'
    );
    return;
  }

  const target = resolved.items[0].item;
  const out = await request(`/api/graph/targets/${encodeURIComponent(target.id)}/herbs`, { limit: 20, source });
  remember('reverse', { q: target.id, source });

  const summary = node('div', undefined, 'result-summary-bar');
  const sumText = node('span');
  sumText.append(
    node('strong', target.gene_symbol || target.name || target.id),
    document.createTextNode(' 共反向关联到 '),
    node('strong', out.total.toLocaleString('zh-CN')),
    document.createTextNode(' 条药材—成分路径')
  );
  const profileLink = entityLink('target', target, out.read_context, '查看靶点档案');
  summary.append(sumText, profileLink);
  $('#reverse-result').replaceChildren(summary);

  if (!out.items.length) {
    $('#reverse-result').append(
      node('p', source ? `在来源“${source}”中未查到该靶点的反向关联记录。` : '当前数据中暂未收录该靶点的药材关联记录。', 'panel-description')
    );
    return;
  }

  const mapRow = (r, res) => {
    const ctx = res?.read_context || out.read_context;
    const sourcesCell = node('div', undefined, 'source-trigger-pair');
    sourcesCell.append(
      sourceLink(r.hc_relation_id, ctx, '药材—成分'),
      sourceLink(r.association.id, ctx, '成分—靶点')
    );
    return [
      entityLink('herb', { id: r.herb_id, name: r.herb_name }, ctx),
      entityLink('compound', { id: r.compound_id, name: r.compound_name }, ctx),
      sourcesCell
    ];
  };

  appendTableRows($('#reverse-result'), REVERSE_HEADERS, out.items.map((r) => mapRow(r, out)), true);
  nextPage(
    $('#reverse-result'),
    out,
    `/api/graph/targets/${encodeURIComponent(target.id)}/herbs`,
    { limit: 20, source },
    REVERSE_HEADERS,
    mapRow
  );
}

$('#reverse-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, runReverse);
});

document.querySelectorAll('[data-target-example]').forEach((btn) => {
  btn.addEventListener('click', () => {
    $('#target-query').value = btn.dataset.targetExample;
    guarded(btn, runReverse);
  });
});

/* ===== Initialization ===== */
initializePage(async () => {
  setMode(activeMode, false);
  const status = await initDatabase();
  if (status.backend === 'sqlite-baseline') {
    if ($('#direct-page')) $('#direct-page').hidden = true;
    const notice = node('p', '关联分析需要 Neo4j 图谱。当前 SQLite 子集支持药材和成分查询。', 'panel-description');
    const link = node('a', '前往本草探索', 'button secondary');
    link.href = '/herbs.html';
    $('.graph-main').replaceChildren(notice, link);
    return;
  }
  if ($('#direct-page')) $('#direct-page').href = contextUrl('/reverse.html');
  if (status.data_mode === 'synthetic') {
    if ($('#many-herbs')) $('#many-herbs').placeholder = '合成甲药\n合成乙药';
    $('#target-source').placeholder = '例如 TEST';
    $('#target-query').placeholder = '例如 T0000001（合成靶点）';
    const rPresets = $('#reverse-presets');
    if (rPresets) {
      rPresets.replaceChildren(node('span', '示例'));
      const chip = node('button', 'T0000001', 'preset-chip');
      chip.type = 'button';
      chip.addEventListener('click', () => {
        $('#target-query').value = 'T0000001';
        guarded(chip, runReverse);
      });
      rPresets.append(chip);
    }
  }

  if (status.data_mode !== 'synthetic') {
    $('#target-source').placeholder = '例如 NPASS，留空显示全部';
    for (const button of document.querySelectorAll('[data-target-example]')) {
      const q = button.dataset.targetExample;
      api('/api/graph/resolve', { q, entity_type: 'Target', limit: 1 })
        .then((out) => { button.hidden = !out.items.length; })
        .catch(() => { button.hidden = true; });
    }
  }
  const firstParam = params.get('first');
  const secondParam = params.get('second');
  await initPairs(status.data_mode === 'synthetic', !firstParam && !secondParam);
  if ((firstParam || secondParam) && (!requestedTab || activeMode === 'compare')) {
    setMode('compare', false);
    for (const field of ['first', 'second']) setHerbField(field, '', (params.get(field) || '').slice(0, 120));
    if (firstParam && secondParam) await runCompare();
    else {
      await resolveHerb(firstParam ? 'first' : 'second', scopes.compare.begin());
      remember('compare', { first: firstParam, second: secondParam });
    }
    return;
  }
  if (activeMode === 'many' && params.has('herb_ids') && $('#many-form')) {
    $('#many-herbs').value = params.getAll('herb_ids').join('\n');
    await runMany();
    return;
  }

  const compoundQ = params.get('q');
  if ($('#compound-form') && requestedTab === 'compound' && compoundQ) {
    setMode('compound', false);
    $('#compound-query').value = compoundQ.slice(0, 300);
    await runCompound();
  }
  const targetQ = params.get('q');
  const targetSource = params.get('source');
  if (targetQ && (!requestedTab || activeMode === 'reverse')) {
    setMode('reverse', false);
    $('#target-query').value = targetQ.slice(0, 300);
    if (targetSource) $('#target-source').value = targetSource.slice(0, 100);
    await runReverse();
  }
});
