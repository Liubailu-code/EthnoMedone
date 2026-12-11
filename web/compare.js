import {
  $,
  api,
  contextUrl,
  node,
  appendTableRows,
  candidates,
  sourceLink,
  nextPage,
  guarded,
  initGraph,
  initializePage
} from './ui.js';
import { entityLink } from './entity-links.js';
import { enableSourceDrawerDelegation } from './source-drawer.js';

enableSourceDrawerDelegation();

const params = new URLSearchParams(location.search);
const requestedTab = params.get('tab');
const defaultMode = document.body.dataset.defaultMode || 'compare';
let activeMode = ['reverse', 'compare', 'many', 'compound'].includes(requestedTab) ? requestedTab : defaultMode;

function setMode(mode, updateHistory = true) {
  activeMode = mode;
  document.querySelectorAll('.mode-tab').forEach((btn) => {
    const selected = btn.dataset.mode === mode;
    btn.classList.toggle('selected', selected);
    btn.setAttribute('aria-selected', String(selected));
  });
  $('#panel-compare').hidden = mode !== 'compare';
  if ($('#panel-many')) $('#panel-many').hidden = mode !== 'many';
  if ($('#panel-compound')) $('#panel-compound').hidden = mode !== 'compound';
  $('#panel-reverse').hidden = mode !== 'reverse';
  if ($('#error')) $('#error').hidden = true;
  if (updateHistory) {
    history.replaceState(null, '', contextUrl(location.pathname, mode === defaultMode ? {} : { tab: mode }));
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
    const input = $('#' + field);
    input.dataset.resolvedId = '';
    input.dataset.resolvedName = '';
    $('#' + field + '-help').textContent = '提交后将自动匹配药材实体';
  });
}

async function resolveHerb(field) {
  const input = $('#' + field);
  const presetId = input.dataset.resolvedId;
  const queryValue = presetId || input.value.trim();
  if (!queryValue) return null;

  const out = await api('/api/graph/herbs', { q: queryValue, limit: 20 });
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
  const [first, second] = await Promise.all([resolveHerb('first'), resolveHerb('second')]);
  if (!first || !second) {
    throw new Error('请先在上方候选中点选具体的药材，再查看共同成分。');
  }
  if (first.id === second.id) {
    throw new Error('请选择两味不同的药材进行对比。');
  }
  const out = await api('/api/graph/compare', { first_id: first.id, second_id: second.id, limit: 100 });
  history.replaceState(
    null,
    '',
    contextUrl(location.pathname, {
      ...(defaultMode !== 'compare' ? { tab: 'compare' } : {}),
      first: first.id,
      second: second.id
    })
  );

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
  const values = $('#many-herbs').value.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
  if (values.length < 2 || values.length > 5) throw new Error('请填写 2–5 味不同药材，每行一味。');
  const resolved = [];
  for (const value of values) {
    const out = await api('/api/graph/herbs', { q: value, limit: 20 });
    if (out.resolution !== 'unique_exact') throw new Error(`“${value}”未唯一匹配，请先使用明确的药材编号。`);
    resolved.push(out.items[0].item);
  }
  const out = await api('/api/graph/compare-many', { herb_ids: resolved.map((item) => item.id), limit: 100 });
  const summary = node('div', undefined, 'result-summary-bar');
  summary.append(node('span', `${resolved.map((item) => item.name || item.id).join('、')} 共收录 ${out.total} 个共同成分`));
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
  const out = await api('/api/graph/resolve', { q: query, entity_type: 'Compound', limit: 20 });
  $('#compound-candidates').replaceChildren();
  $('#compound-result').replaceChildren();
  if (out.resolution !== 'unique_exact') {
    candidates($('#compound-candidates'), out, (item) => {
      $('#compound-query').value = item.id;
      guarded(null, runCompound);
    }, '化合物');
    return;
  }
  const compound = out.items[0].item;
  const related = await api(`/api/graph/compounds/${encodeURIComponent(compound.id)}/herbs`, { limit: 100 });
  $('#compound-result').append(node('div', `${compound.name || compound.id} 当前版本关联 ${related.total} 味药材`, 'result-summary-bar'));
  if (!related.items.length) {
    $('#compound-result').append(node('p', '当前版本暂未收录该成分的药材关联。', 'panel-description'));
    return;
  }
  appendTableRows($('#compound-result'), ['药材', '编号', '来源'], related.items.map((row) => [entityLink('herb', row.item, related.read_context), row.item.id, row.sources]), true);
}

