# F · Архитектура, инструменты, воркеры и данные

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Добавление команды требует изменения одного семейства и его тестов. У каждого правила доступа и перехода состояния есть один владелец.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [F1 · Собрать единый каталог команд MCP](#f1)
- [F2 · Отделить типы личного Telegram от HTTP и MCP](#f2)
- [F3 · Разделить входящие, снимки диалогов и попытки ответа](#f3)
- [F4 · Разобрать запуск процессов и убрать зависимости от worker](#f4)
- [F5 · Разделить модели по владельцам данных](#f5)
- [F6 · Сделать настройки предсказуемыми и убрать слепые зоны типизации](#f6)

## F1

### Собрать единый каталог команд MCP

**Зависимости** — A2, A5, B5, C2.

**Основание.** В mcp_routes 2543 строки. mcp_endpoint начиная со строки 261 содержит 307 строк. Ручная синхронизация описаний и вызовов увеличивает риск дрейфа.

[`app/api/mcp_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py) · [`app/api/mcp_schemas.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_schemas.py) · [`app/api/mcp_status.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_status.py) · [`app/api/mcp_status_schema.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_status_schema.py) · [`app/api/mcp_results.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_results.py) · [`app/api/mcp_schema_common.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_schema_common.py) · [`tests/test_mcp_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_routes.py) · [`tests/test_mcp_surface_consistency.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_surface_consistency.py)

### Порядок реализации

1. В app/api/mcp_registry.py ввести неизменяемый ToolSpec с name, version, input_schema, output_schema, visibility, enabled, scopes, annotations, resource_uri, handler.
2. Обойтись без динамического поиска через import.
3. На старте отклонять дубли и отсутствующие обработчики.
4. Видимость в каталоге и проверка разрешения на вызов остаются разными функциями.
5. Вызов проверяет principal, workspace, capability, цель, содержимое и разрешение эффекта именно в текущем обработчике.
6. Сначала перенести только метаданные статуса, сравнить старый и новый каталог.
7. Далее по одному семейству — чтение, документы, медиа, черновики, отправка.
8. Оставить совместимые старые импорты, каждый запрос исполняется строго одним обработчиком.

### Проверка результата

Для всех профилей A2 сравнить схемы и результат. Добавление синтетического read-only инструмента в одном семействе автоматически отражается в каталоге и диагностике. Прямой вызов скрытого имени проходит действующую политику либо получает ожидаемый отказ. Нулевые лишние эффекты и потерянные обработчики. Сохранены URI старых карточек и JSON-RPC ошибки.

**При остановке** — по одному семейству вернуть прежний dispatch. Двойной запуск обработчиков запрещён.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## F2

### Отделить типы личного Telegram от HTTP и MCP

**Зависимости** — A5, F1, D3.

**Основание.** Три явные ссылки из personal_telegram в api. dialog_product_call и dialog_bridge совмещают разные семейства операций. Общий перенос создаст конфликт с работами по поиску.

[`app/api/personal_product_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) · [`app/personal_telegram/product_bridge.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py) · [`app/personal_telegram/group_attachment_transfer.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/group_attachment_transfer.py) · [`app/personal_telegram/ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) · [`app/personal_telegram/command_store.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/command_store.py) · [`app/personal_telegram/command_service.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/command_service.py) · [`tests/test_personal_command_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_command_mcp.py) · [`tests/test_personal_command_runtime_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_command_runtime_postgres.py)

### Порядок реализации

1. Вынести общие модели запроса, результата и коды в нейтральный модуль прикладных контрактов.
2. MCP-упаковку оставить в api.
3. В обоих действующих модулях временно экспортировать старые имена.
4. Переносить последовательно каталог, сообщения, каналы, медиа и команды.
5. В ru_history отделить разрешение цели, чистую проекцию, объединение потоков и сериализацию позиции, сохранив поведение B.
6. В command_store разделить получение права владения, выборку работы и финализацию без изменения транзакционной границы.
7. Не унифицировать доступы RU и BY.

### Проверка результата

Сравнить запросы и ответы двух реализаций на фиктивных данных, пустых фильтрах, ошибках и истёкших ссылках. Нет импортов personal_telegram → api. Команда с устаревшей арендой не может зафиксировать результат. Импорт контрактов не запускает FastAPI или Telethon.

**При остановке** — вернуть адаптер по семейству, сохранив типы и совместимые декодеры.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## F3

### Разделить входящие, снимки диалогов и попытки ответа

**Зависимости** — A3, C1–C5, D1, D2.

**Основание.** get_reply_context занимает 461 строку. application/mcp_inbox импортирует инфраструктуру на строках 24 и 729. _finalize_success в reply_sends занимает 233 строки.

[`app/application/mcp_inbox.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) · [`app/infrastructure/dialog_snapshots.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/dialog_snapshots.py) · [`app/infrastructure/reply_sequence_state.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequence_state.py) · [`app/infrastructure/reply_sends.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py) · [`app/application/reply_sends.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/reply_sends.py) · [`tests/test_mcp_reply_context.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_reply_context.py) · [`tests/test_reply_sends_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sends_postgres.py)

### Порядок реализации

1. Определить DialogReader, SequenceReader, AttemptRepository как Protocol в application.
2. SQL и сортировку вынести в infrastructure, сборку DTO и проверку области оставить в сценарии.
3. Передавать единый контекст транзакции для согласованного снимка.
4. Разделить SqlTelegramReplySender за совместимым фасадом на prepare, reserve, final_admission, dispatch, persist_receipt, project.
5. Сохранить уже действующие точки фиксации, порядок блокировок и освобождение соединений.
6. Сначала чистые вычисления, далее отдельным PR работа с БД.
7. Проекция не может поменять уже подтверждённый результат.
8. Не копировать тяжёлые медиа в запрос списка.

### Проверка результата

Ноль прямых импортов application → infrastructure. До/после совпадают правила контекста, доступность вложений, результаты C и D. На 1/10/100 элементах число SQL-запросов не растёт по запросу на элемент. Зафиксировать реальное число и план. Проверить отмену coroutine в середине dispatch и потерю фиксации.

**При остановке** — вернуть предыдущую реализацию через фабрику портов. Сохранить единственного владельца отправки.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## F4

### Разобрать запуск процессов и убрать зависимости от worker

**Зависимости** — A3, A5, D1, E3.

**Основание.** _run_from_settings занимает 811 строк. В семи импортах infrastructure ссылается на worker, включая функции Dropbox с приватными именами.

[`app/main.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/main.py) · [`app/worker/telegram_processing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/telegram_processing.py) · [`app/worker/dropbox_calls.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/dropbox_calls.py) · [`app/infrastructure/audio_original.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py) · [`app/infrastructure/watch_voice_actions.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_actions.py) · [`app/infrastructure/watch_voice_early_cards.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_early_cards.py) · [`app/infrastructure/watch_voice_post_payment.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_post_payment.py) · [`app/infrastructure/watch_voice_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_recovery.py) · [`tests/test_telegram_worker_db_lifecycle.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_telegram_worker_db_lifecycle.py) · [`tests/test_telegram_worker_runtime.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_telegram_worker_runtime.py)

### Порядок реализации

1. Сначала перенести проверку Dropbox-аккаунта и обновление доступа в явный адаптер.
2. Общие команды, типы и преобразования Watch/Calls вынести в application.
3. Прямые обращения к циклам заменить передаваемыми функциями.
4. В app/bootstrap создать именованные фабрики ресурсов, маршрутизации, Telegram и аудио.
5. Составить таблицу startup, tick, stop, timeout, owner, режимов одиночного запуска и фонового цикла.
6. Создание задач только в корне сборки.
7. При частичном старте закрывать ресурсы в обратном порядке.
8. Сначала остановить приём новых заданий, затем дождаться активных, после этого закрыть клиентов и БД.
9. Не менять количество процессов автоматически.

### Проверка результата

Нет оставшихся infrastructure → worker. Для каждого профиля сравнить перечень стартовавших задач, порядок выбора маршрута, обработку исключения и доступ к сети. Проверить ошибку на второй фабрике, сигнал остановки во время SQL/RPC, повторный startup, зависимый процесс OFF. После shutdown нет незавершённых тестовых задач, открытых пулов и второго потребителя.

**При остановке** — переключить корень сборки целиком при остановленных новых claim. Не запускать одновременно старые и новые циклы.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## F5

### Разделить модели по владельцам данных

**Зависимости** — A3, A5, до миграций C3 или E2 применять протокол DESIGN.

**Основание.** В domain.py 1235 строк. Число ORM-объявлений не гарантирует совпадения с реальной БД и отдельными схемами личного Telegram.

[`app/models/domain.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/domain.py) · [`app/models/canonical.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/canonical.py) · [`app/models/billing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/billing.py) · [`app/models/watch_voice.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/watch_voice.py) · [`app/models/reply_media.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/reply_media.py) · [`app/infrastructure/database.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/database.py) · [`alembic/env.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/alembic/env.py) · [`tests/test_canonical_schema.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_canonical_schema.py) · [`tests/test_readiness_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_readiness_postgres.py)

### Порядок реализации

1. Построить карту metadata → таблица → FK → потребители → маршрут миграции.
2. Сохранить порядок регистрации моделей, имена таблиц и ограничений, схемы, enum, defaults и индексы.
3. Вынести по одной группе за прежними импортами — идентичность, события, диалоги, ответы, аудио.
4. Только перенос Python-классов без DDL.
5. Не сводить отдельную БД RU и служебные хранилища в общий Base.
6. Проверить, какие связи используют строковые имена.
7. Для настоящего изменения данных создавать новый отдельный шаг по протоколу DESIGN.
8. Исторические ревизии неизменны.

### Проверка результата

На пустой и обновлённой БД сверить каталог до и после, число head и ожидаемый diff Alembic относительно исходного. Перенос не порождает DDL и не меняет ни одну строку. Импорт прежнего и нового пути даёт один mapped class. Проверить изолированную загрузку CLI и воркера.

**При остановке** — вернуть старые экспортирующие модули. Никаких downgrade при структурном переносе.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## F6

### Сделать настройки предсказуемыми и убрать слепые зоны типизации

**Зависимости** — A4, F1–F4.

**Основание.** В Settings 189 аннотированных полей. Стартовый shell явно задаёт GATE_DOCUMENT_SEND_ENABLED=true и ряд других параметров. Пять исключений mypy в pyproject и отдельные директивы в файлах.

[`app/core/config.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/core/config.py) · [`app/api/routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/routes.py) · [`app/main.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/main.py) · [`app/services/telegram.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/services/telegram.py) · [`app/api/sprint9_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint9_routes.py) · [`app/api/sprint14_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint14_routes.py) · [`railway.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/railway.toml) · [`pyproject.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/pyproject.toml) · [`tests/test_railway_readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_railway_readiness.py)

### Порядок реализации

1. Сгенерировать таблицу имя → тип → alias → default → источник переопределения → потребитель → чувствительность без значений секретов.
2. Сохранить внешние имена.
3. Выделить типизированные проекции по группам конфигурации.
4. Сравнить фактические команды staging и production на фиктивном окружении.
5. Для переопределения всё ещё нужной функции подготовить явный переход с сохранением согласованного режима.
6. При противоречии в праве отправки прекратить только затронутое действие.
7. Рефакторинг конфигурации отделить от реального изменения настроек.
8. Снять ignore-errors по одному модулю от чистых DTO к API и startup, без отключения кодов глобально и подмены на Any.
9. Разобрать точечные исключения Ruff отдельно.

### Проверка результата

Собрать тесты unset, false, true, конфликт, некорректный тип, неполное сочетание, неверная среда. В итоговой матрице запрещённый маршрут не появляется. `mypy app` и `ruff check .` проходят. Цель для app — ноль широких исключений mypy. Разрешённое точечное исключение имеет причину и тест. Снижение числа ошибок за счёт исключения пути из запуска запрещено.

**При остановке** — вернуть прежний парсер и aliases, сохраняя запрет на неразрешённое действие. Не печатать settings целиком.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
