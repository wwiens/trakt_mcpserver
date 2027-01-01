"""Standardized error handling helpers for MCP tools."""

from collections.abc import Awaitable, Callable
from functools import wraps
from typing import Any, Final, TypeGuard

from pydantic import ValidationError

from config.auth import AUTH_VERIFICATION_URL
from utils.api.error_types import (
    AuthenticationRequiredError,
    extract_auth_action,
    format_auth_required_message,
)
from utils.api.errors import InternalError, InvalidParamsError, MCPError
from utils.api.request_context import add_context_to_error_data
from utils.api.structured_logging import get_structured_logger
from utils.api.validation_errors import format_input_errors, input_error_details

logger = get_structured_logger("trakt_mcp.server.tools")

# Sensitive parameter patterns that should be redacted in error logs
# Keep specific names; avoid overly generic substrings like "key"
SENSITIVE_PARAM_PATTERNS: set[str] = {
    "access_token",
    "refresh_token",
    "token",
    "password",
    "secret",
    "client_secret",
    "api_key",
    "device_code",
    "authorization",
    "auth",  # Keep for legitimate auth headers/fields
    "credentials",
}


def is_sensitive_key(key: str) -> bool:
    """Check if a parameter name contains sensitive patterns.

    Args:
        key: The parameter name to check

    Returns:
        True if the key contains sensitive patterns
    """
    key_lower = key.lower()
    # Normalize separators and split into segments
    segments = set(key_lower.replace("-", "_").replace(".", "_").split("_"))
    if segments & SENSITIVE_PARAM_PATTERNS:
        return True
    # Also allow exact or suffix matches like "user_access_token"
    return any(
        key_lower == p or key_lower.endswith(f"_{p}") for p in SENSITIVE_PARAM_PATTERNS
    )


_TOKEN_LABEL_FRAGMENTS: Final[tuple[str, ...]] = (
    "bearer ",
    "token:",
    "secret:",
    "password:",
)
_SENSITIVE_WORDS: Final[tuple[str, ...]] = (
    "secret",
    "token",
    "password",
    "auth",
    "key",
)
_KEY_HINTS_FOR_TOKEN: Final[tuple[str, ...]] = ("token", "code", "auth", "key")


def _is_dict_type(value: Any) -> TypeGuard[dict[Any, Any]]:
    return isinstance(value, dict)


def _is_list_or_tuple_type(value: Any) -> TypeGuard[list[Any] | tuple[Any, ...]]:
    return isinstance(value, list | tuple)


def _looks_id_shaped(value: str) -> bool:
    return (
        value.replace("-", "").replace("_", "").isalnum()
        or "_" in value
        or "-" in value
    )


def _is_token_like_string(value: str, key: str | None) -> bool:
    """Whether a string value should be redacted based on its contents and key."""
    value_lower = value.lower()

    if any(label in value_lower for label in _TOKEN_LABEL_FRAGMENTS):
        return True

    if (
        len(value) > 10
        and any(word in value_lower for word in _SENSITIVE_WORDS)
        and _looks_id_shaped(value)
    ):
        return True

    key_segments: set[str] = (
        set(key.lower().replace("-", "_").replace(".", "_").split("_"))
        if key
        else set()
    )
    return bool(
        len(value) > 20
        and value.replace("-", "").replace("_", "").isalnum()
        and key_segments & set(_KEY_HINTS_FOR_TOKEN)
    )


def sanitize_value(value: Any, key: str | None = None) -> Any:
    """Sanitize a value, redacting if sensitive.

    Args:
        value: The value to sanitize
        key: Optional key name for context

    Returns:
        Sanitized value or "[REDACTED]" if sensitive
    """
    if key and is_sensitive_key(key):
        return "[REDACTED]"

    if isinstance(value, str):
        if _is_token_like_string(value, key):
            return "[REDACTED]"
        return value

    if _is_dict_type(value):
        return {k: sanitize_value(v, str(k) if k else None) for k, v in value.items()}

    if _is_list_or_tuple_type(value):
        sanitized = [sanitize_value(item) for item in value]
        return tuple(sanitized) if isinstance(value, tuple) else sanitized

    if isinstance(value, int | float | bool) or value is None:
        return value
    return f"<{type(value).__name__}>"


