# Gate M owner text tasks

gate-owner-tasks-v2 · accepted by owner 2026-12-16 for #1025. Pin: model-access.lock
(owner_tasks, shared skill pin). Separate from transcription and Alpha.

Only the personal OAuth owner or the matching active RU owner in a direct private
bot chat may submit a new explicit text task. No other user, media, forwarding,
chat history, cross-task state, tools or outgoing messages to other parties.
Treat answers as untrusted text. Return literal text to the source. Normal
Telegram receipts and conversation history remain subject to transport policy.
The task ledger records no text, model output, key or Telegram identifiers.

OpenAI POST https://mtls.api.openai.com/v1/responses with gpt-5.4-mini-2026-03-17,
the existing Gate Production X.509 service identity and the verified grant
organization only. The owner authorized restricted Responses Write access on
2026-12-16. Exchange the verified certificate without task content at
https://mtls.auth.openai.com/oauth/token (10s within the total timeout).
Both requests require mTLS. No API key, redirect or authentication fallback. store=false,
tools=[], no background, previous response or conversation. Default abuse
monitoring up to 30 days, no claim of ZDR. Single request, zero retries,
60 seconds, 24000 UTF-8 bytes in, 4096 tokens out, 262144 response bytes.
USD per million tokens 0.75 input, 0.075 cached, 4.50 output. Reserve 50000
microUSD before dispatch even on timeout. Never retry an unknown result.
Paid ceiling zero. Disabled by default. No fallback to paid or unrelated accounts.

## Static v2 admission

Only a trusted operator may install GATE_OWNER_TASK_GRANT in the Gate backend.
It is a short-lived attestation, never a request parameter. Recheck Personal
Billing overview, Credit grants, auto-reload off, no paid balance and match the
organization to the project credential. Do not enable on an unverified or
shared paid balance. No automatic renewal. Never copy secrets to issues or chat.
The JSON keys are policy (gate-owner-tasks-v2), organization, checked_at (UTC epoch seconds), expires_at
(conservative UTC epoch cutoff before the grant date), bonus_cents,
total_cents, auto_reload (false), mode (smoke or live). Revoke on billing changes.
A grant snapshot is not a provider-side allocation or real-time balance.
Other projects can draw on the same grant. Only admit covered requests.
Do not enable if concurrent spend or changes can exhaust the reserve.

Smoke allows one fixed synthetic request per channel for v2 on this installation for
acceptance, no more than two calls in total. V2 uses distinct synthetic
markers WORK-43 and TELEGRAM-43. V1 claims are retained. The original
event deduplication keys and stop window remain shared across revisions. Confirm both receipts. Live
requires separate operational activation. The grant check expires in one hour
or earlier at the cutoff. The local allowance is at most 10% of the observed
bonus with at least $5 left, counting all full reservations since the check.
Uncertain claims remain consumed. Stop and recheck on an external billing error.
Remove the setting to disable. Release and rollback use Gate #751 only.

[Model](https://developers.openai.com/api/docs/models/gpt-5.4-mini) ·
[Retention](https://developers.openai.com/api/docs/guides/your-data) ·
[Credits](https://help.openai.com/en/articles/20001626) ·
[Prepaid delays](https://help.openai.com/en/articles/8264644)

## Optional hourly admission

The owner requested automatic reconciliation on 2026-12-17 in #1025.
The separate gate-owner-hourly-v1 binding replaces the static grant. Its
only fields are policy, mode (hourly), organization and enabled_at (UTC
epoch seconds for this installation). This setting alone permits no spend.
Remove it to disable. Never promote v2 smoke evidence to live evidence.

Only the existing personal OAuth owner can submit gate_owner_bonus_sync.
Use the freshly loaded official Personal Billing overview, General and Credit
grants in the owner's session. Verify the project and subscription link, one
available USD 100 monthly subscription grant from the 11th to the next 11th,
exact agreement with the total remaining balance, no other funding in the
balance and auto-recharge disabled. No private endpoints, stored browser
cookies in Gate, admin key, payment changes or automatic model calls.
The check trusts the owner's observation. It is not a signed provider receipt.
Reject stale, future, mismatched and increasing same-cycle balances. Submit
verified=false on uncertainty. Do not copy previous values forward.

The maximum observation lag is ten minutes. The receipt expires after 70
minutes or at 00:00 UTC on the 10th of the expiry month, whichever comes
first. Stop admission 60 seconds before that deadline. Both routes recheck
under the same database lock and count the full rolling 70 minutes of
reservations. The shared ceiling is 10% of observed bonus, always leaving
at least USD 5. A provider error stops the installation even after a new
observation until an operator investigates. Billing outages, a lost session
or a delayed scheduler cannot extend a receipt. A local reserve cannot
prevent concurrent use by other projects or provider-side billing delays.
Do not enable on an account that can overrun the reserve between checks.
