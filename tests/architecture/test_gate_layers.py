"""Regression cases for A5. The fixture package never needs to be executable."""

import json
from textwrap import dedent

import pytest
from scripts.gate_layers import BASELINE, ROOT, compare, cycle_edges, scan


def put(root, path, source=""):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(dedent(source), encoding="utf-8")


def test_reviewed_debt_only():
    drift = compare(scan(ROOT)["review"], json.loads(BASELINE.read_bytes()))
    assert not drift, "\n".join(drift)


def test_relative_local_alias_and_cycle(tmp_path):
    put(
        tmp_path,
        "app/infrastructure/adapter.py",
        """
        from ..application import flow as use_case
        raise RuntimeError("No import side effects allowed")
    """,
    )
    put(
        tmp_path,
        "app/application/flow.py",
        """
        def run():
            from ..infrastructure import adapter
    """,
    )
    put(
        tmp_path,
        "app/personal_telegram/__init__.py",
        """
        from .. import api
    """,
    )
    put(tmp_path, "app/api/web.py")
    report = scan(tmp_path)
    assert report["review"]["reverse"] == [
        "app.application.flow -> app.infrastructure.adapter",
        "app.personal_telegram -> app.api",
    ]
    assert report["review"]["cycle"] == [
        "app.application.flow -> app.infrastructure.adapter",
        "app.infrastructure.adapter -> app.application.flow",
    ]


def test_protocol_and_type_only_imports(tmp_path):
    put(
        tmp_path,
        "app/application/ports.py",
        """
        import typing as t
        from typing import TYPE_CHECKING as TC
        if TC and flag:
            from ..infrastructure.first import Reader
        if not t.TYPE_CHECKING:
            from ..core import Event
        else:
            from ..infrastructure.second import Writer

        class Port(t.Protocol):
            def read(self, task: str) -> bytes: ...
    """,
    )
    put(tmp_path, "app/infrastructure/first.py", "from app.application.ports import Port")
    report = scan(tmp_path)
    assert report["review"]["reverse"] == report["review"]["cycle"] == []
    assert (
        report["type_checking"]
        == report["review"]["type_reverse"]
        == [
            "app.application.ports -> app.infrastructure.first",
            "app.application.ports -> app.infrastructure.second",
        ]
    )
    assert "app.application.ports -> app.core" in report["runtime"]
    assert report["review"]["any"] == []


def test_nested_noqa_alias_and_config(tmp_path):
    put(
        tmp_path,
        "app/application/ports.py",
        """
        # mypy: ignore-errors
        # ruff: noqa
        from typing import Any as Value, Protocol, Literal

        class Port(Protocol):
            hint: 'Value'
            def call(self, item: dict[str, 'Value']) -> Value: ...

        def show(value: Literal["Any"]) -> str:
            return "# ruff: noqa"
    """,
    )
    put(
        tmp_path,
        "pyproject.toml",
        """
        [[tool.mypy.overrides]]
        module = "app.secret"
        ignore_errors = true
        [tool.ruff.lint.per-file-ignores]
        "app/other.py" = ["ALL"]
    """,
    )
    review = scan(tmp_path)["review"]
    assert review["suppression"] == [
        "app.application.ports:ignore_errors",
        "app.application.ports:ruff: noqa",
        "mypy:app.secret",
        "ruff:app/other.py",
    ]
    assert review["any"] == [
        "app.application.ports.Port.call:item:nested",
        "app.application.ports.Port.call:return:direct",
        "app.application.ports.Port.hint:direct",
    ]


def test_cycle_in_existing_component_and_self_loop():
    before = {("a", "b"), ("b", "c"), ("c", "a")}
    after = before | {("a", "c"), ("c", "d"), ("d", "d")}
    assert cycle_edges(after) - cycle_edges(before) == {("a", "c"), ("d", "d")}


def test_removed_edge_requires_removing_its_exception(tmp_path):
    put(tmp_path, "app/infrastructure/state.py", "import app.worker.run")
    old = scan(tmp_path)["review"]
    put(tmp_path, "app/infrastructure/state.py")
    clean = scan(tmp_path)["review"]
    key = "app.infrastructure.state -> app.worker.run"
    assert compare(clean, {**old, "reverse": {key: "F4 worker port"}}) == ["retire reverse: " + key]
    assert compare(old, {**clean, "reverse": {}}) == ["new reverse: " + key]
    with pytest.raises(ValueError, match="reason"):
        compare(old, {**old, "reverse": {key: ""}})
