"""Unit tests for the Ollama Cloud entity helpers."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from unittest.mock import MagicMock

import ollama
import pytest
import voluptuous as vol
from homeassistant.components import conversation
from homeassistant.helpers import llm

from custom_components.ollama_cloud.entity import (
    _convert_content,
    _fix_invalid_arguments,
    _format_tool,
    _parse_tool_args,
)
from custom_components.ollama_cloud.models import MessageHistory, MessageRole


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ('["a", "b"]', ["a", "b"]),
        ('{"k": 1}', {"k": 1}),
        ("plain string", "plain string"),
        ("[not json]", "[not json]"),
        (42, 42),
        (None, None),
    ],
)
def test_fix_invalid_arguments(value: object, expected: object) -> None:
    """JSON-looking strings are parsed, everything else is passed through."""
    assert _fix_invalid_arguments(value) == expected


def test_parse_tool_args_drops_empty_and_repairs_json() -> None:
    """Empty/None args are dropped and JSON-looking strings repaired."""
    result = _parse_tool_args(
        {
            "name": "kitchen",
            "empty": "",
            "missing": None,
            "list": '["x"]',
        }
    )
    assert result == {"name": "kitchen", "list": ["x"]}


def test_format_tool_converts_parameters_to_json_schema() -> None:
    """Tool parameters become a JSON schema the Ollama client accepts."""
    tool = MagicMock(spec=llm.Tool)
    tool.name = "set_brightness"
    tool.description = "Set a light's brightness"
    tool.parameters = vol.Schema(
        {
            vol.Required("name"): str,
            vol.Optional("brightness"): vol.All(vol.Coerce(int), vol.Range(0, 100)),
        }
    )

    spec = _format_tool(tool, llm.selector_serializer)

    assert spec["type"] == "function"
    assert spec["function"]["name"] == "set_brightness"
    assert spec["function"]["description"] == "Set a light's brightness"
    params = dict(spec["function"]["parameters"])
    # voluptuous-openapi < 0.2 (pinned by HA < 2026.2) leaves additionalProperties out.
    assert params.pop("additionalProperties", False) is False
    assert params == {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "brightness": {"type": "integer", "minimum": 0, "maximum": 100},
        },
        "required": ["name"],
    }
    # The Ollama client validates tools with pydantic; this must not raise.
    ollama.Tool.model_validate(spec)


def test_convert_content_roundtrips_roles() -> None:
    """Each HA content type maps to the matching Ollama message role."""
    user = _convert_content(conversation.UserContent(content="hello"))
    assert user["role"] == MessageRole.USER.value
    assert user["content"] == "hello"

    system = _convert_content(conversation.SystemContent(content="be nice"))
    assert system["role"] == MessageRole.SYSTEM.value

    # HA 2026.10 replaced `tool_result` with `result`, an llm.ToolResult.
    if hasattr(llm, "ToolResult"):
        result = {"result": llm.ToolResult(data={"state": "on"})}
    else:
        result = {"tool_result": {"state": "on"}}
    tool_result = _convert_content(
        conversation.ToolResultContent(
            agent_id="agent", tool_call_id="call-1", tool_name="get_state", **result
        )
    )
    assert tool_result["role"] == MessageRole.TOOL.value
    assert '"state": "on"' in tool_result["content"]


def test_convert_content_serializes_non_json_tool_result_slots() -> None:
    """Date and time slots become strings while JSON values keep their types."""
    data = {
        "speech_slots": {
            "time": time(9, 30),
            "date": date(2026, 11, 27),
            "datetime": datetime(2026, 11, 27, 9, 30, tzinfo=UTC),
            "duration": timedelta(minutes=30),
        },
        "values": ["meeting", 1, 1.5, True, None],
    }
    if hasattr(llm, "ToolResult"):
        result = {"result": llm.ToolResult(data=data)}
    else:
        result = {"tool_result": data}

    message = _convert_content(
        conversation.ToolResultContent(
            agent_id="agent", tool_call_id="call-1", tool_name="get_calendar", **result
        )
    )

    assert message["role"] == MessageRole.TOOL.value
    assert json.loads(message["content"]) == {
        "speech_slots": {
            "time": "09:30:00",
            "date": "2026-11-27",
            "datetime": "2026-11-27 09:30:00+00:00",
            "duration": "0:30:00",
        },
        "values": ["meeting", 1, 1.5, True, None],
    }


def test_message_history_counts_user_messages() -> None:
    """num_user_messages counts only user-role messages."""
    history = MessageHistory(
        messages=[
            ollama.Message(role="system", content="prompt"),
            ollama.Message(role="user", content="hi"),
            ollama.Message(role="assistant", content="hello"),
            ollama.Message(role="user", content="bye"),
        ]
    )
    assert history.num_user_messages == 2
