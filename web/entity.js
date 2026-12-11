import { $, node, appendTableRows, sourceLink } from './ui.js';
import { entityLink, entityUrl } from './entity-links.js';
import { formatActivity } from './evidence-ui.js';
import { enableSourceDrawerDelegation } from './source-drawer.js';

enableSourceDrawerDelegation();

const input = new URLSearchParams(location.search);
const kind = input.get('type');
const id = input.get('id');

let context = {};
let data;
let nextCursor = null;
let targetCursor = null;

for (const key of ['core_release_id', 'evidence_release_id', 'identity_release_id', 'profile_release_id']) {
  if (input.get(key)) context[key] = input.get(key);
}

const KIND_LABELS = { herb: '药材', compound: '化学成分', target: '生物靶点' };

const FIELD_GROUPS = {
  herb: [
    {
      title: '本草与基源',
      fields: [
        ['latin_name', '拉丁学名'],
        ['latin_name_binomial', '拉丁双名'],
        ['pinyin', '拼音'],
        ['family_cn', '科名'],
        ['family', '科属（拉丁）'],
        ['species_cn', '种名'],
        ['drug_category', '药材类别'],
        ['use_part', '入药部位']
      ]
    },
    {
      title: '民族医药与别名',
      fields: [
        ['ethnic_group', '民族归属'],
        ['ethnic_names_cn', '民族药中文名'],
        ['ethnic_names_native', '民族语名称'],
        ['ethnic_names_pinyin', '民族药名拼音'],
        ['aliases_cn', '常用别名'],
        ['latin_synonyms_raw', '拉丁异名']
      ]
    },
    {
      title: '药性与性状',
      fields: [
        ['nature', '药性'],
        ['flavor', '药味'],
        ['theoretical_class', '传统归类'],
        ['characteristics', '药材特征'],
        ['morphology', '形态特征'],
        ['physicochemical', '理化特征']
      ]
    },
    {
      title: '生境、采收与收录',
      fields: [
        ['habitat', '生境与分布'],
        ['cultivation', '栽培信息'],
        ['harvesting', '采收信息'],
        ['processing', '炮制加工'],
        ['standard_inclusion', '标准收录'],
        ['conservation_status', '保护状态'],
        ['resource_sustainability', '资源可持续性'],
        ['source_books', '参考典籍'],
        ['sources', '收录来源']
      ]
    }
  ],
  compound: [
    {
      title: '理化属性与结构',
      fields: [
        ['molecular_formula', '分子式'],
        ['molecular_weight', '分子量'],
        ['inchikey', 'InChIKey'],
        ['canonical_smiles', 'Canonical SMILES'],
        ['smiles', 'SMILES'],
        ['identity_level', '实体匹配等级'],
        ['evidence_level', '来源匹配等级']
      ]
    },
    {
      title: '外部数据库编号',
      fields: [
        ['cas_no', 'CAS 号'],
        ['pubchem_cid', 'PubChem CID'],
        ['chembl_id', 'ChEMBL ID'],
        ['drugbank_id', 'DrugBank ID'],
        ['source_dbs', '来源数据库'],
        ['sources', '收录来源']
      ]
    }
  ],
  target: [
    {
      title: '靶点资料',
      fields: [
        ['gene_symbol', '基因符号'],
        ['uniprot_id', 'UniProt ID'],
        ['organism', '所属物种'],
        ['description', '功能描述'],
        ['sources', '收录来源']
      ]
    }
  ]
};

const HIGHLIGHTS = {
  herb: [
    ['family_cn', '科属'],
    ['ethnic_group', '民族归属'],
    ['use_part', '入药部位'],
    ['nature', '药性'],
    ['flavor', '药味']
  ],
  compound: [
    ['molecular_formula', '分子式'],
    ['molecular_weight', '分子量'],
    ['cas_no', 'CAS'],
    ['identity_level', '匹配等级']
  ],
  target: [
    ['gene_symbol', '基因'],
    ['uniprot_id', 'UniProt'],
    ['organism', '物种']
  ]
};

