#!/usr/bin/env python3
"""Run Gungraun benchmarks, parse summary.json files, and format comparison reports."""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any


def detect_runner_version(working_dir: Path) -> str:
    """Detect gungraun-runner version from Cargo.lock in working_dir (or return 'auto')."""
    lock_path = working_dir / "Cargo.lock"
    if lock_path.is_file():
        try:
            content = lock_path.read_text(encoding="utf-8")
        except OSError:
            content = ""
        for pkg_name in ("gungraun-runner", "gungraun"):
            pattern = rf'name\s*=\s*"{re.escape(pkg_name)}"\s*\n\s*version\s*=\s*"([^"]+)"'
            match = re.search(pattern, content)
            if match:
                return f"v{match.group(1)}"
    return "auto"


def fmt_int(value: int | None) -> str:
    return "-" if value is None else f"{value:,}"


def has_gungraun_dependency(root: Path) -> bool:
    """Return True if any Cargo.toml under root references gungraun."""
    if not root.is_dir():
        return False
    for cargo_toml in root.rglob("Cargo.toml"):
        if "target" in cargo_toml.parts:
            continue
        try:
            if "gungraun" in cargo_toml.read_text(encoding="utf-8"):
                return True
        except OSError:
            continue
    return False


def extract_callgrind_metrics(data: dict[str, Any]) -> dict[str, int | None] | None:
    """Extract Callgrind Ir and EstimatedCycles from a Gungraun summary.json dict."""
    profiles = data.get("profiles") or []
    chosen = None
    for profile in profiles:
        if str(profile.get("tool", "")).lower() == "callgrind":
            chosen = profile
            break
    if chosen is None and profiles:
        chosen = profiles[0]
    if not chosen:
        return None

    metrics = chosen.get("data", {}).get("total", {}).get("metrics", {})
    ir_entry = metrics.get("Ir", {}).get("values", {})
    ir_val = ir_entry.get("new")
    if ir_val is None:
        return None

    cycles_val = metrics.get("EstimatedCycles", {}).get("values", {}).get("new")
    return {
        "ir": int(ir_val),
        "cycles": int(cycles_val) if cycles_val is not None else None,
    }


