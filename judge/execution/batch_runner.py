"""Run one program against many inputs inside a single sandbox session.

Shipped next to ``runner.py`` by the Vercel Sandbox backend.  The judge pays
one ``run_command`` round trip per subtask instead of one per test case:

    python batch_runner.py <manifest.json>

The manifest holds the same fields as ``WYKOJ_RUN_SPEC`` plus ``inputs`` (a
list of input texts, sent in one upload).  Each case gets its own temp stdin
file and runs through ``runner._run_posix``; the results are printed as one
JSON array, in input order.  Exactly the same per-case limits apply (CPU,
address space, output size, wall clock).
"""

import base64
import gzip
import json
import os
import shutil
import sys
import tempfile
import time


def _mark(label: str, started: float) -> None:
    """Timing marker on stderr (ignored by the judge's progress parser)."""
    sys.stderr.write("T %s %.0fms\n" % (label, (time.perf_counter() - started) * 1000))
    sys.stderr.flush()


def main() -> int:
    if len(sys.argv) < 2:
        sys.stderr.write("usage: batch_runner.py <manifest.json>\n")
        return 2
    read_started = time.perf_counter()
    with open(sys.argv[1], "rb") as f:
        raw = f.read()
    if raw[:2] == b"\x1f\x8b":
        # The judge gzips the manifest: test inputs can be hundreds of MB.
        raw = gzip.decompress(raw)
    _mark("read", read_started)
    split_started = time.perf_counter()
    # A one-line JSON header followed by the inputs as raw UTF-8 bytes (or the
    # older form with an "inputs" list).
    header, _sep, body = raw.partition(b"\n")
    manifest = json.loads(header)
    sizes = manifest.pop("sizes", None)
    if sizes is None:
        inputs = manifest.pop("inputs", [])
    else:
        inputs = []
        pos = 0
        for size in sizes:
            inputs.append(body[pos:pos + size].decode("utf-8", "replace"))
            pos += size
    _mark("split", split_started)
    files = manifest.pop("files", {}) or {}
    max_output = int(manifest.get("max_output") or 32 * 1024 * 1024)
    cwd = manifest.get("cwd")

    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import runner  # the single-run helper, copied next to this file

    # Deferred sources (Python needs no compile step) and the working
    # directory they live in arrive with the manifest, not on their own.
    if cwd:
        os.makedirs(cwd, exist_ok=True)
    for path, text in files.items():
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)

    run_started = time.perf_counter()
    results = []
    tmpdir = tempfile.mkdtemp(prefix="wykoj-run-")
    out_path = os.path.join(tmpdir, "stdout")
    err_path = os.path.join(tmpdir, "stderr")
    stdin_path = os.path.join(tmpdir, "stdin")
    for text in inputs:
        try:
            with open(stdin_path, "w", encoding="utf-8") as f:
                f.write(text)
            spec = dict(manifest)
            spec["stdin_path"] = stdin_path
            if os.name == "posix":
                payload = runner._run_posix(spec, cwd, out_path, err_path, max_output)
            else:
                payload = runner._run_windows(spec, cwd, out_path, err_path, max_output)
        except Exception as exc:  # noqa: BLE001 - report as an internal error
            payload = {
                "status": "XX",
                "time": 0.0,
                "max_rss_kb": 0,
                "exit_code": -1,
                "stdout": "",
                "stderr": "",
                "truncated": False,
                "message": "batch runner error: %s: %s" % (type(exc).__name__, exc),
            }
        results.append(payload)
        # Per-case progress on stderr; the judge streams this while the batch
        # is still running, one 'P <done> <total>' line per finished case.
        sys.stderr.write("P %d %d\n" % (len(results), len(inputs)))
        sys.stderr.flush()
    shutil.rmtree(tmpdir, ignore_errors=True)
    _mark("run", run_started)

    dump_started = time.perf_counter()
    # Packed output: one JSON line of per-case metadata, then the raw
    # stdout/stderr bytes.  Base64 in a JSON array cost ~0.4 s per chunk.
    metas = []
    parts = []
    for payload in results:
        try:
            out = base64.b64decode(payload.get("stdout") or "")
            err = base64.b64decode(payload.get("stderr") or "")
        except Exception:
            out, err = b"", b""
        metas.append(
            {
                "status": payload.get("status") or "XX",
                "time": payload.get("time") or 0.0,
                "max_rss_kb": payload.get("max_rss_kb") or 0,
                "exit_code": payload.get("exit_code") or 0,
                "truncated": bool(payload.get("truncated")),
                "message": payload.get("message") or "",
                "out_len": len(out),
                "err_len": len(err),
            }
        )
        parts.append(out)
        parts.append(err)
    sys.stdout.buffer.write(
        json.dumps({"packed": 1, "results": metas}).encode("utf-8")
    )
    sys.stdout.buffer.write(b"\n")
    for part in parts:
        sys.stdout.buffer.write(part)
    sys.stdout.buffer.flush()
    _mark("dumps", dump_started)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
