// First-Light Scalpel — a clean-launch scalper for the 6h pump.fun paper sprint.
//
// Idea, in one breath: most pump.fun coins are dead within minutes, so this bot only
// buys the first light of a launch — a young curve where several distinct wallets are
// buying, almost nobody is selling, the creator has not dumped, and fresh buy flow is
// still arriving — then it leaves fast. Winners are ridden with a trailing stop and
// never averaged into (sweeps showed scaling in only buys the top); losers are cut on a hard stop, a flow flip,
// a creator sell, or a short clock. Position size is always a slice of the harness
// per-order cap (1% of the curve's real SOL reserve), so the bot can never be the
// whole market, and a late-window fallback loosens the filters just enough to clear
// the 20-coin round-trip guardrail if the strict filters have been too picky.
//
// Deterministic: no clock, no environment, no randomness. Slot numbers are the clock.

import { runBot } from './vendor/makefun-bot.ts';
import type { Batch, BotState, OrderInput } from './vendor/makefun-bot.ts';

const SOL = 1_000_000_000;

// ---- tunables (swept on the dev window with tools/sim.py, kept round on purpose) ----
const P = {
  // entry: clean-launch filter
  maxAgeSlots: 2000, // ~5 minutes at the dev window's slot rate
  minTrades: 5,
  minBuyers: 8,
  minRealSol: 3.0,
  maxRealSol: 45,
  maxPriceMultiple: 7.0, // vs the create price: do not chase a coin already vertical
  flowWindowSlots: 120,
  minFlowBuySol: 1.2,
  minFlowBuyShare: 0.8,
  maxSellShareOfBuys: 0.6, // cumulative sell SOL / buy SOL since create
  maxFirstBuySol: 1.8, // a huge first (creator) buy is a loaded spring, not a launch
  momentumSlots: 60,
  minMomentum: 0.08,
  // sizing
  sizeCapSol: 0.5,
  sizeCapShareOfMaxBuy: 0.95,
  minOrderSol: 0.015, // above the 0.01 SOL round-trip guardrail floor
  maxAdds: 0,
  addCooldownSlots: 40,
  addMinGain: 0.03,
  addMaxGain: 0.6,
  // exits
  takeProfit: 0.22,
  trailArmGain: 0.12,
  trailDrop: 0.06,
  stopLoss: -0.12,
  softTimeSlots: 160, // leave if it has not worked by then
  softTimeMinGain: 0.12,
  hardTimeSlots: 1400,
  flowFlipSellShare: 0.65,
  flowFlipMinSellSol: 1.0,
  flowFlipMaxGain: 0.15,
  // guardrail fallback: if distinct round trips lag the clock, loosen up
  fallback1Slots: 26_000,
  fallback2Slots: 70_000,
  guardrailTarget: 24, // guardrail is 20; aim a little past it
  // slippage tolerance (bps): exits must land, entries may miss
  buySlippageBps: 1000,
  sellSlippageBps: 2500,
};

interface MintTrack {
  creator: string | null;
  createdSlot: number | null;
  firstBuySol: number | null;
  creatorSold: boolean;
  buyers: Set<string>;
  buySol: number;
  sellSol: number;
  trades: number;
  // recent signed flow: [slot, signedSol] (+ buy, - sell), pruned to the flow window
  flow: Array<[number, number]>;
  // price samples [slot, price], pruned to a little past the momentum window
  prices: Array<[number, number]>;
  lastPrice: number;
  createPrice: number | null;
}

interface PositionTrack {
  entrySlot: number;
  peakGain: number;
  adds: number;
  lastAddSlot: number;
}

const tracks = new Map<string, MintTrack>();
const positions = new Map<string, PositionTrack>();
const tradedMints = new Set<string>(); // mints with a filled buy (round-trip candidates)
const closedMints = new Set<string>(); // mints we have fully exited: no re-entry, ever
let firstSlot = -1;
let peakEquitySol = 10;

function track(mint: string): MintTrack {
  let t = tracks.get(mint);
  if (t === undefined) {
    t = {
      creator: null,
      createdSlot: null,
      firstBuySol: null,
      creatorSold: false,
      buyers: new Set(),
      buySol: 0,
      sellSol: 0,
      trades: 0,
      flow: [],
      prices: [],
      lastPrice: 0,
      createPrice: null,
    };
    tracks.set(mint, t);
  }
  return t;
}

function priceOf(virtualQuote: bigint, virtualToken: bigint): number {
  if (virtualToken === 0n) return 0;
  return Number(virtualQuote) / Number(virtualToken);
}

