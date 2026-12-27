"""Static Gate dependency report. This script never imports the application."""

import argparse
import ast
import json
import re
import tokenize
import tomllib
from collections import Counter, defaultdict
from collections.abc import Iterator
from importlib.util import resolve_name
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RULES = {
    "application": "infrastructure",
    "personal_telegram": "api",
    "infrastructure": "worker",
}
BASELINE = ROOT / "tests" / "architecture" / "reviewed.json"
Edge = tuple[str, str]


def qualified(name: str, aliases: dict[str, str]) -> str:
    head, dot, rest = name.partition(".")
    return aliases.get(head, head) + dot + rest


def typing_names(tree: ast.Module) -> dict[str, str]:
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                if item.name in ("typing", "typing_extensions"):
                    aliases[item.asname or item.name] = "typing"
        if isinstance(node, ast.ImportFrom) and node.module in ("typing", "typing_extensions"):
            for item in node.names:
                aliases[item.asname or item.name] = "typing." + item.name
    return aliases


def classify(node: ast.AST, aliases: dict[str, str]) -> str:
    if isinstance(node, ast.Name | ast.Attribute):
        return qualified(ast.unparse(node), aliases)
    return ""


def guards(node: ast.AST, aliases: dict[str, str]) -> tuple[bool, bool]:
    """Indicate branches guaranteed unreachable when TYPE_CHECKING is false."""
    if classify(node, aliases) == "typing.TYPE_CHECKING":
        return True, False
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        yes, no = guards(node.operand, aliases)
        return no, yes
    if isinstance(node, ast.BoolOp):
        clauses = [guards(value, aliases) for value in node.values]
        if isinstance(node.op, ast.And):
            return any(a for a, _ in clauses), all(b for _, b in clauses)
        return all(a for a, _ in clauses), any(b for _, b in clauses)
    return False, False


def imports(
    node: ast.AST, package: str, modules: set[str], aliases: dict[str, str], typed: bool = False
) -> Iterator[tuple[str, bool]]:
    if isinstance(node, ast.If):
        yes, no = guards(node.test, aliases)
        for branch, hidden in ((node.body, yes), (node.orelse, no)):
            for child in branch:
                yield from imports(child, package, modules, aliases, typed or hidden)
    elif isinstance(node, ast.Import):
        for item in node.names:
            yield item.name, typed
    elif isinstance(node, ast.ImportFrom):
        base = resolve_name("." * node.level + (node.module or ""), package)
        for item in node.names:
            submodule = base + "." + item.name
            yield submodule if submodule in modules else base, typed
    else:
        for child in ast.iter_child_nodes(node):
            yield from imports(child, package, modules, aliases, typed)


def cycle_edges(edges: set[Edge]) -> set[Edge]:
    """Keep every edge internal to an SCC, including new chords and self loops."""
    graph = defaultdict(set)
    for source, target in edges:
        graph[source].add(target)
    index = {}
    low = {}
    stack = []
    active = set()
    result = set()

    def visit(node):
        index[node] = low[node] = len(index)
        stack.append(node)
        active.add(node)
        for target in graph[node]:
            if target not in index:
                visit(target)
                low[node] = min(low[node], low[target])
            elif target in active:
                low[node] = min(low[node], index[target])
        if index[node] == low[node]:
            group = set()
            while node not in group:
                item = stack.pop()
                active.remove(item)
                group.add(item)
            for source in group:
                result.update((source, target) for target in graph[source] & group)

    for node in list(graph):
        if node not in index:
            visit(node)
    return result


def any_kind(annotation: ast.AST | None, aliases: dict[str, str]) -> str:
    if annotation is None:
        return ""
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        try:
            annotation = ast.parse(annotation.value, mode="eval").body
        except SyntaxError:
            return ""
    if classify(annotation, aliases) in {"Any", "typing.Any"}:
        return "direct"
    if isinstance(annotation, ast.Subscript):
        outer = classify(annotation.value, aliases)
        if outer in {"Literal", "typing.Literal"}:
            return ""
        if outer in {"Annotated", "typing.Annotated"} and isinstance(annotation.slice, ast.Tuple):
            return any_kind(annotation.slice.elts[0], aliases)
    if any(any_kind(child, aliases) for child in ast.iter_child_nodes(annotation)):
        return "nested"
    return ""


