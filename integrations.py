import hashlib
import json
import logging
import uuid
import time
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException, Request
from pydantic import BaseModel, Field, StrictBool, ValidationError

import connections
import publishing
import reader_signals

Kind = Literal["reports", "drafts", "feishu"]
KEYS = ("platform", "account", "day", "followers", "views", "engagements", "published")


class FeishuPushForm(BaseModel):
    kind: Literal["test", "daily_topics", "weekly_review", "post_review"] = "test"
    post_id: int | None = Field(default=None, ge=1)
    days: int = Field(default=7, ge=1, le=90)


def build_feishu_card_payload(title: str, markdown_body: str, color: str = "blue") -> dict:
    blocks = [chunk.strip() for chunk in (markdown_body or "").split("\n---\n") if chunk.strip()]
    elements = []
    for idx, block in enumerate(blocks):
        if idx > 0:
            elements.append({"tag": "hr"})
        elements.append({"tag": "markdown", "content": block})
    if not elements:
        elements.append({"tag": "markdown", "content": "（无内容）"})
    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": title[:120]},
                "template": color if color in {"blue", "green", "orange", "red", "wathet", "turquoise"} else "blue",
            },
            "elements": elements,
        },
    }


def send_feishu_webhook(url: str, title: str, markdown_body: str, *, color: str = "blue", token_alias: str = "") -> dict:
    connections.public_endpoint(url)
    headers = connections.api_headers(token_alias) or {}
    card_payload = build_feishu_card_payload(title, markdown_body, color=color)

    def _post_json(payload: dict) -> tuple[int, dict | None]:
        with httpx.stream(
            "POST",
            url,
            json=payload,
            headers=headers,
            timeout=12,
            follow_redirects=False,
        ) as response:
            response.raise_for_status()
            raw_chunks = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > 256 * 1024:
                    raise HTTPException(502, "飞书接口返回内容过大")
                raw_chunks.append(chunk)
            raw = b"".join(raw_chunks)
            try:
                parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
            except ValueError:
                parsed = None
            return response.status_code, parsed if isinstance(parsed, dict) else None

    try:
        status_code, data = _post_json(card_payload)
        bot_code = data.get("code", data.get("StatusCode", 0)) if data is not None else 0
        if bot_code in (0, None):
            return {"mode": "interactive", "status_code": status_code, "message": "已发送飞书彩色卡片通知"}
        # Fallback to plain text message if custom bot rejects interactive card format
        text_payload = {"msg_type": "text", "content": {"text": f"{title}\n\n{markdown_body}"[:4000]}}
        status_code, text_data = _post_json(text_payload)
        text_code = text_data.get("code", text_data.get("StatusCode", 0)) if text_data is not None else 0
        if text_code not in (0, None):
            msg = (text_data or {}).get("msg") or f"code={text_code}"
            raise HTTPException(502, f"飞书机器人返回错误：{msg}")
        return {"mode": "text_fallback", "status_code": status_code, "message": "卡片受限，已自动降级为纯文本送达飞书"}
    except httpx.HTTPStatusError as exc:
        raise HTTPException(502, f"飞书接收端返回 HTTP {exc.response.status_code}") from exc
    except httpx.HTTPError as exc:
        raise HTTPException(502, "飞书通知网络请求失败，请检查机器人 Webhook 地址") from exc


class Connector(BaseModel):
    url: str = Field(max_length=2000)
    token_alias: str = Field(
        default="", pattern="^$|^DM_API_TOKEN_[A-Z0-9_]+$", max_length=100
    )
    records_path: str = Field(default="", max_length=200)
    next_path: str = Field(default="", max_length=200)
    mapping: dict[str, str] = Field(default_factory=lambda: dict(zip(KEYS, KEYS)))


REPORT_INTERVAL = 3600
REPORT_POLL = 60


class SyncSettings(BaseModel):
    enabled: StrictBool


class Confirm(BaseModel):
    preview_id: str = Field(min_length=64, max_length=64)


