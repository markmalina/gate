"""Static MCP registration. Discovery never authorizes invocation."""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from inspect import iscoroutinefunction
from types import MappingProxyType

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.mcp_security import Principal
from app.services.telegram import TelegramClient

type Policy = Callable[[Settings], bool]
type Schema = Mapping[str, object]


@dataclass(frozen=True, slots=True)
class ToolCall:
    request_id: object
    arguments: dict[str, object]
    principal: Principal
    settings: Settings
    session: AsyncSession
    request: Request | None = None
    telegram: TelegramClient | None = None
    trial_scope_hint: str | None = None


def _freeze(value: object) -> object:
    if isinstance(value, Mapping):
        return MappingProxyType({key: _freeze(item) for key, item in value.items()})
    if isinstance(value, list | tuple):
        return tuple(_freeze(item) for item in value)
    if value is None or isinstance(value, str | int | float | bool):
        return value
    raise TypeError("Invalid MCP descriptor value")


def _project(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _project(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_project(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    version: int
    title: str
    description: str
    input_schema: Schema
    output_schema: Schema
    visibility: Policy
    enabled: Policy
    scopes: tuple[str, ...]
    annotations: Schema
    resource_uri: str | None
    handler: Callable[[ToolCall], Awaitable[dict[str, object]]]

    def __post_init__(self) -> None:
        for field in ("input_schema", "output_schema", "annotations"):
            object.__setattr__(self, field, _freeze(getattr(self, field)))
        # The existing endpoint authenticates exactly one required scope.
        if not isinstance(self.scopes, tuple) or len(self.scopes) != 1 or not self.scopes[0]:
            raise ValueError("Expected one required MCP scope")
        if not iscoroutinefunction(self.handler):
            raise ValueError(f"Missing async MCP handler for {self.name}")

    def descriptor(self) -> dict[str, object]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
            "inputSchema": _project(self.input_schema),
            "outputSchema": _project(self.output_schema),
            "annotations": _project(self.annotations),
        }


def registry(*specs: ToolSpec) -> Mapping[str, ToolSpec]:
    tools: dict[str, ToolSpec] = {}
    for spec in specs:
        if spec.name in tools:
            raise ValueError(f"Duplicate MCP tool {spec.name}")
        tools[spec.name] = spec
    return MappingProxyType(tools)


def include_scopes(scopes: dict[str, str], tools: Mapping[str, ToolSpec]) -> dict[str, str]:
    if scopes.keys() & tools.keys():
        raise ValueError("Duplicate MCP tool in unconverted family")
    return scopes | {name: spec.scopes[0] for name, spec in tools.items()}
