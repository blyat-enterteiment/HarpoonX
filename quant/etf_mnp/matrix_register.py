"""Deterministic random search without replacement and its SQLite research journal."""

from __future__ import annotations

import random
import sqlite3
import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class Grid:
    windows: tuple[int, ...]
    thresholds_pct: tuple[int, ...]
    seed: int
    validation_trials: int
    minimum_trades: int

    def __post_init__(self) -> None:
        for values, lower, upper in (
            (self.windows, 2, 60),
            (self.thresholds_pct, 1, 100),
        ):
            if not values or any(
                type(v) is not int or not lower <= v <= upper for v in values
            ):
                raise ValueError("Invalid Kaufman parameter range")
            if tuple(sorted(set(values))) != values:
                raise ValueError("Parameters must be ascending and unique")
        if not all(
            type(v) is int
            for v in (self.seed, self.validation_trials, self.minimum_trades)
        ):
            raise ValueError("Seed and search budgets must be integers")
        if not (
            0 <= self.validation_trials <= self.options**2 and self.minimum_trades >= 1
        ):
            raise ValueError("Invalid search budget")

    @property
    def options(self) -> int:
        return 1 + len(self.windows) * len(self.thresholds_pct)

    def setting(self, option: int) -> tuple[int, int]:
        if option == 0:
            return 0, 0
        w, t = divmod(option - 1, len(self.thresholds_pct))
        return self.windows[w], self.thresholds_pct[t]

    def neighbors(self, option: int) -> list[int]:
        n = len(self.thresholds_pct)
        if option == 0:
            return [1 + i * n for i in range(len(self.windows))]
        w, t = divmod(option - 1, n)
        locations = ((w - 1, t), (w + 1, t), (w, t - 1), (w, t + 1))
        cells = [
            1 + x * n + y
            for x, y in locations
            if 0 <= x < len(self.windows) and 0 <= y < n
        ]
        return [0, *cells]


@dataclass(frozen=True)
class Measurement:
    score: float
    growth20: float
    growth40: float
    dd40: float
    trades: int
    eligible: bool


