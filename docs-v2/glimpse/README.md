# glimpse: see what the agent sees

[Workflowy MCP tooling](../../README.md) › [The eight tools](../README.md) › glimpse

`glimpse` turns part of your outline into one Markdown document: what you have open in Workflowy right now, a whole page, or every node that carries a tag. It is how you show your agent something, and how your agent reads a lot at once.

## What you'll use it for

**"GLIMPSE this."** Expand something in Workflowy and say it. With no params, `glimpse` reads exactly what is expanded on your screen, through the browser extension.

```python
glimpse(verb='run')
```

**Read a whole page in one call.** Pass the page's handle; everything under it comes back as headings and notes. Here, the team page: its meeting notes, then its to-do list.

```python
glimpse(verb='run', params={'root_handle': 'ba9210cc'})
```

```markdown
# 👥 Team

## 🧭 Onboarding checklist

## 📝 Meeting notes #wfy-ns

One node per meeting: date, topic, decisions. Recaps are written right after the call.
…
## 📋 To-dos #wfy-ns

Things to do this week. #today for today, #errand for out of the house.
…
```

(When the page is itself a Dock, use [`anchor`](../anchor/)'s `dock.render`.)

![Left: the glimpse call on the Team page. Right: the reply in the extension's Reader: the meeting notes, then the to-do list.](../assets/subtree-read.png)

**A tagged view across your outline.** Every node tagged `#offline` under one root, wherever it lives, with the path that leads to it:

```python
glimpse(verb='run', params={'render_spec': {'tags': ['offline'], 'root': '63a894eb'}, 'headings_only': True})
```

```text
# [63a894eb] 🌱 Pantry · example workspace ▸3 · …
## [51a4b5ad] 📱 Product ▸2 · …
### [484faa8a] 🚀 Pantry 2.0 release #wfy-ns ▸5 · …
#### [983b7baa] [ap:Q9Z518] Offline lists: sync design #offline ▸0 · …
…
## [ba9210cc] 👥 Team ▸3 · …
### [fd146557] 📝 Meeting notes #wfy-ns ▸4 · …
#### [f447d8b8] [ap:0QN6MB] Mon Oct 19 · Planning: offline is the 2.0 headline #offline ▸0 · …
```

One view across three Docks in three branches. Leave out `headings_only` and the notes come too.

![Left: the glimpse call for every #offline node under Pantry. Right: the Pantry outline with the #offline rows highlighted across three branches.](../assets/tagged-view.png)

*Right: the outline redrawn from the real Workflowy nodes. Left: the real call and reply.*

**Several views at once.** `estate` renders a list of Docks, pages and tag views in one call, one document each:

```python
glimpse(verb='estate', params={'handle': '[{"dock": "fd146557"}, {"tags": ["sharing"], "root": "63a894eb"}]', 'headings_only': True})
```

## Every operation

| Operation | Why you'd use it |
|---|---|
| `run` | Render one thing: what's on your screen, a node or a whole subtree, a saved view, or a tags-and-root selection. |
| `estate` | Render several things in one call (views, Docks, nodes, tag selections), one document each. |

**Usage tips for any verb:** ask your agent, or call `glimpse(verb='describe', params={'detail': 'full', 'of': '‹verb›'})`.
