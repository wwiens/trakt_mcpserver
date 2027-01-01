"""Base client for common HTTP functionality."""

from __future__ import annotations

import os
from http import HTTPStatus
from typing import TYPE_CHECKING, Any, Protocol, TypeGuard, cast, overload

import httpx
from pydantic import ValidationError

from config.api import DEFAULT_LIMIT, DEFAULT_MAX_PAGES, effective_limit
from models.types.pagination import PaginatedResponse, PaginationMetadata
from utils.api.error_handler import TraktAPIErrorHandler
from utils.api.errors import handle_api_errors
from utils.api.hosts import is_auth_host_url
from utils.api.request_context import (
    RequestContext,
    get_current_context,
    set_current_context,
)
from utils.api.validation_errors import ResponseFormatError
from utils.version import PACKAGE_NAME, package_version

if TYPE_CHECKING:
    from models.auth import TraktAuthToken


class PydanticModel(Protocol):
    """Protocol for Pydantic models."""

    @classmethod
    def model_validate(cls, obj: Any) -> Any: ...


def parse_response(response_type: type[PydanticModel], data: Any) -> Any:
    """Parse response data, marking a mismatch as Trakt's fault, not the caller's."""
    try:
        return response_type.model_validate(data)
    except ValidationError as e:
        raise ResponseFormatError from e


def _is_dict_response(result: Any) -> TypeGuard[dict[str, Any]]:
    """Type guard for dict responses."""
    return isinstance(result, dict)


def _is_list(result: Any) -> TypeGuard[list[Any]]:
    """Type guard: narrows Any to list[Any]."""
    return isinstance(result, list)


def _is_list_response(result: Any) -> TypeGuard[list[dict[str, Any]]]:
    """Type guard for list responses."""
    return _is_list(result) and all(isinstance(item, dict) for item in result)


def _is_pydantic_model(cls: type[object]) -> TypeGuard[type[PydanticModel]]:
    """Type guard for Pydantic models."""
    return hasattr(cls, "model_validate") and hasattr(cls, "__annotations__")


