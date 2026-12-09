"""Optional Notion Knowledge Base sync for collected 4-lane works and daily topics.

Local SQLite (or any user-selected local directory) remains the default primary store.
When a creator optionally configures Notion Database IDs/URLs here, collected works
(with OCR/transcript/metrics/comments) and shortlisted/locked topics (with full AI
handoff packs) are written directly as structured Notion Database rows + readable blocks.
"""

import base64
import hashlib
import html
import json
import logging
import os
import re
import secrets
import threading
import time
from datetime import UTC, datetime
from urllib.parse import urlencode, urlsplit

import httpx
from fastapi import HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field

import reader_signals

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = "2022-06-28"
_OAUTH_STATES: dict[str, tuple[int, str, float]] = {}
PLATFORM_NAMES = {
    "xiaohongshu": "小红书",
    "bilibili": "B站",
    "douyin": "抖音",
    "x": "X",
    "instagram": "Instagram",
    "tiktok": "TikTok",
}
MEDIA_NAMES = {"video": "视频", "image": "图文", "text": "文本"}


class NotionKbForm(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    token: str | None = Field(default=None, max_length=4096)
    materials_database: str = Field(default="", max_length=2048)
    topics_database: str = Field(default="", max_length=2048)
    auto_sync_materials: bool = False
    auto_sync_topics: bool = False


class NotionBootstrapForm(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)
    parent_page: str = Field(min_length=1, max_length=2048)
    token: str | None = Field(default=None, max_length=4096)
    single_database: bool = False


STANDARD_PROPERTIES = {
    "数据类型": {"select": {"options": [{"name": "采集作品"}, {"name": "精选选题"}, {"name": "已锁选题"}]}},
    "采集维度": {
        "select": {
            "options": [
                {"name": "同赛道对标账号"},
                {"name": "站内热议话题"},
                {"name": "本号读者提问"},
                {"name": "领域实用素材"},
            ]
        }
    },
    "来源平台": {"select": {}},
    "原帖链接": {"url": {}},
    "赛道与栏目": {"rich_text": {}},
    "可见热度": {"rich_text": {}},
    "收录日期": {"date": {}},
}


def initialize(conn):
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notion_kb_settings (
            project_id INTEGER PRIMARY KEY,
            materials_database TEXT NOT NULL DEFAULT '',
            topics_database TEXT NOT NULL DEFAULT '',
            auto_sync_materials INTEGER NOT NULL DEFAULT 0,
            auto_sync_topics INTEGER NOT NULL DEFAULT 0,
            last_status TEXT NOT NULL DEFAULT '',
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notion_kb_secrets (
            project_id INTEGER PRIMARY KEY,
            token TEXT NOT NULL DEFAULT ''
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS notion_kb_synced (
            project_id INTEGER NOT NULL,
            kind TEXT NOT NULL,
            item_key TEXT NOT NULL,
            page_id TEXT NOT NULL,
            page_url TEXT NOT NULL DEFAULT '',
            synced_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY(project_id, kind, item_key)
        )"""
    )


def parse_database_id(raw: str) -> str:
    value = (raw or "").strip()
    if not value:
        return ""
    compact = value.replace("-", "")
    if re.fullmatch(r"[a-fA-F0-9]{32}", compact):
        return compact.lower()
    parsed = urlsplit(value)
    host = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username
        or parsed.password
        or parsed.port
        or not any(host == h or host.endswith("." + h) for h in ("notion.so", "notion.site"))
    ):
        raise HTTPException(422, "请输入有效的 Notion HTTPS 数据库链接或 32 位数据库 ID")
    tail = parsed.path.rstrip("/").split("/")[-1].replace("-", "")
    match = re.search(r"([a-fA-F0-9]{32})$", tail)
    if not match:
        raise HTTPException(422, "Notion 链接中未找到 32 位数据库编号，请打开数据库页面复制完整链接")
    return match.group(1).lower()


def _resolve_token(conn, project_id: int) -> str:
    row = conn.execute("SELECT token FROM notion_kb_secrets WHERE project_id=?", (project_id,)).fetchone()
    saved = (row["token"] if row else "").strip()
    return saved or os.environ.get("DM_NOTION_TOKEN", "").strip()


def _public_state(conn, project_id: int) -> dict:
    initialize(conn)
    row = conn.execute("SELECT * FROM notion_kb_settings WHERE project_id=?", (project_id,)).fetchone()
    token = _resolve_token(conn, project_id)
    mat_count = conn.execute(
        "SELECT count(*) FROM notion_kb_synced WHERE project_id=? AND kind='material'", (project_id,)
    ).fetchone()[0]
    top_count = conn.execute(
        "SELECT count(*) FROM notion_kb_synced WHERE project_id=? AND kind='topic'", (project_id,)
    ).fetchone()[0]
    recent = [
        dict(r)
        for r in conn.execute(
            "SELECT kind, page_url, synced_at FROM notion_kb_synced WHERE project_id=? ORDER BY rowid DESC LIMIT 5",
            (project_id,),
        )
    ]
    oauth_ready = bool(
        os.environ.get("DM_NOTION_OAUTH_CLIENT_ID", "").strip()
        and os.environ.get("DM_NOTION_OAUTH_CLIENT_SECRET", "").strip()
    )
    return {
        "materials_database": row["materials_database"] if row else "",
        "topics_database": row["topics_database"] if row else "",
        "auto_sync_materials": bool(row and row["auto_sync_materials"]),
        "auto_sync_topics": bool(row and row["auto_sync_topics"]),
        "token_saved": bool(token),
        "oauth_available": oauth_ready,
        "materials_synced": mat_count,
        "topics_synced": top_count,
        "last_status": row["last_status"] if row else "",
        "recent": recent,
    }


def _set_status(conn, project_id: int, message: str):
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    initialize(conn)
    conn.execute(
        """INSERT INTO notion_kb_settings(project_id, last_status) VALUES(?, ?)
           ON CONFLICT(project_id) DO UPDATE SET last_status=excluded.last_status""",
        (project_id, f"{stamp} · {message}"),
    )


def _rich(text: str) -> list[dict]:
    content = str(text or "")
    if not content:
        return []
    return [
        {"type": "text", "text": {"content": content[i : i + 1900]}}
        for i in range(0, min(len(content), 38000), 1900)
    ]


def _heading2(text: str) -> dict:
    return {"object": "block", "type": "heading_2", "heading_2": {"rich_text": _rich(text[:200])}}


def _paragraph(text: str) -> list[dict]:
    s = str(text or "").strip()
    if not s:
        return []
    return [
        {"object": "block", "type": "paragraph", "paragraph": {"rich_text": [{"type": "text", "text": {"content": s[i : i + 1850]}}]}}
        for i in range(0, min(len(s), 18500), 1850)
    ]


def _bullet(text: str) -> dict:
    return {
        "object": "block",
        "type": "bulleted_list_item",
        "bulleted_list_item": {"rich_text": [{"type": "text", "text": {"content": str(text or "")[:1850]}}]},
    }


def _callout(text: str, emoji: str = "📌") -> dict:
    return {
        "object": "block",
        "type": "callout",
        "callout": {
            "icon": {"type": "emoji", "emoji": emoji},
            "rich_text": [{"type": "text", "text": {"content": str(text or "")[:1850]}}],
        },
    }


class NotionClient:
    def __init__(self, token: str):
        if not token:
            raise HTTPException(409, "请先填写 Notion 集成密钥（或在 .dm.env 配置 DM_NOTION_TOKEN）")
        self.headers = {
            "Authorization": f"Bearer {token}",
            "Notion-Version": NOTION_VERSION,
            "Content-Type": "application/json",
        }
        self.http = httpx.Client(timeout=httpx.Timeout(20, connect=6), follow_redirects=False, trust_env=False)

    def close(self):
        self.http.close()

    def request(self, method: str, path: str, *, payload: dict | None = None, allow_error: bool = False) -> dict | None:
        try:
            resp = self.http.request(method, f"{NOTION_API}/{path.lstrip('/')}", headers=self.headers, json=payload)
        except httpx.HTTPError as exc:
            if allow_error:
                return None
            raise HTTPException(502, "连接 Notion 接口失败，请检查网络状态") from exc
        if resp.status_code in (401, 403):
            if allow_error:
                return None
            raise HTTPException(400, "Notion 授权不足：请确认密钥有效，且已在 Notion 数据库右上角「… → Connections」添加该集成")
        if resp.status_code == 404:
            if allow_error:
                return None
            raise HTTPException(404, "找不到该 Notion 数据库：请确认粘贴的是数据库链接且已授权给当前集成")
        if not (200 <= resp.status_code < 300):
            if allow_error:
                return None
            raise HTTPException(502, f"Notion 接口返回异常（HTTP {resp.status_code}）")
        return resp.json()

    def ensure_database(self, raw_address: str) -> dict:
        db_id = parse_database_id(raw_address)
        schema = self.request("GET", f"databases/{db_id}")
        props = schema.get("properties") or {}
        title_prop = next((name for name, p in props.items() if p.get("type") == "title"), None)
        if not title_prop:
            raise HTTPException(422, "目标 Notion 数据库缺少标题列")

        missing = {k: v for k, v in STANDARD_PROPERTIES.items() if k not in props}
        if missing:
            patched = self.request("PATCH", f"databases/{db_id}", payload={"properties": missing}, allow_error=True)
            if patched and isinstance(patched.get("properties"), dict):
                props = patched["properties"]

        db_title = "".join(t.get("plain_text", "") for t in (schema.get("title") or [])) or db_id[:8]
        return {"id": db_id, "title": db_title, "title_prop": title_prop, "properties": props}

    def create_database_under_page(self, parent_page_raw: str, db_title: str, emoji: str = "📚") -> dict:
        page_id = parse_database_id(parent_page_raw)
        created = self.request(
            "POST",
            "databases",
            payload={
                "parent": {"type": "page_id", "page_id": page_id},
                "icon": {"type": "emoji", "emoji": emoji},
                "title": [{"type": "text", "text": {"content": db_title[:100]}}],
                "properties": {"名称": {"title": {}}, **STANDARD_PROPERTIES},
            },
        )
        db_id = str(created.get("id") or "").replace("-", "").lower()
        db_url = str(created.get("url") or f"https://www.notion.so/{db_id}")
        return {"id": db_id, "url": db_url, "title": db_title}

    def create_page(self, db_meta: dict, title: str, meta_fields: dict, blocks: list[dict]) -> tuple[str, str]:
        props_schema = db_meta["properties"]
        props_payload = {
            db_meta["title_prop"]: {"title": [{"type": "text", "text": {"content": (title or "未命名记录")[:1900]}}]}
        }
        for field_name, value in meta_fields.items():
            if value in (None, "") or field_name not in props_schema:
                continue
            ftype = props_schema[field_name].get("type")
            if ftype == "select":
                props_payload[field_name] = {"select": {"name": str(value)[:95].replace(",", "·")}}
            elif ftype == "url" and str(value).startswith(("http://", "https://")):
                props_payload[field_name] = {"url": str(value)[:2000]}
            elif ftype == "rich_text":
                props_payload[field_name] = {"rich_text": [{"type": "text", "text": {"content": str(value)[:1900]}}]}
            elif ftype == "date":
                props_payload[field_name] = {"date": {"start": str(value)[:10]}}

        created = self.request(
            "POST",
            "pages",
            payload={
                "parent": {"database_id": db_meta["id"]},
                "properties": props_payload,
                "children": blocks[:95],
            },
        )
        page_id = str(created.get("id") or "")
        page_url = str(created.get("url") or "")
        return page_id, page_url


def sync_project_materials(database, project_id: int, settings: dict, *, limit: int = 30) -> dict:
    with database() as conn:
        initialize(conn)
        cfg = conn.execute("SELECT * FROM notion_kb_settings WHERE project_id=?", (project_id,)).fetchone()
        if not cfg or not cfg["materials_database"].strip():
            raise HTTPException(409, "请先填写「采集素材 Notion 数据库链接」并保存")
        token = _resolve_token(conn, project_id)
        target_addr = cfg["materials_database"].strip()
        already = {
            r[0]
            for r in conn.execute(
                "SELECT item_key FROM notion_kb_synced WHERE project_id=? AND kind='material'", (project_id,)
            )
        }
        works = [
            dict(r)
            for r in conn.execute(
                """SELECT id, lane, platform, url, title, author, media_kind, one_liner,
                          body_excerpt, metrics, top_comments, created
                   FROM daily_work_signals WHERE project=? ORDER BY id DESC LIMIT 200""",
                (project_id,),
            )
        ]
        loose_quotes = [
            dict(r)
            for r in conn.execute(
                """SELECT id, lane, quote, problem, source_url, reader, author, source_label, created
                   FROM reader_signals WHERE project=? ORDER BY id DESC LIMIT 100""",
                (project_id,),
            )
        ]

    work_urls = {w["url"] for w in works if w["url"]}
    pending_works = []
    for w in works:
        ikey = f"work:{w['url'] or w['id']}"
        if ikey not in already:
            pending_works.append((ikey, w))
    pending_quotes = []
    for q in loose_quotes:
        if q["source_url"] and q["source_url"] in work_urls:
            continue
        qhash = hashlib.sha1(f"{q['lane']}|{q['quote']}|{q['source_url']}".encode()).hexdigest()[:16]
        ikey = f"quote:{qhash}"
        if ikey not in already:
            pending_quotes.append((ikey, q))

    lanes = reader_signals.lane_labels(settings)
    niche = (settings.get("niche_name") or "").strip()
    client = NotionClient(token)
    synced = 0
    sample_urls = []
    try:
        db_meta = client.ensure_database(target_addr)
        for ikey, w in pending_works[:limit]:
            plat_label = PLATFORM_NAMES.get(w["platform"], w["platform"] or "网页")
            media_label = MEDIA_NAMES.get(w["media_kind"], "作品")
            lane_label = lanes.get(w["lane"], w["lane"])
            metrics = json.loads(w["metrics"] or "{}")
            metric_str = " · ".join(
                f"{lbl} {metrics[k]}"
                for k, lbl in (("likes", "赞"), ("collects", "藏"), ("comments", "评"), ("shares", "转"), ("views", "播"))
                if int(metrics.get(k) or 0) > 0
            )
            comments = json.loads(w["top_comments"] or "[]")
            page_title = f"[{plat_label}·{media_label}] {w['title'] or w['one_liner'] or '采集素材'}"
            blocks = [
                _callout(
                    " ｜ ".join(
                        filter(
                            None,
                            [
                                f"采集维度：{lane_label}",
                                f"作者：{w['author']}" if w["author"] else "",
                                f"互动数据：{metric_str}" if metric_str else "",
                                f"核心表达：{w['one_liner']}" if w["one_liner"] else "",
                            ],
                        )
                    ),
                    "📥",
                ),
                _heading2("作品内容解析（正文 / 配图识字 / 视频转写）"),
                *(_paragraph(w["body_excerpt"] or w["one_liner"] or "（无正文摘录）")),
            ]
            if comments:
                blocks.append(_heading2(f"评论区真实读者提问与反馈（{len(comments)} 条）"))
                for c in comments[:25]:
                    prefix = f"{c.get('reader')}：" if c.get("reader") else ""
                    blocks.append(_bullet(f"{prefix}{c.get('quote', '')}"))

            pid, purl = client.create_page(
                db_meta,
                page_title,
                {
                    "数据类型": "采集作品",
                    "采集维度": lane_label,
                    "来源平台": plat_label,
                    "原帖链接": w["url"],
                    "赛道与栏目": niche,
                    "可见热度": metric_str,
                    "收录日期": (w["created"] or "")[:10],
                },
                blocks,
            )
            with database() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO notion_kb_synced(project_id, kind, item_key, page_id, page_url) VALUES(?,?,?,?,?)",
                    (project_id, "material", ikey, pid, purl),
                )
            synced += 1
            if purl and len(sample_urls) < 3:
                sample_urls.append(purl)

        remaining_budget = max(0, limit - synced)
        for ikey, q in pending_quotes[:remaining_budget]:
            lane_label = lanes.get(q["lane"], q["lane"])
            page_title = f"[读者原话] {(q['problem'] or q['quote'])[:80]}"
            blocks = [
                _callout(f"采集维度：{lane_label} ｜ 读者：{q['reader'] or '匿名'} ｜ 来源：{q['source_label'] or '手工/评论收录'}", "💬"),
                _heading2("读者原话"),
                *_paragraph(q["quote"]),
            ]
            pid, purl = client.create_page(
                db_meta,
                page_title,
                {
                    "数据类型": "采集作品",
                    "采集维度": lane_label,
                    "原帖链接": q["source_url"],
                    "赛道与栏目": niche,
                    "收录日期": (q["created"] or "")[:10],
                },
                blocks,
            )
            with database() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO notion_kb_synced(project_id, kind, item_key, page_id, page_url) VALUES(?,?,?,?,?)",
                    (project_id, "material", ikey, pid, purl),
                )
            synced += 1
            if purl and len(sample_urls) < 3:
                sample_urls.append(purl)
    finally:
        client.close()

    total_unsynced = max(0, len(pending_works) + len(pending_quotes) - synced)
    msg = f"已同步 {synced} 条采集记录到 Notion「{db_meta['title']}」" if synced else f"Notion「{db_meta['title']}」已是最新，无新增未同步素材"
    with database() as conn:
        _set_status(conn, project_id, msg)
    return {"synced": synced, "remaining": total_unsynced, "database_title": db_meta["title"], "sample_urls": sample_urls, "message": msg}


def sync_project_topics(database, project_id: int, settings: dict, *, only_locked: bool = False) -> dict:
    today = datetime.now().date().isoformat()
    with database() as conn:
        initialize(conn)
        cfg = conn.execute("SELECT * FROM notion_kb_settings WHERE project_id=?", (project_id,)).fetchone()
        target_addr = (cfg["topics_database"] or cfg["materials_database"] if cfg else "").strip()
        if not target_addr:
            raise HTTPException(409, "请先填写「选题 Notion 数据库链接」并保存")
        token = _resolve_token(conn, project_id)
        board_data = reader_signals.board(conn, project_id, today, settings)
        already = {
            r[0]
            for r in conn.execute(
                "SELECT item_key FROM notion_kb_synced WHERE project_id=? AND kind='topic'", (project_id,)
            )
        }

    locked_list = board_data.get("locked") or []
    if isinstance(locked_list, dict):
        locked_list = [locked_list]
    shortlist = board_data.get("shortlist") or []
    lanes = reader_signals.lane_labels(settings)
    niche = (settings.get("niche_name") or "").strip()

    to_sync = []
    seen_problems = set()
    for item in locked_list:
        pkey = reader_signals.key(item["problem"])
        seen_problems.add(pkey)
        ikey = f"locked:{today}:{pkey}"
        if ikey not in already:
            to_sync.append((ikey, "已锁选题", item))
    if not only_locked:
        for item in shortlist:
            pkey = reader_signals.key(item["problem"])
            if pkey in seen_problems:
                continue
            ikey = f"shortlist:{today}:{pkey}"
            if ikey not in already:
                to_sync.append((ikey, "精选选题", item))

    client = NotionClient(token)
    synced = 0
    sample_urls = []
    try:
        db_meta = client.ensure_database(target_addr)
        for ikey, badge_kind, topic in to_sync:
            plan = topic.get("action_plan") or {}
            viability_obj = plan.get("viability") or {}
            viability = viability_obj.get("grade") or viability_obj.get("label") or "已评估"
            pillar = plan.get("pillar") or ""
            niche_pillar = " · ".join(filter(None, [niche, pillar]))
            first_url = next((ev.get("source_url") for ev in (topic.get("evidence") or []) if ev.get("source_url")), "")
            prefix = "🔒 " if badge_kind == "已锁选题" else "🎯 "
            page_title = f"{prefix}{topic['problem']}"

            blocks = [
                _callout(
                    "\n".join(
                        filter(
                            None,
                            [
                                f"这期要干嘛：{plan.get('what_to_make') or topic.get('payoff') or ''}",
                                f"核心表达主张：{plan.get('core_message') or topic.get('payoff') or ''}",
                                f"防白做诊断：{viability}（热度分 {round(plan.get('heat_score') or 0, 1)}）",
                            ],
                        )
                    ),
                    "🎯",
                ),
                _heading2("开场钩子与大白话转化要求"),
                _bullet(f"开场前 3 秒钩子：{topic.get('hook') or ''}"),
                _bullet(f"读者看完能获得：{topic.get('payoff') or ''}"),
            ]
            if plan.get("plain_translation"):
                blocks.append(_bullet(f"大白话转化要求：{plan['plain_translation']}"))
            if plan.get("gap_analysis"):
                blocks.append(_bullet(f"差异化切口：{plan['gap_analysis']}"))

            if plan.get("video_plan"):
                blocks.append(_heading2("视频分镜结构"))
                for idx, step in enumerate(plan["video_plan"], 1):
                    blocks.append(_bullet(f"{idx}. {step}"))

            if plan.get("carousel_plan"):
                blocks.append(_heading2("多页图文卡结构"))
                for slide in plan["carousel_plan"]:
                    blocks.append(_bullet(slide))

            if plan.get("source_excerpts"):
                blocks.append(_heading2("原帖提取干货底料（供下游 AI 严格依据）"))
                for ex in plan["source_excerpts"][:8]:
                    blocks.extend(_paragraph(f"【{ex.get('label', '材料')}】{ex.get('text', '')}"))

            if topic.get("evidence"):
                blocks.append(_heading2("评论区真实读者痛点原话"))
                for ev in topic["evidence"][:15]:
                    meta = " / ".join(filter(None, [lanes.get(ev.get("lane"), ev.get("lane")), ev.get("reader"), ev.get("source_url")]))
                    blocks.append(_bullet(f"「{ev.get('quote', '')}」 — {meta}"))

            pid, purl = client.create_page(
                db_meta,
                page_title,
                {
                    "数据类型": badge_kind,
                    "赛道与栏目": niche_pillar,
                    "可见热度": f"{viability} · 热度 {round(plan.get('heat_score') or 0, 1)}",
                    "原帖链接": first_url,
                    "收录日期": today,
                },
                blocks,
            )
            with database() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO notion_kb_synced(project_id, kind, item_key, page_id, page_url) VALUES(?,?,?,?,?)",
                    (project_id, "topic", ikey, pid, purl),
                )
            synced += 1
            if purl and len(sample_urls) < 3:
                sample_urls.append(purl)
    finally:
        client.close()

    msg = f"已同步 {synced} 个选题包到 Notion「{db_meta['title']}」" if synced else f"今日选题在 Notion「{db_meta['title']}」中已是最新"
    with database() as conn:
        _set_status(conn, project_id, msg)
    return {"synced": synced, "database_title": db_meta["title"], "sample_urls": sample_urls, "message": msg}


_SYNC_LOCKS_GUARD = threading.Lock()
_PROJECT_SYNC_LOCKS: dict[tuple[int, str], threading.Lock] = {}


def _project_sync_lock(project_id: int, kind: str) -> threading.Lock:
    key = (int(project_id), kind)
    with _SYNC_LOCKS_GUARD:
        lock = _PROJECT_SYNC_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _PROJECT_SYNC_LOCKS[key] = lock
        return lock


def schedule_auto_sync_materials(database, project_settings, project_id: int):
    try:
        with database() as conn:
            initialize(conn)
            cfg = conn.execute("SELECT auto_sync_materials, materials_database FROM notion_kb_settings WHERE project_id=?", (project_id,)).fetchone()
            if not cfg or not cfg["auto_sync_materials"] or not cfg["materials_database"].strip():
                return
            settings = project_settings(conn, project_id)
    except Exception:
        return

    def _job():
        lock = _project_sync_lock(project_id, "materials")
        if not lock.acquire(blocking=False):
            return
        try:
            sync_project_materials(database, project_id, settings, limit=25)
        except Exception as exc:
            logging.getLogger(__name__).warning("Notion 采集自动同步未完成 (%s)", type(exc).__name__)
        finally:
            lock.release()

    threading.Thread(target=_job, daemon=True).start()


def schedule_auto_sync_topics(database, project_settings, project_id: int):
    try:
        with database() as conn:
            initialize(conn)
            cfg = conn.execute("SELECT auto_sync_topics, topics_database, materials_database FROM notion_kb_settings WHERE project_id=?", (project_id,)).fetchone()
            if not cfg or not cfg["auto_sync_topics"] or not (cfg["topics_database"] or cfg["materials_database"]).strip():
                return
            settings = project_settings(conn, project_id)
    except Exception:
        return

    def _job():
        lock = _project_sync_lock(project_id, "topics")
        if not lock.acquire(blocking=False):
            return
        try:
            sync_project_topics(database, project_id, settings, only_locked=True)
        except Exception as exc:
            logging.getLogger(__name__).warning("Notion 选题自动同步未完成 (%s)", type(exc).__name__)
        finally:
            lock.release()

    threading.Thread(target=_job, daemon=True).start()


def mount(app, database, project_settings):
    base = "/api/projects/{project}/notion-kb"

    @app.get(base)
    def get_notion_kb(project: int):
        with database() as conn:
            project_settings(conn, project)
            return _public_state(conn, project)

    @app.put(base)
    def save_notion_kb(project: int, form: NotionKbForm):
        if form.materials_database:
            parse_database_id(form.materials_database)
        if form.topics_database:
            parse_database_id(form.topics_database)
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project)
            initialize(conn)
            conn.execute(
                """INSERT INTO notion_kb_settings(project_id, materials_database, topics_database, auto_sync_materials, auto_sync_topics, updated_at)
                   VALUES(?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(project_id) DO UPDATE SET
                     materials_database=excluded.materials_database,
                     topics_database=excluded.topics_database,
                     auto_sync_materials=excluded.auto_sync_materials,
                     auto_sync_topics=excluded.auto_sync_topics,
                     updated_at=CURRENT_TIMESTAMP""",
                (
                    project,
                    form.materials_database,
                    form.topics_database,
                    int(form.auto_sync_materials),
                    int(form.auto_sync_topics),
                ),
            )
            if form.token is not None and form.token.strip():
                conn.execute(
                    """INSERT INTO notion_kb_secrets(project_id, token) VALUES(?, ?)
                       ON CONFLICT(project_id) DO UPDATE SET token=excluded.token""",
                    (project, form.token.strip()),
                )
            return _public_state(conn, project)

    @app.post(base + "/check")
    def check_notion_kb(project: int):
        with database() as conn:
            project_settings(conn, project)
            initialize(conn)
            cfg = conn.execute("SELECT * FROM notion_kb_settings WHERE project_id=?", (project,)).fetchone()
            token = _resolve_token(conn, project)
        if not cfg or (not cfg["materials_database"].strip() and not cfg["topics_database"].strip()):
            raise HTTPException(422, "请至少填写一个 Notion 数据库链接并先点保存")
        client = NotionClient(token)
        checked = []
        try:
            seen_ids = set()
            for label, raw in (("采集数据库", cfg["materials_database"]), ("选题数据库", cfg["topics_database"])):
                if not raw.strip():
                    continue
                meta = client.ensure_database(raw)
                if meta["id"] not in seen_ids:
                    checked.append(f"{label}「{meta['title']}」（就绪列：{len(meta['properties'])} 个）")
                    seen_ids.add(meta["id"])
        finally:
            client.close()
        msg = "连接通过，已自动核对/补齐知识库字段：" + "；".join(checked)
        with database() as conn:
            _set_status(conn, project, msg)
        return {"ok": True, "message": msg}

    @app.post(base + "/sync-materials")
    def manual_sync_materials(project: int):
        with database() as conn:
            settings = project_settings(conn, project)
        return sync_project_materials(database, project, settings, limit=30)

    @app.post(base + "/sync-topics")
    def manual_sync_topics(project: int):
        with database() as conn:
            settings = project_settings(conn, project)
        return sync_project_topics(database, project, settings, only_locked=False)

    @app.post(base + "/bootstrap")
    def bootstrap_databases(project: int, form: NotionBootstrapForm):
        """One-click auto-create full Notion Database(s) + all columns under an authorized Notion Page."""
        parse_database_id(form.parent_page)
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project)
            initialize(conn)
            proj_row = conn.execute("SELECT name FROM projects WHERE id=?", (project,)).fetchone()
            proj_name = (proj_row["name"] if proj_row else f"项目{project}").strip()[:30]
            if form.token and form.token.strip():
                conn.execute(
                    """INSERT INTO notion_kb_secrets(project_id, token) VALUES(?, ?)
                       ON CONFLICT(project_id) DO UPDATE SET token=excluded.token""",
                    (project, form.token.strip()),
                )
            token = _resolve_token(conn, project)

        client = NotionClient(token)
        try:
            if form.single_database:
                combined = client.create_database_under_page(form.parent_page, f"{proj_name} · 采集与每日选题知识库", "🗂️")
                mat_url = top_url = combined["url"]
                created_desc = f"《{combined['title']}》"
            else:
                mat_db = client.create_database_under_page(form.parent_page, f"{proj_name} · 四维采集素材库", "📥")
                top_db = client.create_database_under_page(form.parent_page, f"{proj_name} · 每日选题与AI交接库", "🎯")
                mat_url, top_url = mat_db["url"], top_db["url"]
                created_desc = f"《{mat_db['title']}》与《{top_db['title']}》"
        finally:
            client.close()

        msg = f"已在 Notion 页面下一键创建并绑定 {created_desc}（含全部 8 个标准字段），自动同步已开启"
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """INSERT INTO notion_kb_settings(project_id, materials_database, topics_database, auto_sync_materials, auto_sync_topics, last_status, updated_at)
                   VALUES(?, ?, ?, 1, 1, ?, CURRENT_TIMESTAMP)
                   ON CONFLICT(project_id) DO UPDATE SET
                     materials_database=excluded.materials_database,
                     topics_database=excluded.topics_database,
                     auto_sync_materials=1,
                     auto_sync_topics=1,
                     last_status=excluded.last_status,
                     updated_at=CURRENT_TIMESTAMP""",
                (project, mat_url, top_url, f"{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')} · {msg}"),
            )
            state = _public_state(conn, project)
        return {**state, "message": msg}

    @app.get(base + "/oauth/start")
    def start_oauth(project: int, request: Request):
        client_id = os.environ.get("DM_NOTION_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("DM_NOTION_OAUTH_CLIENT_SECRET", "").strip()
        if not client_id or not client_secret:
            raise HTTPException(409, "尚未配置 DM_NOTION_OAUTH_CLIENT_ID 与 DM_NOTION_OAUTH_CLIENT_SECRET，可直接粘贴集成密钥连接")
        with database() as conn:
            project_settings(conn, project)
        now = time.time()
        for k, (_, _, exp) in list(_OAUTH_STATES.items()):
            if exp < now:
                _OAUTH_STATES.pop(k, None)
        state_token = secrets.token_urlsafe(24)
        redirect_uri = os.environ.get("DM_NOTION_OAUTH_REDIRECT_URI", "").strip() or (
            f"{request.url.scheme}://{request.url.netloc}/api/notion-kb/oauth/callback"
        )
        _OAUTH_STATES[state_token] = (project, redirect_uri, now + 600)
        authorize_url = "https://api.notion.com/v1/oauth/authorize?" + urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "owner": "user",
                "redirect_uri": redirect_uri,
                "state": state_token,
            }
        )
        return {"authorize_url": authorize_url}

    @app.get("/api/notion-kb/oauth/callback")
    def oauth_callback(code: str = Query(""), state: str = Query(""), error: str = Query("")):
        if error:
            return HTMLResponse(f"<!doctype html><meta charset='utf-8'><p>Notion 授权已取消：{html.escape(error)}</p>", status_code=400)
        entry = _OAUTH_STATES.pop(state, None)
        if not entry or entry[2] < time.time() or not code:
            return HTMLResponse("<!doctype html><meta charset='utf-8'><p>授权会话已过期，请返回工作台重新发起连接。</p>", status_code=400)
        project, redirect_uri, _ = entry
        client_id = os.environ.get("DM_NOTION_OAUTH_CLIENT_ID", "").strip()
        client_secret = os.environ.get("DM_NOTION_OAUTH_CLIENT_SECRET", "").strip()
        basic = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
        try:
            with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as http:
                resp = http.post(
                    f"{NOTION_API}/oauth/token",
                    headers={"Authorization": f"Basic {basic}", "Content-Type": "application/json"},
                    json={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri},
                )
            if resp.status_code != 200:
                return HTMLResponse("<!doctype html><meta charset='utf-8'><p>Notion 令牌交换未通过，请核对 OAuth 回调地址配置。</p>", status_code=502)
            data = resp.json()
        except Exception:
            return HTMLResponse("<!doctype html><meta charset='utf-8'><p>连接 Notion OAuth 接口失败，请重试。</p>", status_code=502)

        access_token = str(data.get("access_token") or "").strip()
        workspace_name = str(data.get("workspace_name") or "Notion 工作区")
        template_page = str(data.get("duplicated_template_id") or "").strip()
        if not access_token:
            return HTMLResponse("<!doctype html><meta charset='utf-8'><p>未收到有效的 Notion 访问令牌。</p>", status_code=502)

        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            initialize(conn)
            conn.execute(
                """INSERT INTO notion_kb_secrets(project_id, token) VALUES(?, ?)
                   ON CONFLICT(project_id) DO UPDATE SET token=excluded.token""",
                (project, access_token),
            )
            _set_status(conn, project, f"已通过 Notion OAuth 连接「{workspace_name}」" + (f"（授权页 ID：{template_page}）" if template_page else ""))

        return HTMLResponse(
            "<!doctype html><meta charset='utf-8'><title>Notion 已连接</title>"
            "<script>if(window.opener){window.opener.postMessage({type:'dm-notion-oauth-ok'},location.origin);window.close();}"
            f"else{{location.replace('/?project={int(project)}');}}</script>"
            "<p>Notion 官方授权已完成，正在返回工作台…</p>"
        )
