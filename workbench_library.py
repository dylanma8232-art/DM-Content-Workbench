import json
import re
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query
from pydantic import Field

import reader_signals


DRAFT_ORDER = (
    "replace(coalesce(json_extract(payload,'$.draft_updated'),created),'T',' ')"
)
INGESTED_RUN = "json_extract(payload,'$.parent') IS NULL AND coalesce(json_extract(payload,'$.config.format'),'') <> 'collection'"


def initialize_run_indexes(conn):
    conn.execute(f"""CREATE INDEX IF NOT EXISTS library_draft_order
                      ON runs(project_id, {DRAFT_ORDER}, id) WHERE stage=5""")
    conn.execute(f"""CREATE INDEX IF NOT EXISTS library_ingested_order
                      ON runs(project_id, id) WHERE {INGESTED_RUN}""")


def topic_rows(data, materials, insights, stage):
    selected = data.get("topic", {})
    candidates = (
        data["recommendations"]
        if "recommendations" in data
        else [
            {
                "key": str(ident),
                "title": materials[ident]["title"],
                "ids": [ident],
                "reason": "有一条可追溯原句",
            }
            for ident in insights
            if ident in materials
        ]
    )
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
            if (
                partial_only
                and (row.get("raw") or {}).get("processing_status") != "partial"
            ):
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
                raw = row.get("raw") or {}
                level = raw.get("content_level") or ""
                has_rich = bool(
                    raw.get("segments")
                    or any(r.get("text") for r in (raw.get("image_texts") or []))
                    or any(r.get("text") for r in (raw.get("visual_frames") or []))
                    or raw.get("analysis_status") == "ready"
                    or (raw.get("reader_comments") and raw.get("metrics"))
                )
                if level in ("subtitle", "transcript") or (level == "detail_text" and has_rich):
                    readiness = "L2"
                elif level == "detail_text" or len((row.get("body") or "").strip()) >= 80:
                    readiness = "L1"
                else:
                    readiness = "L0"
                item.update(
                    original=row["body"],
                    cleaned=body,
                    author=raw.get("author"),
                    metrics=raw.get("metrics") if isinstance(raw.get("metrics"), dict) else None,
                    media_kind=raw.get("media_kind"),
                    readiness=readiness,
                    reader_comments=raw.get("reader_comments") if isinstance(raw.get("reader_comments"), list) else [],
                    media_links=raw.get("media")
                    if isinstance(raw.get("media"), list)
                    else [],
                    content_level=raw.get("content_level"),
                    depth_status=raw.get("depth_status"),
                    detail_error=raw.get("detail_error"),
                    segments=raw.get("segments", []),
                    source_url=raw.get("url") or raw.get("link"),
                    description_text=raw.get("description_text", ""),
                    media_part=raw.get("media_part"),
                    media_parts=raw.get("media_parts"),
                    image_texts=raw.get("image_texts", []),
                    image_observations=raw.get("image_observations", []),
                    visual_frames=raw.get("visual_frames", []),
                    image_urls=raw.get("image_urls", []),
                    image_assets=raw.get("image_assets", []),
                    frame_assets=raw.get("frame_assets", []),
                    analysis=raw.get("analysis", {}),
                    analysis_status=raw.get("analysis_status"),
                    evidence=raw.get("evidence", []),
                    processing_status=raw.get("processing_status"),
                    processing_missing=raw.get("processing_missing", []),
                )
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
            if kind == "topics":
                item.update(reader_signals.editorial_brief(item["title"], evidence))
        if kind == "topics":
            item.update(
                {
                    field: topic[field]
                    for field in ("hook", "payoff", "reason")
                    if field in topic
                }
            )
        matched = matches(item["title"], item["source"], body) or any(
            matches(materials[ident]["title"], materials[ident]["body"])
            for ident in ids
        )
        yield item, names, matched


def initialize_material_index(conn):
    existing = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE name='material_index_dirty'"
    ).fetchone()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS material_index_dirty(run_id INTEGER PRIMARY KEY)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS material_index(project INTEGER, run_id INTEGER, position INTEGER,
        material_id INTEGER, source TEXT, status TEXT, partial INTEGER, search TEXT, PRIMARY KEY(run_id,position))""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS material_index_project ON material_index(project,run_id DESC,position)"
    )
    for event in ("INSERT", "UPDATE"):
        conn.execute(f"""CREATE TRIGGER IF NOT EXISTS material_dirty_{event} AFTER {event} ON runs BEGIN
            INSERT OR IGNORE INTO material_index_dirty VALUES(NEW.id); END""")
    conn.execute("""CREATE TRIGGER IF NOT EXISTS material_index_delete AFTER DELETE ON runs BEGIN
        DELETE FROM material_index WHERE run_id=OLD.id;
        DELETE FROM material_index_dirty WHERE run_id=OLD.id; END""")
    if not existing:
        conn.execute("INSERT OR IGNORE INTO material_index_dirty SELECT id FROM runs")


