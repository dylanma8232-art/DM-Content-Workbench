import base64
import csv
import io
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import account_reporting
import account_routes
import integrations
import publishing
import connections
import content_media
import subprocess
import extraction
from backup import copy_database, workspace_path
from analysis import recommendations
from collection import mount_collection
import collection_tasks
import processing_settings
import online_libraries
import notion_delivery
import notion_kb
import source_routes
import workbench_library
from workbench_library import matching_sentence, topic_rows
import workflow_engine
import service_credentials
import draft_archive
import reader_signals
import peer_report
import stage_bots
import updater
from references import mount_references

ROOT = Path(__file__).resolve().parent


@asynccontextmanager
async def lifespan(application):
    with database() as conn:
        initialize(conn)
        workbench_library.initialize_run_indexes(conn)
    stop = threading.Event()
    worker = threading.Thread(target=schedule, args=(stop,), daemon=True)
    def schedule_reports():
        while not stop.wait(integrations.REPORT_POLL):
            try:
                application.state.sync_due_reports(stop)
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning('日报调度失败 (%s)', type(exc).__name__)

    report_worker = threading.Thread(target=schedule_reports, daemon=True)
    update_worker = updater.start_daily_scheduler(stop, ROOT, data_directory, database)
    worker.start()
    report_worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
        report_worker.join(timeout=1)
        update_worker.join(timeout=1)


app = FastAPI(title="DM-内容工作台", lifespan=lifespan)

DEFAULT_ALLOWED_HOSTS = {"127.0.0.1", "localhost", "[::1]", "testserver"}


def _configured_hosts() -> set[str]:
    extra = {h.strip().lower() for h in os.environ.get("DM_ALLOWED_HOSTS", "").split(",") if h.strip()}
    return DEFAULT_ALLOWED_HOSTS | extra


@app.middleware("http")
async def host_and_auth_guard(request: Request, call_next):
    raw_host = request.headers.get("host", "").strip().lower()
    if raw_host.startswith("["):
        host_only = raw_host.split("]")[0] + "]" if "]" in raw_host else raw_host
    else:
        host_only = raw_host.split(":")[0]
    allowed = _configured_hosts()
    if "*" not in allowed and host_only not in allowed and raw_host not in allowed:
        return PlainTextResponse("Invalid host header", status_code=400)

    basic_cfg = os.environ.get("DM_BASIC_AUTH", "").strip()
    path = request.url.path
    if basic_cfg and ":" in basic_cfg and path not in ("/health", "/api/notion-kb/oauth/callback"):
        auth_header = request.headers.get("authorization", "")
        is_bot_bearer = (
            (path.startswith("/api/stage-bots/") or bool(re.match(r"^/api/projects/\d+/bots(?:/|$)", path)))
            and auth_header.lower().startswith("bearer ")
        )
        if not is_bot_bearer:
            expected_user, expected_pass = basic_cfg.split(":", 1)
            ok = False
            if auth_header.lower().startswith("basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                    if ":" in decoded:
                        got_user, got_pass = decoded.split(":", 1)
                        ok = secrets.compare_digest(got_user, expected_user) and secrets.compare_digest(got_pass, expected_pass)
                except Exception:
                    ok = False
            if not ok:
                return PlainTextResponse(
                    "需要访问口令",
                    status_code=401,
                    headers={"WWW-Authenticate": 'Basic realm="DM-Content-Workbench"'},
                )
    return await call_next(request)


@app.get("/health")
def health():
    return {"ready": True}


def data_directory():
    with workspace_path() as (folder, _):
        return folder


@contextmanager
def database():
    with workspace_path() as (folder, _):
        if not folder.is_dir():
            raise RuntimeError('已配置的数据目录不可用，请检查磁盘挂载')
        conn = sqlite3.connect(folder / "workbench.sqlite3", timeout=10)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        try:
            with conn:
                conn.execute("""CREATE TABLE IF NOT EXISTS runs (
                    id INTEGER PRIMARY KEY, name TEXT NOT NULL, stage INTEGER NOT NULL,
                    payload TEXT NOT NULL, created TEXT DEFAULT CURRENT_TIMESTAMP)""")
                yield conn
        finally:
            conn.close()


class StorageLocation(BaseModel):
    directory: str = Field(min_length=1, max_length=2048)


def storage_destination(directory):
    path = Path(directory.strip()).expanduser()
    if not path.is_absolute():
        raise HTTPException(422, '请输入运行工作台的电脑上的绝对目录路径')
    try:
        destination = path.resolve()
        if destination.is_relative_to((ROOT / 'web').resolve()):
            raise HTTPException(422, '数据不能存放在公开的网页目录中')
        return destination
    except (OSError, ValueError) as exc:
        raise HTTPException(422, '无法解析数据目录') from exc


@app.put('/api/storage')
def set_storage(form: StorageLocation):
    destination = storage_destination(form.directory)
    try:
        with workspace_path(exclusive=True) as (current, registry):
            if destination != current:
                copy_database(current / 'workbench.sqlite3', destination / 'workbench.sqlite3')
                registry.execute('INSERT OR REPLACE INTO location VALUES(1,?)', (str(destination),))
    except FileExistsError as exc:
        raise HTTPException(409, '该目录已有同名数据库，请选择新的目录') from exc
    except (OSError, ValueError, sqlite3.Error) as exc:
        raise HTTPException(422, '无法复制或验证数据库，请检查路径、磁盘空间与写入权限') from exc
    return {'saved': True, 'storage': 'local'}


class ImportForm(BaseModel):
    project_id: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=100)
    filename: str = Field(max_length=255)
    format: Literal["csv", "json", "txt", "md"]
    content: str = Field(min_length=1, max_length=1000000)
    body_field: str = Field(default="body", max_length=100)
    title_field: str = Field(default="title", max_length=100)
    min_length: int = Field(default=1, ge=1, le=10000)
    focus: str = Field(default="", max_length=200)
    extracted_from: Literal["pdf", "media", "image"] | None = None


class CandidateStrategy(BaseModel):
    profile: Literal['资讯跟进','工具实测','教程案例']
    decision: Literal['可以写','先补证据','暂存']
    angle: str = Field(min_length=1, max_length=500)
    gap: str = Field(default='', max_length=500)


