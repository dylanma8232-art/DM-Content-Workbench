import csv
import io
from datetime import date
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field, ValidationError

import account_reporting
import integrations


def initialize(conn):
    conn.execute("""CREATE TABLE IF NOT EXISTS platform_accounts (
        project_id INTEGER NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        PRIMARY KEY(project_id, platform, account))""")
    account_columns = {
        row["name"] for row in conn.execute("PRAGMA table_info(platform_accounts)")
    }
    if "platform_uid" not in account_columns:
        conn.execute("ALTER TABLE platform_accounts ADD COLUMN platform_uid TEXT")
    conn.execute("""CREATE UNIQUE INDEX IF NOT EXISTS platform_account_uid
        ON platform_accounts(project_id, platform, platform_uid)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS account_daily (
        project_id INTEGER NOT NULL, platform TEXT NOT NULL, account TEXT NOT NULL,
        day TEXT NOT NULL, followers INTEGER NOT NULL, views INTEGER NOT NULL,
        engagements INTEGER NOT NULL, published INTEGER NOT NULL,
        PRIMARY KEY(project_id, platform, account, day))""")


class PlatformAccount(BaseModel):
    platform: str = Field(min_length=1, max_length=40)
    account: str = Field(min_length=1, max_length=100)


class AccountDay(PlatformAccount):
    day: date
    followers: int = Field(ge=0, le=10**12)
    views: int = Field(ge=0, le=10**12)
    engagements: int = Field(ge=0, le=10**12)
    published: int = Field(ge=0, le=10**8)


def platform_identity(report):
    platform, account = report.platform.strip(), report.account.strip()
    if not platform or not account:
        raise HTTPException(422, "平台和账号名称不能为空")
    return platform, account


class PlatformAccountChange(PlatformAccount):
    new_platform: str = Field(min_length=1, max_length=40)
    new_account: str = Field(min_length=1, max_length=100)


def account_exists(conn, key):
    return (
        conn.execute(
            """SELECT 1 FROM platform_accounts WHERE (project_id,platform,account)=(?,?,?)
        UNION ALL SELECT 1 FROM account_daily WHERE (project_id,platform,account)=(?,?,?) LIMIT 1""",
            (*key, *key),
        ).fetchone()
        is not None
    )


def account_day_diff(conn, project, report):
    platform, account = account_reporting.resolve(
        conn, project, *platform_identity(report)
    )
    day = report.day.isoformat()
    old = conn.execute(
        "SELECT * FROM account_daily WHERE (project_id,platform,account,day)=(?,?,?,?)",
        (project, platform, account, day),
    ).fetchone()
    changes = {
        field: [old[field], getattr(report, field)]
        for field in ("views", "published", "engagements", "followers")
        if old and old[field] != getattr(report, field)
    }
    return dict(
        platform=platform,
        account=account,
        day=day,
        changes=changes,
        status="新增" if not old else "覆盖" if changes else "相同",
    )


def write_account_day(conn, project_id, report):
    platform, account = account_reporting.resolve(
        conn, project_id, *platform_identity(report)
    )
    conn.execute(
        """INSERT INTO account_daily VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(project_id,platform,account,day) DO UPDATE SET
            followers=excluded.followers, views=excluded.views,
            engagements=excluded.engagements, published=excluded.published""",
        (
            project_id,
            platform,
            account,
            report.day.isoformat(),
            report.followers,
            report.views,
            report.engagements,
            report.published,
        ),
    )


DailyCount = Annotated[int, Field(strict=True, ge=0, le=10**12)]


class DouyinDaily(BaseModel, extra="forbid"):
    account: str = Field(min_length=1, max_length=100)
    platform_uid: str = Field(min_length=1, max_length=200)
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    followers: DailyCount
    published: int = Field(strict=True, ge=0, le=10**8)
    views: DailyCount
    likes: DailyCount
    comments: DailyCount
    shares: DailyCount


class AccountImport(PlatformAccount):
    content: str = Field(min_length=1, max_length=250000)


