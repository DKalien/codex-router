"""悬浮窗和托盘共用的 Token 与额度分析窗口。"""

from collections import Counter
from datetime import datetime
from decimal import Decimal as D

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QAbstractItemView, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QDoubleSpinBox,
    QHBoxLayout, QLabel, QMessageBox, QPushButton, QTableWidget, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QGridLayout, QWidget,
)

from config import save_config
from usage_comparison import comparison_rows
from usage_events import SPEED_LABELS
from usage_speed import official_billing, speed_rows, weighted_api
from usage_value import LABEL, SETTINGS, plan_settings, value_rows
from usage_analysis import (MATCH_SECONDS, MIN_PERCENT, SUPPLEMENT_SECONDS, WLB_LEGACY, WLB_MULTIPLIER,
                            analyze, default_rate, parse_rate, reference_rate)
from usage_history import DAY, LABELS, OFFICIAL, SUPER, WLB


def _date(at):
    return datetime.fromtimestamp(at).strftime("%m-%d %H:%M") if at else "—"


def _interval(start, end):
    left, right = _date(start), _date(end)
    if left[:5] == right[:5]:
        return f"{left}–{right[-5:]}"
    return f"{left} 至 {right}"


def _num(value):
    if value is None:
        return "—"
    return f"{value:,.8f}".rstrip("0").rstrip(".")


def _bounds(pair):
    if not pair:
        return "—"
    low, high = pair
    return _num(low) if low == high else f"{_num(low)} ~ {_num(high)}"


def _speed_counts(events):
    counts = Counter(e.speed for e in events)
    return " / ".join(f"{counts[k]:,}" for k in SPEED_LABELS) if counts else "—"


def _response_counts(counts):
    labels = (("standard", "标准"), ("fast", "快速"), ("auto", "自动"),
              ("other", "其他"), ("unknown", "未知"), (None, "未回报"))
    return "、".join(f"{label} {counts[key]:,}" for key, label in labels if counts[key]) or "—"


def _billing_counts(events, plan):
    counts = Counter(official_billing(e.model, e.speed, plan) for e in events if e.total and not e.failed)
    return "、".join(f"{name} {count:,} 笔" for name, count in counts.most_common()) or "—"


def _usd(bounds, points=100):
    if not bounds or not points:
        return "—"
    values = [amount * 100 / points for amount in bounds]
    if values[0] != values[1]:
        return "≈ " + _bounds(values)
    return "≈ " + (f"{values[0]:,.2f}" if values[0] >= D("0.01") else _num(values[0]))


def _official_row(p, interval, models):
    last = p.end
    source = {"session_cookie": "Cookie", "local_codex_auth": "本机登录",
              "history": "历史匹配"}.get(last.source, "未知")
    estimate = p.capacity()
    full, remaining = (f"≈ {n:,}" for n in estimate) if estimate else ("—", "—")
    price = p.expected({}) if estimate and not p.missing else None
    equiv = _usd(price, p.debit)
    matched = p.attribution()
    capacity = matched.capacity(last)
    weighted = weighted_api(matched.events)
    usd = _usd(weighted, matched.debit) if capacity else "—"
    unmatched = p.debit - matched.debit
    gaps = [f"{_date(at)} 扣 {_num(amount)} 点（{why}）"
            for at, amount, why in matched.unmatched]
    flags = [p.reason] if p.reason else []
    if p.idle_tokens:
        flags.append(f"排除空闲期 {p.idle_tokens:,} Token")
    if unmatched:
        flags.append(f"未归属 {_num(unmatched)} 点")
    if matched.debit < MIN_PERCENT <= p.debit:
        flags.append("已归属扣减不足")
    if matched.events and not weighted:
        flags.append("缺速度或参考价")
    if not last.reset or last.reset <= last.at:
        flags.append("缺有效重置时间")
    if p.debit < MIN_PERCENT:
        flags.append("等待更多采样")
    if p.missing * 10 > len(p.events):
        flags.append("用量覆盖不足")
    if p.missing or p.failed:
        flags.append(f"缺用量 {p.missing}，异常 {p.failed}")
    if len(p.models) > 1:
        flags.append("混合模型")
    matched_tokens = matched.tokens
    summary = (f"{last.plan or '官方'} · {_window(last)} · {interval}    "
               f"已归属 {matched_tokens:,} / {p.tokens:,} Token    未归属扣减 {_num(unmatched)} 个百分点")
    if gaps:
        summary += "    " + "、".join(gaps[:3])
        if len(matched.unmatched) > 3:
            summary += f" 等 {len(matched.unmatched)} 笔，详见右侧明细"
    detail = summary + "\n" + ("、".join(flags) or "按样本估算")
    return [source, _window(last), f"{100-last.value:g}%", full,
            f"≈ {capacity:,}" if capacity else "—", usd,
            _num(p.debit), _num(matched.debit), _num(unmatched), interval, _date(last.reset),
            last.plan or "—", f"{p.tokens:,}", f"{matched_tokens:,}",
            f"{p.tokens - matched_tokens:,}", _usd(weighted), remaining, equiv,
            "、".join(gaps) or "—", models, "、".join(flags) or "按样本估算",
            _billing_counts(p.events, last.plan),
            _response_counts(Counter(e.response_speed for e in p.events)), _speed_counts(p.events)], detail


