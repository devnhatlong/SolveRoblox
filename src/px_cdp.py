"""Camoufox (Firefox stealth) handler for PerimeterX Press & Hold (~5.2s) on GameJoin / v2/captcha."""

from __future__ import annotations

import base64
import json
import logging
import os
import queue
import random
import re
import socket
import struct
import threading
import time
import urllib.request
import zlib

from camoufox.sync_api import Camoufox

_log = logging.getLogger(__name__)

try:
    from curl_cffi import requests as curl_requests
except Exception as exc:
    _log.debug("curl_cffi unavailable: %s", exc)
    curl_requests = None


_PX_JS_CACHE: dict[str, tuple[float, str]] = {}


def _get_cached_px_static_js_b64(url: str) -> str | None:
    """In-memory cache for public PerimeterX static JS bundles (captcha.js / main.min.js), expires after 500s."""
    base_url = url.split("?", 1)[0]
    now_t = time.time()
    cached = _PX_JS_CACHE.get(base_url)
    if cached and (now_t - cached[0]) < 500.0 and cached[1]:
        return cached[1]

    raw_bytes = None
    if curl_requests is not None:
        try:
            r = curl_requests.get(url, impersonate="chrome131", timeout=8)
            if r.status_code == 200 and r.content:
                raw_bytes = bytes(r.content)
        except Exception as exc:
            _log.debug("curl_cffi fetch failed for %s: %s", base_url, exc)

    if not raw_bytes:
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/131.0.0.0"},
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    data = resp.read()
                    if data:
                        raw_bytes = data
        except Exception as exc:
            _log.debug("urllib fetch failed for %s: %s", base_url, exc)

    if not raw_bytes:
        return None

    b64_val = base64.b64encode(raw_bytes).decode("ascii")
    _PX_JS_CACHE[base_url] = (time.time(), b64_val)
    return b64_val


def prewarm_px_js_cache(extra_url: str = "") -> None:
    """Preload common static PX bundles into memory in background threads."""
    urls = [
        "https://client.perimeterx.net/PXbf8PROpW/main.min.js",
        "https://client.px-cloud.net/PXbf8PROpW/main.min.js",
        "https://captcha.px-cdn.net/PXbf8PROpW/captcha.js?a=c&m=0",
    ]
    if extra_url:
        urls.append(extra_url)

    for u in urls:
        threading.Thread(target=_get_cached_px_static_js_b64, args=(u,), daemon=True).start()


def cleanup_orphan_jg_chromes() -> int:
    """No browser subprocess is spawned anymore (Camoufox manages its own lifecycle)."""
    return 0


