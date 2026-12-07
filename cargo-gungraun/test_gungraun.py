import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import gungraun  # noqa: E402


class TestGungraun(unittest.TestCase):
    def test_extract_and_load_summaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            b1 = root / "bench_a" / "summary.json"
            b1.parent.mkdir(parents=True)
            b1.write_text(
                json.dumps(
                    {
                        "group": "serde",
                        "function_name": "encode",
                        "id": "run",
                        "profiles": [
                            {
                                "tool": "callgrind",
                                "data": {
                                    "total": {
                                        "metrics": {
                                            "Ir": {"values": {"new": 12000}},
                                            "EstimatedCycles": {"values": {"new": 15000}},
                                        }
                                    }
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            b2 = root / "bench_b" / "summary.json"
            b2.parent.mkdir(parents=True)
            b2.write_text(
                json.dumps(
                    {
                        "group": "serde",
                        "function_name": "decode",
                        "id": "v2",
                        "profiles": [
                            {
                                "tool": "callgrind",
                                "data": {
                                    "total": {
                                        "metrics": {
                                            "Ir": {"values": {"new": 8500}},
                                        }
                                    }
                                },
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            loaded = gungraun.load_summaries(root)
            self.assertEqual(
                loaded,
                {
                    "serde/decode::v2": {"ir": 8500, "cycles": None},
                    "serde/encode": {"ir": 12000, "cycles": 15000},
                },
            )

    def test_format_report_with_baseline(self) -> None:
        head = {
            "g/improved": {"ir": 9000, "cycles": 10000},
            "g/regressed": {"ir": 11000, "cycles": 12000},
            "g/same": {"ir": 10010, "cycles": 10010},
            "g/added": {"ir": 5000, "cycles": None},
        }
        baseline = {
            "sha": "1234567890abcdef",
            "branch": "main",
            "benchmarks": {
                "g/improved": {"ir": 10000, "cycles": 11000},
                "g/regressed": {"ir": 10000, "cycles": 11000},
                "g/same": {"ir": 10000, "cycles": 10000},
                "g/removed": {"ir": 4000, "cycles": 4500},
            },
        }
        md, counts = gungraun.format_report(
            head,
            baseline,
            marker="<!-- cargo-gungraun -->",
            base_ref="main",
            baseline_source="local-build",
            threshold=0.5,
        )
        self.assertEqual(
            counts,
            {"improved": 1, "regressed": 1, "unchanged": 1, "new": 1, "removed": 1},
        )
        self.assertIn("<!-- cargo-gungraun -->", md)
        self.assertIn("### Benchmarks", md)
        self.assertIn(
            "Base: `main` (`1234567`) · Source: local-build · 5 benchmarks (1 improved, 1 regressed, 1 new, 1 removed)",
            md,
        )
        self.assertIn("| `g/improved` | 10,000 | 9,000 | 🟢 -10.00% |", md)
        self.assertIn("| `g/regressed` | 10,000 | 11,000 | 🔴 +10.00% |", md)
        self.assertIn("| `g/same` | 10,000 | 10,010 | +0.10% |", md)
        self.assertIn("| `g/added` | - | 5,000 | new |", md)
        self.assertIn("| `g/removed` | 4,000 | - | removed |", md)

    def test_format_report_without_baseline(self) -> None:
        head = {"g/only": {"ir": 4200, "cycles": 5000}}
        md, counts = gungraun.format_report(head, None, marker="<!-- cargo-gungraun -->")
        self.assertEqual(counts["improved"], 0)
        self.assertIn("| Benchmark | Instructions (Ir) |", md)
        self.assertIn("| `g/only` | 4,200 |", md)

    def test_has_gungraun_dependency(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text('[package]\nname = "a"\n', encoding="utf-8")
            self.assertFalse(gungraun.has_gungraun_dependency(root))
            (root / "Cargo.toml").write_text(
                '[dev-dependencies]\ngungraun = "0.20"\n', encoding="utf-8"
            )
            self.assertTrue(gungraun.has_gungraun_dependency(root))

    def test_detect_runner_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(gungraun.detect_runner_version(root), "auto")
            (root / "Cargo.lock").write_text(
                '[[package]]\nname = "gungraun-runner"\nversion = "0.20.1"\n',
                encoding="utf-8",
            )
            self.assertEqual(gungraun.detect_runner_version(root), "v0.20.1")


if __name__ == "__main__":
    unittest.main()