def load_summaries(gungraun_root: Path) -> dict[str, dict[str, int | None]]:
    """Load all Gungraun summary.json files under gungraun_root."""
    results: dict[str, dict[str, int | None]] = {}
    if not gungraun_root.is_dir():
        return results
    for summary_file in sorted(gungraun_root.rglob("summary.json")):
        try:
            data = json.loads(summary_file.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        extracted = extract_callgrind_metrics(data)
        if extracted is None:
            continue

        group = data.get("group") or ""
        func = data.get("function_name") or summary_file.parent.name
        bench_id = data.get("id")
        if bench_id and bench_id != "run":
            name = f"{group}/{func}::{bench_id}" if group else f"{func}::{bench_id}"
        else:
            name = f"{group}/{func}" if group else func
        results[name] = extracted
    return dict(sorted(results.items()))


def load_baseline(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("benchmarks"), dict):
        return None
    return data


_CARGO_TARGET_FLAGS = frozenset(
    {
        "--benches",
        "--bench",
        "--lib",
        "--bin",
        "--bins",
        "--test",
        "--tests",
        "--example",
        "--examples",
        "--all-targets",
    }
)
_CARGO_TARGET_FLAG_PREFIXES = ("--bench=", "--bin=", "--test=", "--example=")


def _has_cargo_target_selection(parsed_cargo_args: list[str]) -> bool:
    """Return True if parsed cargo_args already contains a target-selection flag."""
    return any(
        arg in _CARGO_TARGET_FLAGS or arg.startswith(_CARGO_TARGET_FLAG_PREFIXES)
        for arg in parsed_cargo_args
    )


def run_gungraun_bench(
    working_dir: Path,
    target_dir: Path,
    *,
    bench: str = "",
    cargo_args: str = "",
    bench_args: str = "",
    output_log: Path | None = None,
    allow_failure: bool = False,
) -> dict[str, dict[str, int | None]]:
    """Run `cargo bench ... -- --save-summary=json` and return parsed benchmark metrics."""
    gungraun_dir = target_dir / "gungraun"
    if gungraun_dir.exists():
        shutil.rmtree(gungraun_dir)

    parsed_cargo_args = shlex.split(cargo_args)

    cmd = ["cargo", "bench"]
    if bench.strip():
        cmd.extend(["--bench", bench.strip()])
    elif not _has_cargo_target_selection(parsed_cargo_args):
        cmd.extend(["--bench", "*"])
    if parsed_cargo_args:
        cmd.extend(parsed_cargo_args)

    after_dd = ["--save-summary=json"]
    if bench_args.strip():
        after_dd.extend(shlex.split(bench_args))
    cmd.extend(["--", *after_dd])

    env = os.environ.copy()
    env["CARGO_TARGET_DIR"] = str(target_dir)

    print(f"Running: {shlex.join(cmd)} (cwd={working_dir})", flush=True)
    proc = subprocess.Popen(
        cmd,
        cwd=str(working_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )

    captured_lines: list[str] = []
    assert proc.stdout is not None
    for line in proc.stdout:
        sys.stdout.write(line)
        sys.stdout.flush()
        captured_lines.append(line)

    returncode = proc.wait()
    if output_log is not None:
        output_log.parent.mkdir(parents=True, exist_ok=True)
        output_log.write_text("".join(captured_lines), encoding="utf-8")

    if returncode != 0:
        if allow_failure:
            print(
                f"::warning::Base branch cargo bench failed with exit code {returncode}; "
                "skipping baseline comparison.",
                flush=True,
            )
            return {}
        print(f"Error: cargo bench failed with exit code {returncode}", file=sys.stderr)
        sys.exit(returncode)

    return load_summaries(gungraun_dir)


def format_report(
    head_results: dict[str, dict[str, int | None]],
    baseline: dict[str, Any] | None,
    *,
    marker: str,
    base_ref: str = "main",
    baseline_source: str = "none",
    threshold: float = 0.5,
    max_chars: int = 60000,
    collapse_threshold: int = 5,
) -> tuple[str, dict[str, int]]:
    """Format a standardized, simple markdown report and return (markdown, counts)."""
    counts = {"improved": 0, "regressed": 0, "unchanged": 0, "new": 0, "removed": 0}
    lines: list[str] = [marker, "### Benchmarks", ""]

    has_baseline = baseline is not None and bool(baseline.get("benchmarks"))
    if has_baseline:
        assert baseline is not None
        base_benches: dict[str, dict[str, Any]] = baseline["benchmarks"]
        all_names = sorted(set(head_results.keys()) | set(base_benches.keys()))
        rows: list[tuple[str, str, str, str]] = []
        matched_base_ir = 0
        matched_head_ir = 0
        matched_count = 0

        for name in all_names:
            in_head = name in head_results
            in_base = name in base_benches
            if in_head and in_base:
                base_ir = int(base_benches[name]["ir"])
                head_ir = int(head_results[name]["ir"])
                matched_base_ir += base_ir
                matched_head_ir += head_ir
                matched_count += 1
                delta_pct = ((head_ir - base_ir) / base_ir) * 100.0 if base_ir > 0 else 0.0
                if delta_pct <= -threshold:
                    counts["improved"] += 1
                    delta_s = f"🟢 {delta_pct:+.2f}%"
                elif delta_pct >= threshold:
                    counts["regressed"] += 1
                    delta_s = f"🔴 {delta_pct:+.2f}%"
                else:
                    counts["unchanged"] += 1
                    delta_s = f"{delta_pct:+.2f}%"
                rows.append((name, fmt_int(base_ir), fmt_int(head_ir), delta_s))
            elif in_head:
                head_ir = int(head_results[name]["ir"])
                counts["new"] += 1
                rows.append((name, "-", fmt_int(head_ir), "new"))
            else:
                base_ir = int(base_benches[name]["ir"])
                counts["removed"] += 1
                rows.append((name, fmt_int(base_ir), "-", "removed"))

        short_sha = str(baseline.get("sha") or "")[:7]
        base_label = f"`{base_ref}` (`{short_sha}`)" if short_sha else f"`{base_ref}`"
        meta_parts = [f"Base: {base_label}"]
        if baseline_source and baseline_source != "none":
            meta_parts.append(f"Source: {baseline_source}")

        stat_bits: list[str] = []
        if counts["improved"]:
            stat_bits.append(f"{counts['improved']} improved")
        if counts["regressed"]:
            stat_bits.append(f"{counts['regressed']} regressed")
        if counts["new"]:
            stat_bits.append(f"{counts['new']} new")
        if counts["removed"]:
            stat_bits.append(f"{counts['removed']} removed")
        summary_count = f"{len(rows)} benchmark{'s' if len(rows) != 1 else ''}"
        if stat_bits:
            summary_count += f" ({', '.join(stat_bits)})"
        meta_parts.append(summary_count)

        lines.append(" · ".join(meta_parts))
        lines.append("")

        collapse = len(rows) > collapse_threshold
        if collapse:
            if matched_count > 0:
                total_delta_pct = (
                    ((matched_head_ir - matched_base_ir) / matched_base_ir) * 100.0
                    if matched_base_ir > 0
                    else 0.0
                )
                if total_delta_pct <= -threshold:
                    total_delta_s = f"🟢 {total_delta_pct:+.2f}%"
                elif total_delta_pct >= threshold:
                    total_delta_s = f"🔴 {total_delta_pct:+.2f}%"
                else:
                    total_delta_s = f"{total_delta_pct:+.2f}%"
                lines.append("| Summary | Base (Ir) | PR (Ir) | Delta |")
                lines.append("| :--- | ---: | ---: | ---: |")
                lines.append(
                    f"| **Total** ({matched_count} matched) | {fmt_int(matched_base_ir)} | {fmt_int(matched_head_ir)} | {total_delta_s} |"
                )
                lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Per-benchmark results ({len(rows)} benchmarks)</summary>")
            lines.append("")

        lines.append("| Benchmark | Base (Ir) | PR (Ir) | Delta |")
        lines.append("| :--- | ---: | ---: | ---: |")

        truncated = False
        for name, base_s, pr_s, delta_s in rows:
            row_line = f"| `{name}` | {base_s} | {pr_s} | {delta_s} |"
            if sum(len(l) + 1 for l in lines) + len(row_line) + 160 > max_chars:
                truncated = True
                break
            lines.append(row_line)

        if not rows:
            lines.append("| _(no Gungraun summaries found)_ | - | - | - |")
        if truncated:
            lines.append("")
            lines.append("_Table truncated to fit GitHub comment size limits._")
        if collapse:
            lines.append("")
            lines.append("</details>")
    else:
        collapse = len(head_results) > collapse_threshold
        if collapse:
            total_ir = sum(int(info["ir"]) for info in head_results.values() if info["ir"] is not None)
            lines.append("| Summary | Instructions (Ir) |")
            lines.append("| :--- | ---: |")
            lines.append(f"| **Total** ({len(head_results)} benchmarks) | {fmt_int(total_ir)} |")
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Per-benchmark results ({len(head_results)} benchmarks)</summary>")
            lines.append("")

        lines.append("| Benchmark | Instructions (Ir) |")
        lines.append("| :--- | ---: |")
        if head_results:
            for name, info in head_results.items():
                lines.append(f"| `{name}` | {fmt_int(info['ir'])} |")
        else:
            lines.append("| _(no Gungraun summaries found)_ | - |")

        if collapse:
            lines.append("")
            lines.append("</details>")

    if head_results and all(info.get("ir") == 0 for info in head_results.values()):
        lines.extend(
            [
                "",
                "> [!WARNING]",
                "> All benchmarks recorded `0` instructions (`Ir`). This usually happens when `[profile.release]` enables `strip = true` (which `[profile.bench]` inherits), stripping the symbols Gungraun/Callgrind needs to measure benchmark functions. Ensure `[profile.bench]` is configured in your root `Cargo.toml`:",
                ">",
                "> ```toml",
                "> [profile.bench]",
                "> debug = true",
                '> strip = "none"',
                "> ```",
            ]
        )

    return "\n".join(lines) + "\n", counts


def cmd_run_base(args: argparse.Namespace) -> None:
    working_dir = Path(args.working_dir)
    if not (working_dir / "Cargo.toml").is_file():
        print(
            f"Base directory {working_dir} has no Cargo.toml; skipping base benchmarks.",
            flush=True,
        )
        return
    if not has_gungraun_dependency(working_dir):
        print(
            "Base branch does not use Gungraun yet; skipping base benchmarks.",
            flush=True,
        )
        return

    target_dir = Path(args.target_dir).resolve()
    results = run_gungraun_bench(
        working_dir=working_dir,
        target_dir=target_dir,
        bench=args.bench,
        cargo_args=args.cargo_args,
        bench_args=args.bench_args,
        allow_failure=True,
    )
    if not results:
        print("Base run produced no Gungraun summaries; skipping baseline creation.", flush=True)
        return

    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sha": args.sha,
        "branch": args.branch,
        "benchmarks": results,
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"[base] Recorded {len(results)} Gungraun benchmarks.", flush=True)


def cmd_run(args: argparse.Namespace) -> None:
    working_dir = Path(args.working_dir)
    target_dir = (
        Path(args.target_dir).resolve()
        if args.target_dir
        else (working_dir.resolve() / "target")
    )
    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    raw_log = state_dir / "bench_output.txt"
    results = run_gungraun_bench(
        working_dir=working_dir,
        target_dir=target_dir,
        bench=args.bench,
        cargo_args=args.cargo_args,
        bench_args=args.bench_args,
        output_log=raw_log,
    )

    baseline_path = state_dir / "baseline.json"
    baseline = load_baseline(baseline_path) if args.event_name == "pull_request" else None
    baseline_source = args.baseline_source if baseline is not None else "none"

    if args.event_name != "pull_request":
        payload = {
            "sha": args.sha,
            "branch": args.branch,
            "benchmarks": results,
        }
        baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    report_md, counts = format_report(
        results,
        baseline,
        marker=args.comment_marker,
        base_ref=args.base_ref,
        baseline_source=baseline_source,
        threshold=float(args.threshold),
    )
    (state_dir / "comment.md").write_text(report_md, encoding="utf-8")

    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write(f"benchmarks={json.dumps(results, separators=(',', ':'))}\n")
            fh.write(f"count={len(results)}\n")
            fh.write(f"improved={counts['improved']}\n")
            fh.write(f"regressed={counts['regressed']}\n")
            fh.write(f"baseline_source={baseline_source}\n")

    if args.write_summary == "true":
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            raw_text = raw_log.read_text(encoding="utf-8") if raw_log.is_file() else ""
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(report_md)
                if raw_text.strip():
                    fh.write("\n<details>\n<summary>Raw Gungraun Output</summary>\n\n```text\n")
                    fh.write(raw_text)
                    if not raw_text.endswith("\n"):
                        fh.write("\n")
                    fh.write("```\n</details>\n")


def main() -> None:
    parser = argparse.ArgumentParser(description="Cargo Gungraun benchmark runner and formatter")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_detect = subparsers.add_parser("detect-runner-version")
    p_detect.add_argument("--working-dir", default=".")
    p_detect.set_defaults(func=lambda a: print(detect_runner_version(Path(a.working_dir))))

    p_base = subparsers.add_parser("run-base")
    p_base.add_argument("--working-dir", default=".")
    p_base.add_argument("--target-dir", required=True)
    p_base.add_argument("--bench", default="")
    p_base.add_argument("--cargo-args", default="")
    p_base.add_argument("--bench-args", default="")
    p_base.add_argument("--output", required=True)
    p_base.add_argument("--sha", default="")
    p_base.add_argument("--branch", default="main")
    p_base.set_defaults(func=cmd_run_base)

    p_run = subparsers.add_parser("run")
    p_run.add_argument("--working-dir", default=".")
    p_run.add_argument("--target-dir", default="")
    p_run.add_argument("--bench", default="")
    p_run.add_argument("--cargo-args", default="")
    p_run.add_argument("--bench-args", default="")
    p_run.add_argument("--state-dir", default=".ci-cargo-gungraun")
    p_run.add_argument("--event-name", default="")
    p_run.add_argument("--sha", default="")
    p_run.add_argument("--branch", default="main")
    p_run.add_argument("--base-ref", default="main")
    p_run.add_argument("--baseline-source", default="none")
    p_run.add_argument("--threshold", default="0.5")
    p_run.add_argument("--comment-marker", default="<!-- cargo-gungraun -->")
    p_run.add_argument("--write-summary", default="true")
    p_run.set_defaults(func=cmd_run)

    parsed = parser.parse_args()
    parsed.func(parsed)


if __name__ == "__main__":
    main()
