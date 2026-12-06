import {node,api,guarded,version} from './ui.js';
export function evidenceCard(item, release) {
  const record = item.record;
  const card = node("article", ""); card.className = "source-card";
  const label = node("div", ""); label.className = "source-card-label";
  label.append(node("span", record.source || "来源未提供"), node("span", record.record_kind === "query_csv" ? "查询 CSV 定位" : "来源聚合记录"));
  const title = node("h3", `${item.subject_name || item.subject_id} → ${(item.object_name || "").length > 40 ? item.object_id : item.object_name || item.object_id}`);
  title.title = `${item.subject_name || item.subject_id} → ${item.object_name || item.object_id}`;
  const quick = node("dl", ""); quick.className = "source-summary";
  const quickFields = [["来源定位", record.source_path], ["逻辑记录号", record.csv_record],
    ["本来源原记录数", record.source_record_count], ["来源版本", item.source_release?.version || "未提供"]];
  if (item.observation) quickFields.push(["原始活性", [item.observation.activity_type, item.observation.activity_relation,
    item.observation.activity_value, item.observation.activity_unit].filter(x => x !== undefined && x !== null).join(" ")]);
  for (const [key, value] of quickFields) if (value !== undefined && value !== null) quick.append(node("dt", key),node("dd", value));
  const notice = node("p", record.record_kind === "query_csv" ? "关系导入已接受 · 科研证据未审核" : "来源聚合值 · 未还原单次实验"); notice.className = "source-review";
  card.append(label, title, quick, notice);
  const fields = [["记录类型", record.record_kind === "query_csv" ? "查询 CSV 定位" : "CT 来源聚合记录"],
    ["源文件 / 表", record.source_path], ["文件 SHA256", record.source_sha256],
    ["CSV 逻辑记录号", record.csv_record], ["结束物理行号", record.end_line],
    ["CT 原表复合键", record.primary_key_json], ["来源命名空间中的成分 ID", record.source_comp_id],
    ["匹配规则", record.matching], ["匹配名称", record.matched_name],
    ["本组原记录数", record.source_record_count], ["选取规则", record.record_kind === "query_csv" ? "每组按文件号、逻辑记录号排序，展示首条 accepted；原始数量见上方。" : "保留原表一条聚合记录，未还原独立实验。"],
    ["引用字段", record.reference || "未提供"], ["来源版本", item.source_release?.version || "未提供"],
    ["原标签（不作为实验认证）", record.original_evidence_label],
    ["科研审核状态", "未审核；导入 accepted 不等于实验或临床验证"]];
  if (item.observation) fields.push(["活性口径", "来源聚合值，未恢复单次实验"], ["原始活性字段", [item.observation.activity_type,
    item.observation.activity_relation, item.observation.activity_value, item.observation.activity_unit].filter(x => x !== undefined && x !== null).join(" ")]);
  fields.unshift(["主体完整名称", item.subject_name || item.subject_id], ["客体完整名称", item.object_name || item.object_id]);
  const metadata = node("details", ""); metadata.append(node("summary", "展开原始字段与核查信息"));
  const list = node("dl", "");
  for (const [label, value] of fields) if (value !== undefined && value !== null) list.append(node("dt", label), node("dd", value));
  const reread = node("button", "核对本记录"); reread.type = "button";
  reread.addEventListener("click", () => guarded(reread, async () => {
    const result = await api(`/api/graph/evidence/${encodeURIComponent(record.id)}`, {release_id: release});
    if (result.record.id !== record.id || result.release_id !== release) throw new Error("证据版本或记录 ID 不一致。");
    reread.textContent = "已从指定发布版本回读";
  }));
  metadata.append(list, version(release), node("p", "记录 ID：" + record.id));
  card.append(metadata, reread); return card;
}
