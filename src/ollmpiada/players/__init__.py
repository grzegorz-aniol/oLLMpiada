"""Players by provider API, named `<id>[@effort]` on the command line."""

from typing import cast

from ollmpiada.config import NO_EXTRAS, Effort, Model, RequestExtras, Variant
from ollmpiada.players.base import Player
from ollmpiada.players.decision import DecisionPlayer
from ollmpiada.players.llm import create_llm_player

# What the players send themselves; an extra would silently replace it.
_DECISION_BODY = {"model", "state", "questions"}
_DECISION_QUESTION = {"type", "instructions", "criteria"}
_LLM_BODY = {
    "model",
    "messages",
    "system",
    "stream",
    "tools",
    "tool_choice",
    "parallel_tool_calls",
    "response_format",
    "output_config",
    "max_tokens",
    "max_completion_tokens",
    "reasoning_effort",
    "reasoning_budget_tokens",
    "thinking",
}


class PlayerError(ValueError):
    """A player name that cannot be used in a competition."""


def resolve_player(name: str, models: dict[str, Model]) -> tuple[Model, Effort | None]:
    """Find the model and effort a `<id>[@effort]` name refers to.

    Raises:
        PlayerError: Unknown or unavailable model, or an effort the model does not list.
    """
    model_id, _, effort = name.partition("@")
    model = models.get(model_id)
    if model is None:
        raise PlayerError(f"unknown model {model_id!r}; known: {', '.join(models)}")
    if not model.available:
        raise PlayerError(
            f"model {model_id!r} is unavailable: set {model.provider.token_env} in the environment"
        )
    if not effort:
        return model, None
    if effort not in model.spec.reasoning_efforts:
        listed = ", ".join(model.spec.reasoning_efforts) or "no efforts"
        raise PlayerError(f"model {model_id!r} does not accept effort {effort!r} ({listed} listed)")
    return model, cast(Effort, effort)


def check_variant(model: Model, variant: Variant) -> None:
    """Check that the variant can apply to the model: its API has a place for the extra request
    fields, the player sends none of them itself, and server arguments have a server to go to.

    Raises:
        PlayerError: A part is refused; the message names it.
    """
    extras = variant.request
    if variant.server_args and not model.provider.start:
        raise PlayerError(f"provider {model.provider.name!r} has no start; it takes no server_args")
    decision = model.provider.api == "systemone"
    if extras.question and not decision:
        raise PlayerError(f"model {model.id!r} is not a systemone model; it takes no question")
    taken = extras.body.keys() & (_DECISION_BODY if decision else _LLM_BODY)
    taken |= extras.question.keys() & _DECISION_QUESTION
    if taken:
        raise PlayerError(f"ollmpiada sets {', '.join(sorted(taken))} of {model.id!r} itself")


def create_player(
    name: str,
    models: dict[str, Model],
    *,
    timeout_s: float,
    extras: RequestExtras = NO_EXTRAS,
) -> Player:
    """Build the player a `<id>[@effort]` name refers to.

    `timeout_s` is the default per-call timeout; the model's provider `timeout_s`
    replaces it. `extras` are added to every request the player sends.

    Raises:
        PlayerError: See `resolve_player` and `check_variant`.
    """
    model, effort = resolve_player(name, models)
    check_variant(model, Variant(request=extras))
    timeout_s = model.provider.timeout_s or timeout_s
    if model.provider.api == "systemone":
        return DecisionPlayer(name, model, timeout_s=timeout_s, extras=extras)
    return create_llm_player(name, model, effort=effort, timeout_s=timeout_s, extras=extras)
