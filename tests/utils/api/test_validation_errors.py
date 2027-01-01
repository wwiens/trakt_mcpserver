"""Tests for wording invalid tool input without repeating the input."""

import pytest
from pydantic import BaseModel, Field, ValidationError, field_validator

from models.sync.history import HistoryQueryParams
from models.types.ids import TraktIds
from server.base import IdentifierValidatorMixin, LimitOnly
from utils.api.validation_errors import format_input_errors, input_error_details


class _NestedItem(BaseModel):
    rating: int = Field(ge=1, le=10)


class _Params(BaseModel):
    name: str = "ok"
    items: list[_NestedItem] = Field(default_factory=list[_NestedItem])

    @field_validator("name")
    @classmethod
    def _reject(cls, v: str) -> str:
        raise ValueError(f"{v} is not allowed")


def _message(model: type[BaseModel], data: dict[str, object]) -> str:
    with pytest.raises(ValidationError) as exc_info:
        model.model_validate(data)
    return format_input_errors(input_error_details(exc_info.value))


def test_names_nested_field_and_keeps_pydantic_message() -> None:
    assert _message(_Params, {"items": [{"rating": 42}]}) == (
        "Invalid parameters: items.0.rating: Input should be less than or equal to 10"
    )


def test_model_level_error_has_no_field_prefix() -> None:
    assert _message(HistoryQueryParams, {"item_id": "hunter2"}) == (
        "Invalid parameters: history_type is required when specifying item_id"
    )


def test_model_level_message_survives_matching_input_value() -> None:
    assert _message(LimitOnly, {"limit": 0, "page": 2}) == (
        "Invalid parameters: limit must be > 0 when page is specified; "
        "limit=0 (fetch all) requires auto-pagination"
    )


def test_context_and_multiple_errors() -> None:
    with pytest.raises(ValidationError) as exc_info:
        HistoryQueryParams.model_validate({"page": 0, "start_at": "hunter2"})

    assert format_input_errors(input_error_details(exc_info.value), "history") == (
        "Invalid parameters for history: "
        "start_at: must be a valid ISO 8601 date or datetime; "
        "page: Input should be greater than or equal to 1"
    )


@pytest.mark.parametrize(
    ("model", "data", "expected"),
    [
        (
            TraktIds,
            {"imdb": "hunter2"},
            "Invalid parameters: imdb: imdb must match ^tt\\d+$",
        ),
        (
            IdentifierValidatorMixin,
            {"trakt_id": "hunter2"},
            "Invalid parameters: trakt_id: trakt_id must be numeric",
        ),
        (_Params, {"name": "hunter2"}, "Invalid parameters: name: Invalid value"),
        (
            HistoryQueryParams,
            {"end_at": "hunter2Z"},
            "Invalid parameters: end_at: must be a valid ISO 8601 date or datetime",
        ),
    ],
)
def test_custom_validator_messages_drop_the_input(
    model: type[BaseModel], data: dict[str, object], expected: str
) -> None:
    assert _message(model, data) == expected
    assert "hunter2" not in expected


def test_details_hold_no_input_value() -> None:
    with pytest.raises(ValidationError) as exc_info:
        TraktIds.model_validate({"imdb": "hunter2"})

    details = input_error_details(exc_info.value)

    assert details == [
        {
            "field": "imdb",
            "message": "imdb must match ^tt\\d+$",
            "type": "value_error",
        }
    ]
