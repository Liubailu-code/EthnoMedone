import { api } from './api.js';
import { $, node } from './ui.js';
import { entityLink } from './entity-links.js';

const review = document.body.dataset.reportPage === 'review';
const query = new URLSearchParams(location.search);
const requestedGate = query.get('gate');
const runPattern = /^[a-f0-9]{32}$/;
const base = '/api/workflows/reports';
const runnable = new Set(['planning', 'clarification_pending', 'gathering', 'approved_scope', 'approved_final']);
const stopped = new Set(['completed', 'failed', 'rejected', 'cancelled']);

const labels = {
  created: '等待工作进程',
  planning: '准备执行',
  clarification_pending: '已确认药材',
  gathering: '整理证据中',
  waiting_input: '待确认药材',
  waiting_scope_review: '待范围审批',
  approved_scope: '范围已通过',
  drafting_validation: '核验报告草稿',
  waiting_final_review: '待报告终审',
  approved_final: '终审已通过',
  completed: '已完成',
  failed: '未能完成',
  rejected: '已驳回',
  cancelled: '已取消'
};

const contextFields = [
  ['核心图谱版本', 'core_release_id'],
  ['证据版本', 'evidence_release_id'],
  ['索引版本', 'identity_release_id']
];
const reviewed = { scope: '范围审批', final: '报告终审' };
const textModes = {
  lexical: '关键词匹配排序',
  hybrid: '关键词与语义混合排序',
  'hybrid-rerank': '混合排序并智能重排'
};
const eventLabels = {
  workflow_started: '工作流已创建',
  graph_evidence_collected: '图谱证据已收集，等待文献阶段',
  retry_scheduled: '已安排后台重试',
  retry_exhausted: '重试次数已耗尽',
  permanent_failure: '流程永久失败'
};

let state;
let busy = false;
let cursor = 0;
let timer;
let boundGate = requestedGate;
let startOperation;
let eventStream;
let streamRun;
let refreshPending = false;
let refreshing = false;
let actionVersion = 0;

let historyCursor;

async function renderRecentReports(append = false) {
  const list = $('#recent-reports');
  const more = $('#report-history-more');
  const status = $('#report-history-status');
  if (!list) return;
  more.disabled = true;
  try {
    const params = new URLSearchParams({ limit: '6' });
    if (append && historyCursor) params.set('before', historyCursor);
    const data = await api(`${base}?${params}`, { operator: true });
    if (!append) list.replaceChildren();
    for (const item of data.items) {
      if (!runPattern.test(item.run_id)) continue;
      const link = node('a', undefined, 'recent-report-item');
      link.href = workspaceUrl(item.run_id);
      link.append(node('strong', item.question_preview || '未命名调研'),
                  node('span', `${labels[item.status] || '查看进度'} · ${item.run_id.slice(0, 8)}…`));
      const row = node('li');
      row.append(link);
      list.append(row);
    }
    historyCursor = data.next_before;
    more.hidden = !historyCursor;
    status.textContent = list.childElementCount ? '' : '暂无报告记录。';
  } catch (error) {
    status.textContent = error.message;
  } finally {
    more.disabled = false;
  }
}

function request(path, body) {
  const options = body === undefined ? {} : {
    operator: true,
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body)
  };
  return api(path, options, 20000);
}

const runPath = (id) => `${base}/${id}`;
const workspaceUrl = (id) => `/reports.html?run=${id}`;
const reviewUrl = (id, gate) => `/report-review.html?run=${id}&gate=${gate}`;
const gateFor = (status) => ({ waiting_scope_review: 'scope', waiting_final_review: 'final' })[status];
const errorBox = $('#report-error');
function showError(error) {
  errorBox.textContent = error.message;
  errorBox.hidden = false;
}
const subjectsFrom = (text) => text.split(/\r?\n/).map((item) => item.trim()).filter(Boolean);
function checkSubjects(subjects) {
  if (subjects.length > 5 || subjects.some((subject) => subject.length > 300)) {
    throw new Error('最多填写 5 味药材，每项不超过 300 字。');
  }
}
const formatTime = new Intl.DateTimeFormat('zh-CN', {
  month: '2-digit',
  day: '2-digit',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit'
});

