import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4

import app
from reader_signals import ingest_comments, initialize
from test_workbench import WorkbenchFixture


def create_publication_review(client):
    base = '/api/projects/1/publishing'
    post = client.post(base, data={'request_id': str(uuid4()), 'title': '工具评测', 'body': '已核对的作品',
                                   'targets': json.dumps([{'platform': 'bilibili', 'account': '主账号'}])})
    post.raise_for_status()
    path = f"{base}/targets/{post.json()['targets'][0]['id']}"
    client.post(path, json={'status': 'published', 'url': 'https://example.org/work'}).raise_for_status()
    client.put(path + '/review', json={'decision': '继续做', 'note': '读者追问工具选择'}).raise_for_status()
    return path


class ReaderSignalTests(WorkbenchFixture):
    path = '/api/projects/1/signals'
    empty = {'signals': [], 'shortlist': [], 'candidates': [], 'locked': [], 'history': []}

    def setUp(self):
        super().setUp()
        self.clock = self.enterContext(patch('reader_signals.datetime')).now
        self.start = datetime(2026, 11, 30, 18, 30)
        self.clock.return_value = self.start

    def add(self, quote, **fields):
        response = self.client.post(self.path, json={'lane': 'peer', 'quote': quote, **fields})
        response.raise_for_status()
        return response.json()

    def test_comments_attribution_dedup_and_editor_grouping(self):
        record = {'url': 'https://example.org/post', 'title': '剪辑教程', 'author': '教程作者', 'reader_comments': [
            {'quote': '请问怎么剪辑？', 'reader': '小林'}, {'quote': '感谢分享！'},
            {'quote': 'What a great video!'}, {'quote': None}, None]}
        with app.database() as conn:
            self.assertEqual(ingest_comments(conn, 1, 'ai_material', record), 1)
            self.assertEqual(ingest_comments(conn, 1, 'ai_material', record), 0)
        entry = self.client.get(self.path).json()['shortlist'][0]
        auto, = entry['evidence']
        self.assertEqual((entry['author_count'], entry['reader_count'], auto['author']), (1, 1, '教程作者'))
        self.assertEqual(entry['problem'], '怎么剪辑？')
        self.assertEqual((auto['source_url'], auto['source_label'], auto['reader'], auto['lane']),
                         (record['url'], record['title'], '小林', 'ai_material'))
        manual = self.add('导出失败了', problem='视频剪辑')['signals'][0]
        result = self.client.patch(f"{self.path}/{auto['id']}", json={'problem': '视频剪辑'}).json()
        group, = result['shortlist']
        self.assertEqual({item['id'] for item in group['evidence']}, {manual['id'], auto['id']})
        self.assertIn('2', group['reason'])
        retry = self.add('请问怎么剪辑?', reader='小林', source_url=record['url'])
        self.assertEqual(retry, result)
        self.assertEqual(self.add('谢谢分享')['shortlist'], [group])
        note = self.add('每一帧都要手动调整位置')['signals'][0]
        result = self.client.patch(f"{self.path}/{note['id']}", json={'problem': '视频剪辑'}).json()
        self.assertEqual(len(result['shortlist'][0]['evidence']), 3)

    def test_ranking_and_daily_snapshot(self):
        self.add('怎么导出？', problem='导出')
        self.add('无法导出', problem='导出', lane='own')
        result = self.add('如何剪辑？')
        self.assertEqual(result['shortlist'][0]['problem'], '导出')
        self.client.put('/api/projects/1', json={'focus': '剪辑'}).raise_for_status()
        self.assertEqual(self.client.get(self.path).json()['shortlist'][0]['problem'], '如何剪辑？')
        lock = lambda _: self.client.post(self.path + '/lock', json={'problem': '导出'}).json()
        with ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lock, range(2))
        self.assertEqual(first, second)
        snapshot, = first['locked']
        self.clock.return_value = self.start + timedelta(days=1)
        result = self.add('为什么导出失败？', problem='导出')
        self.assertEqual(result['locked'], [])
        self.assertEqual(result['history'], [snapshot | {'day': '2026-11-30'}])
        original = snapshot['evidence'][0]['id']
        result = self.client.patch(f'{self.path}/{original}', json={'problem': '重命名'}).json()
        self.assertEqual([entry['problem'] for entry in result['shortlist']], ['如何剪辑？'])
        self.clock.return_value = self.start + timedelta(days=6)
        self.assertEqual(self.client.get(self.path).json(), result)
        self.clock.return_value = self.start + timedelta(days=7)
        expired = self.client.get(self.path).json()
        self.assertEqual(expired['history'], result['history'])
        self.assertEqual([entry['problem'] for entry in expired['shortlist']], ['导出'])
        self.assertEqual(len(expired['signals']), 1)

    def test_daily_capacity_and_rank(self):
        for label in ('甲', '乙', '丙', '丁'):
            self.add('原话' + label, problem=label)
        self.add('同源一', problem='甲', reader='小林', source_label='帖子')
        self.add('同源二', problem='甲', reader='小林', source_label='帖子', lane='trend')
        self.add('同源三', problem='乙', reader='小林', source_label='帖子')
        result = self.add('同源四', problem='乙', reader='小王', source_label='帖子')
        self.assertEqual(result['shortlist'][0]['problem'], '乙')
        self.assertIn('1 个可辨来源，2 位可辨读者', result['shortlist'][0]['reason'])
        result = self.add('另一出处', problem='甲', reader='小林', source_url='https://example.org/post')
        self.assertEqual(result['shortlist'][0]['problem'], '甲')
        result = self.add('本号反馈', problem='丙', lane='own')
        self.assertEqual([item['problem'] for item in result['shortlist']], ['丙', '甲', '乙'])
        for count in range(1, 4):
            problem = result['shortlist'][0]['problem']
            result = self.client.post(self.path + '/lock', json={'problem': problem}).json()
            self.assertEqual((len(result['shortlist']), len(result['locked'])), (4 - count, count))
        self.client.post(self.path + '/lock', json={'problem': '丁'}).raise_for_status()
        self.clock.return_value = self.start + timedelta(days=1)
        next_day = self.client.get(self.path).json()
        self.assertEqual(next_day['shortlist'], [])
        self.assertEqual(len(next_day['history']), 4)

    def test_blind_snapshot_and_retry(self):
        self.enterContext(patch('reader_signals.datetime.fromisoformat', side_effect=datetime.fromisoformat))
        for title in ('教程', '趋势', '案例', '访谈'):
            board = self.add('问题' + title, problem=title)
        choice = board['candidates'][3]['problem']
        trial = self.client.post(self.path + '/blind').json()
        self.assertEqual({card['problem'] for card in trial['cards']}, {'教程','趋势','案例','访谈'})
        self.assertFalse(any('rank_reason' in card for card in trial['cards']))
        self.client.post(self.path + '/decision', json={'problem': choice, 'action': 'skip'}).raise_for_status()
        self.clock.return_value += timedelta(seconds=42)
        path = self.path + '/blind/' + trial['id']
        for _ in range(2):
            self.assertEqual(self.client.post(path,json={'choice':choice}).json(), {'rank':4,'seconds':42})
        self.assertEqual(self.client.post(path,json={'choice':None}).status_code,409)
        self.assertEqual(self.client.get(self.path).json()['blind_trials'][0]['size'],4)

    def test_twelve_candidates_across_batches_and_feedback(self):
        self.client.put('/api/projects/1', json={'topic_limit': 5}).raise_for_status()
        for number in range(2):
            lines = ['名称,正文'] + [f'实践{number}-{index},{chr(0x4e10 + 5 * number + index)}。' for index in range(5)]
            run = self.client.post('/api/runs', json={**self.form, 'content': '\n'.join(lines)}).json()['id']
            for stage in (1, 2):
                self.client.post(f'/api/runs/{run}/advance', json={'stage': stage}).raise_for_status()
        self.add('问题一', problem='访谈一')
        result = self.add('问题二', problem='访谈二')
        self.assertEqual(len(result['candidates']), 12)
        for entry in result['candidates']:
            self.assertTrue(all(entry[field] for field in ('hook', 'payoff', 'reason', 'evidence')))
        self.assertEqual(result['shortlist'], result['candidates'][:3])
        fourth = result['candidates'][3]
        after = self.client.post(self.path + '/lock', json={'problem': fourth['problem']}).json()
        self.assertIn(fourth, after['locked'])
        self.assertEqual(len(after['candidates']), 11)

    def test_lower_project_limit_preserves_todays_locks(self):
        self.client.put('/api/projects/1', json={'daily_topic_limit': 2}).raise_for_status()
        for problem in ('甲', '乙', '丙', '丁'):
            board = self.add('原话' + problem, problem=problem)
        self.assertEqual(len(board['shortlist']), 2)
        for candidate in board['shortlist']:
            response = self.client.post(self.path + '/lock', json={'problem': candidate['problem']})
            response.raise_for_status()
            board = response.json()
            self.assertEqual(len(board['shortlist']), 2)
        snapshots = board['locked']
        self.assertEqual(len(snapshots), 2)

        self.client.put('/api/projects/1', json={'daily_topic_limit': 1}).raise_for_status()
        added = self.add('新原话', problem='新题')
        signal_id = added['signals'][0]['id']
        edited = self.client.patch(f'{self.path}/{signal_id}', json={'problem': '改题'}).json()
        retry = self.client.post(self.path + '/lock', json={'problem': snapshots[0]['problem']}).json()
        for result in (added, edited, retry, self.client.get(self.path).json()):
            self.assertEqual(result['locked'], snapshots)
            self.assertEqual(len(result['shortlist']), 1)
            self.assertEqual(result['history'], [])

        self.clock.return_value += timedelta(days=1)
        tomorrow = self.client.get(self.path).json()
        self.assertEqual(len(tomorrow['shortlist']), 1)
        self.assertEqual(tomorrow['locked'], [])
        self.assertEqual(tomorrow['history'], [entry | {'day': '2026-11-30'} for entry in snapshots])

    def test_migration_dates_legacy_rows_once(self):
        old = self.add('历史记录', problem='旧问题')['signals'][0]
        with app.database() as conn:
            conn.execute('DROP INDEX reader_signals_recent')
            conn.execute('ALTER TABLE reader_signals DROP COLUMN created')
            initialize(conn)
            self.clock.return_value += timedelta(days=2)
            initialize(conn)
        self.assertEqual(self.client.get(self.path).json()['signals'], [old])

    def test_persisted_bot_recommendation_round_trips_through_board_and_lock(self):
        bots = '/api/projects/1/bots'
        headers = {'Authorization': 'Bearer fixture-token'}
        self.client.put(bots + '/admin/editor', json={
            'name': '测试编辑', 'enabled': True, 'worker_token': 'fixture-token'}).raise_for_status()
        material = {'title': '访谈', 'body': '读完总会漏一项。', 'url': 'https://example.org/interview'}
        insight = {'id': 1, 'quote': material['body'], 'pain_point': '漏读'}
        copy = {'hook': '  三次读完，为什么还会漏？', 'payoff': '给你一张清单。\n逐条核对。', 'reason': '两处访谈反复提到漏读。'}
        topic = dict(key='bot-reading', title='读完后如何自查', ids=[insight['id']], **copy)
        run = None
        for stage, output in [('collection', {'materials': [material]}),
                              ('cleaning', {'cleaned': [{'id': 1, 'body': material['body'], 'reason': '保留'}]}),
                              ('analysis', {'insights': [insight]}), ('topic', {'recommendations': [topic]})]:
            self.client.put(f'{bots}/admin/bindings/{stage}', json={
                'bot_id': 'editor', 'instruction': '按素材生成'}).raise_for_status()
            target = {'goal': '阅读访谈'} if run is None else {'run_id': run}
            job = self.client.post(bots + '/jobs', json={'stage_id': stage, **target})
            job.raise_for_status()
            claim = self.client.post(bots + '/pull', headers=headers, json={}).json()
            self.assertEqual(claim['job_id'], job.json()['job_id'])
            finish = self.client.post(f"{bots}/jobs/{claim['job_id']}/finish", headers=headers, json={
                'lease_id': claim['lease_id'], 'status': 'succeeded', 'result': {'content': json.dumps(output)}})
            finish.raise_for_status()
            run = finish.json()['run_id']
        batch = self.client.get(self.path).json()['candidates']
        self.assertEqual([entry['problem'] for entry in batch], [topic['title']])
        board = self.add('读完总是漏一项', problem=topic['title'])
        candidate, = board['candidates']
        self.assertEqual(board['shortlist'], [candidate])
        self.assertEqual({field: candidate[field] for field in copy}, copy)
        self.assertIn('条不同依据', candidate['evidence_summary'])
        material, = [row for row in candidate['evidence'] if row['lane'] == 'material']
        self.assertEqual(material['quote'], insight['quote'])
        response = self.client.post(self.path + '/lock', json={'problem': topic['title']})
        response.raise_for_status()
        self.assertEqual(response.json()['locked'], [candidate])
        self.assertEqual(self.client.get(self.path).json()['candidates'], [])
        self.clock.return_value += timedelta(days=1)
        self.assertEqual(self.client.get(self.path).json()['history'], [candidate | {'day': '2026-11-30'}])

    def test_material_attribution_and_comparison_ranking(self):
        run = self.create()
        payload = self.client.get(f'/api/runs/{run}').json()['payload']
        materials = payload['materials']
        first, second = [row['id'] for row in materials]
        materials[0]['raw'] = {'link': 'https://example.org/a', 'author': '小林'}
        materials[1]['raw'] = {'author': 'unknown'}
        payload['recommendations'] = [{'title': '如何选剪辑工具', 'ids': [first, second]},
                                      {'title': '如何剪辑', 'ids': [second]}]
        with app.database() as conn:
            conn.execute('UPDATE runs SET stage=3,payload=? WHERE id=?', (json.dumps(payload), run))
        comparison, tutorial = self.client.get(self.path).json()['candidates']
        self.assertEqual((comparison['source_count'], comparison['author_count'], comparison['reader_count']), (1, 1, 0))
        self.assertEqual((tutorial['source_count'], tutorial['author_count']), (0, 0))
        self.assertIn('选择标准', comparison['payoff'])
        self.assertIn('哪一种', comparison['hook'])
        self.assertIn('第一步', tutorial['hook'])
        payload['config'].update(preferred_angles='如何剪辑', avoid_angles='工具')
        self.client.put('/api/projects/1', json={'preferred_angles':'工具'}).raise_for_status()
        with app.database() as conn:
            conn.execute('UPDATE runs SET payload=? WHERE id=?', (json.dumps(payload),run))
        tutorial, comparison = self.client.get(self.path).json()['candidates']
        self.assertEqual((tutorial['angle_source'], tutorial['preferred_angles']), ('批次快照',['如何剪辑']))
        self.assertEqual(comparison['avoided_angles'], ['工具'])
        self.assertTrue(comparison['gaps'])

    def test_decisions_restore_rollover_new_evidence_and_locks(self):
        def decide(problem, action):
            response = self.client.post(self.path + '/decision', json={'problem': problem, 'action': action})
            response.raise_for_status()
            return response.json()

        for problem in ('甲', '乙', '丙', '丁'):
            self.add('怎么做？', problem=problem, source_url='https://example.org/' + problem)
        locked = self.client.post(self.path + '/lock', json={'problem': '丁'}).json()['locked']
        for problem, action in [('甲', 'skip'), ('乙', 'later'), ('丙', 'await_evidence')]:
            board = decide(problem, action)
        self.assertEqual(board['candidates'], [])
        self.assertEqual(len(board['deferred']), 3)
        self.assertEqual(self.client.post(self.path + '/lock', json={'problem': '甲'}).status_code, 404)
        self.assertEqual(self.client.post(self.path + '/decision', json={'problem': '丁', 'action': 'skip'}).status_code, 404)
        board = self.add('怎么做?', problem='丙', source_url='https://example.org/丙?utm_source=x#share')
        self.assertEqual(board['candidates'], [])
        self.assertEqual(board['locked'], locked)
        self.clock.return_value += timedelta(days=1)
        board = self.client.get(self.path).json()
        self.assertEqual([entry['problem'] for entry in board['candidates']], ['乙'])
        board = self.add('另一处卡住了', problem='丙')
        returned = next(entry for entry in board['candidates'] if entry['problem'] == '丙')
        self.assertEqual([entry['quote'] for entry in returned['new_evidence']], ['另一处卡住了'])
        self.assertEqual({entry['problem'] for entry in board['shortlist']}, {'乙', '丙'})
        board = decide('甲', 'restore')
        self.assertEqual([entry['action'] for entry in board['decision_history']], ['restore', 'await_evidence', 'later', 'skip'])
        self.assertEqual(board['decision_history'][1]['topic']['evidence'][0]['quote'], '怎么做？')
        self.assertFalse(board.get('deferred'))
        self.assertEqual(len(board['candidates']), 3)
        self.assertEqual(board['history'], [locked[0] | {'day': '2026-11-30'}])

    def test_review_confirmation_versions_new_runs_replay_and_lock_history(self):
        def analyze(run):
            for stage in (1, 2):
                self.client.post(f'/api/runs/{run}/advance', json={'stage': stage}).raise_for_status()

        def confirm(review, direction):
            return self.client.post(self.path + '/rules/confirm', json={
                'target_id': review['target_id'], 'reviewed_at': review['reviewed_at'], 'keyword': '甲', 'direction': direction})

        original = self.create()
        path = create_publication_review(self.client)
        pending, = self.client.get(self.path).json()['pending_reviews']
        with ThreadPoolExecutor(2) as pool:
            confirmations = list(pool.map(lambda _: confirm(pending, 'promote').json(), range(2)))
        for board in confirmations:
            self.assertEqual([rule['version'] for rule in board['rules']], [1])
            self.assertFalse(board.get('pending_reviews'))
        analyze(original)
        old = self.client.get(self.path).json()['candidates']
        self.assertTrue(old)
        self.assertTrue(all(entry['rule_version'] == 0 for entry in old))
        replay = self.client.post(f'/api/runs/{original}/replay', json={'focus': self.form['focus']}).json()['id']
        analyze(replay)
        candidates = self.client.get(self.path).json()['candidates']
        first = candidates[0]
        self.assertIn('甲', first['problem'])
        self.assertEqual((first['run_id'], first['rule_version'], first['matched_rules'][0]['direction']), (replay, 1, 'promote'))
        snapshot, = self.client.post(self.path + '/lock', json={'problem': first['problem']}).json()['locked']
        self.client.put(path + '/review', json={'decision': '暂缓', 'note': '样本变化'}).raise_for_status()
        updated, = self.client.get(self.path).json()['pending_reviews']
        self.assertEqual(confirm(pending, 'demote').status_code, 409)
        board = confirm(updated, 'demote').json()
        self.assertEqual([rule['review']['note'] for rule in board['rules']], ['读者追问工具选择', '样本变化'])
        self.assertEqual(board['locked'], [snapshot])
        self.clock.return_value += timedelta(days=7)
        self.assertNotIn(first['problem'], [item['problem'] for item in self.client.get(self.path).json()['candidates']])
        recent = self.create()
        analyze(recent)
        board = self.add('出现新的使用限制', problem=first['problem'])
        returned = board['candidates'][-1]
        self.assertEqual((returned['problem'], returned['rule_version']), (first['problem'], 2))
        self.assertEqual(returned['matched_rules'], [{'version': 2, 'keyword': '甲', 'direction': 'demote'}])
        self.assertEqual([item['quote'] for item in returned['new_evidence']], ['出现新的使用限制'])
        self.assertEqual(returned['previous_evidence'], snapshot['evidence'])
        self.assertEqual(board['history'], [snapshot | {'day': '2026-11-30'}])
        other = self.client.post('/api/projects', json={'name': '另一项目'}).json()['id']
        self.assertEqual(self.client.get(f'/api/projects/{other}/signals').json(), self.empty)
        self.assertEqual(self.client.post(f'/api/projects/{other}/signals/rules/confirm', json={
            'target_id': updated['target_id'], 'reviewed_at': updated['reviewed_at'], 'keyword': '甲', 'direction': 'demote'}).status_code, 404)

    def test_project_isolation_and_validation(self):
        signal = self.add('怎么保存？')['signals'][0]
        project = self.client.post('/api/projects', json={'name': '另一个项目'}).json()['id']
        other = f'/api/projects/{project}/signals'
        self.assertEqual(self.client.get(other).json(), self.empty)
        form = {'problem': signal['problem']}
        self.assertEqual(self.client.post(other + '/lock', json=form).status_code, 404)
        self.assertEqual(self.client.patch(f"{other}/{signal['id']}", json=form).status_code, 404)
        self.client.post(other, json={'lane': 'own', 'quote': signal['quote']}).raise_for_status()
        self.client.post(other + '/lock', json=form).raise_for_status()
        self.assertFalse(self.client.get(self.path).json()['locked'])
        self.clock.return_value += timedelta(days=1)
        first = self.client.get(self.path).json()
        self.assertEqual(first['history'], [])
        self.assertEqual([entry['problem'] for entry in first['shortlist']], [signal['problem']])
        self.assertEqual(len(self.client.get(other).json()['history']), 1)
        self.assertEqual(self.client.get('/api/projects/999/signals').status_code, 404)
        for bad in [{'lane': 'other'}, {'quote': '  '}, {'source_url': 'javascript:void(0)'}, {'reader': 'x' * 201}]:
            with self.subTest(bad=bad):
                self.assertEqual(self.client.post(self.path, json={'lane': 'peer', 'quote': 'why?', **bad}).status_code, 422)
        self.assertEqual(self.client.patch(f"{self.path}/{signal['id']}", json={'problem': ' '}).status_code, 422)

    def test_five_lanes_work_signal_cleaning_clustering_and_topic_brief(self):
        from reader_signals import ingest_work_signal
        create_publication_review(self.client)
        self.client.put('/api/projects/1', json={
            'content_pillars': '技能工具, AI热议, 痛点加解法',
            'exclude_official_news': True,
            'official_terms': '正式宣布, 战略合作',
            'recent_collision_days': 14,
            'collision_threshold': 0.55,
            'signal_cluster_threshold': 0.55,
            'heat_weight': 'heat_first',
        }).raise_for_status()
        with app.database() as conn:
            ingest_work_signal(conn, 1, 'trend', 'x', {
                'external_id': 'pr-1', 'url': 'https://x.com/corp/status/1',
                'title': '某大厂正式宣布全新战略合作发布', 'body': '今天正式宣布战略合作。',
                'author': 'Official', 'metrics': {'likes': 900},
                'reader_comments': [{'reader': '路人', 'quote': '支持一下！'}],
            })
            ingest_work_signal(conn, 1, 'peer', 'bilibili', {
                'external_id': 'dup-1', 'url': 'https://www.bilibili.com/video/BV1dup',
                'title': '工具评测', 'body': '同形工具评测正文。',
                'author': 'UP1', 'metrics': {'likes': 300},
            })
            ingest_work_signal(conn, 1, 'ai_material', 'xiaohongshu', {
                'external_id': 'mat-1', 'url': 'https://www.xiaohongshu.com/explore/mat1',
                'title': '开源 MCP 自动化工作流实测指南',
                'body': '三步配置本地自动化脚本，识别图片并整理表格。',
                'image_texts': [{'index': 1, 'text': '配置清单与命令参数'}],
                'author': 'AI实测君',
                'metrics': {'likes': 2600, 'collects': 1800, 'comments': 140, 'shares': 320},
                'reader_comments': [{'reader': '阿杰', 'quote': 'Windows 本地配置老是报错怎么解决？'}],
            })
        self.add('剪映导出字幕怎么批量改字体样式？', problem='剪映导出字幕怎么批量改字体样式', lane='trend')
        self.add('剪映导出字幕如何批量改字体样式？', problem='剪映导出字幕如何批量改字体样式', lane='peer')
        board = self.client.get(self.path).json()
        self.assertEqual(len(board['filtered_signals']), 2)
        self.assertEqual(len(board['work_signals']), 1)
        top = board['shortlist'][0]
        self.assertEqual(top['problem'], '开源 MCP 自动化工作流实测指南')
        self.assertEqual(top['action_plan']['pillar'], '技能工具')
        self.assertEqual(top['action_plan']['viability']['grade'], '高潜选题 · 底料齐全')
        self.assertIn('关联作品已验证热度', top['action_plan']['why_selected'])
        self.assertTrue(top['action_plan']['what_to_make'])
        self.assertTrue(top['action_plan']['core_message'])
        self.assertTrue(top['action_plan']['plain_translation'])
        self.assertEqual(len(top['action_plan']['video_plan']), 4)
        self.assertEqual(len(top['action_plan']['carousel_plan']), 4)
        self.assertIn('配置清单与命令参数', top['action_plan']['source_excerpts'][0]['text'])
        self.assertEqual(len(top['action_plan']['title_hooks']), 3)
        self.assertEqual(len(top['action_plan']['content_steps']), 4)
        clustered = [c for c in board['candidates'] if '剪映导出字幕' in c['problem']]
        self.assertEqual(len(clustered), 1)
        self.assertEqual(len(clustered[0]['evidence']), 2)

        locked_board = self.client.post(self.path + '/lock', json={'problem': top['problem']}).json()
        self.assertEqual(locked_board['locked'][0]['problem'], top['problem'])
        self.assertEqual(locked_board['locked'][0]['action_plan']['why_selected'], top['action_plan']['why_selected'])
