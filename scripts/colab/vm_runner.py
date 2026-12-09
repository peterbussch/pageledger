#!/usr/bin/env python3
"""Read one shard of scanned volumes with PageLedger on a Colab VM.

    python3 vm_runner.py setup --mirror DIR --drive-root REMOTE --commit SHA
    python3 vm_runner.py run --mirror DIR --drive-root REMOTE --shard NAME --run-id ID
        [--config FILE] [--workers N]

Every path that a job records is under --mirror. The Mac mini uses the same
absolute path, so it can resume a job that paused before its image stage.

setup copies DRIVE_ROOT/runtime/ (tessdata, RapidOCR models, the PageLedger
source of --commit) into the mirror, checks each file against
runtime/MANIFEST.sha256, installs Poppler, Tesseract and rclone, and installs
PageLedger into /content/pl-venv.

run reads DRIVE_ROOT/shards/NAME.jsonl, one volume per line with sha256 and
drive_path. For each volume, in order:
  1. skip it when pageledger-jobs/SHA12/stages/ocr.done is on Drive;
  2. copy the source from Drive and check its SHA-256;
  3. restore a job folder that an earlier VM left on Drive and resume it,
     or start a new job;
  4. while the job runs, copy its folder to Drive every SYNC_SECONDS;
  5. write the held pages' view to held-pages/SHA12/, then the job folder and
     volume.json to pageledger-jobs/SHA12/, then stages/ocr.done;
  6. delete the local source and job.
A file named STOP in DRIVE_ROOT/runner/RUN_ID/ stops new volumes; volumes in
progress finish. DONE.json, or FAILED.json on a runner error, is written last.
"""

from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import traceback
from pathlib import Path

SYNC_SECONDS = 300
VENV = Path("/content/pl-venv")
APT_PACKAGES = ["rclone"]
# The Mac mini's builds of the OCR tools, from conda-forge. With Ubuntu's Tesseract 5.3.4,
# 54 of 56 pilot pages read differently from the Mini's 5.5.2 (mean similarity 0.77).
TOOLS = Path("/content/ocr-tools")
TOOL_SPECS = ["tesseract=5.5.2", "leptonica=1.87.0", "poppler=26.11.0"]
MICROMAMBA_URL = "https://micro.mamba.pm/api/micromamba/linux-64/latest"
LOCK_FILE = ".resume.lock"
FINISHED = {"completed", "paused_budget"}


def utc() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def say(message: str) -> None:
    print(f"[{utc()}] {message}", flush=True)


