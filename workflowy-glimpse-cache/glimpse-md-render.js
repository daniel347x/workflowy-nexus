// Shared string-to-HTML owner for the dock and standalone document hosts.
// Load after marked.min.js, katex/katex.min.js and marked-katex-init.js.
// @beacon[
//   id=md-render@module,
//   slice_labels=nexus--md-preview,
//   kind=ast,
//   comment=Publishes the frozen GlimpseMd API; extracted dock Markdown/source/search/escape bodies with host-owned view and find state passed at paint time.,
// ]
(function installGlimpseMd() {
  'use strict';

  // @beacon[
  //   id=md-render@escape-html,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Moved escapeHtmlForPreview body; preserves null handling and ampersand/angle-bracket escaping for shared rendering and the dock's external escape callers.,
  // ]
  function escapeHtml(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;');
  }

  // @beacon[
  //   id=md-render@to-html,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Moved composedMarkdownToHtml body: same marked.parse breaks:true and escaped-pre fallback; source/raw_text route through sourceHtml with optional search-state callback.,
  // ]
  function toHtml(composed, options) {
    const opts = options || {};
    if (opts.view === 'source' || opts.contentFormat === 'raw_text') {
      return sourceHtml(composed || '', opts);
    }
    try {
      if (typeof marked !== 'undefined' && marked && typeof marked.parse === 'function') {
        // breaks: true — treat single '\n' as <br> so line-oriented Workflowy
        // note bodies (bullet lists, numbered lists, multi-line text) render
        // each line on its own line instead of collapsing into one run-on
        // paragraph (CommonMark's default soft-break behavior).
        return marked.parse(composed, { breaks: true });
      }
    } catch (err) {
      /* fall through to plain */
    }
    return `<pre class="glimpse-md-preview-plain">${escapeHtml(composed)}</pre>`;
  }

  // @beacon[
  //   id=md-render@compile-source-search,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Moved compileDockSourceSearch smart-highlight grammar; positive terms/phrases/globs only with legacy blank and malformed-query results.,
  // ]
  function compileSourceSearch(query) {
    const q = (typeof query === 'string') ? query.trim() : '';
    if (!q) return { ok: true, regex: null };
    // Tokenize: whitespace-delimited, but keep "quoted phrases" as one token.
    // An unbalanced quote is a loud error (mirrors the server's shlex failure).
    const tokens = [];
    let cur = '';
    let inQuotes = false;
    for (let i = 0; i < q.length; i++) {
      const ch = q[i];
      if (ch === '"') { inQuotes = !inQuotes; cur += ch; continue; }
      if (!inQuotes && (ch === ' ' || ch === '\t')) {
        if (cur) { tokens.push(cur); cur = ''; }
        continue;
      }
      cur += ch;
    }
    if (inQuotes) return { ok: false, error: 'unbalanced quotes' };
    if (cur) tokens.push(cur);
    // Collect POSITIVE terms only (OR/AND + negation skipped).
    const pats = [];
    for (const tok of tokens) {
      const upper = tok.toUpperCase();
      if (upper === 'OR' || upper === 'AND') continue;
      if (tok.startsWith('-') || tok.startsWith('!')) continue;
      let term = tok;
      if (term.length >= 2 && term.startsWith('"') && term.endsWith('"')) {
        term = term.slice(1, -1);
      }
      if (!term) continue;
      // Escape every regex metachar, then restore the two GLOB wildcards.
      let p = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      p = p.replace(/\\\*/g, '.*').replace(/\\\?/g, '.');
      // Skip a pattern that could match the empty string (defensive; a bare
      // '*' is the realistic offender).
      let emptyOk = false;
      try { emptyOk = new RegExp('^' + p + '$').test(''); } catch (e) { emptyOk = true; }
      if (emptyOk) continue;
      pats.push(p);
    }
    if (pats.length === 0) return { ok: true, regex: null };
    let rx = null;
    try {
      rx = new RegExp('(' + pats.join('|') + ')', 'gi');
    } catch (e) {
      return { ok: false, error: 'bad query' };
    }
    return { ok: true, regex: rx };
  }

  // @beacon[
  //   id=md-render@source-html,
  //   slice_labels=nexus--md-preview,
  //   kind=ast,
  //   comment=Moved dockedSourceHtml text paint: exact escaped pre and find marks with first/current semantics and regex lastIndex handling; reports legacy counter writes through onSearchState without holding host state.,
  // ]
  function sourceHtml(text, options) {
    const opts = options || {};
    const src = text || '';
    const rx = opts.findRegex;
    let inner;
    if (!rx) {
      inner = escapeHtml(src);
      if (opts.onSearchState) opts.onSearchState({ count: 0, current: -1 });
    } else {
      let out = '';
      let last = 0;
      let count = 0;
      rx.lastIndex = 0;
      let m;
      while ((m = rx.exec(src)) !== null) {
        if (m.index > last) out += escapeHtml(src.slice(last, m.index));
        const cls = (count === 0)
          ? 'glimpse-dock-src-hit glimpse-dock-src-hit--current'
          : 'glimpse-dock-src-hit';
        out += '<mark class="' + cls + '">' + escapeHtml(m[0]) + '</mark>';
        count += 1;
        last = m.index + m[0].length;
        if (m[0].length === 0) rx.lastIndex += 1;  // defensive zero-length guard
      }
      if (last < src.length) out += escapeHtml(src.slice(last));
      inner = out;
      if (opts.onSearchState) opts.onSearchState({ count, current: (count > 0) ? 0 : -1 });
    }
    return `<pre class="glimpse-md-preview-plain">${inner}</pre>`;
  }

  globalThis.GlimpseMd = Object.freeze({ toHtml, sourceHtml, compileSourceSearch, escapeHtml });
})();
