"""The referee: the `GameMaster` interface and `TurnBasedMaster`, which plays one game of a
turn-based `Game` between two players and publishes what happens."""

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Literal, Protocol

from ollmpiada.games.base import (
    SAMPLE_SEED,
    AdjudicationError,
    Game,
    IllegalMove,
    Judgement,
    Outcome,
    PromptContext,
    ProposalKind,
    Rejection,
    Side,
)
from ollmpiada.players.base import (
    PermanentError,
    Player,
    TransportError,
    TurnAnswer,
    TurnRequest,
    TurnResponse,
    Usage,
)

log = logging.getLogger(__name__)

ATTEMPTS_PER_TURN = 3
TRANSPORT_BACKOFF_S = (2.0, 8.0)
RAW_SHOWN = 300


@dataclass(frozen=True)
class Attempt:
    """One answer to a turn request; `rejection` is None for the answer that was accepted."""

    raw: str
    elapsed_s: float
    usage: Usage | None
    rejection: str | None = None


@dataclass(frozen=True)
class Turn:
    side: Side
    player: str
    action: str
    move: str | None
    attempts: list[Attempt]


@dataclass(frozen=True)
class Proposal:
    """A draw offer or a resignation, from an accepted answer."""

    kind: ProposalKind
    side: Side
    player: str
    turn: int
    """The place of the turn that made it in the game's `turns`, from 1."""
    response: Literal["accepted", "declined", "unanswered"] | None = None
    """What became of a draw offer; None for a resignation."""
    responder: str | None = None
    """The player who accepted or declined a draw offer."""
    judgement: Judgement | None = None
    """Whether the proposal was justified for the side that made it; None when the game does
    not judge it or could not."""
    responder_judgement: Judgement | None = None
    """The same for the side that accepted a draw offer; None for any other proposal."""


@dataclass
class GameResult:
    number: int
    players: tuple[str, str]
    """Player names in side order."""
    outcome: Outcome | None = None
    """None when the game was aborted."""
    error: str | None = None
    turns: list[Turn] = field(default_factory=list)
    state: object = None
    proposals: list[Proposal] = field(default_factory=list)


@dataclass(frozen=True)
class GameStarted:
    number: int
    players: tuple[str, str]
    state: object


@dataclass(frozen=True)
class AnswerReceived:
    """Every answered turn request, published before the answer is validated."""

    number: int
    side: Side
    player: str
    elapsed_s: float
    usage: Usage | None


@dataclass(frozen=True)
class MoveMade:
    number: int
    side: Side
    player: str
    move: str
    state: object
    draw_offered: bool


@dataclass(frozen=True)
class AnswerRejected:
    number: int
    side: Side
    player: str
    raw: str
    reason: str
    attempt: int


@dataclass(frozen=True)
class GameFinished:
    result: GameResult


Event = GameStarted | AnswerReceived | MoveMade | AnswerRejected | GameFinished


def _ignore(event: Event) -> None:
    pass


class GameMaster(Protocol):
    """The referee of one game family; `Competition` and the CLI reach games only through it."""

    @property
    def game(self) -> Game: ...

    async def play(
        self,
        players: tuple[Player, Player],
        *,
        number: int,
        seed: int,
        max_turns: int | None,
        publish: Callable[[Event], None],
        backoff_s: tuple[float, ...],
    ) -> GameResult:
        """Play one game from the start `seed` gives; `players` are in side order. `max_turns`
        is None for a game without a turn limit."""

    def start_request(
        self,
        *,
        max_turns: int | None,
        turn: int = 1,
        draw_offered: bool = False,
        rejection: str | None = None,
    ) -> TurnRequest:
        """A turn in the start of `SAMPLE_SEED`, for calls made outside a game (the warm-up,
        `ollmpiada probe` and the sample turns of `prompt_version`); `turn` decides which answer
        format it asks for."""

    async def warm_up(
        self, player: Player, *, max_turns: int | None, backoff_s: tuple[float, ...]
    ) -> None:
        """Send the player one opening turn and discard the answer.

        Raises:
            TransportError: The player still failed after the transport retries.
        """


