"""Daily KEY targets. Prices start on 2025-01-02 and are split-adjusted."""
import pandas as pd

BASKET = ("TQQQ", "SPXL", "HIBL", "HCMT")
START = "2025-01-02"


def hist(series, slow):
    macd = series.ewm(span=12, adjust=False).mean() - series.ewm(span=slow, adjust=False).mean()
    return macd - macd.ewm(span=9, adjust=False).mean()


def turns(series, lead=False):
    slope = series.diff()
    if lead:
        projected = slope + slope.diff()
        return (series < 0) & (slope <= 0) & (projected > 0) & (projected.shift() <= 0)
    return (series < 0) & (slope > 0) & (slope.shift() <= 0)


def signal(price, slow, direction, lead=False):
    change = price.diff()
    flows = []
    for flow in (change.clip(lower=0), -change.clip(upper=0)):
        flow.iloc[14] = flow.iloc[1:15].mean()
        flows.append(flow.iloc[14:].ewm(alpha=1/14, adjust=False).mean())
    rsi = (100 * flows[0] / (flows[0] + flows[1])).reindex(price.index)
    path = price.diff().abs().rolling(26).sum()
    efficiency = price.diff(26).abs() / path.where(path > 0)
    return ((turns(direction * hist(price, slow), lead) | turns(direction * hist(rsi, slow), lead))
            & (direction * rsi.diff() > 0) & (efficiency >= .20))


def schedule(price, sessions, entry=30, exit_span=None, early_in=False, early_out=False):
    if not (price.index.is_unique and price.index.is_monotonic_increasing
            and price.index[0] == pd.Timestamp(START)
            and price.index.equals(sessions[:len(price)])
            and len(sessions) in (len(price), len(price)+1)
            and len(price)>=60 and price.gt(0).all()):
        raise ValueError("Invalid history or session alignment")
    enter = signal(price, entry, 1)
    if early_in:
        enter |= signal(price, entry, 1, True)
    enter = enter.to_numpy()
    leave = (signal(price, exit_span, -1) | (early_out & signal(price, exit_span, -1, True))).to_numpy() if exit_span else None
    expiry = sessions[60] if len(sessions)>60 else None
    core = "TMV"
    for i in range(60,len(sessions)):
        day = sessions[i]
        buy = core=="TMV" and enter[i-1]
        sell = core=="TMF" and leave is not None and leave[i-1]
        renew = day>=expiry or buy or sell
        if renew:
            core = "TMF" if buy else "TMV"
            expiry = day + pd.Timedelta(days=20)
        yield day, core, renew
