"""Roblox account registration engine with HBA/SAI, Rostile, and CaptchaV2/PX challenge handling."""

import base64
import json
import logging
import os
import queue
import random
import re
import string
import threading
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from curl_cffi import requests

import proxy_core
import px_cdp
from paths_cfg import OUT_REG_COOKIES, OUT_REG_FULL, OUT_REG_UP

_log = logging.getLogger(__name__)

file_lock = threading.RLock()
stats_lock = threading.RLock()

_FIRST_PARTS = [
    "alex", "ryan", "noah", "liam", "ethan", "lucas", "mason", "logan", "jake", "evan",
    "milo", "leo", "zack", "cole", "theo", "owen", "finn", "kyro", "nova", "kai",
    "echo", "jade", "ruby", "luna", "skye", "zoe", "maya", "aria", "chloe", "nora",
]

_SECOND_PARTS = [
    "playz", "blox", "vibe", "craft", "spark", "storm", "frost", "blaze", "shadow", "night",
    "star", "nova", "wave", "fox", "wolf", "hawk", "lynx", "bear", "panda", "tiger",
    "xdev", "zone", "rush", "peak", "mint", "pixel", "pulse", "core", "dash", "ridge",
]


def _get_hba_key(session) -> ec.EllipticCurvePrivateKey:
    key = getattr(session, "_hba_ec_key", None)
    if key is None:
        key = ec.generate_private_key(ec.SECP256R1())
        session._hba_ec_key = key
    return key