class BaseClient:
    """Base client with common HTTP functionality for Trakt API."""

    @property
    def auth_token(self) -> TraktAuthToken | None:
        """The user's OAuth token; only AuthClient has one (via a shared store)."""
        return None

    BASE_URL = "https://api.trakt.tv"
    REQUEST_TIMEOUT = 30.0

    def __init__(self):
        """Initialize the base client with credentials from environment variables."""
        client_id = os.getenv("TRAKT_CLIENT_ID")

        if not client_id:
            raise ValueError(
                "Trakt API credentials not found: TRAKT_CLIENT_ID is not set. "
                + "Please check your .env file."
            )

        self.client_id: str = client_id
        # Trakt deprecated client_secret for user sign-in; newer apps may not
        # be issued one, so it is sent only when configured.
        self.client_secret: str | None = os.getenv("TRAKT_CLIENT_SECRET") or None
        self.headers: dict[str, str] = {
            "Content-Type": "application/json",
            "User-Agent": f"{PACKAGE_NAME}/{package_version()}",
            "trakt-api-version": "2",
            "trakt-api-key": self.client_id,
        }

        self._client: httpx.AsyncClient | None = None
        self._persistent: bool = False
        self._owns_client: bool = True

    def _update_headers_with_token(self):
        """Update headers with authentication token."""
        if self.auth_token:
            self.headers["Authorization"] = f"Bearer {self.auth_token.access_token}"
        else:
            self.headers.pop("Authorization", None)

    async def __aenter__(self) -> BaseClient:
        """Enter async context and initialize shared client.

        If pooling was already enabled (``_client`` is already assigned by
        ``enable_pooling``), reuse that client instead of replacing it — otherwise
        the pooled reference would be silently overwritten and leaked.
        """
        if self._client is None:
            self._client = httpx.AsyncClient(
                base_url=self.BASE_URL, timeout=self.REQUEST_TIMEOUT
            )
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: object,
    ) -> None:
        """Exit async context and close shared client."""
        await self.aclose()

    def enable_pooling(self) -> None:
        """Opt this instance into the process-wide ``httpx.AsyncClient`` pool.

        Assigns the shared ``httpx.AsyncClient`` (lazily created by
        ``client.pool``) to this instance. ``aclose()`` becomes a no-op for
        pooled instances; the shared client is closed only by
        ``client.pool.shutdown_clients()``.
        """
        # Local import avoids circular dependency (pool imports base).
        from .pool import get_or_create_shared_http

        self._persistent = True
        self._owns_client = False
        self._client = get_or_create_shared_http()

    async def aclose(self) -> None:
        """Close the ``httpx.AsyncClient`` if this instance owns it.

        No-op for pooled instances; the shared client is closed by
        ``client.pool.shutdown_clients()``.
        """
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _get_client(self) -> httpx.AsyncClient:
        """Get or create shared HTTP client.

        Returns existing client if available, otherwise creates a client.
        When ``self._persistent`` is True (pooled instances), the new client
        is stored for reuse across requests. Otherwise it is returned
        ephemerally and closed by the caller.
        """
        if self._client:
            return self._client
        client = httpx.AsyncClient(base_url=self.BASE_URL, timeout=self.REQUEST_TIMEOUT)
        if self._persistent:
            self._client = client
        return client

    def _extract_pagination_headers(
        self, response: httpx.Response
    ) -> PaginationMetadata:
        """Extract pagination metadata from Trakt API response headers.

        Maps X-Pagination-* headers to PaginationMetadata model.

        Args:
            response: HTTP response with pagination headers

        Returns:
            PaginationMetadata with current page info

        Raises:
            ValueError: If required pagination headers are missing or invalid
        """
        try:
            current_page = int(response.headers.get("X-Pagination-Page", "1"))
            items_per_page = int(
                response.headers.get("X-Pagination-Limit", str(DEFAULT_LIMIT))
            )
            total_pages = int(response.headers.get("X-Pagination-Page-Count", "1"))
            total_items = int(response.headers.get("X-Pagination-Item-Count", "0"))
            # An empty watchlist fetched without page/limit reports limit 0.
            if total_items == 0 and items_per_page == 0:
                items_per_page = 1

            return PaginationMetadata(
                current_page=current_page,
                items_per_page=items_per_page,
                total_pages=total_pages,
                total_items=total_items,
            )
        except (ValueError, TypeError) as e:
            raise ValueError(f"Invalid pagination headers in response: {e}") from e

    def _prepare_request(self, endpoint: str, method: str) -> dict[str, str]:
        """Set the error-reporting context and build headers for one request.

        Returns:
            Headers to send, including Authorization only for the API host
        """
        is_auth_host = is_auth_host_url(endpoint)
        current = get_current_context()
        # OAuth calls (e.g. a token refresh mid-task) get their own labels, and
        # the API request after one must not keep them. Correlation ID is kept.
        if current is None or is_auth_host or is_auth_host_url(current.endpoint or ""):
            fresh = (
                RequestContext(correlation_id=current.correlation_id)
                if current
                else RequestContext()
            )
            ctx = fresh.with_endpoint(endpoint, method)
            # OAuth paths are not resources; "oauth"/"token" would mislabel errors.
            parts = [] if is_auth_host else [p for p in endpoint.split("/") if p]
            if len(parts) > 1:
                ctx = ctx.with_resource(parts[0], parts[1])
            set_current_context(ctx)

        self._update_headers_with_token()
        request_headers = self.headers.copy()
        # OAuth calls authenticate with client credentials, so the user's access
        # token is only sent to the API host.
        if is_auth_host:
            request_headers.pop("Authorization", None)
        return request_headers

    @handle_api_errors
    async def _make_request(
        self,
        method: str,
        endpoint: str,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        """Make an HTTP request to the Trakt API."""
        request_headers = self._prepare_request(endpoint, method)
        if headers:
            request_headers.update(headers)

        client = self._get_client()
        should_close = self._client is None  # Only close if temporary client

        try:
            if method.upper() == "GET":
                response = await client.get(
                    endpoint,
                    headers=request_headers,
                    params=params,
                    timeout=self.REQUEST_TIMEOUT,
                )
            elif method.upper() == "POST":
                response = await client.post(
                    endpoint,
                    headers=request_headers,
                    json=data,
                    timeout=self.REQUEST_TIMEOUT,
                )
            else:
                response = await client.request(
                    method=method,
                    url=endpoint,
                    headers=request_headers,
                    params=params,
                    json=data,
                    timeout=self.REQUEST_TIMEOUT,
                )
            response.raise_for_status()
            if (
                response.status_code == HTTPStatus.NO_CONTENT
                and method.upper() == "GET"
            ):
                context = get_current_context()
                raise TraktAPIErrorHandler.handle_no_content(
                    endpoint=endpoint,
                    resource_type=context.resource_type if context else None,
                    resource_id=context.resource_id if context else None,
                    correlation_id=context.correlation_id if context else None,
                )
            return response.json()
        finally:
            if should_close:
                await client.aclose()

    async def _make_list_request(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        """Make a GET request that returns a list."""
        result = await self._make_request("GET", endpoint, params=params)
        if _is_list_response(result):
            return result
        msg = (
            f"Expected list response from {endpoint}, "
            + f"got {type(result).__name__}: {result}"
        )
        raise ValueError(msg)

    async def _make_dict_request(
        self, endpoint: str, params: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        """Make a GET request that returns a dictionary."""
        result = await self._make_request("GET", endpoint, params=params)
        if _is_dict_response(result):
            return result
        msg = (
            f"Expected dict response from {endpoint}, "
            + f"got {type(result).__name__}: {result}"
        )
        raise ValueError(msg)

    async def _post_request(
        self,
        endpoint: str,
        data: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """Make a POST request to the Trakt API."""
        result = await self._make_request("POST", endpoint, data=data, headers=headers)
        if _is_dict_response(result):
            return result
        msg = (
            f"Expected dict response from POST {endpoint}, "
            + f"got {type(result).__name__}: {result}"
        )
        raise ValueError(msg)

    @handle_api_errors
    async def _delete_request(self, endpoint: str) -> None:
        """Make a DELETE request to the Trakt API.

        Args:
            endpoint: API endpoint to call

        Note:
            DELETE requests typically return 204 No Content on success.
        """
        request_headers = self._prepare_request(endpoint, "DELETE")

        client = self._get_client()
        should_close = self._client is None

        try:
            response = await client.delete(
                endpoint,
                headers=request_headers,
                timeout=self.REQUEST_TIMEOUT,
            )
            response.raise_for_status()
        finally:
            if should_close:
                await client.aclose()

    @overload
    async def _make_typed_request[T](
        self,
        endpoint: str,
        *,
        response_type: type[T],
        params: dict[str, Any] | None = None,
    ) -> T: ...

    @overload
    async def _make_typed_request(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    async def _make_typed_request[T](
        self,
        endpoint: str,
        *,
        response_type: type[T] | None = None,
        params: dict[str, Any] | None = None,
    ) -> T | dict[str, Any]:
        """Make a typed GET request to the Trakt API.

        Returns the typed response if response_type is provided,
        otherwise returns the raw response data."""
        result = await self._make_request("GET", endpoint, params=params)

        if response_type is None:
            if _is_dict_response(result):
                return result
            msg = (
                f"Expected dict response from {endpoint}, "
                + f"got {type(result).__name__}: {result}"
            )
            raise ValueError(msg)

        if _is_pydantic_model(response_type):
            return parse_response(response_type, result)

        if not _is_dict_response(result):
            msg = (
                "Expected dict-like response for"
                + f" {response_type.__name__}"
                + f" from {endpoint},"
                + f" got {type(result).__name__}: {result}"
            )
            raise ValueError(msg)

        return result

    async def _make_typed_list_request[T](
        self,
        endpoint: str,
        *,
        response_type: type[T],
        params: dict[str, Any] | None = None,
    ) -> list[T]:
        """Make a typed GET request that returns a list."""
        result = await self._make_list_request(endpoint, params=params)
        if _is_pydantic_model(response_type):
            return [parse_response(response_type, item) for item in result]
        # TypedDict response_types: raw dicts already match the declared shape.
        return cast("list[T]", result)

    async def _make_paginated_request[T](
        self,
        endpoint: str,
        *,
        response_type: type[T],
        params: dict[str, Any] | None = None,
    ) -> PaginatedResponse[T]:
        """Make a paginated GET request to the Trakt API.

        Returns both the data and pagination metadata from response headers.

        Args:
            endpoint: API endpoint to call
            response_type: Type for individual items in the response
            params: Optional query parameters including page/limit

        Returns:
            PaginatedResponse with data and pagination metadata

        Raises:
            ValueError: If response format is invalid or headers missing
        """
        request_headers = self._prepare_request(endpoint, "GET")

        client = self._get_client()
        should_close = self._client is None  # Only close if temporary client

        try:
            response = await client.get(
                endpoint,
                headers=request_headers,
                params=params,
                timeout=self.REQUEST_TIMEOUT,
            )
            response.raise_for_status()

            # Parse response data first to get actual item count
            result = response.json()
            if not _is_list_response(result):
                raise ValueError(
                    f"Expected list response for paginated request to {endpoint}, "
                    + f"got {type(result).__name__}: {result}"
                )

            # Convert to typed objects if Pydantic model; for TypedDict
            # response_types the raw dicts already match the declared shape.
            typed_data: list[T]
            if _is_pydantic_model(response_type):
                typed_data = [parse_response(response_type, item) for item in result]
            else:
                typed_data = cast("list[T]", result)

            # Extract pagination metadata from headers
            try:
                pagination = self._extract_pagination_headers(response)
            except ValueError as e:
                # Convert to an exception type handled by @handle_api_errors
                raise RuntimeError(f"Failed to parse pagination headers: {e}") from e

            # Fix total_items when no pagination headers present
            # (non-paginated requests)
            if pagination.total_items == 0 and len(typed_data) > 0:
                pagination = PaginationMetadata(
                    current_page=pagination.current_page,
                    items_per_page=len(typed_data),  # All items on single page
                    total_pages=1,  # Single page with all items
                    total_items=len(typed_data),  # Actual count of items
                )

            return PaginatedResponse(
                data=typed_data,
                pagination=pagination,
            )
        finally:
            if should_close:
                await client.aclose()

    async def _fetch_paginated[T](
        self,
        endpoint: str,
        *,
        response_type: type[T],
        params: dict[str, Any] | None = None,
        page: int | None = None,
        limit: int = DEFAULT_LIMIT,
        max_pages: int = DEFAULT_MAX_PAGES,
    ) -> list[T] | PaginatedResponse[T]:
        """Fetch a paginated endpoint with validation and auto-dispatch.

        When `page` is None, auto-paginates and returns a list. When `page` is
        a positive integer, returns a single PaginatedResponse. The api_limit
        and max_items are computed from `limit` via effective_limit().

        Args:
            endpoint: API endpoint
            response_type: Type for individual items
            params: Extra query params merged into the request (e.g. period, query);
                do not include 'limit' or 'page' here.
            page: None for auto-pagination, or an integer >= 1 for a single page.
            limit: User-facing limit (0 = fetch all; otherwise max total items).
            max_pages: Safety cap for auto-pagination loops.

        Raises:
            ValueError: If `page` is provided and < 1.
        """
        base_params = params or {}
        eff = effective_limit(limit)

        if page is None:
            return await self.auto_paginate(
                endpoint,
                response_type=response_type,
                params={**base_params, "limit": eff.api_limit},
                max_pages=max_pages,
                max_items=eff.max_items,
            )

        if page < 1:
            raise ValueError(f"page must be >= 1, got {page}")
        return await self._make_paginated_request(
            endpoint,
            response_type=response_type,
            params={**base_params, "page": page, "limit": eff.api_limit},
        )

    async def auto_paginate[T](
        self,
        endpoint: str,
        *,
        response_type: type[T],
        params: dict[str, Any] | None = None,
        max_pages: int = DEFAULT_MAX_PAGES,
        max_items: int | None = None,
    ) -> list[T]:
        """Auto-paginate through pages of a paginated endpoint.

        Fetches pages until max_items is reached or no more pages exist.
        Includes safety cap to prevent runaway loops.

        Args:
            endpoint: API endpoint to paginate
            response_type: Type for individual items in response
            params: Base query parameters (page will be added/overridden)
            max_pages: Maximum number of pages to fetch (safety guard)
            max_items: Maximum total items to return. When set, pagination stops
                once this many items are collected and the result is truncated.
                When None, fetches all available pages up to max_pages.

        Returns:
            List of items (up to max_items if specified, otherwise all items)

        Raises:
            RuntimeError: If max_pages reached without natural pagination end
                and max_items was not specified.
        """
        all_items: list[T] = []
        current_page = 1
        base_params = params or {}

        for _ in range(1, max_pages + 1):
            # Merge base params with current page
            page_params = {**base_params, "page": current_page}

            response = await self._make_paginated_request(
                endpoint,
                response_type=response_type,
                params=page_params,
            )

            all_items.extend(response.data)

            # Check if we've collected enough items
            if max_items is not None and len(all_items) >= max_items:
                return all_items[:max_items]

            # Use server-provided next_page instead of manual increment
            next_page = response.pagination.next_page()
            if next_page is None:
                break

            current_page = next_page
        else:
            # Loop completed without break - hit max_pages limit
            # Only raise error if we weren't capped by max_items
            if max_items is None:
                raise RuntimeError(
                    f"Pagination safety limit reached: {max_pages} pages fetched. "
                    + "Consider using explicit page parameter or increasing max_pages."
                )

        return all_items

    @overload
    async def _post_typed_request[T](
        self,
        endpoint: str,
        data: dict[str, Any],
        *,
        response_type: type[T],
        headers: dict[str, str] | None = None,
    ) -> T: ...

    @overload
    async def _post_typed_request(
        self,
        endpoint: str,
        data: dict[str, Any],
        *,
        headers: dict[str, str] | None = None,
    ) -> dict[str, Any]: ...

    async def _post_typed_request[T](
        self,
        endpoint: str,
        data: dict[str, Any],
        *,
        response_type: type[T] | None = None,
        headers: dict[str, str] | None = None,
    ) -> T | dict[str, Any]:
        """Make a typed POST request to the Trakt API.

        Returns the typed response if response_type is provided,
        otherwise returns the raw response data."""
        result = await self._post_request(endpoint, data, headers=headers)

        if response_type is None:
            return result

        if _is_pydantic_model(response_type):
            return parse_response(response_type, result)

        return result
