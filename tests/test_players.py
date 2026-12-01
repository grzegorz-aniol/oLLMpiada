import asyncio
import dataclasses
import json
import logging
import math
import random
import re
from typing import get_args

import httpx
import httpx2
import pytest
from chess.engine import Cp
from pydantic_ai.exceptions import ModelHTTPError
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.usage import RequestUsage

from ollmpiada.config import NO_EXTRAS, RequestExtras, load_models
from ollmpiada.game_master import GameResult, TurnBasedMaster
from ollmpiada.games.base import Outcome, Prompt, Questions, Side, first_full_move
from ollmpiada.games.chess_game import ChessGame
from ollmpiada.players import PlayerError, create_player, resolve_player
from ollmpiada.players.base import (
    Action,
    PermanentError,
    TransportError,
    TurnAnswer,
    TurnRequest,
    Usage,
)
from ollmpiada.players.decision import DecisionPlayer
from ollmpiada.players.llm import LLMPlayer, MoveAnswer, create_llm_player, llm_message
from tests.fakes import Judged, ScriptedPlayer, unreadable

# Wording no game uses, so a test sees that a player sends the game's words and adds none.
QUESTIONS = Questions(
    move="MOVE?",
    piece="PIECE?",
    action="ACTION?",
    offer_draw="DRAW?",
    options={"move": "M", "resign": "R", "accept_draw": "A", "yes": "Y", "no": "N"},
)
PROMPT = Prompt(system="RULES\n", user="POSITION\n", answer_format="FORMAT\n", questions=QUESTIONS)
REQUEST = TurnRequest(prompt=PROMPT, legal_moves={"e2e4": "e4", "g1f3": "Nf3"})
MOVE_ONLY = dataclasses.replace(REQUEST, move_only=True)
MESSAGE_SENT = llm_message(PROMPT)


@pytest.fixture
def models(models_file):
    return load_models(models_file, {"TEST_HOSTED_KEY": "secret"})


def play(player, request=REQUEST):
    return asyncio.run(player.play(request))


# --- resolving names ---


def test_resolve_bare_name_and_effort(models):
    assert resolve_player("local-llm", models) == (models["local-llm"], None)
    assert resolve_player("local-llm@high", models) == (models["local-llm"], "high")


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("nope", "unknown model 'nope'"),
        ("local-llm@medium", "does not accept effort 'medium'"),
        ("basal-mini@low", "does not accept effort 'low' .no efforts listed"),
    ],
)
def test_resolve_rejects_bad_names(models, name, message):
    with pytest.raises(PlayerError, match=message):
        resolve_player(name, models)


def test_resolve_rejects_unavailable_model(models_file):
    models = load_models(models_file, {})
    with pytest.raises(PlayerError, match="unavailable: set TEST_HOSTED_KEY"):
        resolve_player("hosted-llm", models)


def test_create_player_picks_adapter_by_provider_api(models):
    assert isinstance(create_player("local-llm@low", models, timeout_s=5), LLMPlayer)
    assert isinstance(create_player("claude@none", models, timeout_s=5), LLMPlayer)
    decision = create_player("basal-mini", models, timeout_s=5)
    assert isinstance(decision, DecisionPlayer) and decision.name == "basal-mini"


@pytest.mark.parametrize("model_id", ["local-llm", "claude", "basal-mini"])
@pytest.mark.parametrize(("provider_timeout", "expected"), [(None, 5), (600, 600)])
def test_create_player_uses_provider_timeout_over_default(
    models, monkeypatch, model_id, provider_timeout, expected
):
    model = models[model_id]
    provider = model.provider.model_copy(update={"timeout_s": provider_timeout})
    models = {model_id: dataclasses.replace(model, provider=provider)}
    timeouts = []

    def capture(*args, timeout_s, **kwargs):
        timeouts.append(timeout_s)

    monkeypatch.setattr("ollmpiada.players.create_llm_player", capture)
    monkeypatch.setattr("ollmpiada.players.DecisionPlayer", capture)
    create_player(model_id, models, timeout_s=5)
    assert timeouts == [expected]


# --- LLM player ---


def function_player(reply, settings=None, output_mode="tool") -> tuple[LLMPlayer, list[AgentInfo]]:
    seen: list[AgentInfo] = []

    def respond(messages, info: AgentInfo) -> ModelResponse:
        seen.append(info)
        return reply(messages, info)

    model = FunctionModel(respond)
    return LLMPlayer("p", model, timeout_s=7, settings=settings, output_mode=output_mode), seen


def text_reply(text: str):
    return lambda messages, info: ModelResponse(parts=[TextPart(text)])


def tool_reply(args: dict, usage=RequestUsage()):
    return lambda messages, info: ModelResponse(
        parts=[ToolCallPart(info.output_tools[0].name, args)], usage=usage
    )


def test_llm_answer_with_usage_and_settings():
    usage = RequestUsage(input_tokens=50, output_tokens=20, output_reasoning_tokens=12)
    player, seen = function_player(
        tool_reply({"action": "move", "move": "Nf3", "offer_draw": True}, usage),
        settings={"openai_reasoning_effort": "high"},
    )
    response = play(player)
    assert response.answer == TurnAnswer(action="move", move="Nf3", offer_draw=True)
    assert json.loads(response.raw) == {"action": "move", "move": "Nf3", "offer_draw": True}
    assert response.usage == Usage(50, 20, 12)
    assert response.format_error is None and response.elapsed_s >= 0
    settings = seen[0].model_settings
    assert settings["openai_reasoning_effort"] == "high"
    assert settings["request_timeout"] == settings["timeout"] == 7
    assert settings["max_retries"] == 0


def test_llm_sends_rules_answer_format_and_turn_as_one_user_message_without_instructions():
    requests = []

    def capture(messages, info):
        requests.append(messages[-1])
        return tool_reply({"action": "resign"})(messages, info)

    player = LLMPlayer("p", FunctionModel(capture), timeout_s=7)
    play(player)
    request = requests[0]
    assert request.instructions is None
    assert [part.content for part in request.parts] == [MESSAGE_SENT]
    assert MESSAGE_SENT == "RULES\n\nFORMAT\n\nPOSITION\n"


