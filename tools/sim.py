#!/usr/bin/env python3
"""Local replay simulator for First-Light Scalpel.

Mirrors main.ts logic against the kit dev dataset with an approximate fill model:
orders decided at slot s fill at s+2 against post-event reserves, curve fee 125 bps
(95 protocol + 30 creator) inside the quote, tx fee 0.000105 SOL per order.
The kit's grade-local is the authority; this exists for fast parameter sweeps.
Usage: python3 tools/sim.py <kit_dir> [param=value ...]
"""
import gzip, json, pathlib, sys, collections

SOL = 1_000_000_000
FEE = 0.0125
TX = 0.000105

DEFAULTS = dict(
    maxAgeSlots=2000, minTrades=5, minBuyers=8, minRealSol=3.0, maxRealSol=45.0,
    maxPriceMultiple=7.0, flowWindowSlots=120, minFlowBuySol=1.2, minFlowBuyShare=0.8,
    maxSellShareOfBuys=0.6, maxFirstBuySol=1.8, momentumSlots=60, minMomentum=0.08,
    sizeCapSol=0.5, sizeCapShareOfMaxBuy=0.95, minOrderSol=0.015, maxAdds=0,
    addCooldownSlots=40, addMinGain=0.03, addMaxGain=0.6,
    takeProfit=0.22, trailArmGain=0.12, trailDrop=0.06, stopLoss=-0.12,
    softTimeSlots=160, softTimeMinGain=0.12, hardTimeSlots=1400,
    flowFlipSellShare=0.65, flowFlipMinSellSol=1.0, flowFlipMaxGain=0.15,
    fallback1Slots=26000, fallback2Slots=70000, guardrailTarget=24,
    buySlippageBps=1000, sellSlippageBps=2500,
)

def load(kit):
    evs = []
    for f in sorted((pathlib.Path(kit) / "dataset/events").glob("*.gz")):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                evs.append(json.loads(line))
    evs.sort(key=lambda e: (e["slot"], e.get("chain_seq", 0)))
    return evs

class Track:
    __slots__ = ("creator","created","first_buy","creator_sold","buyers","buy_sol","sell_sol",
                 "trades","flow","prices","last_price","create_price","vq","vt","real","complete",
                 "off_q","off_t")
    def __init__(self):
        self.creator=None; self.created=None; self.first_buy=None; self.creator_sold=False
        self.buyers=set(); self.buy_sol=0.0; self.sell_sol=0.0; self.trades=0
        self.flow=collections.deque(); self.prices=collections.deque()
        self.last_price=0.0; self.create_price=None
        self.vq=0.0; self.vt=0.0; self.real=0.0; self.complete=False
        self.off_q=0.0; self.off_t=0.0  # bot net flow into curve (harness BotOffset)

