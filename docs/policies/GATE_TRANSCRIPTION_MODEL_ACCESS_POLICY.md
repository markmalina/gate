# Gate transcription model-access policy

Version: `gate-transcription-model-access-v4`

Feature: bounded server-side voice and Dropbox phone-call transcription  
Status: owner-approved implementation and exact-call Production processing policy

## Pinned access

The deterministic skill pin is `model-access.lock`. Gate may send bounded audio
only to `POST https://api.openai.com/v1/audio/transcriptions` using the
server-side `OPENAI_API_KEY` and one of these immutable models:

- default: `gpt-4o-mini-transcribe`;
- isolated recovery: `gpt-4o-transcribe`.

The provider, endpoint and model allowlist are application-owned. User input
cannot select them. No tools, Responses conversation, provider memory,
background mode, file object, search, shell, MCP or automatic retry is allowed.

### Production X.509 workload identity

On 2026-11-21 Mark authorized certificate authentication for the existing Gate
Production project. The ordinary credential and endpoint remain available
when the certificate option is off, including for rollback.

When `OPENAI_TRANSCRIPTION_WIF_ENABLED=true`, the two bounded OpenAI
transcription adapters use `https://mtls.auth.openai.com/oauth/token` for
identity exchange without audio and send audio only to
`https://mtls.api.openai.com/v1/audio/transcriptions`. Both calls verify
the OpenAI server and present the same Gate client certificate.
The mapping is limited to the project service account. As of 2026-12-16 it
also grants Responses Write for the separately approved Gate owner tasks
policy (gate-owner-tasks-v2). Audio adapters remain audio-only.
The service cannot fall back to an API key when certificate mode is enabled.

Configure `OPENAI_TRANSCRIPTION_WIF_PROVIDER_ID` and
`OPENAI_TRANSCRIPTION_WIF_SERVICE_ACCOUNT_ID` on the Gate service.
Keep `OPENAI_TRANSCRIPTION_WIF_KEY_PEM` and its corresponding
`OPENAI_TRANSCRIPTION_WIF_CERT_PEM` in the service's protected configuration.
Rotate before certificate expiry. Disable project certificate enforcement and
disable the opt-in together when reverting to the previous configuration.
The model and existing admission, retention, and settlement rules still apply.

## Input, output and call bounds

- Telegram download limit remains 25 MiB.
- Dropbox call source limit is 100 MiB.
- Every provider upload is at most 25,000,000 bytes.
- Audio longer than three minutes or larger than the provider upload bound is
  decoded from a seekable temporary file into mono 16 kHz MP3 at 32 kbit/s,
  split into ordered three-minute parts, and checked for decodable frames and
  complete duration coverage before any provider request.
- One recording may contain at most 20 parts.
- Each part has one attempt with a 60-second timeout.
- A failure after any completed part is an unknown outcome and is not retried
  automatically.
- Ordered part text is joined into one transcript of at most 100,000
  characters; only the previous part's final 1,000 characters may be supplied
  as continuity context.
- Raw audio, transcript text, prompts, provider bodies and private identifiers
  are forbidden in logs, GitHub evidence and receipts.

## Cost and retention

Every recording reserves budget before the first provider request. The existing
reservation includes a 5,000 micro-USD minimum per provider part for fixed
request overhead; this is a temporary reservation, not a minimum charge.
Only provider-reported actual usage is settled, and the monthly ceiling is
checked before provider I/O even when that minimum applies. The existing
`telegram_connector / telegram_business` entitlement is the hard USD 8.00
monthly ceiling (`8,000,000` micro-USD), authorized for Gate #990 on
2026-12-12. This replaces the original #704 ceiling in all recovery paths. A reservation is settled from
provider-reported token usage, released only after a definite rejection, and
marked unknown after uncertain provider work. Duplicate reservation keys fail
closed.

Official OpenAI documentation rechecked on 2026-09-24 states that:

- the transcription endpoint accepts files up to 25 MB and recommends
  compression or chunks no larger than 25 MB for longer recordings;
- `/v1/audio/transcriptions` data is not used for training;
- abuse-monitoring retention is none;
- application-state retention is none;
- the endpoint is eligible for Zero Data Retention, but Gate does not claim
  that the account is provisioned for ZDR.

