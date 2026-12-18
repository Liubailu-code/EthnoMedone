import { examples } from './examples.js';

/** Shared version-bound reads, single-table pagination, and plain DOM helpers. */
export const $ = (selector) => document.querySelector(selector);

const GRAPH_KEYS = ['core_release_id', 'evidence_release_id', 'identity_release_id'];
const VERSION_KEYS = [...GRAPH_KEYS, 'profile_release_id'];
const incoming = new URLSearchParams(location.search);

export let pageBackend = 'neo4j';
export let readContext = Object.fromEntries(
  VERSION_KEYS.filter((key) => incoming.get(key)).map((key) => [key, incoming.get(key)])
);

export function pin(context) {
  const previous = readContext;
  readContext = { ...(context || {}) };
  if (previous.core_release_id && previous.core_release_id === readContext.core_release_id && previous.profile_release_id) {
    readContext.profile_release_id = previous.profile_release_id;
  }
}

export function withProfile(context) {
  if (readContext.profile_release_id && context?.core_release_id === readContext.core_release_id) {
    return { ...context, profile_release_id: readContext.profile_release_id };
  }
  return context;
}

export function contextUrl(path, parameters = {}, context = readContext) {
  const query = new URLSearchParams();
  for (const [key, value] of Object.entries({ ...(withProfile(context) || {}), ...(parameters || {}) })) {
    for (const item of Array.isArray(value) ? value : [value]) {
      if (item !== undefined && item !== null && item !== '') query.append(key, item);
    }
  }
  const encoded = query.toString();
  return encoded ? `${path}?${encoded}` : path;
}

export function showTab(tab) {
  if (!tab) return;
  const group = tab.closest('[role="tablist"]');
  for (const button of group.querySelectorAll('[role="tab"]')) {
    const selected = button === tab;
    button.classList.toggle('selected', selected);
    button.setAttribute('aria-selected', String(selected));
    button.tabIndex = selected ? 0 : -1;
    document.getElementById(button.getAttribute('aria-controls')).hidden = !selected;
  }
}

// Only deliberate view changes add history entries. Applying a result replaces its own URL.
export function visitView(url) {
  if (location.pathname + location.search !== url) history.pushState({ view: true }, '', url);
}

export function node(tag, text, className) {
  const el = document.createElement(tag);
  if (text !== undefined && text !== null) el.textContent = String(text);
  if (className) el.className = className;
  return el;
}

export async function api(path, parameters = {}) {
  let response;
  try {
    response = await fetch(contextUrl(path, parameters), { signal: AbortSignal.timeout(15000) });
  } catch (error) {
    throw new Error(error.name === 'TimeoutError' ? '数据请求超时，请稍后再试。' : '暂时无法连接数据服务，请确认本地服务已启动。');
  }
  let data;
  try {
    data = await response.json();
  } catch {
    throw new Error('服务返回的数据格式异常，请稍后重试。');
  }
  if (!response.ok) {
    throw new Error(typeof data.detail === 'string' ? data.detail : '查询未能完成，请检查输入条件或服务状态。');
  }
  return data;
}

// A new request (or edit) invalidates both successful and failed responses in this view.
export function readScope() {
  let revision = 0;
  const invalidate = () => ++revision;
  function begin() {
    const ticket = invalidate();
    const context = { ...readContext };
    return async (path, parameters) => {
      const out = await api(path, { ...parameters, ...context }).catch((error) => {
        if (ticket === revision) throw error;
      });
      if (ticket !== revision) throw new DOMException('查询已更新', 'AbortError');
      return out;
    };
  }
  return { begin, invalidate };
}

export function table(headers, rows) {
  const wrap = node('div', undefined, 'table-wrap');
  const t = document.createElement('table');
  const head = t.createTHead().insertRow();
  headers.forEach((h) => head.append(node('th', h)));
  const body = t.createTBody();
  appendRowsToBody(body, rows);
  wrap.append(t);
  return wrap;
}

function appendRowsToBody(body, rows) {
  for (const row of rows) {
    const tr = body.insertRow();
    for (const value of row) {
      const td = tr.insertCell();
      if (value instanceof Node) {
        td.append(value);
      } else {
        const text = value === undefined || value === null || value === '' ? '—' : String(value);
        td.append(node('span', text));
      }
    }
  }
}

/**
 * Append rows to the existing table inside container, avoiding duplicate headers on pagination.
 */
export function appendTableRows(container, headers, rows, reset = false) {
  let wrap = reset ? null : container.querySelector(':scope > .table-wrap');
  if (!wrap) {
    wrap = table(headers, rows);
    container.append(wrap);
    return wrap;
  }
  const body = wrap.querySelector('tbody');
  if (body) appendRowsToBody(body, rows);
  return wrap;
}

export function version(release) {
  const el = node('span', release ? `版本 ${release}` : '', 'version-chip');
  el.title = release || '';
  return el;
}

export function sourceLink(relationId, context = readContext, label = '查看依据') {
  const a = node('a', label, 'source-trigger');
  a.href = contextUrl('/sources.html', { relation_id: relationId }, context);
  a.dataset.relationId = relationId;
  a.dataset.sourceContext = JSON.stringify(context || {});
  return a;
}

