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
    def test_source_evidence_date_window_and_duplicate_observations(self):
        first = self.sample('alice','101')
        self.sample('bob','202',content_level='title_only',body='',reader_comments=[])
        self.sample('other','303','own')
        with app.database() as conn:
            conn.execute("UPDATE runs SET created='2023-01-10 10:00:00' WHERE id=?",(first,))
            conn.execute("UPDATE reader_signals SET created='2023-01-10T18:00:00' WHERE lane='peer'")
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
