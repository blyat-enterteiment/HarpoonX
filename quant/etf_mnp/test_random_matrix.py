import json
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import numpy as np
import pandas as pd

from .matrix_register import Grid
from .random_matrix import Market, load_data, run
from .campaign_inputs import inputs


class RandomMatrixTests(unittest.TestCase):
    def setUp(self):
        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.csv = self.root / "panel.csv"
        self.cfg = self.root / "config.json"
        self.out = self.root / "book"
        self.days = (
            pd.bdate_range("2024-01-02", periods=315).strftime("%Y-%m-%d").tolist()
        )
        bars = []
        for i, day in enumerate(self.days):
            for j, sym in enumerate(("TMF", "SPXS")):
                price = 100 + 8 * np.sin(i / (3 + j)) + 3 * np.cos(i / 11)
                bars.append([day, sym, price * 0.999, price, 1.0, 0.0])
        pd.DataFrame(
            bars, columns=["date", "symbol", "open", "close", "split", "dividend"]
        ).to_csv(self.csv, index=False)
        self.settings = dict(
            windows=[5, 10],
            thresholds_pct=[20, 40],
            seed=37,
            validation_trials=6,
            minimum_trades=3,
        )
        self.cfg.write_text(json.dumps(self.settings))

    def start(self, name, size=3):
        return run(
            self.csv, self.out, self.cfg, self.days[0], self.days[-1], name, size
        )

    def query(self, sql):
        db = sqlite3.connect(self.out / "matriz.sqlite")
        try:
            return db.execute(sql).fetchall()
        finally:
            db.close()

    def test_retry_parallel_and_frozen_decisions(self):
        with ThreadPoolExecutor(2) as pool:
            a, b = list(pool.map(lambda _: self.start("a"), range(2)))
        self.assertEqual(a, b)
        self.assertEqual(self.query("SELECT count(*) FROM batches"), [(1,)])
        initial = self.query("SELECT * FROM decisions ORDER BY context")
        second = self.start("b", 5)
        self.assertEqual(
            self.query("SELECT * FROM decisions ORDER BY context"), initial
        )
        self.assertEqual(
            (a / "diario.csv").read_bytes(), (second / "diario.csv").read_bytes()
        )
        self.assertEqual(
            self.query(
                "SELECT horizon,count(DISTINCT cell) FROM trials WHERE phase='exploracion' GROUP BY horizon"
            ),
            [(15, 8), (20, 8)],
        )
        self.assertEqual(self.start("a"), a)
        with self.assertRaises(ValueError):
            self.start("a", 4)

    def test_training_only_exhaustion_and_optimum(self):
        self.settings["validation_trials"] = 0
        self.cfg.write_text(json.dumps(self.settings))
        last = self.start("full", 99)
        self.assertFalse((last / "contraste.csv").exists())
        self.assertEqual(self.start("already-full", 9), last)
        trials = pd.read_csv(last / "matriz.csv")
        state = json.loads((last / "estado.json").read_text())
        self.assertTrue(state["agotada"])
        self.assertEqual(len(trials), 50)
        for h, g in trials.groupby("horizon"):
            self.assertEqual(set(g.cell), set(range(25)))
            rank = g[g.eligible == 1].sort_values(
                ["score", "dd40", "cell"], ascending=[False, True, True]
            )
            optimum = None if rank.empty else rank.cell.iloc[0]
            self.assertEqual(state["exploracion"][str(h)]["mejor_elegible"], optimum)

    def test_refinement_inherits_all_training_cells_without_rescoring(self):
        coarse = self.start("coarse", 25)
        a = pd.read_csv(coarse / "matriz.csv").query("phase=='exploracion'")
        settings = dict(self.settings, windows=[5, 7, 10], validation_trials=0)
        cfg = self.root / "fine.json"
        cfg.write_text(json.dumps(settings))
        fine = run(
            self.csv,
            self.root / "fine",
            cfg,
            self.days[0],
            self.days[-1],
            "new",
            3,
            self.out / "matriz.sqlite",
        )
        b = pd.read_csv(fine / "matriz.csv")
        coords = [
            "horizon",
            "tmf_ventana",
            "tmf_umbral_pct",
            "spxs_ventana",
            "spxs_umbral_pct",
        ]
        p = a.set_index(coords).score.sort_index()
        q = b[b.method == "reutilizada"].set_index(coords).score.sort_index()
        pd.testing.assert_series_equal(p, q)
        self.assertFalse(b.duplicated(coords).any())
        self.assertEqual(len(b), 56)
        status = json.loads((fine / "estado.json").read_text())
        self.assertEqual(status["exploracion"]["20"]["nuevas_lote"], 3)
        self.assertEqual(status["exploracion"]["15"]["heredadas"], 25)
        self.assertEqual(
            run(
                self.csv, self.root / "fine", cfg, self.days[0], self.days[-1], "new", 3
            ),
            fine,
        )
        bad = pd.read_csv(self.csv)
        bad.loc[0, "close"] += 0.05
        bad.to_csv(self.csv, index=False)
        with self.assertRaises(ValueError):
            run(
                self.csv,
                self.root / "bad",
                cfg,
                self.days[0],
                self.days[-1],
                "new",
                3,
                self.out / "matriz.sqlite",
            )

    def test_causal_context_and_score(self):
        d = load_data(self.csv, self.days[0], self.days[-1])
        grid = Grid((5, 10), (20, 40), 37, 6, 3)
        before = Market(d, grid)
        after_data = d.copy()
        after_data.loc[after_data.date >= self.days[220], ["open", "close"]] *= 2
        after = Market(after_data, grid)
        self.assertEqual(
            before.context(220, 15, "bloque"), after.context(220, 15, "bloque")
        )
        for cell in (0, 3, 15, 24):
            self.assertEqual(before.score(cell, 20, 220), after.score(cell, 20, 220))
            np.testing.assert_array_equal(
                before.mask(cell)[:221], after.mask(cell)[:221]
            )
        original = inputs(d)[1]["ascendente"]
        np.testing.assert_array_equal(original, inputs(d, 26)[1]["ascendente"])

    def test_failure_rolls_back_and_bounds_reject_future(self):
        with patch.object(Market, "score", side_effect=RuntimeError("deliberate test")):
            with self.assertRaises(RuntimeError):
                self.start("retry")
        self.assertEqual(self.query("SELECT count(*) FROM batches"), [(0,)])
        self.assertEqual(self.query("SELECT count(*) FROM trials"), [(0,)])
        self.start("retry")
        with self.assertRaises(ValueError):
            load_data(self.csv, self.days[0], self.days[-2])
        with self.assertRaises(ValueError):
            load_data(self.csv, self.days[0], "future")
        self.settings["seed"] = 38
        self.cfg.write_text(json.dumps(self.settings))
        with self.assertRaises(ValueError):
            self.start("changed")

    def test_flat_prices_fall_back_to_cash(self):
        d = pd.read_csv(self.csv)
        d["open"] = d["close"] = 100.0
        d.to_csv(self.csv, index=False)
        folder = self.start("flat")
        controls = pd.read_csv(folder / "contraste.csv").query("politica=='aleatoria'")
        self.assertTrue(controls.saldo.eq(20000).all())
        self.assertTrue(controls.compras.eq(0).all())
        self.assertTrue(
            pd.read_csv(folder / "decisiones.csv").decision.eq("efectivo").all()
        )


if __name__ == "__main__":
    unittest.main()