class Action(BaseModel):
    strategy: CandidateStrategy | None = None
    reader_question: str = Field(default='', max_length=500)
    hypothesis: str = Field(default='', max_length=500)
    contribution: str = Field(default='', max_length=500)
    main_metric: Literal['阅读／播放','互动',''] = ''
    stage: int = Field(ge=1, le=4)
    topic_id: int | None = None
    candidate_key: str | None = Field(default=None, max_length=100)
    title: str = Field(default="", max_length=200)
    engine: Literal["local", "model"] = "local"
    audience: str = Field(default="", max_length=200)
    style: str = Field(default="文章", max_length=100)
    target_words: int | None = Field(default=None, ge=100, le=10000)
    writing_requirements: str | None = Field(default=None, max_length=4000)
    outline: str | None = Field(default=None, max_length=4000)
    generation_max_tokens: int | None = Field(default=None, ge=256, le=8000)


class Edit(BaseModel):
    content: str = Field(min_length=1, max_length=1000000)
    version: int = Field(ge=1)


def parse_materials(form):
    content = form.content.lstrip("\ufeff")
    body_field, title_field = form.body_field, form.title_field
    if form.format in ("md", "txt"):
        rows = [{"body": content, "title": form.filename or form.name}]
        body_field, title_field = "body", "title"
    else:
        try:
            rows = (
                list(csv.DictReader(io.StringIO(content), strict=True))
                if form.format == "csv"
                else json.loads(content)
            )
        except (ValueError, csv.Error) as exc:
            raise HTTPException(422, "文件格式无法解析，请检查内容或格式选择") from exc
    if (
        not isinstance(rows, list)
        or not 1 <= len(rows) <= 2000
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise HTTPException(422, "请输入含 1 至 2000 条对象记录的文件")
    if not any(body_field in row for row in rows):
        raise HTTPException(422, "未找到正文字段，请核对列名")
    return [
        {
            "id": index,
            "title": str(row.get(title_field) or f"素材 {index}"),
            "body": row.get(body_field) if isinstance(row.get(body_field), str) else "",
            "raw": row,
        }
        for index, row in enumerate(rows, 1)
    ]


def get_run(conn, run_id):
    row = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "找不到这次运行")
    return {**dict(row), "payload": json.loads(row["payload"])}


def persist(conn, run):
    conn.execute(
        "UPDATE runs SET stage=?, payload=? WHERE id=?",
        (run["stage"], json.dumps(run["payload"], ensure_ascii=False), run["id"]),
    )
    notion_delivery.enqueue_snapshot(conn, run)
    return run


def initialize(conn):
    if not conn.in_transaction:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
    account_reporting.initialize(conn)
    integrations.initialize(conn)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS projects(id INTEGER PRIMARY KEY, name TEXT UNIQUE, settings TEXT)"
    )
    conn.execute("INSERT OR IGNORE INTO projects VALUES(1,'默认项目','{}')")
    reader_signals.initialize(conn)
    stage_bots.initialize(conn)
    conn.execute('''CREATE TABLE IF NOT EXISTS variant_requests (
        source_id INTEGER NOT NULL, request_key TEXT NOT NULL, source_version INTEGER NOT NULL,
        variant_id INTEGER NOT NULL, PRIMARY KEY(source_id, request_key))''')
    publishing.initialize(conn)
    collection_tasks.initialize(conn)
    if "project_id" not in [
        row["name"] for row in conn.execute("PRAGMA table_info(runs)")
    ]:
        conn.execute(
            "ALTER TABLE runs ADD COLUMN project_id INTEGER NOT NULL DEFAULT 1"
        )
    source_routes.initialize(conn)
    workbench_library.initialize_material_index(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS workspace(id TEXT PRIMARY KEY)")
    account_routes.initialize(conn)
    conn.execute("""CREATE TABLE IF NOT EXISTS batches (
        id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, source_id INTEGER, run_id INTEGER,
        name TEXT NOT NULL, received INTEGER, added INTEGER, updated INTEGER, duplicates INTEGER,
        error TEXT, created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)""")
    conn.execute("CREATE INDEX IF NOT EXISTS batches_project ON batches(project_id,id)")
    if not conn.execute("SELECT id FROM workspace").fetchone():
        conn.execute("INSERT INTO workspace VALUES(?)", (uuid.uuid4().hex,))
    conn.execute("CREATE TABLE IF NOT EXISTS onboarding (id INTEGER PRIMARY KEY CHECK(id=1), project_id INTEGER NOT NULL)")
    conn.execute("""INSERT OR IGNORE INTO onboarding SELECT 1, 1 WHERE
                  EXISTS(SELECT 1 FROM runs) OR EXISTS(SELECT 1 FROM sources) OR
                  EXISTS(SELECT 1 FROM projects WHERE id<>1 OR settings<>'{}')""")
    notion_delivery.initialize(conn)
    notion_kb.initialize(conn)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS generating(run_id INTEGER PRIMARY KEY, owner TEXT, expires REAL)"
    )


