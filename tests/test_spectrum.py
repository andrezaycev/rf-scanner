import math
import unittest

from rfscanner.spectrum import Capture, Point, Spectrum, format_wwb, parse_capture, validate_wwb


def row(low, high, powers, step=20_000, samples=16):
    return f"2026-12-03, 12:00:00, {low}, {high}, {step}, {samples}, {powers}"


class ParsingTests(unittest.TestCase):
    def test_fft_centers_use_exact_rate_and_ignore_repeated_tail(self):
        capture = parse_capture(
            [row(470_000_000, 470_080_000, "-90, -80, -70, -60, -60", 20_000.25)],
            expected_hops=1, bandwidth=80_001, downsample=1,
        )
        self.assertTrue(capture.complete)
        self.assertEqual(list(capture.points), [469_999_999.5, 470_019_999.75, 470_060_000.25])

    def test_cropped_fft_keeps_actual_bin_centers(self):
        capture = parse_capture(
            [row(470_000_000, 470_120_000, "-1, -2, -3, -4, -5, -6, -6")],
            expected_hops=1, bandwidth=160_000, downsample=1, crop=0.25,
        )
        self.assertTrue(capture.complete)
        self.assertEqual(list(capture.points), [470_000_000, 470_020_000, 470_040_000, 470_080_000, 470_100_000])

    def test_incomplete_capture_preserves_received_bins(self):
        capture = parse_capture(
            [row(470_000_000, 470_080_000, "-80, -inf, -60, -50, -50"),
             row(470_080_000, 470_160_000, "-99, -98")],
            expected_hops=2, bandwidth=80_000, downsample=1,
        )
        self.assertFalse(capture.complete)
        self.assertEqual(list(capture.points), [470_000_000, 470_060_000])

    def test_duplicate_rows_are_counted_once_and_keep_strongest(self):
        capture = parse_capture(
            [row(470_000_000, 470_080_000, "-90, -80, -70, -60, -60"),
             row(470_000_000, 470_080_000, "-70, -81, -71, -61, -61")],
            expected_hops=2, bandwidth=80_000, downsample=1,
        )
        self.assertFalse(capture.complete)
        self.assertEqual(len(capture.points), 3)
        self.assertEqual(capture.points[470_000_000].db, -70)


class SpectrumTests(unittest.TestCase):
    def test_partial_cycle_cannot_replace_current(self):
        spectrum = Spectrum([(50_000, 150_000), (150_000, 250_000)])
        first = Capture("2026-12-03 12:00:00", {100_000: Point(-20, 25_000, 1)}, True)
        second = Capture("2026-12-03 12:00:01", {200_000: Point(-20, 25_000, 1)}, True)
        partial = Capture("2026-12-03 12:00:02", {100_000: Point(-10, 25_000, 3)}, True)
        spectrum.add(1, 0, first)
        spectrum.add(1, 1, second)
        spectrum.add(2, 0, partial)
        self.assertEqual(spectrum.current[100_000].db, -20)
        self.assertEqual(spectrum.peak[100_000].db, -10)
        self.assertAlmostEqual(spectrum.average()[100_000].db, 10 * math.log10((0.01 + 3 * 0.1) / 4))
        spectrum.reset_peak()
        self.assertFalse(spectrum.peak)
        self.assertIn(100_000, spectrum.current)

    def test_waterfall_leaves_explicit_empty_cell_for_unmeasured_gap(self):
        spectrum = Spectrum([(470_000_000, 471_000_000), (863_000_000, 864_000_000)])
        spectrum.add(1, 0, Capture("2026-12-03 12:00:00", {470_900_000: Point(-20, 25_000, 1)}, True))
        spectrum.add(1, 1, Capture("2026-12-03 12:00:01", {863_010_000: Point(-21, 25_000, 1)}, True))
        plotted = spectrum.waterfall_data(0)
        gap = plotted["x"].index(471)
        self.assertEqual(plotted["x"][gap + 1], 863)
        self.assertIsNone(plotted["z"][0][gap])
        self.assertEqual(len(plotted["x"]), len(plotted["z"][0]) + 1)


class WwbTests(unittest.TestCase):
    def test_export_is_sorted_sparse_and_retains_measured_centers(self):
        points = {
            480_000_000: Point(-70, 19_000, 1),
            470_019_531.25: Point(-40, 19_000, 1),
            470_000_000: Point(-80, 19_000, 1),
            470_060_000: Point(-55, 19_000, 1),
        }
        result = format_wwb(points, correction=-20)
        self.assertEqual(result, "470.019531250,-60.00\n470.060000000,-75.00\n480.000000000,-90.00\n")
        self.assertEqual(validate_wwb(result), 3)

    def test_validator_rejects_bad_spacing_duplicates_and_headers(self):
        for text in ("MHz,dBm\n", "470,-60\n470,-90\n", "470,-60\n470.024,-90\n", "470,nan\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                validate_wwb(text)