def test_llm_move_only_turn_asks_for_a_move_alone():
    requests = []

    def capture(messages, info):
        requests.append(messages[-1])
        return tool_reply({"move": "Nf3"})(messages, info)

    player, seen = function_player(capture)
    response = play(player, MOVE_ONLY)
    assert response.answer == TurnAnswer(action="move", move="Nf3")
    # The game words the move-only answer format; the player only narrows the output schema.
    assert [part.content for part in requests[0].parts] == [MESSAGE_SENT]
    (tool,) = seen[0].output_tools
    assert set(tool.parameters_json_schema["properties"]) == {"move"}


def test_llm_move_only_turn_cannot_resign():
    player, _ = function_player(tool_reply({"action": "resign"}))
    response = play(player, MOVE_ONLY)
    assert response.answer is None and response.format_error


@pytest.mark.parametrize("output_mode", ["native", "prompted"])
def test_llm_move_only_answer_is_parsed_from_the_reply_text(output_mode):
    player, seen = function_player(text_reply('{"move": "Nf3"}'), output_mode=output_mode)
    assert play(player, MOVE_ONLY).answer == TurnAnswer(action="move", move="Nf3")
    assert seen[0].output_tools == []
    schema = seen[0].model_request_parameters.output_object.json_schema
    assert set(schema["properties"]) == {"move"}


# Words that would tie the answer schema to one game or to the code; the games word everything
# game-specific (docs/game-master/prompts.md#prompts).
GAME_WORDS = ("chess", "bridge", "card", "trick", "piece", "legal moves", "legal cards", "san")
CODE_NAMES = ("TurnAnswer", "MoveAnswer", "TurnRequest", "move_only", "game master", "`")


def sent_schema(info: AgentInfo, output_mode: str) -> tuple[str, dict]:
    """The answer schema's description and JSON schema as PydanticAI hands them to the model."""
    if output_mode == "tool":
        (tool,) = info.output_tools
        return tool.description or "", tool.parameters_json_schema
    output = info.model_request_parameters.output_object
    assert output.name == "answer"
    return output.description or "", output.json_schema


def field_descriptions(answer_type) -> list[str]:
    return [field.description for field in answer_type.model_fields.values()]


@pytest.mark.parametrize("request_", [REQUEST, MOVE_ONLY], ids=["full", "move-only"])
@pytest.mark.parametrize("output_mode", ["tool", "native", "prompted"])
def test_llm_answer_schema_tells_the_model_what_each_field_holds(output_mode, request_):
    player, seen = function_player(text_reply("-"), output_mode=output_mode)
    play(player, request_)
    description, schema = sent_schema(seen[0], output_mode)
    properties = schema["properties"]
    answer_type = MoveAnswer if request_.move_only else TurnAnswer
    assert [p.get("description") for p in properties.values()] == field_descriptions(answer_type)
    texts = [description] + [p.get("description", "") for p in properties.values()]
    assert all(text.strip() for text in texts)
    model_text = " ".join(texts).lower()
    assert not [w for w in GAME_WORDS if re.search(rf"\b{w}s?\b", model_text)]
    assert not [name for name in CODE_NAMES if name in json.dumps(schema) + description]
    # A model took "no quotes" for "no JSON" (docs/game-master/prompts.md#answer-formats).
    assert "quote" not in model_text
    move = properties["move"]["description"]
    for point in ("Exactly one entry from the legal list in the message", "copied unchanged"):
        assert point in move
    assert "no explanation, no Markdown and no other text" in move
    if request_.move_only:
        assert set(properties) == {"move"}
        return
    assert properties["action"]["enum"] == list(get_args(Action))
    action = properties["action"]["description"]
    assert all(f'"{value}"' in action for value in get_args(Action))
    assert "only allowed while the message says a draw offer is pending" in action
    assert move.startswith('Required when action is "move"')
    assert 'true only together with action "move"' in properties["offer_draw"]["description"]


def answer_fields(info: AgentInfo) -> set[str]:
    return set(info.output_tools[0].parameters_json_schema["properties"])


@pytest.mark.opening
def test_llm_game_asks_for_moves_alone_until_move_six_then_for_the_full_answer():
    white_moves = iter(["e4", "Nf3", "Bc4", "Nc3", "d3"])

    def reply(messages, info):
        if answer_fields(info) == {"move"}:
            return tool_reply({"move": next(white_moves)})(messages, info)
        return tool_reply({"action": "resign"})(messages, info)

    white, seen = function_player(reply)
    black = ScriptedPlayer("black", ["e5", "Nc6", "Bc5", "Nf6", "d6"])
    result = asyncio.run(
        TurnBasedMaster(ChessGame()).play((white, black), max_turns=50, publish=lambda e: None)
    )
    assert result.outcome == Outcome(Side.SECOND, "resignation")
    assert [answer_fields(info) for info in seen] == [{"move"}] * 5 + [
        {"action", "move", "offer_draw"}
    ]
    assert [t.move for t in result.turns[::2]] == ["e4", "Nf3", "Bc4", "Nc3", "d3", None]


def test_llm_without_effort_sends_none():
    player, seen = function_player(tool_reply({"action": "resign"}))
    assert play(player).answer == TurnAnswer(action="resign")
    assert "openai_reasoning_effort" not in seen[0].model_settings


@pytest.mark.parametrize(
    ("reply", "raw"),
    [
        (tool_reply({"action": "castle"}), '{"action":"castle"}'),
        (lambda messages, info: ModelResponse(parts=[TextPart("I play e4")]), "I play e4"),
    ],
    ids=["invalid-fields", "plain-text"],
)
def test_llm_format_error_is_returned_once_not_retried(reply, raw):
    player, seen = function_player(reply)
    response = play(player)
    assert response.answer is None
    assert response.format_error and "errors.pydantic.dev" not in response.format_error
    assert response.raw == raw
    assert len(seen) == 1


