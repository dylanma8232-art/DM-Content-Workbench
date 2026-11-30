"""Run the installed extension against offline Bilibili pages and a temporary workbench."""
import json
import os
import re
from pathlib import Path
import shutil
import socket
import sys
import tempfile
from threading import Thread
import unittest
from unittest.mock import patch

import httpx
from playwright.sync_api import expect, sync_playwright
import uvicorn

EXTENSION = Path(__file__).resolve().parent
sys.path.insert(0, str(EXTENSION.parents[1]))
import app


class BrowserUploadTest(unittest.TestCase):
    def test_popup_uploads_lazy_comment_and_first_pass_caption(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {'DM_DATA_DIR': str(folder / 'db'), 'DM_MODEL_BASE_URL': ''}))
        self.enterContext(patch('content_media.shutil.which', return_value=None))
        listener = self.enterContext(socket.socket())
        listener.bind(('127.0.0.1', 0))
        origin = f'http://127.0.0.1:{listener.getsockname()[1]}'
        listener.listen()
        server = uvicorn.Server(uvicorn.Config(app.app, log_level='error'))
        thread = Thread(target=server.run, kwargs={'sockets': [listener]}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 5)
        self.addCleanup(setattr, server, 'should_exit', True)
        client = self.enterContext(httpx.Client(base_url=origin, timeout=15))
        base = '/api/projects/1/collection-tasks'
        response = client.post(base, json=dict(platform='bilibili', mode='topic', query='tea', limit=1))
        response.raise_for_status()
        task_id = response.json()['id']
        path = f'{base}/{task_id}'
        client.post(path + '/run').raise_for_status()
        extension = folder / 'extension'
        shutil.copytree(EXTENSION, extension)
        manifest = extension / 'manifest.json'
        config = json.loads(manifest.read_text())
        config['host_permissions'] += ['https://search.bilibili.com/*', 'https://www.bilibili.com/*']
        manifest.write_text(json.dumps(config))
        api = self.enterContext(sync_playwright())
        context = api.chromium.launch_persistent_context(folder / 'profile', channel='chromium', args=[
            f'--disable-extensions-except={extension}', f'--load-extension={extension}',
            '--host-resolver-rules=MAP *.bilibili.com ~NOTFOUND'])
        self.addCleanup(context.close)
        worker = next(iter(context.service_workers), None) or context.wait_for_event('serviceworker')
        workbench = context.pages[0]
        detail_url = 'https://www.bilibili.com/video/av1'
        context.route('https://search.bilibili.com/**', lambda route: route.fulfill(content_type='text/html',
            body=f'<main><div class="video-card"><a href="{detail_url}">Video title</a></div></main>'))
        context.route(detail_url, lambda route: route.fulfill(content_type='text/html; charset=utf-8', body='''
            <video></video><div class="video-desc-container">Original description</div>
            <div style="height:200vh"></div><div id="commentapp" style="height:150px"></div>
            <script>
            const player = document.querySelector('video');
            const track = player.addTextTrack('captions', 'English', 'en');
            track.mode = 'hidden'; track.addCue(new VTTCue(1, 3, 'Original subtitle'));
            addEventListener('scroll', () => {
                player.remove();
                document.querySelector('#commentapp').innerHTML = '<div id="comment"><div class="root-reply-container"><b class="user-name">Ada</b><span class="reply-content">怎么修改字幕？</span></div></div>';
            }, {once:true});
            </script>'''))
        workbench.goto(origin)
        workbench.wait_for_function("document.documentElement.dataset.dmCollectExtension === '1'")
        workbench.evaluate('source => document.addEventListener("click", () => window.postMessage({type:"dm-collect-open", project:1, source}, location.origin), {once:true})', task_id)
        with context.expect_page() as target:
            workbench.mouse.click(1, 1)
        platform = target.value
        platform.goto(client.get(path).json()['url'])
        expect(platform.locator('a')).to_have_text('Video title')
        popup = context.new_page()
        platform.bring_to_front()
        popup.goto(worker.url.rsplit('/', 1)[0] + '/popup.html')
        expect(popup.locator('#collect')).to_be_visible()
        popup.locator('#collect').evaluate('button => button.click()')
        expect(popup.locator('#status')).to_have_text(re.compile(r'新增|HTTP|失败|重试'), timeout=15000)
        task = client.get(path).json()
        self.assertEqual(task['status'], 'completed', popup.locator('#status').inner_text())
        raw = client.get(f"/api/runs/{task['run_id']}").json()['payload']['materials'][0]['raw']
        self.assertEqual(raw['reader_comments'], [{'quote': '怎么修改字幕？', 'reader': 'Ada'}])
        self.assertEqual(raw['url'], detail_url)
        self.assertEqual(raw['description_text'], 'Original description')
        self.assertEqual(raw['transcript_text'], 'Original subtitle')
        self.assertEqual(raw['transcript_segments'], [{'start': 1, 'end': 3, 'text': 'Original subtitle'}])
        with app.database() as conn:
            self.assertEqual(tuple(conn.execute('SELECT reader,quote,source_url FROM reader_signals').fetchone()),
                             ('Ada', '怎么修改字幕？', detail_url))


if __name__ == '__main__':
    unittest.main()
