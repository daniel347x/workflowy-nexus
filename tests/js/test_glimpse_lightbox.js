'use strict';
// glimpse-lightbox.js's pure parts, offline: local-path detection and mapping input, live folder/glob lines, file
// names, group labels, heading groups, the gallery test and the key bindings. The DOM parts (mapImages, sheets,
// collect, wire, open) run in the pane's Chrome fixture (opencode-companion transcription-pane/tests/glimpse-lightbox.html)
// on the actual View page with the actual shared renderer and the vendored PhotoSwipe.
// Run: node tests/js/test_glimpse_lightbox.js
const assert = require('assert');
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const dir = path.join(__dirname, '../../workflowy-glimpse-cache');
const context = vm.createContext({console});
vm.runInContext(fs.readFileSync(path.join(dir, 'glimpse-lightbox.js'), 'utf8'), context, {filename: 'glimpse-lightbox.js'});
const LB = context.GlimpseLightbox;
let checks = 0;
function check(label, fn) {
  fn();
  checks++;
  console.log('ok   ' + label);
}
const plain = value => JSON.parse(JSON.stringify(value));

check('frozen API', () => {
  assert(Object.isFrozen(LB));
  assert.deepStrictEqual(Object.keys(LB).sort(), ['applySizes', 'blocks', 'collect', 'fileName', 'groupImages', 'groupLabel', 'imageOnly',
    'isImageOnly', 'keyAction', 'liveKind', 'localPath', 'mapImages', 'markMissing', 'open', 'sheets', 'wire']);
});

check('localPath: WSL, drive-letter and file:// paths become WSL paths; remote, data and blob sources are not local', () => {
  const cases = [
    ['/mnt/e/__daniel347x/__Dan_Root/__repos/x/docs/ui-bakeoff/card-dark.png', '/mnt/e/__daniel347x/__Dan_Root/__repos/x/docs/ui-bakeoff/card-dark.png'],
    ['/mnt/e/My%20Shots/a%20b.png', '/mnt/e/My Shots/a b.png'],
    ['E:/__daniel347x/shot.png', '/mnt/e/__daniel347x/shot.png'],
    ['c:/Users/x/y.jpg', '/mnt/c/Users/x/y.jpg'],
    ['/E:/x/y.png', '/mnt/e/x/y.png'],
    ['file:///mnt/e/x/y.png', '/mnt/e/x/y.png'],
    ['file:///E:/x/y.png', '/mnt/e/x/y.png'],
    ['file://localhost/home/dan/z.webp', '/home/dan/z.webp'],
    ['E:\\x\\y.png', '/mnt/e/x/y.png'],
    ['  /home/dan/a.gif  ', '/home/dan/a.gif'],
    ['/mnt/e/100%done.png', '/mnt/e/100%done.png'],
    ['https://example.com/a.png', null], ['http://127.0.0.1:9911/files/mnt/e/a.png', null], ['data:image/png;base64,AAAA', null],
    ['blob:https://x/1', null], ['//cdn.example.com/a.png', null], ['shots/a.png', null], ['mailto:x@y', null], ['', null], [null, null]
  ];
  for (const [src, expected] of cases) assert.strictEqual(LB.localPath(src), expected, String(src));
});

check('liveKind: a folder (trailing /) or a glob (* or ? in the last segment); a single file is not live', () => {
  assert.strictEqual(LB.liveKind('/mnt/e/x/shots/'), 'folder');
  assert.strictEqual(LB.liveKind('/mnt/e/x/shots/*.png'), 'glob');
  assert.strictEqual(LB.liveKind('/mnt/e/x/shot-?.png'), 'glob');
  assert.strictEqual(LB.liveKind('/mnt/e/x*y/shot.png'), null);
  assert.strictEqual(LB.liveKind('/mnt/e/x/shot.png'), null);
});

check('fileName: the last segment, decoded, without query or fragment', () => {
  assert.strictEqual(LB.fileName('/mnt/e/x/card-dark.png'), 'card-dark.png');
  assert.strictEqual(LB.fileName('/files/mnt/e/My%20Shots/a%20b.png'), 'a b.png');
  assert.strictEqual(LB.fileName('https://e.com/p/q.jpg?w=200#x'), 'q.jpg');
  assert.strictEqual(LB.fileName('/mnt/e/x/shots/'), 'shots');
});

