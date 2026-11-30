"""Project-scoped comparisons of observed peer works and comments."""
import json
import hashlib
import re
from collections import defaultdict
from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import HTTPException, Query
from pydantic import BaseModel, Field

from collection_tasks import HOSTS, NAMES, POST, Identifier, checked_path
from reader_signals import inferred_problem, named


WORKS = """ FROM runs r JOIN collection_tasks t
    ON t.project_id=r.project_id AND t.id=json_extract(r.payload,'$.config.collection_task_id'),
    json_each(r.payload,'$.materials') m
    WHERE r.project_id=? AND coalesce(r.payload ->> '$.config.signal_lane',t.signal_lane)='peer' AND r.payload ->> '$.parent' IS NULL
    AND r.payload ->> '$.config.format'='platform' """
IDENTITY = """t.platform,t.mode,t.query,m.value ->> '$.raw.author' AS author,
    m.value ->> '$.raw.url' AS url,m.value ->> '$.raw.external_id' AS external_id"""
LIMIT = 12


class CommentRef(BaseModel):
    url: str = Field(max_length=4096)
    reader: str = Field(max_length=300)
    quote: str = Field(min_length=1,max_length=2000)


class AnswerReview(CommentRef):
    verdict: Literal['已答','部分','未找到','待核对']
    evidence: str = Field(max_length=2000)
    version: str = Field(max_length=64)


