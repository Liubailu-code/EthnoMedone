"""PydanticAI model bridge using the application's bounded provider transport."""

from pydantic_ai.messages import (
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    SystemPromptPart,
    TextPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)
from pydantic_ai.models import Model
from pydantic_ai.usage import RequestUsage

from app.model_adapter import BudgetExceeded


class ToolContractError(ValueError):
    pass


def _wire_messages(messages, instructions):
    wire = [{"role": "system", "content": instructions}] if instructions else []
    for message in messages:
        if isinstance(message, ModelRequest):
            for part in message.parts:
                if isinstance(part, (SystemPromptPart, UserPromptPart)):
                    wire.append(
                        {"role": "system" if isinstance(part, SystemPromptPart) else "user", "content": part.content}
                    )
                elif isinstance(part, ToolReturnPart):
                    wire.append({"role": "tool", "tool_call_id": part.tool_call_id, "content": part.content})
                elif isinstance(part, RetryPromptPart):
                    # Plugin validation errors can contain the model's original input.
                    feedback = (
                        part.content
                        if isinstance(part.content, str)
                        else "invalid_output_schema: comply with the output schema"
                    )
                    wire.append(
                        {"role": "tool", "tool_call_id": part.tool_call_id, "content": feedback}
                        if part.tool_name
                        else {"role": "user", "content": feedback}
                    )
        elif isinstance(message, ModelResponse):
            content = "".join(part.content for part in message.parts if isinstance(part, TextPart))
            calls = [
                {
                    "id": part.tool_call_id,
                    "type": "function",
                    "function": {"name": part.tool_name, "arguments": part.args_as_json_str()},
                }
                for part in message.parts
                if isinstance(part, ToolCallPart)
            ]
            wire.append({"role": "assistant", "content": content or None, **({"tool_calls": calls} if calls else {})})
    return wire


class ResearchModel(Model):
    def __init__(self, chat, *, rounds, steps, max_tokens):
        super().__init__()
        self.chat = chat
        self.rounds = rounds
        self.steps = steps
        self.max_tokens = max_tokens
        self.requests = 0
        self.calls = 0

    @property
    def model_name(self):
        return "ethnomed-research"

    @property
    def system(self):
        return "openai-compatible"

    async def request(self, messages, model_settings, model_request_parameters):
        _, params = self.prepare_request(model_settings, model_request_parameters)
        definitions = [
            {
                "type": "function",
                "function": {
                    "name": tool.name,
                    "description": tool.description,
                    "parameters": tool.parameters_json_schema,
                },
            }
            for tool in params.function_tools
        ]
        response = self.chat(
            _wire_messages(messages, params.prompted_output_instructions), tools=definitions, max_tokens=self.max_tokens
        )
        self.requests += 1
        (choice,) = response.payload["choices"]
        message = choice["message"]
        content, calls = message.get("content"), message.get("tool_calls") or []
        if not isinstance(calls, list) or (content is not None and not isinstance(content, str)):
            raise ToolContractError("invalid provider message")
        if len(calls) + self.calls > self.steps or (calls and self.requests >= self.rounds):
            raise BudgetExceeded("tool or model request budget exceeded")
        self.calls += len(calls)
        parts = []
        if content and not calls:
            parts.append(TextPart(content))
        names, ids = {tool.name for tool in params.function_tools}, set()
        for call in calls:
            identifier, function = call["id"], call["function"]
            name, arguments = function["name"], function["arguments"]
            if (
                call.get("type") != "function"
                or not isinstance(identifier, str)
                or not 1 <= len(identifier) <= 200
                or identifier in ids
                or name not in names
                or not isinstance(arguments, str)
                or len(arguments) > 6000
            ):
                raise ToolContractError("invalid or unsupported tool call")
            ids.add(identifier)
            parts.append(ToolCallPart(name, arguments, identifier))
        return ModelResponse(
            parts or [TextPart("")],
            usage=RequestUsage(
                input_tokens=getattr(response, "input_tokens", 0),
                output_tokens=getattr(response, "output_tokens", 0),
            ),
        )