def _build_secure_auth_intent(session, headers):
    server_nonce = ""
    nonce_hdrs = {
        k: v
        for k, v in (headers or {}).items()
        if k.lower() not in (
            "rblx-challenge-id",
            "rblx-challenge-type",
            "rblx-challenge-metadata",
            "x-bound-auth-token",
            "content-type",
        )
    }
    try:
        r_nonce = session.get(
            "https://apis.roblox.com/hba-service/v1/getServerNonce",
            headers=nonce_hdrs,
            timeout=10,
        )
        if r_nonce.status_code == 200:
            server_nonce = r_nonce.text.strip().strip('"')
    except Exception as exc:
        _log.warning("getServerNonce failed: %s", exc)
    if not server_nonce:
        server_nonce = base64.b64encode(os.urandom(32)).decode("utf-8")

    key = _get_hba_key(session)
    spki_der = key.public_key().public_bytes(
        serialization.Encoding.DER,
        serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    client_pub_b64 = base64.b64encode(spki_der).decode("utf-8")
    epoch_ts = int(time.time())
    payload = f"{client_pub_b64}|{epoch_ts}|{server_nonce}".encode("utf-8")
    sig_der = key.sign(payload, ec.ECDSA(hashes.SHA256()))
    return {
        "clientPublicKey": client_pub_b64,
        "clientEpochTimestamp": epoch_ts,
        "serverNonce": server_nonce,
        "saiSignature": base64.b64encode(sig_der).decode("utf-8"),
    }


def _gen_username(prefix: str = "") -> str:
    pfx = re.sub(r"[^A-Za-z0-9_]", "", (prefix or "").strip())[:12]
    if pfx:
        base = pfx + "".join(random.choices(string.digits, k=4))
        return base[:20]
    p1 = random.choice(_FIRST_PARTS)
    p2 = random.choice(_SECOND_PARTS)
    return f"{p1}{p2}{random.randint(100, 9999)}"[:20]


def _gen_password(mode: str = "natural", custom_pw: str = "", username: str = "") -> str:
    if mode == "custom" and custom_pw and len(custom_pw.strip()) >= 8:
        return custom_pw.strip()
    chars = string.ascii_letters + string.digits + "!@#$%"
    lst = (
        random.choices(string.ascii_uppercase, k=2)
        + random.choices(string.ascii_lowercase, k=3)
        + random.choices(string.digits, k=3)
        + [random.choice("!@#$%")]
        + random.choices(chars, k=4)
    )
    random.shuffle(lst)
    res = "".join(lst)
    if username and username.lower() in res.lower():
        res = res + str(random.randint(10, 99))
    return res


class CustomerRegEngine:
    def __init__(self, config, proxies_list, license_session, ui_callbacks, cap_th=None):  # noqa: ARG002
        self.config = config
        self.proxies_list = proxies_list
        self.lic = license_session
        self.ui_callbacks = ui_callbacks or {}
        self.stop_event = threading.Event()
        self._silent_lock = threading.Lock()
        self._silent_pool = {}
        self._dead_proxies = set()
        self._chrome_launch_lock = threading.Lock()

        target = int(config.get("reg_target", 50))
        self.stats = {"target": target, "success": 0, "retried": 0, "active": 0}
        self.max_threads = min(max(1, int(config.get("reg_threads", 25))), 100)
        threads_cnt = min(self.max_threads, 50)
        max_px_cfg = int(config.get("reg_max_px", 12))
        self.max_px = min(max(1, max_px_cfg), 12)
        n_hosts = min(4, max(1, (self.max_px + 2) // 3))
        self._px_hosts = [px_cdp.PersistentCamoufoxHost() for _ in range(n_hosts)]
        self._px_slots = []
        self._px_slot_queue = queue.Queue()
        for sid in range(self.max_px):
            slot = px_cdp.PersistentCamoufoxSlot(host=self._px_hosts[sid % n_hosts])
            self._px_slots.append(slot)
            self._px_slot_queue.put(slot)
        self.threads_cnt = threads_cnt

    def _notify(self, key, payload):
        cb = self.ui_callbacks.get(key)
        if cb:
            try:
                cb(payload)
            except Exception as exc:
                _log.warning("UI callback %s failed: %s", key, exc)

    def stop(self):
        self.stop_event.set()
        threading.Thread(target=self.close_all_browsers, daemon=True).start()

    def close_all_browsers(self):
        for h in self._px_hosts:
            try:
                h.close_all()
            except Exception as exc:
                _log.warning("close_all failed on host: %s", exc)
        for s in self._px_slots:
            try:
                s.reset_browser()
            except Exception as exc:
                _log.warning("reset_browser failed on slot: %s", exc)

    def _pick_proxy(self, wid, attempt):  # noqa: ARG002
        cc = self.config.get("proxy_country", "ALL")
        now_t = time.time()
        sticky = None
        with self._silent_lock:
            cands = [
                v
                for v in self._silent_pool.values()
                if v.get("streak", 0) < 6 and now_t - v.get("last", 0) >= 2.0
            ]
            if cands:
                cands.sort(key=lambda x: (x.get("uses", 0), x.get("last", 0)))
                picked = cands[0]
                picked["uses"] = picked.get("uses", 0) + 1
                picked["last"] = now_t
                sticky = (
                    picked["proxies"],
                    picked["raw"],
                    picked.get("px_cookies"),
                    picked.get("real_ua", ""),
                )
        if sticky:
            return sticky
        raw = random.choice(self.proxies_list)
        p_dict = proxy_core.format_proxy(raw, country_code=cc)
        p_url = p_dict["http"] if p_dict else ""
        return p_dict, p_url, None, ""

    def _record_silent(self, proxies, raw_url, px_cookies=None, real_ua=""):
        if not proxies or not raw_url:
            return
        with self._silent_lock:
            if raw_url not in self._silent_pool and len(self._silent_pool) >= 31:
                oldest = min(
                    self._silent_pool.keys(),
                    key=lambda k: self._silent_pool[k].get("last", 0),
                )
                self._silent_pool.pop(oldest, None)
            self._silent_pool[raw_url] = {
                "proxies": proxies,
                "raw": raw_url,
                "px_cookies": px_cookies,
                "real_ua": real_ua,
                "uses": 0,
                "streak": 0,
                "last": time.time(),
            }

    def _record_success(self, wid, uid, username, password, cookie, mode=""):
        with file_lock:
            with open(OUT_REG_COOKIES, "a", encoding="utf-8") as f:
                f.write(f"{cookie}\n")
                f.flush()
            with open(OUT_REG_FULL, "a", encoding="utf-8") as f:
                f.write(f"{username}:{password}:{cookie}\n")
                f.flush()
            with open(OUT_REG_UP, "a", encoding="utf-8") as f:
                f.write(f"{username}:{password}\n")
                f.flush()
        self._notify(
            "on_created",
            {
                "uid": uid,
                "username": username,
                "password": password,
                "cookie": cookie,
                "mode": mode,
            },
        )
        self._notify(
            "on_status",
            {"wid": wid, "status": "Thành công", "detail": f"Đã lưu ({mode})"},
        )

    def _run_one(self, wid, target_total):
        core = self.lic.get_core()
        signup_url = core.get("signup_url")
        v2_captcha_url = core.get("v2_captcha_url")
        cont_url = core.get("challenge_continue_url")
        rostile_verify_url = core.get("rostile_verify_url")

        ok_lease, lease_msg, lease_data = self.lic.acquire_task_lease("reg")
        if not ok_lease:
            self._notify(
                "on_status",
                {
                    "wid": wid,
                    "status": "-",
                    "detail": lease_msg or "Dừng / Lỗi Key",
                },
            )
            return False

        u_pfx = self.config.get("reg_username_prefix", "")
        p_mode = self.config.get("reg_password_mode", "natural")
        p_cust = self.config.get("reg_custom_password", "")
        show_b = bool(self.config.get("show_browser", False))
        px_shell_js = (
            (lease_data or {}).get("px_shell_js")
            or self.config.get("px_shell_js", "")
        )

        def _classify_signup_rej(resp, uname, pwd):  # noqa: ARG001
            txt = ""
            try:
                dj = resp.json()
                reasons_l = dj.get("reasons") or []
                errs = dj.get("errors") or dj.get("failureDetails") or []
                err_code = 0
                if errs and isinstance(errs[0], dict):
                    err_code = errs[0].get("code", 0)
                txt = json.dumps(dj, ensure_ascii=False)
                low = txt.lower()
                if (
                    "passwordinvalid" in low
                    or err_code == 7
                    or "PasswordInvalid" in txt
                    or "Invalid Password" in txt
                ):
                    if p_mode == "custom":
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "status": "Lỗi Mật Khẩu",
                                "detail": f"Roblox từ chối mật khẩu tự đặt '{pwd}' (>=8 ký tự, đủ mạnh)",
                            },
                        )
                        return "fatal_password"
                    return "retry_password"
                if err_code in (1, 4, 5, 6) or "Username" in txt or any(
                    "username" in str(r).lower() for r in reasons_l
                ):
                    return "retry_username"
            except Exception as exc:
                _log.warning("_classify_signup_rej parse error: %s", exc)
            return None

        attempt = 0
        while not self.stop_event.is_set() and self.lic.is_active():
            with stats_lock:
                if self.stats["success"] >= target_total:
                    return False

            attempt += 1
            proxies, raw_proxy_url, px_ck, real_ua = self._pick_proxy(wid, attempt)
            ua = real_ua or (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/131.0.0.0 Safari/537.36"
            )
            m_uv = re.search(r"Chrome/(\d+)", ua)
            maj_ua = m_uv.group(1) if m_uv else "131"
            username = _gen_username(u_pfx)
            password = _gen_password(p_mode, p_cust, username)
            birthday = f"{random.randint(1995, 2005)}-{random.randint(1, 12):02d}-{random.randint(1, 28):02d}T12:00:00.000Z"
            gender = 2

            self._notify(
                "on_status",
                {
                    "wid": wid,
                    "status": f"Thử #{attempt}",
                    "detail": "Khởi tạo phiên tạo tài khoản...",
                },
            )

            try:
                s = requests.Session(impersonate="chrome131", proxies=proxies)
                bid = str(random.randint(461215752192, 4651420103679))
                s.cookies.set(
                    "RBXEventTrackerV2",
                    f"CreateDate={time.strftime('%m/%d/%Y %H:%M:%S')}&rbxuid=&browserid={bid}",
                    domain=".roblox.com",
                )
                s.cookies.set(
                    "GuestData",
                    f"UserID=-{random.randint(1000000000, 1999999999)}",
                    domain=".roblox.com",
                )
                s.cookies.set("rbx-ip2", "1", domain=".roblox.com")
                if isinstance(px_ck, dict):
                    for kn, kv in px_ck.items():
                        if kv:
                            s.cookies.set(kn, str(kv), domain=".roblox.com")

                api_headers = {
                    "accept": "application/json, text/plain, */*",
                    "accept-language": "en-US,en;q=0.9",
                    "content-type": "application/json;charset=UTF-8",
                    "origin": "https://www.roblox.com",
                    "referer": "https://www.roblox.com/CreateAccount",
                    "user-agent": ua,
                    "sec-ch-ua": f'"Google Chrome";v="{maj_ua}", "Chromium";v="{maj_ua}", "Not_A Brand";v="24"',
                    "sec-ch-ua-mobile": "?0",
                    "sec-ch-ua-platform": '"Windows"',
                    "sec-fetch-dest": "empty",
                    "sec-fetch-mode": "cors",
                    "sec-fetch-site": "same-site",
                }

                val_url = "https://auth.roblox.com/v1/usernames/validate"
                for _ in range(3):
                    r_val = s.post(
                        val_url,
                        headers=api_headers,
                        json={
                            "username": username,
                            "context": "Signup",
                            "birthday": birthday,
                        },
                        timeout=12,
                    )
                    if r_val.status_code == 403 and r_val.headers.get("x-csrf-token"):
                        api_headers["x-csrf-token"] = r_val.headers.get("x-csrf-token")
                        r_val = s.post(
                            val_url,
                            headers=api_headers,
                            json={
                                "username": username,
                                "context": "Signup",
                                "birthday": birthday,
                            },
                            timeout=12,
                        )
                    if r_val.status_code == 200 and r_val.json().get("code", 0) == 0:
                        break
                    username = f"{username[:16]}{random.randint(10, 99)}"

                if not api_headers.get("x-csrf-token", ""):
                    r_cs = s.post(signup_url, headers=api_headers, json={}, timeout=12)
                    if r_cs.headers.get("x-csrf-token"):
                        api_headers["x-csrf-token"] = r_cs.headers.get("x-csrf-token")
                    else:
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "status": "Đổi IP",
                                "detail": "Không lấy được CSRF từ Roblox -> Đổi proxy...",
                            },
                        )
                        continue

                api_headers.pop("x-bound-auth-token", None)
                signup_payload = {
                    "username": username,
                    "password": password,
                    "birthday": birthday,
                    "gender": gender,
                    "isTosAgreementBoxChecked": True,
                    "agreementIds": [
                        "bcd1bb0e-5a98-4eb6-97e0-39170f27d032",
                        "5c8b04b1-0890-4fa3-8c95-355808945530",
                    ],
                    "secureAuthenticationIntent": _build_secure_auth_intent(s, api_headers),
                }

                r1 = s.post(signup_url, headers=api_headers, json=signup_payload, timeout=15)
                if r1.headers.get("x-csrf-token"):
                    api_headers["x-csrf-token"] = r1.headers.get("x-csrf-token")

                if r1.status_code == 200 and not r1.headers.get("rblx-challenge-id"):
                    ck = s.cookies.get(".ROBLOSECURITY", "")
                    if not ck:
                        m = re.search(
                            r"\.ROBLOSECURITY=([^;]+)",
                            r1.headers.get("set-cookie", ""),
                        )
                        if m:
                            ck = m.group(1)
                    if ck:
                        uid = str(r1.json().get("userId", ""))
                        with stats_lock:
                            self.stats["success"] += 1
                            cur = self.stats["success"]
                        self._record_success(wid, uid, username, password, ck, "Silent Pass")
                        self._record_silent(proxies, raw_proxy_url, px_ck, real_ua)
                        return cur < target_total

                if r1.status_code == 429:
                    with self._silent_lock:
                        if raw_proxy_url in self._silent_pool:
                            self._silent_pool[raw_proxy_url]["streak"] = 99
                    self._notify(
                        "on_status",
                        {
                            "wid": wid,
                            "status": "Đổi IP (429)",
                            "detail": "Proxy bị rate limit 429 -> Đổi IP...",
                        },
                    )
                    continue

                rej1 = _classify_signup_rej(r1, username, password)
                if rej1 == "fatal_password":
                    return False
                if rej1 in ("retry_password", "retry_username"):
                    continue

                c_id = r1.headers.get("rblx-challenge-id", "")
                c_id_ts = time.time()
                c_type = r1.headers.get("rblx-challenge-type", "")
                mb64 = r1.headers.get("rblx-challenge-metadata", "")
                meta = json.loads(base64.b64decode(mb64)) if mb64 else {}

                if c_type == "rostile" and c_id:
                    hold_ms, r_body = px_cdp.fetch_rostile(
                        s, api_headers, rostile_verify_url, c_id
                    )
                    self._notify(
                        "on_status",
                        {
                            "wid": wid,
                            "status": "Xác thực Rostile",
                            "detail": f"Đang giữ ({hold_ms}ms)...",
                        },
                    )
                    time.sleep(hold_ms / 1000.0)
                    r_ver = s.post(
                        rostile_verify_url,
                        headers=api_headers,
                        json=r_body,
                        timeout=12,
                    )
                    red_tok = (
                        r_ver.json().get("redemptionToken", "")
                        if r_ver.status_code == 200
                        else ""
                    )
                    if red_tok:
                        c_meta = json.dumps(
                            {"redemptionToken": red_tok},
                            separators=(",", ":"),
                        )
                        r_cont = s.post(
                            cont_url,
                            headers=api_headers,
                            json={
                                "challengeId": c_id,
                                "challengeType": "rostile",
                                "challengeMetadata": c_meta,
                            },
                            timeout=12,
                        )
                        if r_cont.status_code == 200:
                            api_headers.update(
                                {
                                    "rblx-challenge-id": c_id,
                                    "rblx-challenge-type": "rostile",
                                    "rblx-challenge-metadata": base64.b64encode(
                                        c_meta.encode("utf-8")
                                    ).decode("utf-8"),
                                }
                            )
                            r_fin = s.post(
                                signup_url,
                                headers=api_headers,
                                json=signup_payload,
                                timeout=15,
                            )
                            if r_fin.status_code == 200:
                                ck = s.cookies.get(".ROBLOSECURITY", "")
                                if not ck:
                                    m = re.search(
                                        r"\.ROBLOSECURITY=([^;]+)",
                                        r_fin.headers.get("set-cookie", ""),
                                    )
                                    if m:
                                        ck = m.group(1)
                                if ck:
                                    uid = str(r_fin.json().get("userId", ""))
                                    with stats_lock:
                                        self.stats["success"] += 1
                                        cur = self.stats["success"]
                                    self._record_success(
                                        wid, uid, username, password, ck, "Rostile"
                                    )
                                    self._record_silent(proxies, raw_proxy_url, px_ck, real_ua)
                                    return cur < target_total

                elif c_type == "captchav2" and c_id:
                    cap_hdrs = dict(api_headers)
                    cap_hdrs.pop("x-bound-auth-token", None)
                    self._notify(
                        "on_status",
                        {
                            "wid": wid,
                            "status": "Giải CaptchaV2",
                            "detail": "Đang kiểm tra /v2/captcha...",
                        },
                    )
                    r_v2 = s.post(
                        v2_captcha_url,
                        headers=cap_hdrs,
                        json={"challenge_id": c_id},
                        timeout=12,
                    )
                    if r_v2.headers.get("x-csrf-token"):
                        cap_hdrs["x-csrf-token"] = r_v2.headers.get("x-csrf-token")
                        api_headers["x-csrf-token"] = r_v2.headers.get("x-csrf-token")

                    cont_in_br = False
                    px_cookies = {}
                    real_ua_out = ""
                    solve_mode = "CaptchaV2 Silent"
                    fail_hint = f"v2/captcha HTTP {r_v2.status_code}"

                    if r_v2.status_code == 200 and r_v2.json().get("redemption_token"):
                        red_tok = r_v2.json()["redemption_token"]
                    else:
                        red_tok = ""
                        px_raw = ""
                        if (
                            r_v2.headers.get("content-type", "").startswith(
                                "application/json"
                            )
                        ):
                            try:
                                px_raw = r_v2.json().get("blockScript", "") or ""
                            except Exception as exc:
                                _log.warning("r_v2 json parse failed: %s", exc)
                                px_raw = ""
                        if not px_raw:
                            px_raw = r_v2.text
                        px_meta = px_cdp.extract_px_params(px_raw)
                        if not px_meta.get("appId"):
                            px_meta["appId"] = self.config.get("px_app_id", "PXbf8PROpW")
                        if not px_meta.get("jsClientSrc"):
                            px_meta["jsClientSrc"] = self.config.get("px_main_js", "")
                        if not px_meta.get("blockScript"):
                            px_meta["blockScript"] = self.config.get("px_captcha_js", "")

                        def _refresh_reg_cid(
                            s=s,
                            api_headers=api_headers,
                            cap_hdrs=cap_hdrs,
                            signup_payload=signup_payload,
                            c_id=c_id,
                            meta=meta,
                        ):
                            hk = dict(api_headers)
                            for k_rm in (
                                "rblx-challenge-id",
                                "rblx-challenge-type",
                                "rblx-challenge-metadata",
                                "x-bound-auth-token",
                            ):
                                hk.pop(k_rm, None)
                            rr = s.post(signup_url, headers=hk, json=signup_payload, timeout=15)
                            nc = rr.headers.get("x-csrf-token")
                            if nc:
                                hk["x-csrf-token"] = nc
                                api_headers["x-csrf-token"] = nc
                                cap_hdrs["x-csrf-token"] = nc
                            if rr.headers.get("rblx-challenge-id"):
                                c_id_new = rr.headers.get("rblx-challenge-id")
                                mb64_new = rr.headers.get("rblx-challenge-metadata", "")
                                meta_new = (
                                    json.loads(base64.b64decode(mb64_new)) if mb64_new else {}
                                )
                                return c_id_new, meta_new.get("unifiedCaptchaId", "")
                            return c_id, meta.get("unifiedCaptchaId", "")

                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "status": "Vượt PX Browser",
                                "detail": "Đang giữ nút xác minh...",
                            },
                        )
                        rv = px_cdp.solve_px_via_camoufox(
                            wid=wid,
                            slot_queue=self._px_slot_queue,
                            stop_event=self.stop_event,
                            launch_lock=self._chrome_launch_lock,
                            px_meta=px_meta,
                            raw_proxy_url=raw_proxy_url,
                            ua=ua,
                            c_id=c_id,
                            csrf_token=api_headers.get("x-csrf-token", ""),
                            session_cookies=s.cookies.get_dict(),
                            unified_captcha_id=meta.get("unifiedCaptchaId", ""),
                            c_id_created_ts=c_id_ts,
                            show_browser=show_b,
                            refresh_challenge_cb=_refresh_reg_cid,
                            px_shell_js=px_shell_js,
                        )
                        px_cookies = rv.get("px_cookies") or {}
                        real_ua_out = rv.get("real_ua") or ""
                        if real_ua_out:
                            ua = real_ua_out.replace("HeadlessChrome/", "Chrome/")
                            m_ver = re.search(r"Chrome/(\d+)", ua)
                            maj = m_ver.group(1) if m_ver else maj_ua
                            ch_ua = f'"Chromium";v="{maj}", "Not.A/Brand";v="24", "Google Chrome";v="{maj}"'
                            api_headers["user-agent"] = ua
                            api_headers["sec-ch-ua"] = ch_ua
                            cap_hdrs["user-agent"] = ua
                            cap_hdrs["sec-ch-ua"] = ch_ua

                        if px_cookies.get("_px3"):
                            for kn, kv in px_cookies.items():
                                if kv:
                                    s.cookies.set(kn, str(kv), domain=".roblox.com")
                            px3 = px_cookies["_px3"]
                            s.cookies.set("_px3", px3, domain=".roblox.com")
                            if px_cookies.get("vid") and not px_cookies.get("_pxvid"):
                                s.cookies.set("_pxvid", px_cookies["vid"], domain=".roblox.com")

                            br_red = rv.get("redemption_token", "")
                            if br_red:
                                red_tok = br_red
                                cont_in_br = bool(rv.get("cont_ok", False))
                            else:
                                c_id = rv.get("c_id") or c_id
                                new_csrf = rv.get("csrf_token") or ""
                                if new_csrf:
                                    api_headers["x-csrf-token"] = new_csrf
                                    cap_hdrs["x-csrf-token"] = new_csrf
                                time.sleep(0.3)
                                cap_hdrs["cache-control"] = "no-cache, no-store, must-revalidate"
                                cap_hdrs["pragma"] = "no-cache"
                                r2 = s.post(
                                    v2_captcha_url,
                                    headers=cap_hdrs,
                                    json={"challenge_id": c_id},
                                    timeout=12,
                                )
                                if r2.headers.get("x-csrf-token"):
                                    nc = r2.headers.get("x-csrf-token")
                                    api_headers["x-csrf-token"] = nc
                                    cap_hdrs["x-csrf-token"] = nc
                                    r2 = s.post(
                                        v2_captcha_url,
                                        headers=cap_hdrs,
                                        json={"challenge_id": c_id},
                                        timeout=12,
                                    )
                                if r2.status_code == 200 and r2.json().get("redemption_token"):
                                    red_tok = r2.json()["redemption_token"]
                                elif r2.status_code == 404:
                                    fail_hint = "v2/captcha HTTP 404"
                                else:
                                    fail_hint = f"v2/captcha HTTP {r2.status_code}"
                            solve_mode = "PX Bypass"
                        else:
                            fail_hint = "Chưa vượt được PX Browser"

                    if red_tok:
                        cdict = {"redemptionToken": red_tok}
                        if meta.get("unifiedCaptchaId"):
                            cdict["unifiedCaptchaId"] = meta["unifiedCaptchaId"]
                        cmeta = json.dumps(cdict, separators=(",", ":"))
                        ch_meta_hdr = base64.b64encode(cmeta.encode("utf-8")).decode("utf-8")
                        ch_id_hdr = c_id
                        cont_ok = cont_in_br
                        if not cont_ok:
                            r_cont = s.post(
                                cont_url,
                                headers=api_headers,
                                json={
                                    "challengeId": c_id,
                                    "challengeType": "captchav2",
                                    "challengeMetadata": cmeta,
                                },
                                timeout=12,
                            )
                            cont_ok = r_cont.status_code == 200
                            if not cont_ok:
                                fail_hint = f"Continue HTTP {r_cont.status_code}"

                        if cont_ok:
                            api_headers.update(
                                {
                                    "rblx-challenge-id": ch_id_hdr,
                                    "rblx-challenge-type": "captchav2",
                                    "rblx-challenge-metadata": ch_meta_hdr,
                                }
                            )
                            r_fin = s.post(
                                signup_url,
                                headers=api_headers,
                                json=signup_payload,
                                timeout=15,
                            )
                            if r_fin.status_code == 200:
                                ck = s.cookies.get(".ROBLOSECURITY", "")
                                if not ck:
                                    m = re.search(
                                        r"\.ROBLOSECURITY=([^;]+)",
                                        r_fin.headers.get("set-cookie", ""),
                                    )
                                    if m:
                                        ck = m.group(1)
                                if ck:
                                    uid = str(r_fin.json().get("userId", ""))
                                    with stats_lock:
                                        self.stats["success"] += 1
                                        cur = self.stats["success"]
                                    self._record_success(
                                        wid, uid, username, password, ck, solve_mode
                                    )
                                    saved_px = {
                                        k: px_cookies[k]
                                        for k in ("_px3", "_pxvid", "_pxhd", "pxcts")
                                        if px_cookies.get(k)
                                    }
                                    self._record_silent(
                                        proxies,
                                        raw_proxy_url,
                                        saved_px or px_ck,
                                        real_ua_out or real_ua,
                                    )
                                    return cur < target_total
                            rej_fin = _classify_signup_rej(r_fin, username, password)
                            if rej_fin == "fatal_password":
                                return False
                            fail_hint = f"Signup final HTTP {r_fin.status_code}"
                    else:
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "status": f"Gặp thử thách {c_type or r1.status_code} (đổi IP)",
                                "detail": fail_hint,
                            },
                        )
                        continue
                else:
                    self._notify(
                        "on_status",
                        {
                            "wid": wid,
                            "status": f"Gặp thử thách {c_type or r1.status_code} (đổi IP)",
                            "detail": f"Signup HTTP {r1.status_code} -> Đổi IP...",
                        },
                    )
            except Exception as ex:
                self._notify(
                    "on_status",
                    {
                        "wid": wid,
                        "status": "Lỗi Proxy/Mạng",
                        "detail": f"{str(ex)[:60]} -> Thử lại...",
                    },
                )
        return False

    def _worker_loop(self, wid, target_total):
        while not self.stop_event.is_set() and self.lic.is_active():
            with stats_lock:
                if self.stats["success"] >= target_total:
                    break
                self.stats["active"] += 1
            try:
                cont = self._run_one(wid, target_total)
                if not cont:
                    break
            finally:
                with stats_lock:
                    self.stats["active"] = max(0, self.stats["active"] - 1)
            if not self.stop_event.is_set():
                with stats_lock:
                    self.stats["retried"] += 1
        self._notify("on_idle", {"wid": wid})

    def start_batch(self):
        px_cdp.cleanup_orphan_jg_chromes()
        px_cdp.prewarm_px_js_cache(self.config.get("px_main_js", ""))
        is_vis = bool(self.config.get("show_browser", False))

        def _pw(host_obj, dly):
            if dly > 0:
                time.sleep(dly)
            if not self.stop_event.is_set() and not is_vis:
                try:
                    host_obj.ensure_browser()
                except Exception as exc:
                    _log.warning("ensure_browser failed: %s", exc)

        for idx_h, h in enumerate(self._px_hosts):
            threading.Thread(
                target=_pw,
                args=(h, idx_h * 0.25),
                daemon=True,
            ).start()

        def _refresh_api_loop():
            while not self.stop_event.wait(45.0):
                try:
                    fresh = proxy_core.resolve_customer_proxies(self.config)
                    if fresh:
                        self.proxies_list = fresh
                except Exception as exc:
                    _log.warning("resolve_customer_proxies failed: %s", exc)

        if any(proxy_core.is_proxy_api_url(x) for x in self.proxies_list):
            threading.Thread(target=_refresh_api_loop, daemon=True).start()

        target = self.stats["target"]
        workers = []
        for wid in range(1, self.threads_cnt + 1):
            w = threading.Thread(
                target=self._worker_loop,
                args=(wid, target),
                daemon=True,
            )
            w.start()
            workers.append(w)
            time.sleep(0.15)

        while not self.stop_event.is_set() and any(w.is_alive() for w in workers):
            for w in workers:
                w.join(timeout=6.0)
        self.close_all_browsers()
        self._notify("on_finished", self.stats)
