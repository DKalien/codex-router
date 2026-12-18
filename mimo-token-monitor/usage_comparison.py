"""按同一标准 API 美元等值比较实际扣减和不同速度下的套餐预算。"""

from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal as D

from usage_analysis import DEFAULT_MULTIPLIERS
from usage_history import DAY, OFFICIAL, SUPER, WLB
from usage_speed import ChargeTotals, weighted_api
from usage_value import PLANS, PLUS, PRO, WEEKS, conversion, third_charges


@dataclass
class Comparison:
    provider: str
    speed: str
    price: tuple | None
    basis: str
    use: D | None = None
    monthly: tuple | None = None
    balance: tuple | None = None
    rank: int | None = None
    charges: ChargeTotals | None = None


def _windows(report):
    # 同一套餐仅取一个可靠周段，补查的会话仅作兜底。
    windows = {}
    for p in sorted(report.periods, key=lambda p: (p.end.source == "history", -p.end.at)):
        end = p.end
        if (end.provider != OFFICIAL or end.seconds != 7 * DAY or end.plan not in PLANS
                or end.plan in windows):
            continue
        sample = p.attribution()
        if sample.capacity(end) and weighted_api(sample.events):
            windows[end.plan] = (p, sample)
    return windows


def _plan(plan, speed, windows, cfg):
    key = "pro" if plan == PRO else "plus"
    use = cfg[key + "_use"]
    ratio = D(1)
    note = ""
    window = windows.get(plan)
    if not window and plan == PLUS and PRO in windows:
        window = windows[PRO]
        ratio = cfg["plus_ratio"] / 100
        note = f"按 Pro 的 {cfg['plus_ratio']:g}% 试算 · "
    if window:
        p, sample = window
        amounts = weighted_api(sample.events, speed)
        if amounts and amounts[0] > 0:
            monthly = tuple(x * 100 / sample.debit * WEEKS * ratio for x in amounts)
            fee = cfg[key] * cfg["usd"] * cfg["share"] / 100
            price = tuple(fee * 100 / x * 100 / use for x in reversed(monthly))
            if p.end.source == "history":
                note += "补查 · "
            note += "同速实测" if all(e.speed == speed for e in sample.events) else "速度折算"
            note += f" · 周归属 {sample.debit:g}/{p.debit:g} 点"
            return Comparison(plan, speed, price, note, use, monthly)
    return Comparison(plan, speed, None, "可计价周样本不足", use)


def _actual(report, rates, cfg):
    groups = defaultdict(ChargeTotals)
    amounts = defaultdict(D)
    currencies = defaultdict(set)
    supplements = {}
    for e, unit, charge, _ in third_charges(report, rates, lambda e: e.speed, supplements=supplements):
        factor = conversion(e.provider, unit, cfg)
        if charge is None or factor is None:
            continue
        key = e.provider, e.speed
        if groups[key].add(e, charge, supplements.get(id(e), D(0))):
            amounts[key] += charge * factor
            currencies[key].add(unit)
    result = {}
    for key, totals in groups.items():
        if totals.ratios():
            provider, speed = key
            use = cfg["wlb_use"] if provider == WLB else None
            price = tuple(amounts[key] * 100 / x for x in (totals.high, totals.low))
            comparable = currencies[key] in ({"USD"}, {"额度"})
            result[key] = Comparison(provider, speed, price, f"净实扣 · {totals.count} 笔", use,
                                     charges=totals if comparable else None)
    return result


def comparison_rows(report, rates, cfg):
    windows = _windows(report)
    actual = _actual(report, rates, cfg)
    result = []
    for speed in ("standard", "fast"):
        rows = [_plan(plan, speed, windows, cfg) for plan in PLANS]
        for provider, unit in ((WLB, "额度"), (SUPER, "USD")):
            row = actual.get((provider, speed))
            if not row:
                multiplier = DEFAULT_MULTIPLIERS[provider, unit]
                price = multiplier * 100 * conversion(provider, unit, cfg)
                row = Comparison(provider, speed, (price, price), f"默认 {multiplier}× 试算",
                                 cfg["wlb_use"] if provider == WLB else None)
            rows.append(row)
        base = rows[-1].price
        ranks = {}
        for row in sorted(rows, key=lambda r: r.price[1] if r.price else D("Infinity")):
            if row.price:
                row.rank = ranks.setdefault(row.price[1], len(ranks) + 1)
                if row.use is not None:
                    row.balance = tuple(x * row.use / y for x, y in zip(row.price, reversed(base)))
            result.append(row)
    result.extend(row for row in actual.values() if row.speed not in ("standard", "fast"))
    return result
