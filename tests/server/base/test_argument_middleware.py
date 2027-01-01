"""Loosely formed tool arguments, sent through a real MCP client."""

import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp import Client

from server.main import create_server

ITEMS = [{"trakt_id": "1"}]


async def _call(tool: str, arguments: dict[str, object]) -> tuple[bool, str]:
    async with Client(create_server()) as client:
        result = await client.call_tool(tool, arguments, raise_on_error=False)
    return result.is_error, str(result.content)


@pytest.mark.asyncio
async def test_every_list_parameter_accepts_a_json_string() -> None:
    """An invalid item proves the string was decoded: the error names the item."""
    async with Client(create_server()) as client:
        list_parameters = [
            (tool.name, name)
            for tool in await client.list_tools()
            for name, schema in tool.input_schema["properties"].items()
            if schema.get("type") == "array"
        ]
        assert len(list_parameters) == 8
        for tool_name, parameter in list_parameters:
            result = await client.call_tool(
                tool_name, {parameter: "[{}]"}, raise_on_error=False
            )
            assert f"{parameter}.0" in str(result.content), tool_name


@pytest.mark.asyncio
@pytest.mark.parametrize("items", [ITEMS, json.dumps(ITEMS)])
async def test_list_and_json_string_send_the_same_request(items: object) -> None:
    trakt = MagicMock()
    trakt.add_user_list_items = AsyncMock(return_value="stop here")
    with patch("server.user.lists.get_client", return_value=trakt):
        await _call(
            "add_user_list_items",
            {"list_id": "1", "item_type": "movies", "items": items},
        )

    request = trakt.add_user_list_items.call_args.args[1]
    assert request.model_dump(exclude_none=True) == {"movies": [{"ids": {"trakt": 1}}]}


@pytest.mark.asyncio
@pytest.mark.parametrize("items", ["not json", '{"trakt_id": "1"}', "5"])
async def test_strings_that_are_not_lists_are_still_rejected(items: str) -> None:
    is_error, text = await _call(
        "add_user_list_items",
        {"list_id": "1", "item_type": "movies", "items": items},
    )
    assert is_error
    assert "valid list" in text


@pytest.mark.asyncio
async def test_unknown_arguments_are_ignored() -> None:
    is_error, text = await _call(
        "fetch_movie_ratings", {"movie_id": " ", "bogus": "value"}
    )
    assert not is_error
    assert "Invalid parameters: movie_id:" in text


@pytest.mark.asyncio
async def test_json_looking_text_stays_text() -> None:
    """Only list parameters are decoded, so text such as a name is untouched."""
    trakt = MagicMock()
    trakt.create_user_list = AsyncMock(return_value="stop here")
    with patch("server.user.lists.get_client", return_value=trakt):
        await _call("create_user_list", {"name": "[1, 2]"})

    assert trakt.create_user_list.call_args.args[0].name == "[1, 2]"


@pytest.mark.asyncio
async def test_null_string_leaves_an_optional_argument_unset() -> None:
    """Saving the text "null" would overwrite the list's description."""
    trakt = MagicMock()
    trakt.update_user_list = AsyncMock(return_value="stop here")
    with patch("server.user.lists.get_client", return_value=trakt):
        await _call(
            "update_user_list",
            {"list_id": "1", "description": "null", "privacy": "public"},
        )

    request = trakt.update_user_list.call_args.args[1]
    assert request.model_dump(exclude_none=True) == {"privacy": "public"}


@pytest.mark.asyncio
async def test_null_string_is_accepted_for_an_optional_number() -> None:
    _, text = await _call("fetch_user_list_items", {"list_id": " ", "page": "null"})
    assert "Invalid parameters: list_id:" in text
    assert "page" not in text


@pytest.mark.asyncio
async def test_null_string_stays_text_for_a_required_argument() -> None:
    trakt = MagicMock()
    trakt.create_user_list = AsyncMock(return_value="stop here")
    with patch("server.user.lists.get_client", return_value=trakt):
        await _call("create_user_list", {"name": "null"})

    assert trakt.create_user_list.call_args.args[0].name == "null"
