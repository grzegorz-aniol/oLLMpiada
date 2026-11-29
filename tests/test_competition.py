import asyncio
import dataclasses
import json
import threading

import pytest
from chess.engine import Cp, Mate

from ollmpiada.competition import (
    Competition,
    CompetitionFinished,
    CompetitionProgress,
    CompetitionSetupError,
    GameSummary,
    load_state,
    prompt_version,
)
from ollmpiada.game_master import (
    AnswerReceived,
    GameFinished,
    GameResult,
    GameStarted,
    MoveMade,
    Proposal,
    TurnBasedMaster,
)
from ollmpiada.games.base import AdjudicationError, Judgement, Outcome, Side
from ollmpiada.games.chess_game import ChessGame
from ollmpiada.players.base import TransportError, TurnAnswer, TurnResponse, Usage
from ollmpiada.players.llm import MoveAnswer, answer_type
from tests.fakes import WARM_UP, Judged, MovesOnly, ScriptedPlayer, SeededStart

RESIGN = TurnAnswer(action="resign")
ACCEPT = TurnAnswer(action="accept_draw")


def compete(a_script, b_script, tmp_path, **kwargs):
    """Run a competition of scripted players, each answering the warm-up call first."""
    a = ScriptedPlayer("model-a@high", [WARM_UP, *a_script])
    b = ScriptedPlayer("model-b", [WARM_UP, *b_script])
    return run((a, b), tmp_path, **kwargs)


def run(players, tmp_path, *, games=2, on_event=None, game=None, max_turns=20):
    events = []
    competition = None

    def publish(event):
        events.append(event)
        if on_event:
            on_event(competition, event)

    competition = Competition(
        TurnBasedMaster(game or ChessGame()),
        players,
        games=games,
        max_turns=max_turns,
        runs_dir=tmp_path / ".local" / "runs",
        publish=publish,
        backoff_s=(0, 0),
    )
    state = asyncio.run(competition.run())
    return state, competition, events


def read_json(path):
    return json.loads(path.read_text())


def test_sides_alternate_and_statistics_add_up(tmp_path):
    # Game 1: a is White and gets mated; game 2: b is White, a resigns at once.
    state, _, _ = compete(["f3", "g4", RESIGN], ["e5", "Qh4#", "e4"], tmp_path)

    assert state.status == "finished"
    assert [r.players for r in state.results] == [
        ("model-a@high", "model-b"),
        ("model-b", "model-a@high"),
    ]
    assert [(r.result, r.winner, r.reason, r.moves) for r in state.results] == [
        ("0-1", "model-b", "checkmate", 4),
        ("1-0", "model-b", "resignation", 1),
    ]
    a, b = state.stats["model-a@high"], state.stats["model-b"]
    assert (a.games, a.wins, a.losses, a.draws) == (2, 0, 2, 0)
    assert (b.games, b.wins, b.losses, b.draws) == (2, 2, 0, 0)
    assert (a.moves, a.calls, a.thinking_s) == (2, 3, 3.0)
    assert (b.moves, b.calls, b.input_tokens, b.output_tokens) == (3, 3, 300, 30)
    assert a.tokens_known and a.illegal_attempts == 0


def test_results_are_saved_after_every_game(tmp_path):
    saved = []

    def check_files(competition, event):
        if isinstance(event, GameStarted) and event.number == 2:
            saved.append(read_json(competition.run_dir / "competition.json"))

    state, competition, _ = compete(
        ["f3", "g4", RESIGN], ["e5", "Qh4#", "e4"], tmp_path, on_event=check_files
    )
    run_dir = competition.run_dir
    assert run_dir.parent == tmp_path / ".local" / "runs"
    assert run_dir.name.endswith("_model-a@high_vs_model-b")
    assert len(saved[0]["results"]) == 1 and saved[0]["status"] == "running"

    summary = read_json(run_dir / "competition.json")
    assert summary["status"] == "finished"
    assert summary["game"] == "chess" and summary["games"] == 2 and summary["max_turns"] == 20
    assert summary["prompt_version"] == prompt_version(ChessGame())
    assert summary["stats"]["model-b"]["wins"] == 2
    # Chess has no points, so its files have no points fields.
    assert "points" not in summary["stats"]["model-b"] and "points" not in summary["results"][0]

    pgn = (run_dir / "game-001.pgn").read_text()
    assert '[White "model-a@high"]' in pgn and "Qh4# 0-1" in pgn
    game = read_json(run_dir / "game-001.json")
    assert game["reason"] == "checkmate" and game["side_names"] == ["White", "Black"]
    assert "points" not in game
    first = game["turns"][0]
    assert first["move"] == "f3" and first["attempts"][0]["elapsed_s"] == 1.0
    assert first["attempts"][0]["usage"]["input_tokens"] == 100
    assert (run_dir / "game-002.pgn").exists()
    assert load_state(run_dir) == state


