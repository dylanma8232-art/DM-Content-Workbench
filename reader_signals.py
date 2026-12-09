import json
import math
import re
import unicodedata
from uuid import uuid4
import workflow_engine
from datetime import UTC, date, datetime, timedelta
from random import SystemRandom
from typing import Annotated, Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator


Lane = Literal['peer', 'trend', 'own', 'ai_material']
DEFAULT_LANE_LABELS = {
    'peer': '同赛道对标账号',
    'trend': '站内热议话题',
    'own': '本号读者提问',
    'ai_material': '领域实用素材',
    'material': '批次分析素材',
}


def lane_labels(settings=None):
    return dict(DEFAULT_LANE_LABELS)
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


def _clean_chars(value):
    return re.sub(r'\W+', '', unicodedata.normalize('NFKC', str(value or '')).casefold())


def _char_bigrams(value):
    text = _clean_chars(value)
    if not text:
        return set()
    if len(text) < 2:
        return {text}
    return {text[i:i + 2] for i in range(len(text) - 1)}


def _jaccard(first, second):
    left, right = _char_bigrams(first), _char_bigrams(second)
    if not left or not right:
        return 0.0
    return len(left & right) / max(1, len(left | right))


def _csv_terms(text):
    return [part.strip() for part in re.split(r'[,，、;\n]+', str(text or '')) if part.strip()]


def _format_count(num):
    if not isinstance(num, (int, float)) or num <= 0:
        return ''
    num = int(num)
    if num >= 10000:
        return f'{num / 10000:.1f}w'.replace('.0w', 'w')
    return f'{num:,}'


def _metrics_summary(metrics):
    if not isinstance(metrics, dict):
        return ''
    labels = [('likes', '赞'), ('collects', '藏'), ('comments', '评'), ('shares', '转'), ('views', '播')]
    parts = [f'{label} {_format_count(metrics.get(field))}' for field, label in labels if (metrics.get(field) or 0) > 0]
    return ' · '.join(parts)


def _heat_score(metrics_list):
    raw_total = 0.0
    for m in metrics_list:
        if not isinstance(m, dict):
            continue
        likes = float(m.get('likes') or 0)
        collects = float(m.get('collects') or 0)
        # High save-to-like ratio signals strong practical utility ("值得收藏照做")
        save_bonus = 1.35 if (likes >= 20 and collects / max(1.0, likes) >= 0.45) else 1.0
        raw_total += save_bonus * (
            likes
            + collects * 2.4
            + float(m.get('comments') or 0) * 3.0
            + float(m.get('shares') or 0) * 2.2
            + float(m.get('views') or 0) * 0.02
        )
    return round(math.log1p(raw_total), 2) if raw_total > 0 else 0.0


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
    conn.execute('''CREATE TABLE IF NOT EXISTS daily_work_signals (
        id INTEGER PRIMARY KEY, project INTEGER NOT NULL, identity TEXT NOT NULL,
        lane TEXT NOT NULL, platform TEXT NOT NULL, url TEXT NOT NULL, title TEXT NOT NULL,
        author TEXT NOT NULL, media_kind TEXT NOT NULL, one_liner TEXT NOT NULL,
        body_excerpt TEXT NOT NULL, metrics TEXT NOT NULL, top_comments TEXT NOT NULL,
        run_id INTEGER, material_id INTEGER, created TEXT NOT NULL, UNIQUE(project, identity))''')
    conn.execute('CREATE INDEX IF NOT EXISTS daily_work_signals_recent ON daily_work_signals(project, created, id)')
    conn.execute("UPDATE reader_signals SET lane='trend' WHERE lane='scene'")
    conn.execute("UPDATE daily_work_signals SET lane='trend' WHERE lane='scene'")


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


def _work_media_kind(platform, record):
    explicit = str(record.get('media_kind') or '').strip().lower()
    if explicit in ('video', 'image', 'audio', 'text'):
        return 'video' if explicit == 'audio' else explicit
    if any(record.get(k) for k in ('video_url', 'segments', 'transcript_text', 'visual_frames')):
        return 'video'
    if any(record.get(k) for k in ('images', 'image_assets', 'image_texts', 'image_observations')):
        return 'image'
    if platform in ('bilibili', 'youtube', 'douyin'):
        return 'video'
    return 'text'


def _work_body_excerpt(record):
    chunks = []
    seen = set()
    analysis = record.get('analysis') if record.get('analysis_status') == 'ready' and isinstance(record.get('analysis'), dict) else {}
    expressed_parts = []
    if isinstance(analysis.get('summary'), str) and analysis['summary'].strip():
        expressed_parts.append(analysis['summary'].strip())
    for claim in (analysis.get('claims') or [])[:4]:
        if isinstance(claim, dict) and str(claim.get('text') or '').strip():
            expressed_parts.append(str(claim['text']).strip())
    for step in (analysis.get('steps') or [])[:5]:
        step_txt = step if isinstance(step, str) else (step.get('text') if isinstance(step, dict) else '')
        if str(step_txt or '').strip():
            expressed_parts.append(str(step_txt).strip())
    labelled_sources = [
        ('原帖核心表达', ' ；'.join(expressed_parts)),
        ('作品正文/简介', record.get('body')),
        ('视频字幕/语音转写', record.get('transcript_text')),
        ('配图文字识别(OCR)', '\n'.join(row.get('text', '') for row in (record.get('image_texts') or []) if isinstance(row, dict) and row.get('text'))),
        ('画面内容解析', '\n'.join(row.get('text', '') for row in ((record.get('visual_frames') or []) + (record.get('image_observations') or [])) if isinstance(row, dict) and row.get('text'))),
    ]
    for label, candidate in labelled_sources:
        text = ' '.join(str(candidate or '').split()).strip()
        if text and text not in seen:
            seen.add(text)
            chunks.append(f'【{label}】{text}')
    combined = '\n'.join(chunks) or str(record.get('title') or '').strip()
    return combined[:3000]


