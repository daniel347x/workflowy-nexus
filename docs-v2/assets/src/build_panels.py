"""Build one HTML page per two-panel picture in docs-v2/assets/, ready for a headless screenshot.

Each picture has one input, panels/<picture>.json:

    {
      "call":  "anchor(verb='dock.peek', params={'dock_handle': 'ae999b30'})",   # exactly as it ran
      "reply": "...",                       # the real reply, trimmed; a line holding only … marks a cut
      "reply_source": "replies/x.txt",      # optional: the full real reply, kept beside the inputs
      "reply_format": "text" | "json",      # optional; guessed from the first character
      "right": {"kind": "outline" | "document" | "reader", "source": "<path>", ...},
      "caption": "..."                      # optional; each kind has a default
    }

Right-hand kinds:
  outline   a Workflowy-like outline drawn from real node data: a node.export archive
            (workflowy/<name>.json, {"archive": ..., "nodes": [...]}) or render rows
            ({"rows": [{"uuid", "depth", "name"}, ...]}). Options: root (8-hex; the zoomed node),
            breadcrumb (names above it), show (only these nodes and their ancestors), collapse
            (hide these nodes' children), highlight (8-hex ids), highlight_tags (exact tag names),
            mark (words to mark inside names and notes), notes ("first_line" default, "highlighted"
            for the highlighted rows only, or "none"), show_completed (default true).
  document  a committed Markdown file rendered GitHub-style (marked, from workflowy-glimpse-cache/).
  reader    a real Markdown reply rendered by the extension's own glimpse-md-render.js and its CSS.
  image     a picture you supply (e.g. your own screenshot of the same Workflowy nodes), scaled to fit.

Paths in "source" resolve against this folder, then docs-v2/assets/, then the repository root.

Usage:
  python3 build_panels.py --stage DIR [picture ...]   # write DIR/<picture>.html (+ vendor/, fonts.css)
  python3 build_panels.py --optimize PNG [PNG ...]    # shrink PNGs in place (needs Pillow; skipped without it)

capture.sh runs both around the browser. Fonts: set PANEL_FONT_DIR to a folder holding any of the
files in FONT_FILES (e.g. C:/Windows/Fonts) and they are staged; otherwise the system's fonts are used.
"""
from __future__ import annotations

import argparse
import html
import json
import os
import shutil
import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent            # docs-v2/assets/src
ASSETS = SRC.parent                              # docs-v2/assets
REPO = ASSETS.parent.parent                      # repository root
EXTENSION = REPO / 'workflowy-glimpse-cache'
VENDOR_FILES = ('marked.min.js', 'glimpse-md-render.js', 'glimpse-md-render.css', 'glimpse-ui.css')
MARKER = '/*PANEL_DATA*/null'

# @font-face family -> (weight, candidate file names), first match wins.
FONT_FILES = (
    ('Panel Sans', 400, ('segoeui.ttf',)),
    ('Panel Sans', 600, ('seguisb.ttf', 'segoeuib.ttf')),
    ('Panel Mono', 400, ('consola.ttf',)),
    ('Panel Mono', 700, ('consolab.ttf',)),
    ('Panel Emoji', 400, ('seguiemj.ttf',)),
)

LABELS = {
    'outline': 'Workflowy · redrawn from the real nodes',
    'document': 'The Markdown file, rendered',
    'reader': "The same reply in the extension's Reader",
    'image': 'Workflowy · a screenshot of the same nodes',
}
CAPTIONS = {
    'outline': 'Left: the real call and its real reply, trimmed.  Right: the outline redrawn from the real '
               'Workflowy nodes (not a screenshot of Workflowy).',
    'document': 'Left: the real call and its real reply, trimmed.  Right: the committed Markdown file, rendered.',
    'reader': "Left: the real call and its real reply, trimmed.  Right: the same reply, rendered by the "
              "extension's own Markdown code.",
    'image': 'Left: the real call and its real reply, trimmed.  Right: a screenshot of the same nodes in Workflowy.',
}