def test_adjudicated_results_are_counted_apart_from_results_on_the_board(tmp_path):
    # One move per side: a wins game 1 as White (+6 pawns) and game 2 as Black (mated
    # White), game 3 is under the threshold; in game 4 b resigns as White on the board.
    # The fourth score judges that resignation.
    game = Judged(Cp(600), Mate(-2), Cp(120), Cp(0))
    state, competition, _ = compete(
        ["e4", "e5", "e4"], ["e5", "e4", "e5", RESIGN], tmp_path, games=4, game=game, max_turns=1
    )
    assert [(r.result, r.reason, r.score) for r in state.results] == [
        ("1-0", "adjudication", "+600 cp"),
        ("0-1", "adjudication", "#-2"),
        ("1/2-1/2", "adjudication", "+120 cp"),
        ("0-1", "resignation", None),
    ]
    buckets = ("wins", "losses", "draws", "adjudicated_wins", "adjudicated_losses",
               "adjudicated_draws")  # fmt: skip
    a, b = state.stats["model-a@high"], state.stats["model-b"]
    assert [getattr(a, k) for k in buckets] == [1, 0, 0, 2, 0, 1]
    assert [getattr(b, k) for k in buckets] == [0, 1, 0, 0, 2, 1]
    assert a.games == b.games == 4

    run_dir = competition.run_dir
    saved = read_json(run_dir / "game-001.json")
    assert (saved["reason"], saved["score"]) == ("adjudication", "+600 cp")
    assert read_json(run_dir / "competition.json")["stats"]["model-b"]["adjudicated_losses"] == 2
    pgn = (run_dir / "game-002.pgn").read_text()
    assert '[Termination "adjudication"]' in pgn
    assert pgn.strip().endswith("1. e4 e5 { Stockfish: #-2 } 0-1")
    assert load_state(run_dir) == state


def test_a_game_without_a_turn_limit_saves_none_and_loads_it_back(tmp_path):
    state, competition, _ = compete(
        ["a", "a", "a"], ["b", "b", "b"], tmp_path, games=1, game=MovesOnly(), max_turns=None
    )
    assert state.status == "finished" and state.results[0].reason == "count"
    assert read_json(competition.run_dir / "competition.json")["max_turns"] is None
    assert load_state(competition.run_dir).max_turns is None


def test_illegal_attempts_and_illegal_answer_losses_are_counted(tmp_path):
    state, _, _ = compete(["e5", "Ke2", "Qh5"], [], tmp_path, games=1)
    a = state.stats["model-a@high"]
    assert state.results[0].reason == "illegal answers"
    assert (a.losses, a.illegal_attempts, a.calls, a.moves) == (1, 3, 3, 0)
    assert a.thinking_s == 3.0


def test_unknown_usage_is_not_shown_as_zero(tmp_path):
    no_usage = TurnResponse('{"action":"resign"}', RESIGN, 2.0, None)
    state, _, _ = compete([no_usage], [], tmp_path, games=1)
    a = state.stats["model-a@high"]
    assert not a.tokens_known and a.calls_without_usage == 1


@pytest.mark.opening
def test_forced_opening_move_counts_as_a_move_without_a_call_and_is_saved(tmp_path):
    # 1. e4 f6 2. Qh5+ g6: the game master plays Black's only legal move, g6.
    state, competition, _ = compete(
        ["e4", "Qh5+"], ["f6"], tmp_path, games=1, game=Judged(Cp(0)), max_turns=2
    )
    b = state.stats["model-b"]
    assert (b.moves, b.calls, b.thinking_s, b.input_tokens) == (2, 1, 1.0, 100)
    assert b.calls_without_usage == 0 and b.tokens_known
    run_dir = competition.run_dir
    forced = read_json(run_dir / "game-001.json")["turns"][3]
    assert (forced["action"], forced["move"], forced["attempts"]) == ("move", "g6", [])
    assert "2. Qh5+ g6" in (run_dir / "game-001.pgn").read_text()
    assert load_state(run_dir) == state


