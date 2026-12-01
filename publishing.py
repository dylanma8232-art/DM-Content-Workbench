"""Project publishing records and manual publisher portal handoffs."""

import hashlib
import json
import os
import re
import struct
from datetime import UTC, datetime, timedelta
from pathlib import PureWindowsPath
from statistics import median
from typing import Annotated, Literal
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit
from uuid import UUID

from fastapi import File, Form, HTTPException, Path, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, HttpUrl, ValidationError

MAX_BYTES = 64 * 1024 * 1024
PLATFORMS = [
    {"id": "xiaohongshu", "name": "小红书", "url": "https://creator.xiaohongshu.com/publish/publish"},
    {"id": "bilibili", "name": "B站", "url": "https://member.bilibili.com/platform/upload/video/frame"},
    {"id": "douyin", "name": "抖音", "url": "https://creator.douyin.com/creator-micro/content/upload"},
    {"id": "instagram", "name": "Instagram", "url": "https://www.instagram.com/"},
    {"id": "tiktok", "name": "TikTok", "url": "https://www.tiktok.com/tiktokstudio/upload"},
    {"id": "x", "name": "X", "url": "https://x.com/compose/post"},
]
for platform in PLATFORMS:
    platform['assisted_fill'] = platform['id'] in {'bilibili', 'xiaohongshu'}
PLATFORM_IDS = {platform['id'] for platform in PLATFORMS}
PLATFORM_LABELS = {p['id']: p['name'] for p in PLATFORMS} | {
    'weixin': '微信视频号', 'channels': '微信视频号', 'youtube': 'YouTube', 'kuaishou': '快手', 'threads': 'Threads',
}
LINK_FRIENDLY_PLATFORMS = {'bilibili', 'x', 'youtube'}
LEAD_GEN_TERMS = (
    '微信号', '加微', '加V', '加v', '+V', '+v', '私信我', '私信领', '私信发',
    '评论区扣', '评论区领', '去主页看', '主页置顶', '个人简介领', '扫码领',
)
URL_RE = re.compile(r'https?://\S+|(?<![@\w])(?:[a-z0-9-]+\.)+(?:com|cn|net|org|io|ai|me|cc|tv)(?:/\S*)?', re.I)
HASHTAG_RE = re.compile(r'#([^\s#]{1,40})')
MD_SECTION_ALIASES = {
    '小红书': 'xiaohongshu', 'xhs': 'xiaohongshu', 'xiaohongshu': 'xiaohongshu',
    'b站': 'bilibili', 'bilibili': 'bilibili', '哔哩哔哩': 'bilibili',
    '抖音': 'douyin', 'douyin': 'douyin',
    'x': 'x', 'twitter': 'x', '推特': 'x',
    'instagram': 'instagram', 'ig': 'instagram', 'ins': 'instagram',
    'tiktok': 'tiktok',
    '视频号': 'weixin', '微信视频号': 'weixin', 'weixin': 'weixin', 'channels': 'weixin',
    'youtube': 'youtube', '油管': 'youtube',
    'threads': 'threads', '快手': 'kuaishou', 'kuaishou': 'kuaishou',
}
Identifier = Annotated[int, Path(ge=1, le=2**63 - 1)]
OptionalSource = Annotated[int | None, Form(ge=1, le=2**63 - 1)]


def inspect_mp4_faststart(data: bytes, name: str = '') -> dict | None:
    """Check ISO BMFF / MP4 / MOV top-level atoms for faststart (moov ahead of mdat)."""
    lower = name.lower()
    is_mp4_ext = lower.endswith(('.mp4', '.mov', '.m4v'))
    has_ftyp = len(data) >= 8 and data[4:8] in {b'ftyp', b'moov', b'mdat', b'wide', b'free'}
    if not is_mp4_ext and not has_ftyp:
        return None
    offset = 0
    total = len(data)
    atoms = {}
    while offset + 8 <= total:
        size, atom = struct.unpack('>I4s', data[offset:offset + 8])
        atom_name = atom.decode('latin1', errors='replace')
        header_len = 8
        if size == 1:
            if offset + 16 > total:
                break
            size = struct.unpack('>Q', data[offset + 8:offset + 16])[0]
            header_len = 16
        elif size == 0:
            atoms.setdefault(atom_name, offset)
            break
        if size < header_len:
            break
        atoms.setdefault(atom_name, offset)
        offset += size
    if 'moov' not in atoms and 'mdat' not in atoms:
        return None
    moov = atoms.get('moov')
    mdat = atoms.get('mdat')
    faststart = bool(moov is not None and (mdat is None or moov < mdat))
    warning = ''
    if moov is None and mdat is not None:
        warning = '未检测到完整 moov 视频流索引头（或文件被截断），平台上传易报「无视频流信息」'
    elif moov is not None and mdat is not None and mdat < moov:
        warning = (
            '视频未开启 faststart（mdat 位于 moov 之前），小红书易报「无视频流信息」、抖音易卡在上传解析；'
            '建议先执行：ffmpeg -i input.mp4 -c copy -movflags +faststart output.mp4'
        )
    return {
        'name': name,
        'faststart': faststart,
        'moov_offset': moov,
        'mdat_offset': mdat,
        'warning': warning,
    }


def x_weighted_length(text: str) -> int:
    cleaned = re.sub(r'https?://\S+', lambda _: 'x' * 23, text or '')
    return sum(2 if ord(ch) > 0x10FF else 1 for ch in cleaned)