def initialize_reviews(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS peer_answer_reviews(project INTEGER NOT NULL, platform TEXT NOT NULL,
        post TEXT NOT NULL, reader TEXT NOT NULL, quote TEXT NOT NULL, verdict TEXT NOT NULL, evidence TEXT NOT NULL,
        version TEXT NOT NULL, PRIMARY KEY(project,platform,post,reader,quote))''')


def review_context(conn,project,ref):
    link = source(ref.url)
    if not link:
        raise HTTPException(422,'父帖链接无效')
    platform,post,_ = link
    identity = (project,platform,post,ref.reader,ref.quote)
    known = conn.execute('''SELECT 1 FROM collection_comments WHERE project=? AND platform=? AND external_id=?
        AND reader=? AND quote=? AND lane='peer' ''',identity).fetchone()
    if not known:
        matches = conn.execute("SELECT source_url FROM reader_signals WHERE project=? AND reader=? AND quote=? AND lane='peer'",
                               (project,ref.reader,ref.quote))
        if not any((source(row[0]) or ())[:2] == link[:2] for row in matches):
            raise HTTPException(404,'本项目没有这条竞品评论')
    material = conn.execute("SELECT m.value -> '$.raw'" + WORKS + " AND t.platform=? AND m.value ->> '$.raw.external_id'=? ORDER BY r.id DESC LIMIT 1",
                            (project,platform,post)).fetchone()
    raw = json.loads(material[0]) if material else {}
    level = raw.get('content_level')
    speech = raw.get('transcript_text') or ''
    if level in ('subtitle','transcript') and 'speech_unavailable' not in (raw.get('missing') or []):
        speech = speech or raw.get('extracted_body') or raw.get('body') or ''
    body = raw.get('description_text') or ''
    if level == 'detail_text':
        body = body or raw.get('extracted_body') or raw.get('body') or ''
    texts = list(dict.fromkeys(text.strip() for text in (body,speech) if text.strip()))
    limitation = ''
    if not texts:
        limitation = '尚无可核对的正文或转写'
    elif (raw.get('media_kind') in ('audio','video') or 'speech_unavailable' in (raw.get('missing') or [])) and not speech.strip():
        limitation = '音视频尚无字幕或转写'
    elif raw.get('content_truncated'):
        limitation = '已采正文或转写被截断'
    version = hashlib.sha256(json.dumps([texts,limitation],ensure_ascii=False).encode()).hexdigest()
    review = conn.execute('SELECT verdict,evidence,version FROM peer_answer_reviews WHERE project=? AND platform=? AND post=? AND reader=? AND quote=?',identity).fetchone()
    current = review and review['version']==version
    return identity,dict(texts=texts,limitation=limitation,version=version,verdict=review['verdict'] if current else '待核对',
                         evidence=review['evidence'] if current else '',stale=bool(review and not current))
REQUEST = re.compile(r'希望|缺少|缺个|没讲|没说|没提|没看到|求.{0,12}(教程|演示|案例|步骤|清单)|能否|能不能|可以.{0,12}吗|would like|please (show|explain)', re.I)


def source(url, platform=None):
    if not isinstance(url, str):
        return None
    try:
        host = (urlsplit(url).hostname or '').removeprefix('www.')
        platform = platform or ('x' if host == 'twitter.com' else host.split('.')[0])
        if platform not in HOSTS:
            return None
        path = checked_path(url, HOSTS[platform])
    except (ValueError, HTTPException):
        return None
    match = re.fullmatch(POST[platform], path)
    if match:
        return platform, match[1], 'https://' + HOSTS[platform] + path


def catalog(conn, project):
    accounts, owners = {}, {}
    known_aliases = defaultdict(set)

    def register(link, author, target=None):
        platform, ident, url = link
        handle = urlsplit(url).path.split('/')[1].lstrip('@').lower() if platform in ('tiktok', 'x') else ''
        value = handle or target
        if value:
            account = f'{platform}:account:{value}'
            if named(author):
                known_aliases[(platform, author.strip())].add(account)
        elif named(author):
            matches = known_aliases[(platform, author.strip())]
            if len(matches) > 1:
                return
            account = next(iter(matches), f'{platform}:author:{author.strip()}')
        else:
            return
        label = (author or '').strip() or value
        if value and value != label:
            label += f' · {value}'
        accounts.setdefault(account, dict(id=account, label=NAMES[platform] + ' · ' + label))
        owners[(platform, ident)] = account

    sql = 'SELECT ' + IDENTITY + WORKS + " ORDER BY (t.mode='account') DESC,r.id DESC"
    for row in conn.execute(sql, (project,)):
        link = source(row['url'], row['platform'])
        if link and link[1] == row['external_id'] and link[:2] not in owners:
            register(link, row['author'], row['query'] if row['mode']=='account' else None)
    for row in conn.execute("SELECT DISTINCT source_url,author FROM reader_signals WHERE project=? AND lane='peer'", (project,)):
        link = source(row['source_url'])
        if link and link[:2] not in owners:
            register(link, row['author'])
    return accounts, owners


def report(conn, project, start, end, selected, accounts, owners):
    works = {account:{} for account in selected}
    comments = {account:{} for account in selected}

    def add_comment(account, link, day, reader, quote, problem=''):
        if isinstance(quote,str) and quote.strip():
            key = (link[1], reader or '', quote.strip())
            comments[account].setdefault(key, dict(url=link[2], day=day, reader=reader or '', quote=quote.strip(),
                                                   problem=problem or inferred_problem(quote)))

    sql = ('SELECT ' + IDENTITY + ", r.id AS run_id,date(r.created,'localtime') AS day,m.value ->> '$.id' AS material_id,"
           "m.value ->> '$.title' AS title,m.value ->> '$.raw.content_level' AS level,"
           "coalesce(nullif(m.value ->> '$.raw.extracted_body',''),m.value ->> '$.raw.body') AS body,"
           "m.value -> '$.raw.reader_comments' AS comments " + WORKS + " AND date(r.created,'localtime') BETWEEN ? AND ? ORDER BY r.created DESC,r.id DESC")
    for row in conn.execute(sql,(project,start,end)):
        link = source(row['url'],row['platform'])
        account = owners.get(link[:2]) if link else None
        if account not in works or link[1] != row['external_id']:
            continue
        body = (row['body'] or '').strip()
        works[account].setdefault(link[1], dict(url=link[2],title=row['title'],day=row['day'],run_id=row['run_id'],
            material_id=row['material_id'],opening=body[:180] if row['level'] != 'title_only' else '',level=row['level']))
        for comment in json.loads(row['comments'] or '[]') or []:
            if isinstance(comment,dict):
                add_comment(account,link,row['day'],comment.get('reader'),comment.get('quote'))
    for row in conn.execute("""SELECT source_url,substr(created,1,10) AS day,reader,quote,problem FROM reader_signals
            WHERE project=? AND lane='peer' AND substr(created,1,10) BETWEEN ? AND ? ORDER BY created DESC,id DESC""",(project,start,end)):
        link = source(row['source_url'])
        account = owners.get(link[:2]) if link else None
        if account in comments:
            add_comment(account,link,row['day'],row['reader'],row['quote'],row['problem'])
    result = []
    for row in conn.execute('''SELECT platform,external_id,url,day,reader,quote FROM collection_comments
            WHERE project=? AND lane='peer' AND day BETWEEN ? AND ?''', (project,start,end)):
        link = source(row['url'],row['platform'])
        account = owners.get(link[:2]) if link and link[1] == row['external_id'] else None
        if account in comments:
            add_comment(account,link,row['day'],row['reader'],row['quote'])
    for account in selected:
        samples = sorted(comments[account].values(), key=lambda row:row['day'], reverse=True)
        result.append(dict(**accounts[account],work_count=len(works[account]),comment_count=len(samples),
            missing_openings=sum(not work['opening'] for work in works[account].values()),
            works=list(works[account].values())[:LIMIT],comments=samples[:LIMIT],
            pains=[row for row in samples if row['problem']][:LIMIT],
            gaps=[row for row in samples if REQUEST.search(row['quote'])][:LIMIT]))
    groups = defaultdict(dict)
    for account in selected:
        for row in comments[account].values():
            question = inferred_problem(row['quote'])
            normalized = re.sub(r'[^\w]+','',question.casefold())
            if normalized:
                groups[normalized].setdefault(account,dict(account=accounts[account]['label'],url=row['url'],quote=row['quote'],day=row['day']))
    repeated = [list(group.values()) for group in groups.values() if len(group)>1]
    repeated.sort(key=lambda group:(-len(group),group[0]['quote']))
    return dict(start=start,end=end,sample_limit=LIMIT,accounts=result,repeated=repeated[:LIMIT])


def mount(app, database, project_settings):
    path = '/api/projects/{project}/peer-report'

    @app.post(path+'/answer-review')
    def read_review(project:Identifier,ref:CommentRef):
        with database() as conn:
            conn.execute('BEGIN')
            project_settings(conn,project)
            return review_context(conn,project,ref)[1]

    @app.put(path+'/answer-review')
    def save_review(project:Identifier,review:AnswerReview):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project_settings(conn,project)
            identity,context = review_context(conn,project,review)
            if context['version'] != review.version:
                raise HTTPException(409,'父帖已更新，请重新查看正文后判断')
            if context['limitation'] and review.verdict != '待核对':
                raise HTTPException(422,context['limitation']+'，请保存为待核对')
            evidence = review.evidence.strip()
            if (review.verdict in ('已答','部分') or evidence) and not (evidence and any(evidence in text for text in context['texts'])):
                raise HTTPException(422,'请从这篇父帖的正文或转写中摘录原句')
            conn.execute('INSERT OR REPLACE INTO peer_answer_reviews VALUES(?,?,?,?,?,?,?,?)',(*identity,review.verdict,evidence,review.version))
            return dict(verdict=review.verdict,evidence=evidence)

    @app.get(path + '/accounts')
    def options(project:Identifier):
        with database() as conn:
            conn.execute('BEGIN')
            project_settings(conn,project)
            accounts,_ = catalog(conn,project)
            return sorted(accounts.values(),key=lambda row:(row['label'],row['id']))

    @app.get(path)
    def compare(project:Identifier,start:date,end:date,account:Annotated[list[str], Query(min_length=2,max_length=20)]):
        selected = list(dict.fromkeys(account))
        if len(selected)<2 or start>end:
            raise HTTPException(422,'请选择至少两个不同账号，并填写有效日期范围')
        with database() as conn:
            conn.execute('BEGIN')
            project_settings(conn,project)
            accounts,owners = catalog(conn,project)
            if any(ident not in accounts for ident in selected):
                raise HTTPException(422,'所选账号没有本项目可回溯的竞品样本')
            return report(conn,project,start.isoformat(),end.isoformat(),selected,accounts,owners)
