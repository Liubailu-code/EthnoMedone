import { node, api } from './ui.js';

function sourceType(kind) {
  switch (kind) {
    case 'query_csv':
      return ['数据库导入记录', '药材—成分文献表定位', '数据库导入记录可供科研检索，不能据此判断临床疗效。'];
    case 'source_aggregate':
      return ['活性聚合记录', '成分—靶点来源聚合记录', '活性为来源库聚合结果，不代表单次独立实验测定。引用前请核对原始文献。'];
    case 'reviewed_pdf_candidate':
      return ['PDF 关系候选记录', 'PDF 药材—成分候选审核记录', '候选审核确认了文献中的关系标注，不能替代科学审核或疗效验证。'];
    default:
      return ['记录类型待识别', kind || '未标注', '暂无法确认记录类型，请核对来源与定位。'];
  }
}

function sameValue(left, right) {
  if (left === right) return true;
  if (!left || !right || typeof left !== 'object' || typeof right !== 'object') return false;
  if (Array.isArray(left) !== Array.isArray(right)) return false;
  const keys = Object.keys(left);
  return keys.length === Object.keys(right).length &&
    keys.every((key) => Object.hasOwn(right, key) && sameValue(left[key], right[key]));
}

const EVIDENCE_FIELDS = [
  'record', 'observation', 'assertion', 'source_release', 'subject_id', 'subject_name', 'object_id', 'object_name'
];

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
  const [type, description, caution] = sourceType(record.record_kind);
  const card = node('article', undefined, 'source-card');

  const label = node('div', undefined, 'source-card-label');
  label.append(
    node('span', record.source || '收录来源'),
    node('span', type)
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

  const notice = node('p', caution, 'source-review');

  const detailFields = [
    ['主体实体', `${subjectName}${item.subject_id ? ` (${item.subject_id})` : ''}`],
    ['客体实体', `${fullObjectName}${item.object_id ? ` (${item.object_id})` : ''}`],
    ['记录类型', description],
    ['原始文件', record.source_path],
    ['文献定位', record.source_locator],
    ['导入状态', record.import_status],
    ['关系审核', item.assertion?.review_status],
    ['科学审核', item.assertion?.scientific_review_status],
    ['记录行位', record.csv_record ? `第 ${record.csv_record} 条${record.end_line ? `（物理行 ${record.end_line}）` : ''}` : null],
    ['来源复合键', record.primary_key_json],
    ['来源成分编号', record.source_comp_id],
    ['实体匹配方式', record.matching],
    ['匹配词条', record.matched_name],
    ['来源标注', record.original_evidence_label],
    ['文件校验 (SHA256)', record.source_sha256],
    ['证据版本', release],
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

  reread.addEventListener('click', async () => {
    reread.disabled = true;
    reread.textContent = '核验原记录';
    reread.classList.remove('is-verified');
    status.textContent = '核验中…';
    try {
      const result = await api(`/api/graph/evidence/${encodeURIComponent(record.id)}`, { release_id: release });
      if (!release || result?.release_id !== release || !EVIDENCE_FIELDS.every((key) => sameValue(item[key], result[key]))) {
        status.textContent = '回读的证据版本或记录字段与当前展示不一致。';
        return;
      }
      reread.textContent = '已核验一致';
      reread.classList.add('is-verified');
      status.textContent = '指定证据版本的记录、关系与实体字段一致。';
    } catch (error) {
      status.textContent = `核验失败，${error.message}`;
    } finally {
      reread.disabled = false;
    }
  });

  footer.append(reread, status);
  card.append(label, title);
  if (quick.children.length) card.append(quick);
  card.append(notice, metadata, footer);
  return card;
}
