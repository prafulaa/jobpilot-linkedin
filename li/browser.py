"""Persistent logged-in browser session via Playwright, with auto-login.

Two profile modes:
- Real Chrome (recommended): ONE shared Chrome window on a fixed debug
  port. It launches once (minimized), stays open and logged in for
  everything -- login check, search, apply, and parallel workers (each
  gets a tab in the same window) -- and keeps its session cookies on
  disk, so runs don't re-login unless the session really expires. The
  profile is a one-time copy of the user's real Chrome profile, so
  LinkedIn sees an aged, trusted browser.
- Bot profile: a separate persistent profile under data/browser_profile
  (starts with zero trust; LinkedIn may challenge it); opens/closes per
  action like before.

The browser always runs headed (headless raises detection risk). Captcha /
2FA challenges are waited out for the human in the open window -- never
bypassed."""
import random
import re
import subprocess
import time
from pathlib import Path

import yaml
from core.browser_utils import (
    cdp_endpoint_up, find_chrome_executable, is_chrome_running,
)
from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
PROFILE_DIR = ROOT / "data" / "browser_profile"
CHROME_USER_DATA = Path.home() / "AppData" / "Local" / "Google" / "Chrome" \
    / "User Data"

# Fixed debug port for the shared bot Chrome -- every process (dashboard
# runner, CLI, workers) must agree on it. The old hash()-based port picked
# a different port per Python process (PYTHONHASHSEED is randomized), so
# processes collided on the same profile.
DEBUG_PORT = 9333
CDP_URL = f"http://127.0.0.1:{DEBUG_PORT}"
# Every subprocess we spawn (tasklist, taskkill, python workers) runs with
# this flag: without it each call flashes a CMD window, and the dashboard
# polls chrome_running() every few seconds.
NO_WINDOW = subprocess.CREATE_NO_WINDOW

LOGIN_URL = "https://www.linkedin.com/login"
FEED_URL = "https://www.linkedin.com/feed/"
# Signed-in detection on the redesigned (obfuscated-class) LinkedIn:
# the feed page title carries a "(N) Feed | LinkedIn" pattern and the nav
# has a Messaging link; guest pages have neither. Legacy markers kept as
# extra fallbacks.
LOGGED_IN_MARKERS = [".global-nav__me-photo", ".global-nav__me",
                     "#profile-nav-item", "[data-test-global-nav-link]",
                     ".feed-identity-module"]
# LinkedIn replaced id="username"/name="session_key" with randomized
# CSS-module ids; type-based selectors are the stable contract (verified
# against the live page Oct 2026). Legacy selectors kept as fallbacks.
USER_SELECTORS = ["input[type='email']", "input#username",
                  "input[name='session_key']"]
PASS_SELECTORS = ["input[type='password']", "input#password",
                  "input[name='session_password']"]
SUBMIT_SELECTORS = ["button[type='submit']", "button.btn__primary--large"]


def _find_visible_by_name(page, name: str):
    """Visible button whose accessible name matches exactly. LinkedIn's
    current login renders 'Sign in' as type=button with obfuscated classes
    and hidden duplicates -- the name is the only stable contract."""
    try:
        cand = page.get_by_role("button", name=name, exact=True)
        for i in range(min(cand.count(), 8)):
            el = cand.nth(i)
            if el.is_visible():
                return el
    except Exception:
        pass
    return None
ERR_SELECTORS = ["#error-for-password", "#error-for-username",
                 ".form__label--error"]
CHALLENGE_HINTS = ("challenge", "checkpoint", "captcha", "verify")


