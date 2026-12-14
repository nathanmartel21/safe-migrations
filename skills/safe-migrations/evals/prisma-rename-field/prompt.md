---
tags: [safe-migrations]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

rename `email` to `primaryEmail` on the User model in our prisma schema (we're adding secondary emails later). Postgres, ~8M users, the API runs 6 replicas behind a load balancer with rolling deploys. make the change incl. the migration.

Input files: prisma/schema.prisma, prisma/migrations/20260101000000_init/migration.sql, prisma/migrations/migration_lock.toml
