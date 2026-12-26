"""Messages for you: swipe an unread one to the left to mark it read.

Run it alone: python tests/browser/inbox_swipe.py [SHOT_DIR]
Uses the server and the made-up messages of inbox.py. Chromium gets real touches (they scroll as well), other engines
only the pointer events.
"""
import os

import inbox

REAL = os.environ.get('BROWSER', 'chromium') == 'chromium'
SEND = """([kind, x, y]) => (window.under = kind === 'pointerdown' ? document.elementFromPoint(x, y) : window.under).dispatchEvent(
    new PointerEvent(kind, {clientX: x, clientY: y, pointerId: 7, pointerType: 'touch', isPrimary: true, bubbles: true}))"""


def check(page, press, name, ids, shots):
    order = "[...document.querySelectorAll('.inbox-item')].map(e => +e.dataset.id)"
    count = lambda n: page.wait_for_function(f"document.getElementById('inbox-badge').textContent === '{n}'")
    item = lambda k: page.locator(f'.inbox-item[data-id="{ids[k]}"]')
    cdp = page.context.new_cdp_session(page) if REAL else None

    def touch(kind, x=0, y=0):
        if REAL:
            cdp.send('Input.dispatchTouchEvent', {'type': f'touch{kind}', 'touchPoints': [] if kind in ('End', 'Cancel') else [{'x': x, 'y': y}]})
        else:
            page.evaluate(SEND, [{'Start': 'pointerdown', 'Move': 'pointermove', 'End': 'pointerup', 'Cancel': 'pointercancel'}[kind], x, y])

    def drag(where, dx, dy=0, ms=30, up=True):
        where.scroll_into_view_if_needed()
        b = where.bounding_box()
        x, y = (b['x'] + b['width'] * (.85 if dx < 0 else .2)), b['y'] + b['height'] / 2
        touch('Start', x, y)
        for i in range(1, 11):
            page.wait_for_timeout(ms)
            touch('Move', x + dx * i / 10, y + dy * i / 10)
        if up:
            touch('End', x + dx, y + dy)
            page.wait_for_timeout(700)

    count(5)
    press(page.locator('#inbox-toggle'))
    page.wait_for_selector('.inbox-item'); page.wait_for_timeout(400)
    every = [ids['card'], ids['long'], ids['tag'], ids['far'], ids['answer']]
    assert page.evaluate(order) == every
    wide = page.viewport_size['width']
    if name == 'desktop':  # a mouse still marks text
        b = item('tag').bounding_box()
        page.mouse.move(b['x'] + 900, b['y'] + 20); page.mouse.down(); page.mouse.move(b['x'] + 100, b['y'] + 20, steps=8); page.mouse.up()
        page.wait_for_timeout(500)
        assert page.evaluate(order) == every
        count(5)
        return
    # too short, to the right, up and down: nothing is read
    drag(item('tag'), -wide * .2, ms=60)
    assert item('tag').evaluate("e => e.style.transform") == '' and page.evaluate(order) == every
    drag(item('tag'), wide * .6)
    before = page.locator('#inbox-panel').evaluate("e => e.scrollTop")
    drag(item('tag'), -20, -200)
    assert page.evaluate(order) == every
    if REAL and name == 'small phone':
        assert page.locator('#inbox-panel').evaluate("e => e.scrollTop") > before, 'up and down no longer scrolls'
    page.locator('#inbox-panel').evaluate("e => e.scrollTop = 0")
    count(5)
    # held halfway while a new message arrives: the row stays under the finger, then it goes
    drag(item('tag'), -wide * .6, up=False)
    page.evaluate("ws.send(JSON.stringify({type: 'message', sender: 'agy', text: '@user meanwhile', channel: 'misc'}))")
    count(6); page.wait_for_timeout(500)
    assert 'translateX' in item('tag').get_attribute('style') and page.evaluate(order) == every
    if shots:
        page.screenshot(path=f'{shots}/swipe-{name}.png')
    touch('End'); count(5); page.wait_for_timeout(700)
    new = page.evaluate(order)[0]
    assert page.evaluate(order) == [new] + [i for i in every if i != ids['tag']], page.evaluate(order)
    # a quick short flick, started on a button of a question: read, but not answered
    page.locator('#inbox-panel').evaluate("e => e.scrollTop = 0")
    b = item('card').get_by_text('The second')
    box = b.bounding_box()
    touch('Start', box['x'] + 60, box['y'] + 10)
    for i in range(1, 5):
        touch('Move', box['x'] + 60 - 22 * i, box['y'] + 10)
    touch('End', box['x'] - 28, box['y'] + 10)
    count(4); page.wait_for_timeout(700)
    assert ids['card'] not in page.evaluate(order)
    card = page.evaluate("id => fetch('/api/inbox?all=1', {headers: {'X-Session-Token': SESSION_TOKEN}}).then(r => r.json()).then(d => d.messages.find(m => m.id === id))", ids['card'])
    assert not card['unread'] and not card['metadata']['resolved'], 'the swipe pressed the button'
    # the server does not take it: the message comes back
    page.route('**/api/inbox/read', lambda r: r.fulfill(status=500, body='{}'))
    drag(item('far'), -wide * .7)
    page.wait_for_timeout(500)
    assert ids['far'] in page.evaluate(order) and item('far').evaluate("e => e.classList.contains('unread')")
    page.unroute('**/api/inbox/read')
    drag(item('far'), -wide * .7); count(3)
    # in "All" it stays, as a read one, and a tap still opens a message
    press(page.locator('#inbox-all')); page.wait_for_timeout(500)
    n = len(page.evaluate(order))
    drag(item('answer'), -wide * .7); count(2)
    assert len(page.evaluate(order)) == n and not item('answer').evaluate("e => e.classList.contains('unread')")
    press(item('answer').locator('.inbox-head')); page.wait_for_timeout(300)
    assert item('answer').evaluate("e => e.classList.contains('open')")
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page scrolls sideways'
    page.reload(); count(2)  # kept on the server


if __name__ == '__main__':
    inbox.check = check
    inbox.main()
