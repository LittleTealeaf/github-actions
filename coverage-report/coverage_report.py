#!/usr/bin/env python3
"""Parse LCOV coverage reports, compare against baselines, and format PR comments."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")


def normalize_path(
    raw_path: str,
    *,
    workspace: str | None = None,
    working_dir: Path | None = None,
) -> str:
    """Normalize an LCOV SF path to a clean repo-relative POSIX path."""
    path = raw_path.strip().replace("\\", "/")
    ws = (workspace or "").replace("\\", "/").rstrip("/")
    cwd = str(working_dir.resolve()).replace("\\", "/").rstrip("/") if working_dir else ""

    if ws and path.startswith(ws + "/"):
        path = path[len(ws) + 1 :]
    elif cwd and path.startswith(cwd + "/"):
        rel = os.path.relpath(cwd, ws).replace("\\", "/") if ws else ""
        prefix = "" if rel in ("", ".", "..") or rel.startswith("../") else rel.rstrip("/") + "/"
        path = prefix + path[len(cwd) + 1 :]
    elif not os.path.isabs(path) and ws and cwd:
        rel = os.path.relpath(cwd, ws).replace("\\", "/")
        prefix = "" if rel in ("", ".", "..") or rel.startswith("../") else rel.rstrip("/") + "/"
        if prefix and not path.startswith(prefix):
            path = prefix + path.lstrip("./")

    while path.startswith("./"):
        path = path[2:]
    return path


def parse_lcov(
    lcov_path: Path,
    *,
    workspace: str | None = None,
    working_dir: Path | None = None,
) -> dict[str, Any]:
    """Parse an LCOV file into per-file and aggregate coverage metrics."""
    files: dict[str, dict[str, Any]] = {}
    if not lcov_path.is_file():
        return _summarize_files(files)

    current_file: str | None = None
    cur_da: dict[int, int] = {}
    cur_lf = 0
    cur_lh = 0
    cur_fnf = 0
    cur_fnh = 0
    cur_brf = 0
    cur_brh = 0

    def flush() -> None:
        nonlocal current_file, cur_da, cur_lf, cur_lh, cur_fnf, cur_fnh, cur_brf, cur_brh
        if current_file is None:
            return
        entry = files.get(current_file)
        if entry is None:
            entry = {
                "lines_found": 0,
                "lines_hit": 0,
                "functions_found": 0,
                "functions_hit": 0,
                "branches_found": 0,
                "branches_hit": 0,
                "line_hits": {},
            }
            files[current_file] = entry

        if cur_da:
            for line_no, hits in cur_da.items():
                entry["line_hits"][line_no] = entry["line_hits"].get(line_no, 0) + hits
            entry["lines_found"] = len(entry["line_hits"])
            entry["lines_hit"] = sum(1 for h in entry["line_hits"].values() if h > 0)
        else:
            entry["lines_found"] += cur_lf
            entry["lines_hit"] += cur_lh

        entry["functions_found"] += cur_fnf
        entry["functions_hit"] += cur_fnh
        entry["branches_found"] += cur_brf
        entry["branches_hit"] += cur_brh

        current_file = None
        cur_da = {}
        cur_lf = cur_lh = cur_fnf = cur_fnh = cur_brf = cur_brh = 0

    for raw_line in lcov_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("SF:"):
            flush()
            current_file = normalize_path(
                line[3:], workspace=workspace, working_dir=working_dir
            )
        elif line == "end_of_record":
            flush()
        elif current_file is None:
            continue
        elif line.startswith("DA:"):
            parts = line[3:].split(",")
            if len(parts) >= 2:
                try:
                    line_no = int(parts[0])
                    hits = int(parts[1])
                except ValueError:
                    continue
                cur_da[line_no] = cur_da.get(line_no, 0) + hits
        elif line.startswith("LF:"):
            try:
                cur_lf = int(line[3:])
            except ValueError:
                pass
        elif line.startswith("LH:"):
            try:
                cur_lh = int(line[3:])
            except ValueError:
                pass
        elif line.startswith("FNF:"):
            try:
                cur_fnf = int(line[4:])
            except ValueError:
                pass
        elif line.startswith("FNH:"):
            try:
                cur_fnh = int(line[4:])
            except ValueError:
                pass
        elif line.startswith("BRF:"):
            try:
                cur_brf = int(line[4:])
            except ValueError:
                pass
        elif line.startswith("BRH:"):
            try:
                cur_brh = int(line[4:])
            except ValueError:
                pass

    flush()
    return _summarize_files(dict(sorted(files.items())))


def _pct(hit: int, found: int) -> float | None:
    if found <= 0:
        return None
    return (hit / found) * 100.0


def _summarize_files(files: dict[str, dict[str, Any]]) -> dict[str, Any]:
    lines_found = sum(f["lines_found"] for f in files.values())
    lines_hit = sum(f["lines_hit"] for f in files.values())
    functions_found = sum(f["functions_found"] for f in files.values())
    functions_hit = sum(f["functions_hit"] for f in files.values())
    branches_found = sum(f["branches_found"] for f in files.values())
    branches_hit = sum(f["branches_hit"] for f in files.values())

    return {
        "lines_found": lines_found,
        "lines_hit": lines_hit,
        "line_pct": _pct(lines_hit, lines_found),
        "functions_found": functions_found,
        "functions_hit": functions_hit,
        "function_pct": _pct(functions_hit, functions_found),
        "branches_found": branches_found,
        "branches_hit": branches_hit,
        "branch_pct": _pct(branches_hit, branches_found),
        "files": files,
    }


def extract_changed_lines(patch: str) -> set[int]:
    """Return the set of added/modified line numbers in the head file from a unified diff patch."""
    changed: set[int] = set()
    if not patch:
        return changed
    new_line = 0
    in_hunk = False
    for raw_line in patch.splitlines():
        if raw_line.startswith("@@"):
            match = _HUNK_RE.match(raw_line)
            if match:
                new_line = int(match.group(1))
                in_hunk = True
            else:
                in_hunk = False
            continue
        if not in_hunk:
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            changed.add(new_line)
            new_line += 1
        elif raw_line.startswith("-") and not raw_line.startswith("---"):
            continue
        elif raw_line.startswith("\\"):
            # "\ No newline at end of file"
            continue
        else:
            new_line += 1
    return changed


def format_line_ranges(lines: list[int], *, max_ranges: int = 8) -> str:
    """Format sorted line numbers into compact ranges (e.g. '10-12, 15, 20-21')."""
    if not lines:
        return ""
    sorted_lines = sorted(set(lines))
    ranges: list[str] = []
    start = prev = sorted_lines[0]
    for ln in sorted_lines[1:]:
        if ln == prev + 1:
            prev = ln
        else:
            ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
            start = prev = ln
    ranges.append(f"{start}" if start == prev else f"{start}-{prev}")
    if len(ranges) > max_ranges:
        shown = ", ".join(ranges[:max_ranges])
        return f"{shown}, +{len(ranges) - max_ranges} more"
    return ", ".join(ranges)


def load_changed_files(path: Path | None) -> list[dict[str, Any]] | None:
    """Load PR changed files metadata from JSON (list of dicts or list of filenames)."""
    if path is None or not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, list):
        return None

    result: list[dict[str, Any]] = []
    for item in raw:
        if isinstance(item, str):
            name = normalize_path(item)
            if name:
                result.append({"filename": name, "status": "modified", "patch": ""})
        elif isinstance(item, dict) and item.get("filename"):
            name = normalize_path(str(item["filename"]))
            if name:
                result.append(
                    {
                        "filename": name,
                        "status": str(item.get("status") or "modified"),
                        "patch": str(item.get("patch") or ""),
                    }
                )
    return result


def compute_patch_coverage(
    lcov_files: dict[str, dict[str, Any]],
    changed_files: list[dict[str, Any]] | None,
) -> dict[str, Any]:
    """Compute patch coverage on added/modified lines across changed files."""
    per_file: dict[str, dict[str, Any]] = {}
    total_found = 0
    total_hit = 0
    has_patch_data = False

    if not changed_files:
        return {
            "has_patch_data": False,
            "lines_found": 0,
            "lines_hit": 0,
            "line_pct": None,
            "files": per_file,
        }

    for entry in changed_files:
        filename = entry["filename"]
        patch = entry.get("patch", "")
        if not patch or filename not in lcov_files:
            continue
        line_hits: dict[int, int] = lcov_files[filename].get("line_hits") or {}
        if not line_hits:
            continue
        changed_lines = extract_changed_lines(patch)
        if not changed_lines:
            continue
        has_patch_data = True
        instrumented = sorted(ln for ln in changed_lines if ln in line_hits)
        if not instrumented:
            continue
        hit_lines = [ln for ln in instrumented if line_hits[ln] > 0]
        uncovered_lines = [ln for ln in instrumented if line_hits[ln] == 0]
        found = len(instrumented)
        hit = len(hit_lines)
        total_found += found
        total_hit += hit
        per_file[filename] = {
            "lines_found": found,
            "lines_hit": hit,
            "line_pct": _pct(hit, found),
            "uncovered_lines": uncovered_lines,
        }

    return {
        "has_patch_data": has_patch_data and total_found > 0,
        "lines_found": total_found,
        "lines_hit": total_hit,
        "line_pct": _pct(total_hit, total_found),
        "files": per_file,
    }


def load_baseline(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("files"), dict):
        return None
    return data


def build_baseline_payload(
    coverage: dict[str, Any],
    *,
    sha: str,
    branch: str,
) -> dict[str, Any]:
    """Build a compact JSON-serializable baseline payload (omitting per-line hit maps)."""
    compact_files: dict[str, dict[str, int]] = {}
    for filename, info in coverage["files"].items():
        compact_files[filename] = {
            "lines_found": int(info["lines_found"]),
            "lines_hit": int(info["lines_hit"]),
            "functions_found": int(info["functions_found"]),
            "functions_hit": int(info["functions_hit"]),
            "branches_found": int(info["branches_found"]),
            "branches_hit": int(info["branches_hit"]),
        }
    return {
        "sha": sha,
        "branch": branch,
        "lines_found": int(coverage["lines_found"]),
        "lines_hit": int(coverage["lines_hit"]),
        "functions_found": int(coverage["functions_found"]),
        "functions_hit": int(coverage["functions_hit"]),
        "branches_found": int(coverage["branches_found"]),
        "branches_hit": int(coverage["branches_hit"]),
        "files": compact_files,
    }


def fmt_pct(pct: float | None) -> str:
    return "-" if pct is None else f"{pct:.2f}%"


def fmt_pct_with_counts(hit: int, found: int) -> str:
    if found <= 0:
        return "-"
    return f"{(hit / found) * 100.0:.2f}% ({hit}/{found})"


def fmt_delta_pp(current: float | None, base: float | None, *, threshold: float = 0.1) -> str:
    if current is None or base is None:
        return "-"
    diff = current - base
    if abs(diff) < 0.005:
        return "0.00%"
    if diff >= threshold:
        return f"🟢 {diff:+.2f}%"
    if diff <= -threshold:
        return f"🔴 {diff:+.2f}%"
    return f"{diff:+.2f}%"


def _build_file_row(
    filename: str,
    head_info: dict[str, Any] | None,
    base_info: dict[str, Any] | None,
    *,
    has_baseline: bool,
    show_patch: bool,
    patch_info: dict[str, Any] | None,
    threshold: float,
) -> str:
    if has_baseline:
        if head_info is not None and base_info is not None:
            b_pct = _pct(int(base_info["lines_hit"]), int(base_info["lines_found"]))
            h_pct = _pct(int(head_info["lines_hit"]), int(head_info["lines_found"]))
            base_cell = fmt_pct(b_pct)
            pr_cell = fmt_pct_with_counts(
                int(head_info["lines_hit"]), int(head_info["lines_found"])
            )
            delta_cell = fmt_delta_pp(h_pct, b_pct, threshold=threshold)
        elif head_info is not None:
            base_cell = "-"
            pr_cell = fmt_pct_with_counts(
                int(head_info["lines_hit"]), int(head_info["lines_found"])
            )
            delta_cell = "new"
        else:
            assert base_info is not None
            b_pct = _pct(int(base_info["lines_hit"]), int(base_info["lines_found"]))
            base_cell = fmt_pct(b_pct)
            pr_cell = "-"
            delta_cell = "removed"

        if show_patch:
            if patch_info is not None and patch_info["lines_found"] > 0:
                patch_cell = fmt_pct_with_counts(
                    patch_info["lines_hit"], patch_info["lines_found"]
                )
            else:
                patch_cell = "-"
            return f"| `{filename}` | {base_cell} | {pr_cell} | {delta_cell} | {patch_cell} |"
        return f"| `{filename}` | {base_cell} | {pr_cell} | {delta_cell} |"
    else:
        assert head_info is not None
        h_hit = int(head_info["lines_hit"])
        h_found = int(head_info["lines_found"])
        cov_cell = fmt_pct(_pct(h_hit, h_found))
        lines_cell = f"{h_hit} / {h_found}"
        if show_patch:
            if patch_info is not None and patch_info["lines_found"] > 0:
                patch_cell = fmt_pct_with_counts(
                    patch_info["lines_hit"], patch_info["lines_found"]
                )
            else:
                patch_cell = "-"
            return f"| `{filename}` | {cov_cell} | {lines_cell} | {patch_cell} |"
        return f"| `{filename}` | {cov_cell} | {lines_cell} |"


def format_report(
    coverage: dict[str, Any],
    baseline: dict[str, Any] | None = None,
    *,
    changed_files: list[dict[str, Any]] | None = None,
    marker: str = "<!-- code-coverage -->",
    target_label: str = "",
    base_ref: str = "main",
    baseline_source: str = "none",
    comment_files: str = "changed",
    threshold: float = 0.1,
    collapse_threshold: int = 10,
    max_chars: int = 60000,
) -> str:
    """Format a standardized markdown coverage report for PR comments."""
    mode = comment_files.strip().lower() or "changed"
    if mode not in ("changed", "changed-only", "all", "summary"):
        mode = "changed"

    heading = f"### Code Coverage ({target_label})" if target_label else "### Code Coverage"
    lines: list[str] = [marker, heading, ""]

    head_files: dict[str, dict[str, Any]] = coverage["files"]
    has_baseline = baseline is not None and isinstance(baseline.get("files"), dict)
    base_files: dict[str, dict[str, Any]] = baseline["files"] if has_baseline and baseline else {}

    patch_summary = compute_patch_coverage(head_files, changed_files)
    has_patch = patch_summary["has_patch_data"]

    # Determine changed files present in coverage (head or base)
    changed_names: list[str] = []
    if changed_files is not None:
        seen: set[str] = set()
        for item in changed_files:
            fn = item["filename"]
            if fn in seen:
                continue
            if fn in head_files or (has_baseline and fn in base_files):
                seen.add(fn)
                changed_names.append(fn)
        changed_names.sort()

    # Metadata line
    meta_parts: list[str] = []
    if has_baseline and baseline is not None:
        short_sha = str(baseline.get("sha") or "")[:7]
        base_label = f"`{base_ref}` (`{short_sha}`)" if short_sha else f"`{base_ref}`"
        meta_parts.append(f"Base: {base_label}")
        if baseline_source and baseline_source != "none":
            meta_parts.append(f"Source: {baseline_source}")
    if changed_files is not None:
        meta_parts.append(
            f"{len(changed_names)} changed instrumented file{'s' if len(changed_names) != 1 else ''}"
        )
    else:
        meta_parts.append(f"{len(head_files)} file{'s' if len(head_files) != 1 else ''}")

    if meta_parts:
        lines.append(" · ".join(meta_parts))
        lines.append("")

    # Overall summary table
    metrics: list[tuple[str, int, int, int, int]] = [
        (
            "**Lines**",
            int(coverage["lines_hit"]),
            int(coverage["lines_found"]),
            int(baseline.get("lines_hit", 0)) if has_baseline and baseline else 0,
            int(baseline.get("lines_found", 0)) if has_baseline and baseline else 0,
        )
    ]
    if coverage["functions_found"] > 0 or (
        has_baseline and baseline and int(baseline.get("functions_found", 0)) > 0
    ):
        metrics.append(
            (
                "**Functions**",
                int(coverage["functions_hit"]),
                int(coverage["functions_found"]),
                int(baseline.get("functions_hit", 0)) if has_baseline and baseline else 0,
                int(baseline.get("functions_found", 0)) if has_baseline and baseline else 0,
            )
        )
    if coverage["branches_found"] > 0 or (
        has_baseline and baseline and int(baseline.get("branches_found", 0)) > 0
    ):
        metrics.append(
            (
                "**Branches**",
                int(coverage["branches_hit"]),
                int(coverage["branches_found"]),
                int(baseline.get("branches_hit", 0)) if has_baseline and baseline else 0,
                int(baseline.get("branches_found", 0)) if has_baseline and baseline else 0,
            )
        )

    if has_baseline:
        lines.append("| Metric | Base | PR | Delta |")
        lines.append("| :--- | ---: | ---: | ---: |")
        for label, h_hit, h_found, b_hit, b_found in metrics:
            b_pct = _pct(b_hit, b_found)
            h_pct = _pct(h_hit, h_found)
            lines.append(
                f"| {label} | {fmt_pct_with_counts(b_hit, b_found)} | "
                f"{fmt_pct_with_counts(h_hit, h_found)} | "
                f"{fmt_delta_pp(h_pct, b_pct, threshold=threshold)} |"
            )
        if has_patch:
            lines.append(
                f"| **Patch (changed lines)** | - | "
                f"{fmt_pct_with_counts(patch_summary['lines_hit'], patch_summary['lines_found'])} | - |"
            )
    else:
        lines.append("| Metric | Coverage | Hit / Found |")
        lines.append("| :--- | ---: | ---: |")
        for label, h_hit, h_found, _, _ in metrics:
            lines.append(
                f"| {label} | {fmt_pct(_pct(h_hit, h_found))} | {h_hit} / {h_found} |"
            )
        if has_patch:
            lines.append(
                f"| **Patch (changed lines)** | {fmt_pct(patch_summary['line_pct'])} | "
                f"{patch_summary['lines_hit']} / {patch_summary['lines_found']} |"
            )

    if mode == "summary":
        return "\n".join(lines) + "\n"

    def append_file_table(
        filenames: list[str],
        *,
        show_patch: bool,
        section_title: str | None,
        collapsible: bool,
        summary_text: str,
    ) -> None:
        if section_title:
            lines.extend(["", f"#### {section_title}", ""])
        else:
            lines.append("")

        if collapsible:
            lines.append("<details>")
            lines.append(f"<summary>{summary_text}</summary>")
            lines.append("")

        if has_baseline:
            if show_patch:
                lines.append("| File | Base | PR | Delta | Patch |")
                lines.append("| :--- | ---: | ---: | ---: | ---: |")
            else:
                lines.append("| File | Base | PR | Delta |")
                lines.append("| :--- | ---: | ---: | ---: |")
        else:
            if show_patch:
                lines.append("| File | Coverage | Lines | Patch |")
                lines.append("| :--- | ---: | ---: | ---: |")
            else:
                lines.append("| File | Coverage | Lines |")
                lines.append("| :--- | ---: | ---: |")

        truncated = False
        for fn in filenames:
            row = _build_file_row(
                fn,
                head_files.get(fn),
                base_files.get(fn) if has_baseline else None,
                has_baseline=has_baseline,
                show_patch=show_patch,
                patch_info=patch_summary["files"].get(fn) if show_patch else None,
                threshold=threshold,
            )
            if sum(len(l) + 1 for l in lines) + len(row) + 180 > max_chars:
                truncated = True
                break
            lines.append(row)

        if truncated:
            lines.append("")
            lines.append("_Table truncated to fit GitHub comment size limits._")

        if collapsible:
            lines.append("")
            lines.append("</details>")

    all_names = sorted(
        set(head_files.keys()) | (set(base_files.keys()) if has_baseline else set())
    )

    if mode in ("changed", "changed-only") and changed_files is not None:
        if changed_names:
            collapse_changed = len(changed_names) > collapse_threshold
            append_file_table(
                changed_names,
                show_patch=has_patch,
                section_title=None if collapse_changed else "Changed Files",
                collapsible=collapse_changed,
                summary_text=f"Changed files ({len(changed_names)} files)",
            )
        else:
            lines.extend(["", "_No instrumented files were modified in this PR._"])

        if mode == "changed" and len(all_names) > len(changed_names):
            append_file_table(
                all_names,
                show_patch=False,
                section_title=None,
                collapsible=True,
                summary_text=f"All files ({len(all_names)} files)",
            )
    else:
        # Either mode == 'all' or changed_files is unavailable
        if all_names:
            collapse_all = len(all_names) > min(collapse_threshold, 5)
            append_file_table(
                all_names,
                show_patch=False,
                section_title=None,
                collapsible=collapse_all,
                summary_text=f"Per-file coverage ({len(all_names)} files)",
            )
        else:
            lines.extend(["", "_No instrumented files found in coverage report._"])

    return "\n".join(lines) + "\n"


def cmd_report(args: argparse.Namespace) -> None:
    lcov_path = Path(args.lcov)
    working_dir = Path(args.working_dir) if args.working_dir else None
    workspace = args.workspace or os.environ.get("GITHUB_WORKSPACE") or ""

    coverage = parse_lcov(lcov_path, workspace=workspace, working_dir=working_dir)

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    baseline_path = state_dir / "baseline.json"
    baseline = load_baseline(baseline_path) if args.event_name == "pull_request" else None
    baseline_source = args.baseline_source if baseline is not None else "none"

    if args.event_name != "pull_request":
        payload = build_baseline_payload(coverage, sha=args.sha, branch=args.branch)
        baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    changed_files = (
        load_changed_files(Path(args.changed_files)) if args.changed_files else None
    )

    report_md = format_report(
        coverage,
        baseline,
        changed_files=changed_files,
        marker=args.comment_marker,
        target_label=args.target_label,
        base_ref=args.base_ref,
        baseline_source=baseline_source,
        comment_files=args.comment_files,
        threshold=float(args.threshold),
    )
    (state_dir / "comment.md").write_text(report_md, encoding="utf-8")

    line_pct_str = f"{coverage['line_pct']:.2f}" if coverage["line_pct"] is not None else ""
    branch_pct_str = (
        f"{coverage['branch_pct']:.2f}" if coverage["branch_pct"] is not None else ""
    )
    func_pct_str = (
        f"{coverage['function_pct']:.2f}" if coverage["function_pct"] is not None else ""
    )

    print(
        f"Line coverage: {fmt_pct_with_counts(coverage['lines_hit'], coverage['lines_found'])}",
        flush=True,
    )

    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write(f"line_coverage={line_pct_str}\n")
            fh.write(f"lines_hit={coverage['lines_hit']}\n")
            fh.write(f"lines_found={coverage['lines_found']}\n")
            fh.write(f"branch_coverage={branch_pct_str}\n")
            fh.write(f"function_coverage={func_pct_str}\n")
            fh.write(f"baseline_source={baseline_source}\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="LCOV coverage report formatter")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_report = subparsers.add_parser("report")
    p_report.add_argument("--lcov", required=True)
    p_report.add_argument("--working-dir", default=".")
    p_report.add_argument("--workspace", default="")
    p_report.add_argument("--state-dir", default=".ci-code-coverage")
    p_report.add_argument("--changed-files", default="")
    p_report.add_argument("--event-name", default="")
    p_report.add_argument("--sha", default="")
    p_report.add_argument("--branch", default="main")
    p_report.add_argument("--base-ref", default="main")
    p_report.add_argument("--baseline-source", default="none")
    p_report.add_argument("--target-label", default="")
    p_report.add_argument("--comment-marker", default="<!-- code-coverage -->")
    p_report.add_argument("--comment-files", default="changed")
    p_report.add_argument("--threshold", default="0.1")
    p_report.set_defaults(func=cmd_report)

    parsed = parser.parse_args()
    parsed.func(parsed)


if __name__ == "__main__":
    main()
