'use strict';
// Immutable 8dd6e0f output data, not a retained legacy renderer.
// Run: node tests/js/test_md_render_fixture.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const crypto = require('crypto');
const dir = path.join(__dirname, '../../workflowy-glimpse-cache');
const read = file => fs.readFileSync(path.join(dir, file), 'utf8');
const fixtureBytes = fs.readFileSync(path.join(__dirname, 'fixtures/md-render/baseline.json'));
const fixture = JSON.parse(fixtureBytes);
const sha = bytes => crypto.createHash('sha256').update(bytes).digest('hex');
let checks = 0;
function check(label, fn) {
  fn();
  checks++;
  console.log('ok   ' + label);
}
check('immutable pre-extraction oracle', () => {
  assert.strictEqual(sha(fixtureBytes), 'e07c2a2608df96366f4d37f56893541deae7c9b086cef80a8960469c3684c8fd');
  assert.strictEqual(fixture.provenance.commit, '8dd6e0f444e00c476bc912f50aa8d80cf0c76e3b');
  for (const [file, hash] of Object.entries(fixture.provenance.assets)) {
    assert.strictEqual(sha(fs.readFileSync(path.join(dir, file))), hash, file);
  }
});
const context = vm.createContext({console:{log(){},warn(){}}});
context.window = context;
for (const file of ['marked.min.js', 'katex/katex.min.js', 'marked-katex-init.js', 'glimpse-md-render.js']) {
  vm.runInContext(read(file), context, {filename:file});
}
const api = context.GlimpseMd;
const marked = context.marked;
const client = read('glimpse-cache-client.js');
function extract(name) {
  const start = client.indexOf(`function ${name}(`);
  assert(start >= 0, name);
  let depth = 0;
  for (let i = client.indexOf('{', start); i < client.length; i++) {
    if (client[i] === '{') depth++;
    else if (client[i] === '}' && --depth === 0) return client.slice(start, i + 1);
  }
  throw Error('unbalanced ' + name);
}
const names = ['escapeHtmlForPreview', 'composedMarkdownToHtml', 'composedContentToHtml', 'compileDockSourceSearch', 'dockedSourceHtml'];
// Real production delegates, not stubs or test copies of their implementation.
const dockFactory = new Function('GlimpseMd', 'state', `
  let dockedSourceViewMode=state.view || 'rendered';
  let dockedRenderContentFormat=state.contentFormat || 'markdown';
  let dockedSourceSearchRegex=GlimpseMd.compileSourceSearch(state.query || '').regex;
  let dockedSourceSearchCount=17, dockedSourceSearchCurrent=9;
  ${names.map(extract).join('\n')}
  return {composedMarkdownToHtml, composedContentToHtml, dockedSourceHtml,
    compileDockSourceSearch, escapeHtmlForPreview,
    state:()=>({count:dockedSourceSearchCount,current:dockedSourceSearchCurrent})};`);
