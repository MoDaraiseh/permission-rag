---
name: add-law
description: Ingest a Saudi law downloaded from laws.boe.gov.sa (Arabic original and/or English translation) into permission-rag, check its articles were numbered, and add hand-checked eval cases for it. Use when the user has downloaded law files into data/raw/public/, wants to add a new law, or asks why a law has no article numbers.
---

# Add a law

The law texts are downloaded by the user; this repository never commits them. Do not write law
text or article content from memory, and do not invent eval cases.

## 1. Files

- Files go in `data/raw/public/`, HTML preferred. Arabic PDFs often store text in visual order;
  ingestion refuses them with a message asking for the HTML page instead.
- `config/public_sources.yaml` maps filenames to a law: `law_id`, `title`, `title_ar`, `match`
  (case-insensitive substrings, English or Arabic) and `source`. A new law needs a new entry. Two
  files may not map to the same law and language.
- The language is detected from the text, not the filename. Doc ids become
  `public:law:<law_id>-<lang>`.

## 2. Ingest and check

```bash
make ingest     # parse -> chunk -> embed -> store, with --prune
make stats
```

The ingest log prints `N chunks (M with article numbers)` per law. `M` = 0, or far below the law's
article count, means headings were not recognised. The chunker accepts `Article 12`, `Article (12)`,
`Article Twelve`, and in Arabic `المادة 12`, `المادة (١٢)` and ordinals such as
`المادة الثانية عشرة` (`app/ingest/arabic.py: ordinal_to_int`). Numbers must strictly increase, so a
cross-reference inside an article does not start a new one. If a real heading form is missing, add it
with a unit test in `tests/unit/test_arabic.py` (or `test_ingest.py`), then re-ingest.

Spot-check pairing: the Arabic and English versions of the same article should share `article_no`.

```bash
docker exec permission-rag-db psql -U postgres -d ragdb -c \
  "SELECT lang, count(*), count(article_no) FROM chunks WHERE metadata->>'law_id' = '<law_id>' GROUP BY lang"
```

## 3. Eval cases (only after reading the article)

Add an entry to `evals/law_cases.yaml` only when the user has checked the article against the
official text: `id`, `law_id`, `article_no`, `tenant_id`, `role`, `question_en`, `question_ar`,
`checked_by`. Each entry becomes an English and an Arabic case. Then:

```bash
make eval-cases
.venv/bin/python -m evals.run --approve-harness   # the user reviews and approves, not you
```

Finally run the `verify` skill.
