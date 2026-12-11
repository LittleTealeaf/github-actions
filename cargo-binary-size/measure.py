#!/usr/bin/env python3
"""Build Cargo binaries, measure their sizes, and format comparison reports."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any


def fmt_size(num_bytes: int) -> str:
    abs_b = abs(num_bytes)
    if abs_b >= 1024 * 1024:
        return f"{num_bytes / (1024 * 1024):.2f} MB"
    if abs_b >= 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes} B"


def fmt_delta(current: int, base: int) -> str:
    diff = current - base
    if diff == 0:
        return "0 B (0.00%)"
    sign = "+" if diff > 0 else "-"
    abs_diff = abs(diff)
    if abs_diff >= 1024 * 1024:
        mag = f"{abs_diff / (1024 * 1024):.2f} MB"
    elif abs_diff >= 1024:
        mag = f"{abs_diff / 1024:.1f} KB"
    else:
        mag = f"{abs_diff} B"
    pct = ((diff / base) * 100.0) if base > 0 else 0.0
    return f"{sign}{mag} ({pct:+.2f}%)"


def _extract_package_name(pkg_id: str) -> str:
    """Extract package name from a Cargo package_id (handles v1 and v2 formats)."""
    if "#" in pkg_id:
        tail = pkg_id.rsplit("#", 1)[1]
        return tail.split("@", 1)[0]
    if " " in pkg_id:
        return pkg_id.split(" ", 1)[0]
    return ""


def discover_artifacts_from_messages(lines: list[str] | Any) -> list[dict[str, Any]]:
    """Parse Cargo JSON messages and return executable `bin` and `example` targets."""
    discovered: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()

    for raw_line in lines:
        line = raw_line.strip()
        if not line or not line.startswith("{"):
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue

        if msg.get("reason") != "compiler-artifact":
            continue
        executable = msg.get("executable")
        if not executable:
            continue
        profile = msg.get("profile") or {}
        if profile.get("test"):
            continue
        target = msg.get("target") or {}
        kinds = target.get("kind") or []
        if "bin" in kinds:
            target_kind = "bin"
        elif "example" in kinds:
            target_kind = "example"
        else:
            continue

        exe_path = Path(executable)
        if not exe_path.is_file():
            continue
        resolved = exe_path.resolve()
        if resolved in seen_paths:
            continue
        seen_paths.add(resolved)

        pkg_name = _extract_package_name(str(msg.get("package_id") or ""))
        discovered.append(
            {
                "name": str(target.get("name") or exe_path.name),
                "package": pkg_name,
                "kind": target_kind,
                "path": exe_path,
            }
        )

    return discovered


def measure_discovered_binaries(discovered: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Measure discovered executables and assign unambiguous display names."""
    packages_by_name: dict[str, set[str]] = {}
    for item in discovered:
        packages_by_name.setdefault(item["name"], set()).add(item.get("package", ""))

    # Pass 1: disambiguate identical target names across different packages.
    preliminary: list[tuple[str, dict[str, Any]]] = []
    for item in discovered:
        name = item["name"]
        pkg = item.get("package", "")
        if len(packages_by_name[name]) > 1 and pkg:
            display_name = f"{pkg}/{name}"
        else:
            display_name = name
        preliminary.append((display_name, item))

    # Pass 2: disambiguate remaining collisions (e.g. a bin and an example with the same name).
    prelim_counts = Counter(display_name for display_name, _ in preliminary)
    sizes: dict[str, dict[str, Any]] = {}
    for display_name, item in preliminary:
        if prelim_counts[display_name] > 1 and item.get("kind"):
            display_name = f"{display_name} ({item['kind']})"
        size_bytes = item["path"].stat().st_size
        sizes[display_name] = {
            "bytes": size_bytes,
            "human_size": fmt_size(size_bytes),
            "path": str(item["path"]),
        }

    return dict(sorted(sizes.items()))


def parse_cargo_args_invocations(cargo_args: str) -> list[list[str]]:
    """Parse newline-separated cargo build argument sets, ignoring blank lines and `#` comments."""
    invocations: list[list[str]] = []
    for raw_line in cargo_args.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        invocations.append(shlex.split(line))
    if not invocations:
        return [[]]
    return invocations


