import csv
import io
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
import zipfile
from contextlib import asynccontextmanager, closing, contextmanager
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException, Query, Request, UploadFile
from fastapi.responses import PlainTextResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

import account_reporting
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
import workflow_engine
import service_credentials
import draft_archive
import reader_signals
import peer_report
import stage_bots
from references import mount_references

ROOT = Path(__file__).resolve().parent
DRAFT_ORDER = "replace(coalesce(json_extract(payload,'$.draft_updated'),created),'T',' ')"
INGESTED_RUN = "json_extract(payload,'$.parent') IS NULL AND coalesce(json_extract(payload,'$.config.format'),'') <> 'collection'"


@asynccontextmanager
async def lifespan(application):
    with database() as conn:
        initialize(conn)
        conn.execute(f"""CREATE INDEX IF NOT EXISTS library_draft_order
                      ON runs(project_id, {DRAFT_ORDER}, id) WHERE stage=5""")
        conn.execute(f"""CREATE INDEX IF NOT EXISTS library_ingested_order
                      ON runs(project_id, id) WHERE {INGESTED_RUN}""")
    stop = threading.Event()
    worker = threading.Thread(target=schedule, args=(stop,), daemon=True)
    def schedule_reports():
        while not stop.wait(integrations.REPORT_POLL):
            try:
                application.state.sync_due_reports(stop)
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning('日报调度失败 (%s)', type(exc).__name__)

    report_worker = threading.Thread(target=schedule_reports, daemon=True)
    worker.start()
    report_worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join(timeout=1)
        report_worker.join()


app = FastAPI(title="DM-内容工作台", lifespan=lifespan)
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["127.0.0.1", "localhost", "[::1]", "testserver"],
)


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
    enqueue_snapshot(conn, run)
    return run


