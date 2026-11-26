---
title: "Web App silent token refresh handoff"
project: acme
scope: web-app
type: handoff
status: frozen
date: 2026-03-12
created: 2026-03-12
updated: 2026-03-12
parent_index: "[[WEB-APP]]"
repos: [acme-web]
tags: [frontend, auth]
---

# Web App silent token refresh handoff

Deduplicated concurrent 401 refresh calls in `authFetchClient.ts` using a shared in-flight promise (`refreshPromiseSingleton`).

## Decisions

- Queue all concurrent 401 requests behind one `POST /auth/refresh` promise rather than forcing logout on the second failed request.

## Next actions

1. Add Playwright regression test for 5 parallel API calls on expired JWT.
