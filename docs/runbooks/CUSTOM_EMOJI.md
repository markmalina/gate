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

Preparation reads [the public set](https://t.me/addemoji/MurMalinaHeart) once
via getStickerSet. Only the set name goes to this lookup. Each name requires one
unique association in the set. Association changes require reviewing the table
in app/application/telegram_emoji.py. Missing, ambiguous or recolored entries
are rejected. No lookup occurs at dispatch. The prepared entities contain the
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
