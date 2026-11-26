---
title: "Acme API Stripe webhook idempotency handoff"
project: acme
scope: acme-api
type: handoff
status: frozen
date: 2026-03-10
created: 2026-03-10
updated: 2026-03-10
task: "billing-migration-task"
parent_index: "[[00 Acme API Knowledge Base]]"
repos: [acme-api, acme-worker]
tags: [billing, webhooks]
---

# Acme API Stripe webhook idempotency handoff

Task contract: [[billing-migration-task]]. We implemented idempotent Stripe webhook ingestion (`StripeWebhookEvents`) and the `OutboxRetryWorker` loop on `feat/billing-v2`. Next step: run the 1,000-event replay test on staging and add dead-letter alerting.

## Overview

Goal: prevent duplicate subscription ledger entries when Stripe retries webhooks during transient worker restarts. Done means 1,000 replayed events produce exactly 1,000 ledger rows with zero deadlocks.

## Architecture

Stripe → `POST /webhooks/stripe` (`StripeWebhookController`) → `StripeWebhookSignatureValidator` → insert `StripeWebhookEvents` + `BillingOutboxEvents` in one DB transaction → `OutboxRetryWorker` (`FOR UPDATE SKIP LOCKED`) → `SubscriptionSyncService`.

## Decisions

- Use PostgreSQL `ON CONFLICT (event_id) DO NOTHING` instead of a distributed Redis lock so deduplication stays transactional with the outbox write.
- Cap retries at `MaxRetryCount = 5` before marking `Status = 'dead_letter'`.

## Implementation

Done (uncommitted on `feat/billing-v2`):
- `StripeWebhookController.cs` + `StripeWebhookSignatureValidator.cs`
- Migration `20260310_Add_BillingOutboxEvents`
- `OutboxRetryWorker.cs` with `SKIP LOCKED` batching

Not done:
- Dead-letter Slack alert hook
- Staging 1,000-event replay verification

## Repositories

- `acme-api` branch `feat/billing-v2` (dirty: controller, validator, migration)
- `acme-worker` branch `feat/billing-v2` (dirty: `OutboxRetryWorker.cs`)

## Verification

- `pytest` / unit tests: 28 passed, 0 failed.
- Staging replay: not run yet.

## Next actions

1. Run staging replay script with 1,000 duplicate `invoice.paid` payloads.
2. Wire dead-letter alert when `RetryCount >= 5`.
3. Commit `acme-api` and `acme-worker` after replay passes.

## Sources

- [[billing-migration-task]] — living migration contract.
- [[00 Acme API Knowledge Base]] — central architecture doc (§3 Webhook Idempotency Contract).