function ingest(batch: Batch): Set<string> {
  const touched = new Set<string>();
  for (const e of batch.events) {
    if (e.event === 'TradeEvent') touched.add(e.mint);
    const t = track(e.mint);
    if (e.event === 'CreateEvent') {
      t.creator = e.creator;
      t.createdSlot = e.slot;
      t.createPrice = priceOf(BigInt(e.virtual_quote_reserves), BigInt(e.virtual_token_reserves));
      t.lastPrice = t.createPrice;
    } else if (e.event === 'TradeEvent') {
      const sol = Number(BigInt(e.sol_amount)) / SOL;
      t.trades += 1;
      if (e.is_buy) {
        if (t.firstBuySol === null) t.firstBuySol = sol;
        t.buyers.add(e.user);
        t.buySol += sol;
        t.flow.push([e.slot, sol]);
      } else {
        t.sellSol += sol;
        t.flow.push([e.slot, -sol]);
        if (t.creator !== null && e.user === t.creator) t.creatorSold = true;
      }
      t.lastPrice = priceOf(BigInt(e.virtual_quote_reserves), BigInt(e.virtual_token_reserves));
      t.prices.push([e.slot, t.lastPrice]);
    }
  }
  // prune windows relative to this batch's slot
  const flowCut = batch.slot - P.flowWindowSlots;
  const priceCut = batch.slot - P.momentumSlots * 3;
  for (const t of tracks.values()) {
    while (t.flow.length > 0 && t.flow[0][0] < flowCut) t.flow.shift();
    while (t.prices.length > 1 && t.prices[0][0] < priceCut) t.prices.shift();
  }
  return touched;
}

function flowStats(t: MintTrack): { buy: number; sell: number; buyShare: number } {
  let buy = 0;
  let sell = 0;
  for (const [, signed] of t.flow) {
    if (signed >= 0) buy += signed;
    else sell -= signed;
  }
  const total = buy + sell;
  return { buy, sell, buyShare: total > 0 ? buy / total : 0 };
}

function momentum(t: MintTrack, slot: number): number {
  // price now vs the oldest sample at or before slot - momentumSlots (or the first sample)
  if (t.prices.length === 0 || t.lastPrice <= 0) return 0;
  const target = slot - P.momentumSlots;
  let base = t.prices[0][1];
  for (const [s, p] of t.prices) {
    if (s <= target) base = p;
    else break;
  }
  return base > 0 ? t.lastPrice / base - 1 : 0;
}

function gainOf(state: BotState, mint: string): number | null {
  const holding = state.positions.get(mint);
  const curve = state.curves.get(mint);
  if (holding === undefined || curve === undefined || holding.cost_lamports === 0n) return null;
  const now = priceOf(curve.virtual_quote_reserves, curve.virtual_token_reserves);
  const entry = Number(holding.cost_lamports) / Number(holding.token_amount);
  return entry > 0 ? now / entry - 1 : null;
}

function equitySol(state: BotState): number {
  let total = Number(state.cash) / SOL;
  for (const [mint, holding] of state.positions) {
    const curve = state.curves.get(mint);
    if (curve === undefined) continue;
    total += (priceOf(curve.virtual_quote_reserves, curve.virtual_token_reserves) * Number(holding.token_amount)) / SOL;
  }
  return total;
}

