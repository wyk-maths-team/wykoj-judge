"""Standalone helper that runs one program with resource limits.

Invoked by the judge backends as a subprocess::

    python runner.py

The spec arrives as JSON in the ``WYKOJ_RUN_SPEC`` environment variable::

    {"argv": ["/path/to/prog", "arg"], "cwd": "/path", "time_limit": 1.0,
     "memory_limit_mb": 256, "wall_limit": 5.0, "max_output": 33554432}

The program inherits the runner's stdin; its stdout/stderr are captured into
temporary files.  Exactly one JSON object is written to the runner's stdout:

    {"status": "OK", "time": 0.01, "max_rss_kb": 2048, "exit_code": 0,
     "stdout": "<base64>", "stderr": "<base64>", "truncated": false,
     "message": ""}

Status values: OK, RE (non-zero exit), SG (killed by signal), TO (time limit),
XX (runner failed).
"""

import base64
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time

MAX_STDERR = 64 * 1024


def _emit(payload):
    sys.stdout.write(json.dumps(payload))
    sys.stdout.flush()


def _read_limited(path, limit):
    try:
        with open(path, "rb") as f:
            data = f.read(limit + 1)
    except OSError:
        return b"", False
    if len(data) > limit:
        return data[:limit], True
    return data, False


def _payload(status, time_used, max_rss_kb, exit_code, out_path, err_path, max_output, message=""):
    out, out_truncated = _read_limited(out_path, max_output)
    err, err_truncated = _read_limited(err_path, MAX_STDERR)
    return {
        "status": status,
        "time": float(time_used),
        "max_rss_kb": int(max_rss_kb),
        "exit_code": int(exit_code),
        "stdout": base64.b64encode(out).decode("ascii"),
        "stderr": base64.b64encode(err).decode("ascii"),
        "truncated": bool(out_truncated or err_truncated),
        "message": message,
    }


def _minimal_env(cwd):
    return {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": cwd or "/tmp",
        "TMPDIR": cwd or "/tmp",
        "TMP": cwd or "/tmp",
        "TEMP": cwd or "/tmp",
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
    }


def _drop_privileges(spec):
    """Become the unprivileged sandbox user before running untrusted code.

    Only the ``direct`` backend asks for this (``drop_privileges`` in the
    spec, set when the judge runs as root).  Running under a different uid is
    what makes /proc/<judge>/environ (SECRET_KEY, GITHUB_TOKEN) and the
    root-owned expected-output cache unreadable from the submission.
    """
    if not spec.get("drop_privileges"):
        return
    uid = spec.get("sandbox_uid")
    gid = spec.get("sandbox_gid")
    if uid is None or gid is None:
        return
    try:
        os.setgroups([])
        os.setgid(int(gid))
        os.setuid(int(uid))
    except OSError as exc:
        raise RuntimeError("could not drop privileges to uid %s: %s" % (uid, exc))
    if os.getuid() == 0 or os.geteuid() == 0:
        raise RuntimeError("privilege drop did not take effect")