def _settlement(period, individual):
    parts = []
    if period.collected:
        parts.append(("本次补扣 " if individual else "已补扣 ") + _num(period.collected))
    if individual and period.settled_later:
        parts.append("后续补扣 " + _num(period.settled_later))
    if period.pending:
        parts.append("待补扣 " + _num(period.pending))
    return "、".join(parts) or "—"


def _window(point):
    if not point.seconds:
        return "余额"
    if point.seconds % DAY == 0:
        return f"{point.seconds // DAY} 天"
    return f"{point.seconds / 3600:g} 小时"


def _table(headers):
    table = QTableWidget(0, len(headers))
    table.setHorizontalHeaderLabels(headers)
    table.setAlternatingRowColors(True)
    table.verticalHeader().hide()
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.horizontalHeader().setStretchLastSection(True)
    table.setWordWrap(False)
    return table


def _put(table, rows):
    table.setRowCount(len(rows))
    for idx, row in enumerate(rows):
        for col, value in enumerate(row):
            item = QTableWidgetItem(str(value))
            item.setToolTip(str(value))
            if col:
                item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            table.setItem(idx, col, item)
    table.resizeColumnsToContents()
    for col in range(table.columnCount()):
        table.setColumnWidth(col, min(350, table.columnWidth(col) + 12))


class RateDialog(QDialog):
    def __init__(self, keys, rates, parent):
        super().__init__(parent)
        self.setWindowTitle("第三方实付单价")
        self.resize(900, 430)
        self.keys = keys
        self.rates = rates.copy()
        layout = QVBoxLayout(self)
        label = QLabel("每百万 Token 的实付单价，已含分组倍率。WLB 使用接口额度单位，SuperGPT 使用账户币种。"
                       "整行清空可恢复默认价，无默认价时显示待设置。\n"
                       "常规为单次输入 ≤272,000，长为超过该值的整次请求。修改后用新价格重新试算所选历史。")
        label.setWordWrap(True)
        layout.addWidget(label)
        self.table = _table(["线路", "模型", "单位", "档位", "普通输入", "缓存读取", "缓存写入", "输出"])
        rows = []
        for key in keys:
            values = rates.get("|".join(key)) or [format(x, "f") for x in default_rate(key) or ()]
            rows.append([LABELS[key[0]], *key[1:], *(values or [""] * 4)])
        _put(self.table, rows)
        for i in range(len(keys)):
            for col in range(4):
                item = self.table.item(i, col)
                item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectItems)
        layout.addWidget(self.table)
        bar = QHBoxLayout()
        for provider, rate in ((WLB, WLB_MULTIPLIER), (WLB, WLB_LEGACY), (SUPER, "0.2"), (SUPER, "0.24")):
            btn = QPushButton(f"填入 {LABELS[provider]} {rate}×")
            btn.clicked.connect(lambda _, value=rate, route=provider: self._preset(value, route))
            btn.setEnabled(any(k[0] == provider and default_rate(k) for k in keys))
            bar.addWidget(btn)
        bar.addStretch()
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        bar.addWidget(buttons)
        layout.addLayout(bar)
        layout.addWidget(QLabel(f"有参考价的模型默认 WLB 额度 {WLB_MULTIPLIER}×、SuperGPT 美元 0.2×。倍率仅实测了 6.3 Astra，缓存写入按 30 分钟估算。"))

    def _preset(self, rate, provider=SUPER):
        for i, key in enumerate(self.keys):
            if key[0] != provider or not default_rate(key):
                continue
            prices = reference_rate((provider, key[1], "USD", key[3]), rate)
            for col, value in enumerate(prices, 4):
                self.table.item(i, col).setText(format(value, "f"))

    def _save(self):
        updated = self.rates.copy()
        for i, key in enumerate(self.keys):
            text = [self.table.item(i, c).text().strip() for c in range(4, 8)]
            name = "|".join(key)
            if not any(text):
                updated.pop(name, None)
                continue
            try:
                prices = parse_rate(text)
                if prices == default_rate(key) and name not in self.rates:
                    continue
                updated[name] = [format(x, "f") for x in prices]
            except ValueError as exc:
                QMessageBox.warning(self, "无法保存", f"第 {i + 1} 行，{exc}")
                return
        self.rates = updated
        self.accept()


