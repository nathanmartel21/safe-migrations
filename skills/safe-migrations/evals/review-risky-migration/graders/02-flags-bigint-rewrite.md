---
type: llm
focus: trace
weight: 1
---

The review flags ALTER COLUMN id TYPE bigint as a full table rewrite under an ACCESS EXCLUSIVE lock, and the shipped fix does not run that ALTER in place (new column + sync + batched backfill + swap, or moved out of this migration as a separately planned operation)