def mount(app, database, project_settings):
    router = APIRouter()

    @router.put("/api/projects/{project_id}/platform-accounts")
    def register_account(project_id: int, settings: PlatformAccount):
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            key = (project_id, *platform_identity(settings))
            if account_reporting.resolve(conn, *key) != key[1:]:
                raise HTTPException(409, "该名称是现有账号的历史标识，请核对账号")
            if not account_exists(conn, key):
                conn.execute(
                    "INSERT INTO reporting_periods(project_id,platform,account,start,registration) VALUES(?,?,?,?,1)",
                    (*key, date.today().isoformat()),
                )
            conn.execute(
                "INSERT OR IGNORE INTO platform_accounts(project_id,platform,account) VALUES(?,?,?)",
                (project_id, *platform_identity(settings)),
            )
        return {"saved": True}

    @router.put("/api/projects/{project_id}/platform-accounts/manage")
    def change_platform_account(project_id: int, form: PlatformAccountChange):
        """更换本地账号标识并迁移日报。自动同步可能重新导入远端旧名。"""
        source = (project_id, *platform_identity(form))
        target = platform_identity(
            PlatformAccount(platform=form.new_platform, account=form.new_account)
        )
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            if not account_exists(conn, source):
                raise HTTPException(404, "账号不存在")
            if source[1:] != target:
                if account_exists(conn, (project_id, *target)):
                    raise HTTPException(409, "目标平台已有同名账号")
                if source[1] != target[0]:
                    conn.execute(
                        "UPDATE platform_accounts SET platform_uid=NULL WHERE (project_id,platform,account)=(?,?,?)",
                        source,
                    )
                conn.execute(
                    "DELETE FROM reporting_aliases WHERE (project_id,platform,account)=(?,?,?) AND (destination_platform,destination_account)=(?,?)",
                    (project_id, *target, *source[1:]),
                )
                if conn.execute(
                    "SELECT 1 FROM reporting_aliases WHERE (project_id,platform,account)=(?,?,?)",
                    (project_id, *target),
                ).fetchone():
                    raise HTTPException(409, "目标名称属于其他账号的历史标识")
                conn.execute(
                    "UPDATE reporting_aliases SET destination_platform=?,destination_account=? WHERE (project_id,destination_platform,destination_account)=(?,?,?)",
                    (*target, *source),
                )
                conn.execute(
                    "INSERT INTO reporting_aliases VALUES(?,?,?,?,?)",
                    (*source, *target),
                )
                for table in (
                    "platform_accounts",
                    "account_daily",
                    "reporting_periods",
                ):
                    conn.execute(
                        f"""UPDATE {table} SET platform=?, account=?
                        WHERE project_id=? AND platform=? AND account=?""",
                        (*target, *source),
                    )
        return {"saved": True}

    @router.delete("/api/projects/{project_id}/platform-accounts/manage")
    def delete_platform_account(
        project_id: int,
        form: PlatformAccount,
        expected_reports: int | None = Query(None, ge=0),
    ):
        """删除本地账号及其全部日报。自动同步可能重新导入远端旧名。"""
        key = (project_id, *platform_identity(form))
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            if not account_exists(conn, key):
                raise HTTPException(404, "账号不存在")
            if expected_reports is not None:
                count = conn.execute(
                    "SELECT COUNT(*) FROM account_daily WHERE (project_id,platform,account)=(?,?,?)",
                    key,
                ).fetchone()[0]
                if count != expected_reports:
                    raise HTTPException(
                        409, "确认期间历史日报数量发生变化，请重新核对后删除"
                    )
            conn.execute(
                "DELETE FROM reporting_aliases WHERE (project_id,destination_platform,destination_account)=(?,?,?)",
                key,
            )
            for table in ("platform_accounts", "account_daily", "reporting_periods"):
                conn.execute(
                    f"DELETE FROM {table} WHERE project_id=? AND platform=? AND account=?",
                    key,
                )
        return {"deleted": True}

    @router.put("/api/projects/{project_id}/account-daily")
    def save_account_day(
        project_id: int,
        report: AccountDay,
        preview: bool = False,
        preview_id: str | None = None,
    ):
        with database() as conn:
            conn.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            if preview or preview_id is not None:
                row = account_day_diff(conn, project_id, report)
                key = integrations.fingerprint(
                    [project_id, row, report.model_dump(mode="json")]
                )
                if preview:
                    return dict(row=row, preview_id=key)
                if key != preview_id:
                    raise HTTPException(409, "记录已变化，请重新预览")
            write_account_day(conn, project_id, report)
        return {"saved": True}

    @router.post("/api/projects/{project_id}/douyin-daily")
    def save_douyin_daily(project_id: int, report: DouyinDaily):
        account, uid = report.account.strip(), report.platform_uid.strip()
        if not account or not uid:
            raise HTTPException(422, "账号名称和平台 UID 不能为空")
        try:
            day = date.fromisoformat(report.day)
        except ValueError as exc:
            raise HTTPException(422, "日期无效") from exc
        engagements = report.likes + report.comments + report.shares
        if engagements > 10**12:
            raise HTTPException(422, "互动总数超出范围")
        with database() as conn:
            conn.execute("BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            resolved_platform, account = account_reporting.resolve(
                conn, project_id, "抖音", account
            )
            if resolved_platform != "抖音":
                raise HTTPException(409, "此历史名称已迁移到其他平台，请核对账号")
            bound = conn.execute(
                """SELECT account FROM platform_accounts
                WHERE project_id=? AND platform='抖音' AND platform_uid=?""",
                (project_id, uid),
            ).fetchone()
            if bound and bound["account"] != account:
                raise HTTPException(409, "抖音 UID 已绑定其他账号名称，请核对账号")
            if not bound:
                history = conn.execute(
                    """SELECT 1 FROM account_daily
                    WHERE project_id=? AND platform='抖音' AND account=? LIMIT 1""",
                    (project_id, account),
                ).fetchone()
                if history:
                    raise HTTPException(
                        409, "同名账号已有日报，无法确认归属，请核对并使用独立账号名称"
                    )
                saved = conn.execute(
                    """INSERT INTO platform_accounts(project_id,platform,account,platform_uid)
                    VALUES(?,'抖音',?,?) ON CONFLICT(project_id,platform,account) DO UPDATE SET
                    platform_uid=excluded.platform_uid WHERE platform_accounts.platform_uid IS NULL""",
                    (project_id, account, uid),
                )
                if not saved.rowcount:
                    raise HTTPException(409, "此账号已绑定其他抖音 UID")
            write_account_day(
                conn,
                project_id,
                AccountDay(
                    platform="抖音",
                    account=account,
                    day=day,
                    followers=report.followers,
                    published=report.published,
                    views=report.views,
                    engagements=engagements,
                ),
            )
        return {"saved": True}

    @router.post("/api/projects/{project_id}/account-import")
    def import_account_csv(
        project_id: int,
        source: AccountImport,
        preview: bool = False,
        preview_id: str | None = None,
    ):
        columns = {
            "日期": "day",
            "粉丝": "followers",
            "阅读或播放": "views",
            "互动": "engagements",
            "发布": "published",
        }
        reader = csv.DictReader(
            io.StringIO(source.content.lstrip("\ufeff")), strict=True
        )
        reports = {}
        rows = []
        try:
            if reader.fieldnames is None or not set(columns).issubset(
                reader.fieldnames
            ):
                raise HTTPException(422, "CSV 表头需要包含：" + "、".join(columns))
            if len(set(reader.fieldnames)) != len(reader.fieldnames):
                raise HTTPException(422, "第 1 行存在重复表头")
            for row in reader:
                try:
                    report = AccountDay(
                        platform=source.platform,
                        account=source.account,
                        **{key: row[label] for label, key in columns.items()},
                    )
                except ValidationError as exc:
                    fields = {error["loc"][0] for error in exc.errors()}
                    error = (
                        "、".join(
                            label for label, key in columns.items() if key in fields
                        )
                        + "无效"
                    )
                else:
                    error = (
                        "列数超出表头"
                        if None in row
                        else "日期重复"
                        if report.day in reports
                        else ""
                    )
                    if not error:
                        reports[report.day] = report
                rows.append(dict(line=reader.line_num, error=error))
        except csv.Error:
            rows.append(dict(line=reader.reader.line_num, error="CSV 引号或分隔符无效"))
        if not rows:
            raise HTTPException(422, "CSV 中没有日报记录")
        with database() as conn:
            conn.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
            project_settings(conn, project_id)
            valid = iter(reports.values())
            for row in rows:
                if not row["error"]:
                    row.update(account_day_diff(conn, project_id, next(valid)))
            errors = [
                f"第 {row['line']} 行：{row['error']}" for row in rows if row["error"]
            ]
            key = integrations.fingerprint([project_id, source.model_dump(), rows])
            if preview:
                return dict(rows=rows, valid=not errors, preview_id=key)
            if errors:
                raise HTTPException(422, "；".join(errors))
            if preview_id is not None and preview_id != key:
                raise HTTPException(409, "记录已变化，请重新预览")
            for report in reports.values():
                write_account_day(conn, project_id, report)
        return {"count": len(reports), "latest": max(reports).isoformat()}

    @router.get("/api/projects/{project_id}/account-daily")
    def account_daily(project_id: int, day: date, start: date | None = None):
        start = start or day
        if start > day:
            raise HTTPException(422, "开始日期不能晚于结束日期")
        params = {
            "project": project_id,
            "start": start.isoformat(),
            "day": day.isoformat(),
        }
        with database() as conn:
            project_settings(conn, project_id)
            rows = conn.execute(
                """WITH accounts AS (SELECT DISTINCT platform, account FROM
                account_daily WHERE project_id=:project AND day<=:day UNION SELECT platform,account
                FROM platform_accounts WHERE project_id=:project),
                totals AS (SELECT platform, account, MAX(day) AS latest_day, SUM(views) AS views,
                           SUM(engagements) AS engagements, SUM(published) AS published
                           FROM account_daily WHERE project_id=:project AND day BETWEEN :start AND :day
                           GROUP BY platform, account)
                SELECT a.*, d.followers, t.views, t.engagements, t.published,
                       d.followers - p.followers AS growth FROM accounts a
                LEFT JOIN totals t USING (platform, account)
                LEFT JOIN account_daily d ON d.project_id=:project AND d.day=t.latest_day
                    AND d.platform=a.platform AND d.account=a.account
                LEFT JOIN account_daily p ON p.project_id=:project AND p.day=date(:start,'-1 day')
                    AND p.platform=a.platform AND p.account=a.account
                ORDER BY a.platform, a.account""",
                params,
            )
            accounts = [dict(row) for row in rows]
            trend = conn.execute(
                """SELECT day, SUM(views) AS views, COUNT(*) AS reported
                FROM account_daily WHERE project_id=:project AND day BETWEEN
                    CASE WHEN :start=:day THEN date(:day,'-6 days') ELSE :start END AND :day
                GROUP BY day ORDER BY day""",
                params,
            )
            return {"accounts": accounts, "trend": [dict(row) for row in trend]}

    app.include_router(router)
