#!/usr/bin/env python3
"""Static module dependency and change impact analyzer for Answer Autopilot.

Detects local ArchMap if available, parses Rust `use crate::...` module edges,
maps changed files to impacted modules, recommends a verification tier (L1/L2/L3),
and flags high-risk areas that merit independent Agent review.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
RUST_SRC = REPO_ROOT / "rust" / "src"

HIGH_RISK_PREFIXES = (
    "cursor::delivery",
    "cursor::ledger",
    "cursor::queue",
    "cursor::receipts",
    "store",
    "schema.sql",
    "intake",
    "answer_flow::verdict",
    "workbench_router::lan",
    "service::mail",
    "service::supervisor",
    "service::keeper",
)

L2_DOMAINS = (
    "cursor",
    "intake",
    "duty",
    "segments",
    "answer_flow",
    "planning",
    "brain",
    "local_intent",
    "worker",
    "store",
    "config",
    "service",
    "workbench_router",
    "usage",
    "overview",
)

CRATE_PATH_RE = re.compile(r"\bcrate::([A-Za-z0-9_]+)(?:::([A-Za-z0-9_]+))?")


def detect_archmap() -> dict[str, Any]:
    on_path = shutil.which("archmap") or shutil.which("ArchMap")
    found_exes: list[str] = []
    explicit_exe = os.environ.get("ARCHMAP_EXE", "").strip()
    if explicit_exe and Path(explicit_exe).is_file():
        found_exes.append(explicit_exe)
    rel_dir = os.environ.get("ARCHMAP_RELEASES_DIR", "").strip()
    if rel_dir and Path(rel_dir).is_dir():
        for exe in sorted(Path(rel_dir).glob("*/ArchMap.exe"), reverse=True):
            found_exes.append(str(exe))
    return {
        "cli_in_path": on_path,
        "desktop_releases_found": found_exes[:3],
        "mode": "cli" if on_path else ("desktop_only_fallback_static" if found_exes else "static_only"),
    }


def file_to_module(rel: Path) -> str | None:
    posix = rel.as_posix()
    if not posix.startswith("rust/src/"):
        return None
    inner = posix[len("rust/src/") :]
    if inner == "schema.sql":
        return "schema.sql"
    if not inner.endswith(".rs"):
        return None
    stem = inner[:-3]
    if stem in ("lib", "main"):
        return stem
    if stem.endswith("/mod"):
        stem = stem[:-4]
    return stem.replace("/", "::")


def build_dependency_graph() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    deps: dict[str, set[str]] = defaultdict(set)
    rev: dict[str, set[str]] = defaultdict(set)
    if not RUST_SRC.is_dir():
        return deps, rev
    for rs_file in RUST_SRC.rglob("*.rs"):
        mod = file_to_module(rs_file.relative_to(REPO_ROOT))
        if not mod:
            continue
        text = rs_file.read_text(encoding="utf-8", errors="ignore")
        targets: set[str] = set()
        for m in CRATE_PATH_RE.finditer(text):
            top = m.group(1)
            sub = m.group(2)
            if top:
                targets.add(top)
                if sub and sub not in ("self", "super") and sub[0].islower():
                    targets.add(f"{top}::{sub}")
        targets.discard(mod)
        deps[mod].update(targets)
        for t in targets:
            rev[t].add(mod)
    return deps, rev


def git_changed_files(base: str | None) -> list[str]:
    if base:
        cmd = ["git", "diff", "--name-only", base]
    else:
        cmd = ["git", "status", "--porcelain"]
    out = subprocess.run(cmd, cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if out.returncode != 0:
        return []
    files: list[str] = []
    for line in out.stdout.splitlines():
        if not line.strip():
            continue
        if base:
            files.append(line.strip())
        else:
            path = line[3:].strip()
            if " -> " in path:
                path = path.split(" -> ", 1)[1].strip()
            files.append(path.strip('"'))
    return sorted(set(files))


def analyze(files: list[str]) -> dict[str, Any]:
    _, rev = build_dependency_graph()
    direct_modules: set[str] = set()
    for f in files:
        mod = file_to_module(Path(f))
        if mod:
            direct_modules.add(mod)

    # BFS reverse dependencies up to depth 2 to estimate blast radius.
    impacted: set[str] = set(direct_modules)
    q: deque[tuple[str, int]] = deque((m, 0) for m in direct_modules)
    while q:
        cur, depth = q.popleft()
        if depth >= 2:
            continue
        keys = [cur]
        if "::" in cur:
            keys.append(cur.split("::", 1)[0])
        for k in keys:
            for caller in rev.get(k, ()):
                if caller not in impacted:
                    impacted.add(caller)
                    q.append((caller, depth + 1))

    high_risk_hits = sorted(
        m for m in impacted if any(m == p or m.startswith(p + "::") for p in HIGH_RISK_PREFIXES)
    )
    touches_vision = any(f.startswith("rust/vision/") for f in files)
    touches_schema = any(f.endswith("schema.sql") or f.endswith("rust/src/store.rs") for f in files)
    touches_l2 = any(
        any(m == d or m.startswith(d + "::") for d in L2_DOMAINS) for m in impacted
    ) or any(f.startswith(("rust/tests/", "tests/", "tools/")) for f in files)

    if high_risk_hits or touches_schema or touches_vision:
        risk = "high"
        recommended_tier = "L3" if touches_schema else "L2"
        independent_review = True
    elif touches_l2:
        risk = "medium"
        recommended_tier = "L2"
        independent_review = False
    else:
        risk = "low"
        recommended_tier = "L1"
        independent_review = False

    return {
        "changed_files": files,
        "direct_rust_modules": sorted(direct_modules),
        "impacted_rust_modules_depth2": sorted(impacted),
        "high_risk_modules": high_risk_hits,
        "touches_vision": touches_vision,
        "touches_schema_or_store": touches_schema,
        "risk_level": risk,
        "recommended_tier": recommended_tier,
        "independent_agent_review_advised": independent_review,
        "archmap": detect_archmap(),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze change blast radius and recommend verification tier")
    parser.add_argument("--base", help="Git ref to diff against (default: working tree status)")
    parser.add_argument("--files", nargs="*", help="Explicit repo-relative files to analyze")
    parser.add_argument("--json", action="store_true", help="Output raw JSON")
    args = parser.parse_args()

    files = args.files if args.files is not None else git_changed_files(args.base)
    result = analyze(files)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"Changed files: {len(result['changed_files'])}")
        print(f"Direct Rust modules: {', '.join(result['direct_rust_modules']) or '(none)'}")
        print(f"Impacted modules (<=2 hops): {len(result['impacted_rust_modules_depth2'])}")
        print(f"High-risk hits: {', '.join(result['high_risk_modules']) or '(none)'}")
        print(f"Risk level: {result['risk_level']} | Recommended tier: {result['recommended_tier']}")
        print(f"Independent Agent review advised: {result['independent_agent_review_advised']}")
        print(f"ArchMap status: {result['archmap']['mode']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
