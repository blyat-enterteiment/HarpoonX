"""Daily ETF campaign signals aligned to the next market open."""
import pandas as pd

ASSETS = ["TMF", "SPXS"]

def inputs(data, slow_period: int = 26):
    if slow_period <= 12:
        raise ValueError("The slow MACD period must exceed the fast period of 12")
    def panel(field):
        return data.pivot(index='date', columns='symbol', values=field)[ASSETS]
    op,cl,split,div = map(panel, ('open','close','split','dividend'))
    days = pd.to_datetime(op.index)
    px = cl * split.cumprod()
    macd = px.ewm(span=12,adjust=False).mean()-px.ewm(span=slow_period,adjust=False).mean()
    hist = macd-macd.ewm(span=9,adjust=False).mean()
    v = hist.diff()
    event = (hist<0)&(v>0)&(v.shift()<=0)
    delta = px.diff()
    gain,loss = delta.clip(lower=0), -delta.clip(upper=0)
    for frame in (gain,loss):
        frame.iloc[14]=frame.iloc[1:15].mean()
    a,b=[f.iloc[14:].ewm(alpha=1/14,adjust=False).mean() for f in (gain,loss)]
    rising=(100*a/(a+b)).diff()>0
    signals={k:s.shift(1,fill_value=False).to_numpy() for k,s in [('sin',event),('ascendente',event&rising)]}
    return days,signals,tuple(x.to_numpy() for x in (op,cl,split,div))
