"""The timer panel above the message box, at phone and desktop size.

Run an isolated Agentchattr server, then: python tests/browser/timers.py http://127.0.0.1:PORT [SHOT_DIR]
The timers are put into the page only; pausing and deleting are caught in the page.
"""
import sys

from playwright.sync_api import sync_playwright

from mention_buttons import AGENTS

LONG = ('@claude Check the washing machine and the front door, then write one short line here. ' * 6).strip() + ' THE END'
SETUP = """([long]) => { const t = Date.now() / 1000; window.calls = [];
    toggleSchedule = id => { calls.push('toggle ' + id) }; deleteSchedule = id => { calls.push('delete ' + id) };
    schedulesList = [
        {id: 'far', prompt: 'Look at the business ideas', targets: ['biz-agy'], channel: 'business', interval_seconds: 3600, next_run: t + 60, active: true, created_by: 'biz-agy'},
        {id: 'later', prompt: 'Daily check', targets: ['agy', 'mac-claude'], channel: activeChannel, interval_seconds: 86400, daily_at: '19:55', next_run: t + 7000, active: true},
        {id: 'soon', prompt: long, targets: ['claude'], channel: activeChannel, interval_seconds: 1800, next_run: t + 700, active: true, created_by: 'claude'},
        {id: 'off', prompt: '<b>paused</b> one', targets: ['codex'], channel: activeChannel, interval_seconds: 1800, next_run: t + 5, active: false},
        {id: 'once', prompt: 'Once', targets: ['pi'], channel: 'business', interval_seconds: null, one_shot: true, next_run: t + 90000, active: true}];
    renderSchedulesBar() }"""


def check(page, press, name, shots):
    page.evaluate(AGENTS, {})
    page.evaluate(SETUP, [LONG])
    bar = page.locator('.schedules-bar-summary')
    assert bar.inner_text().split('\n')[0].startswith('5 timers, 1 paused') and 'next: @biz-agy in' in bar.inner_text(), bar.inner_text()
    press(bar)
    ids = "[...document.querySelectorAll('.timer-row')].map(r => r.dataset.id)"
    assert page.evaluate(ids) == ['soon', 'later', 'off', 'far', 'once'], page.evaluate(ids)
    row = page.locator('.timer-row[data-id="soon"]')
    text = row.locator('.timer-text')
    assert text.inner_text().startswith('Check the washing machine'), 'without the agent again'
    assert 'every 30m · next in 12m' in row.inner_text(), row.inner_text()
    small, width = text.bounding_box(), page.viewport_size['width']
    assert small['width'] > width * .6 and 30 < small['height'] < 45, small
    assert page.locator('.timer-row b').count() == 0
    if shots:
        page.screenshot(path=f'{shots}/timers-{name}.png')
    press(row.locator('.timer-about'))
    fits = "() => { const e = document.querySelector('.timer-row[data-id=\"soon\"] .timer-text'); return e.scrollHeight <= e.clientHeight + 1 && e.scrollWidth <= e.clientWidth + 1 }"
    assert page.evaluate(fits) and 'Set by claude' in row.inner_text(), 'the whole text'
    if shots:
        page.screenshot(path=f'{shots}/timers-{name}-open.png')
    # the clock moves on without replacing the rows; a change from the server keeps the row open
    page.evaluate("window.keep = document.querySelector('.timer-row'); schedulesList[2].next_run -= 300; refreshTimerTimes()")
    assert page.evaluate("keep.isConnected") and 'next in 7m' in row.inner_text(), row.inner_text()
    page.evaluate("handleScheduleEvent('update', {...schedulesList[2]})")
    assert page.evaluate(fits)
    press(row.locator('.timer-about'))
    # pause at once, delete only with the second tap
    press(row.locator('.timer-toggle'))
    press(row.locator('.timer-delete'))
    assert page.evaluate("calls") == ['toggle soon'] and row.locator('.timer-delete').inner_text() == 'Delete?'
    press(page.locator('.timer-row[data-id="later"] .timer-delete'))
    assert page.evaluate("calls") == ['toggle soon'], 'another row asks again'
    press(page.locator('.timer-row[data-id="later"] .timer-delete'))
    assert page.evaluate("calls") == ['toggle soon', 'delete later']
    press(row.locator('.timer-delete')); page.wait_for_timeout(4200)
    assert row.locator('.timer-delete').inner_text() == '', 'the question goes away again'
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    assert page.locator('#input').is_visible() and page.locator('#input').bounding_box()['y'] < page.viewport_size['height']
    if name == 'phone':
        assert page.evaluate("[...document.querySelectorAll('.timer-btn')].every(b => b.offsetHeight >= 44 && b.offsetWidth >= 40)")
    press(bar)
    assert not page.locator('#schedules-list').is_visible()
    page.evaluate("schedulesList = []; renderSchedulesBar()")
    assert not page.locator('#schedules-bar').is_visible()


def main():
    base, shots = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    with sync_playwright() as p:
        browser = p.chromium.launch()
        for name in ('phone', 'desktop'):
            phone = name == 'phone'
            ctx = browser.new_context(**(p.devices['Pixel 7'] if phone else {'viewport': {'width': 1280, 'height': 800}}))
            ctx.add_init_script("localStorage.setItem('help_seen', '1')")
            page = ctx.new_page()
            page.set_default_timeout(8000)
            errors = []
            page.on('pageerror', lambda e: errors.append(str(e)))
            page.goto(base); page.wait_for_function("typeof applyAgentConfig === 'function'")
            page.wait_for_timeout(800)
            check(page, (lambda l: l.tap()) if phone else (lambda l: l.click()), name, shots)
            assert not errors, errors
            print(name, 'OK', flush=True)
            ctx.close()
        browser.close()


if __name__ == '__main__':
    main()