def sh(*args: str, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(list(args), check=check, text=True, capture_output=capture)


def on_drive(remote: str) -> bool:
    found = sh("rclone", "lsf", remote, check=False, capture=True)
    return found.returncode == 0 and bool(found.stdout.strip())


def put_json(remote: str, value: dict, scratch: Path) -> None:
    scratch.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")
    sh("rclone", "copyto", "--drive-use-trash=false", str(scratch), remote)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def pageledger(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [str(VENV / "bin" / "pageledger"), *args], text=True, capture_output=True, check=False
    )


def tool_env(mirror: Path) -> None:
    os.environ["PATH"] = f"{TOOLS / 'bin'}:{os.environ['PATH']}"
    os.environ["TESSDATA_PREFIX"] = str(mirror / "runtime" / "tessdata")
    os.environ["OMP_THREAD_LIMIT"] = "1"


# setup -----------------------------------------------------------------------


def setup(args: argparse.Namespace) -> None:
    mirror = Path(args.mirror)
    runtime = mirror / "runtime"
    os.environ["DEBIAN_FRONTEND"] = "noninteractive"
    sh("apt-get", "update", "-qq")
    sh("apt-get", "install", "-y", "-qq", *APT_PACKAGES)
    install_tools()
    runtime.mkdir(parents=True, exist_ok=True)
    sh("rclone", "copy", "--checkers", "8", f"{args.drive_root}/runtime", str(runtime))
    check_manifest(runtime)
    source = mirror / "pageledger-src"
    shutil.rmtree(source, ignore_errors=True)
    source.mkdir(parents=True)
    sh("tar", "-xf", str(runtime / f"pageledger-{args.commit[:12]}.tar"), "-C", str(source))
    sh(sys.executable, "-m", "pip", "install", "-q", "uv")
    env = dict(os.environ, UV_PROJECT_ENVIRONMENT=str(VENV))
    subprocess.run(
        [
            sys.executable,
            "-m",
            "uv",
            "sync",
            "--frozen",
            "--no-dev",
            "--no-editable",
            "--extra",
            "pdf",
            "--extra",
            "rapidocr",
            "--extra",
            "ru",
        ],
        cwd=source,
        env=env,
        check=True,
    )
    tool_env(mirror)
    versions = {
        "pageledger": pageledger("--version").stdout.strip(),
        "tesseract": sh("tesseract", "--version", capture=True).stdout.splitlines()[0],
        "pdftoppm": sh("pdftoppm", "-v", capture=True).stderr.splitlines()[0],
        "langs": sh("tesseract", "--list-langs", capture=True).stdout.splitlines()[1:],
        "commit": args.commit,
    }
    if not {"rus", "orus"} <= set(versions["langs"]):
        raise SystemExit(f"tessdata lacks rus or orus: {versions['langs']}")
    if args.reader == "qwen4":
        start_reader(Path(__file__).parent)
        versions["reader"] = f"{READER_MODEL}@{READER_REVISION}"
    (mirror / "setup.json").write_text(json.dumps(versions, indent=2) + "\n")
    say(f"setup done: {versions}")


def folder_digest(folder: Path, names: list[str]) -> str:
    """SHA-256 of a folder source: one "SHA256  NAME" line per file, names sorted."""
    lines = "".join(f"{sha256_of(folder / name)}  {name}\n" for name in sorted(names))
    return hashlib.sha256(lines.encode()).hexdigest()


def fetch_source(drive_root: str, item: dict, source_dir: Path) -> Path:
    """Copy a shard item's source from Drive into source_dir and check its SHA-256.

    An item with "include" is a folder source: only the named files are copied, and
    PageLedger reads them as one document in file-name order.
    """
    remote = f"{drive_root.split(':')[0]}:{item['drive_path']}"
    shutil.rmtree(source_dir, ignore_errors=True)
    source_dir.mkdir(parents=True)
    if item.get("include"):
        source = source_dir / Path(item["drive_path"]).name
        names = source_dir.parent / f"{source_dir.name}.files"
        names.write_text("\n".join(item["include"]) + "\n")
        sh("rclone", "copy", "--files-from", str(names), remote, str(source))
        names.unlink()
        digest = folder_digest(source, item["include"])
    else:
        source = source_dir / Path(item["drive_path"]).name
        sh("rclone", "copyto", remote, str(source))
        digest = sha256_of(source)
    if digest != item["sha256"]:
        raise RuntimeError(f"{source.name}: SHA-256 differs from the shard's")
    return source


READER_MODEL = "Qwen/Qwen4-35B-A3B-FP8"
READER_REVISION = "96ea0a8503cae69ab63ba4710bce595e50d2998e"
READER_VENV = Path("/content/vllm-venv")


def kv_dtype() -> str:
    """nvfp4 on Blackwell (compute capability 10 or 12), as the recipe's preset; fp8 before it."""
    found = sh(
        "nvidia-smi", "--query-gpu=compute_cap", "--format=csv,noheader", check=False, capture=True
    )
    major = found.stdout.strip().split(".")[0] if found.returncode == 0 else ""
    return "nvfp4" if major.isdigit() and int(major) >= 10 else "fp8"


def start_reader(log_dir: Path) -> None:
    """Serve Qwen4-35B-A3B (FP8) with vLLM on 127.0.0.1:8000 for ladder-gpu.yml.

    The command is the vLLM recipe's rtx_pro_6000 preset (recipes.vllm.ai), with a
    pinned revision and a 32k context: a page image and its reading fit in it.
    """
    subprocess.run([sys.executable, "-m", "uv", "venv", str(READER_VENV)], check=True)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "uv",
            "pip",
            "install",
            "--python",
            str(READER_VENV / "bin/python"),
            "-U",
            "vllm",
            "--torch-backend=auto",
            "--extra-index-url",
            "https://wheels.vllm.ai/nightly",
        ],
        check=True,
    )
    log = (log_dir / "vllm.log").open("ab")
    subprocess.Popen(
        [
            str(READER_VENV / "bin/vllm"),
            "serve",
            READER_MODEL,
            "--revision",
            READER_REVISION,
            "--served-model-name",
            "qwen4-35b-a3b",
            "--host",
            "127.0.0.1",
            "--port",
            "8000",
            "--trust-remote-code",
            "--enable-prefix-caching",
            "--tensor-parallel-size",
            "1",
            "--max-model-len",
            "32768",
            "--disable-flashinfer-autotune",
            "--kv-cache-dtype",
            kv_dtype(),
            "--attention-config.indexer_kv_dtype",
            "fp8",
            "--reasoning-parser",
            "qwen4",
        ],
        env=dict(os.environ, VLLM_USE_RUST_FRONTEND="1"),
        stdout=log,
        stderr=subprocess.STDOUT,
        stdin=subprocess.DEVNULL,
        start_new_session=True,
    )
    deadline = time.time() + 3600
    while time.time() < deadline:
        probe = sh("curl", "-sf", "http://127.0.0.1:8000/v1/models", check=False, capture=True)
        if probe.returncode == 0 and "qwen4-35b-a3b" in probe.stdout:
            say("reader: qwen4-35b-a3b is serving on 127.0.0.1:8000")
            return
        time.sleep(20)
    raise SystemExit("reader: vLLM did not serve qwen4-35b-a3b within an hour; see vllm.log")


