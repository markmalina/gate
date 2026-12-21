# Telegram custom emoji from Work

Use only when requested. A plain message stays literal. Never append a signature by default.

For Gate Business use `gate_save_reply_draft`. For personal messages use
`gate_mtproto_text_prepare` with the selected account and exact peer. Both accept
`text_format=markdown` and the following names between colons.

| Token | Artwork |
| --- | --- |
| `:murmalina_heart:` | Original handwritten heart |
| `:murmalina_heart_outline:` | Green outline |
| `:murmalina_m:` | Raspberry script M |
| `:murmalina_signature:` | Previous M with the outline heart |
| `:murmalina_short_signature:` | Approved short signature, handwritten M and crossed-tail heart as one emoji (✍️) |

For «короткая подпись Мурмалины» use `:murmalina_short_signature:` alone.
For an opening heart with crossed tails use `:murmalina_heart:`.

```text
:murmalina_heart: Example :murmalina_short_signature:
```

Example with two separate glyphs and a thin space (U+2009)

```text
:murmalina_heart_outline: **Example** :murmalina_m: :murmalina_heart_outline:
```

## New emoji without a Gate release

[Specification and acceptance plan](EMOJI_CATALOG.md)

Use the owner connection in Work. No deployment, settings edit or restart is
needed after @Stickers adds an item to [MurMalinaHeart](https://t.me/addemoji/MurMalinaHeart).

1. Call `gate_emoji_catalog` with `{}`. Follow `next_offset` as `offset` until
   null. Each supported item has a decimal string ID, actual fallback, names,
   an exact Markdown token and, when unique, a symbol token. Check `skipped`
   and `unavailable_names`. If Telegram is still distributing an upload,
   check the list later. Do not upload it twice.
2. Use the exact `token` for ambiguous symbols or `:murmalina_✍️:` to select by
   unique fallback. If the owner describes a drawing and the matching item
   is uncertain, use the ID from an existing message or clarify the choice.
   Never assume set order or invent an ID.
3. Only when the owner asks for a permanent name, call `gate_emoji_bind` with
   `{"name":"murmalina_sun","custom_emoji_id":"1234567890123456789"}`, replacing
   the sample ID with the exact string from the list. Use lowercase ASCII,
   a letter after `murmalina_`, then letters, digits or underscores, at most
   48 characters after the prefix. The five original names and `id_` are reserved.
   `created` and `unchanged` confirm the mapping. On conflict choose another
   name with the owner. If uncertain, re-read the list before taking action.
4. Insert `:murmalina_sun:` anywhere in Markdown. Check the preview and
   exact recipient before sending. Binding never sends or publishes anything.

The catalog and binding tools use personal owner OAuth, the configured owner
subject, workspace and RU account. Each name decision is one immutable audit
receipt with a deterministic primary key. Retain `gate.emoji.bind.v1` events
in backups and during log maintenance. The storage key includes the workspace,
pack and name. Registration writes neither a message nor a Telegram credential.
The five compatibility names still select by unique fallback. A registered
name selects only its bound ID. If the ID disappears the name stays reserved.
Reject duplicate IDs and unsupported, animated, video or adaptive artwork.
A live lookup sends only the fixed set name to Telegram, once per preview.
On a lookup failure do not silently substitute Unicode. If an existing client
has an older tool list, the dynamic symbol and exact ID tokens still work
through the existing Markdown preparation tools.

No lookup occurs at dispatch. The prepared entities contain the
actual decimal document IDs as strings. Check the preview and obtain approval
for its exact sender, target and content. Use the existing hash or approval
token. An unknown outcome requires reading the receipt and history before any
further action. A bot may lack rights to send custom emoji on a Business
connection. Never substitute plain text or change sender without authorization.

For any known document use `![💚](tg://emoji?id=DOCUMENT_ID)` in Markdown.
Replace the fallback with the document's own emoji. In MTProto entities use
`type=custom_emoji`, `custom_emoji_id`, `offset` and `length` in UTF-16 code
units. A rich_text run takes `text` containing the fallback and `custom_emoji_id`.
A Business rich inline object takes `type=custom_emoji`, `alternative_text` and
`custom_emoji_id`. Keep IDs as strings, including in JavaScript.

Read the exact `message_ref` via `gate_mtproto_messages` with `owner_view=true`.
Compare text, every custom emoji ID and its covered UTF-16 range. Business
`gate_get_reply_context` includes visible emoji entities for matching receipts.
The plain fallback alone does not prove delivery of the custom artwork.

References
[Telegram entities](https://core.telegram.org/api/custom-emoji)
· [Bot API](https://core.telegram.org/bots/api#messageentity)
· [Set lookup](https://core.telegram.org/bots/api#getstickerset)
