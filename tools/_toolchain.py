"""Shared Rust toolchain & environment discovery helper for tools/*.py.

Prefers standard PATH (GitHub Actions CI and developer workstations with rustup in PATH).
For air-gapped or isolated local builds where cargo/SDKs are not on PATH, callers may set
optional environment variables:
  - AA_RUST_TOOLCHAIN_ROOT : directory containing cargo/bin, rustup, llvm, msvc-libs, link.exe
  - AA_CARGO_CACHE_DIR     : offline cargo registry cache directory
  - AA_VISION_DEPS_ROOT    : native-ocr Windows C/C++ SDK root (turbojpeg/opencv/freetype/zlib-ng)
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
RUST_MANIFEST = REPO_ROOT / "rust" / "Cargo.toml"


def _env_dir(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    p = Path(raw)
    return p if p.is_dir() else None


def build_rust_env(*, native_ocr: bool = False, dep_root: Path | None = None) -> tuple[dict[str, str], bool]:
    """Return (env_dict, use_offline_flag)."""
    env = dict(os.environ)
    offline = False

    toolchain_root = _env_dir("AA_RUST_TOOLCHAIN_ROOT")
    cargo_cache = _env_dir("AA_CARGO_CACHE_DIR")
    vision_deps = dep_root or _env_dir("AA_VISION_DEPS_ROOT")

    if not shutil.which("cargo", path=env.get("PATH")) and toolchain_root is not None:
        if (toolchain_root / "cargo" / "bin" / "cargo.exe").is_file():
            b = toolchain_root
            llvm_candidates = sorted((b / "llvm").glob("clang+llvm-*/bin")) if (b / "llvm").is_dir() else []
            llvm = llvm_candidates[-1] if llvm_candidates else (b / "llvm" / "bin")
            env["RUSTUP_HOME"] = str(b / "rustup")
            env["CARGO_HOME"] = str(cargo_cache if cargo_cache else (b / "cargo"))
            extra_paths = [str(b / "cargo" / "bin")]
            if llvm.is_dir():
                extra_paths.insert(0, str(llvm))
            env["PATH"] = ";".join(extra_paths) + ";" + env.get("PATH", "")
            if (b / "msvc-libs").is_dir():
                env["LIB"] = ";".join(
                    [
                        str(b / "msvc-libs" / "crt" / "lib" / "x86_64"),
                        str(b / "msvc-libs" / "sdk" / "lib" / "ucrt" / "x86_64"),
                        str(b / "msvc-libs" / "sdk" / "lib" / "um" / "x86_64"),
                    ]
                )
                env["INCLUDE"] = ";".join(
                    [
                        str(b / "msvc-libs" / "crt" / "include"),
                        str(b / "msvc-libs" / "sdk" / "include" / "ucrt"),
                        str(b / "msvc-libs" / "sdk" / "include" / "shared"),
                        str(b / "msvc-libs" / "sdk" / "include" / "um"),
                        str(b / "msvc-libs" / "sdk" / "include" / "winrt"),
                    ]
                )
            if (b / "link.exe").is_file():
                env["CARGO_TARGET_X86_64_PC_WINDOWS_MSVC_LINKER"] = str(b / "link.exe")
            if (llvm / "clang-cl.exe").is_file():
                env["CC_x86_64_pc_windows_msvc"] = str(llvm / "clang-cl.exe")
                env["CXX_x86_64_pc_windows_msvc"] = str(llvm / "clang-cl.exe")
            if (llvm / "llvm-lib.exe").is_file():
                env["AR_x86_64_pc_windows_msvc"] = str(llvm / "llvm-lib.exe")
            offline = cargo_cache is not None

    if "CARGO_TARGET_DIR" not in env:
        env["CARGO_TARGET_DIR"] = str(Path(tempfile.gettempdir()) / "answer-autopilot-msvc-target")

    if native_ocr and vision_deps is not None:
        v = vision_deps
        env["TURBOJPEG_INCLUDE_DIR"] = str(v / "jpeg-turbo-vc" / "include")
        env["TURBOJPEG_LIB_DIR"] = str(v / "jpeg-turbo-vc" / "lib-static")
        env["TURBOJPEG_STATIC"] = "1"
        env["TURBOJPEG_SOURCE"] = "explicit"
        env["OPENCV_BUILD"] = str(v / "opencv-sdk" / "opencv" / "build")
        env["XSS_INCLUDE"] = str(v / "x86-simd-sort" / "src")
        env["FREETYPE_SOURCE"] = str(v / "freetype-VER-2-14-3")
        env["ZLIB_NG_BUILD"] = str(v / "zlib-ng-build")
        env["CXXFLAGS"] = (env.get("CXXFLAGS", "") + " /EHsc").strip()
        env["PATH"] = f"{v / 'opencv-sdk' / 'opencv' / 'build' / 'x64' / 'vc16' / 'bin'};" + env.get("PATH", "")

    if env.get("CI"):
        offline = False
    return env, offline


def git_info() -> dict[str, object]:
    def run(*args: str) -> tuple[int, str]:
        res = subprocess.run(
            ["git", *args],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        return res.returncode, res.stdout.rstrip("\r\n")

    version_file = REPO_ROOT / "VERSION"
    version = version_file.read_text(encoding="utf-8").strip() if version_file.is_file() else "unknown"
    rc_sha, sha_out = run("rev-parse", "--short=12", "HEAD")
    sha = sha_out.strip() if rc_sha == 0 and sha_out.strip() else "unknown"
    rc_br, br_out = run("rev-parse", "--abbrev-ref", "HEAD")
    branch = br_out.strip() if rc_br == 0 and br_out.strip() else "unknown"

    # Independently inspect staged, unstaged, and all untracked files (fail-closed if git fails).
    rc_st, st_out = run("status", "--porcelain=v1", "--untracked-files=all")
    staged: list[str] = []
    unstaged: list[str] = []
    untracked: list[str] = []
    if rc_st != 0:
        dirty = True
    else:
        for line in st_out.splitlines():
            if len(line) < 3:
                continue
            x, y, path = line[0], line[1], line[3:]
            if x == "?" and y == "?":
                untracked.append(path)
            else:
                if x != " ":
                    staged.append(path)
                if y != " ":
                    unstaged.append(path)
        dirty = bool(staged or unstaged or untracked)

    display_version = f"{version}+{sha}-dirty" if dirty else f"{version}+{sha}"
    return {
        "version": version,
        "display_version": display_version,
        "git_sha": sha,
        "git_branch": branch,
        "git_dirty": dirty,
        "dirty_details": {
            "staged": staged,
            "unstaged": unstaged,
            "untracked": untracked,
        },
    }


def resolve_exe(name: str, env: dict[str, str]) -> str:
    return shutil.which(name, path=env.get("PATH")) or name


def tool_version(cmd: list[str], env: dict[str, str]) -> str:
    try:
        resolved = [resolve_exe(cmd[0], env), *cmd[1:]]
        res = subprocess.run(resolved, env=env, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=15)
        if res.returncode == 0:
            return res.stdout.strip().splitlines()[0] if res.stdout.strip() else "ok"
    except (OSError, subprocess.SubprocessError):
        pass
    return "unavailable"


PRIVACY_FORBIDDEN_EXTS = (".db", ".sqlite", ".sqlite3", ".key", ".pem", ".p12", ".pfx", ".log", ".jpg", ".jpeg")
PRIVACY_SKIP_TEXT_EXTS = (".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".exe", ".dll", ".onnx", ".pdf", ".zip", ".lock", ".ico", ".woff", ".woff2", ".ttf", ".db", ".sqlite", ".sqlite3")
PRIVACY_ALLOWED_PNG_PREFIXES = ("helpdesk/autopilot/ui/", "rust/resources/", "_internal/helpdesk/autopilot/ui/")
PRIVACY_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("cn_mobile_number", re.compile(r"(?<![0-9A-Fa-f])1[3-9]\d{9}(?![0-9A-Fa-f])")),
    ("api_key", re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b")),
    ("private_key", re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY")),
    ("personal_host_path", re.compile(r"[A-Za-z]:[/\\](?:ProgramData|CodexTaskTemp|Users[/\\][A-Za-z0-9_.-]+)", re.I)),
)
SYNTHETIC_TEST_PHONES = {"138" + "00138000"}


def privacy_scan(root: Path, *, check_git_files: bool = False) -> dict[str, Any]:
    """Reusable commit/CI/release privacy & secret gate.

    Reuses external `gitleaks` when available on PATH, and always enforces deterministic
    built-in checks without ever printing matched secret/PII values.
    """
    findings: list[dict[str, Any]] = []
    scanned = 0

    gitleaks_exe = shutil.which("gitleaks")
    external_scanner = None
    if gitleaks_exe:
        external_scanner = "gitleaks"
        res = subprocess.run(
            [gitleaks_exe, "detect", "--no-git", "--source", str(root), "--exit-code", "1", "--redact"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=60,
        )
        if res.returncode != 0:
            findings.append({"kind": "gitleaks_finding", "file": str(root.name), "line": 0})

    candidates: list[tuple[str, Path]] = []
    if check_git_files:
        out = subprocess.run(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        if out.returncode == 0:
            for rel in out.stdout.splitlines():
                rel = rel.strip()
                if rel:
                    p = root / rel
                    if p.is_file():
                        candidates.append((rel.replace("\\", "/"), p))
    else:
        skip_dirs = {".git", "target", "node_modules", "__pycache__", "test-results"}
        for p in sorted(root.rglob("*")):
            if any(part in skip_dirs for part in p.parts) or not p.is_file():
                continue
            candidates.append((p.relative_to(root).as_posix(), p))

    # Optional private local blocklist outside Git (never committed to repo).
    extra_literals: list[str] = []
    bl_env = os.environ.get("AA_PRIVACY_BLOCKLIST_FILE", "").strip()
    if bl_env and Path(bl_env).is_file():
        for line in Path(bl_env).read_text(encoding="utf-8", errors="ignore").splitlines():
            tok = line.strip()
            if tok and not tok.startswith("#"):
                extra_literals.append(tok)

    for rel, path in candidates:
        scanned += 1
        low = rel.lower()
        if low.endswith(PRIVACY_FORBIDDEN_EXTS):
            findings.append({"kind": "forbidden_private_file", "file": rel, "line": 0})
            continue
        if check_git_files and low.endswith(".png") and not any(low.startswith(pref) for pref in PRIVACY_ALLOWED_PNG_PREFIXES):
            findings.append({"kind": "unapproved_png_in_repo", "file": rel, "line": 0})
            continue
        if low.endswith(PRIVACY_SKIP_TEXT_EXTS):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        is_test_file = rel.startswith(("tests/", "rust/tests/"))
        for kind, rx in PRIVACY_RULES:
            for m in rx.finditer(text):
                if kind == "cn_mobile_number" and is_test_file and m.group(0) in SYNTHETIC_TEST_PHONES:
                    continue
                line_no = text.count("\n", 0, m.start()) + 1
                findings.append({"kind": kind, "file": rel, "line": line_no})
        for idx, tok in enumerate(extra_literals):
            pos = text.find(tok)
            if pos != -1:
                line_no = text.count("\n", 0, pos) + 1
                findings.append({"kind": f"local_blocklist_rule_{idx + 1}", "file": rel, "line": line_no})

    return {
        "passed": len(findings) == 0,
        "scanned_files": scanned,
        "external_scanner": external_scanner,
        "finding_count": len(findings),
        "findings": findings[:50],
    }
