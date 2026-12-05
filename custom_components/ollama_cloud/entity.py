# Adapted from Home Assistant Core's Ollama integration for Ollama Cloud.
# Upstream license and attribution: see LICENSE-APACHE and NOTICE.
"""Base entity for the Ollama Cloud integration."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from typing import Any

import ollama
import voluptuous as vol
from homeassistant.components import conversation
from homeassistant.config_entries import ConfigSubentry
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import llm
from homeassistant.helpers.entity import Entity

try:
    # Home Assistant 2026.9 replaced voluptuous with probatio, whose schemas
    # voluptuous_openapi cannot convert.
    from probatio import to_openapi as convert
except ImportError:
    from voluptuous_openapi import convert

from . import OllamaCloudConfigEntry
from .const import (
    CONF_MAX_HISTORY,
    CONF_MODEL,
    CONF_THINK,
    DEFAULT_MAX_HISTORY,
    DEFAULT_MODEL,
    DOMAIN,
)
from .models import MessageHistory, MessageRole

# Max number of back and forth with the LLM to generate a response
MAX_TOOL_ITERATIONS = 10

_LOGGER = logging.getLogger(__name__)


def _format_tool(
    tool: llm.Tool, custom_serializer: Callable[[Any], Any] | None
) -> dict[str, Any]:
    """Format tool specification."""
    tool_spec = {
        "name": tool.name,
        "parameters": convert(tool.parameters, custom_serializer=custom_serializer),
    }
    if tool.description:
        tool_spec["description"] = tool.description
    return {"type": "function", "function": tool_spec}


def _fix_invalid_arguments(value: Any) -> Any:
    """
    Attempt to repair incorrectly formatted json function arguments.

    Small models may produce invalid argument values which we attempt to repair.
    """
    if not isinstance(value, str):
        return value
    if (value.startswith("[") and value.endswith("]")) or (
        value.startswith("{") and value.endswith("}")
    ):
        try:
            return json.loads(value)
        except json.decoder.JSONDecodeError:
            pass
    return value


def _parse_tool_args(arguments: dict[str, Any]) -> dict[str, Any]:
    """
    Rewrite ollama tool arguments.

    This function improves tool use quality by fixing common mistakes made by
    tool use models. This will repair invalid json arguments and omit
    unnecessary arguments with empty values that will fail intent parsing.
    """
    return {
        k: _fix_invalid_arguments(v)
        for k, v in arguments.items()
        if v is not None and v != ""
    }


def _convert_content(
    chat_content: (
        conversation.Content
        | conversation.ToolResultContent
        | conversation.AssistantContent
    ),
) -> ollama.Message:
    """Create tool response content."""
    if isinstance(chat_content, conversation.ToolResultContent):
        # HA 2026.10 moved the data to `result` and deprecated `tool_result`.
        if hasattr(chat_content, "result"):
            data = chat_content.result.data
        else:
            data = chat_content.tool_result
        return ollama.Message(
            role=MessageRole.TOOL.value, content=json.dumps(data, default=str)
        )
    if isinstance(chat_content, conversation.AssistantContent):
        return ollama.Message(
            role=MessageRole.ASSISTANT.value,
            content=chat_content.content,
            thinking=chat_content.thinking_content,
            tool_calls=[
                ollama.Message.ToolCall(
                    function=ollama.Message.ToolCall.Function(
                        name=tool_call.tool_name,
                        arguments=tool_call.tool_args,
                    )
                )
                for tool_call in chat_content.tool_calls or ()
            ]
            or None,
        )
    if isinstance(chat_content, conversation.UserContent):
        images: list[ollama.Image] = []
        for attachment in chat_content.attachments or ():
            if not attachment.mime_type.startswith("image/"):
                raise HomeAssistantError(
                    translation_domain=DOMAIN,
                    translation_key="unsupported_attachment_type",
                )
            images.append(ollama.Image(value=attachment.path))
        return ollama.Message(
            role=MessageRole.USER.value,
            content=chat_content.content,
            images=images or None,
        )
    if isinstance(chat_content, conversation.SystemContent):
        return ollama.Message(
            role=MessageRole.SYSTEM.value,
            content=chat_content.content,
        )
    raise TypeError(f"Unexpected content type: {type(chat_content)}")


async def _transform_stream(
    result: AsyncIterator[ollama.ChatResponse],
) -> AsyncGenerator[conversation.AssistantContentDeltaDict]:
    """
    Transform the response stream into HA format.

    An Ollama streaming response may come in chunks like this:

    response: message=Message(role="assistant", content="Paris")
    response: message=Message(role="assistant", content=".")
    response: message=Message(role="assistant", content=""), done: True
    response: message=Message(role="assistant", tool_calls=[...])
    response: message=Message(role="assistant", content=""), done: True

    This generator conforms to the chatlog delta stream expectations in that it
    yields deltas, then the role only once the response is done.
    """
    new_msg = True
    try:
        async for response in result:
            _LOGGER.debug("Received response: %s", response)
            response_message = response["message"]
            chunk: conversation.AssistantContentDeltaDict = {}
            if new_msg:
                new_msg = False
                chunk["role"] = "assistant"
            if (tool_calls := response_message.get("tool_calls")) is not None:
                chunk["tool_calls"] = [
                    llm.ToolInput(
                        tool_name=tool_call["function"]["name"],
                        tool_args=_parse_tool_args(tool_call["function"]["arguments"]),
                    )
                    for tool_call in tool_calls
                ]
            if (content := response_message.get("content")) is not None:
                chunk["content"] = content
            if (thinking := response_message.get("thinking")) is not None:
                chunk["thinking_content"] = thinking
            if response_message.get("done"):
                new_msg = True
            yield chunk
    except ollama.ResponseError as err:
        if err.status_code == 404:
            raise HomeAssistantError(
                f"Model not found on Ollama server: {err}"
            ) from err
        raise HomeAssistantError(
            f"Error communicating with Ollama server: {err}"
        ) from err
    except ollama.RequestError as err:
        raise HomeAssistantError(f"Failed to connect to Ollama server: {err}") from err


class OllamaCloudBaseLLMEntity(Entity):
    """Ollama Cloud base LLM entity."""

    _attr_has_entity_name = True
    _attr_name = None

    def __init__(self, entry: OllamaCloudConfigEntry, subentry: ConfigSubentry) -> None:
        """Initialize the entity."""
        self.entry = entry
        self.subentry = subentry
        self._attr_unique_id = subentry.subentry_id

        model = subentry.data.get(CONF_MODEL, DEFAULT_MODEL)
        model_name, _, version = model.partition(":")
        self._attr_device_info = dr.DeviceInfo(
            identifiers={(DOMAIN, subentry.subentry_id)},
            name=subentry.title,
            manufacturer="Ollama",
            model=model_name,
            sw_version=version or "latest",
            entry_type=dr.DeviceEntryType.SERVICE,
        )

    async def _async_handle_chat_log(
        self,
        chat_log: conversation.ChatLog,
        structure: vol.Schema | None = None,
    ) -> None:
        """Generate an answer for the chat log."""
        settings = {**self.entry.data, **self.subentry.data}

        client = self.entry.runtime_data
        model = settings.get(CONF_MODEL, DEFAULT_MODEL)

        tools: list[dict[str, Any]] | None = None
        if chat_log.llm_api:
            tools = [
                _format_tool(tool, chat_log.llm_api.custom_serializer)
                for tool in chat_log.llm_api.tools
            ]

        message_history: MessageHistory = MessageHistory(
            [_convert_content(content) for content in chat_log.content]
        )
        max_messages = int(settings.get(CONF_MAX_HISTORY, DEFAULT_MAX_HISTORY))
        self._trim_history(message_history, max_messages)

        output_format: dict[str, Any] | None = None
        if structure:
            output_format = convert(
                structure,
                custom_serializer=(
                    chat_log.llm_api.custom_serializer
                    if chat_log.llm_api
                    else llm.selector_serializer
                ),
            )
            # Ollama Cloud ignores `format`, so ask for the schema in the prompt too.
            message_history.messages.insert(
                0,
                ollama.Message(
                    role=MessageRole.SYSTEM.value,
                    content=(
                        "Respond only with a JSON object that matches this JSON "
                        "schema, with no other text or formatting:\n"
                        f"{json.dumps(output_format)}"
                    ),
                ),
            )

        # Get response
        # To prevent infinite loops, we limit the number of iterations
        for _iteration in range(MAX_TOOL_ITERATIONS):
            try:
                response_generator = await client.chat(
                    model=model,
                    # Make a copy of the messages because we mutate the list later
                    messages=list(message_history.messages),
                    tools=tools,
                    stream=True,
                    think=settings.get(CONF_THINK),
                    format=output_format,
                )
            except (ollama.RequestError, ollama.ResponseError) as err:
                _LOGGER.error("Unexpected error talking to Ollama Cloud: %s", err)
                raise HomeAssistantError(
                    f"Sorry, I had a problem talking to Ollama Cloud: {err}"
                ) from err

            message_history.messages.extend(
                [
                    _convert_content(content)
                    async for content in chat_log.async_add_delta_content_stream(
                        self.entity_id, _transform_stream(response_generator)
                    )
                ]
            )

            if not chat_log.unresponded_tool_results:
                break

    def _trim_history(self, message_history: MessageHistory, max_messages: int) -> None:
        """
        Trim excess messages from a single history.

        This sets the max history to allow a configurable size history may take
        up in the context window.

        Note that some messages in the history may not be from ollama only, and
        may come from other agents, so the assumptions here may not strictly
        hold, but generally should be effective.
        """
        if max_messages < 1:
            # Keep all messages
            return

        # Ignore the in progress user message
        num_previous_rounds = message_history.num_user_messages - 1
        if num_previous_rounds >= max_messages:
            # Trim history but keep system prompt (first message).
            # Every other message should be an assistant message, so keep 2x
            # message objects. Also keep the last in progress user message
            num_keep = 2 * max_messages + 1
            drop_index = len(message_history.messages) - num_keep
            message_history.messages = [
                message_history.messages[0],
                *message_history.messages[drop_index:],
            ]
