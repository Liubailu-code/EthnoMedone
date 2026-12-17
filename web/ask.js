import { examples } from './examples.js';
import { readContext } from './ui.js';
import { api } from './api.js';

const $ = (selector) => document.querySelector(selector);
const state = { askSerial: 0, asking: false, clarificationContext: null };
const numberFormat = new Intl.NumberFormat('zh-CN');

function element(tag, className, text) {
  const n = document.createElement(tag);
  if (className) n.className = className;
  if (text !== undefined && text !== null) n.textContent = String(text);
  return n;
}

function displayValue(value, fallback = '—') {
  if (value === undefined || value === null || value === '') return fallback;
  if (Array.isArray(value)) return value.map((v) => (typeof v === 'object' ? JSON.stringify(v) : String(v))).join(' · ');
  return typeof value === 'object' ? JSON.stringify(value) : String(value);
}

function setQuestion(question, focus = false) {
  state.clarificationContext = null;
  $('#question-input').value = question;
  if (focus) {
    $('#assistant').scrollIntoView({ behavior: 'smooth', block: 'start' });
    $('#question-input').focus({ preventScroll: true });
  }
}

function setTab(tab) {
  document.querySelectorAll('.answer-tab').forEach((button) => {
    const selected = button.dataset.tab === tab;
    button.classList.toggle('selected', selected);
    button.setAttribute('aria-selected', String(selected));
    button.tabIndex = selected ? 0 : -1;
  });
  $('#evidence-content').hidden = tab !== 'evidence';
  $('#trace-content').hidden = tab !== 'trace';
}

function appendAnswerWithCitations(container, answer, citations) {
  const knownIds = new Map();
  citations.forEach((citation, index) => {
    knownIds.set(String(citation.id), index);
    knownIds.set(String(index + 1), index);
  });
  const text = String(answer || '本次暂未生成有效回答。');
  const pattern = /\[([^\[\]\n]{1,5000})\]/g;
  let cursor = 0;
  for (const match of text.matchAll(pattern)) {
    const index = knownIds.get(match[1]);
    if (index === undefined) continue;
    container.append(document.createTextNode(text.slice(cursor, match.index)));
    const link = element('a', '', `[${index + 1}]`);
    link.href = `#citation-${index + 1}`;
    link.title = citations[index].title || '查看对应引用依据';
    link.addEventListener('click', () => {
      setTab('evidence');
      const card = document.getElementById(`citation-${index + 1}`);
      if (card) card.open = true;
    });
    container.append(link);
    cursor = match.index + match[0].length;
  }
  container.append(document.createTextNode(text.slice(cursor)));
}

function safeSourceLink(value) {
  if (typeof value !== 'string') return null;
  try {
    const url = new URL(value);
    return ['https:', 'http:'].includes(url.protocol) ? url.href : null;
  } catch {
    return null;
  }
}

function citationFields(citation) {
  const fields = element('dl', 'citation-fields');
  const rows = [
    ['来源库', citation.source],
    ['关联实体', citation.entity_id],
    ['出处定位', citation.source_locator],
    ['记录编号', citation.id]
  ];
  if (citation.identity_level) {
    rows.push(['匹配等级', `${citation.identity_level} 级（实体对齐度，非疗效等级）`]);
  }
  rows.forEach(([label, value]) => {
    if (value === undefined || value === null || value === '') return;
    fields.append(element('dt', '', label));
    const dd = element('dd');
    const linkValue = safeSourceLink(value);
    if (linkValue) {
      const link = element('a', '', value);
      link.href = linkValue;
      link.target = '_blank';
      link.rel = 'noreferrer noopener';
      dd.append(link);
    } else {
      dd.textContent = displayValue(value);
    }
    fields.append(dd);
  });
  return fields;
}

