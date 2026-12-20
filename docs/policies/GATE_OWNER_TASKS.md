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

## Admission on demand, 18 December 2026, #1025

The owner withdrew standing hourly admission. Scheduled Work is paused. The
existing gate-owner-hourly-v1 installation binding ("hourly", organization,
enabled_at) is retained only for identity and rolling stop compatibility. It
grants no calls. Old unbound observations and static live grants fail closed.
Static smoke remains limited to the two already used v2 markers and the
original restricted operator configuration. No new smoke or paid authority.

For each explicit task use the owner's OAuth Work session. Generate a fresh
UUIDv4 for Work, or use the owner's explicit one-time Telegram ticket for
route telegram. Check Personal in General, Billing overview and Credit grants
on platform.openai.com immediately before dispatch. Confirm Gate Production,
subscription linked, recharge disabled, no other available funds, one USD 100
subscription grant from the 11th to the next 11th, and matching total,
remaining bonus and next expiry amount/date. Never read credentials, cookies
or private endpoints. Never use task-provided or remembered values. Submit
gate_owner_bonus_sync with the event and route. On failure suspend with
verified=false. Only after verified, call gate_owner_api_task once with the
same event and task (Work) or telegram=true without task (Telegram).
Reject observations 120 seconds old at dispatch, increasing balances in-cycle,
replays, other events, channels or installations. Stop at least 60 seconds
before 00:00 UTC on the 10th of the expiry month. A newer observation
supersedes the previous one. Do not retry a provider call.

Telegram cannot read the billing UI itself. A validated private RU /api
request issues a ticket bound to its existing immutable business receipt,
valid for 15 minutes. Its owner passes the bot's short request to Work.
Revalidate sender, chat, bot, original command and ticket before execution.
The original answer goes only to that private chat. Neither the sync tool nor
the receipt notification invokes a model. No second stored copy of the task.
Unknown delivery is not retried. Expired tickets require a new explicit task.

Same advisory lock for Work, Telegram and sync. Reserve the full USD 0.05 per
attempt for 70 minutes, capped at 10% of observed funds with at least USD 5
left. This accounting window does not authorize reuse of an observation.
Access rejection (HTTP 401/403) stops the affected project until investigated.
Tagged billing failures, uncertain outcomes and legacy stops block both
projects. See [Work Sol](GATE_OWNER_AGENTS.md) for the separate US project. Source is a trusted
owner billing observation, not a provider-side allocation. Billing may lag,
and other projects can spend concurrently. Do not admit if these conditions
can exhaust the reserve. Release and rollback through Gate #751 only.
Keep the scheduler off during rollback and suspend any outstanding admission.

[Model](https://developers.openai.com/api/docs/models/gpt-5.4-mini) ·
[Retention](https://developers.openai.com/api/docs/guides/your-data) ·
[Credits](https://help.openai.com/en/articles/20001626) ·
[Prepaid delays](https://help.openai.com/en/articles/8264644)
