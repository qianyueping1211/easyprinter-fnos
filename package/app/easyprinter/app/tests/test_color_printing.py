import pathlib
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

APP_DIR = pathlib.Path(__file__).resolve().parents[1]
if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

from cups_manager import CupsManager, _parse_color_control


class ColorControlParserTests(unittest.TestCase):
    def test_color_model_gray_rgb_is_confirmed_color(self):
        control = _parse_color_control("ColorModel/Color Model: Gray *RGB\n")
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(control["color_option"], {"name": "ColorModel", "value": "RGB"})
        self.assertEqual(control["mono_option"], {"name": "ColorModel", "value": "Gray"})

    def test_standard_ipp_color_mode_is_preserved(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *monochrome color\n"
        )
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(
            control["color_option"],
            {"name": "print-color-mode", "value": "color"},
        )
        self.assertEqual(
            control["mono_option"],
            {"name": "print-color-mode", "value": "monochrome"},
        )

    def test_mono_only_queue_is_positively_confirmed_mono(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *monochrome\n"
        )
        self.assertTrue(control["color_known"])
        self.assertFalse(control["color"])
        self.assertIsNone(control["color_option"])
        self.assertEqual(
            control["mono_option"],
            {"name": "print-color-mode", "value": "monochrome"},
        )

    def test_unrecognized_vendor_mode_stays_unknown(self):
        control = _parse_color_control("ColorMode/Output Mode: *Auto Quality\n")
        self.assertFalse(control["color_known"])
        self.assertFalse(control["color"])
        self.assertIsNone(control["color_option"])
        self.assertIsNone(control["mono_option"])

    def test_recognized_lower_priority_control_beats_unknown_higher_priority(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *auto\n"
            "ColorModel/Color Model: Gray *RGB\n"
        )
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(control["color_option"], {"name": "ColorModel", "value": "RGB"})
        self.assertEqual(control["mono_option"], {"name": "ColorModel", "value": "Gray"})

    def test_higher_priority_mono_only_candidate_beats_lower_color_candidate(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *monochrome\n"
            "ColorModel/Color Model: Gray *RGB\n"
        )
        self.assertTrue(control["color_known"])
        self.assertFalse(control["color"])
        self.assertIsNone(control["color_option"])
        self.assertEqual(
            control["mono_option"],
            {"name": "print-color-mode", "value": "monochrome"},
        )

    def test_priority_beats_reversed_lpoptions_output_order(self):
        control = _parse_color_control(
            "ColorModel/Color Model: Gray *RGB\n"
            "print-color-mode/Print Color Mode: *monochrome\n"
        )
        self.assertTrue(control["color_known"])
        self.assertFalse(control["color"])
        self.assertIsNone(control["color_option"])
        self.assertEqual(
            control["mono_option"],
            {"name": "print-color-mode", "value": "monochrome"},
        )

    def test_unknown_higher_priority_candidate_allows_lower_conclusive_candidate(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *Auto\n"
            "ColorModel/Color Model: Gray *RGB\n"
        )
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(control["color_option"], {"name": "ColorModel", "value": "RGB"})
        self.assertEqual(
            control["mono_option"],
            {"name": "ColorModel", "value": "Gray"},
        )

    def test_reversed_unknown_higher_priority_still_uses_lower_color_control(self):
        control = _parse_color_control(
            "ColorModel/Color Model: Gray *RGB\n"
            "print-color-mode/Print Color Mode: *Auto\n"
        )
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(control["color_option"], {"name": "ColorModel", "value": "RGB"})
        self.assertEqual(control["mono_option"], {"name": "ColorModel", "value": "Gray"})

    def test_black_and_color_value_is_not_misclassified_as_mono(self):
        control = _parse_color_control(
            "ColorMode/Output Mode: Monochrome *BlackAndColor\n"
        )
        self.assertTrue(control["color_known"])
        self.assertTrue(control["color"])
        self.assertEqual(
            control["color_option"],
            {"name": "ColorMode", "value": "BlackAndColor"},
        )


class PrintCommandColorTests(unittest.TestCase):
    def setUp(self):
        self.manager = CupsManager()

    @staticmethod
    def _option_args(command):
        return [command[i + 1] for i, value in enumerate(command[:-1]) if value == "-o"]

    def test_color_option_survives_minimal_retry(self):
        control = _parse_color_control("ColorModel/Color Model: Gray *RGB\n")
        command = self.manager._build_print_command(
            "QueueA",
            "/tmp/color-test.pdf",
            {"color_mode": "color", "_color_control": control},
            minimal=True,
            renderer="gs",
        )
        self.assertIn("ColorModel=RGB", self._option_args(command))
        self.assertNotIn("ColorMode=Gray", self._option_args(command))

    def test_mono_option_survives_minimal_retry_when_advertised(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *monochrome color\n"
        )
        command = self.manager._build_print_command(
            "QueueA",
            "/tmp/mono-test.pdf",
            {"color_mode": "mono", "_color_control": control},
            minimal=True,
            renderer="gs",
        )
        self.assertIn("print-color-mode=monochrome", self._option_args(command))

    def test_unknown_color_capability_does_not_force_monochrome(self):
        control = _parse_color_control("ColorMode/Output Mode: *Auto Quality\n")
        command = self.manager._build_print_command(
            "QueueA",
            "/tmp/unknown-color-test.pdf",
            {"color_mode": "color", "_color_control": control},
            minimal=True,
            renderer="gs",
        )
        options = self._option_args(command)
        self.assertNotIn("ColorMode=Gray", options)
        self.assertNotIn("cupsPrintColorMode=monochrome", options)

    def test_unknown_color_mode_does_not_select_advertised_mono_option(self):
        control = _parse_color_control(
            "print-color-mode/Print Color Mode: *monochrome color\n"
        )
        command = self.manager._build_print_command(
            "QueueA",
            "/tmp/unknown-mode-test.pdf",
            {"color_mode": "device", "_color_control": control},
            minimal=True,
            renderer="gs",
        )
        self.assertNotIn("print-color-mode=monochrome", self._option_args(command))

    def test_color_control_is_cached_for_short_submit_window(self):
        result = SimpleNamespace(
            returncode=0,
            stdout="ColorModel/Color Model: Gray *RGB\n",
        )
        with patch("cups_manager.subprocess.run", return_value=result) as run:
            first = self.manager.get_printer_color_control("QueueA")
            second = self.manager.get_printer_color_control("QueueA")
        self.assertEqual(first, second)
        self.assertEqual(run.call_count, 1)


if __name__ == "__main__":
    unittest.main()
