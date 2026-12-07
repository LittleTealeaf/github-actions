import argparse
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        self.assertNotIn("<details>", md)

    def test_format_report_collapses_when_more_than_five(self) -> None:
        head = {f"g/b{i}": {"ir": 1000 * i, "cycles": None} for i in range(1, 7)}
        baseline = {
            "sha": "1234567890abcdef",
            "branch": "main",
            "benchmarks": {f"g/b{i}": {"ir": 1100 * i, "cycles": None} for i in range(1, 7)},
        }
        md, counts = gungraun.format_report(
            head, baseline, marker="<!-- cargo-gungraun -->", base_ref="main"
        )
        self.assertEqual(counts["improved"], 6)
        self.assertIn("| Summary | Base (Ir) | PR (Ir) | Delta |", md)
        self.assertIn("| **Total** (6 matched) | 23,100 | 21,000 | 🟢 -9.09% |", md)
        self.assertIn("<details>", md)
        self.assertIn("<summary>Per-benchmark results (6 benchmarks)</summary>", md)
        self.assertIn("</details>", md)
        self.assertLess(md.index("| **Total** (6 matched)"), md.index("<details>"))

        md_no_base, _ = gungraun.format_report(head, None, marker="<!-- cargo-gungraun -->")
        self.assertIn("| Summary | Instructions (Ir) |", md_no_base)
        self.assertIn("| **Total** (6 benchmarks) | 21,000 |", md_no_base)
        self.assertIn("<details>", md_no_base)
        self.assertIn("<summary>Per-benchmark results (6 benchmarks)</summary>", md_no_base)
        self.assertIn("</details>", md_no_base)

    def test_format_report_warns_when_all_ir_zero(self) -> None:
        all_zero = {
            "g/a": {"ir": 0, "cycles": 0},
            "g/b": {"ir": 0, "cycles": None},
        }
        md_no_base, _ = gungraun.format_report(all_zero, None, marker="<!-- cargo-gungraun -->")
        self.assertIn("> [!WARNING]", md_no_base)
        self.assertIn("[profile.bench]", md_no_base)
        self.assertIn('strip = "none"', md_no_base)
        self.assertLess(md_no_base.index("| `g/b` | 0 |"), md_no_base.index("> [!WARNING]"))

        baseline = {
            "sha": "1234567890abcdef",
            "branch": "main",
            "benchmarks": {"g/a": {"ir": 0, "cycles": 0}},
        }
        md_with_base, _ = gungraun.format_report(
            all_zero, baseline, marker="<!-- cargo-gungraun -->"
        )
        self.assertIn("> [!WARNING]", md_with_base)
        self.assertIn("[profile.bench]", md_with_base)

        mixed = {
            "g/a": {"ir": 0, "cycles": 0},
            "g/b": {"ir": 100, "cycles": 120},
        }
        md_mixed, _ = gungraun.format_report(mixed, None, marker="<!-- cargo-gungraun -->")
        self.assertNotIn("> [!WARNING]", md_mixed)

        md_empty, _ = gungraun.format_report({}, None, marker="<!-- cargo-gungraun -->")
        self.assertNotIn("> [!WARNING]", md_empty)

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

    def test_run_gungraun_bench_cmd_construction(self) -> None:
        cases = [
            (
                "defaults to --bench * when bench and cargo_args are empty",
                {"bench": "", "cargo_args": "", "bench_args": ""},
                ["cargo", "bench", "--bench", "*", "--", "--save-summary=json"],
            ),
            (
                "adds --bench * when cargo_args has non-target flags",
                {
                    "bench": "   ",
                    "cargo_args": "--features foo --workspace",
                    "bench_args": "--nocapture",
                },
                [
                    "cargo",
                    "bench",
                    "--bench",
                    "*",
                    "--features",
                    "foo",
                    "--workspace",
                    "--",
                    "--save-summary=json",
                    "--nocapture",
                ],
            ),
            (
                "uses --bench when bench input is provided",
                {"bench": "my_bench", "cargo_args": "--features foo", "bench_args": ""},
                [
                    "cargo",
                    "bench",
                    "--bench",
                    "my_bench",
                    "--features",
                    "foo",
                    "--",
                    "--save-summary=json",
                ],
            ),
            (
                "respects explicit --benches when already in cargo_args",
                {"bench": "", "cargo_args": "--benches --features foo", "bench_args": ""},
                [
                    "cargo",
                    "bench",
                    "--benches",
                    "--features",
                    "foo",
                    "--",
                    "--save-summary=json",
                ],
            ),
        ]

        for label, kwargs, expected_cmd in cases:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "target"
                fake_proc = mock.MagicMock()
                fake_proc.stdout = iter([])
                fake_proc.wait.return_value = 0

                with mock.patch("gungraun.subprocess.Popen", return_value=fake_proc) as popen:
                    gungraun.run_gungraun_bench(root, target, **kwargs)
                    self.assertEqual(popen.call_args.args[0], expected_cmd)

    def test_run_gungraun_bench_respects_existing_target_flags(self) -> None:
        target_flag_cases = [
            "--benches",
            "--bench my_bench",
            "--bench=my_bench",
            "--lib",
            "--bin my_bin",
            "--bin=my_bin",
            "--bins",
            "--test my_test",
            "--test=my_test",
            "--tests",
            "--example my_ex",
            "--example=my_ex",
            "--examples",
            "--all-targets",
        ]

        for cargo_args in target_flag_cases:
            with self.subTest(cargo_args=cargo_args), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                target = root / "target"
                fake_proc = mock.MagicMock()
                fake_proc.stdout = iter([])
                fake_proc.wait.return_value = 0

                with mock.patch("gungraun.subprocess.Popen", return_value=fake_proc) as popen:
                    gungraun.run_gungraun_bench(root, target, cargo_args=cargo_args)
                    cmd = popen.call_args.args[0]
                    self.assertNotIn("*", cmd)
                    self.assertEqual(cmd[:2], ["cargo", "bench"])
                    self.assertEqual(cmd[-2:], ["--", "--save-summary=json"])

    def test_run_gungraun_bench_allow_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "target"
            fake_proc = mock.MagicMock()
            fake_proc.stdout = iter(["error: no bench target named `new_bench`\n"])
            fake_proc.wait.return_value = 101

            with mock.patch("gungraun.subprocess.Popen", return_value=fake_proc):
                self.assertEqual(
                    gungraun.run_gungraun_bench(
                        root, target, bench="new_bench", allow_failure=True
                    ),
                    {},
                )
                with self.assertRaises(SystemExit) as ctx:
                    gungraun.run_gungraun_bench(
                        root, target, bench="new_bench", allow_failure=False
                    )
                self.assertEqual(ctx.exception.code, 101)

    def test_cmd_run_base_skips_baseline_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "Cargo.toml").write_text(
                '[package]\nname = "a"\n[dev-dependencies]\ngungraun = "0.20"\n',
                encoding="utf-8",
            )
            out_path = root / "out" / "baseline.json"
            fake_proc = mock.MagicMock()
            fake_proc.stdout = iter(["error: failed to compile\n"])
            fake_proc.wait.return_value = 101

            args = argparse.Namespace(
                working_dir=str(root),
                target_dir=str(root / "target"),
                bench="new_bench",
                cargo_args="",
                bench_args="",
                output=str(out_path),
                sha="abcdef1234567",
                branch="main",
            )
            with mock.patch("gungraun.subprocess.Popen", return_value=fake_proc):
                gungraun.cmd_run_base(args)
            self.assertFalse(out_path.exists())


if __name__ == "__main__":
    unittest.main()
