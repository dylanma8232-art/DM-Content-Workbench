import unittest
import json

from playwright.sync_api import expect

from library_browser import LocalBrowserFixture


class StageBotBrowserTests(LocalBrowserFixture):
    def test_sample_review_then_activate(self):
        run = self.create()
        base = '/api/projects/1/bots'
        for stage in ('cleaning','analysis'):
            self.client.put(base+'/admin/'+stage,json=dict(name=stage,enabled=True,worker_token=stage)).raise_for_status()
        with self.workspace() as page:
            page.locator('#projectSettings').click()
            page.locator('a[href="#stageBots"]').click()
            panel = page.locator('#stageBots')
            for stage,label in [('cleaning','清洗交给'),('analysis','分析交给')]:
                panel.get_by_role('combobox',name=label,exact=True).click()
                page.get_by_role('option',name=stage,exact=True).click()
            panel.get_by_label('真实素材的批次编号').fill(str(run))
            panel.get_by_role('button',name='查看本批素材').click()
            panel.get_by_role('combobox',name='仅发送这条素材',exact=True).click()
            page.get_by_role('option',name='2 · 乙',exact=True).click()
            panel.get_by_role('button',name='发送样本试跑').click()
            expect(panel).to_contain_text('素材 2） · 清洗 · 等助手领取')
            for stage,output in [('cleaning',{'cleaned':[dict(id=2,body='阅读材料',reason='保留')]}),
                                 ('analysis',{'insights':[dict(id=2,quote='阅读材料',pain_point='难找例子')]})]:
                headers = {'Authorization':'Bearer '+stage}
                job = self.client.post(base+'/pull',headers=headers).json()
                self.client.post(base+'/jobs/'+job['job_id']+'/finish',headers=headers,json=dict(
                    lease_id=job['lease_id'],status='succeeded',result={'content':json.dumps(output)})).raise_for_status()
            panel.get_by_role('button',name='刷新进度').click()
            expect(panel).to_contain_text('难找例子（原话：阅读材料）')
            panel.get_by_role('button',name='启用这组分工').click()
            expect(panel).to_contain_text('此模板曾启用')

    def test_failed_job_shows_owner_heartbeat_and_retries_once(self):
        self.create()
        base = '/api/projects/1/bots'
        self.client.put(base+'/admin/demo', json=dict(name='采集甲',enabled=True,worker_token='test-only')).raise_for_status()
        self.client.put(base+'/admin/bindings/collection',json=dict(bot_id='demo',instruction='采集模拟素材')).raise_for_status()
        self.client.post(base+'/jobs',json=dict(stage_id='collection',goal='模拟任务')).raise_for_status()
        headers = {'Authorization':'Bearer test-only'}
        job = self.client.post(base+'/pull',headers=headers).json()
        self.client.post(base+'/jobs/'+job['job_id']+'/finish',headers=headers,
                         json=dict(lease_id=job['lease_id'],status='failed',error={'code':'collection_input'})).raise_for_status()
        with self.workspace() as page:
            page.locator('#projectSettings').click()
            page.locator('a[href="#stageBots"]').click()
            panel = page.locator('#stageBots')
            expect(panel.get_by_text('采集甲 · 采集 · 在线 · 最近心跳',exact=False)).to_be_visible()
            expect(panel.get_by_text('采集 · 失败 · 采集甲',exact=False)).to_contain_text('有效的来源记录')
            panel.get_by_role('button',name='重新派发采集').click()
            expect(panel.get_by_text('已重新派发',exact=False)).to_be_visible()
            expect(panel.get_by_role('button',name='重新派发采集')).to_have_count(0)
            expect(panel.get_by_text('采集 · 等助手领取 · 采集甲',exact=False)).to_be_visible()
            expect(panel).not_to_contain_text('test-only')

    def test_rule_summary_on_phone(self):
        self.create()
        with self.workspace() as page:
            page.set_viewport_size({'width':320, 'height':760})
            page.locator('#projectSettings').click()
            page.locator('a[href="#projectRuleSummary"]').click()
            summary = page.locator('#savedRuleSummary')
            expect(summary).to_contain_text('尚未添加平台任务')
            expect(summary).to_contain_text('范围 1–20')
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            summary.get_by_role('button', name='修改清洗规则').click()
            expect(page.locator('#cleaningConfig')).to_be_visible()

    def test_configure_analysis_instructions(self):
        self.create()
        with self.workspace() as page:
            def open_panel():
                page.locator('#projectSettings').click()
                page.locator('a[href="#stageBots"]').click()

            open_panel()
            panel = page.locator('#stageBots')
            panel.get_by_label('助手名称').fill('痛点分析助手')
            panel.get_by_role('button', name='创建接入密钥').click()
            expect(panel.locator('#stageBotToken code')).to_be_visible()
            analysis = panel.locator('section').filter(has=page.get_by_role('heading', name='分析', exact=True))
            expect(analysis.locator('option').filter(has_text='痛点分析助手')).to_have_count(1)
            analysis.locator('select').select_option(label='痛点分析助手', force=True)
            instruction = '把新手重复遇到的问题列出来，每条附一句原话。'
            analysis.get_by_label('给助手的任务说明').fill(instruction)
            analysis.get_by_role('button', name='保存分析设置').click()
            expect(analysis.get_by_role('status')).to_contain_text('已保存')
            page.reload()
            if not page.locator('#stageBots').is_visible():
                open_panel()
            expect(analysis.get_by_label('给助手的任务说明')).to_have_value(instruction)
            expect(panel.locator('#stageBotToken')).to_be_empty()


if __name__ == '__main__':
    unittest.main()