async function api(path, params = {}) {
  const merged = {};
  for (const [k, v] of Object.entries({ ...context, ...params })) {
    if (v !== undefined && v !== null && v !== '') merged[k] = v;
  }
  const r = await fetch(`${path}?${new URLSearchParams(merged)}`, { signal: AbortSignal.timeout(15000) });
  const out = await r.json();
  if (!r.ok) throw new Error(typeof out.detail === 'string' ? out.detail : '未能加载实体档案，请稍后重试。');
  return out;
}

function actionBtn(text, url, primary = false) {
  const a = node('a', text, primary ? 'button primary' : 'button secondary');
  a.href = url;
  return a;
}

function hasVal(v) {
  return v !== undefined && v !== null && String(v).trim() !== '';
}

function formatFieldValue(key, value) {
  if ((key === 'identity_level' || key === 'evidence_level') && /^[ABC]$/.test(String(value).trim())) {
    return `${value} 级（实体结构对齐度，非疗效等级）`;
  }
  return String(value);
}

function renderGroupedFields(item) {
  const container = $('#field-groups');
  container.replaceChildren();
  const groups = FIELD_GROUPS[kind] || [];
  let renderedCount = 0;

  for (const group of groups) {
    const entries = group.fields.filter(([k]) => hasVal(item[k]));
    if (!entries.length) continue;
    renderedCount++;
    const block = node('div', undefined, 'field-group-block');
    if (groups.length > 1) block.append(node('h3', group.title, 'field-group-title'));
    const dl = node('dl', undefined, 'field-grid');
    for (const [k, label] of entries) {
      dl.append(node('dt', label), node('dd', formatFieldValue(k, item[k])));
    }
    block.append(dl);
    container.append(block);
  }

  if (!renderedCount) {
    container.append(node('p', '当前仅收录基础名称与关联关系，暂无更多扩展属性。', 'muted'));
  }
}

function renderHighlights(item) {
  const bar = $('#entity-highlights');
  bar.replaceChildren();
  const specs = HIGHLIGHTS[kind] || [];
  for (const [key, label] of specs) {
    if (!hasVal(item[key])) continue;
    const chip = node('span', undefined, 'highlight-pill');
    chip.append(node('small', label), node('strong', String(item[key])));
    bar.append(chip);
  }
  bar.hidden = bar.children.length === 0;
}

function renderAliasesAndIdentifiers() {
  const aliases = data.aliases;
  if (aliases && aliases.items?.length) {
    $('#aliases-panel').hidden = false;
    $('#aliases-count').textContent = `收录 ${aliases.total} 条名称记录${aliases.truncated ? '（展示前 30 条）' : ''}`;
    const box = $('#aliases');
    box.replaceChildren();
    const seen = new Set();
    for (const row of aliases.items) {
      if (!row.value || seen.has(row.value)) continue;
      seen.add(row.value);
      const chip = node('span', row.value, 'alias-chip');
      if (row.namespace) chip.title = `类型：${row.namespace}`;
      box.append(chip);
    }
  }

  const identifiers = data.identifiers;
  if (identifiers && identifiers.items?.length) {
    $('#identifiers-details').hidden = false;
    $('#identifiers-summary').textContent = `外部数据库编号与映射（共 ${identifiers.total} 条）`;
    appendTableRows(
      $('#identifiers'),
      ['外部编号', '来源系统', '数据表'],
      identifiers.items.map((r) => [r.value, r.namespace, r.source_table]),
      true
    );
  }
}

const RELATED_HEADERS = {
  herb: ['化学成分', '编号', '收录来源', '依据溯源'],
  compound: ['关联药材', '编号', '收录来源', '依据溯源'],
  target: ['关联药材', '桥梁成分', '依据溯源']
};