def build_utm_links(base_url: str, campaign: str = '', platforms: list[str] | None = None) -> list[dict]:
    raw = (base_url or '').strip()
    if not raw:
        return []
    parsed = urlsplit(raw)
    if parsed.scheme not in {'http', 'https'} or not parsed.netloc:
        return []
    slug = re.sub(r'[^\w\u4e00-\u9fff-]+', '-', (campaign or 'post').strip()).strip('-')[:60] or 'post'
    chosen = platforms or ['bilibili', 'x', 'xiaohongshu', 'douyin']
    results = []
    seen = set()
    for pid in chosen:
        key = MD_SECTION_ALIASES.get(pid.lower(), pid.lower())
        if key in seen:
            continue
        seen.add(key)
        label = PLATFORM_LABELS.get(key, pid)
        if key in LINK_FRIENDLY_PLATFORMS:
            query = dict(parse_qsl(parsed.query, keep_blank_values=True))
            query['utm_source'] = key
            query.setdefault('utm_medium', 'social')
            query['utm_campaign'] = slug
            built = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query), parsed.fragment))
            results.append({
                'platform': key,
                'name': label,
                'allow_link': True,
                'url': built,
                'tip': '可放在简介或置顶评论追踪来源转化',
            })
        else:
            results.append({
                'platform': key,
                'name': label,
                'allow_link': False,
                'url': '',
                'tip': '该平台禁放正文外链（不可点击或易触发限流），请勿粘贴网址',
            })
    return results


def parse_multiplatform_markdown(markdown: str) -> dict:
    """Parse structured multi-platform copy Markdown (# Title + ## Platform sections)."""
    text = (markdown or '').replace('\r\n', '\n').strip()
    if not text:
        return {'master_title': '', 'sections': []}
    master_title = ''
    first_h1 = re.search(r'^#\s+(.+)$', text, re.M)
    if first_h1:
        master_title = first_h1.group(1).strip()
    chunks = list(re.finditer(r'^##\s+([^\n]+)\n', text, re.M))
    sections = []
    for idx, match in enumerate(chunks):
        heading = match.group(1).strip()
        start = match.end()
        end = chunks[idx + 1].start() if idx + 1 < len(chunks) else len(text)
        block = text[start:end].strip()
        norm_head = re.sub(r'[（(].*?[)）]|\s+', '', heading).lower()
        platform = None
        for alias, pid in MD_SECTION_ALIASES.items():
            if norm_head == alias or norm_head.startswith(alias):
                platform = pid
                break
        if not platform or not block:
            continue
        lines = [line.rstrip() for line in block.split('\n')]
        sec_title = ''
        body_lines = []
        for line in lines:
            stripped = line.strip()
            t_match = re.match(r'^(?:\*\*)?(?:标题|短标题|Title)(?:\*\*)?\s*[：:]\s*(.+)$', stripped, re.I)
            b_match = re.match(r'^(?:\*\*)?(?:正文|简介|配文|内容|Body|Description)(?:\*\*)?\s*[：:]\s*(.*)$', stripped, re.I)
            if t_match and not sec_title:
                sec_title = t_match.group(1).strip()
            elif b_match:
                if b_match.group(1).strip():
                    body_lines.append(b_match.group(1).strip())
            else:
                body_lines.append(line)
        sec_body = '\n'.join(body_lines).strip()
        if not sec_title:
            non_empty = [ln.strip() for ln in body_lines if ln.strip()]
            sec_title = (master_title or (non_empty[0][:30] if non_empty else '')).strip()
        tags = HASHTAG_RE.findall(sec_body)
        sections.append({
            'platform': platform,
            'name': PLATFORM_LABELS.get(platform, heading),
            'supported_target': platform in PLATFORM_IDS,
            'title': sec_title,
            'body': sec_body,
            'tags': tags,
        })
    return {'master_title': master_title, 'sections': sections}