class PlanDialog(QDialog):
    def __init__(self, saved, parent):
        super().__init__(parent)
        self.setWindowTitle("套餐价格与用量假设")
        layout = QVBoxLayout(self)
        form = QGridLayout()
        self.fields = {}
        try:
            values = plan_settings(saved)
        except ValueError:
            values = plan_settings()
            layout.addWidget(QLabel("原设置存在无效值，以下显示默认参数。保存后才会替换。"))
        for index, (key, label, _, low, high) in enumerate(SETTINGS):
            line, column = index % 6, index // 6 * 2
            spin = QDoubleSpinBox()
            spin.setDecimals(4 if key in ("usd", "super") else 2)
            spin.setRange(low, high)
            spin.setValue(float(values[key]))
            spin.setMinimumWidth(115)
            spin.setSingleStep(1 if high == 100 and low >= 0.01 else 0.1)
            self.fields[key] = spin
            form.addWidget(QLabel(label), line, column)
            form.addWidget(spin, line, column + 1)
        form.setHorizontalSpacing(14)
        layout.addLayout(form)
        layout.addWidget(QLabel("官方汇率取 2026-12-14 中间价，可替换为实付汇率。Plus 比例仅用于缺少 Plus 周样本时的试算。"))
        layout.addWidget(QLabel("WLB 已含补扣。SuperGPT 美元余额按充值成本折算，人民币余额直接计价。模型单价在「设置单价」中修改。"))
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel)
        buttons.button(QDialogButtonBox.StandardButton.Save).setText("保存并重算")
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setText("取消")
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def values(self):
        return {k: format(D(str(spin.value())).normalize(), "f") for k, spin in self.fields.items()}


def _price(bucket):
    if not bucket or not bucket.tokens:
        return "—"
    if bucket.spread:
        return f"{bucket.unit_cost:,.5f} ~ {bucket.high_cost:,.5f}"
    return f"{bucket.unit_cost:,.5f}"


def _money_range(bucket):
    return _bounds((bucket.paid, bucket.paid + bucket.spread))


def _buyable(row):
    if row.per_hundred is None:
        return "—"
    most = f"{row.per_hundred * 100:,.1f}"
    if row.total.spread:
        return f"{10000 / row.total.high_cost:,.1f} ~ {most}"
    return most


