// ============================================================================
// test_extension_load_boundary.js — where the extension loads, and the ONE
// URL rule the service worker uses to find Workflowy page tabs.
//
// The extension must never load on Workflowy's blog and status sites
// (blog.workflowy.com, status.workflowy.com): a page the content scripts load
// into registers with the broker as a workspace tab. The manifest's
// content_scripts carry that rule (matches minus exclude_matches), and the
// service worker's URL-based discovery (queryWorkflowyPageTabs, used by
// broadcastToTabs' fallback and the Saved-Tabs survey) reads the same rule
// from the manifest instead of a second pattern list.
//
// Groups:
//   MANIFEST — every content-script entry carries the same matches (the bare
//              apex and the subdomain wildcard, unchanged) and excludes exactly
//              the blog and status sites.
//   QUERY    — queryWorkflowyPageTabs, extracted VERBATIM from background.js
//              and run against the REAL manifest and a mock chrome.tabs.query
//              that applies Chrome's match-pattern rules: workspace pages are
//              found, blog/status/foreign pages are not.
//   WIRING   — both discovery sites call it; no Workflowy URL pattern list is
//              left in background.js.
//
// RUN:   node tests/js/test_extension_load_boundary.js
// EXIT:  0 = all pass, 1 = at least one failure. Zero dependencies.
// ============================================================================
'use strict';

const fs = require('fs');
const path = require('path');

const EXT_DIR = path.join(__dirname, '..', '..', 'workflowy-glimpse-cache');
const manifest = JSON.parse(fs.readFileSync(path.join(EXT_DIR, 'manifest.json'), 'utf8'));
const bgSrc = fs.readFileSync(path.join(EXT_DIR, 'background.js'), 'utf8');

let passed = 0;
let failed = 0;
function ok(cond, label) {
  if (cond) { passed++; console.log('  ok  ' + label); }
  else { failed++; console.log('FAIL  ' + label); }
}
function eqJson(actual, expected, label) {
  const a = JSON.stringify(actual);
  const b = JSON.stringify(expected);
  if (a === b) { passed++; console.log('  ok  ' + label); }
  else { failed++; console.log('FAIL  ' + label + '\n        got:      ' + a + '\n        expected: ' + b); }
}

function braceSlice(src, start) {
  const open = src.indexOf('{', start);
  if (open < 0) throw new Error('no opening brace after offset ' + start);
  let depth = 0;
  for (let i = open; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}') {
      depth--;
      if (depth === 0) return src.slice(start, i + 1);
    }
  }
  throw new Error('unbalanced braces at offset ' + start);
}

// background.js is flat (top level, column 0).
function extractFlatFunction(src, name) {
  for (const prefix of ['\nasync function ' + name + '(', '\nfunction ' + name + '(']) {
    const idx = src.indexOf(prefix);
    if (idx >= 0) return braceSlice(src, idx + 1);
  }
  throw new Error('function not found in background.js: ' + name);
}

// Chrome match patterns as the manifest uses them: scheme://host/path, where a
// host of '*.example.com' matches example.com and every subdomain, and '*' in
// the path matches anything.
function matchesPattern(url, pattern) {
  const m = /^(\w+):\/\/([^/]+)(\/.*)$/.exec(pattern);
  if (!m) throw new Error('unsupported pattern in test: ' + pattern);
  const [, scheme, host, pathPattern] = m;
  const u = new URL(url);
  if (u.protocol !== scheme + ':') return false;
  if (host.startsWith('*.')) {
    const base = host.slice(2);
    if (u.hostname !== base && !u.hostname.endsWith('.' + base)) return false;
  } else if (u.hostname !== host) {
    return false;
  }
  const pathRe = new RegExp('^' + pathPattern.split('*')
    .map((s) => s.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('.*') + '$');
  return pathRe.test(u.pathname + u.search + u.hash);
}

const WORKFLOWY_MATCHES = ['https://workflowy.com/*', 'https://*.workflowy.com/*'];
const EXCLUDED_SITES = ['https://blog.workflowy.com/*', 'https://status.workflowy.com/*'];

// --- MANIFEST ----------------------------------------------------------------
console.log('MANIFEST');
const entries = manifest.content_scripts || [];
ok(entries.length === 2, 'two content-script entries (bridge + MAIN-world client)');
for (const entry of entries) {
  const label = (entry.js || [])[0] || '?';
  eqJson(entry.matches, WORKFLOWY_MATCHES,
    label + ': matches unchanged (bare apex kept, subdomain wildcard kept)');
  eqJson(entry.exclude_matches, EXCLUDED_SITES,
    label + ': excludes exactly the blog and status sites');
}
ok(entries.some((e) => (e.js || []).includes('content-bridge.js')),
  'the bridge entry is present (queryWorkflowyPageTabs reads its rule)');

// --- QUERY -------------------------------------------------------------------
console.log('QUERY');
const OPEN_TABS = [
  { id: 1, url: 'https://workflowy.com/' },
  { id: 2, url: 'https://workflowy.com/#/1a2b3c4d5e6f' },
  { id: 3, url: 'https://beta.workflowy.com/outliner/' },
  { id: 4, url: 'https://blog.workflowy.com/some-post/' },
  { id: 5, url: 'https://status.workflowy.com/' },
  { id: 6, url: 'https://status.workflowy.com/incidents/abc' },
  { id: 7, url: 'https://example.com/' },
  { id: 8, url: 'https://notworkflowy.com/' },
];
const queries = [];
const chromeMock = {
  runtime: { getManifest: () => manifest },
  tabs: {
    query: async (info) => {
      queries.push(info.url);
      const patterns = Array.isArray(info.url) ? info.url : [info.url];
      return OPEN_TABS.filter((t) => patterns.some((p) => matchesPattern(t.url, p)));
    },
  },
};
const queryFnSrc = extractFlatFunction(bgSrc, 'queryWorkflowyPageTabs');
const queryWorkflowyPageTabs = new Function('chrome', 'return (' + queryFnSrc + ');')(chromeMock);

(async () => {
  const found = (await queryWorkflowyPageTabs()).map((t) => t.id);
  eqJson(found, [1, 2, 3], 'workspace pages found (bare apex, outline, other subdomain); blog, status and foreign pages not');
  eqJson(queries[0], WORKFLOWY_MATCHES, 'first query uses the manifest matches verbatim');
  eqJson(queries[1], EXCLUDED_SITES, 'second query uses the manifest exclude_matches verbatim');

  // --- WIRING ----------------------------------------------------------------
  console.log('WIRING');
  ok(/await queryWorkflowyPageTabs\(\)/.test(extractFlatFunction(bgSrc, 'broadcastToTabs')),
    'broadcastToTabs fallback discovery calls queryWorkflowyPageTabs');
  ok(/await queryWorkflowyPageTabs\(\)/.test(extractFlatFunction(bgSrc, 'collectSavedTabsSpecs')),
    'collectSavedTabsSpecs survey calls queryWorkflowyPageTabs');
  ok(!/['"]https:\/\/(\*\.)?workflowy\.com\/\*['"]/.test(bgSrc),
    'background.js carries no Workflowy URL pattern list of its own');

  console.log(`\n${passed} passed, ${failed} failed`);
  process.exit(failed === 0 ? 0 : 1);
})().catch((e) => {
  console.log('FAIL  harness error: ' + (e && e.stack || e));
  process.exit(1);
});