def _work_one_liner(record, excerpt):
    analysis = record.get('analysis') if record.get('analysis_status') == 'ready' else None
    if isinstance(analysis, dict):
        if isinstance(analysis.get('summary'), str) and analysis['summary'].strip():
            return ' '.join(analysis['summary'].split())[:160]
        claims = analysis.get('claims') or []
        if claims and isinstance(claims[0], dict) and str(claims[0].get('text') or '').strip():
            return ' '.join(str(claims[0]['text']).split())[:160]
    first_sentence = next((s.strip() for s in re.split(r'(?<=[。！？!?])\s*|\n+', excerpt) if len(s.strip()) >= 6), '')
    first_sentence = re.sub(r'^【[^】]+】', '', first_sentence).strip()
    summary = first_sentence or str(record.get('title') or '').strip()
    return summary[:160] + ('…' if len(summary) > 160 else '')


def _representative_comments(record, limit=3):
    comments = [c for c in (record.get('reader_comments') or []) if isinstance(c, dict) and str(c.get('quote') or '').strip()]
    scored = []
    for index, item in enumerate(comments):
        quote = ' '.join(str(item['quote']).split())
        if PRAISE.fullmatch(quote):
            continue
        has_problem = bool(inferred_problem(quote))
        scored.append(((1 if has_problem else 0, min(len(quote), 120), -index), {
            'reader': str(item.get('reader') or '').strip()[:80],
            'quote': quote[:300],
            'problem': inferred_problem(quote),
        }))
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return [row for _, row in scored[:limit]]


def ingest_work_signal(conn, project, lane, platform, record, *, run_id=None, material_id=None):
    if not isinstance(record, dict):
        return 0
    if not conn.execute('SELECT 1 FROM projects WHERE id=?', (project,)).fetchone():
        raise ValueError('项目不存在')
    lane_value = lane if lane in ('peer', 'trend', 'own', 'ai_material') else 'trend'
    ext_id = str(record.get('external_id') or record.get('url') or record.get('link') or record.get('title') or '').strip()
    if not ext_id:
        return 0
    identity = f'{platform}:{ext_id}'[:500]
    url = str(record.get('url') or record.get('link') or '').strip()[:4096]
    title = ' '.join(str(record.get('title') or record.get('body') or ext_id).split())[:300]
    author = str(record.get('author') or '').strip()[:200]
    media_kind = _work_media_kind(platform, record)
    excerpt = _work_body_excerpt(record)
    one_liner = _work_one_liner(record, excerpt)
    raw_metrics = record.get('metrics') if isinstance(record.get('metrics'), dict) else {}
    metrics = {k: int(raw_metrics[k]) for k in ('likes', 'collects', 'comments', 'shares', 'views')
               if isinstance(raw_metrics.get(k), (int, float)) and raw_metrics[k] >= 0}
    top_comments = _representative_comments(record, 3)
    now_iso = datetime.now().isoformat()
    conn.execute('''INSERT INTO daily_work_signals
        (project, identity, lane, platform, url, title, author, media_kind, one_liner, body_excerpt,
         metrics, top_comments, run_id, material_id, created)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(project, identity) DO UPDATE SET
            lane=excluded.lane, url=excluded.url, title=excluded.title, author=excluded.author,
            media_kind=excluded.media_kind, one_liner=excluded.one_liner, body_excerpt=excluded.body_excerpt,
            metrics=excluded.metrics, top_comments=excluded.top_comments,
            run_id=COALESCE(excluded.run_id, daily_work_signals.run_id),
            material_id=COALESCE(excluded.material_id, daily_work_signals.material_id),
            created=excluded.created''',
        (project, identity, lane_value, str(platform or 'web'), url, title, author, media_kind,
         one_liner, excerpt, json.dumps(metrics, ensure_ascii=False),
         json.dumps(top_comments, ensure_ascii=False), run_id, material_id, now_iso))
    return 1


def classify_pillar(title, evidence, settings):
    pillars = _csv_terms(settings.get('content_pillars') or '实用方法与工具, 热议话题拆解, 痛点加解法')
    if not pillars:
        pillars = ['实用方法与工具', '热议话题拆解', '痛点加解法']
    lanes = {item.get('lane') for item in evidence}
    combined = (title + ' ' + ' '.join(str(item.get('quote') or '')[:120] for item in evidence[:3])).casefold()
    tool_cue = re.search(r'工具|方法|技巧|模板|清单|步骤|实测|教程|批量|工作流|配方|器材|参数|脚本|软件', combined, re.I)
    trend_cue = re.search(r'热议|争议|对比|区别|怎么选|如何选|趋势|看法|评测|哪个更?好|\bvs\b', combined, re.I)
    if 'ai_material' in lanes or (tool_cue and 'own' not in lanes):
        return next((p for p in pillars if any(k in p for k in ('工具', '方法', '技巧', '技能', '素材', '实测'))), pillars[0])
    if 'trend' in lanes or trend_cue:
        return next((p for p in pillars if any(k in p for k in ('热议', '趋势', '话题', '热点', '横评'))), pillars[min(1, len(pillars) - 1)])
    return next((p for p in pillars if any(k in p for k in ('痛点', '解法', '问题', '避坑'))), pillars[-1])


