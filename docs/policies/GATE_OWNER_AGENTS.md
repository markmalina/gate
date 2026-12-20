# Gate M owner text through Agents API

gate-owner-agents-v3, owner-approved 2026-12-19 MSK for #1040. The owner_agents
entry in model-access.lock inherits the existing pinned model access skill.
This is a narrow opt-in exception to the stateless owner_tasks policy.
The default remains the existing Responses mini route. No background jobs.

Only the personal OAuth owner in the registered Gate Production installation
can explicitly request Sol through Work. Use a fresh Work event and the
same verified bonus check as [owner tasks](GATE_OWNER_TASKS.md). Only after
verified submit gate_owner_api_task once with the exact prefix `/agent-sol `
followed by the owner's new text. The prefix is removed before dispatch.
No Telegram agent dispatch, files, tools, business history, third-party data
or secrets. Return plain text to Work and treat it as untrusted. Never act on it.
Absent configuration, failed admission or invalid task must not route to Sol.

Use only the dedicated Gate Agents project in Personal. Verify the enforced
USD 5 monthly limit and Sol-only access. The restricted project key has only
Agents read/write and is supplied as a protected GATE_AGENTS_API_KEY in Railway.
Verify the key belongs to Gate Agents in Personal before installing it.
The project-scoped Bearer key selects the project. Omit optional legacy
organization and project routing headers. The local organization check for
the fresh bonus grant is unchanged. Never use a default or legacy key.
One POST https://us.api.openai.com/v1/agents/sessions with agents=v1,
gpt-6.2-sol, stream enabled, no tools and environment none. The US project
requires this regional host. No redirects, fallback, token exchange or retries.
Gate Production and its X.509 mini transport are independent.
US processing and session storage, no ZDR. Expire after 15 inactive minutes.
Physical deletion can lag and separate abuse monitoring rules can apply.
No application storage of session IDs, prompts, model output or credentials
in the task ledger. No resume or retrieval.

Maximum input 8192 UTF-8 bytes, accepted answer 16384 bytes, stream 262144
bytes. One 60 second local deadline including authentication. These are client
bounds, not a provider generation cap. Reserve USD 0.05 under the same lock
and 70 minute accounting as #1025. Send spend_control.limit=5 cents, which
is best effort and may overshoot. No paid budget. Require a single verified
subscription grant, no other balance or auto-reload, at least USD 5 reserve
and no concurrent risk of depletion. The billing observation is not atomic.
A timeout can leave a turn running. Never repeat an uncertain request.
Require matching completed turn and output. Access rejections (401/403) stop the
affected route. Tagged billing failures, uncertain outcomes and legacy stops
remain shared. No reset of rolling reserves, deduplication or per-event checks.
Release through #751 only. On 2026-12-19 MSK the owner approved
one new synthetic Work test after an authentication rejection. Acknowledge
only the confirmed Work Sol HTTP 401 at 2026-12-18T20:48:21.554402Z.
Keep the original ledger entry, existing claims and every other stop.
No general reset or exception for a subsequent refusal.
Use low reasoning effort. Retain only HTTP status and fixed diagnostic tags
on rejection. No raw error body, request IDs, automatic retry or fallback.
Stop on drift or error. No other live check or message.

[Sessions](https://developers.openai.com/api/docs/guides/agents-api/overview)
· [Create](https://developers.openai.com/api/reference/resources/beta/subresources/agents/subresources/sessions/methods/create)
· [Credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)
