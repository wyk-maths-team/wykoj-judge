# WYKOJ-JUDGE

WYKOJ judging backend. Written in Python (FastAPI).

The judge receives submissions from the [wykoj](../wykoj) frontend over HTTP,
compiles and runs them in a sandbox, and reports the verdict back to the
frontend. It supports:

* **batch** tasks (exact output comparison),
* **batch graders** (custom `AC` / `PS X` / `WA` verdicts),
* **interactive** tasks (grader linked with the C++ submission),
* **subtask dependencies** (failing one subtask skips the subtasks depending on it),
* languages: C, C++, Python, OCaml (subject to available compilers).

## How it fits together

```
browser ──POST──> wykoj frontend ──POST /judge──> wykoj-judge (this repo)
                         ^                             │
                         └──── POST /submission/<id>/report ──┘
```

Wire contract (unchanged from the original implementation):

| Method & path | Auth | Purpose |
| --- | --- | --- |
| `GET /ping` | none | frontend health check; `{"success": true}` |
| `POST /judge` | `X-Auth-Token: <SECRET_KEY>` | judge one submission |
| `POST /pull_test_cases` | `X-Auth-Token: <SECRET_KEY>` | refresh test cases |
| `POST /submission/<id>/report` (on the **frontend**) | `X-Auth-Token: <SECRET_KEY>` | result callback |

The request body of `/judge` is the same JSON the frontend has always sent
(`task_info`, `task_type`, `submission`); verdicts use the same strings (`ac`,
`wa`, `tle`, `re`, `ce`, `se`, `ps`, `sk`, `sv`).

## Deploying on Vercel (serverless)

`app.py` exports the FastAPI application, so the repository can be imported
into Vercel as-is. Vercel detects FastAPI from `requirements.txt`, uses Python
3.12 (`.python-version`), and runs the app as one function (see `vercel.json`;
`maxDuration` is 300 s, the Hobby limit).

1. Import this repository in Vercel (Framework Preset **FastAPI**, root
   directory = repo root), or run `vercel` from the repository.
2. Add environment variables (Production + Preview):
   * `SECRET_KEY` — same value as the frontend's `SECRET_KEY` (`config.json` / env).
   * `FRONTEND_URL` — public origin of the wykoj frontend, e.g.
     `https://your-wykoj.vercel.app` (no trailing slash). The judge POSTs
     results to `<FRONTEND_URL>/submission/<id>/report`.
   * `TEST_CASES_GITHUB` — `https://github.com/<owner>/<test-cases-repo>`.
     Tarball download through the GitHub API; no `git` needed.
   * `GITHUB_TOKEN` — fine-grained token with read access (only needed for
     private test-cases repos).
   * optional: `TEST_CASES_REF`, `TEST_CASES_REFRESH_SECONDS`,
     `JUDGE_BACKEND`, `VERCEL_SANDBOX_SNAPSHOT_ID` / `VERCEL_SANDBOX_IMAGE`,
     `JUDGE_MAX_SECONDS`. See `.env.example` for all variables.
3. Point the frontend's `JUDGE_HOST` at the deployment URL
   (`https://<project>.vercel.app`, no trailing slash) and make sure both sides
   share the same `SECRET_KEY`.
4. Deploy. `GET /ping` should return `{"success": true}`; submitting a
   solution in the frontend should produce a verdict.

In Vercel's environment the judge runs in **inline mode**: `/judge` judges the
submission inside that request and reports the result to the frontend before
responding (background work after a response is not reliable on serverless).
The judging budget (`JUDGE_MAX_SECONDS`, default 210 s) is checked between test
cases so a verdict is still reported before the 300 s function limit.

### Test cases on Vercel

Git submodules are not checked out in Vercel deployments and the filesystem is
read-only, so the judge fetches test cases at runtime:

* Each task is listed through the GitHub contents API
  (`TEST_CASES_GITHUB`, optional `TEST_CASES_REF`; `GITHUB_TOKEN` for private
  repositories). Only the files needed for judging are downloaded, lazily, and
  cached under `<work dir>/test_cases_cache/<owner>__<repo>/<task_id>/`.
  The repository may be huge (the WYKOJ one is ~4 GB); the whole repo is never
  downloaded.
* A cached listing is refreshed when it is older than
  `TEST_CASES_REFRESH_SECONDS` (default 300 s). Files are re-downloaded when
  their git blob SHA changes.
* `POST /pull_test_cases` invalidates the cached listings (the frontend calls
  it from its GitHub push webhook). Nothing is downloaded until needed.
