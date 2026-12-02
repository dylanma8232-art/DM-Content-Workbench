import json
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from test_workbench import WorkbenchFixture
import app
import updater


class SocialSingleLinkAndUpdaterTests(WorkbenchFixture):
    def test_x_thread_reconstructs_self_chain_quotes_replies_and_code_blocks(self):
        id1 = "1985660000000001001"
        id2 = "1985660000000001002"
        id3 = "1985660000000001003"
        id_quote = "1985660000000000900"
        synd_posts = {
            id1: {
                "id_str": id1,
                "user": {"screen_name": "alice"},
                "favorite_count": 88,
                "conversation_count": 5,
                "text": "第一条长推导语 https://t.co/abc",
                "entities": {"urls": [{"url": "https://t.co/abc", "expanded_url": "https://example.org/guide"}]},
                "quoted_tweet": {
                    "id_str": id_quote,
                    "user": {"screen_name": "bob"},
                    "text": "被引用的原始痛点讨论",
                },
                "mediaDetails": [{"type": "photo", "media_url_https": "https://pbs.twimg.com/media/slide1.jpg"}],
            },
            id2: {
                "id_str": id2,
                "user": {"screen_name": "alice"},
                "in_reply_to_status_id_str": id1,
                "text": "第二条实操拆解",
                "article": {"title": "完整自动化指南", "preview_text": "先配置本地目录"},
            },
            id3: {
                "id_str": id3,
                "user": {"screen_name": "reader_one"},
                "in_reply_to_status_id_str": id1,
                "text": "请问 Windows 路径有空格会报错吗？",
            },
            id_quote: {
                "id_str": id_quote,
                "user": {"screen_name": "bob"},
                "text": "被引用的原始痛点讨论（完整版）",
            },
        }
        page_1001 = f'"rest_id":"{id2}" "rest_id":"{id3}"'
        page_1002 = (
            '{"content_state":{"blocks":['
            '{"type":"header-two","text":"步骤一"},'
            '{"type":"unstyled","text":"先配置本地目录并启动服务"},'
            '{"type":"atomic","text":""}'
            ']}}'
            '<div class="x-article-code group"><pre><code>python tools/start_local_workbench.py</code></pre></div>'
        )

        def fake_fetch(url, headers=None, *, fixed_proxy_host=None):
            if "cdn.syndication.twimg.com/tweet-result" in url:
                tid = url.split("id=")[1].split("&")[0]
                if tid in synd_posts:
                    return json.dumps(synd_posts[tid]).encode("utf-8"), "utf-8"
                raise HTTPException(502, "missing")
            if url == f"https://x.com/alice/status/{id1}":
                return page_1001.encode("utf-8"), "utf-8"
            if url == f"https://x.com/alice/status/{id2}":
                return page_1002.encode("utf-8"), "utf-8"
            if "api.fxtwitter.com" in url:
                # Simulate FxTwitter outage to verify standalone thread fallback!
                raise HTTPException(502, "fxtwitter unavailable")
            raise AssertionError(f"Unexpected URL: {url}")

        with (
            patch("connections.fetch_source", side_effect=fake_fetch),
            patch("social_single_link.content_media.download_image", return_value=(b"\x89PNG\r\n\x1a\n", "image/png")),
            patch("social_single_link.content_media.ocr_image", return_value="配图里的关键参数对比表"),
        ):
            res = self.client.post("/api/import-link-preview", json={"url": f"https://x.com/alice/status/{id1}"})
            self.assertEqual(res.status_code, 200, res.text)
            item = res.json()

        self.assertEqual(item["author"], "@alice")
        self.assertEqual(item["thread_meta"]["post_count"], 2)
        self.assertEqual(item["thread_meta"]["quoted_count"], 1)
        self.assertEqual(item["thread_meta"]["reply_count"], 1)
        self.assertEqual(item["thread_meta"]["ocr_count"], 1)
        self.assertIn("https://example.org/guide", item["body"])
        self.assertIn("python tools/start_local_workbench.py", item["body"])
        self.assertIn("被引用的原始痛点讨论（完整版）", item["body"])
        self.assertIn("配图里的关键参数对比表", item["body"])
        self.assertEqual(item["reader_comments"][0]["quote"], "请问 Windows 路径有空格会报错吗？")

    def test_instagram_carousel_embed_and_ocr_import(self):
        embed_html = (
            '<span class="UsernameText">insta_creator</span>'
            '<div class="Caption">3 步搞定桌面效率整理</div>'
            '\\"edge_sidecar_to_children\\":{'
            '\\"id\\":\\"1\\",\\"is_video\\":false,\\"display_url\\":\\"https:\\\\/\\\\/cdn.example.org\\\\/ig1.jpg\\",'
            '\\"id\\":\\"2\\",\\"is_video\\":false,\\"display_url\\":\\"https:\\\\/\\\\/cdn.example.org\\\\/ig2.jpg\\"'
            '}'
        )
        with (
            patch("connections.fetch_source", return_value=(embed_html.encode("utf-8"), "utf-8")),
            patch("social_single_link.content_media.download_image", return_value=(b"\xff\xd8\xff\xe0", "image/jpeg")),
            patch("social_single_link.content_media.ocr_image", side_effect=["第一页图卡清单", "第二页避坑总结"]),
        ):
            res = self.client.post(
                "/api/import-link-preview",
                json={"url": "https://www.instagram.com/p/C9xYz123Abc/?utm_source=ig_web"},
            )
            self.assertEqual(res.status_code, 200, res.text)
            item = res.json()

        self.assertEqual(item["author"], "@insta_creator")
        self.assertEqual(item["url"], "https://www.instagram.com/p/C9xYz123Abc")
        self.assertEqual(len(item["media"]), 2)
        self.assertEqual(item["thread_meta"]["slide_count"], 2)
        self.assertEqual(item["thread_meta"]["ocr_count"], 2)
        self.assertIn("第一页图卡清单", item["body"])
        self.assertIn("第二页避坑总结", item["body"])

    def test_git_auto_updater_check_apply_dirty_and_busy_guards(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            remote = base / "remote.git"
            upstream = base / "upstream"
            local_clone = base / "local"
            data_dir = local_clone / ".dm-data"

            subprocess.run(["git", "init", "--bare", "-b", "main", str(remote)], check=True, capture_output=True)
            subprocess.run(["git", "clone", str(remote), str(upstream)], check=True, capture_output=True)
            for key, val in (("user.name", "dylanma8232-art"), ("user.email", "243909267+dylanma8232-art@users.noreply.github.com")):
                subprocess.run(["git", "-C", str(upstream), "config", key, val], check=True)
            (upstream / "app_ver.txt").write_text("v1\n", encoding="utf-8")
            (upstream / ".gitignore").write_text(".dm-data/\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(upstream), "add", "."], check=True)
            subprocess.run(["git", "-C", str(upstream), "commit", "-m", "initial v1"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(upstream), "push", "-u", "origin", "main"], check=True, capture_output=True)

            subprocess.run(["git", "clone", str(remote), str(local_clone)], check=True, capture_output=True)
            data_dir.mkdir(parents=True, exist_ok=True)
            user_note = data_dir / "keep-me.txt"
            user_note.write_text("precious local user data", encoding="utf-8")

            checked0 = updater.check_for_updates(local_clone, data_dir)
            self.assertTrue(checked0["supported"])
            self.assertFalse(checked0["update_available"])
            self.assertEqual(checked0["behind_count"], 0)

            # Push a new commit upstream
            (upstream / "app_ver.txt").write_text("v2\n", encoding="utf-8")
            subprocess.run(["git", "-C", str(upstream), "commit", "-am", "feat: upgrade to v2"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(upstream), "push", "origin", "main"], check=True, capture_output=True)

            checked1 = updater.check_for_updates(local_clone, data_dir)
            self.assertTrue(checked1["update_available"])
            self.assertEqual(checked1["behind_count"], 1)

            # Busy workbench guard refuses immediate apply
            with app.database() as conn:
                conn.execute("CREATE TABLE IF NOT EXISTS generating(run_id INTEGER PRIMARY KEY, owner TEXT, expires REAL)")
                conn.execute("INSERT OR REPLACE INTO generating(run_id, owner, expires) VALUES (1, 'u', ?)", (time.time() + 60,))
            with self.assertRaises(HTTPException) as busy_err:
                updater.apply_update(local_clone, data_dir, database=app.database)
            self.assertEqual(busy_err.exception.status_code, 409)
            with app.database() as conn:
                conn.execute("DELETE FROM generating")

            # Dirty tracked file guard refuses overwrite
            (local_clone / "app_ver.txt").write_text("dirty edit\n", encoding="utf-8")
            with self.assertRaises(HTTPException) as dirty_err:
                updater.apply_update(local_clone, data_dir)
            self.assertEqual(dirty_err.exception.status_code, 409)

            # Restore clean worktree and apply update; user data stays untouched!
            subprocess.run(["git", "-C", str(local_clone), "checkout", "--", "app_ver.txt"], check=True)
            applied = updater.apply_update(local_clone, data_dir, database=app.database)
            self.assertTrue(applied["updated"])
            self.assertEqual(applied["behind_count"], 0)
            self.assertEqual((local_clone / "app_ver.txt").read_text(encoding="utf-8"), "v2\n")
            self.assertEqual(user_note.read_text(encoding="utf-8"), "precious local user data")

        # Verify HTTP endpoints
        r_get = self.client.get("/api/system/update")
        self.assertEqual(r_get.status_code, 200)
        r_put = self.client.put("/api/system/update/settings", json={"mode": "notify"})
        self.assertEqual(r_put.status_code, 200)
        self.assertEqual(r_put.json()["mode"], "notify")
