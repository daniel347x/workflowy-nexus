// @beacon[
//   id=mdpreview@math-katex-init,
//   slice_labels=nexus--glimpse-extension,nexus--md-preview,
//   kind=span,
//   show_span=false,
//   comment=KaTeX math rendering for the docked Markdown modal (Dan, 2026): self-registering bootstrap that attaches the vendored marked-katex-extension (marked-katex-extension.umd.js -> window.markedKatex) to the vendored marked instance via marked.use() at content-script load, so inline $...$ and display $$...$$ in composer strings render as math at the ONE existing choke point (composedMarkdownToHtml -> marked.parse) with ZERO call-site / server / spec / wire changes. throwOnError:false so broken TeX renders as red source instead of throwing. Delimiters are the STOCK marked-katex grammar (inline $...$ stays on one line; a $ candidate must sit at start or after whitespace; the closing $/$$ must be followed by whitespace/punctuation/end), which already rejects the common 'costs $5 and $10' currency false-positive -- a stricter pandoc-style guard is the documented FUTURE hardening if it ever bites (Dan: currency is rare in his notes; debug later only if needed). Load order is pinned in manifest.json: marked.min.js -> katex/katex.min.js -> marked-katex-extension.umd.js -> THIS file -> glimpse-cache-client.js. KaTeX CSS + fonts are injected via the manifest (katex/katex.min.css + katex-overrides.css; fonts via web_accessible_resources). No-ops with a console.warn if marked/katex/markedKatex are absent, so a vendoring slip degrades to the old plain render, never a broken dock.,
// ]
/*
 * KaTeX math bootstrap for the docked Markdown modal (and every other
 * marked.parse consumer in this page context).
 *
 * The server composes Markdown STRINGS only; the browser's single
 * string->HTML step is composedMarkdownToHtml -> marked.parse. Registering
 * the KaTeX extension on the global marked instance HERE (at load) means
 * no render call site changes at all.
 *
 * Vendored pieces (see manifest.json MAIN-world content script, in order):
 *   marked.min.js                   -> window.marked
 *   katex/katex.min.js              -> window.katex   (+ katex.min.css/fonts via manifest css)
 *   marked-katex-extension.umd.js   -> window.markedKatex (UMD global build)
 *   THIS FILE                       -> marked.use(window.markedKatex({...}))
 */
(function () {
  'use strict';
  if (typeof window.marked === 'undefined' || typeof window.marked.use !== 'function') {
    console.warn('[GLIMPSE math] marked not loaded; math rendering disabled.');
    return;
  }
  if (typeof window.katex === 'undefined') {
    console.warn('[GLIMPSE math] katex not loaded; math rendering disabled.');
    return;
  }
  if (typeof window.markedKatex !== 'function') {
    console.warn('[GLIMPSE math] marked-katex-extension not loaded; math rendering disabled.');
    return;
  }
  try {
    window.marked.use(window.markedKatex({ throwOnError: false }));
    console.info('[GLIMPSE math] KaTeX math rendering enabled ($...$ inline, $$...$$ display).');
  } catch (err) {
    console.warn('[GLIMPSE math] failed to register the KaTeX extension; math rendering disabled.', err);
  }
})();
