from playwright.sync_api import expect

from library_browser import LocalBrowserFixture
from test_peer_report import PeerSamples


class PeerReportBrowserTests(PeerSamples, LocalBrowserFixture):
    def test_compare_filter_and_trace_at_320px(self):
        self.create()
        self.sample('alice','111'); self.sample('bob','222'); self.sample('carol','333')
        with self.workspace() as page:
            page.set_viewport_size({'width':320,'height':780})
            page.locator('#channelNav').click()
            panel = page.locator('#peerReport')
            panel.get_by_text('竞品账号对比',exact=True).click()
            submit = panel.get_by_role('button',name='生成对比报表')
            panel.get_by_label('X · alice',exact=True).check()
            expect(submit).to_be_disabled()
            panel.get_by_label('X · bob',exact=True).check(); submit.click()
            expect(panel.get_by_role('status')).to_contain_text('已比较 2 个账号')
            expect(panel.get_by_role('heading',name='X · carol')).to_have_count(0)
            card = panel.locator('section').filter(has=page.get_by_role('heading',name='X · alice'))
            expect(card.get_by_role('link',name='作品 111')).to_have_attribute('href','https://x.com/alice/status/111')
            expect(card).to_contain_text('先把第一行字幕放大')
            gaps = card.locator('details').filter(has=page.locator('summary',has_text='内容空缺'))
            gaps.locator('summary').click()
            expect(gaps).to_contain_text('能不能补一个放大教程')
            expect(gaps.get_by_role('link')).to_have_attribute('href','https://x.com/alice/status/111')
            self.assertTrue(page.evaluate('document.documentElement.scrollWidth <= innerWidth'))
            panel.get_by_label('起始入库日期').fill('2001-01-01')
            panel.get_by_label('截止入库日期').fill('2001-01-31')
            submit.click(); expect(panel.get_by_role('list')).to_contain_text('X · alice：0 部入库作品，0 条已收录评论')
            expect(card).to_contain_text('所选日期没有作品入库')
            expect(card.get_by_role('link')).to_have_count(0)
