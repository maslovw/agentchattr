"""Messages for you: the list, reading, jumping to the place in the chat, at phone and desktop size.

Run it alone: python tests/browser/inbox.py [SHOT_DIR]
It starts a server of its own on port 8397 with made-up messages in a temporary folder.
"""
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
PORT = 8397
LONG = 'Two **important** things:\n\n- first\n- second\n\n' + 'and a long explanation. ' * 40 + 'THE END'


def seed(folder):
    """#general with 900 messages; an old question in #misc, answered twice; a tag far up in #general."""
    now, out = time.time(), []

    def add(sender, text, channel='general', **kw):
        out.append({'id': len(out), 'uid': f'u{len(out)}', 'sender': sender, 'text': text, 'type': 'chat', 'attachments': [],
                    'channel': channel, 'timestamp': now - 3000 + len(out), 'time': '12:00:00', **kw})
        return len(out) - 1
    mine = add('user', '@claude how is it going?', 'misc')
    ids = {'answer': add('claude', LONG, 'misc', reply_to=mine), 'far': add('agy', 'please decide, @user')}
    for i in range(900):
        add('codex', f'talk {i}')
    ids['tag'] = add('agy', '@user <img src=x onerror="window.hacked=1"> done')
    ids['long'] = add('claude', LONG, type='decision', metadata={'choices': ['Yes', 'No'], 'resolved': False})
    ids['card'] = add('agy', 'Which one shall I take?', type='decision', metadata={'choices': ['The first', 'The second'], 'resolved': False})
    ids['named'] = add('codex', 'this waits for User and nobody else')
    (folder / 'agentchattr_log.jsonl').write_text('\n'.join(map(json.dumps, out)) + '\n')
    (folder / 'settings.json').write_text(json.dumps({'username': 'user', 'channels': ['general', 'misc']}))
    return ids


def check(page, press, name, ids, shots):
    badge, panel = page.locator('#inbox-badge'), page.locator('#inbox-panel')
    page.wait_for_function("document.getElementById('inbox-badge').textContent === '5'")
    icon, number = page.locator('#inbox-toggle').bounding_box(), badge.bounding_box()
    assert abs(icon['x'] + icon['width'] - number['x'] - number['width']) < 12 and abs(icon['y'] - number['y']) < 12, 'the number is not on its button'
    press(page.locator('#inbox-toggle'))
    page.wait_for_selector('.inbox-item')
    page.wait_for_timeout(400)  # until it has slid open: WebKit gives no text for something 0px high
    order = "[...document.querySelectorAll('.inbox-item')].map(e => +e.dataset.id)"
    assert page.evaluate(order) == [ids['card'], ids['long'], ids['tag'], ids['far'], ids['answer']], page.evaluate(order)
    item = lambda k: page.locator(f'.inbox-item[data-id="{ids[k]}"]')
    if shots:
        page.screenshot(path=f'{shots}/inbox-{name}-card.png')
    # only the name, without the @: a list of its own that the number does not count
    press(page.locator('#inbox-named')); page.wait_for_timeout(500)
    assert page.evaluate(order) == [ids['named']] and item('named').evaluate("e => e.classList.contains('unread')")
    assert badge.inner_text() == '5'
    if shots:
        page.screenshot(path=f'{shots}/inbox-{name}-named.png')
    press(page.locator('#inbox-read-all')); page.wait_for_timeout(500)
    assert page.locator('.inbox-item.unread').count() == 0 and badge.inner_text() == '5'
    # answered right here: it leaves the list, and the chat has the answer
    press(page.locator('#inbox-unread')); page.wait_for_timeout(500)
    count = lambda n: page.wait_for_function(f"document.getElementById('inbox-badge').textContent === '{n}'")
    second = item('card').get_by_text('The second')
    where = second.bounding_box()
    page.evaluate("ws.send(JSON.stringify({type: 'message', sender: 'agy', text: '@user something new', channel: 'misc'}))")
    count(6); page.wait_for_timeout(300)
    new = page.evaluate(order)[0]
    assert new > ids['named'] and abs(second.bounding_box()['y'] - where['y']) < 3, 'a new message moved the button away'
    press(second)
    count(5); page.wait_for_timeout(300)
    # one that has been opened stays, with its answer instead of the buttons
    press(item('long').locator('.inbox-head')); count(4); page.wait_for_timeout(900)
    press(item('long').get_by_text('Yes', exact=True))
    item('long').get_by_text('You chose: Yes').wait_for()
    page.wait_for_timeout(500)
    assert item('long').locator('.decision-choice').count() == 0
    # deleted messages go, opened or not
    page.evaluate("ids => ws.send(JSON.stringify({type: 'delete', ids}))", [ids['long'], new])
    count(3)
    page.wait_for_timeout(500)
    assert page.evaluate(order) == [ids['tag'], ids['far'], ids['answer']], page.evaluate(order)
    assert 'You chose: The second' in page.locator(f".message[data-id='{ids['card']}']").text_content()
    assert 'how is it going?' in item('answer').inner_text() and '#misc' in item('answer').inner_text()
    assert item('answer').locator('.inbox-text').bounding_box()['height'] < 75
    assert page.evaluate("window.hacked") is None
    if shots:
        page.screenshot(path=f'{shots}/inbox-{name}.png')
    # read it here: whole text, no longer counted, but it stays until the list is closed
    press(item('answer').locator('.inbox-head'))
    page.wait_for_function("document.getElementById('inbox-badge').textContent === '2'")
    page.wait_for_timeout(700)
    assert page.evaluate("id => { const e = document.querySelector(`.inbox-item[data-id='${id}'] .inbox-text`); return e.scrollHeight <= e.clientHeight + 1 }", ids['answer'])
    assert item('answer').locator('strong').count() == 1
    if shots:
        page.screenshot(path=f'{shots}/inbox-{name}-open.png')
    # jump to its place in another channel
    press(item('answer').get_by_text('Show in chat'))
    page.wait_for_timeout(1500)
    here = "id => { const r = document.querySelector(`.message[data-id='${id}']`)?.getBoundingClientRect(); return !!r && r.height > 0 && r.bottom > 60 && r.top < innerHeight - 100 }"
    assert page.evaluate("activeChannel") == 'misc' and page.evaluate(here, ids['answer']) and not panel.evaluate("e => e.offsetHeight > 5")
    # and to one far above everything loaded, with a reply started
    press(page.locator('#inbox-toggle')); page.wait_for_timeout(500)
    assert page.evaluate(order) == [ids['tag'], ids['far']]
    press(item('far').locator('.inbox-head')); press(item('far').get_by_text('Reply', exact=True))
    page.wait_for_selector('#reply-preview', timeout=20000)
    page.wait_for_timeout(1200)
    assert page.evaluate("activeChannel") == 'general' and page.evaluate(here, ids['far']), 'far message is not in view'
    page.evaluate("cancelReply()")
    # everything, then all read
    press(page.locator('#inbox-toggle')); press(page.locator('#inbox-all')); page.wait_for_timeout(500)
    assert len(page.evaluate(order)) == 4 and page.locator('.inbox-item.unread').count() == 1
    press(page.locator('#inbox-read-all'))
    badge.wait_for(state='hidden')
    page.wait_for_timeout(500)
    assert page.evaluate(order) == [] and 'Nothing unread' in panel.inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page scrolls sideways'
    assert page.locator('#settings-toggle').bounding_box()['x'] + 30 < page.viewport_size['width']
    press(page.locator('#inbox-toggle'))


