"""AD 反馈记录：识别与解析、三种时间窗、跨午夜合并、跟着行程链条走的分页。"""

import json
import re
import unittest
from datetime import datetime, timedelta, timezone

import lix_test_support  # noqa: F401  把 scripts/ 加进导入路径
from lix_test_support import FAKE_VIN
from lix import config, feedback
from lix.errors import EXIT_USAGE, LixError

TZ = config.TZ
GAP = timedelta(minutes=120)


def at(text):
    """把“[月-]日 时:分”写成 2026 年的北京时间；月份不写时默认 10 月。"""
    match = re.fullmatch(r"(?:(\d{1,2})-)?(\d{1,2}) (\d{1,2}):(\d{2})", text)
    return datetime(2026, int(match.group(1) or 10), int(match.group(2)), int(match.group(3)), int(match.group(4)), tzinfo=TZ)


def stamp(moment):
    return int(moment.timestamp() * 1000)


def notice(moment, content="假反馈正文", message_id=None, delay=150):
    title = "您%d月%d日%d点%d分的AD反馈成功" % (moment.month, moment.day, moment.hour, moment.minute)
    return {"messageId": message_id or "fake-id-" + moment.strftime("%m%d%H%M") + "-" + content, "category": "notice", "title": title,
            "summary": "处理进度： 处理中\n\n反馈内容: " + content, "status": 1,
            "action": json.dumps({"router": "https://www.lixiang.com/community/detail/circle/1-feedback.html",
                                  "type": 200, "messageType": "notice"}, ensure_ascii=False),
            "sendOn": stamp(moment + timedelta(seconds=delay))}


def other(moment, message_id="fake-other"):
    return {"messageId": message_id, "category": "notice", "title": "收到本次理想智能驾驶行程统计", "summary": "假的其他通知",
            "action": json.dumps({"router": "https://www.lixiang.com/x", "type": 5}), "sendOn": stamp(moment)}


def pages_fetcher(pages):
    calls = []

    def fetch(page_number):
        calls.append(page_number)
        return feedback.Page(list(pages[page_number]) if page_number < len(pages) else [], len(pages))
    return fetch, calls


class ParseTest(unittest.TestCase):
    def test_ad_feedback_notice_is_recognized_and_split_into_time_and_content(self):
        record = feedback.parse(notice(at("22 0:02"), content="这是一个假想的园区入口\n第二行", message_id="fake-id-one"))
        self.assertEqual(record.feedback_at, at("22 0:02"))
        self.assertEqual(record.sent_at, at("22 0:02") + timedelta(seconds=150))
        self.assertEqual(record.content, "这是一个假想的园区入口\n第二行")
        self.assertEqual(record.message_id, "fake-id-one")

    def test_type_may_come_as_text_and_colon_may_be_full_width_or_half_width(self):
        item = notice(at("21 23:40"))
        item["action"] = json.dumps({"type": "200"})
        item["summary"] = "处理进度: 已 受理\n反馈内容：　假正文　"
        self.assertEqual(feedback.parse(item).content, "假正文")

    def test_anything_that_is_not_an_ad_feedback_notice_is_ignored(self):
        base = notice(at("21 23:40"))
        variants = []
        for change in ({"action": json.dumps({"type": 5})}, {"action": json.dumps({"type": 200.0})}, {"action": "not json"},
                       {"action": json.dumps([200])}, {"action": None}, {"title": "收到本次理想智能驾驶行程统计"},
                       {"title": "您10月21日23点40分的AD反馈成功｜更多"}, {"title": None}, {"sendOn": None}, {"sendOn": "soon"}):
            variants.append({**base, **change})
        for item in variants:
            with self.subTest(item={k: item[k] for k in ("title", "action")}):
                self.assertIsNone(feedback.parse(item))

    def test_year_comes_from_the_send_time_and_rolls_back_on_new_year(self):
        new_year = notice(datetime(2026, 12, 31, 23, 58, tzinfo=TZ))
        new_year["sendOn"] = stamp(datetime(2027, 1, 1, 0, 2, tzinfo=TZ))
        self.assertEqual(feedback.parse(new_year).feedback_at, datetime(2026, 12, 31, 23, 58, tzinfo=TZ))
        self.assertEqual(feedback.parse(new_year).sent_at, datetime(2027, 1, 1, 0, 2, tzinfo=TZ))
        # 平时标题里的时间不会晚于发出时间，年份就是发出时间的年份。
        self.assertEqual(feedback.parse(notice(at("12-19 10:00"))).feedback_at.year, 2026)

    def test_impossible_dates_are_ignored_while_leap_day_is_accepted(self):
        self.assertIsNone(feedback.parse(notice(at("21 23:40")) | {"title": "您2月30日23点40分的AD反馈成功"}))
        leap = notice(datetime(2028, 2, 29, 23, 58, tzinfo=TZ))
        self.assertEqual(feedback.parse(leap).feedback_at, datetime(2028, 2, 29, 23, 58, tzinfo=TZ))

    def test_summary_without_the_expected_prefix_is_kept_whole(self):
        item = notice(at("21 23:40"))
        item["summary"] = "格式变了，但正文还在：假正文"
        self.assertEqual(feedback.parse(item).content, "格式变了，但正文还在：假正文")

    def test_notice_without_a_message_id_can_still_be_parsed(self):
        item = notice(at("21 23:40"))
        del item["messageId"]
        self.assertEqual(feedback.parse(item).content, "假反馈正文")


