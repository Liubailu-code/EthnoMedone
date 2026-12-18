/**
 * Progressive UI enhancement layer for EthnoMedOne.
 * Zero external dependencies, CSP-compliant, respects prefers-reduced-motion.
 */
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

function initNavigation() {
  const nav = document.querySelector('.site-nav');
  if (!nav) return;
  const strip = nav.parentElement;
  const previous = strip.querySelector('.previous');
  const next = strip.querySelector('.next');
  const update = () => {
    previous.disabled = nav.scrollLeft < 1;
    next.disabled = nav.scrollWidth - nav.clientWidth - nav.scrollLeft < 1;
  };
  const layout = () => {
    const fits = nav.scrollWidth <= strip.clientWidth + 1;
    previous.hidden = next.hidden = fits;
    const current = nav.querySelector('.active');
    if (!fits && current) {
      nav.scrollLeft = current.offsetLeft + (current.offsetWidth - nav.clientWidth) / 2;
    }
    update();
  };
  previous.addEventListener('click', () => nav.scrollBy({ left: -nav.clientWidth, behavior: reducedMotion ? 'instant' : 'smooth' }));
  next.addEventListener('click', () => nav.scrollBy({ left: nav.clientWidth, behavior: reducedMotion ? 'instant' : 'smooth' }));
  nav.addEventListener('scroll', update, { passive: true });
  new ResizeObserver(layout).observe(strip);
  document.fonts.ready.then(layout);
  layout();
}

function initTabs() {
  for (const list of document.querySelectorAll('[role="tablist"]')) {
    list.addEventListener('keydown', (event) => {
      const tabs = [...list.querySelectorAll('[role="tab"]:enabled:not([hidden])')];
      const index = tabs.indexOf(event.target);
      if (index < 0) return;
      const next = { Home: 0, End: tabs.length - 1, ArrowLeft: index - 1, ArrowRight: (index + 1) % tabs.length }[event.key];
      if (next === undefined) return;
      event.preventDefault();
      const tab = tabs.at(next);
      tab.focus();
      tab.click();
    });
  }
  if (document.body.dataset.defaultTab || document.body.dataset.defaultMode) {
    // Reconstruct every view from its pinned URL, including browser back / forward.
    window.addEventListener('popstate', () => location.reload());
  }
}

function initHeaderElevation() {
  const header = document.querySelector('.site-header');
  if (!header) return;
  const sync = () => {
    header.classList.toggle('is-scrolled', window.scrollY > 10);
  };
  sync();
  window.addEventListener('scroll', sync, { passive: true });
}

function initScrollReveal() {
  const targets = document.querySelectorAll('[data-reveal]');
  if (!targets.length || reducedMotion || !('IntersectionObserver' in window)) return;
  const observer = new IntersectionObserver(
    (entries) => {
      for (const entry of entries) {
        if (!entry.isIntersecting) continue;
        const el = entry.target;
        const delay = el.dataset.revealDelay;
        el.classList.add('animate__animated', 'animate__softReveal');
        if (delay) el.classList.add(`animate__delay-${delay}`);
        el.addEventListener(
          'animationend',
          () => {
            el.classList.remove('animate__animated', 'animate__softReveal');
            if (delay) el.classList.remove(`animate__delay-${delay}`);
          },
          { once: true }
        );
        observer.unobserve(el);
      }
    },
    { rootMargin: '0px 0px -24px 0px', threshold: 0.04 }
  );
  targets.forEach((el) => observer.observe(el));
}

function initDynamicTransitions() {
  if (reducedMotion || !('MutationObserver' in window)) return;
  const selectors = [
    '#compounds',
    '#herbs',
    '#comparison',
    '#reverse-result',
    '#evidence',
    '#local-graph',
    '#related',
    '#answer-content',
    '#evidence-content',
    '#trace-content',
    '#material-body'
  ];
  for (const selector of selectors) {
    const el = document.querySelector(selector);
    if (!el) continue;
    const observer = new MutationObserver((records) => {
      const hasAddedElements = records.some((r) =>
        Array.from(r.addedNodes).some((n) => n.nodeType === 1)
      );
      if (!hasAddedElements) return;
      el.classList.remove('animate__animated', 'animate__fadeIn', 'animate__faster');
      void el.offsetWidth;
      el.classList.add('animate__animated', 'animate__fadeIn', 'animate__faster');
    });
    observer.observe(el, { childList: true });
  }
}

function initStatCountAnimation() {
  const nodes = document.querySelectorAll('[data-count]');
  if (!nodes.length || reducedMotion || !('MutationObserver' in window)) return;
  const format = new Intl.NumberFormat('zh-CN');
  nodes.forEach((el) => {
    let animated = false;
    const observer = new MutationObserver(() => {
      if (animated) return;
      const raw = (el.textContent || '').replace(/,/g, '').trim();
      const target = Number(raw);
      if (!Number.isFinite(target) || target <= 0) return;
      animated = true;
      observer.disconnect();
      const start = performance.now();
      const duration = 640;
      const step = (now) => {
        const progress = Math.min(1, (now - start) / duration);
        const eased = 1 - Math.pow(1 - progress, 3);
        const current = Math.round(target * eased);
        el.textContent = format.format(current);
        if (progress < 1) requestAnimationFrame(step);
        else el.textContent = format.format(target);
      };
      requestAnimationFrame(step);
    });
    observer.observe(el, { childList: true, characterData: true, subtree: true });
  });
}

function init() {
  initNavigation();
  initTabs();
  initHeaderElevation();
  initScrollReveal();
  initDynamicTransitions();
  initStatCountAnimation();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', init, { once: true });
} else {
  init();
}
