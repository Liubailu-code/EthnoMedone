import { node, api, guarded } from './ui.js';

export function formatActivity(observation) {
  if (!observation) return '';
  return [
    observation.activity_type,
    observation.activity_relation,
    observation.activity_value,
    observation.activity_unit
  ]
    .filter((v) => v !== undefined && v !== null && v !== '')
    .join(' ');
}

export function evidenceCard(item, release) {
  const record = item.record;
  const isCsv = record.record_kind === 'query_csv';
  const card = node('article', undefined, 'source-card');

  const label = node('div', undefined, 'source-card-label');
  label.append(
    node('span', record.source || '收录来源'),
    node('span', isCsv ? '数据库导入记录' : '活性聚合记录')
  );

  const subjectName = item.subject_name || item.subject_id;
  const fullObjectName = item.object_name || item.object_id;
  const shortObjectName = fullObjectName.length > 44 ? `${fullObjectName.slice(0, 42)}…` : fullObjectName;
  const title = node('h3', `${subjectName} → ${shortObjectName}`);
  title.title = `${subjectName} → ${fullObjectName}`;

  const quick = node('dl', undefined, 'source-summary');
  const activityText = formatActivity(item.observation);
  const quickFields = [
    ['来源版本', item.source_release?.version || '收录基准版'],
    ['收录条数', record.source_record_count ? `${record.source_record_count} 条原始记录` : null],
    ['活性数据', activityText || null],
    ['参考引文', record.reference || null]
  ];
  for (const [k, v] of quickFields) {
    if (v !== undefined && v !== null && v !== '') {
      quick.append(node('dt', k), node('dd', v));
    }
  }

  const notice = node(
    'p',
    isCsv
      ? '该条关系来自公开数据库整理，供科研线索参考，不等同于临床疗效结论。'
      : '活性指标为来源库聚合结果，不代表单次独立实验测定，引用前请核对原始文献。',
    'source-review'
  );

  const detailFields = [
    ['主体实体', `${subjectName}${item.subject_id ? ` (${item.subject_id})` : ''}`],
    ['客体实体', `${fullObjectName}${item.object_id ? ` (${item.object_id})` : ''}`],
    ['记录类型', isCsv ? '药材—成分文献表定位' : '成分—靶点来源聚合记录'],
    ['原始文件', record.source_path],
    ['记录行位', record.csv_record ? `第 ${record.csv_record} 条${record.end_line ? `（物理行 ${record.end_line}）` : ''}` : null],
    ['来源复合键', record.primary_key_json],
    ['来源成分编号', record.source_comp_id],
    ['实体匹配方式', record.matching],
    ['匹配词条', record.matched_name],
    ['来源标注', record.original_evidence_label],
    ['文件校验 (SHA256)', record.source_sha256],
    ['发布版本', release],
    ['记录标识', record.id]
  ];

  const metadata = node('details');
  metadata.append(node('summary', '查看原始字段与技术参数'));
  const list = node('dl');
  for (const [k, v] of detailFields) {
    if (v !== undefined && v !== null && v !== '') {
      list.append(node('dt', k), node('dd', v));
    }
  }
  metadata.append(list);

  const footer = node('div', undefined, 'source-card-footer');
  const reread = node('button', '核验原记录', 'source-verify-btn');
  reread.type = 'button';
  const status = node('span', '', 'source-verify-status');
  status.setAttribute('role', 'status');

  reread.addEventListener('click', () =>
    guarded(reread, async () => {
      status.textContent = '核验中…';
      const result = await api(`/api/graph/evidence/${encodeURIComponent(record.id)}`, { release_id: release });
      if (result.record.id !== record.id || result.release_id !== release) {
        throw new Error('记录或版本与当前展示不一致。');
      }
      reread.textContent = '已核验一致';
      reread.classList.add('is-verified');
      status.textContent = '与当前发布版本内容一致';
    })
  );

  footer.append(reread, status);
  card.append(label, title);
  if (quick.children.length) card.append(quick);
  card.append(notice, metadata, footer);
  return card;
}
