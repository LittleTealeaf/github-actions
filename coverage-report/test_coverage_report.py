import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import coverage_report  # noqa: E402


SAMPLE_LCOV = """\
TN:
SF:/repo/src/lib.rs
FN:1,add
FN:10,sub
FNDA:3,add
FNDA:0,sub
FNF:2
FNH:1
DA:1,3
DA:2,3
DA:3,3
DA:10,0
DA:11,0
LF:5
LH:3
BRF:2
BRH:1
end_of_record
TN:
SF:/repo/src/utils.rs
FNF:1
FNH:1
DA:1,5
DA:2,5
LF:2
LH:2
end_of_record
"""


class TestCoverageReport(unittest.TestCase):
    def test_normalize_path(self) -> None:
        self.assertEqual(
            coverage_report.normalize_path("/repo/src/lib.rs", workspace="/repo"),
            "src/lib.rs",
        )
        self.assertEqual(
            coverage_report.normalize_path("./src/lib.rs"),
            "src/lib.rs",
        )
        self.assertEqual(
            coverage_report.normalize_path("src\\lib.rs"),
            "src/lib.rs",
        )

    def test_parse_lcov(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lcov_file = Path(tmp) / "lcov.info"
            lcov_file.write_text(SAMPLE_LCOV, encoding="utf-8")
            parsed = coverage_report.parse_lcov(lcov_file, workspace="/repo")

            self.assertEqual(parsed["lines_found"], 7)
            self.assertEqual(parsed["lines_hit"], 5)
            self.assertAlmostEqual(parsed["line_pct"], (5 / 7) * 100.0)
            self.assertEqual(parsed["functions_found"], 3)
            self.assertEqual(parsed["functions_hit"], 2)
            self.assertEqual(parsed["branches_found"], 2)
            self.assertEqual(parsed["branches_hit"], 1)
            self.assertEqual(set(parsed["files"].keys()), {"src/lib.rs", "src/utils.rs"})
            self.assertEqual(parsed["files"]["src/lib.rs"]["line_hits"][10], 0)
            self.assertEqual(parsed["files"]["src/lib.rs"]["line_hits"][1], 3)

    def test_parse_lcov_merges_duplicate_records(self) -> None:
        lcov = """\
SF:src/a.py
DA:1,1
DA:2,0
LF:2
LH:1
end_of_record
SF:src/a.py
DA:1,2
DA:2,3
LF:2
LH:2
end_of_record
"""
        with tempfile.TemporaryDirectory() as tmp:
            lcov_file = Path(tmp) / "lcov.info"
            lcov_file.write_text(lcov, encoding="utf-8")
            parsed = coverage_report.parse_lcov(lcov_file)
            self.assertEqual(parsed["lines_found"], 2)
            self.assertEqual(parsed["lines_hit"], 2)
            self.assertEqual(parsed["files"]["src/a.py"]["line_hits"], {1: 3, 2: 3})

    def test_extract_changed_lines(self) -> None:
        patch = (
            "@@ -1,3 +1,4 @@\n"
            " fn main() {\n"
            "-    old();\n"
            "+    new_a();\n"
            "+    new_b();\n"
            " }\n"
            "@@ -10,2 +11,3 @@\n"
            " fn helper() {\n"
            "+    added();\n"
            " }\n"
        )
        self.assertEqual(coverage_report.extract_changed_lines(patch), {2, 3, 12})

    def test_format_line_ranges(self) -> None:
        self.assertEqual(coverage_report.format_line_ranges([]), "")
        self.assertEqual(
            coverage_report.format_line_ranges([10, 11, 12, 15, 20, 21]),
            "10-12, 15, 20-21",
        )
        self.assertEqual(
            coverage_report.format_line_ranges([1, 3, 5, 7], max_ranges=2),
            "1, 3, +2 more",
        )

    def test_format_report_changed_mode_with_baseline_and_patch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lcov_file = Path(tmp) / "lcov.info"
            lcov_file.write_text(SAMPLE_LCOV, encoding="utf-8")
            cov = coverage_report.parse_lcov(lcov_file, workspace="/repo")

        baseline = {
            "sha": "abcdef1234567890",
            "branch": "main",
            "lines_found": 7,
            "lines_hit": 4,
            "functions_found": 3,
            "functions_hit": 2,
            "branches_found": 2,
            "branches_hit": 1,
            "files": {
                "src/lib.rs": {
                    "lines_found": 5,
                    "lines_hit": 2,
                    "functions_found": 2,
                    "functions_hit": 1,
                    "branches_found": 2,
                    "branches_hit": 1,
                },
                "src/utils.rs": {
                    "lines_found": 2,
                    "lines_hit": 2,
                    "functions_found": 1,
                    "functions_hit": 1,
                    "branches_found": 0,
                    "branches_hit": 0,
                },
            },
        }
        changed = [
            {
                "filename": "src/lib.rs",
                "status": "modified",
                "patch": "@@ -1,2 +1,3 @@\n line1\n+line2\n+line3\n@@ -10,1 +10,1 @@\n+line10\n",
            },
            {
                "filename": "README.md",
                "status": "modified",
                "patch": "@@ -1,1 +1,2 @@\n+docs\n",
            },
        ]

        md = coverage_report.format_report(
            cov,
            baseline,
            changed_files=changed,
            marker="<!-- cargo-test-coverage -->",
            base_ref="main",
            baseline_source="cache",
            comment_files="changed",
        )
        self.assertIn("<!-- cargo-test-coverage -->", md)
        self.assertIn("### Code Coverage", md)
        self.assertIn(
            "**Lines:** `71.43%` (🟢 `+14.29%` vs `main` `abcdef1`, `5/7`) · "
            "**Patch:** `66.67%` (`2/3` changed lines)",
            md,
        )
        self.assertIn("| Changed File | Base | PR | Delta | Patch |", md)
        self.assertIn("| `src/lib.rs` | 40.00% | 60.00% | 🟢 +20.00% | 66.67% (2/3) |", md)
        self.assertNotIn("<details>", md)
        self.assertNotIn("`src/utils.rs`", md)
        self.assertIn(
            "_Showing 1 changed instrumented file out of 2 total. "
            "See the Job Summary for the full report._",
            md,
        )

    def test_format_report_collapses_when_more_than_five_changed_files(self) -> None:
        files = {
            f"src/mod_{i}.rs": {
                "lines_found": 10,
                "lines_hit": 8,
                "functions_found": 0,
                "functions_hit": 0,
                "branches_found": 0,
                "branches_hit": 0,
                "line_hits": {},
            }
            for i in range(6)
        }
        cov = coverage_report._summarize_files(files)
        changed = [
            {"filename": f"src/mod_{i}.rs", "status": "modified", "patch": ""}
            for i in range(6)
        ]
        md = coverage_report.format_report(
            cov,
            None,
            changed_files=changed,
            comment_files="changed",
        )
        self.assertIn("**Lines:** `80.00%` (`48/60`)", md)
        self.assertIn("<details>", md)
        self.assertIn("<summary>Changed files (6 files)</summary>", md)
        self.assertIn("| Changed File | Coverage | Lines |", md)
        self.assertIn("</details>", md)

    def test_format_report_summary_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lcov_file = Path(tmp) / "lcov.info"
            lcov_file.write_text(SAMPLE_LCOV, encoding="utf-8")
            cov = coverage_report.parse_lcov(lcov_file, workspace="/repo")

        md = coverage_report.format_report(cov, None, comment_files="summary")
        self.assertIn("**Lines:** `71.43%` (`5/7`)", md)
        self.assertIn("_See the Job Summary for the full report._", md)
        self.assertNotIn("`src/lib.rs`", md)

    def test_format_report_no_instrumented_changed_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lcov_file = Path(tmp) / "lcov.info"
            lcov_file.write_text(SAMPLE_LCOV, encoding="utf-8")
            cov = coverage_report.parse_lcov(lcov_file, workspace="/repo")

        changed = [{"filename": "README.md", "status": "modified", "patch": ""}]
        md = coverage_report.format_report(
            cov, None, changed_files=changed, comment_files="changed"
        )
        self.assertIn(
            "_No instrumented files were modified in this PR. "
            "See the Job Summary for the full report._",
            md,
        )

    def test_format_report_target_label_and_new_removed_files(self) -> None:
        cov = coverage_report._summarize_files(
            {
                "src/new.rs": {
                    "lines_found": 10,
                    "lines_hit": 9,
                    "functions_found": 0,
                    "functions_hit": 0,
                    "branches_found": 0,
                    "branches_hit": 0,
                    "line_hits": {},
                }
            }
        )
        baseline = {
            "sha": "11111112222222",
            "branch": "main",
            "lines_found": 10,
            "lines_hit": 8,
            "functions_found": 0,
            "functions_hit": 0,
            "branches_found": 0,
            "branches_hit": 0,
            "files": {
                "src/old.rs": {
                    "lines_found": 10,
                    "lines_hit": 8,
                    "functions_found": 0,
                    "functions_hit": 0,
                    "branches_found": 0,
                    "branches_hit": 0,
                }
            },
        }
        changed = [
            {"filename": "src/new.rs", "status": "added", "patch": ""},
            {"filename": "src/old.rs", "status": "removed", "patch": ""},
        ]
        md = coverage_report.format_report(
            cov,
            baseline,
            changed_files=changed,
            target_label="rust",
            comment_files="changed",
        )
        self.assertIn("### Code Coverage (rust)", md)
        self.assertIn("| `src/new.rs` | - | 90.00% | new |", md)
        self.assertIn("| `src/old.rs` | 80.00% | - | removed |", md)

    def test_cmd_report_writes_baseline_and_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lcov_file = root / "lcov.info"
            lcov_file.write_text(SAMPLE_LCOV, encoding="utf-8")
            state_dir = root / ".ci-code-coverage"
            gh_output = root / "github_output.txt"

            args = argparse.Namespace(
                lcov=str(lcov_file),
                working_dir=str(root),
                workspace="/repo",
                state_dir=str(state_dir),
                changed_files="",
                event_name="push",
                sha="deadbeef1234",
                branch="main",
                base_ref="main",
                baseline_source="none",
                target_label="",
                comment_marker="<!-- cargo-test-coverage -->",
                comment_files="changed",
                threshold="0.1",
            )
            with mock.patch.dict(os.environ, {"GITHUB_OUTPUT": str(gh_output)}):
                coverage_report.cmd_report(args)

            baseline = json.loads((state_dir / "baseline.json").read_text(encoding="utf-8"))
            self.assertEqual(baseline["sha"], "deadbeef1234")
            self.assertEqual(baseline["lines_hit"], 5)
            self.assertEqual(baseline["lines_found"], 7)
            self.assertNotIn("line_hits", baseline["files"]["src/lib.rs"])

            out_text = gh_output.read_text(encoding="utf-8")
            self.assertIn("line_coverage=71.43\n", out_text)
            self.assertIn("lines_hit=5\n", out_text)
            self.assertIn("lines_found=7\n", out_text)
            self.assertIn("baseline_source=none\n", out_text)


if __name__ == "__main__":
    unittest.main()
