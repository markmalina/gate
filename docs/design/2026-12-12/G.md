# G · Контакты, продукты, наследие и отложенные PR

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Сбой или изменение необязательного продукта не меняет личный Gate. Выключенные маршруты остаются выключенными.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [G1 · Изолировать контакты, CRM и перенос контекста](#g1)
- [G2 · Развести правила агентов и транспорт Gate](#g2)
- [G3 · Удержать Beta и BECOME в своих границах](#g3)
- [G4 · Зафиксировать границы замороженных контуров](#g4)
- [G5 · Решить судьбу старых веток и дублирующих документов](#g5)

## G1

### Изолировать контакты, CRM и перенос контекста

**Зависимости** — A2, A3.

**Основание.** Снимок адресной книги, факт диалога и запись отношений имеют разные права. Совпадающее имя не доказывает тождество собеседников.

[`app/contact_sync/service.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/contact_sync/service.py) · [`app/contact_sync/desktop_export_reader.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/contact_sync/desktop_export_reader.py) · [`app/contact_sync/telethon_reader.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/contact_sync/telethon_reader.py) · [`app/api/contact_snapshot_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/contact_snapshot_routes.py) · [`app/infrastructure/contact_snapshots.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/contact_snapshots.py) · [`app/application/relationship_crm_repository.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/relationship_crm_repository.py) · [`app/application/relationship_crm_projection.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/relationship_crm_projection.py) · [`app/application/relationship_crm_transfer.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/relationship_crm_transfer.py) · [`tests/test_contact_sync.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_contact_sync.py) · [`tests/test_relationship_crm_repository.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_relationship_crm_repository.py)

### Порядок реализации

1. Описать источник, версию и момент полного завершения каждого снимка.
2. Нормализацию отделить от слияния.
3. Обеспечить одинаковые требования к области workspace и space в поиске, проекции и экспорте.
4. Импорт повторной версии идемпотентен.
5. Пустая или оборванная выгрузка не очищает предыдущую.
6. Перед переносом контекста проверять обе стороны и показывать состав.
7. Не выводить адресата отправки автоматически из CRM.
8. Не читать реальные адресные книги.

### Проверка результата

Два пространства, один локальный id, два одноимённых контакта, неполный снимок, повтор версии, отзыв доступа в середине, конфликт источников. В выдаче нет чужих данных, предыдущий пригодный снимок доступен. Тесты синтетических Desktop и Telethon сопоставлены.

**При остановке** — снять новую проекцию с чтения и вернуться к последней полной версии. Слияние персональных сущностей автоматически не откатывать и не запускать.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## G2

### Развести правила агентов и транспорт Gate

**Зависимости** — A2, F4.

**Основание.** Установки Alpha, Universal Mayak, Oko, Take и режим наблюдения имеют разные права на модель и доставку. Повтор события не должен менять владельца.

[`app/application/agent_kernel.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/agent_kernel.py) · [`app/application/instruction_bundles.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/instruction_bundles.py) · [`app/infrastructure/alpha_shadow_worker.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/alpha_shadow_worker.py) · [`app/infrastructure/universal_mayak_delivery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/universal_mayak_delivery.py) · [`app/application/oko_attribution.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/oko_attribution.py) · [`app/application/take_shadow_intake.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/take_shadow_intake.py) · [`app/application/take_transport.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/take_transport.py) · [`tests/test_agent_kernel.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_agent_kernel.py) · [`tests/test_instruction_bundles.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_instruction_bundles.py) · [`tests/test_take_shadow_intake.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_take_shadow_intake.py)

### Порядок реализации

1. Ввести явную карту connector → installation → версия пакета инструкций → доступные действия.
2. Отделить получение контекста _load_context, проверку прав, подготовку результата и единственную точку эффекта.
3. Отсутствие действующей привязки закрывает действие.
4. В режиме наблюдения выход ограничен разрешённой диагностикой.
5. Проверять совместимость manifest, policy, system, evaluations в agent_bundles и схем registry.
6. Переносить только общую механику выбора и валидации.
7. Не смешивать продуктовые правила, не менять модель и получателя.

### Проверка результата

Выключенная установка, несовместимая версия, неподписанный контекст, общий update на двух продуктах, устаревшая ревизия, отключённый провайдер. Ноль исходящих вызовов в shadow и OFF. Один владелец подтверждённого события в имитаторе. Старые пакеты не получают новых прав.

**При остановке** — вернуть прежний реестр и заблокировать только несовместимую версию. #300, #260, #261 и другие пилоты не активировать.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## G3

### Удержать Beta и BECOME в своих границах

**Зависимости** — A3, F4, F5.

**Основание.** Отдельные точки запуска, таблицы и проверки W1–W9 BECOME не означают, что эти продукты нужно включать в личном Gate.

[`app/api/beta_telegram_ingress.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/beta_telegram_ingress.py) · [`app/infrastructure/beta_space.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/beta_space.py) · [`app/infrastructure/beta_space_checkpoint_batches.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/beta_space_checkpoint_batches.py) · [`app/infrastructure/become_transcript_review.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_transcript_review.py) · [`app/infrastructure/become_voice_transcription.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_voice_transcription.py) · [`app/models/become.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/become.py) · [`app/become_i4_service.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/become_i4_service.py) · [`src/become_w1/transport_store.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/src/become_w1/transport_store.py) · [`src/become_w9/chaos_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/src/become_w9/chaos_recovery.py) · [`tests/test_beta_space_atomic_admission.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_beta_space_atomic_admission.py) · [`tests/test_become_i4_chain.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_become_i4_chain.py)

### Порядок реализации

1. Зафиксировать границу HTTP, проверку идентичности, транзакции checkpoint, владение попыткой и идемпотентность callback.
2. Проверить независимость I4 и переносимость DTO от src до app на синтетике.
3. В общую часть выносить только доказанно одинаковые чистые типы.
4. Большие review, voice_transcription и models/become делить внутри своих модулей при изменении, без переноса их политик в ядро.
5. Запретить импорт CLI с запуском эффектов.
6. Тестовые платежи и пилоты не активировать.

### Проверка результата

Чужой контекст, другой space, повтор callback после commit, потеря lease, повреждённый checkpoint, выключенные функции и неполная конфигурация. Ни один пример не меняет личный Gate. Пройти профильные тесты Beta и BECOME, включая W9, со всеми внешними вызовами подменёнными.

**При остановке** — вернуть адаптер конкретного продукта. Заблокированный контур оставить выключенным независимо от готовности ядра.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## G4

### Зафиксировать границы замороженных контуров

**Зависимости** — A1, A5.

**Основание.** Наличие файлов, исторических разрешений и старой зелёной проверки не даёт разрешения на подключение AQUB, W1 или S1.

[`AGENTS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/AGENTS.md) · [`docs/aqub-boundary.v1.json`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/aqub-boundary.v1.json) · [`app/api/aqub_telegram.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/aqub_telegram.py) · [`app/worker/aqub_food_media.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/aqub_food_media.py) · [`app/infrastructure/aqub_food_media.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/aqub_food_media.py) · [`app/infrastructure/watch_voice_w1.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_w1.py) · [`.github/workflows/gate-snapshot-cutover.yml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/.github/workflows/gate-snapshot-cutover.yml) · [`tests/test_aqub_route_fence.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_aqub_route_fence.py) · [`tests/test_watch_voice_w1.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_watch_voice_w1.py)

### Порядок реализации

1. Сформировать отдельно для каждого контура карту запрещённых входов и косвенных зависимостей.
2. Проверить только локально, что фабрика личного Gate не создаёт для выключенного маршрута клиента, воркер, запрос или выгрузку.
3. Для AQUB ограничиться статическими контрактами и тестами запрета в Gate.
4. Исторические миграции и формат чтения сохранять.
5. Для W1 и S1 проверить неизменность OFF и карантина workflow.
6. Не запускать закрытые процессы.
7. Отдельно различать имена стадий BECOME и стендов личного Telegram.

### Проверка результата

В чистом процессе без дополнительных секретов рабочие независимые модули импортируются. Негативная матрица старых флагов не включает маршрут. Фактических запросов к выключенным системам 0. Любое удаление старого кода требует карты зависимостей и отдельной задачи.

**При остановке** — не откатывать к версии, где возможна автоматическая активация. Если такой риск найден, остановить выпуск.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## G5

### Решить судьбу старых веток и дублирующих документов

**Зависимости** — A1, A2, см. BACKLOG.

**Основание.** Открытый PR может содержать старую версию уже принятого поведения. Номера спринтов в названиях не показывают текущую применимость.

[`docs/GATE-CURRENT.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-CURRENT.md) · [`docs/GATE-RECOVERY-PLAN.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-RECOVERY-PLAN.md) · [`docs/work-bootstrap.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/work-bootstrap.md) · [`WORK-PARENT.json`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/WORK-PARENT.json) · [`README.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/README.md) · [`scripts/personal_telegram_contract_inventory.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/scripts/personal_telegram_contract_inventory.py) · [`scripts/personal_telegram_writer_inventory.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/scripts/personal_telegram_writer_inventory.py)

### Порядок реализации

1. Переснять список после назначения.
2. Для каждого PR из BACKLOG сверить base, head, merge-base, затрагиваемые компоненты, эквивалент текущего кода, исходный тест и актуальный пробел.
3. Решение — нужен результат, уже покрыто, нет действующей потребности, отложено владельцем, конфликтует с запретом.
4. Переносить только подтверждённый недостающий фрагмент на свежий main отдельной карточкой.
5. Подготовить единый краткий указатель документации с датами наблюдений и владельцами.
6. Не переписывать историю и не переносить прежние допуски.

### Проверка результата

По каждому номеру есть ссылка на сравнение и одно решение. Случайная выборка проверяющего включает старую документацию, рабочий код, закрытую зависимость и карантин. Ошибочная ссылка не принимается. Сверить обе утилиты инвентаризации с реальной регистрацией. Итоговый список новых задач не содержит дублей.

**При остановке** — никаких массовых merge, close, удаления веток или редактирования старых свидетельств. При сомнении сохранить источник.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
