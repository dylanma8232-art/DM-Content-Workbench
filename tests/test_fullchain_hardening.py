"""Regression tests for full-chain audit P0/P1 hardening fixes."""
import os
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch

from fastapi.testclient import TestClient
import httpx

import app as workbench_app
import integrations
import updater
import workflow_engine


class FullChainHardeningTests(unittest.TestCase):
    def test_dockerfile_includes_all_runtime_modules_and_app_write_permission(self):
        dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
        for required in ("updater.py", "social_single_link.py", "collector_guard.py", "chown workbench /app"):
            self.assertIn(required, dockerfile)

    def test_feishu_daily_topics_push_handles_locked_list_and_viability_grade(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DM_DATA_DIR": tmp}, clear=False):
                with TestClient(workbench_app.app) as client:
                    # Save a feishu webhook connector
                    res = client.put(
                        "/api/projects/1/connectors/feishu",
                        json={"url": "https://open.feishu.cn/open-apis/bot/v2/hook/test-hook"},
                    )
                    self.assertEqual(res.status_code, 200, res.text)
                    fake_board = {
                        "locked": [{"problem": "已锁定选题 A"}],
                        "shortlist": [
                            {
                                "problem": "候选选题 B",
                                "hook": "前3秒直接抛出痛点",
                                "payoff": "省下两小时",
                                "evidence": [{"quote": "原话1"}],
                                "action_plan": {
                                    "pillar": "实用方法与工具",
                                    "what_to_make": "手把手演示三步配置",
                                    "viability": {"grade": "强推荐"},
                                },
                            }
                        ],
                    }
                    captured = {}

                    def fake_send(url, title, body, *, color="blue", token_alias=""):
                        captured["title"] = title
                        captured["body"] = body
                        return {"mode": "interactive", "status_code": 200, "message": "已发送"}

                    with (
                        patch("reader_signals.board", return_value=fake_board),
                        patch.object(integrations, "send_feishu_webhook", side_effect=fake_send),
                    ):
                        pushed = client.post("/api/projects/1/connectors/feishu/push", json={"kind": "daily_topics"})
                    self.assertEqual(pushed.status_code, 200, pushed.text)
                    self.assertIn("已锁定选题 A", captured["body"])
                    self.assertIn("强推荐", captured["body"])
                    self.assertIn("手把手演示三步配置", captured["body"])

    def test_basic_auth_allows_project_bot_bearer_and_notion_oauth_callback(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DM_DATA_DIR": tmp, "DM_BASIC_AUTH": "admin:secret123"}, clear=False):
                with TestClient(workbench_app.app) as client:
                    # Normal API blocked without basic auth
                    self.assertEqual(client.get("/api/setup").status_code, 401)
                    # Health still open
                    self.assertEqual(client.get("/health").status_code, 200)
                    # Bot bearer endpoint passes basic-auth middleware (reaches bot token auth -> 401/404 from bot layer, not basic realm)
                    bot_resp = client.post(
                        "/api/projects/1/bots/claim",
                        headers={"Authorization": "Bearer fake-bot-token"},
                    )
                    self.assertNotIn("Basic realm", bot_resp.headers.get("www-authenticate", ""))
                    # Notion OAuth callback passes basic-auth middleware (returns HTML error for missing state, not 401)
                    oauth_resp = client.get("/api/notion-kb/oauth/callback?error=access_denied")
                    self.assertNotEqual(oauth_resp.status_code, 401)

    def test_updater_busy_checks_stage_jobs_and_migrated_service_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            migrated = Path(tmp) / "migrated-data"
            (root / ".dm-data").mkdir(parents=True)
            migrated.mkdir(parents=True)
            (root / ".dm-data" / "local-services.json").write_text("{}", encoding="utf-8")
            self.assertTrue(updater._has_managed_service(root, migrated))

            db_path = migrated / "test.sqlite3"
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE stage_jobs (id INTEGER PRIMARY KEY, status TEXT, expires REAL)")
            conn.execute("INSERT INTO stage_jobs VALUES (1, 'running', ?)", (time.time() + 120,))
            conn.commit()
            conn.close()

            def _db():
                c = sqlite3.connect(db_path)
                c.row_factory = sqlite3.Row
                return c

            self.assertTrue(updater.is_workbench_busy(_db))

    def test_workflow_engine_model_research_falls_back_from_json_schema_to_json_object(self):
        calls = []

        def fake_post(url, **kwargs):
            calls.append(kwargs["json"].get("response_format"))
            req = httpx.Request("POST", url)
            if len(calls) == 1:
                return httpx.Response(400, json={"error": "json_schema unsupported"}, request=req)
            payload = {
                "summary": [{"text": "核心结论", "refs": ["E1"]}],
                "material_findings": [{"text": "素材发现", "refs": ["E1"], "material_id": 1}],
                "gaps": [],
                "conflicts": [],
            }
            return httpx.Response(
                200,
                json={"choices": [{"message": {"content": f"```json\n{__import__('json').dumps(payload)}\n```"}}]},
                request=req,
            )

        ledger = {"E1": {"material_id": 1, "text": "示例原文证据"}}
        with patch.object(workflow_engine.httpx, "post", side_effect=fake_post):
            res = workflow_engine._model_research(
                ledger,
                {"model_base": "https://api.example.com/v1", "model_name": "deepseek-chat", "model_key": "k"},
            )
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["type"], "json_schema")
        self.assertEqual(calls[1]["type"], "json_object")
        self.assertEqual(res["summary"][0]["text"], "核心结论")

    def test_single_link_and_upload_runs_feed_daily_topic_signals(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict(os.environ, {"DM_DATA_DIR": tmp}, clear=False):
                with TestClient(workbench_app.app) as client:
                    payload = [
                        {
                            "title": "AI剪辑工作流实测：如何把3小时剪辑压到15分钟",
                            "body": "完整拆解自动字幕、粗剪与封面生成三步实操流程，适合个人创作者直接复现。",
                            "url": "https://example.com/post/123",
                            "platform": "xiaohongshu",
                            "reader_comments": [{"reader": "读者甲", "quote": "请问字幕导出乱码怎么解决？"}],
                        }
                    ]
                    created = client.post(
                        "/api/runs",
                        json={
                            "project_id": 1,
                            "name": "单链测试",
                            "filename": "single-link.json",
                            "format": "json",
                            "content": __import__("json").dumps(payload, ensure_ascii=False),
                        },
                    )
                    self.assertEqual(created.status_code, 201, created.text)
                    board = client.get("/api/projects/1/signals").json()
                    self.assertGreaterEqual(len(board.get("work_signals", [])), 1)
                    self.assertGreaterEqual(len(board.get("signals", [])), 1)


if __name__ == "__main__":
    unittest.main()