def test_unreported_reasoning_tokens_are_counted_as_unknown(tmp_path):
    answer = TurnResponse('{"action":"resign"}', RESIGN, 2.0, Usage(40, 5, None))
    state, _, _ = compete([answer], [], tmp_path, games=1)
    a = state.stats["model-a@high"]
    assert (a.input_tokens, a.output_tokens, a.reasoning_tokens) == (40, 5, 0)
    assert a.tokens_known and a.calls_without_reasoning == 1


def test_an_existing_run_folder_is_not_reused(tmp_path):
    _, competition, _ = compete([RESIGN], [], tmp_path, games=1)
    with pytest.raises(FileExistsError):
        asyncio.run(competition.run())


def test_players_must_have_different_names(tmp_path):
    same = (ScriptedPlayer("x", []), ScriptedPlayer("x", []))
    with pytest.raises(CompetitionSetupError, match="both players are named 'x'"):
        Competition(TurnBasedMaster(ChessGame()), same, games=1, max_turns=1, runs_dir=tmp_path)


def test_transport_failure_aborts_the_competition(tmp_path):
    error = TransportError("refused")
    state, competition, events = compete(["e4", "Nf3"], ["e5", error, error, error], tmp_path)
    assert state.status == "aborted" and state.error == "model-b: refused"
    assert [r.result for r in state.results] == ["aborted"]
    assert state.stats["model-a@high"].games == 0
    assert read_json(competition.run_dir / "competition.json")["status"] == "aborted"
    assert (competition.run_dir / "game-001.pgn").exists()
    assert isinstance(events[-1], CompetitionFinished)


def test_each_player_is_warmed_up_once_before_the_first_game(tmp_path):
    a = ScriptedPlayer("model-a", [WARM_UP, RESIGN, RESIGN])
    b = ScriptedPlayer("model-b", [WARM_UP, "e4"])
    seen = []

    def record(competition, event):
        status = competition.state.status
        seen.append((type(event).__name__, status, len(a.requests), len(b.requests)))

    state, _, _ = run((a, b), tmp_path, on_event=record)
    assert state.status == "finished"
    assert seen[:3] == [
        ("CompetitionProgress", "warming up", 0, 0),
        ("CompetitionProgress", "running", 1, 1),
        ("GameStarted", "running", 1, 1),
    ]
    assert (len(a.requests), len(b.requests)) == (3, 2)
    warm_up = a.requests[0]
    assert len(warm_up.legal_moves) == 20 and "move 1 of 20" in warm_up.prompt.user


def test_warm_up_retries_a_transport_failure_and_the_competition_proceeds(tmp_path):
    a = ScriptedPlayer("model-a", [TransportError("loading model"), WARM_UP, RESIGN])
    b = ScriptedPlayer("model-b", [WARM_UP])
    state, _, _ = run((a, b), tmp_path, games=1)
    assert state.status == "finished" and state.error is None
    assert state.results[0].reason == "resignation"


def test_a_failed_warm_up_stops_the_competition_before_any_game(tmp_path):
    error = TransportError("connection refused")
    a = ScriptedPlayer("model-a", [WARM_UP, RESIGN])
    b = ScriptedPlayer("model-b", [error, error, error])
    state, competition, events = run((a, b), tmp_path)
    assert state.status == "aborted"
    assert state.error == "warm-up call to model-b failed: connection refused"
    assert state.results == [] and state.stats["model-b"].games == 0
    assert not any(isinstance(e, GameStarted) for e in events)
    assert isinstance(events[-1], CompetitionFinished)
    assert read_json(competition.run_dir / "competition.json")["status"] == "aborted"
    # The second player warms up first, so the first one is never called.
    assert (len(a.requests), len(b.requests)) == (0, 3)


def test_warm_up_is_not_counted_in_statistics_or_events(tmp_path):
    slow = TurnResponse('{"action":"move","move":"e4"}', None, 60.0, Usage(5000, 900, 800))
    a = ScriptedPlayer("model-a", [slow, RESIGN])
    b = ScriptedPlayer("model-b", [slow])
    state, _, events = run((a, b), tmp_path, games=1)
    stats_a, stats_b = state.stats["model-a"], state.stats["model-b"]
    assert (stats_a.calls, stats_a.thinking_s, stats_a.input_tokens) == (1, 1.0, 100)
    assert (stats_a.output_tokens, stats_a.illegal_attempts) == (10, 0)
    assert (stats_b.calls, stats_b.thinking_s, stats_b.input_tokens) == (0, 0.0, 0)
    assert sum(isinstance(e, AnswerReceived) for e in events) == 1