function rows(list, values) {
  list.replaceChildren();
  for (const [label, value] of values) if (value) list.append(node('dt', label), node('dd', value));
}

function showCandidates(current) {
  const container = $('#candidate-list');
  const field = $('#clarify-subjects');
  container.replaceChildren();
  field.value = current.subjects.join('\n');
  for (const group of current.candidates) {
    const block = node('div', undefined, 'report-candidate');
    block.append(node('p', `“${group.query}” ${group.items.length ? '匹配到以下候选药材：' : '暂未匹配到药材记录'}`));
    for (const item of group.items) {
      const choice = node('button', `${item.name || item.id} · ${item.id}`, 'button secondary report-compact');
      choice.type = 'button';
      choice.setAttribute('aria-pressed', 'false');
      choice.addEventListener('click', () => {
        if (busy) return;
        const previous = block.querySelector('[aria-pressed="true"]');
        const chosen = previous?.dataset.entity || group.query;
        const values = subjectsFrom(field.value);
        const index = values.indexOf(chosen);
        if (index >= 0) values[index] = item.id;
        else values.push(item.id);
        field.value = values.join('\n');
        previous?.setAttribute('aria-pressed', 'false');
        choice.setAttribute('aria-pressed', 'true');
      });
      choice.dataset.entity = item.id;
      block.append(choice);
    }
    container.append(block);
  }
}

function citationsFor(current, onlyUsed) {
  const map = new Map((current.evidence || []).filter((item) => item.id).map((item) => [item.id, item]));
  return onlyUsed ? current.report.citation_ids.map((id) => map.get(id) || { id }) : [...map.values()];
}

function evidenceList(citations, { title = '引用依据', offset = 0, outbound = new Set() } = {}) {
  const result = node('div', undefined, 'report-evidence');
  result.append(node('h3', `${title}（${citations.length}）`, 'report-material-subtitle'));
  citations.forEach((item, position) => {
    const index = offset + position;
    const detail = node('details');
    detail.id = `report-citation-${index + 1}`;
    const sharing = outbound.has(item.id) ? ' · 待发送给模型' : '';
    detail.append(
      node('summary', `[${index + 1}] ${item.title || '依据记录'}${item.entity_id ? ` · ${item.entity_id}` : ''}${sharing}`)
    );
    if (item.text) detail.append(node('p', item.text));
    const metadata = node('dl', undefined, 'report-meta');
    rows(metadata, [
      ['来源', item.source],
      ['来源版本', item.source_version],
      ['出处定位', item.source_locator]
    ]);
    if (metadata.children.length) detail.append(metadata);
    const verify = node('button', '核验原记录', 'button secondary report-compact');
    const feedback = node('p');
    verify.type = 'button';
    feedback.setAttribute('role', 'status');
    feedback.hidden = true;
    verify.addEventListener('click', async () => {
      verify.disabled = true;
      try {
        const data = await request(`/api/evidence/${encodeURIComponent(item.id)}`);
        const matches =
          data.id === item.id &&
          data.text === item.text &&
          data.source_version === item.source_version &&
          data.content_hash === item.content_hash;
        feedback.textContent = matches ? '已按引用版本核对一致。' : '已找到记录，但内容或版本不一致。';
      } catch (error) {
        feedback.textContent = error.message;
      } finally {
        verify.disabled = false;
        feedback.hidden = false;
      }
    });
    detail.append(verify, feedback);
    result.append(detail);
  });
  return result;
}