class Project(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class Rules(BaseModel):
    model_config = ConfigDict(extra='ignore')
    landing_view: Literal['overview', 'topics'] = 'overview'
    niche_name: str = Field(default='', max_length=120)
    content_pillars: str = Field(default='实用方法与工具, 热议话题拆解, 痛点加解法', max_length=500)
    signal_window_days: int = Field(default=7, ge=1, le=30)
    preferred_angles: str = Field(default='', max_length=1000)
    avoid_angles: str = Field(default='', max_length=1000)
    focus: str = Field(default="", max_length=200)
    min_length: int = Field(default=1, ge=1, le=10000)
    audience: str = Field(default="", max_length=200)
    style: str = Field(default="文章", max_length=100)
    notion_database: str = Field(default="", max_length=100)
    topics: str = Field(default="", max_length=500)
    dedup_mode: Literal['exact', 'similar', 'off'] = 'exact'
    dedup_threshold: float = Field(default=.85, ge=.7, le=.99)
    exclude_terms: str = Field(default='', max_length=2000)
    remove_links: bool = False
    require_source_url: bool = False
    exclude_title_terms: str = Field(default='', max_length=2000)
    exclude_official_news: bool = True
    official_terms: str = Field(default='正式宣布, 战略合作, 官方公告, 版本更新日志, 融资消息, 盛大开启', max_length=2000)
    recent_collision_days: int = Field(default=14, ge=0, le=90)
    collision_threshold: float = Field(default=.55, ge=.3, le=.95)
    analysis_engine: Literal['evidence', 'model'] = 'evidence'
    evidence_count: int = Field(default=3, ge=1, le=5)
    analysis_max_tokens: int = Field(default=2000, ge=256, le=8000)
    signal_cluster_threshold: float = Field(default=.55, ge=0.0, le=.95)
    heat_weight: Literal['balanced', 'pain_first', 'heat_first', 'ai_practical'] = 'balanced'
    min_engagement_likes: int = Field(default=0, ge=0, le=1000000)
    topic_limit: int = Field(default=10, ge=1, le=20)
    daily_topic_limit: int = Field(default=3, ge=1, le=5)
    min_topic_sources: int = Field(default=1, ge=1, le=10)
    ai_handoff_rules: str = Field(
        default=(
            '1. 前5秒/首图禁抛专业术语，必须先说普通人能感知的具体结果或痛点；\n'
            '2. 遇到技术概念必须配一句大白话生活比喻，确保零基础观众看懂；\n'
            '3. 一期只解决1个核心卡点、最多拆3步操作，砍掉冗长背景科普；\n'
            '4. 严格基于交接包内的原帖图文OCR/视频转写事实制作，未提及的细节绝不凭空编造；\n'
            '5. 严禁使用“赋能、闭环、颠覆性、总而言之、让我们深入探讨”等AI套话；\n'
            '6. 结尾必须给出一页可直接截图保存的步骤/避坑速查卡，拉升收藏率。'
        ),
        max_length=3000,
    )
    target_words: int = Field(default=1200, ge=100, le=10000)
    writing_requirements: str = Field(default='', max_length=4000)
    outline: str = Field(default='', max_length=4000)
    generation_max_tokens: int = Field(default=2000, ge=256, le=8000)
    archive_library_id: int | None = Field(default=None, ge=1)


class SetupForm(BaseModel):
    directory: str | None = Field(default=None, min_length=1, max_length=2048)
    platform: str = Field(default='',max_length=80)
    source_address: str = Field(default='',max_length=2000)
    source_kind: Literal['rss','web','api','notion'] = 'rss'
    minutes: int = Field(default=0,ge=0,le=43200)
    name: str = Field(min_length=1,max_length=100)
    audience: str = Field(default='',max_length=200)
    style: str = Field(default='文章',max_length=100)
    collection: collection_tasks.TaskForm | None = None


@app.get('/api/setup')
def setup_status():
    with database() as conn:
        setup = conn.execute('SELECT project_id FROM onboarding WHERE id=1').fetchone()
    return {'complete':setup is not None,'project_id':setup['project_id'] if setup else 1}


@app.post('/api/setup')
def complete_setup(form:SetupForm):
    name=form.name.strip()
    if not name:
        raise HTTPException(422,'请填写项目名称')
    replica = None
    try:
        # Hold the workspace lock through both setup and the registry commit.
        with workspace_path(exclusive=True) as (current, registry):
            source = current / 'workbench.sqlite3'
            with closing(sqlite3.connect(source)) as conn:
                existing = conn.execute('SELECT project_id FROM onboarding WHERE id=1').fetchone()
            if existing:
                return {'project_id': existing[0], 'created': False}
            destination = storage_destination(form.directory) if form.directory else current
            if destination != current:
                target = destination / source.name
                copy_database(source, target)
                replica = target
                registry.execute('INSERT OR REPLACE INTO location VALUES(1,?)', (str(destination),))
            with closing(sqlite3.connect(replica or source)) as conn, conn:
                conn.row_factory = sqlite3.Row
                project_id = create_setup(conn, form, name)
    except Exception as exc:
        if replica is not None:
            replica.unlink(missing_ok=True)
        if isinstance(exc, FileExistsError):
            raise HTTPException(409, '该目录已有同名数据库，请选择新的目录') from exc
        if isinstance(exc, (OSError, ValueError, sqlite3.Error)):
            raise HTTPException(422, '初始化失败，请检查数据目录和写入权限') from exc
        raise
    return {'project_id': project_id, 'created': True}


def create_setup(conn, form, name):
    conn.execute('BEGIN IMMEDIATE')
    if form.source_address.strip() and not form.platform.strip():
        raise HTTPException(422, '请填写首个采集平台名称')
    rules = Rules(audience=form.audience, style=form.style.strip() or '文章')
    existing = conn.execute('SELECT id,settings FROM projects WHERE name=?', (name,)).fetchone()
    if existing:
        project_id = existing['id']
        if existing['settings'] == '{}':
            conn.execute('UPDATE projects SET settings=? WHERE id=?', (rules.model_dump_json(), project_id))
    else:
        project_id = conn.execute('INSERT INTO projects(name,settings) VALUES(?,?)', (name, rules.model_dump_json())).lastrowid
    if form.collection is not None:
        collection_tasks.insert_task(conn, project_id, form.collection)
    if form.source_address.strip():
        conn.execute('''INSERT INTO sources(project_id,name,platform,kind,address,minutes,title_field,body_field)
            VALUES(?,?,?,?,?,?,?,?)''', (project_id, form.platform.strip(), form.platform.strip(),
            form.source_kind, form.source_address.strip(), form.minutes,
            'Name' if form.source_kind == 'notion' else 'title',
            'Body' if form.source_kind == 'notion' else 'body'))
    conn.execute('INSERT INTO onboarding VALUES(1,?)', (project_id,))
    return project_id


def project_settings(conn, project_id):
    row = conn.execute(
        "SELECT settings FROM projects WHERE id=?", (project_id,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "项目不存在")
    return Rules(**json.loads(row["settings"])).model_dump()


@app.get("/api/projects")
def projects():
    with database() as conn:
        return [
            {
                "id": row["id"],
                "name": row["name"],
                "settings": project_settings(conn, row["id"]),
            }
            for row in conn.execute("SELECT * FROM projects")
        ]


@app.post("/api/projects")
def add_project(project: Project):
    with database() as conn:
        try:
            return {
                "id": conn.execute(
                    "INSERT INTO projects(name,settings) VALUES(?,?)",
                    (project.name, "{}"),
                ).lastrowid
            }
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "已有同名项目") from exc


@app.put("/api/projects/{project_id}")
def save_rules(project_id: int, rules: Rules):
    if rules.notion_database:
        rules.notion_database = connections.database_id(rules.notion_database)
        connections.notion("GET", "databases/" + rules.notion_database)
    with database() as conn:
        project_settings(conn, project_id)
        if rules.archive_library_id is not None:
            online_libraries._schema(conn)
            online_libraries._load(conn, project_id, rules.archive_library_id)
        conn.execute(
            "UPDATE projects SET settings=? WHERE id=?",
            (rules.model_dump_json(), project_id),
        )
    return rules


class AnglePreview(BaseModel):
    run_id: int | None = Field(default=None, ge=1)
    preferred_angles: str = Field(default='', max_length=1000)
    avoid_angles: str = Field(default='', max_length=1000)


@app.post('/api/projects/{project_id}/angle-preview')
def preview_angles(project_id: int, form: AnglePreview):
    with database() as conn:
        project_settings(conn, project_id)
        row = conn.execute('SELECT id,name,payload FROM runs WHERE project_id=? AND stage>=3 '
                           'AND (? IS NULL OR id=?) ORDER BY id DESC LIMIT 1',
                           (project_id, form.run_id, form.run_id)).fetchone()
        if row is None:
            raise HTTPException(404, '请先选择本项目中已完成分析的批次')
        data = json.loads(row['payload'])
        candidates = data.get('recommendations') or []
        config = {**data['config'], **form.model_dump(exclude={'run_id'})}
        entries = []
        for item in candidates:
            title = item['title']
            matches = workflow_engine.angle_matches(title, config)
            prior = workflow_engine.angle_matches(title, data['config'])
            delta = 2 * (bool(matches[0]) - bool(matches[1]))
            base = item.get('score', 0)
            if 'score' in item:
                base -= 2 * (bool(prior[0]) - bool(prior[1]))
            entries.append({'title': title, 'matches': matches, 'score': base + delta})
        return {'run_id': row['id'], 'name': row['name'],
                'candidates': sorted(entries, key=lambda entry: -entry['score'])}


def insert_run(conn, name, config, materials, **extra):
    defaults = project_settings(conn, config.get("project_id", 1))
    payload = {"config": {**defaults, **config}, "materials": materials, **extra}
    cursor = conn.execute(
        "INSERT INTO runs(name,stage,payload,project_id) VALUES(?,1,?,?)",
        (name, json.dumps(payload, ensure_ascii=False), config.get("project_id", 1)),
    )
    run = get_run(conn, cursor.lastrowid)
    notion_delivery.enqueue_snapshot(conn, run)
    return run


def clean(materials, minimum):
    config = minimum if isinstance(minimum, dict) else {'min_length': minimum}
    return workflow_engine.clean(materials, config)


class CleanDecisions(BaseModel):
    reviewed: bool = False
    revision: int = Field(default=0, ge=0)
    decisions: dict[int, Literal['keep', 'exclude', 'auto']] = Field(max_length=2000)


@app.put('/api/runs/{run_id}/cleaning')
def update_cleaning(run_id: int, form: CleanDecisions):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        run = get_run(conn, run_id)
        data = run['payload']
        if run['stage'] != 2:
            raise HTTPException(409, '仅可在分析前调整清洗结果；后续阶段请新建重算批次')
        if form.revision != data.get('cleaning_revision', 0):
            raise HTTPException(409, '清洗结果已变化，请重新打开再修改')
        ids = {item['id'] for item in data['materials']}
        if not set(form.decisions) <= ids:
            raise HTTPException(422, '清洗决定包含不存在的素材编号')
        decisions = dict(data['config'].get('manual_decisions') or {})
        for ident, decision in form.decisions.items():
            decisions.pop(str(ident), None)
            decisions.pop(ident, None)
            if decision != 'auto':
                decisions[str(ident)] = decision
        data['config']['manual_decisions'] = decisions
        data['cleaned'] = clean(data['materials'], data['config'])
        data['cleaning_revision'] = form.revision + 1
        data['cleaning_reviewed'] = form.reviewed
        return persist(conn, run)


class LinkPreview(BaseModel):
    url: str = Field(min_length=1, max_length=4000)


@app.post('/api/import-link-preview')
def preview_link(form: LinkPreview):
    item = connections.single_link(form.url)
    if len(json.dumps([item], ensure_ascii=False)) > 1000000:
        raise HTTPException(422, '网页正文超过单次导入上限，请分段导入')
    return item


@app.post("/api/import-preview")
def preview_import(form: ImportForm):
    rows = clean(parse_materials(form), form.min_length)
    return {
        "总数": len(rows),
        "保留": sum(row["reason"] == "保留" for row in rows),
        "前五条": rows[:5],
    }


@app.middleware("http")
async def local_writes(request: Request, call_next):
    if request.method in ("POST", "PUT", "PATCH", "DELETE") and request.headers.get("origin") not in (
        None,
        str(request.base_url).rstrip("/"),
    ):
        return PlainTextResponse("跨来源写入已拒绝", status_code=403)
    response = await call_next(request)
    if request.url.path == '/' or request.url.path.endswith(('.html', '.js', '.css')):
        response.headers['Cache-Control'] = 'no-cache, must-revalidate'
    return response


@app.get("/api/projects/{project_id}/overview")
def overview(project_id: int):
    with database() as conn:
        conn.execute("BEGIN")
        project_settings(conn, project_id)
        rows = conn.execute(
            """
            SELECT id, name, stage, created,
                   json_extract(payload, '$.parent') AS parent,
                   json_extract(payload, '$.derivation') AS derivation,
                   json_extract(payload, '$.cleaning_reviewed') AS cleaning_reviewed,
                   json_extract(payload, '$.topic.title') AS topic,
                   json_extract(payload, '$.config.format') AS format,
                   CASE WHEN json_extract(payload, '$.config.format')='collection' THEN
                       (SELECT json_group_array(DISTINCT source.id)
                          FROM json_each(runs.payload, '$.materials') AS material
                          JOIN runs AS source ON source.id=json_extract(material.value, '$.provenance.run_id')
                           AND source.project_id=runs.project_id AND source.id<runs.id)
                   END AS source_ids,
                   json_array_length(payload, '$.drafts') AS versions,
                   json_array_length(payload, '$.insights') AS insights,
                   json_array_length(payload, '$.materials') AS materials,
                   (SELECT count(*) FROM json_each(json_extract(runs.payload,'$.cleaned'))
                    WHERE json_extract(value,'$.reason')='保留') AS kept,
                   json_array_length(payload, '$.recommendations') AS candidates,
                   (SELECT json_extract(value,'$.decision') FROM json_each(json_extract(runs.payload,'$.reviews'))
                    WHERE json_extract(value,'$.version')=json_array_length(runs.payload,'$.drafts')
                    ORDER BY key DESC LIMIT 1) AS review
              FROM runs WHERE project_id = ? ORDER BY id DESC
        """,
            (project_id,),
        ).fetchall()
        sources_summary = conn.execute(
            """
            SELECT id, name, kind, status, minutes FROM sources
             WHERE project_id = ? ORDER BY id DESC
        """,
            (project_id,),
        ).fetchall()
        conflicts = conn.execute(
            """
            SELECT runs.id, runs.name, COUNT(*) AS count FROM outbox
              JOIN runs ON runs.id = outbox.run_id
             WHERE runs.project_id = ? AND outbox.state = '待处理'
             GROUP BY runs.id ORDER BY runs.id DESC
        """,
            (project_id,),
        ).fetchall()
        batches = conn.execute("""SELECT * FROM batches WHERE project_id=?
                               ORDER BY id DESC LIMIT 8""", (project_id,)).fetchall()
        collection_actions = conn.execute("""SELECT id,platform,mode,query,status,collector_label,
            CASE WHEN status='browser' THEN ? ELSE last_error END AS message FROM collection_tasks
            WHERE project_id=? AND status IN ('browser','failed') ORDER BY id DESC""",
            (collection_tasks.PLUGIN_PENDING, project_id)).fetchall()
        publish_failures = conn.execute("""SELECT t.id,t.account,t.platform,p.title,p.id AS post_id
            FROM publishing_targets t JOIN publishing_posts p ON p.id=t.post_id
            WHERE p.project_id=? AND t.status='failed' ORDER BY t.id DESC""", (project_id,)).fetchall()
        failures = conn.execute("""SELECT b.name,b.source_id,b.error FROM batches AS b
            JOIN sources s ON s.id=b.source_id AND s.project_id=b.project_id
            WHERE b.project_id=? AND b.error IS NOT NULL AND b.source_id IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM batches AS newer WHERE newer.project_id=b.project_id
                            AND newer.source_id=b.source_id AND newer.id>b.id)""", (project_id,)).fetchall()
    counts = [0] * 5
    runs = [dict(row) for row in rows]
    for run in runs:
        counts[run['stage'] - 1] += 1
        run['source_ids'] = json.loads(run['source_ids'] or '[]')
    return {
        "runs": runs,
        "by_stage": counts,
        "sources": [dict(row) for row in sources_summary],
        "conflicts": [dict(row) for row in conflicts],
        "batches": [dict(row) for row in batches],
        "failures": [dict(row) for row in failures],
        "collection_actions": [dict(row) for row in collection_actions],
        "publish_failures": [dict(row) for row in publish_failures],
    }


@app.get("/api/runs")
def history(project_id: int = 1):
    with database() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id,name,stage,created FROM runs WHERE project_id=? ORDER BY id DESC",
                (project_id,),
            )
        ]