@pytest.mark.parametrize(
    "text",
    ['{"action": "move", "move": "Nf3"}', '```json\n{"action": "move", "move": "Nf3"}\n```'],
    ids=["plain-json", "json-fence"],
)
def test_llm_prompted_answer_is_parsed_from_the_reply_text(text):
    player, seen = function_player(text_reply(text), output_mode="prompted")
    response = play(player)
    assert response.answer == TurnAnswer(action="move", move="Nf3")
    assert response.raw == text
    assert seen[0].output_tools == []


@pytest.mark.parametrize("text", ["action: move\nmove: Nf3", '{"action": "castle"}'])
def test_llm_prompted_invalid_answer_is_a_format_error_not_retried(text):
    player, seen = function_player(text_reply(text), output_mode="prompted")
    response = play(player)
    assert response.answer is None and response.format_error
    assert response.raw == text
    assert len(seen) == 1


def test_llm_unreported_reasoning_tokens_are_unknown():
    usage = RequestUsage(input_tokens=10, output_tokens=2)
    player, _ = function_player(tool_reply({"action": "resign"}, usage))
    assert play(player).usage == Usage(10, 2, None)


def test_llm_api_error_is_a_transport_error():
    def fail(messages, info):
        raise ModelHTTPError(503, "m", body="overloaded")

    player, _ = function_player(fail)
    with pytest.raises(TransportError):
        play(player)


CHAT_COMPLETION = {
    "id": "c1",
    "object": "chat.completion",
    "created": 0,
    "model": "qwen",
    "choices": [
        {
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "t1",
                        "type": "function",
                        "function": {
                            "name": "final_result",
                            "arguments": '{"action":"move","move":"e4"}',
                        },
                    }
                ],
            },
        }
    ],
    "usage": {
        "prompt_tokens": 300,
        "completion_tokens": 40,
        "total_tokens": 340,
        "completion_tokens_details": {"reasoning_tokens": 25},
    },
}


@pytest.mark.parametrize(
    ("model_id", "authorization"), [("local-llm", None), ("hosted-llm", "Bearer secret")]
)
def test_llm_over_openai_compatible_http(models, model_id, authorization):
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return httpx2.Response(200, json=CHAT_COMPLETION)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    effort = "low" if model_id == "local-llm" else None
    player = create_llm_player(
        "p", models[model_id], effort=effort, timeout_s=5, http_client=client
    )
    response = play(player)

    assert response.answer == TurnAnswer(action="move", move="e4")
    assert response.usage == Usage(300, 40, 25)
    request = sent[0]
    assert str(request.url) == f"{models[model_id].provider.url}/chat/completions"
    assert request.headers.get("authorization") == authorization
    body = json.loads(request.content)
    assert body["model"] == models[model_id].spec.model
    assert body.get("reasoning_effort") == effort
    assert body["messages"] == [{"role": "user", "content": MESSAGE_SENT}]


@pytest.mark.parametrize(("max_tokens", "sent"), [(None, None), (256, 256)])
def test_llm_max_tokens_caps_openai_output(models, max_tokens, sent):
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=CHAT_COMPLETION)

    model = models["local-llm"]
    model = dataclasses.replace(
        model, spec=model.spec.model_copy(update={"max_tokens": max_tokens})
    )
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    play(create_llm_player("p", model, effort=None, timeout_s=5, http_client=client))
    assert bodies[0].get("max_tokens") == sent
    assert "max_completion_tokens" not in bodies[0]


@pytest.mark.parametrize("budget", [None, 1024])
def test_llm_reasoning_budget_goes_out_as_llama_cpp_field(models, budget):
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=CHAT_COMPLETION)

    model = models["local-llm"]
    model = dataclasses.replace(
        model, spec=model.spec.model_copy(update={"reasoning_budget": budget})
    )
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    play(create_llm_player("p", model, effort="high", timeout_s=5, http_client=client))
    if budget is None:
        assert "reasoning_budget_tokens" not in bodies[0]
    else:
        assert bodies[0]["reasoning_budget_tokens"] == budget
    assert bodies[0]["reasoning_effort"] == "high"


def text_completion(content: str) -> dict:
    message = {"role": "assistant", "content": content}
    choice = {"index": 0, "finish_reason": "stop", "message": message}
    return {**CHAT_COMPLETION, "choices": [choice]}


def assert_schema_sent(answer_type, sent: str) -> None:
    """Every field description reaches the model and no code name does; in prompted mode `sent`
    is the system text, which holds the schema as JSON, so the descriptions appear JSON-escaped."""
    for description in field_descriptions(answer_type):
        assert json.dumps(description)[1:-1] in sent
    assert not [name for name in CODE_NAMES if name in sent]


def with_output_mode(model, mode):
    return dataclasses.replace(model, spec=model.spec.model_copy(update={"output_mode": mode}))


