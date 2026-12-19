"""按额度快照切分连续区间，比较同一批 Router 事件的用量和额度变化。"""

from bisect import bisect_right
from collections import defaultdict, deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from itertools import groupby
import sqlite3
import time

from usage_events import Event, read_events, supplement
from usage_history import DAY, OFFICIAL, SUPER, WLB, Sample, load_samples

MILLION = Decimal(1_000_000)
MIN_PERCENT = 5
FIVE_HOURS = 5 * 3600
MATCH_SECONDS = 5 * 60
ASTRA = ("gpt-6.2-astra", "gpt-6.3-astra")
# 每百万 Token 的标准 API 价格。顺序为普通输入、读取、写入（30 分钟）、输出。
API_PRICES = {
    **dict.fromkeys(ASTRA, ("8", "0.4", "10", "40")),
    "gpt-6-astra": ("10", "1", "12.5", "50"),
    "gpt-6.2-sol": ("2", "0.1", "2.5", "10"),
    "gpt-6.1-sol": ("2", "0.1", "2.5", "10"),
    "gpt-6.1-terra": ("1", "0.05", "1.25", "5"),
    "gpt-6-luna": ("0.1", "0.01", "0.125", "0.5"),
}
WLB_MULTIPLIER = Decimal("2.2")
WLB_LEGACY = Decimal("1.2")
DEFAULT_MULTIPLIERS = {(WLB, "额度"): WLB_MULTIPLIER, (SUPER, "USD"): Decimal("0.2")}
SUPPLEMENT_SECONDS = 15 * 60
SUPPLEMENT_EPSILON = Decimal("0.00000001")


def rate_key(event, unit):
    tier = "长" if (event.incoming or 0) > 272000 else "常规"
    return (event.provider, event.model, unit, tier)


def reference_rate(key, multiplier="1"):
    _, model, unit, tier = key
    if model not in API_PRICES or unit != "USD":
        return None
    prices = tuple(Decimal(x) * Decimal(multiplier) for x in API_PRICES[model])
    if tier == "长":
        return (*[v * 2 for v in prices[:3]], prices[3] * Decimal("1.5"))
    return prices


def default_rate(key):
    """仅对已知单位和模型套用线路倍率，手动单价已经包含倍率。"""
    provider, model, unit, tier = key
    multiplier = DEFAULT_MULTIPLIERS.get((provider, unit))
    if multiplier is not None:
        return reference_rate((provider, model, "USD", tier), multiplier)
    return None


def parse_rate(values):
    try:
        prices = tuple(Decimal(str(v).strip()) for v in values)
        if len(prices) == 4 and all(x.is_finite() and 0 <= x <= 10**9 and x.as_tuple().exponent >= -10
                                    for x in prices) and any(prices):
            return prices
    except (InvalidOperation, ValueError, TypeError):
        pass
    raise ValueError("请填写四项非负单价（最多十位小数），不能全部为零。")


def cost(event, prices):
    """缓存缺项的剩余输入按所有可能类别的最低、最高单价分别计算。"""
    normal, read, write, output = prices
    choices = [normal]
    if event.read is None:
        choices.append(read)
    if event.write is None:
        choices.append(write)
    rest = event.incoming - (event.read or 0) - (event.write or 0)
    known = (event.read or 0) * read + (event.write or 0) * write + event.outgoing * output
    return (known + rest * min(choices)) / MILLION, (known + rest * max(choices)) / MILLION


