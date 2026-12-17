import { $, api, contextUrl, node, guarded, initGraph, initializePage } from './ui.js';
import { evidenceCard } from './evidence-ui.js';

let serial = 0;
let exampleHerb = 'H0003668';

async function loadSources() {
  const relation = $('#relation-input').value.trim();
  if (!relation) return;
  const request = ++serial;
  const out = await api(`/api/graph/relations/${encodeURIComponent(relation)}/evidence`, { limit: 20 });
  if (request !== serial) return;

  history.replaceState(null, '', contextUrl('/sources.html', { relation_id: relation }, out.read_context));
  $('#evidence-panel').hidden = false;
  $('#evidence').replaceChildren();

  if (!out.items.length) {
    $('#evidence').append(node('p', '当前发布版本中未查到这条关系的出处记录。', 'panel-description'));
    return;
  }

  for (const item of out.items) {
    $('#evidence').append(evidenceCard(item, out.release_id));
  }

  if (out.next_cursor) {
    let cursor = out.next_cursor;
    const more = node('button', '加载更多出处', 'button secondary');
    more.type = 'button';
    more.addEventListener('click', () =>
      guarded(more, async () => {
        const next = await api(`/api/graph/relations/${encodeURIComponent(relation)}/evidence`, {
          ...out.read_context,
          after: cursor,
          limit: 20
        });
        if (request !== serial) return;
        next.items.forEach((item) => more.before(evidenceCard(item, next.release_id)));
        cursor = next.next_cursor;
        more.hidden = !cursor;
      })
    );
    $('#evidence').append(more);
  }
}

$('#source-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, loadSources);
});

$('#stage-form').addEventListener('submit', (e) => {
  e.preventDefault();
  guarded(e.submitter, async () => {
    const path = $('#stage-path').value.trim();
    const token = window.prompt('请输入操作令牌')?.trim();
    if (!token) throw new Error('暂存资料需要操作令牌。');
    const response = await fetch('/api/workflows/ingest/stage', {
      method: 'POST',
      headers: { Accept: 'application/json', 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
      body: JSON.stringify({ source_path: path }),
      signal: AbortSignal.timeout(20000)
    });
    const out = await response.json();
    if (!response.ok) throw new Error(out.detail || '资料暂存失败。');
    $('#stage-result').textContent = `暂存状态：${out.status}，切片 ${out.chunk_count} 个。${out.status === 'waiting_review' ? '请由审核员继续审核。' : ''}`;
  });
});

$('#source-example').addEventListener('click', (e) =>
  guarded(e.target, async () => {
    const related = await api(`/api/graph/herbs/${exampleHerb}/compounds`, { limit: 1 });
    if (!related.items.length) throw new Error('当前版本暂无该示例数据，可从本草探索页点击任意依据查看。');
    $('#relation-input').value = related.items[0].relation_id;
    await loadSources();
    $('#evidence-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
  })
);

initializePage(async () => {
  const data = await initGraph();
  if (data.data_mode === 'synthetic') {
    exampleHerb = 'H0000001';
    $('#source-example').textContent = '试试查看：合成甲药的一条成分来源 ↗';
  }
  $('#count-version').textContent = `以下统计来自当前发布 ${data.read_context.core_release_id}。关系出处按链接指定的版本查验，见页尾。`;
  const counts = JSON.parse(data.snapshot.counts_json);
  if (data.evidence_snapshot) {
    counts.source_records = JSON.parse(data.evidence_snapshot.counts_json).source_records;
  }
  const labels = {
    herbs: '已收录药材',
    compounds: '化学成分',
    targets: '关联靶点',
    herb_compound: '药材—成分关联',
    compound_target: '成分—靶点记录',
    source_records: '可追溯来源'
  };
  $('#counts').replaceChildren();
  for (const [key, label] of Object.entries(labels)) {
    const cell = node('div', undefined, 'count');
    cell.append(
      node('span', label),
      node('strong', Number.isFinite(counts[key]) ? counts[key].toLocaleString('zh-CN') : '—')
    );
    $('#counts').append(cell);
  }
  const relation = new URLSearchParams(location.search).get('relation_id');
  if (relation) {
    $('#relation-input').value = relation.slice(0, 120);
    await loadSources();
  }
});
