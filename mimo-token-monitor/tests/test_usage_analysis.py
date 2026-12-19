"""所有统计读写只使用隔离的状态目录和合成响应。"""
import json
import os
import sqlite3
import tempfile
import unittest
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PyQt6.QtWidgets import QApplication, QWidget

import api_client
from usage_analysis import (Period, Report, analyze, cost, default_rate, parse_rate, periods, rate_key,
                            reference_rate)
from usage_dialog import RateDialog, UsageDialog, _official_row
from usage_speed import weighted_api
from usage_events import Event, read_events, supplement
from usage_history import DAY, OFFICIAL, SUPER, WLB, Sample, load_samples, record_result, samples, save_samples


def point(at, value, provider=SUPER):
    if provider == SUPER:
        return Sample(at, SUPER, 0, value, None, "USD", None, "live", "", "test")
    return Sample(at, provider, DAY * 7, value, 100, "%" if provider == OFFICIAL else "额度",
                  10000, "local_codex_auth" if provider == OFFICIAL else "live", "", "test")


def row(at=15, provider=SUPER):
    return Event(at, provider, "gpt-6.3-astra", 1000000, 10000, 1010000, 800000, 50000, 9900)


def wlb_event(at, incoming=516, read=0):
    return Event(at, WLB, "gpt-6.3-astra", incoming, 5, incoming + 5, read, 0)


def wlb_report(events, amounts, **kwargs):
    points = [point(at, value, WLB) for at, value in amounts]
    return Report(events, periods(events, points), [], periods(events, points, individual=True), **kwargs)


def iso(at):
    return datetime.fromtimestamp(at, timezone.utc).isoformat()


class AnalysisTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        env = patch.dict(os.environ, MIMO_TOKEN_MONITOR_DATA_DIR=tmp.name, CODEX_HOME=tmp.name,
                         MODEL_ROUTER_STATE_DIR=tmp.name)
        env.start()
        self.addCleanup(env.stop)

    def test_daily_raw_and_week_both_persist_without_private_fields(self):
        result = {"ok": True, "data": api_client.parse_third_party_usage({
            "isValid": True, "rate_limits": [
                {"window": "1d", "used": 2, "limit": 20, "reset_after": 500},
                {"window": "7d", "used": 99, "limit": 100, "reset_after": 800}]})}
        result["data"]["private"] = "not-for-storage"
        self.assertNotEqual(result["data"]["daily"]["used_percent"], 10)
        base = 1_800_000_000
        records = samples(WLB, result, base, "test")
        self.assertEqual([(s.value, s.cap, s.reset) for s in records], [(2, 20, base + 500), (99, 100, base + 800)])
        save_samples(records)
        self.assertEqual(load_samples(0, base), records)
        self.assertNotIn(b"not-for-storage", (self.root / "usage-history.db").read_bytes())
        with self.assertRaises(sqlite3.IntegrityError):
            save_samples([replace(records[0], at=base - 10), records[1]])
        self.assertEqual(load_samples(0, base), records)

    def test_invalid_or_stale_refresh_creates_no_measurement(self):
        for data in [{"source": "local_jsonl", "primary": {"used_percent": 80}},
                     {"source": "session_cookie", "stale": True, "primary": {"used_percent": 50}},
                     {"source": "local_codex_auth", "primary": {"used_percent": float("nan")}}]:
            record_result(OFFICIAL, {"ok": True, "data": data}, "test")
        result = api_client.parse_third_party_usage({"isValid": True,
            "rate_limits": [{"window": "7d", "limit": 20, "used": "invalid"}]})
        record_result(WLB, {"ok": True, "data": result}, "test")
        record_result(SUPER, {"ok": False, "balance": 0, "currency": "USD"}, "test")
        self.assertEqual(load_samples(0, 10**10), [])
        result = {"ok": True, "balance": 0, "currency": "USD"}
        with patch("usage_history.save_samples", side_effect=sqlite3.OperationalError("details")):
            record_result(SUPER, result, "test")
        self.assertNotIn("details", result["history_error"])
        self.assertTrue(result["ok"])

    def test_balance_and_window_splits_exclude_boundaries(self):
        points = [point(10, 5), point(20, 4), point(25, 10), point(30, 9),
                  replace(point(40, 8), unit="CNY"), replace(point(50, 7), unit="CNY", series="other")]
        events = [row(t) for t in (10, 11, 20, 21, 25, 30, 40, 50)]
        report = periods(events, points)
        self.assertEqual([p.debit for p in report], [0, 0, 1, 1])
        self.assertEqual([[e.at for e in p.events] for p in report], [[], [], [30], [11, 20]])
        self.assertEqual(report[2].reason, "余额增加")
        points = [point(10, 2, WLB), point(20, 4, WLB), point(30, 0, WLB),
                  replace(point(40, 2, WLB), reset=20000)]
        self.assertEqual([p.debit for p in periods([], points)], [0, 0, 2])

    def test_each_interval_uses_its_own_left_open_right_closed_range(self):
        points = [point(10, 10), point(20, 9), point(30, 7), point(40, 6)]
        events = [row(10), row(20), row(30), row(40)]
        one, = periods(events, points)
        self.assertEqual(one.debit, 4)
        split = periods(events, points, individual=True)
        self.assertEqual([p.debit for p in split], [1, 2, 1])
        self.assertEqual(sum(p.tokens for p in split), one.tokens)
        self.assertEqual([p.events[0].at for p in split], [40, 30, 20])

    def test_wlb_missing_used_and_no_status(self):
        data = api_client.parse_third_party_usage({"rate_limits": [
            {"window": "7d", "remaining": 30, "limit": 50},
            {"window": "1d", "limit": 40}]})
        actual, = samples(WLB, {"ok": True, "data": data}, 1800000000, "test")
        self.assertEqual((actual.value, actual.cap), (20, 50))
        wlb = row(provider=WLB)
        p = Period(point(10, 2, WLB), point(20, 2.484, WLB), [wlb])
        rates = {"|".join(rate_key(wlb, "额度")): ["1.6", ".08", "2", "8"]}
        self.assertEqual(p.compare(rates, 0)[0], "误差内相符")
        self.assertIsNone(p.capacity())

    def test_prices_and_currency_are_per_event(self):
        e = row()
        key = rate_key(e, "USD")
        self.assertEqual(reference_rate(key, "0.2"), parse_rate(["3.2", ".16", "4", "12"]))
        prices = reference_rate((*key[:3], "常规"), "0.2")
        self.assertEqual(prices, parse_rate(["1.6", ".08", "2", "8"]))
        self.assertEqual(cost(e, prices), (Decimal("0.484"),) * 2)
        self.assertEqual(cost(replace(e, write=None), prices), (Decimal("0.464"), Decimal("0.544")))
        self.assertEqual(cost(replace(e, read=None, write=None), prices), (Decimal("0.16"), Decimal("2.08")))
        self.assertEqual(rate_key(replace(e, incoming=272000), "USD")[-1], "常规")
        self.assertEqual(rate_key(e, "USD")[-1], "长")
        self.assertIsNone(reference_rate(rate_key(e, "CNY")))
        for values in (["0"] * 4, ["NaN"] * 4, ["-1"] * 4, ["inf"] * 4, [""]):
            with self.assertRaises(ValueError):
                parse_rate(values)
        rates = {"|".join(key): ["1.6", ".08", "2", "8"]}
        p = Period(point(10, 1), point(20, .516), [e])
        self.assertEqual(p.compare(rates, 0)[0], "误差内相符")
        self.assertEqual(replace(p, end=point(20, .50)).compare(rates, 5)[0], "误差内相符")
        self.assertEqual(replace(p, end=point(20, .40)).compare(rates, 5)[0], "扣减高于估算")
        self.assertEqual(replace(p, events=[replace(e, write=None)]).compare(rates, 5)[0], "缓存不全，区间相容")
        self.assertEqual(replace(p, end=replace(p.end, unit="CNY")).compare(rates, 5)[0], "待设置单价")
        self.assertIn("缺用量", replace(p, events=[replace(e, total=None)]).compare(rates, 5)[0])

    def test_default_multipliers_and_custom_rates(self):
        wlb = wlb_event(15)
        key = rate_key(wlb, "额度")
        self.assertEqual(default_rate(key), parse_rate(["17.6", ".88", "22", "88"]))
        self.assertEqual(default_rate((*key[:3], "长")), parse_rate(["35.2", "1.76", "44", "132"]))
        sup = replace(wlb, provider=SUPER, model="gpt-6.2-astra")
        self.assertEqual(default_rate(rate_key(sup, "USD")), parse_rate(["1.6", ".08", "2", "8"]))
        self.assertIsNone(default_rate(rate_key(sup, "CNY")))
        self.assertIsNone(default_rate(rate_key(replace(wlb, model="other"), "额度")))
        self.assertIsNone(default_rate(rate_key(replace(wlb, provider=OFFICIAL), "USD")))
        p = Period(point(10, 0, WLB), point(20, .0095216, WLB), [wlb])
        self.assertEqual(p.compare({}, 0), ("误差内相符", (Decimal(".0095216"),) * 2))
        self.assertEqual(p.expected({"|".join(key): ["8", ".4", "10", "40"]}), (Decimal(".004328"),) * 2)
        self.assertEqual(replace(p, events=[replace(wlb, provider=OFFICIAL)]).expected({}),
                         (Decimal(".004328"),) * 2)

    def test_new_and_legacy_supplements_share_window_without_repricing(self):
        events = [wlb_event(15), wlb_event(25, 1401), wlb_event(45)]
        # 旧 1+0.2、新 1+1.2、直接 1.2。第二次采样同时结清上一笔。
        points = [(10, 0), (20, .004328), (30, .0166016), (40, .0302912), (50, .0354848)]
        report = wlb_report(events, points)
        for _ in range(2):
            summary, = report.billing_periods({})
            self.assertEqual(summary.debit, Decimal(".0354848"))
            self.assertEqual(summary.expected({}), (summary.debit,) * 2)
            recent, extra, current, old = report.billing_periods({}, True)
            self.assertEqual(old.attributed_debit, Decimal(".0051936"))
            self.assertEqual(current.attributed_debit, Decimal(".0250976"))
            self.assertEqual(extra.collected, Decimal(".0136896"))
            self.assertEqual(recent.attributed_debit, old.attributed_debit)
            self.assertEqual(recent.compare({}, 0)[0], "误差内相符")
        self.assertFalse(any(p.settlements or p.collected for p in report.intervals + report.periods))

    def test_new_supplement_requires_unique_match_and_respects_overrides(self):
        e = wlb_event(15)
        for at in (30, 921):
            points = [(10, 0), (20, .004328), (at, .0095216)]
            report = wlb_report([e], points)
            latest = report.billing_periods({}, True)[0]
            self.assertEqual(bool(latest.collected), at == 30)
            manual = {"|".join(rate_key(e, "额度")): ["8", ".4", "10", "40"]}
            self.assertFalse(report.billing_periods(manual, True)[0].collected)
        report = wlb_report([e, wlb_event(25)], [(10, 0), (20, .004328), (30, .008656), (40, .0138496)])
        self.assertFalse(report.billing_periods({}, True)[0].collected)

    def test_new_supplement_can_follow_an_unresolved_debit(self):
        report = wlb_report([wlb_event(15), wlb_event(25, 1401)],
                            [(10, 0), (20, .004328), (30, .511408), (40, .5302912)])
        later, mixed, first = report.billing_periods({}, True)
        self.assertEqual(later.collected, Decimal(".0188832"))
        self.assertEqual(first.settled_later, Decimal(".0051936"))
        self.assertEqual(mixed.settled_later, Decimal(".0136896"))
        self.assertIn("扣减高于估算", mixed.compare({}, 0)[0])
        self.assertEqual(sum(p.attributed_debit for p in (later, mixed, first)), Decimal(".5302912"))

    def test_wlb_recorded_batches_and_independent_day_week(self):
        events = [wlb_event(16*60), wlb_event(28*60, 1401), Event(29*60, WLB, "gpt-6.3-astra",
                  None, None, None, failed=True), wlb_event(30*60, 1401), wlb_event(31*60, 1401, 1280),
                  Event(32*60, WLB, "gpt-6.3-astra", None, None, None, failed=True), wlb_event(33*60, 1335)]
        snapshots = [(15, 0), (16, .004328), (20, .0051936), (28, .0166016), (29, .0166016),
                     (30, .0280096), (31, .0296896), (32, .0296896), (33, .0405696),
                     (35, .0454688), (40, .0476448)]
        points = [replace(point(t*60, value, WLB), seconds=duration)
                  for duration in (DAY, DAY * 7) for t, value in snapshots]
        report = Report(events, periods(events, points), [], periods(events, points, individual=True))
        summary = report.billing_periods({})
        self.assertEqual(len(summary), 2)
        for p in summary:
            self.assertEqual(p.collected, Decimal(".0079408"))
            self.assertEqual(p.pending, 0)
            self.assertEqual(p.debit, Decimal(".0476448"))
            self.assertEqual(p.expected({}), (p.debit, p.debit))
            self.assertIn("2 笔缺用量", p.compare({}, 0)[0])
            self.assertIn("补扣已匹配", p.compare({}, 0)[0])
        for duration in (DAY, DAY * 7):
            rows = [p for p in report.billing_periods({}, True) if p.end.seconds == duration]
            self.assertEqual([p.collected for p in rows if p.collected],
                             list(map(Decimal, [".002176", ".0048992", ".0008656"])))
            self.assertEqual(sum(p.attributed_debit for p in rows), Decimal(".0476448"))
            for p in rows:
                if p.missing:
                    self.assertIn("缺用量", p.compare({}, 0)[0])
                else:
                    verdict, expected = p.compare({}, 0)
                    self.assertEqual(expected, (p.debit, p.debit))
                    self.assertIn("补扣已匹配" if p.events else "延迟补扣", verdict)
        self.assertFalse(any(p.collected for p in report.intervals))

    def test_wlb_one_sample_can_be_settled_in_two_batches(self):
        events = [wlb_event(13), wlb_event(15, 1401, 1280)]
        payments = [(10, 0), (20, .006008), (30, .0068736)]
        report = wlb_report(events, payments)
        paid, original = report.billing_periods({}, True)
        self.assertEqual(paid.collected, Decimal(".0008656"))
        self.assertEqual(original.pending, Decimal(".000336"))
        self.assertEqual(original.compare({}, 0)[1], (original.debit,) * 2)
        report = wlb_report(events, payments + [(40, .0072096)])
        summary, = report.billing_periods({})
        self.assertEqual(summary.pending, 0)
        self.assertEqual(summary.collected, Decimal(".0012016"))
        self.assertEqual(summary.attributed_debit, summary.debit)
        self.assertEqual(report.billing_periods({}, True)[-1].attributed_debit, summary.debit)

    def test_wlb_pending_expires_and_unrelated_charges_survive(self):
        payments = [(10, 0), (20, .004328)]
        report = wlb_report([wlb_event(15)], payments)
        for individual in (False, True):
            p, = report.billing_periods({}, individual)
            self.assertEqual(p.pending, Decimal(".0051936"))
            self.assertEqual(p.compare({}, 0), ("即时扣减，待补扣", (p.debit, p.debit)))
            self.assertEqual(p.expected({}), (Decimal(".0095216"),) * 2)
        report.analyzed_at = 921
        self.assertEqual(report.billing_periods({})[0].compare({}, 0)[0], "扣减少于估算")
        for at, amount in [(921, .0051936), (30, .0051937), (30, .0052)]:
            report = wlb_report([wlb_event(15)], payments + [(at, amount)])
            later = report.billing_periods({}, True)[0]
            self.assertEqual(later.compare({}, 100)[0], "有扣减，未找到请求")
        report = wlb_report([wlb_event(15)], payments + [(30, .0051936), (40, .0060592)])
        duplicate, matched, _ = report.billing_periods({}, True)
        self.assertEqual(duplicate.compare({}, 5)[0], "有扣减，未找到请求")
        self.assertEqual(matched.collected, Decimal(".0008656"))

    def test_wlb_matching_requires_same_window_and_reliable_cost(self):
        event = wlb_event(15)
        payments = [(10, 0), (20, .004328), (30, .0051936)]
        for change in [dict(read=None), dict(write=None), dict(failed=True), dict(model="other")]:
            report = wlb_report([replace(event, **change)], payments)
            self.assertFalse(report.billing_periods({}, True)[0].collected)
        report = wlb_report([event], payments)
        for prices in [["8", ".4", "10", "40"], ["bad"]]:
            rates = {"|".join(rate_key(event, "额度")): prices}
            self.assertFalse(report.billing_periods(rates, True)[0].collected)
        self.assertTrue(report.billing_periods({}, True)[0].collected)
        for change in [dict(series="next"), dict(reset=11000), dict(reset=None), dict(cap=200)]:
            points = [point(10, 0, WLB), point(20, .004328, WLB),
                      replace(point(25, .004328, WLB), **change), replace(point(30, .0051936, WLB), **change)]
            report = Report([event], periods([event], points), [], periods([event], points, individual=True))
            self.assertFalse(any(p.collected or p.pending for p in report.billing_periods({}, True)))

    def test_wlb_supplement_with_new_charge_or_immediate_full_cost(self):
        events = [wlb_event(15), wlb_event(25, 1401)]
        for value, pending in [(.0166016, ".0022816"), (.0188832, "0")]:
            report = wlb_report(events, [(10, 0), (20, .004328), (30, value)])
            later, first = report.billing_periods({}, True)
            self.assertEqual(first.settled_later, Decimal(".0008656"))
            self.assertEqual(later.collected, first.settled_later)
            self.assertEqual(later.pending, Decimal(pending))
            self.assertEqual(later.compare({}, 0)[1], (later.debit,) * 2)
        report = wlb_report(events[:1], [(10, 0), (20, .0051936), (30, .0060592)])
        self.assertFalse(any(p.collected or p.pending for p in report.billing_periods({}, True)))

    def test_official_windows_extrapolate_without_triple_counting(self):
        first = point(10, 20, OFFICIAL)
        last = point(20, 30, OFFICIAL)
        p = Period(first, last, [row(provider=OFFICIAL)])
        self.assertEqual(p.capacity(), (10100000, 7070000))
        self.assertIsNone(replace(p, end=replace(last, value=24)).capacity())
        self.assertIsNone(replace(p, end=replace(last, reset=None)).capacity())
        self.assertIsNone(replace(p, events=[replace(row(), total=None)]).capacity())
        data = api_client._gpt_result_with_windows({"rate_limits": {
            "primary": {"window_minutes": 10080, "used_percent": 21, "resets_at": 1800000100}
        }}, "local_codex_auth")
        self.assertEqual(samples(OFFICIAL, {"ok": True, "data": data}, 1800000000, "test"),
                         [replace(first, value=21, at=1800000000, reset=1800000100)])

    def test_five_hour_idle_reset_slides_then_locks_and_history_replays(self):
        for source in ("local_codex_auth", "history"):
            points = [replace(point(t, value, OFFICIAL), seconds=18000, reset=reset, source=source)
                      for t, value, reset in [(10, 0, 18010), (1000, 0, 19000), (1200, 0, 19200),
                                             (1300, 9, 19298), (1400, 11, 19298)]]
            events = [row(t, OFFICIAL) for t in (500, 1200, 1296, 1390)]
            window, = periods(events, points)
            self.assertEqual((window.start.at, window.end.at, window.debit), (1200, 1400, 11))
            self.assertEqual(window.events, events[2:])
            self.assertEqual(window.idle_tokens, 2020000)
            self.assertEqual(window.attribution().debit, 11)
            self.assertEqual(periods(events, points), [window])
            self.assertEqual(len(events), 4)
            self.assertEqual(points[0].at, 10)

    def test_fixed_zero_baseline_and_reset_do_not_share_requests(self):
        points = [replace(point(t, v, OFFICIAL), seconds=18000, reset=reset)
                  for t, v, reset in [(100, 0, 18100), (500, 0, 18100), (560, 6, 18100),
                                      (18101, 0, 36101), (18161, 8, 36101)]]
        newer, older = periods([row(510, OFFICIAL)], points)
        self.assertEqual(older.start.at, 100)
        self.assertEqual(older.attributed_debit, 6)
        self.assertEqual(newer.attributed_debit, 0)
        self.assertEqual(newer.attribution().unmatched, [(18161, 8, "无匹配请求")])
        self.assertIsNone(newer.attribution().capacity(newer.end))

    def test_official_unmatched_debit_and_tokens_excluded_together(self):
        points = [replace(point(t, v, OFFICIAL), seconds=18000, reset=18010)
                  for t, v in [(10, 0), (30, 0), (40, 6), (60, 7), (600, 12), (700, 12)]]
        events = [replace(row(t, OFFICIAL), speed="standard") for t in (20, 40, 110, 650)]
        window, = periods(events, points)
        a = window.attribution()
        self.assertEqual(a.events, events[:2])
        self.assertEqual(a.debit, 6)
        self.assertEqual(a.debit + sum(v for _, v, _ in a.unmatched), window.debit)
        self.assertEqual(a.capacity(window.end), 33666667)
        self.assertEqual(window.capacity()[0], 33666667)
        result, detail = _official_row(window, "test", "astra")
        self.assertEqual(result[6:9], ["12", "6", "6"])
        self.assertIn("未归属扣减 6 个百分点", detail)
        self.assertEqual(result[12:15], ["4,040,000", "2,020,000", "2,020,000"])
        self.assertEqual(result[5], "≈ 154.67")
        self.assertIn("无匹配请求", result[18])
        self.assertIn("请求超出匹配时限", result[18])
        self.assertEqual(len(window.events), 4)

    def test_failed_batch_threshold_missing_rate_and_weighted_cost(self):
        events = [replace(row(11, OFFICIAL), failed=True), row(12, OFFICIAL), row(23, OFFICIAL)]
        window, = periods(events, [point(t, v, OFFICIAL) for t, v in [(10, 0), (20, 10), (30, 14)]])
        a = window.attribution()
        self.assertEqual(a.events, events[-1:])
        self.assertEqual(a.debit, 4)
        self.assertIsNone(a.capacity(window.end))
        self.assertEqual(a.unmatched, [(20, 10, "异常或缺用量")])
        self.assertIsNone(weighted_api(a.events))
        standard = replace(events[-1], speed="standard")
        fast = replace(standard, speed="fast")
        self.assertEqual(weighted_api([standard, fast]), (Decimal("13.92"),) * 2)
        self.assertIsNone(weighted_api([standard, replace(fast, model="unpriced")]))
        low, high = weighted_api([replace(fast, read=None)])
        self.assertLess(low, high)

    def test_sparse_five_hour_window_is_bounded_without_mutating_points(self):
        points = [replace(point(t, v, OFFICIAL), seconds=18000, reset=reset)
                  for t, v, reset in [(10, 0, 18010), (600, 5, 18550), (18540, 8, 18550)]]
        window, = periods([row(50, OFFICIAL), row(548, OFFICIAL)], points)
        self.assertEqual(window.end.at - window.start.at, 18000)
        self.assertEqual(points[0].at, 10)
        self.assertEqual([e.at for e in window.events], [548])
        self.assertEqual(window.debit, 8)
        self.assertIsNone(window.attribution().capacity(replace(window.end, reset=None)))

    def test_log_history_unique_matching_and_dedup(self):
        path = self.root / "usage-events.jsonl"
        event = {"at": iso(100), "model": SUPER + "/gpt-6.3-astra", "provider": SUPER,
                 "status": 200, "inputTokens": 10, "outputTokens": 2, "totalTokens": 12}
        path.write_text("broken\n" + json.dumps(event) + "\n", encoding="utf-8")
        saved = path.read_bytes()
        rows, notes = read_events(0, 200, lambda: False)
        self.assertEqual(len(notes), 1)
        self.assertIsNone(rows[0].read)
        folder = self.root / "archived_sessions"
        folder.mkdir()
        usage = {"input_tokens": 10, "output_tokens": 2, "total_tokens": 12,
                 "cached_input_tokens": 9, "cache_write_input_tokens": 0}
        context = json.dumps({"type": "turn_context", "payload": {"model": "gpt-6.3-astra"}})
        line = json.dumps({"timestamp": iso(101), "type": "event_msg",
                           "payload": {"type": "token_count", "info": {"last_token_usage": usage},
                                       "rate_limits": {"limit_id": "codex", "primary": {
                                           "window_minutes": 10080, "used_percent": 20, "resets_at": 2000}}}})
        (folder / "rollout-test.jsonl").write_text("\n".join([context, line, line]), encoding="utf-8")
        self.assertFalse(supplement(rows, 0, lambda: False, []))
        self.assertEqual(rows[0].read, 9)
        self.assertIsNone(rows[0].write)
        official = replace(rows[0], provider=OFFICIAL)
        self.assertEqual(len(supplement([official], 0, lambda: False, [])), 1)
        self.assertFalse(supplement([official, *rows], 0, lambda: False, []))
        self.assertEqual(path.read_bytes(), saved)
        with self.assertRaises(InterruptedError):
            read_events(0, 200, lambda: True)

    def test_workers_collect_without_storing_raw_response(self):
        import widget
        app = QApplication.instance() or QApplication([])
        wlb = widget.ThirdPartyFetchWorker("https://example.test")
        official = widget.GPTFetchWorker()
        supergpt = widget.SuperGPTBalanceWorker()
        wlb.series = official.series = supergpt.series = "isolated"
        data = api_client.parse_third_party_usage({"rate_limits": [
            {"window": "1d", "used": 1, "limit": 20}, {"window": "7d", "used": 3, "limit": 40}]})
        auth = {"source": "local_codex_auth", "secondary": {"used_percent": 7}}
        with (patch("widget.provider_keys.read_key", return_value="sample-only"),
              patch("widget.api_client.fetch_third_party_usage", return_value={"ok": True, "data": data}),
              patch("widget.api_client.fetch_gpt_weekly_usage", return_value={"ok": True, "data": auth}),
              patch("widget.supergpt_balance.fetch_balance", return_value={
                  "ok": True, "currency": "USD", "balance": 4, "private": "sample-only"})):
            for worker in (wlb, official, supergpt):
                worker.run()
        app.processEvents()
        measured = load_samples(0, 10**10)
        self.assertEqual(len(measured), 4)
        self.assertEqual({(p.provider, p.value) for p in measured},
                         {(WLB, 1), (WLB, 3), (OFFICIAL, 7), (SUPER, 4)})
        self.assertNotIn(b"sample-only", (self.root / "usage-history.db").read_bytes())

    def test_wlb_dialog_breakdown_and_override_reset(self):
        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        parent.cfg = {}
        parent.usage_warnings = lambda: []
        dialog = UsageDialog(parent)
        report = wlb_report([wlb_event(15)], [(10, 0), (20, .004328), (30, .0051936)])
        dialog._loaded(report)
        self.assertEqual(dialog.third.item(0, 7).text(), "已补扣 0.0008656")
        dialog.individual.setChecked(True)
        self.assertEqual(dialog.third.item(0, 6).text(), "WLB 延迟补扣")
        self.assertEqual(dialog.third.item(1, 7).text(), "后续补扣 0.0008656")
        self.assertEqual(dialog.third.item(1, 5).text(), "0")
        editor = RateDialog(report.rate_keys(), {}, dialog)
        self.assertEqual(editor.table.item(0, 4).text(), "17.6")
        editor._save()
        self.assertEqual(editor.rates, {})
        editor = RateDialog(report.rate_keys(), {}, dialog)
        editor.table.item(0, 4).setText("8.5")
        editor._save()
        parent.cfg["usage_rates"] = editor.rates
        dialog._render()
        self.assertEqual(dialog.third.item(0, 6).text(), "有扣减，未找到请求")
        editor = RateDialog(report.rate_keys(), editor.rates, dialog)
        self.assertEqual(editor.table.item(0, 4).text(), "8.5")
        editor._preset("1.2", WLB)
        self.assertEqual(editor.table.item(0, 4).text(), "9.6")
        dialog.close()
        parent.close()

    def test_dialog_and_single_run(self):
        app = QApplication.instance() or QApplication([])
        parent = QWidget()
        parent.cfg = {}
        parent.usage_warnings = lambda: []
        dialog = UsageDialog(parent)
        points = [point(10, 1), point(20, .072), point(10, 20, OFFICIAL), point(20, 30, OFFICIAL)]
        events = [row(), row(provider=OFFICIAL)]
        report = Report(events, periods(events, points), [])
        dialog._loaded(report)
        self.assertEqual(dialog.third.item(0, 6).text(), "误差内相符")
        self.assertEqual(dialog.official.item(0, 2).text(), "70%")
        self.assertEqual(dialog.detail.rowCount(), 2)
        editor = RateDialog(report.rate_keys(), {}, dialog)
        self.assertEqual(Decimal(editor.table.item(0, 4).text()), Decimal("3.2"))
        editor._preset("0.24")
        editor._save()
        self.assertEqual(Decimal(next(iter(editor.rates.values()))[0]), Decimal("3.84"))
        editor = RateDialog(report.rate_keys(), editor.rates, dialog)
        for col in range(4, 8):
            editor.table.item(0, col).setText("")
        editor._save()
        self.assertEqual(editor.rates, {})
        parent.cfg["usage_rates"] = editor.rates
        dialog._render()
        self.assertEqual(dialog.third.item(0, 6).text(), "误差内相符")
        self.assertEqual(analyze(1).events, [])
        with patch("usage_dialog.analyze", return_value=report):
            dialog.reload()
            self.assertTrue(dialog.reader.wait(5000))
            app.processEvents()
            self.assertIsNone(dialog.reader)
        dialog.close()
        parent.close()
