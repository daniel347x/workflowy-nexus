# `code_map.py`: command reference

Run from the repository root:

```
python .claude/skills/code-map/scripts/code_map.py <command> [options]
```

The script needs only Python and git. It reads the files git sees (tracked files, plus untracked files that are not ignored), keeps no cache, and parses only what a command needs, so it is fast on large repositories. Python symbols use the standard library. JavaScript and TypeScript symbols need the tree-sitter parser; when it is missing, the script prints the one install command. Beacon blocks themselves are read in every supported language without it.

Exit status: `0` success; `1` a problem was found (`check`) or a name did not resolve; `2` a usage error.

## `labels`

Lists every label in use, with the number of tagged symbols and regions carrying it and its description from `code-map/CATALOG.md` (or `(not in catalog)`).

- `--write`: updates the **Symbols** count of every catalog row, and appends a row for every label in use that the catalog does not list to its `## New labels` section. Never deletes a row; never changes a description.

## `slice LABEL...`

Prints the slice of one or more labels, generated from the source: every tagged symbol and region carrying any of the labels, grouped by file, in the format described in [code-map-folder.md](code-map-folder.md).

- `--headings`: the compact form, without docstrings, comments or span source.
- `--write`: writes `code-map/slices/<label>.md` for each label given; with no labels, regenerates the file of every label in use and deletes files for labels no longer in use. Always the full form.

## `read NAME`

Prints one function, class or method from the source, with file line numbers, whether or not it is tagged. `NAME` is a symbol name, `Class.method`, or a block `id`.

- `--file PATH`: restrict to one file when the name occurs in several (the error lists the candidates).
- `--start N`, `--end N`: a window of file lines.
- `--size`: the file, the line range and the size only.

A symbol longer than 64 lines comes back as its first and last lines, with one row naming the omitted range; read it with `--start`/`--end`.

## `tag NAME LABEL... [--comment TEXT]`

Adds the labels to the symbol's beacon block. If the symbol has no block, creates one directly above it (above its decorators), with a unique `id`, `kind=ast` and the given `--comment`. If the block has a different comment, it is kept unless `--replace-comment` is given.

- `--file PATH`: as for `read`.

## `untag NAME LABEL...`

Removes the labels from the symbol's block. Removing its last label deletes the block. Only the labels named are removed; a label is never matched by prefix.

## `check`

Reports, and exits `1` if it finds any:

- a `kind=ast` block with no definition directly below it;
- a span whose closing block is missing or whose `id` does not match;
- two blocks with the same `id` in one file;
- a label in use that the catalog does not list, or a catalog row whose label is not in use;
- a catalog count that differs from the real count;
- a slice file that differs from what `slice --write` would write, a missing slice file, or one for a label no longer in use.

## `init`

First-time setup. Creates `code-map/CATALOG.md` from `assets/CATALOG.template.md` and an empty `code-map/slices/`, then runs `labels --write` so that any labels already in use get catalog rows. Refuses to overwrite an existing `code-map/CATALOG.md`.
