"""套餐换算、分阶段计价与对账，使用临时配置和合成事件。"""
import os
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal as D
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QDialog, QWidget

from config import load_config
from usage_analysis import ASTRA, Period, Report, default_rate, periods, rate_key
from usage_comparison import comparison_rows
from usage_dialog import PlanDialog, UsageDialog
from usage_events import Event, _event
from usage_history import DAY, OFFICIAL, SUPER, WLB, Sample
from usage_value import PLUS, PRO, plan_settings, stage_of, value_rows


def item(at=12, provider=WLB, model=ASTRA[1], read=0, stage="load"):
    return Event(at, provider, model, 516, 5, 521, read, 0, stage=stage)


def point(at, value, provider=WLB, plan="", seconds=DAY * 7):
    currency = {WLB: "额度", OFFICIAL: "%", SUPER: "USD"}[provider]
    return Sample(at, provider, seconds, value, 60, currency, 10000, "live", plan, "series")


def build(events, points=()):
    return Report(events, periods(events, points), [], periods(events, points, individual=True))


def index(report=None, prices=None, saved=None):
    return {(r.provider, r.model): r for r in
            value_rows(report, prices or {}, plan_settings(saved), benchmark=report is None)}


class ValueTest(unittest.TestCase):
    def test_measured_baseline_is_independent_of_date_and_pricing(self):
        rows = index(prices={"|".join(rate_key(item(), "额度")): ["30", "1", "2", "3"]})
        self.assertEqual(len(rows), 8)
        for provider, expected in [(WLB, (0.21042, 1.35591, 0.08462)),
                                   (SUPER, (0.24756, 1.60972, 0.09791))]:
            row = rows[provider, ASTRA[1]]
            self.assertEqual(row.total.count, 10)
            self.assertEqual(row.phases["reuse"].count, 9)
            for bucket, value in zip((row.total, row.phases["load"], row.phases["reuse"]), expected):
                self.assertAlmostEqual(float(bucket.unit_cost), value, places=5)
            self.assertAlmostEqual(float(row.total.paid), float(sum(p.paid for p in row.phases.values())))
        self.assertAlmostEqual(float(rows[WLB, ASTRA[0]].total.unit_cost), .25574, places=5)
        self.assertAlmostEqual(float(rows[SUPER, ASTRA[0]].total.unit_cost), .399, places=5)
        self.assertFalse(rows[WLB, ASTRA[0]].phases.get("load"))
        self.assertAlmostEqual(float(rows[PRO, ASTRA[1]].total.unit_cost), .34350, places=5)
        self.assertAlmostEqual(float(rows[PLUS, ASTRA[1]].total.unit_cost), .687, places=5)
        self.assertAlmostEqual(float(rows[PRO, ASTRA[0]].total.unit_cost), 1.03051, places=5)
        for plan in (PRO, PLUS):
            row = rows[plan, ASTRA[1]]
            self.assertAlmostEqual(float(sum(b.paid for b in row.phases.values())), float(row.total.paid))
            self.assertAlmostEqual(float(sum(b.tokens for b in row.phases.values())), float(row.capacity))

    def test_prices_and_utilization_are_separate(self):
        original = index()
        rows = index(saved={"wlb_use": 50, "super": 2, "plus_ratio": 20, "pro_use": 50})
        for provider in [WLB, SUPER, PRO, PLUS]:
            ratio = rows[provider, ASTRA[1]].total.unit_cost / original[provider, ASTRA[1]].total.unit_cost
            self.assertAlmostEqual(float(ratio), .5 if provider == PLUS else 2)
        for bad in ["NaN", "Infinity", "abc", -1, 0, 101]:
            with self.assertRaises(ValueError):
                plan_settings({"wlb_use": bad})
        self.assertIsNone(index(saved={"share": 0})[PRO, ASTRA[1]].per_hundred)

    def test_missing_cache_fields_bound_cost_without_guessing_a_stage(self):
        from usage_dialog import _buyable, _price
        e = replace(item(provider=SUPER, read=128), write=None)
        row = index(build([e]))[SUPER, e.model]
        self.assertEqual(row.total.paid, D(".00067104"))
        self.assertEqual(row.total.spread, D(".0001552"))
        self.assertEqual(row.total.spread, row.phases["reuse"].spread)
        self.assertIn(" ~ ", _price(row.total))
        self.assertIn(" ~ ", _buyable(row))
        unknown = index(build([replace(e, read=None)]))[SUPER, e.model]
        self.assertIsNone(unknown.hit)
        self.assertEqual(set(unknown.phases), {"unknown"})
        self.assertLess(unknown.total.paid, row.total.paid)
        self.assertGreater(unknown.total.high_cost, row.total.high_cost)

    def test_legacy_misses_are_not_fabricated_first_loads(self):
        raw = {"provider": WLB, "model": ASTRA[1], "inputTokens": 10, "outputTokens": 1, "totalTokens": 11,
               "cachedInputTokens": 0, "cacheWriteInputTokens": 0, "status": 200}
        for name, expected in [(None, "unknown"), ("load", "load"), ("miss", "miss"),
                               ("reuse", "unknown"), ("arbitrary", "unknown")]:
            self.assertEqual(stage_of(_event({**raw, "cacheStage": name}, 12)), expected)
        self.assertEqual(stage_of(_event({**raw, "cachedInputTokens": 8}, 12)), "reuse")
        row = index(build([item(stage=None), item(stage="miss"), item(read=500)]))[WLB, ASTRA[1]]
        self.assertEqual(row.total.count, 3)
        self.assertEqual(set(row.phases), {"miss", "reuse", "unknown"})
        self.assertEqual(row.hit, D(500) / 1548)

    def test_actual_wlb_charges_include_supplement_once(self):
        events = [item(), item(15, read=500)]
        points = [point(t, amount, seconds=sec) for sec in (DAY, 7 * DAY)
                  for t, amount in [(10, 0), (20, .004856), (30, .0058272)]]
        r = build(events, points)
        row = index(r)[WLB, ASTRA[1]]
        self.assertEqual(row.total.count, 2)
        self.assertIn("已对账分摊", row.notes)
        self.assertAlmostEqual(float(row.total.paid), .0058272*73.15/522.86)
        self.assertEqual(row.phases["load"].count, 1)
        self.assertEqual(row.phases["reuse"].count, 1)
        waiting = index(build([item()], [point(10, 0), point(20, .004328)]))[WLB, ASTRA[1]]
        self.assertIn("含待补扣", waiting.notes)
        self.assertAlmostEqual(float(waiting.total.paid), .0095216*73.15/522.86)
        self.assertTrue(all(p.pending == 0 for p in r.intervals))

    def test_unknown_models_and_currency(self):
        e = item(provider=SUPER, model="unpriced")
        row = index(build([e]))[SUPER, e.model]
        self.assertEqual(row.skipped, 1)
        self.assertIsNone(row.total.unit_cost)
        pts = [replace(point(t, v, SUPER, seconds=0), unit="CNY") for t, v in [(10, 5), (20, 4.97)]]
        actual = index(build([e], pts), saved={"super": 7})[SUPER, e.model]
        self.assertEqual(actual.total.paid, D(".03"))
        custom = {"|".join(rate_key(e, "USD")): ["1", "0", "0", "2"]}
        self.assertEqual(index(build([e]), custom)[SUPER, e.model].total.paid, D(".000526"))
        self.assertEqual(default_rate((WLB, "gpt-6.2-sol", "额度", "长")),
                         tuple(map(D, ("8.8", ".44", "11", "33"))))
        self.assertIsNone(index(build([replace(e, failed=True)]))[SUPER, e.model].total.unit_cost)

    def test_official_plans_do_not_share_actual_windows(self):
        e = item(provider=OFFICIAL)
        pro = Period(point(10, 10, OFFICIAL, PRO), point(20, 20, OFFICIAL, PRO), [e])
        plus = Period(point(10, 10, OFFICIAL, PLUS), point(20, 30, OFFICIAL, PLUS), [e])
        report = Report([e], [pro, plus], [])
        rows = index(report)
        self.assertAlmostEqual(rows[PLUS, e.model].capacity*2, rows[PRO, e.model].capacity, places=12)
        self.assertNotIn("试算 · Pro", " ".join(rows[PLUS, e.model].notes))
        mixed = replace(pro, events=[e, replace(e, model=ASTRA[0])])
        self.assertEqual(index(Report(mixed.events, [mixed], []))[PRO, e.model].capacity,
                         index()[PRO, e.model].capacity)
        sol = replace(e, model="gpt-6.2-sol")
        short = replace(pro, events=[sol], end=replace(pro.end, seconds=18000))
        self.assertIsNone(index(Report([sol], [short], []))[PRO, sol.model].capacity)
        rows = index(Report([sol], [replace(pro, events=[sol])], []))
        self.assertAlmostEqual(float(rows[PLUS, sol.model].capacity / rows[PRO, sol.model].capacity), .1)

    def test_comparison_attribution_and_speed(self):
        e = replace(item(provider=OFFICIAL), speed="fast")
        pro = Period(point(10, 0, OFFICIAL, PRO), point(20, 20, OFFICIAL, PRO), [e],
                     changes=[(11, D(15)), (19, D(5))])
        plus = Period(point(10, 0, OFFICIAL, PLUS), point(20, 10, OFFICIAL, PLUS),
                      [replace(e, speed="standard")])
        report = Report([e], [replace(pro, end=replace(pro.end, at=25, source="history"), changes=[]),
                              replace(pro, end=replace(pro.end, at=26, seconds=18000), changes=[]),
                              replace(pro, end=replace(pro.end, at=27), changes=[(19, D(2))]), pro, plus], [])

        def compare(use):
            return {(x.provider, x.speed): x for x in comparison_rows(report, {}, plan_settings({"pro_use": use}))}

        rows = compare(100)
        std = rows[PRO, "standard"]
        self.assertAlmostEqual(std.monthly[0], rows[PRO, "fast"].monthly[0] * 2)
        self.assertAlmostEqual(std.monthly[0], rows[PLUS, "standard"].monthly[0] * 4)
        self.assertNotIn("试算", rows[PLUS, "standard"].basis)
        half = compare(50)[PRO, "standard"]
        self.assertAlmostEqual(half.price[0], std.price[0] * 2)
        self.assertAlmostEqual(half.balance[0], std.balance[0])
        self.assertGreater(half.balance[0], 100)
        report.periods = [pro]
        self.assertIn("试算", compare(100)[PLUS, "standard"].basis)
        report.periods = []
        self.assertIsNone(compare(100)[PRO, "standard"].rank)

    def test_comparison_keeps_zero_charge_siblings_and_unknown_speed(self):
        e = replace(item(provider=SUPER), speed="standard")
        report = build([e, replace(e, at=14)], [point(10, 5, SUPER), point(20, 4, SUPER)])
        rows = {(x.provider, x.speed): x for x in comparison_rows(report, {}, plan_settings())}
        self.assertAlmostEqual(rows[SUPER, "standard"].price[0], D(100) / D("0.008656"))
        self.assertEqual(rows[SUPER, "fast"].price[0], 20)
        report = build([item()], [point(10, 0), point(20, 1)])
        unknown = next(x for x in comparison_rows(report, {}, plan_settings()) if x.speed == "unknown")
        self.assertIsNone(unknown.rank)

    def test_double_debit_then_extra_unit(self):
        e = replace(item(), speed="fast")
        points = [point(10, 0), point(20, .008656), point(30, .012984)]
        report = build([e], points + [replace(x, seconds=DAY) for x in points])
        cfg = plan_settings()
        row = next(x for x in comparison_rows(report, {}, cfg) if x.provider == WLB and x.speed == "fast")
        self.assertEqual(row.charges.ratios(True), (2, 2))
        self.assertEqual(row.charges.ratios(), (3, 3))
        self.assertEqual(row.charges.extra, D(".004328"))
        self.assertEqual(row.charges.count, 1)
        self.assertAlmostEqual(row.price[0], 300 * cfg["wlb_paid"] / cfg["wlb_quota"])
        for at in (30, 1000):
            # 等额候选或超时不能归属
            rows = [e, replace(e, at=22)] if at == 30 else [e]
            samples = points[:2] + ([point(25, .017312), point(30, .02164)] if at == 30 else
                                    [point(at, .012984)])
            self.assertFalse(any(p.collected for p in build(rows, samples).billing_periods({}, True)))

    def test_widget_persists_only_after_success(self):
        app = QApplication.instance() or QApplication([])
        w = QWidget()
        w.cfg = {"usage_rates": {}}
        w.usage_warnings = lambda: []
        dialog = UsageDialog(w)
        dialog._loaded(build([item()]))
        panel = dialog.value_panel
        panel.source.setCurrentIndex(1)
        panel.model.setCurrentIndex(1)
        self.assertEqual(panel.table.rowCount(), 4)
        self.assertEqual(panel.table.item(0, 2).text(), "0.21042")
        self.assertIn("试算", panel.table.item(3, 1).text())
        self.assertIn("首次 1 笔", panel.description.text())
        editor = PlanDialog({}, dialog)
        editor.fields["wlb_use"].setValue(50)
        values = editor.values()
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, MIMO_TOKEN_MONITOR_DATA_DIR=tmp,
                MIMO_LEGACY_CONFIG_DIR=tmp), patch("usage_dialog.PlanDialog.exec", return_value=QDialog.DialogCode.Accepted),
                patch("usage_dialog.PlanDialog.values", return_value=values)):
            with patch("usage_dialog.save_config", return_value=False), patch("usage_dialog.QMessageBox.warning"):
                panel._edit()
            self.assertNotIn("usage_plans", w.cfg)
            panel._edit()
            self.assertEqual(load_config()["usage_plans"], values)
            self.assertEqual(w.cfg["usage_rates"], {})
            self.assertEqual(panel.table.item(0, 1).text(), "SuperGPT")
            self.assertEqual(panel.table.rowCount(), 4)
        app.processEvents()
        dialog.close()
        w.close()