@app.post("/api/import-extract")
def extract_file(file: UploadFile):
    filename = Path(file.filename or "").name
    suffix = Path(filename).suffix.lower()
    image = suffix in {'.png', '.jpg', '.jpeg', '.webp'}
    if not image and suffix not in extraction.MEDIA and suffix != '.pdf':
        raise HTTPException(422, '请选择图片、PDF 或支持的音视频文件')
    limit = content_media.IMAGE_LIMIT if image else (25_000_000 if suffix in extraction.MEDIA else 10_000_000)
    content = file.file.read(limit + 1)
    if not content or len(content) > limit:
        raise HTTPException(422, f"文件为空或超过 {limit // 1_000_000} MB")
    if image:
        try:
            body = content_media.ocr_image(content, time.monotonic() + 40)
        except ValueError as exc:
            raise HTTPException(422, '图片格式无效，请选择 PNG、JPEG 或 WebP') from exc
        except (RuntimeError, OSError, subprocess.SubprocessError, TimeoutError) as exc:
            raise HTTPException(422, '图片识字失败，请检查本机 OCR 工具和语言包') from exc
        if not body.strip():
            raise HTTPException(422, '图片中未识别到文字')
        return {'type': 'image', 'content': json.dumps([{'title': filename, 'body': body}], ensure_ascii=False)}
    if suffix == ".pdf":
        rows = extraction.pdf_rows(content)
        rows = [
            {**row, "title": f"{filename} · 第 {row['page']} 页"}
            for row in rows
            if row["body"]
        ]
    else:
        speech = extraction.transcript(content, suffix, with_segments=True)
        rows = [{"title": filename, "body": speech["text"], "content_level": "transcript",
                 "segments": speech["segments"], "language": speech["language"]}]
    if not rows or not all(
        isinstance(row["body"], str) and row["body"].strip() for row in rows
    ):
        raise HTTPException(
            422, "未提取到正文。扫描 PDF 请先 OCR，音视频请检查是否有人声"
        )
    material = json.dumps(rows, ensure_ascii=False)
    if len(material) > 1_000_000:
        raise HTTPException(422, "提取结果超过 100 万字符，请分段导入")
    return {"content": material, "type": "pdf" if suffix == ".pdf" else "media"}