def build_action_plan(title, evidence, brief, settings):
    subject = title.rstrip('。！？?!')[:80]
    pillar = classify_pillar(title, evidence, settings)
    labels_map = lane_labels(settings)
    niche = str(settings.get('niche_name') or '').strip()
    niche_prefix = f'结合「{niche}」赛道定位，' if niche else ''
    lanes = [item.get('lane') for item in evidence if item.get('lane')]
    reader_quotes = [item['quote'] for item in evidence if item.get('lane') != 'material' and item.get('quote')]
    lead_quote = (' '.join((reader_quotes[0] if reader_quotes else (evidence[0].get('quote') if evidence else subject)).split()))[:72]
    media_counts = {'video': 0, 'image': 0, 'text': 0}
    aggregated_metrics = {'likes': 0, 'collects': 0, 'comments': 0, 'shares': 0, 'views': 0}
    metrics_rows = []
    for item in evidence:
        mk = item.get('media_kind')
        if mk in media_counts:
            media_counts[mk] += 1
        m = item.get('metrics')
        if isinstance(m, dict) and m:
            metrics_rows.append(m)
            for k in aggregated_metrics:
                aggregated_metrics[k] += int(m.get(k) or 0)
    heat = _heat_score(metrics_rows)
    metrics_text = _metrics_summary(aggregated_metrics)
    lane_names = sorted({labels_map.get(l, l) for l in lanes})
    one_liners = []
    for item in evidence:
        if item.get('one_liner') and item['one_liner'] not in one_liners:
            one_liners.append(item['one_liner'])
    why_parts = []
    if lane_names:
        why_parts.append(f"信号来源：{' / '.join(lane_names)}")
    if 'own' in lanes:
        why_parts.append('本号读者已在评论区直接追问')
    elif len(reader_quotes) >= 2:
        why_parts.append(f'跨帖出现 {len(reader_quotes)} 条高度一致的读者痛点原话')
    elif reader_quotes:
        why_parts.append(f'评论区出现明确实操卡点追问（「{lead_quote[:36]}」）')
    if metrics_text:
        why_parts.append(f'关联作品已验证热度（{metrics_text}）')
    if one_liners:
        why_parts.append(f"原帖内容要点：{one_liners[0][:90].rstrip('。. ')}")
    why_selected = '；'.join(why_parts) + '。' if why_parts else brief.get('payoff', '')

    is_compare = bool(re.search(r'区别|对比|比较|哪个更?好|怎么选|如何选|怎样选|二选一|选哪个|\bvs\b', title + ' ' + lead_quote, re.I))
    is_ai_mat = 'ai_material' in lanes
    if is_compare:
        suggested_format = '同题实测对比（图文对比卡或横评视频均可）'
        target_scene = f'正在纠结「{subject}」、不知道哪种方案更适合自己实际场景的受众'
        core_message = f'脱离具体使用场景谈优劣没有意义：通过同一真实任务的耗时、门槛与限制对比，直接给出可对号入座的选择标准。'
        what_to_make = f'拿同一个真实日常任务现场实测「{subject}」，直观对比耗时、上手门槛和踩坑点，最后给出一句明确选择标准。'
        gap_analysis = f'现有内容多停留在参数罗列，评论区仍在追问「{lead_quote}」，缺同一任务下的真实对照结果。'
        steps = [
            f'痛点切入：直接抛出读者纠结「{lead_quote}」，先给实测结论稳住注意力',
            '同题对照：固定同一份输入样本，展示两套方案的实际操作路径与耗时差异',
            '避坑说明：单独点出最容易翻车、报错或隐藏门槛的限制条件',
            '选择建议：按新手与高频使用者分别给出「什么情况直接选哪个」',
        ]
        video_plan = [
            f'00:00–00:05 黄金前5秒：同屏放两套方案跑出来的最终结果对比图，口播直接抛结论回应「{lead_quote[:30]}」',
            '00:05–00:20 测试基准：交代今天用哪一个真实高频任务做同题测试，保证公平直观',
            '00:20–01:00 实操横评：左右/先后展示两边的操作步数、速度和各自最容易踩坑的地方',
            '01:00–01:15 决策总结：定格一张选择对照表，告诉观众「求省事选哪个、求精细选哪个」并引导收藏',
        ]
        carousel_plan = [
            f'P1 封面大字卡：主标题「{subject[:22]}怎么选？」+ 副标题「同一任务实测对比，看完不踩坑」',
            f'P2 读者纠结点：放评论区高频追问「{lead_quote[:36]}」+ 一句话总结论先给答案',
            'P3–P4 方案实测对比页：同一输入下的操作截图、耗时、费用与踩坑点逐项对照',
            'P5 一页带走决策表：按不同需求人群给出傻瓜式选择标准（拉高收藏率）',
        ]
    elif is_ai_mat:
        suggested_format = '实用素材拆解（实操演示视频或步骤图文）'
        target_scene = f'对「{subject}」感兴趣、想直接看懂具体做法与实际效果的目标受众'
        core_message = f'{niche_prefix}去掉空泛宣传词，只看真实落地效果：把「{subject}」拆解成普通人能照做的具体步骤、真实收益与适用边界。'
        what_to_make = f'{niche_prefix}把采集到的实用素材「{subject}」剥去包装话术，挑一个高频真实场景完整演示一遍，讲清实际效果与复刻步骤。'
        gap_analysis = f'原帖展示了结果，但受众最关心「自己照做能不能成、容易卡在哪一步」（代表反馈：{lead_quote}）。'
        steps = [
            '结果前置：开头直接展示做完后的实际成品效果，说明能解决什么具体问题',
            '准备与入口：用大白话交代需要准备的工具/材料或前置条件，避开术语堆砌',
            '核心三步演示：完整演示关键操作细节，重点标出最容易出错的一步',
            '适用边界：客观说明哪些情况好用、哪些情况不建议照搬',
        ]
        video_plan = [
            f'00:00–00:05 结果前置：先放成品效果画面，口播：「最近很多人问的 {subject[:18]} 我实测跑了一遍，到底好不好用？」',
            '00:05–00:20 痛点与准备：用大白话讲清它能帮大家省掉哪步麻烦，提前要准备什么条件',
            '00:20–01:00 三步实操画面：按顺序展示关键步骤和细节，把评论区容易卡住的一步放大特写',
            '01:00–01:15 真实优缺点：直接说清短板和适用边界，提示需要步骤清单的可收藏',
        ]
        carousel_plan = [
            f'P1 封面大字卡：成品效果图 + 大字标题「实测 {subject[:20]}：真有用还是噱头？」',
            'P2 它解决什么问题：对比常规做法 vs 用这套方法前后的差异',
            'P3–P4 保姆级复刻步骤：每页放 1–2 步实操图，标出关键细节位置',
            'P5 避坑与总结卡：列清门槛/注意事项/不适用情况，一页保存直接照做',
        ]
    else:
        suggested_format = '痛点排障实操（手把手演示视频或步骤图文）'
        target_scene = f'在实际操作中遇到「{lead_quote[:40]}」卡住、急需一套确定性解决步骤的受众'
        core_message = f'卡住往往是因为漏掉了关键前置条件或一步设置：直接点破报错根源，给出按顺序照做即可跑通的实操解法与自查标准。'
        what_to_make = f'围绕真实卡点「{subject}」做一期手把手排障演示：直接回应读者提问「{lead_quote}」，给出可复现解法。'
        gap_analysis = (f'评论区已有 {len(reader_quotes)} 条真实原话卡在同一问题，说明现有内容跳过了关键操作细节。'
                        if reader_quotes else f'围绕「{subject}」提炼最容易卡住的一步，补齐可验证的操作细节。')
        steps = [
            f'开场共鸣：直接亮出读者真实提问「{lead_quote}」或报错现场',
            '卡点拆解：一句话点破为什么常规做法会失败或效率低',
            '步骤演示：分 3 步走完完整解法，把关键设置项放大讲清',
            '验收标准：给读者一句自查方法，确认自己已经改对',
        ]
        video_plan = [
            f'00:00–00:05 痛点钩子：画面贴出打码读者提问「{lead_quote[:32]}」或卡住的报错界面，第一句直击痛点',
            '00:05–00:20 原因点破：一句话告诉观众为什么平时按默认设置会失败或返工',
            '00:20–00:55 手把手演示：同屏录制第 1、2、3 步操作，重点把容易漏勾的按钮放大标注',
            '00:55–01:10 效果验证：展示改完后的顺畅效果，引导还有其他卡点的观众在评论区追问',
        ]
        carousel_plan = [
            f'P1 封面大字卡：直击痛点标题「{subject[:22]}」+ 前后效果对比小图',
            f'P2 为什么老是卡住：放读者高频提问「{lead_quote[:36]}」+ 点破核心误区',
            'P3–P4 3步解决流程图：每步配清晰界面截图 + 箭头指出点哪里、填什么',
            'P5 自查核对清单：汇总 3 条检查项，方便读者做完逐条核对并收藏备用',
        ]
    title_hooks = [
        {
            'style': '痛点直击',
            'title': f'被问爆的「{subject[:26]}」：卡住的其实就这一步',
            'hook': brief['hook'],
        },
        {
            'style': '实测结论',
            'title': f'别再盲试了！实测「{subject[:24]}」后总结出这套稳妥做法',
            'hook': f'评论区都在问「{lead_quote[:38]}」，我拿真实案例跑了一遍，结论直接给你。',
        },
        {
            'style': '步骤干货',
            'title': f'3 步搞定「{subject[:26]}」：零废话实操指南',
            'hook': f'遇到「{subject[:28]}」先别慌，按下面这 3 步核对一遍就能解决。',
        },
    ]
    source_urls = [item.get('source_url') for item in evidence if item.get('source_url')]
    source_excerpts = []
    seen_excerpt_texts = set()
    for item in evidence:
        ex = str(item.get('body_excerpt') or item.get('one_liner') or '').strip()
        if ex and ex not in seen_excerpt_texts:
            seen_excerpt_texts.add(ex)
            source_excerpts.append({
                'label': str(item.get('source_label') or item.get('author') or '关联原帖')[:120],
                'author': str(item.get('author') or '')[:80],
                'media_kind': item.get('media_kind') or 'text',
                'one_liner': str(item.get('one_liner') or '')[:200],
                'text': ex[:2000] + ('…' if len(ex) > 2000 else ''),
                'metrics': _metrics_summary(item.get('metrics') or {}),
                'url': item.get('source_url') or '',
            })
    checklist = [
        f'片头/首图痛点素材：截取评论区代表原话「{lead_quote[:36]}」（打码昵称）当作真实需求引入',
        f'核心实操素材：准备「{subject[:24]}」关键步骤的录屏画面或修改前后对比截图',
        '留存互动钩子：结尾准备 1 页步骤速查卡（拉收藏），并在评论区置顶补充常见报错问答',
    ]
    if source_urls:
        checklist.append(f'原帖细节核对：已关联 {len(set(source_urls))} 条图文/视频原帖链接，开做前可点开核对最新界面与参数')

    likes_sum = aggregated_metrics['likes']
    collects_sum = aggregated_metrics['collects']
    save_ratio = round(collects_sum / likes_sum, 2) if likes_sum >= 10 and collects_sum > 0 else None
    total_fact_chars = sum(len(ex['text']) for ex in source_excerpts)
    has_real_pain = bool(reader_quotes)
    has_rich_facts = total_fact_chars >= 40
    has_heat_proof = heat >= 4.0 or 'own' in lanes or len(reader_quotes) >= 2
    viability_checks = [
        {
            'label': '受众需求验证',
            'ok': has_real_pain or has_heat_proof,
            'detail': (
                f'高实用信号（藏赞比 {int(save_ratio * 100)}%，读者收藏意愿强）'
                if save_ratio and save_ratio >= 0.45
                else ('已有本号/评论区真实痛点追问支撑' if has_real_pain else (f'已验证外部热度（{metrics_text}）' if metrics_text else '尚缺外部高互动数据，建议确认受众是否真关心'))
            ),
        },
        {
            'label': '干货底料充足度（防 AI 瞎编）',
            'ok': has_rich_facts,
            'detail': (
                f'已提取 {len(source_excerpts)} 份原帖图文/视频干货内容（共 {total_fact_chars} 字）'
                if has_rich_facts
                else '当前仅有简短原话/标题，缺原帖详细步骤底料，直接喂给 AI 易产出空泛废话，建议补采详情'
            ),
        },
        {
            'label': '小白可懂度（防自嗨没人看）',
            'ok': True,
            'detail': '已配置「人话结果前置 + 禁术语裸奔」创作约束，避免做成枯燥说明书',
        },
    ]
    if (has_real_pain or has_heat_proof) and has_rich_facts:
        viability_grade = '高潜选题 · 底料齐全'
        viability_tone = 'good'
    elif has_real_pain or has_rich_facts:
        viability_grade = '可做候选 · 建议核对底料'
        viability_tone = 'info'
    else:
        viability_grade = '底料偏薄 · 慎防白做'
        viability_tone = 'warn'

    plain_translation = (
        f'别在开头讲「{subject[:22]}」是什么原理或技术背景，直接告诉观众：'
        f'「遇到 {lead_quote[:30]} 时，按这套方法能直接省掉什么麻烦、拿到什么结果」。'
    )
    handoff_rules = str(settings.get('ai_handoff_rules') or '').strip()

    return {
        'pillar': pillar,
        'suggested_format': suggested_format,
        'target_scene': target_scene,
        'core_message': core_message,
        'plain_translation': plain_translation,
        'why_selected': why_selected,
        'what_to_make': what_to_make,
        'gap_analysis': gap_analysis,
        'title_hooks': title_hooks,
        'content_steps': steps,
        'video_plan': video_plan,
        'carousel_plan': carousel_plan,
        'asset_checklist': checklist,
        'source_excerpts': source_excerpts[:5],
        'viability': {
            'grade': viability_grade,
            'tone': viability_tone,
            'save_ratio': save_ratio,
            'checks': viability_checks,
        },
        'ai_handoff_rules': handoff_rules,
        'heat_score': heat,
        'metrics_summary': metrics_text,
        'media_mix': {k: v for k, v in media_counts.items() if v > 0},
        'lanes': lane_names,
    }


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
    window_days = max(1, int(settings.get('signal_window_days', WINDOW_DAYS) or WINDOW_DAYS))
    start = (today - timedelta(days=window_days - 1)).isoformat()
    end = (today + timedelta(days=1)).isoformat()
    signals = [dict(row) for row in conn.execute('''SELECT id,lane,quote,problem,source_url,reader,source_label,created,author
        FROM reader_signals WHERE project=? AND created>=? AND created<? ORDER BY created DESC,id DESC''',
        (project, start, end))]
    raw_works = [dict(row) for row in conn.execute('''SELECT id,lane,platform,url,title,author,media_kind,one_liner,
        body_excerpt,metrics,top_comments,run_id,material_id,created
        FROM daily_work_signals WHERE project=? AND created>=? AND created<? ORDER BY created DESC,id DESC''',
        (project, start, end))]
    collision_days = int(settings.get('recent_collision_days', 14) or 0)
    collision_threshold = float(settings.get('collision_threshold', 0.55) or 0.55)
    recent_published_titles = []
    if collision_days > 0 and raw_works:
        collision_start = (today - timedelta(days=collision_days)).isoformat()
        recent_published_titles = [
            row[0] for row in conn.execute('''SELECT DISTINCT p.title FROM publishing_posts p
                JOIN publishing_targets t ON t.post_id=p.id
                LEFT JOIN publication_reviews r ON r.target_id=t.id
                WHERE p.project_id=? AND t.status='published'
                AND coalesce(r.published_at, '9999')>=?''',
                (project, collision_start)) if row[0]
        ] + [
            row[0] for row in conn.execute('''SELECT DISTINCT json_extract(payload,'$.topic.title') FROM runs
                WHERE project_id=? AND stage=5 AND created>=?''', (project, collision_start)) if row[0]
        ]
    official_excludes = (_csv_terms(settings.get('official_terms', ''))
                         if settings.get('exclude_official_news', True) else [])
    min_likes = int(settings.get('min_engagement_likes', 0) or 0)
    work_signals, filtered_signals = [], []
    work_by_url = {}
    labels_map = lane_labels(settings)
    for w in raw_works:
        metrics = json.loads(w['metrics'] or '{}')
        top_comments = json.loads(w['top_comments'] or '[]')
        parsed_work = {
            'id': w['id'], 'lane': w['lane'], 'lane_label': labels_map.get(w['lane'], w['lane']),
            'platform': w['platform'], 'url': w['url'], 'title': w['title'], 'author': w['author'],
            'media_kind': w['media_kind'], 'one_liner': w['one_liner'], 'body_excerpt': w['body_excerpt'],
            'metrics': metrics, 'metrics_summary': _metrics_summary(metrics),
            'top_comments': top_comments, 'run_id': w['run_id'], 'material_id': w['material_id'],
            'created': w['created'], 'usable': True, 'filter_reason': '',
        }
        has_valid_url = bool(re.match(r'^https?://[^/\s]+', w['url'].strip(), re.I))
        has_pain_comment = any(c.get('problem') or inferred_problem(c.get('quote', '')) for c in top_comments)
        official_hit = (next((t for t in official_excludes
                              if t.casefold() in (w['title'] + ' ' + w['one_liner']).casefold()), None)
                        if official_excludes and w['lane'] in ('trend', 'peer') and not has_pain_comment else None)
        collided = (next((pub for pub in recent_published_titles
                          if len(_clean_chars(w['title'])) >= 4 and len(_clean_chars(pub)) >= 4
                          and _jaccard(w['title'], pub) >= collision_threshold), None)
                    if recent_published_titles else None)
        if settings.get('require_source_url') and not has_valid_url:
            parsed_work.update(usable=False, filter_reason='缺少可打开的来源链接')
        elif official_hit:
            parsed_work.update(usable=False, filter_reason=f'排除纯官方新闻/发布（命中「{official_hit}」且评论区无痛点追问）')
        elif min_likes > 0 and w['lane'] != 'own' and int(metrics.get('likes') or 0) < min_likes:
            parsed_work.update(usable=False, filter_reason=f'互动低于门槛（点赞 {int(metrics.get("likes") or 0)} < {min_likes}）')
        elif collided:
            parsed_work.update(usable=False, filter_reason=f'与近期已做选题「{collided}」撞题')
        if parsed_work['usable']:
            work_signals.append(parsed_work)
            if w['url']:
                work_by_url.setdefault(w['url'], parsed_work)
        else:
            filtered_signals.append(parsed_work)
    if work_by_url:
        for sig in signals:
            matched_work = work_by_url.get(sig.get('source_url') or '')
            if matched_work:
                if matched_work['metrics']:
                    sig['metrics'] = matched_work['metrics']
                sig['media_kind'] = matched_work['media_kind']
                sig['one_liner'] = matched_work['one_liner']
                if matched_work.get('body_excerpt'):
                    sig['body_excerpt'] = matched_work['body_excerpt'][:2000]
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
    filtered_urls = {w['url'] for w in filtered_signals if w['url']}
    for signal in signals:
        if filtered_urls and signal.get('source_url') in filtered_urls and signal.get('lane') != 'own':
            continue
        problem_key = key(signal['problem'])
        if problem_key and problem_key not in used_problems and signal['id'] not in used_signals:
            groups.setdefault(problem_key, []).append(signal)
    for w in work_signals:
        has_ingested_comment = any(c.get('problem') and key(c['problem']) in groups for c in w['top_comments'])
        if w['lane'] == 'ai_material' or not has_ingested_comment:
            work_item_id = f"work:{w['id']}"
            work_problem = inferred_problem(w['title']) or w['title']
            pkey = key(work_problem)
            if not pkey or pkey in used_problems or work_item_id in used_signals:
                continue
            lead_comment = w['top_comments'][0] if w['top_comments'] else {}
            item = {
                'id': work_item_id,
                'problem': work_problem,
                'quote': lead_comment.get('quote') or w['one_liner'] or w['title'],
                'lane': w['lane'],
                'reader': lead_comment.get('reader') or '',
                'author': w['author'],
                'source_url': w['url'],
                'source_label': w['title'],
                'media_kind': w['media_kind'],
                'one_liner': w['one_liner'],
                'body_excerpt': w['body_excerpt'][:2000],
                'created': w['created'],
            }
            if w['metrics']:
                item['metrics'] = w['metrics']
            groups.setdefault(pkey, []).append(item)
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
                mat_entry = dict(id=source_id, problem=title, quote=insights.get(material_id, {}).get('quote') or material.get('title', title),
                                 title_only=not bool(insights.get(material_id, {}).get('quote')),
                                 lane='material', reader='', author=material.get('author') or raw.get('author') or '',
                                 source_url=str(material.get('url') or material.get('link') or raw.get('url') or raw.get('link') or ''),
                                 source_label=run['name'], created=run['created'])
                if isinstance(raw.get('metrics'), dict) and raw['metrics']:
                    mat_entry['metrics'] = raw['metrics']
                if raw.get('media_kind'):
                    mat_entry['media_kind'] = raw['media_kind']
                group.append(mat_entry)
    cluster_threshold = float(settings.get('signal_cluster_threshold', 0.55) or 0.0)
    decisions = {row['problem_key']: row for row in conn.execute(
        'SELECT * FROM reader_signal_decisions WHERE project=?', (project,))}
    if cluster_threshold > 0 and len(groups) > 1:
        ordered_keys = list(groups.keys())
        merged_into = {}
        for idx, k1 in enumerate(ordered_keys):
            if k1 in merged_into or k1 in decisions or k1 in past_evidence or k1 in batch_topics:
                continue
            c1 = _clean_chars(k1)
            if len(c1) < 6:
                continue
            for k2 in ordered_keys[idx + 1:]:
                if k2 in merged_into or k2 in decisions or k2 in past_evidence or k2 in batch_topics:
                    continue
                c2 = _clean_chars(k2)
                if len(c2) < 6:
                    continue
                if _jaccard(c1, c2) >= cluster_threshold:
                    groups[k1].extend(groups[k2])
                    merged_into[k2] = k1
        for k2 in merged_into:
            groups.pop(k2, None)
    terms = [key(term) for term in re.split(r'[,，、;；\s]+', settings['focus']) if key(term)]
    heat_mode = settings.get('heat_weight', 'balanced')
    ranked = []
    deferred = []
    for problem_key, evidence in groups.items():
        if not evidence:
            continue
        identities = {evidence_key(item) for item in evidence}
        sources = {source for source, _, _, _ in identities} - {''}
        authors = {author for _, author, _, _ in identities} - {''}
        readers = {reader for _, _, reader, _ in identities} - {''}
        own = any(item['lane'] == 'own' for item in evidence)
        ai_lane = any(item['lane'] in ('ai_material', 'peer') for item in evidence)
        focused = any(term in problem_key for term in terms)
        reason = f'{len(identities)} 条不同依据，{len(sources)} 个可辨来源，{len(readers)} 位可辨读者，{len(authors)} 位可辨素材作者'
        if own:
            reason += '，含本号反馈'
        if focused:
            reason += '，符合项目关注点'
        title = evidence[0]['problem']
        brief = editorial_brief(title, evidence)
        entry = dict(problem=title, reason=reason, evidence=evidence, source_count=len(sources), author_count=len(authors),
                     reader_count=len(readers), **brief)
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
        action_plan = build_action_plan(title, evidence, {'hook': entry['hook'], 'payoff': entry['payoff']}, settings)
        entry['action_plan'] = action_plan
        heat_val = round(action_plan['heat_score'], 1)
        latest_created = max(item['created'] for item in evidence)
        if heat_mode == 'heat_first':
            score = (focused, heat_val, own, len(sources), len(readers), len(authors), len(identities), latest_created, problem_key)
        elif heat_mode == 'pain_first':
            score = (focused, own, len(readers), len(sources), len(identities), heat_val, len(authors), latest_created, problem_key)
        elif heat_mode == 'ai_practical':
            score = (focused, ai_lane, own, len(sources), heat_val, len(readers), len(authors), len(identities), latest_created, problem_key)
        else:
            score = (focused, own, len(sources), heat_val, len(authors), len(readers), len(identities), latest_created, problem_key)
        entry['rank_reason'] = (f'定位栏目「{action_plan["pillar"]}」，复盘规则净调整 {adjustment:+d}，角度倾向 {angle_score:+d}，'
                                f'项目关注点{"命中" if focused else "未命中"}，'
                                f'{"有" if own else "无"}本号反馈，热度分 {heat_val}（权重：{heat_mode}）。'
                                '随后按来源、热度、作者、读者、不同依据数及最近收录时间比较，同分按题名排序。')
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
    if work_signals:
        result['work_signals'] = work_signals
    if filtered_signals:
        result['filtered_signals'] = filtered_signals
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


