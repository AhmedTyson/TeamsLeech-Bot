"""Remote self-login for SharePoint session cookies.

Runs a headed Chromium on the runner's virtual display (Xvfb), shares it to
the owner's phone through noVNC + a free tunnel (Cloudflare quick tunnel,
with a localtunnel rotation fallback when trycloudflare DNS never
publishes), and waits while
the owner logs into Microsoft himself. Credentials never touch the bot: the
remote page is the real login.microsoftonline.com, and the only thing this
module ever reads back is the resulting session cookies. When real
SharePoint session cookies (FedAuth/rtFa on sharepoint.com) appear, they
are written to the SP_COOKIES_JSON GitHub secret and the whole session
(tunnel, VNC, browser, profile) is torn down and wiped.
"""

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Awaitable, Callable
from urllib.parse import urlparse

import httpx

from teamsleech.core.config import settings
from teamsleech.services.github_actions import dispatch_workflow
from teamsleech.services.github_secrets import rotate_github_secret

log = logging.getLogger("browser_login")

SITE_URL = (
    "https://commercehelwanedu.sharepoint.com"
    "/_layouts/15/sharepoint.aspx/discover"
)
COOKIE_SECRET = "SP_COOKIES_JSON"
BOT_RUNNER_WORKFLOW = "bot-runner.yml"

# Success markers: ONLY real SharePoint session cookies on a sharepoint.com
# domain. Login-flow cookies (RpsContextCookie, ESTSAUTH*, ...) are set by
# the login PAGE before any password is typed — counting them produced a
# false "session saved" that tore the tunnel down before the owner could
# even open it.
SESSION_MARKERS = ("FedAuth", "rtFa")
SESSION_DOMAIN = "sharepoint.com"
# Domains worth exporting even if tiny — login flow scatters state here.
KEEP_SUBSTRINGS = (
    "sharepoint.com",
    "microsoftonline.com",
    "msauth.net",
    "msauthimages.net",
    "office.com",
    "live.com",
    "microsoft.com",
)

TUNNEL_URL_RE = re.compile(r"https://[a-z0-9.-]+\.trycloudflare\.com")
TUNNEL_ATTEMPTS = 3
# localtunnel fallback: pre-provisioned wildcard DNS (loca.lt), so its URL
# resolves instantly — unlike trycloudflare DNS, which sometimes never
# publishes (observed throughout 2026-12-23).
LOCALTUNNEL_URL_RE = re.compile(r"https://[a-z0-9-]+\.loca\.lt")
LOCALTUNNEL_WAIT_SECONDS = 45
# Marker proving the public URL serves OUR noVNC page, not a foreign site
# (a tunnel service's admin/plan page can also answer 200).
NOVNC_MARKER = "noVNC"

XVFB_DISPLAY = ":99"
XVFB_SCREEN = "1280x800x24"
VNC_PORT = 5900
NOVNC_PORT = 6080
NOVNC_WEB = "/usr/share/novnc"
POLL_SECONDS = 5
TUNNEL_WAIT_SECONDS = 45
LOCAL_HEALTH_SECONDS = 30
# trycloudflare DNS provisioning is slow and flaky (observed A-record
# publication at 31-190s, and tunnels whose record never publishes; the
# old single 90s gate failed every run on 2026-12-23). Per-attempt gate
# window, with rotation to a fresh tunnel on expiry (see run_browser_login).
PUBLIC_HEALTH_SECONDS = 180
TUNNEL_ROTATIONS = 3
DEFAULT_TIMEOUT_MINUTES = 12

# DNS-over-HTTPS endpoints used to check tunnel DNS bypassing the runner's
# own resolver (which negative-caches NXDOMAIN while the record propagates).
DOH_ENDPOINTS: tuple[tuple[str, dict[str, str]], ...] = (
    ("https://1.1.1.1/dns-query", {"accept": "application/dns-json"}),
    ("https://8.8.8.8/resolve", {}),
)
# cloudflared stdout drain tasks, keyed by id(proc).
_TUNNEL_DRAINS: dict[int, asyncio.Task] = {}