def test_stop_during_warm_up_plays_no_game(tmp_path):
    competition = None

    class StopsWhenCalled(ScriptedPlayer):
        async def play(self, request):
            competition.stop()
            return await super().play(request)

    def keep(c, event):
        nonlocal competition
        competition = c

    players = (ScriptedPlayer("model-a", []), StopsWhenCalled("model-b", [WARM_UP]))
    state, _, events = run(players, tmp_path, on_event=keep)
    assert state.status == "stopped" and state.results == []
    assert not any(isinstance(e, GameStarted) for e in events)


def test_stop_aborts_the_game_in_progress_and_keeps_finished_games(tmp_path):
    def stop_in_game_two(competition, event):
        if isinstance(event, MoveMade) and event.number == 2:
            competition.stop()

    state, competition, events = compete(
        ["f3", "g4", "e5", "Nc6"], ["e5", "Qh4#", "e4", "Nf3"], tmp_path, on_event=stop_in_game_two
    )
    assert state.status == "stopped"
    assert len(state.results) == 1
    assert state.stats["model-b"].games == 1
    assert read_json(competition.run_dir / "competition.json")["status"] == "stopped"
    assert not (competition.run_dir / "game-002.json").exists()


def test_stop_between_games_plays_no_more(tmp_path):
    def stop_after_first(competition, event):
        if isinstance(event, CompetitionProgress) and event.state.results:
            competition.stop()

    state, _, _ = compete(
        ["f3", "g4"], ["e5", "Qh4#"], tmp_path, games=3, on_event=stop_after_first
    )
    assert state.status == "stopped" and len(state.results) == 1


def test_progress_events_carry_the_state(tmp_path):
    _, _, events = compete(["f3", "g4", RESIGN], ["e5", "Qh4#", "e4"], tmp_path)
    progress = [e for e in events if isinstance(e, CompetitionProgress)]
    assert [len(e.state.results) for e in progress] == [2, 2, 2, 2]  # same live object
    assert isinstance(events[0], CompetitionProgress)
    assert isinstance(events[-1], CompetitionFinished)
    assert sum(isinstance(e, MoveMade) for e in events) == 5


@pytest.mark.parametrize(
    ("template", "old", "new"),
    [("system_template", "win", "triumph"), ("user_template", "Before answering", "First")],
)
def test_prompt_version_follows_the_wording_of_both_parts(template, old, new):
    game = ChessGame()
    version = prompt_version(game)
    assert len(version) == 12 and version == prompt_version(ChessGame())
    setattr(game, template, getattr(game, template).replace(old, new))
    assert prompt_version(game) != version


@pytest.mark.opening
@pytest.mark.parametrize("move_only", [True, False], ids=["opening-schema", "full-schema"])
def test_prompt_version_covers_the_answer_schema_of_both_sample_turns(monkeypatch, move_only):
    version = prompt_version(ChessGame())

    class Reworded(MoveAnswer):
        """Another description."""

    def reworded(flag):
        return Reworded if flag == move_only else answer_type(flag)

    monkeypatch.setattr("ollmpiada.competition.answer_type", reworded)
    assert prompt_version(ChessGame()) != version


def test_prompt_version_covers_the_no_offer_wording(monkeypatch):
    version = prompt_version(ChessGame())
    original = ChessGame.prompt

    def reworded(self, ctx):
        prompt = original(self, ctx)
        user = prompt.user.replace("No draw offer is pending.", "No offer.")
        return dataclasses.replace(prompt, user=user)

    monkeypatch.setattr(ChessGame, "prompt", reworded)
    assert prompt_version(ChessGame()) != version


def test_prompt_version_tells_the_system_and_user_parts_apart(monkeypatch):
    original = ChessGame.prompt

    def version_with(extend):
        monkeypatch.setattr(ChessGame, "prompt", lambda self, ctx: extend(original(self, ctx)))
        return prompt_version(ChessGame())

    in_system = version_with(lambda p: dataclasses.replace(p, system=p.system + "Extra.\n"))
    in_user = version_with(lambda p: dataclasses.replace(p, user="Extra.\n" + p.user))
    assert in_system != in_user


def test_prompt_version_covers_the_llm_answer_format(monkeypatch):
    version = prompt_version(ChessGame())
    monkeypatch.setattr("ollmpiada.games.chess_game.ANSWER_FORMAT", "ANSWER IN JSON")
    assert prompt_version(ChessGame()) != version


@pytest.mark.opening
def test_prompt_version_covers_the_move_only_answer_format(monkeypatch):
    version = prompt_version(ChessGame())
    monkeypatch.setattr("ollmpiada.games.chess_game.MOVE_ONLY_ANSWER_FORMAT", "ANSWER WITH A MOVE")
    assert prompt_version(ChessGame()) != version