@app.post("/api/runs", status_code=201)
def create(form: ImportForm):
    materials = parse_materials(form)
    with database() as conn:
        run = insert_run(
            conn, form.name, form.model_dump(exclude={"content"}), materials
        )
        conn.execute("""INSERT INTO batches(project_id,run_id,name,received,added,updated,duplicates)
            VALUES(?,?,?,?,?,0,0)""", (form.project_id,run['id'],form.filename or form.name,len(materials),len(materials)))
        # Bridge single-link / social imports (with url, platform, or reader_comments) into the daily topic board
        social_mats = [
            mat for mat in materials
            if isinstance(mat.get("raw"), dict)
            and (mat["raw"].get("url") or mat["raw"].get("platform") or mat["raw"].get("reader_comments"))
        ]
        if social_mats:
            reader_signals.initialize(conn)
            for mat in social_mats:
                raw = mat["raw"]
                platform = str(raw.get("platform") or "link").strip() or "link"
                lane = str(raw.get("signal_lane") or "ai_material").strip() or "ai_material"
                record = {
                    **raw,
                    "title": raw.get("title") or mat.get("title") or "",
                    "body": raw.get("body") or mat.get("body") or "",
                    "url": raw.get("url") or "",
                }
                if record["title"] or record["body"]:
                    try:
                        reader_signals.ingest_work_signal(
                            conn, form.project_id, lane, platform, record, run_id=run["id"], material_id=mat["id"]
                        )
                        if record.get("reader_comments"):
                            reader_signals.ingest_comments(conn, form.project_id, lane, record)
                    except Exception:
                        pass
        return run