@dataclass
class Period:
    start: Sample
    end: Sample
    events: list[Event]
    reason: str = ""
    # 实扣保持原样。已匹配的同一笔补扣分别标在消费行和实际扣款行，汇总时抵消。
    settled_later: Decimal = Decimal(0)
    collected: Decimal = Decimal(0)
    pending: Decimal = Decimal(0)
    # 仅保存官方窗口内的正向跳变，回放历史时从原始快照重新构建。
    changes: list[tuple[float, Decimal]] = field(default_factory=list)
    idle_tokens: int = 0
    # 只写在对账副本中。逐笔保存匹配的即时扣减和后续补扣，避免跨速度或阶段均摊。
    settlements: dict[int, tuple[Decimal, Decimal]] = field(default_factory=dict)
    legacy_pending: Decimal = Decimal(0)

    @property
    def debit(self):
        delta = Decimal(str(self.end.value)) - Decimal(str(self.start.value))
        return -delta if self.end.provider == SUPER else delta

    @property
    def tokens(self):
        return sum(e.total or 0 for e in self.events)

    @property
    def missing(self):
        return sum(e.total is None for e in self.events)

    @property
    def failed(self):
        return sum(e.failed for e in self.events)

    @property
    def models(self):
        return sorted({e.model for e in self.events})

    def expected(self, rates):
        low = high = Decimal(0)
        if not self.events or self.missing == len(self.events):
            return None
        for event in self.events:
            if event.total is None:
                continue
            if event.provider == OFFICIAL:
                price = reference_rate(rate_key(event, "USD"))
            else:
                key = rate_key(event, self.end.unit)
                raw = rates.get("|".join(key))
                price = parse_rate(raw) if raw else default_rate(key)
            if id(event) in self.settlements:
                amount = sum(self.settlements[id(event)])
                low += amount
                high += amount
                continue
            if not price:
                return None
            a, b = cost(event, price)
            low += a
            high += b
        return low - self.legacy_pending, high - self.legacy_pending

    @property
    def attributed_debit(self):
        """按请求所属区间计算每百万实扣，未到账的补扣不计入。"""
        if self.end.provider == OFFICIAL:
            return self.attribution().debit
        return self.debit + self.settled_later - self.collected

    def attribution(self):
        """按正向跳变切批。相邻跳变之间的请求至多匹配一次。"""
        result = Attribution()
        pos = 0
        for at, debit in self.changes or [(self.end.at, self.debit)]:
            if debit <= 0:
                continue
            start = pos
            while pos < len(self.events) and self.events[pos].at <= at:
                pos += 1
            batch = self.events[start:pos]
            if self.end.seconds == FIVE_HOURS and batch:
                batch = [e for e in batch if at - e.at <= MATCH_SECONDS]
                if not batch:
                    result.unmatched.append((at, debit, "请求超出匹配时限"))
                    continue
            if not batch:
                result.unmatched.append((at, debit, "无匹配请求"))
            elif any(e.failed or not e.total for e in batch):
                result.unmatched.append((at, debit, "异常或缺用量"))
            else:
                result.events.extend(batch)
                result.debit += debit
        return result

    def compare(self, rates, tolerance):
        if self.start.at == self.end.at:
            return "等待下一次采样", None
        if not self.events:
            if self.collected:
                return "WLB 延迟补扣", (self.collected, self.collected)
            return ("有扣减，未找到请求" if self.debit else "无消耗"), None
        bounds = self.expected(rates)
        if bounds:
            shift = self.collected - self.settled_later - self.pending
            bounds = tuple(x + shift for x in bounds)
        verdict, bounds = self._judge(bounds, tolerance)
        if self.collected or self.settled_later:
            verdict = "补扣已匹配" if verdict == "误差内相符" else verdict + "，补扣已匹配"
        if self.pending:
            verdict = "即时扣减，待补扣" if verdict == "误差内相符" else verdict + "，待补扣"
        return verdict, bounds

    def _judge(self, bounds, tolerance):
        if self.missing:
            return f"{self.missing} 笔缺用量，仅计已知", bounds
        if bounds is None:
            return "待设置单价", None
        if self.failed:
            return "有异常请求，待核对", bounds
        if self.end.provider == WLB and (not self.end.reset or self.end.reset <= self.end.at):
            return "重置时间未知", bounds
        low, high = bounds
        if not self.debit and high:
            return "未见扣减，待复核", bounds
        margin = Decimal(str(tolerance)) / 100
        if self.debit < low * (1 - margin):
            return "扣减少于估算", bounds
        if self.debit > high * (1 + margin):
            return "扣减高于估算", bounds
        return ("误差内相符" if low == high else "缓存不全，区间相容"), bounds

    def capacity(self):
        """按当前区间真实模型组合折算，不预设套餐单价或固定倍数。"""
        if (self.end.provider != OFFICIAL or self.debit < MIN_PERCENT or not self.tokens
                or self.missing * 10 > len(self.events) or not self.end.reset or self.end.reset <= self.end.at):
            return None
        per_percent = self.tokens / float(self.debit)
        return round(100 * per_percent), round((100 - self.end.value) * per_percent)