def test_first_selected_model_plays_first_side_in_odd_games(tmp_path):
    state, _, _ = compete([RESIGN, RESIGN, RESIGN], ["e4"], tmp_path, games=3)
    assert [r.players[0] for r in state.results] == ["model-a@high", "model-b", "model-a@high"]


class StubMaster:
    """A game master that plays nothing: it returns prepared outcomes and records its calls."""

    def __init__(self, *outcomes: Outcome, game: ChessGame | None = None) -> None:
        self.game = game or ChessGame()
        self.outcomes = list(outcomes)
        self.calls: list[tuple] = []

    async def play(self, players, *, number, seed, max_turns, publish, backoff_s):
        names = (players[0].name, players[1].name)
        self.calls.append(("play", number, seed, max_turns, names))
        return GameResult(number, names, self.outcomes.pop(0), state=self.game.new_state(seed))

    def start_request(self, *, max_turns, turn=1):
        raise AssertionError("the runner never builds a turn request itself")

    async def warm_up(self, player, *, max_turns, backoff_s):
        self.calls.append(("warm_up", player.name))


def test_the_runner_depends_only_on_the_game_master_protocol(tmp_path):
    # Empty scripts: any call the runner made to a player directly would fail the test.
    players = (ScriptedPlayer("model-a", []), ScriptedPlayer("model-b", []))
    master = StubMaster(Outcome(Side.FIRST, "checkmate"), Outcome(None, "draw agreed"))
    competition = Competition(
        master, players, games=2, max_turns=7, runs_dir=tmp_path, backoff_s=(0,)
    )
    state = asyncio.run(competition.run())

    assert master.calls == [
        ("warm_up", "model-b"),
        ("warm_up", "model-a"),
        ("play", 1, 0, 7, ("model-a", "model-b")),
        ("play", 2, 0, 7, ("model-b", "model-a")),
    ]
    assert state.status == "finished"
    assert [(r.winner, r.result, r.reason) for r in state.results] == [
        ("model-a", "1-0", "checkmate"),
        (None, "1/2-1/2", "draw agreed"),
    ]
    assert (state.stats["model-a"].wins, state.stats["model-a"].draws) == (1, 1)
    saved = {path.name for path in competition.run_dir.iterdir()}
    assert saved == {
        "competition.json",
        "game-001.json",
        "game-001.pgn",
        "game-002.json",
        "game-002.pgn",
    }


def run_stub(master, tmp_path, *, games, seed):
    players = (ScriptedPlayer("model-a", []), ScriptedPlayer("model-b", []))
    competition = Competition(
        master, players, games=games, max_turns=7, runs_dir=tmp_path, seed=seed, backoff_s=(0,)
    )
    return asyncio.run(competition.run()), competition


def test_each_pair_of_games_shares_a_seed_and_the_next_pair_takes_the_next(tmp_path):
    master = StubMaster(*[Outcome(Side.FIRST, "checkmate")] * 4)
    run_stub(master, tmp_path, games=4, seed=41)
    plays = [call for call in master.calls if call[0] == "play"]
    assert [(number, seed, names) for _, number, seed, _, names in plays] == [
        (1, 41, ("model-a", "model-b")),
        (2, 41, ("model-b", "model-a")),
        (3, 42, ("model-a", "model-b")),
        (4, 42, ("model-b", "model-a")),
    ]


def test_each_record_names_the_start_its_pair_of_games_shares(tmp_path):
    master = StubMaster(*[Outcome(Side.FIRST, "count")] * 4, game=MovesOnly())
    _, competition = run_stub(master, tmp_path, games=4, seed=41)
    records = [(competition.run_dir / f"game-00{n}.txt").read_text() for n in range(1, 5)]
    assert records == ["start 1: ", "start 1: ", "start 2: ", "start 2: "]


def test_the_seed_is_saved_and_loaded(tmp_path):
    master = StubMaster(Outcome(None, "draw agreed"))
    state, competition = run_stub(master, tmp_path, games=1, seed=7)
    path = competition.run_dir / "competition.json"
    assert read_json(path)["seed"] == 7
    assert load_state(competition.run_dir) == state and state.seed == 7

    without_seed = read_json(path)
    del without_seed["seed"]
    path.write_text(json.dumps(without_seed))
    assert load_state(competition.run_dir).seed is None