function renderCitations(citations) {
  const container = $('#evidence-content');
  container.replaceChildren();
  $('#citation-count').textContent = String(citations.length);
  if (!citations.length) {
    container.append(element('p', 'no-evidence', '本次回答未附带具体引用记录。'));
    return;
  }
  const grid = element('div', 'evidence-grid');
  citations.forEach((citation, index) => {
    const card = element('details', 'evidence-card');
    card.id = `citation-${index + 1}`;
    card.open = citations.length <= 2;
    const summary = element('summary');
    summary.append(
      element('span', 'citation-index', String(index + 1).padStart(2, '0')),
      element('span', 'citation-title', citation.title || citation.entity_id || citation.id || '依据记录'),
      element('span', 'citation-toggle', '+')
    );
    card.append(summary);
    if (citation.text) card.append(element('div', 'citation-snippet', citation.text));
    card.append(citationFields(citation));

    const verify = element('button', '', '核验原记录');
    verify.type = 'button';
    verify.addEventListener('click', async () => {
      verify.disabled = true;
      try {
        const reread = await api('/api/evidence/' + encodeURIComponent(citation.id));
        verify.textContent = reread.text === citation.text ? '核验通过 · 内容一致' : '原记录内容有变动';
      } catch (e) {
        verify.textContent = e.message;
      } finally {
        verify.disabled = false;
      }
    });
    card.append(verify);
    grid.append(card);
  });
  container.append(grid);
}

const toolLabels = {
  resolve_entity: '识别药材与实体',
  search_herbs: '检索药材',
  herb_compounds: '查询化学成分',
  get_compounds: '查询化学成分',
  get_targets: '查询关联靶点',
  common_compounds: '计算共同成分',
  compare_herbs: '对比两味药材',
  search_evidence: '检索来源依据',
  retrieve: '检索相关说明',
  retrieve_documents: '检索相关说明',
  generate: '整理回答',
  generation_guard: '核对引用与表述',
  validate: '核对出处',
  policy: '范围校验',
  route: '理解问题意图',
  answer: '生成回答',
  llm: '模型辅助整理',
  safety: '合规校验'
};

const statusLabels = {
  completed: '检索完成',
  refused: '超出解答范围',
  needs_clarification: '需进一步确认',
  success: '已完成',
  ok: '已完成',
  skipped: '已跳过',
  error: '未完成'
};

function renderTrace(trace) {
  $('#trace-count').textContent = String(trace.length);
  const container = $('#trace-content');
  container.replaceChildren();
  if (!trace.length) {
    container.append(element('p', 'no-evidence', '本次未记录查询步骤。'));
    return;
  }
  const list = element('ol', 'trace-list');
  trace.forEach((step, index) => {
    const li = element('li', 'trace-step');
    li.append(element('span', 'trace-step-index', String(index + 1)));
    const body = element('div');
    const rawName = step.tool || step.step || '执行步骤';
    const name = toolLabels[rawName] || displayValue(rawName);
    body.append(element('div', 'trace-step-name', name));
    body.append(element('div', 'trace-step-detail', displayValue(step.detail, statusLabels[step.status] || step.status || '已完成')));
    li.append(body);
    if (typeof step.elapsed_ms === 'number') {
      li.append(element('span', 'trace-time', `${numberFormat.format(Math.round(step.elapsed_ms))} ms`));
    }
    list.append(li);
  });
  container.append(list);
}