async function loadRelated(append = false) {
  const path =
    kind === 'herb'
      ? `/api/graph/herbs/${encodeURIComponent(id)}/compounds`
      : kind === 'compound'
        ? `/api/graph/compounds/${encodeURIComponent(id)}/herbs`
        : `/api/graph/targets/${encodeURIComponent(id)}/herbs`;

  const out = await api(path, { limit: 20, after: append ? nextCursor || '' : '' });
  const sectionTitle = kind === 'herb' ? '关联化学成分' : kind === 'compound' ? '关联药材与靶点' : '关联药材与成分';
  $('#related-section-title').textContent = sectionTitle;
  $('#related-count').textContent =
    kind === 'target'
      ? `共收录 ${out.total.toLocaleString('zh-CN')} 条药材—成分路径`
      : `共收录 ${out.total.toLocaleString('zh-CN')} 条关联记录`;

  if (!append) $('#related').replaceChildren();
  if (!out.items.length && !append) {
    $('#related').append(node('p', '暂无关联记录。', 'muted'));
    $('#more-wrap').hidden = true;
    return;
  }

  const rows = out.items.map((r) => {
    if (kind === 'target') {
      const pair = node('div', undefined, 'source-trigger-pair');
      pair.append(
        sourceLink(r.hc_relation_id, context, '药材—成分'),
        sourceLink(r.association.id, context, '成分—靶点')
      );
      return [
        entityLink('herb', { id: r.herb_id, name: r.herb_name }, context),
        entityLink('compound', { id: r.compound_id, name: r.compound_name }, context),
        pair
      ];
    }
    return [
      entityLink(kind === 'herb' ? 'compound' : 'herb', r.item, context),
      r.item.id,
      r.sources,
      sourceLink(r.relation_id, context, '查看依据')
    ];
  });

  appendTableRows($('#related'), RELATED_HEADERS[kind], rows, !append);
  nextCursor = out.next_cursor;
  $('#more-wrap').hidden = !nextCursor;
}

const TARGET_HEADERS = ['关联靶点', '编号', '来源数据库', '活性数据', '依据溯源'];

async function loadTargets(append = false) {
  const out = await api(`/api/graph/compounds/${encodeURIComponent(id)}/targets`, {
    limit: 20,
    after: append ? targetCursor || '' : ''
  });
  if (!append) $('#targets').replaceChildren();
  $('#targets-count').textContent = `共 ${out.total.toLocaleString('zh-CN')} 条来源记录，涉及 ${(data.counts?.targets || 0).toLocaleString('zh-CN')} 个靶点`;

  if (!out.items.length && !append) {
    $('#targets').append(node('p', '暂未收录该成分的靶点关联记录。', 'muted'));
    $('#more-targets-wrap').hidden = true;
    return;
  }

  const rows = out.items.map((r) => [
    entityLink('target', r.item, context, r.item.gene_symbol || r.item.name || r.item.id),
    r.item.id,
    r.association.source,
    formatActivity(r.association) || '—',
    sourceLink(r.association.id, context, '查看依据')
  ]);
  appendTableRows($('#targets'), TARGET_HEADERS, rows, !append);
  targetCursor = out.next_cursor;
  $('#more-targets-wrap').hidden = !targetCursor;
}

async function guarded(button, fn) {
  button.disabled = true;
  try {
    await fn();
  } catch (e) {
    $('#error').textContent = e.message;
    $('#error').hidden = false;
  } finally {
    button.disabled = false;
  }
}

function initCompoundRelTabs() {
  const tabs = $('#entity-rel-tabs');
  tabs.hidden = false;
  const setTab = (tab) => {
    tabs.querySelectorAll('[data-rel-tab]').forEach((btn) => {
      const active = btn.dataset.relTab === tab;
      btn.classList.toggle('selected', active);
      btn.setAttribute('aria-selected', String(active));
    });
    $('#panel-rel-primary').hidden = tab !== 'primary';
    $('#panel-rel-targets').hidden = tab !== 'targets';
  };
  tabs.querySelectorAll('[data-rel-tab]').forEach((btn) => {
    btn.addEventListener('click', () => setTab(btn.dataset.relTab));
  });
}

