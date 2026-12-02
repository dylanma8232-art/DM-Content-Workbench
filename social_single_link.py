"""Browser-free single-link readers for public X threads and Instagram posts/carousels.

Portions adapted from `nyanshiba/muse-tan` (`x_thread.py` and `instagram_media.py`, MIT License,
original `x-thread` plugin in `nyanshiba/harness-bonsai`). All network calls pass through the
workbench's bounded public HTTPS fetcher and optional local OCR pipeline; no credentials,
cookies, or anti-bot bypasses are used.
"""

import html as html_mod
import json
import re
import time
from urllib.parse import urlparse

from fastapi import HTTPException

import content_media

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
CDN_HOST = "cdn.syndication.twimg.com"
MAX_HOPS = 6
MAX_THREAD_POSTS = 40
MAX_QUOTES = 8
MAX_OCR_IMAGES = 6
OCR_DEADLINE_SECONDS = 12.0

REST_ID_RE = re.compile(r'\\?"rest_id\\?":\\?"(\d{15,20})\\?"')
CONVERSATION_RE = re.compile(r"conversationthread-(\d{15,20})")
FALLBACK_ID_RE = re.compile(r"\b[12]\d{18}\b")
TEXT_RE = re.compile(r'"text":"((?:[^"\\]|\\.)*)"')
EXPANDED_RE = re.compile(r'"expanded_url":"((?:[^"\\]|\\.)*)"[^{}]{0,240}?"url":"((?:[^"\\]|\\.)*)"')

IG_DISPLAY_URL_RE = re.compile(r'\\"display_url\\":\\"(https:[^"]+?)\\"')
IG_VIDEO_RE = re.compile(r'\\"is_video\\":(true|false)')
IG_IMG_RE = re.compile(r'class="EmbeddedMediaImage"[^>]*src="([^"]+)"')
IG_USER_RE = re.compile(
    r'class="UsernameText"[^>]*>([^<]+)<|\\?"username\\?":\\?"([A-Za-z0-9._]{1,30})\\?"'
)
IG_CAPTION_DIV_RE = re.compile(r'class="Caption"[^>]*>(.*?)</div>', re.S)
IG_CAPTION_JSON_RE = re.compile(
    r'\\"edge_media_to_caption\\":\{\\"edges\\":\[\{\\"node\\":\{\\"text\\":\\"((?:[^"\\]|\\.)*)\\"'
)
_WS_RE = re.compile(r"\s+")


def _norm(text: str) -> str:
    return _WS_RE.sub(" ", text or "").strip()


def _id_key(post_id: str) -> tuple[int, str]:
    return (len(post_id), post_id)


def _json_str(raw: str) -> str | None:
    try:
        val = json.loads(f'"{raw}"')
        return val if isinstance(val, str) else None
    except Exception:
        return None


def _links_of(payload: dict) -> list[dict]:
    out = []
    entities = (payload or {}).get("entities") or {}
    for entry in list(entities.get("urls") or []) + list(entities.get("media") or []):
        if not isinstance(entry, dict):
            continue
        expanded = entry.get("expanded_url") or entry.get("media_url_https")
        if entry.get("url") and expanded:
            out.append({"tco": str(entry["url"]), "url": str(expanded)})
    return out


def _photos_of(payload: dict) -> list[dict]:
    out = []
    for media in (payload or {}).get("mediaDetails") or []:
        if not isinstance(media, dict):
            continue
        mtype = str(media.get("type") or "")
        url = media.get("media_url_https")
        if mtype == "photo" and isinstance(url, str) and url.startswith("https://"):
            out.append({"type": "photo", "url": url})
    return out


def _expand_links(text: str, links: list[dict]) -> str:
    out = text or ""
    for link in sorted(links, key=lambda item: -len(item["tco"])):
        if link["tco"] in out:
            out = out.replace(link["tco"], link["url"])
    return out.strip()


