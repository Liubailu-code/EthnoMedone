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
    input.focus();
  });

  form.addEventListener('submit', (event) => {
    const q = input.value.trim();
    if (!q) return;
    if (scope.value === 'compound') {
      event.preventDefault();
      location.assign('/compare.html?' + new URLSearchParams({ tab: 'compound', q }));
    } else if (scope.value === 'target') {
      event.preventDefault();
      location.assign('/compare.html?' + new URLSearchParams({ tab: 'reverse', q }));
    } else if (scope.value === 'ask') {
      event.preventDefault();
      location.assign('/ask.html?' + new URLSearchParams({ q }));
    }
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
    $('#snapshot-note').textContent =
      data.backend === 'sqlite-baseline'
        ? '当前运行于历史 SQLite 子集模式，统计仅反映该子集收录范围。'
        : data.snapshot?.data_kind === 'synthetic'
          ? '当前运行于演示数据模式，展示数据均为合成样例。'
          : '数据同步自当前已发布的民族医药知识图谱，所有检索与分析共享同一版本。';
    $('#footer-version').textContent = data.version || data.snapshot?.id || '数据服务已连接';
  } catch (e) {
    $('#snapshot-note').textContent = '数据服务暂未连接，请检查本地服务状态后刷新页面。';
    $('#snapshot-note').title = e.message;
  }
}

initSmartSearch();
loadStats();