@dataclass
class Attribution:
    events: list[Event] = field(default_factory=list)
    debit: Decimal = Decimal(0)
    unmatched: list[tuple[float, Decimal, str]] = field(default_factory=list)

    @property
    def tokens(self):
        return sum(e.total for e in self.events)

    def capacity(self, end):
        if self.debit >= MIN_PERCENT and end.reset and end.reset > end.at:
            return round(self.tokens * 100 / self.debit)
        return None


def _active_baseline(group):
    """五小时零用量时重置时间会随轮询滚动。保留首次扣减前的真实基线。"""
    first = group[0]
    if first.provider != OFFICIAL or first.seconds != FIVE_HOURS or first.value:
        return first
    last = group[-1]
    for i, sample in enumerate(group):
        if not sample.value:
            continue
        if not sample.reset or sample.reset <= sample.at:
            return first
        # 取预计起点前最后一笔零值，避免因上下游时钟略有偏差漏掉首笔。
        begin = sample.reset - FIVE_HOURS
        idx = max(0, bisect_right(group, begin, hi=i, key=lambda s: s.at) - 1)
        baseline = group[idx]
        if last.at - baseline.at > FIVE_HOURS:
            # 稀疏采样不能把空闲时间拼到下一个窗口。仅移动零值边界，不改原快照。
            return replace(baseline, at=last.at - FIVE_HOURS)
        return baseline
    return last if first.reset and last.reset and last.reset - first.reset > 90 else first


def _boundary(a, b):
    if (a.series, a.plan, a.unit, a.cap, a.source) != (b.series, b.plan, b.unit, b.cap, b.source):
        return "来源或套餐变更"
    if b.provider == SUPER:
        return "余额增加" if b.value > a.value else ""
    # 连续零值的预计重置时间可能一直前移，采样间隔超过 90 秒时也保留最近的零基线。
    if (a.provider == OFFICIAL and a.seconds == FIVE_HOURS and not a.value
            and a.reset and b.reset and a.reset > a.at and b.reset > b.at
            and abs(a.reset - a.at - FIVE_HOURS) <= 90
            and a.at - 90 <= b.reset - FIVE_HOURS <= b.at + 90 and b.at - a.at < FIVE_HOURS):
        return ""
    if ((a.reset is None) != (b.reset is None)
            or (a.reset and (a.reset <= b.at or abs(a.reset - b.reset) > 90))
            or b.value < a.value or b.at - a.at >= a.seconds):
        return "窗口重置或回退"
    return ""


def periods(events, points, *, individual=False):
    by_provider = defaultdict(list)
    for event in events:
        # 套餐额度不含免费审查。原始事件仍保留在 Report.events 中供用量统计。
        if not event.free_review:
            by_provider[event.provider].append(event)
    windows = defaultdict(list)
    for point in points:
        windows[point.provider, point.seconds, point.source == "history"].append(point)
    result = []
    for (provider, _, _), group in windows.items():
        rows = by_provider[provider]
        times = [e.at for e in rows]
        group.sort(key=lambda s: s.at)
        begin = 0
        first = previous = group[0]
        reason = ""
        for idx, point in enumerate([*group[1:], None], 1):
            changed = _boundary(previous, point) if point else ""
            separate = individual and first is not previous
            if point is None or changed or separate:
                samples = group[begin:idx]
                baseline = first if individual else _active_baseline(samples)
                left = bisect_right(times, baseline.at)
                selected = rows[left:bisect_right(times, previous.at)]
                period = Period(baseline, previous, selected, reason)
                if provider == OFFICIAL:
                    period.idle_tokens = sum(e.total or 0 for e in rows[bisect_right(times, first.at):left])
                    period.changes = [(b.at, Decimal(str(b.value)) - Decimal(str(a.value)))
                                      for a, b in zip(samples, samples[1:]) if b.value > a.value]
                # 隐藏历史重复快照及逐次视图的空闲区间，保留最新基线。
                if (point is None or period.debit or selected
                        or (not individual and first.source != "history"
                            and not (provider == OFFICIAL and first.seconds == FIVE_HOURS
                                     and not previous.value and baseline.at == previous.at))):
                    result.append(period)
                begin = idx if changed else idx - 1
                first, reason = (point if changed else previous), changed
            previous = point
    return sorted(result, key=lambda p: p.end.at, reverse=True)


