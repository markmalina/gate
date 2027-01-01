# Gate: текущий контекст и спецификация рабочих маршрутов

С 24.12.2026 для разработки действует [одно поручение на полный цикл](operations/GATE-TASK-AUTHORITY.md). При каждом выпуске Work сам проверяет границы, CI и ревизии. Срезы и старые допуски ниже не задают права на новую задачу.

Обязательная точка входа Gate Work. [Каноническая очередь #787](https://github.com/markmalina/gate/issues/787) · [AI WORK-RULES](https://github.com/markmalina/ai/blob/main/WORK-RULES.md) · [план восстановления и исторические критерии](GATE-RECOVERY-PLAN.md) · [метрики и расходы](GATE-METRICS.md).

## Программа #1008 · этапы 12–21

[Журнал контроллера](https://github.com/markmalina/gate/issues/1008) · [координация](https://github.com/markmalina/gate/issues/787) · [критерии 41/28](https://github.com/markmalina/gate/blob/6e5a7b83bbf8d4720a89aec0a1e712c9558ff68f/docs/audit/2026-12-27/CHECKLIST.md) · [независимая приёмка](https://github.com/markmalina/gate/issues/1016)

Срез на входе 30 декабря 2026 года сохранён в [#1008](https://github.com/markmalina/gate/issues/1008#issuecomment-8219100978).
Перед продолжением прочитайте последние записи, проверьте свободную аренду результата и единственного исполнителя выпуска.
Сопоставьте полные SHA main, установок Railway и source_sha приложения. Для BY отдельно проверьте происхождение пакета и railway.toml.
Состояние SLEEPING обеих личных служб проверяйте чтением своего разрешённого диалога. Не меняйте источник, сон или настройки для диагностики.

| Этап | Контроль и границы |
| --- | --- |
| 12 · [Telegram](https://github.com/markmalina/gate/issues/1012) | [Окно D2 v2 завершено](https://github.com/markmalina/gate/issues/1008#issuecomment-8202865027). Не продолжать. [Изолированный D2 принят](https://github.com/markmalina/gate/issues/1012#issuecomment-8291176256). Оба ответа, интервал 62 с и уведомление сверены. Не просить команду бота повторно. Для регрессии использовать [проверку из Work](operations/ACCEPTANCE-TRIAL.md#work). Не перезапускать исполнителя с активным планом. При неполной истории BY сохранять запрет. |
| 13–14 · [Выборка](https://github.com/markmalina/gate/issues/1011) и [серии](https://github.com/markmalina/gate/issues/722) | [Стенд C3](operations/REPLY-DISCOVERY-LAB.md) работает с временными таблицами. Рабочий индекс не входит в выпуск. Для C6 отдельно проверить Стоп, входящее, отмену, тишину, новый снимок, согласие на остаток, паузы, историю и уведомление. |
| 15–16 · [Поиск](https://github.com/markmalina/gate/issues/1010) и [файлы](https://github.com/markmalina/gate/issues/1012) | Каталог v1 допускает повтор тех же фильтров, v2 продолжать курсором. В каждом профиле сверять обе папки, охват и точное открытие. Не переносить результаты между Business, RU и BY. [Сверенную копию](https://github.com/markmalina/gate/issues/1150#issuecomment-8195921408) не считать доказательством исходной подписи. |
| 17–18 · [Аудио](https://github.com/markmalina/gate/issues/1013), [копии](https://github.com/markmalina/gate/issues/988) и [диск](https://github.com/markmalina/gate/issues/989) | Отдельно проверять версию оригинала, текст, доставку и оплату. Не повторять unknown. Для каждой recovery проверить последнюю квитанцию восстановления и доставку тревоги. Продвижение release/recovery-* запускает экспорт и требует действующего основания. |
| 19–21 · [Слои](https://github.com/markmalina/gate/issues/1014), [реестр](https://github.com/markmalina/gate/issues/1015), [H4](https://github.com/markmalina/gate/issues/1016) | Проверять граф, типы, конфигурацию, запуск воркеров и совместимость контрактов. Сохранить изоляцию AQUB, S1 и W1. Отдельный проверяющий фиксирует результат каждого сценария и шести дополнений на конечных версиях, включая возврат. |

Каждый выпуск проверять по [штатной процедуре](operations/GATE-TASK-AUTHORITY.md). Общий CI, установка, фактическое исполнение и приёмка владельцем учитываются отдельно. Старые решения и лимиты не возобновляются.

## Программа #1008 · исходная точка A1

[Координация](https://github.com/markmalina/gate/issues/1008#issuecomment-8122766065) · [Реестр 41 шага и 28 сценариев](https://github.com/markmalina/gate/blob/6e5a7b83bbf8d4720a89aec0a1e712c9558ff68f/docs/audit/2026-12-27/CHECKLIST.md) · [Регламент](https://github.com/markmalina/ai/blob/main/WORK-RULES.md)

Снимок 27.12.2026, 14:31–14:39 UTC (17:31–17:39 МСК). Сверять заново перед выпуском. База сравнения — [main 5fa411c2f1b825d2d9f575f1bc827e2ded0ed014](https://github.com/markmalina/gate/actions/runs/51914120029). Код приложения в этой версии совпадает с [A = a4cea36f2377f71d4f864df9eadf07caf1a1a69f](https://github.com/markmalina/gate/actions/runs/51808753258). [Четыре изменённых файла](https://github.com/markmalina/gate/compare/a4cea36f2377f71d4f864df9eadf07caf1a1a69f...5fa411c2f1b825d2d9f575f1bc827e2ded0ed014) относятся к recovery и тесту. Успех повторной попытки CI сам по себе не запускает процессы выпуска RU/BY, которые проверяют run_attempt = 1.

| Установка и запуск | Ожидание и наблюдение | Проверка и границы |
|---|---|---|
| gate-backend production, uvicorn app.main:app, alembic upgrade head | A → A на Railway и в source_sha. PostgreSQL 18.6. Ожидается 0131_gate_voice_cap, [ready](https://gate-production-bab1.up.railway.app/ready) подтверждает равенство наборов ревизий, номер в БД отдельно не читали | [live](https://gate-production-bab1.up.railway.app/live) alive, проверка БД и миграций ok. Снимок пользователя подтверждает одну доступную привязку Business. Не менять ожидающий пакет PostgreSQL |
| Telegram, Calls и Watch внутри app.main | A → A общий процесс. Отдельных SHA нет. Для внешнего запуска Watch отдельное наблюдение SHA отсутствует | Telegram Voice ready, Calls inbox без ошибки, у Watch пять незавершённых. [Предыдущие результаты](https://github.com/markmalina/gate/issues/787#issuecomment-8115985386) не переигрывать |
| gate-mtproto-s2 staging, uvicorn app.personal_telegram.s2_enrollment_web:app | A → A на Railway, самостоятельный SHA процесса неизвестен. Источник журнала RU настроен на PG17, точная ревизия БД не наблюдалась | Состояние после выбора собственного Saved SUCCESS. Проверка записи отдельно |
| Та же среда, uvicorn app.personal_telegram.by_enrollment_web:app | Пакет из A → 9f07dc429694f06e1741a4335af63878f6e92d94 на Railway. [Разница только railway.toml](https://github.com/markmalina/gate/compare/a4cea36f2377f71d4f864df9eadf07caf1a1a69f...9f07dc429694f06e1741a4335af63878f6e92d94) | После выбора собственного Saved SUCCESS. Не свидетельствует о второй привязке Business. В обоих случаях работают отдельные GitHub workflows, закреплённые источники не переключать |
| gate-recovery-main production и gate-recovery-ru staging, run.py backup main / ru | Ожидался main снимка, обе установки на нём. Раздельные release/recovery-main и release/recovery-ru | [Плановый результат](https://github.com/markmalina/gate/issues/988#issuecomment-8115972515) 135 и 4 таблицы, 338 внешних оригиналов. Не повторять экспорт для проверки check |
| Изолированные тесты, scripts/gate-baseline.mjs, ops/recovery/drill.py | Временные процессы. Постоянного стенда полной копии приложения в проверенных двух средах нет | Только синтетика. Прямые обращения к моделям и Telegram исключены. S1, W1 и AQUB вне исполнения |

От [b581f325](https://github.com/markmalina/gate/compare/b581f325be2ebefbc1ffc082108dd9c54a670d2f...5fa411c2f1b825d2d9f575f1bc827e2ded0ed014) до main снимка изменены 164 файла (+17 418, −412). В app/personal_telegram и app/api добавлены продолжение поиска и архива (#1074, #1075), контроль загрузки и пересылок (#1069, #1071). В app/application, app/infrastructure и app/worker изменены пауза, остановка, параллельность и уведомления (#1076, #1077, #1080). Учёт аудио уточнён в #1078 и #1079. Изменения ops/recovery в #1081 разделили хранилища. Живую серию по этим результатам не принимать.

### Повторная сверка без отправок

Python 3.12.16 в локальном Work, Node 24.24.0, зависимости по constraints/ci.txt, constraints/runtime.txt и отдельно ops/recovery/requirements.txt. Тестовые метки UTC. Даты в отчётах переводятся в Europe/Moscow.

1. `node scripts/gate-baseline.mjs sample` выдаёт gate-A1-v1. Из четырёх случаев к проверке сценария готов только control. Подмена SHA процесса даёт runtime_drift, отсутствие стенда — unavailable, отставание схемы при живом процессе — migration_failed. Проверить через `node --test tests/ops/gate-baseline.test.mjs`.
2. В приватном временном JSON объединить поля main (ожидаемая полная ревизия приложения), railway (status, sha), runtime (только service, environment, commit, source_sha из gate_get_status), live и ready (соответствующие ответы HTTP). `node scripts/gate-baseline.mjs gate observed.json` сверяет экземпляр. Не подставлять SHA за отсутствующие показания. Нулевой код только разрешает перейти к функциональной проверке.
3. `node scripts/gate-baseline.mjs catalog tools.json names.json` сравнивает ответ JSON-RPC tools/list с массивом имён текущего клиента без префикса подключения. 0 — имена совпали и пара управления серией присутствует, 1 — расхождение, 2 — неверный вход. [На исходной установке](https://github.com/markmalina/gate/issues/1006#issuecomment-8122799347) 104 имени, 3 только для приложения, 101 доступно модели на сервере, 100 в Work. Отсутствует gate_stop_reply_sequence. Отдельно сверить схемы, права и фактическую доступность. До этого не ставить живую серию.
4. `python -m pytest tests/test_recovery_freshness.py tests/test_recovery_app_folder.py` проверяет обнаружение пропуска и частичных наборов. Внешний монитор и доставка тревоги требуют самостоятельного доказательства. Не использовать вызов backup для теста мониторинга.

## Историческая точка отсчёта

Срез **26 ноября 2026, 08:38–08:47 МСК**. Перед действием сверяйте текущий `main`, установленную версию, очередь и допуск для выбранной операции. Коммит с документацией может находиться после установленной ревизии. В таком случае проверяйте состав разницы отдельно. [Срез 5 ноября](https://github.com/markmalina/gate/blob/ca066039c684e9f8c8f0f5224f8fb4d1a3b016a3/docs/GATE-CURRENT.md) сохранён в Git.

## Рабочая версия и проверенные маршруты

| Предмет | Что подтверждено | Доказательство |
| --- | --- | --- |
| База приложения, Gate Production, миграции | На момент сверки `main` и production совпадали на `56172f96e3c810649d5ee07420f7f5ac0cf2b966`. `/live` и `/ready` вернули 200, БД и миграции готовы. | [Ревизия](https://github.com/markmalina/gate/commit/56172f96e3c810649d5ee07420f7f5ac0cf2b966) · [CI](https://github.com/markmalina/gate/actions/runs/45684739864) · [выпуск](https://github.com/markmalina/gate/actions/runs/45686653999) · [готовность](https://gate-production-bab1.up.railway.app/ready) |
| Telegram Business | BY и RU готовы. Telegram voice сообщает `ready`, текущая очередь голосовых показывает 0 ожидающих, 0 в обработке и 0 с неопределённым исходом. Живая приёмка свежего ответа ведётся в #745. | [Приёмка #888](https://github.com/markmalina/gate/issues/888) · [сверка #745](https://github.com/markmalina/gate/issues/745#issuecomment-7183814865) |
| Watch → Mark | Новая запись прошла от Dropbox до одной карточки с полным текстом и общим ID. Защищённое чтение Gate M вернуло тот же текст; дубликатов в выборке из одной записи 0. | [Сквозная приёмка #770](https://github.com/markmalina/gate/issues/770#issuecomment-7096983689) |
| Dropbox Calls | Приём и распознавание обслуживают раздельные циклы. Calls включён, ожидающего запуска и ошибки Dropbox inbox в срезе нет. Короткая синтетическая запись прошла сквозную приёмку, сверка ревизий обновлена в #871. | [C2/C3 #788](https://github.com/markmalina/gate/issues/788#issuecomment-7084006245) · [приёмка #870](https://github.com/markmalina/gate/issues/870#issuecomment-7142577060) |
| Актуальность ответа | Guard установлен. Рабочий Gate вернул `context_changed` и `sent=false` для устаревшего RU-черновика. Входящее BY → RU прочитано через Gate после отправки из Telegram Web. | [PR #747](https://github.com/markmalina/gate/pull/747) · [живая квитанция](https://github.com/markmalina/gate/issues/745#issuecomment-7137546804) |
| Модель и история аудио | Сертификат X.509 проверен одним штатным синтетическим запросом. История обработки установлена и прочитана на трёх сохранённых записях: Watch, Calls и Telegram RU. | [X.509](https://github.com/markmalina/gate/issues/853#issuecomment-7078731386) · [история #862](https://github.com/markmalina/gate/issues/862#issuecomment-7094067972) |
| Рефакторинг | Читающие обработчики MCP, ASGI-запуск воркеров и общие проверки длительности выпущены. Схема статуса MCP и сборка голосовых Telegram вынесены. Восстановление Telegram voice выделено из Dropbox Calls в отдельный модуль, выход при UNKNOWN и защита от дублей проверены на PostgreSQL; выпуск #889 подтверждён. | [Ночной результат #787](https://github.com/markmalina/gate/issues/787) · [#880](https://github.com/markmalina/gate/issues/880) · [#882](https://github.com/markmalina/gate/issues/882) · [#888](https://github.com/markmalina/gate/issues/888) |

Архивный срез Gate M. Calls — 612 записей (350 завершённых, 73 замещённых, 189 незавершённых). Сводка причин охватывает все 189, структурированная выборка ограничена 100. Telegram voice — 29 незавершённых архивных записей. Watch — 67 доставленных и 40 ожидающих, против 36 ожидающих вечером 25 ноября. Числа относятся к разным маршрутам и срезам. Для Watch сверить ожидающие записи с квитанциями Mark, чтобы подтвердить причину роста. [Сводка Calls #886](https://github.com/markmalina/gate/issues/886) · [вечерняя квитанция #787](https://github.com/markmalina/gate/issues/787#issuecomment-7172587322).

## Контракты рабочих маршрутов

[Отправка документов из Work в точный личный диалог бота Telegram RU](runbooks/MTPROTO_RU_BOT_DOCUMENTS.md).

### Watch

Запись проходит Galaxy Watch → телефон/Dropsync → Dropbox `/Alpha/Voice` → защищённый архив Gate → транскрипция → закрытая карточка Mark. Событие загрузки в Dropbox отдельно от записи на часах. Один ID связывает оригинал, статус и текст, а ссылки на оригинал ведут через защищённый Gate. [Маршрут ранней карточки](operations/WATCH-EARLY-CARDS-RELEASE.md) · [публикация в Mark](operations/WATCH-MARK-PUBLICATION.md).

Повтор доставки, рестарт и потеря подтверждения разбираются по идентичности источника и сохранённым квитанциям. Не переводить запущенную операцию с неизвестным исходом обратно в очередь без сверки. Живой образец `n=1` показывает работоспособность маршрута. Для оценки P95 и устойчивости нужен согласованный период наблюдения и достаточная выборка.

### Calls

Webhook фиксирует ожидающее событие, цикл приёма читает Dropbox delta и сохраняет ревизию. Длительная обработка идёт в отдельном цикле. Текст и сводка доступны через защищённый архив Gate M. Решение о создании карточки Mark для каждого звонка остаётся отдельным. Общий `webhook_received_at` нельзя приписывать конкретному файлу. [Вход Calls](dropbox-call-intake.md) · [цикл воркера](../app/worker/dropbox_calls.py).

В #788 остаётся длинный оригинал, отклонённый по длительности. В исходниках предел Calls 60 минут и максимум 20 частей по 180 секунд. Согласовывать оба ограничения, полноту текста и поведение при неопределённом исходе. Сначала метаданные уже сохранённого оригинала и длинная синтетическая проверка. Массовый перезапуск архива требует отдельного решения.

### Транскрипция и чтение из Work

Серверный режим определяется [политикой Gate](policies/GATE_TRANSCRIPTION_MODEL_ACCESS_POLICY.md) и [точным model-access lock](../model-access.lock). По решению Марка работа по [#859](https://github.com/markmalina/gate/issues/859) на паузе до 25.12.2026. Показатель бюджета Gate относится к внутренней резервации. Остаток и доступность провайдера проверяются отдельно.

Gate M предоставляет защищённое чтение оригинала и сохранённого текста. Для распознавания самим Work отдельно доказываются наличие speech-инструмента, совместимая запись результата и отсутствие второго оплаченного вызова на ту же запись. Доступ к файлу сам по себе подтверждает только чтение.

### Актуальность ответа

Work читает последний ID сообщения при подготовке. Если перед допуском к отправке Gate обнаруживает смену контекста, операция возвращает `context_changed` и `sent=false`. [Контрольный сценарий #745](https://github.com/markmalina/gate/issues/745#issuecomment-7138499533).

Гарантия относится к событиям, уже сохранённым Gate к моменту допуска. Начатый внешний HTTP-запрос необратим. 24 ноября отдельно проверен отказ при устаревшем снимке. 26 ноября на production `56172f9` отправлено одно контрольное BY → RU, Gate принял свежий контекст, отправил один ответ RU → BY, и ответ подтверждён в Telegram Web получателя. #745 закрыта. [Отказ по устаревшему снимку](https://github.com/markmalina/gate/issues/745#issuecomment-7137546804) · [сквозная приёмка](https://github.com/markmalina/gate/issues/745#issuecomment-7188923870) · [протокол контрольной проверки](operations/DIALOG-SNAPSHOT-GUARD.md#одно-разрешение-на-контрольную-проверку).

## Оставшаяся очередь

| Приоритет | Результат и критерий |
| --- | --- |
| Аудиоархив | Сверить ожидающие Watch с квитанциями доставки в Mark. Calls и Telegram анализировать по обезличенным причинам. Для архивной переобработки нужен отдельный ограниченный сценарий. [#731](https://github.com/markmalina/gate/issues/731) · [#476](https://github.com/markmalina/gate/issues/476) · [#886](https://github.com/markmalina/gate/issues/886) |
| Длинный звонок, #788 | Полный текст выбранного оригинала, порядок всех частей без пробелов, подтверждённый расход и отсутствие дублей. [#788](https://github.com/markmalina/gate/issues/788) |
| Документация | Эти входные файлы поддерживают переоткрытие Work. Подробное описание архитектуры и рабочих маршрутов готовить после завершения рефакторинга. [#884](https://github.com/markmalina/gate/issues/884) |
| Контакты, #866 | Обновить и проверить инструкцию клиента MCP. Текущий head PR #867 конфликтует с `main`. Для Calls сначала нужен подтверждённый номер, которого текущая лента не передаёт. [#866](https://github.com/markmalina/gate/issues/866) · [PR #867](https://github.com/markmalina/gate/pull/867) |
| Очередь GitHub | Проверить незавершённые критерии, затем пометить карточки по фактическому состоянию. PR #864 хранит отдельную историю уже принятого Watch. W1 и S1 из #838/#781 остаются отдельными отложенными работами; frozen AQUB остаётся под действующей границей. [#864](https://github.com/markmalina/gate/pull/864) · [#838](https://github.com/markmalina/gate/issues/838) · [#781](https://github.com/markmalina/gate/issues/781) |

Для начала новых задач нужен проверяемый рабочий базис: зелёный CI точного SHA, последняя production-квитанция, понятный владелец и следующий шаг по каждому активному риску. Закрытие карточки требует выполненного критерия или явной передачи остатка. Историю, оригиналы и неопределённые исходы сохранять.

## Выпуск и продолжение работы

1. Прочитать [AGENTS.md](../AGENTS.md), [WORK-PARENT.json](../WORK-PARENT.json), [bootstrap](work-bootstrap.md) и рабочие правила.
2. В [#787](https://github.com/markmalina/gate/issues/787) найти конкретное issue, последнюю квитанцию и lease. Проверить актуальные commit, CI, production и незавершённые операции. Не начинать дублирующий этап при активном lease.
3. Зафиксировать один результат, базу, проверку, ограничения, исполнителя и отдельные состояния source, CI, merge, release и product acceptance.
4. Для разрешённого рабочего выпуска пользоваться зарегистрированным [#751](https://github.com/markmalina/gate/issues/751) на точном зелёном main, сверять полный отпечаток у провайдера и состояние сервиса. Разрешения и критерии восстановления приведены в AGENTS. Документация сама по себе не расширяет scope.
5. Данные и секреты оставлять в соответствующем защищённом контуре. В GitHub сохранять только дозволенные агрегаты, безопасные квитанции и ссылки. Неподтверждённый внешний исход не повторять вслепую.
