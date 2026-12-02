"""Project-scoped collection tasks collected by the browser companion."""

import hashlib
import json
import re
import secrets
import time
import psutil
from stage_bots import dispatch_collected_run
from typing import Annotated, Literal
from urllib.parse import quote, urlsplit

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator


NAMES = {"instagram": "Instagram", "tiktok": "TikTok", "douyin": "抖音",
         "xiaohongshu": "小红书", "bilibili": "哔哩哔哩", "x": "X"}
HOSTS = {key: f"www.{key}.com" for key in NAMES}
HOSTS["x"] = "x.com"
ACCOUNT = {
    "instagram": ("/{}/", r"[A-Za-z0-9._]{1,30}"),
    "tiktok": ("/@{}", r"[A-Za-z0-9._]{1,24}"),
    "douyin": ("/user/{}", r"[A-Za-z0-9_-]{8,128}"),
    "xiaohongshu": ("/user/profile/{}", r"[0-9a-fA-F]{24}"),
    "bilibili": ("/{}", r"[1-9][0-9]{0,19}"),
    "x": ("/{}", r"[a-zA-Z0-9_]{1,15}"),
}
SEARCH = {"instagram": "www.instagram.com/explore/search/keyword/?q=",
          "tiktok": "www.tiktok.com/search?q=", "douyin": "www.douyin.com/search/",
          "xiaohongshu": "www.xiaohongshu.com/search_result?keyword=",
          "bilibili": "search.bilibili.com/all?keyword=", "x": "x.com/search?q="}
POST = {"instagram": r"/(?:p|reel)/([A-Za-z0-9_-]+)",
        "tiktok": r"/@[A-Za-z0-9._]{1,24}/video/([0-9]+)",
        "douyin": r"/(?:video|note)/([0-9]+)",
        "xiaohongshu": r"/(?:explore|discovery/item)/([a-fA-F0-9]{24})",
        "bilibili": r"/video/(BV[A-Za-z0-9]{10}|av[0-9]+)",
        "x": r"/[A-Za-z0-9_]{1,15}/status/([0-9]+)"}
RESERVED = {"instagram": {"p", "reel", "reels", "accounts", "explore", "direct", "stories"},
            "x": {"i", "home", "search", "explore", "settings", "messages", "notifications", "compose", "intent"}}
Identifier = Annotated[int, Field(ge=1, le=2**63 - 1)]
Text = Annotated[str, StringConstraints(strip_whitespace=True)]
CollectorLabel = Annotated[Text, Field(max_length=256)]
SignalLane = Literal['peer', 'trend', 'own', 'ai_material']
PLUGIN_PENDING = '等待浏览器插件采集并回传作品'


class TaskForm(BaseModel):
    comment_limit: int = Field(default=20, strict=True, ge=0, le=20)
    signal_lane: SignalLane | None = None
    collector_label: CollectorLabel | None = None
    platform: Literal["instagram", "tiktok", "douyin", "xiaohongshu", "bilibili", "x"]
    mode: Literal["account", "topic"]
    query: Text = Field(min_length=1, max_length=2048)
    limit: int = Field(strict=True, ge=1, le=50)
    minutes: int = Field(default=0, ge=0, le=43200)


class BatchTaskForm(BaseModel):
    tasks: list[TaskForm] = Field(min_length=1, max_length=24)


class TaskSettings(BaseModel, extra='forbid'):
    comment_limit: int = Field(default=20, strict=True, ge=0, le=20)
    signal_lane: SignalLane | None = None
    collector_label: CollectorLabel | None = None
    limit: int = Field(strict=True, ge=1, le=50)
    minutes: int = Field(strict=True, ge=0, le=43200)


class Segment(BaseModel):
    start: float = Field(ge=0, allow_inf_nan=False)
    end: float = Field(gt=0, allow_inf_nan=False)
    text: Text = Field(min_length=1, max_length=5000)

    @model_validator(mode='after')
    def chronological(self):
        if self.end <= self.start:
            raise ValueError('字幕结束时间必须晚于开始时间')
        return self


class ImageText(BaseModel):
    index: int = Field(ge=1, le=1000)
    text: str = Field(default='', max_length=20000)
    status: str = Field(max_length=50)
    error: str = Field(default='', max_length=500)


class VisualFrame(BaseModel):
    time: float = Field(ge=0, allow_inf_nan=False)
    text: str = Field(default='', max_length=20000)
    status: str = Field(max_length=50)


class ReaderComment(BaseModel):
    quote: Text = Field(min_length=1, max_length=1000)
    reader: Text = Field(default='', max_length=100)


class EngagementMetrics(BaseModel, extra='ignore'):
    likes: int | None = Field(default=None, ge=0, le=10**12)
    collects: int | None = Field(default=None, ge=0, le=10**12)
    comments: int | None = Field(default=None, ge=0, le=10**12)
    shares: int | None = Field(default=None, ge=0, le=10**12)
    views: int | None = Field(default=None, ge=0, le=10**12)


class Item(BaseModel):
    metrics: EngagementMetrics | None = None
    comment_read_status: Literal['detail_unavailable','read','login_required','time_limit','no_permission'] | None = None
    comment_limit: int | None = Field(default=None,strict=True,ge=0,le=20)
    reader_comments: list[ReaderComment] = Field(default_factory=list, max_length=20)
    external_id: Text = Field(min_length=1, max_length=128)
    title: Text = Field(max_length=500)
    body: Text = Field(max_length=50000)
    url: str = Field(max_length=4096)
    access_url: str = Field(default='', max_length=4096)
    author: Text = Field(max_length=256)
    content_level: Literal['title_only', 'summary', 'visible_text', 'detail_text', 'subtitle', 'transcript'] = 'summary'
    depth_status: str = Field(default='detail_unavailable', max_length=80)
    detail_error: str = Field(default='', max_length=500)
    detail_source: str = Field(default='', max_length=80)
    content_truncated: bool = False
    language: str = Field(default='', max_length=40)
    segments: list[Segment] = Field(default_factory=list, max_length=2000)
    media_parts: int = Field(default=1, ge=1, le=10000)
    media_part: int = Field(default=1, ge=1, le=10000)
    image_urls: list[str] = Field(default_factory=list, max_length=24)
    images_incomplete: bool = False
    image_assets: list[dict] = Field(default_factory=list, max_length=24)
    frame_assets: list[dict] = Field(default_factory=list, max_length=8)
    media_kind: Literal['unknown', 'image', 'video', 'audio', 'text'] = 'unknown'
    transcript_text: str = Field(default='', max_length=50000)
    transcript_segments: list[Segment] = Field(default_factory=list, max_length=2000)
    image_texts: list[ImageText] = Field(default_factory=list, max_length=24)
    image_observations: list[ImageText] = Field(default_factory=list, max_length=24)
    description_text: str = Field(default='', max_length=50000)
    visual_frames: list[VisualFrame] = Field(default_factory=list, max_length=8)
    media_status: str = Field(default='', max_length=80)
    missing: list[str] = Field(default_factory=list, max_length=100)
    extracted_body: str = Field(default='', max_length=50000)
    analysis_status: str = Field(default='unavailable', max_length=80)
    analysis_truncated: bool = False
    analysis: dict = Field(default_factory=dict)
    analysis_error: str = Field(default='', max_length=1000)
    analysis_model: str = Field(default='', max_length=200)
    analysis_version: str = Field(default='', max_length=80)
    analysis_fingerprint: str = Field(default='', max_length=100)
    evidence: list[dict] = Field(default_factory=list, max_length=300)
    processing_status: Literal['complete', 'partial'] = 'partial'
    processing_missing: list[str] = Field(default_factory=list, max_length=100)