def _to_tweet(payload: dict) -> dict:
    quoted = (payload or {}).get("quoted_tweet") or {}
    quotes = []
    if isinstance(quoted, dict) and quoted.get("id_str"):
        quotes.append(
            {
                "id": str(quoted["id_str"]),
                "author": ((quoted.get("user") or {}).get("screen_name") or "").strip(),
                "favorite_count": quoted.get("favorite_count")
                if isinstance(quoted.get("favorite_count"), int)
                else None,
                "text": str(quoted.get("text") or ""),
                "links": _links_of(quoted),
                "media": _photos_of(quoted),
            }
        )
    article = (payload or {}).get("article") or {}
    return {
        "id": str(payload["id_str"]),
        "author": ((payload.get("user") or {}).get("screen_name") or "").strip(),
        "created_at": payload.get("created_at"),
        "favorite_count": payload.get("favorite_count")
        if isinstance(payload.get("favorite_count"), int)
        else None,
        "conversation_count": payload.get("conversation_count")
        if isinstance(payload.get("conversation_count"), int)
        else None,
        "text": str(payload.get("text") or ""),
        "is_note": "note_tweet" in payload,
        "is_article": bool(article),
        "article_title": article.get("title") if isinstance(article, dict) else None,
        "article_preview": article.get("preview_text") if isinstance(article, dict) else None,
        "full_text": None,
        "parent": str(payload["in_reply_to_status_id_str"])
        if payload.get("in_reply_to_status_id_str")
        else None,
        "quotes": quotes,
        "links": _links_of(payload),
        "media": _photos_of(payload),
    }


def _candidates_in(page_html: str, known: set[str], min_id: str) -> list[str]:
    if not page_html:
        return []
    primary = REST_ID_RE.findall(page_html) + CONVERSATION_RE.findall(page_html)
    found = list(dict.fromkeys(primary))
    pool = found if found else list(dict.fromkeys(FALLBACK_ID_RE.findall(page_html)))
    return sorted(
        (cid for cid in pool if _id_key(cid) > _id_key(min_id) and cid not in known),
        key=_id_key,
    )[:24]


def _note_full_text(page_html: str, truncated: str) -> str | None:
    if not page_html:
        return None
    unescaped = page_html.replace('\\"', '"').replace("\\\\", "\\")
    texts = []
    for match in TEXT_RE.finditer(unescaped):
        val = _json_str(match.group(1))
        if val and len(val) > len(truncated) + 20:
            texts.append(val)
    if not texts:
        return None
    key = _norm(truncated)
    key = re.sub(r"\s*https?://t\.co/\w+\s*$", "", key, flags=re.I)
    key = re.sub(r"[…\.]{1,3}\s*$", "", key).strip()[:100]
    if not key:
        return None
    matches = [t for t in texts if _norm(t).startswith(key)]
    return max(matches, key=len) if matches else None


def _links_from_html(page_html: str) -> list[dict]:
    unescaped = (page_html or "").replace('\\"', '"').replace("\\\\", "\\")
    out, seen = [], set()
    for match in EXPANDED_RE.finditer(unescaped):
        url = _json_str(match.group(1))
        tco = _json_str(match.group(2))
        if url and tco and tco.startswith("https://t.co/") and tco not in seen:
            seen.add(tco)
            out.append({"tco": tco, "url": url})
    return out


def _extract_json_array(text: str, start: int) -> list | None:
    depth = 0
    in_str = False
    esc = False
    for idx in range(start, len(text)):
        ch = text[idx]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0:
                try:
                    parsed = json.loads(text[start : idx + 1])
                    return parsed if isinstance(parsed, list) else None
                except Exception:
                    return None
    return None


