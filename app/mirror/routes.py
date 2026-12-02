"""Repo mirror: keep bare `git clone --mirror` copies of remote repos in sync,
optionally pushing each one on to a second remote (e.g. GitHub -> Codeberg).

Mirrors live in data/mirrors/<id>.git with their settings in data/mirrors/mirrors.json.
A background thread (one per server, chosen with a file lock) re-syncs each
mirror on its own interval.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from flask import (
    Blueprint,
    abort,
    after_this_request,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)

from ..auth.routes import login_required

mirror_bp = Blueprint("mirror", __name__, url_prefix="/mirror")

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MIRRORS_DIR = PROJECT_ROOT / "data" / "mirrors"
INDEX_PATH = MIRRORS_DIR / "mirrors.json"
INDEX_LOCK_PATH = MIRRORS_DIR / ".index.lock"
SCHEDULER_LOCK_PATH = MIRRORS_DIR / ".scheduler.lock"

DEFAULT_INTERVAL_MINUTES = 60
MIN_INTERVAL_MINUTES = 5
GIT_TIMEOUT_SECONDS = 30 * 60
SCHEDULER_TICK_SECONDS = 60
MAX_ERROR_CHARS = 2000
EXCLUDED_REFS = ("refs/pull/*", "refs/merge-requests/*")
ARCHIVE_PREFIX = "refs/archive/"
# Hosts rebuild these on every push to the base branch; archiving them is noise.
_NOISY_REF = re.compile(r"^refs/(pull|merge-requests)/\d+/merge$")

# Git itself refuses any transport not listed here, so file://, ext:: etc. are
# blocked even if a URL slips past validation.
GIT_ENV = {
    **os.environ,
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_ALLOW_PROTOCOL": "https:http:ssh:git",
    "GIT_SSH_COMMAND": "ssh -o BatchMode=yes -o StrictHostKeyChecking=accept-new",
}

_SCP_LIKE = re.compile(r"^[\w.-]+@[\w.-]+:[\w./~-]+$")  # git@github.com:user/repo.git


# ---------------------------------------------------------------- helpers


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _valid_remote(url: str) -> bool:
    if _SCP_LIKE.match(url):
        return True
    parts = urlsplit(url)
    return parts.scheme in {"https", "http", "ssh", "git"} and bool(parts.netloc)


def redact(url: str) -> str:
    """Hide tokens/passwords embedded in a URL."""
    if not url:
        return url
    parts = urlsplit(url)
    if parts.password or (parts.username and parts.scheme in {"http", "https"}):
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit(parts._replace(netloc=f"***@{host}"))
    return url


def _repo_name(url: str) -> str:
    tail = url.rstrip("/").rsplit("/", 1)[-1].rsplit(":", 1)[-1]
    tail = tail.removesuffix(".git")
    return re.sub(r"[^\w.-]", "-", tail) or "repo"


def _repo_path(mirror_id: str) -> Path:
    if not re.fullmatch(r"[\w.-]+", mirror_id):
        abort(404)
    return MIRRORS_DIR / f"{mirror_id}.git"


def _ensure_dir() -> None:
    MIRRORS_DIR.mkdir(parents=True, exist_ok=True)


@contextmanager
def _flock(path: Path, blocking: bool = True):
    """Yield True if the lock was taken, False if non-blocking and busy."""
    _ensure_dir()
    with open(path, "a+") as handle:
        flags = fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB)
        try:
            fcntl.flock(handle, flags)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _load_index() -> dict[str, dict]:
    if not INDEX_PATH.exists():
        return {}
    try:
        data = json.loads(INDEX_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _save_index(data: dict[str, dict]) -> None:
    tmp = INDEX_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(INDEX_PATH)


def _update_record(mirror_id: str, **changes) -> None:
    with _flock(INDEX_LOCK_PATH):
        data = _load_index()
        if mirror_id in data:
            data[mirror_id].update(changes)
            _save_index(data)


def _is_syncing(mirror_id: str) -> bool:
    with _flock(MIRRORS_DIR / f"{mirror_id}.lock", blocking=False) as got:
        return not got


def _git(*args: str, cwd: Path | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        env=GIT_ENV,
        capture_output=True,
        text=True,
        timeout=GIT_TIMEOUT_SECONDS,
    )
    if result.returncode != 0:
        output = (result.stderr or result.stdout).strip()
        raise RuntimeError(f"git {args[0]} failed: {output}")
    return result.stdout


# ---------------------------------------------------------------- syncing


def sync_mirror(mirror_id: str) -> None:
    """Fetch from the source and push to the target. Skips if already running."""
    with _flock(MIRRORS_DIR / f"{mirror_id}.lock", blocking=False) as got:
        if not got:
            return
        record = _load_index().get(mirror_id)
        if record is None:
            return
        repo = _repo_path(mirror_id)
        _update_record(mirror_id, last_attempt=_now())
        try:
            if not (repo / "HEAD").exists():
                _git("init", "--bare", "--quiet", str(repo))
                _git("remote", "add", "origin", record["source"], cwd=repo)
            else:
                _git("remote", "set-url", "origin", record["source"], cwd=repo)
            # Every ref (branches, tags, notes, ...). The hosts' read-only PR/MR
            # refs are opt-in per mirror: they can be large and are refused on
            # push. Set on every sync so setting changes apply to old mirrors.
            _git("config", "--replace-all", "remote.origin.fetch",
                 "+refs/*:refs/*", cwd=repo)
            # Archived refs exist only here: never fetch over or prune them.
            _git("config", "--add", "remote.origin.fetch", f"^{ARCHIVE_PREFIX}*", cwd=repo)
            if not record.get("include_pr_refs"):
                for excluded in EXCLUDED_REFS:
                    _git("config", "--add", "remote.origin.fetch", f"^{excluded}", cwd=repo)
                # Fetch --prune ignores excluded refs, so drop any left over
                # from when the option was on.
                stale = _git("for-each-ref", "--format=delete %(refname)",
                             *(e.removesuffix("/*") for e in EXCLUDED_REFS), cwd=repo)
                if stale:
                    subprocess.run(["git", "update-ref", "--stdin"], cwd=repo, env=GIT_ENV,
                                   input=stale, text=True, check=True, timeout=GIT_TIMEOUT_SECONDS)
            before = _list_refs(repo) if record.get("keep_everything") else {}
            # No auto-gc: it could drop commits before they are archived.
            _git("-c", "gc.auto=0", "fetch", "--prune", "--prune-tags", "--quiet",
                 "origin", cwd=repo)
            archived = _archive_lost_refs(repo, before) if before else 0
            # Match the source's default branch.
            head = _git("ls-remote", "--symref", "origin", "HEAD", cwd=repo)
            match = re.search(r"^ref: (refs/heads/\S+)\s+HEAD", head, re.MULTILINE)
            if match:
                _git("symbolic-ref", "HEAD", match.group(1), cwd=repo)
            if record.get("target"):
                # Like --mirror, but never tries to push PR/MR refs.
                _git("push", "--force", "--prune", "--", record["target"],
                     "refs/*:refs/*", *(f"^{e}" for e in EXCLUDED_REFS), cwd=repo)
            size = sum(f.stat().st_size for f in repo.rglob("*") if f.is_file())
            changes = {"last_sync": _now(), "last_error": "", "size_bytes": size}
            if archived:
                changes["last_archived"] = _now()
            _update_record(mirror_id, **changes)
        except Exception as error:  # surfaced in the UI
            message = redact(str(error))
            for url in (record.get("source", ""), record.get("target", "")):
                if url:
                    message = message.replace(url, redact(url))
            _update_record(mirror_id, last_error=message[:MAX_ERROR_CHARS])


def _list_refs(repo: Path) -> dict[str, str]:
    out = _git("for-each-ref", "--format=%(objectname) %(refname)", cwd=repo)
    refs = {}
    for line in out.splitlines():
        sha, name = line.split(" ", 1)
        if not name.startswith(ARCHIVE_PREFIX):
            refs[name] = sha
    return refs


def _archive_lost_refs(repo: Path, before: dict[str, str]) -> int:
    """Save every ref the fetch deleted or rewrote (force-push, moved tag)
    under refs/archive/<UTC time>/..., so its commits are never lost."""
    after = _list_refs(repo)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    commands = []
    for name, old in before.items():
        new = after.get(name)
        if new == old or _NOISY_REF.match(name):
            continue
        if new is not None:
            fast_forward = subprocess.run(
                ["git", "merge-base", "--is-ancestor", old, new],
                cwd=repo, env=GIT_ENV, capture_output=True,
            ).returncode == 0
            if fast_forward and not name.startswith("refs/tags/"):
                continue
        archive_name = f"{ARCHIVE_PREFIX}{stamp}/{name.removeprefix('refs/')}"
        commands.append(f"create {archive_name} {old}\n")
    if commands:
        subprocess.run(["git", "update-ref", "--stdin"], cwd=repo, env=GIT_ENV,
                       input="".join(commands), text=True, check=True,
                       timeout=GIT_TIMEOUT_SECONDS)
    return len(commands)


def list_archived(mirror_id: str) -> list[dict[str, str]]:
    repo = _repo_path(mirror_id)
    if not (repo / "HEAD").exists():
        return []
    out = _git("for-each-ref", "--sort=-refname", "--format=%(objectname:short) %(refname)",
               ARCHIVE_PREFIX.rstrip("/"), cwd=repo)
    entries = []
    for line in out.splitlines():
        sha, name = line.split(" ", 1)
        stamp, _, original = name.removeprefix(ARCHIVE_PREFIX).partition("/")
        try:
            when = datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").strftime("%Y-%m-%d %H:%M UTC")
        except ValueError:
            when = stamp
        entries.append({"ref": name, "original": original, "sha": sha, "when": when})
    return entries


def _sync_in_background(mirror_id: str) -> None:
    threading.Thread(target=sync_mirror, args=(mirror_id,), daemon=True).start()


def _is_due(record: dict) -> bool:
    last = record.get("last_attempt")
    if not last:
        return True
    interval = int(record.get("interval_minutes") or DEFAULT_INTERVAL_MINUTES)
    elapsed = datetime.now(timezone.utc) - datetime.fromisoformat(last)
    return elapsed.total_seconds() >= interval * 60


def _scheduler_loop() -> None:
    _ensure_dir()
    # Holding this lock for the life of the process makes exactly one gunicorn
    # worker the scheduler; if it dies, another worker picks the lock up.
    handle = open(SCHEDULER_LOCK_PATH, "a+")
    while True:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except BlockingIOError:
            time.sleep(SCHEDULER_TICK_SECONDS)
    while True:
        try:
            for mirror_id, record in _load_index().items():
                if _is_due(record) and not _is_syncing(mirror_id):
                    _sync_in_background(mirror_id)
        except Exception:
            pass
        time.sleep(SCHEDULER_TICK_SECONDS)


_scheduler_started = False


def start_scheduler() -> None:
    global _scheduler_started
    if _scheduler_started or os.environ.get("MIRROR_SCHEDULER") == "0":
        return
    _scheduler_started = True
    threading.Thread(target=_scheduler_loop, daemon=True, name="mirror-scheduler").start()


# ---------------------------------------------------------------- views


def _format_size(size: int | None) -> str:
    if not size:
        return "—"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _parse_interval(raw: str) -> int:
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_MINUTES
    return max(MIN_INTERVAL_MINUTES, value)


@mirror_bp.route("/", methods=["GET"])
@login_required
def index():
    mirrors = []
    for mirror_id, record in sorted(
        _load_index().items(), key=lambda item: item[1].get("name", "").lower()
    ):
        mirrors.append(
            {
                "id": mirror_id,
                "name": record.get("name", mirror_id),
                "source": redact(record.get("source", "")),
                "target": redact(record.get("target", "")),
                "interval": record.get("interval_minutes", DEFAULT_INTERVAL_MINUTES),
                "include_pr_refs": bool(record.get("include_pr_refs")),
                "keep_everything": bool(record.get("keep_everything")),
                "archived": list_archived(mirror_id),
                "last_sync": record.get("last_sync", ""),
                "last_error": record.get("last_error", ""),
                "size": _format_size(record.get("size_bytes")),
                "syncing": _is_syncing(mirror_id),
                "cloned": (_repo_path(mirror_id) / "HEAD").exists(),
            }
        )
    return render_template(
        "mirror/index.html",
        mirrors=mirrors,
        any_syncing=any(m["syncing"] for m in mirrors),
        default_interval=DEFAULT_INTERVAL_MINUTES,
        min_interval=MIN_INTERVAL_MINUTES,
        session_id=session.get("session_id"),
    )


@mirror_bp.route("/add", methods=["POST"])
@login_required
def add():
    sources = [
        line.strip()
        for line in request.form.get("sources", "").splitlines()
        if line.strip()
    ]
    target = request.form.get("target", "").strip()
    include_pr_refs = request.form.get("include_pr_refs") == "on"
    keep_everything = request.form.get("keep_everything") == "on"
    interval = _parse_interval(request.form.get("interval", ""))

    if not sources:
        flash("Paste at least one repo URL.")
        return redirect(url_for("mirror.index"))
    bad = [s for s in sources if not _valid_remote(s)]
    if bad:
        flash(f"Not a valid git URL: {redact(bad[0])}")
        return redirect(url_for("mirror.index"))
    if target and not _valid_remote(target):
        flash("The push target is not a valid git URL.")
        return redirect(url_for("mirror.index"))
    if target and len(sources) > 1:
        flash("A push target only works when adding one repo at a time.")
        return redirect(url_for("mirror.index"))

    added = []
    with _flock(INDEX_LOCK_PATH):
        data = _load_index()
        existing = {r.get("source") for r in data.values()}
        for source in sources:
            if source in existing:
                continue
            name = _repo_name(source)
            mirror_id = f"{name}-{uuid4().hex[:6]}"
            data[mirror_id] = {
                "name": name,
                "source": source,
                "target": target,
                "interval_minutes": interval,
                "include_pr_refs": include_pr_refs,
                "keep_everything": keep_everything,
                "created_at": _now(),
            }
            added.append(mirror_id)
        _save_index(data)

    for mirror_id in added:
        _sync_in_background(mirror_id)

    skipped = len(sources) - len(added)
    message = f"Added {len(added)} mirror{'s' if len(added) != 1 else ''}; first sync started."
    if skipped:
        message += f" Skipped {skipped} already mirrored."
    flash(message)
    return redirect(url_for("mirror.index"))


@mirror_bp.route("/<mirror_id>/sync", methods=["POST"])
@login_required
def sync_now(mirror_id: str):
    if mirror_id not in _load_index():
        abort(404)
    _sync_in_background(mirror_id)
    flash("Sync started.")
    return redirect(url_for("mirror.index"))


@mirror_bp.route("/sync-all", methods=["POST"])
@login_required
def sync_all():
    for mirror_id in _load_index():
        _sync_in_background(mirror_id)
    flash("Syncing every mirror.")
    return redirect(url_for("mirror.index"))


@mirror_bp.route("/<mirror_id>/edit", methods=["POST"])
@login_required
def edit(mirror_id: str):
    changes: dict = {
        "interval_minutes": _parse_interval(request.form.get("interval", "")),
        "include_pr_refs": request.form.get("include_pr_refs") == "on",
        "keep_everything": request.form.get("keep_everything") == "on",
    }
    target = request.form.get("target")
    if target is not None:
        target = target.strip()
        if target.startswith("***@"):
            target = None  # untouched redacted value: keep the stored one
        elif target and not _valid_remote(target):
            flash("The push target is not a valid git URL.")
            return redirect(url_for("mirror.index"))
    if target is not None:
        changes["target"] = target
    if mirror_id not in _load_index():
        abort(404)
    _update_record(mirror_id, **changes)
    flash("Saved.")
    return redirect(url_for("mirror.index"))


@mirror_bp.route("/<mirror_id>/delete", methods=["POST"])
@login_required
def delete(mirror_id: str):
    repo = _repo_path(mirror_id)
    with _flock(INDEX_LOCK_PATH):
        data = _load_index()
        record = data.pop(mirror_id, None)
        if record is None:
            abort(404)
        _save_index(data)
    with _flock(MIRRORS_DIR / f"{mirror_id}.lock"):  # wait out a running sync
        if repo.exists():
            shutil.rmtree(repo)
    (MIRRORS_DIR / f"{mirror_id}.lock").unlink(missing_ok=True)
    flash(f"Deleted {record.get('name', mirror_id)}.")
    return redirect(url_for("mirror.index"))


@mirror_bp.route("/<mirror_id>/bundle")
@login_required
def bundle(mirror_id: str):
    record = _load_index().get(mirror_id)
    repo = _repo_path(mirror_id)
    if record is None or not (repo / "HEAD").exists():
        abort(404)
    tmp = NamedTemporaryFile(prefix="mirror-", suffix=".bundle", delete=False)
    tmp.close()
    try:
        _git("bundle", "create", tmp.name, "--all", cwd=repo)
    except RuntimeError as error:
        os.unlink(tmp.name)
        flash(f"Could not build bundle: {error}")
        return redirect(url_for("mirror.index"))

    @after_this_request
    def _cleanup(response):
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        return response

    return send_file(
        tmp.name,
        as_attachment=True,
        download_name=f"{record.get('name', mirror_id)}.bundle",
        mimetype="application/octet-stream",
    )
