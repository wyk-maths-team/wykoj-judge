"""Compiler discovery and command lines shared by the backends."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from typing import List, Optional, Sequence

# Minimal stand-in for GCC's <bits/stdc++.h>.  Zig (and any clang toolchain
# without libstdc++ headers) can then compile competitive-programming style
# code that includes the well-known aggregate header.
BITS_STDCPP_SHIM = """\
// Provided by wykoj-judge: fallback for <bits/stdc++.h> on toolchains that do
// not ship GCC's aggregate header (for example Zig's bundled libc++).
#pragma once
#include <algorithm>
#include <array>
#include <atomic>
#include <bitset>
#include <cassert>
#include <cctype>
#include <cerrno>
#include <cfenv>
#include <cfloat>
#include <chrono>
#include <cinttypes>
#include <climits>
#include <clocale>
#include <cmath>
#include <complex>
#include <condition_variable>
#include <csetjmp>
#include <csignal>
#include <cstdarg>
#include <cstddef>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <deque>
#include <exception>
#include <forward_list>
#include <fstream>
#include <functional>
#include <future>
#include <initializer_list>
#include <iomanip>
#include <ios>
#include <iosfwd>
#include <iostream>
#include <istream>
#include <iterator>
#include <limits>
#include <list>
#include <locale>
#include <map>
#include <memory>
#include <mutex>
#include <new>
#include <numeric>
#include <optional>
#include <queue>
#include <random>
#include <ratio>
#include <regex>
#include <set>
#include <shared_mutex>
#include <sstream>
#include <stack>
#include <stdexcept>
#include <streambuf>
#include <string>
#include <string_view>
#include <system_error>
#include <thread>
#include <tuple>
#include <type_traits>
#include <typeindex>
#include <typeinfo>
#include <unordered_map>
#include <unordered_set>
#include <utility>
#include <valarray>
#include <variant>
#include <vector>
"""


def has_ziglang() -> bool:
    return importlib.util.find_spec("ziglang") is not None


def zig_compiler(language: str) -> Optional[List[str]]:
    """Command prefix for Zig's C/C++ driver (``zig cc`` / ``zig c++``).

    The pip ``ziglang`` wheel bundles the compiler as a native executable, so
    invoke that binary directly.  ``python -m ziglang`` is unreliable in
    serverless runtimes: Vercel installs dependencies into a cold-start venv
    while ``sys.executable`` stays the system interpreter
    (``/var/lang/bin/python``), which has no ``ziglang`` module on its path.
    """
    driver = {"cpp": "c++", "c": "cc"}.get(language)
    if driver is None:
        return None
    spec = importlib.util.find_spec("ziglang")
    if spec is None or not spec.origin:
        return None
    package_dir = os.path.dirname(spec.origin)
    executable = os.path.join(package_dir, "zig.exe" if os.name == "nt" else "zig")
    if os.path.isfile(executable):
        return [executable, driver]
    # Fallback for layouts without the bundled binary.
    return [sys.executable, "-m", "ziglang", driver]


def is_zig(argv: Sequence[str]) -> bool:
    for part in argv:
        base = os.path.basename(part).lower()
        if base in ("zig", "zig.exe", "ziglang", "ziglang.exe", "python-zig", "python-zig.exe"):
            return True
        if "ziglang" in part.replace("\\", "/").lower():
            return True
    return False


def _resolve(name: Optional[str]) -> Optional[str]:
    if not name:
        return None
    found = shutil.which(name)
    if found:
        return found
    if os.path.isfile(name) and os.access(name, os.X_OK):
        return os.path.abspath(name)
    return None


def find_compiler(
    language: str,
    cc: Optional[str] = None,
    cxx: Optional[str] = None,
    ocamlopt: Optional[str] = None,
) -> Optional[List[str]]:
    """Return the compiler command prefix for `language`, or None."""
    if language == "cpp":
        for candidate in (cxx, "g++", "clang++", "c++"):
            path = _resolve(candidate)
            if path:
                return [path]
        if has_ziglang():
            return zig_compiler("cpp")
        return None
    if language == "c":
        for candidate in (cc, "gcc", "clang", "cc"):
            path = _resolve(candidate)
            if path:
                return [path]
        if has_ziglang():
            return zig_compiler("c")
        return None
    if language == "ocaml":
        for candidate in (ocamlopt, "ocamlopt"):
            path = _resolve(candidate)
            if path:
                return [path]
        return None
    return None


def compile_argv(
    language: str,
    compiler: Sequence[str],
    sources: Sequence[str],
    executable: str,
    cpp_shim_dir: Optional[str] = None,
) -> List[str]:
    """Build a compiler command line.

    `compiler` is the prefix returned by `find_compiler`; `sources` and
    `executable` must be paths valid in the environment the compiler runs in
    (host for the direct backend, sandbox paths for the remote backends).
    """
    argv = list(compiler)
    if language == "cpp":
        argv += ["-O2", "-std=c++20", "-o", executable]
        if cpp_shim_dir:
            argv += ["-isystem", cpp_shim_dir]
        argv += list(sources)
    elif language == "c":
        argv += ["-O2", "-o", executable, *sources, "-lm"]
    elif language == "ocaml":
        argv += ["-S", "-o", executable, *sources]
    else:
        raise ValueError(f"language {language!r} is not compiled")
    return argv


def write_cpp_shim(directory: str) -> str:
    """Create <dir>/bits/stdc++.h and return <dir>."""
    bits = os.path.join(directory, "bits")
    os.makedirs(bits, exist_ok=True)
    with open(os.path.join(bits, "stdc++.h"), "w", encoding="utf-8", newline="\n") as f:
        f.write(BITS_STDCPP_SHIM)
    return directory