def copy_materials(run):
    data = run['payload']
    source = data['config'].get('filename') or run['name']
    return [{**item, 'provenance': item.get('provenance') or {
        'run_id': run['id'], 'material_id': item['id'], 'source': source, 'title': item['title']
    }} for item in data['materials']]


@app.post("/api/runs/{run_id}/replay")
def replay(run_id: int, rules: Rules):
    with database() as conn:
        run = get_run(conn, run_id)
        data = run["payload"]
        return insert_run(
            conn,
            run["name"] + " · 重算",
            {**{key: value for key, value in data['config'].items() if key != 'manual_decisions'},
             **rules.model_dump(), "project_id": run["project_id"]},
            copy_materials(run),
            parent=run_id,
            derivation='replay',
        )


class VariantRequest(BaseModel):
    request_key: uuid.UUID | None = None
    source_version: int | None = Field(default=None, ge=1)


@app.post("/api/runs/{run_id}/variant")
def variant(run_id: int, intent: VariantRequest | None = None):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        run = get_run(conn, run_id)
        if run["stage"] != 5:
            raise HTTPException(409, "请先完成第一份稿件")
        data = run["payload"]
        intent = intent or VariantRequest()
        if (intent.request_key is None) != (intent.source_version is None):
            raise HTTPException(422, '请同时提供变体请求编号和来源版本')
        version = intent.source_version or len(data['drafts'])
        key = str(intent.request_key) if intent.request_key else f'legacy:{version}'
        prior = conn.execute('SELECT source_version,variant_id FROM variant_requests WHERE source_id=? AND request_key=?',
                             (run_id, key)).fetchone()
        if prior:
            if prior['source_version'] != version:
                raise HTTPException(409, '此变体请求已用于其他版本')
            return get_run(conn, prior['variant_id'])
        if version != len(data['drafts']):
            raise HTTPException(409, '来源稿件已更新，请重新打开后创建变体')
        result = insert_run(
            conn,
            run["name"] + " · 衍生稿",
            {**data["config"], "project_id": run["project_id"]},
            copy_materials(run),
            parent=run_id,
            derivation='variant', source_version=len(data['drafts']),
        )
        result["payload"].update({key: data[key] for key in
                                  ("cleaned", "insights", "topic", "recommendations", "themes") if key in data})
        result["stage"] = 4
        conn.execute('INSERT INTO variant_requests(source_id,request_key,source_version,variant_id) VALUES(?,?,?,?)',
                     (run_id, key, version, result['id']))
        return persist(conn, result)


@app.get("/api/runs/{run_id}")
def detail(run_id: int):
    with database() as conn:
        run = get_run(conn, run_id)
        if run['stage'] >= 3:
            run['editorial_reviews'] = publishing.editorial_reviews(conn, run)
        return run


@app.get('/api/runs/{run_id}/assigned-assistant')
def assigned_assistant(run_id: int):
    with database() as conn:
        run = conn.execute('SELECT project_id, stage FROM runs WHERE id=?', (run_id,)).fetchone()
        if not run:
            raise HTTPException(404, '找不到这次运行')
        stage = {1:'cleaning', 2:'analysis', 3:'topic'}.get(run['stage'])
        assistant = conn.execute('''SELECT bot.name FROM stage_bindings binding JOIN stage_bots bot
            ON bot.project=binding.project AND bot.id=binding.bot
            WHERE binding.project=? AND binding.stage=? AND bot.enabled''', (run['project_id'], stage)).fetchone()
        return {'name': assistant['name'] if assistant else None}