function renderAnswer(data, question) {
  const citations = Array.isArray(data.citations) ? data.citations : [];
  const trace = Array.isArray(data.trace) ? data.trace : [];
  $('#answer-badge').textContent = statusLabels[data.status] || '已返回结果';
  $('#answer-question').textContent = question;
  const body = element('div', 'answer-text');
  appendAnswerWithCitations(body, data.answer, citations);
  $('#answer-content').replaceChildren(body);

  if (data.status === 'needs_clarification' && Array.isArray(data.candidates)) {
    const options = element('div', 'answer-candidates');
    options.setAttribute('aria-label', '候选实体');
    for (const row of data.candidates) {
      const item = row.item || row;
      if (!/^[HCT]\d{7}$/.test(item.id)) continue;
      const choice = element('button', 'button secondary', `${item.name || item.gene_symbol || item.id} · ${item.id}`);
      choice.type = 'button';
      choice.addEventListener('click', () => {
        const term = data.clarification_query;
        const revised = term && question.includes(term) ? question.replaceAll(term, item.id) : `${question}（${item.id}）`;
        setQuestion(revised, true);
        state.clarificationContext = data.read_context || null;
      });
      options.append(choice);
    }
    if (options.children.length) {
      const tip = element('p', 'panel-description', '点击以下候选填入具体编号后，再点击「获取回答」继续查询：');
      $('#answer-content').append(tip, options);
    }
  }

  const meta = $('#answer-meta');
  meta.replaceChildren();
  meta.append(element('span', '', data.engine === 'pydanticai' ? '模型辅助整理' : '图谱证据检索'));
  if (typeof data.timing_ms === 'number') {
    meta.append(element('span', '', `用时 ${numberFormat.format(Math.round(data.timing_ms))} ms`));
  }
  if (data.run_id) meta.append(element('span', '', `记录号 ${data.run_id}`));

  const signals = $('#answer-signals');
  signals.replaceChildren();
  const signalItems = [];
  if (data.degraded) signalItems.push('模型不可用，本次已降级为离线确定性检索。');
  if (data.evidence_check) signalItems.push(`独立证据核验：${data.evidence_check.status}`);
  if (data.read_context?.core_release_id) signalItems.push(`固定图谱版本：${data.read_context.core_release_id}`);
  if (data.text_release_id) signalItems.push(`固定文本版本：${data.text_release_id}`);
  if (data.usage && data.usage.model_calls) {
    signalItems.push(`模型调用 ${data.usage.model_calls} 次 · token ${data.usage.input_tokens + data.usage.output_tokens}`);
  }
  signals.hidden = !signalItems.length;
  if (signalItems.length) {
    signals.append(element('strong', '', '可信度信号'));
    const list = element('ul');
    signalItems.forEach((item) => list.append(element('li', '', item)));
    signals.append(list);
  }
  const feedback = element('button', 'button secondary', '反馈此结果');
  feedback.type = 'button';
  feedback.addEventListener('click', async () => {
    const message = window.prompt('请简要说明需要复核的地方（别名错配、来源有误或回答遗漏）');
    if (!message?.trim()) return;
    feedback.disabled = true;
    try {
      await api('/api/feedback', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ category: 'other', message: message.trim(), run_id: data.run_id, read_context: data.read_context || {} })
      });
      feedback.textContent = '已提交复核反馈';
    } catch (error) {
      feedback.textContent = error.message;
    } finally {
      feedback.disabled = false;
    }
  });
  signals.hidden = false;
  signals.append(feedback);

  renderCitations(citations);
  renderTrace(trace);

  const limitations = Array.isArray(data.limitations) ? data.limitations : data.limitations ? [data.limitations] : [];
  const boundary = $('#answer-limitations');
  boundary.replaceChildren();
  boundary.hidden = !limitations.length;
  if (limitations.length) {
    boundary.append(element('strong', '', '参考说明'));
    const list = element('ul');
    limitations.forEach((item) => list.append(element('li', '', displayValue(item))));
    boundary.append(list);
  }
  setTab('evidence');
}

