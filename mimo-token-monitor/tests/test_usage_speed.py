"""三线路速度计量、区间归属与界面。只用临时日志、合成账单及离屏窗口。"""
import json
import os
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QDialog, QWidget

from usage_analysis import ASTRA, Report, analyze, periods
from usage_dialog import UsageDialog, _billing_counts, _response_counts
from usage_events import Event, _event
from usage_history import DAY, OFFICIAL, SUPER, WLB, Sample, save_samples
from usage_speed import speed_rows
from usage_value import PLUS, PRO, WEEKS, plan_settings


def event(at, speed="fast", provider=OFFICIAL, model=ASTRA[1], read=0):
    source = "request" if provider == OFFICIAL else "response"
    return Event(at, provider, model, 516, 5, 521, read, 0, speed=speed, requested_speed=speed,
                 speed_source=source if speed != "unknown" else "unknown", response_speed=speed)


def snap(at, value, provider=OFFICIAL, plan=PRO):
    return Sample(at, provider, 0 if provider == SUPER else 7 * DAY, value, 100,
                  {OFFICIAL: "%", SUPER: "USD", WLB: "额度"}[provider], 10000,
                  "local_codex_auth" if provider == OFFICIAL else "live", plan if provider == OFFICIAL else "", "one")


def build(events, points=()):
    events = sorted(events, key=lambda e: e.at)
    return Report(events, periods(events, points), [], periods(events, points, individual=True))


def rows(events, points=(), cfg=None, rates=None):
    return speed_rows(build(events, points), rates or {}, plan_settings(cfg))