def _article_code_blocks(page_html: str) -> list[str]:
    unescaped = (page_html or "").replace('\\"', '"').replace("\\\\", "\\")
    codes = []
    for match in re.finditer(r'class="x-article-code\b', unescaped):
        pre_start = unescaped.find("<pre", match.start())
        if pre_start < 0:
            continue
        pre_end = unescaped.find("</pre>", pre_start)
        if pre_end < 0:
            continue
        raw_code = html_mod.unescape(re.sub(r"<[^>]+>", "", unescaped[pre_start:pre_end])).strip()
        if raw_code and raw_code not in codes:
            codes.append(raw_code)
    return codes


def _article_full_text(page_html: str, title: str | None, preview: str | None) -> str | None:
    if not page_html:
        return None
    unescaped = page_html.replace('\\"', '"').replace("\\\\", "\\")
    idx = unescaped.find('"content_state"')
    if idx < 0:
        return None
    bidx = unescaped.find('"blocks":', idx)
    if bidx < 0:
        return None
    start = unescaped.find("[", bidx)
    if start < 0:
        return None
    blocks = _extract_json_array(unescaped, start)
    if not blocks:
        return None
    parts = []
    for block in blocks[:1000]:
        if not isinstance(block, dict):
            continue
        btype = str(block.get("type") or "unstyled")
        text = str(block.get("text") or "")
        if btype == "atomic":
            parts.append(("atomic", None))
            continue
        if not text.strip():
            continue
        if btype.startswith("header"):
            parts.append(("text", "## " + text.strip()))
        elif btype == "ordered-list-item":
            parts.append(("text", "1. " + text.strip()))
        elif "list-item" in btype:
            parts.append(("text", "- " + text.strip()))
        elif btype == "blockquote":
            parts.append(("text", "> " + text.strip()))
        else:
            parts.append(("text", text.strip()))
    texts = [val for kind, val in parts if kind == "text"]
    if not texts:
        return None
    if preview:
        plain = re.sub(r"^(?:## |> |- |1\. )", "", "\n\n".join(texts), flags=re.M)
        if _norm(preview)[:30] not in _norm(plain):
            return None
    codes = _article_code_blocks(page_html)
    atomic_at = [i for i, (kind, _) in enumerate(parts) if kind == "atomic"]
    if len(codes) == 1 and atomic_at:
        parts[atomic_at[-1]] = ("text", f"```\n{codes[0]}\n```")
    elif codes:
        for code in codes:
            parts.append(("text", f"```\n{code}\n```"))
    body = "\n\n".join(val for kind, val in parts if kind == "text")
    if title and _norm(title) not in _norm(body):
        body = f"# {title.strip()}\n\n{body}"
    return body


def _ocr_media_urls(media_list: list[dict], *, max_images: int = MAX_OCR_IMAGES) -> list[dict]:
    """Run bounded local OCR on photo URLs without failing the import if OCR/network fails."""
    photo_urls = []
    seen = set()
    for item in media_list or []:
        url = item.get("url") if isinstance(item, dict) else None
        if isinstance(url, str) and url.startswith("https://") and item.get("type") in ("photo", "image", None):
            if url not in seen:
                seen.add(url)
                photo_urls.append(url)
        if len(photo_urls) >= max_images:
            break
    if not photo_urls:
        return []
    deadline = time.monotonic() + OCR_DEADLINE_SECONDS
    results = []
    for idx, url in enumerate(photo_urls, start=1):
        if time.monotonic() >= deadline:
            break
        try:
            raw_bytes, _mime = content_media.download_image(url, deadline)
            text = content_media.ocr_image(raw_bytes, deadline)
            if text and len(text.strip()) >= 4:
                results.append({"index": idx, "status": "ok", "text": text.strip()[:4000]})
        except Exception:
            continue
    return results