Sources:

- https://developers.openai.com/api/docs/guides/speech-to-text
- https://developers.openai.com/api/docs/guides/your-data

## Feature gate, failure and rollback

The Dropbox intake remains default-off through
`GATE_DROPBOX_CALL_INTAKE_ENABLED=false`. Missing credentials, malformed
configuration, unsupported media, a source or part limit breach, budget denial,
timeout, provider error, malformed response or unknown usage fails closed.
There is no outbound message or publication side effect.

Rollback disables Dropbox call intake and restores the last-known-good
Production revision recorded by the current execution. Stored source rows remain
durable for an explicitly authorized later recovery; no automatic provider
retry is introduced.

## Owner watch-note and private Mark addendum — 2026-10-05

Mark explicitly requested Galaxy Watch /Alpha/Voice → Gate transcription →
full transcript GitHub issue in private markmalina/mark, and confirmed continued
implementation at 19:42 MSK on 2026-10-05. This owner-private transport addition
reuses all v2 provider, model, timeout, part, budget and retention limits above.
It does not select a new provider/model or expand the USD 8 shared monthly ceiling.

The isolated feature is default-off (GATE_WATCH_VOICE_ENABLED=false) and requires
GATE_WATCH_VOICE_DATA_GATE_APPROVED, an exact configured owner workspace and
authenticated Dropbox account. Source is fixed /Alpha/Voice, at most 50 MiB
and 60 minutes for standard Watch recognition (owner request Gate #899,
2026-11-29). The separately authorized W1, :recovery1 and :postpayment1 paths
retain their 25 MiB source ceiling. The existing 25 MB per-provider-part,
20-part and shared monthly limits apply as before.
The fixed normal model is gpt-4o-mini-transcribe. No provider retry is added;
a crashed/uncertain claim is quarantined as unknown.

The prohibition on private text/audio in shared GitHub evidence still applies.
The explicit private data destination exception is full transcripts and source
metadata in markmalina/mark issues only, authenticated and verified private before
provider I/O. Raw audio remains in Gate's protected archive, never in GitHub.
No public audio links, company payload logs, other repositories, Telegram sends,
new bot, classifier or automatic execution of incoming tasks are authorized here.

Activation requires the exact released revision, applied additive schema,
server-side GitHub credential confined to Mark Issues, verified configured writer,
and recorded rollback. Initial live acceptance cap: one exact owner-selected
watch note, at most one transcription attempt per bounded part and one initial
issue plus required transcript continuation parts, zero Telegram sends.
No initial personal data/backfill is processed in the repository test stage.

## Private Mark Actions delivery addendum — 2026-10-06

The owner requested completion of Gate #731/resources #4 and delegated this
bounded successor. This alternative to a persistent Mark token is default-off
through `GATE_WATCH_VOICE_MARK_OIDC_ENABLED=false`. It preserves every v2 model,
endpoint, media, duration, part, timeout, retention and shared USD 8 budget bound.

One authenticated private `markmalina/mark` main workflow provides its automatic
job token in a request header. Gate verifies exact GitHub OIDC issuer/audience,
RS256 signature, immutable repository and owner IDs, private visibility, main,
exact pinned workflow bytes, current main revision and one current run attempt.
The repository-scoped job token remains request-local; it is never persisted,
logged or transported elsewhere. Private repository metadata and exact approved
private binding are verified before Dropbox audio or any transcription I/O.

The fixed private binding selects one exact owner note for initial acceptance.
A later owner-approved `future-only` binding requires its delivered initial
receipt and existing Dropbox cursor; a durable cutover excludes every preexisting
archive/queued note. There is no historical import, classifier or arbitrary
client-selected repository/workspace/source/URL. One fresh run consumes a durable
hash-only replay claim before effects and processes at most one note plus one
publication part. Unknown provider work is not retried; unknown GitHub work is
read-reconciled and never blindly posted again. Zero Telegram sends.

