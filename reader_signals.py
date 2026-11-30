import json
import re
import unicodedata
from uuid import uuid4
import workflow_engine
from datetime import date, datetime, timedelta
from random import SystemRandom
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


Lane = Literal['peer', 'scene', 'trend', 'own']
ProjectId = Annotated[int, Field(ge=1, le=2**63 - 1)]
WINDOW_DAYS = 7
PROBLEM = re.compile(
    r'怎么|如何|为什么|为何|哪里|哪个|什么|请问|能否|是否|能不能|有没有|吗$|'
    r'不会|不懂|不明白|不知道|不知该|不清楚|不行|不了|不到|无法|太难|困难|困扰|卡在|卡住|闪退|报错|失败|求助|求教|搞不定|'
    r"\b(?:how|why|where|when|which|what)\s+(?:do|does|is|are|can|should|to|would|did)\b|"
    r"\b(?:stuck|unable|cannot|struggl\w*|fail\w*)\b|"
    r"\b(?:can|could|should|do)\s+(?:i|we|you)\b|\b(?:can['’]t|doesn['’]t work)\b", re.I)
PRAISE = re.compile(r'(?:谢谢|感谢分享|太棒了|好棒|真好|很好|不错|赞|学到了|支持|great|thanks|thank you|nice|awesome)[\s!！。.?？👍]*', re.I)


class Problem(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    problem: str = Field(min_length=1, max_length=2000)


class Signal(Problem):
    lane: Lane
    quote: str = Field(min_length=1, max_length=2000)
    problem: str = Field(default='', max_length=2000)
    source_url: str = Field(default='', max_length=4096)
    reader: str = Field(default='', max_length=200)
    author: str = Field(default='', max_length=200)
    source_label: str = Field(default='', max_length=1000)

    @field_validator('source_url')
    @classmethod
    def web_address(cls, value):
        if value:
            parsed = urlsplit(value)
            if parsed.scheme not in ('http', 'https') or not parsed.hostname:
                raise ValueError('来源链接须为 HTTP 或 HTTPS 地址')
        return value


class Decision(Problem):
    action: Literal['skip', 'later', 'await_evidence', 'restore']


class BlindChoice(BaseModel):
    choice: str | None = Field(max_length=2000)


class RuleConfirmation(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)
    target_id: ProjectId
    reviewed_at: str = Field(min_length=1, max_length=80)
    keyword: str = Field(min_length=1, max_length=120)
    direction: Literal['promote', 'demote']


def key(value):
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split()).rstrip('?!。. ')


def named(value):
    name = key(value) if isinstance(value, str) else ''
    return '' if name in {'匿名', '匿名用户', '未知', '佚名', '未署名', 'anonymous', 'unknown', 'n/a', '-'} else name


def evidence_key(item):
    source = named(item['source_label']) if item['lane'] != 'material' else ''
    try:
        link = urlsplit(item['source_url'])
        if link.scheme in ('http', 'https') and link.hostname:
            query = [(name, value) for name, value in parse_qsl(link.query, keep_blank_values=True)
                     if not name.lower().startswith('utm_')]
            source = urlunsplit((link.scheme, link.netloc.lower(), link.path or '/', urlencode(query), ''))
    except ValueError:
        pass
    return (source, named(item.get('author')), named(item['reader']), key(item['quote']))


def inferred_problem(quote):
    for sentence in re.findall(r'[^。！？!?]+[！？!?]?', quote):
        sentence = sentence.strip()
        if not sentence or PRAISE.fullmatch(sentence):
            continue
        if PROBLEM.search(sentence) or (sentence.endswith(('?', '？')) and len(key(sentence)) >= 2):
            return re.sub(r'^请问[，,\s]*', '', sentence) or sentence
    return ''


