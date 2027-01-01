#!/usr/bin/env python3
"""Тесты для pc_check.py.

Запуск:
    py -m unittest -v
"""

from __future__ import annotations

import unittest
from unittest import mock

import pc_check


class TestFormat(unittest.TestCase):
    def test_fmt_gb_small(self) -> None:
        self.assertEqual(pc_check.fmt_gb(512 * 1024 ** 2), "0.5 ГБ")

    def test_fmt_gb_large(self) -> None:
        self.assertEqual(pc_check.fmt_gb(512 * 1024 ** 3), "512 ГБ")

    def test_fmt_gb_boundary(self) -> None:
        self.assertEqual(pc_check.fmt_gb(100 * 1024 ** 3), "100 ГБ")

    def test_fmt_uptime_minutes(self) -> None:
        self.assertEqual(pc_check.fmt_uptime(0), "0 мин")
        self.assertEqual(pc_check.fmt_uptime(59 * 60 + 59), "59 мин")

    def test_fmt_uptime_hours(self) -> None:
        self.assertEqual(pc_check.fmt_uptime(3660), "1 ч 1 мин")

    def test_fmt_uptime_days(self) -> None:
        self.assertEqual(pc_check.fmt_uptime(90061), "1 д 1 ч 1 мин")

    def test_truncate_short(self) -> None:
        self.assertEqual(pc_check.truncate("abc", 5), "abc")

    def test_truncate_long(self) -> None:
        self.assertEqual(pc_check.truncate("abcdefgh", 5), "ab...")


class TestSummary(unittest.TestCase):
    @staticmethod
    def make(*statuses: str) -> list[pc_check.Check]:
        return [pc_check.Check(f"c{i}", "v", status) for i, status in enumerate(statuses)]

    def test_all_ok_code(self) -> None:
        counts, code = pc_check.summarize(self.make("OK", "ИНФО", "Н/Д"))
        self.assertEqual(code, 0)
        self.assertEqual(counts["OK"], 1)
        self.assertEqual(counts["ИНФО"], 1)
        self.assertEqual(counts["Н/Д"], 1)
        self.assertEqual(counts["ВНИМАНИЕ"], 0)

    def test_warning_code(self) -> None:
        _, code = pc_check.summarize(self.make("OK", "ВНИМАНИЕ"))
        self.assertEqual(code, 1)

    def test_problem_code(self) -> None:
        _, code = pc_check.summarize(self.make("OK", "ПРОБЛЕМА"))
        self.assertEqual(code, 2)

    def test_problem_overrides_warning(self) -> None:
        _, code = pc_check.summarize(self.make("ВНИМАНИЕ", "ПРОБЛЕМА"))
        self.assertEqual(code, 2)

    def test_empty(self) -> None:
        counts, code = pc_check.summarize([])
        self.assertEqual(code, 0)
        self.assertEqual(counts, {"OK": 0, "ВНИМАНИЕ": 0, "ПРОБЛЕМА": 0, "Н/Д": 0, "ИНФО": 0})

    def test_format_summary_skips_zero(self) -> None:
        counts = {"OK": 2, "ВНИМАНИЕ": 1, "ПРОБЛЕМА": 0, "Н/Д": 0, "ИНФО": 1}
        self.assertEqual(pc_check.format_summary(counts), "Итог: OK: 2, инфо: 1, внимание: 1")

    def test_format_summary_order(self) -> None:
        counts = {"OK": 1, "ВНИМАНИЕ": 1, "ПРОБЛЕМА": 1, "Н/Д": 1, "ИНФО": 1}
        self.assertEqual(
            pc_check.format_summary(counts),
            "Итог: OK: 1, инфо: 1, внимание: 1, проблемы: 1, нет данных: 1",
        )


class TestRecordHelpers(unittest.TestCase):
    def test_resample_short(self) -> None:
        self.assertEqual(pc_check._resample([1.0, 2.0], 5), [1.0, 2.0])

    def test_resample_takes_max(self) -> None:
        self.assertEqual(pc_check._resample([1.0, 9.0, 2.0, 3.0], 2), [9.0, 3.0])

    def test_fill_gaps(self) -> None:
        self.assertEqual(pc_check._fill_gaps([None, 5.0, None, 7.0]), [0.0, 5.0, 5.0, 7.0])

    def test_vertical_chart_lines(self) -> None:
        lines = pc_check.vertical_chart("t", [100.0, 0.0], [0.0, 1.0], width=4, height=4)
        self.assertEqual(len(lines), 7)
        self.assertIn("█", lines[1])
        self.assertIn("0с", lines[-1])
        self.assertIn("1с", lines[-1])

    def test_vertical_chart_empty(self) -> None:
        self.assertEqual(pc_check.vertical_chart("t", [], [], width=4), [])

    def test_stat_check_no_data(self) -> None:
        result = pc_check._stat_check("x", [None, None], "%", 80, 92)
        self.assertEqual(result.status, "Н/Д")

    def test_stat_check_statuses(self) -> None:
        self.assertEqual(pc_check._stat_check("x", [10.0, 20.0], "%", 85, 95).status, "OK")
        self.assertEqual(pc_check._stat_check("x", [94.0], "%", 85, 95).status, "ВНИМАНИЕ")
        self.assertEqual(pc_check._stat_check("x", [95.0], "%", 85, 95).status, "ПРОБЛЕМА")


class TestFallbacks(unittest.TestCase):
    """Поведение без PowerShell, без батареи и без сети: проверки не падают."""

    def test_services_without_powershell(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=None):
            result = pc_check.check_services()
        self.assertEqual(result[0].status, "Н/Д")

    def test_smart_without_powershell(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=None):
            result = pc_check.check_smart()
        self.assertEqual(result[0].status, "Н/Д")

    def test_eventlog_without_powershell(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=None):
            result = pc_check.check_eventlog()
        self.assertEqual(result[0].status, "Н/Д")

    def test_top_processes_without_powershell(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=None):
            result = pc_check.check_top_processes()
        self.assertEqual(result[0].status, "Н/Д")

    def test_battery_without_powershell(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=None):
            result = pc_check.check_battery()
        self.assertEqual(result[0].status, "Н/Д")

    def test_battery_on_desktop(self) -> None:
        with mock.patch.object(pc_check, "run_ps", return_value=""):
            result = pc_check.check_battery()
        self.assertEqual(result[0].status, "Н/Д")

    def test_network_no_internet(self) -> None:
        with mock.patch.object(pc_check, "_ping_ms", return_value=None):
            result = pc_check.check_network()
        self.assertEqual(result[0].status, "ВНИМАНИЕ")
        self.assertIn("Нет доступа", result[0].value)

    def test_network_no_dns(self) -> None:
        with mock.patch.object(pc_check, "_ping_ms", return_value=20.0), mock.patch.object(
            pc_check, "_dns_ok", return_value=False
        ):
            result = pc_check.check_network()
        self.assertEqual(result[0].status, "ВНИМАНИЕ")
        self.assertIn("DNS", result[0].value)

    def test_network_ok(self) -> None:
        with mock.patch.object(pc_check, "_ping_ms", return_value=20.0), mock.patch.object(
            pc_check, "_dns_ok", return_value=True
        ):
            result = pc_check.check_network()
        self.assertEqual(result[0].status, "OK")


if __name__ == "__main__":
    unittest.main()
