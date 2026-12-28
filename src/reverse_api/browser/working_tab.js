(() => {
  // A frame and a label over the page, so that its user knows rae is at work there. The page's clicks and text do not change.
  const NAME = 'rae-is-working', IDLE = 30 * 60 * 1000;
  if (window.top !== window || document.contentType !== 'text/html') return;
  const host = document.createElement(NAME);
  host.setAttribute('aria-hidden', 'true');
  host.style.cssText = 'all:initial!important;position:fixed!important;inset:0!important;z-index:2147483647!important;pointer-events:none!important';
  const frame = document.createElement('div'), label = document.createElement('div'), dot = document.createElement('span');
  frame.style.cssText = 'position:absolute;inset:0;box-sizing:border-box;border:3px solid #e50d75';
  label.style.cssText = 'position:absolute;top:0;left:50%;transform:translateX(-50%);display:flex;align-items:center;gap:8px;padding:7px 14px;'
    + 'border-radius:0 0 8px 8px;background:#e50d75;color:#fff;font:600 13px/1.2 system-ui,sans-serif;white-space:nowrap';
  dot.style.cssText = 'width:8px;height:8px;border-radius:50%;background:#fff';
  if (dot.animate && !matchMedia('(prefers-reduced-motion: reduce)').matches)
    dot.animate([{ opacity: 1 }, { opacity: 0.25 }, { opacity: 1 }], { duration: 1600, iterations: Infinity });
  label.append(dot, 'rae is working in this tab');
  frame.append(label);
  host.attachShadow({ mode: 'closed' }).append(frame);
  const show = () => {
    const root = document.documentElement;
    if (root && !root.querySelector(`:scope > ${NAME}`)) root.append(host);
  };
  let again = [];
  const start = () => {
    show();
    // A page that builds itself again in the browser takes away what it does not know.
    again = [500, 1500, 4000].map((wait) => setTimeout(show, wait));
    setTimeout(() => host.remove(), IDLE);
  };
  document.addEventListener('rae-leaves', () => {
    document.removeEventListener('DOMContentLoaded', start);
    again.forEach(clearTimeout);
    host.remove();
  }, { once: true });
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
  else start();
})()
