"""Measure native release files. Canonical source: Forge dispatch/binary_size.py."""

import argparse
import json
import math
import os
import subprocess as sp
import sys
import tempfile
from decimal import Decimal
from pathlib import Path

DEFAULT_PCT = 5
DEFAULT_FLOOR = 64 * 1024


def output(cwd, *args):
    return sp.check_output(args, cwd=cwd, text=True).strip()


def revision(root, ref):
    return output(
        root,
        "git",
        "rev-parse",
        "--verify",
        "--quiet",
        "--end-of-options",
        ref + "^{commit}",
    )


def artifacts(events):
    # Cargo emits records for dependencies, build scripts and cached targets too.
    files = {}
    for event in events:
        if event.get("reason") != "compiler-artifact" or event["profile"]["test"]:
            continue
        kinds = event["target"]["kind"]
        paths = []
        if "bin" in kinds and event["executable"]:
            paths.append(event["executable"])
        if set(kinds).intersection({"cdylib", "staticlib", "dylib"}):
            paths.extend(
                p
                for p in event["filenames"]
                if Path(p).suffix in {".so", ".dll", ".dylib", ".a", ".lib"}
            )
        for name in paths:
            path = Path(name)
            if path.name in files and files[path.name] != path:
                raise ValueError(f"ambiguous artifact {path.name}")
            files[path.name] = path
    return files


def measure(cwd, go, scratch, env):
    if go:
        path = scratch / Path(go).name
        sp.run(
            ["go", "build", "-trimpath", "-o", path, go], cwd=cwd, check=True, env=env
        )
        files = {path.name: path}
    else:
        with tempfile.TemporaryFile(mode="w+") as events:
            sp.run(
                [
                    "cargo",
                    "build",
                    "--locked",
                    "--release",
                    "--workspace",
                    "--message-format=json-render-diagnostics",
                ],
                cwd=cwd,
                stdout=events,
                env=env,
                check=True,
            )
            events.seek(0)
            files = artifacts(json.loads(line) for line in events)
    if not files:
        raise ValueError(
            "No native release binaries, shared libraries or static libraries found"
        )
    return {name: path.stat().st_size for name, path in files.items()}


def compare(current, base):
    rows = []
    for name in sorted(current.keys() | (base or {}).keys()):
        size = current.get(name)
        old = (base or {}).get(name)
        delta = pct = None
        if base is None:
            status = "uncompared"
        elif old is None:
            status = "new"
        elif size is None:
            status = "removed"
        else:
            delta = size - old
            pct = delta * 100 / old if old else None
            status = (
                "regression"
                if delta > 0
                else "improvement"
                if delta < 0
                else "unchanged"
            )
        rows.append(
            {
                "artifact": name,
                "bytes": size,
                "base_bytes": old,
                "delta_bytes": delta,
                "delta_pct": pct,
                "status": status,
            }
        )
    return rows


def apply_tolerance(rows, limit=None, floor=None):
    # Retain the old zero-floor behavior when a percentage was explicitly set.
    if floor is None:
        floor = DEFAULT_FLOOR if limit is None else 0
    if limit is None:
        limit = DEFAULT_PCT
    for row in rows:
        delta = row["delta_bytes"]
        allowance = None
        verdict = row["status"]
        if delta is not None:
            allowance = max(floor, int(Decimal(str(limit)) * row["base_bytes"] / 100))
            if 0 < abs(delta) <= allowance:
                verdict = "within tolerance"
        row.update(tolerance_bytes=allowance, verdict=verdict)
    return {"limit_pct": limit, "noise_bytes": floor}


def over_budget(rows):
    return any(row["verdict"] == "regression" for row in rows)


