import json
import sqlite3
import time
from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import connections
import integrations


def initialize(conn):
    conn.execute(
        "CREATE TABLE IF NOT EXISTS deliveries(key TEXT PRIMARY KEY, page TEXT, status TEXT)"
    )
    conn.execute("""CREATE TABLE IF NOT EXISTS outbox(id INTEGER PRIMARY KEY,run_id INTEGER, target TEXT,
        snapshot TEXT, state TEXT DEFAULT '待同步', error TEXT DEFAULT '', lease_until REAL DEFAULT 0)""")


class Destination(BaseModel):
    database: str = Field(min_length=1, max_length=100)


def enqueue_snapshot(conn, run):
    target = run["payload"]["config"].get("notion_database")
    if target:
        conn.execute(
            "INSERT INTO outbox(run_id,target,snapshot) VALUES(?,?,?)",
            (run["id"], target, notion_snapshot(run)),
        )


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
        data["draft_updated"] = (
            stamp.replace(tzinfo=stamp.tzinfo or UTC).astimezone(UTC).isoformat()
        )


def write_snapshot(database, run_id, name, snapshot, database_name):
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


def process_outbox(database):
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
            database,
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


def mount(app, database, project_settings, detail, get_run, rules_model):
    router = APIRouter()

    @router.post("/api/notion/restore")
    def restore_page(form: RestorePage, preview: bool = False):
        page = connections.database_id(form.page_id)
        try:
            snapshot = read_snapshot(page)
            saved = json.loads(snapshot)
            data = saved["payload"]
            stage = saved["stage"]
            if (
                saved["schema"] != 1
                or type(stage) is not int
                or stage not in range(1, 6)
            ):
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
            rules = rules_model(**config).model_dump()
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
                return {
                    "preview_id": preview_id,
                    "page": page,
                    "project_id": form.project_id,
                    "name": str(saved.get("name", "恢复运行")),
                    "version": len(data.get("drafts", [])),
                }
            if form.preview_id is not None and form.preview_id != preview_id:
                raise HTTPException(409, "目标或远端快照已变化，请重新预览")
            data["config"] = {
                **config,
                **rules,
                "project_id": form.project_id,
                "notion_database": "",
            }
            data["restored_from"] = page
            data.pop("parent", None)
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
                old = item.get("provenance")
                if old:
                    source = old.get("source") if isinstance(old, dict) else None
                    item["provenance"] = {
                        "run_id": restored_id,
                        "material_id": item["id"],
                        "source": source or config.get("filename"),
                        "title": item["title"],
                    }
            conn.execute(
                "UPDATE runs SET payload=? WHERE id=?",
                (json.dumps(data, ensure_ascii=False), restored_id),
            )
            return get_run(conn, restored_id)

    @router.post("/api/runs/{run_id}/notion")
    def deliver(run_id: int, dest: Destination):
        run = detail(run_id)
        return write_snapshot(
            database, run_id, run["name"], notion_snapshot(run), dest.database
        )

    @router.get("/api/runs/{run_id}/sync")
    def sync_state(run_id: int):
        with database() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT id,state,error FROM outbox WHERE run_id=? ORDER BY id DESC",
                    (run_id,),
                )
            ]

    @router.post("/api/runs/{run_id}/sync")
    def retry_sync(run_id: int):
        with database() as conn:
            conn.execute(
                "UPDATE outbox SET state='待同步',error='' WHERE run_id=? AND state='待处理'",
                (run_id,),
            )
        return {"status": "已重新排队"}

    @router.get("/api/runs/{run_id}/receipts")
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

    app.include_router(router)