def parse_x_status_url(url: str) -> tuple[str, str] | None:
    """Parse canonical, mobile, or fxtwitter/vxtwitter status URLs into (handle_or_empty, post_id)."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.port not in (None, 443):
        return None
    host = parsed.hostname.lower()
    if host not in {
        "x.com",
        "www.x.com",
        "mobile.x.com",
        "m.x.com",
        "twitter.com",
        "www.twitter.com",
        "mobile.twitter.com",
        "m.twitter.com",
        "fxtwitter.com",
        "www.fxtwitter.com",
        "api.fxtwitter.com",
        "vxtwitter.com",
        "www.vxtwitter.com",
    }:
        return None
    match = re.fullmatch(r"/([A-Za-z0-9_]{1,15}|i/web|i)/status(?:es)?/([0-9]{1,20})/?", parsed.path)
    if not match:
        return None
    handle, post_id = match.groups()
    return ("" if handle in {"i", "i/web"} else handle), post_id


def fetch_x_thread(handle: str, post_id: str, *, fetcher, run_ocr: bool = True) -> dict | None:
    """Assemble full X author thread, quotes, replies, and optional photo OCR without login."""
    pages_cache: dict[str, str] = {}

    def fetch_syndication(tid: str) -> dict | None:
        url = f"https://{CDN_HOST}/tweet-result?id={tid}&lang=en&token=0"
        try:
            raw, enc = fetcher(
                url,
                {"Accept": "application/json", "User-Agent": USER_AGENT},
                fixed_proxy_host=CDN_HOST,
            )
            data = json.loads(raw.decode(enc or "utf-8", errors="replace"))
        except Exception:
            return None
        if (
            not isinstance(data, dict)
            or not isinstance(data.get("id_str"), str)
            or not data["id_str"].isdigit()
        ):
            return None
        return data

    def load_page(tid: str, author: str) -> str:
        if not author or not re.fullmatch(r"[A-Za-z0-9_]{1,15}", author):
            return ""
        key = f"{author}/{tid}"
        if key in pages_cache:
            return pages_cache[key]
        url = f"https://x.com/{author}/status/{tid}"
        try:
            raw, enc = fetcher(
                url,
                {
                    "User-Agent": USER_AGENT,
                    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                    "Accept-Language": "en",
                },
                fixed_proxy_host="x.com",
            )
            text = raw.decode(enc or "utf-8", errors="replace")
        except Exception:
            text = ""
        if text:
            pages_cache[key] = text
        return text

    known: set[str] = set()
    posts: list[dict] = []
    replies: list[dict] = []

    # 1. Walk up to thread root
    cur = post_id
    while cur and cur not in known and len(posts) < MAX_THREAD_POSTS:
        known.add(cur)
        payload = fetch_syndication(cur)
        if not payload:
            break
        posts.append(_to_tweet(payload))
        cur = posts[-1]["parent"]

    if not posts:
        return None

    posts.sort(key=lambda item: _id_key(item["id"]))
    target_post = next((p for p in posts if p["id"] == post_id), posts[-1])
    root_author = target_post["author"] or posts[0]["author"]
    if not re.fullmatch(r"[A-Za-z0-9_]{1,15}", root_author):
        return None
    ancestors = [p for p in posts if p["author"] != root_author]
    posts = [p for p in posts if p["author"] == root_author] or [target_post]

    start_html = load_page(post_id, target_post["author"])

    def adopt(candidate: dict) -> bool:
        if candidate["author"] == root_author:
            if candidate["parent"] and any(p["id"] == candidate["parent"] for p in posts):
                posts.append(candidate)
                known.add(candidate["id"])
                return True
        elif candidate["parent"] and candidate["parent"] in known:
            replies.append(candidate)
            known.add(candidate["id"])
            return False
        known.add(candidate["id"])
        return False

    def probe(candidate_ids: list[str]) -> int:
        added = 0
        for cid in candidate_ids:
            if len(posts) >= MAX_THREAD_POSTS:
                break
            payload = fetch_syndication(cid)
            if not payload:
                known.add(cid)
                continue
            if adopt(_to_tweet(payload)):
                added += 1
        return added

    # 2. Walk down author's self-reply chain
    for _ in range(MAX_HOPS):
        if not posts or len(posts) >= MAX_THREAD_POSTS:
            break
        newest = max(posts, key=lambda p: _id_key(p["id"]))["id"]
        page_html = load_page(newest, root_author)
        cands = _candidates_in(page_html, known, newest)
        if not cands or not probe(cands):
            break

    # 3. Collect public replies visible on the start status page
    if start_html:
        extra = _candidates_in(start_html, known, "0")[:16]
        if extra:
            probe(extra)

    # 4. Complete long-form Note tweets and X Articles (including code blocks)
    for p in posts:
        if p["is_article"]:
            page_html = load_page(p["id"], p["author"])
            full = _article_full_text(page_html, p["article_title"], p["article_preview"])
            if full:
                p["full_text"] = full
            continue
        if p["is_note"]:
            page_html = load_page(p["id"], p["author"])
            full = _note_full_text(page_html, p["text"])
            if full and len(full) > len(p["text"]):
                p["full_text"] = full
                seen_tco = {link["tco"] for link in p["links"]}
                for link in _links_from_html(page_html):
                    if link["tco"] not in seen_tco:
                        p["links"].append(link)

    posts.sort(key=lambda p: _id_key(p["id"]))
    replies.sort(key=lambda p: _id_key(p["id"]))

    # 5. Follow quoted tweets
    post_ids = {p["id"] for p in posts}
    quote_map: dict[str, dict] = {}
    for p in posts:
        for q in p["quotes"]:
            quote_map[q["id"]] = {**q, "quote_of": p["id"]}
    quote_order = list(quote_map.keys())
    visited_quotes: set[str] = set()
    idx = 0
    while idx < len(quote_order) and len(visited_quotes) < MAX_QUOTES:
        qid = quote_order[idx]
        idx += 1
        if qid in visited_quotes:
            continue
        visited_quotes.add(qid)
        payload = fetch_syndication(qid)
        if payload:
            q_entry = quote_map[qid]
            q_entry["author"] = ((payload.get("user") or {}).get("screen_name") or q_entry["author"]).strip()
            q_entry["text"] = str(payload.get("text") or q_entry["text"])
            q_entry["links"] = _links_of(payload)
            q_entry["media"] = _photos_of(payload)
    quoted_list = [quote_map[qid] for qid in quote_order if qid not in post_ids]

    # 6. Collect all photos & run optional OCR
    media: list[dict] = []
    seen_media: set[str] = set()
    for group in (posts, quoted_list):
        for entry in group:
            for m in entry.get("media") or []:
                if m["url"] not in seen_media:
                    seen_media.add(m["url"])
                    media.append({"type": "photo", "url": m["url"]})

    image_texts = _ocr_media_urls(media) if run_ocr and media else []

    # 7. Assemble clean structured body & comments
    rendered_posts = []
    total_posts = len(posts)
    for i, p in enumerate(posts, start=1):
        txt = _expand_links(p.get("full_text") or p["text"], p["links"])
        if not txt:
            continue
        if total_posts > 1:
            rendered_posts.append(f"[{i}/{total_posts}]\n{txt}")
        else:
            rendered_posts.append(txt)

    sections = ["\n\n".join(rendered_posts).strip()]
    if ancestors:
        anc_lines = [
            f"- @{a['author']}：{_expand_links(a.get('full_text') or a['text'], a['links'])}"
            for a in ancestors
            if (a.get("full_text") or a["text"]).strip()
        ]
        if anc_lines:
            sections.append("## 上游对话背景\n" + "\n".join(anc_lines))

    if quoted_list:
        q_lines = [
            f"- @{q['author']}：{_expand_links(q['text'], q['links'])}"
            for q in quoted_list
            if q.get("text", "").strip()
        ]
        if q_lines:
            sections.append("## 引用推文原文\n" + "\n".join(q_lines))

    if image_texts:
        ocr_lines = [f"[配图 {row['index']} 文字识别]\n{row['text']}" for row in image_texts]
        sections.append("## 配图文字识别（OCR）\n" + "\n\n".join(ocr_lines))

    reader_comments = []
    for r in replies[:20]:
        r_txt = _expand_links(r.get("full_text") or r["text"], r["links"])
        if r_txt:
            reader_comments.append(
                {
                    "reader": f"@{r['author']}" if r.get("author") else "X 读者",
                    "quote": r_txt[:1000],
                }
            )
    if reader_comments:
        c_lines = [f"- {c['reader']}：{c['quote']}" for c in reader_comments]
        sections.append("## 评论区公开回复摘录\n" + "\n".join(c_lines))

    full_body = "\n\n".join(s for s in sections if s).strip()
    if not full_body:
        return None

    first_article_title = next((p["article_title"] for p in posts if p.get("article_title")), None)
    first_line = _expand_links(posts[0].get("full_text") or posts[0]["text"], posts[0]["links"]).splitlines()
    raw_title = (
        str(first_article_title).strip()[:120]
        if first_article_title
        else ((first_line[0].lstrip("# ").strip()[:100] if first_line else "") or f"@{root_author}")
    )
    if total_posts > 1 and not raw_title.startswith("[长推"):
        raw_title = f"[长推 {total_posts} 连载] {raw_title}"[:120]

    metrics = {}
    root_likes = posts[0].get("favorite_count")
    if isinstance(root_likes, int) and root_likes >= 0:
        metrics["likes"] = root_likes
    conv_count = posts[0].get("conversation_count")
    if isinstance(conv_count, int) and conv_count >= 0:
        metrics["comments"] = conv_count

    result = {
        "title": raw_title,
        "body": full_body,
        "author": "@" + root_author,
        "url": f"https://x.com/{root_author}/status/{post_id}",
        "media": media,
        "thread_meta": {
            "platform": "x",
            "post_count": total_posts,
            "quoted_count": len(quoted_list),
            "reply_count": len(reader_comments),
            "ocr_count": len(image_texts),
        },
    }
    if metrics:
        result["metrics"] = metrics
    if image_texts:
        result["image_texts"] = image_texts
    if reader_comments:
        result["reader_comments"] = reader_comments
    return result


def parse_instagram_url(url: str) -> str | None:
    """Extract shortcode from public Instagram post/reel URLs."""
    parsed = urlparse(url.strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        return None
    if parsed.port not in (None, 443):
        return None
    if parsed.hostname.lower() not in {"instagram.com", "www.instagram.com"}:
        return None
    match = re.fullmatch(r"/(?:[A-Za-z0-9._]{1,30}/)?(?:p|reel|reels)/([A-Za-z0-9_-]{5,40})/?", parsed.path)
    return match.group(1) if match else None


def _decode_ig_escapes(value: str) -> str:
    val = value.replace("\\\\/", "/").replace("\\/", "/")
    val = val.replace("\\u0026", "&")
    return html_mod.unescape(val)


def _parse_ig_embed(page_html: str) -> tuple[str, str, list[dict]]:
    author = ""
    um = IG_USER_RE.search(page_html)
    if um:
        author = (um.group(1) or um.group(2) or "").strip()

    caption = ""
    jm = IG_CAPTION_JSON_RE.search(page_html)
    if jm:
        decoded = _json_str(jm.group(1).replace("\\\\", "\\"))
        if decoded:
            caption = decoded.strip()
    if not caption:
        cm = IG_CAPTION_DIV_RE.search(page_html)
        if cm:
            raw_cap = re.sub(r"<br\s*/?>", "\n", cm.group(1), flags=re.I)
            raw_cap = html_mod.unescape(re.sub(r"<[^>]+>", " ", raw_cap))
            caption = _WS_RE.sub(" ", raw_cap).strip()
            if author and caption.lower().startswith(author.lower() + " "):
                caption = caption[len(author) :].strip()

    media: list[dict] = []
    idx = page_html.find("edge_sidecar_to_children")
    if idx >= 0:
        seg = page_html[idx:]
        seen = set()
        prev_end = 0
        for match in IG_DISPLAY_URL_RE.finditer(seg):
            img_url = _decode_ig_escapes(match.group(1))
            if not img_url.startswith("https://") or img_url in seen:
                continue
            seen.add(img_url)
            chunk = seg[prev_end : match.start()]
            prev_end = match.end()
            vids = IG_VIDEO_RE.findall(chunk)
            is_video = bool(vids and vids[-1] == "true")
            media.append({"type": "video_poster" if is_video else "photo", "url": img_url})

    if not media:
        im = IG_IMG_RE.search(page_html)
        if im:
            img_url = html_mod.unescape(im.group(1))
            if img_url.startswith("https://"):
                media.append({"type": "photo", "url": img_url})

    return author, caption, media


def fetch_instagram_post(shortcode: str, *, fetcher, run_ocr: bool = True) -> dict:
    """Fetch public Instagram post or multi-slide carousel via anonymous embed + local OCR."""
    embed_url = f"https://www.instagram.com/p/{shortcode}/embed/captioned/"
    raw, enc = fetcher(
        embed_url,
        {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
        fixed_proxy_host="www.instagram.com",
    )
    page_html = raw.decode(enc or "utf-8", errors="replace")
    author, caption, media = _parse_ig_embed(page_html)

    if not media and not caption:
        post_url = f"https://www.instagram.com/p/{shortcode}/"
        raw_post, enc_post = fetcher(
            post_url,
            {"User-Agent": USER_AGENT, "Accept-Language": "en-US,en;q=0.9"},
            fixed_proxy_host="www.instagram.com",
        )
        post_html = raw_post.decode(enc_post or "utf-8", errors="replace")
        og_img = re.search(r'property="og:image"\s+content="([^"]+)"', post_html)
        og_desc = re.search(r'property="og:description"\s+content="([^"]+)"', post_html)
        if og_img:
            img_url = html_mod.unescape(og_img.group(1))
            if img_url.startswith("https://"):
                media.append({"type": "photo", "url": img_url})
        if og_desc and not caption:
            caption = html_mod.unescape(og_desc.group(1)).strip()

    ocr_targets = [{"type": "photo", "url": m["url"]} for m in media[:8]]
    image_texts = _ocr_media_urls(ocr_targets, max_images=8) if run_ocr and ocr_targets else []

    body_parts = []
    if caption:
        body_parts.append(caption)
    if image_texts:
        ocr_block = "\n\n".join(f"[图 {row['index']} 文字识别]\n{row['text']}" for row in image_texts)
        body_parts.append("## 轮播配图文字识别（OCR）\n" + ocr_block)
    elif media and not caption:
        body_parts.append(f"Instagram 公开图文帖（共提取 {len(media)} 张配图，当前未识别出可提取文字）")

    body = "\n\n".join(body_parts).strip()
    if not body:
        raise HTTPException(422, "未能从该 Instagram 公开链接提取到正文或配图（私密或受限帖请用浏览器扩展采集）")

    first_line = (caption or (image_texts[0]["text"] if image_texts else "")).splitlines()
    base_title = (first_line[0].strip()[:90] if first_line and first_line[0].strip() else f"Instagram {shortcode}")
    if len(media) > 1:
        title = f"[IG {len(media)} 图轮播] {base_title}"[:120]
    else:
        title = base_title[:120]

    result = {
        "title": title,
        "body": body,
        "url": f"https://www.instagram.com/p/{shortcode}",
        "media": media,
        "thread_meta": {
            "platform": "instagram",
            "slide_count": len(media),
            "ocr_count": len(image_texts),
        },
    }
    if author:
        result["author"] = "@" + author.lstrip("@")
    if image_texts:
        result["image_texts"] = image_texts
    return result
