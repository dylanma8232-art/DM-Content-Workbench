from unittest.mock import Mock, patch
import time
import json
import sqlite3
from contextlib import closing
import app
from test_workbench import WorkbenchFixture



class PluginCollectionFixture(WorkbenchFixture):
    def setUp(self):
        super().setUp()
        stub = patch('collection_depth.enrich', side_effect=lambda platform, rows, **kwargs: rows)
        stub.start()
        self.addCleanup(stub.stop)
        media = patch('content_media.enrich_media', side_effect=lambda platform, item, deadline, **kwargs: dict(item))
        media.start()
        self.addCleanup(media.stop)
        env = patch.dict('os.environ', {'DM_MODEL_BASE_URL': '', 'DM_MODEL_NAME': ''})
        env.start()
        self.addCleanup(env.stop)

    base = '/api/projects/1/collection-tasks'

    def task(self, **values):
        data = dict(platform='bilibili', mode='topic', query='AI科普', limit=5)
        data.update(values)
        response = self.client.post(self.base, json=data)
        response.raise_for_status()
        return response.json()

    def start_attempt(self, path):
        with patch('collection_reader.read') as reader, patch('collection_browser.read') as browser:
            response = self.client.post(path + '/run')
        reader.assert_not_called()
        browser.assert_not_called()
        response.raise_for_status()
        task = response.json()['task']
        self.assertEqual(task['status'], 'browser')
        token = task['attempt_token']
        self.assertIsInstance(token, str)
        self.assertTrue(token)
        self.assertEqual(self.client.get(path).json()['attempt_token'], token)
        return token

    def collect(self, path, items):
        token = self.start_attempt(path)
        response = self.client.post(path + '/results', json={'attempt_token': token, 'items': items})
        response.raise_for_status()
        return response.json()


