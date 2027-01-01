"""Tell invalid tool input apart from malformed Trakt responses.

Pydantic raises the same ``ValidationError`` for both. Clients convert a failed
response parse to ``ResponseFormatError`` where it happens, so a plain
``ValidationError`` that reaches a tool boundary came from the tool's input.
"""

import re
from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final, TypedDict, TypeGuard

from pydantic import ValidationError
from pydantic_core import ErrorDetails

# Error types whose message is written by our own validators, not by Pydantic.
_CUSTOM_MESSAGE_TYPES: Final[frozenset[str]] = frozenset(
    {"value_error", "assertion_error"}
)
_CUSTOM_MESSAGE_PREFIX: Final[re.Pattern[str]] = re.compile(
    r"^(Value error|Assertion failed), "
)
_GENERIC_MESSAGE: Final[str] = "Invalid value"


class ResponseFormatError(ValueError):
    """Raised when a Trakt response does not match the expected model."""

    def __init__(self) -> None:
        """Initialize with a message that blames the response, not the user."""
        super().__init__("Trakt returned a response in an unexpected format.")


class InputErrorDetail(TypedDict):
    """One invalid input field, without the value that was supplied."""

    field: str
    message: str
    type: str


def _is_mapping(value: object) -> TypeGuard[Mapping[Any, object]]:
    return isinstance(value, Mapping)


def _is_sequence(value: object) -> TypeGuard[Sequence[object]]:
    return isinstance(value, list | tuple)


def _input_texts(value: object) -> Iterator[str]:
    """Yield the text of every scalar inside an input value."""
    if _is_mapping(value):
        for item in value.values():
            yield from _input_texts(item)
    elif _is_sequence(value):
        for item in value:
            yield from _input_texts(item)
    elif text := str(value).strip():
        yield text


def _message_without_input(error: ErrorDetails) -> str:
    """Return an error's message with any supplied value left out.

    Validators in this project append the value as ``", got: <value>"``. Any
    field message that still repeats the input is replaced altogether. Rules
    spanning several fields are exempt: their input is every field at once, so
    a value like ``0`` would match the rule's own wording by coincidence.
    """
    message = error["msg"]
    if error["type"] not in _CUSTOM_MESSAGE_TYPES:
        return message

    message = _CUSTOM_MESSAGE_PREFIX.sub("", message).partition(", got")[0]
    if not _is_mapping(error["input"]) and any(
        re.search(rf"(?<!\w){re.escape(text)}(?!\w)", message)
        for text in _input_texts(error["input"])
    ):
        return _GENERIC_MESSAGE
    return message


def input_error_details(error: ValidationError) -> list[InputErrorDetail]:
    """List the invalid fields of a tool input ValidationError.

    Args:
        error: The validation error raised for the tool's input

    Returns:
        Field, message and type of each failure; never the input value
    """
    return [
        InputErrorDetail(
            field=".".join(str(part) for part in detail["loc"]),
            message=_message_without_input(detail),
            type=detail["type"],
        )
        for detail in error.errors()
    ]


def format_input_errors(
    details: list[InputErrorDetail], context: str | None = None
) -> str:
    """Build the user-visible message for invalid tool input.

    Args:
        details: Failures from ``input_error_details``
        context: What the parameters were for, e.g. ``"movie comments"``

    Returns:
        One-line message naming each invalid field and what is wrong with it
    """
    subject = f"Invalid parameters for {context}" if context else "Invalid parameters"
    problems = "; ".join(
        f"{detail['field']}: {detail['message']}"
        if detail["field"]
        else detail["message"]
        for detail in details
    )
    return f"{subject}: {problems}"
