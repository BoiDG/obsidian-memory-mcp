---
title: "Acme API Knowledge Base"
project: acme
scope: acme-api
type: kb
date: 2026-03-01
updated: 2026-03-10
repos: [acme-api, acme-worker]
tags: [architecture, billing, api]
---

# Acme API Knowledge Base (Central)

> **Living doc — update this file on every core architecture or contract change.** Session handoffs below are frozen snapshots; this file is the current truth.

## 1. Linked Session Handoffs

| Date | Summary | Note |
|---|---|---|
| 2026-03-10 | Stripe webhook idempotency + outbox worker | [[2026-03-10-1430-stripe-webhook-handoff]] |

## 2. System Architecture

`acme-api` serves REST/GraphQL endpoints and writes domain events into `BillingOutboxEvents`. `acme-worker` polls the outbox table and reconciles Stripe subscriptions asynchronously.

- Active multi-session task: [[billing-migration-task]]

## 3. Webhook Idempotency Contract

Every inbound Stripe webhook is verified with `StripeWebhookSignatureValidator` and deduplicated using a unique index on `StripeWebhookEvents.EventId` (`ux_stripe_webhook_event_id`).

- Duplicate deliveries return HTTP `200 OK` without re-enqueuing `BillingOutboxEvents`.
- Transient downstream failures leave `ProcessedAt = NULL` so `OutboxRetryWorker` retries with exponential backoff (max 5 attempts).

## 4. Database Migrations

- `20260309_Add_StripeWebhookEvents` — applied on staging and production.
- `20260310_Add_BillingOutboxEvents` — applied on staging; pending production deploy.
