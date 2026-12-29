#!/usr/bin/env python3
"""Build-time helper: pre-populate Zig's cache in the deployment bundle.

The first C++ compile with ``zig c++`` on a fresh machine builds its bundled
libc++ from source, which takes minutes (and much of the Windows one ran 80 s).
Running this script during the Vercel build moves that cost to build time: the
cache directory is shipped with the function and copied into /tmp by the judge
on first use, so cold instances compile in about a second.

The script never fails the build: if anything is missing it just prints a
message and exits 0.
"""

from __future__ import annotations

import glob
import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(REPO, "zig-cache-prewarm")


def find_zig():
    candidates = []
    try:
        spec = importlib.util.find_spec("ziglang")
        if spec is not None and spec.origin:
            candidates.append(os.path.join(os.path.dirname(spec.origin), "zig"))
    except Exception:
        pass
    candidates += glob.glob(
        os.path.join(REPO, ".venv", "lib", "python3.*", "site-packages", "ziglang", "zig")
    )
    candidates += glob.glob(
        os.path.join(REPO, ".venv", "Lib", "site-packages", "ziglang", "zig.exe")
    )
    candidates += glob.glob(
        os.path.join(REPO, "**", "site-packages", "ziglang", "zig"), recursive=True
    )
    candidates += glob.glob(
        os.path.join(REPO, "**", "site-packages", "ziglang", "zig.exe"), recursive=True
    )
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return shutil.which("zig")


def main() -> int:
    zig = find_zig()
    if not zig:
        print("prewarm_zig: zig binary not found; skipping")
        return 0

    sys.path.insert(0, REPO)
    try:
        from judge.execution.commands import BITS_STDCPP_SHIM
    except Exception as exc:  # pragma: no cover
        print(f"prewarm_zig: cannot import shim: {exc}")
        BITS_STDCPP_SHIM = ""

    shutil.rmtree(CACHE, ignore_errors=True)
    src_dir = os.path.join(CACHE, "src")
    include_dir = os.path.join(src_dir, "include")
    os.makedirs(os.path.join(include_dir, "bits"), exist_ok=True)
    src = os.path.join(src_dir, "warm.cpp")
    with open(src, "w", encoding="utf-8") as f:
        f.write(
            "#include <bits/stdc++.h>\n"
            "using namespace std;\n"
            "int main() { cout << 1 << '\\n'; return 0; }\n"
        )
    with open(os.path.join(include_dir, "bits", "stdc++.h"), "w", encoding="utf-8") as f:
        f.write(BITS_STDCPP_SHIM)

    tmp = tempfile.gettempdir()
    env = os.environ.copy()
    env.update(
        {
            "ZIG_GLOBAL_CACHE_DIR": CACHE,
            # Compile with both cache roots in the shipped directory: Zig
            # stores some of the libc++ build in the "local" cache, and the
            # runtime reuses the whole directory as its global cache.
            "ZIG_LOCAL_CACHE_DIR": CACHE,
            "HOME": tmp,
            "TMPDIR": tmp,
            "TMP": tmp,
            "TEMP": tmp,
        }
    )
    out = os.path.join(src_dir, "warm")
    cmd = [zig, "c++", "-O2", "-std=c++20", "-o", out, "-isystem", include_dir, src]
    print("prewarm_zig:", " ".join(cmd), flush=True)
    try:
        proc = subprocess.run(cmd, env=env, timeout=600)
    except Exception as exc:
        print(f"prewarm_zig: failed: {exc}")
        return 0
    if proc.returncode != 0:
        print("prewarm_zig: compilation failed; continuing without cache")
        return 0

    shutil.rmtree(src_dir, ignore_errors=True)
    total = 0
    for root, _, files in os.walk(CACHE):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    print(f"prewarm_zig: cache ready ({total / 1e6:.1f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
