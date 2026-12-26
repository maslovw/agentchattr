"""The paperclip in the message field: pick files, see them, send them; in the chat and in a job, phone and desktop size.

Run it alone: python tests/browser/attach_button.py [SHOT_DIR]
It starts a server of its own on port 8393 with made-up messages in a temporary folder.
"""
import base64
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
PORT = 8393
PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')
PHOTO = {'name': 'a photo.png', 'mimeType': 'image/png', 'buffer': PNG}
TEXT = {'name': 'notes "x".txt', 'mimeType': 'text/plain', 'buffer': b'hello'}


def pick(page, press, clip, files):
    with page.expect_file_chooser() as chooser:
        press(clip)
    assert chooser.value.is_multiple()
    chooser.value.set_files(files)


def inside(clip, field):
    c, f = clip.bounding_box(), field.bounding_box()
    assert f['x'] < c['x'] and c['x'] + c['width'] <= f['x'] + f['width'] + 1, (c, f)
    assert abs(c['y'] + c['height'] - f['y'] - f['height']) < 4, (c, f)
    assert float(field.evaluate("e => parseFloat(getComputedStyle(e).paddingRight)")) >= c['width'], 'text runs under the paperclip'


def check(page, press, name, shots):
    clip, field = page.locator('#input-row .attach-btn'), page.locator('#input')
    inside(clip, field)
    pick(page, press, clip, [PHOTO, TEXT])
    page.wait_for_function("document.querySelectorAll('#attachments .attachment-preview').length === 2")
    pick(page, press, clip, [TEXT])  # the same file once more, then taken out again
    page.wait_for_function("document.querySelectorAll('#attachments .attachment-preview').length === 3")
    press(page.locator('#attachments .attachment-remove').last)
    field.fill('a long line of text that has to stop before the paperclip ' * 3)
    inside(clip, field)
    if shots:
        page.screenshot(path=f'{shots}/attach-{name}.png')
    press(page.locator('#send'))
    page.wait_for_selector('.message .msg-attachments img')
    page.wait_for_timeout(300)
    last = page.locator('.message').last
    assert last.locator('.msg-attachments img').count() == 1 and 'notes "x".txt' in last.inner_text()
    assert page.locator('#attachments .attachment-preview').count() == 0 and field.input_value() == ''
    # a picture alone is a message too
    pick(page, press, clip, PHOTO)
    page.wait_for_selector('#attachments .attachment-preview')
    press(page.locator('#send'))
    page.wait_for_function("document.querySelectorAll('.message .msg-attachments img').length === 2")
    # in a job it goes to the job
    page.evaluate("""async () => { const r = await fetch('/api/jobs', {method: 'POST',
        headers: {'Content-Type': 'application/json', 'X-Session-Token': SESSION_TOKEN},
        body: JSON.stringify({title: 'A job', type: 'job', channel: 'general', created_by: 'user'})}); window.newJob = (await r.json()).id; }""")
    page.wait_for_timeout(500)
    page.evaluate("openJobFromBreadcrumb ? openJobFromBreadcrumb(newJob) : 0")
    page.wait_for_selector('#jobs-conv-input-text', state='visible')
    page.wait_for_timeout(500)
    clip = page.locator('.job-input-row .attach-btn')
    inside(clip, page.locator('#jobs-conv-input-text'))
    pick(page, press, clip, PHOTO)
    page.wait_for_selector('#job-attachments .attachment-preview')
    assert page.locator('#attachments .attachment-preview').count() == 0
    if shots:
        page.screenshot(path=f'{shots}/attach-{name}-job.png')
    press(page.locator('#job-send'))
    page.wait_for_selector('.job-msg-attachments img')
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page scrolls sideways'


def main():
    shots = sys.argv[1] if len(sys.argv) > 1 else None
    with sync_playwright() as p, tempfile.TemporaryDirectory() as tmp:
        browser = getattr(p, os.environ.get('BROWSER', 'chromium')).launch()
        # a copy without config.local.toml: that one may open the server to the whole network
        shutil.copytree(ROOT, f'{tmp}/code', ignore=shutil.ignore_patterns(
            '.*', 'data', 'uploads', '__pycache__', 'config.local.toml', 'node_modules', 'tests'))
        for i, name in enumerate(('phone', 'small phone', 'desktop')):
            data = Path(tmp, name.replace(' ', '-')); data.mkdir()
            (data / 'settings.json').write_text(json.dumps({'username': 'user', 'channels': ['general']}))
            env = {**os.environ, 'AGENTCHATTR_PORT': str(PORT), 'AGENTCHATTR_DATA_DIR': str(data), 'AGENTCHATTR_MCP_HTTP_PORT': '8392',
                   'AGENTCHATTR_MCP_SSE_PORT': '8391', 'AGENTCHATTR_UPLOAD_DIR': f'{data}/up'}
            with open(f'{data}/server.log', 'w') as log:
                server = subprocess.Popen([str(ROOT / '.venv/bin/python'), '-B', 'run.py'], cwd=f'{tmp}/code', env=env, stdout=log, stderr=log)
            try:
                for _ in range(60):
                    try:
                        urllib.request.urlopen(f'http://127.0.0.1:{PORT}/', timeout=1); break
                    except OSError:
                        time.sleep(.25)
                assert server.poll() is None, Path(data, 'server.log').read_text()[-1500:]
                phone = name != 'desktop'
                size = {'viewport': {'width': 360, 'height': 640}} if name == 'small phone' else {}
                ctx = browser.new_context(**({**p.devices[os.environ.get('PHONE', 'Pixel 7')], **size} if phone
                                             else {'viewport': {'width': 1280, 'height': 800}}))
                ctx.add_init_script("localStorage.setItem('help_seen', '1')")
                page = ctx.new_page()
                page.set_default_timeout(8000)
                errors = []
                page.on('pageerror', lambda e: errors.append(str(e)))
                page.goto(f'http://127.0.0.1:{PORT}/')
                page.wait_for_function("typeof ws !== 'undefined' && ws && ws.readyState === 1")
                check(page, (lambda l: l.tap()) if phone else (lambda l: l.click()), name, shots)
                assert not errors, errors
                print(name, 'OK', flush=True)
                ctx.close()
            finally:
                server.terminate(); server.wait(10)
        browser.close()


if __name__ == '__main__':
    main()
