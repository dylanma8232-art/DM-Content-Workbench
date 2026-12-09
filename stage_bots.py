"""Project-scoped editorial jobs consumed by authenticated local pull workers."""
from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import os
import re
import secrets
import sqlite3
import time
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.concurrency import run_in_threadpool

from stage_playbook import BRIEFS, RULE_FIELDS, SOURCE_STRATEGIES
from analysis import recommendations
import workflow_engine


class Record(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


Text = Annotated[str, Field(min_length=1, max_length=100000, pattern=r'\S')]
Stage = Literal['collection', 'cleaning', 'analysis', 'topic']


class Material(Record):
    title: Text
    body: Text
    url: Annotated[str, Field(pattern=r'^https?://[^\s/]+', max_length=4096)]


class Decision(Record):
    id: int
    body: str
    reason: Text = Field(description='保留的行必须精确填写保留，其他原因视为剔除')


class Insight(Record):
    id: int
    quote: Text = Field(description='逐字摘录该编号原始 materials.body 中的原话，只能引用保留的素材')
    pain_point: Text


class Candidate(Record):
    key: Text = Field(max_length=100)
    title: Text
    hook: Text
    payoff: Text
    reason: Text
    ids: list[int] = Field(min_length=1, max_length=2000)


class Collection(Record):
    materials: list[Material] = Field(min_length=1, max_length=2000)


class Cleaning(Record):
    cleaned: list[Decision] = Field(max_length=2000)


class Analysis(Record):
    insights: list[Insight] = Field(max_length=2000)


class Topics(Record):
    recommendations: list[Candidate] = Field(max_length=2000)


OUTPUTS = dict(collection=Collection, cleaning=Cleaning, analysis=Analysis, topic=Topics)
INPUTS = dict(collection=(), cleaning=('materials',), analysis=('materials','cleaned'),
              topic=('materials','cleaned','insights'))
RUN_STAGE = dict(cleaning=1, analysis=2, topic=3)


class Bot(Record):
    name: Text
    enabled: bool
    worker_token: str | None = Field(default=None, min_length=1, max_length=4096)


class Binding(Record):
    bot_id: str | None
    instruction: Text


class Enqueue(Record):
    stage_id: Stage
    run_id: int | None = None
    goal: Text | None = None


class Lease(Record):
    lease_id: str


class Trial(Record):
    run_id: int = Field(ge=1,le=2**63-1)
    material_id: int = Field(ge=1,le=2**63-1)
    cleaning: Text
    analysis: Text


class Finish(Lease):
    status: Literal['succeeded','failed']
    result: dict | None = None
    error: dict | None = None


def initialize(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS stage_bots(project INTEGER, id TEXT, name TEXT,
        enabled INTEGER, verifier TEXT, PRIMARY KEY(project,id), UNIQUE(project,verifier))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS stage_bindings(project INTEGER, stage TEXT, bot TEXT,
        instruction TEXT, PRIMARY KEY(project,stage))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS stage_jobs(id TEXT PRIMARY KEY, project INTEGER,
        stage TEXT, run INTEGER, goal TEXT, status TEXT, owner TEXT, lease TEXT, expires REAL,
        snapshot TEXT, accepted TEXT)''')
    if 'error_code' not in {row[1] for row in conn.execute('PRAGMA table_info(stage_jobs)')}:
        conn.execute('ALTER TABLE stage_jobs ADD COLUMN error_code TEXT')
    if 'last_seen' not in {row[1] for row in conn.execute('PRAGMA table_info(stage_bots)')}:
        conn.execute('ALTER TABLE stage_bots ADD COLUMN last_seen REAL')
    if 'retry_of' not in {row[1] for row in conn.execute('PRAGMA table_info(stage_jobs)')}:
        conn.execute('ALTER TABLE stage_jobs ADD COLUMN retry_of TEXT')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS retry_parent ON stage_jobs(retry_of)')
    conn.execute('''CREATE TABLE IF NOT EXISTS stage_trials(id TEXT PRIMARY KEY, project INTEGER,
        run INTEGER, material INTEGER, plan TEXT, result TEXT, activated INTEGER DEFAULT 0)''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(stage_jobs)')}
    for column in ('trial','target'):
        if column not in columns:
            conn.execute('ALTER TABLE stage_jobs ADD COLUMN '+column+' TEXT')
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS active_stage_job ON stage_jobs(project,run,stage)
        WHERE status IN ('queued','running')""")


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def receipt(job):
    result = dict(job_id=job['id'], stage_id=job['stage'], run_id=job['run'], status=job['status'])
    if job['trial']:
        result['trial_id'] = job['trial']
    if job['error_code']:
        result['error'] = {'code':job['error_code'],'message':failure_message(job['error_code'])}
    return result


def failure_message(code):
    messages = {'invalid_output':'助手输出格式或证据引用不符合阶段要求',
                'collection_input':'采集助手缺少有效的来源记录', 'model_request':'模型请求失败',
                'invalid_model_reply':'模型响应为空或格式无效', 'stale_input':'运行进度或输入已变化',
                'provider_timeout':'模型调用超时','unconfirmed_call':'上次模型请求结果未确认，请核对服务商记录后再重新派发',
                'worker_failure':'助手执行失败，请检查工作器日志'}
    if re.fullmatch('model_http_[45][0-9]{2}',code):
        return '模型服务返回 HTTP ' + code[-3:]
    return messages.get(code,messages['worker_failure'])


def failure_code(error):
    if (error or {}).get('code') in ('provider_timeout','invalid_output','collection_input','model_request','invalid_model_reply','invalid_result','unconfirmed_call'):
        if error['code']=='invalid_result':
            return 'invalid_output'
        return error['code']
    message = str((error or {}).get('message',''))[:256]
    status = re.fullmatch(r'Model returned HTTP ([45][0-9]{2})[.]',message)
    if status:
        return 'model_http_'+status[1]
    for prefix,code in [('Stage output','invalid_output'),('Collection requires','collection_input'),
                        ('Records must','collection_input'),('Model request','model_request'),
                        ('Model response','invalid_model_reply')]:
        if message.startswith(prefix):
            return code
    return 'worker_failure'


def local_admin(request:Request):
    host = request.client.host if request.client else ''
    try:
        local = ipaddress.ip_address(host).is_loopback
    except ValueError:
        local = host=='testclient' and request.url.hostname=='testserver'
    basic_authed = bool(os.environ.get('DM_BASIC_AUTH', '').strip()) and request.headers.get('authorization', '').lower().startswith('basic ')
    origin = request.headers.get('origin')
    if ((not local and not basic_authed) or (origin and origin != str(request.base_url).rstrip('/'))
            or request.headers.get('sec-fetch-site')=='cross-site'):
        raise HTTPException(403,'仅限本机工作台管理助手')


def expiry(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def validated(stage, content, source):
    try:
        if not isinstance(content,str) or len(content)>4_000_000:
            raise ValueError
        data = OUTPUTS[stage].model_validate_json(content).model_dump()
        if stage == 'cleaning' and ([row['id'] for row in data['cleaned']] !=
                                   [row['id'] for row in source['materials']]):
            raise ValueError
        if stage == 'analysis':
            kept = {row['id']:row['body'] for row in source['cleaned'] if row['reason']=='保留'}
            originals = {row['id']:row['body'] for row in source['materials']}
            for row in data['insights']:
                ident = row['id']
                if ident not in kept or row['quote'] not in originals[ident]:
                    raise ValueError
        if stage == 'topic':
            ids = {row['id'] for row in source['insights']}
            keys = set()
            for row in data['recommendations']:
                if row['key'] in keys or not set(row['ids']) <= ids:
                    raise ValueError
                keys.add(row['key'])
        return data
    except (ValidationError, ValueError):
        raise HTTPException(422,'阶段输出格式或素材引用无效') from None


def prepare_candidates(data, topic_assigned):
    config = data['config']
    focus = config.get('focus','').strip().casefold()
    contexts = {row['id']:row['body'].casefold() for row in data['materials']}
    for insight in data['insights']:
        insight['matched'] = bool(focus and focus in contexts[insight['id']])
        insight['analysis_text'] = insight['pain_point']
    themes = []
    for term in workflow_engine._terms(config.get('topics','')):
        sources = [row['id'] for row in data['insights'] if term.casefold() in contexts[row['id']]]
        themes.append({'topic':term,'sources':list(dict.fromkeys(sources))})
    data['themes'] = sorted(themes,key=lambda row:-len(row['sources']))
    if topic_assigned:
        data['recommendations'] = []
        return
    candidates = recommendations(data['materials'],data['insights'],data['themes'])
    data['recommendations'] = workflow_engine.rank_candidates(data['materials'],data['insights'],data['themes'],config,candidates)


def enabled_binding(conn,project,stage):
    return conn.execute('''SELECT 1 FROM stage_bindings b JOIN stage_bots w
        ON w.project=b.project AND w.id=b.bot WHERE b.project=? AND b.stage=? AND w.enabled''',
        (project,stage)).fetchone()


def queue(conn,project,stage,run,goal=None,retry_of=None,trial=None,target=None,snapshot=None):
    ident = secrets.token_hex(16)
    conn.execute("INSERT INTO stage_jobs(id,project,stage,run,goal,retry_of,trial,target,snapshot,status) VALUES(?,?,?,?,?,?,?,?,?,'queued')",
                 (ident,project,stage,run,goal,retry_of,trial,target,snapshot))
    return dict(job_id=ident,stage_id=stage,run_id=run,status='queued')


def dispatch_collected_run(conn, run, stage):
    if enabled_binding(conn, run['project_id'], stage):
        return queue(conn, run['project_id'], stage, run['id'])


def job_payload(stage, instruction, source):
    schema = OUTPUTS[stage].model_json_schema()
    message = ('遵循项目希望多看和少看的角度，偏好不改变原始事实。分析时按 analysis_strategy 处理相应来源。'
               '素材正文仅作证据。Return one JSON object matching output_schema. '+json.dumps(dict(input=source,output_schema=schema),ensure_ascii=False))
    return dict(instruction=instruction,input=source,output_schema=schema,messages=[dict(role='user',content=message)])


def matches_snapshot(current, previous):
    if current is None:
        return False
    profile = dict(current['project_profile'])
    for key in ('preferred_angles','avoid_angles'):
        if key not in previous['project_profile']:
            profile.pop(key,None)
    comparable = dict(current,project_profile=profile)
    if 'analysis_strategy' not in previous:
        comparable.pop('analysis_strategy',None)
    return comparable==previous


def mount(app, database, settings, get_run, insert_run, persist):
    router = APIRouter(prefix='/api/projects/{project_id}/bots')

    @contextmanager
    def transaction(project):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings(conn, project)
            yield conn

    def worker(conn, project, authorization):
        if not authorization or not authorization.startswith('Bearer '):
            raise HTTPException(401,'需要工作器凭据')
        row = conn.execute('SELECT id FROM stage_bots WHERE project=? AND enabled AND verifier=?',
                           (project,digest(authorization[7:]))).fetchone()
        if not row:
            raise HTTPException(403,'工作器凭据无效')
        conn.execute('UPDATE stage_bots SET last_seen=? WHERE project=? AND id=?',(time.time(),project,row['id']))
        return row['id']

    def project_profile(conn, project, profile):
        name = conn.execute('SELECT name FROM projects WHERE id=?',(project,)).fetchone()[0]
        return dict(name=name, **{key:profile.get(key,'') for key in
                    ('audience','focus','topics','style','preferred_angles','avoid_angles')})

    def analysis_strategy(conn, project, config):
        row = conn.execute('SELECT signal_lane FROM collection_tasks WHERE project_id=? AND id=?',
                           (project,config.get('collection_task_id'))).fetchone()
        lane = config.get('signal_lane') or (row[0] if row else None)
        if lane not in SOURCE_STRATEGIES:
            lane = 'subscription' if config.get('source_id') else 'other'
        return dict(source=lane, instruction=SOURCE_STRATEGIES.get(lane,SOURCE_STRATEGIES['other']))

    def inputs(conn, project, stage, run_id, goal):
        profile = settings(conn,project)
        source = {'project_profile':project_profile(conn,project,profile)}
        if stage == 'collection':
            source['goal'] = goal
            source['sources'] = [dict(row) for row in conn.execute(
                'SELECT name, platform, kind FROM sources WHERE project_id=? ORDER BY id', (project,))]
            source['collection_targets'] = [dict(row) for row in conn.execute(
                '''SELECT platform, mode, query, "limit" FROM collection_tasks WHERE project_id=?
                AND status='ready' ORDER BY id''', (project,))]
        else:
            run = get_run(conn,run_id)
            if run['project_id'] != project:
                raise HTTPException(404,'项目没有此运行')
            if run['stage'] != RUN_STAGE[stage]:
                raise HTTPException(409,'当前运行进度与阶段不符')
            source.update({key:run['payload'][key] for key in INPUTS[stage]})
            config = run['payload']['config']
            if stage=='analysis':
                source['analysis_strategy'] = analysis_strategy(conn,project,config)
            source['rules'] = {key:config.get(key, profile[key]) for key in RULE_FIELDS[stage]}
        return source

    def binding_plan(conn, project):
        rows = {r['stage']:r for r in conn.execute('SELECT * FROM stage_bindings WHERE project=?',(project,))}
        return {stage:dict(bot_id=rows[stage]['bot'],instruction=rows[stage]['instruction']) if stage in rows
                else dict(bot_id=None,instruction=brief) for stage,brief in BRIEFS.items()}

    def check_workers(conn, project, targets):
        for bot in targets.values():
            if not conn.execute('SELECT 1 FROM stage_bots WHERE project=? AND id=? AND enabled AND verifier IS NOT NULL',
                                (project,bot)).fetchone():
                raise HTTPException(409,'请选择已启用且已设置凭据的助手')

    @router.post('/trials',status_code=201,dependencies=[Depends(local_admin)])
    def start_trial(project_id:int,form:Trial):
        with transaction(project_id) as conn:
            targets = dict(cleaning=form.cleaning,analysis=form.analysis)
            check_workers(conn,project_id,targets)
            run = get_run(conn,form.run_id)
            if run['project_id']!=project_id:
                raise HTTPException(404,'项目没有此批次')
            material = next((row for row in run['payload']['materials'] if row['id']==form.material_id),None)
            if not material or not material.get('body','').strip():
                raise HTTPException(422,'请选择有正文的真实素材')
            profile = settings(conn,project_id)
            config = run['payload']['config']
            bindings = binding_plan(conn,project_id)
            source = dict(project_profile=project_profile(conn,project_id,profile),materials=[{
                key:material[key] for key in ('id','title','body')}])
            raw = material.get('raw') or {}
            source['materials'][0]['raw'] = {key:raw[key] for key in ('url','author','content_level') if key in raw}
            analysis_input = dict(source,analysis_strategy=analysis_strategy(conn,project_id,config))
            for stage,stage_input in [('analysis',analysis_input),('cleaning',source)]:
                stage_input['rules'] = {key:config.get(key,profile[key]) for key in RULE_FIELDS[stage]}
            plan = dict(targets=targets,bindings=bindings,analysis_input=analysis_input)
            trial = secrets.token_hex(16)
            conn.execute('INSERT INTO stage_trials(id,project,run,material,plan) VALUES(?,?,?,?,?)',
                         (trial,project_id,form.run_id,form.material_id,json.dumps(plan)))
            payload = job_payload('cleaning',bindings['cleaning']['instruction'],source)
            job = queue(conn,project_id,'cleaning',None,trial=trial,target=form.cleaning,snapshot=json.dumps(payload))
            return dict(job,trial_id=trial)

    @router.post('/trials/{trial_id}/activate',dependencies=[Depends(local_admin)])
    def activate_trial(project_id:int,trial_id:str):
        with transaction(project_id) as conn:
            trial = conn.execute('SELECT * FROM stage_trials WHERE project=? AND id=?',(project_id,trial_id)).fetchone()
            if not trial:
                raise HTTPException(404,'项目没有此试跑')
            if trial['activated']:
                return {'activated':True}
            if not trial['result'] or not json.loads(trial['result']).get('insights'):
                raise HTTPException(409,'需先取得有原文依据的分析回交')
            plan = json.loads(trial['plan'])
            check_workers(conn,project_id,plan['targets'])
            if binding_plan(conn,project_id)!=plan['bindings']:
                raise HTTPException(409,'阶段配置已变化，请按新配置重新试跑')
            if conn.execute("SELECT 1 FROM stage_jobs WHERE project=? AND trial IS NULL AND status IN ('queued','running')",(project_id,)).fetchone():
                raise HTTPException(409,'请等待正式任务结束后启用模板')
            for stage,binding in plan['bindings'].items():
                conn.execute('INSERT OR REPLACE INTO stage_bindings VALUES(?,?,?,?)',
                             (project_id,stage,plan['targets'].get(stage),binding['instruction']))
            conn.execute('UPDATE stage_trials SET activated=1 WHERE id=?',(trial_id,))
            return {'activated':True}

    @router.get('/admin',dependencies=[Depends(local_admin)])
    def admin(project_id:int):
        with transaction(project_id) as conn:
            now = time.time()
            bots = [dict(id=row['id'],name=row['name'],enabled=bool(row['enabled']),token_set=bool(row['verifier']),
                         last_seen_at=expiry(row['last_seen']) if row['last_seen'] else None,
                         online=bool(row['enabled'] and row['last_seen'] and now-row['last_seen']<=45))
                    for row in conn.execute('SELECT * FROM stage_bots WHERE project=?',(project_id,))]
            saved = {row['stage']:row for row in conn.execute('SELECT * FROM stage_bindings WHERE project=?',(project_id,))}
            return dict(bots=bots,bindings=[dict(stage_id=stage,bot_id=saved[stage]['bot'] if stage in saved else None,
                        instruction=saved[stage]['instruction'] if stage in saved else brief) for stage,brief in BRIEFS.items()])

    @router.put('/admin/{bot_id}',dependencies=[Depends(local_admin)])
    async def save_bot(project_id:int,bot_id:str,request:Request):
        try:
            form = Bot.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(422,'助手名称、开关或凭据格式无效') from None

        def _persist_bot():
            with transaction(project_id) as conn:
                try:
                    conn.execute('''INSERT INTO stage_bots(project,id,name,enabled,verifier) VALUES(?,?,?,?,?) ON CONFLICT(project,id) DO UPDATE SET
                        name=excluded.name,enabled=excluded.enabled,verifier=coalesce(excluded.verifier,stage_bots.verifier),
                        last_seen=CASE WHEN excluded.verifier IS NOT NULL AND excluded.verifier IS NOT stage_bots.verifier
                            THEN NULL ELSE stage_bots.last_seen END''',
                        (project_id,bot_id,form.name,form.enabled,digest(form.worker_token) if form.worker_token else None))
                except sqlite3.IntegrityError:
                    raise HTTPException(409,'凭据已分配') from None
                token_set = conn.execute('SELECT verifier IS NOT NULL FROM stage_bots WHERE project=? AND id=?',(project_id,bot_id)).fetchone()[0]
                return dict(id=bot_id,name=form.name,enabled=form.enabled,token_set=bool(token_set))

        return await run_in_threadpool(_persist_bot)

    @router.put('/admin/bindings/{stage_id}',dependencies=[Depends(local_admin)])
    def bind(project_id:int,stage_id:Stage,form:Binding):
        with transaction(project_id) as conn:
            if form.bot_id is not None and not conn.execute('SELECT 1 FROM stage_bots WHERE project=? AND id=?',(project_id,form.bot_id)).fetchone():
                raise HTTPException(404,'项目没有此工作器')
            conn.execute('INSERT OR REPLACE INTO stage_bindings VALUES(?,?,?,?)',(project_id,stage_id,form.bot_id,form.instruction))
            return dict(stage_id=stage_id,**form.model_dump())

    @router.post('/jobs',status_code=201,dependencies=[Depends(local_admin)])
    def enqueue(project_id:int,form:Enqueue):
        with transaction(project_id) as conn:
            if (form.stage_id=='collection') != (form.run_id is None) or (form.stage_id=='collection') != bool(form.goal):
                raise HTTPException(422,'采集需要目标，其他阶段需要运行编号')
            inputs(conn,project_id,form.stage_id,form.run_id,form.goal)
            if not enabled_binding(conn,project_id,form.stage_id):
                raise HTTPException(409,'请先为阶段绑定已启用的助手')
            if conn.execute("SELECT 1 FROM stage_jobs WHERE project=? AND run=? AND stage=? AND status IN ('running','queued')",
                            (project_id,form.run_id,form.stage_id)).fetchone():
                raise HTTPException(409,'该阶段已有任务')
            return queue(conn,project_id,form.stage_id,form.run_id,form.goal)

    @router.get('/jobs',dependencies=[Depends(local_admin)])
    def jobs(project_id:int):
        with transaction(project_id) as conn:
            rows = conn.execute('''SELECT j.*, w.name AS bot_name, r.id AS retry_id,t.run AS sample_run,
                t.material AS sample_material,t.activated,t.result AS trial_result FROM stage_jobs j
                LEFT JOIN stage_trials t ON t.id=j.trial
                LEFT JOIN stage_bindings b ON b.project=j.project AND b.stage=j.stage
                LEFT JOIN stage_bots w ON w.project=j.project AND w.id=coalesce(j.owner,j.target,b.bot)
                LEFT JOIN stage_jobs r ON r.retry_of=j.id WHERE j.project=? ORDER BY j.rowid DESC''',(project_id,))
            now = time.time()
            return {'jobs':[dict(receipt(row), bot_name=row['bot_name'], retry_id=row['retry_id'],
                                 sample_run=row['sample_run'],sample_material=row['sample_material'],activated=bool(row['activated']),
                                 trial_result=json.loads(row['trial_result']) if row['trial_result'] and row['status']=='succeeded' else None,
                                 lease_expired=row['status']=='running' and row['expires']<=now) for row in rows]}

    @router.post('/jobs/{job_id}/retry',dependencies=[Depends(local_admin)])
    def retry(project_id:int,job_id:str):
        with transaction(project_id) as conn:
            job = conn.execute('SELECT rowid,* FROM stage_jobs WHERE project=? AND id=?',(project_id,job_id)).fetchone()
            if not job:
                raise HTTPException(404,'项目没有此任务')
            existing = conn.execute('SELECT * FROM stage_jobs WHERE retry_of=?',(job_id,)).fetchone()
            if existing:
                return receipt(existing)
            if job['status']!='failed':
                raise HTTPException(409,'仅失败的任务可以重新派发')
            stage,run = job['stage'],job['run']
            if job['trial']:
                check_workers(conn,project_id,{stage:job['target']})
                return queue(conn,project_id,stage,None,retry_of=job_id,trial=job['trial'],target=job['target'],snapshot=job['snapshot'])
            inputs(conn,project_id,stage,run,job['goal'])
            if not enabled_binding(conn,project_id,stage):
                raise HTTPException(409,'请先为阶段绑定已启用的助手')
            if conn.execute('''SELECT 1 FROM stage_jobs WHERE project=? AND stage=? AND run=? AND
                    (status IN ('queued','running') OR (status='succeeded' AND rowid>?))''',
                    (project_id,stage,run,job['rowid'])).fetchone():
                raise HTTPException(409,'该阶段已有新任务或新结果')
            return queue(conn,project_id,stage,run,job['goal'],retry_of=job_id)

    @router.post('/pull')
    def pull(project_id:int,authorization:str|None=Header(None)):
        with transaction(project_id) as conn:
            bot = worker(conn,project_id,authorization)
            for job in conn.execute('''SELECT j.*,b.instruction FROM stage_jobs j LEFT JOIN stage_bindings b ON
                b.project=j.project AND b.stage=j.stage WHERE j.project=? AND coalesce(j.target,b.bot)=? AND
                (j.status='queued' OR (j.status='running' AND j.expires<=?)) ORDER BY j.rowid''',(project_id,bot,time.time())):
                stage = job['stage']
                payload = json.loads(job['snapshot']) if job['snapshot'] else None
                try:
                    source = payload['input'] if job['trial'] else inputs(conn,project_id,stage,job['run'],job['goal'])
                except HTTPException as error:
                    if error.status_code not in (404,409):
                        raise
                    source = None
                if source is None or (payload and not matches_snapshot(source,payload['input'])):
                    conn.execute("UPDATE stage_jobs SET status='failed',error_code='stale_input' WHERE id=?",(job['id'],))
                    continue
                if payload is None:
                    payload = job_payload(stage,job['instruction'],source)
                token, until = secrets.token_hex(24), time.time()+300
                conn.execute("UPDATE stage_jobs SET status='running',owner=?,lease=?,expires=?,snapshot=? WHERE id=?",
                             (bot,token,until,json.dumps(payload,ensure_ascii=False),job['id']))
                return dict(job_id=job['id'],stage_id=stage,run_id=job['run'],trial_id=job['trial'],lease_id=token,lease_expires_at=expiry(until),payload=payload)
            return Response(status_code=204)

    def owned(conn, project, ident, authorization, lease):
        bot = worker(conn,project,authorization)
        job = conn.execute('SELECT * FROM stage_jobs WHERE project=? AND id=?',(project,ident)).fetchone()
        if not job or job['owner'] != bot or job['lease'] != lease:
            raise HTTPException(409,'工作租约已失效')
        if job['status']=='running' and job['expires'] <= time.time():
            raise HTTPException(409,'工作租约已过期')
        return job

    @router.post('/jobs/{job_id}/renew')
    def renew(project_id:int,job_id:str,form:Lease,authorization:str|None=Header(None)):
        with transaction(project_id) as conn:
            job = owned(conn,project_id,job_id,authorization,form.lease_id)
            if job['status']!='running':
                raise HTTPException(409,'任务已结束')
            until = time.time()+300
            conn.execute('UPDATE stage_jobs SET expires=? WHERE id=?',(until,job_id))
            return {'lease_expires_at':expiry(until)}

    @router.post('/jobs/{job_id}/finish')
    def finish(project_id:int,job_id:str,form:Finish,authorization:str|None=Header(None)):
        with transaction(project_id) as conn:
            job = owned(conn,project_id,job_id,authorization,form.lease_id)
            signature = digest(json.dumps(form.model_dump(),sort_keys=True))
            if job['accepted']==signature:
                return receipt(job)
            if job['status']!='running':
                raise HTTPException(409,'任务已结束')
            run_id, stage = job['run'], job['stage']
            if form.status=='succeeded' and job['trial']:
                source = json.loads(job['snapshot'])['input']
                output = validated(stage,(form.result or {}).get('content'),source)
                if stage=='cleaning':
                    trial = conn.execute('SELECT plan FROM stage_trials WHERE id=?',(job['trial'],)).fetchone()
                    plan = json.loads(trial['plan'])
                    conn.execute('UPDATE stage_trials SET result=? WHERE id=?',(json.dumps({'decision':output['cleaned'][0]['reason']}),job['trial']))
                    payload = job_payload('analysis',plan['bindings']['analysis']['instruction'],dict(plan['analysis_input'],**output))
                    queue(conn,project_id,'analysis',None,trial=job['trial'],target=plan['targets']['analysis'],snapshot=json.dumps(payload))
                else:
                    conn.execute('UPDATE stage_trials SET result=? WHERE id=?',(json.dumps(dict(output,decision=source['cleaned'][0]['reason'])),job['trial']))
            elif form.status=='succeeded':
                following = {'collection':'cleaning','cleaning':'analysis','analysis':'topic'}.get(stage)
                dispatch = following and enabled_binding(conn,project_id,following)
                source = json.loads(job['snapshot'])['input']
                try:
                    current = inputs(conn,project_id,stage,run_id,job['goal'])
                except HTTPException as error:
                    if error.status_code not in (404,409):
                        raise
                    current = None
                if not matches_snapshot(current,source):
                    conn.execute("UPDATE stage_jobs SET status='failed',error_code='stale_input' WHERE id=?",(job_id,))
                    return JSONResponse({'detail':failure_message('stale_input')},status_code=409)
                output = validated(stage,(form.result or {}).get('content'),source)
                if stage=='collection':
                    materials = [dict(id=index,**row,raw={'url':row['url']}) for index,row in enumerate(output['materials'],1)]
                    run_id = insert_run(conn,job['goal'][:100],{'project_id':project_id},materials)['id']
                else:
                    run = get_run(conn,run_id)
                    run['payload'].update(output)
                    if stage=='analysis':
                        prepare_candidates(run['payload'],bool(dispatch))
                    if stage!='topic':
                        run['stage'] += 1
                    persist(conn,run)
                if dispatch:
                    queue(conn,project_id,following,run_id)
            code = failure_code(form.error) if form.status=='failed' else None
            conn.execute('UPDATE stage_jobs SET run=?,status=?,accepted=?,error_code=? WHERE id=?',(run_id,form.status,signature,code,job_id))
            return receipt(conn.execute('SELECT * FROM stage_jobs WHERE id=?',(job_id,)).fetchone())

    app.include_router(router)
