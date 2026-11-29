"""Entry screening using Kaufman's efficiency ratio and expanding-window selection."""
from itertools import product

import numpy as np
import pandas as pd

from .campaign_inputs import ASSETS, inputs

GRID = tuple(product((5, 10, 20), (0.2, 0.4)))
CAP = 1 / 3
INITIAL = 20000.


def efficiency(price, window):
    distance = price.diff(window).abs()
    path = price.diff().abs().rolling(window).sum()
    return distance.div(path.where(path > 0)).where(path != 0, 0.)


def book(panel, mask, horizon, fee, start, end):
    days, _, (op, close, split, div) = panel
    qty = np.zeros(len(ASSETS))
    expiry = np.zeros(len(ASSETS), dtype=int)
    cost_basis = np.zeros(len(ASSETS))
    distributions = np.zeros(len(ASSETS))
    opened = np.zeros(len(ASSETS), dtype=int)
    cash = INITIAL
    curve, trades = [], []

    def sell(j, i, price, reason):
        nonlocal cash
        receipt = qty[j] * price * (1 - fee)
        cash += receipt
        trades.append((ASSETS[j], days[opened[j]], days[i], reason,
                       receipt + distributions[j] - cost_basis[j]))
        qty[j] = 0.

    for i in range(start, end):
        income = qty * div[i]
        cash += income.sum()
        distributions += income
        qty *= split[i]
        due = (qty > 0) & (expiry <= i)
        for j in np.flatnonzero(due):
            sell(j, i, op[i,j], 'vencimiento')
        new = mask[i] & (qty == 0) & ~due
        held = qty @ op[i]
        if new.any():
            equity = cash + held
            room = max(0., CAP * equity - held)
            amount = min(equity * CAP / 2, room / new.sum(), cash / ((1+fee)*new.sum()))
            if amount > 0:
                qty[new] = amount / op[i,new]
                cost_basis[new] = amount * (1+fee)
                cash -= cost_basis[new].sum()
                distributions[new] = 0
                opened[new] = i
                expiry[new] = days.searchsorted(days[i] + pd.Timedelta(days=horizon))
        if i == end-1:
            for j in np.flatnonzero(qty):
                sell(j, i, close[i,j], 'fin_muestra')
        assert cash >= -1e-8
        curve.append(cash + qty @ close[i])
    assert abs(curve[-1] - INITIAL - sum(t[-1] for t in trades)) < 1e-6
    return np.array(curve), trades


def compare(data):
    panel = inputs(data)
    days, signals, (_, close, split, _) = panel
    if len(days) <= 240 or not days.is_unique or not days.is_monotonic_increasing:
        raise ValueError("Need more than 240 unique ordered sessions")
    if len({v.shape for v in panel[2]}) != 1 or not all(np.isfinite(v).all() for v in panel[2]):
        raise ValueError("Incomplete or invalid prices, splits or distributions")
    if any((v <= 0).any() for v in panel[2][:3]):
        raise ValueError("Prices and split ratios must be positive")
    base = signals['ascendente']
    px = pd.DataFrame(close * np.cumprod(split, axis=0))
    candidates = {p: base & efficiency(px,p[0]).ge(p[1]).shift(1,fill_value=False).to_numpy()
                  for p in GRID}
    cuts = range(240, len(days), 60)
    summaries, campaigns, choices, curves = [], [], [], {}
    for horizon, fee in product((15,20),(.002,.004)):
        adaptive = np.zeros_like(base)
        for start in cuts:
            stop = min(start+60,len(days))
            scores = [book(panel,candidates[p],horizon,fee,60,start-20)[0][-1] for p in GRID]
            winner = GRID[int(np.argmax(scores))]
            adaptive[start:stop] = candidates[winner][start:stop]
            choices.append((horizon,fee,days[start],days[stop-1],*winner,max(scores)))
        for name, mask in [('sin',base),('fijo',candidates[(10,.2)]),('dinamico',adaptive)]:
            curve, trades = book(panel,mask,horizon,fee,240,len(days))
            wealth = np.r_[INITIAL,curve]
            dd = (1-wealth/np.maximum.accumulate(wealth)).max()
            curves[(horizon,fee,name)] = curve
            summaries.append((horizon,fee,name,curve[-1],curve[-1]/INITIAL-1,dd,len(trades)))
            campaigns.extend((horizon,fee,name,*t) for t in trades)
    return (pd.DataFrame(summaries,columns='dias coste filtro saldo retorno drawdown compras'.split()),
            pd.DataFrame(campaigns,columns='dias coste filtro activo entrada salida motivo pnl'.split()),
            pd.DataFrame(choices,columns='dias coste inicio fin ventana umbral saldo_entrenamiento'.split()),
            pd.DataFrame(curves,index=days[240:]))


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("panel", help="CSV: date,symbol,open,close,split,dividend")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    frames = compare(pd.read_csv(args.panel))
    args.output.mkdir(parents=True, exist_ok=False)
    for name, frame in zip(("resumen", "compras", "parametros", "curvas"), frames):
        frame.to_csv(args.output / (name + ".csv"), index=name == "curvas")
