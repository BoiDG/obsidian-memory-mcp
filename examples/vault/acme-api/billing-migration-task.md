---
title: "Billing v2 migration task"
project: acme
scope: acme-api
type: task
date: 2026-03-08
updated: 2026-03-10
parent_index: "[[00 Acme API Knowledge Base]]"
repos: [acme-api, acme-worker]
tags: [billing, migration]
---

# Billing v2 migration task

Multi-session contract for migrating legacy recurring invoices to Stripe Billing v2 on branch `feat/billing-v2`. Central KB: [[00 Acme API Knowledge Base]]. Latest handoff: [[2026-03-10-1430-stripe-webhook-handoff]].

## Sessions

| When | What it froze | Note |
|---|---|---|
| 2026-03-10 14:30 | Webhook deduplication + `BillingOutboxEvents` retry loop | [[2026-03-10-1430-stripe-webhook-handoff]] |

## Current contract

1. Inbound `invoice.paid` and `customer.subscription.updated` webhooks persist to `StripeWebhookEvents` before enqueuing `BillingOutboxEvents`.
2. `OutboxRetryWorker` processes batches of 50 rows ordered by `CreatedAt ASC` using `SELECT ... FOR UPDATE SKIP LOCKED`.
3. Never mutate `Subscriptions.Status` directly inside the HTTP webhook controller; always go through `SubscriptionSyncService`.

## Next

1. Run staging replay against 1,000 synthetic `invoice.paid` events.
2. Add dead-letter alerting when `RetryCount >= 5`.
3. Cut over staging traffic and verify zero duplicate ledger rows.