def _wlb_bases(period, rates):
    """仅用明细完整、适用默认倍率的成功请求推断即时扣减。"""
    if not period.end.reset or period.end.reset <= period.end.at:
        return None
    amounts = []
    for event in period.events:
        if event.failed and event.total is None:
            continue
        if event.failed or None in (event.total, event.read, event.write):
            return None
        key = rate_key(event, period.end.unit)
        prices = default_rate(key)
        if not prices:
            return None
        raw = rates.get("|".join(key))
        if raw:
            try:
                if parse_rate(raw) != prices:
                    return None
            except ValueError:
                return None  # 保留给对账表报告单价错误。
        amounts.append((event, cost(event, prices)[0] / WLB_MULTIPLIER))
    if period.failed and not amounts:
        return None
    return amounts


def _matching_spans(candidates, extra, factor):
    """正金额滑动求和，枚举所有符合绝对误差的连续批次。"""
    if extra <= SUPPLEMENT_EPSILON:
        return
    left = 0
    total = Decimal(0)
    for right, (_, _, amount) in enumerate(candidates):
        total += amount * factor
        while left <= right and total > extra + SUPPLEMENT_EPSILON:
            total -= candidates[left][2] * factor
            left += 1
        if left <= right and abs(total - extra) <= SUPPLEMENT_EPSILON:
            yield left, right + 1


def _supplement_match(waiting, doubled, debit, base, unconfirmed):
    # 同一快照可含新请求。仅旧补扣沿用按队首结清的规则。
    options = []
    for candidates, factor, immediate in (
        (waiting, WLB_MULTIPLIER - 1, 1),
        (waiting, WLB_LEGACY - 1, 1),
        (doubled, Decimal(1), 2),
    ):
        modes = (immediate,)
        if base and immediate == 1:
            modes += (WLB_LEGACY, WLB_MULTIPLIER)
        for mode in modes:
            extra = debit - base * mode
            for start, end in _matching_spans(candidates, extra, factor):
                if factor == WLB_LEGACY - 1:
                    if start or any(id(p) in unconfirmed for p, _, _ in candidates[:end]):
                        continue
                if options:
                    return None
                options.append((candidates, start, end, factor, mode))
    return options[0] if len(options) == 1 else None


def _reconcile_wlb(group, intervals, rates, as_of):
    waiting, doubled = [], []
    unconfirmed = set()
    legacy_batches = set()
    for period in intervals:
        for candidates in (waiting, doubled):
            candidates[:] = [item for item in candidates
                             if period.end.at - item[0].end.at <= SUPPLEMENT_SECONDS]
        amounts = _wlb_bases(period, rates)
        if amounts is None or not period.debit:
            continue
        base = sum((amount for _, amount in amounts), Decimal(0))
        mode = next((m for m in (1, WLB_LEGACY, WLB_MULTIPLIER, 2)
                     if abs(period.debit - base * m) <= SUPPLEMENT_EPSILON), None)
        if mode is None:
            match = _supplement_match(waiting, doubled, period.debit, base, unconfirmed)
            if not match:
                # 快照边界可能跨过请求结束，或本批夹有无法拆清的旧扣款。
                # 仅保留为新规则候选，不预记待扣，不用其推断 0.2 倍补扣。
                if base and not period.failed and all(e.model in ASTRA for e, _ in amounts):
                    unconfirmed.add(id(period))
                    waiting.extend((period, e, amount) for e, amount in amounts if amount)
                continue
            candidates, start, end, factor, mode = match
            if factor == WLB_LEGACY - 1:
                legacy_batches.add(id(period))
                legacy_batches.update(id(p) for p, _, _ in candidates[start:end])
            for origin, event, amount in candidates[start:end]:
                due = amount * factor
                origin.settled_later += due
                period.collected += due
                if event is not None:
                    origin.settlements[id(event)] = (amount, due)
            del candidates[start:end]
            group.collected += period.collected
        if any(e.model not in ASTRA for e, _ in amounts):
            continue
        if mode == 1:
            waiting.extend((period, event, amount) for event, amount in amounts if amount)
        elif mode == 2 and base:
            doubled.append((period, None, base))
        elif mode in (WLB_LEGACY, WLB_MULTIPLIER):
            for event, amount in amounts:
                period.settlements[id(event)] = (amount * mode, Decimal(0))

    group.settled_later = group.collected
    for period in intervals:
        group.settlements.update(period.settlements)
    if as_of is None or not group.end.reset or as_of >= group.end.reset:
        return
    for origin, event, amount in waiting:
        if id(origin) not in unconfirmed and as_of - origin.end.at <= SUPPLEMENT_SECONDS:
            # 同一采样已出现旧版补扣时，余款也按旧版试算；不写入已结清明细。
            multiplier = WLB_LEGACY if id(origin) in legacy_batches else WLB_MULTIPLIER
            due = amount * (multiplier - 1)
            origin.pending += due
            group.pending += due
            discount = amount * (WLB_MULTIPLIER - multiplier)
            origin.legacy_pending += discount
            group.legacy_pending += discount