export async function guarded(button, fn) {
  const errorEl = $('#error');
  if (errorEl) errorEl.hidden = true;
  if (button) button.disabled = true;
  try {
    if (button && pageBackend !== 'sqlite-baseline' && GRAPH_KEYS.some((key) => !readContext[key])) {
      await initGraph();
    }
    return await fn();
  } catch (error) {
    if (error.name === 'AbortError') return;
    if (errorEl) {
      errorEl.textContent = error.message;
      errorEl.hidden = false;
    } else {
      throw error;
    }
  } finally {
    if (button) button.disabled = false;
  }
}

/**
 * Unified "Load more" pagination that appends rows into the same table.
 */
export function nextPage(container, result, path, parameters, headers, mapRow) {
  if (!result.next_cursor) return;
  const actions = node('div', undefined, 'table-more-row');
  const more = node('button', '加载更多记录', 'button secondary');
  more.type = 'button';
  const table = container.querySelector(':scope > .table-wrap');
  const context = { ...result.read_context };
  let cursor = result.next_cursor;
  more.addEventListener('click', () =>
    guarded(more, async () => {
      const after = cursor;
      const current = () => actions.isConnected && table?.parentNode === container && cursor === after;
      if (!after || !current()) return;
      let out;
      try {
        out = await api(path, { ...parameters, ...context, after });
      } catch (error) {
        if (current()) throw error;
        return;
      }
      if (!current()) return;
      if (Object.keys(context).some((key) => out.read_context?.[key] !== context[key])) {
        throw new Error('分页版本已变化，请重新查询。');
      }
      appendTableRows(container, headers, out.items.map((item) => mapRow(item, out)), false);
      cursor = out.next_cursor;
      actions.hidden = !cursor;
    })
  );
  actions.append(more);
  container.append(actions);
}

export function candidates(container, result, onChoose, entityLabel = '条目') {
  container.replaceChildren();
  const prompt = node(
    'p',
    result.items.length ? `找到多个相关${entityLabel}，请点选需要查看的一项：` : `未找到匹配的${entityLabel}，请尝试其他名称或编号。`,
    'candidate-prompt'
  );
  container.append(prompt);
  if (!result.items.length) return;
  const list = node('div', undefined, 'candidate-chips');
  for (const row of result.items) {
    const h = row.item;
    const button = node('button', undefined, 'candidate-chip');
    button.type = 'button';
    button.append(
      node('strong', h.name || h.gene_symbol || h.id),
      node('span', h.latin_name ? `${h.id} · ${h.latin_name}` : h.id)
    );
    button.addEventListener('click', () => onChoose(h));
    list.append(button);
  }
  container.append(list);
}

export async function initGraph(data = null) {
  const requested = { ...readContext };
  data ??= await api('/api/graph/status');
  const statusEl = $('#status');
  if (statusEl) {
    statusEl.dataset.mode = data.ready ? (data.data_mode || 'live') : 'unavailable';
    statusEl.textContent = data.ready ? examples(data).label : '图谱尚未就绪';
  }
  if (Object.keys(requested).length && !GRAPH_KEYS.every((key) => requested[key])) {
    throw new Error('链接缺少完整的核心、证据与名称索引版本，请重新打开实体或使用无版本链接。');
  }
  pin(requested.core_release_id ? requested : data.read_context);
  if (!data.ready) throw new Error('图谱数据尚未就绪，请检查数据服务配置。');
  if (statusEl) {
    statusEl.title = readContext.core_release_id ? `数据版本：${readContext.core_release_id}` : '';
  }
  const footerVer = $('#footer-version');
  if (footerVer && readContext.core_release_id) {
    footerVer.textContent = `数据版本 ${readContext.core_release_id}`;
  }
  return data;
}

export function initializePage(fn) {
  const controls = [...document.querySelectorAll('main button:not(:disabled)')];
  controls.forEach((b) => (b.disabled = true));
  guarded(null, fn).finally(() => {
    controls.forEach((b) => (b.disabled = false));
    const errorEl = $('#error');
    const statusEl = $('#status');
    if (errorEl && !errorEl.hidden && statusEl && !statusEl.dataset.mode) {
      statusEl.textContent = '连接异常，请查看提示';
      statusEl.dataset.mode = 'error';
    }
  });
}

/** Explicit historical SQLite mode remains supported without silent fallback. */
export async function initDatabase() {
  const data = await api('/api/stats');
  pageBackend = data.backend;
  if (data.backend !== 'sqlite-baseline') return initGraph(data);
  const statusEl = $('#status');
  if (statusEl) {
    statusEl.textContent = examples(data).label;
    statusEl.dataset.mode = data.data_mode;
  }
  if (Object.keys(readContext).length) {
    throw new Error('此链接指定了图谱版本，当前 SQLite 子集无法读取。请从首页重新检索。');
  }
  const footerVer = $('#footer-version');
  if (footerVer) footerVer.textContent = examples(data).label;
  return data;
}
