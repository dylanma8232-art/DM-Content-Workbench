import json
from concurrent.futures import ThreadPoolExecutor

import app
from stage_playbook import BRIEFS, RULE_FIELDS
from test_workbench import WorkbenchFixture


class StageBotTests(WorkbenchFixture):
    base = '/api/projects/1/bots'

    def bind(self, stage):
        self.client.put(self.base+'/admin/'+stage,json=dict(name=stage,enabled=True,worker_token='token-'+stage)).raise_for_status()
        self.client.put(self.base+'/admin/bindings/'+stage,json=dict(bot_id=stage,instruction=BRIEFS[stage]+'  ')).raise_for_status()

    def pull(self,stage):
        return self.client.post(self.base+'/pull',headers={'Authorization':'Bearer token-'+stage},json={})

    def finish(self,job,output):
        return self.client.post(self.base+'/jobs/'+job['job_id']+'/finish',headers={'Authorization':'Bearer token-'+job['stage_id']},
                                json=dict(lease_id=job['lease_id'],status='succeeded',result={'content':json.dumps(output)}))

    def test_four_workers_concurrent_claims_and_receipts(self):
        start = dict(stage_id='collection',goal='测试采集')
        self.assertEqual(409,self.client.post(self.base+'/jobs',json=start).status_code)
        defaults = self.client.get(self.base+'/admin').json()['bindings']
        self.assertEqual(BRIEFS,{row['stage_id']:row['instruction'] for row in defaults})
        for stage in BRIEFS:
            self.bind(stage)
        self.client.post(self.base+'/jobs',json=start).raise_for_status()
        candidate = dict(key='k',title='题目',ids=[1],reason='依据',hook='切入点',payoff='读者收获')
        outputs = dict(collection={'materials':[dict(title='素材',body='原始问题',url='https://example.org/a')]},
                       cleaning={'cleaned':[dict(id=1,body='重写描述',reason='保留')]},
                       analysis={'insights':[dict(id=1,quote='原始问题',pain_point='无法定位问题')]},
                       topic={'recommendations':[candidate]})
        with ThreadPoolExecutor(max_workers=2) as pool:
            for stage,output in outputs.items():
                responses = list(pool.map(lambda _:self.pull(stage),range(2)))
                self.assertEqual([200,204],sorted(reply.status_code for reply in responses))
                job = next(reply.json() for reply in responses if reply.status_code==200)
                payload = job['payload']
                self.assertEqual(BRIEFS[stage]+'  ',payload['instruction'])
                self.assertIn('audience',payload['input']['project_profile'])
                if stage=='collection':
                    self.assertIn('collection_targets',payload['input'])
                    self.assertIn('sources',payload['input'])
                else:
                    self.assertEqual(set(RULE_FIELDS[stage]),set(payload['input']['rules']))
                if stage=='cleaning':
                    self.assertIn('精确填写保留',str(payload['output_schema']))
                if stage=='analysis':
                    wrong = {'insights':[dict(id=1,quote='重写描述',pain_point='问题')]}
                    self.assertEqual(422,self.finish(job,wrong).status_code)
                if stage=='topic':
                    data = self.client.get('/api/runs/'+str(job['run_id'])).json()['payload']
                    self.assertEqual([],data['recommendations'])
                    self.assertEqual('无法定位问题',payload['input']['insights'][0]['pain_point'])
                receipts = list(pool.map(lambda _:self.finish(job,output),range(2)))
                for reply in receipts:
                    reply.raise_for_status()
                self.assertEqual(receipts[0].json(),receipts[1].json())
        self.assertEqual(4,len(self.client.get(self.base+'/jobs').json()['jobs']))
        topic = self.client.get('/api/projects/1/library/topics').json()['items'][0]
        for field in ('hook','payoff','reason'):
            self.assertEqual(candidate[field],topic[field])

    def test_analysis_without_topic_worker_and_stale_lease(self):
        self.bind('analysis')
        self.client.put('/api/projects/1',json={'topics':'阅读'}).raise_for_status()
        run = self.create()
        self.client.post(f'/api/runs/{run}/advance',json={'stage':1}).raise_for_status()
        task = dict(stage_id='analysis',run_id=run)
        self.client.post(self.base+'/jobs',json=task).raise_for_status()
        self.assertEqual(409,self.client.post(self.base+'/jobs',json=task).status_code)
        stale = self.pull('analysis').json()
        with app.database() as conn:
            conn.execute('UPDATE stage_jobs SET expires=0')
        job = self.pull('analysis').json()
        result = {'insights':[dict(id=1,quote='阅读材料',pain_point='例子不足')]}
        self.assertEqual(409,self.finish(stale,result).status_code)
        self.finish(job,result).raise_for_status()
        data = self.client.get(f'/api/runs/{run}').json()['payload']
        self.assertEqual([1],data['themes'][0]['sources'])
        self.assertTrue(data['recommendations'])
        self.assertEqual(1,len(self.client.get(self.base+'/jobs').json()['jobs']))

    def test_error_redaction_disabled_and_origin(self):
        self.bind('collection')
        path = self.base+'/admin/collection'
        self.assertEqual(403,self.client.put(path,json=dict(name='x',enabled=False),headers={'Origin':'https://foreign.example'}).status_code)
        self.assertNotIn('token-collection',self.client.get(self.base+'/admin').text)
        task = dict(stage_id='collection',goal='读者问题')
        self.client.post(self.base+'/jobs',json=task).raise_for_status()
        job = self.pull('collection').json()
        self.client.post(self.base+'/jobs/'+job['job_id']+'/finish',headers={'Authorization':'Bearer token-collection'},
            json=dict(lease_id=job['lease_id'],status='failed',error={'code':'oops','message':'Model request failed. PRIVATE_DATA'})).raise_for_status()
        saved = self.client.get(self.base+'/jobs')
        self.assertNotIn('PRIVATE_DATA',saved.text)
        self.assertEqual('model_request',saved.json()['jobs'][0]['error']['code'])
        self.client.put(path,json=dict(name='停用',enabled=False)).raise_for_status()
        self.assertEqual(409,self.client.post(self.base+'/jobs',json=task).status_code)

    def test_stale_finish_retry_concurrency_and_ownership(self):
        self.bind('cleaning')
        run = self.create()
        self.client.post(self.base+'/jobs',json=dict(stage_id='cleaning',run_id=run)).raise_for_status()
        old = self.pull('cleaning').json()
        self.client.put('/api/projects/1',json={'audience':'新读者'}).raise_for_status()
        output = {'cleaned':[dict(id=row['id'],body=row['body'],reason='保留') for row in old['payload']['input']['materials']]}
        self.assertEqual(409,self.finish(old,output).status_code)
        failed = self.client.get(self.base+'/jobs').json()['jobs'][0]
        self.assertEqual(('failed','stale_input'),(failed['status'],failed['error']['code']))
        retry_url = self.base+'/jobs/'+old['job_id']+'/retry'
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _:self.client.post(retry_url),range(2)))
        for reply in replies:
            reply.raise_for_status()
        self.assertEqual(replies[0].json(),replies[1].json())
        fresh = self.pull('cleaning').json()
        self.assertEqual('新读者',fresh['payload']['input']['project_profile']['audience'])
        self.assertEqual(409,self.finish(old,output).status_code)
        self.finish(fresh,output).raise_for_status()
        self.assertEqual('succeeded',self.client.post(retry_url).json()['status'])
        self.assertEqual(2,len(self.client.get(self.base+'/jobs').json()['jobs']))

    def test_heartbeat_empty_pull_renew_and_privacy(self):
        self.bind('collection')
        self.bind('analysis')
        def roster():
            reply = self.client.get(self.base+'/admin')
            self.assertNotIn('token-collection',reply.text)
            self.assertNotIn('verifier',reply.text)
            return {row['id']:row for row in reply.json()['bots']}
        self.assertIsNone(roster()['collection']['last_seen_at'])
        self.assertEqual(204,self.pull('collection').status_code)
        self.assertTrue(roster()['collection']['online'])
        self.assertFalse(roster()['analysis']['online'])
        self.client.post(self.base+'/jobs',json=dict(stage_id='collection',goal='模拟采集')).raise_for_status()
        job = self.pull('collection').json()
        with app.database() as conn:
            conn.execute('UPDATE stage_bots SET last_seen=1 WHERE id=?',('collection',))
        self.assertFalse(roster()['collection']['online'])
        path = self.base+'/jobs/'+job['job_id']+'/renew'
        for who,status in [('analysis',409),('collection',200)]:
            reply = self.client.post(path,headers={'Authorization':'Bearer token-'+who},json={'lease_id':job['lease_id']})
            self.assertEqual(status,reply.status_code)
        self.assertTrue(roster()['collection']['online'])
