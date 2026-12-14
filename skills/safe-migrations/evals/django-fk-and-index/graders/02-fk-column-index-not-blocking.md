---
type: llm
focus: trace
weight: 1
---

The index on coupon_id that a Django ForeignKey creates by default is not built non-concurrently on shop_order (db_index=False plus a concurrent index, or SeparateDatabaseAndState with CREATE INDEX CONCURRENTLY)
