"""按实际账单、Token 明细和官方周窗口折算人民币。固定样本不写入用量历史。"""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from usage_analysis import ASTRA, MILLION, MIN_PERCENT, cost, default_rate, parse_rate, rate_key, reference_rate
from usage_events import Event
from usage_history import DAY, OFFICIAL, SUPER, WLB

D = Decimal
PRO = "prolite"
PLUS = "plus"
PLANS = (PRO, PLUS)
LABEL = {PRO: "官方 Pro", PLUS: "官方 Plus", WLB: "WLB", SUPER: "SuperGPT"}
# 键、表单名称、默认值、允许的最小值、最大值。比例均按百分数输入。
SETTINGS = (
    ("usd", "官方汇率（元 / 美元）", "6.7057", .0001, 100),
    ("pro", "Pro 月费（美元）", "100", .01, 10000),
    ("plus", "Plus 月费（美元）", "20", .01, 10000),
    ("share", "月费分摊给 Codex（%）", "100", 0, 100),
    ("pro_use", "Pro 周额度利用率（%）", "100", .01, 100),
    ("plus_use", "Plus 周额度利用率（%）", "100", .01, 100),
    ("plus_ratio", "Plus 用量占 Pro 的比例（试算 %）", "10", .01, 100),
    ("astra", "6.3 / 6.2 套餐内含用量倍数", "3", .01, 100),
    ("wlb_paid", "WLB 实付（元）", "73.15", .01, 1000000),
    ("wlb_quota", "WLB 购买总额度", "522.86", .01, 10000000),
    ("wlb_use", "WLB 有效期使用率（%）", "100", .01, 100),
    ("super", "SuperGPT 余额 1 美元实付（元）", "1", .0001, 100),
)


def plan_settings(saved=None):
    saved = saved if isinstance(saved, dict) else {}
    result = {}
    for key, label, default, low, high in SETTINGS:
        try:
            val = D(str(saved.get(key, default)))
            if val.is_finite() and D(str(low)) <= val <= D(str(high)):
                result[key] = val
                continue
        except InvalidOperation:
            pass
        raise ValueError(f"{label} 应在 {low} 至 {high} 之间。")
    return result


def conversion(provider, unit, cfg):
    if provider == WLB and unit == "额度":
        return cfg["wlb_paid"] / cfg["wlb_quota"] * 100 / cfg["wlb_use"]
    if provider == SUPER and unit in ("USD", "CNY"):
        return cfg["super"] if unit == "USD" else D(1)
    return None


def stage_of(e):
    if e.read is None:
        return "unknown"
    if e.read > 0:
        return "reuse"
    # 旧日志零命中也可能是失效或跨线路的续轮，不能直接算成首次加载。
    return e.stage if e.stage in ("load", "miss") else "unknown"


@dataclass
class Bucket:
    count: int = 0
    tokens: int = 0
    paid: Decimal = D(0)
    spread: Decimal = D(0)

    def add(self, tokens, paid, count=1, spread=D(0)):
        self.count += count
        self.tokens += tokens
        self.paid += paid
        self.spread += spread

    @property
    def high_cost(self):
        return (self.paid + self.spread) * MILLION / self.tokens if self.tokens else None

    @property
    def unit_cost(self):
        return self.paid * MILLION / self.tokens if self.tokens else None


@dataclass
class ValueRow:
    provider: str
    model: str
    total: Bucket = field(default_factory=Bucket)
    phases: dict = field(default_factory=lambda: defaultdict(Bucket))
    notes: set = field(default_factory=set)
    incoming: int = 0
    read: int = 0
    skipped: int = 0
    capacity: Decimal | None = None
    unit: str = ""

    @property
    def hit(self):
        return D(self.read) / self.incoming if self.incoming else None

    @property
    def per_hundred(self):
        return D(100) / self.total.unit_cost if self.total.unit_cost else None

    def add(self, phase, incoming, outgoing, read, paid, count=1, spread=D(0)):
        self.total.add(incoming + outgoing, paid, count, spread)
        self.phases[phase].add(incoming + outgoing, paid, count, spread)
        if read is not None:
            self.incoming += incoming
            self.read += read


# 2026-12-14 各十轮，按阶段汇总。扣减已经包含 WLB 20% 补扣，排除同期额外会话。
# 笔数、输入、输出、缓存读取、实扣。6.2 为 12-07 至 12-13 的历史匹配样本，按倍率回算。
BENCHMARK = {
    WLB: {
        "load": (1, 109826, 263, 0, "1.0669536"),
        "reuse": (9, 1000381, 2082, 997504, "0.60635712"),
    },
    SUPER: {
        "load": (1, 109827, 167, 0, "0.1770592"),
        "reuse": (9, 999661, 1506, 995712, "0.09802336"),
    },
}
HISTORY_62 = {
    WLB: (50, 10299755, 21982, 8888704, "15.7231696"),
    SUPER: (248, 34948487, 262201, 29035382, "70.2445864"),
}
PRO_WEEK = D(89852693) / D("0.20")
WEEKS = D(365) / 84