@pytest.mark.parametrize(
    ("seed", "order"),
    [(0, ["model-b", "model-a"]), (1, ["model-a", "model-b"])],
    ids=["first-side-moves-first", "second-side-moves-first"],
)
def test_the_player_who_moves_first_in_game_one_warms_up_last(tmp_path, seed, order):
    # SeededStart gives the first move to the second side (Black) for an odd seed.
    master = StubMaster(Outcome(None, "draw agreed"), game=SeededStart())
    run_stub(master, tmp_path, games=1, seed=seed)
    assert [call[1] for call in master.calls if call[0] == "warm_up"] == order


def test_points_are_summed_per_player_over_its_side_across_swapped_games(tmp_path):
    # A duplicate pair: model-a's side takes 9 of 13 in game 1 and model-b's side 7 in game 2,
    # so model-a scores 9 + (13 - 7) and model-b (13 - 9) + 7.
    master = StubMaster(
        Outcome(Side.FIRST, "made", points=(9, 4)), Outcome(Side.SECOND, "down", points=(7, 6))
    )
    state, competition = run_stub(master, tmp_path, games=2, seed=0)

    assert [r.result for r in state.results] == ["9-4", "7-6"]
    assert (state.stats["model-a"].points, state.stats["model-b"].points) == (15, 11)
    assert (state.stats["model-a"].wins, state.stats["model-a"].losses) == (2, 0)
    saved = read_json(competition.run_dir / "competition.json")
    assert saved["stats"]["model-a"]["points"] == 15 and saved["results"][1]["points"] == [7, 6]
    assert read_json(competition.run_dir / "game-002.json")["points"] == [7, 6]
    assert load_state(competition.run_dir) == state


# --- draw offers and resignations ---

PROPOSAL_STATS = (
    "draw_offers",
    "draw_offers_accepted",
    "draw_offers_declined",
    "draw_offers_unanswered",
    "draw_offers_justified",
    "draw_offers_unjustified",
    "opponent_draw_offers_accepted",
    "opponent_draw_offers_accepted_justified",
    "opponent_draw_offers_accepted_unjustified",
    "opponent_draw_offers_declined",
    "resignations",
    "resignations_justified",
    "resignations_premature",
    "resignations_unjustified",
)


def offer(move):
    return TurnAnswer(action="move", move=move, offer_draw=True)


def proposal_stats(stats):
    """The proposal counters that are not 0."""
    return {name: getattr(stats, name) for name in PROPOSAL_STATS if getattr(stats, name)}


def test_proposals_are_counted_for_both_players_over_every_counted_game(tmp_path):
    # a plays White in games 1, 3 and 5 and Black in games 2, 4 and 6.
    a_script = [
        *(offer("e4"), offer("Nf3")),  # 1: b declines, then accepts a's second offer.
        ACCEPT,  # 2: b's offer, which a clear lead makes unjustified.
        RESIGN,  # 3: level.
        RESIGN,  # 4: 2 pawns behind.
        *("e4", RESIGN),  # 5: lost, with b's counter-offer pending.
        "e5",  # 6: declines b's offer; b resigns.
    ]
    b_script = ["e5", ACCEPT, offer("e4"), "e4", offer("e5"), offer("e4"), RESIGN]
    game = Judged(
        *(Cp(0), Cp(-250), Cp(-250)),  # 1: both offers, then b as the one who accepted
        *(Cp(250), Cp(250)),  # 2: the offer, then a as the one who accepted
        Cp(0),
        Cp(200),
        *(Cp(-300), Mate(-4)),  # 5: the offer, then the resignation
        *(Cp(100), Cp(-900)),  # 6: the same
    )
    state, competition, _ = compete(a_script, b_script, tmp_path, games=6, game=game)

    assert [r.reason for r in state.results] == ["draw agreed"] * 2 + ["resignation"] * 4
    a, b = state.stats["model-a@high"], state.stats["model-b"]
    assert proposal_stats(a) == {
        "draw_offers": 2,
        "draw_offers_accepted": 1,
        "draw_offers_declined": 1,
        "draw_offers_justified": 2,
        "opponent_draw_offers_accepted": 1,
        "opponent_draw_offers_accepted_justified": 1,
        "opponent_draw_offers_declined": 1,
        "resignations": 3,
        "resignations_justified": 1,
        "resignations_premature": 1,
        "resignations_unjustified": 1,
    }
    assert proposal_stats(b) == {
        "draw_offers": 3,
        "draw_offers_accepted": 1,
        "draw_offers_declined": 1,
        "draw_offers_unanswered": 1,
        "draw_offers_justified": 1,
        "draw_offers_unjustified": 2,
        "opponent_draw_offers_accepted": 1,
        "opponent_draw_offers_accepted_unjustified": 1,
        "opponent_draw_offers_declined": 1,
        "resignations": 1,
        "resignations_justified": 1,
    }
    saved = read_json(competition.run_dir / "competition.json")["stats"]["model-a@high"]
    assert {name: saved[name] for name in PROPOSAL_STATS} == {
        name: getattr(a, name) for name in PROPOSAL_STATS
    }
    assert load_state(competition.run_dir) == state


