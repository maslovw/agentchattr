"""The agent buttons above the message box, in the real page, at phone and desktop size.

Run an isolated Agentchattr server, then: python tests/browser/mention_buttons.py http://127.0.0.1:PORT [SHOT_DIR]
Agents are put into the page only; nothing is sent.
"""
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
    page.reload(); page.wait_for_function("typeof applyAgentConfig === 'function'"); page.evaluate(AGENTS, {})
    assert picked(page) == []
    if phone:
        sizes = page.evaluate("[...document.querySelectorAll('.mention-toggle, #mention-none')].map(b => b.getBoundingClientRect().height)")
        assert min(sizes) >= 44, sizes
        page.evaluate("document.getElementById('mention-toggles-row').scrollLeft = 300")
        assert none.bounding_box()['x'] < 20, 'None must stay in reach'
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page itself scrolls sideways'


def main():
    base, shots = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for phone in (True, False):
            ctx = browser.new_context(**(p.devices['Pixel 7'] if phone else {'viewport': {'width': 1280, 'height': 800}}))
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