@pytest.mark.parametrize(
    ("mode", "tool_choice", "response_format"),
    [("tool", "required", None), ("native", None, "json_schema"), ("prompted", None, None)],
)
def test_llm_output_mode_decides_how_openai_asks_for_the_answer(
    models, mode, tool_choice, response_format
):
    """Only prompted output has a system message, PydanticAI's schema: some chat templates
    (Bielik on llama.cpp) refuse a second one."""
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        bodies.append(body)
        if "tools" in body:
            return httpx2.Response(200, json=CHAT_COMPLETION)
        return httpx2.Response(200, json=text_completion('{"action": "move", "move": "e4"}'))

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    model = with_output_mode(models["local-llm"], mode)
    player = create_llm_player("p", model, effort=None, timeout_s=5, http_client=client)
    assert play(player).answer == TurnAnswer(action="move", move="e4")
    body = bodies[0]
    assert ("tools" in body) == (mode == "tool")
    assert body.get("tool_choice") == tool_choice
    assert body.get("response_format", {}).get("type") == response_format
    system = [m["content"] for m in body["messages"] if m["role"] == "system"]
    assert [m for m in body["messages"] if m["role"] != "system"] == [
        {"role": "user", "content": MESSAGE_SENT}
    ]
    if mode == "prompted":
        assert len(system) == 1 and '"offer_draw"' in system[0]
        assert "RULES" not in system[0]
    else:
        assert system == []
    assert_schema_sent(TurnAnswer, system[0] if mode == "prompted" else json.dumps(body))


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        (None, None),
        ({"prompt_tokens": 30, "completion_tokens": 4, "total_tokens": 34}, Usage(30, 4, None)),
    ],
    ids=["no-usage", "no-reasoning-details"],
)
def test_llm_usage_not_reported_is_unknown(models, usage, expected):
    completion = {k: v for k, v in CHAT_COMPLETION.items() if k != "usage"}
    if usage:
        completion["usage"] = usage
    transport = httpx2.MockTransport(lambda request: httpx2.Response(200, json=completion))
    client = httpx2.AsyncClient(transport=transport)
    player = create_llm_player(
        "p", models["local-llm"], effort=None, timeout_s=5, http_client=client
    )
    assert play(player).usage == expected


def test_llm_http_server_error_is_a_transport_error_without_client_retries(models):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx2.Response(500, json={"error": "boom"})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    player = create_llm_player(
        "p", models["local-llm"], effort=None, timeout_s=5, http_client=client
    )
    with pytest.raises(TransportError):
        play(player)
    assert len(sent) == 1


ANTHROPIC_MESSAGE = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "anthropic/claude-haiku-5-5",
    "content": [
        {"type": "tool_use", "id": "t1", "name": "final_result", "input": {"action": "resign"}}
    ],
    "stop_reason": "tool_use",
    "stop_sequence": None,
    "usage": {"input_tokens": 300, "output_tokens": 40},
}


def anthropic_reply(request: httpx2.Request) -> httpx2.Response:
    """Answer like the Messages API, as server-sent events: the output tool when one is
    offered, else JSON text (native or prompted output). PydanticAI streams because a Claude
    model's default `max_tokens` is its maximum output, too long to wait for unstreamed."""
    body = json.loads(request.content)
    answer = '{"action": "resign"}'
    if "tools" not in body:
        block, delta = {"type": "text", "text": ""}, {"type": "text_delta", "text": answer}
    else:
        block = {"type": "tool_use", "id": "t1", "name": "final_result", "input": {}}
        delta = {"type": "input_json_delta", "partial_json": answer}
    assert body["stream"], "current Claude models are always streamed"
    start = {**ANTHROPIC_MESSAGE, "content": [], "stop_reason": None}
    start["usage"] = {"input_tokens": 300, "output_tokens": 0}
    events = [
        ("message_start", {"message": start}),
        ("content_block_start", {"index": 0, "content_block": block}),
        ("content_block_delta", {"index": 0, "delta": delta}),
        ("content_block_stop", {"index": 0}),
        ("message_delta", {"delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 40}}),
        ("message_stop", {}),
    ]
    sse = "".join(
        f"event: {name}\ndata: {json.dumps({'type': name, **data})}\n\n" for name, data in events
    )
    return httpx2.Response(200, text=sse, headers={"content-type": "text/event-stream"})


@pytest.mark.parametrize(
    ("effort", "token", "thinking", "output_effort", "authorization"),
    [
        (None, None, None, None, None),
        ("none", "tok", {"type": "disabled"}, None, "Bearer tok"),
        ("low", None, {"type": "adaptive"}, "low", None),
    ],
    ids=["model-default", "thinking-off", "adaptive-low"],
)
def test_llm_over_anthropic_messages_http(
    models, effort, token, thinking, output_effort, authorization
):
    """The fixture's model name carries a proxy prefix (`anthropic/claude-haiku-5-5`)."""
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return anthropic_reply(request)

    model = models["claude"]
    model = dataclasses.replace(model, token=token)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    player = create_llm_player("c", model, effort=effort, timeout_s=5, http_client=client)
    response = play(player)

    assert response.answer == TurnAnswer(action="resign")
    assert response.usage == Usage(300, 40, None)
    request = sent[0]
    assert str(request.url) == "http://proxy/anthropic/v1/messages"
    assert request.headers.get("authorization") == authorization
    body = json.loads(request.content)
    assert body["model"] == "anthropic/claude-haiku-5-5"
    assert "system" not in body
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": MESSAGE_SENT}]}
    ]
    assert body.get("thinking") == thinking
    assert body.get("output_config", {}).get("effort") == output_effort


@pytest.mark.parametrize(("mode", "output_format"), [("native", "json_schema"), ("prompted", None)])
def test_llm_output_mode_over_anthropic_messages(models, mode, output_format):
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return anthropic_reply(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    model = with_output_mode(models["claude"], mode)
    player = create_llm_player("c", model, effort="none", timeout_s=5, http_client=client)
    assert play(player).answer == TurnAnswer(action="resign")
    body = bodies[0]
    assert "tools" not in body
    assert body.get("output_config", {}).get("format", {}).get("type") == output_format
    assert body["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": MESSAGE_SENT}]}
    ]
    if mode == "prompted":
        [block] = body["system"]
        assert '"offer_draw"' in block["text"] and "RULES" not in block["text"]
    else:
        assert "system" not in body
    sent = body["system"][0]["text"] if mode == "prompted" else json.dumps(body)
    assert_schema_sent(TurnAnswer, sent)


def test_llm_max_tokens_caps_anthropic_output(models):
    """With `max_tokens` set PydanticAI does not stream, so the reply is a plain message."""
    bodies = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return httpx2.Response(200, json=ANTHROPIC_MESSAGE)

    model = models["claude"]
    model = dataclasses.replace(model, spec=model.spec.model_copy(update={"max_tokens": 256}))
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    player = create_llm_player("c", model, effort="none", timeout_s=5, http_client=client)
    assert play(player).answer == TurnAnswer(action="resign")
    assert bodies[0]["max_tokens"] == 256