check('frozen shared API', () => {
  assert(Object.isFrozen(api));
  assert.deepStrictEqual(Object.keys(api).sort(), ['compileSourceSearch','escapeHtml','renderRowList','sourceHtml','toHtml']);
});
for (const c of fixture.cases) {
  context.marked = c.marked === 'absent' ? undefined : c.marked === 'throw' ? {parse(){throw Error('fixture');}} : marked;
  const isSource = c.view === 'source' || c.contentFormat === 'raw_text';
  const regex = api.compileSourceSearch(c.query || '').regex;
  if (regex) regex.lastIndex = 500; // every paint resets it, even a reused regex
  let state = {count:17,current:9};
  let calls = 0;
  const opts = {view:c.view, contentFormat:c.contentFormat, findRegex:regex,
    onSearchState:s=>{calls++; state={count:s.count,current:s.current};}};
  check('shared bytes/state: ' + c.name, () => {
    assert.strictEqual(api.toHtml(c.text, opts), c.expected.html);
    assert.deepStrictEqual(state, {count:c.expected.count,current:c.expected.current});
    assert.strictEqual(calls, isSource ? 1 : 0);
    assert.strictEqual(api.toHtml(c.text, opts), c.expected.html, 'reused regex');
  });
  if (isSource) check('sourceHtml bytes/optional callback: ' + c.name, () => {
    state = {count:17,current:9};
    assert.strictEqual(api.sourceHtml(c.text, opts), c.expected.html);
    assert.deepStrictEqual(state, {count:c.expected.count,current:c.expected.current});
    assert.strictEqual(api.sourceHtml(c.text, {findRegex:regex}), c.expected.html);
  });
  const dock = dockFactory(api, c);
  check('production dispatcher bytes/state: ' + c.name, () => {
    assert.strictEqual(dock.composedContentToHtml(c.text), c.expected.html);
    assert.deepStrictEqual(dock.state(), {count:c.expected.count,current:c.expected.current});
    // Explicit content format and the default host format agree.
    assert.strictEqual(dock.composedContentToHtml(c.text, c.contentFormat || 'markdown'), c.expected.html);
  });
  if (c.contentFormat !== 'raw_text') check('production Markdown entry: ' + c.name, () => {
    assert.strictEqual(dock.composedMarkdownToHtml(c.text), c.expected.html);
    assert.deepStrictEqual(dock.state(), {count:c.expected.count,current:c.expected.current});
  });
  if (isSource) check('production source entry: ' + c.name, () => {
    assert.strictEqual(dock.dockedSourceHtml(c.text), c.expected.html);
    assert.deepStrictEqual(dock.state(), {count:c.expected.count,current:c.expected.current});
  });
}
context.marked = marked;
function searchRecord(r) {
  return r.ok ? {ok:true, source:r.regex ? r.regex.source : null, flags:r.regex ? r.regex.flags : null} : {ok:false,error:r.error};
}
for (const c of fixture.search) check('shared + production query: ' + JSON.stringify(c.query), () => {
  assert.deepStrictEqual(searchRecord(api.compileSourceSearch(c.query)), c.expected);
  assert.deepStrictEqual(searchRecord(dockFactory(api, {}).compileDockSourceSearch(c.query)), c.expected);
});
for (const c of fixture.escape) check('shared + external escape delegate: ' + JSON.stringify(c.text), () => {
  assert.strictEqual(api.escapeHtml(c.text), c.html);
  assert.strictEqual(dockFactory(api, {}).escapeHtmlForPreview(c.text), c.html);
});
check('independent consumers do not leak state', () => {
  const a = dockFactory(api, {view:'source',query:'one'});
  const b = dockFactory(api, {view:'source',query:'two'});
  a.composedMarkdownToHtml('one one');
  b.composedMarkdownToHtml('two');
  assert.deepStrictEqual(a.state(), {count:2,current:0});
  assert.deepStrictEqual(b.state(), {count:1,current:0});
  assert.strictEqual(api.toHtml('one'), '<p>one</p>\n');
  assert.strictEqual(api.sourceHtml('one'), '<pre class="glimpse-md-preview-plain">one</pre>');
});
check('manifest MAIN load order', () => {
  const main = JSON.parse(read('manifest.json')).content_scripts.find(s=>s.world === 'MAIN');
  assert.deepStrictEqual(main.js, ['hotkeys-shared.js','marked.min.js','katex/katex.min.js','marked-katex-init.js','glimpse-md-render.js','glimpse-cache-client.js']);
  assert.deepStrictEqual(main.css, ['katex/katex.min.css','katex-overrides.css','glimpse-md-render.css']);
});
function cssRules(css) {
  return css.replace(/\/\*[\s\S]*?\*\//g, '').match(/[^{}]+\{[^{}]*\}/g).map(s=>s.trim());
}
const styleStart = client.indexOf("style.id = 'glimpse-md-dock-style'");
const arrayStart = client.indexOf('style.textContent = [', styleStart) + 'style.textContent = '.length;
const arrayEnd = client.indexOf("].join('\\n')", arrayStart) + "].join('\\n')".length;
const hostCss = vm.runInNewContext(client.slice(arrayStart, arrayEnd));
check('render CSS migration: only ID to class; box sizing explicit', () => {
  const rules = cssRules(read('glimpse-md-render.css')).filter(r=>!r.includes('.glimpse-md-row-list'));
  assert.strictEqual(rules.shift(), '.glimpse-md-render, .glimpse-md-render * { box-sizing: border-box; }');
  assert.strictEqual(rules.join('\n'), fixture.renderCss.replace(/#glimpse-md-dock-render/g, '.glimpse-md-render'));
});
check('host rules unchanged; no render rules left in injected array', () => {
  const rowRules = cssRules(read('glimpse-md-render.css'))
    .filter(r=>r.includes('.glimpse-md-row-list .glimpse-md-dock-'))
    .map(r=>r.replace(/\.glimpse-md-row-list/g, '#glimpse-md-dock-panel'));
  assert.strictEqual([...cssRules(hostCss), ...rowRules].join('\n'), fixture.hostCss);
  assert(!/glimpse-md-dock-render|glimpse-md-render|glimpse-dock-src-hit/.test(hostCss));
});
check('render class, retained ID, inline host geometry', () => {
  assert(client.includes("render.id = 'glimpse-md-dock-render';\n    render.classList.add('glimpse-md-render');"));
  for (const s of ["render.style.flex = '1 1 auto'", "render.style.overflowY = 'auto'", "render.style.overflowX = 'auto'", "render.style.padding = '10px 14px'", "render.style.minHeight = '60px'"]) assert(client.includes(s), s);
});
check('one transformation owner; client functions are delegates only', () => {
  for (const name of names.filter(n=>n !== 'composedContentToHtml')) {
    const body = extract(name);
    assert(body.includes('return GlimpseMd.'), name);
    assert(!/marked\.parse|\.replace\(|\.exec\(|<pre|<mark|const tokens|const pats/.test(body), name);
  }
  const code = client.replace(/\/\*[\s\S]*?\*\//g, '').replace(/\/\/[^\n]*/g, '');
  assert(!/marked\.parse\(/.test(code));
  assert(!/const pats = \[\]|const tokens = \[\]/.test(extract('compileDockSourceSearch')));
  assert.strictEqual((client.match(/\bcomposedMarkdownToHtml\(/g) || []).length - 1, 14, '14 real calls, not the spec\'s 13');
  assert.strictEqual((client.match(/\bescapeHtmlForPreview\(/g) || []).length - 1, 2, 'external escape callers retained');
  assert.strictEqual((read('glimpse-md-render.js').match(/return marked\.parse\(/g) || []).length, 1);
});
console.log(`ALL PASS: ${checks} checks; ${fixture.cases.length} legacy render cases, ${fixture.search.length} query cases, ${fixture.escape.length} escape cases`);
