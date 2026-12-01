import json
from unittest.mock import patch

import httpx
from test_workbench import WorkbenchFixture


class NotionKbTests(WorkbenchFixture):
    def test_optional_notion_database_sync_for_materials_and_topics(self):
        base = '/api/projects/1/notion-kb'
        # Default is optional / unconfigured
        initial = self.client.get(base).json()
        self.assertFalse(initial['token_saved'])
        self.assertEqual(initial['materials_database'], '')

        db_url = 'https://www.notion.so/workspace/11111111222233334444555566667777?v=abcdef'
        saved = self.client.put(
            base,
            json={
                'token': 'ntn_secret_demo_token',
                'materials_database': db_url,
                'topics_database': db_url,
                'auto_sync_materials': False,
                'auto_sync_topics': False,
            },
        ).json()
        self.assertTrue(saved['token_saved'])
        self.assertNotIn('ntn_secret_demo_token', json.dumps(saved))

        # Seed a 4-lane work signal + reader signal so both materials and topics exist
        import app
        import reader_signals

        with app.database() as conn:
            reader_signals.ingest_work_signal(
                conn,
                1,
                'peer',
                'xiaohongshu',
                {
                    'url': 'https://www.xiaohongshu.com/explore/66aa11bb',
                    'title': '新手倒车入库总压线？三点对齐一把进',
                    'author': '老司机阿明',
                    'body': '右后视镜看到库角消失立刻打死方向盘，回正时机看车身平行。',
                    'image_texts': [{'text': '步骤一：对肩线；步骤二：看右镜库角；步骤三：车身平行回正'}],
                    'metrics': {'likes': 1280, 'collects': 960, 'comments': 85},
                    'reader_comments': [
                        {'reader': '学车小王', 'quote': '为什么我按这个方法总是右边窄左边宽？'},
                        {'reader': '拿证一周', 'quote': '地下车库窄车位怎么判断打死时机？'},
                    ],
                },
                run_id=1,
                material_id=1,
            )
        self.client.post(
            '/api/projects/1/signals',
            json={
                'lane': 'peer',
                'quote': '为什么我按这个方法总是右边窄左边宽？',
                'source_url': 'https://www.xiaohongshu.com/explore/66aa11bb',
                'reader': '学车小王',
                'author': '老司机阿明',
                'source_label': '新手倒车入库总压线',
            },
        ).raise_for_status()
        self.client.post(
            '/api/projects/1/signals',
            json={
                'lane': 'own',
                'quote': '为什么我按这个方法总是右边窄左边宽？',
                'source_url': 'https://www.bilibili.com/video/BV1demo',
                'reader': '本号粉丝',
                'author': '我',
                'source_label': '本号评论区',
            },
        ).raise_for_status()

        schema_props = {'名称': {'type': 'title'}}
        created_pages = []
        patched_props = []

        orig_request = httpx.Client.request

        def fake_notion_http(self_http, method, url, *args, **kwargs):
            url_s = str(url)
            if 'api.notion.com' not in url_s:
                return orig_request(self_http, method, url, *args, **kwargs)
            payload = kwargs.get('json') or {}
            req = httpx.Request(method, url_s)
            if method == 'GET' and '/databases/' in url_s:
                return httpx.Response(
                    200,
                    json={'id': '11111111222233334444555566667777', 'title': [{'plain_text': '我的内容知识库'}], 'properties': schema_props},
                    request=req,
                )
            if method == 'PATCH' and '/databases/' in url_s:
                patched_props.append(payload['properties'])
                for k, v in payload['properties'].items():
                    ftype = next(iter(v.keys()))
                    schema_props[k] = {'type': ftype}
                return httpx.Response(200, json={'properties': schema_props}, request=req)
            if method == 'POST' and url_s.endswith('/pages'):
                created_pages.append(payload)
                idx = len(created_pages)
                pid = f'{idx:032x}'
                return httpx.Response(200, json={'id': pid, 'url': f'https://www.notion.so/{pid}'}, request=req)
            return httpx.Response(404, json={}, request=req)

        with patch.object(httpx.Client, 'request', new=fake_notion_http):
            chk = self.client.post(base + '/check')
            chk.raise_for_status()
            self.assertIn('我的内容知识库', chk.json()['message'])
            self.assertTrue(len(patched_props) >= 1)

            mat = self.client.post(base + '/sync-materials').json()
            self.assertEqual(mat['synced'], 2)  # 1 work + 1 distinct own quote URL
            # Second sync is deduplicated (0 newly created)
            mat_again = self.client.post(base + '/sync-materials').json()
            self.assertEqual(mat_again['synced'], 0)

            # Lock a topic and sync topics
            board = self.client.get('/api/projects/1/signals').json()
            self.assertTrue(len(board['shortlist']) >= 1)
            self.client.post('/api/projects/1/signals/lock', json={'problem': board['shortlist'][0]['problem']}).raise_for_status()

            top = self.client.post(base + '/sync-topics').json()
            self.assertGreaterEqual(top['synced'], 1)
            top_again = self.client.post(base + '/sync-topics').json()
            self.assertEqual(top_again['synced'], 0)

        # Check structured Notion properties & blocks were populated cleanly
        types_written = [p['properties']['数据类型']['select']['name'] for p in created_pages]
        self.assertIn('采集作品', types_written)
        self.assertIn('已锁选题', types_written)

    def test_one_click_bootstrap_databases_and_oauth_flow(self):
        import os
        from urllib.parse import parse_qs, urlsplit

        base = '/api/projects/1/notion-kb'
        orig_request = httpx.Client.request
        created_dbs = []

        def fake_http(self_http, method, url, *args, **kwargs):
            url_s = str(url)
            if 'api.notion.com' not in url_s:
                return orig_request(self_http, method, url, *args, **kwargs)
            payload = kwargs.get('json') or {}
            req = httpx.Request(method, url_s)
            if method == 'POST' and url_s.endswith('/oauth/token'):
                return httpx.Response(200, json={'access_token': 'ntn_oauth_tok_999', 'workspace_name': '个人知识库'}, request=req)
            if method == 'POST' and url_s.endswith('/databases'):
                created_dbs.append(payload)
                idx = len(created_dbs)
                dbid = f'{idx:032d}'
                return httpx.Response(200, json={'id': dbid, 'url': f'https://www.notion.so/{dbid}'}, request=req)
            return httpx.Response(404, json={}, request=req)

        with (
            patch.dict(os.environ, {'DM_NOTION_OAUTH_CLIENT_ID': 'cid_1', 'DM_NOTION_OAUTH_CLIENT_SECRET': 'csec_1'}),
            patch.object(httpx.Client, 'request', new=fake_http),
        ):
            state_info = self.client.get(base).json()
            self.assertTrue(state_info['oauth_available'])

            start = self.client.get(base + '/oauth/start').json()
            qs = parse_qs(urlsplit(start['authorize_url']).query)
            cb = self.client.get(f"/api/notion-kb/oauth/callback?code=auth_code_1&state={qs['state'][0]}")
            self.assertEqual(cb.status_code, 200)
            self.assertTrue(self.client.get(base).json()['token_saved'])

            boot = self.client.post(
                base + '/bootstrap',
                json={'parent_page': 'https://www.notion.so/My-Page-aaaabbbbccccddddeeeeffff00001111'},
            )
            boot.raise_for_status()
            bdata = boot.json()
            self.assertEqual(len(created_dbs), 2)
            self.assertTrue(bdata['auto_sync_materials'])
            self.assertTrue(bdata['auto_sync_topics'])
            self.assertIn('00000000000000000000000000000001', bdata['materials_database'])
            self.assertIn('00000000000000000000000000000002', bdata['topics_database'])
            for db_payload in created_dbs:
                self.assertIn('数据类型', db_payload['properties'])
                self.assertIn('采集维度', db_payload['properties'])
                self.assertIn('收录日期', db_payload['properties'])
