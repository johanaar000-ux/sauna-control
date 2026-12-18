"""The target wheel must follow a remote change across a cached reopen.

Repro: Aaron's phone cached target 171°F. Someone else raised the target while
the phone was closed. On reopen, /api/status has the new target but a
programmatic scroll of the cached value used to leave `userScrolling` stuck
(or, if status won the race, POST the old target back).
"""
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx
import pytest

REPO = Path(__file__).resolve().parents[1]
CHROME = os.environ.get("SAUNA_CHROME", "/usr/bin/google-chrome")


def _port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _wait_health(base, proc, log_path, timeout=15):
    deadline = time.time() + timeout
    last = ""
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"server exited {proc.returncode}: {log_path.read_text()[-2000:]}")
        try:
            r = httpx.get(base + "/health", timeout=0.4)
            if r.status_code == 200 and r.json().get("ok"):
                return
            last = r.text
        except httpx.HTTPError as e:
            last = str(e)
        time.sleep(0.1)
    raise RuntimeError(f"server did not start: {last}\n{log_path.read_text()[-2000:]}")


@pytest.fixture(scope="module")
def server():
    port = _port()
    data = tempfile.mkdtemp(prefix="sauna-wheel-")
    env = os.environ.copy()
    env.pop("SAUNA_NO_AUTOAPP", None)
    env.pop("PYTEST_CURRENT_TEST", None)
    env.pop("HARVIA_USER", None)
    env.pop("HARVIA_PASS", None)
    env.update({
        "SAUNA_MOCK": "1",
        "SAUNA_USERS": json.dumps({"Aaron": "2468", "Dad": "1357"}),
        "SAUNA_PIN": "",
        "SAUNA_GIFT_REVEAL": "2026-12-25T06:00:00-08:00",
        "SAUNA_DATA_DIR": data,
        "SAUNA_SCHED_LOOP": "0",
        "SAUNA_SECRET": "wheel-test",
    })
    log_path = Path(data) / "server.log"
    logf = open(log_path, "w")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
         "--port", str(port), "--log-level", "warning"],
        cwd=str(REPO),
        env=env,
        stdout=logf,
        stderr=subprocess.STDOUT,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        _wait_health(base, proc, log_path)
        yield base
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        logf.close()


def _posts_of(bucket):
    out = []
    for raw in bucket:
        try:
            out.append(json.loads(raw or "{}").get("temp_f"))
        except json.JSONDecodeError:
            out.append(raw)
    return out


def _wheel(page):
    return page.evaluate(
        """() => {
          const w = document.querySelector('#wheel');
          const items = [...w.querySelectorAll('.it')];
          if (!items.length) return null;
          const h = items[0].getBoundingClientRect().height || 36;
          const i = Math.max(0, Math.min(items.length - 1, Math.round(w.scrollTop / h)));
          const sel = w.querySelector('.it.sel');
          return { at: items[i].textContent, sel: sel ? sel.textContent : '', top: w.scrollTop };
        }"""
    )


def _live_target(client):
    r = client.get("/api/status")
    assert r.status_code == 200, r.text
    return r.json()["target_f"]


def _set_target(client, temp_f):
    r = client.post("/api/target", json={"temp_f": temp_f}, headers={"X-Sauna": "1"})
    assert r.status_code == 200, r.text
    assert r.json()["target_f"] == temp_f
    return r.json()["target_f"]


def _refresh(page):
    page.evaluate("() => document.dispatchEvent(new Event('visibilitychange'))")


def _wait_wheel(page, text, timeout=8000):
    try:
        page.wait_for_function(
            """(text) => {
              const u = document.querySelector('#updating');
              const sel = document.querySelector('#wheel .it.sel');
              const main = document.querySelector('#main');
              return main && !main.classList.contains('hidden') && !main.classList.contains('stale')
                && u && u.classList.contains('hidden') && sel && sel.textContent === text;
            }""",
            arg=text,
            timeout=timeout,
        )
    except Exception as e:
        state = {}
        try:
            state = _wheel(page) or {}
            state["main"] = page.eval_on_selector("#main", "el => el.className")
            state["cur"] = page.inner_text("#curTemp")
        except Exception:
            pass
        raise AssertionError(f"wheel did not show {text}: {state}") from e


