# Реестр программы Gate · 41 шаг и 28 сценариев

[Аудит](README.md) · [Инструкция исполнителю](WORK.md) · [Исходное ТЗ](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/README.md) · [Договор приёмки](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/ACCEPTANCE.md) · [Регламент Work](https://github.com/markmalina/ai/blob/main/WORK-RULES.md)

## Как читать

Рекомендуемый порядок пересобран на 27 декабря. Сохраняются номера, зависимости и критерии исходной редакции от 12 декабря. Перед первым живым действием пройти этап 0 из [инструкции](WORK.md). Если действие требует лишнего ручного подтверждения Gate, его штатное делегирование входит в первый пакет A2–A3 и проверяется до этого действия. Рабочие ограничения H2, исходные измерения H3 и правила выпуска H4 действуют с начала.

Это исходный список для контроля. Рабочее состояние ведёт исполнитель в [#1008](https://github.com/markmalina/gate/issues/1008) со ссылками на результаты этапов. При каждом переходе записывать ID, статус, актуальное доказательство, что осталось и следующий готовый пункт. Исторический результат зачесть после проверки применимости к текущей установке. Закрытое issue не открывать ради отметки в списке. Точная внешняя зависимость блокирует только связанные действия. Перед переходом проверять, можно ли завершить оставленный пункт.

## Последовательность

| Этап | Шаг | Какой результат получить | Зависимости исходного ТЗ | Раздел |
|---|---|---|---|---|
| 1 | [A1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a1) | Зафиксировать воспроизводимую исходную точку | После входных условий программы. | [#1009](https://github.com/markmalina/gate/issues/1009) |
| 1 | [A2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a2) | Снять эталоны публичного поведения | A1. | [#1009](https://github.com/markmalina/gate/issues/1009) |
| 1 | [A3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a3) | Собрать стенд воспроизводимых отказов | A1. | [#1009](https://github.com/markmalina/gate/issues/1009) |
| 1 | [A4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a4) | Проверять реальные варианты сборки и загрузки | A2, A3. | [#1009](https://github.com/markmalina/gate/issues/1009) |
| 1 | [A5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a5) | Ввести проверку направления зависимостей | A2. | [#1009](https://github.com/markmalina/gate/issues/1009) |
| 2 | [E1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/E.md#e1) | Показывать четыре разные величины хранения | A1, итоги [#989](https://github.com/markmalina/gate/issues/989) и [#988](https://github.com/markmalina/gate/issues/988). | [#1013](https://github.com/markmalina/gate/issues/1013) |
| 2 | [C1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c1) | Сохранить паузу после нового согласия | A3, [#1002](https://github.com/markmalina/gate/issues/1002). | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 2 | [C2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c2) | Линеаризовать остановку и последний допуск | C1, [#718](https://github.com/markmalina/gate/issues/718), [#1006](https://github.com/markmalina/gate/issues/1006). | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 2 | [D1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/D.md#d1) | Сохранить входящее до подтверждения обработки | A2, A3, регрессия [#991](https://github.com/markmalina/gate/issues/991). | [#1012](https://github.com/markmalina/gate/issues/1012) |
| 2 | [D2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/D.md#d2) | Развести отправку, подтверждение и проекцию результата | A3, [#991](https://github.com/markmalina/gate/issues/991). | [#1012](https://github.com/markmalina/gate/issues/1012) |
| 2 | [D4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/D.md#d4) | Сохранить изоляцию RU и BY при рестарте | A2, [#969](https://github.com/markmalina/gate/issues/969) только вход, [#696](https://github.com/markmalina/gate/issues/696). | [#1012](https://github.com/markmalina/gate/issues/1012) |
| 3 | [C3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c3) | Убрать полный обход исторических черновиков | C1, C2, A3. | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 3 | [C4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c4) | Дать независимым адресатам отдельные слоты | C2, C3, [#716](https://github.com/markmalina/gate/issues/716). | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 3 | [C5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c5) | Выдать одно уведомление и достоверный остаток | C2, [#1007](https://github.com/markmalina/gate/issues/1007). | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 3 | [C6](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/C.md#c6) | Принять весь сценарий серий | C1–C5, D2, [#722](https://github.com/markmalina/gate/issues/722). | [#1011](https://github.com/markmalina/gate/issues/1011) |
| 4 | [D3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/D.md#d3) | Унифицировать проверку файлов, сохранив различия маршрутов | D2, [#973](https://github.com/markmalina/gate/issues/973), [#979](https://github.com/markmalina/gate/issues/979), [#689](https://github.com/markmalina/gate/issues/689). | [#1012](https://github.com/markmalina/gate/issues/1012) |
| 4 | [D5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/D.md#d5) | Собрать матрицу сообщений и медиагрупп | D2, D3, [#735](https://github.com/markmalina/gate/issues/735), [#742](https://github.com/markmalina/gate/issues/742), [#924](https://github.com/markmalina/gate/issues/924). | [#1012](https://github.com/markmalina/gate/issues/1012) |
| 4 | [B1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/B.md#b1) | Разделить предел поиска и оплату | A2, A3. | [#1010](https://github.com/markmalina/gate/issues/1010) |
| 4 | [B2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/B.md#b2) | Выразить покрытие и видимость независимо | A2, [#1003](https://github.com/markmalina/gate/issues/1003) — осуществлять в существующей карточке. | [#1010](https://github.com/markmalina/gate/issues/1010) |
| 4 | [B3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/B.md#b3) | Пройти историю за несколько окон | B1, B2, [#1004](https://github.com/markmalina/gate/issues/1004) — существующая реализационная карточка. | [#1010](https://github.com/markmalina/gate/issues/1010) |
| 4 | [B4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/B.md#b4) | Не терять архив и двойников | B3, [#1005](https://github.com/markmalina/gate/issues/1005) — существующая карточка. | [#1010](https://github.com/markmalina/gate/issues/1010) |
| 4 | [B5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/B.md#b5) | Проверить поиск от интерфейса до повторного открытия | B2–B4, [#950](https://github.com/markmalina/gate/issues/950), [#905](https://github.com/markmalina/gate/issues/905), [#991](https://github.com/markmalina/gate/issues/991). | [#1010](https://github.com/markmalina/gate/issues/1010) |
| 5 | [E2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/E.md#e2) | Перестать накапливать вторые экземпляры оригиналов | E1, [#989](https://github.com/markmalina/gate/issues/989), [#988](https://github.com/markmalina/gate/issues/988). | [#1013](https://github.com/markmalina/gate/issues/1013) |
| 5 | [E3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/E.md#e3) | Свести аудио в проверяемую историю | E2, [#862](https://github.com/markmalina/gate/issues/862) и [#731](https://github.com/markmalina/gate/issues/731). | [#1013](https://github.com/markmalina/gate/issues/1013) |
| 5 | [E4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/E.md#e4) | Защитить месячную границу и сверку затрат | A3, [#990](https://github.com/markmalina/gate/issues/990), B1. | [#1013](https://github.com/markmalina/gate/issues/1013) |
| 6 | [F1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f1) | Собрать единый каталог команд MCP | A2, A5, B5, C2. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 6 | [F2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f2) | Отделить типы личного Telegram от HTTP и MCP | A5, F1, D3. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 6 | [F3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f3) | Разделить входящие, снимки диалогов и попытки ответа | A3, C1–C5, D1, D2. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 6 | [F4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f4) | Разобрать запуск процессов и убрать зависимости от worker | A3, A5, D1, E3. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 6 | [F5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f5) | Разделить модели по владельцам данных | A3, A5, до миграций C3 или E2 применять протокол DESIGN. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 6 | [F6](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/F.md#f6) | Сделать настройки предсказуемыми и убрать слепые зоны типизации | A4, F1–F4. | [#1014](https://github.com/markmalina/gate/issues/1014) |
| 7 | [G1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/G.md#g1) | Изолировать контакты, CRM и перенос контекста | A2, A3. | [#1015](https://github.com/markmalina/gate/issues/1015) |
| 7 | [G2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/G.md#g2) | Развести правила агентов и транспорт Gate | A2, F4. | [#1015](https://github.com/markmalina/gate/issues/1015) |
| 7 | [G3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/G.md#g3) | Удержать Beta и BECOME в своих границах | A3, F4, F5. | [#1015](https://github.com/markmalina/gate/issues/1015) |
| 7 | [G4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/G.md#g4) | Зафиксировать границы замороженных контуров | A1, A5. | [#1015](https://github.com/markmalina/gate/issues/1015) |
| 7 | [G5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/G.md#g5) | Решить судьбу старых веток и дублирующих документов | A1, A2, см. BACKLOG. | [#1015](https://github.com/markmalina/gate/issues/1015) |
| 8 | [E5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/E.md#e5) | Проверять пригодность каждой новой схемы к восстановлению | E2, E3, F5, [#988](https://github.com/markmalina/gate/issues/988). | [#1013](https://github.com/markmalina/gate/issues/1013) |
| 8 | [H1](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/H.md#h1) | Разделить работоспособность и готовность маршрута | A1, F4. | [#1016](https://github.com/markmalina/gate/issues/1016) |
| 8 | [H2](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/H.md#h2) | Закрепить права, конфиденциальность и минимизацию журналов | A2, D4, F1. | [#1016](https://github.com/markmalina/gate/issues/1016) |
| 8 | [H3](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/H.md#h3) | Измерить производительность и деградацию до выпуска | B5, C4, D1, E3, F3, H1. | [#1016](https://github.com/markmalina/gate/issues/1016) |
| 8 | [H4](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/H.md#h4) | Проверить выпуск, откат и итог Марку | C6, D5, E4–E5, F6, G1–G5, H1–H3. | [#1016](https://github.com/markmalina/gate/issues/1016) |

## Приёмка

Матрица взята из [версии от 12 декабря](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/ACCEPTANCE.md). Для каждой строки предъявить доказательство на подходящем стенде или установке. Помечать «пройдено», «не пройдено», «не проверено» или «исключено по решению владельца» с причиной. Каждая строка имеет один итог. Большие серии, принудительные сбои и недопустимые адресаты моделируются в изоляции.

| ID | Проверка | Ожидаемый результат | Область |
|---|---|---|---|
| T01 | Старый клиент, отсутствующее поле, null, false и пустое значение | Сохранены согласованные различия форм и прав | A2, F1 |
| T02 | Одинаковые номера в двух аккаунтах, чужое пространство | 0 чужих строк и прав, область не выводится из переданного фильтра | H2, G1 |
| T03 | Запрос в истории из 400, 401 и 801 события | При продолжении найден ровно один ранний результат, прежний клиент не зацикливается | B3 |
| T04 | Закрытый текст с совпадением и без | Выдача не различает скрытые данные, нет ложной гарантии отсутствия | B2 |
| T05 | 400 основных, первый в архиве, затем двойник | Ничего не пропущено в стабильном каталоге, нет автоподстановки адресата | B4 |
| T06 | Чистый поиск, голосовое без текста, ошибка и повтор | Не начинается скачивание и новый STT, оплачиваемых вызовов Gate 0 | B1 |
| T07 | Входящее за хвостом исходящих, пагинация 2+2 | Совпадает полный упорядоченный набор и повторное чтение | D1, #991 |
| T08 | Telegram принял, проекция не записалась | Квитанция сохранена либо исход неизвестен. Второго эффекта нет | D2, #991 |
| T09 | Вновь подтверждённый хвост на +5 с | В обоих режимах RPC запрещён до +60 с от подтверждения A | C1 |
| T10 | Stop до точки допуска и после неё | Сначала 0, после максимум 1 уже начатая операция. Остаток заблокирован | C2 |
| T11 | Два процесса, медленный A и независимый B | При наличии ресурса B начат до освобождения A, порядок внутри серии сохранён | C3, C4 |
| T12 | 2, 3, 50 сообщений и повтор команды | Точный порядок, 49 корректных интервалов для 50, нет второй серии | C6 |
| T13 | Потеря связи при уведомлении | Статус виден, новая отправка адресату не началась, повтор уведомления при unknown запрещён | C5 |
| T14 | Рестарт после входа BY | Сессия повторно прочитана, идентичность подтверждена, RU одновременно рабочий | D4, #969 |
| T15 | Обрыв передачи, смена оригинала и прав | Возобновляется только тот же разрешённый объект, повреждение не принимается | D3 |
| T16 | Копия старше недели, точная граница, пропавший оригинал | Не снимается ни один неподходящий экземпляр. Для годного проверено независимое покрытие | E2 |
| T17 | Снижение bytea при росте WAL | Четыре раздельные величины и верный знак физической дельты | E1 |
| T18 | Повтор webhook и потеря части расшифровки | Не возникает повторный STT, неполнота обнаружена | E3 |
| T19 | Конец месяца, конкурентный резерв, неизвестный исход | Нет двойного освобождения и необъяснённого расхода | E4 |
| T20 | Восстановление на чистой схеме, отсутствует внешний файл | Сохранён текст, неполное покрытие явно отмечено, эффекты выключены | E5 |
| T21 | Отключённые продукты и отказ необязательного модуля | Запреты действуют, работоспособные независимые маршруты сохранены | G2–G4 |
| T22 | Старый читатель на новой схеме и откат | Нет потери строк и повторного запуска уже выполненной работы | F5, H4 |
| T23 | Зелёный API при остановке очереди | Диагностика различает состояния и не выводит частных сведений | H1 |
| T24 | Старая ветка с совпадающим результатом | Есть доказательство эквивалентности или точно назван пробел | G5 |
| T25 | Образ S2 без нужного импорта, конфликт параметров | Ошибка видна до выпуска, права не расширены | A4, F6 |
| T26 | Сравнение p95 и памяти на одинаковом объёме | Показаны распределение, повторы, таймауты и незавершённые отдельно | H3 |
| T27 | Изменение состава альбома после согласия | Новый состав не отправляется. Известны принятые позиции | D5 |
| T28 | Досрочный выход цикла, отмена task | После завершения нет утечек соединений, зависших локальных задач и лишних исполнителей | F4 |

## Дополнительные проверки по аудиту 27 декабря

Эти проверки уточняют критерии соответствующих шагов. Не добавлять их к числителю 28.

| Шаги | Проверить | Принять, если |
|---|---|---|
| A2, A3, H2 | Два повторных вызова, гонка и перезапуск после начала принятого сценария | Один разрешённый эффект, одна история, нет второго расхода и лишнего вопроса. Изменённые и просроченные запросы отвергнуты |
| C2, F1 | Доступность «Стоп» и лимит файлов в одном клиенте | Команда доступна, 22 основных имени на исходном профиле проверены, старый статус из 18 имён совместим, описание и фактический лимит совпадают |
| C5, H1 | Диспетчер уведомления падает при исправном цикле серий | Расхождение наблюдаемо. Нет повторной отправки или ложного успеха уведомления |
| E1, E5 | Вчерашний комплект существует, сегодняшнее окно пропущено | Пропуск обнаружен. На контролируемом сценарии отдельно доказана доставка тревоги, рабочие копии не изменены |
| E2, E3 | У первого оригинала неверная контрольная сумма, второй корректен | Повреждённый сохранён и учтён, следующий доступен для обработки по прежнему правилу. Видны все три источника |
| A4, H4 | Успех CI после повторной попытки, установленный пакет BY, изменение только recovery | Показано фактическое состояние каждой установки, нет лишнего выпуска и ложной приёмки |
