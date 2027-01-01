"""The exact error text an MCP client sees, from HTTP response to tool result."""

from collections.abc import Generator
from unittest.mock import MagicMock, patch

import httpx
import pytest

from client.sync.client import SyncClient
from server.base import ToolErrors
from server.comments.tools import fetch_movie_comments
from server.movies.tools import fetch_movie_ratings
from server.sync.tools import (
    UserWatchlistRequestItem,
    add_user_watchlist,
    fetch_history,
)
from utils.api.errors import InternalError, InvalidParamsError
from utils.api.validation_errors import ResponseFormatError

FORBIDDEN = "# Error\n\nForbidden. Invalid API key or unapproved application."
PRIVATE_LIST = "# Error\n\nThis list is private or does not exist."
LIMIT = (
    "# Error\n\nTrakt account limit reached: you have hit {}. "
    "Remove something to make room; Trakt VIP raises most limits."
)


@pytest.fixture
def sync_client(authenticated_sync_client: SyncClient) -> Generator[SyncClient]:
    with patch("server.sync.tools.get_client", return_value=authenticated_sync_client):
        yield authenticated_sync_client


def _respond(client: MagicMock, method: str, response: httpx.Response) -> None:
    response.request = httpx.Request(method, "https://api.trakt.tv/sync")
    getattr(client, method.lower()).return_value = response


@pytest.mark.asyncio
@pytest.mark.usefixtures("sync_client")
@pytest.mark.parametrize(
    ("status", "body", "expected"),
    [
        (403, "List is private or does not exist", PRIVATE_LIST),
        (403, "", FORBIDDEN),
        (403, "internal detail", FORBIDDEN),
        (
            420,
            '{"error":"list_limit_reached"}',
            LIMIT.format("the maximum number of personal lists"),
        ),
        (
            420,
            '{"error": "followed_people_limit_reached"}',
            LIMIT.format("the maximum number of followed people"),
        ),
        (420, "", LIMIT.format("a limit on this account")),
        (420, '{"error":"internal"}', LIMIT.format("a limit on this account")),
    ],
)
async def test_http_error_text(
    patched_httpx_client: MagicMock, status: int, body: str, expected: str
) -> None:
    _respond(patched_httpx_client, "POST", httpx.Response(status, text=body))

    result = await add_user_watchlist(
        "movies", [UserWatchlistRequestItem(trakt_id="1")]
    )

    assert result == expected


@pytest.mark.asyncio
async def test_invalid_tool_input_names_the_field() -> None:
    assert await fetch_movie_ratings("   ") == (
        "# Error\n\nInvalid parameters: "
        "movie_id: String should have at least 1 character"
    )


@pytest.mark.asyncio
async def test_invalid_comment_input_names_the_field() -> None:
    assert await fetch_movie_comments("   ") == (
        "# Error\n\nInvalid parameters for movie comments: "
        "movie_id: String should have at least 1 character"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("sync_client")
async def test_malformed_response_is_not_blamed_on_input(
    patched_httpx_client: MagicMock,
) -> None:
    """A bad Trakt payload fails the same way Pydantic input does, but isn't."""
    _respond(patched_httpx_client, "GET", httpx.Response(200, json=[{"id": "secret"}]))

    with pytest.raises(ResponseFormatError) as exc_info:
        await fetch_history("movies")

    assert str(exc_info.value) == ("Trakt returned a response in an unexpected format.")


@pytest.mark.asyncio
async def test_with_error_handling_reports_invalid_input() -> None:
    @ToolErrors.with_error_handling("add_items")
    async def tool() -> str:
        UserWatchlistRequestItem(imdb_id="hunter2")
        return "unreachable"

    with pytest.raises(InvalidParamsError) as exc_info:
        await tool()

    assert str(exc_info.value) == (
        "Invalid parameters: imdb_id: imdb_id must be in format 'tt' followed "
        "by digits (e.g., 'tt0468569')"
    )
    assert "hunter2" not in str(exc_info.value.data)


@pytest.mark.asyncio
async def test_with_error_handling_keeps_malformed_response_unexpected(
    authenticated_sync_client: SyncClient, patched_httpx_client: MagicMock
) -> None:
    _respond(patched_httpx_client, "GET", httpx.Response(200, json=[{"id": "secret"}]))

    @ToolErrors.with_error_handling("fetch_items")
    async def tool() -> str:
        return str(await authenticated_sync_client.get_history("movies"))

    with pytest.raises(InternalError) as exc_info:
        await tool()

    assert str(exc_info.value) == ("An unexpected error occurred during fetch_items")
    assert exc_info.value.data is not None
    assert exc_info.value.data["original_error_type"] == "ResponseFormatError"