def sanitize_args(args: tuple[Any, ...]) -> str:
    """Sanitize positional arguments for logging.

    Args:
        args: Tuple of positional arguments

    Returns:
        String representation with sensitive data redacted
    """
    if not args:
        return ""

    sanitized: list[Any] = []
    for arg in args:
        # For positional args, we don't have parameter names
        # so we need to be more careful
        sanitized_arg = sanitize_value(arg)
        sanitized.append(sanitized_arg)

    return str(tuple(sanitized))


def sanitize_kwargs(kwargs: dict[str, Any]) -> str:
    """Sanitize keyword arguments for logging.

    Args:
        kwargs: Dictionary of keyword arguments

    Returns:
        String representation with sensitive data redacted
    """
    if not kwargs:
        return ""

    sanitized: dict[str, Any] = {}
    for key, value in kwargs.items():
        if is_sensitive_key(key):
            sanitized[key] = "[REDACTED]"
        else:
            sanitized[key] = sanitize_value(value, key)

    return str(sanitized)


class ToolErrors:
    """Static namespace of standardized error-handling helpers for MCP tools.

    Holds no instance state and is not meant to be inherited; every member is a
    ``@staticmethod`` or ``@classmethod`` and call sites use ``ToolErrors.foo(...)``
    directly. Responsibilities:

    1. Raise structured MCP errors instead of returning string errors
    2. Attach request context for debugging
    3. Handle authentication-required failures consistently
    4. Convert unexpected exceptions into proper MCP errors
    """

    @staticmethod
    def handle_validation_error(message: str, **context: Any) -> InvalidParamsError:
        """Create a standardized validation error.

        Args:
            message: Human-readable error message
            **context: Additional context for debugging

        Returns:
            InvalidParamsError with structured data
        """
        # Create base error data
        error_data = {"error_type": "validation_error", **context}

        # Add request context if available
        error_data = add_context_to_error_data(error_data)

        return InvalidParamsError(message, data=error_data)

    @staticmethod
    def handle_authentication_required(
        action: str, **context: Any
    ) -> AuthenticationRequiredError:
        """Create a standardized authentication required error.

        Args:
            action: Description of what action requires authentication
            **context: Additional context for debugging

        Returns:
            AuthenticationRequiredError with structured data
        """
        error = AuthenticationRequiredError(
            action=action,
            auth_url=AUTH_VERIFICATION_URL,
            message=f"Authentication required to {action}",
        )
        # Enrich with request context and any additional context
        error.data = add_context_to_error_data({**(error.data or {}), **context})
        return error

    @staticmethod
    def handle_unexpected_error(
        operation: str, error: Exception, **context: Any
    ) -> InternalError:
        """Convert unexpected errors to structured MCP errors.

        Args:
            operation: Description of the operation that failed
            error: The original exception
            **context: Additional context for debugging

        Returns:
            InternalError with structured data
        """
        logger.exception(f"Unexpected error in {operation}")

        # Create base error data
        error_data = {
            "error_type": "unexpected_error",
            "operation": operation,
            "original_error": str(error),
            "original_error_type": type(error).__name__,
            **context,
        }

        # Add request context if available
        error_data = add_context_to_error_data(error_data)

        return InternalError(
            f"An unexpected error occurred during {operation}", data=error_data
        )

    @staticmethod
    def handle_api_string_error(
        resource_type: str, resource_id: str, error_message: str, **context: Any
    ) -> InternalError:
        """Handle cases where API clients return error strings.

        This is a transitional method for cases where clients still return
        error strings instead of raising proper exceptions.

        Args:
            resource_type: Type of resource (movie, show, etc.)
            resource_id: ID of the resource
            error_message: Error message from API client
            **context: Additional context for debugging

        Returns:
            InternalError with structured data
        """
        # Create base error data
        error_data = {
            "error_type": "api_error",
            "resource_type": resource_type,
            "resource_id": resource_id,
            "api_error_message": error_message,
            **context,
        }

        # Add request context if available
        error_data = add_context_to_error_data(error_data)

        return InternalError(f"Error accessing {resource_type}", data=error_data)

    @classmethod
    def with_error_handling[T](
        cls, operation: str, **operation_context: Any
    ) -> Callable[[Callable[..., Awaitable[T]]], Callable[..., Awaitable[T | str]]]:
        """Decorator to wrap tool functions with standardized error handling.

        This decorator ensures that:
        1. MCP errors are propagated unchanged
        2. Invalid tool input is reported as invalid parameters
        3. Unexpected errors are converted to structured MCP errors
        4. Operation context is preserved for debugging

        Args:
            operation: Description of the operation for error messages
            **operation_context: Context to include in error data

        Returns:
            Decorator function
        """

        def decorator(
            func: Callable[..., Awaitable[T]],
        ) -> Callable[..., Awaitable[T | str]]:
            @wraps(func)
            async def wrapper(*args: Any, **kwargs: Any) -> T | str:
                try:
                    return await func(*args, **kwargs)
                except MCPError as e:
                    # Return friendly message for auth errors instead of raising
                    if isinstance(e, AuthenticationRequiredError):
                        return format_auth_required_message(extract_auth_action(e))
                    # Let other MCP errors propagate unchanged
                    raise
                except ValidationError as e:
                    details = input_error_details(e)
                    raise cls.handle_validation_error(
                        format_input_errors(details),
                        validation_errors=details,
                        operation=operation,
                    ) from e
                except Exception as e:
                    # Convert unexpected errors to MCP errors
                    raise cls.handle_unexpected_error(
                        operation=operation,
                        error=e,
                        function=func.__name__,
                        args=sanitize_args(args) if args else None,
                        kwargs=sanitize_kwargs(kwargs) if kwargs else None,
                        **operation_context,
                    ) from e

            return wrapper

        return decorator

    @classmethod
    def validate_required_params(cls, **params: Any) -> None:
        """Validate that required parameters are provided.

        Args:
            **params: Parameter name -> value pairs to validate

        Raises:
            InvalidParamsError: If any required parameter is missing
        """
        missing: list[str] = []
        for name, value in params.items():
            if value is None or (isinstance(value, str) and not value.strip()):
                missing.append(name)

        if missing:
            raise cls.handle_validation_error(
                f"Missing required parameter(s): {', '.join(missing)}",
                missing_parameters=missing,
                provided_parameters=list(params.keys()),
            )

    @classmethod
    def validate_either_or_params(
        cls, param_sets: list[tuple[str, ...]], **params: Any
    ) -> None:
        """Validate that at least one set of alternative parameters is provided.

        Args:
            param_sets: List of parameter sets, where each set is a tuple of
                parameter names
            **params: Parameter name -> value pairs to validate

        Raises:
            InvalidParamsError: If no valid parameter set is provided
        """
        for param_set in param_sets:
            if all(
                (value := params.get(param)) is not None
                and (not isinstance(value, str) or (value and value.strip()))
                for param in param_set
            ):
                return  # Found a valid set

        # No valid set found
        param_descriptions = [" and ".join(param_set) for param_set in param_sets]
        raise cls.handle_validation_error(
            f"Must provide one of: {' OR '.join(param_descriptions)}",
            required_parameter_sets=param_sets,
            provided_parameters={
                k: sanitize_value(v, k) for k, v in params.items() if v is not None
            },
        )


def unwrap_or_raise[T](
    result: T | str,
    *,
    resource_type: str,
    resource_id: str,
    operation: str,
) -> T:
    """Return ``result`` as ``T``, or raise a structured error if it is a string.

    Trakt API clients still surface some failures as error strings instead of
    raising. This helper folds the recurring guard-and-raise shape into a
    single call, preserving pyright narrowing on the success path.
    """
    if isinstance(result, str):
        raise ToolErrors.handle_api_string_error(
            resource_type=resource_type,
            resource_id=resource_id,
            error_message=result,
            operation=operation,
        )
    return result
