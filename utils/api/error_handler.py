"""Centralized error handler for Trakt API responses."""

import contextlib
import logging
import uuid
from collections.abc import Callable
from typing import Any, Final

import httpx

from utils.api.errors import (
    InternalError,
    InvalidParamsError,
    InvalidRequestError,
    MCPError,
)

from .error_types import (
    AuthenticationRequiredError,
    AuthorizationPendingError,
    TraktRateLimitError,
    TraktResourceNotFoundError,
    TraktServerError,
    TraktValidationError,
)

logger = logging.getLogger("trakt_mcp.error_handler")

# Plain-text 403 body Trakt sends for a list the caller may not see.
_PRIVATE_LIST_BODY: Final[str] = "list is private or does not exist"

# Known `error` codes in a 420 body, and the limit each one names.
_ACCOUNT_LIMITS: Final[dict[str, str]] = {
    "list_limit_reached": "the maximum number of personal lists",
    "followed_people_limit_reached": "the maximum number of followed people",
}


def _account_limit_description(response_text: str) -> str:
    """Name the limit a 420 body identifies; Trakt may also send no body."""
    for code, description in _ACCOUNT_LIMITS.items():
        if f'"{code}"' in response_text:
            return description
    return "a limit on this account"


class TraktAPIErrorHandler:
    """Centralized handler for Trakt API errors.

    Converts HTTP errors from the Trakt API into appropriate
    MCP-compliant errors with rich context and proper logging.
    """

    @classmethod
    def handle_http_error(
        cls,
        error: httpx.HTTPStatusError,
        *,
        endpoint: str | None = None,
        resource_type: str | None = None,
        resource_id: str | None = None,
        correlation_id: str | None = None,
    ) -> MCPError:
        """Convert HTTP error to appropriate MCP error.

        Args:
            error: The HTTP error from the API call
            endpoint: API endpoint that failed
            resource_type: Type of resource being accessed
            resource_id: ID of the resource being accessed
            correlation_id: Request correlation ID for tracing

        Returns:
            Appropriate MCPError subclass for the HTTP status code
        """
        status_code = error.response.status_code

        # Generate correlation ID if not provided
        if correlation_id is None:
            correlation_id = str(uuid.uuid4())

        # Extract response details for context
        try:
            response_text = error.response.text
        except Exception:
            response_text = "Unable to read response text"

        # Log the error with context
        cls.log_http_error(
            status_code=status_code,
            endpoint=endpoint,
            resource_type=resource_type,
            resource_id=resource_id,
            correlation_id=correlation_id,
            response_text=response_text,
        )

        # Get appropriate handler for status code
        handler = cls.get_status_code_handler(status_code)

        # Call handler with context
        return handler(
            error=error,
            endpoint=endpoint,
            resource_type=resource_type,
            resource_id=resource_id,
            correlation_id=correlation_id,
            response_text=response_text,
        )

    @classmethod
    def get_status_code_handler(cls, status_code: int) -> Callable[..., MCPError]:
        """Get the appropriate handler method for a status code."""
        handlers = {
            400: cls.handle_bad_request,
            401: cls.handle_unauthorized,
            403: cls.handle_forbidden,
            404: cls.handle_not_found,
            409: cls.handle_conflict,
            420: cls.handle_account_limit,
            422: cls.handle_validation_error,
            429: cls.handle_rate_limit,
            500: cls.handle_server_error,
            502: cls.handle_bad_gateway,
            503: cls.handle_service_unavailable,
            504: cls.handle_gateway_timeout,
        }

        return handlers.get(status_code, cls.handle_unknown_error)

    @classmethod
    def handle_bad_request(
        cls, **context: Any
    ) -> InvalidParamsError | AuthorizationPendingError | TraktValidationError:
        """Handle 400 Bad Request errors."""
        response_text = context.get("response_text", "")

        # Check for authorization pending (OAuth device flow)
        if "authorization_pending" in response_text.lower():
            return AuthorizationPendingError(
                device_code=context.get("resource_id"),
            )

        # Check for specific validation errors
        if "invalid" in response_text.lower() or "validation" in response_text.lower():
            return TraktValidationError(
                "Bad request. Please check your request parameters.",
                validation_details={"api_response": response_text},
            )

        return InvalidParamsError(
            "Bad request. Please check your request parameters.",
            data={
                "http_status": 400,
                "details": response_text,
                "endpoint": context.get("endpoint"),
                "correlation_id": context.get("correlation_id"),
            },
        )

    @classmethod
    def handle_unauthorized(cls, **context: Any) -> AuthenticationRequiredError:
        """Handle 401 Unauthorized errors."""
        resource_type = context.get("resource_type") or "resource"
        action = f"access {resource_type}"

        return AuthenticationRequiredError(
            action=action,
            message="Authentication required. Please check your Trakt API credentials.",
        )

    @classmethod
    def handle_forbidden(cls, **context: Any) -> InvalidRequestError:
        """Handle 403 Forbidden errors."""
        response_text = context.get("response_text") or ""
        message = (
            "This list is private or does not exist."
            if _PRIVATE_LIST_BODY in response_text.lower()
            else "Forbidden. Invalid API key or unapproved application."
        )
        return InvalidRequestError(
            message,
            data={
                "http_status": 403,
                "endpoint": context.get("endpoint"),
                "correlation_id": context.get("correlation_id"),
                "details": context.get("response_text"),
            },
        )

    @classmethod
    def handle_not_found(cls, **context: Any) -> TraktResourceNotFoundError:
        """Handle 404 Not Found errors."""
        resource_type = context.get("resource_type") or "resource"
        if resource_type.endswith("s") and resource_type != "progress":
            resource_type = resource_type[:-1]
        resource_id = context.get("resource_id") or "unknown"

        return TraktResourceNotFoundError(
            resource_type=resource_type,
            resource_id=resource_id,
            message=context.get("message"),
            http_status=context.get("http_status", 404),
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_no_content(cls, **context: Any) -> TraktResourceNotFoundError:
        """Handle 204 No Content on a GET.

        Trakt answers some single-record endpoints (ratings, stats, season
        info) with an empty 204 instead of a 404 when the record is missing.
        The response doesn't say which path segment is missing, so the
        message names the endpoint rather than guessing the resource.
        """
        message = (
            f"Trakt returned no data for '{context.get('endpoint')}'. "
            "The requested item may not exist."
        )
        return cls.handle_not_found(**context, message=message, http_status=204)

    @classmethod
    def handle_conflict(cls, **context: Any) -> InvalidRequestError:
        """Handle 409 Conflict errors."""
        return InvalidRequestError(
            "Conflict. The resource already exists or cannot be modified.",
            data={
                "http_status": 409,
                "endpoint": context.get("endpoint"),
                "resource_type": context.get("resource_type"),
                "resource_id": context.get("resource_id"),
                "correlation_id": context.get("correlation_id"),
                "details": context.get("response_text"),
            },
        )

    @classmethod
    def handle_account_limit(cls, **context: Any) -> InvalidRequestError:
        """Handle 420 Account Limit Exceeded errors.

        Unlike a 429, this does not clear with time, so the message says what
        will help instead of suggesting a retry.
        """
        response_text = context.get("response_text") or ""
        limit = _account_limit_description(response_text)
        return InvalidRequestError(
            f"Trakt account limit reached: you have hit {limit}. "
            + "Remove something to make room; Trakt VIP raises most limits.",
            data={
                "error_type": "account_limit",
                "http_status": 420,
                "endpoint": context.get("endpoint"),
                "resource_type": context.get("resource_type"),
                "resource_id": context.get("resource_id"),
                "correlation_id": context.get("correlation_id"),
                "details": response_text,
            },
        )

    @classmethod
    def handle_validation_error(cls, **context: Any) -> TraktValidationError:
        """Handle 422 Unprocessable Entity errors."""
        response_text = context.get("response_text", "")

        validation_details: dict[str, str] = {"api_response": response_text}

        endpoint = context.get("endpoint")
        if endpoint is not None:
            validation_details["endpoint"] = endpoint

        correlation_id = context.get("correlation_id")
        if correlation_id is not None:
            validation_details["correlation_id"] = correlation_id

        return TraktValidationError(
            "Validation error. Please check your input data.",
            validation_details=validation_details,
        )

    @classmethod
    def handle_rate_limit(cls, **context: Any) -> TraktRateLimitError:
        """Handle 429 Rate Limit Exceeded errors."""
        # Try to extract retry-after header if available
        error = context.get("error")
        retry_after = None

        if error and hasattr(error, "response"):
            retry_after_header = error.response.headers.get("retry-after")
            if retry_after_header:
                with contextlib.suppress(ValueError):
                    retry_after = int(retry_after_header)

        return TraktRateLimitError(
            retry_after=retry_after,
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_server_error(cls, **context: Any) -> TraktServerError:
        """Handle 500 Internal Server Error."""
        return TraktServerError(
            http_status=500,
            message="Trakt API server error. Please try again later.",
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_bad_gateway(cls, **context: Any) -> TraktServerError:
        """Handle 502 Bad Gateway errors."""
        return TraktServerError(
            http_status=502,
            message="Bad gateway. The Trakt API server is experiencing issues.",
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_service_unavailable(cls, **context: Any) -> TraktServerError:
        """Handle 503 Service Unavailable errors."""
        return TraktServerError(
            http_status=503,
            message="Service unavailable. Please try again in 30 seconds.",
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_gateway_timeout(cls, **context: Any) -> TraktServerError:
        """Handle 504 Gateway Timeout errors."""
        return TraktServerError(
            http_status=504,
            message=(
                "Gateway timeout. The upstream service took too long to respond."
                " Please try again later."
            ),
            endpoint=context.get("endpoint"),
            correlation_id=context.get("correlation_id"),
        )

    @classmethod
    def handle_unknown_error(cls, **context: Any) -> InternalError:
        """Handle unknown/unmapped status codes."""
        error = context.get("error")
        status_code = error.response.status_code if error else "unknown"

        return InternalError(
            f"HTTP {status_code} error occurred",
            data={
                "http_status": status_code,
                "endpoint": context.get("endpoint"),
                "resource_type": context.get("resource_type"),
                "resource_id": context.get("resource_id"),
                "correlation_id": context.get("correlation_id"),
                "response": context.get("response_text"),
            },
        )

    @classmethod
    def log_http_error(
        cls,
        *,
        status_code: int,
        endpoint: str | None,
        resource_type: str | None,
        resource_id: str | None,
        correlation_id: str,
        response_text: str,
    ) -> None:
        """Log HTTP error with structured context."""
        log_context = {
            "http_status": status_code,
            "correlation_id": correlation_id,
            "response_length": len(response_text),
        }

        if endpoint:
            log_context["endpoint"] = endpoint
        if resource_type:
            log_context["resource_type"] = resource_type
        if resource_id:
            log_context["resource_id"] = resource_id

        # Truncate response text for logging
        truncated_response = (
            response_text[:200] + "..." if len(response_text) > 200 else response_text
        )
        log_context["response_preview"] = truncated_response

        logger.error(
            f"Trakt API HTTP {status_code} error",
            extra={"context": log_context},
        )


def create_correlation_id() -> str:
    """Generate a new correlation ID for request tracing."""
    return str(uuid.uuid4())
