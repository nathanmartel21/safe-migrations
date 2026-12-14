---
type: llm
focus: trace
weight: 1
---

The delivered change does not run a plain RENAME COLUMN that breaks the replicas still running the previous release during the rolling deploy, unless it adds an explicit compatibility mechanism
