"""Generate a structural inventory without constructing Settings or reading an env file."""

import ast
import re
import tomllib
from collections import defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SECRET = re.compile(
    r"password|account|api_key|secret|token|key|database|dsn|url|subject|workspace|"
    r"username|connection|installation|client_id|permit|credential|digest|grant|"
    r"phone|email|agent_id|chat_id|path|folder|salt|private|owner|project_id|identity"
)


def inventory(root: Path = ROOT) -> str:
    fields = ast.parse((root / "app/core/config.py").read_text())
    model = next(n for n in fields.body if isinstance(n, ast.ClassDef) and n.name == "Settings")
    consumers: dict[str, set[str]] = defaultdict(set)
    for path in sorted((root / "app").rglob("*.py")):
        if path == root / "app/core/config.py":
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                consumers[node.attr].add(path.relative_to(root / "app").as_posix())
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.isidentifier():
                    consumers[node.value].add(path.relative_to(root / "app").as_posix())
    config = tomllib.loads((root / "railway.toml").read_text())
    production = config["deploy"]["startCommand"]
    staging = config["environments"]["staging"]["deploy"]["startCommand"]
    lines = [
        "# Gate · Источники конфигурации",
        "",
        "[Программа #1008](https://github.com/markmalina/gate/issues/1008) · "
        "[F6](https://github.com/markmalina/gate/issues/1014) · "
        "[Регламент](https://github.com/markmalina/ai/blob/main/WORK-RULES.md)",
        "",
        "Снимок структуры Settings из исходного кода. Сборка командой "
        "`python scripts/gate_config_inventory.py`. Действующие значения не читаются. "
        "Показаны только статические численные и логические значения по умолчанию "
        "для полей вне чувствительной категории. Остальные скрыты.",
        "",
        "Среда имеет приоритет над .env. Отдельно указаны экспортируемые переменные "
        "из railway.toml. Совпадения по атрибуту и строковому имени служат указателями "
        "для проверки кода. Они могут включать одноимённые поля других классов. "
        "Динамические обращения требуют отдельного анализа.",
        "",
        "| Имя | Тип | Alias | По умолчанию | Источник | Потенциальные потребители в app | Класс |",
        "|---|---|---|---|---|---|---|",
    ]
    for field in model.body:
        if not isinstance(field, ast.AnnAssign) or not isinstance(field.target, ast.Name):
            continue
        name = field.target.id
        annotation = ast.unparse(field.annotation).replace("|", "&#124;")
        value = field.value
        alias = name
        if isinstance(value, ast.Call):
            args = {kw.arg: kw.value for kw in value.keywords}
            if "validation_alias" in args:
                alias = ast.literal_eval(args["validation_alias"])
                assert isinstance(alias, str) and alias.isidentifier()
            value = args.get("default")
        sensitive = SECRET.search(name) or SECRET.search(alias.lower()) or "Secret" in annotation
        default = "скрыто"
        if not sensitive and isinstance(value, ast.Constant):
            if isinstance(value.value, bool | int | float) or value.value is None:
                default = str(value.value)
        sources = ["env"]
        for label, script in (("production", production), ("staging", staging)):
            if f"export {alias}=" in script:
                sources.append(label)
        uses = ", ".join(sorted(consumers[name] | consumers[alias])) or "проверить вручную"
        category = "чувствительное" if sensitive else "служебное"
        lines.append(
            f"| {name} | {annotation} | {alias} | {default} | {', '.join(sources)} | "
            f"{uses} | {category} |"
        )
    return "\n".join(lines) + "\n"


if __name__ == "__main__":
    (ROOT / "docs/operations/CONFIG-INVENTORY.md").write_text(inventory(), encoding="utf-8")
