"""The agent buttons above the message box, in the real page, at phone and desktop size.

Run an isolated Agentchattr server, then: python tests/browser/mention_buttons.py http://127.0.0.1:PORT [SHOT_DIR]
Agents are put into the page only; what would be sent is caught in the page.
"""
import os
import sys

from playwright.sync_api import sync_playwright

AGENTS = """(extra) => applyAgentConfig({
    claude: {label: 'claude', color: '#da7756', state: 'active'}, codex: {label: 'codex', color: '#10a37f', state: 'active'},
    agy: {label: 'agy', color: '#4285f4', state: 'active'}, pi: {label: 'pi', color: '#a78bfa', state: 'active'},
    'mac-claude': {label: 'mac-claude', color: '#e8a87c', state: 'active'}, 'biz-claude': {label: 'biz-claude', color: '#c96f4a', state: 'active'},
    'biz-agy': {label: 'biz-agy', color: '#5f9bf5', state: 'active'}, ...extra})"""


def picked(page):
    return page.evaluate("[...document.querySelectorAll('.mention-toggle.active')].map(b => b.dataset.agent)")


def look(page, agent):
    return page.evaluate("a => { const s = getComputedStyle(document.querySelector(`.mention-toggle[data-agent=\"${a}\"]`));"
                         " return s.backgroundColor + s.borderColor + s.color }", agent)


def sent(page, text, attachment=False):
    """What the page would send for this text, without sending it."""
    return page.evaluate("""([text, attachment]) => {
        const real = ws.send, out = []; ws.send = m => out.push(JSON.parse(m).text);
        if (attachment) pendingAttachments = [{name: 'x.png', url: '/uploads/x.png'}];
        document.getElementById('input').value = text;
        try { sendMessage(); } finally { ws.send = real; pendingAttachments = []; document.getElementById('input').value = ''; }
        return out }""", [text, attachment])


def check_sending(page, tap, btn, none):
    """The selected agents get every message; a name typed in the text never changes the selection."""
    page.wait_for_function("ws && ws.readyState === WebSocket.OPEN")
    tap(btn('claude'))
    assert sent(page, 'hello') == ['@claude hello']
    assert sent(page, 'stop @codex when done') == ['@claude stop @codex when done']
    assert sent(page, '@Claude hi') == ['@Claude hi'], 'no double tag'
    assert sent(page, 'see @claude-2') == ['@claude see @claude-2'], 'a longer name is somebody else'
    assert sent(page, '', attachment=True) == ['@claude'], 'only a picture'
    assert sent(page, '/summary') == ['@claude /summary']
    assert picked(page) == ['claude']
    # my own message coming back from the server, or from my other device, does not change it either
    page.evaluate("appendMessage({id: 999001, sender: username, text: '@codex hi', type: 'chat', channel: activeChannel, time: '12:00:00', timestamp: 1})")
    assert picked(page) == ['claude']
    tap(none)
    assert sent(page, '@codex only you') == ['@codex only you'] and picked(page) == []
    assert sent(page, 'nobody') == ['nobody'], 'after None nobody is tagged'
    assert sent(page, '/summary') == [], 'needs an agent'
    page.evaluate("document.getElementById('input').value = ''")


def check(page, tap, phone, shots):
    page.evaluate(AGENTS, {})
    btn = lambda a: page.locator(f'.mention-toggle[data-agent="{a}"]')
    none = page.locator('#mention-none')
    page.evaluate("clearMentions()")
    plain = look(page, 'codex')
    assert none.inner_text() == 'None'
    tap(btn('codex')); tap(btn('claude'))
    assert picked(page) == ['claude', 'codex'] or set(picked(page)) == {'claude', 'codex'}, picked(page)
    assert none.inner_text() == '✕ None (2)'
    if shots:
        page.locator('footer').screenshot(path=f'{shots}/{"phone" if phone else "desktop"}.png')
    # second tap clears it, and it looks exactly as before, even with the finger or mouse gone only just now
    tap(btn('codex'))
    if not phone:
        page.mouse.move(5, 5)
    assert picked(page) == ['claude'] and look(page, 'codex') == plain, (look(page, 'codex'), plain)
    # the look does not depend on what the agent is doing
    page.evaluate("updateStatus({claude: {available: true, busy: true}, codex: {available: true, busy: true}})")
    assert look(page, 'codex') == plain
    # an agent reconnects between finger down and finger up: the tap still counts
    page.evaluate("window.keep = document.querySelector('.mention-toggle[data-agent=\"agy\"]')")
    page.evaluate(AGENTS, {})
    assert page.evaluate("keep.isConnected"), 'the button was replaced'
    # a new agent still appears, the selection survives
    page.evaluate(AGENTS, {'kilo': {'label': 'kilo', 'color': '#ffcc00', 'state': 'active'}})
    assert btn('kilo').count() == 1 and picked(page) == ['claude']
    assert page.evaluate("inkOn('#202040') === '#ffffff' && inkOn('#ffcc00') === '#10131a'")
    # None clears everything, also after a reload
    tap(none)
    assert picked(page) == [] and none.inner_text() == 'None'
    page.reload(); page.wait_for_function("typeof applyAgentConfig === 'function'")
    page.wait_for_timeout(800)  # the server's own agent list comes first, or it wipes the made-up ones (seen in WebKit)
    page.evaluate(AGENTS, {})
    assert picked(page) == []
    check_sending(page, tap, btn, none)
    if phone:
        sizes = page.evaluate("[...document.querySelectorAll('.mention-toggle, #mention-none')].map(b => b.getBoundingClientRect().height)")
        assert min(sizes) >= 36 and max(sizes) < 38, sizes
        # scrolled: None is only an X, always in reach, and the other buttons don't jump
        tap(btn('claude'))
        scroll = "x => { document.getElementById('mention-toggles-row').scrollLeft = x }"
        page.evaluate(scroll, 8); page.wait_for_timeout(100)
        before, wide = btn('agy').bounding_box()['x'], none.bounding_box()['width']
        assert none.inner_text() == '✕ None (1)'
        page.evaluate(scroll, 60); page.wait_for_timeout(100)
        assert none.inner_text() == '✕' and none.bounding_box()['width'] < wide / 2
        assert abs(before - 52 - btn('agy').bounding_box()['x']) < 1.5, 'the buttons jumped'
        page.evaluate(scroll, 300); page.wait_for_timeout(100)
        assert none.bounding_box()['x'] < 20, 'None must stay in reach'
        if shots:
            page.locator('footer').screenshot(path=f'{shots}/phone-scrolled.png')
        tap(none)
        assert picked(page) == [] and none.inner_text() == '✕'
        page.evaluate(scroll, 0); page.wait_for_timeout(100)
        assert none.inner_text() == 'None'
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page itself scrolls sideways'


def main():
    base, shots = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    with sync_playwright() as p:
        browser = getattr(p, os.environ.get("BROWSER", "chromium")).launch()
        for phone in (True, False):
            ctx = browser.new_context(**(p.devices[os.environ.get('PHONE', 'Pixel 7')] if phone else {'viewport': {'width': 1280, 'height': 800}}))
            ctx.add_init_script("localStorage.setItem('help_seen', '1')")
            page = ctx.new_page()
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(base); page.wait_for_function("typeof applyAgentConfig === 'function'")
            page.wait_for_timeout(800)
            check(page, (lambda l: l.tap()) if phone else (lambda l: l.click()), phone, shots)
            assert not errors, errors
            print('phone' if phone else 'desktop', 'OK', flush=True)
            ctx.close()
        browser.close()


if __name__ == '__main__':
    main()
