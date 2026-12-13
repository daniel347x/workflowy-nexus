# slice_group: saved views and lenses

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › slice_group

A **slice group** is a saved view: a few tags under one root, reopened by name. Save "everything tagged `#offline` in the Pantry workspace" once, and you and every agent can open it again by name. A **lens** is the unsaved kind: any mix of views, tags, Docks and pages, combined on the spot.

## What you'll use it for

**Save a view.** Give it a name, a root and its tags; then any agent opens it by that name.

```python
slice_group(verb='create', params={'name': 'Offline', 'root_handle': '63a894eb', 'tags': ['offline']})
slice_group(verb='render', params={'lens': 'Offline'})
```

**Search only inside a view.** `sift` greps the nodes a view or lens admits, and nothing outside it:

```python
slice_group(verb='sift', params={'lens': {'tags': ['offline'], 'root': '63a894eb'}, 'query': 'wins'})
```

```text
Matched 2 lines in 983b7baa-… "[ap:Q9Z518] Offline lists: sync design #offline":
>  5 | - Two people changed the same item? The last edit wins; a delete wins over an edit.
> 10 | | Same item edited on two phones | Last edit wins |
Matched 0 lines in 59425486-… "Decision: the last edit wins, per item" (title match):
Matched 0 lines in 4366d1e8-… "Decision: a delete wins over an edit" (title match):
```

**Combine views without saving anything.** A lens can take a union, an intersection or a difference. Everything about offline that isn't also about sharing:

```python
slice_group(verb='render', params={'headings_only': True, 'lens': {'kind': 'merge', 'operation': 'difference', 'inputs': [
    {'kind': 'tags', 'root_handle': '63a894eb', 'tags': ['offline']},
    {'kind': 'tags', 'root_handle': '63a894eb', 'tags': ['sharing']}]}})
```

```text
…
#### [0e137545] [ap:LP6AKR] Wed Oct 21 · Design review: how offline edits merge #offline--expand ▸3 · …
##### [59425486] Decision: the last edit wins, per item ▸0 · …
##### [4366d1e8] Decision: a delete wins over an edit ▸0 · …
```

The design review has three children; the third, an open question tagged `#sharing`, drops out.

**Shape a view with tag endings.** A word after the tag tells a view what to do with that node: `#offline--expand` brings its children along, `--suppress` folds it away, and `--deprecated` drops it out of the view.

## Every operation

| Operation | Why you'd use it |
|---|---|
| `list` | List your saved views, by category. |
| `get` | Read one saved view's settings. |
| `create` | Save a new view: a name, a root, its tags and a default sort. |
| `update` | Change a saved view (name, tags, root, sort). |
| `delete` | Delete a saved view's settings; the tags on your nodes stay. |
| `render` | Render a saved view, or any combination of views, tags and pages (a lens), without saving it. |
| `sift` | Search only inside a view or a lens. |
| `merge.render` | Render a union, intersection or difference of views. |
| `merge.persist` | Turn such a combination into real tags and one saved view. |
| `purge.preview` | Preview removing all of a view's tags from your nodes. |
| `purge.apply` | Remove them, after the preview. |

**Usage tips for any verb:** ask your agent, or call `slice_group(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