def browser_cfg() -> dict:
    try:
        with open(ROOT / "config.yaml", encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("browser") or {}
    except Exception:
        return {}


def chrome_running() -> bool:
    return is_chrome_running()


IMPORT_DIR = ROOT / "data" / "chrome_profile"
# Files that carry session + trust signals (skip caches; keep it lean).
IMPORT_FILES = [
    "Local State",
    "Default/Preferences",
    "Default/Network/Cookies",
    "Default/History",
    "Default/Login Data",
    "Default/Web Data",
    "Default/Sessions",
]


def import_chrome_profile(src: Path = None, dst: Path = IMPORT_DIR) -> int:
    """Copy session/trust files from the real Chrome profile into the bot's
    own profile directory. Chrome must be closed (file locks). Returns the
    number of files copied."""
    import shutil
    src = src or CHROME_USER_DATA
    if chrome_running():
        raise SystemExit(
            "PROFILE IMPORT NEEDS CHROME CLOSED: close all Chrome windows, "
            "then retry (one-time step; runs afterwards don't need it).")
    copied = 0
    for rel in IMPORT_FILES:
        s = src / rel
        if not s.exists():
            continue
        d = dst / rel
        d.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copy2(s, d)
            copied += 1
        except OSError:
            pass  # locked or unreadable -- skip, rest still imports
    return copied


def _endpoint_up(timeout: float = 1.0) -> bool:
    """Is the shared Chrome's debug endpoint answering?"""
    return cdp_endpoint_up(DEBUG_PORT, CDP_URL, timeout=timeout)


def bot_browser_alive() -> bool:
    """Cheap liveness check for the shared bot Chrome: a port probe, no
    tasklist, so polling it from the dashboard never flashes a console."""
    return _endpoint_up(0.5)


def _launch_chrome_and_wait():
    """Start the shared Chrome (imported copy of the real profile) on the
    fixed debug port, unless it is already up. Safe to call from any
    process: Chrome's per-profile single-instance rule covers races (the
    second launch forwards to the first and exits; same port)."""
    if _endpoint_up(1.0):
        return
    if not (IMPORT_DIR / "Default").exists():
        cfg = browser_cfg()
        data_dir = (Path(cfg["profile_dir"]) if cfg.get("profile_dir")
                    else CHROME_USER_DATA)
        if not data_dir.exists():
            raise SystemExit(
                f"Real-Chrome mode: profile not found at {data_dir}. Fix "
                "browser.profile_dir in config.yaml or turn the mode off.")
        print(f"Importing Chrome profile from {data_dir} (one-time)...")
        n = import_chrome_profile(data_dir)
        print(f"Imported {n} profile files -> {IMPORT_DIR}")
    chrome_exe = find_chrome_executable()
    proc = subprocess.Popen([
        chrome_exe,
        f"--remote-debugging-port={DEBUG_PORT}",
        f"--user-data-dir={IMPORT_DIR}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-session-crashed-bubble",
        "--disable-background-networking",
        "--start-minimized",   # stays open but out of the way
        "--window-size=1366,850",
        "about:blank",
    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
       creationflags=NO_WINDOW)
    (ROOT / "data").mkdir(exist_ok=True)
    (ROOT / "data" / "browser.pid").write_text(str(proc.pid))
    for _ in range(30):
        if _endpoint_up(2.0):
            return
        if proc.poll() is not None:
            # Chrome forwarding to an already-running instance on this
            # profile exits at once; that instance owns the same port, so
            # re-check before failing.
            time.sleep(2)
            if _endpoint_up(2.0):
                return
            raise SystemExit("Chrome exited immediately on launch -- it "
                             "may be mid-update; open Chrome once manually, "
                             "close it, and retry.")
        time.sleep(1)
    proc.terminate()
    raise SystemExit("Could not attach to Chrome (debug port "
                     f"127.0.0.1:{DEBUG_PORT} never came up).")


def _default_context(browser_obj):
    ctx = browser_obj.contexts[0] if browser_obj.contexts \
        else browser_obj.new_context()
    return ctx


def _pick_main_tab(context):
    """The shared window's main tab: the first open one, else a new one.
    Worker tabs are created after it, so the first tab is naturally the
    bot's own -- one person, one main tab."""
    live = [p for p in context.pages if not p.is_closed()]
    if live:
        return live[0]
    return context.new_page()


def open_session():
    """Attach to the ONE shared Chrome window (real-Chrome mode; launched
    on first use, then kept open) or launch the bot-profile browser.
    Returns (playwright, context, page); page is the shared main tab."""
    if browser_cfg().get("use_real_chrome"):
        _launch_chrome_and_wait()
        pw = sync_playwright().start()
        browser_obj = pw.chromium.connect_over_cdp(CDP_URL)
        context = _default_context(browser_obj)
        page = _pick_main_tab(context)
        page.set_default_timeout(20000)
        return pw, context, page
    pw = sync_playwright().start()
    context = pw.chromium.launch_persistent_context(
        user_data_dir=str(PROFILE_DIR),
        headless=False,  # never headless: keeps traffic looking human
        viewport={"width": 1440, "height": 900},
        locale="en-US",
        args=["--disable-blink-features=AutomationControlled"],
    )
    page = context.pages[0] if context.pages else context.new_page()
    page.set_default_timeout(20000)
    return pw, context, page


def new_tab():
    """A fresh tab in the shared Chrome window (parallel apply workers).
    Shares the main tab's logged-in session -- no extra logins, no extra
    windows."""
    _launch_chrome_and_wait()
    pw = sync_playwright().start()
    browser_obj = pw.chromium.connect_over_cdp(CDP_URL)
    context = _default_context(browser_obj)
    page = context.new_page()
    page.set_default_timeout(20000)
    return pw, context, page


def close_session(pw, context):
    """Detach from the browser WITHOUT closing it: the shared Chrome stays
    open, logged in, and ready for the next action. (The legacy bot-profile
    mode still shuts down per call; its cookies persist on disk anyway.)
    Callers that own an extra tab (workers) close it themselves first."""
    if not browser_cfg().get("use_real_chrome"):
        try:
            context.close()
        except Exception:
            pass
        try:
            pw.stop()
        except Exception:
            pass
        return
    try:
        pw.stop()   # drops this CDP connection; the window lives on
    except Exception:
        pass


def shutdown_browser():
    """Actually close the shared Chrome -- graceful first so the session
    cookies are saved, forced if it ignores us. It relaunches by itself
    the next time something needs it."""
    if not _endpoint_up(0.5):
        return
    pid = None
    try:
        pid = int((ROOT / "data" / "browser.pid").read_text().strip())
    except (OSError, ValueError):
        pid = None
    if pid:
        # no /F first: posts WM_CLOSE -> Chrome quits gracefully
        subprocess.run(["taskkill", "/PID", str(pid)],
                       capture_output=True, creationflags=NO_WINDOW)
        for _ in range(10):
            if not _endpoint_up(0.5):
                return
            time.sleep(0.5)
        subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                       capture_output=True, creationflags=NO_WINDOW)


def is_logged_in(page, url: str = FEED_URL) -> bool:
    """Positively verify a signed-in session.

    The old check (URL lacks 'login'/'authwall') false-positived on
    LinkedIn's logged-out landing page, which blocked auto-login from ever
    running. Now we require a positive signed-in signal: the feed title
    ('(N) Feed | LinkedIn') or a signed-in nav item like Messaging."""
    page.goto(url, wait_until="domcontentloaded", timeout=60000)
    marker_sel = ", ".join(LOGGED_IN_MARKERS)
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            title = (page.title() or "").strip()
            if re.match(r"^\(\d+\s*\)?\s*Feed\s*\|\s*LinkedIn", title, re.I) \
                    or title.lower().startswith("feed | linkedin") \
                    or title.lower().startswith("feed"):
                return True
            if page.get_by_role("link", name="Messaging").count():
                return True
            if page.locator(marker_sel).count():
                return True
        except Exception:
            pass
        u = page.url.lower()
        if any(h in u for h in ("authwall", "/login", "/signin",
                                "checkpoint", "challenge")):
            return False
        # Guest marketing home shows these nav links; the signed-in feed
        # never does.
        try:
            if page.get_by_role("link", name="Sign in", exact=True).count():
                return False
            if page.get_by_role("link", name="Join now", exact=True).count():
                return False
        except Exception:
            pass
        page.wait_for_timeout(800)
    return False


def human_click(page, locator, settle: float = 1.0):
    """Click like a person: scroll into view, move the pointer along a
    jittered path to the element, pause, then click. reCAPTCHA scores
    pointer behavior; synthetic zero-movement clicks look machine-made."""
    import math
    locator.scroll_into_view_if_needed(timeout=5000)
    page.wait_for_timeout(int(settle * 1000))
    box = locator.bounding_box()
    if box is None:
        locator.click(timeout=5000)
        return
    tx = box["x"] + box["width"] / 2 + random.uniform(-3, 3)
    ty = box["y"] + box["height"] / 2 + random.uniform(-2, 2)
    cur = page.evaluate("() => ({x: innerWidth/2, y: innerHeight/2})")
    steps = random.randint(18, 30)
    for i in range(1, steps + 1):
        t = i / steps
        # ease-in-out along the line, with perpendicular jitter
        e = t * t * (3 - 2 * t)
        x = cur["x"] + (tx - cur["x"]) * e + random.uniform(-6, 6) * math.sin(t * math.pi)
        y = cur["y"] + (ty - cur["y"]) * e + random.uniform(-5, 5) * math.sin(t * math.pi)
        page.mouse.move(x, y)
        page.wait_for_timeout(random.uniform(8, 22))
    page.wait_for_timeout(random.uniform(120, 380))
    page.mouse.click(tx, ty)


def url_looks_logged_in(page) -> bool:
    """Non-destructive check based on the current URL only. Safe to poll while
    a human is typing into a login or challenge page (no navigation)."""
    u = page.url.lower()
    if "login" in u or "authwall" in u:
        return False
    return any(k in u for k in ("feed", "mynetwork", "/jobs", "messaging"))


def _first_visible(page, selectors):
    """First element across the selector chain that actually renders.
    LinkedIn ships hidden duplicates of the login form (responsive A/B
    variants), so checking only .first misfires on the invisible copy."""
    for sel in selectors:
        loc = page.locator(sel)
        for i in range(min(loc.count(), 6)):
            el = loc.nth(i)
            try:
                if el.is_visible():
                    return el
            except Exception:
                continue
    return None


def auto_login(page, email: str, password: str) -> str:
    """Fill LinkedIn's login form with saved credentials.

    Returns one of: ok | wrong_credentials: <reason> | challenge | failed: <reason> | timeout.
    'challenge' means LinkedIn wants a captcha or 2FA -- a human must finish
    it in the open window."""
    page.goto(LOGIN_URL, wait_until="domcontentloaded", timeout=60000)
    # The login page is a slow SPA: wait for the form instead of a fixed
    # sleep, so a late render is not misread as "form not found".
    form_sel = ", ".join(USER_SELECTORS)
    try:
        page.wait_for_selector(form_sel, timeout=20000, state="attached")
    except Exception:
        if url_looks_logged_in(page):
            return "ok"
        # Diagnose what we actually got, so failures are debuggable.
        snippet, shot = "", ""
        try:
            body = (page.content() or "").lower()
            if any(k in body[:4000] for k in ("just a moment", "cf-challenge",
                                              "verify you are human",
                                              "attention required")):
                return "challenge"
            text = page.locator("body").inner_text(timeout=3000) or ""
            snippet = " ".join(text.split())[:180]
            shot = str(ROOT / "data" / "qa" / "autologin_fail.png")
            (ROOT / "data" / "qa").mkdir(parents=True, exist_ok=True)
            page.screenshot(path=shot, full_page=False)
        except Exception:
            pass
        if any(h in page.url.lower() for h in CHALLENGE_HINTS):
            return "challenge"
        return (f"failed: login form not found; url={page.url}; "
                f"page: {snippet or '(unreadable)'}; shot: {shot}")
    page.wait_for_timeout(random.uniform(1000, 1800))

    user = _first_visible(page, USER_SELECTORS)
    pw_field = _first_visible(page, PASS_SELECTORS)
    submit = _find_visible_by_name(page, "Sign in")
    if submit is None:
        submit = _first_visible(page, SUBMIT_SELECTORS)  # legacy layouts
    if user is None or pw_field is None:
        return "failed: login form inputs not visible (LinkedIn page changed?)"
    if submit is None:
        return "failed: login submit button not visible (LinkedIn page changed?)"
    try:
        user.fill(email, timeout=10000)
        page.wait_for_timeout(random.uniform(600, 1400))
        pw_field.fill(password, timeout=10000)
        page.wait_for_timeout(random.uniform(400, 900))
        submit.click(timeout=10000)
    except Exception as e:
        return f"failed: {str(e)[:100]}"

    for _ in range(30):  # up to ~60s for the outcome
        page.wait_for_timeout(2000)
        if url_looks_logged_in(page):
            return "ok"
        for sel in ERR_SELECTORS:
            err = page.locator(sel)
            if err.count():
                txt = (err.first.inner_text(timeout=1500) or "").strip()
                if txt:
                    return f"wrong_credentials: {txt[:80]}"
        if any(h in page.url.lower() for h in CHALLENGE_HINTS):
            return "challenge"
    return "timeout"


def ensure_logged_in(page, log=print, challenge_wait: int = 180) -> bool:
    """True if a logged-in session exists when this returns.

    Checks the session; if expired, tries auto-login with saved credentials.
    Human challenges (captcha / 2FA) are waited out for challenge_wait
    seconds -- the browser stays open for the user to complete them."""
    from . import secrets as secrets_mod

    if is_logged_in(page):
        return True

    creds = secrets_mod.load_secrets()
    if not creds:
        log("Not logged in, and no saved credentials for auto-login "
            "(Settings -> Auto-login).")
        return False

    log("Session expired -- auto-login with saved credentials...")
    result = auto_login(page, creds["email"], creds["password"])
    log(f"auto-login result: {result}")
    if result == "ok":
        # Post-login interstitials can delay the real nav; confirm patiently.
        deadline = time.time() + 60
        while time.time() < deadline:
            if is_logged_in(page):
                log("Auto-login succeeded.")
                return True
            page.wait_for_timeout(5000)
        log("Auto-login submitted, but the signed-in session could not be "
            "confirmed (post-login interstitial or changed nav).")
        return False

    if result == "challenge":
        log("LinkedIn wants human verification (captcha or 2FA code).")
        log("Complete it in the open browser window -- waiting "
            f"{challenge_wait}s...")
        deadline = time.time() + challenge_wait
        while time.time() < deadline:
            page.wait_for_timeout(5000)
            if url_looks_logged_in(page) and is_logged_in(page):
                log("Verified -- logged in.")
                return True
        log("Timed out waiting for verification.")
        return False

    log(f"Auto-login failed ({result}). Check credentials in Settings or "
        "log in manually.")
    return False