class ValuePanel(QWidget):
    def __init__(self, parent):
        super().__init__(parent)
        self.dialog = parent
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        bar = QHBoxLayout()
        self.source = QComboBox()
        self.source.addItem("所选时间段", False)
        self.source.addItem("12-14 编程实测基准", True)
        self.model = QComboBox()
        self.model.addItem("全部模型", "")
        self.model.setMinimumWidth(155)
        self.prices = QPushButton("套餐价格与用量…")
        self.prices.clicked.connect(self._edit)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        for control in (self.source, self.model, self.summary, self.prices):
            bar.addWidget(control, 1 if control is self.summary else 0)
        layout.addLayout(bar)
        self.table = _table(["模型", "线路", "综合 ¥/百万", "首次 ¥/百万", "复用 ¥/百万", "命中率",
                             "百元可用（万）", "成本依据", "后续未命中 ¥/百万", "计价 Token", "费用（元）",
                             "首次 / 复用 / 再未中 / 未知", "未计笔数", "官方月量（万）"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemSelectionChanged.connect(self._describe)
        layout.addWidget(self.table)
        self.description = QLabel()
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)
        self.description.setMinimumHeight(52)
        layout.addWidget(self.description)
        self.rows = []
        self.model.currentIndexChanged.connect(self._filter)
        self.source.currentIndexChanged.connect(self.refresh_values)

    def _edit(self):
        cfg = self.dialog.parent().cfg
        editor = PlanDialog(cfg.get("usage_plans"), self)
        if editor.exec() != QDialog.DialogCode.Accepted:
            return
        values = editor.values()
        if not save_config({**cfg, "usage_plans": values}):
            QMessageBox.warning(self, "套餐价格", "保存失败，仍按原有设置计算。")
            return
        cfg["usage_plans"] = values
        self.refresh_values()
        self.dialog.speed_panel.refresh_values()
        self.dialog.comparison_panel.refresh_values()

    def refresh_values(self):
        cfg = self.dialog.parent().cfg
        fixed = self.source.currentData()
        self.rows = []
        self.summary.clear()
        if self.dialog.report is not None or fixed:
            try:
                plan = plan_settings(cfg.get("usage_plans"))
                self.rows = value_rows(self.dialog.report, cfg.get("usage_rates", {}), plan, benchmark=fixed)
                self.summary.setText(f"Pro ${plan['pro']:g} / Plus ${plan['plus']:g} 每月   ·   "
                                     f"WLB ¥{plan['wlb_paid']:g} / {plan['wlb_quota']:g} 额度   ·   "
                                     f"SuperGPT ¥{plan['super']:g} / 余额 $1")
            except ValueError as exc:
                self.summary.setText(str(exc))
        previous = self.model.currentData()
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItem("全部模型", "")
        for model in dict.fromkeys(x.model for x in self.rows):
            self.model.addItem(model, model)
        self.model.setCurrentIndex(max(0, self.model.findData(previous)))
        self.model.blockSignals(False)
        self._filter()

    def _filter(self):
        current = self.model.currentData()
        self.visible_rows = [r for r in self.rows if not current or r.model == current]
        rows = []
        for row in self.visible_rows:
            buckets = [row.phases.get(k) for k in ("load", "reuse", "miss", "unknown")]
            first, reuse, miss, _ = [_price(b) for b in buckets]
            counts = "—" if row.capacity else " / ".join(str(b.count if b else 0) for b in buckets)
            basis = "、".join(sorted(row.notes))
            label = LABEL[row.provider] + (" (CNY)" if row.unit == "CNY" else "")
            if row.provider == "plus" and "Plus 试算" in basis:
                label += "（试算）"
            hit = f"{row.hit:.2%}" if row.hit is not None else "—"
            if row.hit is not None and "读取明细不全" in row.notes:
                hit += "*"
            rows.append([row.model, label, _price(row.total), first, reuse,
                         hit,
                         _buyable(row),
                         basis, miss, f"{row.total.tokens:,.0f}" if row.total.tokens else "—",
                         _money_range(row.total) if row.total.tokens else "—", counts, row.skipped,
                         f"{row.capacity / 10000:,.1f}" if row.capacity else "—"])
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        _put(self.table, rows)
        if rows:
            self.table.selectRow(0)
        self._describe()

    def _describe(self):
        idx = self.table.currentRow()
        if not 0 <= idx < len(self.visible_rows):
            self.description.setText("当前没有可用记录，可在上方切换至编程实测基准。")
            return
        row = self.visible_rows[idx]
        details = []
        if row.capacity:
            details.append(f"月费分摊 ¥{row.total.paid:,.2f}，月量约 {row.capacity / 10000:,.1f} 万 Token")
            if row.phases:
                details.append("官方无逐笔扣费，分阶段单价仅为分摊试算")
        else:
            for stage, label in [("load", "首次"), ("reuse", "复用"), ("miss", "再未中"), ("unknown", "未知")]:
                b = row.phases.get(stage)
                if b:
                    details.append(f"{label} {b.count} 笔 ¥{_money_range(b)}")
        if row.skipped:
            details.append(f"未计 {row.skipped} 笔")
        self.description.setText(f"{LABEL[row.provider]} · {row.model}   " + "、".join(sorted(row.notes))
                                 + "\n" + "     ".join(details))


class SpeedPanel(QWidget):
    """使用完整报告分摊，再在内存筛选；筛选不改变账单归属。"""

    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        self.rows, self.visible = [], []
        self.error = ""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        bar = QHBoxLayout()
        self.model = QComboBox()
        self.model.setMinimumWidth(155)
        self.model.addItem("全部模型", "")
        self.route = QComboBox()
        self.route.addItem("全部线路", "")
        for provider, label in LABELS.items():
            self.route.addItem(label, provider)
        self.speed = QComboBox()
        self.speed.addItem("全部速度", "")
        for key, label in SPEED_LABELS.items():
            self.speed.addItem(label, key)
        for box in (self.model, self.route, self.speed):
            box.currentIndexChanged.connect(self._filter)
            bar.addWidget(box)
        self.summary = QLabel()
        self.summary.setWordWrap(True)
        bar.addWidget(self.summary, 1)
        prices = QPushButton("套餐价格与用量…")
        prices.clicked.connect(dialog.value_panel._edit)
        bar.addWidget(prices)
        layout.addLayout(bar)
        self.table = _table(["模型", "线路", "速度分组", "总 Token", "命中率", "归属扣减", "¥/百万",
                             "上游回报（笔）", "计费推断", "百元可用（万）", "计价覆盖", "成本依据",
                             "输入", "缓存读取", "输出", "计价 Token", "折合（元）", "有效 / 总笔数",
                             "异常 / 缺用量", "分组依据", "基础倍率", "补扣后倍率", "归属补扣"])
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.itemSelectionChanged.connect(self._describe)
        layout.addWidget(self.table)
        self.description = QLabel()
        self.description.setTextFormat(Qt.TextFormat.PlainText)
        self.description.setWordWrap(True)
        self.description.setMinimumHeight(58)
        layout.addWidget(self.description)

    def refresh_values(self):
        cfg = self.dialog.parent().cfg
        report = self.dialog.report
        self.rows = []
        self.error = ""
        if report is not None:
            try:
                self.rows = speed_rows(report, cfg.get("usage_rates", {}), plan_settings(cfg.get("usage_plans")))
            except ValueError as exc:
                self.error = str(exc)
        previous = self.model.currentData()
        self.model.blockSignals(True)
        self.model.clear()
        self.model.addItem("全部模型", "")
        for model in dict.fromkeys(r.model for r in self.rows):
            self.model.addItem(model, model)
        self.model.setCurrentIndex(max(0, self.model.findData(previous)))
        self.model.blockSignals(False)
        self._filter()

    @staticmethod
    def _sources(row):
        sources = [f"{label} {row.sources[key]} 笔" for key, label in (
            ("response", "上游回报"), ("request", "请求档位"), ("implicit", "默认推断"),
            ("session", "会话推断"), ("unknown", "无明确档位"))
                   if row.sources[key]]
        return "，".join(sources)

    def _filter(self):
        model, route, speed = (box.currentData() for box in (self.model, self.route, self.speed))
        self.visible = [r for r in self.rows if (not model or r.model == model)
                        and (not route or r.provider == route) and (not speed or r.speed == speed)]
        unknown = sum(r.sources.total() for r in self.visible if r.speed == "unknown")
        count = sum(r.sources.total() for r in self.visible)
        valid = sum(r.successful for r in self.visible)
        self.summary.setText(self.error or f"有效 {valid:,} / {count:,} 笔   ·   速度未知 {unknown:,} 笔")
        rows = []
        for r in self.visible:
            partial = "*" if r.cache_missing else ""
            hit = f"{r.hit:.2%}{partial}" if r.hit is not None else "—"
            read = f"{r.read:,}{partial}" if r.cache_missing < r.successful else "—"
            debit = f"{_num(r.quota)} {r.unit}" if r.quota is not None else "—"
            if r.provider == OFFICIAL and r.quota is not None:
                amount = f"{r.quota:.2f}".rstrip("0").rstrip(".")
                if 0 < r.quota < D("0.01"):
                    amount = "<0.01"
                debit = f"周 {amount} 个百分点"
            if r.allocated:
                debit = "≈" + debit
            price = _price(r.priced)
            if r.priced.paid and (r.provider == OFFICIAL or r.allocated):
                price = "≈" + price
            buy = f"{r.per_hundred * 100:,.1f}" if r.per_hundred is not None else "—"
            coverage = f"{r.priced.tokens/r.tokens:.1%}" if r.tokens else "—"
            valid_count = f"{r.successful:,} / {r.sources.total():,}"
            rows.append([r.model, r.label, SPEED_LABELS[r.speed], f"{r.tokens:,}" if r.successful else "—",
                         hit, debit, price, _response_counts(r.responses), r.billing_inference,
                         buy, coverage, "、".join(sorted(r.notes)) or "—",
                         f"{r.incoming:,}" if r.successful else "—", read, f"{r.outgoing:,}" if r.successful else "—",
                         f"{r.priced.tokens:,}" if r.priced.tokens else "—",
                         _num(r.priced.paid) if r.priced.tokens else "—", valid_count,
                         f"{r.failed} / {r.missing}", self._sources(r), *_charge_cells(r.charges if r.unit != "CNY" else None)])
        self.table.clearSelection()
        self.table.setCurrentCell(-1, -1)
        _put(self.table, rows)
        if rows:
            self.table.selectRow(0)
        self._describe()

    def _describe(self):
        idx = self.table.currentRow()
        if not 0 <= idx < len(self.visible):
            self.description.setText("当前筛选没有记录。缺少分组依据的记录可切换到「未知」查看。")
            return
        row = self.visible[idx]
        notes = "、".join(sorted(row.notes))
        returned = _response_counts(row.responses)
        if row.changed:
            returned += f"，其中 {row.changed:,} 笔与请求档位不同"
        if row.provider != OFFICIAL:
            billing = "按第三方对账结果计价"
        elif not row.successful:
            billing = "无有效用量，无法推断计费"
        else:
            billing = f"套餐计费推断 {row.billing_inference}（按套餐规则估算，无法核实逐笔扣费）"
        self.description.setText(
            f"{row.label} · {row.model} · {SPEED_LABELS[row.speed]}    {self._sources(row)}    上游回报（笔）{returned}\n"
            f"{billing}    有效 {row.successful:,} / {row.sources.total():,} 笔\n"
            f"计价 {row.priced.tokens:,} / {row.tokens:,} Token    {notes or '暂无可归属扣减'}")


class _Reader(QThread):
    ready = pyqtSignal(object)

    def __init__(self, days, history, parent):
        super().__init__(parent)
        self.days, self.history = days, history

    def run(self):
        try:
            report = analyze(self.days, self.history, self.isInterruptionRequested)
        except InterruptedError:
            return
        except Exception:
            report = None
        self.ready.emit(report)


def _range_text(bounds, suffix=""):
    if not bounds:
        return "—"
    return "～".join(dict.fromkeys(f"{x:,.2f}{suffix}" for x in bounds))


def _charge_cells(charges):
    if not charges or not charges.ratios():
        return ["—"] * 3
    return [_range_text(charges.ratios(True), "×"), _range_text(charges.ratios(), "×"), _num(charges.extra)]


class ComparisonPanel(QWidget):
    def __init__(self, dialog):
        super().__init__(dialog)
        self.dialog = dialog
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("每 100 美元标准 API 等值的人民币成本，按各速度组内成本上限从低到高排名"))
        bar.addStretch()
        edit = QPushButton("套餐价格与用量…")
        edit.clicked.connect(dialog.value_panel._edit)
        bar.addWidget(edit)
        layout.addLayout(bar)
        self.table = _table(["速度", "排名", "线路", "成本（元）", "设定利用率", "盈亏平衡利用率",
                             "基础倍率", "补扣后倍率", "归属补扣", "满额月等值 USD", "计算依据"])
        layout.addWidget(self.table)
        self.note = QLabel()
        self.note.setWordWrap(True)
        layout.addWidget(self.note)

    def refresh_values(self):
        self.table.setRowCount(0)
        self.note.clear()
        if self.dialog.report is None:
            return
        cfg = self.dialog.parent().cfg
        try:
            plan = plan_settings(cfg.get("usage_plans"))
            rows = comparison_rows(self.dialog.report, cfg.get("usage_rates", {}), plan)
        except ValueError as exc:
            self.note.setText(str(exc))
            return
        data = []
        for row in rows:
            balance = _range_text(row.balance, "%")
            if row.balance and row.balance[0] > 100:
                balance += "（满额仍贵）"
            data.append([SPEED_LABELS.get(row.speed, "未知"), row.rank or "—", LABEL[row.provider],
                         _range_text(row.price), f"{row.use:g}%" if row.use is not None else "—",
                         balance, *_charge_cells(row.charges), _range_text(row.monthly), row.basis])
        _put(self.table, data)
        self.note.setText(f"Pro 每月 ${plan['pro']:g}，Plus 每月 ${plan['plus']:g}，汇率 {plan['usd']:g}，"
                          f"Codex 分摊 {plan['share']:g}%。周归属显示可归属扣减 / 总扣减。"
                          "速度折算按样本中各模型的请求速度倍率换算。")


class UsageDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setWindowTitle("Token 与额度分析")
        self.resize(1130, 620)
        self.report = self.reader = None
        layout = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.range = QComboBox()
        for name, days in [("今天", 1), ("近 7 天", 7), ("近 30 天", 30), ("近 90 天", 90)]:
            self.range.addItem(name, days)
        self.range.setCurrentIndex(1)
        self.history = QCheckBox("补查本地会话")
        self.history.setToolTip("只读本地会话，补查官方、WLB 和 SuperGPT 的历史请求速度与用量明细。耗时较长，不写回日志。")
        self.refresh = QPushButton("重新分析")
        self.refresh.clicked.connect(self.reload)
        self.individual = QCheckBox("第三方逐次采样")
        self.individual.setToolTip("分别显示相邻快照之间的扣减，忽略无活动的旧区间。")
        self.individual.toggled.connect(self._render)
        self.rate_button = QPushButton("设置单价…")
        self.rate_button.setEnabled(False)
        self.rate_button.clicked.connect(self._set_rates)
        self.tolerance = QDoubleSpinBox()
        self.tolerance.setRange(0, 100)
        self.tolerance.setValue(5)
        self.tolerance.setSuffix("%")
        self.tolerance.setDecimals(1)
        for control in (self.range, self.history, self.refresh):
            bar.addWidget(control)
        bar.addStretch()
        bar.addWidget(self.individual)
        bar.addWidget(QLabel("允许误差"))
        bar.addWidget(self.tolerance)
        bar.addWidget(self.rate_button)
        layout.addLayout(bar)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.status)
        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        speeds = "标准 / 快速 / 未知（笔）"
        self.third = _table(["线路", "窗口", "采样区间", "实扣", "估算扣减", "实扣差额", "判断",
                             "补扣明细", "单位", "Token", "剩余 / 上限", "每百万归属实扣", "模型", "分段原因", speeds])
        self.official = _table(["来源", "窗口", "剩余", "原始满额 Token", "可归属满额 Token", "加权满额 USD",
                                "总扣减（点）", "已归属（点）", "未归属（点）", "采样区间", "重置时间", "套餐",
                                "采样 Token", "已归属 Token", "未归属 Token", "加权样本 USD", "原始剩余 Token",
                                "原始满额 USD", "未归属扣减明细", "模型", "样本说明",
                                "计费推断（有效请求）", "上游回报（笔）", "请求 " + speeds])
        self.official.itemSelectionChanged.connect(self._show_official_details)
        self.detail = _table(["线路", "模型", "有用量 / 总笔数", "输入", "缓存读取", "命中率", "缓存写入",
                              "输出", "其中推理", "总 Token", "异常笔数", speeds])
        self.tabs.addTab(self.third, "第三方对账")
        self.tabs.addTab(self.official, "官方套餐")
        self.tabs.addTab(self.detail, "模型用量")
        self.value_panel = ValuePanel(self)
        self.tabs.addTab(self.value_panel, "模型性价比")
        self.speed_panel = SpeedPanel(self)
        self.tabs.addTab(self.speed_panel, "速度对比")
        self.comparison_panel = ComparisonPanel(self)
        self.tabs.addTab(self.comparison_panel, "套餐与 API 性价比")
        self.official_details = QLabel()
        self.official_details.setTextFormat(Qt.TextFormat.PlainText)
        self.official_details.setWordWrap(True)
        layout.addWidget(self.official_details)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.button(QDialogButtonBox.StandardButton.Close).setText("关闭")
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.tabs.currentChanged.connect(self._hint)
        self.tolerance.valueChanged.connect(self._render)
        self.range.currentIndexChanged.connect(self.reload)
        self.history.toggled.connect(self.reload)
        self._hint()

    def _show_official_details(self):
        table = self.official
        active = self.tabs.currentWidget() is table and table.currentRow() >= 0
        self.official_details.setVisible(active)
        if active:
            item = table.item(table.currentRow(), 8)
            self.official_details.setText(item.toolTip() if item else "")

    def _hint(self):
        self._show_official_details()
        self.hint.setText([
            f"WLB 默认 {WLB_MULTIPLIER}×，按时间和金额匹配 {SUPPLEMENT_SECONDS // 60} 分钟内的延迟补扣。SuperGPT 美元默认 0.2×。"
            "实扣和估算按扣款时间列示，每百万实扣按请求归属计算。日、周窗口不能相加。"
            "切到悬浮窗总览可定时采集全部线路，至少两次后重新分析。",
            f"原始满额用采样 Token 除以总扣减比例，要求至少 90% 请求有用量。可归属满额只用匹配批次，两者均需至少 {MIN_PERCENT} 个百分点。"
            f"5 小时窗口仅匹配扣减前 {MATCH_SECONDS // 60} 分钟的请求，周窗口按相邻扣减分批。未归属可能来自延迟、取整或其他客户端。"
            "加权满额 USD 按已归属请求的模型、输入、缓存、输出及速度倍率折算标准 API 等值，非实际账单。",
            "统计所选日期内的全部模型记录，时间范围可大于对账区间。缓存读取、写入属于输入，推理属于输出。"
            "星号表示只有部分明细，命中率仅以已知读取明细的输入为分母。官方按请求速度分组，第三方优先用上游回报。",
            "价格按人民币 / 百万总 Token 计算。首次为 Router 首次观察到的零命中，复用为有缓存读取的整笔请求。"
            "星号表示读取明细不全。官方分阶段按 API 价格权重试算，Plus 缺测时按可调比例试算。",
            "官方按请求速度分组，上游回报标准不代表按标准扣费。倍率用于混合批次分摊和加权 API 等值，不重复计算实扣。"
            f"单价按周额度折算，同组需满 {MIN_PERCENT} 个百分点。第三方优先按上游回报分组，沿用对账净扣减。"
            "≈ 表示折算或分摊。星号表示命中率仅含读取明细已知的输入。",
            "盈亏平衡以同组 SuperGPT 为基准，按满额成本计算。第三方缺少同速实扣时按默认倍率试算，速度未知的实扣单列，不参与排名。"
            "勾选补查本地会话可恢复历史请求速度。基础倍率为即时净扣减除以标准 API 等值，补扣后倍率含已匹配的延迟扣款。",
        ][self.tabs.currentIndex()])

    def reload(self):
        if self.reader:
            return
        for control in (self.refresh, self.range, self.history, self.rate_button):
            control.setEnabled(False)
        self.status.setText("正在读取本地统计数据…")
        self.reader = _Reader(self.range.currentData(), self.history.isChecked(), self)
        self.reader.ready.connect(self._loaded)
        self.reader.finished.connect(self._finished)
        self.reader.start()

    def _finished(self):
        self.reader.wait()
        self.reader.deleteLater()
        self.reader = None
        for control in (self.refresh, self.range, self.history):
            control.setEnabled(True)
        self.rate_button.setEnabled(bool(self.report and self.report.rate_keys()))

    def stop(self):
        if self.reader:
            self.reader.requestInterruption()
            self.reader.wait()

    def _loaded(self, report):
        self.report = report
        for table in (self.third, self.official, self.detail):
            table.setRowCount(0)
        if report is None:
            self.official_details.hide()
            self.value_panel.refresh_values()
            self.speed_panel.refresh_values()
            self.comparison_panel.refresh_values()
            self.status.setText("分析失败，请检查用量日志和历史库。")
            return
        notes = [f"共 {len(report.events):,} 条 Router 记录", *report.notes]
        if not any(p.end.provider != OFFICIAL for p in report.periods):
            notes.append("第三方尚无快照，请切换至总览并刷新")
        if not any(p.end.provider == OFFICIAL for p in report.periods):
            notes.append("官方尚无快照，可补查本地会话")
        notes.extend(self.parent().usage_warnings())
        self.status.setText("  ·  ".join(notes))
        self._render()
        self.value_panel.refresh_values()
        self.speed_panel.refresh_values()
        self.comparison_panel.refresh_values()
        if not self.third.rowCount() and self.tabs.currentWidget() is self.third:
            self.tabs.setCurrentIndex(1 if self.official.rowCount() else 2)

    def _set_rates(self):
        cfg = self.parent().cfg
        dialog = RateDialog(self.report.rate_keys(), cfg.get("usage_rates", {}), self)
        if dialog.exec() == QDialog.DialogCode.Accepted:
            if not save_config({**cfg, "usage_rates": dialog.rates}):
                QMessageBox.warning(self, "统计", "保存单价失败，原单价未更改。")
                return
            cfg["usage_rates"] = dialog.rates
            self._render()
            self.value_panel.refresh_values()
            self.speed_panel.refresh_values()
            self.comparison_panel.refresh_values()

    def _render(self):
        if not self.report:
            return
        rates = self.parent().cfg.get("usage_rates", {})
        third, official, details = [], [], []
        individual = self.individual.isChecked()
        for p in self.report.billing_periods(rates, individual):
            last = p.end
            interval = _interval(p.start.at, last.at)
            models = "、".join(p.models) or "—"
            if last.provider == OFFICIAL:
                row, detail = _official_row(p, interval, models)
                official.append(row)
                details.append(detail)
            else:
                try:
                    result, bounds = p.compare(rates, self.tolerance.value())
                except ValueError:
                    result, bounds = "单价无效", None
                balance = _num(last.value) if last.provider == SUPER else f"{_num(last.cap-last.value)} / {_num(last.cap)}"
                actual = _num(p.debit) if p.start.at != last.at else "—"
                unit_cost = _num(p.attributed_debit * 1000000 / p.tokens) if p.tokens and not p.missing else "—"
                diff = _bounds([p.debit - b for b in reversed(bounds)]) if bounds and not p.missing else "—"
                third.append([LABELS[last.provider], _window(last), interval, actual, _bounds(bounds), diff,
                              result, _settlement(p, individual), last.unit, f"{p.tokens:,}", balance,
                              unit_cost, models, p.reason, _speed_counts(p.events)])
        _put(self.third, third)
        _put(self.official, official)
        for idx, detail in enumerate(details):
            self.official.item(idx, 8).setToolTip(detail)
        if official and self.official.currentRow() < 0:
            self.official.selectRow(0)
        self._show_official_details()
        detail = []
        for (provider, model), rows in self.report.totals():
            known = [e for e in rows if e.total is not None]

            def count(field):
                values = [getattr(e, field) for e in known if getattr(e, field) is not None]
                return f"{sum(values):,}" + ("*" if len(values) < len(known) else "") if values else "—"

            base = sum(e.incoming for e in known if e.read is not None)
            hit = sum(e.read or 0 for e in known)
            detail.append([LABELS[provider], model, f"{len(known)} / {len(rows)}", count("incoming"),
                           count("read"), f"{hit/base:.2%}" if base else "—", count("write"), count("outgoing"),
                           count("reasoning"), count("total"), sum(e.failed for e in rows), _speed_counts(rows)])
        _put(self.detail, detail)
