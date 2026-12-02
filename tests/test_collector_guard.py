import unittest
from unittest.mock import patch

import collector_guard
from test_workbench import WorkbenchFixture


class GuardAndEndToEndPipelineTests(WorkbenchFixture):
    def test_match_protected_viewer_and_local_origin(self):
        self.assertEqual(collector_guard.match_protected_viewer('Main Brand | @main_x', ['main_x']), 'main_x')
        self.assertIsNone(collector_guard.match_protected_viewer('burner_01', ['main_x']))
        self.assertIsNone(collector_guard.match_protected_viewer('', ['main_x']))
        with self.assertRaises(Exception):
            collector_guard.validated_local_origin('https://evil.example')
        self.assertEqual(collector_guard.validated_local_origin('http://127.0.0.1:8765/x'), 'http://127.0.0.1:8765')

    def test_multi_lane_batch_and_main_account_block(self):
        # Register a publishing main account via Account Overview + manual guard
        self.client.put('/api/projects/1/platform-accounts', json={'platform': 'X', 'account': 'my_publish_main'}).raise_for_status()
        self.client.post('/api/projects/1/collection-guard/accounts', json={'platform': 'x', 'account': 'extra_main_acc'}).raise_for_status()
        batch_res = self.client.post(
            '/api/projects/1/collection-tasks/batch',
            json={
                'tasks': [
                    {'platform': 'x', 'mode': 'account', 'query': 'peer_creator', 'limit': 5, 'comment_limit': 10, 'minutes': 0, 'signal_lane': 'peer'},
                    {'platform': 'x', 'mode': 'topic', 'query': 'AI效率', 'limit': 5, 'comment_limit': 10, 'minutes': 0, 'signal_lane': 'trend'},
                ]
            },
        )
        batch_res.raise_for_status()
        created = batch_res.json()['created']
        self.assertEqual(len(created), 2)

        tid = created[0]['id']
        detail = self.client.get(f'/api/projects/1/collection-tasks/{tid}').json()
        self.assertIn('my_publish_main', detail.get('protected_accounts', []))

        attempt = self.client.post(f'/api/projects/1/collection-tasks/{tid}/run').json()['task']['attempt_token']
        blocked = self.client.post(
            f'/api/projects/1/collection-tasks/{tid}/results',
            json={
                'attempt_token': attempt,
                'collector_confirmed': True,
                'detected_viewer': 'Creator (@my_publish_main)',
                'items': [],
            },
        )
        self.assertEqual(blocked.status_code, 422)
        self.assertIn('发布主号', blocked.json()['detail'])

    def test_direct_collect_to_shortlist_to_draft_to_publish_pipeline(self):
        task = self.client.post(
            '/api/projects/1/collection-tasks',
            json={'platform': 'bilibili', 'mode': 'topic', 'query': 'AI工作流', 'limit': 3, 'comment_limit': 5, 'signal_lane': 'trend'},
        ).json()
        fake_outcome = {
            'login_required': False,
            'viewer': 'collector_sub_01',
            'items': [
                {
                    'external_id': 'BV16vnH6nEQM',
                    'title': '本地部署 AI 工作流避坑实测',
                    'body': '很多新手卡在字幕识别与选题整理，其实两步就能跑通完整闭环。',
                    'url': 'https://www.bilibili.com/video/BV16vnH6nEQM',
                    'author': '效率实验室',
                    'content_level': 'detail_text',
                    'depth_status': 'detail_text',
                    'reader_comments': [{'reader': '路人甲', 'quote': '请问本地跑怎么避免字幕时间轴错乱？'}],
                }
            ],
        }
        with patch('collector_guard.direct_collect', return_value=fake_outcome):
            res = self.client.post(f'/api/projects/1/collection-tasks/{task["id"]}/direct-collect')
        res.raise_for_status()
        receipt = res.json()
        self.assertEqual(receipt['imported'], 1)
        run_id = receipt['run_id']
        run_data = self.client.get(f'/api/runs/{run_id}').json()
        self.assertEqual(run_data['stage'], 3)

        # Shortlist has candidate from ingested reader comment & batch
        board = self.client.get('/api/projects/1/signals').json()
        self.assertTrue(len(board['shortlist']) >= 1)
        top_problem = board['shortlist'][0]['problem']

        # One-click create draft from shortlist topic
        draft_res = self.client.post(
            '/api/projects/1/signals/create-draft',
            json={'problem': top_problem, 'title': '新手本地跑通 AI 字幕与选题闭环指南'},
        )
        draft_res.raise_for_status()
        draft_run_id = draft_res.json()['run_id']
        draft_run = self.client.get(f'/api/runs/{draft_run_id}').json()
        self.assertEqual(draft_run['stage'], 5)
        self.assertTrue(len(draft_run['payload']['drafts']) >= 1)

        # One-click approve & send to publishing
        rev = self.client.post(
            f'/api/runs/{draft_run_id}/review',
            json={'version': 1, 'decision': '通过', 'note': 'ok', 'expected_review_count': 0},
        )
        rev.raise_for_status()


if __name__ == '__main__':
    unittest.main()