class CollectionTaskTests(PluginCollectionFixture):
    def test_comment_migration_on_empty_and_pre_project_databases(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy), closing(sqlite3.connect(':memory:')) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute('CREATE TABLE runs(id INTEGER PRIMARY KEY,name TEXT,stage INTEGER,payload TEXT,created TEXT DEFAULT CURRENT_TIMESTAMP)')
                if legacy:
                    conn.execute('''CREATE TABLE collection_tasks(id INTEGER PRIMARY KEY,project_id INTEGER,platform TEXT,mode TEXT,
                        query TEXT,url TEXT,"limit" INTEGER,status TEXT,attempt_token TEXT,receipt TEXT,signature TEXT,created TEXT)''')
                    conn.execute("INSERT INTO collection_tasks(id,project_id,platform,mode) VALUES(9,1,'x','account')")
                    payload = dict(config=dict(collection_task_id=9,format='platform'),materials=[dict(id=1,raw=dict(
                        external_id='123',url='https://x.com/editor/status/123',reader_comments=[dict(quote='以前收过')]))])
                    conn.execute("INSERT INTO runs(name,stage,payload) VALUES('旧批次',1,?)",(json.dumps(payload),))
                    conn.commit()
                for attempt in range(2):
                    app.initialize(conn)
                    conn.commit()
                    rows = conn.execute('SELECT project,lane,quote FROM collection_comments').fetchall()
                    self.assertEqual([tuple(row) for row in rows], [(1,'peer','以前收过')] if legacy else [])

    def test_cleaning_preview_uses_unsaved_rules_without_modifying_batch(self):
        path = '/api/projects/1/cleaning-preview'
        rules = dict(min_length=1,dedup_mode='exact',dedup_threshold=.85,exclude_terms='',exclude_title_terms='',remove_links=False,require_source_url=False)
        self.assertFalse(self.client.post(path,json=rules).json()['rows'])
        run = self.create()
        before = self.client.get(f'/api/runs/{run}').json()
        result = self.client.post(path,json=rules).json()
        self.assertEqual(result['run_id'],run)
        self.assertEqual([row['reason'] for row in result['rows']],['保留','正文重复'])
        self.assertEqual(result['rows'][1]['same_as'],1)
        changed = self.client.post(path,json=dict(rules,min_length=100)).json()
        self.assertTrue(all(row['reason']=='低于最短正文长度' for row in changed['rows']))
        self.assertEqual(before,self.client.get(f'/api/runs/{run}').json())

    def test_existing_project_db_backfills_its_own_comments_once(self):
        project = self.client.post('/api/projects',json={'name':'第二个项目'}).json()['id']
        tasks = f'/api/projects/{project}/collection-tasks'
        task = self.client.post(tasks,json=dict(platform='bilibili',mode='topic',query='演示',limit=3,signal_lane='ai_material')).json()
        record = dict(external_id='av1',title='示例',body='正文',author='作者',url='https://www.bilibili.com/video/av1',reader_comments=[dict(quote='旧评论')])
        path = tasks+'/'+str(task['id'])
        self.collect(path,[record])
        with app.database() as conn:
            conn.execute('DROP TABLE collection_comments')
        for attempt in range(2):
            with app.database() as conn:
                app.initialize(conn)
                self.assertEqual([tuple(row) for row in conn.execute('SELECT project,lane,quote FROM collection_comments')],
                                 [(project,'ai_material','旧评论')])
        feedback = self.collect(path,[record])['comment_feedback'][0]
        self.assertEqual((feedback['new'],feedback['seen']),(0,1))

    def test_comment_limits_migrate_and_keep_old_client_updates(self):
        task = self.task()
        self.assertEqual(20,task['comment_limit'])
        path = f"{self.base}/{task['id']}"
        with app.database() as conn:
            conn.execute('ALTER TABLE collection_tasks DROP COLUMN comment_limit')
            app.collection_tasks.initialize(conn)
        self.assertEqual(20,self.client.get(path).json()['comment_limit'])
        settings = {'limit':4,'minutes':0}
        for value in (-1,21,True,2.5):
            self.assertEqual(422,self.client.put(path,json={**settings,'comment_limit':value}).status_code)
        for value in (20,3,0):
            self.assertEqual(value,self.client.put(path,json={**settings,'comment_limit':value}).json()['comment_limit'])
            self.assertEqual(value,self.client.put(path,json=settings).json()['comment_limit'])

    def test_comment_feedback_for_each_work_and_disabled_collection(self):
        def item(index, comments, status):
            return dict(external_id=f'av{index}',title=f'作品{index}',url=f'https://www.bilibili.com/video/av{index}',
                        body='正文',author='作者',comment_read_status=status,reader_comments=[{'quote':text} for text in comments])
        path = self.base+'/'+str(self.task(comment_limit=2)['id'])
        items = [item(1,['甲','甲','乙','丙'],'read'),item(2,[],'time_limit'),item(3,['丁'],'read')]
        receipt = self.collect(path,items)
        feedback = receipt['comment_feedback']
        self.assertEqual([2,0,1],[row['new'] for row in feedback])
        again = self.collect(path,[item(1,['乙','新评论'],'read')])
        self.assertEqual((1,1),(again['comment_feedback'][0]['new'],again['comment_feedback'][0]['seen']))
        self.assertIsNone(again['run_id'])
        self.assertEqual([2,0,1],[row['count'] for row in feedback])
        self.assertEqual(['','详情读取超时','当前页面可读取的去重评论不足上限'],[row['reason'] for row in feedback])
        detail_path = f"/api/projects/1/collection-materials/{receipt['run_id']}/1"
        self.assertEqual({'count':2,'limit':2,'reason':''},self.client.get(detail_path).json()['comments'])
        self.client.put(path,json={'limit':5,'minutes':0,'comment_limit':0}).raise_for_status()
        receipt = self.collect(path,items)
        self.assertTrue(all(row['limit']==row['count']==0 and '关闭' in row['reason'] for row in receipt['comment_feedback']))
        self.assertEqual(0,receipt['reader_signals_added'])
        self.assertEqual(2,self.client.get(detail_path).json()['comments']['limit'])

    def test_platform_batch_hands_off_to_different_cloud_workers(self):
        import json
        bots = '/api/projects/1/bots'
        for stage in ('cleaning', 'analysis'):
            self.client.put(bots+'/admin/'+stage, json=dict(name=stage, enabled=True, worker_token=stage)).raise_for_status()
            self.client.put(bots+'/admin/bindings/'+stage, json=dict(bot_id=stage, instruction='按项目规则处理')).raise_for_status()
        path = self.base + '/' + str(self.task()['id'])
        entry = dict(external_id='av1', title='作品', author='账号甲', body='新手怎样选工具', url='https://www.bilibili.com/video/av1')
        batch = self.collect(path, [entry])['run_id']
        headers = {'Authorization':'Bearer cleaning'}
        job = self.client.post(bots+'/pull', headers=headers).json()
        self.assertEqual((batch, 'cleaning'), (job['run_id'], job['stage_id']))
        output = {'cleaned':[dict(id=1, body=entry['body'], reason='保留')]}
        self.client.post(bots+'/jobs/'+job['job_id']+'/finish', headers=headers, json=dict(
            lease_id=job['lease_id'], status='succeeded', result={'content':json.dumps(output)})).raise_for_status()
        next_job = self.client.post(bots+'/pull', headers={'Authorization':'Bearer analysis'}).json()
        self.assertEqual((batch, 'analysis'), (next_job['run_id'], next_job['stage_id']))
        self.collect(path, [entry])
        self.assertEqual(2, len(self.client.get(bots+'/jobs').json()['jobs']))

    def test_signal_lane_migrates_existing_tasks_once(self):
        topic = self.task()
        account = self.task(mode='account', query='123')
        with app.database() as conn:
            conn.execute('ALTER TABLE collection_tasks DROP COLUMN signal_lane')
            app.collection_tasks.initialize(conn)
            lanes = dict(conn.execute('SELECT id,signal_lane FROM collection_tasks'))
            self.assertEqual(lanes[topic['id']], 'trend')
            self.assertEqual(lanes[account['id']], 'peer')
            conn.execute("UPDATE collection_tasks SET signal_lane='ai_material' WHERE id=?", (account['id'],))
            app.collection_tasks.initialize(conn)
        self.assertEqual(self.client.get(f"{self.base}/{account['id']}").json()['signal_lane'], 'ai_material')

    def test_signal_lane_settings_and_reader_comment_ingestion(self):
        self.assertEqual(self.task()['signal_lane'], 'trend')
        self.assertEqual(self.task(mode='account', query='123')['signal_lane'], 'peer')
        task = self.task(signal_lane='ai_material')
        path = f"{self.base}/{task['id']}"
        settings = {'limit': 4, 'minutes': 0}
        self.assertEqual(self.client.put(path, json=settings).json()['signal_lane'], 'ai_material')
        item = dict(external_id='av1', title='原作', body='正文', author='作者', url='https://www.bilibili.com/video/av1')
        for lane in ('ai_material', 'own'):
            response = self.client.put(path, json=settings | {'signal_lane': lane})
            self.assertEqual(response.json()['signal_lane'], lane)
            comment = {'quote': '怎么修改字幕？', 'reader': lane}
            self.collect(path, [dict(item, reader_comments=[comment])])
        with app.database() as conn:
            self.assertEqual(dict(conn.execute('SELECT reader,lane FROM reader_signals WHERE project=1')),
                             {'ai_material': 'ai_material', 'own': 'own'})
        self.assertEqual(self.client.put(path, json=settings | {'signal_lane': None}).json()['signal_lane'], 'trend')
        self.assertEqual(self.client.put(path, json=settings | {'signal_lane': 'scene'}).status_code, 422)
        self.assertEqual(self.client.post(self.base, json=dict(platform='x', mode='topic', query='AI', limit=5,
                                                               signal_lane='scene')).status_code, 422)

    def test_topic_author_discovery_counts_distinct_saved_works(self):
        topic = self.task()
        path = f"{self.base}/{topic['id']}"
        first = dict(external_id='av1', title='作品一', body='正文', author='12345',
                     url='https://www.bilibili.com/video/av1')
        second = dict(first, external_id='av2', url='https://www.bilibili.com/video/av2')
        anonymous = dict(first, author='', external_id='av3', url='https://www.bilibili.com/video/av3')
        self.collect(path, [first, second, anonymous])
        self.collect(path, [dict(first, title='作品一（更新）')])
        response = self.client.get(path + '/authors').json()
        self.assertEqual(response, {'total': 1, 'authors': [dict(author='12345', count=2, query='',
                         title='作品一（更新）', url=first['url'], task_id=None)]})
        other = self.task(query='另一话题')
        self.assertEqual(self.client.get(f"{self.base}/{other['id']}/authors").json()['authors'], [])
        project = self.client.post('/api/projects', json={'name': '另一个项目'}).json()['id']
        self.assertEqual(self.client.get(f"/api/projects/{project}/collection-tasks/{topic['id']}/authors").status_code, 404)

    def test_author_handle_from_work_and_existing_account_task(self):
        topic = self.task(platform='x')
        path = f"{self.base}/{topic['id']}"
        work = dict(external_id='123', title='原作', body='正文', author='显示名', url='https://x.com/SomeOne/status/123')
        self.collect(path, [work])
        candidate = self.client.get(path + '/authors').json()['authors'][0]
        self.assertEqual(candidate['query'], 'SomeOne')
        self.assertIsNone(candidate['task_id'])
        account = self.task(platform='x', mode='account', query=candidate['query'].lower())
        self.assertEqual(self.client.get(path + '/authors').json()['authors'][0]['task_id'], account['id'])
        self.assertEqual(self.client.get(f"{self.base}/{account['id']}/authors").status_code, 422)

    def test_six_fixed_platforms_and_project_isolation(self):
        platforms = self.client.get(self.base).json()['platforms']
        self.assertEqual({p['id'] for p in platforms}, {'instagram','tiktok','douyin','xiaohongshu','bilibili','x'})
        self.assertEqual(self.client.post(self.base, json=dict(platform='youtube',mode='topic',query='AI',limit=5)).status_code,422)
        task=self.task()
        project=self.client.post('/api/projects',json={'name':'另一个'}).json()['id']
        self.assertEqual(self.client.get(f'/api/projects/{project}/collection-tasks/{task["id"]}').status_code,404)
        self.assertEqual(self.client.post(self.base,json=dict(platform='x',mode='account',query='https://evil.test/name',limit=5)).status_code,422)

    def test_real_flow_idempotency_changed_content_and_stale_browser_attempt(self):
        task=self.task()
        path=f'{self.base}/{task["id"]}'
        item=dict(external_id='BV1xx411c7mD',title='AI科普',body='具体原文',url='https://www.bilibili.com/video/BV1xx411c7mD',author='作者')
        token = self.start_attempt(path)
        payload = {'attempt_token': token, 'items': [item]}
        first = self.client.post(path + '/results', json=payload).json()
        with patch('content_pipeline.process') as process:
            self.assertEqual(self.client.post(path + '/results', json=payload).json(), first)
            changed = dict(payload, items=[dict(item, body='修改后的正文')])
            self.assertEqual(self.client.post(path + '/results', json=changed).status_code, 409)
            process.assert_not_called()
        second = self.collect(path, [item])
        self.assertEqual(self.client.post(path + '/results', json=payload).status_code, 409)
        self.assertEqual(first['added'],1)
        self.assertEqual(second['duplicates'],1)
        self.assertEqual(second['batch_partial'], 0)
        self.assertIsNone(second['run_id'])
        latest = self.client.get(self.base).json()['tasks'][0]
        self.assertIsNone(latest['run_id'])
        self.assertEqual(latest['last_run_id'], first['run_id'])
        changed = self.collect(path, [dict(item, body='更正后的原文')])
        self.assertEqual(changed['updated'],1)
        self.assertEqual(self.client.get(path).json()['run_id'], changed['run_id'])
        old=self.client.get('/api/runs/'+str(first['run_id'])).json()
        self.assertEqual(old['payload']['materials'][0]['body'],'具体原文')

    def test_edit_preserves_history_and_expires_browser_attempt(self):
        task = self.task()
        path = f'{self.base}/{task["id"]}'
        items = [dict(external_id=key, title='作品', body='原始证据', author='作者',
                      url=f'https://www.bilibili.com/video/{key}') for key in ('av1', 'av2')]
        result = self.collect(path, items)
        token = self.start_attempt(path)
        batch = '/api/runs/' + str(result['run_id'])
        history = self.client.get(batch).json()
        unchanged = self.client.put(path, json={'limit': 5, 'minutes': 0}).json()
        self.assertEqual(unchanged['attempt_token'], token)
        edited = self.client.put(path, json={'limit': 1, 'minutes': 47}).json()
        self.assertEqual((edited['id'], edited['last_run_id'], edited['status']), (task['id'], result['run_id'], 'ready'))
        self.assertAlmostEqual(edited['due'], time.time() + 47 * 60, delta=5)
        with patch('collection_depth.enrich') as enrich:
            response = self.client.post(path + '/results', json={'attempt_token': token, 'items': items})
            self.assertEqual(response.status_code, 409)
            enrich.assert_not_called()
        self.client.post(path + '/reprocess').raise_for_status()
        self.assertEqual(self.client.get(batch).json(), history)
        token = self.start_attempt(path)
        self.assertEqual(self.client.post(path + '/results', json={'attempt_token': token, 'items': items}).status_code, 422)

    def test_edit_validation_scope_and_active_lease(self):
        task = self.task()
        path = f'{self.base}/{task["id"]}'
        settings = {'limit': 2, 'minutes': 0}
        for invalid in ({'query': '另一目标'}, {'limit': 51}, {'minutes': -1}):
            self.assertEqual(self.client.put(path, json=settings | invalid).status_code, 422)
        self.assertEqual(self.client.put(path.replace('/projects/1/', '/projects/2/'), json=settings).status_code, 404)
        token = self.start_attempt(path)
        payload = {'attempt_token': token, 'items': []}

        def during_processing(platform, records, *args, **kwargs):
            self.assertEqual(self.client.put(path, json=settings).status_code, 409)
            self.assertEqual(self.client.post(path + '/results', json=payload).status_code, 409)
            active = self.client.post(path + '/run').json()
            self.assertTrue(active['in_progress'])
            self.assertEqual(active['task']['attempt_token'], token)
            return records

        with patch('content_pipeline.process', side_effect=during_processing) as process:
            self.client.post(path + '/results', json=payload).raise_for_status()
            process.assert_called_once()
        self.assertEqual(self.client.get(path).json()['limit'], 5)

    def test_scheduler_rechecks_after_switch_to_manual(self):
        task = self.task(minutes=60)
        path = f'{self.base}/{task["id"]}'
        with app.database() as conn:
            conn.execute('UPDATE collection_tasks SET due=0 WHERE id=?', (task['id'],))
        def pause_after_selection():
            self.client.put(path, json={'limit': 5, 'minutes': 0}).raise_for_status()
            return False
        stop = Mock()
        stop.is_set.side_effect = pause_after_selection
        with patch('collection_reader.read') as reader:
            app.app.state.collect_due(stop)
            reader.assert_not_called()
        self.assertEqual(self.client.get(path).json()['status'], 'ready')

    def test_only_original_task_accepts_plugin_results(self):
        path = self.base+'/'+str(self.task(minutes=5)['id'])
        other_path = self.base+'/'+str(self.task(query='其他任务')['id'])
        other = self.client.get(other_path).json()
        self.start_attempt(path)
        paused = self.client.get(path).json()
        self.assertIsNone(paused['next_run'])
        callback = {'attempt_token':paused['attempt_token'],'items':[]}
        self.assertEqual(self.client.post(other_path+'/results',json=callback).status_code,409)
        self.client.post(path+'/results',json=callback).raise_for_status()
        self.assertEqual(self.client.get(path).json()['status'],'completed')
        self.assertEqual(self.client.get(other_path).json(),other)

    def test_low_quality_return_has_no_actionable_material(self):
        task = self.task()
        self.assertIsNone(task['next_run'])
        path = f'{self.base}/{task["id"]}'
        item = dict(external_id='av7',title='作品',body='正文',author='作者',url='https://www.bilibili.com/video/av7')
        self.collect(path, [dict(item, content_level='detail_text')])
        result = self.collect(path, [item])
        self.assertEqual((result['skipped_quality'],result['source_duplicates'],result['batch_partial'],result['imported']),(1,0,0,0))
        self.assertIsNone(result['run_id'])
        self.assertTrue(self.client.get(path).json()['message'])

    def test_ai_material_lane_metrics_library_readiness_and_x_article(self):
        import connections
        article = {
            'title': 'Six Bots Workflow',
            'blocks': [
                {'type': 'header-two', 'text': 'Architecture'},
                {'type': 'unstyled', 'text': 'Every morning three collectors scan pain points.'},
                {'type': 'atomic', 'entityRanges': [{'key': 0}]},
            ],
            'entityMap': [{'key': '0', 'value': {'data': {'markdown': '```yaml\ncron: 08:00\n```'}}}],
        }
        art_title, rendered, _ = connections._x_article_body(article)
        self.assertEqual(art_title, 'Six Bots Workflow')
        self.assertIn('## Architecture', rendered)
        self.assertIn('cron: 08:00', rendered)

        task = self.task(platform='x', mode='topic', query='AI Agent', signal_lane='ai_material')
        self.assertEqual(task['signal_lane'], 'ai_material')
        path = f"{self.base}/{task['id']}"
        item = {
            'external_id': '998877',
            'title': 'AI Agent 实测拆解',
            'body': '完整展示多步自动化脚本与成本对比。',
            'author': 'BuilderX',
            'url': 'https://x.com/BuilderX/status/998877',
            'content_level': 'detail_text',
            'metrics': {'likes': 1250, 'collects': 640, 'comments': 48, 'shares': 210, 'views': 54000},
            'comment_read_status': 'read',
            'reader_comments': [{'reader': 'dev1', 'quote': '请问本地跑这套脚本需要多少显存？'}],
        }
        receipt = self.collect(path, [item])
        self.assertEqual(receipt['reader_signals_added'], 1)
        self.assertEqual(receipt['comment_feedback'][0]['count'], 1)
        lib = self.client.get('/api/projects/1/library/materials').json()['items'][0]
        self.assertEqual(lib['metrics']['likes'], 1250)
        self.assertEqual(lib['readiness'], 'L2')
        signals = self.client.get('/api/projects/1/signals').json()
        self.assertEqual(len(signals['work_signals']), 1)
        self.assertEqual(signals['work_signals'][0]['lane'], 'ai_material')
