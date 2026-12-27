# Карта моделей Gate из app.models.domain

`app.models.domain` сохраняет старые импорты. Класс определяется один раз
в модуле владельца и регистрируется в общей `app.models.base.Base.metadata`.
У прежних экспортов `app.models` сохраняется та же ссылка на класс.
Константы аккаунтов и проектов определены в `identity`.

## Порядок регистрации

Здесь перечислены только таблицы бывшего модуля `domain` в основной схеме Gate.
В столбце FK указаны исходный столбец и таблица назначения, во всех случаях
целью служит её `id`. Последний столбец указывает на файл создания таблицы в
`alembic/versions` по номеру. Далее действует существующая цепочка миграций
из `alembic/env.py`, включая последующие изменения связей.

| № | Модуль app.models | Таблица | Внешние ключи | Потребители и связи | Создание |
| --- | --- | --- | --- | --- | --- |
| 1 | identity | bots | нет | telegram_business_text_inbox, Conversation.bot, Bot.routes | 0001 |
| 2 | identity | accounts | linked_project_id → projects | telegram_processing, reply_sends, personal_telegram_fence | 0001 |
| 3 | identity | projects | нет | telegram_business_text_inbox, acceptance_owner, Account.linked_project | 0001 |
| 4 | identity | routes | account_id → accounts, bot_id → bots, project_id → projects | Bot.routes, Account.routes, Project.routes | 0001 |
| 5 | events | gate_events | account_id → accounts, bot_id → bots, project_id → projects | api/routes, mcp_telegram_voice | 0001 |
| 6 | events | telegram_updates | bot_id → bots | telegram_processing, api/routes | 0002 |
| 7 | contacts | people | нет | contact_snapshots, mcp_inbox | 0005 |
| 8 | contacts | person_identities | account_id → accounts, person_id → people | contact_snapshots, mcp_inbox | 0005 |
| 9 | contacts | person_project_relations | person_id → people, project_id → projects | экспорт app.models | 0005 |
| 10 | contacts | telegram_business_connections | account_id → accounts | mcp_status, reply_sends | 0005 |
| 11 | dialogs | messages | account_id → accounts, bot_id → bots, canonical_message_id → canonical_messages, context_binding_id → conversation_context_bindings, gate_event_id → gate_events, person_id → people, project_id → projects | mcp_inbox, dialog_snapshots | 0002 |
| 12 | dialogs | conversations | account_id → accounts, bot_id → bots, context_binding_id → conversation_context_bindings, person_id → people, project_id → projects | mcp_inbox, acceptance_text | 0003 |
| 13 | dialogs | conversation_context_bindings | conversation_id → conversations, effective_from_message_id → messages, effective_to_message_id → messages, project_id → projects | FK messages, conversations, reply_tasks, reply_drafts | 0005 |
| 14 | dialogs | message_context_assignments | context_binding_id → conversation_context_bindings, message_id → messages, project_id → projects | экспорт app.models | 0005 |
| 15 | replies | reply_tasks | account_id → accounts, context_binding_id → conversation_context_bindings, conversation_id → conversations, person_id → people, project_id → projects, trigger_message_id → messages | mcp_inbox, reply_drafts | 0003 |
| 16 | replies | reply_drafts | account_id → accounts, context_binding_id → conversation_context_bindings, conversation_id → conversations, person_id → people, project_id → projects, reply_task_id → reply_tasks, trigger_message_id → messages | reply_sequences, reply_media | 0004 |
| 17 | replies | reply_documents | reply_draft_id → reply_drafts | reply_documents, acceptance_text | 0111 |
| 18 | replies | send_attempts | account_id → accounts, conversation_id → conversations, project_id → projects, reply_draft_id → reply_drafts, reply_task_id → reply_tasks | reply_sends, reply_sequence_state | 0008 |
| 19 | replies | personal_telegram_send_fences | account_id → accounts, conversation_id → conversations, reply_draft_id → reply_drafts | personal_telegram_fence, reply_sends | 0109 |
| 20 | telegram_receipts | telegram_receipts | нет | telegram_processing, dialog_snapshots | 0014 |
| 21 | audio_archive | telegram_voice_archives | account_id → accounts, project_id → projects, receipt_id → telegram_receipts | telegram_voice_archive, telegram_voice_recovery | 0039 |
| 22 | audio_archive | dropbox_call_inbox_states | нет | dropbox_calls, dropbox_call_routes | 0042 |
| 23 | audio_archive | dropbox_call_intake_rejections | нет | dropbox_calls | 0121 |
| 24 | audio_archive | phone_call_recordings | project_id → projects | dropbox_calls, mcp_audio_archive | 0042 |
| 25 | delivery_queue | telegram_outbox_events | receipt_id → telegram_receipts | telegram_processing, telegram_voice_recovery | 0014 |
| 26 | delivery_queue | telegram_queue_incidents | нет | telegram_queue_incidents | 0015 |
| 27 | audit | audit_logs | account_id → accounts, bot_id → bots, gate_event_id → gate_events, project_id → projects | owner_tasks, acceptance_ledger | 0001 |