if ($('#compound-form')) $('#compound-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, runCompound);
});

$('#swap-herbs').addEventListener('click', () => {
  const f = $('#first');
  const s = $('#second');
  const temp = { val: f.value, id: f.dataset.resolvedId, name: f.dataset.resolvedName };
  setHerbField('first', s.dataset.resolvedId, s.dataset.resolvedName || s.value);
  setHerbField('second', temp.id, temp.name || temp.val);
});

document.querySelectorAll('[data-pair]').forEach((btn) => {
  btn.addEventListener('click', () => {
    const [a, b] = btn.dataset.pair.split('|').map((part) => part.split(':'));
    setHerbField('first', a[0], a[1]);
    setHerbField('second', b[0], b[1]);
    guarded(btn, runCompare);
  });
});

/* ===== Mode 2: Target Reverse Lookup ===== */
const REVERSE_HEADERS = ['关联药材', '桥梁成分', '依据溯源'];

async function runReverse() {
  const q = $('#target-query').value.trim();
  const source = $('#target-source').value.trim();
  if (!q) return;

  const resolved = await api('/api/graph/resolve', { q, entity_type: 'Target', limit: 20 });
  $('#target-candidates').replaceChildren();
  $('#reverse-result').replaceChildren();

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
    throw new Error('请从上方候选中选择一个具体靶点。');
  }

  const target = resolved.items[0].item;
  const out = await api(`/api/graph/targets/${encodeURIComponent(target.id)}/herbs`, { limit: 20, source });
  history.replaceState(
    null,
    '',
    contextUrl(location.pathname, {
      ...(defaultMode !== 'reverse' ? { tab: 'reverse' } : {}),
      q: target.id,
      ...(source ? { source } : {})
    })
  );

  const summary = node('div', undefined, 'result-summary-bar');
  const sumText = node('span');
  sumText.append(
    node('strong', target.gene_symbol || target.name || target.id),
    document.createTextNode(' 共反向关联到 '),
    node('strong', out.total.toLocaleString('zh-CN')),
    document.createTextNode(' 条药材—成分路径')
  );
  const profileLink = entityLink('target', target, out.read_context, '查看靶点档案 ↗');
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
  const status = await initGraph();
  if (status.data_mode === 'synthetic') {
    setHerbField('first', 'H0000001', '合成甲药');
    setHerbField('second', 'H0000002', '合成乙药');
    const presets = $('#compare-presets');
    if (presets) presets.hidden = true;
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

  setMode(activeMode, false);

  const firstParam = params.get('first');
  const secondParam = params.get('second');
  if (firstParam || secondParam) {
    setMode('compare', false);
    if (firstParam) {
      $('#first').value = firstParam.slice(0, 120);
      $('#first').dataset.resolvedId = /^H\d{7}$/.test(firstParam) ? firstParam : '';
      $('#first-help').textContent = '已从链接带入';
    }
    if (secondParam) {
      $('#second').value = secondParam.slice(0, 120);
      $('#second').dataset.resolvedId = /^H\d{7}$/.test(secondParam) ? secondParam : '';
      $('#second-help').textContent = '已从链接带入';
    }
    if (firstParam && secondParam) {
      await runCompare();
    }
  }

  const compoundQ = params.get('q');
  if ($('#compound-form') && requestedTab === 'compound' && compoundQ) {
    setMode('compound', false);
    $('#compound-query').value = compoundQ.slice(0, 300);
    await runCompound();
  }
  const targetQ = params.get('q');
  const targetSource = params.get('source');
  if (targetQ && requestedTab !== 'compound') {
    setMode('reverse', false);
    $('#target-query').value = targetQ.slice(0, 300);
    if (targetSource) $('#target-source').value = targetSource.slice(0, 100);
    await runReverse();
  }
});