def install_tools() -> None:
    """Install TOOL_SPECS into TOOLS with micromamba, unless an earlier setup did."""
    if (TOOLS / "bin" / "tesseract").exists():
        return
    mamba = Path("/content/micromamba")
    mamba.mkdir(exist_ok=True)
    subprocess.run(
        f"curl -fsSL {MICROMAMBA_URL} | tar -xj -C {mamba} bin/micromamba", shell=True, check=True
    )
    sh(
        str(mamba / "bin/micromamba"),
        "create",
        "-y",
        "-q",
        "-p",
        str(TOOLS),
        "-c",
        "conda-forge",
        "--override-channels",
        *TOOL_SPECS,
    )


def check_manifest(runtime: Path) -> None:
    lines = (runtime / "MANIFEST.sha256").read_text().splitlines()
    for line in lines:
        expected, name = line.split(maxsplit=1)
        if sha256_of(runtime / name) != expected:
            raise SystemExit(f"runtime file {name} does not match MANIFEST.sha256")
    say(f"runtime: {len(lines)} files match MANIFEST.sha256")


# run -------------------------------------------------------------------------


class Runner:
    def __init__(self, args: argparse.Namespace) -> None:
        self.mirror = Path(args.mirror)
        self.drive = args.drive_root
        self.run_remote = f"{self.drive}/runner/{args.run_id}"
        # A namespace keeps a variant's jobs (a pilot of another ladder) apart from the
        # main run's, on Drive and under the mirror, where the Mini resumes them.
        prefix = f"{args.namespace}/" if args.namespace else ""
        self.jobs_remote = f"{self.drive}/{prefix}pageledger-jobs"
        self.held_remote = f"{self.drive}/{prefix}held-pages"
        self.jobs_local = self.mirror / "jobs" / (args.namespace or "main")
        self.config = Path(args.config).resolve()
        self.workers = args.workers
        self.scratch = self.mirror / "scratch"
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.results: list[dict] = []
        self.lock = threading.Lock()
        tool_env(self.mirror)

    def stop_requested(self) -> bool:
        return on_drive(f"{self.run_remote}/STOP")

    def job_remote(self, sha12: str) -> str:
        return f"{self.jobs_remote}/{sha12}"

    def sync_job(self, job: Path, sha12: str) -> None:
        sh(
            "rclone",
            "sync",
            "--checkers",
            "8",
            "--drive-use-trash=false",
            "--create-empty-src-dirs",
            "--exclude",
            LOCK_FILE,
            str(job),
            f"{self.job_remote(sha12)}/job",
        )

    def volume(self, item: dict) -> dict:
        sha = item["sha256"]
        sha12 = sha[:12]
        remote = self.job_remote(sha12)
        if on_drive(f"{remote}/stages/ocr.done"):
            return {"sha12": sha12, "status": "skipped_done"}
        started = time.time()
        source_dir = self.mirror / "src" / sha12
        job = self.jobs_local / sha12
        source = fetch_source(self.drive, item, source_dir)
        shutil.rmtree(job, ignore_errors=True)
        restored = on_drive(f"{remote}/job/job.json")
        if restored:
            # A rung that has read no page yet has an empty .checkpoint/pages/, which
            # resume requires; rclone drops empty folders unless told to keep them.
            sh(
                "rclone",
                "copy",
                "--checkers",
                "8",
                "--create-empty-src-dirs",
                f"{remote}/job",
                str(job),
            )
        stop = threading.Event()
        watcher = threading.Thread(target=self.watch, args=(job, sha12, stop), daemon=True)
        watcher.start()
        try:
            if restored:
                result = pageledger("resume", str(job), "--json")
            else:
                job.parent.mkdir(parents=True, exist_ok=True)
                result = pageledger(
                    "process",
                    str(source),
                    "--config",
                    str(self.config),
                    "--out",
                    str(job),
                    "--json",
                )
        finally:
            stop.set()
            watcher.join()
        outcome = self.outcome(result)
        record = {
            "sha256": sha,
            "sha12": sha12,
            "drive_path": item["drive_path"],
            "include": item.get("include"),
            "title": item.get("title"),
            "kind": item.get("kind"),
            "job_root": str(job),
            "setup": json.loads((self.mirror / "setup.json").read_text()),
            "source_path": str(source),
            "restored": restored,
            "seconds": round(time.time() - started, 1),
            "finished_utc": utc(),
            **outcome,
        }
        if job.is_dir():
            self.sync_job(job, sha12)
            if record["status"] in FINISHED:
                record["held_view"] = self.held_view(job, sha12)
        put_json(f"{remote}/volume.json", record, self.scratch / f"{sha12}.volume.json")
        if record["status"] in FINISHED:
            put_json(f"{remote}/stages/ocr.done", {"utc": utc()}, self.scratch / f"{sha12}.done")
        else:
            put_json(f"{remote}/stages/ocr.failed", record, self.scratch / f"{sha12}.failed")
        shutil.rmtree(source_dir, ignore_errors=True)
        shutil.rmtree(job, ignore_errors=True)
        return record

    def watch(self, job: Path, sha12: str, stop: threading.Event) -> None:
        # PageLedger replaces a record by rename while a copy is under way; rclone then
        # skips the file ("source file is being updated") and the copy on Drive lacks a
        # page receipt that resume requires. Hard links fix one moment of the folder:
        # a later rename does not change them, so the copy on Drive is that moment's job.
        snapshot = self.scratch / f"{sha12}.snapshot"
        while not stop.wait(SYNC_SECONDS):
            if (job / "job.json").is_file():
                shutil.rmtree(snapshot, ignore_errors=True)
                if sh("cp", "-al", str(job), str(snapshot), check=False).returncode != 0:
                    continue
                sh(
                    "rclone",
                    "sync",
                    "--checkers",
                    "4",
                    "--drive-use-trash=false",
                    "--create-empty-src-dirs",
                    "--exclude",
                    LOCK_FILE,
                    str(snapshot),
                    f"{self.job_remote(sha12)}/job",
                    check=False,
                )
        shutil.rmtree(snapshot, ignore_errors=True)

    @staticmethod
    def outcome(result: subprocess.CompletedProcess) -> dict:
        try:
            data = json.loads(result.stdout)
        except json.JSONDecodeError:
            return {
                "status": "error",
                "exit_code": result.returncode,
                "stderr": result.stderr[-2000:],
            }
        return {
            "status": data.get("status", "error"),
            "exit_code": result.returncode,
            "halt_reason": data.get("halt_reason"),
            "next_action": data.get("next_action"),
            **(
                {"error": data.get("error"), "stderr": result.stderr[-2000:]}
                if result.returncode
                else {}
            ),
        }

    def held_view(self, job: Path, sha12: str) -> str | None:
        view = self.mirror / "held" / sha12
        shutil.rmtree(view, ignore_errors=True)
        made = pageledger("review", str(job), "--out", str(view), "--images", "held", "--json")
        if made.returncode != 0:
            say(f"{sha12}: no held view: {made.stderr.strip()[-300:]}")
            return None
        remote = f"{self.held_remote}/{sha12}"
        sh("rclone", "sync", "--checkers", "8", "--drive-use-trash=false", str(view), remote)
        shutil.rmtree(view, ignore_errors=True)
        return remote

    def run(self, shard: str) -> None:
        shard_file = self.scratch / "shard.jsonl"
        sh("rclone", "copyto", f"{self.drive}/shards/{shard}.jsonl", str(shard_file))
        items = [json.loads(line) for line in shard_file.read_text().splitlines() if line.strip()]
        say(f"shard {shard}: {len(items)} volumes, {self.workers} at once")
        pending = list(items)
        with concurrent.futures.ThreadPoolExecutor(self.workers) as pool:
            running: set[concurrent.futures.Future] = set()
            while pending or running:
                while pending and len(running) < self.workers and not self.stop_requested():
                    running.add(pool.submit(self.safe_volume, pending.pop(0)))
                if not running:
                    say(f"STOP found; {len(pending)} volumes not started")
                    break
                done, running = concurrent.futures.wait(
                    running, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    record = future.result()
                    with self.lock:
                        self.results.append(record)
                    say(f"{record['sha12']}: {record['status']}")
        report = {
            "shard": shard,
            "volumes": len(items),
            "finished_utc": utc(),
            "not_started": len(pending),
            "results": self.results,
        }
        put_json(f"{self.run_remote}/report.json", report, self.scratch / "report.json")

    def safe_volume(self, item: dict) -> dict:
        try:
            return self.volume(item)
        except Exception as exc:  # one volume's failure does not stop the shard
            record = {
                "sha12": item["sha256"][:12],
                "status": "error",
                "error": str(exc),
                "trace": traceback.format_exc()[-2000:],
            }
            put_json(
                f"{self.job_remote(record['sha12'])}/stages/ocr.failed",
                record,
                self.scratch / f"{record['sha12']}.failed",
            )
            return record


def run(args: argparse.Namespace) -> None:
    runner = Runner(args)
    try:
        runner.run(args.shard)
    except BaseException as exc:
        put_json(
            f"{runner.run_remote}/FAILED.json",
            {"utc": utc(), "error": repr(exc), "trace": traceback.format_exc()[-4000:]},
            runner.scratch / "FAILED.json",
        )
        raise
    put_json(
        f"{runner.run_remote}/DONE.json",
        {"utc": utc(), "shard": args.shard},
        runner.scratch / "DONE.json",
    )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("setup", "run"):
        command = sub.add_parser(name)
        command.add_argument("--mirror", required=True)
        command.add_argument("--drive-root", required=True)
    sub.choices["setup"].add_argument("--commit", required=True)
    sub.choices["setup"].add_argument("--reader", choices=["none", "qwen4"], default="none")
    sub.choices["run"].add_argument("--shard", required=True)
    sub.choices["run"].add_argument("--run-id", required=True)
    sub.choices["run"].add_argument("--namespace", default="")
    sub.choices["run"].add_argument("--config", default=str(Path(__file__).with_name("ladder.yml")))
    sub.choices["run"].add_argument(
        "--workers", type=int, default=max(1, (os.cpu_count() or 2) - 1)
    )
    args = parser.parse_args()
    setup(args) if args.command == "setup" else run(args)


if __name__ == "__main__":
    main()
