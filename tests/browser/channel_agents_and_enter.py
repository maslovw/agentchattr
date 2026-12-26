"""The agent line at the top shows this channel's agents; Enter is a new line on a phone.

Run an isolated Agentchattr server, then: python tests/browser/channel_agents_and_enter.py http://127.0.0.1:PORT [SHOT_DIR]
Agents and messages are put into the page only; what would be sent is caught in the page.
"""
import os
import sys

from playwright.sync_api import sync_playwright

from mention_buttons import AGENTS

SHOWN = "[...document.querySelectorAll('#agent-status > *')].filter(p => p.offsetParent).map(p => p.dataset.agent || p.textContent)"


def say(page, id, sender, text, channel):
    page.evaluate("([id, sender, text, channel]) => appendMessage({id, sender, text, channel, type: 'chat', time: '12:00:00', timestamp: 1})",
                  [id, sender, text, channel])


def check_line(page, shots, name):
    page.evaluate("() => { for (const k in _channelPeople) delete _channelPeople[k]; }")
    page.evaluate(AGENTS, {})
    page.evaluate("showChannelPills()")
    assert len(page.evaluate(SHOWN)) == 7 and page.locator('.status-more').count() == 0, 'a new channel shows everybody'
    here = page.evaluate("activeChannel")
    say(page, 990001, 'claude', 'hello', here)
    say(page, 990002, page.evaluate("username"), '@agy look', here)
    say(page, 990003, 'biz-agy', 'elsewhere', 'other')
    assert page.evaluate(SHOWN) == ['claude', 'agy', '+5'], page.evaluate(SHOWN)
    if shots:
        page.screenshot(path=f'{shots}/top-{name}.png', clip={'x': 0, 'y': 0, 'width': page.viewport_size['width'], 'height': 130})
    # agents reconnecting and a drag keep it, "+5" stays last
    page.evaluate(AGENTS, {}); page.evaluate("reorderAgents()")
    assert page.evaluate(SHOWN)[-1] == '+5' and len(page.evaluate(SHOWN)) == 3, page.evaluate(SHOWN)
    assert page.evaluate("document.querySelector('#mention-toggles').lastElementChild.className") == 'room-members-btn'
    if name == 'desktop':  # dragged behind the last one you can see, not behind a hidden one
        one, two = (page.locator(f'.status-pill[data-agent="{a}"]').bounding_box() for a in ('claude', 'agy'))
        page.mouse.move(one['x'] + 9, one['y'] + 9); page.mouse.down()
        page.mouse.move(two['x'] + two['width'] - 3, two['y'] + 9, steps=6); page.mouse.up()
        assert page.evaluate(SHOWN) == ['agy', 'claude', '+5'], page.evaluate(SHOWN)
        assert page.evaluate("Object.keys(agentConfig)").index('claude') == page.evaluate("Object.keys(agentConfig)").index('agy') + 1
    # one of the others hangs: "+5" turns red
    page.evaluate("updateStatus({pi: {available: true, trouble: {level: 'stuck', short: 'x', text: 'x', since: 1}}})")
    assert page.evaluate("getComputedStyle(document.querySelector('.status-more')).borderColor") == 'rgb(239, 68, 68)'
    page.locator('.status-more').click()
    assert len(page.evaluate(SHOWN)) == 8 and page.evaluate(SHOWN)[-1] == 'Less'
    page.locator('.status-more').click()
    assert len(page.evaluate(SHOWN)) == 3
    # a member list decides, if there is one
    page.evaluate("channelMembers = {[activeChannel]: ['codex', 'pi']}; buildMentionToggles()")
    assert sorted(page.evaluate(SHOWN)) == ['+5', 'codex', 'pi'], page.evaluate(SHOWN)
    page.evaluate("channelMembers = {}; buildMentionToggles()")


def check_enter(page, phone):
    page.wait_for_function("ws && ws.readyState === WebSocket.OPEN")
    page.evaluate("() => { clearMentions(); window.out = []; ws.send = m => { out.push(JSON.parse(m).text) } }")
    box = page.locator('#input')
    box.focus()
    page.keyboard.type('one'); page.keyboard.press('Enter'); page.keyboard.type('two')
    if phone:
        assert box.input_value() == 'one\ntwo' and page.evaluate("out") == []
        page.locator('#send').tap()
        assert page.evaluate("out") == ['one\ntwo'] and box.input_value() == ''
        box.focus(); page.keyboard.type('@codex'); page.keyboard.press('Enter'); page.keyboard.type('x')
        assert box.input_value() == '@codex\nx', box.input_value()
        page.keyboard.press('Control+Enter')
        assert page.evaluate("out")[-1] == '@codex\nx'
    else:
        assert page.evaluate("out") == ['one'] and box.input_value() == 'two'
        page.keyboard.press('Shift+Enter'); page.keyboard.type('three'); page.keyboard.press('Enter')
        assert page.evaluate("out") == ['one', 'two\nthree']


def main():
    base, shots = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    with sync_playwright() as p:
        browser = getattr(p, os.environ.get("BROWSER", "chromium")).launch()
        for phone in (True, False):
            name = 'phone' if phone else 'desktop'
            ctx = browser.new_context(**(p.devices[os.environ.get('PHONE', 'Pixel 7')] if phone else {'viewport': {'width': 1280, 'height': 800}}))
            ctx.add_init_script("localStorage.setItem('help_seen', '1')")
            page = ctx.new_page()
            page.set_default_timeout(8000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(base); page.wait_for_function("typeof applyAgentConfig === 'function'")
            page.wait_for_timeout(800)
            check_line(page, shots, name)
            check_enter(page, phone)
            assert not errors, errors
            print(name, 'OK', flush=True)
            ctx.close()
        browser.close()


if __name__ == '__main__':
    main()