async function initialize() {
  if (!KIND_LABELS[kind] || !id || !/^[HCT]\d{7}$/.test(id)) {
    throw new Error('档案链接无效，请从检索结果中点选实体查看。');
  }

  data = await api(`/api/entities/${kind}/${encodeURIComponent(id)}`);
  context = data.read_context || {};
  if (data.profile?.release_id) context.profile_release_id = data.profile.release_id;

  history.replaceState(null, '', entityUrl(kind, id, context));
  document.title = `${data.item.name || id} · ${KIND_LABELS[kind]}档案 · EthnoMedOne`;

  const parentHref = kind === 'target' ? '/compare.html?tab=reverse' : '/herbs.html';
  const parentName = kind === 'target' ? '关联分析' : '本草探索';
  $('#entity-parent').href = parentHref;
  $('#entity-parent').textContent = parentName;
  document.querySelectorAll('.site-nav a').forEach((a) => {
    const active = a.getAttribute('href') === (kind === 'target' ? '/compare.html' : '/herbs.html');
    a.classList.toggle('active', active);
    if (active) a.setAttribute('aria-current', 'page');
    else a.removeAttribute('aria-current');
  });

  $('#entity-kind').textContent = `${KIND_LABELS[kind]}档案`;
  $('#kind-label').textContent = KIND_LABELS[kind];
  $('#scope').textContent =
    data.backend === 'sqlite-baseline'
      ? '历史子集模式'
      : data.data_mode === 'synthetic'
        ? '演示数据'
        : '知识图谱';

  $('#entity-name').textContent = data.item.name || data.item.gene_symbol || id;
  $('#entity-id').textContent = [id, data.item.latin_name, data.item.gene_symbol].filter(Boolean).join(' · ');
  $('#limitation').textContent = data.limitation || '本档案仅供科研信息检索与溯源参考，不构成诊疗建议。';

  renderHighlights(data.item);
  renderGroupedFields(data.item);
  renderAliasesAndIdentifiers();

  const actions = $('#actions');
  if (data.backend === 'neo4j') {
    if (kind === 'herb') {
      actions.append(
        actionBtn('查看关联图谱 ↗', `/herbs.html?${new URLSearchParams({ q: id, view: 'graph', ...context })}`, true),
        actionBtn('对比共同成分', `/compare.html?${new URLSearchParams({ first: id, ...context })}`),
        actionBtn('向证据助手提问', `/ask.html?${new URLSearchParams({ q: `${data.item.name || id}有哪些成分？` })}`)
      );
    } else if (kind === 'target') {
      actions.append(
        actionBtn('在关联分析中反查 ↗', `/compare.html?${new URLSearchParams({ tab: 'reverse', q: id, ...context })}`, true)
      );
    } else if (kind === 'compound') {
      actions.append(actionBtn('返回本草探索', `/herbs.html?${new URLSearchParams(context)}`));
    }
  } else {
    $('#related-section-title').textContent = kind === 'herb' ? '关联化学成分' : '关联药材';
    $('#related-count').textContent = '历史子集模式（最多展示 20 条）';
    appendTableRows(
      $('#related'),
      ['名称', '编号'],
      (data.related_items || []).map((r) => [entityLink(kind === 'herb' ? 'compound' : 'herb', r, context), r.id]),
      true
    );
  }

  const originDl = $('#origin');
  const originRows = [
    ['核心图谱版本', context.core_release_id || '历史子集'],
    ['来源证据版本', context.evidence_release_id || '未提供'],
    ['名称索引版本', context.identity_release_id || '未提供'],
    ['扩展档案版本', data.profile?.release_id || '基础图谱属性'],
    ['扩展来源表', data.profile?.source_table || '核心图谱'],
    ['文件校验 (SHA256)', data.profile?.source_sha256 || '未提供'],
    ['收录说明', '包含结构化身份、本草资料与理化属性；不包含原始典籍全文或个体用药指导。']
  ];
  for (const [k, v] of originRows) {
    originDl.append(node('dt', k), node('dd', v));
  }

  $('#entity').hidden = false;
  $('#loading').hidden = true;

  if (data.backend === 'neo4j') {
    const jobs = [loadRelated()];
    if (kind === 'compound') {
      initCompoundRelTabs();
      jobs.push(loadTargets());
    }
    await Promise.all(jobs);
  }
}

$('#more').addEventListener('click', (e) => guarded(e.target, () => loadRelated(true)));
$('#more-targets').addEventListener('click', (e) => guarded(e.target, () => loadTargets(true)));

initialize().catch((e) => {
  $('#loading').hidden = true;
  $('#error').hidden = false;
  $('#error').textContent = e.message;
});
