import unittest

from analysis import recommendations


class TopicGroupingTests(unittest.TestCase):
    def groups(self, bodies, title='帖子', topics=(), excerpts=None):
        materials = [dict(id=ident, title=title, body=body) for ident, body in enumerate(bodies, 10)]
        insights = [dict(id=row['id'], quote=quote, matched=False)
                    for row, quote in zip(materials, excerpts or bodies)]
        themes = [dict(topic=topic, sources=[row['id'] for row in materials]) for topic in topics]
        candidates = recommendations(materials, insights, themes)
        self.assertEqual([entry['ids'] for entry in candidates if len(entry['ids']) == 1], [[row['id']] for row in materials])
        return [entry for entry in candidates if len(entry['ids']) > 1]

    def test_title_links_generic_and_configured_noise(self):
        title = 'How do I export subtitles?'
        bodies = [title + '\nHow do I use this project? https://example.org/export/subtitles',
                  title + '\nWhy did this project fail? https://example.org/export/subtitles']
        self.assertEqual(self.groups(bodies, title, ('project', 'https', title)), [])

    def test_same_tool_different_actions(self):
        self.assertEqual(self.groups(['How do I export chat history?', 'How do I remove chat history?']), [])

    def test_shared_task_and_only_supporting_sources(self):
        group, = self.groups(['How do I export chat history?', 'I need to export my chat history safely.',
                              'How do I export chat logs?'])
        self.assertEqual((group['term'], group['ids']), ('export chat history', [10, 11]))

    def test_chinese_shared_question(self):
        group, = self.groups(['请问如何导出字幕？', '怎样导出字幕？', '如何校准字幕时间？'])
        self.assertEqual((group['term'], group['ids']), ('导出字幕', [10, 11]))

    def test_unanchored_excerpts_do_not_create_support(self):
        self.assertEqual(self.groups(['如何导出字幕？', '这里讨论配色。'], excerpts=['如何导出字幕？'] * 2), [])

    def test_repeated_mentions_inside_one_material(self):
        self.assertEqual(self.groups(['如何导出字幕？如何导出字幕？', '未见相关反馈。']), [])
