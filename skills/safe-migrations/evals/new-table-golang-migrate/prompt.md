---
tags: [safe-migrations]
max_turns: 40
timeout_seconds: 900
allowed_tools: [Read, Glob, Grep, Skill, Write, Edit, Bash]
---

add a golang-migrate migration (next number) that creates a webhook_deliveries table: bigint identity id, endpoint_id FK to webhook_endpoints, payload jsonb, status text (pending/sent/failed), attempts int default 0, created_at, sent_at. needs indexes on endpoint_id and on (status, created_at). postgres 16. webhook_endpoints is small (~2k rows).

Input files: migrations/000041_create_webhook_endpoints.up.sql, migrations/000041_create_webhook_endpoints.down.sql