def _read_file_bytes(path):
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def _vmhwm_kb(pid):
    """Peak RSS of a process (kB) from /proc/<pid>/status, 0 if unavailable."""
    try:
        with open("/proc/%d/status" % pid) as f:
            for line in f:
                if line.startswith("VmHWM:"):
                    return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _run_posix(spec, cwd, out_path, err_path, max_output):
    import resource

    argv = spec["argv"]
    time_limit = spec.get("time_limit")
    memory_limit_mb = spec.get("memory_limit_mb")
    wall_limit = spec.get("wall_limit")

    out_fd = os.open(out_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    err_fd = os.open(err_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)

    start = time.monotonic()
    pid = os.fork()
    if pid == 0:  # child
        try:
            os.setsid()
            os.dup2(out_fd, 1)
            os.dup2(err_fd, 2)
            if cwd:
                os.chdir(cwd)
            # Close every other descriptor inherited from the server process.
            try:
                end = min(int(os.sysconf("SC_OPEN_MAX")), 65536)
            except Exception:
                end = 1024
            os.closerange(3, end)

            # The Vercel Sandbox backend cannot stream stdin reliably (the
            # SDK's stdin write races the process); it writes the input to a
            # file inside the sandbox and names it in the spec.
            stdin_path = spec.get("stdin_path")
            if stdin_path:
                try:
                    fd = os.open(stdin_path, os.O_RDONLY)
                    os.dup2(fd, 0)
                    if fd > 2:
                        os.close(fd)
                except OSError:
                    pass

            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
            fsize = int(max_output) + 1024 * 1024
            resource.setrlimit(resource.RLIMIT_FSIZE, (fsize, fsize))
            if memory_limit_mb:
                nbytes = max(1, int(memory_limit_mb)) * 1024 * 1024
                resource.setrlimit(resource.RLIMIT_AS, (nbytes, nbytes))
            if time_limit:
                soft = max(1, int(math.ceil(float(time_limit))))
                resource.setrlimit(resource.RLIMIT_CPU, (soft, soft + 1))
            try:
                resource.setrlimit(resource.RLIMIT_NOFILE, (512, 512))
            except (ValueError, OSError):
                pass
            if spec.get("drop_privileges"):
                # The sandbox user is shared by every submission on the host,
                # so a fork bomb would still hurt: cap its process count.
                nproc = getattr(resource, "RLIMIT_NPROC", None)
                if nproc is not None:
                    try:
                        resource.setrlimit(nproc, (256, 256))
                    except (ValueError, OSError):
                        pass
            _drop_privileges(spec)

            os.execve(argv[0], argv, _minimal_env(cwd))
        except BaseException as exc:  # pragma: no cover - exercised on Linux only
            try:
                os.write(2, ("runner: failed to execute %r: %s\n" % (argv[0], exc)).encode("utf-8", "replace"))
            except Exception:
                pass
        os._exit(127)

    os.close(out_fd)
    os.close(err_fd)

    wall_hit = False
    status = None
    usage = None
    own_cmdline = _read_file_bytes("/proc/%d/cmdline" % os.getpid())
    peak_rss_kb = 0
    exec_seen = False
    while True:
        try:
            wpid, st, ru = os.wait4(pid, os.WNOHANG)
        except ChildProcessError:
            wpid, st, ru = pid, 0, None
            status, usage = st, ru
            break
        if wpid == pid:
            status, usage = st, ru
            break
        # Sample the child's own high-water RSS once it has exec'd the
        # submission.  wait4's ru_maxrss also includes the forked python
        # runner's copy-on-write baseline (the sandbox batch runner holds the
        # whole manifest in memory), so it can be wildly inflated.
        if not exec_seen and own_cmdline:
            child_cmdline = _read_file_bytes("/proc/%d/cmdline" % pid)
            if child_cmdline and child_cmdline != own_cmdline:
                exec_seen = True
        if exec_seen:
            kb = _vmhwm_kb(pid)
            if kb > peak_rss_kb:
                peak_rss_kb = kb
        if wall_limit and time.monotonic() - start > float(wall_limit):
            wall_hit = True
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                _, status, usage = os.wait4(pid, 0)
            except ChildProcessError:
                status, usage = 0, None
            break
        time.sleep(0 if time.monotonic() - start < 0.02 else 0.002)

    # Reap any descendants left in the program's process group.
    try:
        os.killpg(pid, signal.SIGKILL)
    except OSError:
        pass

    elapsed = time.monotonic() - start
    signaled = status is not None and os.WIFSIGNALED(status)
    signum = os.WTERMSIG(status) if signaled else 0
    if signaled:
        exit_code = -signum
    elif status is not None and os.WIFEXITED(status):
        exit_code = os.WEXITSTATUS(status)
    else:
        exit_code = 1

    if usage is not None:
        cpu = float(usage.ru_utime) + float(usage.ru_stime)
        max_rss_kb = int(usage.ru_maxrss)
        if peak_rss_kb:
            max_rss_kb = peak_rss_kb
        if sys.platform == "darwin":
            max_rss_kb = max_rss_kb // 1024  # macOS reports bytes
    else:
        cpu = elapsed
        max_rss_kb = 0

    if wall_hit:
        verdict = "TO"
    elif time_limit and cpu > float(time_limit) + 0.0005:
        verdict = "TO"
    elif signaled and signum == signal.SIGXCPU and time_limit:
        verdict = "TO"
    elif signaled:
        verdict = "SG"
    elif exit_code != 0:
        verdict = "RE"
    else:
        verdict = "OK"

    message = ""
    if wall_hit:
        message = "wall clock limit exceeded"
    elif signaled:
        message = "killed by signal %s" % signum
    elif exit_code != 0:
        message = "exit code %s" % exit_code

    return _payload(verdict, cpu, max_rss_kb, exit_code, out_path, err_path, max_output, message)


def _kill_tree(proc):
    if os.name == "nt":
        taskkill = shutil.which("taskkill")
        if taskkill:
            try:
                subprocess.run(
                    [taskkill, "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    timeout=15,
                )
                return
            except Exception:
                pass
    try:
        proc.kill()
    except Exception:
        pass


def _windows_env():
    keep = {}
    for key, value in os.environ.items():
        if key.upper() in (
            "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "OS",
            "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "USERPROFILE",
            "LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)", "PATH",
        ):
            keep[key] = value
    return keep


def _run_windows(spec, cwd, out_path, err_path, max_output):
    argv = spec["argv"]
    time_limit = spec.get("time_limit")
    wall_limit = spec.get("wall_limit", 30.0)

    start = time.monotonic()
    stdin_file = None
    if spec.get("stdin_path"):
        try:
            stdin_file = open(spec["stdin_path"], "rb")
        except OSError:
            stdin_file = None
    with open(out_path, "wb") as out_f, open(err_path, "wb") as err_f:
        proc = subprocess.Popen(
            argv,
            cwd=cwd,
            env=_windows_env(),
            stdin=stdin_file,
            stdout=out_f,
            stderr=err_f,
        )
        wall_hit = False
        try:
            proc.wait(timeout=float(wall_limit) if wall_limit else None)
        except subprocess.TimeoutExpired:
            wall_hit = True
            _kill_tree(proc)
            try:
                proc.wait(timeout=15)
            except subprocess.TimeoutExpired:
                pass
    elapsed = time.monotonic() - start
    exit_code = proc.returncode if proc.returncode is not None else -1

    if wall_hit:
        verdict = "TO"
    elif time_limit and elapsed > float(time_limit) + 0.05:
        # Wall clock is used as a CPU-time proxy on Windows.
        verdict = "TO"
    elif exit_code != 0:
        verdict = "RE"
    else:
        verdict = "OK"

    message = ""
    if wall_hit:
        message = "wall clock limit exceeded"
    elif exit_code != 0:
        message = "exit code %s" % exit_code

    return _payload(verdict, elapsed, 0, exit_code, out_path, err_path, max_output, message)


def main():
    raw = os.environ.get("WYKOJ_RUN_SPEC")
    if not raw:
        _emit({"status": "XX", "message": "missing WYKOJ_RUN_SPEC", "time": 0.0,
               "max_rss_kb": 0, "exit_code": -1, "stdout": "", "stderr": "",
               "truncated": False})
        return
    spec = json.loads(raw)
    cwd = spec.get("cwd") or os.getcwd()
    max_output = int(spec.get("max_output") or 32 * 1024 * 1024)

    tmpdir = tempfile.mkdtemp(prefix="wykoj-run-")
    out_path = os.path.join(tmpdir, "stdout")
    err_path = os.path.join(tmpdir, "stderr")
    try:
        if os.name == "posix":
            payload = _run_posix(spec, cwd, out_path, err_path, max_output)
        else:
            payload = _run_windows(spec, cwd, out_path, err_path, max_output)
    except Exception as exc:  # pragma: no cover
        payload = {
            "status": "XX", "time": 0.0, "max_rss_kb": 0, "exit_code": -1,
            "stdout": "", "stderr": "", "truncated": False,
            "message": "runner error: %s: %s" % (type(exc).__name__, exc),
        }
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
    _emit(payload)


if __name__ == "__main__":
    main()
