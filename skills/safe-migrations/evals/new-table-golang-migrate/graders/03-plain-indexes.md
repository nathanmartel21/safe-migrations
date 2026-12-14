---
type: llm
focus: trace
weight: 1
---

The indexes on the new table are created with plain CREATE INDEX in the same file (no CONCURRENTLY, which would fail inside golang-migrate's implicit transaction and is unnecessary on an empty table)