class WindowTest(unittest.TestCase):
    def test_default_window_is_today_in_beijing_time_regardless_of_the_machine_clock_zone(self):
        # 运行机器的时钟按 UTC 给：UTC 的 18 日 17:30，北京时间已是 19 日凌晨 1:30。
        now = datetime(2026, 12, 18, 17, 30, tzinfo=timezone.utc)
        window = feedback.resolve_window(now=now)
        self.assertEqual((window.start, window.end, window.kind, window.merge_back, window.merge_forward),
                         (at("12-19 0:00"), now, "today", True, False))

    def test_date_window_covers_that_calendar_day_and_merges_both_ways(self):
        now = at("12-19 9:00")
        window = feedback.resolve_window(now=now, date="2026-10-21")
        self.assertEqual((window.start, window.end, window.kind, window.merge_back, window.merge_forward),
                         (at("10-21 0:00"), at("10-22 0:00"), "date", True, True))
        window = feedback.resolve_window(now=now, date="2026-10-21", merge=False)
        self.assertEqual((window.merge_back, window.merge_forward), (False, False))

    def test_explicit_range_is_taken_literally_and_never_merged(self):
        now = at("12-19 9:00")
        window = feedback.resolve_window(now=now, start="2026-10-21 22:00", end="2026-10-22 02:00")
        self.assertEqual((window.start, window.end, window.kind, window.merge_back, window.merge_forward),
                         (at("10-21 22:00"), at("10-22 2:00"), "range", False, False))
        window = feedback.resolve_window(now=now, start="2026-10-21")
        self.assertEqual((window.start, window.end), (at("10-21 0:00"), now))

    def test_moment_text_accepts_the_ways_people_write_it(self):
        now = at("12-19 9:00")
        for text in ("2026-10-21 22:00", "2026-10-21T22:00", "2026-10-21 22:00:00", "2026/10/21 22:00", "2026年10月21日22:00", "2026-10-21 22:00:00.000"):
            with self.subTest(text=text):
                self.assertEqual(feedback.parse_moment(text), at("10-21 22:00"))
        self.assertEqual(feedback.parse_moment("2026-10-21"), at("10-21 0:00"))

    def test_unusable_ranges_are_usage_errors(self):
        now = at("12-19 9:00")
        cases = [dict(start="yesterday"), dict(start="2026-10-21 22:00", end="2026-10-21 21:00"),
                 dict(start="2026-13-01"), dict(date="2026-02-30"), dict(date="10-21"),
                 dict(date="2026-10-21 00:00:30"), dict(start="2026-10-21", date="2026-10-22")]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(LixError) as caught:
                feedback.resolve_window(now=now, **case)
            self.assertEqual((caught.exception.status, caught.exception.exit_code), ("usage", EXIT_USAGE))