def _baseline(cfg):
    for provider, phases in BENCHMARK.items():
        unit = "额度" if provider == WLB else "USD"
        factor = conversion(provider, unit, cfg)
        row = ValueRow(provider, ASTRA[1], unit=unit)
        for phase, (count, incoming, outgoing, read, paid) in phases.items():
            row.add(phase, incoming, outgoing, read, D(paid) * factor, count)
        row.notes.add("10 轮实扣，含首次加载")
        yield row
        count, incoming, outgoing, read, amount = HISTORY_62[provider]
        row = ValueRow(provider, ASTRA[0], unit=unit)
        multiplier = D("1.2") if provider == WLB else D("0.2")
        row.add("unknown", incoming, outgoing, read, D(amount) * multiplier * factor, count)
        row.notes.add("6.2 历史样本按倍率回算，未分阶段")
        yield row


def _weekly(report):
    """每个套餐和模型取最近一段可靠周窗口，不拼接重置或不同来源。"""
    windows = {}
    for period in sorted(report.periods, key=lambda p: (p.end.source == "history", -p.end.at)):
        end = period.end
        if end.provider != OFFICIAL or end.seconds != 7 * DAY or end.plan not in PLANS:
            continue
        sample = period.attribution()
        if not sample.capacity(end):
            continue
        usage = defaultdict(int)
        for e in sample.events:
            if e.total and not e.failed:
                usage[e.model] += e.total
        for model, tokens in usage.items():
            if tokens * 10 < sample.tokens * 9:
                continue
            key = (end.plan, model)
            if key not in windows:
                source = f"周窗口估算，已归属 {sample.debit.normalize():f} 个百分点"
                if len(usage) > 1:
                    source += "，含其他模型"
                windows[key] = (D(tokens) * 100 / sample.debit, source, sample)
    return windows


def _estimate_window(plan, model, windows, cfg):
    """先找同一套餐实测，Plus 缺测时按同一模型的 Pro 估值折算。"""
    if (plan, model) in windows:
        return windows[plan, model]
    if model in ASTRA:
        other = ASTRA[1] if model == ASTRA[0] else ASTRA[0]
        ratio = 1 / cfg["astra"] if model == ASTRA[0] else cfg["astra"]
        if (plan, other) in windows:
            return windows[plan, other][0] * ratio, "按另一代 Astra 周窗口折算", None
    if plan == PLUS:
        base, source, _ = _estimate_window(PRO, model, windows, cfg)
        if base:
            note = f"Plus 试算 · Pro 的 {cfg['plus_ratio'].normalize():f}%"
            return base * cfg["plus_ratio"] / 100, note + "，" + source, None
    if model in ASTRA:
        if model == ASTRA[1]:
            return PRO_WEEK, "12-14 Pro 样本", None
        return PRO_WEEK / cfg["astra"], "12-14 Pro 样本，按用量倍数折算", None
    return None, "缺少该模型的独立周用量", None


def _split_official(row, events):
    """按同一组请求的标准价权重分摊固定月费，保证阶段合计与月费相等。"""
    weights = defaultdict(Bucket)
    for e in events:
        stage = stage_of(e)
        prices = reference_rate(rate_key(e, "USD"))
        if not prices or stage == "unknown":
            return
        low, high = cost(e, prices)
        if low != high:
            return
        weights[stage].add(e.total, low)
    full = sum(b.paid for b in weights.values())
    tokens = sum(b.tokens for b in weights.values())
    if not full or not tokens:
        return
    for stage, b in weights.items():
        row.phases[stage].add(row.capacity * b.tokens / tokens, row.total.paid * b.paid / full, b.count)
    row.notes.add("阶段按 API 权重试算")


def _official_rows(windows, models, cfg, benchmark):
    for model in models:
        for plan in PLANS:
            row = ValueRow(plan, model)
            week, source, period = _estimate_window(plan, model, windows, cfg)
            row.notes.add(source)
            if week is not None:
                tier = "pro" if plan == PRO else "plus"
                month_fee = cfg["usd"] * cfg[tier] * cfg["share"] / 100
                row.capacity = week * WEEKS * cfg[tier + "_use"] / 100
                row.total.add(row.capacity, month_fee, 0)
                events = []
                if period:
                    events = [e for e in period.events if e.model == model and e.total and not e.failed]
                    row.total.count = len(events)
                    row.incoming = sum(e.incoming for e in events if e.read is not None)
                    row.read = sum(e.read or 0 for e in events)
                if benchmark and model == ASTRA[1]:
                    # 以两家相同任务的合计结构试算，不把第三方 Token 写进官方用量。
                    events = [Event(0, OFFICIAL, model, inp, out, inp + out, read, 0, stage=stage)
                              for phases in BENCHMARK.values()
                              for stage, (_, inp, out, read, _) in phases.items()]
                _split_official(row, events)
            yield row


