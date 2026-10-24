/*
 * glimpse-ui.js — "The Rail": the presentation layer of the GLIMPSE extension.
 *
 * Everything the user sees is built here (the rail, the deck, the Reader
 * chrome, popovers, the command palette, toasts, the cursor-menu renderer) and
 * in glimpse-ui-drawers.js (the Anchors / Slices / Rod / Tabs / Jobs /
 * Settings / Help drawers). The plumbing — transport, request helpers, render
 * state, provenance, the six daemon requests — stays in glimpse-cache-client.js,
 * which MOUNTS this module with an `api` object (its request helpers and state
 * accessors) and binds its dock element variables to the Reader's elements, so
 * displaySliceInDock / adoptRenderScope / renderDockedList / the warning and
 * sync painters keep working unchanged. Design note: [ap:VX7YBY].
 *
 * Load order (manifest, MAIN world): hotkeys-shared → marked → katex →
 * marked-katex-init → glimpse-md-render → glimpse-ui → glimpse-ui-drawers →
 * glimpse-cache-client. This file publishes globalThis.GlimpseUI.
 */
(function installGlimpseUi(root) {
  'use strict';

  // ───────────────────────── icons (16px line icons) ─────────────────────────
  const ICON_PATHS = {
    reader: 'M2 4h6a3 3 0 0 1 3 3v13a2 2 0 0 0-2-2H2z M22 4h-6a3 3 0 0 0-3 3v13a2 2 0 0 1 2-2h7z',
    anchor: 'M12 22V8 M5 12H2a10 10 0 0 0 20 0h-3 M12 8a3 3 0 1 0 0-6 3 3 0 0 0 0 6',
    layers: 'M12 2 2 7l10 5 10-5-10-5z M2 12l10 5 10-5 M2 17l10 5 10-5',
    zap: 'M13 2 3 14h9l-1 8 10-12h-9l1-8z',
    tabs: 'M3 5h18v14H3z M3 9h18 M6.5 7h.01 M9.5 7h.01',
    activity: 'M22 12h-4l-3 9L9 3l-3 9H2',
    settings: 'M4 21v-7 M4 10V3 M12 21v-9 M12 8V3 M20 21v-5 M20 12V3 M1 14h6 M9 8h6 M17 16h6',
    help: 'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20z M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 3 M12 17h.01',
    chevron: 'm9 18 6-6-6-6',
    collapse: 'm13 17 5-5-5-5 M6 17l5-5-5-5',
    expand: 'm11 17-5-5 5-5 M18 17l-5-5 5-5',
    lock: 'M5 11h14v10H5z M8 11V7a4 4 0 0 1 8 0v4',
    unlock: 'M5 11h14v10H5z M8 11V7a4 4 0 0 1 7.6-1.7',
    refresh: 'M21 12a9 9 0 1 1-2.6-6.4 M21 3v6h-6',
    sync: 'm17 2 4 4-4 4 M3 11v-1a4 4 0 0 1 4-4h14 M7 22l-4-4 4-4 M21 13v1a4 4 0 0 1-4 4H3',
    eye: 'M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12z M12 15a3 3 0 1 0 0-6 3 3 0 0 0 0 6',
    copy: 'M8 8h12v12H8z M16 8V4H4v12h4',
    tag: 'M20.6 13.4 13.4 20.6a2 2 0 0 1-2.8 0L2 12V2h10l8.6 8.6a2 2 0 0 1 0 2.8z M7 7h.01',
    x: 'M18 6 6 18 M6 6l12 12',
    more: 'M12 12h.01 M19 12h.01 M5 12h.01',
    search: 'M11 19a8 8 0 1 0 0-16 8 8 0 0 0 0 16z M21 21l-4.3-4.3',
    plus: 'M12 5v14 M5 12h14',
    star: 'm12 2 3.1 6.3 6.9 1-5 4.9 1.2 6.8L12 17.8 5.8 21l1.2-6.8-5-4.9 6.9-1z',
    play: 'm6 4 14 8-14 8z',
    pencil: 'M12 20h9 M16.5 3.5a2.1 2.1 0 1 1 3 3L7 19l-4 1 1-4z',
    trash: 'M3 6h18 M8 6V4h8v2 M19 6l-1 14H6L5 6 M10 11v6 M14 11v6',
    upload: 'M12 3v12 M8 7l4-4 4 4 M4 21h16',
    download: 'M12 21V9 M8 17l4 4 4-4 M4 3h16',
    command: 'm4 17 6-6-6-6 M12 19h8',
    columns: 'M3 3h18v18H3z M12 3v18',
    rows: 'M3 3h18v18H3z M3 12h18',
    left: 'M19 12H5 M12 19l-7-7 7-7',
    right: 'M5 12h14 M12 5l7 7-7 7',
    up: 'M12 19V5 M5 12l7-7 7 7',
    down: 'M12 5v14 M19 12l-7 7-7-7',
    check: 'm20 6-11 11-5-5',
    hash: 'M4 9h16 M4 15h16 M10 3 8 21 M16 3l-2 18',
    external: 'M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6 M15 3h6v6 M10 14 21 3',
    text: 'M4 7V4h16v3 M9 20h6 M12 4v16',
    filter: 'M22 3H2l8 9.5V19l4 2v-8.5z',
    clock: 'M12 22a10 10 0 1 0 0-20 10 10 0 0 0 0 20z M12 6v6l4 2',
    pin: 'M12 17v5 M5 17h14l-2-7H7z M9 3h6l-1 7h-4z',
  };
  function icon(name, size) {
    const d = ICON_PATHS[name] || ICON_PATHS.more;
    const sw = (name === 'more') ? 3 : 1.7;
    const s = size || 16;
    return '<svg xmlns="http://www.w3.org/2000/svg" width="' + s + '" height="' + s + '" viewBox="0 0 24 24" fill="none" '
      + 'stroke="currentColor" stroke-width="' + sw + '" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
      + '<path d="' + d + '"/></svg>';
  }

  // ───────────────────────── tiny DOM helpers ─────────────────────────
  function el(tag, cls, text) {
    const e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text != null) e.textContent = text;
    return e;
  }
  function iconBtn(name, title, onClick, cls) {
    const b = el('button', 'nx-iconbtn' + (cls ? ' ' + cls : ''));
    b.type = 'button';
    b.innerHTML = icon(name);
    if (title) b.title = title;
    if (onClick) b.addEventListener('click', (ev) => { ev.stopPropagation(); onClick(ev); });
    return b;
  }
  function btn(label, title, onClick, cls, iconName) {
    const b = el('button', 'nx-btn' + (cls ? ' ' + cls : ''));
    b.type = 'button';
    if (iconName) b.innerHTML = icon(iconName, 14) + '<span></span>';
    const span = iconName ? b.querySelector('span') : b;
    span.textContent = label;
    if (title) b.title = title;
    if (onClick) b.addEventListener('click', (ev) => { ev.stopPropagation(); onClick(ev); });
    return b;
  }
  function seg(options, value, onPick) {
    const wrap = el('span', 'nx-seg');
    options.forEach((o) => {
      const b = el('button', (o.value === value) ? 'is-on' : '', o.label);
      b.type = 'button';
      if (o.title) b.title = o.title;
      if (o.disabled) b.disabled = true;
      b.addEventListener('click', (ev) => { ev.stopPropagation(); onPick(o.value); });
      wrap.appendChild(b);
    });
    return wrap;
  }
  function clamp(n, lo, hi) { return Math.max(lo, Math.min(hi, n)); }
  function copyText(text, done) {
    const cb = (ok) => { try { if (done) done(!!ok); } catch (e) { /* ignore */ } };
    try {
      if (navigator.clipboard && navigator.clipboard.writeText) {
        navigator.clipboard.writeText(text).then(() => cb(true), () => S.api.fallbackCopy(text, cb));
      } else {
        S.api.fallbackCopy(text, cb);
      }
    } catch (e) { S.api.fallbackCopy(text, cb); }
  }

  // ───────────────────────── module state ─────────────────────────
  const S = {
    api: null,
    els: {},
    mounted: false,
    drawerId: null,
    drawers: new Map(),       // id -> { def, container, built }
    theme: 'light',
    connected: false,
    jobs: 0,
    pop: null,                // the one open popover { el, close }
    lastState: null,
    viewPopRefresh: null,
    activity: [],
  };

  // ───────────────────────── theme ─────────────────────────
  function luminanceOf(color) {
    const m = String(color || '').match(/rgba?\(\s*(\d+)[,\s]+(\d+)[,\s]+(\d+)(?:[,\s/]+([\d.]+))?/i);
    if (!m) return null;
    if (m[4] !== undefined && Number(m[4]) === 0) return null;
    const [r, g, b] = [Number(m[1]), Number(m[2]), Number(m[3])];
    return (0.2126 * r + 0.7152 * g + 0.0722 * b) / 255;
  }
  function detectTheme() {
    let pref = 'auto';
    try { pref = String((S.api && S.api.settings().glimpse_ui_theme) || 'auto'); } catch (e) { /* ignore */ }
    if (pref === 'light' || pref === 'dark') return pref;
    let lum = null;
    try {
      lum = luminanceOf(getComputedStyle(document.body).backgroundColor);
      if (lum == null) lum = luminanceOf(getComputedStyle(document.documentElement).backgroundColor);
    } catch (e) { lum = null; }
    if (lum != null) return lum < 0.5 ? 'dark' : 'light';
    try { if (window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)').matches) return 'dark'; } catch (e) { /* ignore */ }
    return 'light';
  }
  function applyTheme() {
    S.theme = detectTheme();
    if (S.els.deck) S.els.deck.setAttribute('data-theme', S.theme);
    document.querySelectorAll('.nx-float, .nx-pop').forEach((n) => n.setAttribute('data-theme', S.theme));
  }
  function watchTheme() {
    try {
      const mo = new MutationObserver(() => applyTheme());
      mo.observe(document.documentElement, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
      if (document.body) mo.observe(document.body, { attributes: true, attributeFilter: ['class', 'style', 'data-theme'] });
    } catch (e) { /* ignore */ }
    try {
      const mq = window.matchMedia && window.matchMedia('(prefers-color-scheme: dark)');
      if (mq && mq.addEventListener) mq.addEventListener('change', () => applyTheme());
    } catch (e) { /* ignore */ }
    setTimeout(applyTheme, 1500);  // Workflowy paints its theme a beat after load
  }

  // ───────────────────────── popovers ─────────────────────────
  function closePop() {
    if (!S.pop) return;
    const p = S.pop; S.pop = null;
    try { document.removeEventListener('mousedown', p.onDown, true); } catch (e) { /* ignore */ }
    try { document.removeEventListener('keydown', p.onKey, true); } catch (e) { /* ignore */ }
    try { p.el.remove(); } catch (e) { /* ignore */ }
    S.viewPopRefresh = null;
    try { if (typeof p.onClose === 'function') p.onClose(); } catch (e) { /* ignore */ }
  }
  function openPop(anchorEl, build, opts) {
    const o = opts || {};
    if (S.pop && S.pop.anchor === anchorEl) { closePop(); return null; }
    closePop();
    const pop = el('div', 'nx-pop');
    pop.setAttribute('data-theme', S.theme);
    if (o.width) pop.style.width = o.width + 'px';
    pop.addEventListener('mousedown', (ev) => ev.stopPropagation());
    pop.addEventListener('click', (ev) => ev.stopPropagation());
    build(pop);
    (S.els.deck || document.body).appendChild(pop);
    placePop(pop, anchorEl, o);
    const onDown = (ev) => {
      if (pop.contains(ev.target) || (anchorEl && anchorEl.contains(ev.target))) return;
      closePop();
    };
    const onKey = (ev) => { if (ev.key === 'Escape') { ev.preventDefault(); ev.stopPropagation(); closePop(); } };
    document.addEventListener('mousedown', onDown, true);
    document.addEventListener('keydown', onKey, true);
    S.pop = { el: pop, anchor: anchorEl, onDown, onKey, close: closePop, onClose: o.onClose };
    if (o.focus) { try { const f = pop.querySelector(o.focus); if (f) f.focus(); } catch (e) { /* ignore */ } }
    return pop;
  }
  function placePop(pop, anchorEl, o) {
    const vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
    const w = pop.offsetWidth, h = pop.offsetHeight;
    let left = 100, top = 100;
    if (anchorEl && anchorEl.getBoundingClientRect) {
      const r = anchorEl.getBoundingClientRect();
      if (o && o.align === 'left') left = r.left; else left = r.right - w;
      top = r.bottom + 6;
      if (top + h > vh - 8) top = Math.max(8, r.top - h - 6);
    }
    pop.style.left = clamp(left, 8, Math.max(8, vw - w - 8)) + 'px';
    pop.style.top = clamp(top, 8, Math.max(8, vh - h - 8)) + 'px';
  }
  // A menu popover: items = [{label, detail, icon, kbd, on, disabled, sep}]
  function openMenu(anchorEl, items, opts) {
    return openPop(anchorEl, (pop) => {
      if (opts && opts.title) pop.appendChild(el('div', 'nx-pop-title', opts.title));
      items.forEach((it) => {
        if (it.sep) { pop.appendChild(el('div', 'nx-menu-sep')); return; }
        const b = el('button', 'nx-menu-item' + (it.on ? ' is-on' : ''));
        b.type = 'button';
        if (it.icon) b.innerHTML = icon(it.icon, 15);
        const lab = el('span', '', it.label);
        if (it.detail) lab.appendChild(el('span', 'nx-menu-detail', it.detail));
        b.appendChild(lab);
        if (it.kbd) b.appendChild(el('kbd', 'nx-kbd', it.kbd));
        if (it.checked != null) { const c = el('span', 'nx-mono', it.checked ? '✓' : ''); c.style.marginLeft = 'auto'; b.appendChild(c); }
        if (it.disabled) b.disabled = true;
        b.addEventListener('click', (ev) => { ev.stopPropagation(); closePop(); try { it.run(ev); } catch (e) { console.warn('[GlimpseUI] menu item failed:', e); } });
        pop.appendChild(b);
      });
    }, opts);
  }

  // ───────────────────────── toasts ─────────────────────────
  function toast(message, ms, kind) {
    const host = S.els.toasts;
    if (!host) return;
    const t = el('div', 'nx-toast' + (kind === 'warn' || /^[⚠⛔]/.test(String(message || '')) ? ' is-warn' : ''), String(message || ''));
    const kill = () => { try { t.remove(); } catch (e) { /* ignore */ } };
    t.addEventListener('click', kill);
    host.appendChild(t);
    while (host.children.length > 3) host.removeChild(host.firstChild);
    setTimeout(kill, (Number.isFinite(ms) && ms > 0) ? ms : 3000);
  }

  // ───────────────────────── activity log ─────────────────────────
  function logActivity(text) {
    const t = String(text || '').trim();
    if (!t) return;
    const last = S.activity[0];
    if (last && last.text === t) return;
    S.activity.unshift({ text: t, at: new Date() });
    if (S.activity.length > 200) S.activity.length = 200;
    renderActivity();
  }
  function renderActivity() {
    const host = S.els.activity;
    if (!host) return;
    host.innerHTML = '';
    if (!S.activity.length) { host.appendChild(el('div', 'nx-empty', 'Nothing yet. Path lookups, cache refreshes and job acknowledgements land here.')); return; }
    S.activity.forEach((a) => {
      const row = el('div', 'nx-activity-item');
      const time = el('span', 'nx-activity-time', a.at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit', second: '2-digit' }));
      row.appendChild(time);
      row.appendChild(document.createTextNode(a.text));
      row.title = 'Click to copy';
      row.addEventListener('click', () => copyText(a.text, (ok) => toast(ok ? 'Copied.' : 'Copy failed.', 1500)));
      host.appendChild(row);
    });
  }

  // ───────────────────────── layout ─────────────────────────
  function sideNow() {
    let s = 'right';
    try { s = String(S.api.settings().md_preview_dock_position || 'right').toLowerCase(); } catch (e) { /* ignore */ }
    return ['right', 'left', 'top', 'bottom'].includes(s) ? s : 'right';
  }
  function applyLayout() {
    const d = S.els.deck, body = S.els.body;
    if (!d || !body) return;
    const side = sideNow();
    d.setAttribute('data-side', side);
    const top = S.api.dockTopOffset();
    d.style.top = ''; d.style.bottom = ''; d.style.height = ''; body.style.width = ''; body.style.height = '';
    if (side === 'right' || side === 'left') {
      d.style.top = Math.round(top) + 'px'; d.style.bottom = '0';
      body.style.width = Math.round(S.api.dockWidth()) + 'px';
    } else if (side === 'top') {
      d.style.top = Math.round(top) + 'px'; d.style.height = Math.round(S.api.dockHeight()) + 'px';
    } else {
      d.style.bottom = '0'; d.style.height = Math.round(S.api.dockHeight()) + 'px';
    }
    // Drawer overlays the Reader when the body is too narrow for both.
    const drawerOpen = !!S.drawerId;
    const bw = body.clientWidth || S.api.dockWidth();
    body.setAttribute('data-overlay', (drawerOpen && bw < 640) ? '1' : '0');
    // Outline orientation: a wide Reader puts the outline beside the document.
    let pref = 'auto';
    try { pref = String(S.api.settings().glimpse_ui_outline || 'auto'); } catch (e) { /* ignore */ }
    const readerW = S.els.reader ? S.els.reader.clientWidth : bw;
    const orient = (pref === 'side' || pref === 'top') ? pref : (readerW >= 720 ? 'side' : 'top');
    S.els.split.setAttribute('data-outline', orient);
    try { S.api.applyListFraction(); } catch (e) { /* ignore */ }
  }
  function initResize() {
    const h = S.els.resize;
    let dragging = false, startX = 0, startY = 0, startW = 0, startH = 0;
    const onMove = (e) => {
      if (!dragging) return;
      const side = sideNow();
      const vw = window.innerWidth || 1200, vh = window.innerHeight || 800;
      if (side === 'right' || side === 'left') {
        const dx = (side === 'right') ? (startX - e.clientX) : (e.clientX - startX);
        S.api.persistSetting('md_preview_dock_width_px', clamp(Math.round(startW + dx), 320, vw - 60));
      } else {
        const dy = (side === 'top') ? (e.clientY - startY) : (startY - e.clientY);
        S.api.persistSetting('md_preview_dock_height_px', clamp(Math.round(startH + dy), 200, vh - 60));
      }
      applyLayout();
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false; h.classList.remove('is-dragging');
      document.removeEventListener('mousemove', onMove, true);
      document.removeEventListener('mouseup', onUp, true);
      document.body.style.userSelect = '';
    };
    h.addEventListener('mousedown', (e) => {
      e.preventDefault(); e.stopPropagation();
      dragging = true; h.classList.add('is-dragging');
      startX = e.clientX; startY = e.clientY;
      startW = S.api.dockWidth(); startH = S.api.dockHeight();
      document.body.style.userSelect = 'none';
      document.addEventListener('mousemove', onMove, true);
      document.addEventListener('mouseup', onUp, true);
    });
  }
  function initSplitter() {
    const sp = S.els.splitter;
    let dragging = false;
    const onMove = (e) => {
      if (!dragging) return;
      const split = S.els.split, outline = S.els.outline;
      const horizontal = split.getAttribute('data-outline') === 'side';
      const r = outline.getBoundingClientRect();
      const total = horizontal ? split.clientWidth : split.clientHeight;
      if (!total) return;
      const pos = horizontal ? (e.clientX - r.left) : (e.clientY - r.top);
      const minFrac = Math.min(0.88, (horizontal ? 120 : 28) / total);
      const frac = clamp(pos / total, minFrac, 0.88);
      S.api.persistSetting('md_preview_dock_list_fraction', frac);
      try { S.api.applyListFraction(); } catch (err) { /* ignore */ }
    };
    const onUp = () => {
      if (!dragging) return;
      dragging = false; sp.classList.remove('is-dragging');
      document.removeEventListener('mousemove', onMove, true);
      document.removeEventListener('mouseup', onUp, true);
      document.body.style.userSelect = '';
    };
    sp.addEventListener('mousedown', (e) => {
      e.preventDefault(); e.stopPropagation();
      dragging = true; sp.classList.add('is-dragging');
      document.body.style.userSelect = 'none';
      document.addEventListener('mousemove', onMove, true);
      document.addEventListener('mouseup', onUp, true);
    });
  }

  // ───────────────────────── deck open/close + drawers ─────────────────────────
  function isOpen() { return !!(S.els.body && S.els.body.style.display !== 'none'); }
  let lastOpenState = null;
  function syncOpenState() {
    const open = isOpen();
    // The body's style attribute also changes when applyLayout sizes it; only a
    // real open/close transition may re-run layout (otherwise the observer loops).
    if (open === lastOpenState) return;
    lastOpenState = open;
    if (S.els.deck) S.els.deck.setAttribute('data-open', open ? '1' : '0');
    if (S.els.railReader) S.els.railReader.classList.toggle('is-active', open);
    if (!open) { closePop(); }
    applyLayout();
  }
  function registerDrawer(id, def) {
    S.drawers.set(id, { id, def, container: null, built: false });
    if (S.mounted) buildRail();
  }
  function openDrawer(id) {
    const d = S.drawers.get(id);
    if (!d) return;
    if (!isOpen()) { try { S.api.openReader(); } catch (e) { /* ignore */ } }
    closePop();
    S.drawerId = id;
    const dr = S.els.drawer;
    dr.setAttribute('data-open', '1');
    S.els.drawerTitle.textContent = d.def.title;
    S.els.drawerActions.innerHTML = '';
    S.els.drawerBody.innerHTML = '';
    if (!d.built) {
      d.container = el('div');
      try { d.def.build(d.container, publicApi); } catch (e) { console.warn('[GlimpseUI] drawer build failed:', id, e); }
      d.built = true;
    }
    S.els.drawerBody.appendChild(d.container);
    try { if (d.def.headActions) d.def.headActions(S.els.drawerActions, publicApi); } catch (e) { /* ignore */ }
    try { if (d.def.onOpen) d.def.onOpen(publicApi); } catch (e) { console.warn('[GlimpseUI] drawer open failed:', id, e); }
    S.drawers.forEach((x) => { if (x.railBtn) x.railBtn.classList.toggle('is-active', x.id === id); });
    applyLayout();
  }
  function closeDrawer() {
    const prev = S.drawerId ? S.drawers.get(S.drawerId) : null;
    S.drawerId = null;
    if (S.els.drawer) S.els.drawer.setAttribute('data-open', '0');
    S.drawers.forEach((x) => { if (x.railBtn) x.railBtn.classList.remove('is-active'); });
    try { if (prev && prev.def.onClose) prev.def.onClose(publicApi); } catch (e) { /* ignore */ }
    applyLayout();
  }
  function toggleDrawer(id) { if (S.drawerId === id && isOpen()) closeDrawer(); else openDrawer(id); }
  function refreshDrawer(id) {
    const d = S.drawers.get(id);
    if (!d || !d.built) return;
    try { if (d.def.refresh) d.def.refresh(publicApi); } catch (e) { /* ignore */ }
  }

  // ───────────────────────── rail ─────────────────────────
  function buildRail() {
    const rail = S.els.rail;
    if (!rail) return;
    rail.innerHTML = '';
    const top = el('div', 'nx-rail-top');
    const dot = el('span', 'nx-dot' + (S.connected ? ' is-on' : ''));
    dot.title = S.connected ? 'Connected to the NEXUS broker' : 'Not connected (the service worker may be waking)';
    S.els.dot = dot;
    top.appendChild(dot);
    const readerBtn = el('button', 'nx-rail-btn');
    readerBtn.type = 'button'; readerBtn.innerHTML = icon('reader');
    readerBtn.title = 'Reader — the rendered document (click a Workflowy node to show it here)';
    readerBtn.addEventListener('click', () => { if (isOpen() && !S.drawerId) S.api.closeReader(); else if (isOpen()) closeDrawer(); else S.api.openReader(); });
    S.els.railReader = readerBtn;
    top.appendChild(readerBtn);
    rail.appendChild(top);

    const mid = el('div', 'nx-rail-mid');
    const ordered = Array.from(S.drawers.values()).sort((a, b) => (a.def.order || 0) - (b.def.order || 0));
    ordered.filter((d) => !d.def.bottom).forEach((d) => mid.appendChild(railButtonFor(d)));
    rail.appendChild(mid);

    const bottom = el('div', 'nx-rail-bottom');
    ordered.filter((d) => d.def.bottom).forEach((d) => bottom.appendChild(railButtonFor(d)));
    const pal = el('button', 'nx-rail-btn'); pal.type = 'button'; pal.innerHTML = icon('command');
    pal.title = 'Command palette (' + hotkeyLabel('command_palette') + ')';
    pal.addEventListener('click', () => openPalette());
    bottom.appendChild(pal);
    const col = el('button', 'nx-rail-btn'); col.type = 'button'; col.innerHTML = icon(sideNow() === 'left' ? 'expand' : 'collapse');
    col.title = isOpen() ? 'Close the deck (' + hotkeyLabel('toggle_deck') + ')' : 'Open the deck (' + hotkeyLabel('toggle_deck') + ')';
    col.addEventListener('click', () => toggleDeck());
    bottom.appendChild(col);
    rail.appendChild(bottom);
    S.drawers.forEach((d) => { if (d.railBtn) d.railBtn.classList.toggle('is-active', d.id === S.drawerId); });
    syncOpenState();
  }
  function railButtonFor(d) {
    const b = el('button', 'nx-rail-btn');
    b.type = 'button';
    b.innerHTML = icon(d.def.icon || 'more');
    b.title = d.def.title + (d.def.hint ? ' — ' + d.def.hint : '');
    b.addEventListener('click', () => toggleDrawer(d.id));
    if (d.id === 'jobs') {
      const badge = el('span', 'nx-rail-badge' + (S.jobs ? ' is-on' : ''), S.jobs ? String(S.jobs) : '');
      S.els.jobsBadge = badge;
      b.appendChild(badge);
    }
    d.railBtn = b;
    return b;
  }
  function toggleDeck() { if (isOpen()) S.api.closeReader(); else S.api.openReader(); }
  function hotkeyLabel(action) {
    try { const h = S.api.hotkeys(); return (h && h[action]) || ''; } catch (e) { return ''; }
  }

  // ───────────────────────── Reader ─────────────────────────
  function buildReader() {
    const reader = el('div', 'nx-reader');
    const head = el('div', 'nx-reader-head');
    const crumb = el('div', 'nx-crumb');
    const title = el('div', 'nx-crumb-title', 'Reader');
    const meta = el('div', 'nx-crumb-meta');
    crumb.appendChild(title); crumb.appendChild(meta);
    head.appendChild(crumb);
    const actions = el('div', 'nx-actions');
    const freezeBtn = iconBtn('unlock', 'Freeze', () => S.api.toggleFreeze());
    const refreshBtn = iconBtn('refresh', 'Refresh', () => S.api.refresh());
    const syncBtn = iconBtn('sync', 'Sync the live Workflowy pane to the applied slice', () => S.api.syncView());
    syncBtn.style.display = 'none';
    const viewBtn = iconBtn('eye', 'View: sort, headings, since, layout, theme', () => openViewPop(viewBtn));
    const copyBtn = iconBtn('copy', 'Copy…', () => openCopyMenu(copyBtn));
    const tagsBtn = iconBtn('tag', 'Batch-edit tags on the selected rows', () => S.api.openTags());
    const closeBtn = iconBtn('x', 'Close the deck (the document is kept; ' + hotkeyLabel('markdown_preview_close') + ' clears it)', () => S.api.closeReader());
    [freezeBtn, refreshBtn, syncBtn, viewBtn, copyBtn, tagsBtn, closeBtn].forEach((b) => actions.appendChild(b));
    head.appendChild(actions);
    reader.appendChild(head);

    const warn = el('div', 'nx-notice nx-notice-warn'); warn.style.display = 'none';
    const sync = el('div', 'nx-notice nx-notice-sync'); sync.style.display = 'none';
    const freezeNote = el('div', 'nx-notice nx-notice-freeze'); freezeNote.style.display = 'none';
    reader.appendChild(warn); reader.appendChild(sync); reader.appendChild(freezeNote);

    const split = el('div', 'nx-split'); split.setAttribute('data-outline', 'top');
    const outline = el('div', 'nx-outline glimpse-md-row-list'); outline.tabIndex = 0;
    outline.addEventListener('keydown', (evt) => {
      const st = S.lastState || {};
      if (evt.key === 'ArrowDown') { evt.preventDefault(); S.api.selectRow((st.selectedIndex || 0) + 1); }
      else if (evt.key === 'ArrowUp') { evt.preventDefault(); S.api.selectRow((st.selectedIndex || 0) - 1); }
    });
    const splitter = el('div', 'nx-splitter');
    const doc = el('div', 'nx-doc');
    const tools = el('div', 'nx-doc-tools');
    const viewSeg = el('span', 'nx-seg');
    const segRendered = el('button', 'is-on', 'Rendered'); segRendered.type = 'button';
    const segSource = el('button', '', 'Source'); segSource.type = 'button';
    segRendered.title = 'Rendered Markdown (marked + KaTeX)'; segSource.title = 'The identical composed text as plain source (find works here)';
    segRendered.addEventListener('click', () => S.api.setSourceView('rendered'));
    segSource.addEventListener('click', () => S.api.setSourceView('source'));
    viewSeg.appendChild(segRendered); viewSeg.appendChild(segSource);
    tools.appendChild(viewSeg);
    const find = el('input', 'nx-input nx-find'); find.type = 'text';
    find.placeholder = 'find in text — terms, "phrases", * globs (Ctrl+F)';
    find.title = 'Highlights every match in place in Source view and raw-text renders. Enter = next, Shift+Enter = previous, Esc = clear.';
    let findTimer = null;
    find.addEventListener('input', () => { if (findTimer) clearTimeout(findTimer); findTimer = setTimeout(() => S.api.applyFind(find.value), 150); });
    find.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); if (findTimer) { clearTimeout(findTimer); findTimer = null; } S.api.applyFind(find.value, { nav: e.shiftKey ? -1 : 1 }); }
      else if (e.key === 'Escape') { find.value = ''; S.api.applyFind(''); }
    });
    const prev = iconBtn('up', 'Previous match (Shift+Enter)', () => S.api.navigateFind(-1));
    const next = iconBtn('down', 'Next match (Enter)', () => S.api.navigateFind(1));
    const count = el('span', 'nx-find-count', '');
    tools.appendChild(find); tools.appendChild(prev); tools.appendChild(next); tools.appendChild(count);
    const render = el('div', 'nx-render glimpse-md-render');
    render.id = 'glimpse-md-dock-render';
    doc.appendChild(tools); doc.appendChild(render);
    split.appendChild(outline); split.appendChild(splitter); split.appendChild(doc);
    reader.appendChild(split);
    const foot = el('div', 'nx-reader-foot', '');
    reader.appendChild(foot);
    reader.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && !e.altKey && String(e.key).toLowerCase() === 'f') {
        e.preventDefault(); e.stopPropagation();
        if (S.lastState && S.lastState.sourceViewMode !== 'source' && S.lastState.contentFormat !== 'raw_text') S.api.setSourceView('source');
        find.focus(); find.select();
      }
    }, true);
    Object.assign(S.els, {
      reader, crumbTitle: title, crumbMeta: meta, freezeBtn, refreshBtn, syncBtn, viewBtn, copyBtn, tagsBtn, closeBtn,
      warn, sync, freezeNote, split, outline, splitter, doc, render, foot, find, findPrev: prev, findNext: next, findCount: count,
      segRendered, segSource,
    });
    // The sync banner is painted by the client; mirror its visibility onto the header button.
    try {
      new MutationObserver(() => { syncBtn.style.display = (sync.style.display !== 'none') ? '' : 'none'; })
        .observe(sync, { attributes: true, attributeFilter: ['style'] });
    } catch (e) { /* ignore */ }
    return reader;
  }

  function composeStatus(st) {
    const fmt = S.api.fmt;
    const rs = (st.source === 'slice' && st.renderScope && typeof st.renderScope === 'object') ? st.renderScope : null;
    let title = 'Reader';
    let kindChip = { cls: 'is-live', text: 'LIVE' };
    const bits = [];
    if (st.source === 'slice') {
      const k = rs ? rs.kind : null;
      const gname = (rs && rs.group_name) ? fmt.sliceGroupDisplayName(rs.group_name) : null;
      const gid = rs ? rs.group_id : null;
      const rootU = rs ? rs.root_uuid : null;
      const rt = rootU ? String(rootU).slice(0, 8) : '?';
      let src;
      if (k === 'lightning_rod') {
        const sel = rs ? String(rs.selection_kind || '') : '';
        const selO = (rs && rs.selection && typeof rs.selection === 'object') ? rs.selection : null;
        if (sel === 'gather') { title = '⚡ Gathered tags under ' + rt; src = '⚡ gathered tags under ' + rt; }
        else if (sel === 'tags') { const tg = (selO && Array.isArray(selO.tags)) ? selO.tags.join(', ') : ''; title = '⚡ Tags [' + tg + '] under ' + rt; src = '⚡ tag filter [' + tg + '] under ' + rt; }
        else if (sel === 'symbols') {
          const n = (selO && Array.isArray(selO.symbols)) ? selO.symbols.length : 0;
          const roots = (selO && Array.isArray(selO.root_uuids)) ? selO.root_uuids : (rootU ? [rootU] : []);
          title = '⚡ ' + n + ' symbol' + (n === 1 ? '' : 's') + ' under ' + roots.length + ' root' + (roots.length === 1 ? '' : 's'); src = title.replace('⚡ ', '⚡ ');
        } else { const q = (selO && typeof selO.query === 'string') ? selO.query : ''; title = '⚡ Search “' + q + '” under ' + rt; src = '⚡ search “' + q + '” under ' + rt; }
      } else if (k === 'raw_root' || (!k && !gid && rootU)) {
        title = (st.rootName ? st.rootName : ('Dock ' + rt));
        src = 'raw dump of ' + rt;
      } else {
        const nm = gname ? String(gname) : (gid ? ('id ' + String(gid).slice(0, 8)) : '(group)');
        title = 'Slice · ' + nm + ((k === 'slice_override' && rootU) ? (' @ ' + rt) : '');
        src = 'applied slice “' + nm + '”' + ((k === 'slice_override' && rootU) ? (' @ ' + rt) : '');
      }
      bits.push('source: ' + src);
      if (!(rs && rs.kind === 'lightning_rod')) bits.push('render may differ slightly from the live Workflowy GUI (by design)');
      kindChip = { cls: 'is-slice', text: 'SLICE' };
    } else {
      title = st.rootName ? st.rootName : (st.rows && st.rows.length ? 'Live view' : 'Reader');
      bits.push('source: live DOM');
      kindChip = st.frozen ? { cls: 'is-frozen', text: 'FROZEN' } : { cls: 'is-live', text: 'LIVE' };
    }
    const sb = rs ? (rs.sort_by || 'none') : st.sortBy;
    const sdir = rs ? (rs.sort_direction || 'asc') : st.sortDir;
    bits.push('sort: ' + (sb === 'none' || !sb ? 'none' : (sb + ' ' + sdir)));
    const headingsOn = rs ? !!rs.headings_only : !!st.headingsOnly;
    if (headingsOn) bits.push('headings-only');
    const sinceRaw = rs ? (rs.since || null) : st.since;
    const tok = fmt.sinceToDisplayToken(sinceRaw);
    if (tok) {
      const isObj = sinceRaw && typeof sinceRaw === 'object';
      const shape = isObj ? (sinceRaw.form === 'window' ? 'ok-window' : (sinceRaw.form === 'curated' ? 'ok-curated' : 'ok-count')) : fmt.sinceShapeState(tok);
      let m;
      if (shape === 'ok-count') m = 'item count'; else if (shape === 'bad') m = 'bad token';
      else if (shape === 'ok-curated') m = (st.source === 'slice') ? 'curation cursor' : 'needs a slice'; else m = 'time window';
      bits.push('since: ' + tok + ' (' + m + ')');
    }
    if (st.frozen && st.source !== 'slice') bits.push('frozen');
    return { title, kindChip, footer: bits.join('  ·  '), sortLabel: (sb && sb !== 'none') ? (sb + ' ' + (sdir === 'desc' ? '▼' : '▲')) : '', headingsOn, sinceTok: tok };
  }

  function updateReader(st) {
    if (!S.els.reader || !st) return;
    S.lastState = st;
    const c = composeStatus(st);
    S.els.crumbTitle.textContent = c.title;
    S.els.crumbTitle.title = c.title;
    const meta = S.els.crumbMeta;
    meta.innerHTML = '';
    const kind = el('span', 'nx-chip ' + c.kindChip.cls, c.kindChip.text);
    kind.title = (c.kindChip.text === 'SLICE') ? 'A complete, cache-sourced document. Workflowy clicks do not disturb it; Unfreeze exits to the live view.'
      : (c.kindChip.text === 'FROZEN' ? 'Browsing a captured snapshot; the live tree may change underneath.' : 'Mirrors the live Workflowy view; click a node to re-root.');
    meta.appendChild(kind);
    if (st.sizeLabel) meta.appendChild(el('span', 'nx-chip is-quiet', st.sizeLabel));
    if (typeof st.leafCount === 'number' && st.leafCount >= 0) {
      const lc = el('span', 'nx-chip is-quiet', 'bottom ' + st.leafCount);
      lc.title = 'Leaves from the selected row to the end of this view: the value to pass as since="bottom N".';
      meta.appendChild(lc);
    }
    if (c.sortLabel) meta.appendChild(el('span', 'nx-chip is-quiet', c.sortLabel));
    if (c.headingsOn) meta.appendChild(el('span', 'nx-chip is-quiet', 'headings'));
    if (c.sinceTok) meta.appendChild(el('span', 'nx-chip is-quiet', 'since ' + c.sinceTok));
    if (st.copyIdMode) meta.appendChild(el('span', 'nx-chip is-quiet', 'copy id'));
    // actions
    const fb = S.els.freezeBtn;
    fb.innerHTML = icon(st.frozen ? 'lock' : 'unlock');
    fb.classList.toggle('is-on', !!st.frozen);
    fb.title = (st.source === 'slice')
      ? 'Frozen (slice). Click to unfreeze: exits slice mode back to the live view; the document stays on screen until your next click or Refresh.'
      : (st.frozen ? 'Frozen: browsing a snapshot. Click to unfreeze and resume live tracking.' : 'Freeze: stop tracking Workflowy and browse a captured snapshot (enables sort and since).');
    S.els.refreshBtn.disabled = !(st.rootUuid || st.source === 'slice');
    S.els.refreshBtn.title = (st.source === 'slice') ? 'Re-apply this slice from the current nodes cache' : 'Re-walk the visible Workflowy tree';
    S.els.tagsBtn.disabled = !st.canMutateTags;
    S.els.tagsBtn.title = st.canMutateTags ? 'Batch-edit tags on the selected rows' : 'Select rows (Ctrl-click, Shift-click) in a slice or a frozen view to batch-edit tags';
    // doc tools
    const isSrc = (st.sourceViewMode === 'source');
    S.els.segRendered.classList.toggle('is-on', !isSrc);
    S.els.segSource.classList.toggle('is-on', isSrc);
    const fs = st.find || {};
    S.els.find.disabled = !fs.active;
    S.els.findPrev.disabled = !fs.navOk; S.els.findNext.disabled = !fs.navOk;
    const fc = S.els.findCount;
    fc.className = 'nx-find-count';
    if (!fs.active) fc.textContent = '';
    else if (fs.error) { fc.textContent = '⚠ ' + fs.error; fc.classList.add('is-err'); }
    else if (!fs.hasRegex) fc.textContent = '';
    else if (fs.count === 0) fc.textContent = '0 matches';
    else { fc.textContent = (fs.current + 1) + '/' + fs.count; fc.classList.add('is-hit'); }
    S.els.foot.textContent = c.footer;
    if (S.viewPopRefresh) { try { S.viewPopRefresh(); } catch (e) { /* ignore */ } }
  }

  // ───────────────────────── View popover ─────────────────────────
  function openViewPop(anchor) {
    openPop(anchor, (pop) => {
      const paint = () => {
        pop.innerHTML = '';
        const st = S.lastState || S.api.state();
        pop.appendChild(el('div', 'nx-pop-title', 'View'));
        const allowed = !!st.sortSinceAllowed;
        const row1 = el('div', 'nx-pop-row');
        row1.appendChild(el('label', '', 'Sort'));
        row1.appendChild(seg([
          { value: 'none', label: 'Document' }, { value: 'created', label: 'Created' }, { value: 'modified', label: 'Modified' },
        ].map((o) => Object.assign(o, { disabled: !allowed })), st.sortBy || 'none', (v) => { S.api.setSort(v); paint(); }));
        const dir = iconBtn(st.sortDir === 'desc' ? 'down' : 'up', 'Toggle ascending (oldest first) / descending (newest first)', () => { S.api.toggleSortDir(); paint(); });
        dir.disabled = !allowed || (st.sortBy || 'none') === 'none';
        row1.appendChild(dir);
        pop.appendChild(row1);
        if (!allowed) pop.appendChild(el('div', 'nx-pop-hint', 'Sort and since need a frozen view or an applied slice.'));
        const row2 = el('div', 'nx-pop-row');
        row2.appendChild(el('label', '', 'Headings'));
        row2.appendChild(seg([{ value: false, label: 'With notes' }, { value: true, label: 'Headings only' }], !!st.headingsOnly, (v) => { if (v !== !!st.headingsOnly) S.api.toggleHeadings(); paint(); }));
        pop.appendChild(row2);
        const row3 = el('div', 'nx-pop-row');
        row3.appendChild(el('label', '', 'since'));
        const since = el('input', 'nx-input is-grow'); since.type = 'text';
        since.placeholder = '1w / last 10 / curated';
        since.value = st.sinceToken || '';
        since.disabled = !allowed;
        since.title = 'Recent-tail filter. Window: 1w · 3d · 12h · 90m (bare number = days). Count: last 10 / newest 10 / bottom 10. curated: everything since the last curation pass (applied slices only). Suffix: 1w@modified desc.';
        const hint = el('div', 'nx-pop-hint', '');
        const paintHint = () => {
          const shape = S.api.fmt.sinceShapeState(since.value);
          hint.className = 'nx-pop-hint';
          if (!allowed) { hint.textContent = 'freeze to use'; return; }
          if (shape === 'empty') hint.textContent = 'off';
          else if (shape === 'ok-count') { hint.textContent = '→ item count (last / newest / bottom N)'; hint.classList.add('is-ok'); }
          else if (shape === 'bad') { hint.textContent = '⚠ bad token'; hint.classList.add('is-warn'); }
          else if (shape === 'ok-curated') { if (st.source === 'slice') { hint.textContent = '→ curation cursor'; hint.classList.add('is-ok'); } else { hint.textContent = '⚠ curated needs a slice'; hint.classList.add('is-warn'); } }
          else { hint.textContent = '→ time window'; hint.classList.add('is-ok'); }
        };
        since.addEventListener('input', paintHint);
        const commit = () => {
          if (!allowed) return;
          const res = S.api.commitSince(since.value.trim());
          if (res && res.error) { hint.textContent = '⚠ ' + res.error; hint.className = 'nx-pop-hint is-warn'; }
        };
        since.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); commit(); since.blur(); } });
        since.addEventListener('blur', commit);
        row3.appendChild(since);
        pop.appendChild(row3); pop.appendChild(hint); paintHint();
        pop.appendChild(el('div', 'nx-menu-sep'));
        let outlinePref = 'auto'; try { outlinePref = String(S.api.settings().glimpse_ui_outline || 'auto'); } catch (e) { /* ignore */ }
        const row4 = el('div', 'nx-pop-row');
        row4.appendChild(el('label', '', 'Outline'));
        row4.appendChild(seg([{ value: 'auto', label: 'Auto' }, { value: 'side', label: 'Beside' }, { value: 'top', label: 'Above' }], outlinePref, (v) => { S.api.persistSetting('glimpse_ui_outline', v); applyLayout(); paint(); }));
        pop.appendChild(row4);
        const row5 = el('div', 'nx-pop-row');
        row5.appendChild(el('label', '', 'Dock side'));
        const sideWrap = el('span', 'nx-seg');
        const sideIcons = { left: 'left', top: 'up', bottom: 'down', right: 'right' };
        ['left', 'top', 'bottom', 'right'].forEach((s) => {
          const b = el('button', (sideNow() === s) ? 'is-on' : ''); b.type = 'button'; b.innerHTML = icon(sideIcons[s], 13); b.title = 'Dock ' + s;
          b.addEventListener('click', (ev) => { ev.stopPropagation(); S.api.persistSetting('md_preview_dock_position', s); applyLayout(); buildRail(); paint(); });
          sideWrap.appendChild(b);
        });
        row5.appendChild(sideWrap);
        pop.appendChild(row5);
        let themePref = 'auto'; try { themePref = String(S.api.settings().glimpse_ui_theme || 'auto'); } catch (e) { /* ignore */ }
        const row6 = el('div', 'nx-pop-row');
        row6.appendChild(el('label', '', 'Theme'));
        row6.appendChild(seg([{ value: 'auto', label: 'Follow Workflowy' }, { value: 'light', label: 'Light' }, { value: 'dark', label: 'Dark' }], themePref, (v) => { S.api.persistSetting('glimpse_ui_theme', v); applyTheme(); paint(); }));
        pop.appendChild(row6);
      };
      paint();
      S.viewPopRefresh = paint;
    }, { width: 340 });
  }

  function openCopyMenu(anchor) {
    const st = S.lastState || S.api.state();
    openMenu(anchor, [
      { label: 'Copy as Markdown', detail: 'The source of what is shown', icon: 'copy', run: () => S.api.copyMarkdown((ok) => toast(ok ? 'Copied Markdown.' : 'Copy failed.', 2000)) },
      { label: 'Select all and copy', icon: 'text', run: () => S.api.selectAllCopy() },
      { label: 'Copy focus spec for an agent', detail: 'render_spec JSON: scope + selected row', icon: 'command', disabled: st.source !== 'slice', run: () => S.api.copyFocus() },
      { label: 'Copy id: search string of the selected row', icon: 'hash', disabled: !(st.selectedUuid), run: () => S.api.copySelectedId() },
      { sep: true },
      { label: 'Copy id on every selection', detail: 'Toggle: selecting a row also copies id:<uuid>', icon: 'pin', checked: !!st.copyIdMode, run: () => S.api.toggleCopyId() },
    ], { title: 'Copy' });
  }

  // ───────────────────────── cursor menu renderer (Ctrl+F12 and pickers) ─────────────────────────
  function renderMenu(host, spec) {
    host.innerHTML = '';
    host.classList.add('nx-float');
    host.setAttribute('data-theme', S.theme);
    if (spec.title) host.appendChild(el('div', 'nx-menu-title', spec.title));
    if (spec.subtitle) { const s = el('div', 'nx-menu-sub', spec.subtitle); s.title = spec.subtitle; host.appendChild(s); }
    if (spec.pending) host.appendChild(el('div', 'nx-menu-pending', spec.pending));
    (spec.rows || []).forEach((r) => {
      const b = el('button', 'nx-menu-item' + (r.armed ? ' is-armed' : ''));
      b.type = 'button';
      if (r.disabled) b.disabled = true;
      const k = el('kbd', 'nx-kbd', r.key); k.style.marginLeft = '0';
      b.appendChild(k);
      const lab = el('span', '', r.label);
      if (r.detail) lab.appendChild(el('span', 'nx-menu-detail', r.detail));
      b.appendChild(lab);
      b.addEventListener('click', (ev) => { ev.stopPropagation(); try { r.onClick(ev); } catch (e) { /* ignore */ } });
      host.appendChild(b);
    });
    if (spec.extra) host.appendChild(spec.extra);
    if (spec.footer) host.appendChild(el('div', 'nx-menu-foot', spec.footer));
  }

  // ───────────────────────── command palette ─────────────────────────
  function allCommands() {
    const cmds = [];
    const hk = (a) => hotkeyLabel(a);
    cmds.push({ group: 'Deck', label: isOpen() ? 'Close the deck' : 'Open the deck', kbd: hk('toggle_deck'), run: () => toggleDeck() });
    S.drawers.forEach((d) => cmds.push({ group: 'Deck', label: 'Open ' + d.def.title, run: () => openDrawer(d.id) }));
    const st = S.lastState || (S.api ? S.api.state() : {});
    cmds.push({ group: 'Reader', label: st.frozen ? 'Unfreeze' : 'Freeze', run: () => S.api.toggleFreeze() });
    cmds.push({ group: 'Reader', label: 'Refresh', run: () => S.api.refresh() });
    cmds.push({ group: 'Reader', label: 'Sync the live Workflowy pane to the slice', run: () => S.api.syncView() });
    cmds.push({ group: 'Reader', label: 'Toggle Rendered / Source', run: () => S.api.setSourceView(st.sourceViewMode === 'source' ? 'rendered' : 'source') });
    cmds.push({ group: 'Reader', label: 'Toggle headings-only', run: () => S.api.toggleHeadings() });
    cmds.push({ group: 'Reader', label: 'Copy as Markdown', run: () => S.api.copyMarkdown((ok) => toast(ok ? 'Copied Markdown.' : 'Copy failed.', 2000)) });
    cmds.push({ group: 'Reader', label: 'Copy focus spec for an agent', run: () => S.api.copyFocus() });
    cmds.push({ group: 'Reader', label: 'Batch-edit tags on the selected rows', run: () => S.api.openTags() });
    cmds.push({ group: 'Reader', label: 'Clear the Reader and close', kbd: hk('markdown_preview_close'), run: () => S.api.clearReader() });
    cmds.push({ group: 'Appearance', label: 'Theme: follow Workflowy', run: () => { S.api.persistSetting('glimpse_ui_theme', 'auto'); applyTheme(); } });
    cmds.push({ group: 'Appearance', label: 'Theme: light', run: () => { S.api.persistSetting('glimpse_ui_theme', 'light'); applyTheme(); } });
    cmds.push({ group: 'Appearance', label: 'Theme: dark', run: () => { S.api.persistSetting('glimpse_ui_theme', 'dark'); applyTheme(); } });
    ['right', 'left', 'top', 'bottom'].forEach((s) => cmds.push({ group: 'Appearance', label: 'Dock ' + s, run: () => { S.api.persistSetting('md_preview_dock_position', s); applyLayout(); buildRail(); } }));
    cmds.push({ group: 'Tools', label: 'Resolve a UUID path…', run: () => openUuidPathPrompt() });
    S.drawers.forEach((d) => { try { if (d.def.commands) d.def.commands(publicApi).forEach((c) => cmds.push(Object.assign({ group: d.def.title }, c))); } catch (e) { /* ignore */ } });
    return cmds;
  }

  // ───────────────────────── UUID path tool ─────────────────────────
  // The old widget's paste-to-path box as a palette command: paste a UUID (or
  // any text carrying one: an F2/F3 copy, a Workflowy link), the daemon
  // resolves the node's ancestor path (resolve_uuid_path) and the result lands
  // in the Activity log (Jobs drawer), where one click copies it.
  let uuidPromptEl = null;
  function closeUuidPathPrompt() { if (uuidPromptEl) { try { uuidPromptEl.remove(); } catch (e) { /* ignore */ } uuidPromptEl = null; } }
  function openUuidPathPrompt() {
    closeUuidPathPrompt(); closePalette();
    const wrap = el('div', 'nx-palette-wrap');
    const box = el('div', 'nx-dialog nx-float');
    box.setAttribute('data-theme', S.theme);
    box.style.position = 'static'; box.style.transform = 'none'; box.style.width = '520px';
    const head = el('div', 'nx-dialog-head');
    head.appendChild(el('div', 'nx-dialog-title', 'Resolve a UUID path'));
    head.appendChild(iconBtn('x', 'Close (Esc)', () => closeUuidPathPrompt(), 'nx-dialog-close'));
    box.appendChild(head);
    box.appendChild(el('div', 'nx-dialog-hint', 'Paste a Workflowy node UUID, or any text that carries one (an F2/F3 copy, a Workflowy link). The daemon resolves the node’s path from the nodes cache; the result lands in the Activity log (Jobs drawer), where a click copies it.'));
    const input = el('input', 'nx-input'); input.type = 'text'; input.placeholder = 'xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx';
    input.style.width = '100%';
    const err = el('div', 'nx-dialog-err'); err.style.display = 'none';
    const go = () => {
      let uuid = null;
      try { uuid = S.api.extractUuid(input.value); } catch (e) { uuid = null; }
      if (!uuid) { err.textContent = 'No UUID found in that text.'; err.style.display = 'block'; return; }
      closeUuidPathPrompt();
      try { S.api.resolveUuidPath(uuid); } catch (e) { toast('⚠ Could not request the path: ' + (e && e.message ? e.message : String(e)), 5000, 'warn'); return; }
      openDrawer('jobs');
      toast('Resolving the path of ' + uuid.slice(0, 8) + '… (Activity log)', 2500);
    };
    const foot = el('div', 'nx-dialog-foot');
    foot.appendChild(el('span', 'nx-spacer'));
    foot.appendChild(btn('Cancel', '', () => closeUuidPathPrompt(), 'is-ghost'));
    foot.appendChild(btn('Resolve', 'Ask the daemon for this node’s path (Enter)', () => go(), 'is-primary', 'search'));
    box.appendChild(input); box.appendChild(err); box.appendChild(foot);
    wrap.appendChild(box);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); go(); } else if (e.key === 'Escape') { e.preventDefault(); closeUuidPathPrompt(); } e.stopPropagation(); });
    input.addEventListener('keyup', (e) => e.stopPropagation());
    wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) closeUuidPathPrompt(); });
    box.addEventListener('mousedown', (e) => e.stopPropagation());
    (S.els.deck || document.body).appendChild(wrap);
    uuidPromptEl = wrap;
    input.focus();
  }
  let paletteEl = null;
  function closePalette() { if (paletteEl) { try { paletteEl.remove(); } catch (e) { /* ignore */ } paletteEl = null; } }
  function openPalette() {
    if (paletteEl) { closePalette(); return; }
    const wrap = el('div', 'nx-palette-wrap');
    const box = el('div', 'nx-palette');
    box.setAttribute('data-theme', S.theme);
    box.className = 'nx-palette nx-float';
    const input = el('input'); input.type = 'text'; input.placeholder = 'Type a command…';
    const list = el('div', 'nx-palette-list');
    box.appendChild(input); box.appendChild(list); wrap.appendChild(box);
    wrap.addEventListener('mousedown', (e) => { if (e.target === wrap) closePalette(); });
    box.addEventListener('mousedown', (e) => e.stopPropagation());
    let focus = 0, shown = [];
    const paint = () => {
      const q = input.value.trim().toLowerCase();
      const all = allCommands();
      shown = all.filter((c) => !q || (c.label + ' ' + (c.group || '')).toLowerCase().includes(q));
      list.innerHTML = '';
      let lastGroup = null;
      shown.forEach((c, i) => {
        if (c.group !== lastGroup) { list.appendChild(el('div', 'nx-palette-group', c.group || '')); lastGroup = c.group; }
        const b = el('button', 'nx-menu-item' + (i === focus ? ' is-focus' : ''));
        b.type = 'button';
        b.appendChild(el('span', '', c.label));
        if (c.kbd) b.appendChild(el('kbd', 'nx-kbd', c.kbd));
        b.addEventListener('click', () => { closePalette(); try { c.run(); } catch (e) { console.warn('[GlimpseUI] command failed:', e); } });
        list.appendChild(b);
      });
      if (!shown.length) list.appendChild(el('div', 'nx-empty', 'No matching command.'));
    };
    input.addEventListener('input', () => { focus = 0; paint(); });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'ArrowDown') { e.preventDefault(); focus = Math.min(shown.length - 1, focus + 1); paint(); }
      else if (e.key === 'ArrowUp') { e.preventDefault(); focus = Math.max(0, focus - 1); paint(); }
      else if (e.key === 'Enter') { e.preventDefault(); const c = shown[focus]; if (c) { closePalette(); try { c.run(); } catch (err) { /* ignore */ } } }
      else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closePalette(); }
      e.stopPropagation();
    });
    input.addEventListener('keyup', (e) => e.stopPropagation());
    (S.els.deck || document.body).appendChild(wrap);
    paletteEl = wrap;
    paint();
    input.focus();
  }

  // ───────────────────────── mount ─────────────────────────
  function mount(api) {
    if (S.mounted) return S.els;
    S.api = api;
    const deck = el('div', 'nx-deck');
    deck.id = 'glimpse-nexus-deck';
    deck.addEventListener('mousedown', (e) => e.stopPropagation());
    deck.addEventListener('click', (e) => e.stopPropagation());
    const rail = el('div', 'nx-rail');
    const body = el('div', 'nx-body');
    body.id = 'glimpse-md-dock-panel';
    body.style.display = 'none';
    const resize = el('div', 'nx-resize');
    const drawer = el('div', 'nx-drawer');
    drawer.setAttribute('data-open', '0');
    const dhead = el('div', 'nx-drawer-head');
    const dtitle = el('div', 'nx-drawer-title', '');
    const dactions = el('div', 'nx-actions');
    const dclose = iconBtn('x', 'Close this drawer', () => closeDrawer());
    dhead.appendChild(dtitle); dhead.appendChild(dactions); dhead.appendChild(dclose);
    const dbody = el('div', 'nx-drawer-body');
    drawer.appendChild(dhead); drawer.appendChild(dbody);
    const reader = buildReader();
    const toasts = el('div', 'nx-toasts');
    const sink = el('div', 'nx-sink');
    body.appendChild(resize); body.appendChild(drawer); body.appendChild(reader); body.appendChild(toasts); body.appendChild(sink);
    deck.appendChild(body); deck.appendChild(rail);
    Object.assign(S.els, { deck, rail, body, resize, drawer, drawerTitle: dtitle, drawerActions: dactions, drawerBody: dbody, toasts, sink });
    document.body.appendChild(deck);
    S.mounted = true;
    // The client shows/hides the body by writing style.display; mirror that.
    try { new MutationObserver(() => syncOpenState()).observe(body, { attributes: true, attributeFilter: ['style'] }); } catch (e) { /* ignore */ }
    // Legacy status writers land in the hidden sink; every change becomes an
    // Activity entry. A multi-line write (one <div> per line, e.g. a resolved
    // UUID path) keeps its line breaks.
    const sinkText = () => (sink.children.length
      ? Array.from(sink.childNodes).map((n) => n.textContent).join('\n')
      : sink.textContent);
    try { new MutationObserver(() => logActivity(sinkText())).observe(sink, { childList: true, characterData: true, subtree: true }); } catch (e) { /* ignore */ }
    applyTheme(); watchTheme();
    buildRail();
    initResize(); initSplitter();
    applyLayout();
    window.addEventListener('resize', () => applyLayout());
    // Narrow deck: the open drawer overlays the Reader (see applyLayout), so a
    // click in the Reader closes it and the document is reachable again.
    reader.addEventListener('mousedown', () => {
      if (S.drawerId && body.getAttribute('data-overlay') === '1') closeDrawer();
    }, true);
    // Keep a legacy style id around: tests and old code look for it.
    if (!document.getElementById('glimpse-md-dock-style')) {
      const style = el('style'); style.id = 'glimpse-md-dock-style';
      style.textContent = '#glimpse-md-dock-panel, #glimpse-md-dock-panel * { box-sizing: border-box; }';
      document.head.appendChild(style);
    }
    return S.els;
  }

  // ───────────────────────── public API ─────────────────────────
  const publicApi = {
    mount,
    isMounted: () => S.mounted,
    els: () => S.els,
    icon, el, btn, iconBtn, seg, copyText,
    openPop, openMenu, closePop,
    toast,
    logActivity,
    bindActivityHost(hostEl) { S.els.activity = hostEl; renderActivity(); },
    clearActivity() { S.activity = []; renderActivity(); },
    registerDrawer, openDrawer, closeDrawer, toggleDrawer, refreshDrawer,
    currentDrawer: () => S.drawerId,
    isOpen, toggleDeck,
    applyLayout, applyTheme, themeName: () => S.theme,
    updateReader,
    renderMenu,
    openPalette, closePalette, openUuidPathPrompt,
    setConnected(on) { S.connected = !!on; if (S.els.dot) { S.els.dot.classList.toggle('is-on', S.connected); S.els.dot.title = S.connected ? 'Connected to the NEXUS broker' : 'Not connected (the service worker may be waking)'; } },
    setJobsCount(n) { S.jobs = Number(n) || 0; if (S.els.jobsBadge) { S.els.jobsBadge.textContent = S.jobs ? String(S.jobs) : ''; S.els.jobsBadge.classList.toggle('is-on', S.jobs > 0); } },
    api: () => S.api,
    state: () => S.lastState,
    hotkeyLabel,
  };
  root.GlimpseUI = publicApi;
})(typeof globalThis !== 'undefined' ? globalThis : window);