@pytest.mark.parametrize(
    ("model_id", "reply"),
    [
        ("local-llm", lambda request: httpx2.Response(200, json=CHAT_COMPLETION)),
        ("claude", anthropic_reply),
    ],
)
def test_llm_timeout_reaches_each_http_attempt(models, model_id, reply):
    """A timeout above the SDK client's own 600 s default must still reach the request."""
    timeouts = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        timeouts.append(request.extensions["timeout"]["read"])
        return reply(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    play(create_llm_player("p", models[model_id], effort=None, timeout_s=900, http_client=client))
    assert timeouts == [900]


PASSTHROUGH = {"x-bf-passthrough-extra-params": "true"}


def with_headers(model):
    provider = model.provider.model_copy(update={"headers": PASSTHROUGH})
    return dataclasses.replace(model, provider=provider)


def completion_reply(request: httpx2.Request) -> httpx2.Response:
    return httpx2.Response(200, json=CHAT_COMPLETION)


@pytest.mark.parametrize(
    ("model_id", "reply", "authorization"),
    [
        ("local-llm", completion_reply, None),
        ("hosted-llm", completion_reply, "Bearer secret"),
        ("claude", anthropic_reply, None),
    ],
)
def test_llm_sends_provider_headers_beside_authorization(models, model_id, reply, authorization):
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return reply(request)

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    model = with_headers(models[model_id])
    play(create_llm_player("p", model, effort=None, timeout_s=5, http_client=client))
    assert sent[0].headers["x-bf-passthrough-extra-params"] == "true"
    assert sent[0].headers.get("authorization") == authorization


@pytest.mark.parametrize(
    ("model_id", "reply"), [("local-llm", completion_reply), ("claude", anthropic_reply)]
)
def test_llm_adds_extra_body_fields_beside_the_reasoning_budget(models, model_id, reply):
    sent: list[httpx2.Request] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return reply(request)

    model = models[model_id]
    if model_id == "local-llm":
        spec = model.spec.model_copy(update={"reasoning_budget": 64})
        model = dataclasses.replace(model, spec=spec)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    extras = RequestExtras(body={"cache_prompt": False, "min_p": 0.1})
    play(create_llm_player("p", model, effort=None, timeout_s=5, extras=extras, http_client=client))
    body = json.loads(sent[0].content)
    assert (body["cache_prompt"], body["min_p"]) == (False, 0.1)
    assert body.get("reasoning_budget_tokens") == (64 if model_id == "local-llm" else None)


def test_llm_anthropic_http_error_is_a_transport_error(models):
    sent = []

    def handler(request):
        sent.append(request)
        return httpx2.Response(529, json={"type": "error", "error": {"type": "overloaded_error"}})

    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    player = create_llm_player("c", models["claude"], effort=None, timeout_s=5, http_client=client)
    with pytest.raises(TransportError):
        play(player)
    assert len(sent) == 1


# --- decision player ---


def decision_player(models, handler, model_id="basal-mini", token=None, max_options=None):
    model = models[model_id]
    if token:
        model = dataclasses.replace(model, token=token)
    if max_options:
        model = dataclasses.replace(
            model, spec=model.spec.model_copy(update={"max_options": max_options})
        )
    return DecisionPlayer("d", model, timeout_s=5, transport=httpx.MockTransport(handler))


def answering(body, sent=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if sent is not None:
            sent.append(request)
        return httpx.Response(200, json=body)

    return handler


def test_decision_request_shape_without_token(models):
    sent = []
    body = {
        "action": {"choice": "move"},
        "move": {"choice": "g1f3"},
        "offer_draw": {"choice": "no"},
    }
    response = play(decision_player(models, answering(body, sent)))
    assert response.answer == TurnAnswer(action="move", move="g1f3")
    assert response.usage is None

    request = sent[0]
    assert str(request.url) == "http://basal/v1/systemone"
    assert "authorization" not in request.headers
    payload = json.loads(request.content)
    assert payload["model"] == "basal" and payload["state"] == "RULES\n\nPOSITION\n"
    questions = payload["questions"]
    assert all(q["type"] == "choice" for q in questions.values())
    assert {name: (q["instructions"], q["criteria"]) for name, q in questions.items()} == {
        "action": ("ACTION?", {"move": "M", "resign": "R"}),
        "offer_draw": ("DRAW?", {"yes": "Y", "no": "N"}),
        "move": ("MOVE?", {"e2e4": "e4", "g1f3": "Nf3"}),
    }


@pytest.mark.parametrize("max_options", [None, 8])
def test_decision_adds_extra_fields_to_the_body_and_to_every_question(models, max_options):
    def sent_with(extras):
        sent = []
        model = models["basal-mini"]
        spec = model.spec.model_copy(update={"max_options": max_options})
        player = DecisionPlayer(
            "d",
            dataclasses.replace(model, spec=spec),
            timeout_s=5,
            extras=extras,
            transport=httpx.MockTransport(answering({}, sent)),
        )
        play(player, GROUPED)
        return json.loads(sent[0].content)

    plain = sent_with(NO_EXTRAS)
    extras = RequestExtras(body={"lang": "en"}, question={"option_keys": "hide"})
    extended = sent_with(extras)
    assert extended.pop("lang") == "en"
    assert len(plain["questions"]) > 2
    for question in extended["questions"].values():
        assert question.pop("option_keys") == "hide"
    assert extended == plain


@pytest.mark.parametrize(
    ("model_id", "extras", "message"),
    [
        ("claude", {"question": {"option_keys": "hide"}}, "takes no question"),
        ("local-llm", {"body": {"messages": []}}, "sets messages of 'local-llm' itself"),
        ("basal-mini", {"body": {"questions": {}}}, "sets questions of 'basal-mini' itself"),
        ("basal-mini", {"question": {"criteria": {}}}, "sets criteria of 'basal-mini' itself"),
    ],
)
def test_extras_that_replace_what_the_player_sends_are_refused(models, model_id, extras, message):
    with pytest.raises(PlayerError, match=message):
        create_player(model_id, models, timeout_s=5, extras=RequestExtras(**extras))


def test_decision_offers_accept_draw_only_while_pending_and_sends_token(models):
    sent = []
    request = TurnRequest(PROMPT, {"e2e4": "e4"}, draw_offered=True)
    body = {"action": "accept_draw"}
    response = play(decision_player(models, answering(body, sent), token="tok"), request)
    assert response.answer == TurnAnswer(action="accept_draw")
    assert sent[0].headers["authorization"] == "Bearer tok"
    action = json.loads(sent[0].content)["questions"]["action"]
    assert action["criteria"] == {"move": "M", "resign": "R", "accept_draw": "A"}


def test_decision_asks_chess_questions_in_the_chess_wording(models):
    game = ChessGame()
    state = game.new_state(0)
    ctx = game.context(state, turn=first_full_move(), max_turns=40, draw_offered=True)
    request = TurnRequest(
        game.prompt(ctx), game.legal_moves(state), ctx.draw_offered, game.move_groups(state)
    )
    body = {"action": "move", "offer_draw": "no", "piece": "pawn_e2", "move": "e2e4"}
    sent = []
    play(decision_player(models, scripted(body, sent)), request)
    play(decision_player(models, scripted(body, sent), max_options=19), request)
    whole, by_piece = ({name: q["instructions"] for name, q in asked.items()} for asked in sent)
    assert whole == {
        "action": "What do you do this turn?",
        "offer_draw": "Do you offer a draw together with your move?",
        "move": "Which move do you play?",
    }
    assert by_piece["piece"] == "Which piece do you move? Each option lists its moves."
    assert by_piece["move_pawn_e2"] == "Which move do you play?"
    assert sent[0]["action"]["criteria"] == {
        "move": "You play a move",
        "resign": "You give up and lose the game; resign only in a hopeless position",
        "accept_draw": "You accept your opponent's draw offer, and the game ends in a draw",
    }
    assert sent[0]["offer_draw"]["criteria"] == {
        "yes": "You offer your opponent a draw; if they accept it on their turn, "
        "the game ends in a draw",
        "no": "You do not offer a draw",
    }
    assert sent[0]["move"]["criteria"] == game.legal_moves(state)


def test_decision_move_only_turn_asks_only_for_the_move(models):
    sent = []
    response = play(decision_player(models, scripted({"move": "g1f3"}, sent)), MOVE_ONLY)
    assert response.answer == TurnAnswer(action="move", move="g1f3")
    assert set(sent[0]) == {"move"}


def test_decision_move_only_turn_ignores_an_unasked_resignation(models):
    body = {"action": "resign", "move": "e2e4"}
    response = play(decision_player(models, scripted(body, [])), MOVE_ONLY)
    assert response.answer == TurnAnswer(action="move", move="e2e4")


def play_forced_opening(black) -> GameResult:
    """1. e4 f6 2. Qh5+ g6, where g6 is Black's only legal move, then adjudication."""
    white = ScriptedPlayer("white", ["e4", "Qh5+"])
    return asyncio.run(TurnBasedMaster(Judged(Cp(0))).play((white, black), max_turns=2))


@pytest.mark.opening
def test_decision_server_is_not_asked_for_a_forced_opening_move(models):
    sent = []
    result = play_forced_opening(decision_player(models, scripted({"move": "f7f6"}, sent)))
    assert len(sent) == 1 and set(sent[0]) == {"move"}
    assert [t.move for t in result.turns] == ["e4", "f6", "Qh5+", "g6"]


@pytest.mark.opening
def test_llm_is_not_asked_for_a_forced_opening_move():
    black, seen = function_player(tool_reply({"move": "f6"}))
    result = play_forced_opening(black)
    assert len(seen) == 1
    assert [t.move for t in result.turns] == ["e4", "f6", "Qh5+", "g6"]


@pytest.mark.parametrize(("token", "authorization"), [(None, None), ("tok", "Bearer tok")])
def test_decision_sends_provider_headers(models, token, authorization):
    sent = []
    body = {"action": "resign"}
    models = {"basal-mini": with_headers(models["basal-mini"])}
    play(decision_player(models, answering(body, sent), token=token))
    assert sent[0].headers["x-bf-passthrough-extra-params"] == "true"
    assert sent[0].headers.get("authorization") == authorization


@pytest.mark.parametrize(
    "body",
    [
        {"answers": {"action": "move", "move": "e2e4", "offer_draw": "yes"}},
        {
            "data": {
                "predictions": {
                    "action": {"value": "move"},
                    "move": {"answer": "e2e4"},
                    "offer_draw": {"selected": "yes"},
                }
            }
        },
        {
            "result": {
                "action": {"choice": "move", "probabilities": {"move": 0.9}},
                "move": {"choice": "e2e4"},
                "offer_draw": {"choice": "yes"},
            }
        },
    ],
    ids=["answers", "nested-wrappers", "result-with-probabilities"],
)
def test_decision_parses_nested_containers(models, body):
    response = play(decision_player(models, answering(body)))
    assert response.answer == TurnAnswer(action="move", move="e2e4", offer_draw=True)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"nothing": 1}, "no answers"),
        ({"action": "castle"}, "invalid answer to 'action'"),
        ({"action": "accept_draw"}, "invalid answer to 'action'"),
        ({"action": "move", "move": "e7e5", "offer_draw": "no"}, "invalid answer to 'move'"),
    ],
)
def test_decision_bad_answers_are_format_errors(models, body, error):
    response = play(decision_player(models, answering(body)))
    assert response.answer is None and error in response.format_error


