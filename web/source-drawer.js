/**
 * Slide-over Source Inspection Drawer.
 * Keeps users in context when inspecting relation provenance from tables or graphs,
 * while preserving direct links to /sources.html with full release context.
 */
import { api, contextUrl, node, readContext } from './ui.js';
import { evidenceCard } from './evidence-ui.js';

let drawerRoot = null;
let backdropEl = null;
let titleEl = null;
let bodyEl = null;
let fullPageLink = null;
let closeBtn = null;
let previousFocus = null;
let requestSerial = 0;
let background = [];

function ensureDrawer() {
  if (drawerRoot) return;
  backdropEl = node('div', undefined, 'source-drawer-backdrop');
  backdropEl.hidden = true;

  drawerRoot = node('aside', undefined, 'source-drawer');
  drawerRoot.hidden = true;
  drawerRoot.setAttribute('role', 'dialog');
  drawerRoot.setAttribute('aria-modal', 'true');
  drawerRoot.setAttribute('aria-labelledby', 'source-drawer-title');

  const head = node('div', undefined, 'source-drawer-head');
  const headingWrap = node('div');
  titleEl = node('h2', '依据溯源');
  titleEl.id = 'source-drawer-title';
  const subtitle = node('p', '核查这条关联的原始数据库出处与版本记录', 'source-drawer-sub');
  headingWrap.append(titleEl, subtitle);

  const controls = node('div', undefined, 'source-drawer-controls');
  fullPageLink = node('a', '独立页查看', 'source-drawer-ext');
  closeBtn = node('button', '×', 'source-drawer-close');
  closeBtn.type = 'button';
  closeBtn.setAttribute('aria-label', '关闭依据溯源面板');
  controls.append(fullPageLink, closeBtn);
  head.append(headingWrap, controls);

  bodyEl = node('div', undefined, 'source-drawer-body');
  bodyEl.setAttribute('aria-live', 'polite');

  drawerRoot.append(head, bodyEl);
  document.body.append(backdropEl, drawerRoot);

  backdropEl.addEventListener('click', closeSourceDrawer);
  closeBtn.addEventListener('click', closeSourceDrawer);
  document.addEventListener('keydown', (event) => {
    if (drawerRoot.hidden) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeSourceDrawer();
    }
    if (event.key !== 'Tab') return;
    const focusable = [...drawerRoot.querySelectorAll('a[href], button:enabled, summary, [tabindex="0"]')]
      .filter((item) => item.getClientRects().length);
    const first = focusable[0];
    const last = focusable.at(-1);
    if (!drawerRoot.contains(document.activeElement) || document.activeElement === (event.shiftKey ? first : last)) {
      event.preventDefault();
      (event.shiftKey ? last : first)?.focus();
    }
  });
}

export function closeSourceDrawer() {
  if (!drawerRoot || drawerRoot.hidden) return;
  ++requestSerial;
  for (const element of background) element.inert = false;
  background = [];
  drawerRoot.classList.remove('is-open');
  backdropEl.classList.remove('is-open');
  drawerRoot.hidden = true;
  backdropEl.hidden = true;
  document.body.classList.remove('drawer-open');
  if (previousFocus && typeof previousFocus.focus === 'function') {
    previousFocus.focus();
  }
  previousFocus = null;
}

export async function openSourceDrawer(relationId, context = readContext) {
  if (!relationId) return;
  ensureDrawer();
  if (drawerRoot.hidden) {
    previousFocus = document.activeElement;
    background = [...document.body.children].filter((element) =>
      element !== drawerRoot && element !== backdropEl && !element.inert);
    for (const element of background) element.inert = true;
  }
  const serial = ++requestSerial;
  const effectiveContext = context && Object.keys(context).length ? context : readContext;

  fullPageLink.href = contextUrl('/sources.html', { relation_id: relationId }, effectiveContext);
  bodyEl.replaceChildren(
    node('div', '正在读取来源记录…', 'drawer-loading')
  );

  backdropEl.hidden = false;
  drawerRoot.hidden = false;
  document.body.classList.add('drawer-open');
  requestAnimationFrame(() => {
    if (serial !== requestSerial) return;
    backdropEl.classList.add('is-open');
    drawerRoot.classList.add('is-open');
  });
  closeBtn.focus();

  try {
    const out = await api(`/api/graph/relations/${encodeURIComponent(relationId)}/evidence`, {
      ...effectiveContext,
      limit: 20
    });
    if (serial !== requestSerial) return;
    fullPageLink.href = contextUrl('/sources.html', { relation_id: relationId }, out.read_context || effectiveContext);
    bodyEl.replaceChildren();

    if (!out.items.length) {
      bodyEl.append(node('p', '当前版本暂未收录这条关联的详细出处记录。', 'drawer-empty'));
      return;
    }

    const list = node('div', undefined, 'drawer-cards');
    for (const item of out.items) {
      list.append(evidenceCard(item, out.release_id));
    }
    bodyEl.append(list);

    if (out.next_cursor) {
      let cursor = out.next_cursor;
      const more = node('button', '加载更多出处', 'button secondary drawer-more');
      more.type = 'button';
      more.addEventListener('click', async () => {
        more.disabled = true;
        try {
          const next = await api(`/api/graph/relations/${encodeURIComponent(relationId)}/evidence`, {
            ...out.read_context,
            after: cursor,
            limit: 20
          });
          if (serial !== requestSerial) return;
          next.items.forEach((item) => list.append(evidenceCard(item, next.release_id)));
          cursor = next.next_cursor;
          more.hidden = !cursor;
        } catch (err) {
          list.append(node('p', err.message, 'error-message'));
        } finally {
          more.disabled = false;
        }
      });
      bodyEl.append(more);
    }
  } catch (error) {
    if (serial !== requestSerial) return;
    bodyEl.replaceChildren(node('p', error.message || '读取来源记录失败，请稍后重试。', 'error-message'));
  }
}

/**
 * Delegated click interceptor for any `.source-trigger` link so normal clicks open the drawer,
 * while Ctrl/Cmd/middle clicks still open /sources.html in a new tab.
 */
let delegated = false;
export function enableSourceDrawerDelegation() {
  if (delegated) return;
  delegated = true;
  document.addEventListener('click', (event) => {
    const link = event.target.closest('a.source-trigger[data-relation-id]');
    if (!link) return;
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey || event.button !== 0) return;
    event.preventDefault();
    let ctx = readContext;
    try {
      if (link.dataset.sourceContext) ctx = JSON.parse(link.dataset.sourceContext);
    } catch {
      ctx = readContext;
    }
    openSourceDrawer(link.dataset.relationId, ctx);
  });
}