`Bot.conversations`, `Conversation.reply_tasks` и `Conversation.reply_drafts`
ссылаются на классы из других модулей строковыми именами. Обратные импорты
в `identity` и `dialogs` нужны только при проверке типов. Остальные строковые
ссылки ORM разрешаются внутри групп. Для FK сообщений на каноническую
таблицу нужен существующий импорт `app.models.canonical` в Alembic.
Личные подключения сохраняют отдельный `PersonalRuntimeBase.metadata`.
Таблица `personal_telegram_send_fences` по-прежнему относится к Gate.

## Проверка и возврат

Проверить `tests/test_identity_models.py` и прежние проверки канонической
схемы. Сравнить на изолированной базе порядок metadata, полный каталог,
головы Alembic и список предлагаемых изменений до и после переноса.
Сравнивается разница относительно исходной версии. Имеющиеся расхождения
каталога не следует применять как часть этого переноса.

Загрузить CLI личного Telegram и обработчик Telegram в отдельных процессах
без запуска обработчиков и сетевых вызовов. Сравнить строки до и после
на синтетических данных. Для каждого реестра проверить отдельную metadata.
Изменение данных или DDL требует отдельного шага DESIGN.

Перенос не содержит DDL и не требует миграции данных. При возврате
остановить выдачу новых заданий, сверить уже начатые операции и вернуть
прежнюю сборку с тем же набором голов Alembic. Проверить readiness и
неизменность квитанций. Не выполнять downgrade из-за перемещения классов.

## Испытание T22 для первых четырёх моделей от 27 декабря 2026 года

[Регламент](https://github.com/markmalina/ai/blob/main/WORK-RULES.md) · [F5](https://github.com/markmalina/gate/issues/1014#issuecomment-8124803312)

Исходное дерево 6a8966055ffd75f04de155e7d8cf6afcbbed26fa и те же четыре
модели после переноса. На чистом PostgreSQL 17.12 обе версии дают
одинаковые 274 предложения Alembic. После установки 0131_gate_voice_cap
с нуля и через 0130 обе версии дают ноль расхождений, pg_dump схемы совпадает.

1. В одноразовой БД записать две известные синтетические отправки через
   SqlPersonalTelegramSendFence. Зарезервировать третью и завершить
   процесс сразу после commit, до записи результата.
2. Запустить старый и новый читатель раздельно. Повторить попытки с теми же
   ключами. Проверить отказ и для нового ключа незавершённой операции.
3. Сравнить все строки до и после повтора, readiness и число внешних эффектов.

На совместимом возврате обе версии на 0131 готовы, две sent, одна unknown,
записи совпадают, дополнительных эффектов ноль. Сборка
8dbea931a674ec4bf8d854d0a34dd2c39836f2bf умеет читать все три записи,
однако сообщает migration_heads_mismatch. Для оперативного возврата
на схеме 0131 она не подходит. Испытание одного маршрута заняло 327,7 с.
Откат рабочего сервиса и остальных маршрутов этим опытом не проверен.
