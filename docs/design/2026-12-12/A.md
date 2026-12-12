# A · Снимки MCP, PostgreSQL, сборки и контроль импортов

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Набор воспроизводимых проверок ловит пропажу инструмента, смену прав, второй вызов и несовместимую миграцию до выпуска.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [A1 · Зафиксировать воспроизводимую исходную точку](#a1)
- [A2 · Снять эталоны публичного поведения](#a2)
- [A3 · Собрать стенд воспроизводимых отказов](#a3)
- [A4 · Проверять реальные варианты сборки и загрузки](#a4)
- [A5 · Ввести проверку направления зависимостей](#a5)

## A1

### Зафиксировать воспроизводимую исходную точку

**Зависимости** — После входных условий программы.

**Основание.** Сводка GATE-CURRENT датирована ноябрём. Одинаковое слово ready у API и стенда не доказывает одинаковой версии.

[`AGENTS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/AGENTS.md) · [`docs/GATE-CURRENT.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-CURRENT.md) · [`docs/GATE-RECOVERY-PLAN.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-RECOVERY-PLAN.md) · [`docs/GATE-METRICS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-METRICS.md) · [`app/api/health_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/health_routes.py) · [`app/infrastructure/readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/readiness.py)

### Порядок реализации

1. Собрать реестр environment × component для основного API, обработки Telegram, Watch, Calls, личных RU и BY, отдельных утилит.
2. Внести назначение, команду старта, ожидаемый SHA, фактический SHA или unknown, ревизию БД, допустимые действия, время последнего наблюдения и ссылку на квитанцию.
3. Отдельно указать отсутствующие инсталляции.
4. Сравнить diff к b581f325 по путям и назвать закрытые с тех пор дефекты.
5. Сгенерировать исходный отчёт на тегированной синтетической выборке.
6. Зафиксировать версии Python, PostgreSQL, зависимости и часовые пояса.

### Проверка результата

На подменном примере SHA сборки и процесса различаются, второй стенд недоступен, /live зелёный при отставшей миграции. Сводка показывает три раздельные причины, ни один из этих экземпляров не допускается к приёмке. Сохранить только обезличенный перечень и воспроизводимую команду.

**При остановке** — при расхождении источников сохранить оба свидетельства. Никаких перезапусков для получения красивой сводки.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## A2

### Снять эталоны публичного поведения

**Зависимости** — A1.

**Основание.** Регистрация, фактический вызов, права и диагностическое описание живут в разных местах. Старому клиенту достаточно потерять одно необязательное поле для поломки.

[`app/api/mcp_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py) · [`app/api/personal_product_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) · [`app/api/mcp_status_schema.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_status_schema.py) · [`app/api/mcp_schemas.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_schemas.py) · [`app/personal_telegram/capability_catalog.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/capability_catalog.py) · [`registry/gate-capabilities.v1.json`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/registry/gate-capabilities.v1.json) · [`contracts/telegram-commands.v1.json`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/contracts/telegram-commands.v1.json) · [`tests/test_mcp_surface_consistency.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_surface_consistency.py) · [`tests/test_mcp_oauth.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_oauth.py)

### Порядок реализации

1. В tests/contracts создать генератор из реального приложения с подменными портами.
2. Профили — отключено, только чтение, владелец, ограниченный агент, чужой workspace, устаревший клиент.
3. Для каждого сохранять initialize, tools/list, resources/list и read, допустимые tools/call, HTTP-код, challenge, content, structuredContent, isError, схемы, enum, ключи по умолчанию, метаданные виджета и URI.
4. Для каждого недоступного имени сделать прямой вызов в обход каталога.
5. Нормализовать лишь недетерминированные поля по белому списку с проверкой формата.
6. Отсутствие, null, false и пустая строка различны.
7. Сохранить синтетические эталоны в Git, их обновление вынести в отдельную ручную команду.

### Проверка результата

Тест намеренно меняет один scope, default, required и обработчик. Каждая мутация обнаруживается отдельно. Ноль сетевых обращений. Две генерации на чистых каталогах совпадают побайтно. Непредусмотренный diff блокирует слияние. Изменения формата по B или C перечисляются явно.

**При остановке** — вернуть прежнюю регистрацию. Не обновлять эталоны автоматически при падении CI.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## A3

### Собрать стенд воспроизводимых отказов

**Зависимости** — A1.

**Основание.** Проверки одного процесса не показывают гонки двух исполнителей. SQLite неприменима как доказательство поведения блокировок PostgreSQL.

[`tests/test_reply_sends_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sends_postgres.py) · [`tests/test_reply_sequence_tailstop_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequence_tailstop_postgres.py) · [`tests/test_personal_telegram_shared_fence_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_telegram_shared_fence_postgres.py) · [`tests/test_telegram_processing_queue_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_telegram_processing_queue_postgres.py) · [`tests/test_billing_budget_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_billing_budget_postgres.py) · [`app/infrastructure/database.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/database.py) · [`alembic/env.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/alembic/env.py)

### Порядок реализации

1. Отдельная одноразовая БД с уникальной меткой запуска и запретом внешних DSN.
2. Поднять схему с нуля и отдельно с предыдущего поддерживаемого head.
3. Создать WS_A и WS_B как два тестовых пространства (без связи с операционными контурами), одинаковые локальные номера в RU и BY, два адресата, по два независимых соединения.
4. Часы UTC и монотонный таймер внедрить в зависимости.
5. Создать журнал имитатора транспорта вне транзакции приложения.
6. Барьеры перед claim, после commit, перед RPC, после принятия удалённой стороной, перед/после фиксации результата.
7. На каждой границе убить только тестовый процесс, запустить другой и повторить запрос.

### Проверка результата

На 20 перестановках с фиксированными seed сравнить намерения, реальные вызовы имитатора, эффекты, остатки и статусы. Известный дефект сохранять отдельным воспроизводителем до исправления. Обязательная PostgreSQL-группа без БД завершается ошибкой подготовки. Отдельно посчитать skipped и причины. Проверить, что секрет-маркер отсутствует в stdout и артефактах.

**При остановке** — удалять только БД, созданную собственным запуском, по метке. Любой непредусмотренный выход в сеть прерывает прогон.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## A4

### Проверять реальные варианты сборки и загрузки

**Зависимости** — A2, A3.

**Основание.** В общем CI отдельные docker build для основного образа и contact-sync. Вариант personal-s2 используется собственным конфигом. Для I4 учесть отдельный workflow до добавления работы.

[`.github/workflows/ci.yml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/.github/workflows/ci.yml) · [`Dockerfile`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/Dockerfile) · [`Dockerfile.contact-sync`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/Dockerfile.contact-sync) · [`Dockerfile.personal-s2`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/Dockerfile.personal-s2) · [`Dockerfile.i4`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/Dockerfile.i4) · [`constraints/ci.txt`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/constraints/ci.txt) · [`constraints/runtime.txt`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/constraints/runtime.txt) · [`pyproject.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/pyproject.toml) · [`railway.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/railway.toml) · [`railway.personal-s2.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/railway.personal-s2.toml)

### Порядок реализации

1. Построить таблицу Dockerfile → extras → constraints → команда → обязательные импорты → владелец CI для каждого railway*.toml и консольного entrypoint.
2. Переиспользовать существующие проверки I4.
3. Добавить отсутствующий build personal-s2 без push, проверку импорта и запуска с фиктивными настройками без входа.
4. Для каждого образа проверить наличие необходимых и отсутствие лишних зависимостей.
5. Запускать дочерний Python из чистого каталога с установленным пакетом или явным путём согласно образу.
6. Проводить `ruff check .`, `mypy app`, `pytest`, PG и Windows-проверки по действующим правилам.
7. Собирать на точном SHA без секретов и без deploy.

### Проверка результата

Удаление Telethon из тестового S2 ломает именно группу S2. Сбой импорта дочернего процесса виден в CI. Изменение общего lock запускает все затронутые группы. Зафиксировать длительность и число проверок до/после. Проверить, что секреты и сессии не входят в слой образа.

**При остановке** — при нестабильности дополнительной сборки отложить затронутый релиз, оставить действующие обязательные проверки. Не изменять триггеры выпуска.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## A5

### Ввести проверку направления зависимостей

**Зависимости** — A2.

**Основание.** На срезе обнаружено 2 импорта application → infrastructure, 3 personal_telegram → api и 7 infrastructure → worker. Измеряется число выражений/модулей, включая локальные импорты.

[`app/application/mcp_inbox.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) · [`app/personal_telegram/product_bridge.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py) · [`app/personal_telegram/group_attachment_transfer.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/group_attachment_transfer.py) · [`app/infrastructure/audio_original.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py) · [`app/infrastructure/watch_voice_actions.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_actions.py) · [`pyproject.toml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/pyproject.toml)

### Порядок реализации

1. Добавить AST-проверку всей app с разрешением относительных путей, проверкой циклов на уровне модулей и отдельным отчётом TYPE_CHECKING.
2. Начальный список исключений фиксировать по importer + imported + назначение, без привязки к строке.
3. См.
4. INVENTORY.
5. Расширение списка и новый цикл требуют отдельного обоснования.
6. Удалённое исключение нельзя вернуть неявно.
7. Включить контроль новых ignore_errors, глобальных noqa и широких Any на границе портов.

### Проверка результата

В тестовом дереве локальный import внутри функции и обратная относительная ссылка обнаруживаются, корректный Protocol проходит. Число исключений по трём направлениям после F — 0. Прочие зависимости отчётны до отдельного решения. Показывать исходный и конечный граф.

**При остановке** — при ложном срабатывании исправить разрешение имён в проверке. Не снимать контроль целиком.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
