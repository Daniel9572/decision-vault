# Decision Vault

> A local-first decision knowledge base plugin for Codex.

Decision Vault turns an agreed decision into a structured Markdown record, then retrieves it with a fast, adaptive two-channel search strategy. It is designed for people who want decision history to remain local, reviewable, and inexpensive to search.

## What it does

- **Capture with confirmation.** The plugin organizes a decision into a structured draft and saves it only after an explicit confirmation.
- **Keep records portable.** Decisions are stored as Markdown under a user-chosen local knowledge-base directory.
- **Start fast.** Searches use SQLite FTS5/BM25 by default.
- **Escalate only when needed.** Weak sparse matches automatically add a local semantic retrieval channel and combine results with reciprocal-rank fusion.
- **Keep invocation deliberate.** Its three skills are explicit-only: configuration, capture, and search.

## Retrieval design

```
query
  └─ FTS5/BM25 sparse search
       ├─ exact ID, filters, or strong match → return compact result
       └─ weak or empty match → local embedding search + RRF fusion
```

The optional semantic channel uses FastEmbed with the small Chinese embedding model `BAAI/bge-small-zh-v1.5`. Document vectors and repeated query vectors are cached locally; the model is not loaded for strong sparse matches.

## Data layout and privacy

When a knowledge-base root is bound, the plugin writes:

```
<knowledge-base>/
├── decisions/YYYY/MM/*.md     # source-of-truth decision records
└── .decision-kb/              # derived SQLite indexes and vector cache
```

This repository excludes decision records, SQLite indexes, model caches, and macOS metadata. No decision content is included in the source tree.

## Plugin contents

- `.codex-plugin/plugin.json` — Codex plugin manifest
- `skills/` — explicit configuration, capture, and search workflows
- `scripts/decision_kb.py` — storage, indexing, and retrieval CLI
- `scripts/semantic_embedder.py` — optional local embedding worker
- `tests/` — end-to-end CLI tests

The GitHub project is named **Decision Vault**. The Codex plugin identifier remains `decision-knowledge-base` for compatibility with existing installations.

## Development

The core test suite uses only Python's standard library:

```bash
python3 -m unittest discover -s tests -v
```

For Codex plugin packaging and installation guidance, see the [official OpenAI plugin documentation](https://learn.chatgpt.com/docs/build-plugins).

## License

A license has not yet been selected. Please contact the maintainer before reusing or redistributing the code.