def test_an_unjudged_proposal_counts_in_no_verdict(tmp_path):
    game = Judged(AdjudicationError("engine died"), AdjudicationError("engine died"))
    state, _, _ = compete([offer("e4"), RESIGN], [ACCEPT, "e4"], tmp_path, game=game)
    assert state.status == "finished"
    assert proposal_stats(state.stats["model-a@high"]) == {
        "draw_offers": 1,
        "draw_offers_accepted": 1,
        "resignations": 1,
    }


def test_proposals_are_saved_in_both_files_and_read_back(tmp_path):
    game = Judged(Cp(-12), Cp(-240), Cp(-240), Cp(30))
    state, competition, _ = compete(
        [offer("e4"), ACCEPT, RESIGN], [offer("e5")], tmp_path, games=1, game=game
    )
    run_dir = competition.run_dir
    proposals = read_json(run_dir / "game-001.json")["proposals"]
    assert proposals == [
        {
            "kind": "draw",
            "side": "first",
            "player": "model-a@high",
            "turn": 1,
            "response": "declined",
            "responder": "model-b",
            "judgement": {"verdict": "justified", "score": "-12 cp"},
            "responder_judgement": None,
        },
        {
            "kind": "draw",
            "side": "second",
            "player": "model-b",
            "turn": 2,
            "response": "accepted",
            "responder": "model-a@high",
            "judgement": {"verdict": "unjustified", "score": "-240 cp"},
            "responder_judgement": {"verdict": "justified", "score": "-240 cp"},
        },
    ]
    assert read_json(run_dir / "competition.json")["results"][0]["proposals"] == proposals
    assert load_state(run_dir) == state
    loaded = load_state(run_dir).results[0].proposals[1]
    assert loaded.side is Side.SECOND
    assert loaded.responder_judgement == Judgement("justified", "-240 cp")


def test_a_resignation_is_saved_and_read_back(tmp_path):
    state, competition, _ = compete([RESIGN], [], tmp_path, games=1, game=Judged(Mate(-3)))
    assert read_json(competition.run_dir / "game-001.json")["proposals"] == [
        {
            "kind": "resignation",
            "side": "first",
            "player": "model-a@high",
            "turn": 1,
            "response": None,
            "responder": None,
            "judgement": {"verdict": "justified", "score": "#-3"},
            "responder_judgement": None,
        }
    ]
    assert load_state(competition.run_dir) == state


def test_an_aborted_game_lists_its_proposals_but_does_not_count_them(tmp_path):
    error = TransportError("refused")
    state, competition, _ = compete([offer("e4")], [error, error, error], tmp_path)
    assert state.results == [
        GameSummary(
            1,
            ("model-a@high", "model-b"),
            None,
            "aborted",
            "model-b: refused",
            1,
            proposals=(
                Proposal(
                    "draw",
                    Side.FIRST,
                    "model-a@high",
                    1,
                    "unanswered",
                    judgement=Judgement("justified", "0 cp"),
                ),
            ),
        )
    ]
    assert all(proposal_stats(stats) == {} for stats in state.stats.values())
    assert read_json(competition.run_dir / "game-001.json")["proposals"][0]["turn"] == 1
    assert load_state(competition.run_dir) == state


def test_a_game_without_proposals_saves_an_empty_list(tmp_path):
    _, competition, _ = compete(["f3", "g4"], ["e5", "Qh4#"], tmp_path, games=1)
    assert read_json(competition.run_dir / "game-001.json")["proposals"] == []
    assert load_state(competition.run_dir).results[0].proposals == ()


def test_a_file_without_proposals_loads_them_as_unknown(tmp_path):
    _, competition, _ = compete([RESIGN], [], tmp_path, games=1)
    path = competition.run_dir / "competition.json"
    old = read_json(path)
    del old["results"][0]["proposals"]
    for stats in old["stats"].values():
        for name in PROPOSAL_STATS:
            del stats[name]
    path.write_text(json.dumps(old))

    state = load_state(competition.run_dir)
    assert state.results[0].proposals is None and state.results[0].reason == "resignation"
    assert proposal_stats(state.stats["model-a@high"]) == {}


