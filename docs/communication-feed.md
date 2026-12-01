# Лента — owner communication feed

`Лента` is the owner-facing chronological projection of communication facts already
durably held by Gate.

## Read selector

Use the existing read-only `gate_get_reply_context` MCP tool with:

```json
{"task_id":"feed:day:2026-07-25","limit":200}
```

`lenta:day:YYYY-MM-DD` is an equivalent selector. The day boundary currently uses
`Europe/Berlin` and is returned explicitly in every response.

## Sources

The first projection combines:

- canonical Telegram messages from both owner accounts;
- persisted Telegram voice transcripts, deduplicated against their corresponding
  message identity;
- persisted phone-call transcripts from the bounded Dropbox call intake.

Every event keeps its exact source time, account/source label, medium, direction,
participants and an opaque durable source reference.

## Semantic boundary

Gate exposes `semantic_input_private` only inside the owner-scoped read result so the
calling Alfa/ChatGPT layer can derive meaning. The default presentation must:

1. write a concise semantic summary instead of quoting the source;
2. retain whether the original was text, voice or a call;
3. retain source account, direction, participants and timestamp;
4. treat one phone call as one event with positions, agreements and unresolved items;
5. never put message text, transcripts, audio, chat IDs or person payloads into GitHub,
   logs, CI evidence or deployment receipts.

Gate owns durable facts and provenance. Relations owns normalized person identity.
Alfa owns semantic interpretation, importance, commitments and follow-up extraction.

For Telegram text, `source_ready` includes ordinary text, captions and the
visible text of Rich messages in original block order. `no_text` means a
matching event has no textual body, for example a sticker. `source_unavailable`
means Gate lacks a matching source with identifiable content.
`processing_failed` means the stored Rich content cannot be rendered in full.
`transcript_pending` is reserved for the voice and call projections.

### Phone-call participant lookup in Work

Use only a phone number explicitly present in an authorized source for the selected
call. The current Calls feed provides a recording reference, timestamps and
transcript status. It has no source phone-number field. A transcript, a name in the
request and a guessed number cannot supply that source field.

- Use the requesting user's Google Contacts connection. A search by the name in the
  request can find candidates. Look up the source phone number directly to check all
  matching contacts, including those outside the name search.
- Confirm identity only when exactly one distinct contact matches the full normalized
  source number, including country code. Ignore formatting differences. Compare the
  entire number and use a country code only when it can be determined from the source.
- If the source number is missing, no contact matches, several contacts match, or an
  unavailable or incomplete lookup prevents checking uniqueness, say that identity
  is unconfirmed. Attribute a correction from the requesting user to that user and
  keep the contact verification status explicit.

Keep address-book access and lookup results in Work. Gate supplies source facts.
Keep private numbers and contact data out of GitHub and diagnostics.

## Safety

The selector is read-only and reuses `gate:inbox:read`. It does not add a tool or OAuth
scope, call Telegram/OpenAI/Dropbox, change Telegram read state, send a message or mutate
communication records.