def initialize(conn):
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
    conn.execute("""CREATE TABLE IF NOT EXISTS sources(id INTEGER PRIMARY KEY, project_id INTEGER,
        name TEXT, kind TEXT, address TEXT, title_field TEXT, body_field TEXT, minutes INTEGER,
        due REAL DEFAULT 0, lease TEXT, lease_until REAL DEFAULT 0, status TEXT DEFAULT '尚未采集')""")
    source_columns = {row["name"] for row in conn.execute("PRAGMA table_info(sources)")}
    for column in ("records_path", "id_field", "next_path", "token_alias", "platform"):
        if column not in source_columns:
            conn.execute(
                f"ALTER TABLE sources ADD COLUMN {column} TEXT NOT NULL DEFAULT ''"
            )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS seen(source INTEGER, key TEXT, hash TEXT, PRIMARY KEY(source,key))"
    )
    initialize_material_index(conn)
    conn.execute("CREATE TABLE IF NOT EXISTS workspace(id TEXT PRIMARY KEY)")
    conn.execute('''CREATE TABLE IF NOT EXISTS platform_accounts (
        project_id INTEGER NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        PRIMARY KEY(project_id, platform, account))''')
    account_columns = {row['name'] for row in conn.execute('PRAGMA table_info(platform_accounts)')}
    if 'platform_uid' not in account_columns:
        conn.execute('ALTER TABLE platform_accounts ADD COLUMN platform_uid TEXT')
    conn.execute('''CREATE UNIQUE INDEX IF NOT EXISTS platform_account_uid
        ON platform_accounts(project_id, platform, platform_uid)''')
    conn.execute("""CREATE TABLE IF NOT EXISTS account_daily (
        project_id INTEGER NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        day TEXT NOT NULL, followers INTEGER NOT NULL, views INTEGER NOT NULL,
        engagements INTEGER NOT NULL, published INTEGER NOT NULL,
        PRIMARY KEY(project_id, platform, account, day))""")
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
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deliveries(key TEXT PRIMARY KEY, page TEXT, status TEXT)"
    )
    conn.execute(
        "CREATE TABLE IF NOT EXISTS generating(run_id INTEGER PRIMARY KEY, owner TEXT, expires REAL)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY,run_id INTEGER, target TEXT,
        snapshot TEXT, state TEXT DEFAULT '待同步', error TEXT DEFAULT '', lease_until REAL DEFAULT 0)""")


class Project(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class Rules(BaseModel):
    landing_view: Literal['overview', 'topics'] = 'overview'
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
    analysis_engine: Literal['evidence', 'model'] = 'evidence'
    evidence_count: int = Field(default=3, ge=1, le=5)
    analysis_max_tokens: int = Field(default=2000, ge=256, le=8000)
    topic_limit: int = Field(default=10, ge=1, le=20)
    daily_topic_limit: int = Field(default=3, ge=1, le=3)
    min_topic_sources: int = Field(default=1, ge=1, le=10)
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


class PlatformAccount(BaseModel):
    platform: str = Field(min_length=1, max_length=40)
    account: str = Field(min_length=1, max_length=100)


class AccountDay(PlatformAccount):
    day: date
    followers: int = Field(ge=0, le=10**12)
    views: int = Field(ge=0, le=10**12)
    engagements: int = Field(ge=0, le=10**12)
    published: int = Field(ge=0, le=10**8)


def platform_identity(report):
    platform, account = report.platform.strip(), report.account.strip()
    if not platform or not account:
        raise HTTPException(422, '平台和账号名称不能为空')
    return platform, account


@app.put('/api/projects/{project_id}/platform-accounts')
def register_account(project_id: int, settings: PlatformAccount):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        key = (project_id, *platform_identity(settings))
        if account_reporting.resolve(conn, *key) != key[1:]:
            raise HTTPException(409, '该名称是现有账号的历史标识，请核对账号')
        if not account_exists(conn, key):
            conn.execute('INSERT INTO reporting_periods(project_id,platform,account,start,registration) VALUES(?,?,?,?,1)', (*key, date.today().isoformat()))
        conn.execute('INSERT OR IGNORE INTO platform_accounts(project_id,platform,account) VALUES(?,?,?)',
                     (project_id, *platform_identity(settings)))
    return {'saved': True}


class PlatformAccountChange(PlatformAccount):
    new_platform: str = Field(min_length=1, max_length=40)
    new_account: str = Field(min_length=1, max_length=100)


def account_exists(conn, key):
    return conn.execute('''SELECT 1 FROM platform_accounts WHERE (project_id,platform,account)=(?,?,?)
        UNION ALL SELECT 1 FROM account_daily WHERE (project_id,platform,account)=(?,?,?) LIMIT 1''',
        (*key, *key)).fetchone() is not None


@app.put('/api/projects/{project_id}/platform-accounts/manage')
def change_platform_account(project_id: int, form: PlatformAccountChange):
    """更换本地账号标识并迁移日报。自动同步可能重新导入远端旧名。"""
    source = (project_id, *platform_identity(form))
    target = platform_identity(PlatformAccount(platform=form.new_platform, account=form.new_account))
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        if not account_exists(conn, source):
            raise HTTPException(404, '账号不存在')
        if source[1:] != target:
            if account_exists(conn, (project_id, *target)):
                raise HTTPException(409, '目标平台已有同名账号')
            if source[1] != target[0]:
                conn.execute('UPDATE platform_accounts SET platform_uid=NULL WHERE (project_id,platform,account)=(?,?,?)', source)
            conn.execute('DELETE FROM reporting_aliases WHERE (project_id,platform,account)=(?,?,?) AND (destination_platform,destination_account)=(?,?)', (project_id,*target,*source[1:]))
            if conn.execute('SELECT 1 FROM reporting_aliases WHERE (project_id,platform,account)=(?,?,?)',(project_id,*target)).fetchone():
                raise HTTPException(409, '目标名称属于其他账号的历史标识')
            conn.execute('UPDATE reporting_aliases SET destination_platform=?,destination_account=? WHERE (project_id,destination_platform,destination_account)=(?,?,?)', (*target,*source))
            conn.execute('INSERT INTO reporting_aliases VALUES(?,?,?,?,?)', (*source,*target))
            for table in ('platform_accounts', 'account_daily', 'reporting_periods'):
                conn.execute(f'''UPDATE {table} SET platform=?, account=?
                    WHERE project_id=? AND platform=? AND account=?''', (*target, *source))
    return {'saved': True}


@app.delete('/api/projects/{project_id}/platform-accounts/manage')
def delete_platform_account(project_id: int, form: PlatformAccount, expected_reports: int | None = Query(None, ge=0)):
    """删除本地账号及其全部日报。自动同步可能重新导入远端旧名。"""
    key = (project_id, *platform_identity(form))
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        if not account_exists(conn, key):
            raise HTTPException(404, '账号不存在')
        if expected_reports is not None:
            count = conn.execute('SELECT COUNT(*) FROM account_daily WHERE (project_id,platform,account)=(?,?,?)', key).fetchone()[0]
            if count != expected_reports:
                raise HTTPException(409, '确认期间历史日报数量发生变化，请重新核对后删除')
        conn.execute('DELETE FROM reporting_aliases WHERE (project_id,destination_platform,destination_account)=(?,?,?)', key)
        for table in ('platform_accounts', 'account_daily','reporting_periods'):
            conn.execute(f'DELETE FROM {table} WHERE project_id=? AND platform=? AND account=?', key)
    return {'deleted': True}


@app.put('/api/projects/{project_id}/account-daily')
def save_account_day(project_id: int, report: AccountDay, preview: bool = False, preview_id: str | None = None):
    with database() as conn:
        conn.execute('BEGIN' if preview else 'BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        if preview or preview_id is not None:
            row = account_day_diff(conn, project_id, report)
            key = integrations.fingerprint([project_id, row, report.model_dump(mode='json')])
            if preview:
                return dict(row=row, preview_id=key)
            if key != preview_id:
                raise HTTPException(409, '记录已变化，请重新预览')
        write_account_day(conn, project_id, report)
    return {'saved': True}


def account_day_diff(conn, project, report):
    platform, account = account_reporting.resolve(conn, project, *platform_identity(report))
    day = report.day.isoformat()
    old = conn.execute('SELECT * FROM account_daily WHERE (project_id,platform,account,day)=(?,?,?,?)',
                       (project, platform, account, day)).fetchone()
    changes = {field: [old[field], getattr(report, field)] for field in ('views','published','engagements','followers')
               if old and old[field] != getattr(report, field)}
    return dict(platform=platform, account=account, day=day, changes=changes,
                status='新增' if not old else '覆盖' if changes else '相同')


def write_account_day(conn, project_id, report):
    platform, account = account_reporting.resolve(conn, project_id, *platform_identity(report))
    conn.execute('''INSERT INTO account_daily VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(project_id,platform,account,day) DO UPDATE SET
            followers=excluded.followers, views=excluded.views,
            engagements=excluded.engagements, published=excluded.published''',
            (project_id, platform, account, report.day.isoformat(), report.followers,
             report.views, report.engagements, report.published))


DailyCount = Annotated[int, Field(strict=True, ge=0, le=10**12)]


class DouyinDaily(BaseModel, extra='forbid'):
    account: str = Field(min_length=1, max_length=100)
    platform_uid: str = Field(min_length=1, max_length=200)
    day: str = Field(pattern=r'^\d{4}-\d{2}-\d{2}$')
    followers: DailyCount
    published: int = Field(strict=True, ge=0, le=10**8)
    views: DailyCount
    likes: DailyCount
    comments: DailyCount
    shares: DailyCount


@app.post('/api/projects/{project_id}/douyin-daily')
def save_douyin_daily(project_id: int, report: DouyinDaily):
    account, uid = report.account.strip(), report.platform_uid.strip()
    if not account or not uid:
        raise HTTPException(422, '账号名称和平台 UID 不能为空')
    try:
        day = date.fromisoformat(report.day)
    except ValueError as exc:
        raise HTTPException(422, '日期无效') from exc
    engagements = report.likes + report.comments + report.shares
    if engagements > 10**12:
        raise HTTPException(422, '互动总数超出范围')
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        resolved_platform, account = account_reporting.resolve(conn, project_id, '抖音', account)
        if resolved_platform != '抖音':
            raise HTTPException(409, '此历史名称已迁移到其他平台，请核对账号')
        bound = conn.execute('''SELECT account FROM platform_accounts
            WHERE project_id=? AND platform='抖音' AND platform_uid=?''', (project_id, uid)).fetchone()
        if bound and bound['account'] != account:
            raise HTTPException(409, '抖音 UID 已绑定其他账号名称，请核对账号')
        if not bound:
            history = conn.execute('''SELECT 1 FROM account_daily
                WHERE project_id=? AND platform='抖音' AND account=? LIMIT 1''', (project_id, account)).fetchone()
            if history:
                raise HTTPException(409, '同名账号已有日报，无法确认归属，请核对并使用独立账号名称')
            saved = conn.execute('''INSERT INTO platform_accounts(project_id,platform,account,platform_uid)
                VALUES(?,'抖音',?,?) ON CONFLICT(project_id,platform,account) DO UPDATE SET
                platform_uid=excluded.platform_uid WHERE platform_accounts.platform_uid IS NULL''',
                (project_id, account, uid))
            if not saved.rowcount:
                raise HTTPException(409, '此账号已绑定其他抖音 UID')
        write_account_day(conn, project_id, AccountDay(platform='抖音', account=account, day=day,
            followers=report.followers, published=report.published, views=report.views, engagements=engagements))
    return {'saved': True}


class AccountImport(PlatformAccount):
    content: str = Field(min_length=1, max_length=250000)


@app.post('/api/projects/{project_id}/account-import')
def import_account_csv(project_id: int, source: AccountImport, preview: bool = False, preview_id: str | None = None):
    from pydantic import ValidationError
    columns = {'日期':'day', '粉丝':'followers', '阅读或播放':'views', '互动':'engagements', '发布':'published'}
    reader = csv.DictReader(io.StringIO(source.content.lstrip('\ufeff')), strict=True)
    reports = {}
    rows = []
    try:
        if reader.fieldnames is None or not set(columns).issubset(reader.fieldnames):
            raise HTTPException(422, 'CSV 表头需要包含：' + '、'.join(columns))
        if len(set(reader.fieldnames)) != len(reader.fieldnames):
            raise HTTPException(422, '第 1 行存在重复表头')
        for row in reader:
            try:
                report = AccountDay(platform=source.platform, account=source.account,
                                **{key:row[label] for label,key in columns.items()})
            except ValidationError as exc:
                fields = {error['loc'][0] for error in exc.errors()}
                error = '、'.join(label for label, key in columns.items() if key in fields) + '无效'
            else:
                error = '列数超出表头' if None in row else '日期重复' if report.day in reports else ''
                if not error:
                    reports[report.day] = report
            rows.append(dict(line=reader.line_num, error=error))
    except csv.Error:
        rows.append(dict(line=reader.reader.line_num, error='CSV 引号或分隔符无效'))
    if not rows:
        raise HTTPException(422, 'CSV 中没有日报记录')
    with database() as conn:
        conn.execute('BEGIN' if preview else 'BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        valid = iter(reports.values())
        for row in rows:
            if not row['error']:
                row.update(account_day_diff(conn, project_id, next(valid)))
        errors = [f"第 {row['line']} 行：{row['error']}" for row in rows if row['error']]
        key = integrations.fingerprint([project_id, source.model_dump(), rows])
        if preview:
            return dict(rows=rows, valid=not errors, preview_id=key)
        if errors:
            raise HTTPException(422, '；'.join(errors))
        if preview_id is not None and preview_id != key:
            raise HTTPException(409, '记录已变化，请重新预览')
        for report in reports.values():
            write_account_day(conn, project_id, report)
    return {'count':len(reports), 'latest':max(reports).isoformat()}


@app.get('/api/projects/{project_id}/account-daily')
def account_daily(project_id: int, day: date, start: date | None = None):
    start = start or day
    if start > day:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    params = {'project': project_id, 'start': start.isoformat(), 'day': day.isoformat()}
    with database() as conn:
        project_settings(conn, project_id)
        rows = conn.execute('''WITH accounts AS (SELECT DISTINCT platform, account FROM
            account_daily WHERE project_id=:project AND day<=:day UNION SELECT platform,account
            FROM platform_accounts WHERE project_id=:project),
            totals AS (SELECT platform, account, MAX(day) AS latest_day, SUM(views) AS views,
                       SUM(engagements) AS engagements, SUM(published) AS published
                       FROM account_daily WHERE project_id=:project AND day BETWEEN :start AND :day
                       GROUP BY platform, account)
            SELECT a.*, d.followers, t.views, t.engagements, t.published,
                   d.followers - p.followers AS growth FROM accounts a
            LEFT JOIN totals t USING (platform, account)
            LEFT JOIN account_daily d ON d.project_id=:project AND d.day=t.latest_day
                AND d.platform=a.platform AND d.account=a.account
            LEFT JOIN account_daily p ON p.project_id=:project AND p.day=date(:start,'-1 day')
                AND p.platform=a.platform AND p.account=a.account
            ORDER BY a.platform, a.account''', params)
        accounts = [dict(row) for row in rows]
        trend = conn.execute('''SELECT day, SUM(views) AS views, COUNT(*) AS reported
            FROM account_daily WHERE project_id=:project AND day BETWEEN
                CASE WHEN :start=:day THEN date(:day,'-6 days') ELSE :start END AND :day
            GROUP BY day ORDER BY day''', params)
        return {'accounts': accounts, 'trend': [dict(row) for row in trend]}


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
    enqueue_snapshot(conn, run)
    return run


def enqueue_snapshot(conn, run):
    target = run["payload"]["config"].get("notion_database")
    if target:
        conn.execute(
            "INSERT INTO outbox(run_id,target,snapshot) VALUES(?,?,?)",
            (run["id"], target, notion_snapshot(run)),
        )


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


def topic_rows(data, materials, insights, stage):
    selected = data.get("topic", {})
    candidates = data["recommendations"] if "recommendations" in data else [
        {
            "key": str(ident),
            "title": materials[ident]["title"],
            "ids": [ident],
            "reason": "有一条可追溯原句",
        }
        for ident in insights
        if ident in materials
    ]
    selected_ids = selected.get("ids") or [selected.get("id")]
    selected_key = selected.get("key") or next(
        (str(row["key"]) for row in candidates if row["ids"] == selected_ids),
        str(selected.get("id")) if len(selected_ids) == 1 else "selected",
    )
    found = False
    for candidate in candidates:
        key = str(candidate["key"])
        if selected and key == selected_key:
            yield key, {**candidate, **selected}, "已选"
            found = True
        else:
            yield key, candidate, "候选" if stage == 3 else "未采用"
    if selected and not found:
        yield selected_key, selected, "已选"


def matching_sentence(body, term, fallback):
    sentences = re.split(r"(?<=[。！？!?])|(?<=\.)\s+", body)
    return next((part for part in sentences if term in part.casefold()), fallback)


def library_rows(run, kind, compact, query, partial_only=False):
    data = json.loads(run["payload"])
    materials = {row["id"]: row for row in data["materials"]}
    cleaned = {row["id"]: row for row in data["cleaned"]} if run["stage"] >= 2 else {}
    default_source = data["config"].get("filename") or run["name"]
    origins = {}
    for ident, material in materials.items():
        provenance = material.get("provenance")
        source = provenance.get("source") if isinstance(provenance, dict) else None
        origins[ident] = (
            source if isinstance(source, str) and source else default_source
        )

    def entry(key, title, names, status, body, **fields):
        return dict(
            run_id=run["id"],
            batch_name=run["name"],
            key=str(key),
            title=title,
            source="、".join(names),
            status=status,
            excerpt=body[:160],
            **fields,
        )

    def matches(*parts):
        return not query or any(query in part.casefold() for part in parts)

    if kind == "materials":
        for ident, row in materials.items():
            if partial_only and (row.get('raw') or {}).get('processing_status') != 'partial':
                continue
            result = cleaned.get(ident, {})
            body = result.get("body", "")
            names = [origins[ident]]
            item = entry(
                ident,
                row["title"],
                names,
                result.get("reason", "待清洗"),
                body or row["body"],
                material_id=ident,
                created=run["created"],
            )
            if not compact:
                raw = row.get('raw') or {}
                item.update(original=row["body"], cleaned=body, author=raw.get('author'),
                            media_links=raw.get('media') if isinstance(raw.get('media'), list) else [],
                            content_level=raw.get('content_level'), depth_status=raw.get('depth_status'),
                            detail_error=raw.get('detail_error'), segments=raw.get('segments', []),
                            source_url=raw.get('url') or raw.get('link'), description_text=raw.get('description_text', ''),
                            media_part=raw.get('media_part'), media_parts=raw.get('media_parts'),
                            image_texts=raw.get('image_texts', []), image_observations=raw.get('image_observations', []), visual_frames=raw.get('visual_frames', []),
                            image_urls=raw.get('image_urls', []), image_assets=raw.get('image_assets', []), frame_assets=raw.get('frame_assets', []), analysis=raw.get('analysis', {}),
                            analysis_status=raw.get('analysis_status'), evidence=raw.get('evidence', []),
                            processing_status=raw.get('processing_status'), processing_missing=raw.get('processing_missing', []))
            yield item, names, matches(row["title"], names[0], row["body"], body)
        return

    insights = {row["id"]: row["quote"] for row in data.get("insights", [])}
    drafts = data.get("drafts") or []
    if kind == "drafts":
        if not drafts:
            return
        version = len(drafts)
        status = next(
            (
                review["decision"]
                for review in reversed(data.get("reviews", []))
                if review.get("version") == version
                and review.get("decision") in ("通过", "退回")
            ),
            "待审核",
        )
        topics = [("draft", data.get("topic", {}), status)]
    else:
        topics = topic_rows(data, materials, insights, run["stage"])

    for key, topic, status in topics:
        ids = list(
            dict.fromkeys(
                ident
                for ident in topic.get("ids", [topic.get("id")])
                if ident in materials
            )
        )
        names = list(dict.fromkeys(origins[ident] for ident in ids)) or [default_source]
        reason = topic.get("reason", "")
        body = drafts[-1] if kind == "drafts" else reason
        item = entry(key, topic.get("title", run["name"]), names, status, body)
        if kind == "drafts":
            item.update(version=version, updated=data.get("draft_updated"))
        else:
            item.update(source_count=len(names), reason=reason)
        if not compact:
            evidence = []
            for ident in ids:
                row = materials[ident]
                quote = insights.get(ident, "")
                if topic.get("term"):
                    body_text = cleaned.get(ident, {}).get("body", row["body"])
                    quote = matching_sentence(
                        body_text, topic["term"].casefold(), quote
                    )
                provenance = row.get("provenance") or {}
                evidence.append(
                    {
                        "id": ident,
                        "title": row["title"],
                        "quote": quote,
                        "original": row["body"],
                        "source": origins[ident],
                        "run_id": provenance.get("run_id", run["id"]),
                        "material_id": provenance.get("material_id", ident),
                    }
                )
            item["evidence"] = evidence
            if kind == 'topics':
                item.update(reader_signals.editorial_brief(item['title'], evidence))
        if kind == 'topics':
            item.update({field:topic[field] for field in ('hook','payoff','reason') if field in topic})
        matched = matches(item["title"], item["source"], body) or any(
            matches(materials[ident]["title"], materials[ident]["body"])
            for ident in ids
        )
        yield item, names, matched


def initialize_material_index(conn):
    existing = conn.execute("SELECT 1 FROM sqlite_master WHERE name='material_index_dirty'").fetchone()
    conn.execute('CREATE TABLE IF NOT EXISTS material_index_dirty(run_id INTEGER PRIMARY KEY)')
    conn.execute('''CREATE TABLE IF NOT EXISTS material_index(project INTEGER, run_id INTEGER, position INTEGER,
        material_id INTEGER, source TEXT, status TEXT, partial INTEGER, search TEXT, PRIMARY KEY(run_id,position))''')
    conn.execute('CREATE INDEX IF NOT EXISTS material_index_project ON material_index(project,run_id DESC,position)')
    for event in ('INSERT', 'UPDATE'):
        conn.execute(f'''CREATE TRIGGER IF NOT EXISTS material_dirty_{event} AFTER {event} ON runs BEGIN
            INSERT OR IGNORE INTO material_index_dirty VALUES(NEW.id); END''')
    conn.execute('''CREATE TRIGGER IF NOT EXISTS material_index_delete AFTER DELETE ON runs BEGIN
        DELETE FROM material_index WHERE run_id=OLD.id;
        DELETE FROM material_index_dirty WHERE run_id=OLD.id; END''')
    if not existing:
        conn.execute('INSERT OR IGNORE INTO material_index_dirty SELECT id FROM runs')


def indexed_materials(conn, project, query, status, source, partial_only, offset, limit, compact):
    dirty = '''SELECT r.id,r.name,r.stage,r.created,r.payload FROM material_index_dirty d
               JOIN runs r ON r.id=d.run_id WHERE r.project_id=?'''
    if conn.execute('SELECT 1 FROM (' + dirty + ') LIMIT 1', (project,)).fetchone():
        conn.rollback()
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project)
        dirty_ids = [row[0] for row in conn.execute('SELECT id FROM (' + dirty + ')', (project,))]
        for ident in dirty_ids:
            run = conn.execute('SELECT * FROM runs WHERE id=?', (ident,)).fetchone()
            conn.execute('DELETE FROM material_index WHERE run_id=?', (run['id'],))
            rows = library_rows(run, 'materials', False, '')
            conn.executemany('INSERT INTO material_index VALUES(?,?,?,?,?,?,?,?)', (
                (project, run['id'], pos, item['material_id'], names[0], item['status'],
                 item.get('processing_status') == 'partial', '\x00'.join(
                     item[field].casefold() for field in ('title','source','original','cleaned')))
                for pos, (item, names, _) in enumerate(rows)))
            conn.execute('DELETE FROM material_index_dirty WHERE run_id=?', (run['id'],))
    scope = ' FROM material_index WHERE project=?' + (' AND partial=1' if partial_only else '')
    facets = conn.execute('SELECT DISTINCT source,status' + scope, (project,)).fetchall()
    params = [project]
    for clause, value in [('source=?', source), ('status=?', status), ('instr(search,?)>0', query)]:
        if value:
            scope += ' AND ' + clause
            params.append(value)
    total = conn.execute('SELECT count(*)' + scope, params).fetchone()[0]
    items = []
    if offset < total:
        page = conn.execute('SELECT run_id,material_id' + scope + ' ORDER BY run_id DESC,position LIMIT ? OFFSET ?',
                            [*params, limit, offset]).fetchall()
        wanted = {}
        for row in page:
            wanted.setdefault(row['run_id'], set()).add(row['material_id'])
        for run_id, ids in wanted.items():
            run = conn.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            items.extend(item for item, _, _ in library_rows(run, 'materials', compact, '') if item['material_id'] in ids)
    return {'items': items, 'total': total, 'sources': sorted({row[0] for row in facets}),
            'statuses': sorted({row[1] for row in facets})}


@app.get("/api/projects/{project_id}/library/{kind}")
def project_library(
    project_id: Annotated[int, Field(ge=1, le=2**63 - 1)],
    kind: Literal["materials", "topics", "drafts"],
    q: str = "",
    status: str = "",
    source: str = "",
    compact: bool = False,
    preview: bool = False,
    partial_only: bool = False,
    since: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
    until: str | None = Query(None, pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$"),
    since_offset: int = Query(0, ge=-840, le=840),
    until_offset: int = Query(0, ge=-840, le=840),
    run_id: int | None = Query(None, ge=1, le=2**63 - 1),
    offset: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
):
    items, sources, statuses = [], set(), set()
    total = 0
    query = q.strip().casefold()
    if partial_only and kind != 'materials':
        raise HTTPException(422, '解析缺项筛选仅适用于素材库')
    if since or until:
        if kind != "materials":
            raise HTTPException(422, "日期筛选仅适用于素材库")
        try:
            for bound in (since, until):
                if bound:
                    date.fromisoformat(bound)
        except ValueError as exc:
            raise HTTPException(422, "请输入有效日期") from exc
        if since and until and since > until:
            raise HTTPException(422, "开始日期不能晚于结束日期")
    with database() as conn:
        conn.execute("BEGIN")
        project_settings(conn, project_id)
        if kind == 'materials' and not preview and run_id is None and not since and not until:
            return indexed_materials(conn, project_id, query, status, source, partial_only, offset, limit, compact)
        sql = "SELECT id,name,stage,created,payload FROM runs WHERE project_id=?"
        params = [project_id]
        if kind == "materials" and preview:
            sql += f" AND {INGESTED_RUN}"
        if since:
            sql += " AND datetime(created)>=datetime(?, ?)"
            params.extend([since, f'{since_offset} minutes'])
        if until:
            sql += " AND datetime(created)<datetime(?, '+1 day', ?)"
            params.extend([until, f'{until_offset} minutes'])
        if kind == "topics":
            sql += " AND stage=3" if preview and status == "候选" else " AND stage>=3"
        if run_id is not None:
            sql += " AND id=?"
            params.append(run_id)
        if kind == "drafts":
            sql += f" AND stage=5 ORDER BY {DRAFT_ORDER} DESC, id DESC"
        else:
            sql += " ORDER BY id DESC"
        for run in conn.execute(sql, params):
            for item, names, matched in library_rows(run, kind, compact, query, partial_only):
                if not preview:
                    sources.update(names)
                    statuses.add(item["status"])
                if (
                    not matched
                    or (source and source not in names)
                    or (status and item["status"] != status)
                ):
                    continue
                if offset <= total and len(items) < limit:
                    items.append(item)
                    if preview and len(items) == limit:
                        return {
                            "items": items,
                            "total": None,
                            "sources": [],
                            "statuses": [],
                        }
                total += 1
    return {"items": items, "total": None if preview else total, "sources": sorted(sources), "statuses": sorted(statuses)}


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


class Source(BaseModel):
    platform: str = Field(default="", max_length=80)
    project_id: int = Field(default=1, ge=1)
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["rss", "notion", "web", "api"]
    address: str = Field(min_length=1, max_length=2000)
    title_field: str = Field(default="Name", max_length=100)
    body_field: str = Field(default="Body", max_length=100)
    minutes: int = Field(default=0, ge=0, le=43200)
    records_path: str = Field(default="", max_length=200)
    id_field: str = Field(default="", max_length=100)
    next_path: str = Field(default="", max_length=200)
    token_alias: str = Field(
        default="", max_length=100, pattern=r"^$|^DM_API_TOKEN_[A-Z0-9_]+$"
    )


def read_source(source):
    if source["kind"] == "rss":
        return connections.rss(source["address"])
    if source["kind"] == "web":
        return connections.webpage(source["address"])
    if source["kind"] == "api":
        return connections.json_api(
            source["address"],
            source["title_field"],
            source["body_field"],
            source["records_path"],
            source["id_field"],
            source["next_path"],
            source["token_alias"],
        )
    return connections.notion_rows(
        source["address"], source["title_field"], source["body_field"]
    )


@app.post("/api/sources/preview")
def preview_source(form: Source):
    rows = read_source(form.model_dump())
    return {"count": len(rows), "sample": rows[:3]}


@app.get("/api/sources")
def sources(project_id: int = 1):
    with database() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id,name,kind,address,minutes,status,platform,title_field,body_field,records_path,id_field,next_path,token_alias FROM sources WHERE project_id=? ORDER BY id",
                (project_id,),
            )
        ]


@app.post("/api/sources")
def add_source(form: Source):
    with database() as conn:
        project_settings(conn, form.project_id)
        cursor = conn.execute(
            "INSERT INTO sources(project_id,name,kind,address,title_field,body_field,minutes,records_path,id_field,next_path,token_alias,platform) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                form.project_id,
                form.name,
                form.kind,
                form.address,
                form.title_field,
                form.body_field,
                form.minutes,
                form.records_path,
                form.id_field,
                form.next_path,
                form.token_alias,
                form.platform.strip(),
            ),
        )
        return {"id": cursor.lastrowid}


@app.put('/api/sources/{source_id}')
def update_source(source_id: int, form: Source):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, form.project_id)
        row = conn.execute('SELECT * FROM sources WHERE id=? AND project_id=?',
                           (source_id, form.project_id)).fetchone()
        if not row:
            raise HTTPException(404, '当前项目找不到这个资料来源')
        if row['lease_until'] and row['lease_until'] > time.time():
            raise HTTPException(409, '来源正在采集，请完成后再修改')
        config = form.model_dump(exclude={'project_id'})
        fields = tuple(config)
        conn.execute('UPDATE sources SET ' + ','.join(key + '=?' for key in fields) +
                     ",due=?,status='配置已更新，等待采集' WHERE id=? AND project_id=?",
                     (*config.values(), time.time() + form.minutes * 60, source_id, form.project_id))
    return {'saved': True, 'id': source_id}


@app.delete('/api/sources/{source_id}')
def remove_source(source_id: int, project_id: int):
    with database() as conn:
        conn.execute('BEGIN IMMEDIATE')
        project_settings(conn, project_id)
        row = conn.execute('SELECT lease_until FROM sources WHERE id=? AND project_id=?',
                           (source_id, project_id)).fetchone()
        if not row:
            raise HTTPException(404, '当前项目找不到这个资料来源')
        if row['lease_until'] and row['lease_until'] > time.time():
            raise HTTPException(409, '来源正在采集，请完成后再移除')
        conn.execute('DELETE FROM seen WHERE source=?', (source_id,))
        conn.execute('DELETE FROM sources WHERE id=? AND project_id=?', (source_id, project_id))
    return {'removed': True, 'materials_retained': True}


class Interval(BaseModel):
    platform: str | None = Field(default=None,max_length=80)
    minutes: int = Field(ge=0, le=43200)


@app.put("/api/sources/{source_id}/interval")
def interval(source_id: int, form: Interval):
    with database() as conn:
        if not conn.execute(
            "UPDATE sources SET minutes=?,due=?,platform=coalesce(?,platform) WHERE id=?",
            (form.minutes, time.time() + 60 * form.minutes, form.platform, source_id),
        ).rowcount:
            raise HTTPException(404, "来源不存在")
    return form


@app.post("/api/sources/{source_id}/refresh")
def refresh(source_id: int):
    lease = uuid.uuid4().hex
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
        if not row:
            raise HTTPException(404, "来源不存在")
        source = dict(row)
        if source["lease_until"] > time.time():
            raise HTTPException(409, "该来源正在采集")
        conn.execute(
            "UPDATE sources SET lease=?,lease_until=?,status=? WHERE id=?",
            (lease, time.time() + 600, "正在采集", source_id),
        )
    try:
        rows = read_source(source)
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT id FROM sources WHERE id=? AND lease=?", (source_id, lease)
            ).fetchone():
                raise HTTPException(409, "本次采集已由新任务接管")
            materials = []
            updated = 0
            for record in rows:
                fingerprint = connections.digest(
                    json.dumps(record, ensure_ascii=False, sort_keys=True)
                )
                old = conn.execute(
                    "SELECT hash FROM seen WHERE source=? AND key=?",
                    (source_id, record["key"]),
                ).fetchone()
                if old and old["hash"] == fingerprint:
                    continue
                updated += int(old is not None)
                conn.execute(
                    "INSERT OR REPLACE INTO seen VALUES(?,?,?)",
                    (source_id, record["key"], fingerprint),
                )
                materials.append(
                    {
                        "id": len(materials) + 1,
                        "title": record["title"],
                        "body": record["body"],
                        "raw": record,
                    }
                )
            run = None
            if materials:
                config = {
                    "filename": source["name"],
                    "project_id": source["project_id"],
                    "source_id": source_id,
                    "format": source["kind"],
                }
                run = insert_run(conn, source["name"], config, materials)
                stage_bots.dispatch_collected_run(conn, run, 'cleaning')
            status = f"读取 {len(rows)} · 新增 {len(materials) - updated} · 更新 {updated} · 重复 {len(rows) - len(materials)}"
            conn.execute("""INSERT INTO batches(project_id,source_id,run_id,name,received,added,updated,duplicates)
                VALUES(?,?,?,?,?,?,?,?)""", (source['project_id'],source_id,run['id'] if run else None,
                source['name'],len(rows),len(materials)-updated,updated,len(rows)-len(materials)))
            conn.execute(
                "UPDATE sources SET status=?,lease=NULL,lease_until=0,due=?+60*minutes WHERE id=?",
                (status, time.time(), source_id),
            )
            return {"run": run, "status": status}
    except Exception as exc:
        message = exc.detail if isinstance(exc, HTTPException) else "来源处理失败"
        with database() as conn:
            released = conn.execute(
                "UPDATE sources SET status=?,lease=NULL,lease_until=0,due=?+60*minutes WHERE id=? AND lease=?",
                (message, time.time(), source_id, lease),
            )
            if released.rowcount:
                conn.execute("INSERT INTO batches(project_id,source_id,name,error) VALUES(?,?,?,?)",
                             (source['project_id'],source_id,source['name'],str(message)))
        raise


def schedule(stop):
    while not stop.wait(5):
        process_outbox()
        if hasattr(app.state, 'collect_due'):
            app.state.collect_due(stop)
        with database() as conn:
            ids = conn.execute(
                "SELECT id FROM sources WHERE minutes>0 AND due<=? AND lease_until<=?",
                (time.time(), time.time()),
            ).fetchall()
        for row in ids:
            if stop.is_set():
                return
            try:
                refresh(row["id"])
            except (HTTPException, ValueError, KeyError, sqlite3.Error) as exc:
                logging.getLogger(__name__).warning(
                    "来源 %s 刷新失败 (%s)", row["id"], type(exc).__name__
                )


class Destination(BaseModel):
    database: str = Field(min_length=1, max_length=100)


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


def notion_snapshot(run):
    return json.dumps(
        {
            "schema": 1,
            "name": run["name"],
            "stage": run["stage"],
            "payload": run["payload"],
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def read_snapshot(page):
    result = connections.notion("GET", f"blocks/{page}/children?page_size=100")
    chunks = []
    for block in result["results"]:
        if block["type"] != "code":
            raise HTTPException(409, "远端内容已变更，请人工核对")
        chunks.extend(span["plain_text"] for span in block["code"]["rich_text"])
    if result.get("has_more"):
        raise HTTPException(409, "远端内容长度不符")
    return "".join(chunks)


class RestorePage(BaseModel):
    page_id: str
    project_id: int = Field(ge=1)
    preview_id: str | None = Field(default=None, min_length=64, max_length=64)


def validate_library_snapshot(data, material_count):
    candidates = data.get("recommendations", [])
    if (
        not isinstance(data["config"], dict)
        or not isinstance(candidates, list)
        or not isinstance(data["config"].get("filename", ""), str)
    ):
        raise TypeError()
    keys = set()
    for candidate in candidates:
        if not isinstance(candidate, dict) or not isinstance(
            candidate.get("key"), (str, int)
        ):
            raise TypeError()
        key = str(candidate["key"])
        if key in keys or not key or not candidate.get("ids"):
            raise ValueError()
        keys.add(key)
    for topic in [*candidates, *([data["topic"]] if "topic" in data else [])]:
        if not isinstance(topic, dict) or not isinstance(topic.get("title"), str):
            raise TypeError()
        ids = topic.get("ids", [topic.get("id")])
        if (
            not isinstance(ids, list)
            or not ids
            or not all(
                type(ident) is int and 1 <= ident <= material_count for ident in ids
            )
            or not all(
                isinstance(topic.get(field, ""), str) for field in ("term", "reason")
            )
        ):
            raise ValueError()
    reviews = data.get("reviews", [])
    if not isinstance(reviews, list) or not all(
        isinstance(row, dict) for row in reviews
    ):
        raise ValueError()
    stamp = data.get("draft_updated")
    if stamp is not None:
        stamp = datetime.fromisoformat(stamp)
        data["draft_updated"] = stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC).isoformat()


@app.post("/api/notion/restore")
def restore_page(form: RestorePage, preview: bool = False):
    page = connections.database_id(form.page_id)
    try:
        snapshot = read_snapshot(page)
        saved = json.loads(snapshot)
        data = saved["payload"]
        stage = saved["stage"]
        if saved["schema"] != 1 or type(stage) is not int or stage not in range(1, 6):
            raise ValueError()
        materials = data["materials"]
        if not isinstance(materials, list) or not 1 <= len(materials) <= 2000:
            raise ValueError()
        if not all(
            item["id"] == index
            and isinstance(item["body"], str)
            and isinstance(item["title"], str)
            for index, item in enumerate(materials, 1)
        ):
            raise ValueError()
        config = data["config"]
        validate_library_snapshot(data, len(materials))
        rules = Rules(**config).model_dump()
        if stage >= 2 and (
            len(data["cleaned"]) != len(materials)
            or not all(
                isinstance(row["reason"], str)
                and isinstance(row["body"], str)
                and row["id"] == index
                for index, row in enumerate(data["cleaned"], 1)
            )
        ):
            raise ValueError()
        if stage >= 3 and not all(
            isinstance(row["quote"], str) and 1 <= row["id"] <= len(materials)
            for row in data["insights"]
        ):
            raise ValueError()
        if stage >= 4 and (
            not isinstance(data["topic"]["title"], str)
            or not any(row["id"] == data["topic"]["id"] for row in data["insights"])
        ):
            raise ValueError()
        if stage == 5 and (
            not data["drafts"]
            or not isinstance(data["drafts"], list)
            or not all(isinstance(draft, str) for draft in data["drafts"])
        ):
            raise ValueError()
    except (KeyError, ValueError, TypeError) as exc:
        raise HTTPException(422, "页面缺少有效的 DM 快照或版本不兼容") from exc
    with database() as conn:
        project_settings(conn, form.project_id)
        preview_id = integrations.fingerprint([form.project_id, page, snapshot])
        if preview:
            return {'preview_id': preview_id, 'page': page, 'project_id': form.project_id,
                    'name': str(saved.get('name', '恢复运行')), 'version': len(data.get('drafts', []))}
        if form.preview_id is not None and form.preview_id != preview_id:
            raise HTTPException(409, '目标或远端快照已变化，请重新预览')
        data["config"] = {
            **config,
            **rules,
            "project_id": form.project_id,
            "notion_database": "",
        }
        data["restored_from"] = page
        data.pop('parent', None)
        cursor = conn.execute(
            "INSERT INTO runs(name,stage,payload,project_id) VALUES(?,?,?,?)",
            (
                str(saved.get("name", "恢复运行")),
                stage,
                json.dumps(data, ensure_ascii=False),
                form.project_id,
            ),
        )
        restored_id = cursor.lastrowid
        for item in materials:
            old = item.get('provenance')
            if old:
                source = old.get('source') if isinstance(old, dict) else None
                item['provenance'] = {'run_id': restored_id, 'material_id': item['id'],
                                      'source': source or config.get('filename'), 'title': item['title']}
        conn.execute('UPDATE runs SET payload=? WHERE id=?', (json.dumps(data, ensure_ascii=False), restored_id))
        return get_run(conn, restored_id)


@app.post("/api/runs/{run_id}/notion")
def deliver(run_id: int, dest: Destination):
    run = detail(run_id)
    return write_snapshot(run_id, run["name"], notion_snapshot(run), dest.database)


def write_snapshot(run_id, name, snapshot, database_name):
    dbid = connections.database_id(database_name)
    chunks = [
        snapshot[offset : offset + 950] for offset in range(0, len(snapshot), 950)
    ]
    if len(chunks) > 100 or len(snapshot.encode()) > 350000:
        raise HTTPException(422, "快照超过 Notion 单页容量，请使用本地备份")
    props = connections.notion("GET", "databases/" + dbid)["properties"]
    title_field = next(
        (name for name, prop in props.items() if prop["type"] == "title"), None
    )
    if not title_field:
        raise HTTPException(422, "目标库缺少标题属性")
    fingerprint = connections.digest(snapshot)
    with database() as conn:
        workspace = conn.execute("SELECT id FROM workspace").fetchone()["id"]
        key = f"{dbid}/{workspace}/{run_id}/{fingerprint}"
        name = f"{name[:80]} · DM {workspace[:10]}-{run_id}-{fingerprint[:20]}"
        claimed = conn.execute(
            "INSERT OR IGNORE INTO deliveries VALUES(?,NULL,'pending')", (key,)
        ).rowcount
        receipt = conn.execute(
            "SELECT page FROM deliveries WHERE key=?", (key,)
        ).fetchone()
    page = receipt["page"]
    if not page:
        query = {"filter": {"property": title_field, "title": {"equals": name}}}
        try:
            matches = connections.notion("POST", f"databases/{dbid}/query", query)[
                "results"
            ]
        except HTTPException:
            if claimed:
                with database() as conn:
                    conn.execute(
                        "DELETE FROM deliveries WHERE key=? AND page IS NULL", (key,)
                    )
            raise
        if len(matches) > 1:
            raise HTTPException(409, "找到多个同名快照，请人工对账")
        if matches:
            page = matches[0]["id"]
        elif not claimed:
            raise HTTPException(409, "先前写入结果待确认；尚未查到快照，请稍后再对账")
        else:
            rich = lambda text: [{"type": "text", "text": {"content": text}}]
            blocks = [
                {
                    "object": "block",
                    "type": "code",
                    "code": {"language": "json", "rich_text": rich(chunk)},
                }
                for chunk in chunks
            ]
            page = connections.notion(
                "POST",
                "pages",
                {
                    "parent": {"database_id": dbid},
                    "properties": {title_field: {"title": rich(name)}},
                    "children": blocks,
                },
            )["id"]
        with database() as conn:
            conn.execute("UPDATE deliveries SET page=? WHERE key=?", (page, key))
    if read_snapshot(page) != snapshot:
        raise HTTPException(409, "远端快照与当前版本不同，已保留远端内容")
    with database() as conn:
        conn.execute("UPDATE deliveries SET status='verified' WHERE key=?", (key,))
    return {"page": page, "status": "已保存并回读核实", "hash": fingerprint}


def process_outbox():
    with database() as conn:
        conn.execute("BEGIN IMMEDIATE")
        job = conn.execute(
            "SELECT * FROM outbox WHERE state IN ('待同步','同步中') AND lease_until<? ORDER BY id LIMIT 1",
            (time.time(),),
        ).fetchone()
        if not job:
            return
        conn.execute(
            "UPDATE outbox SET state='同步中',lease_until=? WHERE id=?",
            (time.time() + 300, job["id"]),
        )
    try:
        write_snapshot(
            job["run_id"],
            json.loads(job["snapshot"])["name"],
            job["snapshot"],
            job["target"],
        )
        state, error = "已核实", ""
    except (HTTPException, KeyError, ValueError, sqlite3.Error) as exc:
        state, error = (
            "待处理",
            str(exc.detail) if isinstance(exc, HTTPException) else "连接器未完成写入",
        )
    with database() as conn:
        conn.execute(
            "UPDATE outbox SET state=?,error=?,lease_until=0 WHERE id=?",
            (state, error, job["id"]),
        )


@app.get("/api/runs/{run_id}/sync")
def sync_state(run_id: int):
    with database() as conn:
        return [
            dict(row)
            for row in conn.execute(
                "SELECT id,state,error FROM outbox WHERE run_id=? ORDER BY id DESC",
                (run_id,),
            )
        ]


@app.post("/api/runs/{run_id}/sync")
def retry_sync(run_id: int):
    with database() as conn:
        conn.execute(
            "UPDATE outbox SET state='待同步',error='' WHERE run_id=? AND state='待处理'",
            (run_id,),
        )
    return {"status": "已重新排队"}


@app.get("/api/runs/{run_id}/receipts")
def receipts(run_id: int):
    with database() as conn:
        workspace = conn.execute("SELECT id FROM workspace").fetchone()["id"]
        return [
            dict(row)
            for row in conn.execute(
                "SELECT page,status FROM deliveries WHERE key LIKE ?",
                (f"%/{workspace}/{run_id}/%",),
            )
        ]


draft_archive.mount(app, database, get_run, project_settings)
reader_signals.mount(app, database, project_settings)
stage_bots.mount(app, database, project_settings, get_run, insert_run, persist)
peer_report.mount(app, database, project_settings)
service_credentials.mount(app, ROOT)
online_libraries.mount(app, database, project_settings, insert_run)
processing_settings.mount(app, ROOT)
integrations.mount(app, database, project_settings, AccountDay, write_account_day, get_run)
account_reporting.mount(app, database, project_settings, account_exists)
mount_collection(app, database, insert_run, project_settings)
collection_tasks.mount(app, database, insert_run, project_settings, clean, persist)
mount_references(app, database, project_settings, topic_rows)
publishing.mount_publishing(app, database, project_settings)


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
