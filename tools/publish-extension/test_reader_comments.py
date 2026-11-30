"""Exercise the shared detail collector against rendered, offline platform markup."""
import unittest
from pathlib import Path

from playwright.sync_api import sync_playwright


class ReaderCommentsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.api = sync_playwright().start()
        cls.browser = cls.api.chromium.launch(channel='chrome', headless=True)
        source = Path(__file__).with_name('collect-detail.mjs').read_text().replace('export function', 'function', 1)
        cls.collect = 'args => { ' + source + '; return collectDetail(...args); }'

    @classmethod
    def tearDownClass(cls):
        cls.browser.close()
        cls.api.stop()

    def read(self, platform, url, external_id, html, **settings):
        page = self.browser.new_page()
        self.addCleanup(page.close)
        page.route('**/*', lambda route: route.fulfill(content_type='text/html; charset=utf-8', body=html))
        page.goto(url)
        return page.evaluate(self.collect, [{'platform': platform, **settings}, {'external_id': external_id, 'url': url}, True])

    def test_lazy_bilibili_shadow_thread(self):
        html = '''<main style="height:200vh"></main><div id="commentapp" style="height:200px"><bili-comments></bili-comments></div>
        <script>
        addEventListener('scroll', () => setTimeout(() => {
            function append(host, tag) {
                const node = document.createElement(tag);
                (host.shadowRoot || host.attachShadow({mode:'open'})).append(node);
                return node;
            }
            const thread = append(document.querySelector('bili-comments'), 'bili-comment-thread-renderer');
            const reply = append(thread, 'bili-comment-renderer');
            const text = append(append(reply, 'bili-rich-text'), 'span');
            text.id = 'contents'; text.innerText = 'Rendered reply';
            const name = append(append(reply, 'bili-comment-user-info'), 'span');
            name.id = 'user-name'; name.innerText = 'Reader';
        }, 100), {once:true});
        </script>'''
        result = self.read('bilibili', 'https://www.bilibili.com/video/BV1xx411c7mD', 'BV1xx411c7mD', html)
        self.assertEqual(result['reader_comments'], [{'quote': 'Rendered reply', 'reader': 'Reader'}])

    def test_note_quotes_stay_with_their_reader(self):
        def row(text, reader='', attrs='', child=''):
            return (f'<div class="comment-item" {attrs}><div class="author"><span class="name">{reader}</span></div>'
                    f'<div class="content"><span class="note-text">{text}</span></div>{child}</div>')

        note = '0123456789abcdef01234567'
        rows = row('真实文字', '甲', child=row('嵌套回复')) + row('真实文字', '甲') + row('真实文字', '乙')
        rows += row('隐藏文字', attrs='style="opacity:0"') + row('隐藏文字', attrs='hidden')
        rows += row('🎉' * 1001, '名' * 101) + ''.join(row(str(index)) for index in range(20))
        section = f'<div class="comments-container">{rows}</div>'
        html = f'<main id="noteContainer"><div id="detail-desc">作品正文</div>{section}</main>{section}'
        url = f'https://www.xiaohongshu.com/explore/{note}'
        result = self.read('xiaohongshu', url, note, html)
        for limit in (0,2,20):
            limited = self.read('xiaohongshu',url,note,html,comment_limit=limit)
            self.assertEqual(result['reader_comments'][:limit],limited['reader_comments'])
            self.assertEqual('作品正文',limited['body'])
        self.assertEqual(result['body'], '作品正文')
        self.assertEqual(result['reader_comments'], [
            {'quote': '真实文字', 'reader': '甲'}, {'quote': '嵌套回复', 'reader': ''},
            {'quote': '真实文字', 'reader': '乙'}, {'quote': '🎉' * 1000, 'reader': '名' * 100},
            *[{'quote': str(index), 'reader': ''} for index in range(16)]])
        self.assertEqual(self.read('xiaohongshu', url, 'wrong', html)['reader_comments'], [])

    def test_detail_platforms(self):
        for platform, url, external_id, html in [
            ('bilibili', 'https://www.bilibili.com/video/BV1xx411c7mD', 'BV1xx411c7mD',
             '<div id="comment"><div class="root-reply-container"><b class="user-name">A</b><i class="reply-content">Q</i></div></div>'),
            ('instagram', 'https://www.instagram.com/p/post/', 'post',
             '<main><article><div data-testid="comment"><b data-testid="comment-author">A</b><i data-testid="comment-text">Q</i></div></article></main>'),
            ('tiktok', 'https://www.tiktok.com/@test/video/123', '123',
             '<main><div data-e2e="comment-list"><div class="DivCommentItemWrapper"><b data-e2e="comment-username-1">A</b><i data-e2e="comment-level-1">Q</i></div></div></main>'),
            ('douyin', 'https://www.douyin.com/video/123', '123',
             '<main><div data-e2e="comment-list"><div data-e2e="comment-item"><b data-e2e="comment-user-name">A</b><i data-e2e="comment-item-text">Q</i></div></div></main>'),
        ]:
            with self.subTest(platform=platform):
                result = self.read(platform, url, external_id, html)
                self.assertEqual(result['reader_comments'], [{'quote': 'Q', 'reader': 'A'}])


if __name__ == '__main__':
    unittest.main()
