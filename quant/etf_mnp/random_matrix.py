"""Resumable Kaufman parameter research for TMF/SPXS using the funded Quant Core book."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
from dataclasses import asdict
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import pandas as pd

from .campaign_inputs import ASSETS, inputs
from .matrix_register import (
    Grid,
    Measurement,
    best_eligible,
    explore,
    inherit_training,
    journal,
)
from .noise import GRID, INITIAL, book, efficiency

FEES = (0.002, 0.004)
WARM, FIRST, EMBARGO, STEP = 60, 240, 20, 60
COLS = ["date", "symbol", "open", "close", "split", "dividend"]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def load_data(path: Path, start: str, through: str) -> pd.DataFrame:
    bounds = [date.fromisoformat(v) for v in (start, through)]
    if [d.isoformat() for d in bounds] != [start, through] or bounds[0] > bounds[1]:
        raise ValueError("Expected an ordered YYYY-MM-DD development interval")
    data = (
        pd.read_csv(path, usecols=COLS)[COLS]
        .sort_values(["date", "symbol"])
        .reset_index(drop=True)
    )
    dates = pd.to_datetime(data.date, format="%Y-%m-%d", errors="raise").dt.strftime(
        "%Y-%m-%d"
    )
    if (
        not data.date.equals(dates)
        or data.date.min() < start
        or data.date.max() > through
    ):
        raise ValueError(
            "Panel contains a date outside the authorized development interval"
        )
    if (
        set(data.symbol) != set(ASSETS)
        or data.duplicated(["date", "symbol"]).any()
        or not data.groupby("date").size().eq(len(ASSETS)).all()
    ):
        raise ValueError("Expected one observation per session and ETF")
    if len(data) // len(ASSETS) <= FIRST or not np.isfinite(data[COLS[2:]]).all().all():
        raise ValueError("Insufficient or nonfinite panel")
    if data[["open", "close", "split"]].le(0).any().any() or data.dividend.lt(0).any():
        raise ValueError("Invalid corporate action or price")
    return data


class Market:
    def __init__(self, data: pd.DataFrame, grid: Grid):
        self.data = data
        self.grid = grid
        self.panel = inputs(data, slow_period=30)
        self.days, signals, (_, close, split, _) = self.panel
        self.base = signals["ascendente"]
        self.price = pd.DataFrame(close * np.cumprod(split, axis=0))
        self.filters = [self.base]
        for w in grid.windows:
            er = efficiency(self.price, w)
            for t in grid.thresholds_pct:
                self.filters.append(
                    self.base & er.ge(t / 100).shift(1, fill_value=False).to_numpy()
                )

    def mask(self, cell: int | None) -> np.ndarray:
        if cell is None:
            return np.zeros_like(self.base)
        left, right = divmod(cell, self.grid.options)
        return np.column_stack([self.filters[left][:, 0], self.filters[right][:, 1]])

    def context(self, stop: int, horizon: int, phase: str) -> tuple[str, str]:
        # stop is exclusive. The evaluation block and the embargo are absent from the digest.
        last = self.days[stop - 1].date().isoformat()
        history = self.data[self.data.date <= last].to_csv(index=False).encode()
        return digest(f"{phase}/{horizon}/{last}/".encode() + history), last

    def score(self, cell: int, horizon: int, stop: int) -> Measurement:
        mask = self.mask(cell)
        robust, growth, count = [], [], []
        dd = 0.0
        for fee in FEES:
            curve, trades = book(self.panel, mask, horizon, fee, WARM, stop)
            equity = np.r_[INITIAL, curve]
            change = np.diff(np.log(equity)) * 10000
            avg = float(change.mean())
            robust.append(
                min(
                    avg, float(np.median([b.mean() for b in np.array_split(change, 3)]))
                )
            )
            growth.append(avg)
            count.append(len(trades))
            if fee == FEES[-1]:
                dd = float((1 - equity / np.maximum.accumulate(equity)).max() * 100)
        score = min(robust)
        return Measurement(
            score,
            growth[0],
            growth[1],
            dd,
            min(count),
            min(count) >= self.grid.minimum_trades and score > 0,
        )

    def legacy(self, horizon: int, stop: int) -> np.ndarray:
        scores, allowed = [], []
        for window, threshold in GRID:
            admit = (
                self.base
                & efficiency(self.price, window)
                .ge(threshold)
                .shift(1, fill_value=False)
                .to_numpy()
            )
            allowed.append(admit)
            scores.append(book(self.panel, admit, horizon, FEES[0], WARM, stop)[0][-1])
        mask = self.base.copy()
        mask[:, 0] = allowed[int(np.argmax(scores))][:, 0]
        return mask


def identity(market: Market, start: str, through: str) -> str:
    module = Path(__file__).parent
    files = ("random_matrix.py", "matrix_register.py", "noise.py", "campaign_inputs.py")
    return json.dumps(
        dict(
            grid=asdict(market.grid),
            start=start,
            through=through,
            panel=digest(market.data.to_csv(index=False).encode()),
            code={name: digest((module / name).read_bytes()) for name in files},
        ),
        sort_keys=True,
    )


def advance(
    db: sqlite3.Connection,
    market: Market,
    batch_id: str,
    batch_size: int,
    spec: str,
    inherit: Path | None = None,
) -> int:
    db.execute("BEGIN IMMEDIATE")
    try:
        db.execute("INSERT OR IGNORE INTO identity VALUES(1,?)", (spec,))
        if db.execute("SELECT spec FROM identity").fetchone()[0] != spec:
            raise ValueError(
                "Checkpoint is bound to a different panel, code or configuration"
            )
        existing = db.execute(
            "SELECT seq,size FROM batches WHERE name=?", (batch_id,)
        ).fetchone()
        if existing:
            if existing["size"] != batch_size:
                raise ValueError(
                    "A completed batch cannot be retried with a different size"
                )
            if inherit is not None:
                inherit_training(db, inherit, market.grid, spec, int(existing["seq"]))
            db.commit()
            return int(existing["seq"])
        exhausted = (
            db.execute(
                "SELECT count(*) FROM trials WHERE phase='exploracion'"
            ).fetchone()[0]
            == 2 * market.grid.options**2
        )
        if exhausted:
            last_batch = db.execute("SELECT max(seq) FROM batches").fetchone()[0]
            if inherit is not None:
                inherit_training(db, inherit, market.grid, spec, int(last_batch))
            db.commit()
            return int(last_batch)
        cur = db.execute(
            "INSERT INTO batches(name,size) VALUES(?,?)", (batch_id, batch_size)
        )
        assert cur.lastrowid is not None
        seq = int(cur.lastrowid)
        if inherit is not None:
            inherit_training(db, inherit, market.grid, spec, seq)
        n = len(market.days)
        for horizon in (15, 20):
            for start in range(FIRST, n, STEP) if market.grid.validation_trials else ():
                end = start - EMBARGO
                key, date = market.context(end, horizon, "bloque")
                if db.execute(
                    "SELECT 1 FROM decisions WHERE context=?", (key,)
                ).fetchone():
                    continue
                explore(
                    db,
                    market.grid,
                    key,
                    horizon,
                    date,
                    "bloque",
                    market.grid.validation_trials,
                    seq,
                    lambda cell: market.score(cell, horizon, end),
                )
                chosen = best_eligible(db, key, seq)
                db.execute(
                    "INSERT INTO decisions VALUES(?,?,?,?)",
                    (key, chosen, market.grid.validation_trials, seq),
                )
            stop = n - EMBARGO
            key, date = market.context(stop, horizon, "exploracion")
            old = db.execute(
                "SELECT count(*) FROM trials WHERE context=?", (key,)
            ).fetchone()[0]
            explore(
                db,
                market.grid,
                key,
                horizon,
                date,
                "exploracion",
                old + batch_size,
                seq,
                lambda cell: market.score(cell, horizon, stop),
            )
        db.commit()
        return seq
    except BaseException:
        db.rollback()
        raise


def forward(db: sqlite3.Connection, market: Market, seq: int, out: Path):
    balances, numbers, decisions = [], [], []
    admissions: list[
        tuple[int, str, int, str, pd.Timestamp, pd.Timestamp, str, float]
    ] = []
    n = len(market.days)
    for horizon in (15, 20):
        policies = {
            "aleatoria": np.zeros_like(market.base),
            "regla_anterior": np.zeros_like(market.base),
            "sin_filtro": market.base,
            "efectivo": np.zeros_like(market.base),
        }
        for start in range(FIRST, n, STEP):
            end = min(start + STEP, n)
            key, last = market.context(start - EMBARGO, horizon, "bloque")
            row = db.execute(
                "SELECT cell,observed FROM decisions WHERE context=? AND batch<=?",
                (key, seq),
            ).fetchone()
            if row is None:
                raise RuntimeError("Missing frozen choice for evaluation block")
            cell = row["cell"]
            policies["aleatoria"][start:end] = market.mask(cell)[start:end]
            policies["regla_anterior"][start:end] = market.legacy(
                horizon, start - EMBARGO
            )[start:end]
            coords: tuple[int | None, int | None, int | None, int | None] = (
                None,
                None,
                None,
                None,
            )
            if cell is not None:
                x, y = divmod(cell, market.grid.options)
                coords = (*market.grid.setting(x), *market.grid.setting(y))
            decisions.append(
                (
                    horizon,
                    market.days[start],
                    market.days[end - 1],
                    last,
                    row["observed"],
                    "efectivo" if cell is None else "señal",
                    cell,
                    *coords,
                )
            )
        for name, mask in policies.items():
            for fee in FEES:
                curve, trades = book(market.panel, mask, horizon, fee, FIRST, n)
                wealth = np.r_[INITIAL, curve]
                numbers.append(
                    (
                        horizon,
                        name,
                        round(fee * 10000),
                        len(trades),
                        curve[-1],
                        (curve[-1] / INITIAL - 1) * 100,
                        (1 - wealth / np.maximum.accumulate(wealth)).max() * 100,
                    )
                )
                balances.append(
                    pd.DataFrame(
                        {
                            "fecha": market.days[FIRST:],
                            "dias": horizon,
                            "politica": name,
                            "coste_pb": round(fee * 10000),
                            "saldo": curve,
                        }
                    )
                )
                admissions.extend(
                    (horizon, name, round(fee * 10000), *t) for t in trades
                )
    pd.DataFrame(
        numbers,
        columns=[
            "dias",
            "politica",
            "coste_pb",
            "compras",
            "saldo",
            "retorno_pct",
            "dd_pct",
        ],
    ).to_csv(out / "contraste.csv", index=False)
    pd.concat(balances, ignore_index=True).to_csv(out / "diario.csv", index=False)
    pd.DataFrame(
        admissions,
        columns=[
            "dias",
            "politica",
            "coste_pb",
            "activo",
            "entrada",
            "salida",
            "motivo",
            "pnl",
        ],
    ).to_csv(out / "operaciones.csv", index=False)
    pd.DataFrame(
        decisions,
        columns=[
            "dias",
            "primera_sesion",
            "ultima_sesion",
            "ultimo_dato_entrenamiento",
            "pruebas",
            "decision",
            "celda",
            "tmf_ventana",
            "tmf_umbral_pct",
            "spxs_ventana",
            "spxs_umbral_pct",
        ],
    ).to_csv(out / "decisiones.csv", index=False)


def export(db: sqlite3.Connection, market: Market, seq: int, destination: Path) -> None:
    if destination.is_dir():
        manifest = json.loads((destination / "integridad.json").read_text())
        if not all(
            digest((destination / name).read_bytes()) == value
            for name, value in manifest.items()
        ):
            raise ValueError("Existing batch export failed its checksum")
        return
    with TemporaryDirectory(dir=destination.parent) as temp:
        stage = Path(temp) / "export"
        stage.mkdir()
        trials = pd.read_sql_query(
            "SELECT * FROM trials WHERE batch<=? ORDER BY phase,horizon,cutoff,idx",
            db,
            params=[seq],
        )
        coordinates = [
            (*market.grid.setting(a), *market.grid.setting(b))
            for a, b in (divmod(c, market.grid.options) for c in trials.cell)
        ]
        fields = ["tmf_ventana", "tmf_umbral_pct", "spxs_ventana", "spxs_umbral_pct"]
        trials[fields] = coordinates
        trials.to_csv(stage / "matriz.csv", index=False)
        terminal = trials[trials.phase == "exploracion"]
        ranked = terminal.sort_values(
            ["horizon", "eligible", "score", "dd40", "cell"],
            ascending=[True, False, False, True, True],
        )
        ranked.to_csv(stage / "clasificacion.csv", index=False)
        opts = market.grid.options
        progress = {}
        for h, rows in ranked.groupby("horizon"):
            qualified = rows[rows.eligible == 1]
            best = None if qualified.empty else int(qualified.cell.iloc[0])
            progress[int(h)] = {
                "probadas": len(rows),
                "nuevas_lote": int(
                    ((rows.batch == seq) & (rows.method != "reutilizada")).sum()
                ),
                "heredadas": int((rows.method == "reutilizada").sum()),
                "elegibles": len(qualified),
                "mejor_elegible": best,
                "pendientes": opts**2 - len(rows),
            }
        status = {
            "candidatos_por_plazo": opts**2,
            "exploracion": progress,
            "semilla": market.grid.seed,
            "agotada": all(r["pendientes"] == 0 for r in progress.values()),
            "fase": "desarrollo; requiere evaluación en datos posteriores sin reutilizar",
        }
        (stage / "estado.json").write_text(
            json.dumps(status, ensure_ascii=False, indent=2) + "\n"
        )
        labels = [
            "sin filtro" if i == 0 else "%d / %d%%" % market.grid.setting(i)
            for i in range(opts)
        ]
        for h, group in terminal.groupby("horizon"):
            matrix = pd.DataFrame(np.nan, index=labels, columns=labels)
            matrix.index.name = "TMF filas; SPXS columnas"
            for row in group.itertuples():
                a, b = divmod(row.cell, opts)
                matrix.iloc[a, b] = row.score
            matrix.to_csv(stage / f"matriz_{h}d.csv")
        if market.grid.validation_trials:
            forward(db, market, seq, stage)
        manifest = {p.name: digest(p.read_bytes()) for p in sorted(stage.iterdir())}
        (stage / "integridad.json").write_text(json.dumps(manifest, indent=2) + "\n")
        try:
            os.rename(stage, destination)
        except OSError:
            if (
                not destination.is_dir()
                or (destination / "integridad.json").read_bytes()
                != (stage / "integridad.json").read_bytes()
            ):
                raise


def run(
    panel_path: Path,
    output: Path,
    config: Path,
    start: str,
    through: str,
    batch_id: str,
    size: int,
    inherit: Path | None = None,
) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,69}", batch_id) or size <= 0:
        raise ValueError("Expected a safe batch identifier and a positive batch size")
    opts = json.loads(config.read_text())
    grid = Grid(tuple(opts.pop("windows")), tuple(opts.pop("thresholds_pct")), **opts)
    market = Market(load_data(panel_path, start, through), grid)
    output.mkdir(parents=True, exist_ok=True)
    db = journal(output / "matriz.sqlite")
    try:
        seq = advance(
            db, market, batch_id, size, identity(market, start, through), inherit
        )
        actual_name = db.execute(
            "SELECT name FROM batches WHERE seq=?", (seq,)
        ).fetchone()[0]
        dest = output / actual_name
        export(db, market, seq, dest)
        return dest
    finally:
        db.close()


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("panel", type=Path)
    cli.add_argument("output", type=Path)
    cli.add_argument("--config", type=Path, required=True)
    cli.add_argument("--from-date", required=True)
    cli.add_argument("--through", required=True)
    cli.add_argument("--batch-id", required=True)
    cli.add_argument("--size", type=int, default=32)
    cli.add_argument(
        "--inherit",
        type=Path,
        help="Import every compatible terminal training cell on first use",
    )
    args = cli.parse_args()
    print(
        run(
            args.panel,
            args.output,
            args.config,
            args.from_date,
            args.through,
            args.batch_id,
            args.size,
            args.inherit,
        )
    )
