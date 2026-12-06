from pathlib import Path
from playwright.sync_api import sync_playwright

URL = "https://homeschool-planner-demo.joshelwin31.workers.dev"
OUT = Path(__file__).parent / "assets"
OUT.mkdir(exist_ok=True)


def open_page(browser):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, device_scale_factor=2)
    page = ctx.new_page()
    page.goto(URL, wait_until="networkidle")
    page.get_by_role("button", name="Dashboard").first.wait_for()
    # dismiss demo banner
    keep = page.get_by_role("button", name="Keep Exploring")
    if keep.count():
        keep.first.click()
        keep.first.wait_for(state="detached")
    return ctx, page


def shot(page, name):
    page.wait_for_load_state("networkidle")
    page.evaluate("document.fonts.ready")
    page.mouse.move(0, 0)
    page.wait_for_timeout(800)  # let transitions/animations finish
    page.screenshot(path=str(OUT / name))
    print("saved", name)


with sync_playwright() as p:
    browser = p.chromium.launch()

    # 1-3: themes on the dashboard
    ctx, page = open_page(browser)
    shot(page, "screen1_sage.png")
    page.get_by_title("Warm Mocha").click()
    shot(page, "screen2_mocha.png")
    page.get_by_title("Minimal Dark").click()
    shot(page, "screen3_dark.png")
    ctx.close()

    # 4: Kid Mode (fresh context, default theme)
    ctx, page = open_page(browser)
    page.get_by_role("button", name="Kid Mode").first.click()
    page.get_by_role("button", name="Clara Bennett").first.click()
    page.get_by_text("Launch Kid Mode").wait_for(state="detached")
    shot(page, "screen4_kidmode.png")
    ctx.close()

    # 5: Loop Schedule
    ctx, page = open_page(browser)
    page.get_by_role("button", name="Loop Schedule").first.click()
    page.wait_for_timeout(500)
    shot(page, "screen5_loop.png")
    ctx.close()
    browser.close()