def validate_publish_payload(
    title: str,
    body: str,
    platforms: list[str] | None = None,
    *,
    asset_names: list[str] | None = None,
    mp4_checks: list[dict] | None = None,
    utm_base_url: str = '',
    utm_campaign: str = '',
) -> dict:
    title = (title or '').strip()
    body = (body or '').strip()
    chosen = []
    for item in platforms or []:
        pid = MD_SECTION_ALIASES.get(str(item).strip().lower(), str(item).strip().lower())
        if pid and pid not in chosen:
            chosen.append(pid)
    if not chosen:
        chosen = ['xiaohongshu', 'bilibili', 'douyin', 'x']

    combined = f'{title}\n{body}'.strip()
    has_url = bool(URL_RE.search(body))
    lead_hits = [term for term in LEAD_GEN_TERMS if term.lower() in combined.lower()]
    hashtags = HASHTAG_RE.findall(body)
    platform_checks = []

    for pid in chosen:
        errors = []
        warnings = []
        tips = []
        label = PLATFORM_LABELS.get(pid, pid)
        if not title:
            errors.append('标题不能为空')
        if not body:
            errors.append('正文不能为空')

        if pid == 'xiaohongshu':
            if len(title) > 20:
                errors.append(f'小红书标题最多 20 字（当前 {len(title)} 字）')
            if len(body) > 1000:
                errors.append(f'小红书正文最多 1000 字（当前 {len(body)} 字）')
            if has_url:
                warnings.append('小红书严禁正文带外链，极易触发「仅自己可见」或限流')
            if lead_hits:
                warnings.append(f'检测到站外导流高危词（{"、".join(lead_hits[:4])}），小红书易判违规限流')
            tips.append('建议配 3:4 竖版封面（1536×2048，上下留安全边距）；国内平台建议人工核对后手点发布')
        elif pid == 'douyin':
            if len(title) > 30:
                errors.append(f'抖音标题建议不超过 30 字（当前 {len(title)} 字）')
            if len(hashtags) > 5:
                warnings.append(f'抖音最多有效识别 5 个 #话题标签（当前 {len(hashtags)} 个）')
            if has_url:
                warnings.append('抖音正文网址不可点击且易影响推荐')
            if lead_hits:
                warnings.append(f'检测到私域导流敏感词（{"、".join(lead_hits[:4])}），易触发审核限流')
            tips.append('建议同时准备 3:4 竖版与 4:3 横版封面；最后一步由人工确认发布')
        elif pid == 'bilibili':
            if len(title) > 80:
                errors.append(f'B站标题最多 80 字（当前 {len(title)} 字）')
            if len(body) > 2000:
                errors.append(f'B站简介最多 2000 字（当前 {len(body)} 字）')
            if len(hashtags) > 10:
                warnings.append(f'B站话题标签建议不超过 10 个（当前 {len(hashtags)} 个）')
            tips.append('B站简介与置顶评论可放带 utm_source=bilibili 的追踪链接；封面建议 4:3 或 16:9 横版')
        elif pid == 'x':
            weight = x_weighted_length(body if body.startswith(title) else combined)
            if weight > 280:
                warnings.append(f'X 单条推文权重上限 280（当前权重 {weight}，中文计 2、链接计 23），非蓝标长文需精简或拆成 Thread 串推')
            tips.append('X 支持直接附带 utm_source=x 追踪外链')
        elif pid == 'instagram':
            if len(body) > 2200:
                errors.append(f'Instagram 配文最多 2200 字（当前 {len(body)} 字）')
            if len(hashtags) > 30:
                errors.append(f'Instagram 最多允许 30 个 #标签（当前 {len(hashtags)} 个）')
            if has_url:
                warnings.append('Instagram 贴文内网址不可点击，外链请放在主页 Bio')
        elif pid == 'tiktok':
            if len(body) > 2200:
                errors.append(f'TikTok 配文最多 2200 字（当前 {len(body)} 字）')
            if len(hashtags) > 8:
                warnings.append(f'TikTok 建议精选 3–6 个垂直标签（当前 {len(hashtags)} 个）')
            if lead_hits:
                warnings.append(f'检测到导流词（{"、".join(lead_hits[:4])}），注意社区规范')
        elif pid == 'weixin':
            if title and not 6 <= len(title) <= 16:
                errors.append(f'微信视频号短标题须在 6–16 字之间（当前 {len(title)} 字）')
            if has_url or lead_hits:
                warnings.append('视频号严查外链与私域导流词，请保持正文干净')
        elif pid == 'youtube':
            if len(title) > 100:
                errors.append(f'YouTube 标题最多 100 字（当前 {len(title)} 字）')
            if '<' in combined or '>' in combined:
                errors.append('YouTube 标题与简介严禁包含尖括号 < 或 >，后台会直接报错拒绝保存')
            tips.append('YouTube 简介允许放带 utm_source=youtube 的完整外链与章节时间戳')
        elif pid == 'threads':
            if len(body) > 500:
                errors.append(f'Threads 正文最多 500 字（当前 {len(body)} 字）')
            if len(hashtags) > 1:
                warnings.append(f'Threads 每条仅支持 1 个话题标签（当前 {len(hashtags)} 个）')

        status = 'error' if errors else ('warn' if warnings else 'pass')
        platform_checks.append({
            'platform': pid,
            'name': label,
            'status': status,
            'title_length': len(title),
            'body_length': len(body),
            'hashtag_count': len(hashtags),
            'x_weight': x_weighted_length(combined) if pid == 'x' else None,
            'errors': errors,
            'warnings': warnings,
            'tips': tips,
        })

    names = [str(n) for n in (asset_names or []) if n]
    lower_names = [n.lower() for n in names]
    has_image = any(n.endswith(('.png', '.jpg', '.jpeg', '.webp', '.svg')) for n in lower_names)
    has_vertical = any(k in n for n in lower_names for k in ('3x4', '3-4', '3_4', '9x16', 'vertical', '竖'))
    has_horizontal = any(k in n for n in lower_names for k in ('4x3', '4-3', '16x9', 'horizontal', '横'))
    needs_vertical = any(p in {'xiaohongshu', 'douyin', 'instagram', 'tiktok', 'weixin'} for p in chosen)
    needs_horizontal = any(p in {'bilibili', 'youtube', 'douyin'} for p in chosen)
    cover_checklist = {
        'has_image_asset': has_image,
        'vertical_3x4_ready': has_vertical,
        'horizontal_4x3_ready': has_horizontal,
        'recommendations': [
            item for item in [
                '建议准备 3:4 竖版封面（1536×2048，适配小红书/抖音/Reels/TikTok，重要文字避开上下裁切区）' if needs_vertical and not has_vertical else '',
                '建议准备 4:3 或 16:9 横版封面（适配 B站/YouTube 及抖音横屏推荐流）' if needs_horizontal and not has_horizontal else '',
            ] if item
        ],
    }

    asset_checks = [chk for chk in (mp4_checks or []) if chk]
    overall = 'error' if any(p['status'] == 'error' for p in platform_checks) else (
        'warn' if any(p['status'] == 'warn' for p in platform_checks) or any(not c.get('faststart', True) for c in asset_checks) else 'pass'
    )
    return {
        'overall': overall,
        'platform_checks': platform_checks,
        'asset_checks': asset_checks,
        'cover_checklist': cover_checklist,
        'utm_links': build_utm_links(utm_base_url, utm_campaign or title, chosen),
    }