@pytest.fixture(scope="module")
def browser():
    playwright = pytest.importorskip("playwright.sync_api")
    if not os.path.exists(CHROME):
        pytest.skip(f"Chrome not available at {CHROME}")
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch(
            executable_path=CHROME,
            headless=True,
            args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"],
        )
        try:
            yield browser
        finally:
            browser.close()


def test_cached_reopen_follows_remote_target_and_gestures_still_post(server, browser):
    base = server
    dad = httpx.Client(base_url=base)
    assert dad.post("/api/login", json={"pin": "1357"}).status_code == 200
    aaron_api = httpx.Client(base_url=base)
    assert aaron_api.post("/api/login", json={"pin": "2468"}).status_code == 200

    context = browser.new_context(
        viewport={"width": 390, "height": 844},
        has_touch=True,
        service_workers="block",
        user_agent=(
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1"
        ),
    )
    # Unsigned visitors get the legacy page until the gift is revealed. Aaron's
    # session cookie is what serves the new UI — the page under test.
    context.add_cookies([
        {
            "name": c.name,
            "value": c.value,
            "domain": "127.0.0.1",
            "path": c.path or "/",
            "httpOnly": True,
            "secure": False,
            "sameSite": "Lax",
        }
        for c in aaron_api.cookies.jar
    ])
    page = context.new_page()
    errors = []
    posts = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("request", lambda req: posts.append(req.post_data) if req.method == "POST" and req.url.endswith("/api/target") else None)

    page.goto(base + "/", wait_until="domcontentloaded")
    html = page.content()
    assert "boardSeg" in html
    assert "/static/legacy/app.js" not in html
    _wait_wheel(page, "171°")
    page.wait_for_timeout(900)
    assert _posts_of(posts) == [], "opening onto the live target must not POST"
    cached = page.evaluate("() => JSON.parse(localStorage.getItem('saunaLast') || 'null')")
    assert cached and cached["status"]["target_f"] == 171
    assert cached["me"]["name"].lower() == "aaron"

    # Dad raises the target while Aaron's phone is closed.
    _set_target(dad, 180)
    assert _live_target(aaron_api) == 180

    def plant_cache(target):
        page.evaluate(
            """(target) => {
              const cached = JSON.parse(localStorage.saunaLast);
              cached.status.target_f = target;
              cached.at = Date.now();
              localStorage.saunaLast = JSON.stringify(cached);
            }""",
            target,
        )

    delay = {"ms": 0, "left": 0}

    def route_status(route):
        if delay["left"] > 0 and route.request.url.endswith("/api/status"):
            delay["left"] -= 1
            time.sleep(delay["ms"] / 1000)
        route.continue_()

    page.route("**/api/status", route_status)

    def reopen(slow_ms):
        posts.clear()
        plant_cache(171)
        delay["ms"] = slow_ms
        delay["left"] = 1 if slow_ms else 0
        page.reload(wait_until="domcontentloaded")
        _wait_wheel(page, "180°")
        # Longer than the 140ms settle + 700ms send debounce.
        page.wait_for_timeout(1200)
        got = _wheel(page)
        assert got["sel"] == "180°" and got["at"] == "180°", got
        assert _posts_of(posts) == [], f"reopen posted a target: {_posts_of(posts)}"
        assert _live_target(aaron_api) == 180

    # Status slower than the scroll-end timer: the stale early-return path.
    reopen(500)
    # Status faster than the scroll-end timer: must not POST the cached 171.
    reopen(0)

    # Programmatic scroll while stale, then the flag drops before the 140ms
    # settle. That race used to POST whatever the wheel was showing.
    posts.clear()
    page.evaluate(
        """() => {
          const main = document.getElementById('main');
          const w = document.getElementById('wheel');
          const h = w.querySelector('.it').getBoundingClientRect().height || 36;
          main.classList.add('stale');
          w.scrollTop = Math.max(0, w.scrollTop - h * 4);
          main.classList.remove('stale');
        }"""
    )
    page.wait_for_timeout(1100)
    assert _posts_of(posts) == [], f"stale programmatic scroll posted {_posts_of(posts)}"
    _refresh(page)
    _wait_wheel(page, "180°")
    assert _live_target(aaron_api) == 180

    # A later remote change, while this page is open, moves the wheel and does not POST.
    posts.clear()
    _set_target(dad, 167)
    _refresh(page)
    _wait_wheel(page, "167°")
    page.wait_for_timeout(1200)
    assert _wheel(page)["sel"] == "167°"
    assert _posts_of(posts) == []
    assert _live_target(aaron_api) == 167

    # A programmatic scroll (not a finger) must not stick the wheel or POST.
    posts.clear()
    page.evaluate(
        """() => {
          const w = document.querySelector('#wheel');
          const h = w.querySelector('.it').getBoundingClientRect().height || 36;
          w.scrollTop = w.scrollTop + h * 3;
        }"""
    )
    page.wait_for_timeout(1000)
    assert _posts_of(posts) == [], "programmatic scrollTop must not POST"
    _refresh(page)
    _wait_wheel(page, "167°")
    assert _live_target(aaron_api) == 167

    # Tapping a visible wheel item posts that temperature.
    posts.clear()
    page.locator("#wheel .it", has_text="171°").click()
    page.wait_for_timeout(2200)
    assert _posts_of(posts) == [171], _posts_of(posts)
    assert _wheel(page)["sel"] == "171°"
    assert _live_target(aaron_api) == 171

    # A trackpad/mouse-wheel scroll posts the snapped value.
    posts.clear()
    box = page.locator("#wheel").bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, 220)
    page.wait_for_timeout(2200)
    scrolled = _posts_of(posts)
    assert scrolled, "mouse-wheel scroll did not POST /api/target"
    assert int(scrolled[-1]) != 171
    assert _wheel(page)["sel"] == f"{int(scrolled[-1])}°"
    assert _live_target(aaron_api) == int(scrolled[-1])

    # A touch drag posts too. This is the gesture the phone actually uses.
    posts.clear()
    before = int(scrolled[-1])
    session = context.new_cdp_session(page)
    box = page.locator("#wheel").bounding_box()
    x = box["x"] + box["width"] / 2
    y = box["y"] + box["height"] / 2
    session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y, "id": 1}]})
    for step in range(1, 8):
        session.send("Input.dispatchTouchEvent", {
            "type": "touchMove",
            "touchPoints": [{"x": x, "y": y + step * 18, "id": 1}],
        })
    session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
    page.wait_for_timeout(2200)
    dragged = _posts_of(posts)
    assert dragged, "touch drag did not POST /api/target"
    assert int(dragged[-1]) != before
    assert _wheel(page)["sel"] == f"{int(dragged[-1])}°"
    assert _live_target(aaron_api) == int(dragged[-1])

    # Usual favorite still posts.
    posts.clear()
    fav = page.evaluate(
        """async () => {
          const r = await fetch('/api/favorite', {
            method: 'POST', credentials: 'same-origin',
            headers: {'Content-Type': 'application/json', 'X-Sauna': '1'},
            body: JSON.stringify({temp_f: 176}),
          });
          return r.json();
        }"""
    )
    assert fav["favorite_f"] == 176
    _refresh(page)
    page.wait_for_function("() => document.querySelector('#favUse') && !document.querySelector('#favUse').classList.contains('hidden')")
    assert "176" in page.locator("#favUse").inner_text()
    page.click("#favUse")
    page.wait_for_timeout(2200)
    assert _posts_of(posts) == [176], _posts_of(posts)
    assert _wheel(page)["sel"] == "176°"
    assert _live_target(aaron_api) == 176
    assert errors == []
    context.close()
    dad.close()
    aaron_api.close()