class Results(BaseModel):
    collector_confirmed: bool = Field(default=False, strict=True)
    detected_viewer: str = Field(default='', max_length=256)
    attempt_token: str = Field(min_length=1, max_length=128)
    items: list[Item] = Field(max_length=50)


def checked_path(url, host):
    allowed = {host, host.removeprefix('www.')}
    if host == 'x.com':
        allowed.update(('www.x.com', 'twitter.com', 'www.twitter.com'))
    if re.search(r'[\s\\\x00-\x1f\x7f]', url):
        raise HTTPException(422, '链接含无效字符')
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise HTTPException(422, '链接格式无效') from exc
    if parts.scheme != 'https' or parts.netloc.lower() not in allowed:
        raise HTTPException(422, '请输入对应平台的官方 HTTPS 链接')
    return parts.path.removesuffix('/')


def target(form):
    platform, query = form.platform, form.query
    if re.search(r'[\x00-\x1f\x7f]', query):
        raise HTTPException(422, '查询含无效字符')
    if form.mode == 'topic':
        if len(query) > 200 or (platform == 'douyin' and query in ('.', '..')):
            raise HTTPException(422, '话题无效或过长')
        return query, 'https://' + SEARCH[platform] + quote(query, safe='')
    host = 'space.bilibili.com' if platform == 'bilibili' else HOSTS[platform]
    template, identifier = ACCOUNT[platform]
    if '://' in query:
        path = checked_path(query, host)
        match = re.fullmatch(template.rstrip('/').format(f'({identifier})'), path)
        query = match.group(1) if match else ''
    elif platform in ('instagram', 'tiktok', 'x'):
        query = query.removeprefix('@')
    if (not re.fullmatch(identifier, query) or query in ('.', '..')
            or query.lower() in RESERVED.get(platform, ())):
        raise HTTPException(422, '请输入有效的账号标识或官方主页链接')
    return query, 'https://' + host + template.format(query)


def normalized(platform, item):
    path = checked_path(item.url, HOSTS[platform])
    match = re.fullmatch(POST[platform], path)
    if not match or match.group(1) != item.external_id:
        raise HTTPException(422, '作品链接与平台或作品标识不匹配')
    if item.access_url:
        access_path = checked_path(item.access_url, HOSTS[platform])
        if access_path != path:
            raise HTTPException(422, '详情访问地址与作品不一致')
    if not item.title and not item.body:
        raise HTTPException(422, '作品缺少标题和正文')
    record = {**item.model_dump(), 'url': 'https://' + HOSTS[platform] + path}
    for key in ('comment_read_status','comment_limit'):
        if record[key] is None:
            del record[key]
    if record.get('metrics') is None:
        record.pop('metrics', None)
    else:
        cleaned_metrics = {k: v for k, v in record['metrics'].items() if v is not None}
        if cleaned_metrics:
            record['metrics'] = cleaned_metrics
        else:
            del record['metrics']
    if not record['reader_comments']:
        del record['reader_comments']
    return record


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def limit_comments(record, limit):
    record['comment_limit'] = limit
    unique = {}
    for comment in record.pop('reader_comments', []):
        if len(unique) >= limit:
            break
        unique.setdefault((comment['quote'],comment['reader']),comment)
    if unique:
        record['reader_comments'] = list(unique.values())


def comment_feedback(record, platform):
    limit = record.get('comment_limit',20)
    count = len(record.get('reader_comments',[]))
    reason = ''
    if not limit:
        reason = '本任务已关闭评论采集'
    elif count < limit:
        reason = {'time_limit':'详情读取超时','no_permission':'未授权读取详情页',
                  'login_required':'页面跳转或需要登录','detail_unavailable':'未能定位作品详情区',
                  'read':'当前页面可读取的去重评论不足上限'}.get(record.get('comment_read_status'),
                  '旧版回传未记录评论不足原因')
    return dict(count=count,limit=limit,reason=reason)


