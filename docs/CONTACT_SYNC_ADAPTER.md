# PR: offline Telegram Desktop contact adapter with user-session fallback

## Цель

Добавить отдельный одноразовый CLI-компонент, который получает доступные имена и Telegram user ID из локального Telegram Desktop JSON export либо из Telegram user-session и публикует только очищенные account-scoped snapshots через `POST /admin/contact-snapshots` или `POST /admin/contact-snapshots/batch`.

Этот компонент не запускает постоянный MTProto worker и не отправляет сообщения. Предпочтительный offline path не требует Telegram API credentials или user-session: оператор передаёт локальный `result.json`, а parser извлекает только identity владельца и пары user ID/name. MTProto остаётся fallback для полного phone-to-ID matching.

## Компоненты

- `app/contact_sync/telethon_reader.py` — только `contacts.getContacts` и `contacts.getSaved` через contact-only takeout;
- `app/contact_sync/desktop_export_reader.py` — offline parsing `result.json` без phone/message output;
- `app/contact_sync/service.py` — нормализация, phone match, детерминированная версия и проверка размера снимка;
- `app/contact_sync/gate_client.py` — публикация через защищённую границу Gate;
- `app/contact_sync/cli.py` — команды `authorize` и `sync`;
- `Dockerfile.contact-sync` — отдельный image, не меняющий runtime основного Gate service.

## Источник имени и identity match

### Telegram Desktop export

Desktop JSON содержит Telegram user ID в `personal_chat` и `frequent_contacts`, но `contacts.list` содержит только phone-book names/phones без Telegram user ID. Поэтому offline importer:

1. проверяет `personal_information.user_id` и передаёт его Gate для fail-closed сверки с target account;
2. предпочитает непустое имя из `personal_chat`, затем использует `frequent_contacts` как fallback;
3. игнорирует message bodies, groups, channels, media и phone values;
4. не угадывает соответствие оставшихся phone-only contacts;
5. отражает их только aggregate `skipped_contacts` count.

Это даёт надёжные имена для экспортированных личных диалогов, но не является полным импортом всей телефонной книги.

### Telegram user-session fallback

Telegram `contacts.getSaved` возвращает сохранённые phone-book first/last name и требует takeout session. `contacts.getContacts` возвращает Telegram users с user ID и доступным phone. Адаптер:

1. нормализует phone до десятичных цифр;
2. выбирает последнюю сохранённую запись для дубликата phone;
3. сопоставляет saved phone с Telegram user phone;
4. отправляет только `(telegram_user_id, saved display_name, optional username)`;
5. пропускает записи без надёжного phone → user ID match;
6. сортирует результат по Telegram user ID перед вычислением revision.

Phone numbers и исходный saved-contact список не передаются в Gate.

## Read-only граница

Разрешённые Telegram-вызовы:

- проверка авторизованной user-session;
- чтение текущего пользователя для инициализации takeout;
- `contacts.getContacts`;
- `contacts.getSaved` внутри takeout с `contacts=true`, остальные export flags выключены.

Запрещены:

- message/history/dialog reads;
- `send_message` и любые send/edit/delete operations;
- import/add/delete contacts;
- обработка Telegram updates;
- использование Bot API send path;
- автоматическая повторная авторизация.

## Конфигурация

Только имена переменных, реальные значения хранятся как secrets:

```text
TELEGRAM_CONTACT_API_ID
TELEGRAM_CONTACT_API_HASH
TELEGRAM_CONTACT_PHONE
TELEGRAM_CONTACT_SESSION_STRING
TELEGRAM_CONTACT_SESSION_FILE
GATE_CONTACT_SYNC_ACCOUNT_ALIAS
GATE_CONTACT_SYNC_URL
GATE_CONTACT_SYNC_BEARER_TOKEN
```

Для `sync` задаётся ровно один session source: string или file. Session string, API hash и bearer token запрещено передавать как CLI arguments, печатать, логировать, сохранять в Gate DB или коммитить.

`GATE_CONTACT_SYNC_BEARER_TOKEN` в текущей одноразовой v1-схеме содержит secret, соответствующий серверному `ADMIN_BEARER_TOKEN`. Перед превращением адаптера в постоянно работающий schedule необходим отдельный service-to-service credential и server-side scope.

## One-time onboarding

Предпочтительный Desktop path:

1. В Telegram Desktop экспортировать JSON отдельно для каждого аккаунта.
2. Выполнить `gate-contact-sync sync --desktop-export <result.json>` с точным account alias и secret-backed Gate bearer token.
3. Проверить только aggregate result; raw export не копировать в Git, Docker image, Railway volume или логи.
4. Gate отвергает export, если owner Telegram user ID не совпадает с target account.