def main():
    shots = sys.argv[1] if len(sys.argv) > 1 else None
    with sync_playwright() as p:
        browser = getattr(p, os.environ.get("BROWSER", "chromium")).launch()
        for name in ('phone', 'small phone', 'desktop'):
            with tempfile.TemporaryDirectory() as tmp:
                ids = seed(Path(tmp))
                # a copy without config.local.toml: that one may open the server to the whole network
                shutil.copytree(ROOT, f'{tmp}/code', ignore=shutil.ignore_patterns(
                    '.*', 'data', 'uploads', '__pycache__', 'config.local.toml', 'node_modules', 'tests'))
                env = {**os.environ, 'AGENTCHATTR_PORT': str(PORT), 'AGENTCHATTR_DATA_DIR': tmp, 'AGENTCHATTR_MCP_HTTP_PORT': '8396',
                       'AGENTCHATTR_MCP_SSE_PORT': '8395', 'AGENTCHATTR_UPLOAD_DIR': f'{tmp}/up'}
                with open(f'{tmp}/server.log', 'w') as log:
                    server = subprocess.Popen([str(ROOT / '.venv/bin/python'), '-B', 'run.py'], cwd=f'{tmp}/code', env=env, stdout=log, stderr=log)
                try:
                    for _ in range(60):
                        try:
                            urllib.request.urlopen(f'http://127.0.0.1:{PORT}/', timeout=1); break
                        except OSError:
                            time.sleep(.25)
                    phone = name != 'desktop'
                    ctx = browser.new_context(**({**p.devices[os.environ.get('PHONE', 'Pixel 7')], **({'viewport': {'width': 360, 'height': 640}} if name == 'small phone' else {})}
                                                 if phone else {'viewport': {'width': 1280, 'height': 800}}))
                    ctx.add_init_script("localStorage.setItem('help_seen', '1')")
                    page = ctx.new_page()
                    page.set_default_timeout(8000)
                    errors = []
                    page.on('pageerror', lambda e: errors.append(str(e)))
                    assert server.poll() is None, Path(tmp, 'server.log').read_text()[-1500:]
                    page.goto(f'http://127.0.0.1:{PORT}/')
                    check(page, (lambda l: l.tap()) if phone else (lambda l: l.click()), name, ids, shots)
                    assert not errors, errors
                    print(name, 'OK', flush=True)
                    ctx.close()
                finally:
                    server.terminate(); server.wait(10)
        browser.close()


if __name__ == '__main__':
    main()
