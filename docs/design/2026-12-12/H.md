# H · Эксплуатация, выпуск и итоговая приёмка

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Марк получает проверяемый ответ, какая версия реально работает, что проверено и где есть остаточный риск.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [H1 · Разделить работоспособность и готовность маршрута](#h1)
- [H2 · Закрепить права, конфиденциальность и минимизацию журналов](#h2)
- [H3 · Измерить производительность и деградацию до выпуска](#h3)
- [H4 · Проверить выпуск, откат и итог Марку](#h4)

## H1

### Разделить работоспособность и готовность маршрута

**Зависимости** — A1, F4.

**Основание.** HTTP 200 не доказывает свежесть очереди, наличие сессии, свободное место или возможность записи.

[`app/api/health_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/health_routes.py) · [`app/api/mcp_status.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_status.py) · [`app/application/readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/readiness.py) · [`app/application/worker_health.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/worker_health.py) · [`app/infrastructure/readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/readiness.py) · [`app/infrastructure/telegram_queue_incidents.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/telegram_queue_incidents.py) · [`tests/test_health_readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_health_readiness.py) · [`tests/test_worker_health_loop.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_worker_health_loop.py)

### Порядок реализации

1. Сохранить семантику /live и /ready для оркестратора.
2. В защищённой диагностике по каждому обязательному компоненту вывести наблюдаемую ревизию, возраст проверки, возможность подключения, текущие ограничения, возраст старейшего готового задания, lease, backlog по возрасту, последнее успешное завершение, unknown и причину блокировки.
3. Для неактивного маршрута — disabled, для устаревшего сигнала — unknown.
4. Не генерировать запись в production ради проверки.
5. Критичность задавать профилем.
6. События только при переходе и восстановлении, с ключом инцидента.
7. Не создавать новых каналов и расписаний.

### Проверка результата

Имитировать живой API со стоящим воркером, пустую очередь, просроченную метрику, БД только для чтения, полный том, отключённый необязательный продукт. Различимы простой без задач и невыполнение готовой работы. Проверить отсутствие текста, номера, chat_id, ссылок и секретов в диагностике. Публичный health минимален.

**При остановке** — при ошибке детектора показывать unknown и сохранить старые проверки оркестратора. Не устраивать циклический рестарт из-за необязательной зависимости.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## H2

### Закрепить права, конфиденциальность и минимизацию журналов

**Зависимости** — A2, D4, F1.

**Основание.** Скрытый инструмент, карточка, курсор или ссылка на файл сами по себе не подтверждают право владельца. Сериализация ошибки может вернуть лишние данные.

[`app/core/mcp_oauth.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/core/mcp_oauth.py) · [`app/core/mcp_security.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/core/mcp_security.py) · [`app/api/admin_auth.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/admin_auth.py) · [`app/api/scoped_admin.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/scoped_admin.py) · [`app/api/mcp_metadata_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_metadata_routes.py) · [`app/personal_telegram/command_scope.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/command_scope.py) · [`scripts/repository_sensitive_data_guard.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/scripts/repository_sensitive_data_guard.py) · [`tests/test_mcp_containment.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_containment.py) · [`tests/test_mcp_postgres_isolation.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_mcp_postgres_isolation.py)

### Порядок реализации

1. Матрица principal × workspace × account × installation × операция × ресурс.
2. Проверять отдельно доступ к списку, конкретной записи, файлу, тексту, подготовке и исполнению.
3. Перепроверка после выдачи ссылки при истечении или отзыве.
4. Проверить фильтр полей у публичных и административных DTO, ошибки OAuth и ответов транспорта.
5. Добавить тестовые маркеры секретов, персональных полей и текста.
6. Политика журналов по разрешённым полям с раздельной детализацией для публичного статуса и владельца.
7. Карта хранения каждой новой проекции содержит цель, владельца, срок и процедуру прекращения хранения.
8. Никакого повторного сканирования истории для зелёной отметки.

### Проверка результата

Во всех недопустимых сочетаниях ноль результатов, побочных записей предметной области и внешних эффектов. Маркеры отсутствуют в trace, исключениях, публичном статусе, диагностических событиях, CI-артефактах. Отказ не подтверждает наличие чужой записи. Разрешённый владелец видит весь предусмотренный результат.

**При остановке** — при утечке остановить публикацию затронутого артефакта и выпуск. Зафиксировать только класс и область инцидента. Не публиковать образец.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## H3

### Измерить производительность и деградацию до выпуска

**Зависимости** — B5, C4, D1, E3, F3, H1.

**Основание.** Для разных маршрутов различаются объём результата и внешнее ожидание. Общее среднее может скрыть медленный источник и незавершённые операции.

[`docs/GATE-METRICS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-METRICS.md) · [`app/infrastructure/database.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/database.py) · [`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`app/worker/telegram_processing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/telegram_processing.py) · [`app/personal_telegram/ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) · [`app/application/mcp_inbox.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) · [`tests/test_telegram_processing_queue_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_telegram_processing_queue_postgres.py)

### Порядок реализации

1. На одинаковых образах и БД, закрепив число CPU, память, pool, seed и версии, сравнить baseline и candidate на одном наборе.
2. Три прогрева и три серии минимум по 30 замеров каждого типового профиля, отдельно холодный запуск.
3. Профили — пустой/801 поиск, смешанные диалоги, 100 тысяч старых серий, всплеск 1000 повторов десяти событий, 100 МиБ поток, зависший адаптер, БД с занятым пулом.
4. Снимать wall time, ожидание очереди и SQL, число запросов и прочитанных строк, RPC, память, завершённые и пропущенные, таймауты, стоимость.
5. Для внешних систем использовать только управляемые имитаторы.

### Проверка результата

Неизменные маршруты без потери полноты, новых дублей или прав. Предлагаемый порог разбирательства — рост медианы трёх p95 более 10% и более 20 мс на одном профиле. Удорожание обосновать до выпуска. В C3 память выборки не масштабируется со всей завершённой историей. В D3 нет сборки всего файла в памяти. Незавершённые запросы видны отдельно. Живую скорость не выводить из имитации.

**При остановке** — при регрессии изолировать последний шаг сравнением двух ревизий. Не компенсировать увеличением расходов, лимитов или частоты.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## H4

### Проверить выпуск, откат и итог Марку

**Зависимости** — C6, D5, E4–E5, F6, G1–G5, H1–H3.

**Основание.** Автовыпуск RU зависит от события CI на main и настроек. Слияние может стать действием с эксплуатационным эффектом. Единая приёмка не заменяет проверку каждого шага.

[`.github/workflows/ci.yml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/.github/workflows/ci.yml) · [`.github/workflows/ops-deploy.yml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/.github/workflows/ops-deploy.yml) · [`.github/workflows/ru-worker-release.yml`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/.github/workflows/ru-worker-release.yml) · [`AGENTS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/AGENTS.md) · [`docs/GATE-METRICS.md`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/docs/GATE-METRICS.md) · [`tests/test_railway_readiness.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_railway_readiness.py)

### Порядок реализации

1. Для каждого шага до merge повторить проверку актуальных правил и триггеров.
2. Сопоставить затронутые процессы, источники, установленные образы, миграции, окно работ и версию возврата.
3. На стенде смоделировать новую схему со старым совместимым reader, новый код, отказ и возврат.
4. Проверить остановку выдачи заданий и сверку unknown.
5. После предусмотренного допуска и выпуска сверить фактическую ревизию и пользовательские сценарии.
6. Сделать отдельную сводку по каждому маршруту с доказательствами, включая отложенные.
7. Этот раздел описывает будущую работу.

### Проверка результата

Каждый обязательный шаг имеет ссылку на результат и независимую проверку. Показаны исходный и новый наборы маршрутов, контроль доступа, число эффектов, данные E5, измерения H3, остаток, ограничения и стоимость. При отсутствии живого подтверждения статус ограничить проверенным этапом. Паузы владельца не считать дефектом. Сверить критерии в ACCEPTANCE.

**При остановке** — при риске остановить только затронутую активность, сохранить журнал, проверить совместимость данных и вернуться к принятой версии по правилам Gate. Повторить контрольный сценарий без переигрывания доставок.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
