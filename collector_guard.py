"""Physical collector browser isolation and publishing-account blocklist guard."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import psutil
from fastapi import HTTPException
from pydantic import BaseModel, Field, StringConstraints

Text = AnnotatedStr = str
PLATFORM_ALIASES = {
    'xiaohongshu': 'xiaohongshu',
    '小红书': 'xiaohongshu',
    'douyin': 'douyin',
    '抖音': 'douyin',
    'bilibili': 'bilibili',
    '哔哩哔哩': 'bilibili',
    'b站': 'bilibili',
    'x': 'x',
    'twitter': 'x',
    'instagram': 'instagram',
    'ig': 'instagram',
    'tiktok': 'tiktok',
}
PLATFORM_HOMES = {
    'xiaohongshu': 'https://www.xiaohongshu.com/',
    'douyin': 'https://www.douyin.com/',
    'bilibili': 'https://www.bilibili.com/',
    'x': 'https://x.com/',
    'instagram': 'https://www.instagram.com/',
    'tiktok': 'https://www.tiktok.com/',
}


class GuardAccountForm(BaseModel):
    platform: Literal['instagram', 'tiktok', 'douyin', 'xiaohongshu', 'bilibili', 'x']
    account: str = Field(min_length=1, max_length=120)


class CollectorBrowserLaunchForm(BaseModel):
    origin: str = Field(default='http://127.0.0.1:8765', max_length=200)
    platform: Literal['instagram', 'tiktok', 'douyin', 'xiaohongshu', 'bilibili', 'x'] | None = None


def normalize_platform(value: str) -> str | None:
    key = (value or '').strip().lower()
    return PLATFORM_ALIASES.get(key) or PLATFORM_ALIASES.get((value or '').strip())


def _norm_token(value: str) -> str:
    return re.sub(r'\s+', ' ', (value or '').strip().lstrip('@')).lower()


def initialize(conn) -> None:
    conn.execute(
        """CREATE TABLE IF NOT EXISTS collection_protected_accounts (
            project_id INTEGER NOT NULL,
            platform TEXT NOT NULL,
            account TEXT NOT NULL,
            created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(project_id, platform, account)
        )"""
    )


def _table_exists(conn, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def list_protected_accounts(conn, project_id: int, platform: str | None = None) -> list[dict]:
    initialize(conn)
    entries: dict[tuple[str, str], dict] = {}

    def record(raw_platform: str, account: str, source: str, uid: str = '', removable: bool = False):
        plat = normalize_platform(raw_platform)
        acc = (account or '').strip()
        if not plat or not acc:
            return
        if platform and plat != platform:
            return
        key = (plat, _norm_token(acc))
        if not key[1]:
            return
        existing = entries.get(key)
        if existing:
            if uid and not existing['uid']:
                existing['uid'] = uid.strip()
            if removable:
                existing['removable'] = True
                existing['manual_account'] = acc
            return
        entries[key] = {
            'platform': plat,
            'account': acc,
            'uid': (uid or '').strip(),
            'source': source,
            'removable': removable,
            'manual_account': acc if removable else '',
        }

    if _table_exists(conn, 'platform_accounts'):
        cols = {row[1] for row in conn.execute('PRAGMA table_info(platform_accounts)')}
        sql = (
            'SELECT platform, account, platform_uid FROM platform_accounts WHERE project_id=?'
            if 'platform_uid' in cols
            else "SELECT platform, account, '' AS platform_uid FROM platform_accounts WHERE project_id=?"
        )
        for row in conn.execute(sql, (project_id,)):
            record(row['platform'], row['account'], '账号总览', row['platform_uid'] or '')

    if _table_exists(conn, 'account_daily'):
        for row in conn.execute(
            'SELECT DISTINCT platform, account FROM account_daily WHERE project_id=?', (project_id,)
        ):
            record(row['platform'], row['account'], '账号总览')

    if _table_exists(conn, 'publishing_targets') and _table_exists(conn, 'publishing_posts'):
        for row in conn.execute(
            """SELECT DISTINCT t.platform, t.account
               FROM publishing_targets t
               JOIN publishing_posts p ON p.id = t.post_id
               WHERE p.project_id=?""",
            (project_id,),
        ):
            record(row['platform'], row['account'], '发布台')

    for row in conn.execute(
        'SELECT platform, account FROM collection_protected_accounts WHERE project_id=? ORDER BY created, account',
        (project_id,),
    ):
        record(row['platform'], row['account'], '手动保护', removable=True)

    return list(entries.values())


def protected_tokens_for_platform(conn, project_id: int, platform: str) -> list[str]:
    tokens: list[str] = []
    seen: set[str] = set()
    for row in list_protected_accounts(conn, project_id, platform=platform):
        for candidate in (row['account'], row.get('uid', '')):
            clean = (candidate or '').strip().lstrip('@')
            norm = _norm_token(clean)
            if clean and norm and norm not in seen:
                seen.add(norm)
                tokens.append(clean)
    return tokens


def match_protected_viewer(viewer: str, protected_tokens: list[str]) -> str | None:
    raw = (viewer or '').strip()
    if not raw or not protected_tokens:
        return None
    parts = set()
    for segment in re.split(r'[\r\n|·/()（）\[\]]+', raw):
        norm = _norm_token(segment)
        if norm:
            parts.add(norm)
        for handle in re.findall(r'@([A-Za-z0-9._-]{1,40})', segment):
            parts.add(handle.lower())
    parts.add(_norm_token(raw))
    for tok in protected_tokens:
        target = _norm_token(tok)
        if target and target in parts:
            return tok
    return None


def find_chromium_browser() -> tuple[str, str] | None:
    if sys.platform == 'darwin':
        candidates = [
            ('/Applications/Google Chrome.app/Contents/MacOS/Google Chrome', 'Google Chrome'),
            ('/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge', 'Microsoft Edge'),
            ('/Applications/Brave Browser.app/Contents/MacOS/Brave Browser', 'Brave'),
            ('/Applications/Chromium.app/Contents/MacOS/Chromium', 'Chromium'),
        ]
        for path, label in candidates:
            if os.path.isfile(path) and os.access(path, os.X_OK):
                return path, label
    elif sys.platform == 'win32':
        roots = [
            os.environ.get('PROGRAMFILES', ''),
            os.environ.get('PROGRAMFILES(X86)', ''),
            os.environ.get('LOCALAPPDATA', ''),
        ]
        relatives = [
            (r'Google\Chrome\Application\chrome.exe', 'Google Chrome'),
            (r'Microsoft\Edge\Application\msedge.exe', 'Microsoft Edge'),
        ]
        for root in roots:
            if not root:
                continue
            for rel, label in relatives:
                full = os.path.join(root, rel)
                if os.path.isfile(full):
                    return full, label
    for cmd, label in [
        ('google-chrome', 'Google Chrome'),
        ('google-chrome-stable', 'Google Chrome'),
        ('microsoft-edge', 'Microsoft Edge'),
        ('chromium', 'Chromium'),
        ('chromium-browser', 'Chromium'),
    ]:
        found = shutil.which(cmd)
        if found:
            return found, label
    return None


def _session_running(session_file: Path) -> bool:
    if not session_file.is_file():
        return False
    try:
        meta = json.loads(session_file.read_text(encoding='utf-8'))
        pid = int(meta.get('pid') or 0)
        if pid <= 0:
            return False
        proc = psutil.Process(pid)
        if not proc.is_running() or proc.status() == psutil.STATUS_ZOMBIE:
            return False
        started = meta.get('create_time')
        if started and abs(proc.create_time() - float(started)) > 2.0:
            return False
        return True
    except Exception:
        return False


def collector_browser_status(data_dir: Path | None, root_dir: Path | None) -> dict:
    browser = find_chromium_browser()
    ext_ready = bool(root_dir and (Path(root_dir) / 'tools' / 'publish-extension' / 'manifest.json').is_file())
    profile_ready = False
    running = False
    if data_dir is not None:
        profile_dir = Path(data_dir) / 'collector-browser-profile'
        profile_ready = profile_dir.is_dir()
        running = _session_running(profile_dir / '.collector-session.json')
    return {
        'supported': browser is not None and data_dir is not None,
        'browser_name': browser[1] if browser else '',
        'profile_initialized': profile_ready,
        'running': running,
        'extension_bundled': ext_ready,
    }


def validated_local_origin(origin: str) -> str:
    try:
        parts = urlsplit((origin or '').strip())
    except ValueError as exc:
        raise HTTPException(422, '本地工作台地址无效') from exc
    if parts.scheme not in ('http', 'https') or parts.hostname not in ('127.0.0.1', 'localhost'):
        raise HTTPException(422, '独立采集浏览器仅允许打开本机工作台地址（127.0.0.1 或 localhost）')
    port = f':{parts.port}' if parts.port else ''
    return f'{parts.scheme}://{parts.hostname}{port}'


def launch_collector_browser(
    data_dir: Path | None,
    root_dir: Path | None,
    origin: str,
    platform: str | None = None,
) -> dict:
    if data_dir is None:
        raise HTTPException(503, '当前环境未配置本地数据目录，无法创建隔离浏览器沙盒')
    browser = find_chromium_browser()
    if not browser:
        raise HTTPException(422, '未检测到本机 Chrome 或 Edge 浏览器，请先安装 Chrome 或 Edge')
    exe_path, browser_name = browser
    safe_origin = validated_local_origin(origin)
    profile_dir = Path(data_dir) / 'collector-browser-profile'
    profile_dir.mkdir(parents=True, exist_ok=True)
    first_run = profile_dir / 'First Run'
    if not first_run.exists():
        first_run.write_text('', encoding='utf-8')

    args = [
        exe_path,
        f'--user-data-dir={profile_dir}',
        '--no-first-run',
        '--no-default-browser-check',
        '--new-window',
    ]
    ext_bundled = False
    if root_dir is not None:
        ext_dir = Path(root_dir) / 'tools' / 'publish-extension'
        if (ext_dir / 'manifest.json').is_file():
            args.append(f'--load-extension={ext_dir}')
            ext_bundled = True

    urls = [f'{safe_origin}/']
    if platform and platform in PLATFORM_HOMES:
        urls.append(PLATFORM_HOMES[platform])
    args.extend(urls)

    popen_kwargs: dict = {
        'stdin': subprocess.DEVNULL,
        'stdout': subprocess.DEVNULL,
        'stderr': subprocess.DEVNULL,
    }
    if sys.platform == 'win32':
        popen_kwargs['creationflags'] = getattr(subprocess, 'DETACHED_PROCESS', 0) | getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)
    else:
        popen_kwargs['start_new_session'] = True

    proc = subprocess.Popen(args, **popen_kwargs)
    try:
        ps_proc = psutil.Process(proc.pid)
        create_time = ps_proc.create_time()
    except Exception:
        create_time = 0.0
    (profile_dir / '.collector-session.json').write_text(
        json.dumps({'pid': proc.pid, 'create_time': create_time, 'browser': browser_name}, ensure_ascii=False),
        encoding='utf-8',
    )
    return {
        'launched': True,
        'browser_name': browser_name,
        'extension_bundled': ext_bundled,
        'running': True,
        'profile_initialized': True,
        'message': (
            f'已启动独立的 {browser_name} 采集隔离窗口'
            + ('（已自动挂载 DM 助手扩展）' if ext_bundled else '（请在该窗口扩展管理页加载 tools/publish-extension）')
            + '。请在该独立窗口只登录采集小号，与你的主浏览器发布大号完全物理隔离。'
        ),
    }