def compute_weekly_review(conn, project: int, days: int = 7) -> dict:
    """Aggregate post-publish Day 1/3/7 cohort performance and platform insights without fabricating deltas."""
    days = max(1, min(int(days or 7), 90))
    now = datetime.now(UTC)
    cutoff = (now - timedelta(days=days)).isoformat()
    posts = load_posts(conn, project)

    # Index published targets per (platform, account) chronologically for previous-work cohort comparison
    history_by_acct: dict[tuple[str, str], list[tuple[str, int, list[dict]]]] = {}
    for post in reversed(posts):
        for target in post['targets']:
            if target['status'] != 'published':
                continue
            pub_at = (target.get('review') or {}).get('published_at') or ''
            history_by_acct.setdefault((target['platform'], target['account']), []).append(
                (pub_at, post['id'], target.get('metrics') or [])
            )

    def sample_near_hours(metrics: list[dict], pub_iso: str, hours: int) -> dict | None:
        if not pub_iso or not metrics:
            return None
        pub_dt = datetime.fromisoformat(pub_iso)
        candidates = []
        for m in metrics:
            age_h = (datetime.fromisoformat(m['sampled']) - pub_dt).total_seconds() / 3600
            if hours * 0.65 <= age_h <= hours * 1.45:
                candidates.append((abs(age_h - hours), age_h, m))
        if not candidates:
            return None
        candidates.sort(key=lambda item: item[0])
        _, age_h, best = candidates[0]
        views = best['views']
        eng = best['engagements']
        return {
            'hours': round(age_h, 1),
            'views': views,
            'engagements': eng,
            'engagement_rate': round(eng / views * 100, 2) if views > 0 else 0.0,
        }

    platform_totals: dict[str, dict] = {}
    due_checkpoints = []
    episodes = []

    for post in posts:
        pub_targets = [t for t in post['targets'] if t['status'] == 'published']
        if not pub_targets:
            continue
        post_pub_times = [t['review']['published_at'] for t in pub_targets if (t.get('review') or {}).get('published_at')]
        newest_pub = max(post_pub_times, default='')
        in_window = (not newest_pub) or newest_pub >= cutoff

        ep_views = 0
        ep_eng = 0
        target_summaries = []
        for target in pub_targets:
            metrics = target.get('metrics') or []
            latest = metrics[-1] if metrics else None
            pub_iso = (target.get('review') or {}).get('published_at') or ''
            label = PLATFORM_LABELS.get(target['platform'], target['platform'])

            if pub_iso:
                pub_dt = datetime.fromisoformat(pub_iso)
                ages = [(datetime.fromisoformat(m['sampled']) - pub_dt).total_seconds() / 3600 for m in metrics]
                missing_days = []
                for checkpoint_h, tag in ((24, '第 1 天'), (72, '第 3 天'), (168, '第 7 天')):
                    if now >= pub_dt + timedelta(hours=checkpoint_h) and not any(checkpoint_h * 0.75 <= a <= checkpoint_h * 1.35 for a in ages):
                        missing_days.append(tag)
                if missing_days:
                    due_checkpoints.append({
                        'post_id': post['id'],
                        'target_id': target['id'],
                        'title': post['title'],
                        'platform': target['platform'],
                        'platform_name': label,
                        'account': target['account'],
                        'missing': missing_days,
                    })

            if latest:
                v = int(latest['views'])
                e = int(latest['engagements'])
                ep_views += v
                ep_eng += e
                if in_window:
                    bucket = platform_totals.setdefault(target['platform'], {
                        'platform': target['platform'],
                        'name': label,
                        'works': 0,
                        'views': 0,
                        'engagements': 0,
                    })
                    bucket['works'] += 1
                    bucket['views'] += v
                    bucket['engagements'] += e

            # Compare with immediately preceding work on same (platform, account)
            vs_prev_pct = None
            acct_hist = history_by_acct.get((target['platform'], target['account']), [])
            idx = next((i for i, (_, pid, _) in enumerate(acct_hist) if pid == post['id']), -1)
            if idx > 0 and latest:
                prev_pub, _, prev_metrics = acct_hist[idx - 1]
                if pub_iso and prev_pub and prev_metrics:
                    cur_age_h = max(1.0, (datetime.fromisoformat(latest['sampled']) - datetime.fromisoformat(pub_iso)).total_seconds() / 3600)
                    prev_near = sample_near_hours(prev_metrics, prev_pub, int(round(cur_age_h)))
                    prev_ref = prev_near['views'] if prev_near else prev_metrics[-1]['views']
                    if prev_ref > 0:
                        vs_prev_pct = round((latest['views'] - prev_ref) / prev_ref * 100, 1)
                elif prev_metrics and prev_metrics[-1]['views'] > 0:
                    vs_prev_pct = round((latest['views'] - prev_metrics[-1]['views']) / prev_metrics[-1]['views'] * 100, 1)

            target_summaries.append({
                'target_id': target['id'],
                'platform': target['platform'],
                'platform_name': label,
                'account': target['account'],
                'sample_count': len(metrics),
                'honest_single_sample': len(metrics) == 1,
                'latest_views': latest['views'] if latest else None,
                'latest_engagements': latest['engagements'] if latest else None,
                'engagement_rate': round(latest['engagements'] / latest['views'] * 100, 2) if latest and latest['views'] > 0 else None,
                'day1': sample_near_hours(metrics, pub_iso, 24),
                'day3': sample_near_hours(metrics, pub_iso, 72),
                'day7': sample_near_hours(metrics, pub_iso, 168),
                'vs_prev_views_pct': vs_prev_pct,
                'decision': (target.get('review') or {}).get('decision'),
            })

        if in_window:
            episodes.append({
                'post_id': post['id'],
                'title': post['title'],
                'published_at': newest_pub,
                'total_views': ep_views,
                'total_engagements': ep_eng,
                'engagement_rate': round(ep_eng / ep_views * 100, 2) if ep_views > 0 else None,
                'targets': target_summaries,
            })

    total_views = sum(item['views'] for item in platform_totals.values())
    total_eng = sum(item['engagements'] for item in platform_totals.values())
    by_platform = []
    for item in sorted(platform_totals.values(), key=lambda x: x['views'], reverse=True):
        v = item['views']
        e = item['engagements']
        by_platform.append({
            **item,
            'engagement_rate': round(e / v * 100, 2) if v > 0 else 0.0,
            'share_pct': round(v / total_views * 100, 1) if total_views > 0 else 0.0,
        })

    best_views = by_platform[0] if by_platform and by_platform[0]['views'] > 0 else None
    with_views = [p for p in by_platform if p['views'] >= 10] or [p for p in by_platform if p['views'] > 0]
    best_eng = max(with_views, key=lambda p: p['engagement_rate']) if with_views else None

    insight = ''
    if best_views and best_eng:
        if best_views['platform'] != best_eng['platform']:
            insight = (
                f"近 {days} 天播放最高在{best_views['name']}（占 {best_views['share_pct']}%），"
                f"但互动率最高在{best_eng['name']}（{best_eng['engagement_rate']}%）——"
                f"拉公域曝光与沉淀高意向受众适合分平台侧重。"
            )
        else:
            insight = (
                f"近 {days} 天{best_views['name']}同时拿下最高播放（占 {best_views['share_pct']}%）"
                f"与最高互动率（{best_eng['engagement_rate']}%），是当前核心基本盘。"
            )
    elif episodes:
        insight = '已确认发布作品尚无播放与互动采样，建议在发布后第 1、3、7 天回填作品表现。'
    else:
        insight = f'近 {days} 天暂无已确认发布的作品记录。'

    return {
        'days': days,
        'published_posts': len(episodes),
        'total_views': total_views,
        'total_engagements': total_eng,
        'overall_engagement_rate': round(total_eng / total_views * 100, 2) if total_views > 0 else None,
        'by_platform': by_platform,
        'best_views_platform': best_views,
        'best_engagement_platform': best_eng,
        'insight': insight,
        'due_checkpoints': due_checkpoints[:12],
        'episodes': episodes[:15],
    }


