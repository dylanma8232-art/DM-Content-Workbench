import json
import time
import uuid
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

import connections
import stage_bots


def initialize(conn):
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


class Interval(BaseModel):
    platform: str | None = Field(default=None, max_length=80)
    minutes: int = Field(ge=0, le=43200)


def refresh_source(source_id, database, insert_run):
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
                stage_bots.dispatch_collected_run(conn, run, "cleaning")
            status = f"读取 {len(rows)} · 新增 {len(materials) - updated} · 更新 {updated} · 重复 {len(rows) - len(materials)}"
            conn.execute(
                """INSERT INTO batches(project_id,source_id,run_id,name,received,added,updated,duplicates)
                VALUES(?,?,?,?,?,?,?,?)""",
                (
                    source["project_id"],
                    source_id,
                    run["id"] if run else None,
                    source["name"],
                    len(rows),
                    len(materials) - updated,
                    updated,
                    len(rows) - len(materials),
                ),
            )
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
                conn.execute(
                    "INSERT INTO batches(project_id,source_id,name,error) VALUES(?,?,?,?)",
                    (source["project_id"], source_id, source["name"], str(message)),
                )
        raise


def mount(app, database, project_settings, insert_run):
    router = APIRouter()

    def require_idle_source(conn, source_id, project_id, busy_message):
        row = conn.execute(
            "SELECT lease_until FROM sources WHERE id=? AND project_id=?",
            (source_id, project_id),
        ).fetchone()
        if not row:
            raise HTTPException(404, "当前项目找不到这个资料来源")
        if row["lease_until"] and row["lease_until"] > time.time():
            raise HTTPException(409, busy_message)

    @router.post("/api/sources/preview")
    def preview_source(form: Source):
        rows = read_source(form.model_dump())
        return {"count": len(rows), "sample": rows[:3]}

    @router.get("/api/sources")
    def sources(project_id: int = 1):
        with database() as conn:
            return [
                dict(row)
                for row in conn.execute(
                    "SELECT id,name,kind,address,minutes,status,platform,title_field,body_field,records_path,id_field,next_path,token_alias FROM sources WHERE project_id=? ORDER BY id",
                    (project_id,),
                )
            ]

    @router.post("/api/sources")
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

    @router.put("/api/sources/{source_id}")
    def update_source(source_id: int, form: Source):
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, form.project_id)
            require_idle_source(
                conn, source_id, form.project_id, "来源正在采集，请完成后再修改"
            )
            config = form.model_dump(exclude={"project_id"})
            fields = tuple(config)
            conn.execute(
                "UPDATE sources SET "
                + ",".join(key + "=?" for key in fields)
                + ",due=?,status='配置已更新，等待采集' WHERE id=? AND project_id=?",
                (
                    *config.values(),
                    time.time() + form.minutes * 60,
                    source_id,
                    form.project_id,
                ),
            )
        return {"saved": True, "id": source_id}

    @router.delete("/api/sources/{source_id}")
    def remove_source(source_id: int, project_id: int):
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            require_idle_source(
                conn, source_id, project_id, "来源正在采集，请完成后再移除"
            )
            conn.execute("DELETE FROM seen WHERE source=?", (source_id,))
            conn.execute(
                "DELETE FROM sources WHERE id=? AND project_id=?",
                (source_id, project_id),
            )
        return {"removed": True, "materials_retained": True}

    @router.put("/api/sources/{source_id}/interval")
    def interval(source_id: int, form: Interval):
        with database() as conn:
            if not conn.execute(
                "UPDATE sources SET minutes=?,due=?,platform=coalesce(?,platform) WHERE id=?",
                (
                    form.minutes,
                    time.time() + 60 * form.minutes,
                    form.platform,
                    source_id,
                ),
            ).rowcount:
                raise HTTPException(404, "来源不存在")
        return form

    @router.post("/api/sources/{source_id}/refresh")
    def refresh(source_id: int):
        return refresh_source(source_id, database, insert_run)

    app.include_router(router)
