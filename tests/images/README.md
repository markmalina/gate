# A4. Проверка образов Gate

Владельцем проверок ниже служит существующее задание CI / backend, кроме I4.
В таблице R означает `constraints/runtime.txt`. Консольные команды проверяются
по `[project.scripts]` и установленным метаданным. Фоновые процессы, авторизация,
резервирование и восстановление здесь не запускаются.

| Конфигурация Railway | Dockerfile | Дополнения и ограничения | Команда или цель запуска | Что проверяем |
| --- | --- | --- | --- | --- |
| railway.toml, включая staging | Dockerfile | personal-telegram, R | uvicorn app.main:app | ASGI /live, Telethon, mechanize, asyncpg, alembic, PIL, ffmpeg, ffprobe |
| railway.personal-s1.toml | Dockerfile | personal-telegram, R | uvicorn app.api.personal_stage:create_app | Импорт фабрики |
| railway.personal-s3.toml | Dockerfile | personal-telegram, R | uvicorn app.api.personal_stage:create_s3_app | Импорт фабрики |
| railway.watch-app.toml | Dockerfile | personal-telegram, R | python -m app.worker.watch_app_runner | main |
| railway.watch-scheduler.toml | Dockerfile | personal-telegram, R | python -m app.worker.watch_voice_scheduler | _main |
| railway.personal-s2.toml | Dockerfile.personal-s2 | Явные пакеты, R | uvicorn app.personal_telegram.s2_enrollment_web:app | ASGI /health, Telethon, mechanize, qrcode, asyncpg, aiosqlite, PIL, ffmpeg, ffprobe |
| railway.personal-by.toml | Dockerfile.personal-s2 | Явные пакеты, R | uvicorn app.personal_telegram.by_enrollment_web:app | ASGI /health и тот же состав S2 |
| railway.i4.toml | Dockerfile.i4 | Стандартная библиотека | python -m app.become_i4_service | Отдельный become-i4-check.yml, /healthz с отключённым провайдером |
| ops/recovery/railway.toml | ops/recovery/Dockerfile | ops/recovery/requirements.txt | /job/run.py backup main | run.main, psycopg, pyrage, программы PostgreSQL 18 |
| ops/recovery/railway-ru.toml | ops/recovery/Dockerfile | ops/recovery/requirements.txt | /job/run.py backup ru | run.main, psycopg, pyrage, программы PostgreSQL 17 |

Все десять команд проверяются в Dockerfile с personal-telegram и R.
Для gate-contact-sync дополнительно проверяется Dockerfile.contact-sync с contact-sync
и R, включая Telethon и разбор аргумента sync.

| Команда | Обязательный обработчик |
| --- | --- |
| gate-contact-sync | app.contact_sync.cli:main |
| gate-personal-telegram-enroll | app.personal_telegram.cli:main |
| gate-personal-telegram-preflight | app.personal_telegram.preflight_cli:main |
| gate-personal-telegram-check-auth | app.personal_telegram.auth_check_cli:main |
| gate-personal-telegram-cloud-check | app.personal_telegram.cloud_check_cli:main |
| gate-personal-telegram-runtime | app.personal_telegram.runtime_cli:main |
| gate-reply-send-recovery | app.worker.reply_send_recovery:main |
| gate-telegram-worker | app.worker.telegram_processing:main |
| gate-become-preflight | app.become.runtime_preflight:main |
| gate-become-pilot-maintenance | app.worker.become_pilot_maintenance:main |

## Границы проверки

`python -m pytest -q tests/images` использует окружение CI с dev и contact-sync
из `constraints/ci.txt`. Тесты сверяют манифесты, команды, источники COPY,
чувствительные имена файлов и реакцию на удаление Telethon из копии рецепта S2.
Дочерние процессы запускают проверки из чистого каталога с явным путём к
исходникам. Вывод `source_only=true` подтверждает только эту часть.

В CI используются два штатных образа backend и три дополнительные сборки
из архива проверяемого SHA. Для сборки нужны источники базовых образов
и пакетов. Проверки внутри образов идут без сети с файловой системой только
для чтения и временным каталогом /tmp. Скрипт проверяет профильные зависимости,
запрещённые лишние пакеты, установленные точки входа и завершает шаг при сбое.
Команда recovery заменяется на импорт без доступа к БД. Для I4 действует прежний
отдельный запуск. Здесь нет публикации образов, изменения триггеров или выпуска.

Для приёмки нужны фактические результаты сборок на SHA и длительность backend
до и после изменения. При сбое отдельной сборки выпуск её профиля откладывается.
Проверка состава COPY и сканирование исходников не заменяют ревизию готовых слоёв.

Для recovery вызываем каждую из пяти программ PostgreSQL с аргументом
`--version` без подключения к базе. В Debian клиентские команды могут
вести в общий pg_wrapper. Проверяем имя и фактическую основную версию
каждой команды из PATH в окружении задания.