function renderMaterial(current, gate) {
  const target = $('#material-body');
  target.replaceChildren();
  const displayReport = Boolean(current.report && gate !== 'scope');
  $('#material').hidden = !displayReport && !current.entities?.length;
  if ($('#material').hidden) return;

  const appendix = displayReport ? current.report.reviewed_text : current.reviewed_text;
  const appendixIds = new Set(appendix?.citation_ids);
  const allCitations = citationsFor(current, displayReport);
  const citations = allCitations.filter((item) => !appendixIds.has(item.id));
  const excerpts = allCitations.filter((item) => appendixIds.has(item.id));
  const title = displayReport ? (current.status === 'completed' ? '已完成调研报告' : current.report.title) : '已确认调研范围';
  $('#material-title').textContent = title;

  if (displayReport) {
    const claims = node('ol', undefined, 'report-claims');
    const numbers = new Map([...citations, ...excerpts].map((item, index) => [item.id, index + 1]));
    for (const claim of current.report.claims) {
      const line = node('li');
      if (current.report.draft_generation) line.append(node('q', claim.text));
      else line.textContent = claim.text;
      for (const id of claim.citation_ids) {
        const index = numbers.get(id);
        if (!index) continue;
        const link = node('a', `[${index}]`, 'report-material-link report-results-link');
        link.href = `#report-citation-${index}`;
        link.addEventListener('click', () => {
          document.getElementById(`report-citation-${index}`).open = true;
        });
        line.append(link);
      }
      claims.append(line);
    }
    target.append(claims);
    const analysis = current.report.entity_analysis || {};
    const analysisRows = Object.entries(analysis).filter(([, value]) => value && (value.distinct_targets !== undefined || value.compound_total !== undefined));
    if (analysisRows.length) {
      target.append(node('h3', '结构化分析', 'report-material-subtitle'));
      const list = node('ul', undefined, 'report-entities');
      for (const [entityId, value] of analysisRows) {
        const entity = (current.entities || []).find((item) => item.id === entityId);
        const parts = [];
        if (value.compound_total !== undefined) parts.push(`成分关系 ${value.compound_total} 条`);
        if (value.distinct_targets !== undefined) parts.push(`关联靶点 ${value.distinct_targets} 个`);
        if (value.target_total !== undefined) parts.push(`靶点路径 ${value.target_total} 条`);
        list.append(node('li', `${entity?.name || entityId}（${entityId}）：${parts.join('，')}`));
      }
      target.append(list);
    }
    if (current.report.common_compounds) {
      const common = current.report.common_compounds;
      target.append(node('p', `共同成分统计：${common.total ?? 0} 条${common.truncated ? '（结果已截断）' : ''}。`, 'report-note'));
    }
    for (const limitation of current.report.limitations) target.append(node('p', limitation, 'report-note'));
  } else {
    const list = node('ul', undefined, 'report-entities');
    for (const item of current.entities) {
      const entry = node('li');
      const titleText = `${item.name || item.id} · ${item.id}`;
      const link = entityLink('herb', item, current.read_context, titleText);
      link.classList.add('report-material-link');
      entry.append(link);
      list.append(entry);
    }
    target.append(list);
  }

  if (citations.length) target.append(evidenceList(citations));
  if (appendix) {
    const outbound = new Set(current.status === 'waiting_scope_review' ? current.draft_candidate_ids : []);
    const section = evidenceList(excerpts, { title: '已审核文献摘录', offset: citations.length, outbound });
    section.classList.add('report-reviewed-text');
    if (!excerpts.length) section.append(node('p', '当前药材范围内未检索到匹配的已审核文本摘录。', 'report-note'));
    if (appendix.coverage_warnings?.includes('lexical_probe_limit')) {
      section.append(node('p', '关键词检索已达候选上限，结果可能未涵盖全部条目。', 'report-note'));
    }
    target.append(section);
  }
}