* A populated local `test_cases/` directory (or `TEST_CASES_DIR`) always wins,
  per task, which is the normal setup for native/Docker deployments.

> The frontend reads the same test-cases repository for `config.json`, sample
> cases and the submission page. If the frontend is also hosted on a
> serverless platform, make sure it can see the test cases too (for example
> by vendoring the `test_cases/` directory into its deployment).

### Execution backends

| `JUDGE_BACKEND` | Where | Isolation | Compilers |
| --- | --- | --- | --- |
| `isolate` | native Linux / Docker (auto-detected) | cgroups + namespaces | gcc, g++, ocamlopt installed in the image |
| `direct` | any (auto fallback, e.g. Vercel) | none — child processes with rlimits | `gcc/g++/clang/ocamlopt` if present; C/C++ fall back to the bundled `ziglang` |
| `vercel-sandbox` | Vercel (needs SDK credentials, automatic in the Vercel Python runtime) | separate microVM per submission | whatever the configured image/snapshot ships |

`auto` picks `isolate` when it is usable, `vercel-sandbox` on Vercel when
`VERCEL_SANDBOX_IMAGE` or `VERCEL_SANDBOX_SNAPSHOT_ID` is set. Otherwise it
would fall back to `direct`, which a deployed (Vercel) instance now refuses
(judging reports `se`) unless the operator explicitly sets
`JUDGE_ALLOW_UNSAFE_DIRECT=1` — see the security note below.

**Security note.** The `direct` backend runs submissions as ordinary child
processes of the judge. CPU/memory/output limits are enforced and the child
gets a minimal environment, but it shares the filesystem and network namespace
with the judge. On a deployed instance it is refused, because a submission
could otherwise read the judge's own environment (`/proc/<judge>/environ`, i.e.
`SECRET_KEY`, `GITHUB_TOKEN`) and the cached expected outputs. Set
`JUDGE_ALLOW_UNSAFE_DIRECT=1` only to keep `direct` deliberately (trusted
users / demos).

Two best-effort mitigations protect hosts that do run `direct`: the API
process is marked non-dumpable (`prctl(PR_SET_DUMPABLE, 0)`) so a same-uid
child cannot open `/proc/<judge>/environ`, and when the judge runs as root
both compilation and execution drop privileges to `nobody`
(`WYKOJ_JUDGE_SANDBOX_USER` overrides the account), with the test-case cache
kept at mode 0700. Neither is a sandbox: for a public online judge use
`isolate` (self-hosted) or `vercel-sandbox`.

#### Making compiled languages work on Vercel

* **C/C++** work out of the box via `ziglang` (shipped as a pip dependency;
  `zig c++` provides Clang + libc++; a fallback `bits/stdc++.h` is provided).
  The first compile per function instance builds Zig's libc++ cache in
  `/tmp/wykoj-judge/zig-cache` and can take a minute or more — later compiles
  on the same warm instance take about a second. Give the first request time
  (`JUDGE_COMPILE_TIMEOUT` defaults to 180 s), or use Vercel Sandbox for fast
  compiles:
* **Vercel Sandbox**: create a snapshot whose image contains the compilers
  you need and set `VERCEL_SANDBOX_SNAPSHOT_ID` (and `JUDGE_BACKEND=vercel-sandbox`,
  or leave `auto`), e.g. with the Sandbox Python SDK:

  ```python
  # one-off: build a snapshot with gcc/g++/ocaml
  from vercel import sandbox
  box = await sandbox.create_sandbox()
  await box.run_command("dnf", ["install", "-y", "gcc", "gcc-c++", "ocaml"], check=True)
  snapshot = await box.snapshot(expiration=0)
  print(snapshot.id)
  ```

  Each submission then runs in its own microVM; the judge only ships test
  **inputs** into the sandbox, never the expected outputs.
* **OCaml** needs `ocamlopt` on the machine (native isolate/Docker) or a
  Vercel Sandbox image/snapshot that ships it. On a plain Vercel deployment
  OCaml submissions report `se` (no compiler) until one of those is set up.

> Note: Vercel Functions have no `apt`/`dnf` at runtime and no durable disk.
> Limits: 300 s max duration on Hobby, 500 MB uncompressed Python bundle,
  writable space only under `/tmp`. `ziglang` alone is ~310 MB uncompressed;
  if the build reports the function exceeds the bundle limit, either enable
  Large Functions (`VERCEL_SUPPORT_LARGE_FUNCTIONS=1`) or remove `ziglang`
  from `requirements.txt` and use `JUDGE_BACKEND=vercel-sandbox` with a
  compiler-equipped image instead.

