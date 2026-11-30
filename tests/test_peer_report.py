from datetime import date

import app
from test_collection_tasks import PluginCollectionFixture


class PeerSamples(PluginCollectionFixture):
    path = '/api/projects/1/peer-report'

    def sample(self, account, ident, lane='peer', **overrides):
        task = self.task(platform='x',mode='account',query=account,signal_lane=lane)
        item = dict(external_id=ident,author=account,title='作品 '+ident,body='先把第一行字幕放大。',
                    content_level='detail_text',url=f'https://x.com/{account}/status/{ident}',
                    reader_comments=[dict(reader='小林',quote='字幕太小，能不能补一个放大教程？')])
        return self.collect(self.base+'/'+str(task['id']),[dict(item,**overrides)])['run_id']

    def compare(self, ids, start=None, end=None):
        today = date.today().isoformat()
        return self.client.get(self.path, params={'account':ids, 'start':start or today, 'end':end or today})


class PeerReportTests(PeerSamples):
    def test_reviews_require_parent_evidence_and_survive_recollection(self):
        self.sample('alice','101'); self.sample('bob','202')
        report = self.compare(['x:account:alice','x:account:bob']).json()
        group, = report['repeated']
        self.assertEqual({row['url'] for row in group},{'https://x.com/alice/status/101','https://x.com/bob/status/202'})
        ref = {key:report['accounts'][0]['comments'][0][key] for key in ('url','reader','quote')}
        path = self.path+'/answer-review'
        version = self.client.post(path,json=ref).json()['version']
        review = dict(ref,verdict='部分',evidence='字幕放大',version=version)
        self.assertEqual(self.client.put(path,json=dict(review,evidence='另一篇里的句子')).status_code,422)
        self.client.put(path,json=review).raise_for_status()
        self.sample('alice','101')
        self.assertEqual(self.client.post(path,json=ref).json()['verdict'],'部分')
        other = dict(ref,url='https://x.com/bob/status/202')
        self.assertEqual(self.client.post(path,json=other).json()['verdict'],'待核对')
        project = self.client.post('/api/projects',json={'name':'其他项目'}).json()['id']
        self.assertEqual(self.client.post(path.replace('/1/',f'/{project}/'),json=ref).status_code,404)
        self.sample('alice','101',body='用新的字幕示例。')
        self.assertEqual(self.client.put(path,json=review).status_code,409)
        updated = self.client.post(path,json=ref).json()
        self.assertEqual((updated['verdict'],updated['stale']),('待核对',True))

    def test_missing_content_and_video_speech_limit_all_conclusions(self):
        self.sample('alice','101',media_kind='video',description_text='视频简介')
        self.sample('bob','202',content_level='title_only',body='')
        accounts = self.compare(['x:account:alice','x:account:bob']).json()['accounts']
        path = self.path+'/answer-review'
        for account in accounts:
            ref = {key:account['comments'][0][key] for key in ('url','reader','quote')}
            context = self.client.post(path,json=ref).json()
            self.assertTrue(context['limitation'])
            review = dict(ref,evidence='',version=context['version'])
            for verdict in ['已答','部分','未找到']:
                self.assertEqual(self.client.put(path,json=dict(review,verdict=verdict)).status_code,422)
            self.client.put(path,json=dict(review,verdict='待核对')).raise_for_status()

    def test_incremental_comment_without_new_work_is_comparable(self):
        self.sample('alice','101')
        self.sample('bob','202',content_level='title_only',body='',reader_comments=[])
        update = self.sample('alice','101',reader_comments=[dict(reader='读者',quote='看完了')])
        self.assertIsNone(update)
        alice,bob = self.compare(['x:account:alice','x:account:bob']).json()['accounts']
        self.assertEqual((alice['work_count'],alice['comment_count']),(1,2))
        self.assertEqual(bob['missing_openings'],1)

    def test_source_evidence_date_window_and_duplicate_observations(self):
        first = self.sample('alice','101')
        self.sample('bob','202',content_level='title_only',body='',reader_comments=[])
        self.sample('other','303','own')
        with app.database() as conn:
            conn.execute("UPDATE runs SET created='2023-01-10 10:00:00' WHERE id=?",(first,))
            conn.execute("UPDATE reader_signals SET created='2023-01-10T18:00:00' WHERE lane='peer'")
            conn.execute("UPDATE collection_comments SET day='2023-01-10' WHERE lane='peer'")
        ids = [entry['id'] for entry in self.client.get(self.path+'/accounts').json()]
        self.assertEqual(ids,['x:account:alice','x:account:bob'])
        response = self.compare(ids,'2023-01-10','2023-01-10'); response.raise_for_status()
        alice,bob = response.json()['accounts']
        self.assertEqual((alice['work_count'],alice['comment_count'],bob['work_count']),(1,1,0))
        self.assertEqual(alice['works'][0]['run_id'],first)
        self.assertEqual(alice['works'][0]['opening'],'先把第一行字幕放大。')
        self.assertEqual(alice['gaps'][0]['quote'],alice['pains'][0]['quote'])
        self.assertEqual(alice['comments'][0]['url'],'https://x.com/alice/status/101')
        current = self.compare(ids).json()['accounts']
        self.assertEqual(current[0]['comment_count'],0)
        self.assertEqual(current[1]['works'][0]['opening'],'')
        self.assertEqual(current[1]['gaps'],[])

    def test_selection_and_project_isolation(self):
        self.sample('alice','123'); self.sample('bob','234')
        ids = ['x:account:alice','x:account:bob']
        for selection in [ids[:1],ids[:1]*2,[*ids,'unknown']]:
            self.assertEqual(self.compare(selection).status_code,422)
        self.assertEqual(self.compare(ids,'2023-01-02','2023-01-01').status_code,422)
        project = self.client.post('/api/projects',json={'name':'独立项目'}).json()['id']
        path = f'/api/projects/{project}/peer-report'
        self.assertEqual(self.client.get(path+'/accounts').json(),[])
        self.assertEqual(self.client.get(path,params={'start':'2023-01-01','end':'2023-01-02','account':ids}).status_code,422)

    def test_comment_only_sources_are_not_counted_as_collected_works(self):
        self.sample('alice','301')
        for url in ['https://x.com/bob/status/302','https://example.org/no-post']:
            self.client.post('/api/projects/1/signals',json=dict(lane='peer',author='Bob',reader='读者',quote='如何导出？',source_url=url)).raise_for_status()
        report = self.compare(['x:account:alice','x:account:bob']).json()['accounts'][1]
        self.assertEqual((report['work_count'],report['comment_count']),(0,1))
        self.assertEqual(report['comments'][0]['url'],'https://x.com/bob/status/302')
        self.assertFalse(report['gaps'])