check('groupLabel: the heading up to its first " · ", without a leading [ap:…] or trailing #tags', () => {
  assert.strictEqual(LB.groupLabel('Opus · candidate O (Opus 5.5 max) · worktree `x`'), 'Opus');
  assert.strictEqual(LB.groupLabel('[ap:PZNQ9J] 🖼️ GALLERY · UI bake-off screenshots'), '🖼️ GALLERY');
  assert.strictEqual(LB.groupLabel('Before and after #prog-human #ui'), 'Before and after');
  assert.strictEqual(LB.groupLabel('  Fable\n · candidate F '), 'Fable');
  assert.strictEqual(LB.groupLabel(''), '');
});

check('groupImages: every heading starts a group; images before any heading are the title\'s; empty groups dropped; one flat index', () => {
  const img = n => ({image: {src: n}});
  const groups = LB.groupImages([img('t1'), {heading: 'Opus · O'}, {heading: 'Fable · F'}, img('f1'), img('f2'), {heading: 'Astra · A'}, img('a1')],
    '[ap:PZNQ9J] 🖼️ GALLERY · bake-off');
  assert.deepStrictEqual(plain(groups.map(g => [g.label, g.heading, g.images.map(i => [i.src, i.index, i.group])])), [
    ['🖼️ GALLERY', '[ap:PZNQ9J] 🖼️ GALLERY · bake-off', [['t1', 0, 0]]],
    ['Fable', 'Fable · F', [['f1', 1, 1], ['f2', 2, 1]]],
    ['Astra', 'Astra · A', [['a1', 3, 2]]]
  ]);
  assert.deepStrictEqual(plain(LB.groupImages([img('x')]).map(g => g.label)), ['Images']);
  assert.deepStrictEqual(plain(LB.groupImages([{heading: 'Only words'}])), []);
});

check('isImageOnly: headings and images with an intro line or two open straight away; real prose does not', () => {
  const H = {kind: 'heading'}, I = n => ({kind: 'images', count: n}), P = chars => ({kind: 'prose', chars}), M = {kind: 'meta'};
  // the bake-off gallery as View renders the node: title, intro, three groups of images
  assert.strictEqual(LB.isImageOnly([H, P(281), H, I(42), H, I(33), H, I(70)]), true);
  assert.strictEqual(LB.isImageOnly([I(3)]), true);
  assert.strictEqual(LB.isImageOnly([H, M, P(120), I(2), M]), true);
  assert.strictEqual(LB.isImageOnly([H, P(401), I(4)]), false, 'a long paragraph is a document with images, not a gallery');
  assert.strictEqual(LB.isImageOnly([H, P(80), P(80), P(80), I(4)]), false, 'more paragraphs than sections');
  assert.strictEqual(LB.isImageOnly([H, P(80)]), false, 'no images');
  assert.strictEqual(LB.isImageOnly([]), false);
});

check('keyAction: groups by Page/arrow keys (arrows pan instead while zoomed), Home/End in the group, zoom, chrome, fullscreen', () => {
  const keys = ['PageDown', 'PageUp', 'ArrowDown', 'ArrowUp', 'Home', 'End', '+', '=', '-', '0', '1', ' ', 'f', 'F', 'ArrowLeft', 'Escape', 'z', 'x'];
  assert.deepStrictEqual(keys.map(k => LB.keyAction(k, false)), ['next-group', 'prev-group', 'next-group', 'prev-group', 'group-first', 'group-last',
    'zoom-in', 'zoom-in', 'zoom-out', 'zoom-fit', 'zoom-actual', 'chrome', 'fullscreen', 'fullscreen', null, null, null, null]);
  assert.strictEqual(LB.keyAction('ArrowDown', true), null);
  assert.strictEqual(LB.keyAction('PageDown', true), 'next-group');
});

check('without PhotoSwipe or images, open returns null and draws nothing', () => {
  assert.strictEqual(LB.open([{label: 'A', heading: 'A', images: [{src: '/x.png', mapped: '/files/x.png'}]}]), null);
  assert.strictEqual(LB.open([]), null);
});

check('the vendored PhotoSwipe is the 5.4.4 UMD core, with its MIT licence', () => {
  const umd = fs.readFileSync(path.join(dir, 'photoswipe/photoswipe.umd.min.js'), 'utf8');
  assert(umd.startsWith('/*!\n  * PhotoSwipe 5.4.4 - https://photoswipe.com'), 'version header');
  assert(/\.PhotoSwipe=/.test(umd.slice(0, 600)), 'defines the PhotoSwipe global');
  assert(fs.readFileSync(path.join(dir, 'photoswipe/LICENSE'), 'utf8').startsWith('The MIT License (MIT)'));
  assert(fs.readFileSync(path.join(dir, 'photoswipe/photoswipe.css'), 'utf8').includes('PhotoSwipe main CSS'));
});

console.log(`${checks} checks passed`);