async function askQuestion(question) {
  const q = question.trim();
  if (!q || state.asking) return;
  const serial = ++state.askSerial;
  state.asking = true;
  $('#ask-button').disabled = true;
  $('#ask-button').textContent = '查询中…';
  $('#answer-panel').hidden = false;
  $('#answer-badge').textContent = '检索中';
  $('#answer-question').textContent = q;
  $('#answer-content').replaceChildren();
  $('#answer-meta').replaceChildren();
  $('#answer-signals').replaceChildren();
  $('#answer-signals').hidden = true;
  $('#answer-limitations').hidden = true;
  $('#answer-loading').hidden = false;
  $('#evidence-content').replaceChildren();
  $('#trace-content').replaceChildren();
  $('#citation-count').textContent = '0';
  $('#trace-count').textContent = '0';
  $('#answer-panel').setAttribute('aria-busy', 'true');
  setTab('evidence');
  $('#answer-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });

  try {
    if (state.sqlite && readContext.core_release_id) throw new Error('此链接指定了图谱版本，SQLite 子集无法读取该版本。');
    if (q.length < 2) throw new Error('问题至少需要两个字。');
    const data = await api(
      '/api/research',
      {
        readContext: state.clarificationContext || readContext,
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ question: q, mode: $('#mode-select').value, top_k: 6 })
      },
      90000
    );
    if (serial !== state.askSerial) return;
    if ($('#question-input').value.trim() !== q) {
      $('#answer-panel').hidden = true;
      return;
    }
    renderAnswer(data, q);
  } catch (error) {
    if (serial !== state.askSerial) return;
    $('#answer-badge').textContent = '查询未完成';
    $('#answer-content').replaceChildren(
      element(
        'div',
        'error-message',
        error.name === 'AbortError'
          ? '本次查询等待时间较长，请稍后重试。如已开启模型辅助，请确认模型服务连接正常。'
          : error.message
      )
    );
  } finally {
    if (serial === state.askSerial) {
      state.asking = false;
      $('#ask-button').disabled = false;
      $('#ask-button').replaceChildren(document.createTextNode('获取回答 '), element('span', '', '↗'));
      $('#answer-loading').hidden = true;
      $('#answer-panel').removeAttribute('aria-busy');
    }
  }
}

document.querySelectorAll('[data-question]').forEach((button) => {
  button.addEventListener('click', () => {
    if (state.asking) return;
    setQuestion(button.dataset.question, false);
    askQuestion(button.dataset.question);
  });
});

$('#ask-form').addEventListener('submit', (event) => {
  event.preventDefault();
  askQuestion($('#question-input').value);
});

$('#question-input').addEventListener('input', () => {
  state.clarificationContext = null;
  $('#answer-signals').replaceChildren();
  $('#answer-signals').hidden = true;
});

$('#question-input').addEventListener('keydown', (event) => {
  if (event.key === 'Enter' && (event.ctrlKey || event.metaKey)) {
    event.preventDefault();
    $('#ask-form').requestSubmit();
  }
});

document.querySelectorAll('[data-tab]').forEach((button) => {
  button.addEventListener('click', () => setTab(button.dataset.tab));
  button.addEventListener('keydown', (event) => {
    if (['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) {
      event.preventDefault();
      const target =
        event.key === 'Home'
          ? 'evidence'
          : event.key === 'End'
            ? 'trace'
            : button.dataset.tab === 'evidence'
              ? 'trace'
              : 'evidence';
      setTab(target);
      $(`#tab-${target}`).focus();
    }
  });
});

async function initialize() {
  try {
    const data = await api('/api/stats');
    const { synthetic, sqlite, names, label } = examples(data);
    state.sqlite = sqlite;
    const noteEl = $('#demo-scope-note');
    noteEl.textContent = label;
    noteEl.dataset.mode = synthetic ? 'synthetic' : sqlite ? 'historical' : 'live';
    const questions = [`${names[0]}有哪些成分？`, `${names[0]}和${names[1]}有哪些共同成分？`];
    document.querySelectorAll('[data-question]').forEach((button, i) => {
      if (!questions[i]) return;
      button.dataset.question = questions[i];
      button.replaceChildren(button.querySelector('span'), document.createTextNode(questions[i]));
    });
    $('#mode-select option[value="offline"]').textContent = sqlite ? '离线子集检索' : '离线图谱检索';
    const option = $('#mode-select option[value="llm"]');
    option.disabled = !data.capabilities?.research_llm;
    option.textContent = data.capabilities?.research_llm ? '模型辅助整理' : '模型辅助整理 · 未配置';
    $('#footer-version').textContent = readContext.core_release_id || data.version || data.snapshot?.id || '数据服务已连接';
  } catch (e) {
    const noteEl = $('#demo-scope-note');
    noteEl.textContent = '数据服务未连接';
    noteEl.dataset.mode = 'error';
    noteEl.title = e.message;
  }

  const q = new URLSearchParams(location.search).get('q');
  if (q) $('#question-input').value = q.slice(0, 1000);
}

setTab('evidence');
initialize();