def initialize(conn):
    conn.execute('''CREATE TABLE IF NOT EXISTS publishing_posts (
        id INTEGER PRIMARY KEY, project_id INTEGER NOT NULL, request_id TEXT NOT NULL,
        fingerprint TEXT NOT NULL, title TEXT NOT NULL, body TEXT NOT NULL,
        run_id INTEGER, version INTEGER, UNIQUE(project_id, request_id))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS publishing_assets (
        id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, name TEXT NOT NULL, data BLOB NOT NULL)''')
    conn.execute('CREATE INDEX IF NOT EXISTS publishing_assets_post ON publishing_assets(post_id)')
    conn.execute('''CREATE TABLE IF NOT EXISTS publishing_targets (
        id INTEGER PRIMARY KEY, post_id INTEGER NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','failed','published')),
        url TEXT NOT NULL DEFAULT '', UNIQUE(post_id, platform, account))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS publication_metrics (
        target_id INTEGER NOT NULL, sampled TEXT NOT NULL, views INTEGER NOT NULL,
        engagements INTEGER NOT NULL, source TEXT NOT NULL, PRIMARY KEY(target_id,sampled))''')
    conn.execute('''CREATE TABLE IF NOT EXISTS publication_reviews (
        target_id INTEGER PRIMARY KEY, published_at TEXT, decision TEXT, note TEXT, reviewed_at TEXT)''')


def editorial_reviews(conn, run):
    params = [run['project_id']]
    condition = ''
    if run['stage'] != 3:
        condition = '''AND p.run_id IN (WITH RECURSIVE family(id) AS (
            SELECT ? UNION SELECT v.variant_id FROM variant_requests v JOIN family ON family.id=v.source_id
            UNION SELECT v.source_id FROM variant_requests v JOIN family ON family.id=v.variant_id)
            SELECT id FROM family)'''
        params.append(run['id'])
    rows = conn.execute(f'''SELECT p.title,p.version,t.platform,t.account,t.url,r.decision,r.note,r.reviewed_at
        FROM publication_reviews r JOIN publishing_targets t ON t.id=r.target_id
        JOIN publishing_posts p ON p.id=t.post_id WHERE p.project_id=? AND r.decision IS NOT NULL
        {condition} ORDER BY r.reviewed_at DESC LIMIT 20''', params)
    return [dict(row) for row in rows]