def build_and_discover_binaries(
    working_dir: Path,
    cargo_args: str,
    target_dir: str | None = None,
    allow_empty: bool = False,
    allow_failure: bool = False,
) -> dict[str, dict[str, Any]]:
    """Run one or more `cargo build` invocations with JSON output and return measured sizes."""
    invocations = parse_cargo_args_invocations(cargo_args)

    env = os.environ.copy()
    if target_dir:
        env["CARGO_TARGET_DIR"] = target_dir

    all_discovered: list[dict[str, Any]] = []
    seen_paths: set[Path] = set()

    for extra_args in invocations:
        cmd = ["cargo", "build", *extra_args, "--message-format=json-render-diagnostics"]
        print(f"Running: {' '.join(cmd)} (cwd={working_dir})", flush=True)
        proc = subprocess.Popen(
            cmd,
            cwd=str(working_dir),
            env=env,
            stdout=subprocess.PIPE,
            stderr=None,  # stream diagnostics directly to console
            text=True,
        )

        assert proc.stdout is not None
        discovered = discover_artifacts_from_messages(proc.stdout)

        returncode = proc.wait()
        if returncode != 0:
            if allow_failure:
                print(
                    f"::warning::Base branch cargo build failed with exit code {returncode}; "
                    "skipping baseline comparison.",
                    flush=True,
                )
                return {}
            print(f"Error: cargo build failed with exit code {returncode}", file=sys.stderr)
            sys.exit(returncode)

        for item in discovered:
            resolved = item["path"].resolve()
            if resolved in seen_paths:
                continue
            seen_paths.add(resolved)
            all_discovered.append(item)

    if not all_discovered:
        if allow_empty:
            print("No binary or example targets were produced by cargo build.", flush=True)
            return {}
        print(
            "Error: no binary or example targets were produced by cargo build",
            file=sys.stderr,
        )
        sys.exit(1)

    return measure_discovered_binaries(all_discovered)


def load_baseline(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("binaries"), dict):
        return None
    return data


def format_report(
    head_sizes: dict[str, dict[str, Any]],
    baseline: dict[str, Any] | None,
    *,
    marker: str,
    target_label: str = "",
    base_ref: str = "main",
    baseline_source: str = "none",
    collapse_threshold: int = 5,
) -> str:
    heading = f"### Binary Size ({target_label})" if target_label else "### Binary Size"
    lines: list[str] = [marker, heading, ""]

    head_total = sum(info["bytes"] for info in head_sizes.values())

    if baseline is not None and baseline.get("binaries"):
        base_bins: dict[str, dict[str, Any]] = baseline["binaries"]
        short_sha = str(baseline.get("sha") or "")[:7]
        base_label = f"`{base_ref}` (`{short_sha}`)" if short_sha else f"`{base_ref}`"
        meta = f"Base: {base_label}"
        if baseline_source and baseline_source != "none":
            meta += f" · Source: {baseline_source}"
        lines.append(meta)
        lines.append("")

        all_names = sorted(set(head_sizes.keys()) | set(base_bins.keys()))
        base_total = 0
        row_lines: list[str] = []
        for name in all_names:
            in_head = name in head_sizes
            in_base = name in base_bins
            if in_head and in_base:
                b_bytes = int(base_bins[name]["bytes"])
                h_bytes = int(head_sizes[name]["bytes"])
                base_total += b_bytes
                row_lines.append(
                    f"| `{name}` | {fmt_size(b_bytes)} | {fmt_size(h_bytes)} | {fmt_delta(h_bytes, b_bytes)} |"
                )
            elif in_head:
                h_bytes = int(head_sizes[name]["bytes"])
                row_lines.append(f"| `{name}` | - | {fmt_size(h_bytes)} | new |")
            else:
                b_bytes = int(base_bins[name]["bytes"])
                base_total += b_bytes
                row_lines.append(f"| `{name}` | {fmt_size(b_bytes)} | - | removed |")

        collapse = len(all_names) > collapse_threshold
        if collapse:
            lines.append("| Summary | Base | PR | Delta |")
            lines.append("| :--- | ---: | ---: | ---: |")
            lines.append(
                f"| **Total** ({len(all_names)} binaries) | {fmt_size(base_total)} | {fmt_size(head_total)} | {fmt_delta(head_total, base_total)} |"
            )
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Per-binary breakdown ({len(all_names)} binaries)</summary>")
            lines.append("")

        lines.append("| Binary | Base | PR | Delta |")
        lines.append("| :--- | ---: | ---: | ---: |")
        lines.extend(row_lines)

        if len(all_names) > 1:
            lines.append(
                f"| **Total** | {fmt_size(base_total)} | {fmt_size(head_total)} | {fmt_delta(head_total, base_total)} |"
            )
        if collapse:
            lines.append("")
            lines.append("</details>")
    else:
        collapse = len(head_sizes) > collapse_threshold
        if collapse:
            lines.append("| Summary | Size |")
            lines.append("| :--- | ---: |")
            lines.append(f"| **Total** ({len(head_sizes)} binaries) | {fmt_size(head_total)} |")
            lines.append("")
            lines.append("<details>")
            lines.append(f"<summary>Per-binary breakdown ({len(head_sizes)} binaries)</summary>")
            lines.append("")

        lines.append("| Binary | Size |")
        lines.append("| :--- | ---: |")
        for name, info in head_sizes.items():
            lines.append(f"| `{name}` | {info['human_size']} |")
        if len(head_sizes) > 1:
            lines.append(f"| **Total** | {fmt_size(head_total)} |")
        if collapse:
            lines.append("")
            lines.append("</details>")

    return "\n".join(lines) + "\n"


