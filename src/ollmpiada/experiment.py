"""Experiments: a folder with a list of competitions to play and the runs saved inside it."""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from pydantic import Field

from ollmpiada.competition import check_games, default_max_turns
from ollmpiada.config import PLAIN, Model, Strict, Variant
from ollmpiada.players import PlayerError, check_variant, resolve_player
from ollmpiada.registry import MASTERS

EXPERIMENT_FILE = "experiment.json"


class ExperimentError(Exception):
    """An experiment that is missing or whose `experiment.json` is invalid."""


class _CompetitionEntry(Strict):
    players: tuple[str, str]
    runs: Annotated[int, Field(ge=1)] = 1


class _ModelEntry(Variant):
    player: str

    @property
    def variant(self) -> Variant:
        return Variant(request=self.request, server_args=self.server_args)


class _ExperimentFile(Strict):
    game: str
    games: Annotated[int, Field(ge=1)]
    max_turns: Annotated[int, Field(ge=1)] | None = None
    models: dict[str, str | _ModelEntry]
    competitions: Annotated[list[_CompetitionEntry], Field(min_length=1)]


@dataclass(frozen=True)
class Planned:
    """One competition the experiment wants: its players in side order, as `<id>[@effort]`
    names, how many finished runs of it, and the variant per player name (only players that are
    not plain)."""

    players: tuple[str, str]
    runs: int
    variants: dict[str, Variant] = field(default_factory=dict)

    @property
    def saved_variants(self) -> dict[str, dict]:
        """`variants` as `competition.json` keeps them."""
        return {name: variant.as_json() for name, variant in self.variants.items()}

    def models(self, models: dict[str, Model]) -> list[Model]:
        """The players' models in side order, with the variants' server arguments."""
        return [
            self.variants.get(name, PLAIN).apply(resolve_player(name, models)[0])
            for name in self.players
        ]


@dataclass(frozen=True)
class Experiment:
    folder: Path
    """`<experiments root>/<id>`: the folder name is the experiment's short ID."""
    game: str
    games: int
    max_turns: int | None
    """Resolved like `ollmpiada run` does: the default for a game with a turn limit, else None."""
    competitions: tuple[Planned, ...]

    @property
    def runs_dir(self) -> Path:
        return self.folder / "runs"


@dataclass(frozen=True)
class RunFolder:
    path: Path
    status: str


@dataclass(frozen=True)
class Progress:
    """What `runs/` holds of one planned competition: its run folders with the same players
    and settings, oldest first."""

    planned: Planned
    runs: tuple[RunFolder, ...]

    @property
    def finished(self) -> int:
        return sum(run.status == "finished" for run in self.runs)

    @property
    def failed(self) -> int:
        return len(self.runs) - self.finished

    @property
    def done(self) -> bool:
        return self.finished >= self.planned.runs


def load_experiment(folder: Path, models: dict[str, Model]) -> Experiment:
    """Read and validate `<folder>/experiment.json`; models are checked like `ollmpiada run`
    checks them.

    Raises:
        ExperimentError: The file is missing, not JSON, or breaks a rule; the message names it.
    """
    path = folder / EXPERIMENT_FILE
    try:
        data = _ExperimentFile.model_validate(json.loads(path.read_text(encoding="utf-8")))
        return _experiment(folder, data, models)
    # Bad JSON, a failed validation and a broken rule are all ValueErrors.
    except (OSError, ValueError) as e:
        raise ExperimentError(f"{path}: {e}") from e


def _experiment(folder: Path, data: _ExperimentFile, models: dict[str, Model]) -> Experiment:
    """Check the rules the file's shape cannot express and resolve the short names.

    Raises:
        ValueError: A rule is broken; the message says which.
    """
    master = MASTERS.get(data.game)
    if master is None:
        raise ValueError(f"unknown game {data.game!r}; known: {', '.join(MASTERS)}")
    if data.max_turns is not None and not master.game.turn_limit:
        raise ValueError(f"{data.game} has no turn limit; drop max_turns")
    check_games(master.game, data.games)
    entries = {
        short: _ModelEntry(player=entry) if isinstance(entry, str) else entry
        for short, entry in data.models.items()
    }
    for short, entry in entries.items():
        try:
            check_variant(resolve_player(entry.player, models)[0], entry.variant)
        except PlayerError as e:
            raise ValueError(f"model {short!r}: {e}") from e
    planned: list[Planned] = []
    for entry in data.competitions:
        for short in entry.players:
            if short not in data.models:
                raise ValueError(f"unknown short name {short!r}; known: {', '.join(data.models)}")
        pair = [entries[short] for short in entry.players]
        first, second = (model.player for model in pair)
        if first == second:
            raise ValueError(f"pick two different players, not {first} twice")
        if any(p.players == (first, second) for p in planned):
            raise ValueError(f"competition {first} vs {second} is listed twice")
        variants = {e.player: e.variant for e in pair if e.variant != PLAIN}
        competition = Planned((first, second), entry.runs, variants)
        a, b = (model.provider for model in competition.models(models))
        if a.name == b.name and a.start != b.start:
            raise ValueError(
                f"competition {first} vs {second} needs the server of {a.name} with different "
                "server_args at once"
            )
        planned.append(competition)
    return Experiment(
        folder=folder,
        game=data.game,
        games=data.games,
        max_turns=data.max_turns or default_max_turns(master.game),
        competitions=tuple(planned),
    )


def progress(experiment: Experiment) -> list[Progress]:
    """The progress of each planned competition, in file order, read from `runs/`.

    A run folder belongs to a competition when its `competition.json` names the same players
    in the same order, with the same variants, and the experiment's game, games
    and max turns; folders that match none, or have no readable `competition.json`, are ignored.
    """
    runs: dict[tuple[str, str], list[RunFolder]] = {p.players: [] for p in experiment.competitions}
    variants = {p.players: p.saved_variants for p in experiment.competitions}
    # The run saves the game's own name, which need not be its registry key.
    wanted = (MASTERS[experiment.game].game.name, experiment.games, experiment.max_turns)
    folders = sorted(experiment.runs_dir.iterdir()) if experiment.runs_dir.is_dir() else []
    for folder in folders:
        try:
            saved = json.loads((folder / "competition.json").read_text(encoding="utf-8"))
            players = tuple(saved["players"])
            settings = (saved["game"], saved["games"], saved.get("max_turns"))
            if players not in runs or saved.get("variants", {}) != variants[players]:
                continue
            if settings == wanted:
                runs[players].append(RunFolder(folder, str(saved.get("status", ""))))
        # Not UTF-8 or not JSON (ValueError), not an object, or fields of other types.
        except OSError, ValueError, TypeError, KeyError:
            continue
    return [Progress(p, tuple(runs[p.players])) for p in experiment.competitions]