await runBot({
  onBatch(state: BotState, batch: Batch): OrderInput[] {
    if (firstSlot < 0) firstSlot = batch.slot;
    const elapsed = batch.slot - firstSlot;
    const touched = ingest(batch);

    for (const f of batch.fills) {
      if (f.status === 'filled' && f.side === 'buy') tradedMints.add(f.mint);
    }

    const equity = equitySol(state);
    if (equity > peakEquitySol) peakEquitySol = equity;
    const drawdown = peakEquitySol > 0 ? 1 - equity / peakEquitySol : 0;

    const orders: OrderInput[] = [];
    const ordered = new Set<string>();
    const pendingMints = new Set<string>();
    for (const p of state.pending.values()) pendingMints.add(p.order.mint);

    // ---- exits first: a scalpel leaves before it looks for new work ----
    for (const [mint, holding] of state.positions) {
      if (pendingMints.has(mint)) continue; // an exit (or add) is already in flight
      const curve = state.curves.get(mint);
      if (curve === undefined || curve.complete) continue;
      let pos = positions.get(mint);
      if (pos === undefined) {
        pos = { entrySlot: batch.slot, peakGain: 0, adds: 0, lastAddSlot: batch.slot };
        positions.set(mint, pos);
      }
      const gain = gainOf(state, mint);
      if (gain === null) continue;
      if (gain > pos.peakGain) pos.peakGain = gain;
      const t = track(mint);
      const flow = flowStats(t);
      const age = batch.slot - pos.entrySlot;
      const sellShare = flow.buy + flow.sell > 0 ? flow.sell / (flow.buy + flow.sell) : 0;

      const exit =
        gain >= P.takeProfit ||
        (pos.peakGain >= P.trailArmGain && gain <= pos.peakGain - P.trailDrop) ||
        gain <= P.stopLoss ||
        t.creatorSold ||
        (age >= P.softTimeSlots && gain < P.softTimeMinGain) ||
        age >= P.hardTimeSlots ||
        (sellShare >= P.flowFlipSellShare && flow.sell >= P.flowFlipMinSellSol && gain < P.flowFlipMaxGain);

      if (exit) {
        orders.push({
          side: 'sell',
          mint,
          token_amount: holding.token_amount,
          max_slippage_bps: P.sellSlippageBps,
        });
        ordered.add(mint);
        closedMints.add(mint);
        positions.delete(mint);
      }
    }

    // ---- entries / adds ----
    const fallbackLevel =
      tradedMints.size >= P.guardrailTarget ? 0 : elapsed >= P.fallback2Slots ? 2 : elapsed >= P.fallback1Slots ? 1 : 0;
    const maxAge = P.maxAgeSlots * (fallbackLevel === 2 ? 6 : fallbackLevel === 1 ? 3 : 1);
    const minBuyers = fallbackLevel === 2 ? 3 : fallbackLevel === 1 ? 4 : P.minBuyers;
    const minReal = fallbackLevel >= 1 ? 0.8 : P.minRealSol;
    const minFlowShare = fallbackLevel === 2 ? 0.55 : fallbackLevel === 1 ? 0.62 : P.minFlowBuyShare;
    const minFlowBuy = fallbackLevel >= 1 ? 0.5 : P.minFlowBuySol;

    // hard risk brake: deep in drawdown, protect what is left (guardrail cap is 50%)
    const entriesAllowed = drawdown < 0.35;
    let committed = state.committedPositionCount();
    let freeCash = Number(state.freeCashLamports()) / SOL;

    if (entriesAllowed) {
      // rank candidates by fresh buy flow: the sharpest launch first
      const candidates: Array<{ mint: string; score: number; isAdd: boolean }> = [];
      // entries only on a fresh trade this batch: a stale signal is a different trade
      for (const mint of touched) {
        const t = tracks.get(mint);
        if (t === undefined) continue;
        if (ordered.has(mint) || closedMints.has(mint) || pendingMints.has(mint)) continue;
        const curve = state.curves.get(mint);
        if (curve === undefined || curve.complete) continue;
        const holding = state.positions.has(mint);
        const flow = flowStats(t);
        if (holding) {
          const pos = positions.get(mint);
          const gain = gainOf(state, mint);
          if (pos === undefined || gain === null) continue;
          if (pos.adds >= P.maxAdds || batch.slot - pos.lastAddSlot < P.addCooldownSlots) continue;
          if (gain < P.addMinGain || gain > P.addMaxGain) continue;
          if (flow.buy < minFlowBuy || flow.buyShare < minFlowShare) continue;
          candidates.push({ mint, score: flow.buy, isAdd: true });
          continue;
        }
        if (t.createdSlot === null) continue; // only coins whose birth we saw
        if (batch.slot - t.createdSlot > maxAge) continue;
        if (t.trades < P.minTrades || t.buyers.size < minBuyers) continue;
        if (t.creatorSold) continue;
        if (t.firstBuySol !== null && t.firstBuySol > P.maxFirstBuySol && fallbackLevel === 0) continue;
        const realSol = Number(curve.real_quote_reserves) / SOL;
        if (realSol < minReal || realSol > P.maxRealSol) continue;
        if (t.createPrice !== null && t.createPrice > 0 && t.lastPrice / t.createPrice > P.maxPriceMultiple) continue;
        if (t.buySol <= 0 || t.sellSol > P.maxSellShareOfBuys * t.buySol) continue;
        if (flow.buy < minFlowBuy || flow.buyShare < minFlowShare) continue;
        if (fallbackLevel === 0 && momentum(t, batch.slot) < P.minMomentum) continue;
        candidates.push({ mint, score: flow.buy * flow.buyShare, isAdd: false });
      }
      candidates.sort((a, b) => b.score - a.score);

      for (const c of candidates) {
        if (orders.length >= state.hello.caps.max_orders_per_batch) break;
        if (!c.isAdd && committed >= state.hello.caps.max_open_positions) continue;
        const maxBuySol = Number(state.maxBuyLamports(c.mint)) / SOL;
        const sizeSol = Math.min(P.sizeCapSol, P.sizeCapShareOfMaxBuy * maxBuySol, freeCash * 0.3);
        if (sizeSol < P.minOrderSol) continue;
        orders.push({
          side: 'buy',
          mint: c.mint,
          quote_lamports: BigInt(Math.floor(sizeSol * SOL)),
          max_slippage_bps: P.buySlippageBps,
        });
        ordered.add(c.mint);
        freeCash -= sizeSol;
        if (!c.isAdd) {
          committed += 1;
          positions.set(c.mint, { entrySlot: batch.slot, peakGain: 0, adds: 0, lastAddSlot: batch.slot });
        } else {
          const pos = positions.get(c.mint);
          if (pos !== undefined) {
            pos.adds += 1;
            pos.lastAddSlot = batch.slot;
          }
        }
      }
    }

    return orders;
  },
});