def cmd_build_base(args: argparse.Namespace) -> None:
    working_dir = Path(args.working_dir)
    if not (working_dir / "Cargo.toml").is_file():
        print(
            f"Base directory {working_dir} has no Cargo.toml; skipping base build.",
            flush=True,
        )
        return

    sizes = build_and_discover_binaries(
        working_dir=working_dir,
        cargo_args=args.cargo_args,
        target_dir=args.target_dir or None,
        allow_empty=True,
        allow_failure=True,
    )
    if not sizes:
        print("Base build produced no binaries; skipping baseline creation.", flush=True)
        return
    total_bytes = sum(info["bytes"] for info in sizes.values())
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "sha": args.sha,
        "branch": args.branch,
        "bytes": total_bytes,
        "binaries": {name: {"bytes": info["bytes"]} for name, info in sizes.items()},
    }
    out_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    for name, info in sizes.items():
        print(f"[base] {name}: {info['human_size']} ({info['bytes']} bytes)")


def cmd_measure(args: argparse.Namespace) -> None:
    working_dir = Path(args.working_dir)
    sizes = build_and_discover_binaries(
        working_dir=working_dir,
        cargo_args=args.cargo_args,
        target_dir=args.target_dir or None,
    )
    total_bytes = sum(info["bytes"] for info in sizes.values())
    total_human = fmt_size(total_bytes)

    for name, info in sizes.items():
        print(f"{name}: {info['human_size']} ({info['bytes']} bytes)")
    if len(sizes) > 1:
        print(f"Total ({len(sizes)} binaries): {total_human} ({total_bytes} bytes)")

    state_dir = Path(args.state_dir)
    state_dir.mkdir(parents=True, exist_ok=True)

    baseline_path = state_dir / "baseline.json"
    baseline = load_baseline(baseline_path) if args.event_name == "pull_request" else None
    baseline_source = args.baseline_source if baseline is not None else "none"

    if args.event_name != "pull_request":
        payload = {
            "sha": args.sha,
            "branch": args.branch,
            "bytes": total_bytes,
            "binaries": {name: {"bytes": info["bytes"]} for name, info in sizes.items()},
        }
        baseline_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    report_md = format_report(
        sizes,
        baseline,
        marker=args.comment_marker,
        target_label=args.target_label,
        base_ref=args.base_ref,
        baseline_source=baseline_source,
    )
    (state_dir / "comment.md").write_text(report_md, encoding="utf-8")

    gh_output = os.environ.get("GITHUB_OUTPUT")
    if gh_output:
        with open(gh_output, "a", encoding="utf-8") as fh:
            fh.write(f"bytes={total_bytes}\n")
            fh.write(f"human_size={total_human}\n")
            fh.write(f"sizes={json.dumps(sizes, separators=(',', ':'))}\n")
            fh.write(f"count={len(sizes)}\n")
            fh.write(f"baseline_source={baseline_source}\n")

    if args.write_summary == "true":
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary_path:
            with open(summary_path, "a", encoding="utf-8") as fh:
                fh.write(report_md)


def main() -> None:
    parser = argparse.ArgumentParser(description="Cargo binary size measurement tool")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_base = subparsers.add_parser("build-base")
    p_base.add_argument("--working-dir", default=".")
    p_base.add_argument("--cargo-args", default="--release --all")
    p_base.add_argument("--target-dir", default="")
    p_base.add_argument("--output", required=True)
    p_base.add_argument("--sha", default="")
    p_base.add_argument("--branch", default="main")
    p_base.set_defaults(func=cmd_build_base)

    p_measure = subparsers.add_parser("measure")
    p_measure.add_argument("--working-dir", default=".")
    p_measure.add_argument("--cargo-args", default="--release --all")
    p_measure.add_argument("--target-dir", default="")
    p_measure.add_argument("--state-dir", default=".ci-cargo-binary-size")
    p_measure.add_argument("--event-name", default="")
    p_measure.add_argument("--sha", default="")
    p_measure.add_argument("--branch", default="main")
    p_measure.add_argument("--base-ref", default="main")
    p_measure.add_argument("--baseline-source", default="none")
    p_measure.add_argument("--target-label", default="")
    p_measure.add_argument("--comment-marker", default="<!-- cargo-binary-size -->")
    p_measure.add_argument("--write-summary", default="true")
    p_measure.set_defaults(func=cmd_measure)

    parsed = parser.parse_args()
    parsed.func(parsed)


if __name__ == "__main__":
    main()