def initialize(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_blind_trials (
        id TEXT PRIMARY KEY, project INTEGER NOT NULL, started TEXT NOT NULL, pool TEXT NOT NULL,
        shortlist_size INTEGER NOT NULL, choice TEXT, seconds INTEGER)''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_signals (
        id INTEGER PRIMARY KEY, project INTEGER NOT NULL, identity TEXT NOT NULL,
        lane TEXT NOT NULL, quote TEXT NOT NULL, problem TEXT NOT NULL, source_url TEXT NOT NULL,
        reader TEXT NOT NULL, source_label TEXT NOT NULL, created TEXT NOT NULL, UNIQUE(project, identity))''')
    columns = {row[1] for row in conn.execute('PRAGMA table_info(reader_signals)')}
    if 'author' not in columns:
        conn.execute("ALTER TABLE reader_signals ADD COLUMN author TEXT NOT NULL DEFAULT ''")
    if 'created' not in columns:
        conn.execute("ALTER TABLE reader_signals ADD COLUMN created TEXT NOT NULL DEFAULT ''")
        conn.execute('UPDATE reader_signals SET created=?', (datetime.now().isoformat(),))
    conn.execute('CREATE INDEX IF NOT EXISTS reader_signals_recent ON reader_signals(project, created, id)')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_signal_locks (
        project INTEGER NOT NULL, day TEXT NOT NULL, problem_key TEXT NOT NULL, snapshot TEXT NOT NULL,
        PRIMARY KEY(project, day, problem_key))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_signal_decisions (
        project INTEGER NOT NULL, problem_key TEXT NOT NULL, action TEXT NOT NULL,
        day TEXT NOT NULL, baseline TEXT NOT NULL, PRIMARY KEY(project, problem_key))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_review_rules (
        project INTEGER NOT NULL, version INTEGER NOT NULL, target_id INTEGER NOT NULL,
        reviewed_at TEXT NOT NULL, keyword TEXT NOT NULL, direction TEXT NOT NULL,
        review TEXT NOT NULL, confirmed TEXT NOT NULL, PRIMARY KEY(project,version),
        UNIQUE(project,target_id,reviewed_at))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_batch_versions (
        run INTEGER PRIMARY KEY, project INTEGER NOT NULL, version INTEGER NOT NULL)''')
    conn.execute('''CREATE TRIGGER IF NOT EXISTS reader_bind_batch AFTER INSERT ON runs BEGIN
        DELETE FROM reader_batch_versions WHERE run=NEW.id;
        INSERT INTO reader_batch_versions SELECT NEW.id, NEW.project_id, max(version)
          FROM reader_review_rules WHERE project=NEW.project_id HAVING count(*)>0;
        END''')
    conn.execute('''CREATE TABLE IF NOT EXISTS reader_decision_history (
        project INTEGER NOT NULL, day TEXT NOT NULL, action TEXT NOT NULL, snapshot TEXT NOT NULL)''')


def save(conn, project, signal, problem):
    identity = json.dumps([key(signal.quote), key(signal.reader), signal.source_url or key(signal.source_label)])
    result = conn.execute('''INSERT INTO reader_signals
        (project,identity,lane,quote,problem,source_url,reader,source_label,created,author) VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(project,identity) DO NOTHING''', (project, identity, signal.lane, signal.quote,
        problem, signal.source_url, signal.reader, signal.source_label, datetime.now().isoformat(), signal.author))
    return result.rowcount


def ingest_comments(conn, project, lane, record):
    comments = record.get('reader_comments')
    if not isinstance(comments, list):
        return 0
    if not conn.execute('SELECT 1 FROM projects WHERE id=?', (project,)).fetchone():
        raise ValueError('项目不存在')
    added = 0
    for comment in comments:
        if not isinstance(comment, dict):
            continue
        try:
            signal = Signal(lane=lane, quote=comment.get('quote'), reader=comment.get('reader') or '',
                            source_url=record.get('url') or record.get('link') or '', source_label=record.get('title') or '',
                            author=record.get('author') if isinstance(record.get('author'), str) else '')
        except ValidationError:
            continue
        problem = inferred_problem(signal.quote)
        if problem:
            added += save(conn, project, signal, problem)
    return added


def editorial_brief(title, evidence):
    anchor = next((row for row in evidence if row.get('lane') == 'own' and row.get('quote')), None)
    anchor = anchor or next((row for row in evidence if row.get('quote')), {})
    quote = ' '.join((anchor.get('quote') or title).split())
    snippet = quote[:80] + ('…' if len(quote) > 80 else '')
    subject = title.rstrip('。！？?!')[:90]
    comparison = r'区别|对比|比较|哪个更?好|怎么选|如何选|怎样选|值得|二选一|选哪个|\bvs\b|\bversus\b|which (?:one|is better)'
    if re.search(comparison, title + ' ' + quote, re.I):
        hook = f'面对「{subject}」，什么情况下该选哪一种？'
        payoff = '用同一个场景比较候选做法的成本和限制，结尾给读者一条可执行的选择标准。'
    elif re.search(r'怎么|如何|怎样|步骤|教程|批量|how to', title + quote, re.I):
        hook = snippet if inferred_problem(snippet) else f'{subject}，第一步从哪里下手？'
        payoff = f'用一个完整示例演示「{subject}」，把最容易卡住的一步单独展开，最后给出检查结果的方法。'
    elif inferred_problem(quote):
        hook = snippet
        payoff = f'围绕「{subject}」走一遍排查过程，给读者一个能自己验证的判断方法。'
    else:
        hook = f'「{snippet}」——这对实际使用有什么影响？'
        payoff = f'拿一个具体场景说明「{subject}」影响谁、改变了什么，再列出仍需核实的条件。'
    return {'hook': hook, 'payoff': payoff}