function render(current) {
  $('#run-view').hidden = false;
  const gate = gateFor(current.status);
  const historical = current.report_engine === 'langgraph' || !current.checkpoint_version || Boolean(gate && !current[gate === 'scope' ? 'scope_hash' : 'report_hash']);
  $('#run-question').textContent = current.question;

  const indicator = $('#run-status');
  indicator.textContent = labels[current.status] || '状态更新中';
  indicator.dataset.tone = ['rejected', 'failed', 'cancelled'].includes(current.status)
    ? 'stop'
    : current.status.startsWith('waiting')
      ? 'review'
      : 'normal';

  const dataScope =
    current.data_kind === 'synthetic'
      ? '合成演示 · 样例数据'
      : current.data_backend === 'sqlite-baseline'
        ? '历史 SQLite 子集'
        : current.read_context
          ? '已发布知识图谱'
          : null;

  const meta = [
    ['报告编号', current.run_id],
    ['执行方式', ({ temporal: 'Temporal 工作流', langgraph: '历史 LangGraph 工作流' })[current.report_engine] || '本地确定性流程'],
    ['数据来源', dataScope]
  ];
  meta.push(...contextFields.map(([label, key]) => [label, current.read_context?.[key]]));
  if (current.include_reviewed_text) meta.push(['文献文本版本', current.text_release_id || '待固定']);
  if (current.text_ranking) {
    meta.push(['文本排序', textModes[current.text_ranking.mode]], ['向量模型版本', current.text_ranking.query_encoder.model_revision]);
  }
  if (current.draft_generation) meta.push(['摘编方式', '模型辅助原文摘编'], ['摘编模型', current.draft_generation.model]);
  for (const key of ['scope', 'final']) {
    const decision = current[`${key}_approval`];
    if (decision) meta.push([reviewed[key], `${decision.decision === 'approved' ? '已通过' : '已驳回'} · ${decision.reviewer}`]);
  }

  let message =
    current.status === 'rejected'
      ? current.rejection_reason
      : current.status === 'failed'
        ? '本次报告未能通过证据或流程校验。'
        : '';
  if (current.status === 'failed') {
    const draftErrors = {
      draft_no_eligible_evidence: '没有符合外发条件的完整已审核摘录。',
      draft_provider_unavailable: '已配置的摘编模型当前不可用或已变更，未生成报告。',
      draft_selection_rejected: '模型未能返回可核验的有效摘录，未生成报告。',
      'retry_exhausted:draft_provider_unavailable': '摘编服务多次重试仍不可用，可手动重试。'
    };
    message = draftErrors[current.error] || message;
  }
  if (historical) message = '该报告为早期版本记录，当前仅供查阅。';

  if (review) {
    $('#back-report').href = workspaceUrl(current.run_id);
    boundGate ||= gate;
    const open = gate && gate === boundGate && !historical;
    $('#review-form').hidden = !open;
    $('#review-decision').value = '';
    $('#review-reason').value = '';
    updateReason();
    const hash = current[boundGate === 'scope' ? 'scope_hash' : 'report_hash'];
    if (boundGate && hash) meta.push(['核验摘要 · ' + reviewed[boundGate], hash]);
    if (gate && !open && !historical) message = '当前环节的审阅已完成或状态已变更。';
    renderMaterial(current, boundGate);
  } else {
    $('#start-view').hidden = true;
    $('#new-report').hidden = false;
    const steps = $('#run-steps');
    const stage = stopped.has(current.status)
      ? current.status === 'completed'
        ? 4
        : current.report
          ? 3
          : current.scope_hash
            ? 2
            : 1
      : { waiting_scope_review: 2, approved_scope: 3, waiting_final_review: 3, approved_final: 3 }[current.status] || 1;
    steps.replaceChildren(
      ...['确认药材', '范围审批', '报告终审', '完成导出'].map((label, index) => {
        const item = node('li', label);
        if (index + 1 === stage) item.setAttribute('aria-current', 'step');
        if (index + 1 < stage) item.dataset.done = '';
        return item;
      })
    );
    $('#clarify-view').hidden = current.status !== 'waiting_input' || historical;
    if (!$('#clarify-view').hidden) showCandidates(current);

    const openReview = $('#open-review');
    openReview.hidden = !gate || historical;
    if (!openReview.hidden) {
      openReview.href = reviewUrl(current.run_id, gate);
      openReview.textContent = `进入${reviewed[gate]}`;
    }
    $('#advance-report').hidden = !runnable.has(current.status) || current.report_engine === 'temporal' || historical;
    $('#cancel-report').hidden = stopped.has(current.status) || historical;
    $('#report-exports').hidden = current.status !== 'completed' || !current.report;
    const retryable = current.status === 'failed' &&
      ['draft_provider_unavailable', 'retry_exhausted:draft_provider_unavailable'].includes(current.error);
    $('#retry-draft').hidden = !retryable;
    renderMaterial(current, null);
  }

  rows($('#run-meta'), meta);
  $('#run-message').hidden = !message;
  $('#run-message').textContent = message || '';
}

function accept(current) {
  if (state && state.run_id !== current.run_id) {
    closeEvents();
    cursor = 0;
    if (!review) $('#run-events').replaceChildren();
  }
  const changed = !state || state.run_id !== current.run_id || state.status !== current.status || state.updated_at !== current.updated_at;
  state = current;
  if (changed) render(current);
}

