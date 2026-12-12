# E · Хранение, аудио, расходы и восстановление

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Для каждой разрешённой записи видны оригинал, доступность, результат и стоимость. Восстановление можно доказать без повторной оплаты.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [E1 · Показывать четыре разные величины хранения](#e1)
- [E2 · Перестать накапливать вторые экземпляры оригиналов](#e2)
- [E3 · Свести аудио в проверяемую историю](#e3)
- [E4 · Защитить месячную границу и сверку затрат](#e4)
- [E5 · Проверять пригодность каждой новой схемы к восстановлению](#e5)

## E1

### Показывать четыре разные величины хранения

**Зависимости** — A1, итоги [#989](https://github.com/markmalina/gate/issues/989) и [#988](https://github.com/markmalina/gate/issues/988).

**Основание.** По [#989](https://github.com/markmalina/gate/issues/989) ранее сняты 180 локальных копий (86 497 390 Б полезной нагрузки). После обработки TOAST точный объём повторно используемого места не измерен. На 21:49 отзыв кандидата [#1001](https://github.com/markmalina/gate/issues/1001) показывает зависимость от физического запаса и WAL.

[`app/worker/audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/audio_retention.py) · [`app/infrastructure/audio_original.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py) · [`app/api/audio_processing_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/audio_processing_history.py) · [`app/models/domain.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/domain.py) · [`app/models/watch_voice.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/watch_voice.py) · [`tests/test_audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_audio_retention.py)

### Порядок реализации

1. Завести отчёт наблюдения до/после с единой меткой серии.
2. Отдельно вывести сумму снятых bytea по подтверждённым строкам, оценку повторно используемых блоков с методом или unknown, размер relation вместе с TOAST и индексами без повторного суммирования, физически свободные байты.
3. Для Railway брать последнюю пару size/usage одного volume_instance одного сервиса и timestamp.
4. При отсутствующей паре показать возраст и unknown.
5. Изменение = свободно после минус свободно до.
6. Рядом отдельно снять df, pg_database_size, WAL и временные файлы при разрешённой диагностике.
7. MB = 10⁶ Б, MiB = 2²⁰ Б.
8. Не подменять допуск операции порогами оповещения.

### Проверка результата

Тест 5 004 000 000 − 4 849 000 000 = 155 МБ. Переставленные отсчёты, NaN, устаревшие точки, смена тома и пропуск последней пары. Отдельно 100/99.999 и 50/49.999 МБ, скачок сразу через два порога, рост базы при снятии локальных байтов. Выдать одно событие на пересечение, ошибку записи независимо от порога. Отчёт не запускает очистку.

**При остановке** — при расхождении источников сохранить оба ряда и не назначать автоматическое обслуживание. Не менять размеры тома или параметры WAL.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## E2

### Перестать накапливать вторые экземпляры оригиналов

**Зависимости** — E1, [#989](https://github.com/markmalina/gate/issues/989), [#988](https://github.com/markmalina/gate/issues/988).

**Основание.** После разовой разгрузки новые аудио способны снова заполнить БД. У Watch, Calls и Telegram разные основания считать внешний объект оригиналом.

[`app/infrastructure/audio_original.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py) · [`app/worker/dropbox_calls.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/dropbox_calls.py) · [`app/worker/watch_voice.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/watch_voice.py) · [`app/infrastructure/telegram_voice_archive.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/telegram_voice_archive.py) · [`app/worker/stored_audio.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/stored_audio.py) · [`app/worker/audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/audio_retention.py) · [`tests/test_audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_audio_retention.py)

### Порядок реализации

1. Для новой записи хранить стабильную привязку источник + версия + размер + SHA-256 + время проверки + состояние локальных байтов.
2. Сначала использовать имеющиеся поля.
3. Единый reader ищет проверяемые локальные байты или конкретную ревизию Dropbox, перепроверяет размер и хэш до обработки.
4. Для Calls/Watch привязывать уже существующий оригинал, без лишней загрузки.
5. Telegram с единственной локальной копией остаётся вне снятия до независимого сохранения в разрешённой области и проверки чтением.
6. Для будущего режима ограниченного кэша сначала перейти на новый reader во всех путях, проверить поведение без bytea, затем ограничить новые дубли.
7. Не сокращать действующий срок хранения без решения владельца.

### Проверка результата

В обычном проектируемом режиме кандидат старше семи полных суток по более поздней дате распознавания и сохранения текста. Нужны подтверждённый текст, проверенное текущее покрытие копией, неизменная внешняя версия, отсутствие активных заданий, спора оплаты и удержания. На самой границе, без речи, без времени и при пропаже файла — пропуск. Перед снятием повторно сверить локальную версию под блокировкой. Повторный запуск ничего не снимает дважды. Проверить чтение старой записи без bytea, восстановление, отсутствие нового STT. Разовое исключение [#989](https://github.com/markmalina/gate/issues/989) не переходит в постоянную политику.

**При остановке** — первый выпуск только расчёт кандидатов. При ошибке целостности остановить снятие, оставить новый reader. Возврат к двоичному файлу, требующему локальные байты, недопустим до доказанного восстановления.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## E3

### Свести аудио в проверяемую историю

**Зависимости** — E2, [#862](https://github.com/markmalina/gate/issues/862) и [#731](https://github.com/markmalina/gate/issues/731).

**Основание.** Единая история уже частично реализована. Один webhook может соответствовать нескольким записям. Готовая расшифровка и полностью полученный текст имеют разные моменты завершения.

[`app/api/audio_processing_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/audio_processing_history.py) · [`app/models/audio_processing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/audio_processing.py) · [`app/worker/audio_initial.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/audio_initial.py) · [`app/worker/audio_inventory.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/audio_inventory.py) · [`app/worker/watch_webhook_transcription.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/watch_webhook_transcription.py) · [`app/infrastructure/watch_mark_transcript.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_mark_transcript.py) · [`app/worker/telegram_voice_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/telegram_voice_recovery.py) · [`tests/test_audio_processing_history_migration.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_audio_processing_history_migration.py) · [`tests/test_watch_voice_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_watch_voice_recovery.py)

### Порядок реализации

1. Сопоставить существующие состояния источников с этапами обнаружено, оригинал проверен, есть право на обработку, попытка, результат текст/без речи/отказ/неизвестно, фрагменты опубликованы, результат проверен.
2. Ключ — область, источник, идентичность и версия, а не имя файла.
3. Вести число частей и digest полного текста в защищённом состоянии.
4. Пустая речь не равна пропаже текста.
5. Доставку восстанавливать только из сохранённого результата, повторного распознавания не делать.
6. До продвижения курсора проверить фиксацию задания.
7. Закрыть только разницу с уже принятым [#862](https://github.com/markmalina/gate/issues/862).

### Проверка результата

Создать по одной синтетической записи для трёх источников, одинаковые имена разных версий, повтор webhook, пропуск средней части, перестановка, сбой после последней публикации, незавершённое и позднее событие. История не удваивает запись. Неполная доставка не помечена проверенной. По каждой стадии есть знаменатель, unknown и длительность при наличии обеих дат.

**При остановке** — читать прежнее представление при сбое проекции. Сохранить первичные квитанции, не менять унаследованные timestamps.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## E4

### Защитить месячную границу и сверку затрат

**Зависимости** — A3, [#990](https://github.com/markmalina/gate/issues/990), B1.

**Основание.** В ProjectBudget резерв создаётся в месяце начала, при settled период устанавливается по завершению. Неопределённые резервы учитываются между периодами. Это основание для проверки, без утверждения о перерасходе.

[`app/infrastructure/openai_project_budget.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_project_budget.py) · [`app/infrastructure/openai_report.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_report.py) · [`app/infrastructure/openai_alarm.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_alarm.py) · [`app/infrastructure/transcription_pricing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/transcription_pricing.py) · [`app/infrastructure/openai_transcription_parts.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_transcription_parts.py) · [`app/models/billing.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/billing.py) · [`tests/test_billing_budget_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_billing_budget_postgres.py) · [`tests/test_openai_transcription.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_openai_transcription.py)

### Порядок реализации

1. Построить на замороженных часах таблицу резерв → dispatch → usage → settlement → сверка.
2. Денежная единица целые microUSD, округление только на экране.
3. Раздельно показывать project_settled, pending, legacy_buffer, известные отказы, суммы провайдера и статус полноты периода.
4. Не считать buffer фактическим списанием.
5. Проверить блокировку строки workspace двумя сессиями у общего STOP и каждого CAPS.
6. Старый unknown удерживается один раз.
7. При расхождении оценок пометить причину, при overflow остановить новый расход по существующей политике.
8. Сопоставлять полный UTC-день проекта с тем же периодом провайдера, фиксировать задержку отчёта.
9. Если перенос между периодами противоречит квитанции, предъявить пример владельцу до правки правил.

### Проверка результата

23:59:59 UTC → 00:00:01, конец года, две одновременные части, недостаток проекта/категории, provider quota, rate limit, timeout после dispatch, повтор finish, неполное usage. Строго один финансовый результат на попытку. Неизвестный исход не освобождает резерв. 127 результатов [#990](https://github.com/markmalina/gate/issues/990) не перезапускать. Два старых спорных исхода не поглощать новым периодом. Ноль реальных платных вызовов в тестах.

**При остановке** — отключить новую сводку при несовпадении, сохранить журнал и контроль допуска. Не менять лимиты, тариф, модель, ежедневную задачу или правила #859.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## E5

### Проверять пригодность каждой новой схемы к восстановлению

**Зависимости** — E2, E3, F5, [#988](https://github.com/markmalina/gate/issues/988).

**Основание.** Первое восстановление и недельная копия принадлежат [#988](https://github.com/markmalina/gate/issues/988). Дальше каждая новая таблица или внешняя ссылка способна сделать прежнюю проверку неполной.

[`scripts/postgres_restore_evidence.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/scripts/postgres_restore_evidence.py) · [`app/infrastructure/audio_original.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py) · [`app/worker/audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/audio_retention.py) · [`tests/test_audio_retention.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_audio_retention.py) · [`alembic/env.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/alembic/env.py)

### Порядок реализации

1. Взять принятый формат [#988](https://github.com/markmalina/gate/issues/988) и дополнить карту покрытия по каждой миграции.
2. Для БД, внешних оригиналов и изолированных сессий назвать включённое, исключённое, независимое хранение ключа и порядок возвращения доступа.
3. Сохранить проверяемый manifest со временем среза, head, версиями формата и агрегатами.
4. В отдельной сети с отключёнными отправителями, планировщиками, моделями и исходящими webhook восстановить зашифрованный артефакт в пустую совместимую БД.
5. Сверить ограничения, записи по источникам, хэши текстов, ссылки без локальных байтов, отправленные и неопределённые намерения, права и состояние резервов.
6. Новые поля читать старым и новым совместимым reader.
7. Зафиксировать возраст последней пригодной копии и фактическую длительность восстановления.

### Проверка результата

Проверить повреждённый архив, неверный ключ, отсутствующую ревизию, неполную таблицу, просроченную неделю и отказ внешнего хранилища. Ни один случай не получает полную отметку verified. Успешный сценарий открывает разрешённый сохранённый результат без нового распознавания и не создаёт исходящих действий. Измерить фактический RPO/RTO, не обещать нулевую потерю между недельными копиями.

**При остановке** — при неуспехе сохранить последнюю пригодную копию и исходные данные. Заблокировать зависимое снятие копий и разрушительные миграции. Не восстанавливать поверх production.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