Notify = Callable[[str], Awaitable[None]]


def generate_password() -> str:
    """Short random VNC password (VNC truncates at 8 chars)."""
    return secrets.token_urlsafe(6)


def parse_tunnel_url(
    text: str, url_re: re.Pattern[str] = TUNNEL_URL_RE
) -> str | None:
    """Extract the public tunnel URL from tunnel log output.

    The provisioning API host (api.trycloudflare.com) appears in error
    lines and must never be mistaken for our tunnel's URL."""
    for match in url_re.finditer(text):
        if match.group(0) != "https://api.trycloudflare.com":
            return match.group(0)
    return None


def filter_session_cookies(
    all_cookies: list[dict],
) -> tuple[list[dict], list[str]]:
    """Keep auth-relevant domains; return (kept, session markers found).

    A marker only counts when it lives on the SharePoint domain — the same
    cookie name anywhere else does not prove a SharePoint session.
    """
    kept = [
        c
        for c in all_cookies
        if any(s in (c.get("domain") or "") for s in KEEP_SUBSTRINGS)
    ]
    found = [
        m
        for m in SESSION_MARKERS
        if any(
            c.get("name") == m and SESSION_DOMAIN in (c.get("domain") or "")
            for c in kept
        )
    ]
    return kept, found


def export_cookie_list(kept: list[dict]) -> list[dict]:
    """Shape cookies for SP_COOKIES_JSON (same as scripts/grab_cookies.py)."""
    return [
        {
            "name": c.get("name", ""),
            "value": c.get("value", ""),
            "domain": c.get("domain", ""),
            "path": c.get("path", "/"),
        }
        for c in kept
        if c.get("name")
    ]


async def notify_owner(text: str) -> None:
    """DM the owner via the Bot API (no pyrogram client in this run)."""
    url = f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage"
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            url,
            json={
                "chat_id": settings.telegram_chat_id,
                "text": text,
                "parse_mode": "Markdown",
            },
            timeout=15.0,
        )
        resp.raise_for_status()


