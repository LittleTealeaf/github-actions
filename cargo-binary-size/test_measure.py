import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import measure  # noqa: E402


class TestMeasure(unittest.TestCase):
    def test_fmt_size(self) -> None:
        self.assertEqual(measure.fmt_size(512), "512 B")
        self.assertEqual(measure.fmt_size(2048), "2.0 KB")
        self.assertEqual(measure.fmt_size(2 * 1024 * 1024), "2.00 MB")

    def test_fmt_delta(self) -> None:
        self.assertEqual(measure.fmt_delta(1000, 1000), "0 B (0.00%)")
        self.assertEqual(measure.fmt_delta(1100, 1000), "+100 B (+10.00%)")
        self.assertEqual(measure.fmt_delta(900, 1000), "-100 B (-10.00%)")
        self.assertEqual(measure.fmt_delta(2048, 1024), "+1.0 KB (+100.00%)")

    def test_format_report_without_baseline(self) -> None:
        head = {
            "app": {"bytes": 2 * 1024 * 1024, "human_size": "2.00 MB", "path": "target/release/app"}
        }
        md = measure.format_report(head, None, marker="<!-- cargo-binary-size -->")
        self.assertIn("<!-- cargo-binary-size -->", md)
        self.assertIn("### Binary Size", md)
        self.assertIn("| Binary | Size |", md)
        self.assertIn("| `app` | 2.00 MB |", md)
        self.assertNotIn("**Total**", md)

    def test_format_report_with_baseline_multiple(self) -> None:
        head = {
            "app": {"bytes": 1024 * 1024 + 2048, "human_size": "1.00 MB", "path": "a"},
            "new-cli": {"bytes": 512 * 1024, "human_size": "512.0 KB", "path": "b"},
        }
        baseline = {
            "sha": "abcdef1234567890",
            "branch": "main",
            "binaries": {
                "app": {"bytes": 1024 * 1024},
                "old-cli": {"bytes": 256 * 1024},
            },
        }
        md = measure.format_report(
            head,
            baseline,
            marker="<!-- cargo-binary-size -->",
            target_label="linux-x86_64",
            base_ref="main",
            baseline_source="cache",
        )
        self.assertIn("### Binary Size (linux-x86_64)", md)
        self.assertIn("Base: `main` (`abcdef1`) · Source: cache", md)
        self.assertIn("| Binary | Base | PR | Delta |", md)
        self.assertIn("| `app` | 1.00 MB | 1.00 MB | +2.0 KB (+0.20%) |", md)
        self.assertIn("| `new-cli` | - | 512.0 KB | new |", md)
        self.assertIn("| `old-cli` | 256.0 KB | - | removed |", md)
        self.assertIn("| **Total** |", md)


if __name__ == "__main__":
    unittest.main()
