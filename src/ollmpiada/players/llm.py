"""LLM player: OpenAI chat completions or Anthropic messages, with structured output through
PydanticAI."""

import time

import anthropic
import httpx2
import openai
import pydantic_ai
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai import Agent, NativeOutput, PromptedOutput, capture_run_messages
from pydantic_ai.exceptions import ModelAPIError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models import Model as AIModel
from pydantic_ai.models.anthropic import AnthropicModel
from pydantic_ai.models.openai import OpenAIChatModel
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.anthropic import AnthropicProvider
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.settings import ModelSettings

from ollmpiada.config import NO_EXTRAS, Effort, Model, OutputMode, RequestExtras
from ollmpiada.games.base import Prompt
from ollmpiada.players.base import (
    ANSWER_TITLE,
    MOVE_DESCRIPTION,
    TransportError,
    TurnAnswer,
    TurnRequest,
    TurnResponse,
    Usage,
)

# The first-run banner would print into the terminal UI.
pydantic_ai.BANNER_ENABLED = False


# The answer schema of a move-only turn (`TurnRequest.move_only`); like `TurnAnswer` it is
# model-facing text.
class MoveAnswer(BaseModel):
    """Your answer for this turn: the entry you play from the legal list in the message."""

    model_config = ConfigDict(title=ANSWER_TITLE)

    move: str = Field(description=MOVE_DESCRIPTION)


def answer_type(move_only: bool) -> type[BaseModel]:
    """The answer model an LLM fills in: the move alone in a move-only turn."""
    return MoveAnswer if move_only else TurnAnswer


# How PydanticAI asks for the answer: an output tool, the server's JSON schema mode, or the
# schema in the instructions with the reply parsed from text (configuration docs).
_OUTPUT_WRAPPERS = {
    "tool": lambda answer_type: answer_type,
    "native": NativeOutput,
    "prompted": PromptedOutput,
}


def llm_message(prompt: Prompt) -> str:
    """The one user message an LLM player sends: rules, the game's answer format, then the turn,
    each part ending with a newline and set apart by a blank line.

    No system message comes from ollmpiada, since some chat templates refuse a second one and
    PydanticAI adds its own for prompted output. The text that is the same from turn to turn
    goes first, so a server can reuse its cached prefix. In chess the answer format and output
    schema change once, after the opening, which restarts that prefix once per game; in bridge
    they never change.
    """
    return f"{prompt.system}\n{prompt.answer_format}\n{prompt.user}"


class LLMPlayer:
    def __init__(
        self,
        name: str,
        model: AIModel,
        *,
        timeout_s: float,
        settings: ModelSettings | None = None,
        output_mode: OutputMode = "tool",
    ) -> None:
        # The game master owns every retry, so the provider client makes one attempt.
        # `request_timeout` only shortens a call; `timeout` replaces the SDK client's own
        # per-attempt limit (600 s), which a slow local server would otherwise hit.
        settings = ModelSettings(request_timeout=timeout_s, timeout=timeout_s, max_retries=0) | (
            settings or {}
        )
        self.name = name
        wrap = _OUTPUT_WRAPPERS[output_mode]
        self._outputs = {move_only: wrap(answer_type(move_only)) for move_only in (False, True)}
        # Output retries are off so every invalid answer reaches the game master to be counted.
        self._agent = Agent(
            model,
            output_type=self._outputs[False],
            retries={"output": 0},
            model_settings=settings,
        )

    async def play(self, request: TurnRequest) -> TurnResponse:
        answer, format_error = None, None
        start = time.perf_counter()
        with capture_run_messages() as messages:
            try:
                run = await self._agent.run(
                    llm_message(request.prompt),
                    output_type=self._outputs[request.move_only],
                )
                answer = run.output
                if isinstance(answer, MoveAnswer):
                    answer = TurnAnswer(action="move", move=answer.move)
            except UnexpectedModelBehavior as e:
                format_error = _describe(e)
            except ModelAPIError as e:
                raise TransportError(str(e)) from e
        elapsed_s = time.perf_counter() - start
        responses = [m for m in messages if isinstance(m, ModelResponse)]
        return TurnResponse(
            raw=_raw(responses[-1]) if responses else "",
            answer=answer,
            elapsed_s=elapsed_s,
            usage=_usage(responses),
            format_error=format_error,
        )


