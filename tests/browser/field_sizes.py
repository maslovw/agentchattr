"""No field may be smaller than 16px on a phone: Safari on the iPhone zooms in there, and stays zoomed.

Run an isolated Agentchattr server, then: python tests/browser/field_sizes.py http://127.0.0.1:PORT [SHOT_DIR]
BROWSER=webkit PHONE="iPhone 14" uses Safari's engine. It can't show the zoom itself, only the size.
"""
import os
import re
import sys
from pathlib import Path

from playwright.sync_api import sync_playwright

STATIC = Path(__file__).resolve().parents[2] / 'static'
FIELD = "input:not([type=checkbox]):not([type=radio]):not([type=range]):not([type=color]):not([type=file]):not([type=hidden]), select, textarea"
SMALL = f"""() => [...document.querySelectorAll('{FIELD}')].filter(e => parseFloat(getComputedStyle(e).fontSize) < 16)
    .map(e => (e.id || e.className || e.tagName) + ' ' + getComputedStyle(e).fontSize)"""


def field_classes():
    """The fields the scripts create later, by tag and class, so that a new small one is noticed too."""
    code = '\n'.join(f.read_text() for f in STATIC.glob('*.js'))
    found = set(re.findall(r'<(input|select|textarea)\b[^>]*?class="([\w-]+)', code))
    for name, tag in re.findall(r"(\w+) = document\.createElement\('(input|select|textarea)'\)", code):
        found |= {(tag, c) for c in re.findall(rf"\b{name}\.className = '([\w-]+)", code)}
    return sorted(found)


def main():
    base, shots = sys.argv[1], (sys.argv[2] if len(sys.argv) > 2 else None)
    made = field_classes()
    assert len(made) >= 10, made
    with sync_playwright() as p:
        browser = getattr(p, os.environ.get('BROWSER', 'chromium')).launch()
        phone = p.devices[os.environ.get('PHONE', 'Pixel 7')]
        for name, extra in (('upright', {}), ('narrow', {'viewport': {'width': 360, 'height': 640}}), ('sideways', {'viewport': {'width': 844, 'height': 390}})):
            ctx = browser.new_context(**{**phone, **extra})
            ctx.add_init_script("localStorage.setItem('help_seen', '1')")
            page = ctx.new_page()
            page.goto(base); page.wait_for_function("typeof applyAgentConfig === 'function'"); page.wait_for_timeout(800)
            page.locator('.send-clock').tap()
            page.wait_for_selector('#schedule-popover:not(.hidden)')
            for repeat in (False, True):
                if repeat:
                    page.locator('#schedule-popover').get_by_text('Recurring').first.tap(); page.wait_for_timeout(200)
                box = page.locator('#schedule-popover')
                assert box.evaluate("e => e.scrollWidth <= e.clientWidth + 1"), 'the timer window is too narrow for its fields'
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), 'the page scrolls sideways'
                assert box.bounding_box()['y'] >= 0, 'the timer window is cut off at the top'
                if shots:
                    page.screenshot(path=f'{shots}/new-timer-{name}{"-recurring" if repeat else ""}.png')
            page.evaluate("made => made.forEach(([tag, c]) => { const e = document.createElement(tag); e.className = c; document.body.append(e) })", made)
            assert page.evaluate(SMALL) == [], page.evaluate(SMALL)
            print(name, 'OK', flush=True)
            ctx.close()
        browser.close()


if __name__ == '__main__':
    main()
