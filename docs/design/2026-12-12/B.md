# B · Поиск, границы результатов и стоимость

[Программа #1008](https://github.com/markmalina/gate/issues/1008) · [Порядок работ](README.md) · [Архитектура](DESIGN.md) · [Связанные карточки](BACKLOG.md)

**Проверяемый результат.** Марк находит разрешённое сообщение за границей первой выборки и видит, где поиск остановился и требовалась ли оплата.

Проект от 12.12.2026. Каждый номер ниже можно выдать отдельному Work после разрешения старта. Для существующей карточки дополняется только её недостающая часть. Роль исполнителя, ограничения, проверки и форма сдачи определены в [едином договоре](ACCEPTANCE.md). Имена новых типов и структур — предложения. Ссылки на код указывают точный исходный срез.

## Задачи

- [B1 · Разделить предел поиска и оплату](#b1)
- [B2 · Выразить покрытие и видимость независимо](#b2)
- [B3 · Пройти историю за несколько окон](#b3)
- [B4 · Не терять архив и двойников](#b4)
- [B5 · Проверить поиск от интерфейса до повторного открытия](#b5)

## B1

### Разделить предел поиска и оплату

**Зависимости** — A2, A3.

**Основание.** budget в _read_history ограничивает сканирование. Оплата обычного поиска по этому коду не установлена. Нельзя объявить стоимость всего чата или стороннего клиента нулевой на этом основании.

[`app/personal_telegram/ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) · [`app/personal_telegram/dialog_catalog.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/dialog_catalog.py) · [`app/personal_telegram/ru_read_admission.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_read_admission.py) · [`app/api/personal_product_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) · [`app/infrastructure/openai_project_budget.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_project_budget.py) · [`app/infrastructure/openai_report.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/openai_report.py) · [`tests/test_personal_ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_history.py)

### Порядок реализации

1. Сначала трассировать от вызова MCP до всех внешних адаптеров для каталога, сообщений, входящих, «Избранного» и точечного чтения.
2. Раздельно считать запросы Telegram, строки, повторы, ожидания, обращения к моделям, голосовому распознаванию, платёжному адаптеру и записи в журнал расходов Gate.
3. Отчёт на один вызов и на всю цепочку страниц строить по локальной корреляции без текста.
4. Обычный поиск работает по доступному тексту, готовые расшифровки использовать лишь в рамках действующего права и отдельной области.
5. Скачивание, новый STT, генерация, web search и платная опция Telegram запрещены как скрытый запасной ход.
6. Для предложенного режима с оплатой возвращать отдельный отказ paid_operation_not_enabled без списания.
7. Сам режим не реализовывать.
8. Если найдено существующее списание, до изменения связать с операцией и квитанцией, оформить расхождение в [#990](https://github.com/markmalina/gate/issues/990).

### Проверка результата

Матрица 0/1/400/401/801, фильтр, архив, скрытое, отмена, timeout, FloodWait, повтор страницы. Счётчики подменных платных портов и изменения денежных резервов равны 0. RPC учитываются, ожидание остановлено до нового разрешённого времени. При недоступной телеметрии стоимость unknown. При наличии подтверждения формулировка «Gate не вызывал платные API для этого поиска». Никаких выводов о подписке ChatGPT.

**При остановке** — при неожиданном платном пути остановить расширенное чтение, сохранить счёт и корреляцию без секретов. Автоповтор, смена тарифа и бюджета запрещены.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## B2

### Выразить покрытие и видимость независимо

**Зависимости** — A2, [#1003](https://github.com/markmalina/gate/issues/1003) — осуществлять в существующей карточке.

**Основание.** На FakeTelegram при noforwards для искомого текста возможны empty и complete одновременно с недоступностью текста. Полный обход и возможность проверки содержимого независимы.

[`app/personal_telegram/ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) · [`app/api/personal_product_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) · [`app/personal_telegram/product_bridge.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py) · [`tests/test_personal_ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_history.py)

### Порядок реализации

1. Сохранить отдельные признаки остановки обхода, доступности проверки текста и числа совпадений согласно [#1003](https://github.com/markmalina/gate/issues/1003).
2. Выделить project_visible → evaluate_filter → accumulate_coverage.
3. Запрет на текст проверяется до фильтрации, даже при owner_view.
4. Доступный нетекстовый объект без подписи не превращать в скрытый.
5. Результат непроверяемой строки не зависит от её содержимого.
6. Накопленное ограничение сохраняется между страницами.
7. Для старого клиента передавать правдивую формулировку в поддерживаемом поле ответа.

### Проверка результата

Пары скрытых строк с совпадением и без него дают неразличимую выдачу. Проверить совпадение среди других открытых сообщений, отсутствие фильтра, сочетание с частичным обходом, скрытие на первой странице и пустую последнюю. Не выдавать ни текст, ни признаки совпадения скрытого фрагмента. Доказательство — поверхность MCP и её отображение.

**При остановке** — если клиент теряет причину, приостановить категорический отрицательный ответ и вернуть ограничение покрытия.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## B3

### Пройти историю за несколько окон

**Зависимости** — B1, B2, [#1004](https://github.com/markmalina/gate/issues/1004) — существующая реализационная карточка.

**Основание.** При N=401 и 801 единственный самый ранний needle недостижим после первого окна в исходном режиме. Предел одной страницы и предел окна имеют разный смысл.

[`app/personal_telegram/ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) · [`app/personal_telegram/ru_events.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_events.py) · [`app/personal_telegram/by_contract.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/by_contract.py) · [`tests/test_personal_ru_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_history.py) · [`tests/test_personal_by_dialog.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_by_dialog.py)

### Порядок реализации

1. Оставить привычный режим.
2. В расширенном continue_scan на первом вызове дать resume_cursor на границе окна.
3. Обычный cursor обслуживает выдачу страницы.
4. Хранить границу выборки на начало, разрешённые источники, направление, последнее потреблённое событие каждого потока, сортировку по времени с разрешением равенства, область прав, контроль фильтра, скрытые зоны, срок и версию.
5. После read-ahead не пропускать ещё не выданный элемент.
6. На новом окне сбросить только счётчик окна.
7. Доступ перепроверять.
8. Курсор не даёт нового права.
9. Не помещать в него открытый запрос.
10. Соблюдать контракт [#1004](https://github.com/markmalina/gate/issues/1004) по размеру и совместимости.

### Проверка результата

Сравнить конкатенацию с эталонной сортировкой для 1–3 потоков, обоих направлений, одинаковых дат и локальных ID, удалений и новой вставки между страницами. Набор 400/401/801 находит id=1 ровно один раз после 0/1/2 дополнительных окон. Подмена scope, владелец, истечение, повреждение, отсутствие прогресса завершаются явной причиной. Повторить регрессию [#994](https://github.com/markmalina/gate/issues/994) с длинным Unicode без изменения BY.

**При остановке** — отключить расширение для новых запросов. Старые токены читать до штатного срока или возвращать явный restart_required без незаметного старта сначала.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## B4

### Не терять архив и двойников

**Зависимости** — B3, [#1005](https://github.com/markmalina/gate/issues/1005) — существующая карточка.

**Основание.** После восьми порций по 50 может остаться pending или непроверенная папка. Номер позиции меняется при закреплении и перемещении.

[`app/personal_telegram/dialog_catalog.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/dialog_catalog.py) · [`app/personal_telegram/rx_operations.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/rx_operations.py) · [`app/api/personal_product_mcp.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) · [`tests/test_personal_dialog_catalog.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_dialog_catalog.py)

### Порядок реализации

1. Состояния разнести на folder, exhausted_by_source, window_consumed, pending и позицию следующего RPC.
2. Сначала допоказать pending.
3. Делать переход main → archive один раз после реального конца main.
4. Дедупликация по типу и идентичности peer в аккаунте, не по имени.
5. Вести ограниченное защищённое состояние согласно [#1005](https://github.com/markmalina/gate/issues/1005).
6. Если состав изменился и гарантировать полноту уже нельзя, пометить изменение.
7. При неоднозначности или частичном поиске не выбирать адресата по первому результату.

### Проверка результата

Тесты 405 в одной папке, 400+1 в архиве, пустая основная, две метки одного имени, исчезнувшая карточка, закреплённый дубль, перемещение между окнами и запрос не своей папки. На стабильной выборке все карточки ровно один раз, ноль отправок и неожиданных чтений текста.

**При остановке** — вернуть прежний лимит с явным partial. Не очищать общий кэш или каталог.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)

---

## B5

### Проверить поиск от интерфейса до повторного открытия

**Зависимости** — B2–B4, [#950](https://github.com/markmalina/gate/issues/950), [#905](https://github.com/markmalina/gate/issues/905), [#991](https://github.com/markmalina/gate/issues/991).

**Основание.** Результат по подстроке, наличие ответа в диалоге и полномочия на скачивание отвечают на разные вопросы.

[`app/personal_telegram/saved_messages_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/saved_messages_history.py) · [`app/personal_telegram/ru_channels.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_channels.py) · [`app/personal_telegram/owner_dialog_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/owner_dialog_history.py) · [`app/application/mcp_inbox.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) · [`tests/test_saved_messages_history.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_saved_messages_history.py) · [`tests/test_personal_ru_channels.py`](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/tests/test_personal_ru_channels.py)

### Порядок реализации

1. Собрать сценарную таблицу для каталога, истории, входящих, канала, Saved и бизнес-контекста.
2. По каждой строке отметить допустимые фильтры, время UTC, видимую зону МСК, реальную гарантию порядка, доступность продолжения, происхождение результата.
3. Введённую дату переводить в границы согласно текущему контракту, зафиксировать включение краёв.
4. В установленном клиенте проверить доступный собственный тестовый диапазон, повторно открыть разрешённую ссылку на сообщение.
5. Проверку ответа вести по исходному событию и контексту независимо от видимой подстроки.
6. Не расширять области каналов и групп.

### Проверка результата

На синтетике фраза находится до и после полуночи МСК, при редактировании, одинаковом времени, пропущенном фрагменте и в разных разрешённых источниках. Совпадают упорядоченные идентичности, число повторов 0. Показаны число обращений, длительность и границы результата. Большую выборку не создавать в Telegram ради демонстрации.

**При остановке** — при несовпадении пометить только проблемный источник неполным. Повторное открытие не запускает действие.

[К списку раздела](#задачи) · [Единый протокол проверки](ACCEPTANCE.md)