class SpeedTest(unittest.TestCase):
    def test_log_precedence_and_untrusted_values(self):
        raw = dict(provider=SUPER, model=SUPER + "/" + ASTRA[1], inputTokens=2, outputTokens=3,
                   totalTokens=5, cachedInputTokens=0, status=200)
        for patch_data, speed, source in [
            ({}, "unknown", "unknown"),
            (dict(requestedSpeed="fast"), "fast", "request"),
            (dict(requestedSpeed="standard", responseSpeed="auto"), "standard", "request"),
            (dict(requestedSpeed="implicit"), "standard", "implicit"),
            (dict(requestedSpeed="auto"), "unknown", "unknown"),
            (dict(requestedSpeed="fast", responseSpeed="other"), "unknown", "unknown"),
            (dict(requestedSpeed="fast", speed="fast", responseSpeed="standard"), "standard", "response"),
            (dict(requestedSpeed="standard", responseSpeed="fast"), "fast", "response"),
            (dict(requestedSpeed=["fast"], responseSpeed={}, speed=True), "unknown", "unknown"),
        ]:
            e = _event({**raw, **patch_data}, 2)
            self.assertEqual((e.model, e.speed, e.speed_source), (ASTRA[1], speed, source))

    def test_official_uses_request_regardless_of_report_or_old_group(self):
        raw = dict(provider=OFFICIAL, model=ASTRA[1], status=200, inputTokens=100, outputTokens=2,
                   totalTokens=102, speed="standard", speedSource="response", responseSpeed="standard")
        for changes, speed, source, response in [
            ({}, "unknown", "unknown", "standard"),
            (dict(requestedSpeed="fast"), "fast", "request", "standard"),
            (dict(requestedSpeed="standard", responseSpeed="fast"), "standard", "request", "fast"),
            (dict(requestedSpeed="implicit", responseSpeed="fast"), "standard", "implicit", "fast"),
            (dict(requestedSpeed="fast", responseSpeed=None), "fast", "request", None),
            (dict(requestedSpeed="fast", responseSpeed="auto"), "fast", "request", "auto"),
            (dict(requestedSpeed="fast", responseSpeed="other"), "fast", "request", "other"),
            (dict(requestedSpeed="other"), "unknown", "unknown", "standard"),
            (dict(requestedSpeed="auto"), "unknown", "unknown", "standard"),
            (dict(requestedSpeed={}, responseSpeed=["private"]), "unknown", "unknown", "unknown"),
        ]:
            e = _event({**raw, **changes}, 11)
            self.assertEqual((e.speed, e.speed_source, e.response_speed), (speed, source, response))
        for provider in (WLB, SUPER):
            e = _event(dict(raw, provider=provider, requestedSpeed="fast"), 11)
            row, = rows([e])
            self.assertEqual((row.speed, row.sources, row.responses, row.changed),
                             ("standard", {"response": 1}, {"standard": 1}, 1))
            self.assertEqual(row.billing_inference, "—")

    def test_455_fast_requests_keep_standard_reports_and_single_weekly_debit(self):
        raw = dict(provider=OFFICIAL, model=ASTRA[1], status=200, inputTokens=516, outputTokens=5,
                   totalTokens=521, cachedInputTokens=400, requestedSpeed="fast",
                   responseSpeed="standard", speed="standard", speedSource="response")
        events = [_event(raw, t) for t in range(11, 466)]
        fast, = rows(events, [snap(10, 49), snap(470, 55)])
        self.assertEqual((fast.speed, fast.sources, fast.responses, fast.changed),
                         ("fast", {"request": 455}, {"standard": 455}, 455))
        self.assertEqual((fast.successful, fast.tokens, fast.hit), (455, 521 * 455, D(400) / 516))
        self.assertEqual((fast.billing_inference, fast.quota, fast.priced.tokens), ("快速 2×", 6, 521 * 455))
        self.assertEqual(fast.priced.paid, 6 * (D("670.57") / (WEEKS * 100)))
        self.assertEqual(replace(fast, plan=PLUS, model="gpt-6-luna").billing_inference, "快速 2.5×")
        self.assertEqual(replace(fast, speed="unknown").billing_inference, "无法推断")
        self.assertEqual(replace(fast, model="no-rate").billing_inference, "无法推断")
        self.assertEqual(replace(fast, plan="").billing_inference, "套餐未定")
        self.assertEqual(replace(fast, successful=0).billing_inference, "—")
        self.assertEqual(replace(fast, model="codex-auto-review").billing_inference, "免费")
        events += [replace(events[0], failed=True, response_speed=None),
                   replace(events[0], total=None, response_speed="auto"),
                   replace(events[0], model="gpt-6-luna", response_speed="other")]
        self.assertEqual(_billing_counts(events, PRO), "快速 2× 455 笔、快速 2.5× 1 笔")
        self.assertEqual(_billing_counts(events[455:457], PRO), "—")
        self.assertEqual(_response_counts(rows(events)[0].responses), "标准 455、自动 1、未回报 1")

    def test_history_supplements_unique_requests_and_never_changes_raw_evidence(self):
        base = 1800000000

        def stamp(delta):
            return datetime.fromtimestamp(base + delta, timezone.utc).isoformat()

        def item(kind, **payload):
            return {"timestamp": stamp(10), "type": kind, "payload": payload}

        def settings(tier, model=ASTRA[1]):
            return item("event_msg", type="thread_settings_applied", thread_id="test",
                        thread_settings={"model": model, "service_tier": tier})

        def record(n, model=ASTRA[1], turn="one", thread="test", read=30):
            return item("token_usage_record", model=model, thread_id=thread, turn_id=turn,
                        usage=dict(input_tokens=100, output_tokens=n, total_tokens=100 + n, cached_input_tokens=read))

        def raw(n, provider=OFFICIAL, **changes):
            data = dict(at=stamp(11), provider=provider, model=ASTRA[1], status=200, inputTokens=100,
                        outputTokens=n, totalTokens=100 + n, cachedInputTokens=30)
            return {**data, **changes}

        def write(path, data):
            path.write_text("".join(json.dumps(x) + "\n" for x in data), encoding="utf8")
            os.utime(path, (base + 60, base + 60))

        context = item("turn_context", model=ASTRA[1], turn_id="one")
        data = [raw(1, responseSpeed="standard", speed="standard", speedSource="response"), raw(2),
                raw(3, requestedSpeed="fast"), raw(4, requestedSpeed="implicit"), raw(5, requestedSpeed="auto"),
                raw(6, WLB), raw(7, SUPER), raw(8, model="codex-auto-review"),
                raw(9), raw(10), raw(11, at=stamp(21)), raw(12), raw(13), raw(14), raw(15),
                raw(16), raw(16), raw(17), raw(18), raw(19), raw(20), raw(21, status=502)]
        history = [settings("priority"), context, record(1), settings("default"), record(2), record(3),
                   settings("fast"), record(4), record(5), record(6), record(7),
                   settings("fast", "codex-auto-review"), record(8, "codex-auto-review"),
                   settings("priority"), record(9), record(9), record(10, read=35), record(11),
                   record(12, thread="different"), record(13, turn="different"), settings("auto"), record(14),
                   settings("fast", ASTRA[0]), record(15), settings("priority"), record(16),
                   item("turn_context", model=ASTRA[1], turn_id="two"), record(17, turn="two"),
                   dict(settings("priority"), timestamp=stamp(12)), record(18, turn="two"),
                   settings("priority"), record(21, turn="two")]
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp,
                MODEL_ROUTER_STATE_DIR=tmp, MIMO_TOKEN_MONITOR_DATA_DIR=tmp),
              patch("usage_analysis.time.time", return_value=base + 60)):
            log = Path(tmp) / "usage-events.jsonl"
            folder = Path(tmp) / "archived_sessions"
            folder.mkdir()
            write(log, data)
            write(folder / "rollout-a.jsonl", history)
            write(folder / "rollout-b.jsonl", [context, record(19), settings("fast"), record(20)])
            write(folder / "rollout-c.jsonl", [context, settings("default"), record(20)])
            before = log.read_bytes()
            with patch("usage_events._session_events", side_effect=AssertionError("未勾选时不得补查")):
                original = analyze(7)
            report = analyze(7, True)
            self.assertIn("会话推断官方请求速度 2 笔", report.notes)
            self.assertEqual(len(report.events), len(data))
            self.assertEqual([e.speed for e in original.events[:5]], ["unknown", "unknown", "fast", "standard", "unknown"])
            self.assertEqual([e.speed for e in report.events[:5]], ["fast", "standard", "fast", "standard", "unknown"])
            self.assertEqual(report.events[2:5], original.events[2:5])
            self.assertEqual(report.events[7:], original.events[7:])
            for e, old in zip(report.events[5:7], original.events[5:7]):
                self.assertEqual(e, replace(old, speed="fast", speed_source="session"))
            for e, old in zip(report.events[:2], original.events[:2]):
                self.assertEqual(e, replace(old, speed=e.speed, speed_source="session"))
            self.assertEqual(report.events[0].response_speed, "standard")
            self.assertFalse(report.periods)
            self.assertEqual(log.read_bytes(), before)
            self.assertEqual(analyze(7).events, original.events)

    def test_input_weighted_hit_ratio_missing_zero_failed_and_legacy(self):
        small = event(11, read=516)
        large = replace(event(12), incoming=1548, total=1553, outgoing=5)
        events = [small, large, event(13, read=None), replace(event(14), failed=True),
                  replace(event(15), total=None), event(16, "unknown"), event(17, "standard")]
        standard, fast, old = rows(events)
        self.assertEqual([standard.speed, fast.speed, old.speed], ["standard", "fast", "unknown"])
        self.assertEqual((fast.tokens, fast.hit, fast.cache_missing), (2595, D(".25"), 1))
        self.assertEqual((fast.successful, fast.failed, fast.missing), (3, 1, 1))
        self.assertEqual(standard.hit, 0)
        self.assertEqual(old.tokens, 521)
        self.assertIsNone(fast.quota)
        self.assertIsNone(fast.priced.unit_cost)

    def test_same_speed_uses_observation_and_multiple_samples_without_debit(self):
        events = [event(11), event(21), event(31, "standard")]
        pts = [snap(10, 7), snap(20, 7), snap(30, 14), snap(40, 22)]
        pts += [replace(q, seconds=18000) for q in pts]
        pts += [replace(q, source="history") for q in pts]
        standard, fast = rows(events, pts)
        self.assertEqual((standard.quota, fast.quota), (8, 7))
        self.assertEqual((fast.priced.tokens, standard.priced.tokens), (1042, 521))
        self.assertEqual(fast.priced.paid, 7 * (D("670.57") / (WEEKS * 100)))
        self.assertEqual(standard.priced.paid, 8 * (D("670.57") / (WEEKS * 100)))
        self.assertEqual(fast.sources.total(), 2)
        self.assertIn("同组周窗口", fast.notes)
        self.assertNotIn("周额度按模型和速度分摊", fast.notes)

    def test_weekly_rounding_accumulates_speeds_and_excludes_free_review_and_tail(self):
        events = [event(11, "standard"), event(14, "unknown", model="codex-auto-review"),
                  event(25), event(35)]
        points = [snap(10, 7), snap(20, 7), snap(30, 22), snap(40, 22)]
        report = build(events, points)
        self.assertEqual(report.periods[0].tokens, 3 * 521)
        self.assertEqual(len(report.events), 4)
        standard, fast, review = speed_rows(report, {}, plan_settings())
        self.assertAlmostEqual(standard.quota, D(5))
        self.assertAlmostEqual(fast.quota, D(10))
        self.assertEqual((fast.tokens, fast.priced.tokens), (1042, 521))
        self.assertEqual((standard.tokens, standard.priced.tokens), (521, 521))
        self.assertIn("等待周额度变化", fast.notes)
        self.assertEqual((review.tokens, review.quota, review.priced.paid), (521, 0, 0))
        self.assertIsNone(review.per_hundred)
        self.assertFalse(replace(events[1], provider=WLB).free_review)

    def test_trailing_weekly_debit_and_no_cross_reset_carry(self):
        events = [event(15, "fast"), event(45, "standard")]
        points = [snap(10, 15), snap(20, 15), snap(30, 24), snap(40, 0), snap(50, 0)]
        standard, fast = rows(events, points)
        self.assertEqual(fast.quota, 9)
        self.assertIsNone(standard.quota)
        self.assertIsNone(standard.priced.unit_cost)
        self.assertIn("等待周额度变化", standard.notes)

    def test_official_mixed_weight_conserves_debit_and_monthly_cost(self):
        pts = [snap(10, 15), snap(20, 45)]
        events = [event(12), event(15, "standard")]
        slow, fast = rows(events, pts)
        self.assertAlmostEqual(slow.quota, D(10))
        self.assertAlmostEqual(fast.quota, D(20))
        self.assertEqual(slow.quota + fast.quota, 30)
        self.assertAlmostEqual(fast.priced.unit_cost, slow.priced.unit_cost * 2)
        self.assertAlmostEqual(fast.per_hundred * 2, slow.per_hundred)
        self.assertIn("周额度按模型和速度分摊", slow.notes)
        discounted = rows(events, pts, {"share": 25, "pro_use": 50})
        self.assertEqual(discounted[0].priced.paid * 2, slow.priced.paid)
        mixed = rows([event(12, model=ASTRA[0]), event(15, "standard")], [snap(10, 0), snap(20, 35)])
        self.assertAlmostEqual(mixed[0].quota, D(5))
        self.assertAlmostEqual(mixed[1].quota, D(30))
        self.assertEqual(sum(r.quota for r in mixed), 35)
        sol = [event(12, model="gpt-6.1-sol"), event(14, "standard", model="gpt-6.1-sol")]
        slow, fast = rows(sol, [snap(10, 0), snap(20, 35)])
        self.assertEqual((slow.quota, fast.quota), (10, 25))

    def test_plan_resets_small_samples_and_uncovered_events(self):
        events = [event(10), event(15), event(22), event(25), event(35), event(41)]
        pts = [snap(10, 0), snap(20, 10), snap(24, 90, plan=PLUS), snap(30, 100, plan=PLUS),
               snap(31, 0, plan=PLUS), snap(40, 3, plan=PLUS)]
        all_rows = {r.plan: r for r in rows(events, pts)}
        self.assertEqual(set(all_rows), {PRO, PLUS, ""})
        self.assertEqual(all_rows[PRO].quota, 10)
        self.assertEqual(all_rows[PLUS].quota, 13)
        self.assertEqual(all_rows[PLUS].tokens, 1042)
        self.assertEqual(all_rows[PLUS].priced.tokens, 521)
        self.assertAlmostEqual(all_rows[PLUS].priced.paid * 5, all_rows[PRO].priced.paid)
        self.assertIsNone(all_rows[""].quota)
        self.assertEqual(all_rows[""].tokens, 1563)
        self.assertEqual(sum(r.sources.total() for r in all_rows.values()), len(events))

    def test_unknown_speed_mixed_failures_and_missing_cannot_inherit_the_entire_debit(self):
        pts = [snap(10, 0), snap(20, 15)]
        for other in (event(12, "unknown"), replace(event(12), failed=True), event(12, "standard", read=None),
                      event(12, "fast", model="no-rate"), replace(event(12), total=None)):
            for row in rows([event(11), other], pts):
                self.assertIsNone(row.quota)
                self.assertIsNone(row.priced.unit_cost)
        legacy, = rows([event(15, "unknown")], pts)
        self.assertEqual((legacy.speed, legacy.quota), ("unknown", 15))
        for points in [[replace(q, reset=None) for q in pts], [replace(q, source="history") for q in pts],
                       [replace(q, seconds=18000) for q in pts]]:
            self.assertIsNone(rows([event(15)], points)[0].quota)
        short, = rows([event(15)], [snap(10, 0), snap(20, 4)])
        self.assertEqual(short.quota, 4)
        self.assertIsNone(short.priced.unit_cost)

    def test_wlb_collected_once_and_attributed_to_original_speed(self):
        events = [event(12, "fast", WLB), event(23, "standard", WLB, read=500)]
        pts = [snap(10, 0, WLB), snap(20, .004328, WLB), snap(30, .0058272, WLB)]
        pts += [replace(q, seconds=DAY) for q in pts]
        standard, fast = rows(events, pts)
        self.assertEqual((standard.quota, fast.quota), (D(".0006336"), D(".0051936")))
        self.assertEqual(standard.priced.tokens, 521)
        self.assertEqual(fast.priced.tokens, 521)
        self.assertAlmostEqual(fast.priced.paid, fast.quota * D("73.15") / D("522.86"))
        pending, = rows(events[:1], pts[:2])
        self.assertIsNone(pending.priced.unit_cost)
        self.assertIn("含待补扣", pending.notes)
        self.assertEqual(pending.tokens, 521)

    def test_new_supplement_split_by_speed_with_failed_retry_and_duplicate_windows(self):
        events = [event(12, "standard", WLB), event(13, "fast", WLB, read=500),
                  replace(event(14, "fast", WLB), total=None, failed=True)]
        pts = [snap(10, 0, WLB), snap(20, .004856, WLB), snap(30, .0106832, WLB)]
        standard, fast = rows(events, pts + [replace(p, seconds=DAY) for p in pts])
        for row, base in ((standard, D(".004328")), (fast, D(".000528"))):
            self.assertEqual(row.charges.count, 1)
            self.assertEqual(row.charges.extra, base * D("1.2"))
            self.assertEqual(row.charges.ratios(True), (1, 1))
            self.assertEqual(row.charges.ratios(), (D("2.2"),) * 2)
        self.assertEqual(fast.failed, 1)
        self.assertEqual(standard.quota + fast.quota, D(".0106832"))

    def test_mixed_third_party_speeds_reconcile_or_stay_unpriced(self):
        events = [event(12, "fast", SUPER), event(15, "standard", SUPER)]
        pts = [snap(10, 10, SUPER), snap(20, 9.9982688, SUPER)]
        standard, fast = rows(events, pts)
        for row in (standard, fast):
            self.assertEqual(row.quota, D(".0008656"))
            self.assertIn("已对账分摊", row.notes)
            self.assertEqual(row.priced.paid, row.quota)
        for row in rows(events, [pts[0], snap(20, 9.9974032, SUPER)]):
            self.assertIsNone(row.quota)
            self.assertIsNone(row.priced.unit_cost)
            self.assertEqual(row.tokens, 521)
            self.assertIn("区间未拆清", row.notes)
        one, = rows([events[0], replace(events[1], speed="fast", read=500)], [pts[0], snap(20, 9.97, SUPER)])
        self.assertEqual((one.quota, one.priced.paid, one.priced.tokens), (D(".03"), D(".03"), 1042))
        self.assertIn("同组区间实扣", one.notes)

    def test_partial_or_zero_usage_never_makes_the_other_turn_free(self):
        good = event(14, "fast", SUPER)
        pts = [snap(10, 4, SUPER), snap(20, 3.85, SUPER)]
        for bad in (replace(good, at=12, incoming=0, outgoing=0, total=0), replace(good, at=12, total=None),
                    replace(good, at=12, failed=True)):
            r, = rows([bad, good], pts)
            self.assertEqual((r.successful, r.tokens, r.priced.tokens), (1, 521, 0))
            self.assertIsNone(r.quota)
            self.assertIsNone(r.priced.unit_cost)
            self.assertIn("区间未拆清", r.notes)

    def test_third_party_real_price_does_not_assume_official_multiplier(self):
        for provider in (SUPER, WLB):
            events = [event(15, "standard", provider, "new-model"), event(25, "fast", provider, "new-model"),
                      event(31, "fast", provider, "new-model")]
            values = (10, 9.99, 9.96) if provider == SUPER else (0, .01, .04)
            pts = [snap(t, v, provider) for t, v in zip((10, 20, 30), values)]
            standard, fast = rows(events, pts)
            self.assertEqual([r.quota for r in (standard, fast)], [D(".01"), D(".03")])
            self.assertEqual(fast.tokens, 1042)
            self.assertEqual(fast.priced.tokens, 521)
            self.assertAlmostEqual(fast.priced.unit_cost, 3 * standard.priced.unit_cost)
            self.assertIn("无快照覆盖", fast.notes)

    def test_supergpt_currency_and_recharges(self):
        pts = [snap(10, 10, SUPER), snap(20, 9.9, SUPER), snap(30, 20, SUPER), snap(40, 19.8, SUPER)]
        pts += [replace(snap(50, 10, SUPER), unit="CNY"), replace(snap(60, 9.7, SUPER), unit="CNY")]
        by_unit = {r.unit: r for r in rows([event(i, provider=SUPER) for i in (15, 25, 35, 55)], pts, {"super": 2})}
        self.assertEqual(by_unit["USD"].priced.paid, D(".6"))
        self.assertEqual(by_unit["CNY"].priced.paid, D(".3"))
        self.assertIsNone(by_unit[""].quota)

    def test_read_only_pipeline_collects_week_intervals(self):
        base = 1800000000
        with (tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, CODEX_HOME=tmp,
                MODEL_ROUTER_STATE_DIR=tmp, MIMO_TOKEN_MONITOR_DATA_DIR=tmp),
              patch("usage_analysis.time.time", return_value=base + 60)):
            log = Path(tmp) / "usage-events.jsonl"
            raw = dict(provider=OFFICIAL, model=ASTRA[1], status=200, inputTokens=100, outputTokens=2, totalTokens=102)
            data = [dict(raw, at=datetime.fromtimestamp(base + at, timezone.utc).isoformat(),
                         requestedSpeed="fast", responseSpeed=speed) for at, speed in [(15, "standard"), (25, "fast")]]
            log.write_text("".join(json.dumps(x) + "\n" for x in data), encoding="utf8")
            save_samples([replace(snap(base + t, v), reset=base + DAY) for t, v in [(10, 0), (20, 7), (30, 15)]])
            before = log.read_bytes()
            report = analyze(7)
            fast, = speed_rows(report, {}, plan_settings())
            self.assertEqual((fast.speed, fast.quota, fast.sources), ("fast", 15, {"request": 2}))
            self.assertEqual(fast.responses, {"standard": 1, "fast": 1})
            self.assertEqual(fast.changed, 1)
            self.assertEqual(len(report.billing_periods({}, True)), 1)
            self.assertEqual(log.read_bytes(), before)

    def test_dialog_filters_do_not_reassign_cost_and_reload_keeps_tab(self):
        app = QApplication.instance() or QApplication([])
        # cleanup 执行时仍要持有 QApplication，避免先释放所有 QWidget。
        self.addCleanup(app.processEvents)
        parent = QWidget()
        parent.cfg = {}
        parent.usage_warnings = lambda: []
        dialog = UsageDialog(parent)
        self.addCleanup(parent.close)
        self.addCleanup(dialog.close)
        panel = dialog.speed_panel
        dialog.tabs.setCurrentWidget(panel)
        pts = [snap(10, 0), snap(20, 30), snap(10, 10, SUPER), snap(20, 9.99, SUPER)]
        events = [replace(event(11), response_speed="standard"), replace(event(15, "standard"), response_speed="fast"),
                  event(15, "fast", SUPER),
                  event(11, "unknown", WLB, ASTRA[0])]
        report = build(events, pts)
        dialog._loaded(report)
        self.assertEqual(dialog.official.item(0, dialog.official.columnCount() - 1).text(), "1 / 1 / 0")
        self.assertEqual(dialog.official.item(0, dialog.official.columnCount() - 2).text(), "标准 1、快速 1")
        self.assertEqual(dialog.official.item(0, dialog.official.columnCount() - 3).text(), "快速 2× 1 笔、标准 1× 1 笔")
        self.assertIn("有效 4 / 4 笔", panel.summary.text())
        self.assertEqual(dialog.third.item(0, dialog.third.columnCount() - 1).text(), "0 / 1 / 0")
        self.assertEqual(dialog.detail.item(0, dialog.detail.columnCount() - 1).text(), "1 / 1 / 0")
        self.assertEqual(panel.table.rowCount(), 4)
        self.assertEqual(panel.table.item(0, 2).text(), "标准")
        self.assertEqual(panel.table.horizontalHeaderItem(7).text(), "上游回报（笔）")
        self.assertEqual(panel.table.horizontalHeaderItem(8).text(), "计费推断")
        self.assertEqual(panel.table.item(0, 7).text(), "快速 1")
        self.assertEqual(panel.table.item(0, 8).text(), "标准 1×")
        self.assertIn("与请求档位不同", panel.description.text())
        self.assertEqual(panel.table.item(0, 5).text(), "≈周 10 个百分点")
        self.assertTrue(panel.table.item(0, 6).text().startswith("≈"))
        panel.model.setCurrentIndex(panel.model.findData(ASTRA[1]))
        self.assertEqual(panel.table.rowCount(), 3)
        panel.route.setCurrentIndex(panel.route.findData(OFFICIAL))
        panel.speed.setCurrentIndex(panel.speed.findData("fast"))
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 5).text(), "≈周 20 个百分点")
        self.assertEqual(panel.table.item(0, 7).text(), "标准 1")
        self.assertEqual(panel.table.item(0, 8).text(), "快速 2×")
        self.assertIn("无法核实逐笔扣费", panel.description.text())
        self.assertIn("官方按请求速度分组", dialog.hint.text())
        self.assertIn("分摊", panel.description.text())
        before = panel.visible[0].priced.paid
        with (patch("usage_dialog.PlanDialog.exec", return_value=QDialog.DialogCode.Accepted),
              patch("usage_dialog.PlanDialog.values", return_value={"pro": 50}),
              patch("usage_dialog.save_config", return_value=True)):
            dialog.value_panel._edit()
        self.assertEqual(panel.visible[0].priced.paid * 2, before)
        dialog._loaded(build(events[:2], pts[:2]))
        self.assertIs(dialog.tabs.currentWidget(), panel)
        self.assertEqual(panel.table.rowCount(), 1)
        self.assertEqual(panel.table.item(0, 2).text(), "快速")
        dialog._loaded(build([replace(events[0], failed=True, response_speed=None)], pts[:2]))
        self.assertIn("有效 0 / 1 笔", panel.summary.text())
        self.assertEqual(panel.table.item(0, 7).text(), "未回报 1")
        self.assertEqual(panel.table.item(0, 8).text(), "—")
        self.assertIn("无有效用量", panel.description.text())
        dialog._loaded(None)
        self.assertEqual(panel.table.rowCount(), 0)
        self.assertFalse(panel.visible)
        app.processEvents()