MTProto fallback:

1. Установить package с extra `contact-sync`.
2. В secret-backed окружении задать Telegram API ID/hash и phone.
3. Выполнить `gate-contact-sync authorize --session-file <name>.session`.
4. Переместить mode-0600 session file в одобренное secret storage; не помещать его в Git, обычные артефакты или логи.
5. Для каждого аккаунта выполнить `gate-contact-sync sync` с его session и точным Gate account alias.
6. Проверить только aggregate result и Gate audit counts; не публиковать список контактов.

Telegram может отложить инициализацию takeout. Адаптер возвращает безопасный bounded delay и не делает скрытые retries.

## Атомарная публикация и совместимость

Пределы относятся к сопоставленным идентификаторам после нормализации и удаления повторов. Лимит исходного файла Desktop остаётся 100 000 000 байт. Полнота проверяется для подготовленного набора. Пропущенные записи без соответствий отражаются в счётчике skipped_contacts. Сервис не утверждает, что получил все записи Telegram.

| Сопоставлено | Действие штатного CLI |
|---|---|
| 0 | Нет запроса, предыдущие сведения сохранены |
| 1–1000 | Один запрос прежнего формата на /admin/contact-snapshots, версия v1 с 0001-0001 |
| 1001–2000 | Один POST на /admin/contact-snapshots/batch, ровно два блока по 1000 и 1–1000 записей соответственно |
| Более 2000 либо более 4 МиБ JSON для двух блоков | Явный отказ до отправки, без усечения и без публикации первой части |

Для двух блоков используется тот же admin bearer. Заголовки проверяются до чтения тела. Ограничение в 4 194 304 байта проверяется и по потоку без Content-Length. В JSON передаются account_alias, source, source_account_telegram_user_id, revision, count, parts. Поле parts содержит два массива прежних элементов contacts. Сверяются число записей, уникальность ID между блоками и SHA-256 по упорядоченным тройкам полей вместе с источником и учётной записью. После блокировки учётной записи в БД повторно проверяются её активность и ID. Обе части и один агрегированный аудит становятся видимы после единственного commit. Предыдущие записи, отсутствующие в новом наборе, не удаляются. Промежуточных таблиц и фоновых задач нет.

Сначала устанавливается сервер. Старый клиент по-прежнему может отправить снимок 1/1. Старые части 1/2 и 2/2 независимо отвергаются до записи. Зарезервированные обозначения v1 сверяются с содержимым. Для прежних произвольных одиночных версий сохраняется прежний контракт, их полноту вне полученного запроса установить нельзя. Новый клиент на старом сервере останавливается после отказа /batch. Автоматического разбиения и повтора нет.

При потере ответа итог неизвестен. Сначала сверить агрегированный аудит операции по учётной записи и SHA-256 версии. Проверенный повтор идентичной версии не меняет данные и не создаёт вторую запись аудита. При откате сервера остановить многоблочный импорт до восстановления совместимой пары версий. Два старых компонента совместно сохраняют риск частичной записи.

## Acceptance criteria

1. Основной Gate image не устанавливает Telethon и не зависит от user-session.
2. Отдельный contact-sync image собирается с pinned Telethon.
3. Sync не авторизует истёкшую/пустую session автоматически.
4. Reader использует только contact-only Telegram requests.
5. Private saved names берутся из `contacts.getSaved`, а не угадываются из profile/message text.
6. Phone используется только в памяти для identity match и не отправляется в Gate.
7. Unmatched contacts пропускаются и отражаются только aggregate count.
8. Снимок из 1001–2000 совпадений публикуется целиком в пределах 4 МиБ. Сверх лимита публикация не начинается.
9. Ошибки и CLI output не содержат token, session, phone, names или Telegram IDs.
10. Ruff, mypy, pytest, Alembic и оба Docker build проходят.
11. После merge основной Railway service работает на exact merge commit; health, MCP OAuth и RU/BY Business connection health не ухудшились.
12. Desktop export path не требует Telegram API credentials/session и не публикует phone/message fields.
13. Source account identity проверяется сервером до любого contact upsert.

## Не входит в PR

- создание или изменение production secrets;
- постоянный scheduler/service в Railway;
- чтение/импорт Telegram messages;
- backfill historical numeric display names;
- MCP display cutover;
- contact deletion/full replace;
- автоматическая отправка сообщений.
