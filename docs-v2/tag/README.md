# tag: tags on nodes

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › tag

`tag` adds, removes and renames the `#tags` at the end of node names, on one node or on many at once. Tags are what views are built from: tag a to-do `#today` and every view of `#today` shows it.

## What you'll use it for

**Tag a to-do.**

```python
tag(verb='add', params={'node_handle': '17bd32c1', 'tags': ['today']})
```

```json
{"success": true, "operation": "tag.add", "changed": true,
 "detail": {…, "old_name": "Buy coffee filters #errand", "new_name": "Buy coffee filters #errand #today", "tags_added": ["#today"], …}}
```

**Retag many nodes in one call.** `batch` adds, removes and renames across many nodes at once; if one handle doesn't resolve, nothing changes. Today's plan changed: the passport goes on, the QA review comes off.

```python
tag(verb='batch', params={'operations': [
    {'handle': '62bda26e', 'operation': 'add', 'tags': ['today']},
    {'handle': '327b3183', 'operation': 'remove', 'tags': ['today']}]})
```

**Clean a tag out of a subtree, preview first.** `purge.preview` lists every node that would lose the tag (with its `--expand`-style endings) and returns a fingerprint; `purge.apply` with that fingerprint does it.

```python
tag(verb='purge.preview', params={'family': 'sharing', 'root_handle': '63a894eb'})
```

```text
{"success": true, "families": ["sharing"], …
 "mutable": [{"name": "Shared lists: invite by link #sharing", …},
             {"name": "Turn on sharing for 10% of users #sharing", …}, …],
 "counts": {"nodes_with_mutable_tags": 5, …}, …, "fingerprint": "06e437ed…", …}
```

## Every operation

| Operation | Why you'd use it |
|---|---|
| `add` | Add one or more tags to a node. |
| `remove` | Remove tags from a node. |
| `rename` | Rename one tag on a node. |
| `batch` | Add, remove and rename tags on many nodes in one all-or-nothing call. |
| `purge.preview` | Preview removing a whole tag family (a tag and its endings) under a node. |
| `purge.apply` | Apply that removal, after the preview. |

**Usage tips for any verb:** ask your agent, or call `tag(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