def publication_feedback(conn, project):
    return [dict(row) for row in conn.execute('''SELECT t.id AS target_id,p.title,p.run_id,t.platform,t.account,
        r.decision,r.note,r.reviewed_at FROM publication_reviews r JOIN publishing_targets t ON t.id=r.target_id
        JOIN publishing_posts p ON p.id=t.post_id WHERE p.project_id=? AND r.decision IS NOT NULL
        ORDER BY r.reviewed_at DESC,t.id''', (project,))]


def distinct_additions(evidence, previous):
    seen = set(previous)
    additions = []
    for item in evidence:
        identity = evidence_key(item)
        if identity not in seen:
            additions.append(item)
            seen.add(identity)
    return additions


def board(conn, project, day, settings):
    today = date.fromisoformat(day)
    start = (today - timedelta(days=WINDOW_DAYS - 1)).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    signals = [dict(row) for row in conn.execute('''SELECT id,lane,quote,problem,source_url,reader,source_label,created,author
        FROM reader_signals WHERE project=? AND created>=? AND created<? ORDER BY created DESC,id DESC''',
        (project, start, end))]
    locked, history = [], []
    used_problems, used_signals = set(), set()
    past_evidence = {}
    last_lock = {}
    for row in conn.execute('''SELECT day,problem_key,snapshot FROM reader_signal_locks
            WHERE project=? AND day<=? ORDER BY day DESC,rowid''', (project, day)):
        snapshot = json.loads(row['snapshot'])
        last_lock.setdefault(row['problem_key'], (row['day'], snapshot))
        if 'hook' not in snapshot:
            snapshot.update(editorial_brief(snapshot['problem'], snapshot['evidence']))
        past_evidence.setdefault(row['problem_key'], set()).update(evidence_key(item) for item in snapshot['evidence'])
        if row['day'] >= start:
            used_problems.add(row['problem_key'])
            used_signals.update(item['id'] for item in snapshot['evidence'])
        if row['day'] == day:
            locked.append(snapshot)
        else:
            history.append({**snapshot, 'day': row['day']})
    groups = {}
    batch_topics = {}
    rules = [dict(row) for row in conn.execute('SELECT * FROM reader_review_rules WHERE project=? ORDER BY version', (project,))]
    for rule in rules:
        rule['review'] = json.loads(rule['review'])
    active = {}
    rules_by_version = {0: ()}
    for rule in rules:
        active[rule['target_id']] = rule
        rules_by_version[rule['version']] = tuple(active.values())
    for signal in signals:
        problem_key = key(signal['problem'])
        if problem_key and problem_key not in used_problems and signal['id'] not in used_signals:
            groups.setdefault(problem_key, []).append(signal)
    for run in conn.execute('''SELECT id,name,created,coalesce(v.version,0) AS version,json_extract(payload,'$.recommendations') AS topics,
            json_extract(payload,'$.insights') AS insights,json_extract(payload,'$.materials') AS materials,
            json_extract(payload,'$.config') AS config,json_extract(payload,'$.topic.title') AS selected FROM runs LEFT JOIN reader_batch_versions v
            ON v.run=runs.id AND v.project=runs.project_id WHERE project_id=? AND stage>=3
            ORDER BY id DESC''', (project,)):
        materials = {row['id']: row for row in json.loads(run['materials'] or '[]')}
        insights = {row['id']: row for row in json.loads(run['insights'] or '[]')}
        topics = json.loads(run['topics']) if run['topics'] else [
            {'title': materials[ident]['title'], 'ids': [ident]} for ident in insights if ident in materials]
        for topic in topics:
            title = topic.get('title', '')
            ident = key(title)
            if not ident or ident in used_problems or ident == key(run['selected'] or ''):
                continue
            group = groups.setdefault(ident, [])
            seen = {item['id'] for item in group}
            for material_id in topic.get('ids', []):
                material = materials.get(material_id, {})
                origin = material.get('provenance') or {}
                source_id = f"material:{origin.get('run_id', run['id'])}:{origin.get('material_id', material_id)}"
                if not material or source_id in seen or source_id in used_signals:
                    continue
                batch_topics.setdefault(ident, (topic, run['version'], run['id'], json.loads(run['config'] or 'null')))
                seen.add(source_id)
                raw = material.get('raw') or {}
                group.append(dict(id=source_id, problem=title, quote=insights.get(material_id, {}).get('quote') or material.get('title', title),
                                  title_only=not bool(insights.get(material_id, {}).get('quote')),
                                  lane='material', reader='', author=material.get('author') or raw.get('author') or '',
                                  source_url=str(material.get('url') or material.get('link') or raw.get('url') or raw.get('link') or ''),
                                  source_label=run['name'], created=run['created']))
    terms = [key(term) for term in re.split(r'[,，、;；\s]+', settings['focus']) if key(term)]
    ranked = []
    deferred = []
    decisions = {row['problem_key']: row for row in conn.execute(
        'SELECT * FROM reader_signal_decisions WHERE project=?', (project,))}
    for problem_key, evidence in groups.items():
        if not evidence:
            continue
        identities = {evidence_key(item) for item in evidence}
        sources = {source for source, _, _, _ in identities} - {''}
        authors = {author for _, author, _, _ in identities} - {''}
        readers = {reader for _, _, reader, _ in identities} - {''}
        own = any(item['lane'] == 'own' for item in evidence)
        focused = any(term in problem_key for term in terms)
        reason = f'{len(identities)} 条不同依据，{len(sources)} 个可辨来源，{len(readers)} 位可辨读者，{len(authors)} 位可辨素材作者'
        if own:
            reason += '，含本号反馈'
        if focused:
            reason += '，符合项目关注点'
        score = (focused, own, len(sources), len(authors), len(readers), len(identities), max(item['created'] for item in evidence), problem_key)
        title = evidence[0]['problem']
        entry = dict(problem=title, reason=reason, evidence=evidence, source_count=len(sources), author_count=len(authors),
                     reader_count=len(readers), **editorial_brief(title, evidence))
        topic, version, run_id, config = batch_topics.get(problem_key, ({}, 0, None, None))
        preferred, avoided = workflow_engine.angle_matches(title, config if config is not None else settings)
        angle_score = int(bool(preferred)) - int(bool(avoided))
        entry.update(preferred_angles=preferred, avoided_angles=avoided,
                     angle_source='批次快照' if config is not None else '项目设置')
        gaps = []
        if any(item.get('title_only') for item in evidence):
            gaps.append('部分材料仅有标题，需补正文原句')
        if not any(item['lane'] != 'material' for item in evidence):
            gaps.append('缺读者原话，尚待确认谁遇到了这个问题')
        if len(sources) < 2:
            gaps.append('可辨来源不足两个，建议交叉核实')
        if not any(item['source_url'] for item in evidence):
            gaps.append('缺可打开的原文链接')
        entry['gaps'] = gaps
        if run_id:
            entry.update(run_id=run_id, rule_version=version, candidate_key=topic.get('key'))
        matches = [rule for rule in rules_by_version[version] if key(rule['keyword']) in problem_key]
        adjustment = sum(1 if rule['direction'] == 'promote' else -1 for rule in matches)
        entry['rank_reason'] = (f'复盘规则净调整 {adjustment:+d}，角度倾向 {angle_score:+d}，'
                                f'项目关注点{"命中" if focused else "未命中"}，'
                                f'{"有" if own else "无"}本号反馈。随后按来源、作者、读者、不同依据数及最近收录时间比较，同分按题名排序。')
        if matches:
            entry['matched_rules'] = [dict(version=rule['version'], keyword=rule['keyword'], direction=rule['direction']) for rule in matches]
        if problem_key in past_evidence:
            additions = distinct_additions(evidence, past_evidence[problem_key])
            if not additions:
                continue
            entry.update(return_reason='历史锁题后新增依据', new_evidence=additions)
            lock_day, prior = last_lock[problem_key]
            entry.update(previous_lock_day=lock_day, previous_evidence=prior['evidence'])
            entry['previous_works'] = [dict(row) for row in conn.execute('''SELECT p.title,t.platform,t.account,t.url
                FROM publishing_posts p JOIN publishing_targets t ON t.post_id=p.id
                JOIN runs r ON r.id=p.run_id AND r.project_id=p.project_id
                WHERE p.project_id=? AND p.run_id=? AND json_extract(r.payload,'$.topic.title')=?
                AND t.status='published' ORDER BY t.id''', (project,prior.get('run_id'),prior['problem']))]
        for field in ('hook', 'payoff', 'reason'):
            value = topic.get(field)
            if isinstance(value, str) and value.strip():
                entry[field] = value
        if entry['reason'] != reason:
            entry['evidence_summary'] = reason
        decision = decisions.get(problem_key)
        if decision:
            action = decision['action']
            if (action == 'skip' or (action == 'later' and decision['day'] == day) or
                    (action == 'await_evidence' and identities.issubset(map(tuple, json.loads(decision['baseline']))))):
                deferred.append(dict(entry, action=action))
                continue
            if action == 'await_evidence':
                additions = distinct_additions(evidence, map(tuple, json.loads(decision['baseline'])))
                entry.update(return_reason='等待期间新增依据', new_evidence=additions)
            elif action == 'later' and 'return_reason' not in entry:
                entry['return_reason'] = '已到约定的次日'
        ranked.append(((adjustment, angle_score, *score), entry))
    candidates = [entry for _, entry in sorted(ranked, reverse=True)]
    result = dict(signals=signals, shortlist=candidates[:settings['daily_topic_limit']], candidates=candidates, locked=locked, history=history)
    trials = [dict(row) for row in conn.execute('''SELECT started,choice,seconds,json_array_length(pool) AS size,
        shortlist_size,(SELECT key+1 FROM json_each(pool) WHERE value=choice) AS rank FROM reader_blind_trials
        WHERE project=? AND seconds IS NOT NULL ORDER BY started DESC LIMIT 20''', (project,))]
    if trials:
        result['blind_trials'] = trials
    if deferred:
        result['deferred'] = deferred
    if rules:
        result['rules'] = rules
        result['batches'] = [dict(row) for row in conn.execute('''SELECT r.id,r.name,coalesce(v.version,0) AS version
            FROM runs r LEFT JOIN reader_batch_versions v ON v.run=r.id AND v.project=r.project_id
            WHERE r.project_id=? ORDER BY r.id DESC''', (project,))]
    confirmed = {(rule['target_id'], rule['reviewed_at']) for rule in rules}
    pending = [review for review in publication_feedback(conn, project) if (review['target_id'], review['reviewed_at']) not in confirmed]
    if pending:
        result['pending_reviews'] = pending
    decisions_log = [dict(day=row['day'], action=row['action'], topic=json.loads(row['snapshot'])) for row in conn.execute(
        'SELECT day,action,snapshot FROM reader_decision_history WHERE project=? ORDER BY rowid DESC', (project,))]
    if decisions_log:
        result['decision_history'] = decisions_log
    return result