class LocalProxyRelay:
    def __init__(self, upstream_url: str):
        self._cfg_lock = threading.Lock()
        self.auth_b64 = ""
        self.up_host = ""
        self.up_port = 0
        self.up_scheme = "http"
        self.up_user = ""
        self.up_pass = ""
        self.set_upstream(upstream_url)
        self.srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(128)
        self.srv.settimeout(1.0)
        self.local_port = self.srv.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def set_upstream(self, upstream_url: str) -> None:
        raw = (upstream_url or "").strip()
        scheme = "http"
        for pfx in ("socks5h://", "socks5://", "socks4://", "https://", "http://"):
            if raw.lower().startswith(pfx):
                scheme = pfx.rstrip(":/")
                raw = raw[len(pfx):]
                break
        auth_b64 = ""
        up_user = ""
        up_pass = ""
        up_host = ""
        up_port = 0
        if "@" in raw:
            auth_part, srv_part = raw.rsplit("@", 1)
            if ":" in auth_part:
                up_user, up_pass = auth_part.split(":", 1)
                auth_b64 = base64.b64encode(auth_part.encode("utf-8")).decode("ascii")
            raw = srv_part
        if ":" in raw:
            up_host, p_str = raw.rsplit(":", 1)
            try:
                up_port = int(p_str)
            except Exception as exc:
                _log.debug("invalid upstream port %r: %s", p_str, exc)
                up_port = 0
        with self._cfg_lock:
            self.up_scheme = scheme
            self.up_host = up_host
            self.up_port = up_port
            self.up_user = up_user
            self.up_pass = up_pass
            self.auth_b64 = auth_b64

    def _socks5_connect(
        self,
        up_host: str,
        up_port: int,
        up_user: str,
        up_pass: str,
        dest_host: str,
        dest_port: int,
    ) -> socket.socket:
        sk = socket.create_connection((up_host, up_port), timeout=10.0)
        methods = b"\x00\x02" if (up_user or up_pass) else b"\x00"
        sk.sendall(bytes([5, len(methods)]) + methods)
        rep = sk.recv(2)
        if len(rep) < 2 or rep[0] != 5 or rep[1] == 255:
            sk.close()
            raise RuntimeError("SOCKS5 auth negotiation failed")
        if rep[1] == 2:
            ub = up_user.encode("utf-8")
            pb = up_pass.encode("utf-8")
            sk.sendall(bytes([1, len(ub)]) + ub + bytes([len(pb)]) + pb)
            ar = sk.recv(2)
            if len(ar) < 2 or ar[1] != 0:
                sk.close()
                raise RuntimeError("SOCKS5 username/password rejected")
        hb = dest_host.encode("idna")
        sk.sendall(bytes([5, 1, 0, 3, len(hb)]) + hb + struct.pack("!H", dest_port))
        cr = sk.recv(10)
        if len(cr) < 2 or cr[1] != 0:
            sk.close()
            raise RuntimeError(f"SOCKS5 connect failed ({cr[1] if len(cr) >= 2 else '?'})")
        return sk

    def _pipe(self, src: socket.socket, dst: socket.socket) -> None:
        try:
            while not self._stop.is_set():
                data = src.recv(65536)
                if not data:
                    break
                dst.sendall(data)
        except Exception as exc:
            _log.debug("proxy pipe closed: %s", exc)
        finally:
            for sk in (src, dst):
                try:
                    sk.close()
                except Exception as exc:
                    _log.debug("socket close error: %s", exc)

    def _handle(self, cli: socket.socket) -> None:
        up = None
        try:
            cli.settimeout(15.0)
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = cli.recv(4096)
                if not chunk:
                    return
                buf += chunk

            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.decode("latin1").split("\r\n")
            req_line = lines[0].split(" ", 2)
            target_host = req_line[1].split("://", 1)[-1].split("/", 1)[0]
            host_only = target_host.split(":")[0].lower()

            blocked_suffixes = (
                "googleapis.com",
                "gvt1.com",
                "clients2.google.com",
                "clients4.google.com",
                "accounts.google.com",
                "www.google.com",
                "www.gstatic.com",
                "ssl.gstatic.com",
                "pki.goog",
                "google-analytics.com",
                "googletagmanager.com",
                "mozilla.com",
                "mozilla.net",
                "mozilla.org",
                "firefox.com",
            )
            if any(host_only.endswith(sfx) for sfx in blocked_suffixes):
                cli.sendall(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                return

            with self._cfg_lock:
                up_scheme = self.up_scheme
                up_host = self.up_host
                up_port = self.up_port
                up_user = self.up_user
                up_pass = self.up_pass
                auth_b64 = self.auth_b64

            if not up_host or not up_port:
                return

            if up_scheme.startswith("socks5"):
                if lines[0].upper().startswith("CONNECT "):
                    h_d = target_host.split(":")[0]
                    p_d = int(target_host.split(":")[1]) if ":" in target_host else 443
                    up = self._socks5_connect(up_host, up_port, up_user, up_pass, h_d, p_d)
                    cli.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                    if rest:
                        up.sendall(rest)
                else:
                    h_d = target_host.split(":")[0]
                    p_d = int(target_host.split(":")[1]) if ":" in target_host else 80
                    up = self._socks5_connect(up_host, up_port, up_user, up_pass, h_d, p_d)
                    up.sendall(buf)
            else:
                up = socket.create_connection((up_host, up_port), timeout=8.0)
                new_lines = [lines[0]]
                for ln in lines[1:]:
                    if not ln.lower().startswith("proxy-authorization:"):
                        new_lines.append(ln)
                if auth_b64:
                    new_lines.append("Proxy-Authorization: Basic " + auth_b64)
                wire = ("\r\n".join(new_lines) + "\r\n\r\n").encode("latin1") + rest
                up.sendall(wire)

            cli.settimeout(90.0)
            up.settimeout(90.0)
            threading.Thread(target=self._pipe, args=(cli, up), daemon=True).start()
            self._pipe(up, cli)
        except Exception as exc:
            _log.debug("proxy relay handle error: %s", exc)
            for sk in (cli, up):
                if sk:
                    try:
                        sk.close()
                    except Exception as close_exc:
                        _log.debug("proxy relay socket close error: %s", close_exc)

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                cli, _ = self.srv.accept()
                threading.Thread(target=self._handle, args=(cli,), daemon=True).start()
            except socket.timeout:
                continue
            except Exception as exc:
                _log.debug("proxy relay accept loop exiting: %s", exc)
                break

    def close(self) -> None:
        self._stop.set()
        try:
            self.srv.close()
        except Exception as exc:
            _log.debug("proxy relay server close error: %s", exc)


def _decode_png_rows(png_bytes: bytes, max_rows: int | None = None):
    """Parse PNG IHDR + IDAT and unfilter up to max_rows scanlines."""
    pos = 8
    idat = bytearray()
    w = h = ct = 0
    while pos + 12 <= len(png_bytes):
        ln = struct.unpack("!I", png_bytes[pos : pos + 4])[0]
        tp = png_bytes[pos + 4 : pos + 8]
        data = png_bytes[pos + 8 : pos + 8 + ln]
        pos += 12 + ln
        if tp == b"IHDR":
            w, h, _, ct = struct.unpack("!IIBB", data[:10])
        elif tp == b"IDAT":
            idat.extend(data)
        elif tp == b"IEND":
            break
    if w < 300 or h < 5 or not idat:
        return w, h, 0, []
    raw = zlib.decompress(bytes(idat))
    bpp = 4 if ct == 6 else 3
    stride = w * bpp
    prev = bytearray(stride)
    rows = []
    limit_y = min(h, max_rows) if max_rows is not None else h
    for y in range(limit_y):
        off = y * (1 + stride)
        if off + 1 + stride > len(raw):
            break
        ft = raw[off]
        cur = bytearray(raw[off + 1 : off + 1 + stride])
        if ft == 1:
            for i in range(bpp, stride):
                cur[i] = (cur[i] + cur[i - bpp]) & 255
        elif ft == 2:
            for i in range(stride):
                cur[i] = (cur[i] + prev[i]) & 255
        elif ft == 3:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                cur[i] = (cur[i] + ((a + prev[i]) >> 1)) & 255
        elif ft == 4:
            for i in range(stride):
                a = cur[i - bpp] if i >= bpp else 0
                b = prev[i]
                c = prev[i - bpp] if i >= bpp else 0
                p = a + b - c
                pa = abs(p - a)
                pb = abs(p - b)
                pc = abs(p - c)
                if pa <= pb and pa <= pc:
                    pr = a
                elif pb <= pc:
                    pr = b
                else:
                    pr = c
                cur[i] = (cur[i] + pr) & 255
        rows.append(cur)
        prev = cur
    return w, h, bpp, rows


def sample_px_bar_fill(png_bytes: bytes):
    """Read Press & Hold PNG scanline to measure progress bar fill ratio (~5.2s)."""
    w, h, bpp, rows = _decode_png_rows(png_bytes, max_rows=26)
    if w < 300 or not rows:
        return (0.0, False)
    target_y = min(len(rows) - 1, 22)
    row_mid = rows[target_y]
    dark_cnt = 0
    tot = 0
    for x in range(20, 335, 2):
        tot += 1
        if row_mid[x * bpp] < 60:
            dark_cnt += 1
    right_dark = row_mid[335 * bpp] < 60
    return (round(dark_cnt / max(1, tot), 3), right_dark)


def extract_px_params(response_text: str, challenge_meta: dict | None = None) -> dict:
    """Extract PerimeterX parameters (appId, uuid, vid, hostUrl, jsClientSrc, blockScript) from 403 response."""
    meta = challenge_meta or {}
    app_id = meta.get("appId") or "PXbf8PROpW"
    uuid_str = meta.get("uuid") or meta.get("challengeId") or ""
    vid_str = meta.get("vid") or ""
    host_url = meta.get("hostUrl") or f"https://collector-{app_id.lower()}.perimeterx.net"
    js_src = meta.get("jsClientSrc") or f"https://client.perimeterx.net/{app_id}/main.min.js"
    block_script = meta.get("blockScript") or meta.get("altBlockScript") or ""

    if response_text:
        m_app = (
            re.search(r"[\"']appId[\"']\s*:\s*[\"'](PX[a-zA-Z0-9]+)[\"']", response_text)
            or re.search(r"_pxAppId\s*=\s*['\"]([a-zA-Z0-9]+)['\"]", response_text)
        )
        if m_app:
            app_id = m_app.group(1)

        m_uuid = (
            re.search(r"[\"']uuid[\"']\s*:\s*[\"']([a-f0-9\-]{36})[\"']", response_text, re.I)
            or re.search(r"_pxUuid\s*=\s*['\"]([a-f0-9\-]{36})['\"]", response_text, re.I)
        )
        if m_uuid:
            uuid_str = m_uuid.group(1)

        m_vid = (
            re.search(r"[\"']vid[\"']\s*:\s*[\"']([a-f0-9\-]{36})[\"']", response_text, re.I)
            or re.search(r"_pxVid\s*=\s*['\"]([a-f0-9\-]{36})['\"]", response_text, re.I)
            or re.search(r"[?&]v=([a-f0-9\-]{36})", response_text, re.I)
        )
        if m_vid:
            vid_str = m_vid.group(1)

        m_src = re.search(r"['\"](https?://[^'\"]*captcha\.js[^'\"]*)['\"]", response_text)
        if m_src and not block_script:
            block_script = m_src.group(1)

        m_host = (
            re.search(r"[\"']hostUrl[\"']\s*:\s*[\"'](https?://[^'\"]+)[\"']", response_text)
            or re.search(r"_pxHostUrl\s*=\s*['\"](https?://[^'\"]+)['\"]", response_text)
        )
        if m_host:
            host_url = m_host.group(1)

        m_js = (
            re.search(r"[\"']jsClientSrc[\"']\s*:\s*[\"'](https?://[^'\"]+)[\"']", response_text)
            or re.search(r"_pxJsClientSrc\s*=\s*['\"](https?://[^'\"]+)['\"]", response_text)
        )
        if m_js:
            js_src = m_js.group(1)

    if block_script.startswith("//"):
        block_script = "https:" + block_script

    return {
        "appId": app_id,
        "uuid": uuid_str,
        "vid": vid_str,
        "hostUrl": host_url,
        "jsClientSrc": js_src,
        "blockScript": block_script,
    }


def _build_px_shell_html(
    c_id: str,
    unified_captcha_id: str,
    latest_csrf: str,
    cur_cid_age_ms: int,
    px_defaults: dict,
    px_shell_js: str,
) -> str:
    return (
        '<!DOCTYPE html>\n<html>\n<head><meta charset="utf-8"><title>Roblox Verification</title></head>\n'
        '<body style="margin:0;padding:0;background:#121215;color:#fff;font-family:sans-serif;">\n'
        '<div id="px-captcha-wrap" style="position:fixed;left:270px;top:80px;width:360px;padding:0;margin:0;">\n'
        '  <div id="px-captcha"></div>\n</div>\n<script>\n'
        f"let C_ID = {json.dumps(c_id or '')};\n"
        f"let U_ID = {json.dumps(unified_captcha_id or '')};\n"
        f"let CSRF = {json.dumps(latest_csrf or '')};\n"
        f"let CID_CREATED_AT = Date.now() - {int(cur_cid_age_ms)};\n"
        f"const DEFAULT_PX = {json.dumps(px_defaults)};\n"
        f"{px_shell_js}\n"
        "</script>\n</body>\n</html>"
    )


class PersistentCamoufoxHost:
    def __init__(self, host_id: int = 0):
        self.host_id = host_id

    def ensure_browser(self, launch_lock=None, stop_event=None, visible: bool = False, show_browser: bool = False) -> bool:  # noqa: ARG002
        return True

    def is_alive(self) -> bool:
        return False

    def reset_browser(self) -> None:
        return None

    def close_all(self) -> None:
        return None


class PersistentCamoufoxSlot:
    def __init__(self, slot_id: int = 0, host: PersistentCamoufoxHost | None = None):
        self.slot_id = slot_id
        self.host = host

    def is_alive(self) -> bool:
        return False

    def reset_browser(self) -> None:
        return None

    def close_all(self) -> None:
        return None

    def prewarm(self, launch_lock=None, stop_event=None, show_browser: bool = False) -> bool:  # noqa: ARG002
        return True


PersistentChromeHost = PersistentCamoufoxHost
PersistentChromeSlot = PersistentCamoufoxSlot


def solve_px_via_camoufox(
    wid: int,
    slot_queue,
    stop_event,
    launch_lock,
    px_meta,
    raw_proxy_url: str,
    ua: str,
    c_id: str,
    csrf_token: str,
    session_cookies: dict,
    unified_captcha_id: str,
    c_id_created_ts: float,
    show_browser: bool = False,
    refresh_challenge_cb=None,
    log_fn=None,
    px_shell_js: str = "",
) -> dict:
    """Solve PerimeterX Press & Hold (~5.2s) in a Camoufox (stealth Firefox) tab, returning a result dict."""
    slot_item = None
    wait_start = time.time()
    if slot_queue is not None:
        while time.time() - wait_start < 120.0 and not stop_event.is_set():
            try:
                slot_item = slot_queue.get(timeout=0.5)
                break
            except queue.Empty:
                continue

    result = {
        "_px3": "",
        "vid": "",
        "px_cookies": {},
        "redemption_token": "",
        "csrf_token": csrf_token or "",
        "real_ua": ua or "",
        "cont_ok": False,
        "c_id": c_id,
        "init_failed": False,
        "_px_no_iframe": False,
    }

    relay = None
    try:
        cur_cid_age_ms = max(0, int((time.time() - (c_id_created_ts or time.time())) * 1000))
        default_app_id = (px_meta or {}).get("appId") or "PXbf8PROpW"
        px_defaults = px_meta or extract_px_params("", {"appId": default_app_id})
        shell_html = _build_px_shell_html(
            c_id,
            unified_captcha_id,
            result["csrf_token"],
            cur_cid_age_ms,
            px_defaults,
            px_shell_js,
        )

        state_lock = threading.Lock()
        ev_state = {
            "iframe_ready": False,
            "px_cb": None,
            "v2_done": False,
            "no_block_script": False,
            "post_200_count": 0,
        }

        def handle_route(route):
            req = route.request
            url = req.url
            method = req.method
            try:
                if "/__cb" in url:
                    try:
                        msg = json.loads(req.post_data or "{}")
                    except Exception as exc:
                        _log.debug("invalid __cb JSON payload: %s", exc)
                        msg = {}
                    ev_name = msg.get("ev", "")
                    ev_data = msg.get("data")
                    with state_lock:
                        if ev_name == "PX_DOM" and isinstance(ev_data, str) and "<iframe" in ev_data:
                            ev_state["iframe_ready"] = True
                        elif ev_name == "PX_CB" and isinstance(ev_data, dict):
                            ev_state["px_cb"] = ev_data
                            if ev_data.get("isValid"):
                                ev_state["v2_done"] = True
                        elif ev_name == "V2_DONE":
                            ev_state["v2_done"] = True
                        elif ev_name == "NO_BLOCK_SCRIPT":
                            ev_state["no_block_script"] = True
                    route.fulfill(status=200, content_type="application/json", body="{}")
                    return

                if "/__refresh_cid" in url:
                    ref_payload = {"c_id": "", "unified_captcha_id": "", "csrf": result["csrf_token"]}
                    if refresh_challenge_cb:
                        try:
                            rc, ru, _ = refresh_challenge_cb()
                            if rc:
                                ref_payload["c_id"] = rc
                            if ru:
                                ref_payload["unified_captcha_id"] = ru
                        except Exception as exc:
                            _log.debug("refresh_challenge_cb failed: %s", exc)
                    route.fulfill(
                        status=200,
                        content_type="application/json",
                        body=json.dumps(ref_payload),
                    )
                    return

                if method == "GET" and "/v2/captcha" in url:
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=shell_html)
                    return

                if "/captcha.js" in url or "/main.min.js" in url:
                    js_b64 = _get_cached_px_static_js_b64(url)
                    if js_b64:
                        route.fulfill(
                            status=200,
                            content_type="application/javascript; charset=utf-8",
                            body=base64.b64decode(js_b64),
                            headers={
                                "Access-Control-Allow-Origin": "*",
                                "Cache-Control": "public, max-age=600",
                            },
                        )
                    else:
                        route.continue_()
                    return

                if "apis.roblox.com/favicon.ico" in url:
                    route.fulfill(status=404, body="")
                    return

                route.continue_()
            except Exception as exc:
                _log.debug("route handler error for %s: %s", url, exc)
                try:
                    route.continue_()
                except Exception as cont_exc:
                    _log.debug("route continue fallback failed: %s", cont_exc)

        def on_response(resp):
            rurl = resp.url.lower()
            if resp.status == 200 and ("collector-" in rurl or "px-cloud.net/assets/js/bundle" in rurl):
                with state_lock:
                    ev_state["post_200_count"] += 1

        proxy = None
        if raw_proxy_url:
            relay = LocalProxyRelay(raw_proxy_url)
            proxy = {"server": f"http://127.0.0.1:{relay.local_port}"}

        cam = Camoufox(
            headless=not show_browser,
            proxy=proxy,
            humanize=True,
            os="windows",
            i_know_what_im_doing=True,
        )
        if launch_lock is not None:
            with launch_lock:
                browser = cam.__enter__()
        else:
            browser = cam.__enter__()

        try:
            page = browser.new_page()
            page.set_default_timeout(15000)
            page.on("response", on_response)

            cdp_cookies = [
                {"name": ck_name, "value": str(ck_val), "domain": ".roblox.com", "path": "/", "secure": True}
                for ck_name, ck_val in (session_cookies or {}).items()
                if ck_name in ("_pxhd", "_px", "pxcts", "_px3") and ck_val
            ]
            if cdp_cookies:
                page.context.add_cookies(cdp_cookies)

            page.route("**/*", handle_route)
            try:
                page.goto(
                    "https://apis.roblox.com/v2/captcha",
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
            except Exception as exc:
                _log.debug("goto /v2/captcha did not fully load: %s", exc)

            ready = False
            done_early = False
            for _ in range(72):
                if stop_event.is_set():
                    break
                with state_lock:
                    if ev_state["v2_done"]:
                        done_early = True
                        break
                    if ev_state["no_block_script"]:
                        break
                    if ev_state["iframe_ready"]:
                        ready = True
                        break
                page.wait_for_timeout(200)

            if not ready and not done_early:
                with state_lock:
                    if not ev_state["no_block_script"]:
                        result["_px_no_iframe"] = True

            saw_full = False
            if ready and not done_early and not stop_event.is_set():
                page.wait_for_timeout(int(random.uniform(1400, 1800)))

                cx = 450.0 + random.uniform(-6.0, 6.0)
                cy = 100.0 + random.uniform(-2.0, 2.0)
                page.mouse.move(cx, cy)
                page.wait_for_timeout(200)

                with state_lock:
                    pre_hold_posts = ev_state["post_200_count"]
                page.mouse.down()

                t_hold0 = time.time()
                full_streak = 0
                while not stop_event.is_set():
                    elapsed = time.time() - t_hold0
                    if elapsed >= 13.0:
                        break
                    page.wait_for_timeout(int(random.uniform(360, 420)))
                    page.mouse.move(cx + random.uniform(-0.5, 0.5), cy + random.uniform(-0.4, 0.4))
                    try:
                        png = page.screenshot(clip={"x": 270, "y": 98, "width": 360, "height": 6})
                        ratio, rdark = sample_px_bar_fill(png)
                        if ratio >= 0.9 or (rdark and elapsed >= 3.8):
                            full_streak += 1
                            saw_full = True
                            if full_streak >= 2 or elapsed >= 5.2:
                                break
                        else:
                            full_streak = 0
                    except Exception as exc:
                        _log.debug("screenshot failed during hold: %s", exc)
                    with state_lock:
                        if ev_state["v2_done"]:
                            break
                    if elapsed >= 5.2 and saw_full:
                        break

                page.mouse.up()

                for wait_i in range(50):
                    if stop_event.is_set():
                        break
                    with state_lock:
                        v2_done = ev_state["v2_done"]
                        cur_posts = ev_state["post_200_count"]
                    if v2_done:
                        break
                    if cur_posts > pre_hold_posts and wait_i >= 10:
                        break
                    page.wait_for_timeout(150)

            if ready or done_early:
                for _ in range(140):
                    if stop_event.is_set():
                        break
                    with state_lock:
                        if ev_state["v2_done"]:
                            break
                    for c in page.context.cookies():
                        if c.get("name") == "_px3" and c.get("value"):
                            result["_px3"] = c["value"]
                            break
                    if result["_px3"]:
                        break
                    page.wait_for_timeout(100)

            captured = {}
            for c in page.context.cookies():
                cn = c.get("name", "")
                cv = c.get("value", "")
                if cn and cv:
                    captured[cn] = cv
            if not result["_px3"]:
                result["_px3"] = captured.get("_px3", "")
            result["px_cookies"] = captured
            result["vid"] = captured.get("_pxvid", "") or captured.get("vid", "")

            with state_lock:
                cb_val = ev_state["px_cb"]
                saw_no_bs = ev_state["no_block_script"]
                post_200 = ev_state["post_200_count"]
            if isinstance(cb_val, dict):
                if cb_val.get("csrf"):
                    result["csrf_token"] = cb_val["csrf"]
                if cb_val.get("redemption_token"):
                    result["redemption_token"] = cb_val["redemption_token"]
                if cb_val.get("continue_ok"):
                    result["cont_ok"] = True

            if log_fn:
                log_fn(
                    "PX_CAMOUFOX_TRACE",
                    {
                        "slot": wid,
                        "ready": ready,
                        "no_bs": saw_no_bs,
                        "saw_full": saw_full,
                        "px_cb": bool(cb_val),
                        "post_200": post_200,
                        "cont_ok": result["cont_ok"],
                        "px3_len": len(result["_px3"]),
                    },
                )
        finally:
            try:
                cam.__exit__(None, None, None)
            except Exception as exc:
                _log.debug("Camoufox close failed: %s", exc)
    except Exception as e:
        result["init_failed"] = not bool(result["_px3"])
        if log_fn:
            log_fn("PX_CAMOUFOX_ERR", {"slot": wid, "error": str(e)})
    finally:
        if relay is not None:
            try:
                relay.close()
            except Exception as exc:
                _log.debug("relay close failed: %s", exc)
        if slot_queue is not None and slot_item is not None:
            slot_queue.put(slot_item)

    return result


solve_px_via_cdp = solve_px_via_camoufox