def test_decision_reports_usage_when_present(models):
    body = {"action": "resign", "usage": {"prompt_tokens": 900, "completion_tokens": 3}}
    assert play(decision_player(models, answering(body))).usage == Usage(900, 3, None)
    body["usage"]["reasoning_tokens"] = 7
    assert play(decision_player(models, answering(body))).usage == Usage(900, 3, 7)


@pytest.mark.parametrize(
    ("usage", "expected"),
    [
        ({"prompt_tokens": 2968, "total_tokens": 2968}, Usage(2968, 0, None)),
        ({"prompt_tokens": 900, "total_tokens": 905}, Usage(900, 5, None)),
        ({"prompt_tokens": 900}, None),
        ({"prompt_tokens": 900, "total_tokens": 800}, None),
    ],
    ids=["systemone-total-equals-prompt", "total-above-prompt", "no-total", "total-below-prompt"],
)
def test_decision_derives_output_tokens_from_total(models, usage, expected):
    body = {"action": "resign", "usage": usage}
    assert play(decision_player(models, answering(body))).usage == expected


def test_decision_error_body_is_a_transport_error(models):
    with pytest.raises(TransportError, match="too many options"):
        play(decision_player(models, answering({"error": "too many options"})))


def test_decision_non_json_is_a_format_error(models):
    response = play(decision_player(models, lambda request: httpx.Response(200, text="oops")))
    assert response.answer is None and response.raw == "oops"


