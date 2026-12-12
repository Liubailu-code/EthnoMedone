/**
 * Progressive UI enhancement layer for EthnoMedOne.
 * Zero external dependencies, CSP-compliant, respects prefers-reduced-motion.
 */
const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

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
