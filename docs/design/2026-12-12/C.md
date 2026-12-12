# C · Серии, остановка, задержки и восстановление

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Серия из 2–50 сообщений сохраняет порядок, паузу и точный остаток. Медленный адресат не блокирует независимого.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [C1 · Сохранить паузу после нового согласия](#c1)
- [C2 · Линеаризовать остановку и последний допуск](#c2)
- [C3 · Убрать полный обход исторических черновиков](#c3)
- [C4 · Дать независимым адресатам отдельные слоты](#c4)
- [C5 · Выдать одно уведомление и достоверный остаток](#c5)
- [C6 · Принять весь сценарий серий](#c6)

## C1

### Сохранить паузу после нового согласия

**Зависимости** — A3, [#1002](https://github.com/markmalina/gate/issues/1002).

**Основание.** В обоих режимах work и scheduled воспроизведено начало B через 5 секунд после A при новом согласии на остаток.

[`app/infrastructure/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequences.py) · [`app/infrastructure/reply_sends.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py) · [`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`tests/test_reply_reapproval_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_reapproval_postgres.py) · [`tests/test_reply_final_admission_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_final_admission_postgres.py)

### Порядок реализации

1. Общий расчёт нижней границы вынести в application/reply_sequences.
2. Брать максимум из назначенного времени, подтверждённого finished_at предыдущего элемента исходной цепи плюс согласованный интервал не менее 60 с и действующей паузы транспорта.
3. При смене идентификатора серии переносить проверяемую связь с предшественником в той же транзакции.
4. Предшественник неизвестен или время неполно — запретить автоматическое продолжение.
5. Применить расчёт при постановке, выборке и финальном допуске перед RPC.
6. Нельзя восстановить согласие из одного только текста.

### Проверка результата

На PG проверить A в T, входящее, новое согласие, попытки в +5, +59.999, +60, +90. На первых двух ноль вызовов B. Когда граница достигнута, один вызов B при прочих действительных правах. Повторный stop, подмена порядка или адресата, два процесса, рестарт, откат часов и более длинный интервал. В work фоновый подбор всегда 0.

**При остановке** — пока нарушение не исключено, не возобновлять хвост автоматически. Ранее переданные элементы сохранять в журнале.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## C2

### Линеаризовать остановку и последний допуск

**Зависимости** — C1, [#718](https://github.com/markmalina/gate/issues/718), [#1006](https://github.com/markmalina/gate/issues/1006).

**Основание.** Автоматическая остановка по входящему и явная команда владельца имеют общий остаток, но разные основания и права.

[`app/infrastructure/reply_sequence_state.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequence_state.py) · [`app/infrastructure/dialog_snapshots.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/dialog_snapshots.py) · [`app/infrastructure/reply_sends.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py) · [`app/application/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/reply_sequences.py) · [`tests/test_reply_sequence_tailstop_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequence_tailstop_postgres.py) · [`tests/test_reply_sequence_context_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequence_context_mcp.py)

### Порядок реализации

1. Зафиксировать единый порядок блокировок для контекста диалога, текущей версии серии и её попытки во всех путях записи.
2. Выбор ключа включает область, аккаунт, проект, диалог и точную серию.
3. У входящего проверять направление, факт нового события и связь с этим диалогом.
4. Отдельно проверить подтверждённое эхо.
5. Команда владельца использует проверенную ссылку и актуальную версию, не эвристику по тексту.
6. В одной транзакции сменить ревизию, остановить доступный хвост и записать причину.
7. Повтор той же команды возвращает текущее состояние.
8. После точки допуска уже начатая операция может завершиться.
9. Отразить её отдельно от остановленных.
10. Следующий элемент блокируется.

### Проверка результата

Расставить барьеры до резервирования, до допуска и после начала RPC. При stop до допуска 0 новых вызовов. После допуска максимум текущий. Противоположный аккаунт или соседний диалог не затронут. Остановленный остаток не исчезает после перезапуска. Проверить аудио, стикер и короткий текст как входящее, без семантического анализа. Сумма взаимоисключающих категорий равна размеру серии.

**При остановке** — при конфликте версии вернуть свежий статус без перезаписи подтверждения. Не отозвать уже состоявшийся эффект и не обещать такую возможность.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## C3

### Убрать полный обход исторических черновиков

**Зависимости** — C1, C2, A3.

**Основание.** _discover_sequence_rows выбирает все черновики с ключом серии и LEFT JOIN попыток. Лимит поверх этого запроса способен обрезать предшественника и ошибочно разрешить отправку.

[`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`app/infrastructure/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequences.py) · [`app/infrastructure/reply_sequence_state.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequence_state.py) · [`app/models/domain.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/domain.py) · [`tests/test_reply_sequences_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequences_postgres.py)

### Порядок реализации

1. Сначала измерить EXPLAIN (ANALYZE, BUFFERS) только на синтетической БД.
2. Сделать отдельный запрос готовых идентификаторов серий с устойчивым порядком due_at и ключом.
3. Вторым запросом получить все необходимые позиции, остановки, предшественника и попытки только этих серий.
4. Область идентичности не сокращать до sequence_id.
5. Проверить, что серия не пропадает за первой страницей заблокированных.
6. Если JSONB и расчёт границы мешают ограничить чтение, добавить восстанавливаемую проекцию reply_sequence_due с составным ключом области и серии, полями revision, next_position, due_at, blocked_reason.
7. Частичный индекс по due_at и ключу для незаблокированных.
8. Обновлять в одной транзакции со сменой состояния.
9. Источник истины остаётся в черновиках и попытках.
10. Отдельная миграция, пакетное заполнение только активных, сверка старой и новой выборки в режиме без отправки.

### Проверка результата

Набор 100 тысяч завершённых, 100 активных, пустой, повреждённый, остановленный хвост, две области с одним id. Совпадает множество и порядок разрешённых кандидатов с эталоном после C1/C2, нет новых допусков для неизвестного статуса. В Python не загружаются завершённые серии из всей истории. Снять строки, буферы, память, p50/p95 на 30 тиках. Проверить сбой и восстановление проекции.

**При остановке** — при расхождении выключить новую выборку, не включать два отправителя. Оставить индекс/проекцию до отдельного безопасного снятия.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## C4

### Дать независимым адресатам отдельные слоты

**Зависимости** — C2, C3, [#716](https://github.com/markmalina/gate/issues/716).

**Основание.** Ожидание сети внутри общего цикла задерживает следующего адресата. Один async semaphore не защищает от другой реплики.

[`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`app/main.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/main.py) · [`app/core/config.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/core/config.py) · [`tests/test_reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequences.py) · [`tests/test_reply_sequences_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequences_postgres.py)

### Порядок реализации

1. Ввести ограниченный диспетчер по проекту [#716](https://github.com/markmalina/gate/issues/716).
2. Начальное значение параллельности 1.
3. До повышения проверить общий лимит аккаунта, паузу, очередь и пул соединений.
4. Один активный элемент на ключ диалога во всех репликах.
5. Захватывать только готовую работу с доступным слотом.
6. Каждой задаче своя сессия.
7. Сетевой вызов вне транзакции.
8. До него повторить допуск, состояние серии и версию владения.
9. Неизвестный результат блокирует цепочку.
10. Справедливый обход готовых диалогов с устойчивым разрешением равенства.
11. При завершении процесса перестать брать новые позиции и сохранить исход незавершённых.

### Проверка результата

Два процесса и две независимые цели. При лимите 2 задержать A на барьере и доказать вход B до снятия барьера. При 1 сохраняется прежняя последовательность. Один и тот же адресат не пересекается. Общая пауза блокирует оба. Повтор квитанции не увеличивает sent_count. При сбое B, A завершается штатно.

**При остановке** — вернуть предел 1 после остановки выдачи новых слотов. Дождаться завершения либо зафиксировать неопределённые операции.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## C5

### Выдать одно уведомление и достоверный остаток

**Зависимости** — C2, [#1007](https://github.com/markmalina/gate/issues/1007).

**Основание.** Аудит остановки и получение уведомления владельцем — два разных факта. Ошибка канала уведомлений не должна оживить серию.

[`app/infrastructure/reply_sequence_state.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sequence_state.py) · [`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`app/api/mcp_routes.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py) · [`app/models/domain.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/domain.py) · [`tests/test_reply_sequence_context_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequence_context_mcp.py)

### Порядок реализации

1. Привязать событие уведомления к переходу и ревизии серии.
2. В транзакции остановки создать единственное задание с уникальным ключом область × серия × ревизия × тип.
3. Проверить пригодность существующего outbox и изоляцию типов до новой таблицы.
4. Доставлять только в уже проверенный личный канал по правилам [#1007](https://github.com/markmalina/gate/issues/1007).
5. Без адресата, содержимого и токенов в публичных отчётах.
6. Отображать подтверждённые, выполняющиеся, неопределённые, остановленные и ещё готовые позиции без двойного подсчёта.
7. Согласие на продолжение заново связывается с точным оставшимся списком.

### Проверка результата

Два одинаковых update плюс конкурирующий stop дают один переход и одно уведомление на причину согласно [#1007](https://github.com/markmalina/gate/issues/1007). Сбой после принятия уведомления транспортом не приводит к повтору. Отсутствующий канал виден как недоставленное уведомление. Статус доступен владельцу после рестарта, другой субъект не видит ссылки на серию.

**При остановке** — отключить только потребителя уведомлений и оставить журнал. Не пытаться доставить через иной чат.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## C6

### Принять весь сценарий серий

**Зависимости** — C1–C5, D2, [#722](https://github.com/markmalina/gate/issues/722).

**Основание.** Исходные PR [#719](https://github.com/markmalina/gate/issues/719)–[#721](https://github.com/markmalina/gate/issues/721) и [#724](https://github.com/markmalina/gate/issues/724) относятся к более старой базе. Их существование не доказывает непрерывную работу текущей установки.

[`app/worker/reply_sequences.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/reply_sequences.py) · [`app/infrastructure/reply_send_recovery.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_send_recovery.py) · [`tests/test_reply_sequence_tailstop_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_sequence_tailstop_postgres.py) · [`tests/test_reply_send_recovery_postgres.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_reply_send_recovery_postgres.py)

### Порядок реализации

1. Проверяющий собирает таблицу режим × длина × причина stop × стадия сбоя.
2. Включить 1, 2, 3, 50, 51, перестановку, неверную подпись, истекший допуск, повтор команды, разрыв подписки, рестарт и неизвестный результат.
3. Принять раздельно непрерывность получения входящих и способность отправлять.
4. Рабочая проверка по [#722](https://github.com/markmalina/gate/issues/722) только в разрешённой области и по минимальному сценарию.
5. Не использовать произвольного второго адресата для проверки параллельности.

### Проверка результата

1 и 51 отклонены до записи исполнимого задания. В 50 элементах 49 интервалов не меньше разрешённого порога на управляемых часах. Число вторичных эффектов 0. Для живой проверки раздельно предъявить время, порядок, факт stop и отсутствие отправки до повторного согласия. Отсутствующий маршрут явно остаётся непроверенным.

**При остановке** — при любой лишней отправке остановить новые допуски конкретного контура, не переигрывать попытки. Сохранить последовательность и подтверждения для сверки.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