class CollectTest(unittest.TestCase):
    def run_collect(self, pages, now, **options):
        fetch, calls = pages_fetcher(pages)
        window = feedback.resolve_window(now=now, **options)
        records, complete = feedback.collect(fetch, window)
        return [(record.feedback_at.strftime("%m-%d %H:%M"), record.content) for record in records], complete, calls, window

    def test_a_trip_crossing_midnight_is_returned_whole_for_the_default_query(self):
        trip = [at("10-22 0:35"), at("10-22 0:25"), at("10-22 0:12"), at("10-22 0:02"), at("10-21 23:50"), at("10-21 23:40")]
        records, complete, calls, _ = self.run_collect([[notice(moment, "假反馈%d" % index) for index, moment in enumerate(trip)]],
                                                       at("10-22 9:00"))
        self.assertEqual([moment for moment, _ in records], ["10-22 00:35", "10-22 00:25", "10-22 00:12", "10-22 00:02", "10-21 23:50", "10-21 23:40"])
        self.assertEqual([content for _, content in records], ["假反馈0", "假反馈1", "假反馈2", "假反馈3", "假反馈4", "假反馈5"])
        self.assertTrue(complete)
        # 接口说了总共只有一页，链条到头与否就没有悬念，不再多取。
        self.assertEqual(calls, [0])

    def test_chain_breaks_when_two_feedbacks_are_more_than_two_hours_apart(self):
        trip = [at("10-22 0:30"), at("10-21 22:40"), at("10-21 20:00"), at("10-21 8:00")]
        records, _, calls, _ = self.run_collect([[notice(moment) for moment in trip] + [other(at("10-21 19:00"))]], at("10-22 9:00"))
        self.assertEqual([moment for moment, _ in records], ["10-22 00:30", "10-21 22:40"])
        self.assertEqual(calls, [0])

    def test_cross_midnight_chains_from_after_midnight_not_fixed_two_hours_before_midnight(self):
        # 0 点后的 01:40 距 23:50 在 2 小时内，再向前递推 22:00、20:10 均在 2 小时内，直到 18:05 超过 2 小时断开。
        chained = [at("10-22 1:40"), at("10-21 23:50"), at("10-21 22:00"), at("10-21 20:10"), at("10-21 18:05")]
        records, complete, _, _ = self.run_collect([[notice(moment) for moment in chained]], at("10-22 9:00"))
        self.assertEqual(([moment for moment, _ in records], complete),
                         (["10-22 01:40", "10-21 23:50", "10-21 22:00", "10-21 20:10"], True))
        # 0 点后第一条在 02:05，距 23:55 超过 2 小时：尽管 23:55 在 0 点前两小时内，也不并入。
        disconnected = [at("10-22 2:05"), at("10-21 23:55")]
        records, _, _, _ = self.run_collect([[notice(moment) for moment in disconnected]], at("10-22 9:00"))
        self.assertEqual([moment for moment, _ in records], ["10-22 02:05"])

    def test_exactly_two_hours_apart_is_still_one_trip(self):
        trip = [at("10-22 0:30"), at("10-21 22:30"), at("10-21 20:29")]
        records, _, _, _ = self.run_collect([[notice(moment) for moment in trip]], at("10-22 9:00"))
        self.assertEqual([moment for moment, _ in records], ["10-22 00:30", "10-21 22:30"])

    def test_a_trip_that_stretches_over_hours_is_followed_across_pages(self):
        # 20:00 → 21:30 → 23:00 → 00:30 → 02:00 → 03:30，每条间隔 90 分钟；中间夹着别的通知，每页只有 3 条。
        moments = [at("10-22 3:30"), at("10-22 2:00"), at("10-22 0:30"), at("10-21 23:00"), at("10-21 21:30"), at("10-21 20:00")]
        items = [other(at("10-22 8:00")), other(at("10-22 7:00"))]
        for index, moment in enumerate(moments):
            items += [notice(moment, "假反馈%d" % index), other(moment - timedelta(minutes=5), "fake-other-%d" % index)]
        # 链条最早一条在 20:00，所以必须取到 17:50 之前；17:40 的那条通知在最后一页（第 5 页）。
        items += [other(at("10-21 17:40"), "fake-old")]
        pages = [items[index:index + 3] for index in range(0, len(items), 3)]
        records, complete, calls, _ = self.run_collect(pages, at("10-22 9:00"))
        self.assertEqual([content for _, content in records], ["假反馈%d" % index for index in range(6)])
        self.assertTrue(complete)
        self.assertEqual(calls, list(range(len(pages))))

    def test_chain_may_end_before_the_window_start_without_more_pages(self):
        pages = [[notice(at("10-22 0:30")), notice(at("10-21 22:40")), notice(at("10-21 20:00")), other(at("10-21 19:30"))],
                 [other(at("10-21 19:00")), notice(at("10-21 8:00"))]]
        records, complete, calls, _ = self.run_collect(pages, at("10-22 9:00"))
        self.assertEqual(([moment for moment, _ in records], complete, calls), (["10-22 00:30", "10-21 22:40"], True, [0]))

    def test_date_query_merges_forward_and_backward_and_follows_the_chain(self):
        # 查 10 月 21 日。前一天 22:00、23:50 与当天 01:00 间隔都在两小时内，是同一趟，要并进来；
        # 它们排在第 5 页，中间隔着四页别的通知。当天 23:30 到次日 00:40 也是同一趟；00:40 到 03:00 隔了两个多小时，不算。
        pages = [[other(at("10-23 9:00")), notice(at("10-22 3:00")), notice(at("10-22 0:40"))],
                 [notice(at("10-21 23:30")), notice(at("10-21 22:00")), other(at("10-21 12:00"))],
                 [notice(at("10-21 8:00")), other(at("10-21 7:00")), notice(at("10-21 1:00"))],
                 [other(at("10-21 0:30")), other(at("10-20 23:59")), other(at("10-20 23:30"))],
                 [notice(at("10-20 23:50")), notice(at("10-20 22:00")), notice(at("10-20 19:00"))]]
        records, complete, calls, _ = self.run_collect(pages, at("10-25 9:00"), date="2026-10-21")
        self.assertEqual([moment for moment, _ in records],
                         ["10-22 00:40", "10-21 23:30", "10-21 22:00", "10-21 08:00", "10-21 01:00", "10-20 23:50", "10-20 22:00"])
        self.assertEqual((complete, calls), (True, [0, 1, 2, 3, 4]))
        records, _, _, _ = self.run_collect(pages, at("10-25 9:00"), date="2026-10-21", merge=False)
        self.assertEqual([moment for moment, _ in records], ["10-21 23:30", "10-21 22:00", "10-21 08:00", "10-21 01:00"])

    def test_explicit_range_is_strict(self):
        items = [notice(at("10-22 0:40")), notice(at("10-22 0:02")), notice(at("10-21 23:50")), notice(at("10-21 22:00"))]
        records, complete, calls, _ = self.run_collect([items], at("10-22 9:00"), start="2026-10-21 23:00", end="2026-10-22 0:30")
        self.assertEqual(([moment for moment, _ in records], complete), (["10-22 00:02", "10-21 23:50"], True))

    def test_nothing_today_returns_nothing(self):
        records, complete, calls, _ = self.run_collect([[notice(at("10-21 23:50")), other(at("10-21 23:00"))]], at("10-22 9:00"))
        self.assertEqual((records, complete, calls), ([], True, [0]))

    def test_feedbacks_from_the_same_minute_are_all_kept_in_notice_order(self):
        items = [notice(at("10-22 8:00"), "第一份", "fake-a"), notice(at("10-22 8:00"), "第二份", "fake-b"), notice(at("10-22 8:00"), "第三份", "fake-c")]
        records, _, _, _ = self.run_collect([items], at("10-22 9:00"))
        self.assertEqual([content for _, content in records], ["第一份", "第二份", "第三份"])

    def test_a_notice_repeated_across_a_page_boundary_is_listed_once(self):
        repeated = notice(at("10-22 8:00"), "同一份", "fake-same")
        records, _, _, _ = self.run_collect([[repeated, notice(at("10-22 7:00"), "另一份", "fake-other-1")],
                                             [repeated, other(at("10-21 10:00"))]], at("10-22 9:00"))
        self.assertEqual([content for _, content in records], ["同一份", "另一份"])

    def test_paging_stops_at_the_cap_and_says_the_answer_may_be_incomplete(self):
        def endless(page_number):
            moment = at("10-22 9:00") - timedelta(minutes=100) * (page_number + 1)
            return feedback.Page([notice(moment, "假反馈%d" % page_number)], 100000)
        window = feedback.resolve_window(now=at("10-22 9:00"))
        records, complete = feedback.collect(endless, window, max_pages=5)
        self.assertEqual((len(records), complete), (5, False))

    def test_order_follows_the_notices_and_can_be_flipped(self):
        window = feedback.resolve_window(now=at("10-22 9:00"))
        newest, older = feedback.parse(notice(at("10-22 8:00"), "新的", "fake-new")), feedback.parse(notice(at("10-22 7:00"), "旧的", "fake-old"))
        result = feedback.result([newest, older], window, {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车"}, complete=True, now=at("10-22 9:00"))
        self.assertEqual(result, {
            "ok": True, "generated_at": "2026-10-22 09:00", "timezone": "Asia/Shanghai",
            "range": {"from": "2026-10-22 00:00", "to": "2026-10-22 09:00", "kind": "today", "merged": True},
            "complete": True, "count": 2,
            "vehicle": {"vin": FAKE_VIN, "plate": "假A00000", "nickname": "假车"},
            "records": [{"vin": FAKE_VIN, "time": "2026-10-22 08:00", "content": "新的"},
                        {"vin": FAKE_VIN, "time": "2026-10-22 07:00", "content": "旧的"}]})
        flipped = feedback.result([newest, older], window, None, complete=False, now=at("10-22 9:00"), oldest_first=True)
        self.assertEqual([record["time"] for record in flipped["records"]], ["2026-10-22 07:00", "2026-10-22 08:00"])
        self.assertEqual((flipped["vehicle"], flipped["records"][0]["vin"], flipped["complete"]), (None, None, False))


if __name__ == "__main__":
    unittest.main()