async function refreshEvents(isCurrent = () => true) {
  if (review || !state) return;
  const { events } = await request(`/api/workflows/${state.run_id}/events?after=${cursor}`);
  if (!isCurrent()) return;
  for (const event of events) {
    const item = node('li', eventLabels[event.type] || labels[event.payload.status] || '状态更新');
    if (event.payload.error) item.append(node('span', ` · ${event.payload.error}`));
    const time = node('time', formatTime.format(event.created_at * 1000));
    time.dateTime = new Date(event.created_at * 1000).toISOString();
    item.append(time);
    $('#run-events').append(item);
    cursor = event.sequence;
  }
}

async function load(id) {
  if (!runPattern.test(id)) throw new Error('请输入有效的 32 位报告编号。');
  const result = await request(runPath(id));
  if (!review) history.replaceState(null, '', workspaceUrl(id));
  accept(result);
  await refreshEvents();
}

async function drive() {
  for (let step = 0; step < 4 && !['temporal', 'langgraph'].includes(state.report_engine) && runnable.has(state.status); step++) {
    const current = await request(`${runPath(state.run_id)}/resume`, {});
    if (current.status === state.status && current.updated_at === state.updated_at) break;
    accept(current);
  }
  await refreshEvents();
}

function closeEvents() {
  eventStream?.close();
  eventStream = null;
  streamRun = null;
  refreshPending = false;
}

async function refreshCurrent() {
  if (busy || refreshing || !state) return;
  refreshing = true;
  refreshPending = false;
  const runId = state.run_id;
  const version = actionVersion;
  const isCurrent = () => actionVersion === version && state.run_id === runId;
  try {
    const current = await request(runPath(runId));
    if (!isCurrent()) return;
    accept(current);
    await refreshEvents(isCurrent);
  } catch {
    /* Explicit refresh and user actions surface errors. */
  } finally {
    refreshing = false;
    schedule();
  }
}

function schedule() {
  clearTimeout(timer);
  if (!state || stopped.has(state.status) || document.hidden || state.report_engine === 'langgraph' || !state.checkpoint_version) {
    closeEvents();
    return;
  }
  if (typeof EventSource === 'function' && streamRun !== state.run_id) {
    closeEvents();
    streamRun = state.run_id;
    const source = new EventSource(`/api/workflows/${streamRun}/events/stream?after=${cursor}`);
    eventStream = source;
    const invalidate = () => {
      if (source !== eventStream) return;
      refreshPending = true;
      if (!busy) schedule();
    };
    source.addEventListener('workflow_started', invalidate);
    source.addEventListener('state_changed', invalidate);
    source.addEventListener('graph_evidence_collected', invalidate);
    source.addEventListener('retry_scheduled', invalidate);
    source.addEventListener('retry_exhausted', invalidate);
    source.addEventListener('permanent_failure', invalidate);
    source.onopen = invalidate;
    source.onerror = invalidate;
  }
  if (!busy && !refreshing && (refreshPending || !eventStream)) {
    timer = setTimeout(refreshCurrent, eventStream ? 100 : 3500);
  }
}

async function action(button, fn, silent = false) {
  if (busy) return;
  busy = true;
  actionVersion++;
  clearTimeout(timer);
  if (button) button.disabled = true;
  if (!silent) errorBox.hidden = true;
  try {
    await fn();
  } catch (error) {
    if (!silent) showError(error);
    if (error.status === 409 && state) {
      try {
        await load(state.run_id);
      } catch {
        /* Keep original conflict visible. */
      }
    }
  } finally {
    busy = false;
    if (button) button.disabled = false;
    schedule();
  }
}

function bindForm(id, handler) {
  $(id).addEventListener('submit', (event) => {
    event.preventDefault();
    action(event.submitter, handler);
  });
}

function updateReason() {
  const rejecting = $('#review-decision').value === 'rejection';
  $('#reason-label').hidden = !rejecting;
  $('#review-reason').hidden = !rejecting;
  $('#review-reason').required = rejecting;
}

$('#refresh-report').addEventListener('click', (event) => action(event.currentTarget, () => load(state.run_id)));