def any_boundaries(
    body: list[ast.stmt], prefix: str, aliases: dict[str, str], protocol: bool = False
) -> Iterator[str]:
    """Public call signatures and protocol attributes, including container arguments."""
    for node in body:
        if isinstance(node, ast.ClassDef):
            is_port = any(
                classify(base.value if isinstance(base, ast.Subscript) else base, aliases)
                in {"Protocol", "typing.Protocol"}
                for base in node.bases
            )
            yield from any_boundaries(node.body, prefix + "." + node.name, aliases, is_port)
        if (
            isinstance(node, ast.AnnAssign)
            and protocol
            and (kind := any_kind(node.annotation, aliases))
        ):
            yield prefix + "." + ast.unparse(node.target) + ":" + kind
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        if not protocol and node.name.startswith("_") and node.name not in {"__init__", "__call__"}:
            continue
        name = prefix + "." + node.name + ":"
        args = node.args
        for arg in (*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg):
            if arg and (kind := any_kind(arg.annotation, aliases)):
                yield name + arg.arg + ":" + kind
        if kind := any_kind(node.returns, aliases):
            yield name + "return:" + kind


def suppressions(data: bytes, module: str) -> Iterator[str]:
    if b"noqa" not in data.lower() and b"mypy" not in data.lower():
        return
    for token in tokenize.tokenize(BytesIO(data).readline):
        if token.type != tokenize.COMMENT:
            continue
        comment = token.string.lower()
        if re.search(r"#\s*mypy:.*\bignore[-_]errors\b(?!\s*=\s*(false|0))", comment):
            yield module + ":ignore_errors"
        if re.match(r"#\s*(ruff|flake8):\s*noqa\b", comment):
            yield module + ":" + comment.removeprefix("#").strip()


def config_ignores(path: Path) -> Iterator[str]:
    if not path.exists():
        return
    config = tomllib.loads(path.read_text(encoding="utf-8")).get("tool", {})
    mypy = config.get("mypy", {})
    if mypy.get("ignore_errors"):
        yield "mypy:*"
    for entry in mypy.get("overrides", []):
        if entry.get("ignore_errors"):
            value = entry["module"]
            for module in [value] if isinstance(value, str) else value:
                yield "mypy:" + module
    rules = config.get("ruff", {}).get("lint", {})
    for field in ("ignore", "extend-ignore", "per-file-ignores", "extend-per-file-ignores"):
        values = rules.get(field, {})
        for pattern, codes in ({"*": values} if isinstance(values, list) else values).items():
            if "ALL" in codes:
                yield "ruff:" + pattern


def forbidden(edge: Edge) -> bool:
    source, target = edge
    layer = RULES.get(source.split(".")[1]) if "." in source else None
    return bool(layer and target.split(".")[:2] == ["app", layer])


def labels(edges: set[Edge]) -> list[str]:
    return sorted(f"{source} -> {target}" for source, target in edges)


def scan(root: Path) -> dict:
    paths = {}
    for path in sorted((root / "app").rglob("*.py")):
        name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        if name in paths:
            raise ValueError(f"Ambiguous Python module: {name}")
        paths[name] = path
    if not paths:
        raise ValueError("No app modules")
    modules = set(paths)
    for name in paths:
        parts = name.split(".")
        modules.update(".".join(parts[:index]) for index in range(1, len(parts)))
    edges = set()
    types = set()
    ignored = list(config_ignores(root / "pyproject.toml"))
    broad = []
    for name, path in paths.items():
        data = path.read_bytes()
        tree = ast.parse(data, filename=str(path))
        aliases = typing_names(tree)
        ignored.extend(suppressions(data, name))
        broad.extend(any_boundaries(tree.body, name, aliases))
        package = name if path.stem == "__init__" else name.rpartition(".")[0]
        for target, typed in imports(tree, package, modules, aliases):
            if target == "app" or target.startswith("app."):
                (types if typed else edges).add((name, target))
    return {
        "modules": len(paths),
        "runtime": labels(edges),
        "type_checking": labels(types),
        "review": {
            "reverse": labels({edge for edge in edges if forbidden(edge)}),
            "type_reverse": labels({edge for edge in types if forbidden(edge)}),
            "cycle": labels(cycle_edges(edges)),
            "suppression": sorted(ignored),
            "any": sorted(broad),
        },
    }


def compare(actual: dict, expected: dict) -> list[str]:
    changes = []
    for group, values in actual.items():
        baseline = expected[group]
        if group == "reverse":
            if not isinstance(baseline, dict) or not all(
                reason.strip() for reason in baseline.values()
            ):
                raise ValueError("Every reverse dependency must have a reason")
            baseline = list(baseline)
        before, now = Counter(baseline), Counter(values)
        for label, delta in (("new", now - before), ("retire", before - now)):
            changes.extend(f"{label} {group}: {key}" for key in sorted(delta.elements()))
    return changes


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--graph", action="store_true", help="Include every module edge as JSON")
    args = parser.parse_args()
    report = scan(ROOT)
    drift = compare(report["review"], json.loads(BASELINE.read_bytes()))
    if args.graph:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        for key in ("runtime", "type_checking"):
            print(f"{key}: {len(report[key])}")
        for key, values in report["review"].items():
            print(f"{key}: {len(values)}")
        print(*report["review"]["reverse"], *drift, sep="\n")
    raise SystemExit(1 if drift else 0)
