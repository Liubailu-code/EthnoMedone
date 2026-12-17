import { api } from './api.js';
import { $, node } from './ui.js';

const labels = { pending: '待审核', accepted: '已接受', rejected: '已拒绝', withdrawn: '已撤回' };
const actions = { accept: '接受', reject: '拒绝', withdraw: '撤回' };
const transitions = { pending: ['accept', 'reject'], accepted: ['withdraw'] };
const queue = $('#relation-queue');
const detail = $('#relation-detail');
const decision = $('#relation-decision');
const message = $('#relation-message');
const next = $('#relation-next');
const choice = $('#relation-action');
const reason = $('#relation-reason');
const source = $('#relation-namespace');
const status = $('#relation-status');
let cursor;
let active;
let namespace;
let filter;
let busy = false;

async function perform(task, messageText = '') {
  if (busy) return;
  busy = true;
  source.disabled = status.disabled = true;
  message.textContent = '';
  try {
    await task();
    if (messageText) message.textContent = messageText;
  } catch (error) {
    message.textContent = error.message;
  } finally {
    source.disabled = status.disabled = false;
    busy = false;
  }
}

const queuePath = () => `/api/relation-review/${encodeURIComponent(namespace)}`;
const candidatePath = (id) => `${queuePath()}/${encodeURIComponent(id)}`;

async function loadQueue(append = false) {
  const params = new URLSearchParams({ status: filter });
  if (append && cursor) params.set('after', cursor);
  const { items, next_after } = await api(`${queuePath()}?${params}`, { operator: true });
  if (!append) queue.replaceChildren();
  for (const row of items) {
    const item = node('li');
    const button = node('button', `${row.evidence.subject_id} → ${row.evidence.object_id} · ${labels[row.status]}`, 'button secondary');
    button.type = 'button';
    button.addEventListener('click', () => perform(() => inspect(row.candidate_id)));
    item.append(button);
    queue.append(item);
  }
  cursor = next_after;
  next.hidden = !cursor;
  if (!queue.childElementCount) message.textContent = '当前筛选条件下没有候选。';
}

function clearCandidate() {
  active = undefined;
  detail.hidden = decision.hidden = true;
  reason.value = '';
  choice.replaceChildren();
}

function clearQueue() {
  clearCandidate();
  cursor = undefined;
  next.hidden = true;
  queue.replaceChildren();
  message.textContent = '';
}

async function inspect(id) {
  clearCandidate();
  const { candidate, events } = await api(candidatePath(id), { operator: true });
  active = candidate;
  const evidence = candidate.evidence;
  const fields = [
    ['关系', `${evidence.subject_id} → ${evidence.predicate} → ${evidence.object_id}`],
    ['状态', labels[candidate.status]], ['来源命名空间', namespace],
    ['来源', evidence.source_name], ['原文定位', evidence.source_locator],
    ['核心版本', candidate.core_release_id], ['候选编号', candidate.candidate_id], ['修订', candidate.revision],
    ['摘录字符区间', `${evidence.quote_start}–${evidence.quote_end}`], ['切片指纹', evidence.content_hash]
  ];
  $('#relation-metadata').replaceChildren(...fields.flatMap(([label, value]) => [node('dt', label), node('dd', value)]));
  $('#relation-events').replaceChildren(...events.map((event) =>
    node('li', `${actions[event.decision]} · ${event.reviewer} · ${event.reason}`)));
  const allowed = transitions[candidate.status] || [];
  const placeholder = node('option', '请选择审核决定');
  placeholder.value = '';
  choice.replaceChildren(placeholder, ...allowed.map((action) => {
    const option = node('option', actions[action]);
    option.value = action;
    return option;
  }));
  decision.hidden = !allowed.length;
  detail.hidden = false;
}

source.addEventListener('input', clearQueue);
status.addEventListener('change', clearQueue);
$('#relation-search').addEventListener('submit', (event) => {
  event.preventDefault();
  perform(async () => {
    clearQueue();
    namespace = source.value.trim();
    filter = status.value;
    await loadQueue();
  });
});
next.addEventListener('click', () => perform(() => loadQueue(true)));
decision.addEventListener('submit', (event) => {
  event.preventDefault();
  if (!active || !choice.value || !reason.value.trim()) return;
  perform(async () => {
    const id = active.candidate_id;
    try {
      await api(candidatePath(id), {
        operator: true, method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ decision: choice.value, candidate_sha256: active.candidate_sha256,
          revision: active.revision, reviewer: $('#relation-reviewer').value, reason: reason.value.trim() })
      });
    } catch (error) {
      if (error.status === 409) await inspect(id);
      throw error;
    }
    await inspect(id);
    await loadQueue();
  }, '审核已保存。');
});
