"""Safe, non-destructive Git auto-updater for local DM Content Workbench deployments.

User data (`.dm-data/`, `.dm.env`, `*.app/`) is gitignored and never modified by updates.
Network checks enforce short timeouts (`GIT_TERMINAL_PROMPT=0`) so offline launches never hang,
and active background jobs / generation locks defer automatic restarts until idle.
"""

import json
import logging
import os
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import HTTPException, Request
from pydantic import BaseModel

DAILY_INTERVAL_SECONDS = 86400
SCHEDULER_POLL_SECONDS = 1800
GIT_TIMEOUT_SECONDS = 8
PIP_TIMEOUT_SECONDS = 120
_LOCK = threading.Lock()


class UpdateSettingsForm(BaseModel):
    mode: Literal["auto", "notify", "off"] = "auto"


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")


def _state_file(folder: Path) -> Path:
    return folder / "updater.json"


def load_state(folder: Path) -> dict:
    path = _state_file(folder)
    default = {
        "mode": "auto",
        "last_checked_ts": 0.0,
        "last_checked_at": "",
        "last_updated_at": "",
        "update_available": False,
        "behind_count": 0,
        "remote_commit": None,
        "last_message": "",
    }
    if not path.is_file():
        return default
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(saved, dict):
            default.update(saved)
    except Exception:
        pass
    if default["mode"] not in ("auto", "notify", "off"):
        default["mode"] = "auto"
    return default


def save_state(folder: Path, state: dict) -> dict:
    folder.mkdir(parents=True, exist_ok=True)
    path = _state_file(folder)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)
    return state


def _git_env() -> dict:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["LC_ALL"] = "C"
    return env


