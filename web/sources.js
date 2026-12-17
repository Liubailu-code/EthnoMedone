import { api as operatorApi } from './api.js';
import { $, api, contextUrl, node, guarded, initDatabase, initializePage, readScope } from './ui.js';
import { evidenceCard } from './evidence-ui.js';

const lookup = readScope();
let exampleHerb = 'H0003668';

async function loadSources() {
  const relation = $('#relation-input').value.trim();
  if (!relation) return;
  const request = lookup.begin();
  $('#evidence-panel').hidden = true;
  $('#evidence').replaceChildren();
  const out = await request(`/api/graph/relations/${encodeURIComponent(relation)}/evidence`, { limit: 20 });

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
        const next = await request(`/api/graph/relations/${encodeURIComponent(relation)}/evidence`, {
          ...out.read_context,
          after: cursor,
          limit: 20
        });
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
    const result = $('#stage-result');
    result.replaceChildren();
    const out = await operatorApi('/api/workflows/ingest/stage', {
      operator: true,
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ source_path: path })
    });
    const steps = {
      waiting_review: '待审核。请核对任务、摘要与版本，再由审核员提交决定。',
      ready_to_publish: '已批准。请核对发布范围后单独发布。',
      rejected: '已拒绝。修改材料后重新暂存。',
      published_text: '已发布。此任务不再接受审批。',
      staging: '正在处理。稍后用同一路径查看状态。'
    };
    result.append(node('p', steps[out.status] || out.status));
    for (const [label, value] of [['任务号', out.run_id], ['版本', out.version], ['内容摘要', out.content_hash], ['切片数', out.chunk_count]]) {
      const line = node('p', label + ' ');
      line.append(node('code', value ?? '尚未生成'));
      result.append(line);
    }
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
  const data = await initDatabase();
  $('#stage-form').hidden = !data.capabilities?.ingest_staging;
  if ($('#stage-form').hidden) {
    $('#stage-result').textContent = '未配置可用的本地语料目录，资料暂存已关闭。';
  }
  if (data.backend === 'sqlite-baseline') {
    $('#count-version').textContent = '当前 SQLite 子集仅支持本地药材与成分检索。收录规模与关系出处查验需要 Neo4j 图谱。';
    $('#source-form').closest('section').hidden = true;
    return;
  }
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