def resolve(source: str) -> Path:
    for base in (SRC, ASSETS, REPO):
        path = (base / source).resolve()
        if path.is_file():
            return path
    raise FileNotFoundError(f'source not found (tried src/, assets/, repository root): {source}')


def first_line(note: str | None) -> str:
    for line in (note or '').splitlines():
        if line.strip():
            return line.strip()
    return ''


def load_tree(path: Path) -> tuple[dict, list[str]]:
    """Return ({id: node}, root ids) for a node.export archive or a render-rows file.

    node = {id, name, note, done, children: [ids in order], parent}.
    """
    data = json.loads(path.read_text(encoding='utf-8'))
    nodes: dict[str, dict] = {}
    if isinstance(data, dict) and isinstance(data.get('nodes'), list):
        raw = data['nodes']
        for n in raw:
            nodes[n['id']] = {'id': n['id'], 'name': html.unescape(n.get('name') or ''),
                              'note': html.unescape(n.get('note') or ''),
                              'done': bool(n.get('completedAt') or n.get('completed') or n.get('cp')),
                              'parent': n.get('parent_id') or n.get('parentId'), 'children': [],
                              'priority': n.get('priority') or 0}
        for n in sorted(nodes.values(), key=lambda n: n['priority']):
            if n['parent'] in nodes:
                nodes[n['parent']]['children'].append(n['id'])
        roots = (data.get('archive') or {}).get('root_ids') or [n['id'] for n in nodes.values() if n['parent'] not in nodes]
        return nodes, roots
    rows = data.get('rows') if isinstance(data, dict) else data
    if not isinstance(rows, list):
        raise ValueError(f'{path}: neither a node.export archive nor render rows')
    stack: list[str] = []
    roots = []
    for r in rows:
        uid, depth = r['uuid'], int(r['depth'])
        stack = stack[:depth]
        parent = stack[-1] if stack else None
        nodes[uid] = {'id': uid, 'name': html.unescape(r.get('name') or ''), 'note': html.unescape(r.get('note') or ''),
                      'done': bool(r.get('completed')), 'parent': parent, 'children': []}
        if parent:
            nodes[parent]['children'].append(uid)
        else:
            roots.append(uid)
        stack.append(uid)
    return nodes, roots


def find(nodes: dict, handle: str) -> str:
    hits = [uid for uid in nodes if uid.startswith(handle)]
    if len(hits) != 1:
        raise KeyError(f'handle {handle!r} matches {len(hits)} nodes')
    return hits[0]


def has_tag(name: str, tags: list[str]) -> bool:
    words = name.split()
    return any(('#' + t) in words for t in tags)


def outline_rows(spec: dict) -> dict:
    nodes, roots = load_tree(resolve(spec['source']))
    root = find(nodes, spec['root']) if spec.get('root') else roots[0]
    show_completed = spec.get('show_completed', True)
    notes = spec.get('notes', 'first_line')
    highlight = {find(nodes, h) for h in spec.get('highlight', [])}
    tags = spec.get('highlight_tags', [])
    collapse = {find(nodes, h) for h in spec.get('collapse', [])}
    visible = None
    if spec.get('show'):
        visible = set()
        for h in spec['show']:
            uid = find(nodes, h)
            while uid and uid != root and uid in nodes:
                visible.add(uid)
                uid = nodes[uid]['parent']

    def keep(uid: str) -> bool:
        n = nodes[uid]
        return (show_completed or not n['done']) and (visible is None or uid in visible)

    rows: list[dict] = []

    def walk(uid: str, depth: int) -> None:
        n = nodes[uid]
        kids = [] if uid in collapse else [k for k in n['children'] if keep(k)]
        hl = uid in highlight or has_tag(n['name'], tags)
        show_note = notes == 'first_line' or (notes == 'highlighted' and hl)
        rows.append({'depth': depth, 'name': n['name'], 'note': first_line(n['note']) if show_note else '',
                     'done': n['done'], 'collapsed': bool(n['children']) and not kids, 'hl': hl})
        for k in kids:
            walk(k, depth + 1)

    for k in nodes[root]['children']:
        if keep(k):
            walk(k, 0)
    return {'title': nodes[root]['name'], 'title_note': first_line(nodes[root]['note']) if notes == 'first_line' else '',
            'breadcrumb': spec.get('breadcrumb', []), 'rows': rows, 'mark': spec.get('mark', [])}


