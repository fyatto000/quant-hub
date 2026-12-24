"""Read-only P31 baseline. No artificial recovery, order routing or in-sample promotion."""
import json
import numpy as np
from . import pilot_replay as replay, pilot_data, pilot_book as book


def run():
    original = json.loads((pilot_data.ROOT.parent/"p30"/"rolling.json").read_text(encoding="utf8"))
    spec = pilot_data.protocol()
    if spec["rules"]!=original["rules"] or not set(original["inputs"])<=set(spec["core"]):
        raise ValueError("冻结的行情池或账户费用已变化")
    data = {k:replay.load(k) for k in original["inputs"]}
    if any(x["audit"]!=original["inputs"][k] for k,x in data.items()):
        raise ValueError("历史分钟输入不一致")
    proof = dict(stocks=[k for k in data if book.asset(k)=="stock"], core=[k for k in data if book.asset(k)=="etf"],
                 seal="offline",arms=["early","volume"],stock_arms=["reclaim"])
    for names in (proof["stocks"],proof["core"]):
        replay.signals(data,names)

    def simulate(mode="mixed",length=500,offset=0,skip=()):
        audit = {}
        # Exclude names from orders only. Preserve the original breadth universe.
        subset = {k:d for k,d in data.items() if k not in skip}
        result = replay.period(subset,proof,spec["rules"],len(replay.DAYS)-500+offset,mode,
                               extended=True,length=length,audit=audit)
        return dict(result,audit=audit)

    continuous = {m:simulate(m) for m in ("mixed","etf","stock")}
    print("Continuous",[(k,x["net"],x["audit"].get("paused")) for k,x in continuous.items()],flush=True)
    starts = [simulate(length=100,offset=i) for i in range(0,401,25)]
    for x,expected in zip(starts[::4],original["results"]["mixed"]["periods"],strict=True):
        if {k:v for k,v in x.items() if k!="audit"}!=expected:
            raise ValueError("分段基准复现失败")
    totals = {k:round(sum(x["audit"]["symbol"].get(k,0.) for x in starts[::4]),2) for k in proof["core"]}
    top = sorted(totals,key=totals.get,reverse=True)[:2]
    tests = {}
    for skip in [[top[0]],[top[1]],top]:
        tests[",".join(skip)] = [simulate(length=100,offset=i,skip=skip) for i in range(0,401,100)]
    closes = np.array([data[k]["close"][:,-1] for k in proof["core"]])
    corr = np.corrcoef(np.diff(np.log(closes[:,-501:]),axis=1))
    pairs = {a+","+b:round(float(corr[i,j]),3) for i,a in enumerate(proof["core"])
             for j,b in enumerate(proof["core"]) if i<j and np.isfinite(corr[i,j])}
    result = dict(research_only=True,rules=spec["rules"],inputs=original["inputs"],continuous=continuous,
                  overlapping=starts,contribution=totals,exclusions=tests,correlations=pairs)
    path = pilot_data.ROOT.parent/"p31"/"continuous.json"
    path.parent.mkdir(exist_ok=True)
    path.with_suffix(".tmp").write_text(json.dumps(result,ensure_ascii=False,allow_nan=False),encoding="utf8")
    path.with_suffix(".tmp").replace(path)
    print("Exclusions",[(k,round(sum(x["net"] for x in v),2)) for k,v in tests.items()])


if __name__=="__main__":
    run()
