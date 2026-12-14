---
tags: [safe-migrations]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

I need to add a nullable `coupon` foreign key on Order (to the existing Coupon model) plus a composite index on (customer, created_at) for the order history page. Postgres 16 in prod, the shop_order table is ~120M rows and gets a few hundred writes/sec, so no downtime please. Update shop/models.py and write the migration(s) in shop/migrations/.

Input files: shop/models.py, shop/__init__.py, shop/migrations/__init__.py, shop/migrations/0001_initial.py
