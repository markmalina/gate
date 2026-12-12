# D · Входящие, доставка, файлы и аккаунты

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** У сообщения, пересылки или файла виден точный исход даже при обрыве связи. Ответ не теряется и отправка не повторяется.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [D1 · Сохранить входящее до подтверждения обработки](#d1)
- [D2 · Развести отправку, подтверждение и проекцию результата](#d2)
- [D3 · Унифицировать проверку файлов, сохранив различия маршрутов](#d3)
- [D4 · Сохранить изоляцию RU и BY при рестарте](#d4)
- [D5 · Собрать матрицу сообщений и медиагрупп](#d5)

## D1

### Сохранить входящее до подтверждения обработки

**Зависимости** — A2, A3, регрессия [#991](https://github.com/markmalina/gate/issues/991).

**Основание.** Webhook Business и подписка RU имеют разные источники и порядок. Новое исходящее не доказывает отсутствия пропущенных входящих.

[`app/api/routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/routes.py) · [`app/api/telegram_ingress.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/telegram_ingress.py) · [`app/infrastructure/telegram_ingress_identity.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/telegram_ingress_identity.py) · [`app/infrastructure/telegram_processing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/telegram_processing.py) · [`app/personal_telegram/ru_event_store.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_event_store.py) · [`app/personal_telegram/ru_events.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_events.py) · [`tests/test_telegram_durable_ingress.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_telegram_durable_ingress.py) · [`tests/test_personal_ru_events.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_events.py)

### Порядок реализации

1. Описать путь от проверки источника до durable commit отдельно для Bot API и RU.
2. Идентификатор доставки связать с конкретным коннектором и update.
3. Для проекции сообщения использовать область, аккаунт, диалог, message id, тип и версию события.
4. Не схлопывать редактирование с созданием.
5. Для обработки через очередь сначала сохранить событие и обязательство обработки атомарно, затем подтвердить приём.
6. В RU сдвигать границу только по сохранённой части.
7. При разрыве восстановить доступное окно с перекрытием и дедупликацией, иначе явно показать gap.
8. Не считать непоследовательные ID самостоятельным доказательством потери.
9. Отдельно хранить успешность выдачи вебхука подписчику.

### Проверка результата

Повторить один update 10 раз, затем edit, поздний входящий после 240 исходящих, одинаковый id в другом диалоге, обрыв до и после commit. Сверить набор с источником и контрольной выборкой [#991](https://github.com/markmalina/gate/issues/991). Отказ БД не создаёт ложного успешного приёма. Повтор события не создаёт второй задачи ответа. Запрещённая подписка ничего не получает.

**При остановке** — при расхождении заморозить сдвиг соответствующего курсора, не сбрасывать его глобально. Вернуть обработчик, читающий уже сохранённые события.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## D2

### Развести отправку, подтверждение и проекцию результата

**Зависимости** — A3, [#991](https://github.com/markmalina/gate/issues/991).

**Основание.** При недоступности проекции уже подтверждённая отправка обязана остаться подтверждённой. Локальный SQLite-журнал и рабочие PostgreSQL-журналы имеют разные гарантии.

[`app/infrastructure/reply_sends.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py) · [`app/infrastructure/reply_send_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_send_recovery.py) · [`app/personal_telegram/ru_text_journal.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_text_journal.py) · [`app/personal_telegram/ru_document_journal.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_document_journal.py) · [`app/infrastructure/personal_telegram_fence.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/personal_telegram_fence.py) · [`app/personal_telegram/durable_send.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/durable_send.py) · [`tests/test_personal_ru_text.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_text.py) · [`tests/test_reply_send_recovery_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_send_recovery_postgres.py)

### Порядок реализации

1. Сначала составить таблицу фактических статусов каждого хранилища → общая модель из DESIGN.
2. Добавить чистую функцию classify_delivery(receipt, dispatch_evidence, projection_state).
3. Привязка намерения к области, аккаунту, операции, точной цели, версии контекста и согласованному содержимому.
4. Один ключ с иным содержимым даёт conflict.
5. Отличать повтор того же запроса от нового сознательного согласия на тот же текст.
6. После ответа Telegram первична квитанция.
7. Ошибка форматирования, локальной проекции или ответа клиенту не меняет подтверждённый исход.
8. При потере ответа после возможной передачи — unknown, сверка по доступному доказательству, без повторного RPC.
9. Переключение Business → MTProto допустимо лишь при доказанном отсутствии эффекта и действительных правах на новый маршрут.

### Проверка результата

Два процесса с одним ключом, повтор с другой целью, сбой фиксации, сбой ответа MCP после commit, неопределённый timeout, подтверждение части альбома. Журнал имитатора показывает не более одного эффекта по каждой позиции. При подтверждении повтор возвращает тот же результат. Для unknown нет автоматического второго маршрута. Тесты Business, RU и локального адаптера раздельны.

**При остановке** — при неизвестном статусе остановить затронутое намерение. При откате сохранить все записи и запретить старому отправителю работать, если он не понимает новые состояния.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## D3

### Унифицировать проверку файлов, сохранив различия маршрутов

**Зависимости** — D2, [#973](https://github.com/markmalina/gate/issues/973), [#979](https://github.com/markmalina/gate/issues/979), [#689](https://github.com/markmalina/gate/issues/689).

**Основание.** Ограничение Business и выдача файла по частям RU отличаются. Малый PDF и синтетический поток подтверждают разные результаты. Истечение ссылки не должно обнулять уже проверенные блоки.

[`app/application/telegram_attachments.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/telegram_attachments.py) · [`app/personal_telegram/ru_group_attachment.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_group_attachment.py) · [`app/personal_telegram/group_attachment_transfer.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/group_attachment_transfer.py) · [`app/api/ru_group_attachment.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/ru_group_attachment.py) · [`app/personal_telegram/ru_forward_telegram.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_forward_telegram.py) · [`tests/test_ru_group_attachment.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_ru_group_attachment.py) · [`tests/test_mcp_attachments.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_attachments.py)

### Порядок реализации

1. Сначала сверить текущий результат [#973](https://github.com/markmalina/gate/issues/973).
2. Таблица capabilities по аккаунту, типу чата, размеру, методу, защите и направлению.
3. Не переводить запрет Telegram в альтернативное скачивание.
4. Перед открытием и продолжением снова проверить права, исходное сообщение, неизменную версию файла, длину и формат.
5. Перенос вести блоками с ограничением памяти.
6. Контрольная точка содержит ссылку на защищённое состояние сессии, версию источника, подтверждённое целевое смещение и контроль содержимого.
7. При обрыве сверить смещение с получателем.
8. Если утрачены локальные блоки и устойчивой копии нет, сообщить о повторном чтении.
9. Перед завершением сверить длину и дайджесты одинакового алгоритма.
10. Dropbox content_hash не сравнивать напрямую с обычным SHA-256.
11. Конфликт существующего имени не перезаписывать.

### Проверка результата

Границы 0, один блок ±1, 20 000 000 ±1 для Business, >100 МиБ для RU на генераторе, обрыв и истечение между частями, смена исходника, отмена прав, повреждённый блок, повтор finish. Ни одной неразрешённой выдачи. Один подтверждённый объект. Отдельная квитанция живого большого файла только в [#973](https://github.com/markmalina/gate/issues/973) при фактической проверке.

**При остановке** — остановить конкретную сессию. Не удалять оригинал или подтверждённую цель, не выдавать незавершённый файл за готовый.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## D4

### Сохранить изоляцию RU и BY при рестарте

**Зависимости** — A2, [#969](https://github.com/markmalina/gate/issues/969) только вход, [#696](https://github.com/markmalina/gate/issues/696).

**Основание.** Страница QR, здоровый процесс, сохранённая авторизация и право отправить сообщение — разные состояния. Проверка двух аккаунтов не должна переносить полномочия.

[`app/personal_telegram/s2_enrollment_web.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/s2_enrollment_web.py) · [`app/personal_telegram/s2_session_vault.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/s2_session_vault.py) · [`app/personal_telegram/s2_session_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/s2_session_recovery.py) · [`app/personal_telegram/session_persistence.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/session_persistence.py) · [`app/personal_telegram/by_bridge.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/by_bridge.py) · [`app/personal_telegram/cloud_worker.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/cloud_worker.py) · [`tests/test_personal_s2_enrollment_web.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_s2_enrollment_web.py) · [`tests/test_personal_telegram_cloud_session.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_telegram_cloud_session.py)

### Порядок реализации

1. Разделить status по аккаунту на configured, storage_available, session_present, authorized, identity_verified, worker_ready и предоставленные способности.
2. Привязать к среде, ожидаемой идентичности и владельцу сессии.
3. Аккаунт нельзя выводить из последнего успешного входа.
4. На несоответствии идентичности остановить только данный маршрут.
5. Проверить атомарную запись и возможность чтения после прерванного сохранения.
6. Один активный владелец рабочего соединения, просроченный владелец лишается права изменения.
7. В статусе нет номера, QR, session string, внешних токенов.

### Проверка результата

Синтетика — пустой том, повреждённый файл, чужая привязка, два запуска, отзыв сессии и рестарт. В [#969](https://github.com/markmalina/gate/issues/969) принять только сохранённый вход BY после перезапуска при одновременно рабочем RU. Отправки и прочтение диалогов для этого этапа не требуются. Реальный рестарт в рамках отдельной работы [#969](https://github.com/markmalina/gate/issues/969).

**При остановке** — отвязать новый адаптер логически, без удаления сессий, перезаписи тома и повторной авторизации RU.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## D5

### Собрать матрицу сообщений и медиагрупп

**Зависимости** — D2, D3, [#735](https://github.com/markmalina/gate/issues/735), [#742](https://github.com/markmalina/gate/issues/742), [#924](https://github.com/markmalina/gate/issues/924).

**Основание.** Правила для текста, preview, пересылки, документа, MP4 и альбома различаются. Успех файла не означает поддержку всех форматов.

[`app/application/telegram_rich.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/telegram_rich.py) · [`app/application/telegram_rich_readback.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/telegram_rich_readback.py) · [`app/application/reply_media.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/reply_media.py) · [`app/infrastructure/reply_media.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_media.py) · [`app/personal_telegram/ru_document_bridge.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_document_bridge.py) · [`app/personal_telegram/ru_video_metadata.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_video_metadata.py) · [`tests/test_reply_media_transport.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_media_transport.py) · [`tests/test_reply_rich_send.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_rich_send.py) · [`tests/test_personal_ru_forward.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_forward.py)

### Порядок реализации

1. Описать по каждому поддержанному виду предпросмотр, точное согласие, проверку размера и формата, порядок элементов и подтверждение каждого ID.
2. Для Markdown/HTML фиксировать видимый текст и entities, учитывать Unicode и границы смещений.
3. Преобразование формата или состава меняет версию согласия.
4. На неподдержанном виде возвращать ограничение до исходящего вызова.
5. Не превращать пересылку в копию автоматически.
6. Для частичной выдачи перечень подтверждённых и неопределённых позиций сохранять и проверять без повторной отправки целого пакета.

### Проверка результата

Повреждённые подписи, совпадающие имена, смена порядка изображений, emoji, длинный текст, частичный ответ и повтор уже принятой группы. В имитаторе число ID и порядок совпадают с принятыми позициями. Виджет и повторное открытие согласуются. Новые форматы и отправки остаются в профильных задачах.

**При остановке** — вернуть прежнюю матрицу поддерживаемых видов, не меняя сохранённые квитанции и запреты.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