def evidence_text(data, topic):
    ids = set(topic.get("ids", [topic["id"]]))
    term = topic.get("term", "").casefold()
    quotes = {
        item["id"]: item["quote"] for item in data["insights"] if item["id"] in ids
    }
    semantic = {row['id']: row for row in data['insights'] if row.get('source_kind') == 'analysis'}
    originals = {row['id']: row.get('raw') or {} for row in data['materials']}
    for item_id, insight in semantic.items():
        if item_id not in quotes:
            continue
        raw = originals.get(item_id, {})
        evidence = {row['id']: row['text'] for row in raw.get('evidence', [])}
        for ref in insight.get('evidence_ids', []):
            if ref not in evidence:
                continue
            label = '画面观察（非作者原话）' if ref.startswith(('frame:', 'image_view:')) else '提取文字'
            quotes[item_id] += f'\n依据 {ref} · {label}：{evidence[ref][:1000]}'
    if term:
        for item in data["cleaned"]:
            if item["id"] not in ids or item['id'] in semantic:
                continue
            body = item["body"]
            quotes[item["id"]] = matching_sentence(body, term, quotes[item["id"]])
    labels = [f'素材 {item_id}：' for item_id in quotes]
    budget = max(0, 12000 - sum(map(len, labels)) - 2 * len(labels))
    remaining = len(labels)
    excerpts = []
    for label, quote in zip(labels, quotes.values()):
        limit = min(1500, budget // remaining)
        excerpt = quote if len(quote) <= limit else quote[:max(0, limit - 1)] + '…'
        excerpts.append(label + excerpt)
        budget -= len(excerpt)
        remaining -= 1
    return '\n\n'.join(excerpts)


@app.put('/api/runs/{run_id}/candidate-strategy/{key}')
def save_candidate_strategy(run_id: int, key: str, form: CandidateStrategy):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        run = get_run(conn, run_id)
        data = run['payload']
        if run['stage'] != 3:
            raise HTTPException(409, '选题阶段已经变更，请刷新')
        keys = {str(row['key']) for row in data.get('recommendations', [])} if 'recommendations' in data else {str(row['id']) for row in data['insights']}
        if key not in keys:
            raise HTTPException(422, '候选不属于本批次')
        data.setdefault('candidate_strategies', {})[key] = form.model_dump()
        persist(conn, run)
    return {'saved': True}


@app.post("/api/runs/{run_id}/advance")
def advance(run_id: int, action: Action):
    generated = None
    owner = None
    analysis_result = None
    analysis_snapshot = None
    if action.stage == 2:
        with database() as conn:
            snapshot = get_run(conn, run_id)
            if snapshot['stage'] != 2:
                raise HTTPException(409, '进度已更新，请重新打开这次运行')
            analysis_snapshot = snapshot['payload']
        # Model work happens outside the database transaction. Credentials only live
        # in this call and never become part of a project, run or export snapshot.
        execution = {**analysis_snapshot['config'],
                     'model_base': os.getenv('DM_MODEL_BASE_URL', ''),
                     'model_name': os.getenv('DM_MODEL_NAME', ''),
                     'model_key': os.getenv('DM_MODEL_KEY', '')}
        analysis_result = workflow_engine.analyze(analysis_snapshot['materials'],
                                                  analysis_snapshot['cleaned'], execution)
    if action.stage == 4 and action.engine == "model":
        owner = uuid.uuid4().hex
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            snapshot = get_run(conn, run_id)
            if snapshot["stage"] != 4:
                raise HTTPException(409, "当前阶段无法生成")
            conn.execute(
                "DELETE FROM generating WHERE run_id=? AND expires<=?",
                (run_id, time.time()),
            )
            if not conn.execute(
                "INSERT OR IGNORE INTO generating VALUES(?,?,?)",
                (run_id, owner, time.time() + 300),
            ).rowcount:
                raise HTTPException(409, "该稿件正在生成")
        data = snapshot["payload"]
        topic = data["topic"]
        quote = evidence_text(data, topic)
        try:
            generated = workflow_engine.draft(topic, quote, action.audience, action.style,
                                              {**data['config'], **action.model_dump(include={'target_words', 'writing_requirements', 'outline', 'generation_max_tokens'}, exclude_none=True), 'engine': 'model'}, connections.generate)
        except Exception:
            with database() as conn:
                conn.execute(
                    "DELETE FROM generating WHERE run_id=? AND owner=?", (run_id, owner)
                )
            raise
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if action.stage == 4:
            lock = conn.execute(
                "SELECT owner FROM generating WHERE run_id=? AND expires>?",
                (run_id, time.time()),
            ).fetchone()
            if lock and lock["owner"] != owner:
                raise HTTPException(409, "该稿件正在生成")
            conn.execute("DELETE FROM generating WHERE run_id=?", (run_id,))
        run = get_run(conn, run_id)
        if action.stage != run["stage"]:
            raise HTTPException(409, "进度已更新，请重新打开这次运行")
        data = run["payload"]
        if action.stage == 1:
            data["cleaned"] = workflow_engine.clean(data["materials"], data["config"])
        elif action.stage == 2:
            if data != analysis_snapshot:
                raise HTTPException(409, '分析期间素材或规则已变化，请重新打开并分析')
            data.update(analysis_result)
            base_candidates = recommendations(data['materials'], data['insights'], data['themes'])
            data['recommendations'] = workflow_engine.rank_candidates(
                data['materials'], data['insights'], data['themes'], data['config'], base_candidates)
        elif action.stage == 3:
            candidates = data.get('recommendations')
            if candidates is None:
                candidates = workflow_engine.rank_candidates(data['materials'], data['insights'],
                    data.get('themes', []), data['config'],
                    recommendations(data['materials'], data['insights'], data.get('themes', [])))
            key = action.candidate_key or str(action.topic_id)
            candidate = next((row for row in candidates if row["key"] == key), None)
            if not candidate:
                raise HTTPException(422, "请选择有原文依据的候选素材")
            strategy = action.strategy.model_dump() if action.strategy else data.get('candidate_strategies', {}).get(key)
            if strategy and strategy['decision'] != '可以写':
                raise HTTPException(422, '请先保存候选判断；准备写稿时改为「可以写」')
            data["topic"] = {
                "key": candidate["key"],
                "id": candidate["ids"][0],
                "ids": candidate["ids"],
                "title": action.title.strip() or candidate["title"],
                "reason": candidate["reason"],
            }
            if candidate.get("term"):
                data["topic"]["term"] = candidate["term"]
            data['topic'].update({field:candidate[field] for field in ('hook','payoff') if field in candidate})
            if strategy:
                data['topic']['strategy'] = strategy
            brief = {key: value.strip() for key, value in action.model_dump(include={
                'audience','reader_question','contribution','hypothesis','main_metric'}).items() if value and value.strip()}
            if brief:
                data['topic']['brief'] = brief
        else:
            data['config'].update(action.model_dump(include={'target_words', 'writing_requirements', 'outline', 'generation_max_tokens'}, exclude_none=True))
            topic = data["topic"]
            quote = evidence_text(data, topic)
            sources = [
                data["materials"][item_id - 1]
                for item_id in topic.get("ids", [topic["id"]])
            ]
            content = generated or workflow_engine.draft(topic, quote, action.audience, action.style,
                                                          {**data['config'], 'engine': 'local'})
            data["generation"] = action.model_dump(
                include={"style", "audience", "engine"}
            )
            data['generation']['evidence'] = quote
            references = "\n".join(
                f"- {source['title']}（素材 {source['id']}）" for source in sources
            )
            data["drafts"] = [content + "\n\n来源：\n" + references + "\n"]
            data["draft_updated"] = datetime.now(UTC).isoformat()
        run["stage"] += 1
        return persist(conn, run)


@app.put("/api/runs/{run_id}/draft")
def edit(run_id: int, update: Edit):
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        run = get_run(conn, run_id)
        drafts = run["payload"].get("drafts", [])
        if not drafts or len(drafts) != update.version:
            raise HTTPException(409, "版本已变化，请重新打开核对后再保存")
        if update.content != drafts[-1]:
            drafts.append(update.content)
            run["payload"]["draft_updated"] = datetime.now(UTC).isoformat()
        return persist(conn, run)


@app.get("/api/runs/{run_id}/export")
def export(run_id: int, version: int | None = Query(None, ge=1)):
    drafts = detail(run_id)["payload"].get("drafts")
    if not drafts:
        raise HTTPException(409, "请先生成草稿")
    version = len(drafts) if version is None else version
    if version > len(drafts):
        raise HTTPException(404, "稿件版本不存在")
    return PlainTextResponse(
        drafts[version - 1],
        media_type="text/markdown",
        headers={"Content-Disposition": f'attachment; filename="draft-{run_id}-v{version}.md"'},
    )


class Review(BaseModel):
    expected_review_count: int = Field(default=0, ge=0)
    version: int = Field(ge=1)
    decision: Literal["通过", "退回"]
    note: str = Field(default="", max_length=1000)


@app.post("/api/runs/{run_id}/review")
def review_draft(run_id: int, form: Review):
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        run = get_run(conn, run_id)
        drafts = run["payload"].get("drafts", [])
        if not drafts or len(drafts) != form.version:
            raise HTTPException(409, "稿件版本已更新，请审阅最新版本")
        stamp = conn.execute("SELECT CURRENT_TIMESTAMP").fetchone()[0]
        reviews = run["payload"].setdefault("reviews", [])
        if sum(row.get('version') == form.version for row in reviews) != form.expected_review_count:
            raise HTTPException(409, '该版本的审核意见已更新，请重新打开核对后再审核')
        reviews.append(
            {**form.model_dump(exclude={'expected_review_count'}), "at": stamp}
        )
        return persist(conn, run)


def schedule(stop):
    log = logging.getLogger(__name__)
    while not stop.wait(5):
        try:
            notion_delivery.process_outbox(database)
        except Exception as exc:
            log.warning("Notion 投递队调度失败 (%s)", type(exc).__name__)
        if hasattr(app.state, 'collect_due'):
            try:
                app.state.collect_due(stop)
            except Exception as exc:
                log.warning("定时采集调度失败 (%s)", type(exc).__name__)
        try:
            with database() as conn:
                ids = conn.execute(
                    "SELECT id FROM sources WHERE minutes>0 AND due<=? AND lease_until<=?",
                    (time.time(), time.time()),
                ).fetchall()
        except sqlite3.Error as exc:
            log.warning("读取定时来源失败 (%s)", type(exc).__name__)
            continue
        for row in ids:
            if stop.is_set():
                return
            try:
                source_routes.refresh_source(row["id"], database, insert_run)
            except (HTTPException, ValueError, KeyError, sqlite3.Error) as exc:
                log.warning(
                    "来源 %s 刷新失败 (%s)", row["id"], type(exc).__name__
                )


@app.get("/api/connections")
def connection_status():
    import importlib.util
    import sys
    return {
        "model": os.getenv("DM_MODEL_NAME") if os.getenv("DM_MODEL_BASE_URL") else None,
        "notion": bool(os.getenv("DM_NOTION_TOKEN")),
        "transcription":bool(os.getenv('DM_ASR_BASE_URL') and os.getenv('DM_ASR_MODEL')),
        "ffmpeg":bool(shutil.which('ffmpeg')),
        "ocr_enabled":os.getenv('DM_OCR_ENABLED')=='1',
        'image_ocr':bool(shutil.which('tesseract') or (sys.platform == 'darwin' and importlib.util.find_spec('Vision'))),
        "ocr_tools":bool(shutil.which('pdftoppm') and shutil.which('tesseract')),
        "storage": "local",
        "storage_label": "工作台电脑上的本机数据库",
    }


class ConnectionCheck(BaseModel):
    target: Literal['model','notion','transcription','ocr']
    database: str = Field(default='',max_length=100)


@app.post('/api/connections/check')
def check_connection(form:ConnectionCheck):
    if form.target=='model':
        connections.check_model()
        return {'message':'模型生成测试通过（使用合成内容，可能产生少量用量）'}
    if form.target=='notion':
        connection=connections.notion('GET','databases/'+connections.database_id(form.database))
        if not any(field.get('type')=='title' for field in connection.get('properties',{}).values()):
            raise HTTPException(422,'库可读取，但缺少可用标题属性')
        return {'message':'已验证数据库读取权限。写入权限以首次快照回读为准。'}
    status=connection_status()
    if form.target=='transcription':
        missing = []
        if not status['transcription']:
            missing.append('配置转写服务地址和模型名称')
        if not status['ffmpeg']:
            missing.append('安装 FFmpeg')
        if missing:
            raise HTTPException(422,'请'+'，并'.join(missing))
        return {'message':'转写服务参数与 FFmpeg 已就绪。可上传短音频验证转写。'}
    if not status['ocr_enabled'] or not status['ocr_tools']:
        raise HTTPException(422,'请启用 OCR 并安装 Poppler 与 Tesseract')
    return {'message':'已找到 OCR 工具。可导入扫描 PDF 验证语言与识别结果。'}


draft_archive.mount(app, database, get_run, project_settings)
reader_signals.mount(app, database, project_settings, insert_run=insert_run, persist=persist)
stage_bots.mount(app, database, project_settings, get_run, insert_run, persist)
peer_report.mount(app, database, project_settings)
service_credentials.mount(app, ROOT)
online_libraries.mount(app, database, project_settings, insert_run)
processing_settings.mount(app, ROOT)
account_routes.mount(app, database, project_settings)
source_routes.mount(app, database, project_settings, insert_run)
workbench_library.mount(app, database, project_settings)
notion_delivery.mount(app, database, project_settings, detail, get_run, Rules)
notion_kb.mount(app, database, project_settings)
integrations.mount(app, database, project_settings, account_routes.AccountDay, account_routes.write_account_day, get_run)
account_reporting.mount(app, database, project_settings, account_routes.account_exists)
mount_collection(app, database, insert_run, project_settings)
collection_tasks.mount(app, database, insert_run, project_settings, clean, persist, data_dir_fn=data_directory, root_dir=ROOT)
mount_references(app, database, project_settings, topic_rows)
publishing.mount_publishing(app, database, project_settings)
updater.mount(app, ROOT, data_directory, database)


@app.get('/api/publishing/extension.zip')
def publishing_extension():
    folder = ROOT / 'tools' / 'publish-extension'
    if not (folder / 'manifest.json').is_file():
        raise HTTPException(404, '找不到发布助手扩展')
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as package:
        for path in sorted(folder.iterdir()):
            if (path.is_file() and not path.is_symlink() and path.suffix in {'.html', '.json', '.css', '.js', '.mjs'}
                    and not re.search(r'(^|[._-])(readme|tests?|spec)([._-]|$)', path.name, re.I)):
                package.write(path, path.name)
    return Response(archive.getvalue(), media_type='application/zip', headers={
        'Content-Disposition': 'attachment; filename="dm-publish-extension.zip"'})

app.mount("/", StaticFiles(directory=ROOT / "web", html=True), name="dashboard")