def indexed_materials(
    conn,
    project,
    query,
    status,
    source,
    partial_only,
    offset,
    limit,
    compact,
    project_settings,
):
    dirty = """SELECT r.id,r.name,r.stage,r.created,r.payload FROM material_index_dirty d
               JOIN runs r ON r.id=d.run_id WHERE r.project_id=?"""
    if conn.execute("SELECT 1 FROM (" + dirty + ") LIMIT 1", (project,)).fetchone():
        conn.rollback()
        conn.execute("BEGIN IMMEDIATE")
        project_settings(conn, project)
        dirty_ids = [
            row[0] for row in conn.execute("SELECT id FROM (" + dirty + ")", (project,))
        ]
        for ident in dirty_ids:
            run = conn.execute("SELECT * FROM runs WHERE id=?", (ident,)).fetchone()
            conn.execute("DELETE FROM material_index WHERE run_id=?", (run["id"],))
            rows = library_rows(run, "materials", False, "")
            conn.executemany(
                "INSERT INTO material_index VALUES(?,?,?,?,?,?,?,?)",
                (
                    (
                        project,
                        run["id"],
                        pos,
                        item["material_id"],
                        names[0],
                        item["status"],
                        item.get("processing_status") == "partial",
                        "\x00".join(
                            item[field].casefold()
                            for field in ("title", "source", "original", "cleaned")
                        ),
                    )
                    for pos, (item, names, _) in enumerate(rows)
                ),
            )
            conn.execute(
                "DELETE FROM material_index_dirty WHERE run_id=?", (run["id"],)
            )
    scope = " FROM material_index WHERE project=?" + (
        " AND partial=1" if partial_only else ""
    )
    facets = conn.execute(
        "SELECT DISTINCT source,status" + scope, (project,)
    ).fetchall()
    params = [project]
    for clause, value in [
        ("source=?", source),
        ("status=?", status),
        ("instr(search,?)>0", query),
    ]:
        if value:
            scope += " AND " + clause
            params.append(value)
    total = conn.execute("SELECT count(*)" + scope, params).fetchone()[0]
    items = []
    if offset < total:
        page = conn.execute(
            "SELECT run_id,material_id"
            + scope
            + " ORDER BY run_id DESC,position LIMIT ? OFFSET ?",
            [*params, limit, offset],
        ).fetchall()
        wanted = {}
        for row in page:
            wanted.setdefault(row["run_id"], set()).add(row["material_id"])
        for run_id, ids in wanted.items():
            run = conn.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
            items.extend(
                item
                for item, _, _ in library_rows(run, "materials", compact, "")
                if item["material_id"] in ids
            )
    return {
        "items": items,
        "total": total,
        "sources": sorted({row[0] for row in facets}),
        "statuses": sorted({row[1] for row in facets}),
    }


def mount(app, database, project_settings):
    router = APIRouter()

    @router.get("/api/projects/{project_id}/library/{kind}")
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
        if partial_only and kind != "materials":
            raise HTTPException(422, "解析缺项筛选仅适用于素材库")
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
            if (
                kind == "materials"
                and not preview
                and run_id is None
                and not since
                and not until
            ):
                return indexed_materials(
                    conn,
                    project_id,
                    query,
                    status,
                    source,
                    partial_only,
                    offset,
                    limit,
                    compact,
                    project_settings,
                )
            sql = "SELECT id,name,stage,created,payload FROM runs WHERE project_id=?"
            params = [project_id]
            if kind == "materials" and preview:
                sql += f" AND {INGESTED_RUN}"
            if since:
                sql += " AND datetime(created)>=datetime(?, ?)"
                params.extend([since, f"{since_offset} minutes"])
            if until:
                sql += " AND datetime(created)<datetime(?, '+1 day', ?)"
                params.extend([until, f"{until_offset} minutes"])
            if kind == "topics":
                sql += (
                    " AND stage=3" if preview and status == "候选" else " AND stage>=3"
                )
            if run_id is not None:
                sql += " AND id=?"
                params.append(run_id)
            if kind == "drafts":
                sql += f" AND stage=5 ORDER BY {DRAFT_ORDER} DESC, id DESC"
            else:
                sql += " ORDER BY id DESC"
            for run in conn.execute(sql, params):
                for item, names, matched in library_rows(
                    run, kind, compact, query, partial_only
                ):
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
        return {
            "items": items,
            "total": None if preview else total,
            "sources": sorted(sources),
            "statuses": sorted(statuses),
        }

    app.include_router(router)