def mount(app, database, project_settings):
    path = '/api/projects/{project}/signals'

    @app.get(path)
    def get_signals(project: ProjectId):
        with database() as conn:
            conn.execute('BEGIN')
            settings = project_settings(conn, project)
            return board(conn, project, datetime.now().date().isoformat(), settings)

    @app.post(path + '/blind')
    def start_blind(project: ProjectId):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            now = datetime.now()
            data = board(conn, project, now.date().isoformat(), project_settings(conn, project))
            pool = data['candidates']
            if not pool:
                raise HTTPException(409, '没有可供盲选的候选')
            trial = uuid4().hex
            conn.execute('INSERT INTO reader_blind_trials(id,project,started,pool,shortlist_size) VALUES(?,?,?,?,?)',
                         (trial, project, now.isoformat(), json.dumps([item['problem'] for item in pool]), len(data['shortlist'])))
            cards = [{field: item[field] for field in ('problem', 'hook', 'payoff', 'evidence', 'gaps')} for item in pool]
            SystemRandom().shuffle(cards)
            return {'id': trial, 'cards': cards}

    @app.post(path + '/blind/{trial}')
    def finish_blind(project: ProjectId, trial: str, request: BlindChoice):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('SELECT * FROM reader_blind_trials WHERE id=? AND project=?', (trial, project)).fetchone()
            if not row:
                raise HTTPException(404, '找不到本次盲选')
            pool = json.loads(row['pool'])
            if request.choice is not None and request.choice not in pool:
                raise HTTPException(422, '所选题目不在本轮候选中')
            seconds = row['seconds']
            if seconds is None:
                seconds = max(0, int((datetime.now() - datetime.fromisoformat(row['started'])).total_seconds()))
                conn.execute('UPDATE reader_blind_trials SET choice=?,seconds=? WHERE id=?', (request.choice, seconds, trial))
            elif request.choice != row['choice']:
                raise HTTPException(409, '本轮已记录其他选择')
            return dict(seconds=seconds, rank=pool.index(request.choice)+1 if request.choice else None)

    @app.post(path)
    def add_signal(project: ProjectId, signal: Signal):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            save(conn, project, signal, signal.problem or inferred_problem(signal.quote))
            return board(conn, project, datetime.now().date().isoformat(), settings)

    @app.patch(path + '/{id}')
    def regroup_signal(project: ProjectId, id: ProjectId, request: Problem):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            updated = conn.execute('UPDATE reader_signals SET problem=? WHERE project=? AND id=?',
                                   (request.problem, project, id))
            if not updated.rowcount:
                raise HTTPException(404, '找不到这个项目的读者信号')
            return board(conn, project, datetime.now().date().isoformat(), settings)

    @app.post(path + '/lock')
    def lock_signal(project: ProjectId, request: Problem):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            day = datetime.now().date().isoformat()
            result = board(conn, project, day, settings)
            wanted = key(request.problem)
            if any(key(entry['problem']) == wanted for entry in result['locked']):
                return result
            for entry in result['candidates']:
                if key(entry['problem']) == wanted:
                    conn.execute('INSERT INTO reader_signal_locks VALUES(?,?,?,?)',
                                 (project, day, wanted, json.dumps(entry, ensure_ascii=False)))
                    conn.execute('DELETE FROM reader_signal_decisions WHERE project=? AND problem_key=?', (project, wanted))
                    return board(conn, project, day, settings)
            raise HTTPException(404, '找不到这个项目的候选问题')

    @app.post(path + '/decision')
    def decide(project: ProjectId, request: Decision):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            day = datetime.now().date().isoformat()
            result = board(conn, project, day, settings)
            wanted = key(request.problem)
            entries = result['candidates'] + result.get('deferred', [])
            entry = next((item for item in entries if key(item['problem']) == wanted), None)
            if not entry:
                raise HTTPException(404, '找不到这个项目的候选问题')
            if entry.get('action') == request.action:
                return result
            if request.action == 'restore':
                removed = conn.execute('DELETE FROM reader_signal_decisions WHERE project=? AND problem_key=?', (project, wanted))
                if not removed.rowcount:
                    return result
            else:
                baseline = sorted({evidence_key(item) for item in entry['evidence']}) if request.action == 'await_evidence' else []
                conn.execute('INSERT OR REPLACE INTO reader_signal_decisions VALUES(?,?,?,?,?)',
                             (project, wanted, request.action, day, json.dumps(baseline)))
            conn.execute('INSERT INTO reader_decision_history VALUES(?,?,?,?)',
                         (project, day, request.action, json.dumps(entry, ensure_ascii=False)))
            return board(conn, project, day, settings)

    @app.post(path + '/rules/confirm')
    def confirm_rule(project: ProjectId, request: RuleConfirmation):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            day = datetime.now().date().isoformat()
            if not key(request.keyword):
                raise HTTPException(422, '请输入可匹配的选题关键词')
            existing = conn.execute('SELECT * FROM reader_review_rules WHERE project=? AND target_id=? AND reviewed_at=?',
                                    (project, request.target_id, request.reviewed_at)).fetchone()
            if existing:
                if (existing['keyword'], existing['direction']) != (request.keyword, request.direction):
                    raise HTTPException(409, '这条复盘已确认其他规则，请刷新看板')
            else:
                review = next((item for item in publication_feedback(conn, project) if item['target_id'] == request.target_id), None)
                if not review:
                    raise HTTPException(404, '找不到这个项目的作品复盘')
                if review['reviewed_at'] != request.reviewed_at:
                    raise HTTPException(409, '复盘已更新，请刷新后确认')
                version = conn.execute('SELECT coalesce(max(version),0)+1 FROM reader_review_rules WHERE project=?', (project,)).fetchone()[0]
                conn.execute('INSERT INTO reader_review_rules VALUES(?,?,?,?,?,?,?,?)', (project, version, request.target_id,
                             request.reviewed_at, request.keyword, request.direction, json.dumps(review, ensure_ascii=False), datetime.now().isoformat()))
            return board(conn, project, day, settings)