@pytest.mark.parametrize("status", [500, 503, 400])
def test_decision_http_errors_are_transport_errors(models, status):
    handler = lambda request: httpx.Response(status, text="too many options")  # noqa: E731
    with pytest.raises(TransportError, match=f"HTTP {status}: too many options"):
        play(decision_player(models, handler))


def test_decision_connection_error_is_a_transport_error(models):
    def handler(request):
        raise httpx.ConnectError("refused")

    with pytest.raises(TransportError, match="ConnectError"):
        play(decision_player(models, handler))


# --- decision player: moves past max_options asked per piece ---

QUEEN = {f"d1{square}": f"Q{square}" for square in ("d2", "d3", "d4", "d5", "d6", "d7", "d8")}
KNIGHT = {"g1f3": "Nf3", "g1h3": "Nh3"}
KING = {"e1f1": "Kf1"}
GROUPS = {"queen_d1": QUEEN, "knight_g1": KNIGHT, "king_e1": KING}
GROUPED = TurnRequest(PROMPT, {**QUEEN, **KNIGHT, **KING}, move_groups=GROUPS)


def scripted(body, sent):
    """Answers with `body` and records the questions asked."""

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["questions"])
        return httpx.Response(200, json=body)

    return handler


def test_decision_asks_the_piece_and_each_pieces_moves_in_one_query(models):
    sent = []
    body = {
        "action": "move",
        "offer_draw": "yes",
        "piece": "knight_g1",
        "move_knight_g1": "g1f3",
        "move_queen_d1": "d1d8",
    }
    response = play(decision_player(models, scripted(body, sent), max_options=8), GROUPED)
    # The chosen piece's move is played; the other piece's answer is ignored.
    assert response.answer == TurnAnswer(action="move", move="g1f3", offer_draw=True)

    (questions,) = sent
    assert set(questions) == {"action", "offer_draw", "piece", "move_queen_d1", "move_knight_g1"}
    assert questions["piece"]["criteria"] == {
        "queen_d1": "Qd2, Qd3, Qd4, Qd5, Qd6, Qd7, Qd8",
        "knight_g1": "Nf3, Nh3",
        "king_e1": "Kf1",
    }
    assert questions["move_queen_d1"]["criteria"] == QUEEN
    assert questions["move_knight_g1"]["criteria"] == KNIGHT
    assert questions["piece"]["instructions"] == "PIECE?"
    assert questions["move_knight_g1"]["instructions"] == "MOVE?"
    assert "other" not in json.dumps(questions)


def test_decision_piece_with_a_single_move_plays_it_without_a_move_question(models):
    sent = []
    body = {"action": "move", "offer_draw": "no", "piece": "king_e1"}
    response = play(decision_player(models, scripted(body, sent), max_options=8), GROUPED)
    assert response.answer == TurnAnswer(action="move", move="e1f1")
    assert "move_king_e1" not in sent[0]


def test_decision_splits_a_piece_with_more_moves_than_max_options(models):
    sent = []
    body = {"action": "move", "offer_draw": "no", "piece": "queen_d1_2", "move_queen_d1_2": "d1d7"}
    response = play(decision_player(models, scripted(body, sent), max_options=4), GROUPED)
    assert response.answer == TurnAnswer(action="move", move="d1d7")
    questions = sent[0]
    pieces = ["queen_d1_1", "queen_d1_2", "knight_g1", "king_e1"]
    assert list(questions["piece"]["criteria"]) == pieces
    assert list(questions["move_queen_d1_1"]["criteria"]) == ["d1d2", "d1d3", "d1d4", "d1d5"]
    assert list(questions["move_queen_d1_2"]["criteria"]) == ["d1d6", "d1d7", "d1d8"]
    assert "move_queen_d1" not in questions


def test_decision_moves_that_fit_are_one_move_question_without_a_piece_question(models, caplog):
    sent = []
    body = {"action": "move", "offer_draw": "no", "move": "e1f1"}
    with caplog.at_level(logging.WARNING):
        response = play(decision_player(models, scripted(body, sent), max_options=10), GROUPED)
    assert response.answer == TurnAnswer(action="move", move="e1f1")
    assert set(sent[0]) == {"action", "offer_draw", "move"}
    assert sent[0]["move"]["criteria"] == GROUPED.legal_moves
    assert not caplog.records


def test_decision_ungrouped_moves_past_max_options_are_split_into_groups(models):
    sent = []
    request = TurnRequest(PROMPT, GROUPED.legal_moves)
    body = {"action": "move", "offer_draw": "no", "piece": "all_2", "move_all_2": "g1h3"}
    response = play(decision_player(models, scripted(body, sent), max_options=8), request)
    assert response.answer == TurnAnswer(action="move", move="g1h3")
    assert list(sent[0]["piece"]["criteria"]) == ["all_1", "all_2"]
    assert len(sent[0]["move_all_1"]["criteria"]) == len(sent[0]["move_all_2"]["criteria"]) == 5