class DeliveryConfirm(Confirm):
    checked_attempt: int | None = Field(default=None, gt=0)


def fingerprint(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS connectors(project_id INTEGER, kind TEXT,
        config TEXT NOT NULL, status TEXT DEFAULT '', PRIMARY KEY(project_id,kind))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS report_sync(
        project_id INTEGER PRIMARY KEY, enabled INTEGER NOT NULL DEFAULT 0,
        due REAL NOT NULL DEFAULT 0, token TEXT, lease_until REAL NOT NULL DEFAULT 0,
        last_success TEXT, message TEXT NOT NULL DEFAULT '')""")
    conn.execute("""CREATE TABLE IF NOT EXISTS webhook_receipts(id TEXT PRIMARY KEY,
        sent INTEGER DEFAULT 0, lease REAL DEFAULT 0)""")
    conn.execute('''CREATE TABLE IF NOT EXISTS webhook_dispatches (
        id INTEGER PRIMARY KEY, receipt TEXT, project INTEGER, run_id INTEGER, version INTEGER,
        target TEXT, approval TEXT, state TEXT, detail TEXT, started TEXT DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS webhook_dispatch_receipt ON webhook_dispatches(receipt,id)')


def mount(app, database, project_settings, account_day, write_account_day, get_run):
    def config_for(conn, project, kind):
        project_settings(conn, project)
        row = conn.execute(
            "SELECT config FROM connectors WHERE project_id=? AND kind=?",
            (project, kind),
        ).fetchone()
        if not row:
            raise HTTPException(409, "请先在第三方连接中保存接口配置")
        return Connector.model_validate_json(row["config"])

    def status(conn, project, kind, config, message):
        stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
        conn.execute(
            "UPDATE connectors SET status=? WHERE project_id=? AND kind=? AND config=?",
            (stamp + " · " + message, project, kind, config.model_dump_json()),
        )

    @app.get("/api/projects/{project}/connectors")
    def list_connectors(project: int):
        with database() as conn:
            project_settings(conn, project)
            return {
                row["kind"]: {**json.loads(row["config"]), "status": row["status"]}
                for row in conn.execute(
                    "SELECT * FROM connectors WHERE project_id=?", (project,)
                )
            }

    @app.put("/api/projects/{project}/connectors/{kind}")
    def save_connector(project: int, kind: Kind, config: Connector):
        url = urlsplit(config.url)
        if (
            url.scheme != "https"
            or not url.hostname
            or url.username
            or url.password
            or url.fragment
        ):
            raise HTTPException(422, "请填写完整的 HTTPS 地址，鉴权使用服务端令牌变量")
        if kind == "reports" and (
            set(config.mapping) != set(KEYS)
            or any(
                not path.strip() or len(path) > 200 for path in config.mapping.values()
            )
        ):
            raise HTTPException(422, "请填写全部七个日报字段的路径")
        with database() as conn:
            project_settings(conn, project)
            conn.execute("BEGIN IMMEDIATE")
            saved = conn.execute(
                """INSERT INTO connectors(project_id,kind,config) VALUES(?,?,?)
                ON CONFLICT(project_id,kind) DO UPDATE SET config=excluded.config,status=''
                WHERE config<>excluded.config""",
                (project, kind, config.model_dump_json()),
            )
            if kind == 'reports' and saved.rowcount:
                conn.execute("""UPDATE report_sync SET token=NULL, lease_until=0,
                    due=0, last_success=NULL, message='' WHERE project_id=?""", (project,))
        return {"saved": True}

    def fetch_reports(config):
        rows = connections.json_records(
            config.url, config.records_path, config.next_path, config.token_alias
        )
        records = []
        seen = set()
        for index, row in enumerate(rows, 1):
            try:
                item = account_day(**{
                    key: connections.api_value(row, path)
                    for key, path in config.mapping.items()
                })
                item.platform, item.account = item.platform.strip(), item.account.strip()
                identity = item.platform, item.account, item.day
                if not all(identity) or identity in seen:
                    raise ValueError()
            except (ValidationError, KeyError, TypeError, ValueError) as exc:
                raise HTTPException(
                    422, f"第 {index} 条日报字段缺失、无效或账号日期重复"
                ) from exc
            seen.add(identity)
            records.append(item)
        return records

    def write_reports(conn, project, records):
        for item in records:
            write_account_day(conn, project, item)

    @app.post("/api/projects/{project}/connectors/reports/preview")
    @app.post("/api/projects/{project}/connectors/reports/import")
    def reports(project: int, request: Request, confirmation: Confirm | None = None):
        commit = request.url.path.endswith("/import")
        with database() as conn:
            config = config_for(conn, project, "reports")
        try:
            records = fetch_reports(config)
            snapshot = [item.model_dump(mode="json") for item in records]
            key = fingerprint([project, config.model_dump(), snapshot])
            if commit:
                if not confirmation or confirmation.preview_id != key:
                    raise HTTPException(409, "接口数据或配置已变化，请重新预览")
                with database() as conn:
                    conn.execute("BEGIN IMMEDIATE")
                    if config_for(conn, project, "reports") != config:
                        raise HTTPException(409, "配置已变化，请重新预览")
                    write_reports(conn, project, records)
                    conn.execute("UPDATE report_sync SET token=NULL, lease_until=0 WHERE project_id=?", (project,))
                    status(
                        conn, project, "reports", config, f"导入 {len(records)} 条日报"
                    )
            return {"count": len(records), "sample": snapshot[:3], "preview_id": key,
                    "latest": max((item['day'] for item in snapshot),default=None)}
        except HTTPException as exc:
            with database() as conn:
                status(conn, project, "reports", config, str(exc.detail))
            raise

    def sync_state(conn, project):
        project_settings(conn, project)
        row = conn.execute("""SELECT s.enabled, s.last_success, s.message FROM connectors c
            LEFT JOIN report_sync s USING(project_id) WHERE project_id=? AND kind='reports'""",
            (project,)).fetchone()
        return {"configured": row is not None, "enabled": bool(row and row['enabled']),
                "last_success": row['last_success'] if row else None,
                "message": (row['message'] or '') if row else '请先保存日报接口配置'}

    @app.get('/api/projects/{project}/report-sync')
    def get_sync(project: int):
        with database() as conn:
            return sync_state(conn, project)

    @app.put('/api/projects/{project}/report-sync')
    def set_sync(project: int, form: SyncSettings):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if form.enabled:
                config_for(conn, project, 'reports')
            conn.execute('''INSERT INTO report_sync(project_id,enabled) VALUES(?,?)
                ON CONFLICT(project_id) DO UPDATE SET enabled=excluded.enabled, due=0,
                token=NULL, lease_until=0 WHERE enabled<>excluded.enabled''', (project, form.enabled))
            return sync_state(conn, project)

    def sync_reports(project, automatic=False):
        token = uuid.uuid4().hex
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            config = config_for(conn, project, 'reports')
            conn.execute('INSERT OR IGNORE INTO report_sync(project_id) VALUES(?)', (project,))
            now = time.time()
            claimed = conn.execute('''UPDATE report_sync SET token=?, lease_until=?
                WHERE project_id=? AND lease_until<=? AND (?=0 OR (enabled=1 AND due<=?))''',
                (token, now + REPORT_INTERVAL, project, now, automatic, now))
            if not claimed.rowcount:
                if automatic:
                    return
                raise HTTPException(409, '日报正在同步')
        try:
            records = fetch_reports(config)
            message = f'已同步 {len(records)} 条日报'
            with database() as conn:
                conn.execute('BEGIN IMMEDIATE')
                finished = conn.execute('''UPDATE report_sync SET token=NULL, lease_until=0,
                    due=?, last_success=?, message=? WHERE project_id=? AND token=?''',
                    (time.time() + REPORT_INTERVAL, datetime.now(UTC).isoformat(), message, project, token))
                if not finished.rowcount or config_for(conn, project, 'reports') != config:
                    raise HTTPException(409, '同步设置或配置已变化，请重新同步')
                write_reports(conn, project, records)
                status(conn, project, 'reports', config, message)
            return {'count': len(records), 'latest': max((item.day for item in records), default=None), 'message': message}
        except Exception as exc:
            message = str(exc.detail) if isinstance(exc, HTTPException) else '日报同步失败'
            with database() as conn:
                conn.execute('''UPDATE report_sync SET token=NULL, lease_until=0, message=?, due=?
                    WHERE project_id=? AND token=?''', (message, time.time() + REPORT_INTERVAL, project, token))
            raise

    @app.post('/api/projects/{project}/connectors/reports/sync')
    def manual_sync(project: int):
        return sync_reports(project)

    def sync_due(stop):
        with database() as conn:
            now = time.time()
            projects = conn.execute('''SELECT project_id FROM report_sync
                WHERE enabled=1 AND due<=? AND lease_until<=?''', (now, now)).fetchall()
        for row in projects:
            if stop.is_set():
                break
            try:
                sync_reports(row['project_id'], automatic=True)
            except Exception as exc:
                logging.getLogger(__name__).warning('项目 %s 日报同步失败 (%s)', row['project_id'], type(exc).__name__)

    app.state.sync_due_reports = sync_due

    @app.get('/api/runs/{run_id}/webhook-receipts')
    def dispatches(run_id: int):
        with database() as conn:
            run = get_run(conn, run_id)
            rows = conn.execute('''SELECT d.id,d.receipt,d.version,d.target,d.approval,
                CASE WHEN d.state='发送中' AND r.lease<=? THEN '送达待核对' ELSE d.state END AS state,
                d.detail,d.started FROM webhook_dispatches d JOIN webhook_receipts r ON r.id=d.receipt
                WHERE d.run_id=? AND d.project=? ORDER BY d.id DESC''', (time.time(), run_id, run['project_id']))
            return [dict(row) | {'approval': json.loads(row['approval'])} for row in rows]

    @app.post("/api/runs/{run_id}/webhook/{version}/{action}")
    def webhook(
        run_id: int,
        version: int,
        action: Literal["preview", "send"],
        confirmation: DeliveryConfirm | None = None,
    ):
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            run = get_run(conn, run_id)
            project = run["project_id"]
            data = run["payload"]
            reviews = [r for r in data.get("reviews", []) if r["version"] == version]
            if (
                version < 1
                or len(data.get("drafts", [])) != version
                or not reviews
                or reviews[-1]["decision"] != "通过"
            ):
                raise HTTPException(409, "仅可发送审核通过的当前版本")
            config = config_for(conn, project, "drafts")
            payload = {
                "schema_version": 1,
                "event": "draft.approved",
                "project_id": project,
                "run_id": run_id,
                "version": version,
                "title": data["topic"]["title"],
                "markdown": data["drafts"][version - 1],
            }
            workspace = conn.execute("SELECT id FROM workspace").fetchone()[0]
            key = fingerprint([workspace, config.url, payload])
            previous = conn.execute('SELECT id,state FROM webhook_dispatches WHERE receipt=? ORDER BY id DESC LIMIT 1', (key,)).fetchone()
            receipt = conn.execute('SELECT sent,lease FROM webhook_receipts WHERE id=?', (key,)).fetchone()
            busy = receipt and receipt['lease'] > time.time()
            uncertain = previous and previous['state'] in ('发送中', '送达待核对') and not busy
            if action == "preview":
                state = '待发送'
                if receipt and receipt['sent']:
                    state = '已送达'
                elif busy:
                    state = '发送中'
                elif uncertain:
                    state = '送达待核对'
                return {"target": config.url, "payload": payload, "preview_id": key,
                        "checked_attempt": previous['id'] if state == '送达待核对' else None, 'state': state}
            if not confirmation or confirmation.preview_id != key:
                raise HTTPException(409, "目标或稿件已变化，请重新预览")
            conn.execute("INSERT OR IGNORE INTO webhook_receipts(id) VALUES(?)", (key,))
            if receipt and receipt['sent']:
                return {"message": "该版本已送达此接口"}
            if busy:
                raise HTTPException(409, "该版本正在发送")
            if uncertain and confirmation.checked_attempt != previous['id']:
                raise HTTPException(409, '送达待核对，请先核对接收端记录，再确认重试本次投递')
            if uncertain and previous['state'] == '发送中':
                conn.execute("UPDATE webhook_dispatches SET state='送达待核对',detail='上次发送未返回回执' WHERE id=?", (previous['id'],))
            conn.execute(
                "UPDATE webhook_receipts SET lease=? WHERE id=?",
                (time.time() + 120, key),
            )
            dispatch = conn.execute('''INSERT INTO webhook_dispatches(receipt,project,run_id,version,target,approval,state,detail)
                VALUES(?,?,?,?,?,?,'发送中','已核验此版本的审核记录')''',
                (key, project, run_id, version, config.url, json.dumps(reviews[-1], ensure_ascii=False))).lastrowid
        try:
            connections.public_endpoint(config.url)
            headers = connections.api_headers(config.token_alias) or {}
            with httpx.stream(
                "POST",
                config.url,
                json=payload,
                headers={**headers, "Idempotency-Key": key},
                timeout=12,
                follow_redirects=False,
            ) as response:
                response.raise_for_status()
            message = f"版本 {version} 已送达（HTTP {response.status_code}）"
            sent = 1
            outcome = '已送达'
        except (httpx.HTTPError, HTTPException) as exc:
            message = (
                str(exc.detail)
                if isinstance(exc, HTTPException)
                else (
                    f"接收端返回 HTTP {exc.response.status_code}"
                    if isinstance(exc, httpx.HTTPStatusError)
                    else "未收到确认，请核对接收端记录"
                )
            )
            sent = 0
            uncertain_response = isinstance(exc, httpx.RequestError) or (isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code >= 500)
            outcome = '送达待核对' if uncertain_response else '发送失败'
        with database() as conn:
            conn.execute('UPDATE webhook_dispatches SET state=?,detail=? WHERE id=?', (outcome,message,dispatch))
            conn.execute(
                """UPDATE webhook_receipts SET sent=max(sent,?),
                lease=CASE WHEN (SELECT max(id) FROM webhook_dispatches WHERE receipt=?)=? THEN 0 ELSE lease END
                WHERE id=?""", (sent, key, dispatch, key)
            )
            status(conn, project, "drafts", config, message)
        if not sent:
            raise HTTPException(502, message)
        return {"message": message}

    @app.post("/api/projects/{project}/connectors/feishu/push")
    def push_feishu(project: int, form: FeishuPushForm):
        with database() as conn:
            settings = project_settings(conn, project)
            config = config_for(conn, project, "feishu")
            proj_row = conn.execute("SELECT name FROM projects WHERE id=?", (project,)).fetchone()
            proj_name = proj_row["name"] if proj_row else f"项目 #{project}"
            today = datetime.now(UTC).strftime("%Y-%m-%d")

            if form.kind == "test":
                title = f"🟢 工作台飞书通知已连通 · {proj_name}"
                color = "green"
                body = (
                    f"**项目**：{proj_name}\n"
                    f"**时间**：{datetime.now(UTC).strftime('%Y-%m-%d %H:%M UTC')}\n"
                    "---\n"
                    "后续可在「选题库」一键推送今日精选短名单，或在「发布台」推送第 1/3/7 天单期复盘与跨平台周报卡片。"
                )
            elif form.kind == "daily_topics":
                board_data = reader_signals.board(conn, project, today, settings)
                shortlist = board_data.get("shortlist") or []
                locked = board_data.get("locked")
                title = f"📋 今日精选选题短名单 · {proj_name}（{today}）"
                color = "blue"
                chunks = []
                locked_items = locked if isinstance(locked, list) else ([locked] if isinstance(locked, dict) else [])
                for locked_item in locked_items:
                    if isinstance(locked_item, dict) and locked_item.get("problem"):
                        chunks.append(f"🔒 **今日已锁选题**：{locked_item['problem']}")
                if not shortlist:
                    chunks.append("当前滚动窗口内暂无候选选题，请先通过四维采集或导入补充作品与评论信号。")
                for idx, item in enumerate(shortlist, 1):
                    plan = item.get("action_plan") or {}
                    viability_obj = plan.get("viability") or {}
                    viability = viability_obj.get("grade") or viability_obj.get("label") or "待评估"
                    pillar = plan.get("pillar") or "通用栏目"
                    what_to_do = plan.get("what_to_make") or plan.get("what_to_do") or item.get("payoff") or ""
                    chunks.append(
                        f"**{idx}. {item['problem']}**\n"
                        f"栏目：`{pillar}` ｜ 诊断：{viability} ｜ 依据：{len(item.get('evidence') or [])} 条\n"
                        f"切入建议：{item.get('hook') or '直击痛点开场'}\n"
                        f"核心表达：{what_to_do}"
                    )
                body = "\n---\n".join(chunks)
            elif form.kind == "post_review" and form.post_id is not None:
                posts = publishing.load_posts(conn, project, form.post_id)
                if not posts:
                    raise HTTPException(404, "找不到该发布任务")
                post = posts[0]
                title = f"📊 单期发布与复盘快报 · 《{post['title'][:36]}》"
                color = "wathet"
                lines = []
                for t in post["targets"]:
                    pname = publishing.PLATFORM_LABELS.get(t["platform"], t["platform"])
                    st = {"published": "已发布", "pending": "待发布", "failed": "失败"}.get(t["status"], t["status"])
                    metrics = t.get("metrics") or []
                    if metrics:
                        m = metrics[-1]
                        rate = f"{round(m['engagements'] / m['views'] * 100, 2)}%" if m["views"] > 0 else "—"
                        lines.append(f"- **{pname} · {t['account']}**（{st}）：播放/阅读 `{m['views']}`，互动 `{m['engagements']}`（互动率 {rate}）")
                    else:
                        lines.append(f"- **{pname} · {t['account']}**（{st}）：暂无作品表现采样")
                body = "\n".join(lines) or "暂无目标账号记录"
            else:
                report = publishing.compute_weekly_review(conn, project, days=form.days)
                title = f"📈 近 {report['days']} 天跨平台复盘周报 · {proj_name}"
                color = "orange" if report["due_checkpoints"] else "green"
                rate_str = f"{report['overall_engagement_rate']}%" if report["overall_engagement_rate"] is not None else "—"
                head = (
                    f"**已发作品**：{report['published_posts']} 期 ｜ "
                    f"**累计播放/阅读**：{report['total_views']} ｜ "
                    f"**累计互动**：{report['total_engagements']}（综合互动率 {rate_str}）\n"
                    f"**核心洞察**：{report['insight']}"
                )
                plat_lines = [
                    f"- **{p['name']}**：{p['works']} 篇，播放 `{p['views']}`（占 {p['share_pct']}%），互动率 `{p['engagement_rate']}%`"
                    for p in report["by_platform"]
                ]
                due_lines = [
                    f"- 《{d['title'][:20]}》 {d['platform_name']}·{d['account']} 待补 {'/'.join(d['missing'])} 采样"
                    for d in report["due_checkpoints"][:5]
                ]
                chunks = [head]
                if plat_lines:
                    chunks.append("**各平台表现分布**\n" + "\n".join(plat_lines))
                if due_lines:
                    chunks.append("⏰ **待回填第 1/3/7 天复盘窗口**\n" + "\n".join(due_lines))
                body = "\n---\n".join(chunks)

        try:
            result = send_feishu_webhook(
                config.url, title, body, color=color, token_alias=config.token_alias
            )
            with database() as conn:
                status(conn, project, "feishu", config, result["message"])
            return {**result, "title": title}
        except HTTPException as exc:
            with database() as conn:
                status(conn, project, "feishu", config, str(exc.detail))
            raise