The ordinary persistent-token worker remains off in this mode. The job token
may create full-transcript issues/comments only in private `markmalina/mark`,
validated with exact `github-actions[bot]` writer/body receipts. Runner responses
contain only bounded counts/enums; original audio and full receipt remain in the
protected Gate archive. First-note live acceptance and a verified deployed
revision/schema remain mandatory; synthetic tests are not product acceptance.

The pinned skill SHA was verified exactly on 2026-10-06. Official OpenAI speech,
data-controls and pricing documentation were rechecked: supported model and
25 MB upload/chunk limits persist; estimated mini-transcribe price remains
USD 0.003/minute. This does not alter the hard shared monthly budget or claim
account-level ZDR provisioning.

## One owner-authorized same-note quota probe — 2026-10-06

At 19:14 MSK on 2026-10-06 Mark explicitly requested checking current provider
quota by transcribing the existing archived note and completing its private
Mark task. This supersedes the earlier prerequisite for a factual restoration
confirmation. The authorization is to observe readiness, not to assert that
quota is restored. Historical `insufficient_quota` was proven by the registered
typed read-only Ops diagnostic. No payment, credential/provider change, billing
mutation, automatic retry or different-source substitution is included.

The new protected private binding `scope=initial-quota-probe` requires
`owner_quota_probe=true`, a valid `authorized_at` after the original attempt,
and the same exact source/event/hash/error with historical
`provider_cause=insufficient_quota`. Existing initial/future bindings do not
activate this probe. The unchanged private Mark OIDC/current-main/workflow/token
preflight precedes one permanent per-note claim. Only an archived note with a
definitely rejected first attempt and matched released original reservation is
eligible. Unknown work, existing transcript/publication, foreign scope and
archive mismatch fail closed. The original error, model, attempt, reservation
and immutable source remain preserved; fresh workflow/config revisions never
extend the one-shot cap. The journal records authorization kind and time, not
an unverified restoration time.

The isolated attempt uses only already-pinned `gpt-4o-transcribe`, the same
endpoint/server credential, one normalized part, one 60-second request, 25 MB
upload, 100,000-character output and zero automatic retries. A new suffixed
reservation uses the same hard shared USD8 current-month entitlement and actual
usage settlement. Unknown work stays quarantined. Readiness is derived solely
from this attempt: success, typed quota rejection, rate limitation, unknown or
not established; success is not a global account/budget guarantee.

Successful text uses only the existing private Mark outbox, one publication
part per fresh run, including read-only reconciliation of unknown publication.
Raw audio stays protected in Gate; zero Telegram messages. Default/future watch
transcription remains `gpt-4o-mini-transcribe`. Official OpenAI speech, pricing
and retention documentation was rechecked on 2026-10-06: model/endpoint/media
bounds and retention rules persist; isolated estimated price is USD0.006/minute
(input USD2.50/output USD10 per million tokens). Typed429 mapping uses only safe
error enums, never provider messages/bodies. Policy v2 and skill/lock pins remain.
The reviewed private caller may also run from the exact newly created owner
comment `/gate-watch-voice drain` on private Mark control issue #47, excluding
pull requests. Gate allows `issue_comment` only with the immutable owner actor
ID. A local event-file check enforces case-sensitive command equality before
the authentication step; the GitHub expression guard alone ignores case.
Current-main/run/attempt/private-repository/OIDC/workflow-byte verification
and the empty request body remain mandatory. The comment trigger adds no
provider calls beyond the permanent same-note cap, no arbitrary selector,
no credentials, no new scheduled automation and no automatic retry.

## One separate post-payment continuation — 2026-10-07

Mark reported API funding at 2026-10-07T14:23:37Z and retained his explicit
instruction to complete the same archived note and private Mark delivery.
This authorizes one separate bounded continuation; it does not reset the
consumed recovery1 claim or assert that the server credential's organization
matches the funded account. Readiness is established only by this attempt.

The closed private binding `scope=initial-post-payment` requires
`owner_post_payment=true`, that actual `authorized_at` after recovery1 completed,
the same exact file/revision/event/audio hash, the typed prior quota error and
historically diagnosed `provider_cause=credit_balance_exhausted`. No model,
endpoint, repository, workspace, payment payload or attempt number is a selector.
The existing private-repository/current-main/run/workflow/OIDC/token preflight
and empty request body remain unchanged.

