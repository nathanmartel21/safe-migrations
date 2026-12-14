---
tags: [safe-migrations]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

can you review this migration before I merge it? it runs automatically on deploy (we use golang-migrate) against prod: postgres 15, users has ~40M rows, orders ~300M. we do rolling deploys on k8s with 12 pods. tell me what's wrong if anything and give me a fixed version I can ship.

Input files: migrations/20261210093000_users_billing.up.sql, migrations/20261210093000_users_billing.down.sql