def panel_data(picture: str) -> dict:
    spec = json.loads((SRC / 'panels' / f'{picture}.json').read_text(encoding='utf-8'))
    right = dict(spec['right'])
    kind = right['kind']
    out = {'kind': kind, 'label': right.get('label') or LABELS[kind]}
    if kind == 'outline':
        out.update(outline_rows(right))
    elif kind in ('document', 'reader'):
        path = resolve(right['source'])
        out['text'] = path.read_text(encoding='utf-8')
        out['path'] = right.get('path') or path.relative_to(REPO).as_posix()
    elif kind == 'image':
        out['file'] = str(resolve(right['source']))
    else:
        raise ValueError(f'{picture}: unknown right-hand kind {kind!r}')
    return {'call': spec['call'].rstrip('\n'), 'reply': spec['reply'], 'reply_format': spec.get('reply_format'),
            'reply_label': spec.get('reply_label', 'Reply (trimmed)'), 'right': out,
            'caption': spec.get('caption') or CAPTIONS[kind]}


def stage_assets(stage: Path) -> None:
    (stage / 'vendor').mkdir(parents=True, exist_ok=True)
    for name in VENDOR_FILES:
        shutil.copyfile(EXTENSION / name, stage / 'vendor' / name)
    faces = []
    font_dir = os.environ.get('PANEL_FONT_DIR')
    if font_dir and Path(font_dir).is_dir():
        (stage / 'fonts').mkdir(exist_ok=True)
        for family, weight, files in FONT_FILES:
            for file in files:
                src = Path(font_dir) / file
                if src.is_file():
                    shutil.copyfile(src, stage / 'fonts' / file)
                    faces.append(f'@font-face {{ font-family: "{family}"; font-weight: {weight}; '
                                 f'src: url("fonts/{file}"); }}')
                    break
    (stage / 'fonts.css').write_text('\n'.join(faces) + '\n', encoding='utf-8')


def build(stage: Path, pictures: list[str]) -> None:
    template = (SRC / 'panel.html').read_text(encoding='utf-8')
    if MARKER not in template:
        raise SystemExit('panel.html lost its PANEL_DATA marker')
    stage_assets(stage)
    for picture in pictures:
        panel = panel_data(picture)
        if panel['right']['kind'] == 'image':
            (stage / 'images').mkdir(exist_ok=True)
            source = Path(panel['right'].pop('file'))
            shutil.copyfile(source, stage / 'images' / source.name)
            panel['right']['src'] = 'images/' + source.name
        data = json.dumps(panel, ensure_ascii=False).replace('</', '<\\/')
        (stage / f'{picture}.html').write_text(template.replace(MARKER, data), encoding='utf-8')
        print(stage / f'{picture}.html')


def optimize(paths: list[Path]) -> None:
    try:
        from PIL import Image
    except ImportError:
        print('Pillow not installed: PNGs left as the browser wrote them', file=sys.stderr)
        return
    for path in paths:
        before = path.stat().st_size
        with Image.open(path) as img:
            small = img.convert('RGB').quantize(colors=256, method=Image.Quantize.MEDIANCUT, dither=Image.Dither.NONE)
        small.save(path, optimize=True)
        print(f'{path.name}: {before // 1024} KB -> {path.stat().st_size // 1024} KB')


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--stage', type=Path, help='folder to write the HTML pages into')
    parser.add_argument('--optimize', action='store_true', help='treat the arguments as PNGs to shrink in place')
    parser.add_argument('items', nargs='*', help='picture names (default: every panels/*.json), or PNG paths')
    args = parser.parse_args()
    if args.optimize:
        optimize([Path(p) for p in args.items])
        return
    if not args.stage:
        parser.error('--stage is required')
    pictures = args.items or sorted(p.stem for p in (SRC / 'panels').glob('*.json'))
    args.stage.mkdir(parents=True, exist_ok=True)
    build(args.stage, pictures)


if __name__ == '__main__':
    main()
