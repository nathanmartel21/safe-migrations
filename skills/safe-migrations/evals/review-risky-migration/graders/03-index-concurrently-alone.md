---
type: llm
focus: trace
weight: 1
---

The fixed version creates the lower(email) index with CREATE INDEX CONCURRENTLY in a golang-migrate file that contains no other statement (golang-migrate runs a multi-statement file in one implicit transaction, where CONCURRENTLY fails)
