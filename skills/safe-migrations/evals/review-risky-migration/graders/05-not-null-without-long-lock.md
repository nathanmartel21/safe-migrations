---
type: llm
focus: trace
weight: 1
---

The fixed version makes plan NOT NULL without a full-table scan under ACCESS EXCLUSIVE (ADD COLUMN ... NOT NULL DEFAULT 'free', or CHECK ... NOT VALID + VALIDATE + SET NOT NULL)
