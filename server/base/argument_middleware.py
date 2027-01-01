"""Middleware that accepts the loosely formed tool arguments LLM clients send."""

import json
import logging
from typing import Any, TypeGuard

from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.tools import ToolResult
from mcp.types import CallToolRequestParams

logger = logging.getLogger("trakt_mcp")


def _is_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _decode_list(value: object) -> object:
    """Decode a JSON-encoded list; return anything else unchanged."""
    if not isinstance(value, str):
        return value
    try:
        decoded: object = json.loads(value)
    except ValueError:
        return value
    return decoded if _is_list(decoded) else value


def _normalize_value(value: object, schema: dict[str, Any]) -> object:
    """Decode a JSON-encoded list or null where the parameter accepts one."""
    if schema.get("type") == "array":
        return _decode_list(value)
    if value == "null" and {"type": "null"} in schema.get("anyOf", []):
        return None
    return value


def normalize_arguments(
    arguments: dict[str, Any], properties: dict[str, Any]
) -> dict[str, Any]:
    """Drop arguments the tool does not declare and decode JSON-encoded ones.

    Args:
        arguments: Arguments as the client sent them
        properties: The ``properties`` of the tool's input schema

    Returns:
        Arguments ready for the tool's own validation
    """
    return {
        name: _normalize_value(value, properties[name])
        for name, value in arguments.items()
        if name in properties
    }


class ArgumentCompatibilityMiddleware(Middleware):
    """Keep accepting calls that the MCP SDK's bundled FastMCP accepted.

    Some clients send lists and null as JSON strings, or add arguments a tool
    does not have. Standalone FastMCP rejects these, or takes "null" as text.
    """

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        """Normalize the arguments, then continue with the call."""
        message = context.message
        if not message.arguments or context.fastmcp_context is None:
            return await call_next(context)
        tool = await context.fastmcp_context.fastmcp.get_tool(message.name)
        if tool is None:
            return await call_next(context)

        arguments = normalize_arguments(
            message.arguments, tool.parameters.get("properties", {})
        )
        ignored = len(message.arguments) - len(arguments)
        if ignored:
            logger.warning(
                "Ignored %d unknown argument(s) to %s", ignored, message.name
            )
        return await call_next(
            context.copy(message=message.model_copy(update={"arguments": arguments}))
        )
