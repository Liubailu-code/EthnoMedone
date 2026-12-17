import { contextUrl, pin } from './ui.js';
import { examples } from './examples.js';

// Homepage: stats summary, smart search routing, and legacy hash redirects.
const legacy = {
  assistant: '/ask.html',
  method: '/sources.html',
  explore: '/herbs.html'
};
const destination = legacy[location.hash.slice(1)];
if (destination) location.replace(destination + location.search);

const $ = (s) => document.querySelector(s);

const SCOPE_CONFIG = {
  herb: {
    action: '/herbs.html',
    placeholder: '输入药材中文名、别名、拉丁名或编号，如 黄芩、黄连…'
  },
  compound: {
    action: '/compare.html',
    placeholder: '输入化合物名称、CAS、InChIKey 或编号，如 C0000001…'
  },
  target: {
    action: '/compare.html',
    placeholder: '输入靶点名称、基因符号或编号，如 PTGS2、T0563557…'
  },
  ask: {
    action: '/ask.html',
    placeholder: '直接输入研究问题，如：黄芩和黄连有哪些共同成分？'
  }
};

function initSmartSearch() {
  const form = $('#global-search-form');
  const scope = $('#global-scope');
  const input = $('#global-query');
  if (!form || !scope || !input) return;

  scope.addEventListener('change', () => {
    const cfg = SCOPE_CONFIG[scope.value] || SCOPE_CONFIG.herb;
    form.action = cfg.action;
    input.placeholder = cfg.placeholder;
    input.maxLength = scope.value === 'ask' ? 1000 : scope.value === 'herb' ? 120 : 300;
    input.focus();
  });

  form.addEventListener('submit', (event) => {
    const q = input.value.trim();
    if (!q) return;
    event.preventDefault();
    const tab = { compound: 'compound', target: 'reverse' }[scope.value];
    location.assign(contextUrl(SCOPE_CONFIG[scope.value].action, { tab, q }));
  });
}

async function loadStats() {
  try {
    const r = await fetch('/api/stats', { signal: AbortSignal.timeout(15000) });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || '数据服务暂不可用');
    const counts = { ...data.counts };
    if (data.evidence_snapshot) {
      counts.source_records = JSON.parse(data.evidence_snapshot.counts_json).source_records;
    }
    const format = new Intl.NumberFormat('zh-CN');
    document.querySelectorAll('[data-count]').forEach((n) => {
      const count = counts[n.dataset.count];
      n.textContent = Number.isFinite(count) ? format.format(count) : '—';
    });
    const { names, ids, synthetic, demoGraph, sqlite, label } = examples(data);
    pin(data.read_context);
    const links = document.querySelectorAll('.search-suggestions a');
    links.forEach((link, i) => {
      if (i === links.length - 1) {
        link.hidden = sqlite;
        link.textContent = `对比${names[0]}与${names[1]}的共同成分 →`;
        link.href = contextUrl('/compare.html', { first: ids[0], second: ids[1] });
      } else if (names[i]) {
        link.textContent = names[i];
        link.href = contextUrl('/herbs.html', { q: names[i] });
      } else link.hidden = true;
    });
    if (demoGraph) {
      SCOPE_CONFIG.herb.placeholder = '输入药材或编号，如合成甲药、H0000001';
      SCOPE_CONFIG.compound.placeholder = '输入合成成分甲或 C0000001';
      SCOPE_CONFIG.target.placeholder = '输入合成靶点或 T0000001';
      SCOPE_CONFIG.ask.placeholder = '例如合成甲药有哪些成分？';
      $('#global-query').placeholder = SCOPE_CONFIG[$('#global-scope').value].placeholder;
    }
    if (sqlite) {
      for (const key of ['compound', 'target']) {
        const option = $(`#global-scope option[value="${key}"]`);
        option.disabled = true;
        option.textContent += ' · 需图谱';
      }
      $('.suggestion-separator').hidden = true;
      $('.feature-graph .feature-action').textContent = '需启用 Neo4j 图谱';
      $('.feature-graph').removeAttribute('href');
      $('.feature-graph').setAttribute('aria-disabled', 'true');
      $('.feature-herbs p').textContent = '查询本地子集收录的药材及关联成分。';
      $('.feature-sources p').textContent = '查阅数据口径。关系出处回读需启用图谱。';
    }
    $('#snapshot-note').textContent = synthetic ? label + '，仅供软件演示。' :
      sqlite ? label + '，统计仅反映该子集的收录范围。' : '以下统计来自当前已发布图谱，检索将沿用该版本。';
    $('#footer-version').textContent = data.version || data.snapshot?.id || '数据服务已连接';
  } catch (e) {
    $('#snapshot-note').textContent = '数据服务暂未连接，请检查本地服务状态后刷新页面。';
    $('#snapshot-note').title = e.message;
  }
}

initSmartSearch();
loadStats();