def load_posts(conn, project, post_id=None, *, ids=None):
    condition = 'p.project_id=?'
    params = (project,)
    if ids is not None:
        if not ids:
            return []
        condition += ' AND p.id IN (' + ','.join('?' for _ in ids) + ')'
        params += tuple(ids)
    if post_id is not None:
        condition += ' AND p.id=?'
        params += (post_id,)
    posts = {row['id']: dict(row, assets=[], targets=[]) for row in conn.execute(
        f'''SELECT p.id,p.title,p.body,p.run_id,p.version,json_extract(r.payload,'$.topic.brief') AS brief
            FROM publishing_posts p LEFT JOIN runs r ON r.id=p.run_id AND r.project_id=p.project_id
            WHERE {condition} ORDER BY p.id DESC''', params)}
    for key, columns in [('assets', 'c.id,c.name'), ('targets', 'c.id,c.platform,c.account,c.status,c.url')]:
        for row in conn.execute(f'''SELECT c.post_id,{columns} FROM publishing_{key} c
                JOIN publishing_posts p ON p.id=c.post_id WHERE {condition} ORDER BY c.id''', params):
            child = dict(row)
            posts[child.pop('post_id')][key].append(child)
    measurements = {}
    for row in conn.execute(f'''SELECT m.* FROM publication_metrics m JOIN publishing_targets t ON t.id=m.target_id
            JOIN publishing_posts p ON p.id=t.post_id WHERE {condition} ORDER BY m.sampled''', params):
        measurements.setdefault(row['target_id'], []).append(dict(row))
    for post in posts.values():
        post['brief'] = json.loads(post['brief'] or '{}')
        for target in post['targets']:
            target['metrics'] = measurements.get(target['id'], [])
            review = conn.execute('SELECT * FROM publication_reviews WHERE target_id=?', (target['id'],)).fetchone()
            if not review:
                continue
            target['review'] = dict(review)
            published = datetime.fromisoformat(review['published_at']) if review['published_at'] else None
            if not published:
                continue
            ages = [(datetime.fromisoformat(m['sampled'])-published).total_seconds()/3600 for m in target['metrics']]
            target['due_windows'] = [hours for hours in (24,168) if datetime.now(UTC)>=published+timedelta(hours=hours)
                                     and not any(hours <= age <= hours*1.25 for age in ages)]
            if ages and ages[-1] > 0:
                age = ages[-1]*3600
                target['comparison'] = dict(conn.execute('''WITH samples AS (
                    SELECT m.views,m.engagements,row_number() OVER (PARTITION BY m.target_id ORDER BY
                    abs((unixepoch(m.sampled)-unixepoch(r.published_at))-?)) AS pos
                    FROM publication_metrics m JOIN publication_reviews r ON r.target_id=m.target_id
                    JOIN publishing_targets t ON t.id=m.target_id JOIN publishing_posts p ON p.id=t.post_id
                    WHERE p.project_id=? AND t.platform=? AND t.account=? AND t.id<>? AND r.published_at<?
                    AND unixepoch(m.sampled)-unixepoch(r.published_at) BETWEEN ? AND ?)
                    SELECT count(*) AS works,round(avg(views)) AS views,round(avg(engagements)) AS engagements
                    FROM samples WHERE pos=1''',(age,project,target['platform'],target['account'],target['id'],
                    review['published_at'],age*.8,age*1.2)).fetchone())
                minute = int(age // 60)
                peers = conn.execute('''WITH samples AS (
                    SELECT m.views,m.engagements,m.target_id,row_number() OVER (PARTITION BY m.target_id
                    ORDER BY abs(unixepoch(m.sampled)-unixepoch(r.published_at)-?),m.sampled) AS pos
                    FROM publication_metrics m JOIN publication_reviews r ON r.target_id=m.target_id
                    JOIN publishing_targets t ON t.id=m.target_id JOIN publishing_posts p ON p.id=t.post_id
                    WHERE p.project_id=? AND t.platform=? AND t.account=? AND t.status='published' AND r.published_at<?
                    AND unixepoch(m.sampled)-unixepoch(r.published_at) BETWEEN ? AND ?)
                    SELECT views,engagements FROM samples WHERE pos=1 ORDER BY views,target_id''',
                    (age,project,target['platform'],target['account'],review['published_at'],minute*60,minute*60+59)).fetchall()
                def medians(rows):
                    return {field: median(row[field] for row in rows) for field in ('views','engagements')} if rows else None
                target['same_age'] = dict(minutes=minute, works=len(peers), median=medians(peers),
                                          without_highest=medians(peers[:-1]))
    return list(posts.values())


def parse_targets(raw):
    try:
        values = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, '无法解析发布目标') from exc
    if not isinstance(values, list) or not values:
        raise HTTPException(422, '请选择发布平台和账号')
    targets = []
    for item in values:
        if not isinstance(item, dict):
            raise HTTPException(422, '发布目标格式错误')
        platform, account = item.get('platform'), item.get('account')
        if not isinstance(platform, str) or platform not in PLATFORM_IDS:
            raise HTTPException(422, '不支持的发布平台')
        if not isinstance(account, str) or not 1 <= len(account.strip()) <= 100:
            raise HTTPException(422, '请输入有效的账号名称')
        targets.append((platform, account.strip()))
    if len(set(targets)) != len(targets):
        raise HTTPException(422, '平台账号重复')
    return targets


def check_source(conn, project, run_id, version, title, body):
    if run_id is None and version is None:
        return
    if run_id is None or version is None:
        raise HTTPException(422, '请选择稿件及版本')
    row = conn.execute('SELECT payload FROM runs WHERE project_id=? AND id=? AND stage=5',
                       (project, run_id)).fetchone()
    if not row:
        raise HTTPException(404, '项目内找不到该稿件')
    data = json.loads(row['payload'])
    decision = next((r['decision'] for r in reversed(data.get('reviews', [])) if r['version'] == version), None)
    drafts = data.get('drafts', [])
    if not drafts or version != len(drafts) or decision != '通过':
        raise HTTPException(409, '请选择已审核通过的最新稿件版本')
    source = drafts[version - 1]
    source_title = source.strip().split('\n', 1)[0].lstrip('#').strip()
    if body != source or title != source_title:
        raise HTTPException(409, '关联稿件内容已改动，请返回成稿库保存新版本并重新审核，或取消关联按独立内容准备发布')


class Confirmation(BaseModel):
    published_at: datetime | None = None
    status: Literal['published', 'failed', 'pending']
    url: str = Field(default='', max_length=2083)


class Measurement(BaseModel):
    sampled: datetime
    views: int = Field(ge=0, le=10**12)
    engagements: int = Field(ge=0, le=10**12)
    source: str = Field(min_length=1, max_length=200)


class EditorialReview(BaseModel):
    decision: Literal['继续做','换角度','暂缓','样本不足']
    note: str = Field(min_length=1,max_length=1000)


def work_url(value):
    try:
        parsed = HttpUrl(value)
        if (value.lower().startswith('https://') and parsed.scheme == 'https' and parsed.host
                and not any(c.isspace() or c == '\\' or ord(c) < 32 for c in value)
                and not parsed.username and not parsed.password):
            return str(parsed)
    except ValidationError:
        pass
    raise HTTPException(422, '请填写有效的 HTTPS 作品链接')


