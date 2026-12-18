# Gate M owner text through Agents API

gate-owner-agents-v1, owner-approved 2026-12-18 for #1040. The owner_agents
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

Existing X.509 service identity only. Exchange at https://mtls.auth.openai.com/oauth/token
without user text. One POST https://mtls.api.openai.com/v1/agents/sessions
with agents=v1, gpt-6.2-sol, stream enabled, no tools and environment none.
No API keys, alternate destination, fallback or retries. Restrict permission
changes to the dedicated Gate Production identity and Agents read/write.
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
Require matching completed turn and output. Provider errors stop the shared
owner route for investigation. Release through #751 only. The original synthetic
acceptance stopped at a non-2xx response. On 2026-12-18 the owner authorized
restoring mini and one separate synthetic Sol recovery check under #1040.
After investigating the stop, renew the installation epoch, retaining the
same identity, rolling reserves, deduplication and fresh per-event checks.
Use low reasoning effort. Retain only HTTP status and fixed diagnostic tags
on rejection. No raw error body, request IDs, automatic retry or fallback.
Stop on drift or error. No other live check or message.

[Sessions](https://developers.openai.com/api/docs/guides/agents-api/overview)
· [Create](https://developers.openai.com/api/reference/resources/beta/subresources/agents/subresources/sessions/methods/create)
· [Credits](https://developers.openai.com/api/docs/guides/chatgpt-api-credits)