## Environment variables

See [`.env.example`](.env.example) for the full annotated list. The most
important ones:

| Variable | Default | Meaning |
| --- | --- | --- |
| `SECRET_KEY` | — (required) | shared secret with the frontend (`X-Auth-Token`) |
| `FRONTEND_URL` | `http://wykoj:3000` | frontend origin for the report callback |
| `TEST_CASES_GITHUB` | — | GitHub repo used when no local test cases exist |
| `TEST_CASES_DIR` | `./test_cases` | local test case directory |
| `GITHUB_TOKEN` | — | token for private test cases |
| `TEST_CASES_REF` | default branch | branch/tag/commit of the test cases repo |
| `TEST_CASES_REFRESH_SECONDS` | `300` | freshness of downloaded test cases (`0` = never) |
| `JUDGE_BACKEND` | `auto` | `isolate` / `direct` / `vercel-sandbox` |
| `JUDGE_MODE` | `auto` | `queue` (native workers) or `inline` (serverless) |
| `JUDGE_MAX_SECONDS` | `210` | per-submission budget |
| `JUDGE_COMPILE_TIMEOUT` | `180` | compilation timeout |
| `JUDGE_GRADER_TIME_LIMIT` / `JUDGE_GRADER_MEMORY_LIMIT` | `10` / `1024` | limits for graders |
| `VERCEL_SANDBOX_SNAPSHOT_ID` / `VERCEL_SANDBOX_IMAGE` | — | sandbox image with compilers |
| `JUDGE_WORK_DIR` | `<tmp>/wykoj-judge` | scratch/caching directory |
| `PORT` | `8080` | port of the native server |

A `config.json` in the repo root or working directory is still read
(`SECRET_KEY`, `FRONTEND_URL`, `TEST_CASES_GITHUB`, `GITHUB_TOKEN`, …) for
backwards compatibility; environment variables take precedence.

## Running locally

```bash
python3 -m venv .venv
. .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r requirements.txt  # or requirements-core.txt for a small install
```

* Inline mode (same code path as Vercel, no worker processes):

  ```bash
  JUDGE_MODE=inline JUDGE_BACKEND=direct \
  SECRET_KEY=dev FRONTEND_URL=http://127.0.0.1:5000 \
  TEST_CASES_DIR=test_cases \
  uvicorn app:app --port 8080
  ```

  (`uvicorn` uses `app.py`; `vercel dev` works too.)

* Queue mode (native, worker pool; `isolate` backend when available):

  ```bash
  python -m judge
  ```

* Run the test suites (Python, C++ via g++/zig, graders, interactive tasks,
  dependencies, HTTP API, callback, GitHub sync, Vercel Sandbox flow):

  ```bash
  python tests/test_judge.py       # inline/serverless path
  python tests/test_queue_mode.py  # native queue workers
  ```

## Native Linux (isolate) setup

`isolate` depends on Linux kernel features (cgroups, namespaces), so the
classic setup only runs natively on Linux (WSL 2 works).

```bash
sudo apt-get install libcap-dev libseccomp-dev make gcc python3 python3-pip ocaml libsystemd-dev pkg-config
git clone https://github.com/ioi/isolate.git && cd isolate && sudo make install
pip3 install -r requirements-core.txt
python3 -m judge
```

The backend detects a usable `isolate` and uses it automatically. `config.json`
in the repo root (gitignored) can hold `SECRET_KEY`, `FRONTEND_URL`,
`TEST_CASES_GITHUB`, `GITHUB_TOKEN`.

## Docker

```bash
docker build -t wykoj-judge .
docker network create wykoj-net
docker run -d --privileged -p 8080:8080 \
  --network wykoj-net \
  -v "$(pwd):/app" \
  --name wykoj-judge wykoj-judge
```

* `--privileged` is required — `isolate` creates cgroups.
* Bind-mount the whole repo so `.git` (and the `test_cases` submodule) is
  present for `git submodule foreach git pull origin master`.
* The Docker image installs `requirements-core.txt`; the serverless extras
  (`ziglang`, `vercel-sandbox`) are only needed on Vercel.
* If the frontend is also containerized, put it on the same `--network` and
  set `FRONTEND_URL=http://wykoj:3000`, `JUDGE_HOST=http://wykoj-judge:8080`.
  If the frontend runs natively on the host, use
  `http://host.docker.internal:8080` for `JUDGE_HOST`.