@dataclass(frozen=True)
class TurnBasedMaster[S]:
    """The game master of turn-based games behind the `Game` interface."""

    game: Game[S]

    async def play(
        self,
        players: tuple[Player, Player],
        *,
        max_turns: int | None,
        number: int = 1,
        seed: int = 0,
        publish: Callable[[Event], None] = _ignore,
        backoff_s: tuple[float, ...] = TRANSPORT_BACKOFF_S,
    ) -> GameResult:
        """Play one game from `game.new_state(seed)`; `players` are in side order."""
        names = (players[0].name, players[1].name)
        state = self.game.new_state(seed)
        result = GameResult(number, names, state=state)
        publish(GameStarted(number, names, state))
        positions = await self._play_turns(
            result, state, players, max_turns=max_turns, publish=publish, backoff_s=backoff_s
        )
        await self._judge(result, positions)
        publish(GameFinished(result))
        return result

    async def _play_turns(
        self,
        result: GameResult,
        state: S,
        players: tuple[Player, Player],
        *,
        max_turns: int | None,
        publish: Callable[[Event], None],
        backoff_s: tuple[float, ...],
    ) -> list[S]:
        """Play from `state` to the end of the game, or until it is aborted, filling `result`;
        returns the position each of its proposals is judged on."""
        game, number = self.game, result.number
        positions: list[S] = []
        moves_made = {Side.FIRST: 0, Side.SECOND: 0}
        draw_offer_by: Side | None = None

        while result.outcome is None:
            side = game.side_to_move(state)
            player = players[0 if side is Side.FIRST else 1]
            draw_offered = draw_offer_by is side.opponent
            turn = moves_made[side] + 1
            legal = game.legal_moves(state)
            attempts: list[Attempt] = []
            accepted: tuple[TurnAnswer, str | None] | None = None
            if game.move_only(turn) and len(legal) == 1:
                # A move-only turn with one legal move leaves the player no choice, and a decision
                # model cannot be asked a one-option question; the game master plays it for every
                # player alike, so the turn has no attempts and costs no call.
                accepted = TurnAnswer(action="move"), next(iter(legal))
            rejection = None
            while accepted is None and len(attempts) < ATTEMPTS_PER_TURN:
                ctx = game.context(
                    state,
                    turn=turn,
                    max_turns=max_turns,
                    draw_offered=draw_offered,
                    rejection=rejection,
                )
                request = self._request(state, ctx)
                try:
                    response = await _call(player, request, backoff_s)
                except TransportError as e:
                    if attempts:
                        result.turns.append(Turn(side, player.name, "aborted", None, attempts))
                    result.error = f"{player.name}: {e}"
                    result.state = state
                    return positions
                publish(
                    AnswerReceived(number, side, player.name, response.elapsed_s, response.usage)
                )
                try:
                    accepted = _validate(game, state, response, request)
                    attempts.append(Attempt(response.raw, response.elapsed_s, response.usage))
                except IllegalMove as e:
                    reason = str(e)
                    attempts.append(
                        Attempt(response.raw, response.elapsed_s, response.usage, reason)
                    )
                    rejection = f"you answered {_shorten(response.raw)!r}; {reason}"
                    publish(
                        AnswerRejected(
                            number, side, player.name, response.raw, reason, len(attempts)
                        )
                    )

            if accepted is None:
                result.turns.append(Turn(side, player.name, "illegal", None, attempts))
                result.outcome = game.forfeit(state, side, "illegal answers")
                break
            answer, move_id = accepted
            if answer.action == "resign":
                result.turns.append(Turn(side, player.name, "resign", None, attempts))
                result.outcome = game.forfeit(state, side, "resignation")
                result.proposals.append(
                    Proposal("resignation", side, player.name, len(result.turns))
                )
                positions.append(state)
                break
            if answer.action == "accept_draw":
                result.turns.append(Turn(side, player.name, "accept_draw", None, attempts))
                result.outcome = Outcome(None, "draw agreed")
                result.proposals[-1] = replace(
                    result.proposals[-1], response="accepted", responder=player.name
                )
                break

            assert move_id is not None
            label = legal[move_id]
            state = game.apply(state, move_id)
            moves_made[side] += 1
            draw_offer_by = side if answer.offer_draw else None
            result.turns.append(Turn(side, player.name, "move", label, attempts))
            if draw_offered:
                result.proposals[-1] = replace(
                    result.proposals[-1], response="declined", responder=player.name
                )
            if answer.offer_draw:
                result.proposals.append(
                    Proposal("draw", side, player.name, len(result.turns), "unanswered")
                )
                positions.append(state)
            publish(MoveMade(number, side, player.name, label, state, answer.offer_draw))
            result.outcome = game.outcome(state)
            if (
                result.outcome is None
                and game.turn_limit
                and max_turns is not None
                and min(moves_made.values()) >= max_turns
            ):
                try:
                    # A worker thread keeps live timers and Ctrl+C responsive while the engine
                    # thinks.
                    result.outcome = await asyncio.to_thread(game.adjudicate, state)
                except AdjudicationError as e:
                    result.error = str(e)
                    break

        result.state = state
        return positions

    def start_request(
        self,
        *,
        max_turns: int | None,
        turn: int = 1,
        draw_offered: bool = False,
        rejection: str | None = None,
    ) -> TurnRequest:
        """A turn in the start of `SAMPLE_SEED`, for calls made outside a game (the warm-up,
        `ollmpiada probe` and the sample turns of `prompt_version`); `turn` decides whether it
        is move-only (`Game.move_only`) and so which answer format it asks for."""
        state = self.game.new_state(SAMPLE_SEED)
        ctx = self.game.context(
            state, turn=turn, max_turns=max_turns, draw_offered=draw_offered, rejection=rejection
        )
        return self._request(state, ctx)

    def _request(self, state: S, ctx: PromptContext) -> TurnRequest:
        return TurnRequest(
            self.game.prompt(ctx),
            self.game.legal_moves(state),
            ctx.draw_offered,
            self.game.move_groups(state),
            ctx.move_only,
        )

    async def _judge(self, result: GameResult, positions: list[S]) -> None:
        """Fill in the judgements of a game that is over. The result does not depend on them,
        so a failure or a cancellation leaves the remaining ones out and keeps the game."""
        try:
            for i, position in enumerate(positions):
                # In a worker thread for the same reason as `adjudicate`.
                result.proposals[i] = await asyncio.to_thread(
                    self._judged, result.proposals[i], position
                )
        except AdjudicationError as e:
            log.warning("game %d: not every proposal is judged: %s", result.number, e)
        except asyncio.CancelledError:
            log.warning("game %d: not every proposal is judged: cancelled", result.number)

    def _judged(self, proposal: Proposal, position: S) -> Proposal:
        judge, side = self.game.judge, proposal.side
        return replace(
            proposal,
            judgement=judge(position, side, proposal.kind),
            responder_judgement=(
                judge(position, side.opponent, "draw") if proposal.response == "accepted" else None
            ),
        )

    async def warm_up(
        self, player: Player, *, max_turns: int | None, backoff_s: tuple[float, ...]
    ) -> None:
        """Send the player one opening turn and discard the answer, so a server that loads
        models on demand has the model ready before the first game.

        Raises:
            TransportError: The player still failed after the transport retries.
        """
        await _call(player, self.start_request(max_turns=max_turns), backoff_s)


