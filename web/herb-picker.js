import { $, readScope, pin, contextUrl, node, guarded } from './ui.js';

/** Shared herb search & candidate picker; auto-selects when there is a unique exact match. */
export function herbPicker(onSelect, onReset = () => {}, historical = () => false, getUrlParams = () => ({})) {
  const scope = readScope();
  let serial = 0;

  async function choose(herb, context, generation) {
    if (generation !== serial) return;
    pin(context);
    document.querySelectorAll('#herbs .herb').forEach((n) => {
      const active = n.dataset.herbId === herb.id;
      n.classList.toggle('selected', active);
      n.setAttribute('aria-pressed', String(active));
    });
    history.replaceState(null, '', contextUrl(location.pathname, { ...getUrlParams(), q: herb.id }));
    await onSelect(herb);
  }

  async function search(query) {
    const generation = ++serial;
    onReset();
    $('#herbs').replaceChildren(node('p', '正在查找药材…', 'panel-description'));
    const request = scope.begin();
    const out = await request(historical() ? '/api/search' : '/api/graph/herbs', { q: query, limit: 20 });
    if (historical()) {
      out.items = out.items.map((item) => ({ item }));
      out.read_context = {};
      out.release_id = '历史 SQLite 子集';
      const exact = out.items.filter(
        ({ item }) => item.id === query || item.name === query || item.latin_name?.toLowerCase() === query.toLowerCase()
      );
      out.resolution = out.items.length === 1 && exact.length === 1 ? 'unique_exact' : out.items.length > 1 ? 'ambiguous' : 'partial';
    }
    if (generation !== serial) return;
    pin(out.read_context);
    history.replaceState(null, '', contextUrl(location.pathname, { ...getUrlParams(), q: query }));
    $('#herbs').replaceChildren();

    if (!out.items.length) {
      $('#herbs').append(node('p', `未找到与“${query}”匹配的药材，可尝试中文名、拉丁名或编号。`, 'panel-description'));
      return;
    }

    if (out.resolution === 'ambiguous') {
      $('#herbs').append(node('p', `找到 ${out.items.length} 个相关药材，点选其中一项查看详情：`, 'panel-description'));
    } else if (out.items.length > 1) {
      $('#herbs').append(node('p', `共匹配 ${out.items.length} 项：`, 'panel-description'));
    }

    for (const row of out.items) {
      const h = row.item;
      const button = node('button', undefined, 'herb');
      button.type = 'button';
      button.dataset.herbId = h.id;
      button.setAttribute('aria-pressed', 'false');

      const titleRow = node('span', undefined, 'herb-item-head');
      titleRow.append(node('strong', h.name || h.id), node('em', h.id));
      button.append(titleRow);
      if (h.latin_name) button.append(node('small', h.latin_name));

      button.addEventListener('click', () => guarded(button, () => choose(h, out.read_context, generation)));
      $('#herbs').append(button);
    }

    if (out.resolution === 'unique_exact') {
      await choose(out.items[0].item, out.read_context, generation);
    }
  }

  $('#search-form').addEventListener('submit', (e) => {
    e.preventDefault();
    const q = $('#query').value.trim();
    if (q) guarded(e.submitter, () => search(q));
  });

  document.querySelectorAll('[data-graph-query]').forEach((b) => {
    b.addEventListener('click', () => {
      const q = b.dataset.graphQuery;
      $('#query').value = q;
      guarded(b, () => search(q));
    });
  });

  return {
    search,
    async initialize() {
      const q = new URLSearchParams(location.search).get('q')?.trim().slice(0, 120);
      if (q) {
        $('#query').value = q;
        await search(q);
      }
    }
  };
}
