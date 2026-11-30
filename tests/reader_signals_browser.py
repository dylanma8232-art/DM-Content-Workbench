import unittest

from playwright.sync_api import expect

from library_browser import LocalBrowserFixture
from test_reader_signals import create_publication_review


class ReaderSignalBrowserTests(LocalBrowserFixture):
    def test_blind_from_collection_and_read_result(self):
        self.create()
        self.client.post('/api/projects/1/signals',json={'lane':'own','quote':'如何选题？'}).raise_for_status()
        with self.workspace() as page:
            page.locator('#channelNav').click()
            page.get_by_role('button',name='直接盲选并计时').click()
            dialog = page.get_by_role('dialog',name='选题盲选')
            dialog.get_by_role('button',name='选这条').click()
            expect(dialog).to_contain_text('所选题原排第 1')
            dialog.get_by_role('button',name='退出').click()
            page.locator('#topicsNav').click()
            page.get_by_text('盲选计时记录',exact=True).click()
            expect(page.locator('.readerDaily')).to_contain_text('短名单 1 / 候选 1')

    def test_confirm_publication_review_and_open_batch_replay(self):
        run = self.create()
        for stage in (1, 2):
            self.client.post(f'/api/runs/{run}/advance', json={'stage': stage}).raise_for_status()
        create_publication_review(self.client)
        with self.workspace() as page:
            page.locator('#topicsNav').click()
            panel = page.locator('.readerDaily')
            toggle = panel.get_by_text('作品复盘与推荐规则', exact=True)
            toggle.click()
            panel.get_by_label('匹配选题标题的关键词').fill('工具')
            panel.get_by_role('button', name='确认规则并用于新批次').click()
            expect(panel.get_by_text('v1 · 优先推荐「工具」')).to_be_visible()
            panel.get_by_role('button', name='打开批次重算').click()
            page.once('dialog', lambda dialog: dialog.accept())
            page.get_by_role('button', name='按当前项目默认规则重新运行').click()
            expect(page.locator('#runName')).to_have_text('阅读 · 重算')

    def test_lock_outside_top_three(self):
        self.create()
        for index in range(12):
            self.client.post('/api/projects/1/signals', json={'lane': 'own', 'quote': f'问题{index}', 'problem': f'题目{index}'}).raise_for_status()
        with self.workspace() as page:
            page.locator('#topicsNav').click()
            panel = page.locator('.readerDaily')
            expect(panel.get_by_role('button', name='锁定此题')).to_have_count(3)
            panel.get_by_text('查看全部候选（12）').click()
            fourth = panel.locator('details > article').nth(3)
            title = fourth.locator('h3').inner_text()
            fourth.get_by_role('button', name='锁定此题').click()
            expect(panel.get_by_text('查看全部候选（11）')).to_be_visible()
            expect(panel.get_by_role('heading', name=title, exact=True)).to_be_visible()

    def test_record_review_and_lock_on_phone(self):
        self.create()
        with self.workspace() as page:
            page.locator('#channelNav').click()
            page.locator('#readerSignalEntry summary').click()
            form = page.locator('#readerSignalForm')
            form.locator('[name=source_label]').fill('本号剪辑教程')
            form.locator('[name=quote]').fill('怎么批量改字幕里的人名？')
            form.locator('[name=problem]').fill('批量改字幕人名')
            form.get_by_role('button', name='保存原话').click()
            expect(page.locator('#readerSignalStatus')).to_contain_text('已收录')
            page.locator('#topicsNav').click()
            panel = page.locator('.readerDaily')
            expect(panel.get_by_role('heading', name='批量改字幕人名')).to_be_visible()
            panel.get_by_text('近期收录的原话').click()
            panel.locator('li summary').get_by_text('批量改字幕人名').click()
            panel.get_by_label('归并到问题').fill('字幕纠错')
            panel.get_by_role('button', name='保存归并').click()
            expect(panel.get_by_role('heading', name='字幕纠错')).to_be_visible()
            panel.get_by_role('button', name='锁定此题').click()
            expect(panel.get_by_role('heading', name='已锁定')).to_be_visible()
            panel.get_by_text('查看读者原话').click()
            expect(panel.locator('article q')).to_have_text('怎么批量改字幕里的人名？')
            self.assertLessEqual(panel.bounding_box()['width'], 390)


if __name__ == '__main__':
    unittest.main()