def mount_publishing(app, database, project_settings):
    base = '/api/projects/{project}/publishing'

    @app.middleware('http')
    async def publishing_origin(request: Request, call_next):
        if request.method == 'POST' and re.fullmatch(r'/api/projects/[^/]+/publishing/?', request.url.path):
            origins = request.headers.getlist('origin')
            expected = {f'{request.url.scheme}://{request.url.netloc}'}
            extra_hosts = {h.strip().lower() for h in os.environ.get('DM_ALLOWED_HOSTS', '').split(',') if h.strip()}
            req_host = (request.url.hostname or '').lower()
            if '*' in extra_hosts or req_host in extra_hosts or request.url.netloc.lower() in extra_hosts:
                expected.add(f'https://{request.url.netloc}')
            if origins and (len(origins) != 1 or origins[0] not in expected):
                return JSONResponse({'detail': '请在当前工作台页面提交发布内容'}, status_code=403)
        return await call_next(request)

    @app.get(base)
    def listing(project: Identifier, offset: int = Query(0, ge=0), limit: int | None = Query(None, ge=1, le=100),
                target_id: int | None = Query(None, ge=1, le=2**63-1)):
        with database() as conn:
            conn.execute('BEGIN')
            project_settings(conn, project)
            if limit is not None:
                ordered = '''SELECT p.id FROM publishing_posts p
                    LEFT JOIN publishing_targets t ON t.post_id=p.id WHERE p.project_id=? GROUP BY p.id
                    ORDER BY MAX(t.status!='published') DESC, p.id DESC'''
                total = conn.execute('SELECT count(*) FROM publishing_posts WHERE project_id=?', (project,)).fetchone()[0]
                if target_id:
                    target = conn.execute(f'''SELECT position FROM (SELECT id, row_number() OVER () - 1 AS position
                        FROM ({ordered})) WHERE id=(SELECT post_id FROM publishing_targets WHERE id=?)''',
                        (project, target_id)).fetchone()
                    if target:
                        offset = target[0] // limit * limit
                offset = min(offset, max(0, (total-1)//limit*limit))
                ids = [row[0] for row in conn.execute(ordered + ' LIMIT ? OFFSET ?', (project,limit,offset))]
                posts = {post['id']:post for post in load_posts(conn, project, ids=ids)}
                accounts = conn.execute('''SELECT DISTINCT platform,account FROM publishing_targets t
                    JOIN publishing_posts p ON p.id=t.post_id WHERE p.project_id=?''', (project,))
                return {'platforms':PLATFORMS, 'posts':[posts[key] for key in ids], 'offset':offset,
                        'total':total, 'accounts':[dict(row) for row in accounts]}
            return {'platforms': PLATFORMS, 'posts': load_posts(conn, project)}

    @app.post(base)
    def create(project: Identifier, title: Annotated[str, Form(max_length=200)],
               body: Annotated[str, Form(max_length=1000000)], targets: Annotated[str, Form()],
               request_id: Annotated[UUID, Form()], run_id: OptionalSource = None,
               version: OptionalSource = None, files: Annotated[list[UploadFile] | None, File()] = None):
        if not title.strip() or not body.strip():
            raise HTTPException(422, '请填写标题和正文')
        destinations = parse_targets(targets)
        assets = []
        total = 0
        for file in files or []:
            name = PureWindowsPath(file.filename or '').name
            if not name or any(ord(c) < 32 for c in name):
                raise HTTPException(422, '附件文件名无效')
            data = file.file.read(MAX_BYTES - total + 1)
            total += len(data)
            if total > MAX_BYTES:
                raise HTTPException(413, '附件总大小超过 64 MiB')
            assets.append((name, data))
        manifest = [title, body, sorted(destinations), run_id, version,
                    [(name, hashlib.sha256(data).hexdigest()) for name, data in assets]]
        fingerprint = hashlib.sha256(json.dumps(manifest).encode()).hexdigest()
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            project_settings(conn, project)
            existing = conn.execute('SELECT id,fingerprint FROM publishing_posts WHERE project_id=? AND request_id=?',
                                    (project, str(request_id))).fetchone()
            if existing:
                if existing['fingerprint'] != fingerprint:
                    raise HTTPException(409, '请求编号已用于其他发布内容')
                return load_posts(conn, project, existing['id'])[0]
            check_source(conn, project, run_id, version, title, body)
            post_id = conn.execute('''INSERT INTO publishing_posts(project_id,request_id,fingerprint,title,body,run_id,version)
                VALUES(?,?,?,?,?,?,?)''', (project, str(request_id), fingerprint, title, body, run_id, version)).lastrowid
            conn.executemany('INSERT INTO publishing_assets(post_id,name,data) VALUES(?,?,?)',
                             ((post_id, name, data) for name, data in assets))
            conn.executemany('INSERT INTO publishing_targets(post_id,platform,account) VALUES(?,?,?)',
                             ((post_id, platform, account) for platform, account in destinations))
            return load_posts(conn, project, post_id)[0]

    @app.get(base + '/assets/{id}')
    def download(project: Identifier, id: Identifier):
        with database() as conn:
            row = conn.execute('''SELECT a.name,a.data FROM publishing_assets a JOIN publishing_posts p
                ON p.id=a.post_id WHERE p.project_id=? AND a.id=?''', (project, id)).fetchone()
            if not row:
                raise HTTPException(404, '项目内找不到该附件')
            return Response(row['data'], media_type='application/octet-stream', headers={
                'Content-Disposition': "attachment; filename*=UTF-8''" + quote(row['name'], safe=''),
                'X-Content-Type-Options': 'nosniff'})

    @app.put(base + '/targets/{id}/review')
    def review(project: Identifier, id: Identifier, form: EditorialReview):
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if not conn.execute('''SELECT 1 FROM publishing_targets t JOIN publishing_posts p ON t.post_id=p.id
                WHERE t.id=? AND p.project_id=? AND t.status='published' ''',(id,project)).fetchone():
                raise HTTPException(409,'请先确认本项目的作品已发布')
            if not form.note.strip():
                raise HTTPException(422,'请填写复盘依据')
            conn.execute('''INSERT INTO publication_reviews(target_id,decision,note,reviewed_at) VALUES(?,?,?,?)
                ON CONFLICT(target_id) DO UPDATE SET decision=excluded.decision,note=excluded.note,reviewed_at=excluded.reviewed_at''',
                (id,form.decision,form.note.strip(),datetime.now(UTC).isoformat()))
        return {'saved':True}

    @app.put(base + '/targets/{id}/metrics')
    def measure(project: Identifier, id: Identifier, form: Measurement):
        from datetime import UTC
        if form.sampled.tzinfo is None or not form.source.strip():
            raise HTTPException(422, '请提供带时区的采样时间及数据来源')
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            target = conn.execute('SELECT t.status FROM publishing_targets t JOIN publishing_posts p ON p.id=t.post_id WHERE t.id=? AND p.project_id=?', (id,project)).fetchone()
            if not target or target['status'] != 'published':
                raise HTTPException(409, '仅可为本项目已经确认发布的作品录入表现')
            conn.execute('INSERT OR REPLACE INTO publication_metrics VALUES(?,?,?,?,?)', (id,form.sampled.astimezone(UTC).isoformat(),form.views,form.engagements,form.source.strip()))
        return {'saved': True}

    @app.post(base + '/targets/{id}')
    def confirm(project: Identifier, id: Identifier, form: Confirmation):
        url = work_url(form.url) if form.status == 'published' else ''
        with database() as conn:
            conn.execute('BEGIN IMMEDIATE')
            row = conn.execute('''SELECT t.* FROM publishing_targets t JOIN publishing_posts p
                ON p.id=t.post_id WHERE p.project_id=? AND t.id=?''', (project, id)).fetchone()
            if not row:
                raise HTTPException(404, '项目内找不到该发布目标')
            if row['status'] == 'published' and (form.status != 'published' or url != row['url']):
                raise HTTPException(409, '该目标已确认发布')
            if form.status == 'published' and form.published_at is not None:
                if form.published_at.tzinfo is None or form.published_at > datetime.now(UTC):
                    raise HTTPException(422,'实际发布时间须带时区且不能在未来')
                conn.execute('''INSERT INTO publication_reviews(target_id,published_at) VALUES(?,?)
                    ON CONFLICT(target_id) DO UPDATE SET published_at=coalesce(publication_reviews.published_at,excluded.published_at)''',
                    (id,form.published_at.astimezone(UTC).isoformat()))
            conn.execute('UPDATE publishing_targets SET status=?,url=? WHERE id=?', (form.status, url, id))
            return {'id': id, 'platform': row['platform'], 'account': row['account'], 'status': form.status, 'url': url}

    class PublishValidationForm(BaseModel):
        title: str = Field(default='', max_length=500)
        body: str = Field(default='', max_length=1000000)
        platforms: list[str] = Field(default_factory=list, max_length=20)
        asset_names: list[str] = Field(default_factory=list, max_length=50)
        mp4_checks: list[dict] = Field(default_factory=list, max_length=20)
        post_id: int | None = Field(default=None, ge=1)
        utm_base_url: str = Field(default='', max_length=2083)
        utm_campaign: str = Field(default='', max_length=120)

    class ParseMarkdownForm(BaseModel):
        markdown: str = Field(default='', max_length=1000000)

    @app.post(base + '/validate')
    def preflight_validate(project: Identifier, form: PublishValidationForm):
        mp4_checks = list(form.mp4_checks or [])
        asset_names = list(form.asset_names or [])
        title = form.title
        body = form.body
        platforms = list(form.platforms or [])
        with database() as conn:
            project_settings(conn, project)
            if form.post_id is not None:
                post_row = conn.execute(
                    'SELECT id,title,body FROM publishing_posts WHERE project_id=? AND id=?',
                    (project, form.post_id),
                ).fetchone()
                if not post_row:
                    raise HTTPException(404, '项目内找不到该发布任务')
                if not title:
                    title = post_row['title']
                if not body:
                    body = post_row['body']
                if not platforms:
                    platforms = [
                        r['platform']
                        for r in conn.execute('SELECT platform FROM publishing_targets WHERE post_id=?', (form.post_id,))
                    ]
                for asset in conn.execute('SELECT name,data FROM publishing_assets WHERE post_id=? ORDER BY id', (form.post_id,)):
                    asset_names.append(asset['name'])
                    chk = inspect_mp4_faststart(asset['data'], asset['name'])
                    if chk:
                        mp4_checks.append(chk)
        return validate_publish_payload(
            title,
            body,
            platforms,
            asset_names=asset_names,
            mp4_checks=mp4_checks,
            utm_base_url=form.utm_base_url,
            utm_campaign=form.utm_campaign,
        )

    @app.post(base + '/parse-markdown')
    def parse_markdown_copy(project: Identifier, form: ParseMarkdownForm):
        with database() as conn:
            project_settings(conn, project)
        parsed = parse_multiplatform_markdown(form.markdown)
        for sec in parsed['sections']:
            check = validate_publish_payload(sec['title'], sec['body'], [sec['platform']])
            sec['validation'] = check['platform_checks'][0] if check['platform_checks'] else None
        return parsed

    @app.get(base + '/weekly-review')
    def weekly_review(project: Identifier, days: int = Query(7, ge=1, le=90)):
        with database() as conn:
            project_settings(conn, project)
            return compute_weekly_review(conn, project, days=days)