@dataclass
class Report:
    events: list[Event]
    periods: list[Period]
    notes: list[str]
    intervals: list[Period] = field(default_factory=list)
    analyzed_at: float | None = None

    def billing_periods(self, rates, individual=False):
        """按当前单价重算，消费和补扣均留在原快照内，不改动原始报表。"""
        groups = [replace(p, settlements={}) if p.end.provider == WLB else p for p in self.periods]
        intervals = [replace(p, settlements={}) if p.end.provider == WLB else p for p in self.intervals
                     if p.end.provider != OFFICIAL]
        windows = defaultdict(deque)
        for p in reversed(intervals):
            if p.end.provider == WLB:
                windows[p.end.seconds].append(p)
        # 两种视图均按结束时间倒序。每个连续段独立核对，日、周窗口互不借用。
        latest = {p.end.seconds: p for p in reversed(groups) if p.end.provider == WLB}
        for group in reversed(groups):
            if group.end.provider != WLB:
                continue
            rows = windows[group.end.seconds]
            batch = []
            while rows and rows[0].end.at <= group.end.at:
                row = rows.popleft()
                if row.start.at >= group.start.at:
                    batch.append(row)
            current = group is latest[group.end.seconds]
            as_of = (self.analyzed_at or group.end.at) if current else None
            _reconcile_wlb(group, batch, rates, as_of)
        if individual:
            return intervals + [p for p in groups if p.end.provider == OFFICIAL]
        return groups

    def totals(self):
        def key(e):
            return e.provider, e.model
        for pair, rows in groupby(sorted(self.events, key=key), key):
            yield pair, list(rows)

    def rate_keys(self):
        currencies = {p.end.unit for p in self.periods if p.end.provider == SUPER}
        keys = set()
        for e in self.events:
            if e.provider == WLB:
                keys.add(rate_key(e, "额度"))
            elif e.provider == SUPER:
                for unit in currencies or {"USD", "CNY"}:
                    keys.add(rate_key(e, unit))
        return sorted(keys)


def analyze(days, history=False, cancel=lambda: False):
    end = time.time()
    start = (datetime.fromtimestamp(end).replace(hour=0, minute=0, second=0, microsecond=0)
             - timedelta(days=days - 1)).timestamp()
    try:
        events, notes = read_events(start, end, cancel)
    except InterruptedError:
        raise
    except (OSError, ValueError):
        events, notes = [], ["Router 日志读取失败，请检查路径与权限"]
    try:
        points = load_samples(start, end)
    except (OSError, sqlite3.Error):
        points = []
        notes.append("额度历史库读取失败，请检查数据目录")
    if history and events:
        points.extend(p for p in supplement(events, start, cancel, notes) if start <= p.at <= end)
    # 保留实时周快照的细分边界。历史、五小时与周额度不能重复用于速度分摊。
    detail = [p for p in points if p.provider != OFFICIAL or (p.seconds == 7 * DAY and p.source != "history")]
    return Report(events, periods(events, points), notes, periods(events, detail, individual=True), end)