class StopsWhileThinking(ChessGame):
    """Chess whose engine, on evaluation `at`, has the competition stopped (or `cancel` called,
    when a test sets it) and then thinks on until `released`, so a test sees that nothing waits
    for it."""

    cancel = None

    def __init__(self, at: int) -> None:
        super().__init__()
        self.at = at
        self.evaluations = 0
        self.released = threading.Event()

    def on_event(self, competition, event):
        if isinstance(event, GameStarted):
            loop = asyncio.get_running_loop()
            self.stop = lambda: loop.call_soon_threadsafe(self.cancel or competition.stop)
        if isinstance(event, GameFinished | CompetitionFinished):
            self.released.set()

    def evaluate(self, state):
        self.evaluations += 1
        if self.evaluations == self.at:
            self.stop()
            assert self.released.wait(10), "the engine was waited for"
        return Cp(0)


@pytest.mark.parametrize("games", [1, 3], ids=["last-game", "more-games-to-play"])
@pytest.mark.parametrize("judged", [0, 1, 2])
def test_stopping_while_judging_keeps_the_decided_game(tmp_path, caplog, judged, games):
    game = StopsWhileThinking(at=judged + 1)
    state, competition, events = compete(
        [offer("e4"), RESIGN], [offer("e5")], tmp_path, games=games, game=game,
        on_event=game.on_event,
    )  # fmt: skip
    assert state.status == "stopped" and state.error is None
    assert [(r.result, r.reason) for r in state.results] == [("0-1", "resignation")]
    proposals = state.results[0].proposals
    assert [p.kind for p in proposals] == ["draw", "draw", "resignation"]
    assert [p.response for p in proposals] == ["declined", "unanswered", None]
    assert [p.judgement is not None for p in proposals] == [i < judged for i in range(3)]
    assert (state.stats["model-a@high"].losses, state.stats["model-b"].wins) == (1, 1)
    assert state.stats["model-a@high"].resignations == 1
    assert (competition.run_dir / "game-001.pgn").exists()
    assert len(read_json(competition.run_dir / "game-001.json")["proposals"]) == 3
    assert load_state(competition.run_dir) == state
    assert len([e for e in events if isinstance(e, GameFinished)]) == 1
    assert len(caplog.records) == 1 and "game 1" in caplog.records[0].message


def test_stopping_while_adjudicating_discards_the_game(tmp_path):
    game = StopsWhileThinking(at=1)
    state, competition, events = compete(
        [offer("e4")], ["e5"], tmp_path, game=game, max_turns=1, on_event=game.on_event
    )
    assert state.status == "stopped" and state.results == []
    assert not (competition.run_dir / "game-001.json").exists()
    assert not any(isinstance(e, GameFinished) for e in events)
    assert game.evaluations == 1


def test_stopping_while_judging_an_aborted_game_stops_the_competition(tmp_path):
    error = TransportError("refused")
    game = StopsWhileThinking(at=1)
    state, competition, _ = compete(
        [offer("e4")], [error] * 3, tmp_path, game=game, on_event=game.on_event
    )
    assert (state.status, state.error) == ("stopped", "model-b: refused")
    unjudged = Proposal("draw", Side.FIRST, "model-a@high", 1, "unanswered")
    assert [(r.result, r.proposals) for r in state.results] == [("aborted", (unjudged,))]
    assert [stats.games for stats in state.stats.values()] == [0, 0]
    assert read_json(competition.run_dir / "game-001.json")["result"] == "aborted"
    assert load_state(competition.run_dir) == state


def test_cancelling_the_run_while_judging_keeps_the_game_and_plays_no_more(tmp_path):
    game = StopsWhileThinking(at=1)
    events = []

    def publish(event):
        events.append(event)
        game.on_event(competition, event)

    players = (
        ScriptedPlayer("model-a", [WARM_UP, RESIGN]),
        ScriptedPlayer("model-b", [WARM_UP, "e4"]),
    )
    competition = Competition(
        TurnBasedMaster(game), players, games=2, max_turns=20, runs_dir=tmp_path, publish=publish
    )

    async def cancelled_run():
        run = asyncio.create_task(competition.run())
        game.cancel = run.cancel
        with pytest.raises(asyncio.CancelledError):
            await run

    asyncio.run(cancelled_run())
    assert [(r.number, r.reason) for r in competition.state.results] == [(1, "resignation")]
    assert len(read_json(competition.run_dir / "competition.json")["results"]) == 1
    assert (competition.run_dir / "game-001.json").exists()
    assert [e.number for e in events if isinstance(e, GameStarted)] == [1]