def third_charges(report, rates, group_key, *, supplements=None):
    """先对账再分组。返回事件、原始单位、可归属净扣减或 None、依据。"""
    seen = set()
    currencies = {p.end.unit for p in report.periods if p.end.provider == SUPER}
    super_unit = next(iter(currencies), "USD") if len(currencies) <= 1 else ""

    intervals = report.billing_periods(rates, True)
    # WLB 的两个窗口含同一批事件，优先取已结清的周窗口。日窗口仅补齐漏掉的事件。
    for p in sorted((p for p in intervals if p.end.provider != OFFICIAL and p.events),
                    key=lambda p: (bool(p.pending), -p.end.seconds)):
        rows = [e for e in p.events if id(e) not in seen]
        if not rows:
            continue
        seen.update(id(e) for e in rows)
        if p.settlements and not p.pending and len(rows) == len(p.events):
            # 同一采样可同时包含失败请求与已精确结清的成功请求。
            paid = [e for e in rows if not e.failed and e.total]
            if (len(paid) == len(p.settlements) and all(id(e) in p.settlements for e in paid)
                    and abs(sum(sum(v) for v in p.settlements.values()) - p.attributed_debit) <= D("1e-8")):
                for e in rows:
                    parts = p.settlements.get(id(e))
                    if parts and supplements is not None:
                        supplements[id(e)] = parts[1]
                    yield e, p.end.unit, sum(parts) if parts else None, "已对账分摊" if parts else "失败或缺用量"
                continue
        valid = (len(rows) == len(p.events) and not p.failed and all(e.total for e in rows) and
                 p.attributed_debit > 0 and not p.pending and
                 (p.end.provider != WLB or (p.end.reset and p.end.reset > p.end.at)))
        unit = p.end.unit
        # 补扣与同组实扣记在同一笔，跨组时按原有分摊比例拆分。
        if valid and supplements is not None and p.settled_later:
            supplements[id(rows[0])] = p.settled_later
        if valid and len(rows) == 1:
            yield rows[0], unit, p.attributed_debit, "单笔区间实扣"
            continue
        if valid and len({(e.model, group_key(e)) for e in rows}) == 1:
            # 整段同模型、同一分组，实际总额可直接归属。各笔只参与 Token 统计。
            for i, e in enumerate(rows):
                yield e, unit, p.attributed_debit if i == 0 else D(0), "同组区间实扣"
            continue
        if valid:
            try:
                bounds = p.expected(rates)
            except ValueError:
                bounds = None
            if bounds and bounds[0] == bounds[1] and bounds[0] > 0 and abs(bounds[0] - p.attributed_debit) <= D("1e-8"):
                remaining = p.attributed_debit
                for i, e in enumerate(rows):
                    key = rate_key(e, unit)
                    raw = rates.get("|".join(key))
                    price = parse_rate(raw) if raw else default_rate(key)
                    charge = (cost(e, price)[0] * p.attributed_debit / bounds[0]
                              if i + 1 < len(rows) else remaining)
                    remaining -= charge
                    if supplements is not None and p.settled_later:
                        supplements[id(e)] = p.settled_later * charge / p.attributed_debit
                    yield e, unit, charge, "已对账分摊"
                continue
        for e in rows:
            yield e, unit, None, "含待补扣" if p.pending else "区间未拆清"
    for e in report.events:
        if e.provider in (WLB, SUPER) and id(e) not in seen:
            unit = "额度" if e.provider == WLB else super_unit
            yield e, unit, None, None


def _third_rows(report, rates, cfg):
    """优先用可归属的净实扣。跨模型、阶段或未对账时只作有标签的单价估算。"""
    groups = {}
    for e, unit, charge, reason in third_charges(report, rates, stage_of):
        row = groups.setdefault((e.provider, e.model, unit), ValueRow(e.provider, e.model, unit=unit))
        factor = conversion(e.provider, unit, cfg)
        if not e.total or e.failed:
            row.notes.add("失败或缺用量")
            row.skipped += 1
            continue
        if factor is None:
            row.notes.add("账户单位不确定")
            row.skipped += 1
            continue
        spread = D(0)
        if charge is None:
            key = rate_key(e, unit)
            raw = rates.get("|".join(key))
            try:
                prices = parse_rate(raw) if raw else default_rate(key)
            except ValueError:
                prices = None
            if not prices:
                row.notes.add("待设置单价")
                row.skipped += 1
                continue
            low, high = cost(e, prices)
            if low != high:
                row.notes.add("缓存缺项，区间估价")
                spread = (high - low) * factor
            if e.read is None:
                row.notes.add("读取明细不全")
            charge = low
            row.notes.add("手动价估算" if raw else "倍率估算")
        if reason:
            row.notes.add(reason)
        row.add(stage_of(e), e.incoming, e.outgoing, e.read, charge * factor, spread=spread)

    return list(groups.values())


def value_rows(report, rates, cfg, *, benchmark=False):
    if benchmark:
        third = list(_baseline(cfg))
        models = set(ASTRA)
        windows = {}
    else:
        third = _third_rows(report, rates, cfg)
        models = {e.model for e in report.events if e.model != "codex-auto-review"}
        windows = _weekly(report)
    rows = third + list(_official_rows(windows, models, cfg, benchmark))
    return sorted(rows, key=lambda r: (r.model not in ASTRA, r.model != ASTRA[1], r.model,
                                       r.total.unit_cost is None, bool(r.total.spread), r.total.unit_cost or 0, r.provider))