async def _call(player: Player, request: TurnRequest, backoff_s: tuple[float, ...]) -> TurnResponse:
    """Call the player, retrying transport failures after each backoff delay; a
    `PermanentError` is raised at once."""
    for delay in backoff_s:
        try:
            return await player.play(request)
        except PermanentError:
            raise
        except TransportError as e:
            log.warning("%s: %s; retrying in %.0f s", player.name, e, delay)
            await asyncio.sleep(delay)
    return await player.play(request)


def _validate[S](
    game: Game[S], state: S, response: TurnResponse, request: TurnRequest
) -> tuple[TurnAnswer, str | None]:
    """The accepted answer and its move id.

    Raises:
        IllegalMove: The answer is rejected; the message is the reason.
    """
    answer = response.answer
    if answer is None:
        raise IllegalMove(f"the answer does not match the answer format: {response.format_error}")
    if request.move_only and (answer.action != "move" or answer.offer_draw):
        raise IllegalMove(game.rejection(Rejection.MOVE_ONLY))
    if answer.action == "accept_draw" and not request.draw_offered:
        raise IllegalMove(game.rejection(Rejection.NO_DRAW_OFFER))
    if answer.action != "move":
        return answer, None
    if not answer.move:
        raise IllegalMove(game.rejection(Rejection.NO_MOVE))
    return answer, game.parse_move(state, answer.move)


def _shorten(text: str) -> str:
    return text if len(text) <= RAW_SHOWN else text[:RAW_SHOWN] + "..."