def report(data):
    lines = [
        "| Artifact | Base bytes | Bytes | Δ bytes | Δ % | Tolerance (bytes) | Result |",
        "|---|---:|---:|---:|---:|---:|---|",
    ]
    for row in data["artifacts"]:
        cells = [
            row["artifact"],
            row["base_bytes"],
            row["bytes"],
            None if row["delta_bytes"] is None else f"{row['delta_bytes']:+d}",
            None if row["delta_pct"] is None else f"{row['delta_pct']:+.2f}%",
            row["tolerance_bytes"],
            row["verdict"],
        ]
        lines.append(
            "| " + " | ".join("—" if v is None else str(v) for v in cells) + " |"
        )
    table = "\n".join(lines)
    policy = data["policy"]
    print(
        f"Size policy: {policy['limit_pct']}% and {policy['noise_bytes']} bytes "
        f"({'report only' if policy['report_only'] else 'enforced'})"
    )
    print(table)
    print("BINARY_SIZE_JSON=" + json.dumps(data, sort_keys=True))
    summary = os.getenv("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as stream:
            print("### Native release size\n\n" + table + "\n", file=stream)


def main(argv=None, record=None):
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--repo", type=Path, default=Path.cwd())
    cli.add_argument(
        "--dir", default=".", help="project directory relative to repository root"
    )
    cli.add_argument(
        "--go", help="Go main package such as ./cmd/forge-mcp (default Cargo)"
    )
    cli.add_argument("--base", help="local baseline ref (default HEAD^ when available)")
    cli.add_argument(
        "--ci", action="store_true", help="use the baseline fetched by Forgejo"
    )
    cli.add_argument("--save", type=Path)
    cli.add_argument(
        "--max-growth-pct", type=float, default=os.getenv("SIZE_LIMIT_PCT") or None
    )
    cli.add_argument(
        "--noise-bytes", type=int, default=os.getenv("SIZE_NOISE_BYTES") or None
    )
    cli.add_argument(
        "--report-only",
        action="store_true",
        default=os.getenv("SIZE_REPORT_ONLY") == "1",
        help="show tolerance verdicts without rejecting growth",
    )
    args = cli.parse_args(argv)
    if (args.noise_bytes is not None and args.noise_bytes < 0) or (
        args.max_growth_pct is not None
        and (args.max_growth_pct < 0 or not math.isfinite(args.max_growth_pct))
    ):
        cli.error("Size thresholds must be finite and nonnegative")
    root = args.repo.resolve()
    if Path(args.dir).is_absolute() or ".." in Path(args.dir).parts:
        cli.error("Use a repository-relative project directory")
    head = revision(root, "HEAD")
    ref = args.base or ("refs/size/base" if args.ci else "HEAD^")
    try:
        base = revision(root, ref)
    except sp.CalledProcessError:
        if args.base:
            cli.error(f"Missing explicit baseline {ref}")
        base = None
    cwd = root / args.dir
    env = dict(os.environ)
    if args.go:
        tool = output(cwd, "go", "version")
        platform = output(cwd, "go", "env", "GOOS", "GOARCH").replace("\n", "/")
    else:
        tool = output(cwd, "rustc", "-Vv")
        platform = env.get("CARGO_BUILD_TARGET") or next(
            line[6:] for line in tool.splitlines() if line.startswith("host: ")
        )
        if not env.get("RUSTUP_TOOLCHAIN") and any(
            (cwd / f).exists() for f in ("rust-toolchain.toml", "rust-toolchain")
        ):
            env["RUSTUP_TOOLCHAIN"] = output(
                cwd, "rustup", "show", "active-toolchain"
            ).split()[0]
    baseline = None
    with tempfile.TemporaryDirectory() as tmp:
        scratch = Path(tmp)
        current = measure(cwd, args.go, scratch, env)
        if base:
            tree = scratch / "baseline"
            try:
                sp.run(
                    ["git", "worktree", "add", "-q", "--detach", tree, base],
                    cwd=root,
                    check=True,
                )
                try:
                    baseline = measure(
                        tree / args.dir,
                        args.go,
                        scratch,
                        {**env, "CARGO_TARGET_DIR": str(scratch / "base-target")},
                    )
                finally:
                    sp.run(
                        ["git", "worktree", "remove", "--force", tree],
                        cwd=root,
                        check=True,
                    )
            except (OSError, ValueError, sp.CalledProcessError) as exc:
                print(f"Baseline unavailable: {exc}", file=sys.stderr)
                if args.base:
                    raise
    rows = compare(current, baseline)
    policy = apply_tolerance(rows, args.max_growth_pct, args.noise_bytes)
    data = {
        "policy": {**policy, "report_only": args.report_only},
        "revision": head,
        "target": str(Path(args.dir) / (args.go or "Cargo.toml")),
        "tracked_changes": bool(
            output(root, "git", "status", "--porcelain", "--untracked-files=no")
        ),
        "base_revision": base,
        "baseline_available": baseline is not None,
        "platform": platform,
        "compiler": tool,
        "profile": "go-trimpath" if args.go else "release",
        "artifacts": rows,
    }
    report(data)
    if record:
        record(root.name, data)
    if args.save:
        args.save.write_text(json.dumps(data, indent=2) + "\n")
    if baseline is None:
        print("No usable baseline. Absolute sizes only.", file=sys.stderr)
        return int(args.max_growth_pct is not None and not args.report_only)
    if over_budget(rows):
        print(
            f"Size budget exceeded: growth above {policy['limit_pct']}% and {policy['noise_bytes']} bytes.",
            file=sys.stderr,
        )
        return int(not args.report_only)
    return 0


if __name__ == "__main__":
    sys.exit(main())