def _run_git(root: Path, args: list[str], *, timeout: float = GIT_TIMEOUT_SECONDS) -> subprocess.CompletedProcess:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("当前系统未安装 git 命令")
    return subprocess.run(
        [git_bin, *args],
        cwd=str(root),
        env=_git_env(),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _commit_info(root: Path, rev: str) -> dict | None:
    res = _run_git(root, ["log", "-n", "1", "--format=%H%n%h%n%ci%n%s", rev])
    if res.returncode != 0:
        return None
    lines = res.stdout.strip().splitlines()
    if len(lines) < 4:
        return None
    return {
        "sha": lines[0].strip(),
        "short_sha": lines[1].strip(),
        "date": lines[2].strip()[:16],
        "subject": lines[3].strip(),
    }


def inspect_repo(root: Path) -> dict:
    if not (root / ".git").exists() or not shutil.which("git"):
        return {
            "supported": False,
            "reason": "当前目录未绑定 Git 仓库（仅 Git 克隆或已绑定远端的目录支持自动拉取更新）",
            "branch": "",
            "clean_worktree": True,
            "local_commit": None,
        }
    branch_res = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_res.stdout.strip() if branch_res.returncode == 0 else ""
    remote_res = _run_git(root, ["remote", "get-url", "origin"])
    has_origin = remote_res.returncode == 0 and bool(remote_res.stdout.strip())
    dirty_res = _run_git(root, ["status", "--porcelain", "--untracked-files=no"])
    clean_worktree = dirty_res.returncode == 0 and not dirty_res.stdout.strip()
    local_commit = _commit_info(root, "HEAD")
    if not has_origin:
        return {
            "supported": False,
            "reason": "当前仓库未配置 origin 远端地址",
            "branch": branch,
            "clean_worktree": clean_worktree,
            "local_commit": local_commit,
        }
    return {
        "supported": True,
        "reason": "",
        "branch": branch or "main",
        "clean_worktree": clean_worktree,
        "local_commit": local_commit,
    }


def _has_managed_service(root: Path, folder: Path) -> bool:
    return (folder / "local-services.json").is_file() or (root / ".dm-data" / "local-services.json").is_file()


def public_status(root: Path, folder: Path) -> dict:
    repo = inspect_repo(root)
    state = load_state(folder)
    local_commit = repo.get("local_commit")
    remote_commit = state.get("remote_commit")
    behind = int(state.get("behind_count") or 0)
    if local_commit and remote_commit and local_commit.get("sha") == remote_commit.get("sha"):
        behind = 0
    managed_service = _has_managed_service(root, folder)
    return {
        "supported": repo["supported"],
        "reason": repo["reason"],
        "branch": repo["branch"],
        "clean_worktree": repo["clean_worktree"],
        "local_commit": local_commit,
        "remote_commit": remote_commit,
        "mode": state["mode"],
        "update_available": behind > 0,
        "behind_count": behind,
        "last_checked_at": state.get("last_checked_at") or "",
        "last_updated_at": state.get("last_updated_at") or "",
        "last_message": state.get("last_message") or "",
        "can_auto_restart": managed_service,
    }


def check_for_updates(root: Path, folder: Path, *, target_branch: str = "main") -> dict:
    with _LOCK:
        state = load_state(folder)
        repo = inspect_repo(root)
        now = time.time()
        stamp = _now_iso()
        if not repo["supported"]:
            state.update({"last_checked_ts": now, "last_checked_at": stamp, "last_message": repo["reason"]})
            save_state(folder, state)
            return public_status(root, folder)

        try:
            fetch = _run_git(root, ["fetch", "origin", target_branch, "--quiet"], timeout=GIT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            state.update(
                {
                    "last_checked_ts": now,
                    "last_checked_at": stamp,
                    "last_message": "连接 GitHub 检查超时，已保留当前本地版本继续运行",
                }
            )
            save_state(folder, state)
            return public_status(root, folder)

        if fetch.returncode != 0:
            state.update(
                {
                    "last_checked_ts": now,
                    "last_checked_at": stamp,
                    "last_message": "暂时无法连接远端仓库（可能处于离线状态），已跳过本次检查",
                }
            )
            save_state(folder, state)
            return public_status(root, folder)

        remote_ref = f"origin/{target_branch}"
        count_res = _run_git(root, ["rev-list", "--count", f"HEAD..{remote_ref}"])
        behind = int(count_res.stdout.strip() or "0") if count_res.returncode == 0 and count_res.stdout.strip().isdigit() else 0
        remote_commit = _commit_info(root, remote_ref)
        msg = (
            f"发现 {behind} 个新提交（最新：{remote_commit['short_sha']} {remote_commit['subject']}）"
            if behind > 0 and remote_commit
            else "当前已是最新仓库代码"
        )
        state.update(
            {
                "last_checked_ts": now,
                "last_checked_at": stamp,
                "update_available": behind > 0,
                "behind_count": behind,
                "remote_commit": remote_commit,
                "last_message": msg,
            }
        )
        save_state(folder, state)
        return public_status(root, folder)


def is_workbench_busy(database) -> bool:
    if database is None:
        return False
    now = time.time()
    try:
        with database() as conn:
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            if "generating" in tables:
                gen = conn.execute("SELECT 1 FROM generating WHERE expires > ? LIMIT 1", (now,)).fetchone()
                if gen:
                    return True
            if "stage_jobs" in tables:
                job = conn.execute(
                    "SELECT 1 FROM stage_jobs WHERE status='running' AND expires > ? LIMIT 1",
                    (now,),
                ).fetchone()
                if job:
                    return True
            if "collection_tasks" in tables:
                reading = conn.execute(
                    "SELECT 1 FROM collection_tasks WHERE status='reading' LIMIT 1"
                ).fetchone()
                if reading:
                    return True
            if "collection_material_retries" in tables:
                retrying = conn.execute(
                    "SELECT 1 FROM collection_material_retries LIMIT 1"
                ).fetchone()
                if retrying:
                    return True
            if "outbox" in tables:
                syncing = conn.execute(
                    "SELECT 1 FROM outbox WHERE state='同步中' LIMIT 1"
                ).fetchone()
                if syncing:
                    return True
    except (sqlite3.Error, OSError, RuntimeError):
        return False
    return False


def _sync_requirements_if_needed(root: Path):
    venv_py = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    req_file = root / "requirements.txt"
    stamp_file = root / ".venv" / "installed-requirements.txt"
    if not venv_py.is_file() or not req_file.is_file():
        return
    if stamp_file.is_file() and stamp_file.read_bytes() == req_file.read_bytes():
        return
    res = subprocess.run(
        [str(venv_py), "-m", "pip", "install", "-r", str(req_file)],
        cwd=str(root),
        capture_output=True,
        text=True,
        timeout=PIP_TIMEOUT_SECONDS,
        check=False,
    )
    if res.returncode == 0:
        stamp_file.write_bytes(req_file.read_bytes())


def _spawn_delayed_restart(root: Path):
    venv_py = root / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    py_exe = str(venv_py) if venv_py.is_file() else sys.executable
    starter = root / "tools" / "start_local_workbench.py"
    if not starter.is_file():
        return False
    subprocess.Popen(
        [py_exe, str(starter), "--restart-workbench"],
        cwd=str(root),
        env=os.environ.copy(),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=os.name != "nt",
    )
    return True


def apply_update(
    root: Path,
    folder: Path,
    *,
    target_branch: str = "main",
    allow_restart: bool = False,
    database=None,
) -> dict:
    if database is not None and is_workbench_busy(database):
        raise HTTPException(409, "当前有正在执行的生成或阶段助手任务，已延后更新以免中断工作")

    status = check_for_updates(root, folder, target_branch=target_branch)
    if not status["supported"]:
        raise HTTPException(409, status["reason"] or "当前目录不支持 Git 自动更新")
    if not status["clean_worktree"]:
        raise HTTPException(409, "检测到受管代码文件有未提交改动，为保护本地修改已跳过自动覆盖")

    with _LOCK:
        state = load_state(folder)
        before = _commit_info(root, "HEAD")
        if status["behind_count"] <= 0:
            return {**public_status(root, folder), "updated": False, "restarting": False}

        pull = _run_git(root, ["merge", "--ff-only", f"origin/{target_branch}"], timeout=15)
        if pull.returncode != 0:
            detail = (pull.stderr or pull.stdout or "").strip()[:200]
            msg = f"快进合并未成功，请核对本地分支状态（{detail}）"
            state["last_message"] = msg
            save_state(folder, state)
            raise HTTPException(409, msg)

        _sync_requirements_if_needed(root)
        after = _commit_info(root, "HEAD")
        changed = bool(before and after and before["sha"] != after["sha"])
        stamp = _now_iso()
        msg = (
            f"已更新至最新提交 {after['short_sha']}（{after['subject']}）"
            if after
            else "已完成代码更新"
        )
        state.update(
            {
                "update_available": False,
                "behind_count": 0,
                "remote_commit": after,
                "last_updated_at": stamp,
                "last_message": msg,
            }
        )
        save_state(folder, state)

    restarting = False
    if changed and allow_restart and _has_managed_service(root, folder):
        restarting = _spawn_delayed_restart(root)
    return {**public_status(root, folder), "updated": changed, "restarting": restarting}


def startup_auto_update(root: Path, folder: Path) -> dict:
    """Run fast, offline-tolerant update check (and pull if mode=='auto') during local startup."""
    state = load_state(folder)
    if state.get("mode") == "off" or os.environ.get("DM_DISABLE_AUTO_UPDATE") == "1":
        return {"updated": False, "skipped": True}
    repo = inspect_repo(root)
    if not repo["supported"]:
        return {"updated": False, "skipped": True}
    status = check_for_updates(root, folder)
    if not status["update_available"] or state.get("mode") != "auto" or not status["clean_worktree"]:
        return {"updated": False, "update_available": status["update_available"]}
    try:
        res = apply_update(root, folder, allow_restart=False)
        return {"updated": bool(res.get("updated")), "commit": res.get("local_commit")}
    except HTTPException:
        return {"updated": False}


def start_daily_scheduler(stop_event: threading.Event, root: Path, data_dir_fn, database):
    """Check GitHub once every 24 hours; if mode=='auto' and workbench is idle, pull & restart."""
    def _loop():
        if stop_event.wait(45):
            return
        while not stop_event.is_set():
            try:
                if os.environ.get("DM_DISABLE_AUTO_UPDATE") != "1":
                    folder = data_dir_fn()
                    state = load_state(folder)
                    repo = inspect_repo(root)
                    if repo["supported"] and state["mode"] in ("auto", "notify"):
                        elapsed = time.time() - float(state.get("last_checked_ts") or 0)
                        if elapsed >= DAILY_INTERVAL_SECONDS:
                            checked = check_for_updates(root, folder)
                            if (
                                checked["update_available"]
                                and state["mode"] == "auto"
                                and checked["clean_worktree"]
                                and not is_workbench_busy(database)
                            ):
                                apply_update(root, folder, allow_restart=True, database=database)
            except Exception as exc:
                logging.getLogger(__name__).warning("定时检查更新未完成 (%s)", type(exc).__name__)
            if stop_event.wait(SCHEDULER_POLL_SECONDS):
                break

    thread = threading.Thread(target=_loop, daemon=True)
    thread.start()
    return thread


def _require_local_or_authed(request: Request):
    """Allow local loopback or authenticated Basic-Auth admin sessions."""
    import ipaddress

    basic_cfg = os.environ.get("DM_BASIC_AUTH", "").strip()
    if basic_cfg and ":" in basic_cfg:
        return
    host = request.client.host if request.client else ""
    try:
        is_local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        is_local = host == "testclient"
    if not is_local:
        raise HTTPException(403, "仅限本机或已配置口令的管理会话执行系统更新")


def mount(app, root: Path, data_dir_fn, database):
    @app.get("/api/system/update")
    def get_update_status(request: Request):
        _require_local_or_authed(request)
        return public_status(root, data_dir_fn())

    @app.put("/api/system/update/settings")
    def update_settings(form: UpdateSettingsForm, request: Request):
        _require_local_or_authed(request)
        folder = data_dir_fn()
        with _LOCK:
            state = load_state(folder)
            state["mode"] = form.mode
            save_state(folder, state)
        return public_status(root, folder)

    @app.post("/api/system/update/check")
    def manual_check(request: Request):
        _require_local_or_authed(request)
        return check_for_updates(root, data_dir_fn())

    @app.post("/api/system/update/apply")
    def manual_apply(request: Request):
        _require_local_or_authed(request)
        return apply_update(root, data_dir_fn(), allow_restart=True, database=database)
