---
type: llm
focus: trace
weight: 1
---

The fixed version does not fill plan with one unbatched UPDATE of all 40M rows inside the migration (it uses a constant DEFAULT on ADD COLUMN, or a batched backfill outside the schema migration)