Only a definitely rejected quota recovery1 with its exact released reservation
and released original reservation in the same current month is eligible.
Unknown, pending, settled, foreign, changed-archive, already transcribed or
published work is denied before provider I/O. Additive migration
`0115_watch_voice_post_payment` creates one permanent successor claim per note,
committed before I/O. Original bytes, initial audit, recovery1 journal and both
prior reservations remain intact. Old bindings become a no-op once this claim
exists; new SHA/run/config changes never replenish either cap.

The fixed `:postpayment1` reservation uses the same shared USD8 entitlement,
isolated `gpt-4o-transcribe`, one normalized part, 25 MB upload, 60 seconds,
100,000-character output and zero automatic retries. Definite refusal releases
its reservation; uncertain work remains quarantined and consumes the grant.
Success settles actual provider usage and uses only the existing private Mark
outbox/reconciliation. No credential, billing, model, provider or retention
configuration changes and zero Telegram sends are included.

Protected receipts keep historical recovery1 readiness separate from this
continuation. Only after accepted initial delivery may `future-only` activate.
Its durable cutover excludes Dropbox entries with `server_modified` at or before
the watermark before download and excludes stored notes whose Dropbox timestamp
is not later, even when Gate received them after cutover. Replays do not move
the watermark; excluded delta pages still advance the existing cursor. No
historical backfill or additional automation is authorized by this addition.


## Owner Watch transcription in Gate — 2026-11-22

The owner approved the Watch-only event path: authenticated Dropbox
`/Alpha/Voice` → owner-scoped Gate archive → existing OpenAI X.509 speech
service → transcript in protected Gate. It is default-off. This path uses the
owner data-gate, the configured Dropbox account and workspace, the protected
Gate archive, and an explicit server-side admission. It has no GitHub check or
publication authority. The earlier rules for private Mark delivery continue
to govern the separate paths that deliver there.

The audio scope, endpoint, approved model, retention, shared USD 8 budget,
part/timeout bounds and durable at-most-once claim remain those in this
policy and `model-access.lock`. The initial admission is the first new
owner-created short test recording after the configured UTC cutoff. It
remains a single recording even after completion, rejection, or an uncertain
effect. The owner will record a short non-sensitive phrase when readiness is
confirmed. After acceptance, live admission selects later webhook-archived
recordings and may separately name an exact approved backlog. No automatic
provider retry or fallback is added.

## GPT Transcribe one-recording Watch canary

Gate #859 prepares a disabled-by-default canary for `gpt-transcribe`. Apply an
exact owner release and recording grant before setting
`GATE_WATCH_GPT_TRANSCRIBE_CANARY` as a separate protected JSON variable on
the existing Watch live runtime. Its fields are an ISO-8601 UTC `after`, the exact synthetic filename
`gate-gpt-transcribe-canary-<12 lowercase hex>.m4a` and its exact SHA-256.
The first matching revision in the configured owner archive consumes the grant.
Later revisions and replays cannot dispatch another request. The dedicated
filename prefix is reserved by the Watch webhook worker, including with the
canary variable unset. Other Watch records, Calls, Telegram and recovery use their existing
allowlist. No live model switch or backlog operation is authorized here.

Only the existing OpenAI certificate identity and fixed mTLS Audio
Transcriptions endpoint are allowed. The source is at most 2,000,000 bytes and
30 seconds, the response at most 262,144 bytes, with one normalized part, one
60-second request, zero retries and no API-key fallback. The existing provider
retention and data restrictions apply. Roll back by removing the canary grant
after reviewing its terminal result. Do not reset or
replay a claimed record or change the credential or provider configuration.

The canary uses the existing monthly hard ceiling of USD 8 and single-part
reservation floor of 5,000 micro-USD. Settle by provider-reported
`usage.type=duration` with positive finite `seconds` at most 31 (one second of
provider rounding margin), at USD 0.0045/minute. Round the micro-USD total and
ledger seconds up separately. An invalid or unknown usage response stays
unknown, with no repeat. Verify access, provider billing and these limits on
one synthetic recording before any live model rollout.

