# Карта репозитория и измерения

[Программа](README.md) · [Все пути](FILES.md) · [Границы модулей](DESIGN.md)

Срез [b581f325](https://github.com/markmalina/gate/commit/b581f325be2ebefbc1ffc082108dd9c54a670d2f). 1 237 отслеживаемых путей до добавления этого комплекта. По каждому каталогу указан рабочий раздел. Это статический анализ исходников. Длина — число физических строк, включая комментарии и пустые. Для функции учтены строки от def до конца тела включительно. Уровень вложенности и сложность из длины не выводятся.

## Охват

| Область | Файлов всего | Python | Строк Python | Проверки |
|---|---:|---:|---:|---|
| .github | 13 | 0 | 0 | A4, H4 |
| agent_bundles | 20 | 0 | 0 | G2 |
| alembic | 138 | 137 | 20,022 | F5, E5 |
| app | 3 | 3 | 795 | F4, G3 |
| app/api | 52 | 51 | 21,990 | F1, H2 |
| app/application | 117 | 117 | 31,216 | F3, G |
| app/become | 2 | 2 | 85 | G3 |
| app/contact_sync | 7 | 7 | 864 | G1 |
| app/core | 8 | 8 | 1,706 | F6, H2 |
| app/infrastructure | 108 | 108 | 43,039 | F3–F4, C, D, E |
| app/models | 24 | 24 | 7,969 | F5 |
| app/personal_telegram | 64 | 64 | 19,032 | F2, B, D |
| app/services | 7 | 7 | 1,648 | D1, D2 |
| app/worker | 25 | 25 | 9,371 | F4, C, E |
| constraints | 2 | 0 | 0 | A4 |
| contracts | 45 | 0 | 0 | A2, G2 |
| docs | 158 | 1 | 103 | G5 |
| registry | 4 | 0 | 0 | F1, G2 |
| root | 20 | 0 | 0 | A4, F6, H4 |
| scripts | 11 | 11 | 1,068 | G5, H2 |
| src | 8 | 8 | 2,542 | G3 |
| tests | 401 | 384 | 103,853 | A2–A4, H3 |

Среди tests — 383 файла test_*.py. В app/models найдены 124 различных строковых __tablename__ в прямых присваиваниях класса. Отдельные модели runtime и динамические описания БД требуют сверки с фактическим каталогом. В app/api встречаются 33 декоратора post и 22 get по имени атрибута. Окончательный список доступных маршрутов получать после регистрации для каждого профиля A2.

## Все модули app от 1 000 строк

| Файл | Строки | Крупнейшая функция | Длина | Решение |
|---|---:|---|---:|---|
| [app/infrastructure/reply_sends.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py) | 2664 | [_finalize_success](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/reply_sends.py#L1004) | 233 | F3 · попытки и квитанции |
| [app/api/mcp_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py) | 2543 | [mcp_endpoint](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py#L261) | 307 | F1 · каталог и исполнение |
| [app/worker/telegram_processing.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/telegram_processing.py) | 2204 | [_run_from_settings](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/telegram_processing.py#L1209) | 811 | F4 · фабрики и остановка |
| [app/api/personal_product_mcp.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py) | 1651 | [dialog_product_call](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/personal_product_mcp.py#L1297) | 355 | F2 · адаптеры семейств |
| [app/api/mcp_status_schema.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_status_schema.py) | 1551 | данные и классы | — | F1 · схемы по семействам |
| [app/infrastructure/become_transcript_review.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_transcript_review.py) | 1403 | [apply_callback](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_transcript_review.py#L36) | 208 | G3 · переходы проверки |
| [app/models/become.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/become.py) | 1366 | данные и классы | — | G3 · группировать без DDL |
| [app/api/routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/routes.py) | 1365 | [telegram_webhook](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/routes.py#L169) | 305 | D1 · входящие и проекция |
| [app/models/domain.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/models/domain.py) | 1235 | данные и классы | — | F5 · владельцы таблиц |
| [app/personal_telegram/ru_history.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py) | 1232 | [_read_history](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/ru_history.py#L910) | 256 | F2 · чтение и видимость |
| [app/infrastructure/alpha_shadow_worker.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/alpha_shadow_worker.py) | 1178 | [_load_context](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/alpha_shadow_worker.py#L704) | 367 | G2 · выбор контекста |
| [app/application/mcp_inbox.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) | 1163 | [get_reply_context](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py#L283) | 461 | F3 · порты чтения |
| [app/infrastructure/aqub_food_media.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/aqub_food_media.py) | 1144 | [claim](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/aqub_food_media.py#L490) | 85 | G4 · сохранить заморозку |
| [app/worker/dropbox_calls.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/dropbox_calls.py) | 1133 | [_transcribe_recording](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/worker/dropbox_calls.py#L707) | 210 | E3, F4 · источник и обработка |
| [app/personal_telegram/command_store.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/command_store.py) | 1096 | [claim](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/command_store.py#L780) | 100 | F2 · права владения и очередь |
| [app/api/mcp_schemas.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_schemas.py) | 1037 | [_error_schema](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_schemas.py#L18) | 7 | F1 · совместимость схем |
| [app/personal_telegram/product_bridge.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py) | 1013 | [dialog_bridge](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py#L742) | 240 | F2 · разделить мосты |
| [app/infrastructure/become_voice_transcription.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_voice_transcription.py) | 1004 | [claim_or_resume](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/become_voice_transcription.py#L50) | 216 | G3 · захват и возобновление |

## Прямые импорты для A5

Подсчёт AST Import и ImportFrom с явным префиксом app, включая отложенные импорты внутри функций. Относительные, динамические и непрямые зависимости этим числом не охвачены. Наличие ребра не доказывает цикл.

| Где | Что импортируется | Шаг |
|---|---|---|
| [app/application/mcp_inbox.py L24](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py#L24) | app.infrastructure.dialog_snapshots | F3 |
| [app/application/mcp_inbox.py L729](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py#L729) | app.infrastructure.reply_sequence_state | F3 |
| [app/infrastructure/audio_original.py L14](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/audio_original.py#L14) | app.worker.dropbox_calls | F4 |
| [app/infrastructure/watch_voice_actions.py L38](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_actions.py#L38) | app.worker | F4 |
| [app/infrastructure/watch_voice_actions.py L39](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_actions.py#L39) | app.worker.dropbox_calls | F4 |
| [app/infrastructure/watch_voice_early_cards.py L30](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_early_cards.py#L30) | app.worker.dropbox_calls | F4 |
| [app/infrastructure/watch_voice_early_cards.py L35](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_early_cards.py#L35) | app.worker.watch_voice | F4 |
| [app/infrastructure/watch_voice_post_payment.py L31](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_post_payment.py#L31) | app.worker | F4 |
| [app/infrastructure/watch_voice_recovery.py L25](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/infrastructure/watch_voice_recovery.py#L25) | app.worker | F4 |
| [app/personal_telegram/group_attachment_transfer.py L20](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/group_attachment_transfer.py#L20) | app.api.personal_product_mcp | F2 |
| [app/personal_telegram/product_bridge.py L27](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py#L27) | app.api.mcp_results | F2 |
| [app/personal_telegram/product_bridge.py L28](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/personal_telegram/product_bridge.py#L28) | app.api.personal_product_mcp | F2 |

## Проверка типов

В pyproject.toml у 5 модулей ignore_errors. В 14 файлах app обнаружена директива внутри исходника. С учётом пересечения 18 уникальных путей. Ещё 28 точечных записей Ruff по репозиторию. Это другой механизм.

| Модуль | pyproject | В коде |
|---|---|---|
| [app/api/mcp_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_routes.py) | — | да |
| [app/api/mcp_transcription_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/mcp_transcription_routes.py) | — | да |
| [app/api/routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/routes.py) | да | — |
| [app/api/scoped_admin.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/scoped_admin.py) | — | да |
| [app/api/sprint10_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint10_routes.py) | — | да |
| [app/api/sprint11b_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint11b_routes.py) | — | да |
| [app/api/sprint14_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint14_routes.py) | да | — |
| [app/api/sprint14b_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint14b_routes.py) | — | да |
| [app/api/sprint15b_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint15b_routes.py) | — | да |
| [app/api/sprint16_raw_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint16_raw_routes.py) | — | да |
| [app/api/sprint16d_clean_inbox_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint16d_clean_inbox_routes.py) | — | да |
| [app/api/sprint17_send_draft_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint17_send_draft_routes.py) | — | да |
| [app/api/sprint18b_draft_ux_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint18b_draft_ux_routes.py) | — | да |
| [app/api/sprint9_routes.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/api/sprint9_routes.py) | да | да |
| [app/application/mcp_inbox.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_inbox.py) | — | да |
| [app/application/mcp_status.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/application/mcp_status.py) | — | да |
| [app/main.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/main.py) | да | — |
| [app/services/telegram.py](https://github.com/markmalina/gate/blob/b581f325be2ebefbc1ffc082108dd9c54a670d2f/app/services/telegram.py) | да | — |

## Как повторить

На чистом checkout указанной ревизии получить git ls-files. Сгруппировать app по второму сегменту, прочие файлы по первому каталогу. Python 3.12, ast.parse, ast.walk по FunctionDef и AsyncFunctionDef, размер end_lineno − lineno + 1. Для размеров файла использовать len(Path(path).read_text().splitlines()). Для Settings посчитать прямые AnnAssign в теле класса. Для DDL обязательно использовать F5. Для очереди заново проверить открытые issues и PR отдельно по текущей дате.