async def _spawn(
    *args: str, pipe_output: bool = False
) -> asyncio.subprocess.Process:
    """Spawn a helper. Output is inherited (lands in the run log) except
    for the tunnel, whose output we parse for the public URL."""
    if pipe_output:
        return await asyncio.create_subprocess_exec(
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
    return await asyncio.create_subprocess_exec(*args)


async def _http_get_detail(
    url: str,
    timeout: float = 8.0,
    headers: dict[str, str] | None = None,
    extensions: dict | None = None,
) -> tuple[int | None, str, str]:
    """GET a URL; return (status, first bytes, error) — error non-empty iff
    the request never got a response (e.g. DNS NXDOMAIN)."""
    try:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            resp = await client.get(
                url, timeout=timeout, headers=headers, extensions=extensions
            )
            return resp.status_code, resp.text[:4096], ""
    except Exception as exc:
        return None, "", f"{type(exc).__name__}: {exc}"


async def _http_get(url: str, timeout: float = 8.0) -> tuple[int | None, str]:
    """GET a URL; return (HTTP status, first bytes of body) or (None, "")."""
    status, body, _err = await _http_get_detail(url, timeout)
    return status, body


async def resolve_host_via_doh(host: str) -> list[str]:
    """Resolve A records via public DNS-over-HTTPS; [] while unpublished."""
    for endpoint, headers in DOH_ENDPOINTS:
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                resp = await client.get(
                    endpoint,
                    params={"name": host, "type": "A"},
                    headers=headers,
                )
                resp.raise_for_status()
                answers = resp.json().get("Answer") or []
                ips = [
                    str(a["data"])
                    for a in answers
                    if a.get("type") == 1 and a.get("data")
                ]
                if ips:
                    return ips
        except Exception as exc:
            log.debug("DoH lookup %s via %s failed: %s", host, endpoint, exc)
    return []


async def _http_get_via_ip(
    host: str, ip: str
) -> tuple[int | None, str, str]:
    """GET the viewer's page by IP, presenting host as Host header and
    SNI — reaches the tunnel edge without needing local DNS to resolve."""
    return await _http_get_detail(
        f"https://{ip}/vnc.html",
        headers={"Host": host},
        extensions={"sni_hostname": host},
    )


async def _http_status(url: str, timeout: float = 8.0) -> int | None:
    """GET a URL and return its HTTP status, or None on network error."""
    status, _ = await _http_get(url, timeout)
    return status


async def wait_for_local_origin(
    port: int = NOVNC_PORT,
    timeout: int = LOCAL_HEALTH_SECONDS,
    poll_seconds: float = 1.0,
) -> bool:
    """Wait until noVNC's web page answers on localhost."""
    url = f"http://localhost:{port}/vnc.html"
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = await _http_status(url)
        log.info("Local noVNC health: %s -> %s", url, status)
        if status == 200:
            return True
        await asyncio.sleep(poll_seconds)
    return False


async def wait_for_public_tunnel(
    tunnel_url: str,
    timeout: int = PUBLIC_HEALTH_SECONDS,
    poll_seconds: float = 3.0,
) -> bool:
    """Wait until the public tunnel serves OUR noVNC page end-to-end.

    cloudflared prints the URL before the tunnel is registered at the edge
    (early clicks see Cloudflare 1033), and a dead origin gives a 502. A
    bare 200 is not enough: a wrong URL can land on a foreign page that
    also answers 200 (a tunnel provider's admin/plan page), so the page
    must carry the noVNC marker. The link only goes out after this passes.
    """
    url = tunnel_url.rstrip("/") + "/vnc.html"
    host = urlparse(tunnel_url).hostname or ""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status, body, err = await _http_get_detail(url)
        ours = status == 200 and NOVNC_MARKER in body
        if ours:
            log.info("Public tunnel health: %s -> 200 (our viewer)", url)
            return True
        # Local DNS may still NXDOMAIN (negative cache) after Cloudflare
        # publishes the record — probe by DoH-resolved IP + SNI instead.
        ips = await resolve_host_via_doh(host) if host else []
        note = "DNS not yet published" if not ips else f"DNS via DoH: {ips}"
        for ip in ips:
            ip_status, ip_body, ip_err = await _http_get_via_ip(host, ip)
            if ip_status == 200 and NOVNC_MARKER in ip_body:
                log.info(
                    "Public tunnel health via DoH IP %s -> 200 (our viewer)", ip
                )
                return True
            note += f"; via {ip} -> {ip_status} {ip_err}".rstrip()
        log.info(
            "Public tunnel health: %s -> %s%s%s [%s]",
            url,
            status,
            f" ({err})" if err else "",
            " (FOREIGN page, not our viewer)" if status == 200 else "",
            note,
        )
        await asyncio.sleep(poll_seconds)
    return False


async def _wait_tunnel_url(
    proc: asyncio.subprocess.Process,
    url_re: re.Pattern[str] = TUNNEL_URL_RE,
    timeout: int = TUNNEL_WAIT_SECONDS,
) -> str | None:
    """Read tunnel output until the public tunnel URL appears."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if proc.stdout is None:
            return None
        try:
            line = await asyncio.wait_for(proc.stdout.readline(), timeout=5)
        except TimeoutError:
            continue
        if not line:
            return None
        url = parse_tunnel_url(line.decode(errors="replace"), url_re)
        if url:
            return url
    return None


async def _drain_tunnel_output(
    proc: asyncio.subprocess.Process,
    state: dict[str, str],
    found: asyncio.Event,
    url_re: re.Pattern[str] = TUNNEL_URL_RE,
    label: str = "cloudflared",
) -> None:
    """Drain tunnel stdout forever: log every line (Registered/ERR lines
    are the only diagnostics when DNS never publishes) and capture the
    public URL. Without this the pipe fills and blocks the tunnel."""
    try:
        if proc.stdout is None:
            return
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode(errors="replace").rstrip()
            if text:
                log.info("%s: %s", label, text)
            if "url" not in state:
                url = parse_tunnel_url(text, url_re)
                if url:
                    state["url"] = url
                    found.set()
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        log.debug("%s drain ended: %s", label, exc)
    finally:
        _TUNNEL_DRAINS.pop(id(proc), None)
        # Wake the waiter on EOF too, so a dead cloudflared (e.g. 429
        # provisioning failure) fails fast instead of burning the timeout.
        found.set()


async def _cancel_tunnel_drains(
    procs: list[tuple[str, asyncio.subprocess.Process]],
) -> None:
    """Cancel any still-running tunnel drain tasks for these processes."""
    tasks = []
    for _name, proc in procs:
        task = _TUNNEL_DRAINS.pop(id(proc), None)
        if task is not None and not task.done():
            task.cancel()
            tasks.append(task)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


async def _start_cloudflared_tunnel(
    timeout: int = TUNNEL_WAIT_SECONDS,
) -> tuple[str, asyncio.subprocess.Process, str | None]:
    """Start a cloudflared quick tunnel (free, no account). Returns
    (name, proc, public_url or None). Output keeps draining (and
    logging) for the whole session; see _drain_tunnel_output."""
    cf: asyncio.subprocess.Process | None = None
    for attempt in range(1, TUNNEL_ATTEMPTS + 1):
        cf = await _spawn(
            "cloudflared",
            "tunnel",
            "--url",
            f"http://localhost:{NOVNC_PORT}",
            "--no-autoupdate",
            pipe_output=True,
        )
        state: dict[str, str] = {}
        found = asyncio.Event()
        _TUNNEL_DRAINS[id(cf)] = asyncio.create_task(
            _drain_tunnel_output(cf, state, found)
        )
        try:
            await asyncio.wait_for(found.wait(), timeout=timeout)
        except TimeoutError:
            pass
        url = state.get("url")
        if url:
            return "cloudflared", cf, url
        log.warning(
            "cloudflared attempt %d/%d produced no tunnel URL",
            attempt,
            TUNNEL_ATTEMPTS,
        )
        try:
            cf.terminate()
        except ProcessLookupError:
            pass
        await _cancel_tunnel_drains([("cloudflared", cf)])
        if attempt < TUNNEL_ATTEMPTS:
            await asyncio.sleep(5 * attempt)
    assert cf is not None  # loop always spawns at least once
    return "cloudflared", cf, None


async def _start_localtunnel(
    timeout: int = LOCALTUNNEL_WAIT_SECONDS,
) -> tuple[str, asyncio.subprocess.Process, str | None]:
    """Start a localtunnel (free, no account; binary installed by the
    workflow). Its URL resolves instantly via loca.lt wildcard DNS."""
    proc = await _spawn(
        "localtunnel", "--port", str(NOVNC_PORT), pipe_output=True
    )
    state: dict[str, str] = {}
    found = asyncio.Event()
    _TUNNEL_DRAINS[id(proc)] = asyncio.create_task(
        _drain_tunnel_output(
            proc, state, found, url_re=LOCALTUNNEL_URL_RE, label="localtunnel"
        )
    )
    try:
        await asyncio.wait_for(found.wait(), timeout=timeout)
    except TimeoutError:
        pass
    url = state.get("url")
    if not url:
        try:
            proc.terminate()
        except ProcessLookupError:
            pass
        await _cancel_tunnel_drains([("localtunnel", proc)])
    return "localtunnel", proc, url


async def _start_tunnel(
    timeout: int = TUNNEL_WAIT_SECONDS,
    prefer_localtunnel: bool = False,
) -> tuple[str, asyncio.subprocess.Process, str | None]:
    """Start the public tunnel. Default: cloudflared. When
    prefer_localtunnel is set (first rotation, after a cloudflared DNS
    failure), try localtunnel first and fall back to cloudflared."""
    if prefer_localtunnel:
        try:
            name, proc, url = await _start_localtunnel()
            if url:
                return name, proc, url
            log.warning("localtunnel gave no URL; falling back to cloudflared.")
        except Exception as exc:
            log.warning(
                "localtunnel failed to start (%s); falling back to cloudflared.",
                exc,
            )
    return await _start_cloudflared_tunnel(timeout=timeout)


def _dead_helpers(procs: list[tuple[str, asyncio.subprocess.Process]]) -> list[str]:
    """Names of helper processes that already exited."""
    return [name for name, p in procs if p.returncode is not None]


async def wait_for_session_cookies(
    context,
    timeout_seconds: float,
    poll_seconds: float = POLL_SECONDS,
) -> tuple[list[dict], list[str]]:
    """Poll the browser until SharePoint session cookies appear."""
    loop = asyncio.get_event_loop()
    deadline = loop.time() + timeout_seconds
    last_count = -1
    while loop.time() < deadline:
        try:
            cookies = await context.cookies()
        except Exception as exc:
            log.warning("Cookie poll failed: %s", exc)
            cookies = []
        kept, found = filter_session_cookies(cookies)
        if len(cookies) != last_count:
            log.info(
                "Cookies: %d total, %d auth-relevant, markers=%s",
                len(cookies),
                len(kept),
                found,
            )
            last_count = len(cookies)
        if found:
            return kept, found
        await asyncio.sleep(poll_seconds)
    raise TimeoutError(
        f"No SharePoint session cookies within {timeout_seconds:.0f}s"
    )


async def run_browser_login(
    notify: Notify = notify_owner,
    site_url: str | None = None,
    timeout_minutes: int = DEFAULT_TIMEOUT_MINUTES,
    dispatch_followup: bool = True,
) -> bool:
    """Run one remote self-login session. Returns True on cookies saved."""
    site = site_url or os.getenv("SP_LOGIN_URL") or SITE_URL
    procs: list[tuple[str, asyncio.subprocess.Process]] = []
    tmpdir = tempfile.mkdtemp(prefix="sp-login-")
    pw = None
    context = None
    password = generate_password()
    try:
        procs.append(
            ("Xvfb", await _spawn("Xvfb", XVFB_DISPLAY, "-screen", "0", XVFB_SCREEN))
        )
        await asyncio.sleep(2)

        from playwright.async_api import async_playwright

        pw = await async_playwright().start()
        context = await pw.chromium.launch_persistent_context(
            os.path.join(tmpdir, "profile"),
            headless=False,
            env={**os.environ, "DISPLAY": XVFB_DISPLAY},
            args=[
                "--no-sandbox",
                "--no-first-run",
                "--no-default-browser-check",
                "--start-maximized",
            ],
            no_viewport=True,
        )
        page = context.pages[0] if context.pages else await context.new_page()
        await page.goto(site)

        procs.append(
            (
                "x11vnc",
                await _spawn(
                    "x11vnc",
                    "-display",
                    XVFB_DISPLAY,
                    "-forever",
                    "-shared",
                    "-rfbport",
                    str(VNC_PORT),
                    "-passwd",
                    password,
                ),
            )
        )
        procs.append(
            (
                "websockify",
                await _spawn(
                    "websockify",
                    "--web",
                    NOVNC_WEB,
                    str(NOVNC_PORT),
                    f"localhost:{VNC_PORT}",
                ),
            )
        )
        # Give helpers a moment, then fail loudly if any died on startup.
        await asyncio.sleep(3)
        dead = _dead_helpers(procs)
        if dead:
            raise RuntimeError(f"helper process(es) died at startup: {', '.join(dead)}")

        tunnel_name, tunnel, url = await _start_tunnel()
        procs.append((tunnel_name, tunnel))
        if not url:
            await notify(
                "❌ Browser login could not start its secure link."
                " Please tap 🖥 Browser Login again."
            )
            return False
        log.info("Tunnel up via %s: %s", tunnel_name, url)

        # Health gate: the link only goes out once it actually works.
        if not await wait_for_local_origin():
            await notify(
                "❌ Browser login's local viewer never came up."
                " Please tap 🖥 Browser Login again."
            )
            return False
        # Rotation: a tunnel whose DNS never publishes is replaced with a
        # fresh one (new hostname, new provisioning roll) instead of
        # failing the whole session.
        for rotation in range(TUNNEL_ROTATIONS):
            if await wait_for_public_tunnel(url):
                break
            if rotation == TUNNEL_ROTATIONS - 1:
                await notify(
                    "❌ The login link never came online."
                    " Please tap 🖥 Browser Login again."
                )
                return False
            log.warning(
                "Tunnel %s never came online; rotating to a fresh tunnel"
                " (%d/%d)",
                url,
                rotation + 2,
                TUNNEL_ROTATIONS,
            )
            try:
                tunnel.terminate()
            except ProcessLookupError:
                pass
            await _cancel_tunnel_drains([(tunnel_name, tunnel)])
            tunnel_name, tunnel, url = await _start_tunnel(
                prefer_localtunnel=(rotation == 0)
            )
            procs.append((tunnel_name, tunnel))
            if not url:
                await notify(
                    "❌ Browser login could not start its secure link."
                    " Please tap 🖥 Browser Login again."
                )
                return False
            log.info("Tunnel up via %s: %s", tunnel_name, url)
        log.info("Tunnel verified live: %s serves our viewer.", url)

        await notify(
            "🖥 **Browser login ready**\n\n"
            f"1. Open: {url}\n"
            f"2. Password: `{password}`\n"
            "3. Log into Microsoft in the remote browser — tick **Keep me"
            " signed in** so the session lasts weeks, not hours. Your"
            " password and MFA go only to Microsoft's real page, never to"
            " the bot.\n"
            "4. Wait for the SharePoint site to load. I detect the sign-in"
            " and save the session myself.\n\n"
            f"⏳ The link stays open for up to {timeout_minutes} minutes."
        )

        kept, found = await wait_for_session_cookies(
            context, timeout_minutes * 60
        )
        exported = export_cookie_list(kept)
        await rotate_github_secret(COOKIE_SECRET, json.dumps(exported))
        log.info(
            "Saved %d cookies (%d markers) to %s",
            len(exported),
            len(found),
            COOKIE_SECRET,
        )

        msg = (
            f"✅ **Session saved** ({len(found)} sign-in markers,"
            f" {len(exported)} cookies).\n"
        )
        if dispatch_followup:
            try:
                await dispatch_workflow(BOT_RUNNER_WORKFLOW)
                msg += (
                    "🚀 A fresh check run is starting — when it's live, tap"
                    " 🔍 Check Recordings and download again. No login needed."
                )
            except Exception as exc:
                log.warning("Follow-up dispatch failed: %s", exc)
                msg += (
                    "Start a new run (Actions → TeamsLeech Bot → Run"
                    " workflow) and download again."
                )
        await notify(msg)
        return True
    except TimeoutError:
        await notify(
            "⌛ Browser login timed out — no sign-in detected in time."
            " Tap 🖥 Browser Login to try again."
        )
        return False
    except Exception as exc:
        log.exception("Browser login failed")
        await notify(f"❌ Browser login failed: `{exc}`")
        return False
    finally:
        if context is not None:
            try:
                await context.close()
            except Exception:
                pass
        if pw is not None:
            try:
                await pw.stop()
            except Exception:
                pass
        for _, proc in procs:
            try:
                proc.terminate()
            except ProcessLookupError:
                pass
        if procs:
            await asyncio.gather(
                *(p.wait() for _, p in procs), return_exceptions=True
            )
        await _cancel_tunnel_drains(procs)
        shutil.rmtree(tmpdir, ignore_errors=True)
        log.info("Browser login session cleaned up.")