def journal(path: Path) -> sqlite3.Connection:
    db = sqlite3.connect(path, timeout=120.0, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys=ON")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS identity(id INTEGER PRIMARY KEY CHECK(id=1), spec TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS batches(seq INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, size INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS trials(
       context TEXT NOT NULL, horizon INTEGER NOT NULL, cutoff TEXT NOT NULL, phase TEXT NOT NULL,
       idx INTEGER NOT NULL, cell INTEGER NOT NULL, method TEXT NOT NULL, score REAL NOT NULL,
       growth20 REAL NOT NULL, growth40 REAL NOT NULL, dd40 REAL NOT NULL, trades INTEGER NOT NULL,
       eligible INTEGER NOT NULL, batch INTEGER NOT NULL REFERENCES batches(seq),
       PRIMARY KEY(context,idx), UNIQUE(context,cell));
    CREATE TABLE IF NOT EXISTS decisions(
       context TEXT PRIMARY KEY, cell INTEGER, observed INTEGER NOT NULL,
       batch INTEGER NOT NULL REFERENCES batches(seq));
    CREATE TABLE IF NOT EXISTS inherited(id INTEGER PRIMARY KEY CHECK(id=1), fingerprint TEXT NOT NULL);
    """)
    return db


def inherit_training(
    db: sqlite3.Connection, path: Path, grid: Grid, spec: str, seq: int
) -> None:
    """Import every overlapping training result from a compatible, read-only parent journal."""
    if grid.validation_trials:
        raise ValueError("Inheritance is intended for training-only refinement")
    parent = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        parent.row_factory = sqlite3.Row
        parent.execute("BEGIN")
        if parent.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError("Parent journal integrity check failed")
        original = json.loads(parent.execute("SELECT spec FROM identity").fetchone()[0])
        target = json.loads(spec)
        if any(original[k] != target[k] for k in ("start", "through", "panel", "code")):
            raise ValueError("Parent study differs in data, dates or scoring code")
        params = original["grid"]
        old = Grid(
            tuple(params["windows"]),
            tuple(params["thresholds_pct"]),
            params["seed"],
            params["validation_trials"],
            params["minimum_trades"],
        )
        if old.minimum_trades != grid.minimum_trades:
            raise ValueError("Incompatible minimum trade count")
        options = {grid.setting(n): n for n in range(grid.options)}
        if not all(old.setting(n) in options for n in range(old.options)):
            raise ValueError("Refinement must include the full parent parameter space")
        rows = [
            dict(r)
            for r in parent.execute(
                "SELECT * FROM trials WHERE phase='exploracion' ORDER BY horizon,idx"
            )
        ]
        if {r["horizon"] for r in rows} != {15, 20}:
            raise ValueError("Incomplete parent horizon coverage")
        fingerprint = hashlib.sha256(
            json.dumps([original, rows], sort_keys=True).encode()
        ).hexdigest()
    finally:
        parent.close()
    saved = db.execute("SELECT fingerprint FROM inherited").fetchone()
    if saved:
        if saved[0] != fingerprint:
            raise ValueError("The checkpoint already uses another parent snapshot")
        return
    if db.execute("SELECT count(*) FROM trials").fetchone()[0]:
        raise ValueError(
            "A parent must be imported at the start of a new research journal"
        )
    db.execute("INSERT INTO inherited VALUES(1,?)", (fingerprint,))
    for r in rows:
        x, y = divmod(r["cell"], old.options)
        cell = options[old.setting(x)] * grid.options + options[old.setting(y)]
        db.execute(
            "INSERT INTO trials VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                r["context"],
                r["horizon"],
                r["cutoff"],
                "exploracion",
                r["idx"],
                cell,
                "reutilizada",
                r["score"],
                r["growth20"],
                r["growth40"],
                r["dd40"],
                r["trades"],
                r["eligible"],
                seq,
            ),
        )


def priority(row, minimum: int):
    return (row["trades"] >= minimum, row["score"], -row["dd40"], -row["cell"])


def explore(
    db: sqlite3.Connection,
    grid: Grid,
    context: str,
    horizon: int,
    cutoff: str,
    phase: str,
    target: int,
    batch: int,
    measure: Callable[[int], Measurement],
) -> None:
    previous = [
        dict(r)
        for r in db.execute(
            "SELECT * FROM trials WHERE context=? ORDER BY idx", (context,)
        )
    ]
    unused = set(range(grid.options**2)) - {r["cell"] for r in previous}
    anchor = min(
        range(1, grid.options),
        key=lambda x: sum(abs(a - b) for a, b in zip(grid.setting(x), (10, 20))),
    )
    anchors = (0, anchor * grid.options, anchor * grid.options + anchor)
    leader = max(
        previous, key=lambda row: priority(row, grid.minimum_trades), default=None
    )
    for idx in range(len(previous), min(target, grid.options**2)):
        # The context fingerprint contains only prices already available for training.
        rng = random.Random(f"{grid.seed}/{context}/{idx}")
        if idx < len(anchors) and anchors[idx] in unused:
            cell, method = anchors[idx], "ancla"
        else:
            local = []
            method = "uniforme"
            if idx % 3 == 2 and leader is not None:
                x, y = divmod(leader["cell"], grid.options)
                nearby = {i * grid.options + y for i in grid.neighbors(x)}
                nearby.update(x * grid.options + i for i in grid.neighbors(y))
                local = sorted(nearby & unused)
                if local:
                    method = "vecindad"
            cell = rng.choice(local or sorted(unused))
        value = measure(cell)
        db.execute(
            "INSERT INTO trials VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                context,
                horizon,
                cutoff,
                phase,
                idx,
                cell,
                method,
                value.score,
                value.growth20,
                value.growth40,
                value.dd40,
                value.trades,
                int(value.eligible),
                batch,
            ),
        )
        trial = dict(cell=cell, score=value.score, dd40=value.dd40, trades=value.trades)
        if leader is None or priority(trial, grid.minimum_trades) > priority(
            leader, grid.minimum_trades
        ):
            leader = trial
        unused.remove(cell)


def best_eligible(db: sqlite3.Connection, context: str, batch: int):
    row = db.execute(
        """SELECT cell FROM trials WHERE context=? AND batch<=? AND eligible=1
        ORDER BY score DESC,dd40 ASC,cell ASC LIMIT 1""",
        (context, batch),
    ).fetchone()
    return None if row is None else int(row["cell"])
