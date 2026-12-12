#!/usr/bin/env python3
"""Read the pages that Colab left for the image stage, on the Mac mini.

    python3 scripts/colab/image_rung.py [--once] [--limit N]

Colab's jobs pause before their image stage (ladder.yml sets max_image_pages: 0).
For each such job on Drive (volume.json says paused_budget, stages/ocr.done is
there and stages/image.done is not), this script:
  1. copies the job folder and its source back to the paths the job records;
  2. resumes the job with the PageLedger release that wrote it, with the image
     limit raised, so Hydrogen reads the held pages and Neon gives the second
     opinion;
  3. copies the job folder back to Drive and writes stages/image.done, or
     stages/image.halted with the job's halt reason;
  4. deletes the local job and source.

OmniRoute load: each job reads 2 pages at once (ladder.yml, processing.batch).
By day 4 jobs run at once (8 requests in flight); from 02:15 to 04:45, 1 job
(2 in flight). A canary request goes to OmniRoute every CANARY_SECONDS. When
breaker_tripped() says the gateway is failing, no new job starts, and
DRIVE_ROOT/flags/omniroute-unavailable.json tells the next Colab shard to read
its image rung on the VM (ladder-gpu.yml).

Stop conditions (campaign rule 1): less than 30 GiB free on the Mini, more than
10 GiB under ~/Archives/foundry-2026-12, a tripped breaker, or a file named
STOP_IMAGE_RUNG in the mirror. Jobs in progress finish.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime
import json
import os
import shutil
import subprocess
import tarfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from vm_runner import fetch_source

HOME = Path.home()
MIRROR = Path(os.environ.get("PL_MIRROR", HOME / "Archives/foundry-2026-12/pl-work"))
STAGING = MIRROR.parent
DRIVE_ROOT = os.environ.get("PL_DRIVE_ROOT", "gdrive:Foundry-2026-12")
OMNIROUTE = "http://127.0.0.1:20128/v1"
CANARY_MODEL = "agy/gemini-4-hydrogen-medium"
# OmniRoute has had no Antigravity connection since 2026-12-10 (Google suspended the
# account for bulk use of its login through a proxy). Never send agy/* requests again.
REMOVED_PREFIXES = ("agy/", "antigravity/")
CANARY_SECONDS = 120
SYNC_SECONDS = 300
POLL_SECONDS = 300
DAY_JOBS, NIGHT_JOBS = 4, 1
NIGHT = (datetime.time(2, 15), datetime.time(4, 45))
MIN_FREE_GIB, MAX_STAGING_GIB = 30, 10
FLAG = f"{DRIVE_ROOT}/flags/omniroute-unavailable.json"


def say(message: str) -> None:
    print(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {message}", flush=True)


def rclone(*args: str, check: bool = True) -> subprocess.CompletedProcess:
    return subprocess.run(["rclone", *args], text=True, capture_output=True, check=check)


def breaker_tripped(canaries: list[tuple[float, int | None]], now: float) -> bool:
    """Whether OmniRoute is failing badly enough to stop sending pages.

    canaries holds one (unix time, HTTP status) pair per canary request, oldest
    first; the status is None when no HTTP answer came back (gateway down,
    timeout). The handoff's rule: a 503 or a quota error (402, 429) on three
    canaries in ten minutes. The campaign's stop rule adds 401 and 403: on
    2026-12-10 the gateway refused the agy route with 401 for a whole wave, and
    every image request of 29 jobs failed.
    """
    # A missing answer counts too: a gateway that does not answer cannot read pages.
    # A sliding window, not a run of consecutive failures: one lucky canary between
    # 503s does not mean the gateway has recovered.
    failing = {401, 402, 403, 429, 503, None}
    recent = [status for at, status in canaries if now - at <= 600]
    return sum(status in failing for status in recent) >= 3


def omniroute_key() -> str:
    for line in (HOME / ".hermes/.env").read_text().splitlines():
        line = line.removeprefix("export ").strip()
        if line.startswith("OMNIROUTE_API_KEY="):
            return line.split("=", 1)[1].strip().strip('"')
    raise SystemExit("OMNIROUTE_API_KEY is not in ~/.hermes/.env")


def canary(key: str) -> int | None:
    body = json.dumps(
        {"model": CANARY_MODEL, "max_tokens": 1, "messages": [{"role": "user", "content": "1"}]}
    ).encode()
    request = urllib.request.Request(
        f"{OMNIROUTE}/chat/completions",
        data=body,
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status
    except urllib.error.HTTPError as error:
        return error.code
    except (urllib.error.URLError, TimeoutError):
        return None


def gib(path: Path) -> float:
    total = sum(f.stat().st_size for f in path.rglob("*") if f.is_file() and not f.is_symlink())
    return total / 2**30


def stop_reason() -> str | None:
    if (MIRROR / "STOP_IMAGE_RUNG").exists():
        return "STOP_IMAGE_RUNG file"
    free = shutil.disk_usage(HOME).free / 2**30
    if free < MIN_FREE_GIB:
        return f"Mini free space {free:.1f} GiB"
    staged = gib(STAGING)
    if staged > MAX_STAGING_GIB:
        return f"{STAGING} holds {staged:.1f} GiB"
    return None


def slots(now: datetime.datetime) -> int:
    return NIGHT_JOBS if NIGHT[0] <= now.time() < NIGHT[1] else DAY_JOBS


def venv_for(commit12: str) -> Path:
    """The PageLedger release that wrote a job; a job resumes only under the same code."""
    venv = MIRROR / "venvs" / commit12
    if (venv / "bin/pageledger").exists():
        return venv
    source = MIRROR / "venvs" / f"{commit12}-src"
    shutil.rmtree(source, ignore_errors=True)
    source.mkdir(parents=True)
    with tarfile.open(MIRROR / "runtime" / f"pageledger-{commit12}.tar") as archive:
        archive.extractall(source, filter="data")
    extras = ["--extra", "pdf", "--extra", "rapidocr", "--extra", "ru"]
    subprocess.run(
        ["uv", "sync", "-q", "--frozen", "--no-dev", "--no-editable", *extras],
        cwd=source,
        env=dict(os.environ, UV_PROJECT_ENVIRONMENT=str(venv)),
        check=True,
    )
    return venv


def paused_jobs(namespaces: list[str]) -> list[dict]:
    found = []
    for namespace in namespaces:
        found += paused_in(
            f"{DRIVE_ROOT}/{namespace}/pageledger-jobs"
            if namespace
            else f"{DRIVE_ROOT}/pageledger-jobs"
        )
    return found


def paused_in(jobs_remote: str) -> list[dict]:
    listed = rclone("lsf", "--dirs-only", f"{jobs_remote}/", check=False)
    found = []
    for name in listed.stdout.split():
        remote = f"{jobs_remote}/{name.rstrip('/')}"
        stages = set(rclone("lsf", f"{remote}/stages/", check=False).stdout.split())
        if "ocr.done" not in stages or stages & {"image.done", "image.halted"}:
            continue
        volume = json.loads(rclone("cat", f"{remote}/volume.json").stdout)
        if volume.get("status") == "paused_budget":
            found.append({**volume, "remote": remote})
    return found


class ImageRung:
    def __init__(self, key: str) -> None:
        self.key = key
        self.canaries: list[tuple[float, int | None]] = []
        self.tripped = threading.Event()
        self.env = dict(
            os.environ,
            OMNIROUTE_API_KEY=key,
            TESSDATA_PREFIX=str(MIRROR / "runtime/tessdata"),
            OMP_THREAD_LIMIT="1",
            PATH=f"/opt/homebrew/bin:{os.environ['PATH']}",
        )

    def watch_gateway(self, stop: threading.Event) -> None:
        while not stop.is_set():
            now = time.time()
            self.canaries = [c for c in self.canaries if now - c[0] < 3600]
            self.canaries.append((now, canary(self.key)))
            if breaker_tripped(self.canaries, now) and not self.tripped.is_set():
                self.tripped.set()
                flag = MIRROR / "omniroute-unavailable.json"
                flag.write_text(json.dumps({"utc": time.time(), "canaries": self.canaries}) + "\n")
                rclone("copyto", str(flag), FLAG)
                say(f"breaker tripped: wrote {FLAG}")
            stop.wait(CANARY_SECONDS)

    def gateway_ok(self) -> bool:
        """Whether the newest canary was answered with 200; a job starts only then."""
        if not self.canaries:
            self.canaries.append((time.time(), canary(self.key)))
        return self.canaries[-1][1] == 200

    def pageledger(self, venv: Path, *args: str) -> dict:
        done = subprocess.run(
            [str(venv / "bin/pageledger"), *args, "--json"],
            text=True,
            capture_output=True,
            env=self.env,
            check=False,
        )
        try:
            return json.loads(done.stdout)
        except json.JSONDecodeError:
            return {"status": "error", "stderr": done.stderr[-2000:]}

    def job(self, volume: dict) -> dict:
        sha12, remote = volume["sha12"], volume["remote"]
        job, source = Path(volume["job_root"]), Path(volume["source_path"])
        venv = venv_for(volume["setup"]["commit"][:12])
        shutil.rmtree(job, ignore_errors=True)
        rclone("copy", "--checkers", "8", "--create-empty-src-dirs", f"{remote}/job", str(job))
        fetch_source(DRIVE_ROOT, volume, source.parent)
        stop = threading.Event()
        syncer = threading.Thread(target=self.sync_while, args=(job, remote, stop), daemon=True)
        syncer.start()
        try:
            result = {"status": "paused_budget"}
            for _ in range(3):
                if result.get("status") != "paused_budget":
                    break
                pages = len(json.loads((job / "job.json").read_text())["payload"]["pages"])
                limit = self.current_image_limit(job) + 3 * pages
                result = self.pageledger(
                    venv, "resume", str(job), "--raise-limit", f"max_image_pages={limit}"
                )
        finally:
            stop.set()
            syncer.join()
        rclone(
            "sync",
            "--checkers",
            "8",
            "--create-empty-src-dirs",
            "--exclude",
            ".resume.lock",
            str(job),
            f"{remote}/job",
        )
        marker = "image.done" if result.get("status") == "completed" else "image.halted"
        failed_only = self.image_read_nothing(job)
        if marker == "image.done" and failed_only:
            # Earlier 0.9.1 builds held HTTP 401 as provider_failure and completed; 0.9.1+ halts
            # on MODEL_AUTH, and this guard still catches runs where 5xx/refusals left 0 pages read.
            marker = "image.halted"
            result = {**result, "halt_reason": f"no image request succeeded ({failed_only})"}
        record = {"sha12": sha12, "utc": time.time(), **result}
        note = MIRROR / f"{sha12}.{marker}"
        note.write_text(json.dumps(record, ensure_ascii=False) + "\n")
        rclone("copyto", str(note), f"{remote}/stages/{marker}")
        note.unlink()
        shutil.rmtree(job, ignore_errors=True)
        shutil.rmtree(source.parent, ignore_errors=True)
        return record

    @staticmethod
    def image_read_nothing(job: Path) -> str | None:
        """The HTTP statuses, when the job's image stage sent requests and none succeeded."""
        pages = json.loads((job / "document.json").read_text())["pages"]
        attempts = [a for p in pages for a in p["attempts"] if a["stage"] == "image"]
        if not attempts or any(a["outcome"] == "completed" for a in attempts):
            return None
        statuses = sorted({str((a.get("failure") or {}).get("http_status")) for a in attempts})
        return "HTTP " + ", ".join(statuses)

    @staticmethod
    def current_image_limit(job: Path) -> int:
        return int(
            json.loads((job / "job.json").read_text())["payload"]["limits"]["max_image_pages"]
        )

    @staticmethod
    def sync_while(job: Path, remote: str, stop: threading.Event) -> None:
        # Copy a clone of the job, not the live folder: a record replaced by rename
        # during the copy would be skipped (see vm_runner.Runner.watch). APFS clones
        # (cp -c) cost no space until the job changes.
        snapshot = job.with_name(f"{job.name}.snapshot")
        while not stop.wait(SYNC_SECONDS):
            shutil.rmtree(snapshot, ignore_errors=True)
            if subprocess.run(["cp", "-Rc", str(job), str(snapshot)]).returncode != 0:
                continue
            rclone(
                "sync",
                "--checkers",
                "4",
                "--create-empty-src-dirs",
                "--exclude",
                ".resume.lock",
                str(snapshot),
                f"{remote}/job",
                check=False,
            )
        shutil.rmtree(snapshot, ignore_errors=True)

    def run(self, once: bool, limit: int | None, namespaces: list[str]) -> None:
        stop = threading.Event()
        gateway = threading.Thread(target=self.watch_gateway, args=(stop,), daemon=True)
        gateway.start()
        started = 0
        with concurrent.futures.ThreadPoolExecutor(DAY_JOBS) as pool:
            running: set[concurrent.futures.Future] = set()
            while True:
                reason = "breaker tripped" if self.tripped.is_set() else stop_reason()
                queue = [] if reason else paused_jobs(namespaces)
                busy = {f.volume_sha12 for f in running}  # type: ignore[attr-defined]
                queue = [v for v in queue if v["sha12"] not in busy]
                if queue and not self.gateway_ok():
                    say(f"gateway answered {self.canaries[-1][1]}; no new job")
                    queue = []
                while queue and len(running) < slots(datetime.datetime.now()):
                    if limit is not None and started >= limit:
                        break
                    volume = queue.pop(0)
                    future = pool.submit(self.job, volume)
                    future.volume_sha12 = volume["sha12"]  # type: ignore[attr-defined]
                    running.add(future)
                    started += 1
                    say(f"{volume['sha12']}: image rung started")
                if not running and (reason or (once and not queue)):
                    say(f"stopping: {reason or 'no paused jobs left'}")
                    break
                if not running:
                    # Nothing to wait on: look for newly paused jobs on Drive again later.
                    time.sleep(POLL_SECONDS)
                    continue
                done, running = concurrent.futures.wait(running, timeout=60)
                for future in done:
                    record = future.result()
                    say(
                        f"{record['sha12']}: {record.get('status')} {record.get('halt_reason') or ''}"
                    )
        stop.set()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--once", action="store_true", help="stop when the queue is empty")
    parser.add_argument("--limit", type=int, help="start at most this many jobs")
    parser.add_argument(
        "--namespace", action="append", help="a variant's jobs (start.sh --namespace); repeatable"
    )
    args = parser.parse_args()
    if CANARY_MODEL.startswith(REMOVED_PREFIXES):
        raise SystemExit(
            f"{CANARY_MODEL} was removed from OmniRoute on 2026-12-10; configure another image reader"
        )
    ImageRung(omniroute_key()).run(args.once, args.limit, args.namespace or [""])


if __name__ == "__main__":
    main()
