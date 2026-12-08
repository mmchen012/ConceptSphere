"""Run with: python -m unittest discover -s tests -v"""

import importlib.util
from pathlib import Path
import unittest


SOURCE = Path(__file__).resolve().parents[1] / "globalPlugins" / "timestampSpeaker" / "converter.py"
SPEC = importlib.util.spec_from_file_location("timestamp_converter", SOURCE)
CONVERTER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(CONVERTER)
convert = CONVERTER.convertTimestamps


class TimestampSpeechTests(unittest.TestCase):
    def test_existing_timestamp_formats(self):
        for source in (
            "260911091527", "20260911091527", "260911-091527",
            "20260911-091527", "20260911_091527", "2026-09-11_091527",
            "2026-09-11_09-15-27", "2026/09/11 09:15:27",
            "2026.09.11T09.15.27", "2026_09_11 09_15_27",
            "2026-9-11 9:15:27", "2026-09-11 09:15:27.123456789",
            "2026-09-11 09:15:27,123", "2026-09-11 09:15:27 AM",
        ):
            with self.subTest(source=source):
                self.assertEqual(convert(source), "Friday, 9:15 AM, September 11, 2026")

    def test_pm(self):
        for source in ("20260911211527", "2026-09-11 09:15:27 pm"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), "Friday, 9:15 PM, September 11, 2026")

    def test_midnight_and_noon(self):
        for time, expected in (
            ("00:00:59", "12:00 AM"), ("12:00:59", "12:00 PM"),
            ("12:00:59 AM", "12:00 AM"), ("12:00:59 PM", "12:00 PM"),
        ):
            with self.subTest(time=time):
                self.assertEqual(convert("2026-09-11 " + time), f"Friday, {expected}, September 11, 2026")

    def test_seconds_are_omitted_without_rounding(self):
        self.assertEqual(convert("2026-09-11 23:59:59.999"), "Friday, 11:59 PM, September 11, 2026")

    def test_explicit_zones_are_retained_without_conversion(self):
        for zone, expected in (("Z", " UTC"), ("+08:00", " UTC plus 08:00"), ("-0530", " UTC minus 05:30")):
            with self.subTest(zone=zone):
                self.assertEqual(convert("2026-09-11T09:15:27" + zone), "Friday, 9:15 AM, September 11, 2026" + expected)

    def test_date_only_formats(self):
        for source in ("20260911", "2026-09-11", "2026/09/11", "2026.09.11", "2026_09_11", "2026-9-11"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), "Friday, September 11, 2026")

    def test_leap_date(self):
        self.assertEqual(convert("20240229"), "Thursday, February 29, 2024")

    def test_invalid_dates_unchanged(self):
        for source in ("20260229", "20260931", "20261311", "20260900", "00000911", "2026-02-29", "2026/13/11"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), source)

    def test_invalid_timestamps_not_partially_converted(self):
        for source in (
            "20260911250000", "20260911_250000", "2026-09-11_250000",
            "2026-09-11 25:00:00", "2026-09-11 09:60:00",
            "2026-09-11 09:15:60", "2026-09-11 13:15:00 PM",
            "2026-09-11 00:15:00 AM", "2026-02-29 09:15:27",
        ):
            with self.subTest(source=source):
                self.assertEqual(convert(source), source)

    def test_numeric_boundaries(self):
        for source in ("120260911", "202609110", "202609110915270", "260911", "1750000000", "09:15:27"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), source)

    def test_filenames(self):
        self.assertEqual(convert("capture_20260911.txt"), "capture_Friday, September 11, 2026.txt")
        self.assertEqual(convert("capture_20260911_091527.log"), "capture_Friday, 9:15 AM, September 11, 2026.log")

    def test_multiple_dates_and_timestamps_preserve_surroundings(self):
        self.assertEqual(
            convert("Start 20260911; end 2026-09-12_19-56-18. Invalid 20260229."),
            "Start Friday, September 11, 2026; end Saturday, 7:56 PM, September 12, 2026. Invalid 20260229.",
        )

    def test_invalid_timestamp_does_not_block_later_date(self):
        self.assertEqual(convert("2026-09-11 25:00:00 / 20260912"), "2026-09-11 25:00:00 / Saturday, September 12, 2026")

    def test_unambiguous_year_last_timestamps(self):
        for source in ("12/31/2026 19:56:18", "31/12/2026 19:56:18"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), "Thursday, 7:56 PM, December 31, 2026")

    def test_ambiguous_year_last_unchanged(self):
        for source in ("09/11/2026 09:15:27", "09/11/2026"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), source)

    def test_two_digit_year_pivot(self):
        self.assertEqual(convert("680101000000"), "Sunday, 12:00 AM, January 1, 2068")
        self.assertEqual(convert("690101000000"), "Wednesday, 12:00 AM, January 1, 1969")

    def test_empty_and_ordinary_text(self):
        for source in ("", "Nothing to convert.", "Friday, 9:15 AM, September 11, 2026"):
            with self.subTest(source=source):
                self.assertEqual(convert(source), source)


if __name__ == "__main__":
    unittest.main()