if (review) {
  $('#review-decision').addEventListener('change', updateReason);
  bindForm('#review-form', async () => {
    const gate = gateFor(state.status);
    if (!gate || gate !== boundGate) return;
    const reviewer = $('#reviewer').value.trim();
    const decision = $('#review-decision').value;
    const reason = $('#review-reason').value.trim();
    if (!reviewer || (decision === 'rejection' && !reason)) throw new Error('请填写审阅人姓名及必要的说明理由。');
    const payload = { reviewer, content_hash: state[gate === 'scope' ? 'scope_hash' : 'report_hash'] };
    if (state.report_engine === 'temporal') payload.version = state.version;
    if (decision === 'rejection') payload.reason = reason;
    accept(await request(`${runPath(state.run_id)}/${gate}-${decision}`, payload));
    await drive();
  });
} else {
  renderRecentReports();
  $('#report-history-more').addEventListener('click', () => renderRecentReports(true));
  $('#report-history-refresh').addEventListener('click', () => renderRecentReports());

  document.querySelectorAll('[data-report-template]').forEach((btn) => {
    btn.addEventListener('click', () => {
      const [q, subj] = btn.dataset.reportTemplate.split('|');
      $('#report-question').value = q || '';
      $('#report-subjects').value = subj || '';
      $('#report-question').focus();
    });
  });

  const reviewedText = $('#report-reviewed-text');
  const textMode = $('#report-text-mode');
  const textDisclosure = $('#report-text-disclosure');
  const modelDraft = $('#report-llm-draft');
  let draftAvailable = false;

  const updateTextMode = () => {
    const visible = reviewedText.checked && textMode.options.length > 1;
    textMode.hidden = textMode.disabled = $('#report-text-mode-label').hidden = !visible;
    const disclosure = {
      hybrid: '将向已配置的语义向量服务发送研究问题以辅助检索。',
      'hybrid-rerank': '将向向量与重排服务发送研究问题及候选摘录以优化排序。'
    }[textMode.value];
    textDisclosure.textContent = visible ? disclosure || '' : '';
    textDisclosure.hidden = !visible || !disclosure;
    const draftVisible = reviewedText.checked && draftAvailable;
    $('#report-draft-option').hidden = modelDraft.disabled = !draftVisible;
    $('#report-draft-disclosure').hidden = !draftVisible || !modelDraft.checked;
  };

  reviewedText.addEventListener('change', updateTextMode);
  textMode.addEventListener('change', updateTextMode);
  modelDraft.addEventListener('change', updateTextMode);

  if (!query.has('run')) {
    request(`${base}/options`)
      .then((options) => {
        $('#report-text-option').hidden = !options.reviewed_text_enabled;
        draftAvailable = Boolean(options.llm_draft_enabled);
        textMode.replaceChildren(
          ...(options.reviewed_text_modes || []).map((mode) => {
            const option = node('option', textModes[mode]);
            option.value = mode;
            return option;
          })
        );
        updateTextMode();
      })
      .catch(() => {
        /* Default graph-only form remains available. */
      });
  }

  bindForm('#start-form', async () => {
    const question = $('#report-question').value.trim();
    const subjects = subjectsFrom($('#report-subjects').value);
    checkSubjects(subjects);
    if (question.length < 2) throw new Error('请填写至少两个字符的研究问题。');
    const include_reviewed_text = reviewedText.checked;
    const text_mode = include_reviewed_text && !textMode.disabled ? textMode.value : 'lexical';
    const draft_mode = !modelDraft.disabled && modelDraft.checked ? 'llm' : 'deterministic';
    if (include_reviewed_text && question.length > 300) {
      throw new Error('启用文献摘录检索时，研究问题请控制在 300 字以内。');
    }
    const input = JSON.stringify([question, subjects, include_reviewed_text, text_mode, draft_mode]);
    if (startOperation?.input !== input) startOperation = { input, key: crypto.randomUUID() };
    const current = await request(base, {
      question,
      subjects,
      include_reviewed_text,
      text_mode,
      draft_mode,
      operation_key: startOperation.key
    });
    history.replaceState(null, '', workspaceUrl(current.run_id));
    accept(current);
    renderRecentReports();
    await drive();
  });

  bindForm('#open-form', () => load($('#existing-run').value.trim()));

  bindForm('#clarify-form', async () => {
    const clarification = subjectsFrom($('#clarify-subjects').value);
    checkSubjects(clarification);
    if (!clarification.length) throw new Error('请至少填写一味药材。');
    accept(await request(`${runPath(state.run_id)}/resume`, { clarification }));
    await drive();
  });

  $('#advance-report').addEventListener('click', (event) => action(event.currentTarget, drive));
  $('#cancel-report').addEventListener('click', (event) => {
    if (!state || stopped.has(state.status) || !window.confirm('确认取消本次调研报告？')) return;
    action(event.currentTarget, async () => {
      accept(await request(`${runPath(state.run_id)}/cancel`, {}));
      await refreshEvents();
    });
  });

  $('#retry-draft').addEventListener('click', (event) => action(event.currentTarget, async () => {
    accept(await request(`${runPath(state.run_id)}/retry-draft`, {}));
    await drive();
  }));

  const reportPayload = () => ({
    run_id: state.run_id,
    question: state.question,
    data_backend: state.data_backend,
    data_kind: state.data_kind,
    report: state.report,
    evidence: citationsFor(state, true),
    scope_approval: state.scope_approval,
    final_approval: state.final_approval
  });
  const download = (content, name, type) => {
    const url = URL.createObjectURL(new Blob([content], { type }));
    const link = node('a');
    link.href = url;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
  };
  $('#export-report').addEventListener('click', () => {
    if (state.status !== 'completed' || !state.report) return;
    download(JSON.stringify(reportPayload(), null, 2), `ethnomed-report-${state.run_id}.json`, 'application/json');
  });
  $('#export-markdown').addEventListener('click', () => {
    if (state.status !== 'completed' || !state.report) return;
    const evidence = citationsFor(state, true);
    const claims = state.report.claims.map((claim) => `- ${claim.text} ${claim.citation_ids.map((id) => `[${evidence.findIndex((item) => item.id === id) + 1}]`).join(' ')}`).join('\n');
    const refs = evidence.map((item, index) => `[${index + 1}] ${item.title || item.id} · ${item.source_locator || item.source || ''}`).join('\n');
    download(`# ${state.report.title}\n\n**研究问题**：${state.question}\n\n## 结论\n\n${claims}\n\n## 引用依据\n\n${refs}\n`, `ethnomed-report-${state.run_id}.md`, 'text/markdown;charset=utf-8');
  });
  $('#export-csv').addEventListener('click', () => {
    if (state.status !== 'completed' || !state.report) return;
    const rows = [['claim', 'citation_id'], ...state.report.claims.flatMap((claim) => claim.citation_ids.map((id) => [claim.text, id]))];
    const csv = rows.map((row) => row.map((cell) => `"${String(cell).replaceAll('"', '""')}"`).join(',')).join('\n');
    download(`\ufeff${csv}\n`, `ethnomed-report-${state.run_id}.csv`, 'text/csv;charset=utf-8');
  });
  $('#export-bibtex').addEventListener('click', () => {
    if (state.status !== 'completed' || !state.report) return;
    const entries = citationsFor(state, true).map((item, index) => `@misc{ethnomed${index + 1},\n  title = {${String(item.title || item.id).replaceAll(/[{}]/g, '')}},\n  note = {${String(item.source_locator || item.source || '').replaceAll(/[{}]/g, '')}}\n}`).join('\n\n');
    download(`${entries}\n`, `ethnomed-report-${state.run_id}.bib`, 'application/x-bibtex;charset=utf-8');
  });
}

document.addEventListener('visibilitychange', () => {
  if (!document.hidden) refreshPending = true;
  schedule();
});
window.addEventListener('pagehide', () => {
  clearTimeout(timer);
  closeEvents();
});
window.addEventListener('pageshow', (event) => {
  if (event.persisted) schedule();
});

const navigation = $('.site-nav');
const activeLink = navigation?.querySelector('.active');
if (activeLink && navigation.scrollWidth > navigation.clientWidth) {
  navigation.scrollLeft = activeLink.offsetLeft - navigation.getBoundingClientRect().left - 15;
}

if (query.has('run') || review) action(null, () => load(query.get('run') || ''));
