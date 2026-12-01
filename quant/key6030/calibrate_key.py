from pathlib import Path
import sys
import numpy as np
import pandas as pd
from quant.key6030.engine import schedule, BASKET
sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
from calibrate import inputs
days,data,_,_=inputs()
ix=pd.DatetimeIndex(days)
names=['TMF','TMV',*BASKET]
def field(k):
    return np.array([[getattr(data[s][i],k) for s in names] for i in range(len(ix))])
op,cl,sp,dv=map(field,['open','close','split','dividend'])
price=pd.Series(cl[:,0]*sp[:,0].cumprod(),index=ix)
reference=pd.read_csv(Path(sys.argv[1])/'curvas.csv')
for entry,leave,early_in,early_out in [(30,None,False,False),(29,None,False,False),(30,None,True,False),(30,30,False,False),(30,30,False,True),(30,30,True,True)]:
 for fee in [.002,.004]:
    cash=20000.; qty=np.zeros(6); curve=[]; calls=0; prior=None
    for i,(_,core,renew) in enumerate(schedule(price,ix,entry,leave,early_in,early_out),60):
        qty*=sp[i];cash+=qty@dv[i]
        held=qty*op[i]; wealth=cash+held.sum()
        target=wealth*np.array([.6*(core=='TMF'),.6*(core=='TMV'),*[.075]*4]) if renew else held.copy()
        calls+=int(core=='TMF' and prior!='TMF'); prior=core
        planned=target*min(1,.9*wealth/target.sum())
        for _ in range(8):
            cost=fee*abs(target-held).sum()
            target=planned*min(1,.9*(wealth-cost)/planned.sum())
        cash=wealth-target.sum()-fee*abs(target-held).sum();qty=target/op[i]
        assert cash>=.1*(wealth-fee*abs(target-held).sum())-1e-6
        curve.append(cash+qty@cl[i]*(1-fee if i==len(ix)-1 else 1))
    if (entry,leave,early_in)==(30,None,False): np.testing.assert_allclose(curve,reference[f'{fee}_mixta90'])
    eq=np.r_[20000,curve]
    print(entry,leave,early_in,early_out,fee,calls,round(eq[-1],2),round(100*(1-eq/np.maximum.accumulate(eq)).max(),2))