def initialize(conn):
    from peer_report import initialize_reviews
    import collector_guard
    initialize_reviews(conn)
    collector_guard.initialize(conn)
    conn.execute('''CREATE TABLE IF NOT EXISTS collection_material_retries (
        run_id INTEGER, material_id INTEGER, token TEXT, expires REAL,
        PRIMARY KEY(run_id, material_id))''')
    import content_image_store
    content_image_store.initialize(conn)
    conn.execute('''CREATE TABLE IF NOT EXISTS collection_tasks (
        id INTEGER PRIMARY KEY AUTOINCREMENT, project_id INTEGER NOT NULL, platform TEXT NOT NULL,
        mode TEXT NOT NULL, query TEXT NOT NULL, url TEXT NOT NULL, "limit" INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'ready', attempt_token TEXT, receipt TEXT, signature TEXT,
        created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS collection_posts (
        project_id INTEGER NOT NULL, platform TEXT NOT NULL, external_id TEXT NOT NULL, hash TEXT NOT NULL,
        PRIMARY KEY(project_id,platform,external_id))''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(collection_posts)')}
    if 'depth_rank' not in columns:
        conn.execute('ALTER TABLE collection_posts ADD COLUMN depth_rank INTEGER NOT NULL DEFAULT 0')
    if 'quality' not in columns:
        conn.execute('ALTER TABLE collection_posts ADD COLUMN quality INTEGER NOT NULL DEFAULT 0')
    conn.execute('''CREATE TABLE IF NOT EXISTS collection_retry_checkpoint(task INTEGER, origin INTEGER,
        external_id TEXT, input_hash TEXT, result TEXT, PRIMARY KEY(task,origin,external_id))''')
    conn.execute('''CREATE TRIGGER IF NOT EXISTS collection_checkpoint_delete AFTER DELETE ON collection_tasks
        BEGIN DELETE FROM collection_retry_checkpoint WHERE task=OLD.id; END''')
    task_columns = {row[1] for row in conn.execute('PRAGMA table_info(collection_tasks)')}
    if 'comment_limit' not in task_columns:
        conn.execute('ALTER TABLE collection_tasks ADD COLUMN comment_limit INTEGER NOT NULL DEFAULT 20 CHECK(comment_limit BETWEEN 0 AND 20)')
    if 'signal_lane' not in task_columns:
        conn.execute("ALTER TABLE collection_tasks ADD COLUMN signal_lane TEXT NOT NULL DEFAULT 'trend' CHECK(signal_lane IN ('peer','trend','own','ai_material'))")
        conn.execute("UPDATE collection_tasks SET signal_lane='peer' WHERE mode='account'")
    else:
        ddl_row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='collection_tasks'").fetchone()
        ddl_sql = (ddl_row[0] or '') if ddl_row else ''
        if "'scene'" in ddl_sql or "'ai_material'" not in ddl_sql:
            saved_lanes = list(conn.execute('SELECT id, signal_lane FROM collection_tasks'))
            conn.execute('ALTER TABLE collection_tasks DROP COLUMN signal_lane')
            conn.execute("ALTER TABLE collection_tasks ADD COLUMN signal_lane TEXT NOT NULL DEFAULT 'trend' CHECK(signal_lane IN ('peer','trend','own','ai_material'))")
            for tid, lane in saved_lanes:
                mapped = lane if lane in ('peer', 'trend', 'own', 'ai_material') else 'trend'
                conn.execute('UPDATE collection_tasks SET signal_lane=? WHERE id=?', (mapped, tid))
    if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='collection_comments'").fetchone():
        conn.execute('''CREATE TABLE collection_comments(project INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            platform TEXT NOT NULL, external_id TEXT NOT NULL, lane TEXT NOT NULL, reader TEXT NOT NULL,
            quote TEXT NOT NULL, url TEXT NOT NULL, day TEXT NOT NULL, PRIMARY KEY(project,platform,external_id,lane,reader,quote))''')
        project_column = 'r.project_id' if any(row[1] == 'project_id' for row in conn.execute('PRAGMA table_info(runs)')) else '1'
        conn.execute(f'''INSERT OR IGNORE INTO collection_comments
            SELECT t.project_id,t.platform,m.value ->> '$.raw.external_id',coalesce(r.payload ->> '$.config.signal_lane',t.signal_lane),
                coalesce(c.value ->> '$.reader',''),c.value ->> '$.quote',m.value ->> '$.raw.url',date(r.created,'localtime')
            FROM runs r JOIN collection_tasks t ON t.id=(r.payload ->> '$.config.collection_task_id') AND t.project_id={project_column},
                json_each(r.payload,'$.materials') m,json_each(m.value,'$.raw.reader_comments') c
            WHERE r.payload ->> '$.parent' IS NULL ORDER BY r.created,r.id''')
    for name, definition in [('collector_label', "TEXT NOT NULL DEFAULT ''"), ('minutes', 'INTEGER NOT NULL DEFAULT 0'), ('due', 'REAL NOT NULL DEFAULT 0'),
                             ('owner_pid', 'INTEGER'), ('owner_started', 'REAL'), ('resume_status', 'TEXT'),
                             ('lease_until', 'REAL NOT NULL DEFAULT 0'), ('last_run_id', 'INTEGER'), ('current_partial', 'INTEGER'), ('last_error', "TEXT NOT NULL DEFAULT ''")]:
        if name not in task_columns:
            conn.execute(f'ALTER TABLE collection_tasks ADD COLUMN {name} {definition}')
    owners = conn.execute("SELECT id,owner_pid,owner_started,resume_status FROM collection_tasks WHERE status='reading' AND owner_pid IS NOT NULL").fetchall()
    for task_id, pid, started, resume in owners:
        try:
            process = psutil.Process(pid)
            if process.create_time() == started and process.status() != psutil.STATUS_ZOMBIE:
                continue
        except psutil.NoSuchProcess:
            pass
        except psutil.AccessDenied:
            continue
        conn.execute("UPDATE collection_tasks SET status=?,lease_until=0,owner_pid=NULL,owner_started=NULL,last_error=? WHERE id=?",
                     (resume, '工作台上次中断，可继续本轮采集或解析', task_id))


def default_signal_lane(mode):
    return 'peer' if mode == 'account' else 'trend'


def insert_task(conn, project, form):
    query, url = target(form)
    return conn.execute('''INSERT INTO collection_tasks(project_id,platform,mode,query,url,"limit",comment_limit,minutes,due,collector_label,signal_lane)
        VALUES(?,?,?,?,?,?,?,?,?,?,?)''', (project, form.platform, form.mode, query, url, form.limit,form.comment_limit,
        form.minutes, time.time() + form.minutes * 60, form.collector_label or '', form.signal_lane or default_signal_lane(form.mode))).lastrowid


def public(row):
    value = {key: row[key] for key in row.keys() if key not in ('receipt', 'signature', 'owner_pid', 'owner_started', 'resume_status')}
    receipt = json.loads(row['receipt']) if row['receipt'] else {}
    value['run_id'] = receipt.get('run_id')
    value['batch_partial'] = row['current_partial'] if receipt and row['current_partial'] is not None else receipt.get('batch_partial')
    value['result'] = receipt or None
    value['next_run'] = row['due'] if row['minutes'] and row['status'] != 'browser' else None
    value['last_run_id'] = value['run_id'] or row['last_run_id']
    value['message'] = row['last_error'] or receipt.get('message', '')
    return value


def mount(app, database, insert_run, project_settings, clean=None, persist=None, data_dir_fn=None, root_dir=None):
    route = '/api/projects/{project}/collection-tasks'
    import collector_guard
    import content_image_store
    content_image_store.mount(app, database, project_settings)
    from processing_settings import mount_cleaning_preview
    mount_cleaning_preview(app, database, project_settings)

    def _data_dir():
        return data_dir_fn() if callable(data_dir_fn) else data_dir_fn

    def process_content(task, rows, **options):
        import content_pipeline
        cache = content_image_store.ImageCache(database, task['project_id'])
        return content_pipeline.process(task['platform'], rows,
            task['query'] if task['mode'] == 'topic' else '', media_cache=cache, **options)

    def lookup(conn, project, source):
        row = conn.execute('SELECT * FROM collection_tasks WHERE project_id=? AND id=?',
                           (project, source)).fetchone()
        if row is None:
            raise HTTPException(404, '项目中找不到采集任务')
        return row

    media_route = '/api/projects/{project}/collection-materials/{run_id}/{material_id}'

    def material(conn, project, run_id, material_id):
        row = conn.execute('SELECT payload FROM runs WHERE project_id=? AND id=?', (project, run_id)).fetchone()
        payload = json.loads(row['payload']) if row else {}
        config = payload.get('config', {})
        for record in payload.get('materials', []):
            if record['id'] == material_id:
                if config.get('format') == 'platform' and config.get('platform') in HOSTS and record.get('raw'):
                    return payload, record['raw']
                body = record.get('body') or ''
                if config.get('extracted_from') == 'media':
                    return payload, {'body':body, 'media_kind':'audio', 'transcript_text':body}
                return payload, {'body':body, 'media_kind':'text'}
        raise HTTPException(404, '项目中找不到该素材')

    @app.get(media_route)
    def material_report(project: Identifier, run_id: Identifier, material_id: Identifier):
        from content_pipeline import media_report
        with database() as conn:
            payload, raw = material(conn, project, run_id, material_id)
            report = media_report(raw)
            if payload['config'].get('format') == 'platform':
                report['comments'] = comment_feedback(raw,payload['config']['platform'])
            task_id = payload['config'].get('collection_task_id')
            task = conn.execute('SELECT id,last_run_id FROM collection_tasks WHERE project_id=? AND id=?', (project,task_id)).fetchone()
            if task:
                report.update(task_id=task['id'], latest_batch=task['last_run_id']==run_id)
            return report

    @app.post(media_route + '/retry-speech')
    def retry_speech(project: Identifier, run_id: Identifier, material_id: Identifier):
        import time
        import collection_depth
        from content_pipeline import SPEECH_MISSING, media_report
        token = secrets.token_hex(16)
        key = (run_id, material_id)
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            payload, raw = material(conn, project, *key)
            before = media_report(raw)
            if not before['can_retry']:
                return {'before': before, 'after': before}
            try:
                source = normalized(payload['config']['platform'], Item.model_validate(raw))
            except ValidationError as exc:
                raise HTTPException(422, '旧素材缺少平台标识或有效的来源信息，请重新采集') from exc
            source['content_level'] = 'detail_text'
            if not conn.execute('''INSERT INTO collection_material_retries VALUES(?,?,?,?)
                ON CONFLICT(run_id,material_id) DO UPDATE SET token=excluded.token,expires=excluded.expires
                WHERE expires <= ?''', (*key, token, time.time()+180, time.time())).rowcount:
                raise HTTPException(409, '此素材正在补转写，请稍后刷新')
        try:
            try:
                speech = collection_depth.media_text(source, time.monotonic()+90)
            except Exception as exc:
                raise HTTPException(502, '补转写失败，请检查内容处理服务后重试') from exc
            words = (speech.get('body') or '').strip()
            if speech.get('content_level') not in ('subtitle','transcript') or not words:
                raise HTTPException(422, '本次仍未取得字幕或转写，请检查原文和语音转写设置')
            with database() as conn:
                conn.execute('BEGIN IMMEDIATE')
                if not conn.execute('SELECT 1 FROM collection_material_retries WHERE run_id=? AND material_id=? AND token=?', (*key, token)).fetchone():
                    raise HTTPException(409, '本次补转写已过期，请刷新素材')
                payload, current = material(conn, project, *key)
                if current != raw:
                    raise HTTPException(409, '素材已变化，请刷新后重试')
                current['transcript_text'] = words[:50000]
                current['transcript_segments'] = [Segment.model_validate(entry).model_dump() for entry in speech.get('segments', [])[:2000]]
                current['missing'] = [reason for reason in current.get('missing', []) if reason != 'speech_unavailable']
                current['processing_missing'] = [reason for reason in before['missing'] if reason not in (SPEECH_MISSING, 'speech_unavailable')]
                current['processing_status'] = 'partial' if current['processing_missing'] or current['missing'] or current.get('analysis_status') != 'ready' else 'complete'
                conn.execute('UPDATE runs SET payload=? WHERE id=? AND project_id=?', (json.dumps(payload, ensure_ascii=False), run_id, project))
                task = conn.execute('SELECT id,receipt FROM collection_tasks WHERE project_id=? AND id=?',
                                    (project, payload['config'].get('collection_task_id'))).fetchone()
                receipt = json.loads(task['receipt']) if task and task['receipt'] else {}
                if receipt.get('run_id') == run_id:
                    partial = sum(entry.get('raw', {}).get('processing_status') == 'partial' for entry in payload['materials'])
                    conn.execute('UPDATE collection_tasks SET current_partial=? WHERE id=?', (partial, task['id']))
                return {'before': before, 'after': media_report(current)}
        finally:
            with database() as conn:
                conn.execute('DELETE FROM collection_material_retries WHERE run_id=? AND material_id=? AND token=?', (*key, token))

    @app.get(route)
    def tasks(project: Identifier, offset: int = Query(0, ge=0), limit: int | None = Query(None, ge=1, le=100),
              task_id: int | None = Query(None, ge=1, le=2**63-1)):
        with database() as conn:
            conn.execute('BEGIN')
            project_settings(conn, project)
            sql = 'SELECT * FROM collection_tasks WHERE project_id=? ORDER BY id DESC'
            params = [project]
            paging = {}
            if limit is not None:
                total = conn.execute('SELECT count(*) FROM collection_tasks WHERE project_id=?', params).fetchone()[0]
                if task_id and conn.execute('SELECT 1 FROM collection_tasks WHERE project_id=? AND id=?', (project, task_id)).fetchone():
                    ahead = conn.execute('SELECT count(*) FROM collection_tasks WHERE project_id=? AND id>?', (project, task_id)).fetchone()[0]
                    offset = ahead // limit * limit
                offset = min(offset, max(0, (total-1)//limit*limit))
                paging = {'total':total, 'offset':offset}
                sql += ' LIMIT ? OFFSET ?'
                params.extend([limit, offset])
            rows = conn.execute(sql, params)
            counts = dict(conn.execute('SELECT signal_lane,count(*) FROM collection_tasks WHERE project_id=? GROUP BY signal_lane', (project,)))
            return {**paging, 'lane_counts': counts, 'tasks': [public(row) for row in rows],
                    'platforms': [{'id': key, 'name': name} for key, name in NAMES.items()],
                    'protected_accounts': collector_guard.list_protected_accounts(conn, project),
                    'collector_browser': collector_guard.collector_browser_status(_data_dir(), root_dir)}

    @app.post(route, status_code=201)
    def create(project: Identifier, form: TaskForm):
        with database() as conn:
            project_settings(conn, project)
            source = insert_task(conn, project, form)
            return public(lookup(conn, project, source))

    @app.post(route + '/batch', status_code=201)
    def create_batch(project: Identifier, form: BatchTaskForm):
        lane_titles = {
            'peer': '同赛道对标账号',
            'trend': '站内热议话题',
            'own': '本号读者提问',
            'ai_material': '领域实用素材',
        }
        prepared = []
        for item in form.tasks:
            try:
                norm_query, url = target(item)
            except HTTPException as exc:
                lane_name = lane_titles.get(item.signal_lane or default_signal_lane(item.mode), '采集任务')
                raise HTTPException(exc.status_code, f'「{lane_name}」中的「{item.query}」：{exc.detail}') from exc
            prepared.append((item, norm_query, url, item.signal_lane or default_signal_lane(item.mode)))

        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project_settings(conn, project)
            existing = {
                (r['platform'], r['mode'], r['query'].lower(), r['signal_lane'])
                for r in conn.execute(
                    'SELECT platform, mode, query, signal_lane FROM collection_tasks WHERE project_id=?',
                    (project,),
                )
            }
            created_ids = []
            skipped = 0
            now = time.time()
            for item, norm_query, url, lane in prepared:
                dedup_key = (item.platform, item.mode, norm_query.lower(), lane)
                if dedup_key in existing:
                    skipped += 1
                    continue
                existing.add(dedup_key)
                tid = conn.execute(
                    '''INSERT INTO collection_tasks(project_id,platform,mode,query,url,"limit",comment_limit,minutes,due,collector_label,signal_lane)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?)''',
                    (
                        project,
                        item.platform,
                        item.mode,
                        norm_query,
                        url,
                        item.limit,
                        item.comment_limit,
                        item.minutes,
                        now + item.minutes * 60,
                        item.collector_label or '',
                        lane,
                    ),
                ).lastrowid
                created_ids.append(tid)
            created_rows = [public(lookup(conn, project, tid)) for tid in created_ids]
            return {'created': created_rows, 'skipped_existing': skipped}

    @app.get('/api/projects/{project}/collection-guard')
    def get_collection_guard(project: Identifier):
        with database() as conn:
            project_settings(conn, project)
            return {
                'protected_accounts': collector_guard.list_protected_accounts(conn, project),
                'collector_browser': collector_guard.collector_browser_status(_data_dir(), root_dir),
            }

    @app.post('/api/projects/{project}/collection-guard/accounts', status_code=201)
    def add_guard_account(project: Identifier, form: collector_guard.GuardAccountForm):
        account = form.account.strip()
        if not account:
            raise HTTPException(422, '请输入要保护的发布主号名称或标识')
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project_settings(conn, project)
            collector_guard.initialize(conn)
            conn.execute(
                'INSERT OR IGNORE INTO collection_protected_accounts(project_id, platform, account) VALUES(?,?,?)',
                (project, form.platform, account),
            )
            return {'protected_accounts': collector_guard.list_protected_accounts(conn, project)}

    @app.delete('/api/projects/{project}/collection-guard/accounts')
    def delete_guard_account(
        project: Identifier,
        platform: Literal['instagram', 'tiktok', 'douyin', 'xiaohongshu', 'bilibili', 'x'] = Query(...),
        account: str = Query(..., min_length=1, max_length=120),
    ):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project_settings(conn, project)
            collector_guard.initialize(conn)
            conn.execute(
                'DELETE FROM collection_protected_accounts WHERE project_id=? AND platform=? AND account=?',
                (project, platform, account.strip()),
            )
            return {'protected_accounts': collector_guard.list_protected_accounts(conn, project)}

    @app.get('/api/collection/collector-browser')
    def get_collector_browser():
        return collector_guard.collector_browser_status(_data_dir(), root_dir)

    @app.post('/api/collection/collector-browser/launch')
    def start_collector_browser(form: collector_guard.CollectorBrowserLaunchForm):
        return collector_guard.launch_collector_browser(
            _data_dir(), root_dir, form.origin, form.platform, form.target_url
        )

    @app.post(route + '/{source}/direct-collect')
    def direct_collect_route(project: Identifier, source: Identifier):
        token = secrets.token_urlsafe(32)
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            now = time.time()
            if task['lease_until'] > now:
                return {'in_progress': True, 'task': public(task), 'message': '该任务正在采集中，请稍候刷新'}
            protected_tokens = (
                collector_guard.protected_tokens_for_platform(conn, project, task['platform'])
                if task['signal_lane'] != 'own'
                else []
            )
            owner = psutil.Process()
            conn.execute(
                "UPDATE collection_tasks SET status='reading',attempt_token=?,signature=NULL,lease_until=?,owner_pid=?,owner_started=?,resume_status='ready',last_error='' WHERE project_id=? AND id=?",
                (token, now + 300, owner.pid, owner.create_time(), project, source),
            )
        try:
            outcome = collector_guard.direct_collect(
                data_dir=_data_dir(),
                root_dir=root_dir,
                platform=task['platform'],
                mode=task['mode'],
                query=task['query'],
                url=task['url'],
                limit=task['limit'],
                comment_limit=task['comment_limit'],
                protected_tokens=protected_tokens,
                allow_own=task['signal_lane'] == 'own',
            )
            if outcome.get('login_required'):
                with database() as conn:
                    conn.execute(
                        "UPDATE collection_tasks SET status='browser',lease_until=0,last_error=? WHERE project_id=? AND id=?",
                        (outcome['message'], project, source),
                    )
                    return {
                        'login_required': True,
                        'launched_collector_browser': outcome.get('launched_collector_browser', False),
                        'task': public(lookup(conn, project, source)),
                        'message': outcome['message'],
                    }
            raw_items = [normalized(task['platform'], Item.model_validate(row)) for row in outcome.get('items', [])]
            for record in raw_items:
                limit_comments(record, task['comment_limit'])
            enriched = list(process_content(task, raw_items, budget_seconds=14)) if raw_items else []
            return commit(
                project,
                source,
                token,
                [Item.model_validate(row) for row in enriched],
                'reading',
            )
        except Exception as exc:
            err_msg = exc.detail if isinstance(exc, HTTPException) else '本机采集未完成，可重试或改用浏览器扩展'
            with database() as conn:
                conn.execute(
                    "UPDATE collection_tasks SET status='failed',lease_until=0,last_error=? WHERE project_id=? AND id=? AND attempt_token=?",
                    (str(err_msg)[:240], project, source, token),
                )
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(502, str(err_msg)) from exc

    @app.get(route + '/{source}')
    def get(project: Identifier, source: Identifier):
        with database() as conn:
            row = lookup(conn, project, source)
            payload = public(row)
            if row['signal_lane'] != 'own':
                protected = collector_guard.protected_tokens_for_platform(conn, project, row['platform'])
                if protected:
                    payload['protected_accounts'] = protected
            return payload

    @app.get(route + '/{source}/authors')
    def discover_authors(project: Identifier, source: Identifier):
        with database() as conn:
            conn.execute('BEGIN')
            task = lookup(conn, project, source)
            if task['mode'] != 'topic':
                raise HTTPException(422, '只有话题任务可以发现候选作者')
            platform = task['platform']
            watched = {row['query'].lower(): row['id'] for row in conn.execute(
                "SELECT id,query FROM collection_tasks WHERE project_id=? AND platform=? AND mode='account' ORDER BY id",
                (project, platform))}
            works = conn.execute('''SELECT material.value ->> '$.raw.external_id' AS post_id,
                material.value ->> '$.raw.author' AS author, material.value ->> '$.raw.url' AS url,
                material.value ->> '$.title' AS title FROM runs, json_each(runs.payload,'$.materials') AS material
                WHERE runs.project_id=? AND json_extract(runs.payload,'$.config.collection_task_id')=?
                AND json_extract(runs.payload,'$.config.format')='platform'
                AND json_extract(runs.payload,'$.config.platform')=? ORDER BY runs.id DESC''',
                (project, source, platform))
            seen, authors = set(), {}
            for work in works:
                post_id = work['post_id']
                if not post_id or post_id in seen:
                    continue
                try:
                    path = checked_path(work['url'] or '', HOSTS[platform])
                except HTTPException:
                    continue
                match = re.fullmatch(POST[platform], path)
                if not match or match[1] != post_id:
                    continue
                seen.add(post_id)
                handle = path.split('/')[1].lstrip('@') if platform in ('x', 'tiktok') else ''
                if handle.lower() in RESERVED.get(platform, ()) or handle in ('.', '..'):
                    handle = ''
                author = (work['author'] or '').strip() or handle
                if not author:
                    continue
                key = (bool(handle), handle.lower() if handle else author)
                if key not in authors:
                    authors[key] = dict(author=author, query=handle, count=0, title=work['title'],
                                        url='https://' + HOSTS[platform] + path,
                                        task_id=watched.get(handle.lower()) if handle else None)
                authors[key]['count'] += 1
            ranked = sorted(authors.values(), key=lambda item: -item['count'])
            return {'authors': ranked[:20], 'total': len(ranked)}

    @app.put(route + '/{source}')
    def update(project: Identifier, source: Identifier, form: TaskSettings):
        import time
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            now = time.time()
            if task['lease_until'] > now:
                raise HTTPException(409, '该任务正在处理，请完成后再修改')
            label = (form.collector_label or '') if 'collector_label' in form.model_fields_set else task['collector_label']
            lane = task['signal_lane']
            if 'signal_lane' in form.model_fields_set:
                lane = form.signal_lane or default_signal_lane(task['mode'])
            comment_limit = form.comment_limit if 'comment_limit' in form.model_fields_set else task['comment_limit']
            if (task['limit'],task['comment_limit'],task['minutes'],task['collector_label'],task['signal_lane']) != (form.limit,comment_limit,form.minutes,label,lane):
                due = task['due'] if task['minutes'] == form.minutes else now + form.minutes * 60
                conn.execute('''UPDATE collection_tasks SET "limit"=?, comment_limit=?, minutes=?, due=?, status='ready',
                    attempt_token=NULL, signature=NULL, receipt=NULL, last_error='', lease_until=0,
                    collector_label=?, signal_lane=?, current_partial=NULL, last_run_id=? WHERE project_id=? AND id=?''',
                    (form.limit, comment_limit, form.minutes, due, label, lane, public(task)['last_run_id'], project, source))
            return public(lookup(conn, project, source))

    @app.delete(route + '/{source}')
    def delete(project: Identifier, source: Identifier):
        with database() as conn:
            if not conn.execute('DELETE FROM collection_tasks WHERE project_id=? AND id=?', (project, source)).rowcount:
                raise HTTPException(404, '项目中找不到采集任务')
            return {'deleted': True}

    def save_checkpoint(project, source, token, origin, key, input_hash, item):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            current = lookup(conn, project, source)
            if current['attempt_token'] != token or current['status'] != 'reading':
                raise HTTPException(409, '采集请求已过期')
            conn.execute('INSERT OR REPLACE INTO collection_retry_checkpoint VALUES(?,?,?,?,?)',
                         (source, origin, key, input_hash, json.dumps(item, ensure_ascii=False)))

    def commit(project, source, token, items, expected, *, historical=False, retry_origins=None, input_hash=None):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            if task['attempt_token'] != token:
                raise HTTPException(409, '采集请求已过期')
            if not historical and len(items) > task['limit']:
                raise HTTPException(422, '返回条数超出任务上限')
            records = [normalized(task['platform'], item) for item in items]
            for record in records:
                limit_comments(record,record.get('comment_limit',20) if historical else task['comment_limit'])
            signature = digest(records)
            if task['status'] == 'completed' and task['signature'] == signature:
                return json.loads(task['receipt'])
            if task['status'] != expected:
                raise HTTPException(409, '采集任务状态已变更')
            by_work = {}
            for record in records:
                distinct = by_work.setdefault(record['external_id'], {})
                for comment in record.get('reader_comments', []):
                    if len(distinct) < record['comment_limit']:
                        distinct.setdefault((comment['reader'],comment['quote']), comment)
            for record in records:
                if by_work[record['external_id']]:
                    record['reader_comments'] = list(by_work[record['external_id']].values())
            materials, hashes = [], {}
            updated = skipped_quality = 0
            signal_count = 0
            observations = {}
            settings = project_settings(conn, project)
            for record in records:
                key = record['external_id']
                observed = observations.setdefault(key, {})
                for comment in record.get('reader_comments', []):
                    identity = (comment.get('reader') or '', comment['quote'])
                    if identity not in observed:
                        observed[identity] = conn.execute('''INSERT OR IGNORE INTO collection_comments
                            VALUES(?,?,?,?,?,?,?,date('now','localtime'))''',
                            (project, task['platform'], key, task['signal_lane'], *identity, record['url'])).rowcount
                if record.get('reader_comments'):
                    from reader_signals import ingest_comments
                    original = {'id': 1, 'title': record['title'], 'body': record['body'] or record['title'], 'raw': record}
                    if not clean or clean([original], settings)[0]['reason'] == '保留':
                        signal_count += ingest_comments(conn, project, task['signal_lane'], record)
                from collection_depth import LEVELS
                depth_rank = LEVELS[record['content_level']]
                from content_media import media_fingerprint
                fingerprint = digest({k: record[k] for k in ('title', 'body', 'author', 'content_level', 'segments',
                                                              'analysis_status', 'analysis_fingerprint', 'image_assets', 'frame_assets', 'processing_status')} | {'media': media_fingerprint(record)})
                if key in hashes:
                    if hashes[key] != fingerprint:
                        raise HTTPException(422, '同一作品在本批次中有多份不同内容')
                    continue
                hashes[key] = fingerprint
                identity = (project, task['platform'], key)
                quality = sum(bool(r.get('text')) for k in ('image_texts', 'image_observations', 'visual_frames') for r in record[k]) + (100 if record['analysis_status'] == 'ready' else 0)
                old = conn.execute('SELECT hash,depth_rank,quality FROM collection_posts WHERE project_id=? AND platform=? AND external_id=?', identity).fetchone()
                if old and old['hash'] == fingerprint:
                    continue
                if old and (old['depth_rank'] > depth_rank or (old['depth_rank'] == depth_rank and old['quality'] > quality)):
                    skipped_quality += 1
                    continue
                conn.execute('INSERT OR REPLACE INTO collection_posts(project_id,platform,external_id,hash,depth_rank,quality) VALUES(?,?,?,?,?,?)', (*identity, fingerprint, depth_rank, quality))
                updated += int(old is not None)
                materials.append({'id': len(materials) + 1, 'title': record['title'] or record['body'][:100],
                                  'body': record['body'] or record['title'], 'raw': record})
            name = f"{NAMES[task['platform']]} · {task['query']}"
            config = {'project_id': project, 'format': 'platform', 'filename': name,
                      'platform': task['platform'], 'collection_task_id': source, 'signal_lane': task['signal_lane']}
            run_id = None
            if materials:
                run = insert_run(conn, name, config, materials)
                cleaning_job = dispatch_collected_run(conn, run, 'cleaning')
                if not cleaning_job and clean and persist:
                    run['payload']['cleaned'] = clean(materials, run['payload']['config'])
                    run['stage'] = 2
                    persist(conn, run)
                    analysis_job = dispatch_collected_run(conn, run, 'analysis')
                    if not analysis_job:
                        import workflow_engine
                        analyzed = workflow_engine.analyze(
                            materials,
                            run['payload']['cleaned'],
                            {**run['payload']['config'], 'analysis_engine': 'evidence'},
                        )
                        run['payload'].update(analyzed)
                        insights = analyzed.get('insights', [])
                        themes = analyzed.get('themes', [])
                        by_id = {m['id']: m for m in materials}
                        base_cands = [
                            {
                                'key': f'item-{ins["id"]}',
                                'ids': [ins['id']],
                                'title': by_id[ins['id']]['title'],
                                'reason': ins.get('quote') or by_id[ins['id']]['title'],
                            }
                            for ins in insights
                            if ins.get('id') in by_id
                        ]
                        run['payload']['recommendations'] = workflow_engine.rank_candidates(
                            materials, insights, themes, run['payload']['config'], base_cands
                        )
                        run['stage'] = 3
                        persist(conn, run)
                run_id = run['id']
                from reader_signals import ingest_work_signal
                kept_ids = ({row['id'] for row in run['payload'].get('cleaned', []) if row.get('reason') == '保留'}
                            if 'cleaned' in run['payload'] else {m['id'] for m in materials})
                for mat in materials:
                    if mat['id'] in kept_ids:
                        ingest_work_signal(conn, project, task['signal_lane'], task['platform'],
                                           mat['raw'], run_id=run_id, material_id=mat['id'])
            added, duplicates = len(materials) - updated, len(records) - len(materials)
            depth_counts = {label: sum(r['content_level'] == label for r in records)
                            for label in ('title_only', 'summary', 'visible_text', 'detail_text', 'subtitle', 'transcript')}
            depth_message = f"详情 {depth_counts['detail_text']} · 字幕 {depth_counts['subtitle']} · 转写 {depth_counts['transcript']} · 仅列表 {depth_counts['title_only'] + depth_counts['summary'] + depth_counts['visible_text']}"
            processing_counts = {'complete': sum(r['processing_status'] == 'complete' for r in records),
                                 'partial': sum(r['processing_status'] != 'complete' for r in records)}
            result = {'browser': False, 'added': added, 'updated': updated, 'duplicates': duplicates,
                      'received': len(records), 'imported': len(materials), 'source_added': added,
                      'source_updated': updated, 'source_duplicates': duplicates - skipped_quality, 'skipped_quality': skipped_quality,
                      'batch_partial': sum(item['raw']['processing_status'] == 'partial' for item in materials),
                      'processing_counts': processing_counts, 'depth_counts': depth_counts,
                      'run_id': run_id, 'message': f'读取 {len(records)} · 新增 {added} · 更新 {updated} · 重复 {duplicates - skipped_quality} · 低质量跳过 {skipped_quality} · {depth_message} · 回传已解析 {processing_counts["complete"]} · 回传部分完成 {processing_counts["partial"]}'}
            from content_pipeline import media_report
            result['reader_signals_added'] = signal_count
            result['comment_feedback'] = [dict(external_id=record['external_id'],title=record['title'] or record['external_id'],
                **comment_feedback(record,task['platform'])) for record in {r['external_id']:r for r in records}.values()]
            for feedback in result['comment_feedback']:
                observed = observations[feedback['external_id']]
                feedback.update(observed=len(observed), new=sum(observed.values()), seen=len(observed)-sum(observed.values()))
            result['message'] += f' · 实收评论 {sum(row["count"] for row in result["comment_feedback"])} 条'
            if signal_count:
                result['message'] += f' · 新增读者原话 {signal_count} 条'
            coverage = {}
            for record in records:
                for part, available in media_report(record)['parts'].items():
                    counts = coverage.setdefault(part, {'available': 0, 'total': 0})
                    counts['total'] += 1
                    counts['available'] += int(available)
            result['coverage'] = coverage
            if input_hash:
                result['input_hash'] = input_hash
            conn.execute('DELETE FROM collection_retry_checkpoint WHERE task=?', (source,))
            if historical:
                pending = dict(retry_origins or {})
                for material in materials:
                    key = material['raw']['external_id']
                    if material['raw']['processing_status'] == 'complete':
                        pending.pop(key, None)
                    else:
                        pending[key] = run_id
                result['retry_origins'] = pending
            conn.execute('INSERT INTO batches(project_id,run_id,name,received,added,updated,duplicates) VALUES(?,?,?,?,?,?,?)',
                         (project, run_id, name, len(records), added, updated, duplicates))
            conn.execute("UPDATE collection_tasks SET status='completed',signature=?,receipt=?,current_partial=NULL,lease_until=0,last_error='',last_run_id=COALESCE(?,last_run_id) WHERE id=?",
                         (signature, json.dumps(result, ensure_ascii=False), run_id, source))
        if added or updated or signal_count:
            import notion_kb
            notion_kb.schedule_auto_sync_materials(database, project_settings, project)
        return result

    @app.post(route + '/{source}/results')
    def results(project: Identifier, source: Identifier, form: Results):
        # Claim this attempt before external work so duplicate callbacks cannot run models twice.
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            if task['attempt_token'] != form.attempt_token:
                raise HTTPException(409, '采集请求已过期')
            if task['collector_label'] and not form.collector_confirmed:
                raise HTTPException(422, '请先确认任务指定的采集账号标签')
            if task['signal_lane'] != 'own' and form.detected_viewer:
                protected_tokens = collector_guard.protected_tokens_for_platform(conn, project, task['platform'])
                matched = collector_guard.match_protected_viewer(form.detected_viewer, protected_tokens)
                if matched:
                    raise HTTPException(
                        422,
                        f'已拦截：当前浏览器登录账号「{matched}」是你的受保护发布主号！请切换到「采集专用隔离浏览器」登录采集小号后再采集。',
                    )
            records = [normalized(task['platform'], item) for item in form.items]
            input_hash = digest(records)
            if task['status'] == 'completed' and task['receipt']:
                receipt = json.loads(task['receipt'])
                if receipt.get('input_hash') != input_hash:
                    raise HTTPException(409, '本次任务已结束，无法核对相同提交，请重新发起采集')
                return receipt
            if task['status'] != 'browser':
                raise HTTPException(409, '采集任务状态已变更')
            if len(records) > task['limit']:
                raise HTTPException(422, '返回条数超出任务上限')
            for record in records:
                limit_comments(record,task['comment_limit'])
            by_key = {record['external_id']: digest(record) for record in records}
            if len(by_key) != len(records) and any(by_key[r['external_id']] != digest(r) for r in records):
                raise HTTPException(422, '同一作品在本批次中有多份不同内容')
            cached = {row['external_id']: json.loads(row['result']) for row in conn.execute(
                'SELECT * FROM collection_retry_checkpoint WHERE task=? AND origin=0', (source,))
                if by_key.get(row['external_id']) == row['input_hash']}
            owner = psutil.Process()
            conn.execute("UPDATE collection_tasks SET status='reading',lease_until=?,owner_pid=?,owner_started=?,resume_status='browser' WHERE id=?",
                         (time.time()+1800, owner.pid, owner.create_time(), source))
        try:
            def checkpoint(item):
                key = item['external_id']
                save_checkpoint(project, source, form.attempt_token, 0, key, by_key[key], item)
            pending = [record for record in records if record['external_id'] not in cached]
            processed = iter(process_content(task, pending, checkpoint=checkpoint))
            enriched = [cached[r['external_id']] if r['external_id'] in cached else next(processed) for r in records]
            return commit(project, source, form.attempt_token, [Item.model_validate(row) for row in enriched],
                          'reading', input_hash=input_hash)
        except Exception as exc:
            with database() as conn:
                conn.execute("UPDATE collection_tasks SET status='browser',lease_until=0,last_error='内容处理未完成，可再次提交' WHERE id=? AND attempt_token=? AND status='reading'", (source,form.attempt_token))
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(502, '内容处理未完成，可再次提交') from exc

    @app.post(route + '/{source}/reprocess')
    def reprocess(project: Identifier, source: Identifier):
        import time
        token = secrets.token_urlsafe(32)
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            if task['lease_until'] > time.time():
                raise HTTPException(409, '该任务正在处理，请稍后刷新')
            run_row = conn.execute('SELECT payload FROM runs WHERE id=? AND project_id=?',
                                   (task['last_run_id'], project)).fetchone()
            if not run_row:
                raise HTTPException(404, '暂无可继续解析的素材，请先采集')
            from content_pipeline import DEFERRED
            previous = json.loads(task['receipt'] or '{}')
            origins = previous.get('retry_origins')
            if origins is None:
                origins = {m['raw']['external_id']: task['last_run_id'] for m in json.loads(run_row['payload']).get('materials', [])
                           if m.get('raw') and m['raw'].get('processing_status') != 'complete'}
            rows = []
            for origin in dict.fromkeys(origins.values()):
                saved = conn.execute('SELECT payload FROM runs WHERE id=? AND project_id=?', (origin, project)).fetchone()
                for material in json.loads(saved['payload'])['materials'] if saved else []:
                    raw = material.get('raw') or {}
                    if origins.get(raw.get('external_id')) == origin and raw.get('processing_status') != 'complete':
                        rows.append(raw)
            if not rows:
                latest = [m['raw'] for m in json.loads(run_row['payload']).get('materials', []) if m.get('raw')]
                return {'added': 0, 'updated': 0, 'duplicates': len(latest), 'batch_partial': 0,
                        'run_id': task['last_run_id'], 'message': '上一批素材已完成，无需再次解析'}
            order = {key: index for index, key in enumerate(origins)}
            rows.sort(key=lambda raw: (DEFERRED not in raw.get('processing_missing', []), order[raw['external_id']]))
            inputs = {raw['external_id']: digest(raw) for raw in rows}
            cached = {row['external_id']: json.loads(row['result']) for row in conn.execute(
                'SELECT * FROM collection_retry_checkpoint WHERE task=?', (source,))
                if origins.get(row['external_id']) == row['origin'] and inputs.get(row['external_id']) == row['input_hash']}
            owner = psutil.Process()
            conn.execute("UPDATE collection_tasks SET status='reading',attempt_token=?,lease_until=?,owner_pid=?,owner_started=?,resume_status='failed' WHERE id=?",
                         (token, time.time() + 1800, owner.pid, owner.create_time(), source))
        try:
            def checkpoint(item):
                key = item['external_id']
                save_checkpoint(project, source, token, origins[key], key, inputs[key], item)
            pending = [raw for raw in rows if raw['external_id'] not in cached]
            processed = process_content(task, pending, checkpoint=checkpoint) if pending else []
            records = [*cached.values(), *processed]
            next_origins = {row['external_id']: origins[row['external_id']] for row in sorted(records,
                            key=lambda item: DEFERRED not in item.get('processing_missing', []))}
            return commit(project, source, token, [Item.model_validate(row) for row in records], 'reading', historical=True, retry_origins=next_origins)
        except Exception as exc:
            with database() as conn:
                conn.execute("UPDATE collection_tasks SET status='failed',lease_until=0,last_error='继续解析失败，原素材已保留' WHERE id=? AND attempt_token=?", (source, token))
            if isinstance(exc, HTTPException):
                raise
            raise HTTPException(502, '继续解析失败，原素材已保留') from exc

    def due_tasks(stop):
        import time
        with database() as conn:
            rows = conn.execute("SELECT project_id,id FROM collection_tasks WHERE minutes>0 AND due<=? AND lease_until<=? AND status!='browser' ORDER BY due LIMIT 3",
                                (time.time(), time.time())).fetchall()
        for task in rows:
            if stop.is_set():
                return
            try:
                execute(task['project_id'], task['id'], scheduled=True)
            except Exception:
                # The task preserves its failure state and next due time. Other tasks can continue.
                continue

    app.state.collect_due = due_tasks

    @app.post(route + '/{source}/run')
    def run(project: Identifier, source: Identifier):
        return execute(project, source)

    def execute(project, source, *, scheduled=False):
        token = secrets.token_urlsafe(32)
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            task = lookup(conn, project, source)
            now = time.time()
            if scheduled and (not task['minutes'] or task['due'] > now or task['status'] == 'browser'):
                return
            if task['lease_until'] > now:
                return {'in_progress': True, 'task': public(task), 'message': '该任务已在执行，刷新可查看进度和结果'}
            conn.execute("UPDATE collection_tasks SET status='browser',attempt_token=?,signature=NULL,last_error=?,lease_until=0,due=? WHERE project_id=? AND id=?",
                         (token, PLUGIN_PENDING, now + max(1, task['minutes']) * 60, project, source))
            return {'browser': True, 'task': public(lookup(conn, project, source)), 'message': PLUGIN_PENDING}
