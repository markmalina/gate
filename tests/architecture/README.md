# A5 · Направление зависимостей Gate

[ТЗ A5](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/A.md#a5) ·
[Исходная опись](https://github.com/markmalina/gate/blob/f206bf5fc395466f562ddbf9b238fbd55e975661/docs/design/2026-12-12/INVENTORY.md#прямые-импорты-для-a5) ·
[#1009](https://github.com/markmalina/gate/issues/1009)

## Измерение

Оба дерева проверены одной версией скрипта. Считаем пары модулей, включая
локальные импорты в функциях. Например, `from app.worker import watch_voice`
указывает на модуль `app.worker.watch_voice`. Одинаковая пара учитывается
один раз. Разрешены относительные пути и импорты подмодулей через пакет.

| Показатель | [12 декабря](https://github.com/markmalina/gate/commit/b581f325be2ebefbc1ffc082108dd9c54a670d2f) | [27 декабря](https://github.com/markmalina/gate/commit/5fa411c2f1b825d2d9f575f1bc827e2ded0ed014) |
|---|---:|---:|
| Файлы Python в app | 416 | 449 |
| Зависимости вне TYPE_CHECKING | 1 615 | 1 845 |
| Зависимости под TYPE_CHECKING | 6 | 6 |
| application → infrastructure | 2 | 2 |
| personal_telegram → api | 3 | 4 |
| infrastructure → worker | 7 | 7 |
| Обратные связи под TYPE_CHECKING | 0 | 0 |
| Рёбра внутри циклических компонент | 14 | 14 |
| Директивы подавления проверок | 30 | 30 |
| Позиции Any на границах | 423 | 517 |

За период прибавилось 230 рёбер вне TYPE_CHECKING. Состав 14 циклических рёбер
в четырёх компонентах не изменился. Они связывают обработчики входящих Telegram,
регистрацию и схемы MCP, два модуля форматирования и обработку Watch.
Дополнительная обратная связь к 12 исходным появилась в
[работе #1021](https://github.com/markmalina/gate/commit/d13504de67eebb7459eedf52241434242a5193b0).
BY использует общий ограниченный по размеру разборщик MCP. В F2 перенести
разборщик в нейтральный модуль с сохранением ограничений размера и формата
для RU и BY. До переноса эта конкретная пара учитывается как долг.
Цель после F2–F4 по трём направлениям равна нулю.

## Проверка и сравнение

Запустить в корне проекта на Python 3.12. Проверка pytest входит в общий CI.
Полный граф до и после изменения сохраняется по команде с флагом `--graph`.

```sh
python scripts/gate_layers.py
python -m pytest tests/architecture
python scripts/gate_layers.py --graph > /tmp/gate-graph.json
sha256sum /tmp/gate-graph.json
```

Контрольные суммы полных отчётов в UTF-8 с переводами строк LF

| Дерево | SHA-256 |
|---|---|
| b581f325 | `08fbe5d2b31151c7dbce678e829a7a6fec0266c3f5eeb526b8cd1d1ff4342fd4` |
| 5fa411c2 | `c9022a8261e6283a8f3cb7251cadece8d4146682026142a9715682bac2532ab8` |

Для сверки архивного дерева без изменения рабочей копии выполнить в корне
проекта с новым скриптом. Анализ использует только файлы app и pyproject.toml.

```sh
tree="$(mktemp -d)"
git archive b581f325be2ebefbc1ffc082108dd9c54a670d2f app pyproject.toml | tar -x -C "$tree"
python - "$tree" <<'PY'
import hashlib, json, sys
from pathlib import Path
from scripts.gate_layers import scan
report = scan(Path(sys.argv[1]))
data = (json.dumps(report, indent=2, ensure_ascii=False) + "\n").encode()
print(hashlib.sha256(data).hexdigest())
PY
```

## Изменение реестра

[reviewed.json](reviewed.json) содержит точные пары модулей с назначением
и шагом погашения долга. При удалении зависимости в том же PR удалить её
строку. Пустое обоснование, новое ребро по трём направлениям, новая дуга
цикла или сохранённое неиспользуемое исключение ломают тест. Автообновления
нет. Любое расширение требует отдельного обоснования в PR. Прочие зависимости
попадают в отчёт без запрета.

Дополнительно сверяются файловые директивы mypy и Ruff/Flake8, глобальные
ignore_errors и исключения Ruff ALL из pyproject.toml, а также прямые
и вложенные Any в публичных сигнатурах, конструкторах и портах Protocol.
Анализ статический. Он не загружает код, не раскрывает произвольные псевдонимы
типов, динамические импорты и переопределения имён во время выполнения.
Обычная проверка mypy и проверки загрузки пакетов остаются обязательными.
