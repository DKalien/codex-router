"""逐笔按线路、模型和速度汇总。扣减先在完整账单内归属，再按界面条件筛选。"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal as D

from usage_analysis import ASTRA, MIN_PERCENT, cost, rate_key, reference_rate
from usage_events import SPEED_LABELS
from usage_history import DAY, LABELS, OFFICIAL, SUPER
from usage_value import Bucket, LABEL, PLANS, PRO, WEEKS, conversion, third_charges


# ChatGPT 订阅的 Fast / Standard 内含用量倍率。用于计费推断和混合周窗口分摊。
# https://learn.chatgpt.com/docs/pricing?codex-pricing-speed=fast
FAST_USAGE = {
    **dict.fromkeys((*ASTRA, "gpt-6.2-sol"), D(2)),
    **dict.fromkeys(("gpt-6.1-sol", "gpt-6.1-terra", "gpt-6-astra", "gpt-6-sol", "gpt-6-luna"), D("2.5")),
}


def _multiplier(model, speed):
    if speed == "standard":
        return D(1)
    return FAST_USAGE.get(model) if speed == "fast" else None


def official_billing(model, speed, plan):
    """展示相对标准速度的套餐用量倍率，不据此生成扣款。"""
    if model == "codex-auto-review":
        return "免费"
    if plan not in PLANS:
        return "套餐未定"
    multiplier = _multiplier(model, speed)
    return f"{SPEED_LABELS[speed]} {multiplier}×" if multiplier else "无法推断"


@dataclass
class ChargeTotals:
    paid: D = D(0)
    extra: D = D(0)
    low: D = D(0)
    high: D = D(0)
    count: int = 0

    def add(self, event, charge, extra):
        prices = reference_rate(rate_key(event, "USD"))
        if prices and event.total and not event.failed:
            low, high = cost(event, prices)
            self.low += low
            self.high += high
            self.paid += charge
            self.extra += extra
            self.count += 1
            return True
        return False

    def ratios(self, base=False):
        if self.low <= 0 or self.paid <= 0:
            return None
        amount = self.paid - self.extra if base else self.paid
        return amount / self.high, amount / self.low


@dataclass
class SpeedRow:
    provider: str
    model: str
    speed: str
    unit: str
    plan: str = ""
    sources: Counter = field(default_factory=Counter)
    responses: Counter = field(default_factory=Counter)
    changed: int = 0
    failed: int = 0
    missing: int = 0
    successful: int = 0
    incoming: int = 0
    outgoing: int = 0
    cache_input: int = 0
    read: int = 0
    cache_missing: int = 0
    quota: D | None = None
    priced: Bucket = field(default_factory=Bucket)
    charges: ChargeTotals = field(default_factory=ChargeTotals)
    notes: set = field(default_factory=set)

    @property
    def label(self):
        if self.provider == OFFICIAL:
            if self.model == "codex-auto-review":
                return "官方"
            return LABEL.get(self.plan, "官方 " + (self.plan or "未定套餐"))
        return LABELS[self.provider]

    @property
    def tokens(self):
        return self.incoming + self.outgoing

    @property
    def hit(self):
        return D(self.read) / self.cache_input if self.cache_input else None

    @property
    def billing_inference(self):
        if self.provider != OFFICIAL or not self.successful:
            return "—"
        return official_billing(self.model, self.speed, self.plan)

    def observe(self, e):
        self.sources[e.speed_source] += 1
        self.responses[e.response_speed] += 1
        if (e.requested_speed in ("fast", "standard") and e.response_speed in ("fast", "standard")
                and e.requested_speed != e.response_speed):
            self.changed += 1
        if e.failed:
            self.failed += 1
        elif not e.total:
            self.missing += 1
        else:
            self.successful += 1
            self.incoming += e.incoming
            self.outgoing += e.outgoing
            if e.read is None:
                self.cache_missing += 1
            else:
                self.cache_input += e.incoming
                self.read += e.read

    @property
    def per_hundred(self):
        return D(100) / self.priced.unit_cost if self.priced.unit_cost else None

    @property
    def allocated(self):
        return "周额度按模型和速度分摊" in self.notes or "已对账分摊" in self.notes

    def account(self, debit, tokens, count, factor):
        self.quota = (self.quota or D(0)) + debit
        if factor is not None:
            self.priced.add(tokens, debit * factor, count)


def weighted_api(events, target="standard"):
    """按模型逐笔折算标准 API 美元，用套餐速度倍率加权，不叠加代际优惠。"""
    if not events:
        return None
    low = high = D(0)
    for event in events:
        multiplier = _multiplier(event.model, event.speed)
        target_factor = _multiplier(event.model, target)
        prices = reference_rate(rate_key(event, "USD"))
        if not prices or not multiplier or not target_factor or event.failed or not event.total:
            return None
        a, b = cost(event, prices)
        multiplier /= target_factor
        low += a * multiplier
        high += b * multiplier
    return low, high


def _weight(event, cfg):
    """只分配相对权重，不把 API 美元当作周额度。"""
    multiplier = _multiplier(event.model, event.speed)
    if multiplier is None:
        return None
    prices = reference_rate(rate_key(event, "USD"))
    if not prices:
        return None
    low, high = cost(event, prices)
    if low != high or low <= 0:
        return None
    # 两代 Astra 的 API 价相同，但套餐内含用量不同。
    if event.model == ASTRA[1]:
        multiplier /= cfg["astra"]
    return low * multiplier


def _weekly_factor(plan, cfg):
    if plan not in PLANS:
        return None
    key = "pro" if plan == PRO else "plus"
    fee = cfg["usd"] * cfg[key] * cfg["share"] / 100
    return fee / (WEEKS * cfg[key + "_use"])


def _weekly_intervals(report):
    """按连续周段取实时明细，不能同时加上五小时窗口或本地历史。"""
    detail = [p for p in report.intervals if p.end.provider == OFFICIAL and p.end.seconds == 7 * DAY
              and p.end.source != "history" and p.start.at < p.end.at]
    detail.sort(key=lambda p: p.end.at)
    pos = 0
    for window in sorted(report.periods, key=lambda p: p.end.at):
        end = window.end
        if end.provider != OFFICIAL or end.seconds != 7 * DAY or end.source == "history":
            continue
        parts = []
        while pos < len(detail) and detail[pos].end.at <= end.at:
            part = detail[pos]
            pos += 1
            if part.start.at >= window.start.at:
                parts.append(part)
        yield window, parts or [window]


def _debit_batches(parts):
    """累计到下次周额度跳变，末尾尚未跳变的请求等待后续采样。"""
    pending = []
    for part in parts:
        pending.extend(part.events)
        if part.debit > 0:
            yield pending, part.debit
            pending = []
    if pending:
        yield pending, None


def _allocate(events, debit, cfg):
    """只分摊已经发生的扣减。价格不全的混合批次保持未拆清。"""
    batches = defaultdict(list)
    for e in events:
        if e.failed or not e.total:
            return []
        batches[e.model, e.speed].append(e)
    if not batches:
        return []
    if len(batches) == 1:
        return [(next(iter(batches)), events, debit, "同组周窗口")]
    weights = {}
    for key, events in batches.items():
        values = [_weight(e, cfg) for e in events]
        if None in values:
            return []
        weights[key] = sum(values)
    full = sum(weights.values())
    result = []
    remaining = debit
    for key, events in batches.items():
        share = debit * weights[key] / full if len(result) + 1 < len(batches) else remaining
        result.append((key, events, share, "周额度按模型和速度分摊"))
        remaining -= share
    return result


def _official(report, cfg, get):
    seen = set()
    for window, parts in _weekly_intervals(report):
        plan = window.end.plan
        rows = {}
        for e in window.events:
            row = get(e, "百分点", plan)
            rows[e.model, e.speed] = row
            row.observe(e)
            seen.add(id(e))
        groups = defaultdict(Bucket)
        reasons = defaultdict(set)
        valid = window.end.reset and window.end.reset > window.end.at
        for batch, debit in _debit_batches(parts):
            allocations = _allocate(batch, debit, cfg) if valid and debit else []
            if not allocations:
                reason = "等待周额度变化" if valid and debit is None else "周区间未拆清"
                for e in batch:
                    rows[e.model, e.speed].notes.add(reason)
                continue
            for key, events, share, basis in allocations:
                groups[key].add(sum(e.total for e in events), share, len(events))
                reasons[key].add(basis)
        # 跨窗口分别检查门槛，仅将合格区间的人民币成本及对应 Token 汇总。
        factor = _weekly_factor(plan, cfg)
        reliable = bool(window.capacity())
        for key, b in groups.items():
            row = rows[key]
            row.notes.update(reasons[key])
            active = factor
            if factor is None:
                row.notes.add("缺少套餐价格")
            if not reliable or b.paid < MIN_PERCENT:
                row.notes.add(f"部分周段不足 {MIN_PERCENT} 个百分点" if b.paid < MIN_PERCENT else "周窗口覆盖不足")
                active = None
            row.account(b.paid, b.tokens, b.count, active)
    for e in report.events:
        if e.provider == OFFICIAL and id(e) not in seen:
            row = get(e, "百分点")
            row.observe(e)
            if e.free_review:
                row.notes.add("套餐内自动审查免费")
                if e.total and not e.failed:
                    row.account(D(0), e.total, 1, D(0))
            else:
                row.notes.add("无实时周快照覆盖")


def speed_rows(report, rates, cfg):
    groups = {}

    def get(e, unit, plan=""):
        key = e.provider, e.model, e.speed, unit, plan
        if key not in groups:
            groups[key] = SpeedRow(*key)
        return groups[key]

    _official(report, cfg, get)
    supplements = {}
    for e, unit, charge, reason in third_charges(report, rates, lambda e: e.speed, supplements=supplements):
        row = get(e, unit)
        row.observe(e)
        if e.failed or not e.total:
            continue
        row.notes.add(reason or "无快照覆盖")
        if charge is not None:
            row.charges.add(e, charge, supplements.get(id(e), D(0)))
            row.account(charge, e.total, 1, conversion(e.provider, unit, cfg))
    return sorted(groups.values(), key=lambda r: (r.model != ASTRA[1], r.model, r.provider != OFFICIAL,
                  r.provider == SUPER, r.plan, r.unit, tuple(SPEED_LABELS).index(r.speed)))