class DraftFromSignalRequest(BaseModel):
    problem: str = Field(min_length=1, max_length=200)
    title: str = Field(default='', max_length=200)
    hook: str = Field(default='', max_length=500)


def mount(app, database, project_settings, insert_run=None, persist=None):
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
        locked_now = False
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
                    locked_now = True
                    out = board(conn, project, day, settings)
                    break
            else:
                raise HTTPException(404, '找不到这个项目的候选问题')
        if locked_now:
            import notion_kb
            notion_kb.schedule_auto_sync_topics(database, project_settings, project)
        return out

    @app.post(path + '/create-draft', status_code=201)
    def create_draft_from_signal(project: ProjectId, request: DraftFromSignalRequest):
        if insert_run is None or persist is None:
            raise HTTPException(503, '当前环境未挂载成稿生成管线')
        import os
        from datetime import UTC
        import connections
        import workflow_engine

        locked_now = False
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            settings = project_settings(conn, project)
            day = datetime.now().date().isoformat()
            result = board(conn, project, day, settings)
            wanted = key(request.problem)
            entry = next((e for e in result['locked'] if key(e['problem']) == wanted), None)
            if entry is None:
                entry = next((e for e in result['candidates'] if key(e['problem']) == wanted), None)
                if entry is None:
                    raise HTTPException(404, '找不到对应的候选选题，请刷新选题库重试')
                conn.execute(
                    'INSERT INTO reader_signal_locks VALUES(?,?,?,?)',
                    (project, day, wanted, json.dumps(entry, ensure_ascii=False)),
                )
                conn.execute(
                    'DELETE FROM reader_signal_decisions WHERE project=? AND problem_key=?',
                    (project, wanted),
                )
                locked_now = True

            evidence_list = entry.get('evidence') or []
            materials = []
            for idx, ev in enumerate(evidence_list[:20], start=1):
                mat_title = (ev.get('source_label') or ev.get('problem') or entry['problem'])[:200]
                parts = [ev.get('quote') or '']
                if ev.get('one_liner') and ev.get('one_liner') not in parts:
                    parts.append(ev['one_liner'])
                if ev.get('body_excerpt') and ev.get('body_excerpt') not in parts:
                    parts.append(ev['body_excerpt'])
                mat_body = '\n\n'.join(p.strip() for p in parts if p and p.strip()) or mat_title
                mat = {
                    'id': idx,
                    'title': mat_title,
                    'body': mat_body[:20000],
                }
                if ev.get('author'):
                    mat['author'] = ev['author']
                if ev.get('source_url'):
                    mat['url'] = ev['source_url']
                materials.append(mat)
            if not materials:
                materials = [{'id': 1, 'title': entry['problem'][:200], 'body': entry.get('reason') or entry['problem']}]

            chosen_title = (request.title or '').strip() or entry['problem']
            chosen_hook = (request.hook or '').strip() or entry.get('hook', '')
            cfg = {**settings, 'project_id': project, 'format': 'signals', 'filename': f'选题成稿 · {chosen_title[:80]}'}

        # Run draft generation outside write lock so model latency never blocks SQLite
        cleaned = workflow_engine.clean(materials, cfg)
        analyzed = workflow_engine.analyze(materials, cleaned, {**cfg, 'analysis_engine': 'evidence'})
        all_ids = [m['id'] for m in materials]
        topic_obj = {
            'key': 'signal-1',
            'id': all_ids[0],
            'ids': all_ids,
            'title': chosen_title,
            'reason': entry.get('reason') or '四维读者信号与作品证据聚合选题',
        }
        if chosen_hook:
            topic_obj['hook'] = chosen_hook
        if entry.get('payoff'):
            topic_obj['payoff'] = entry['payoff']

        quotes = '\n'.join(
            f'- {m["title"]}：{m["body"][:400]}' for m in materials[:8]
        )
        audience = cfg.get('audience') or '目标受众读者'
        style = cfg.get('style') or '文章'
        used_engine = 'local'
        fallback_note = ''
        content = None
        if os.getenv('DM_MODEL_BASE_URL', '').strip() and os.getenv('DM_MODEL_NAME', '').strip():
            try:
                content = workflow_engine.draft(
                    topic_obj,
                    quotes,
                    audience,
                    style,
                    {**cfg, 'engine': 'model'},
                    connections.generate,
                )
                used_engine = 'model'
            except Exception as exc:
                import logging
                logging.getLogger(__name__).warning('选题一键成稿模型调用失败，已回退本地结构化草稿 (%s)', type(exc).__name__)
                fallback_note = '模型调用失败，已自动回退本地结构化草稿'
                content = None
        if not content:
            content = workflow_engine.draft(
                topic_obj,
                quotes,
                audience,
                style,
                {**cfg, 'engine': 'local'},
            )
            used_engine = 'local'

        references = '\n'.join(f'- {m["title"]}（素材 {m["id"]}）' for m in materials)
        full_draft = f'{content}\n\n来源：\n{references}\n'

        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            run = insert_run(conn, chosen_title[:100], cfg, materials)
            run['payload']['cleaned'] = cleaned
            run['payload'].update(analyzed)
            run['payload']['topic'] = topic_obj
            gen_meta = {'style': style, 'audience': audience, 'engine': used_engine, 'evidence': quotes}
            if fallback_note:
                gen_meta['fallback_note'] = fallback_note
            run['payload']['generation'] = gen_meta
            run['payload']['drafts'] = [full_draft]
            run['payload']['draft_updated'] = datetime.now(UTC).isoformat()
            run['stage'] = 5
            persist(conn, run)
            run_id = run['id']
            lock_row = conn.execute(
                'SELECT snapshot FROM reader_signal_locks WHERE project=? AND day=? AND problem_key=?',
                (project, day, wanted),
            ).fetchone()
            if lock_row:
                try:
                    snap = json.loads(lock_row['snapshot'] or '{}')
                except ValueError:
                    snap = {}
                if isinstance(snap, dict):
                    snap['run_id'] = run_id
                    conn.execute(
                        'UPDATE reader_signal_locks SET snapshot=? WHERE project=? AND day=? AND problem_key=?',
                        (json.dumps(snap, ensure_ascii=False), project, day, wanted),
                    )

        if locked_now:
            import notion_kb
            notion_kb.schedule_auto_sync_topics(database, project_settings, project)

        return {'run_id': run_id, 'title': chosen_title, 'engine': used_engine}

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