def run(evs, P, slot_limit=None):
    tracks={}; positions={}  # mint -> dict(tokens, cost, entry_slot, peak, adds, last_add)
    cash=10.0; pending=[]  # (fill_slot, side, mint, amount, decision_vq, decision_vt, slip_bps)
    traded=set(); closed=set(); fills=0; fees=0.0; closed_pnls=[]
    first_slot=None; peak_eq=10.0; max_dd=0.0; buy_mint_sol=collections.defaultdict(float)
    sold_mints=set()
    i=0; n=len(evs)
    def eff(t):
        return t.vq+t.off_q, t.vt-t.off_t, t.real+t.off_q
    def flow_stats(t, slot):
        cut=slot-P["flowWindowSlots"]
        while t.flow and t.flow[0][0]<cut: t.flow.popleft()
        buy=sum(s for _,s in t.flow if s>=0); sell=-sum(s for _,s in t.flow if s<0)
        return buy,sell,(buy/(buy+sell) if buy+sell>0 else 0.0)
    def momentum(t, slot):
        if not t.prices or t.last_price<=0: return 0.0
        target=slot-P["momentumSlots"]; base=t.prices[0][1]
        for s,p in t.prices:
            if s<=target: base=p
            else: break
        return t.last_price/base-1 if base>0 else 0.0
    def do_fills(upto_slot):
        nonlocal cash, fills, fees
        still=[]
        for (fs,side,mint,amt,dvq,dvt,slip) in pending:
            if fs>upto_slot:
                still.append((fs,side,mint,amt,dvq,dvt,slip)); continue
            t=tracks.get(mint)
            if t is None or t.complete or t.vq<=0:
                continue  # rejected: nothing paid
            if side=="buy":
                if mint in closed and mint not in positions:
                    pass  # fill still lands; exit logic will sell it
                net=amt/(1+FEE)
                exp_tokens=dvt*( (amt/(1+FEE)) / (dvq+amt/(1+FEE)) ) if dvq>0 else 0
                evq,evt,_=eff(t)
                tokens=evt*net/(evq+net) if evq>0 and evt>0 else 0
                if exp_tokens>0 and tokens<exp_tokens*(1-slip/10000):
                    continue  # rejected: nothing paid (tx fee above is kept by harness)
                cash-=amt+TX; fees+=amt-net+TX; fills+=1
                t.off_q+=net; t.off_t+=tokens
                evq,evt,_=eff(t); t.last_price=evq/evt if evt>0 else t.last_price
                pos=positions.setdefault(mint,dict(tokens=0.0,cost=0.0,entry_slot=fs,peak=0.0,adds=0,last_add=fs))
                pos["tokens"]+=tokens; pos["cost"]+=amt
                traded.add(mint); buy_mint_sol[mint]+=amt
            else:
                pos=positions.get(mint)
                if pos is None or pos["tokens"]<=0:
                    continue
                tokens=min(amt,pos["tokens"])
                evq,evt,_=eff(t)
                gross=evq*tokens/(evt+tokens) if evt>0 else 0
                exp_gross=dvq*tokens/(dvt+tokens) if dvt>0 else 0
                if exp_gross>0 and gross<exp_gross*(1-slip/10000):
                    continue
                received=gross*(1-FEE)
                cash+=received-TX; fees+=gross-received+TX; fills+=1
                t.off_q-=gross; t.off_t-=tokens
                evq,evt,_=eff(t); t.last_price=evq/evt if evt>0 else t.last_price
                frac=tokens/pos["tokens"]
                closed_pnls.append(received-pos["cost"]*frac)
                pos["tokens"]-=tokens; pos["cost"]*=(1-frac)
                if pos["tokens"]<=1e-9:
                    del positions[mint]; sold_mints.add(mint)
        pending[:] = still
    while i<n:
        slot=evs[i]["slot"]
        if slot_limit is not None and first_slot is not None and slot-first_slot>slot_limit:
            break
        if first_slot is None: first_slot=slot
        do_fills(slot-1)  # orders resolving in earlier slots meet latest earlier reserves
        touched=[]
        while i<n and evs[i]["slot"]==slot:
            e=evs[i]; i+=1
            t=tracks.get(e["mint"])
            if t is None: t=tracks[e["mint"]]=Track()
            if e["event"]=="CreateEvent":
                t.creator=e["creator"]; t.created=e["slot"]
                t.vq=int(e["virtual_quote_reserves"])/SOL; t.vt=int(e["virtual_token_reserves"])
                t.real=0.0; t.create_price=t.vq/t.vt; t.last_price=t.create_price
            elif e["event"]=="TradeEvent":
                sol=int(e["sol_amount"])/SOL; t.trades+=1
                if e["is_buy"]:
                    if t.first_buy is None: t.first_buy=sol
                    t.buyers.add(e["user"]); t.buy_sol+=sol; t.flow.append((slot,sol))
                else:
                    t.sell_sol+=sol; t.flow.append((slot,-sol))
                    if t.creator and e["user"]==t.creator: t.creator_sold=True
                t.vq=int(e["virtual_quote_reserves"])/SOL; t.vt=int(e["virtual_token_reserves"])
                t.real=int(e["real_quote_reserves"])/SOL
                t.last_price=t.vq/t.vt if t.vt>0 else t.last_price
                t.prices.append((slot,t.last_price))
                while len(t.prices)>1 and t.prices[0][0]<slot-P["momentumSlots"]*3: t.prices.popleft()
                touched.append(e["mint"])
            else:
                t.complete=True
        do_fills(slot)
        elapsed=slot-first_slot
        # equity / drawdown
        eq=cash+sum(tracks[m].last_price*p["tokens"] for m,p in positions.items())
        peak_eq=max(peak_eq,eq); max_dd=max(max_dd,1-eq/peak_eq if peak_eq>0 else 0)
        orders=[]; ordered=set()
        # exits
        pending_mints={o[2] for o in pending}
        for mint in list(positions.keys()):
            if mint in pending_mints: continue
            t=tracks[mint]; pos=positions[mint]
            if t.complete: continue
            entry=pos["cost"]/pos["tokens"] if pos["tokens"]>0 else 0
            gain=t.last_price/entry-1 if entry>0 else 0
            pos["peak"]=max(pos["peak"],gain)
            buy,sell,share=flow_stats(t,slot)
            sell_share=sell/(buy+sell) if buy+sell>0 else 0
            age=slot-pos["entry_slot"]
            if (gain>=P["takeProfit"] or (pos["peak"]>=P["trailArmGain"] and gain<=pos["peak"]-P["trailDrop"])
                or gain<=P["stopLoss"] or t.creator_sold
                or (age>=P["softTimeSlots"] and gain<P["softTimeMinGain"]) or age>=P["hardTimeSlots"]
                or (sell_share>=P["flowFlipSellShare"] and sell>=P["flowFlipMinSellSol"] and gain<P["flowFlipMaxGain"])):
                orders.append(("sell",mint,pos["tokens"],P["sellSlippageBps"]))
                ordered.add(mint); closed.add(mint)
        # entries
        fb=0 if len(traded)>=P["guardrailTarget"] else (2 if elapsed>=P["fallback2Slots"] else 1 if elapsed>=P["fallback1Slots"] else 0)
        max_age=P["maxAgeSlots"]*(6 if fb==2 else 3 if fb==1 else 1)
        min_buyers=3 if fb==2 else 4 if fb==1 else P["minBuyers"]
        min_real=0.8 if fb>=1 else P["minRealSol"]
        min_share=0.55 if fb==2 else 0.62 if fb==1 else P["minFlowBuyShare"]
        min_flow=0.5 if fb>=1 else P["minFlowBuySol"]
        dd=1-eq/peak_eq if peak_eq>0 else 0
        if dd<0.35:
            committed=len(set(positions)|{o[2] for o in pending if o[1]=="buy"})
            free_cash=cash-sum(o[3] for o in pending if o[1]=="buy")-TX*len(pending)
            cands=[]
            for mint in set(touched):
                if mint in ordered or mint in closed or mint in pending_mints: continue
                t=tracks[mint]
                if t.complete: continue
                buy,sell,share=flow_stats(t,slot)
                if mint in positions:
                    pos=positions[mint]
                    entry=pos["cost"]/pos["tokens"] if pos["tokens"]>0 else 0
                    gain=t.last_price/entry-1 if entry>0 else 0
                    if pos["adds"]>=P["maxAdds"] or slot-pos["last_add"]<P["addCooldownSlots"]: continue
                    if gain<P["addMinGain"] or gain>P["addMaxGain"]: continue
                    if buy<min_flow or share<min_share: continue
                    cands.append((buy,mint,True)); continue
                if t.created is None or slot-t.created>max_age: continue
                if t.trades<P["minTrades"] or len(t.buyers)<min_buyers: continue
                if t.creator_sold: continue
                if fb==0 and t.first_buy is not None and t.first_buy>P["maxFirstBuySol"]: continue
                if t.real<min_real or t.real>P["maxRealSol"]: continue
                if t.create_price and t.last_price/t.create_price>P["maxPriceMultiple"]: continue
                if t.buy_sol<=0 or t.sell_sol>P["maxSellShareOfBuys"]*t.buy_sol: continue
                if buy<min_flow or share<min_share: continue
                if fb==0 and momentum(t,slot)<P["minMomentum"]: continue
                cands.append((buy*share,mint,False))
            cands.sort(reverse=True)
            for score,mint,is_add in cands:
                if len(orders)>=16: break
                if not is_add and committed>=5: continue
                t=tracks[mint]
                size=min(P["sizeCapSol"],P["sizeCapShareOfMaxBuy"]*0.01*(t.real+t.off_q),free_cash*0.3)
                if size<P["minOrderSol"]: continue
                orders.append(("buy",mint,size,P["buySlippageBps"]))
                free_cash-=size
                if not is_add:
                    committed+=1
                    # placeholder position so adds/exits track entry slot (tokens arrive at fill)
                    positions.setdefault(mint,dict(tokens=0.0,cost=0.0,entry_slot=slot,peak=0.0,adds=0,last_add=slot))
                else:
                    positions[mint]["adds"]+=1; positions[mint]["last_add"]=slot
        for side,mint,amt,slip in orders:
            t=tracks[mint]
            evq,evt,_=eff(t)
            pending.append((slot+2,side,mint,amt,evq,evt,slip))
        # drop empty placeholders that never filled and are not pending
        for mint in list(positions.keys()):
            if positions[mint]["tokens"]<=0 and not any(o[1]=="buy" and o[2]==mint for o in pending):
                del positions[mint]
    do_fills(10**18)
    # flatten
    for mint,pos in list(positions.items()):
        t=tracks[mint]
        evq,evt,_=eff(t)
        if pos["tokens"]>0 and evq>0 and evt>0:
            gross=evq*pos["tokens"]/(evt+pos["tokens"])
            received=gross*(1-FEE)-TX
            cash+=received; fees+=gross*(FEE)+TX; fills+=1
            closed_pnls.append(received-pos["cost"]); sold_mints.add(mint)
    round_trips=sum(1 for m in sold_mints if buy_mint_sol[m]>=0.01)
    wins=sum(1 for x in closed_pnls if x>0)
    return dict(pnl=cash-10.0, fills=fills, distinct=len(traded), round_trips=round_trips,
                closed=len(closed_pnls), win_rate=(wins/len(closed_pnls) if closed_pnls else 0),
                max_dd=max_dd, fees=fees, best=max(closed_pnls) if closed_pnls else 0,
                worst=min(closed_pnls) if closed_pnls else 0)

if __name__=="__main__":
    kit=sys.argv[1]; P=dict(DEFAULTS); slot_limit=None
    for a in sys.argv[2:]:
        k,v=a.split("=")
        if k=="slot_limit": slot_limit=int(v)
        else: P[k]=type(DEFAULTS[k])(v)
    evs=load(kit)
    r=run(evs,P,slot_limit)
    print(" ".join(f"{k}={v:.4f}" if isinstance(v,float) else f"{k}={v}" for k,v in r.items()))