def test_decision_splitting_logs_a_warning(models, caplog):
    body = {"action": "resign"}
    with caplog.at_level(logging.WARNING, logger="ollmpiada.players.decision"):
        play(decision_player(models, scripted(body, []), max_options=4), GROUPED)
    (record,) = caplog.records
    assert record.levelno == logging.WARNING
    assert record.getMessage() == (
        "basal-mini: 10 legal moves exceed max_options 4; asking for the piece first in 4 groups;"
        " pieces split further: 1"
    )


def test_decision_resign_needs_no_piece_or_move_answer(models):
    sent = []
    player = decision_player(models, scripted({"action": "resign"}, sent), max_options=8)
    assert play(player, GROUPED).answer == TurnAnswer(action="resign")
    assert len(sent) == 1


def test_decision_move_only_turn_asks_the_piece_without_action_or_draw_offer(models):
    sent = []
    body = {"piece": "knight_g1", "move_knight_g1": "g1h3"}
    request = dataclasses.replace(GROUPED, move_only=True)
    response = play(decision_player(models, scripted(body, sent), max_options=8), request)
    assert response.answer == TurnAnswer(action="move", move="g1h3")
    assert set(sent[0]) == {"piece", "move_queen_d1", "move_knight_g1"}


@pytest.mark.parametrize("move_groups", [None, {"king_e1": KING}], ids=["ungrouped", "grouped"])
@pytest.mark.parametrize("max_options", [None, 26])
def test_decision_single_legal_move_is_played_without_a_move_question(
    models, max_options, move_groups
):
    sent = []
    body = {"action": "move", "offer_draw": "yes"}
    player = decision_player(models, scripted(body, sent), max_options=max_options)
    response = play(player, TurnRequest(PROMPT, KING, move_groups=move_groups))
    assert response.answer == TurnAnswer(action="move", move="e1f1", offer_draw=True)
    assert set(sent[0]) == {"action", "offer_draw"}


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"piece": "knight_g1", "move_knight_g1": "d1d2"}, "invalid answer to 'move_knight_g1'"),
        ({"piece": "knight_g1"}, "invalid answer to 'move_knight_g1': None"),
        ({"piece": "rook_a1", "move_knight_g1": "g1f3"}, "invalid answer to 'piece'"),
        ({"move_knight_g1": "g1f3"}, "invalid answer to 'piece': None"),
    ],
    ids=["move-of-another-piece", "no-move", "unknown-piece", "no-piece"],
)
def test_decision_bad_piece_or_move_answers_are_format_errors(models, body, error):
    body = {"action": "move", "offer_draw": "no", **body}
    response = play(decision_player(models, scripted(body, []), max_options=8), GROUPED)
    assert response.answer is None and error in response.format_error


def test_decision_more_pieces_than_max_options_fails_loudly_without_a_query(models):
    sent = []
    player = decision_player(models, scripted({}, sent), max_options=2)
    with pytest.raises(PermanentError, match="pieces to choose from exceed max_options 2"):
        play(player, GROUPED)
    assert not sent


def test_decision_server_error_on_a_grouped_query_fails_loudly(models):
    handler = lambda request: httpx.Response(500, text="a question has 2 to 26 options")  # noqa: E731
    player = decision_player(models, handler, max_options=8)
    with pytest.raises(TransportError, match="HTTP 500: a question has 2 to 26 options"):
        play(player, GROUPED)


@pytest.mark.parametrize("max_options", [2, 3, 7, 26])
def test_decision_every_question_fits_max_options_and_every_move_is_offered_once(
    models, max_options
):
    rng = random.Random(max_options)
    for _ in range(100):
        sizes = [rng.choice([1, 2, 3, max_options, max_options + 1, 2 * max_options + 3])
                 for _ in range(rng.randint(1, 16))]  # fmt: skip
        groups = {
            f"piece{p}": {f"p{p}m{m}": f"P{p}-{m}" for m in range(size)}
            for p, size in enumerate(sizes)
        }
        legal = {move: label for moves in groups.values() for move, label in moves.items()}
        by_label = {label: move for move, label in legal.items()}
        request = TurnRequest(PROMPT, legal, move_groups=groups)
        sent = []
        handler = scripted({"action": "resign"}, sent)
        player = decision_player(models, handler, max_options=max_options)
        options_needed = sum(math.ceil(size / max_options) for size in sizes)
        if len(legal) > max_options and options_needed > max_options:
            with pytest.raises(PermanentError):
                play(player, request)
            continue
        play(player, request)
        questions = sent[0]
        assert all(2 <= len(q["criteria"]) <= max_options for q in questions.values())
        if len(legal) <= max_options:
            assert "piece" not in questions
            continue
        # Each option's moves: its own move question, or the single move it names.
        offered = [
            list(questions[f"move_{key}"]["criteria"])
            if f"move_{key}" in questions
            else [by_label[description]]
            for key, description in questions["piece"]["criteria"].items()
        ]
        assert [move for moves in offered for move in moves] == list(legal)
        assert len(questions) == 3 + sum(len(moves) > 1 for moves in offered)
        for p, size in enumerate(sizes):
            parts = [len(m) for m in offered if m[0].startswith(f"p{p}m")]
            assert len(parts) == math.ceil(size / max_options)
            assert max(parts) - min(parts) <= 1


# --- scripted fake ---


def test_scripted_player_follows_its_script():
    script = ["e4", TurnAnswer(action="resign"), unreadable(), TimeoutError()]
    player = ScriptedPlayer("fake", script)
    assert play(player).answer == TurnAnswer(action="move", move="e4")
    assert play(player).answer == TurnAnswer(action="resign")
    assert play(player).format_error == "not a TurnAnswer"
    with pytest.raises(TimeoutError):
        play(player)
    with pytest.raises(AssertionError, match="script ended"):
        play(player)
    assert len(player.requests) == 5