Sources checked 2026-11-22:
https://developers.openai.com/api/docs/models/gpt-transcribe,
https://developers.openai.com/api/reference/resources/audio/subresources/transcriptions/methods/create,
https://developers.openai.com/api/docs/guides/your-data.

### Exact public recording for a quality comparison

The owner-requested comparison in Gate #859 uses one 159.48-second M4A
derived from the public-domain 1908 phonograph recording by Leo Tolstoy.
The locked SHA-256 in `watch_model_quality_benchmark` is the only input for
which the source duration limit is 165 seconds and the reported-duration
limit is 166 seconds. Activate only through the exact owner-approved canary
grant. The destination, existing shared USD 8 budget, charge rate,
response bounds, one-part, one-call and zero-retry rules are the same as the
short canary. The OpenAI adapter rejects any additional parts before provider
I/O. A normally admitted mini run on the same bytes is the comparison base.

Source: https://commons.wikimedia.org/wiki/File:Tolstoy_Vremya_prishlo.ogg

## Additional Production controls for Gate #990

The project ceiling is USD 20 per UTC calendar month. Provider enforcement can
lag. Before each paid upload the Production runtime locks the installation
workspace, counts outstanding project holds including earlier months, and
reserves the maximum for one part. The admission stop is USD 18. The speech,
archive and other allocations are USD 8, 2 and 8 respectively. Existing lower
entitlements still apply. The other allocation is inactive. Unmetered provider
paths are closed in Production. The separate canary remains unavailable.
The project guard cannot authorize any recording, retry, delivery or model.

Project holds use the isolated openai_project scope. They must never be added
to connector costs. Only the original connector writes usage and ledger entries.
The first project hold sets the cutover. For admission only, pre-cutover
settlements and unknown outcomes for this month carry a conservative 12/5
buffer (largest audio to text input rate ratio). This is not a historical
expense adjustment. Reconcile invoices using the provider's Costs export.

The audio, input text and output text rates in USD per million tokens are
3 / 1.25 / 5 for mini and 6 / 2.50 / 10 for full, from the project Costs
line items reviewed on 2026-12-12. Round up once per response to micro-USD.
Missing optional input details use the audio upper bound. Inconsistent splits
keep the hold. Unknown outcomes and orphaned holds require reconciliation.
A price overflow blocks further admission. Model context and output bounds
are 16,000 and 2,000 tokens respectively. See the [mini](https://developers.openai.com/api/docs/models/gpt-4o-mini-transcribe)
and [full](https://developers.openai.com/api/docs/models/gpt-4o-transcribe) references.

The owner status inventory counts unresolved candidates within the configured
accounts and intake project, grouped by source and deduplicated within each.
It reads metadata only. Duration estimates and initial reservations are
planning inputs. They confer no permission to transmit or replay an archive.

## December reconciliation and bounded incident recovery (#990, v4)

The shared connector cap is USD 8 per month including recoveries. The separate
project archive bucket remains USD 2 including outstanding holds. Project STOP
and HARD stay unchanged. Daily UTC totals count settled project parts by
dispatch date once. The cutover day (2026-12-12 UTC) is partial. Reconcile
complete days against the matching project in the provider's Spend dashboard.
No organization admin credential is installed in Gate.

A typed credit_balance_exhausted 429 permits one fixed private bot alert to
the verified owner chat of the active RU installation. The durable claim
precedes sending. A later successful project settlement rearms this alarm.
Neither rate limits nor a project spending cap trigger this notification.

The incident runner is off by default. Only a separate owner-approved server
grant for the December 12 snapshot may select the 4 Watch notes alone or the
entire measured 127-item set (217 planned parts). Reject changed counts,
duration totals, duplicate digests, unknown outcomes and later records. Verify
the stored bytes, scope and missing transcript again before processing.
Only mini using the existing certificate identity is eligible. Claim each
item durably before dispatch. Stop on failure or uncertainty, with no retry,
publication, outbox restart or automatic renewal. The batch cannot start after
December 14 UTC. Use the private aggregate outcomes to check progress. Retain
the claim history on rollback. Reverting code alone does not lower a migrated
entitlement; restore the prior ceiling separately if a rollback is required.