def create_llm_player(
    name: str,
    model: Model,
    *,
    effort: Effort | None,
    timeout_s: float,
    extras: RequestExtras = NO_EXTRAS,
    http_client: httpx2.AsyncClient | None = None,
) -> LLMPlayer:
    """Build the player for an `openai-completions` or `anthropic-messages` provider."""
    url, token = model.provider.url, model.token
    key = token or "unused"  # the clients refuse an empty key; the header is omitted below
    settings = ModelSettings()
    extra_body = dict(extras.body)
    if model.spec.max_tokens:
        settings["max_tokens"] = model.spec.max_tokens
    if model.provider.api == "anthropic-messages":
        provider = AnthropicProvider(base_url=url, api_key=key, http_client=http_client)
        # A proxy route prefix (`anthropic/claude-...`) would hide the Claude profile,
        # which decides how thinking and effort are sent.
        profile = provider.model_profile(model.spec.model.rpartition("/")[2])
        ai_model = AnthropicModel(model.spec.model, provider=provider, profile=profile)
        if effort:
            settings["thinking"] = False if effort == "none" else effort
        omit = anthropic.Omit()
    else:
        provider = OpenAIProvider(base_url=url, api_key=key, http_client=http_client)
        # A partial profile is merged over the provider's default. The cap goes out as
        # `max_tokens`, the field local servers and OpenRouter read (see configuration docs).
        profile = OpenAIModelProfile(openai_chat_supports_max_completion_tokens=False)
        if model.spec.output_mode == "prompted":
            # Prompted output would send `response_format: json_object`, which some local
            # servers cannot turn into a grammar; without it nothing is constrained server-side.
            profile["supports_json_object_output"] = False
        ai_model = OpenAIChatModel(model.spec.model, provider=provider, profile=profile)
        if effort:
            settings["openai_reasoning_effort"] = effort
        if model.spec.reasoning_budget:
            # llama.cpp's field name; other servers ignore it or use their own (configuration docs).
            extra_body["reasoning_budget_tokens"] = model.spec.reasoning_budget
        omit = openai.Omit()
    if extra_body:
        settings["extra_body"] = extra_body
    settings["extra_headers"] = dict(model.provider.headers)
    if not token:
        # Without a token no Authorization header is sent (both SDKs send the key as a
        # bearer token): a proxy may handle security itself.
        settings["extra_headers"]["Authorization"] = omit
    return LLMPlayer(
        name, ai_model, timeout_s=timeout_s, settings=settings, output_mode=model.spec.output_mode
    )


def _describe(error: UnexpectedModelBehavior) -> str:
    """The validation problem behind PydanticAI's generic "exceeded retries" error."""
    lines = str(error.__cause__ or error).splitlines()
    return "\n".join(line for line in lines if "errors.pydantic.dev" not in line)


def _raw(response: ModelResponse) -> str:
    texts = []
    for part in response.parts:
        if isinstance(part, ToolCallPart):
            texts.append(part.args_as_json_str())
        elif isinstance(part, TextPart):
            texts.append(part.content)
    return "\n".join(texts)


def _usage(responses: list[ModelResponse]) -> Usage | None:
    if not responses or any(r.usage.unmeasured_requests for r in responses):
        return None
    reasoning_known = all(
        r.usage.output_reasoning_tokens or "reasoning_tokens" in r.usage.details for r in responses
    )
    return Usage(
        input_tokens=sum(r.usage.input_tokens for r in responses),
        output_tokens=sum(r.usage.output_tokens for r in responses),
        reasoning_tokens=(
            sum(r.usage.output_reasoning_tokens for r in responses) if reasoning_known else None
        ),
    )
