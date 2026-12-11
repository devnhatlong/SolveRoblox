"""Account parsing, pruning, PoW solving, and Roblox game-join orchestration engine."""

import base64
import json
import logging
import os
import queue
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from curl_cffi import requests

import proxy_core
import px_cdp
from paths_cfg import ACC_FILE, OUT_JOIN_DEAD, OUT_JOIN_FAILED, OUT_JOIN_OK

_log = logging.getLogger(__name__)

try:
    import gmpy2

    HAS_GMPY2 = True
except Exception as exc:
    _log.debug("gmpy2 unavailable: %s", exc)
    HAS_GMPY2 = False

try:
    requests.Session(impersonate="chrome152")
    _IMPERSONATE = "chrome152"
    _CHROME_MAJ = "152"
except Exception as exc:
    _log.debug("chrome152 impersonate unavailable, using chrome131: %s", exc)
    _IMPERSONATE = "chrome131"
    _CHROME_MAJ = "131"

_DEFAULT_UA = (
    f"Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    f"AppleWebKit/537.36 (KHTML, like Gecko) "
    f"Chrome/{_CHROME_MAJ}.0.0.0 Safari/537.36"
)

file_lock = threading.RLock()
stats_lock = threading.RLock()


def _format_acc_out(
    username: str, password: str, cookie: str, raw_line: str = ""
) -> str:
    u = (username or "").strip()
    p = (password or "").strip()
    c = (cookie or "").strip()
    if u and p and c:
        return f"{u}:{p}:{c}"
    if u and c:
        return f"{u}:{c}"
    if c:
        return c
    clean = (raw_line or "").strip()
    if " | " in clean:
        return clean.split(" | ", 1)[0].strip()
    return clean


def parse_account_line(raw_line: str) -> tuple[str, str, str, str]:
    s = (raw_line or "").replace("\ufeff", "").strip().strip('"').strip("'")
    if not s or s.startswith("#"):
        return ("", "", "", "")

    left_p, right_p = s, ""
    if " | " in s:
        left_p, right_p = s.split(" | ", 1)

    marker = "_|WARNING:-DO-NOT-SHARE-THIS."
    if marker in left_p:
        s = left_p.strip()
    s = re.sub(r"\.ROBLOSECURITY\s*=\s*", "", s, flags=re.I).strip()

    idx = s.find(marker)
    if idx != -1:
        tail = s[idx:].strip()
        m_ck = re.match(
            r"^(_\|WARNING:-DO-NOT-SHARE-THIS\.[^\s:;|\"']+(?:\|(?:_\|)?[^\s:;|\"']{40,})?)",
            tail,
        )
        cookie = (
            m_ck.group(1).strip().strip(";")
            if m_ck
            else tail.split(";")[0].strip()
        )
        after = tail[len(cookie):].lstrip(":|;\t ").strip() if m_ck else ""
        prefix = s[:idx].rstrip(":|;\t ").strip()
        meta_src = prefix or after or right_p
        if meta_src:
            sep_re = r"[:|\t;]+" if re.search(r"[:|\t;]", meta_src) else r"\s+"
            parts = [
                p.strip()
                for p in re.split(sep_re, meta_src, maxsplit=1)
                if p.strip()
            ]
            if len(parts) == 2:
                return (parts[0], parts[1], cookie, s)
            if len(parts) == 1:
                return (parts[0], "", cookie, s)
        return ("", "", cookie, s)

    for sep in (":", "|", "\t", ";"):
        if sep in s:
            parts = [p.strip() for p in s.split(sep, 2) if p.strip()]
            if len(parts) == 3:
                return (parts[0], parts[1], parts[2], s)
            if len(parts) == 2:
                if len(parts[1]) > 45 and " " not in parts[1]:
                    return (parts[0], "", parts[1], s)
                return (parts[0], parts[1], "", s)

    if len(s) > 20:
        return ("", "", s, s)
    return ("", "", "", "")


def load_done_keys() -> set[str]:
    done: set[str] = set()
    if not os.path.exists(OUT_JOIN_OK):
        return done
    try:
        with open(OUT_JOIN_OK, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                u, _, c, _ = parse_account_line(line)
                if u:
                    done.add(u.lower())
                if c:
                    done.add(c)
    except Exception as exc:
        _log.warning("load_done_keys failed for %s: %s", OUT_JOIN_OK, exc)
    return done


def load_dead_keys() -> set[str]:
    dead: set[str] = set()
    if not os.path.exists(OUT_JOIN_DEAD):
        return dead
    try:
        with open(OUT_JOIN_DEAD, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                u, _, c, _ = parse_account_line(line)
                if u:
                    dead.add(u.lower())
                if c:
                    dead.add(c)
    except Exception as exc:
        _log.warning("load_dead_keys failed for %s: %s", OUT_JOIN_DEAD, exc)
    return dead


def collect_done_prune_keys() -> tuple[set[str], set[str], set[str]]:
    users: set[str] = set()
    cookies: set[str] = set()
    raws: set[str] = set()
    for fn in (OUT_JOIN_OK, OUT_JOIN_DEAD):
        if not os.path.exists(fn):
            continue
        try:
            with open(fn, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    u, _, ck, raw = parse_account_line(ln)
                    if u:
                        users.add(u.lower())
                    if ck:
                        cookies.add(ck)
                    if raw:
                        raws.add(raw)
        except Exception as exc:
            _log.warning("collect_done_prune_keys failed for %s: %s", fn, exc)

    if os.path.exists(OUT_JOIN_FAILED):
        try:
            with open(OUT_JOIN_FAILED, "r", encoding="utf-8", errors="ignore") as f:
                for ln in f:
                    s_ln = ln.strip()
                    if " | " not in s_ln:
                        continue
                    raw_part, reason = s_ln.rsplit(" | ", 1)
                    rl = reason.lower()
                    if any(
                        k in rl
                        for k in (
                            "moderated",
                            "cookie dead",
                            "incorrect username",
                            "locked",
                        )
                    ):
                        u, _, ck, raw = parse_account_line(raw_part)
                        if u:
                            users.add(u.lower())
                        if ck:
                            cookies.add(ck)
                        if raw:
                            raws.add(raw)
        except Exception as exc:
            _log.warning(
                "collect_done_prune_keys failed for %s: %s", OUT_JOIN_FAILED, exc
            )

    return (users, cookies, raws)


def prune_acc_file_keys(
    acc_path: str, rm_users: set[str], rm_cookies: set[str], rm_raws: set[str]
) -> int:
    if (
        not acc_path
        or not os.path.exists(acc_path)
        or not (rm_users or rm_cookies or rm_raws)
    ):
        return 0
    tmp_path = acc_path + ".tmp"
    removed = 0
    try:
        with file_lock:
            with open(acc_path, "r", encoding="utf-8", errors="ignore") as rf:
                cur_lines = rf.readlines()
            kept = []
            for ln in cur_lines:
                s_ln = ln.strip()
                if not s_ln or s_ln.startswith("#"):
                    kept.append(ln)
                    continue
                u, _, ck, raw = parse_account_line(s_ln)
                if (
                    (u and u.lower() in rm_users)
                    or (ck and ck in rm_cookies)
                    or (raw and raw in rm_raws)
                ):
                    removed += 1
                else:
                    kept.append(ln if ln.endswith("\n") else ln + "\n")
            if removed > 0:
                with open(tmp_path, "w", encoding="utf-8") as wf:
                    wf.writelines(kept)
                    wf.flush()
                os.replace(tmp_path, acc_path)
    except Exception as exc:
        _log.warning("prune_acc_file_keys failed for %s: %s", acc_path, exc)
        try:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
        except Exception as rm_exc:
            _log.warning("failed removing tmp file %s: %s", tmp_path, rm_exc)
    return removed


def prune_done_from_acc(
    acc_path: str = ACC_FILE,
    rm_users: set[str] | None = None,
    rm_cookies: set[str] | None = None,
    rm_raws: set[str] | None = None,
) -> int:
    if rm_users is None and rm_cookies is None and rm_raws is None:
        rm_users, rm_cookies, rm_raws = collect_done_prune_keys()
    return prune_acc_file_keys(
        acc_path, rm_users or set(), rm_cookies or set(), rm_raws or set()
    )


def recycle_failed_into_acc(
    acc_path: str = ACC_FILE, failed_path: str = OUT_JOIN_FAILED
) -> int:
    if not failed_path or not os.path.exists(failed_path):
        return 0
    done_keys = load_done_keys()
    dead_keys = load_dead_keys()
    recycled: list[str] = []
    try:
        with file_lock:
            with open(failed_path, "r", encoding="utf-8", errors="ignore") as ff:
                failed_lines = ff.readlines()
            if not any(ln.strip() for ln in failed_lines):
                return 0

            cur_lines: list[str] = []
            seen: set[str] = set()
            if acc_path and os.path.exists(acc_path):
                with open(acc_path, "r", encoding="utf-8", errors="ignore") as af:
                    cur_lines = af.readlines()
                for ln in cur_lines:
                    s_ln = ln.strip()
                    if not s_ln or s_ln.startswith("#"):
                        continue
                    u, _, c, raw = parse_account_line(s_ln)
                    if u:
                        seen.add(u.lower())
                    if c:
                        seen.add(c)
                    if raw:
                        seen.add(raw)

            for ln in failed_lines:
                s_ln = ln.strip()
                if not s_ln:
                    continue
                if " | " in s_ln:
                    raw_part, reason = s_ln.rsplit(" | ", 1)
                    rl = reason.lower()
                    if any(
                        k in rl
                        for k in (
                            "moderated",
                            "cookie dead",
                            "locked",
                            "incorrect username",
                        )
                    ):
                        continue
                    s_ln = raw_part.strip()
                u, p, c, raw = parse_account_line(s_ln)
                if not (u or c):
                    continue
                if (u and (u.lower() in done_keys or u.lower() in dead_keys)) or (
                    c and (c in done_keys or c in dead_keys)
                ):
                    continue
                key = (u.lower() if u else "") or c or raw
                if key in seen:
                    continue
                seen.add(key)
                recycled.append(_format_acc_out(u, p, c, raw))

            if recycled and acc_path:
                tmp_acc = acc_path + ".tmp"
                with open(tmp_acc, "w", encoding="utf-8") as wf:
                    for item in cur_lines:
                        wf.write(item if item.endswith("\n") else item + "\n")
                    for item in recycled:
                        wf.write(item + "\n")
                    wf.flush()
                os.replace(tmp_acc, acc_path)

            tmp_fail = failed_path + ".tmp"
            with open(tmp_fail, "w", encoding="utf-8") as wf:
                wf.write("")
                wf.flush()
            os.replace(tmp_fail, failed_path)
    except Exception as exc:
        _log.warning("recycle_failed_into_acc failed for %s: %s", failed_path, exc)
    return len(recycled)


def load_accounts(
    path: str = ACC_FILE, skip_done: bool = True
) -> list[tuple[str, str, str, str]]:
    out: list[tuple[str, str, str, str]] = []
    seen: set[str] = set()
    done_keys = (load_done_keys() | load_dead_keys()) if skip_done else set()
    if not path or not os.path.exists(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                u, p, c, raw = parse_account_line(line)
                if not (u or c):
                    continue
                if skip_done and (
                    (u and u.lower() in done_keys) or (c and c in done_keys)
                ):
                    continue
                key = (u.lower() if u else "") or c or raw
                if key in seen:
                    continue
                seen.add(key)
                out.append((u, p, c, raw))
    except Exception as exc:
        _log.warning("load_accounts failed for %s: %s", path, exc)
    return out


def solve_pow_puzzle(artifacts: dict) -> str:
    n_str = str(artifacts.get("N", "0"))
    a_str = str(artifacts.get("A", "0"))
    t_val = int(artifacts.get("T", 0))
    if t_val <= 0 or t_val > 1500000:
        return ""
    n_val = int(n_str)
    if HAS_GMPY2:
        exp = gmpy2.mpz(2) ** t_val
        return str(gmpy2.powmod(gmpy2.mpz(a_str), exp, gmpy2.mpz(n_val)))
    cur = int(a_str) % n_val
    for _ in range(t_val):
        cur = (cur * cur) % n_val
    return str(cur)


class CustomerJoinEngine:
    def __init__(
        self,
        config: dict,
        accounts: list[tuple[str, str, str, str]],
        proxies_list: list[str],
        license_session,
        ui_callbacks: dict | None = None,
    ):
        self.config = config
        self.accounts = accounts
        self.proxies_list = proxies_list
        self.lic = license_session
        self.ui_callbacks = ui_callbacks or {}
        self.stop_event = threading.Event()
        self._chrome_launch_lock = threading.Lock()
        self._silent_lock = threading.Lock()
        self._silent_pool: dict[str, dict] = {}
        self._dead_sessions: set[str] = set()
        self._written_ok: set[str] = set()
        self._last_px_ctx: dict[str, dict] = {}
        self._prune_lock = threading.Lock()
        self._prune_users: set[str] = set()
        self._prune_cookies: set[str] = set()
        self._prune_raws: set[str] = set()
        self._last_prune_ts = 0.0
        self.stats = {
            "total": len(accounts),
            "processed": 0,
            "ok": 0,
            "dead": 0,
            "failed": 0,
        }
        cap_th = min(
            self.lic.max_threads, int(self.config.get("join_threads", 25))
        )
        self.threads_cnt = max(1, min(cap_th, 50, len(accounts) or 1))
        max_px_cfg = max(1, min(int(self.config.get("join_max_px", 12)), 12))
        self.max_px = min(self.threads_cnt, max_px_cfg)
        n_hosts = max(1, (self.max_px + 3) // 4)
        self._px_hosts = [
            px_cdp.PersistentCamoufoxHost(sid) for sid in range(n_hosts)
        ]
        self._px_slots = []
        self._px_slot_queue: queue.Queue = queue.Queue()
        for sid in range(self.max_px):
            slot = px_cdp.PersistentCamoufoxSlot(
                sid, host=self._px_hosts[sid // 4]
            )
            self._px_slots.append(slot)
            self._px_slot_queue.put(slot)

    def _notify(self, key: str, payload: dict) -> None:
        cb = self.ui_callbacks.get(key)
        if cb:
            try:
                cb(payload)
            except Exception as exc:
                _log.warning("ui callback %s failed: %s", key, exc)

    def stop(self) -> None:
        self.stop_event.set()
        self._flush_acc_pruning(force=True)
        threading.Thread(target=self.close_all_browsers, daemon=True).start()

    def close_all_browsers(self) -> None:
        for slot in self._px_slots:
            try:
                slot.close_all()
            except Exception as exc:
                _log.warning("slot.close_all failed: %s", exc)
        for h in self._px_hosts:
            try:
                h.reset_browser()
            except Exception as exc:
                _log.warning("host.reset_browser failed: %s", exc)

    def _append_file(self, path: str, text: str) -> None:
        with file_lock:
            with open(path, "a", encoding="utf-8") as f:
                f.write(text + "\n")

    def _mark_acc_pruned(
        self, raw_line: str, cookie: str = "", username: str = ""
    ) -> None:
        if not self.config.get("prune_acc", True):
            return
        with self._prune_lock:
            if raw_line:
                self._prune_raws.add(raw_line)
            if cookie:
                self._prune_cookies.add(cookie.strip())
            if username:
                u_clean = username.strip().lower()
                if u_clean:
                    self._prune_users.add(u_clean)
            if time.time() - self._last_prune_ts >= 0.25:
                self._flush_acc_pruning_locked()

    def _flush_acc_pruning(self, force: bool = False) -> None:
        with self._prune_lock:
            if not (
                self._prune_users or self._prune_cookies or self._prune_raws
            ):
                return
            if not force and (time.time() - self._last_prune_ts < 0.25):
                return
            self._flush_acc_pruning_locked()

    def _flush_acc_pruning_locked(self) -> None:
        rm_u = set(self._prune_users)
        rm_c = set(self._prune_cookies)
        rm_r = set(self._prune_raws)
        self._prune_users.clear()
        self._prune_cookies.clear()
        self._prune_raws.clear()
        self._last_prune_ts = time.time()
        if rm_u or rm_c or rm_r:
            prune_acc_file_keys(ACC_FILE, rm_u, rm_c, rm_r)

    def _pick_proxy(
        self, wid: int, attempt: int
    ) -> tuple[dict | None, str | None, dict | None, str]:
        if not self.proxies_list:
            return (None, None, None, "")
        cc = self.config.get("proxy_country", "ALL")
        now_t = time.time()
        with self._silent_lock:
            cands = [
                p
                for p in self._silent_pool.values()
                if p.get("uses", 0) < 5 and (now_t - p.get("last", 0)) >= 2.0
            ]
            if cands:
                picked = min(
                    cands, key=lambda x: (x.get("uses", 0), x.get("last", 0))
                )
                picked["uses"] += 1
                picked["last"] = now_t
                return (
                    picked["proxies"],
                    picked["raw"],
                    picked.get("px_cookies"),
                    picked.get("real_ua", ""),
                )
        pool = self.proxies_list
        off = (wid * 13 + attempt * 29 + random.randint(0, 100)) % len(pool)
        raw = pool[off]
        p_dict = proxy_core.format_proxy(raw, country_code=cc)
        p_url = p_dict["http"] if p_dict else ""
        return (p_dict, p_url, None, "")

    def _record_silent_ip(
        self,
        proxies: dict | None,
        raw_url: str | None,
        px_cookies: dict | None = None,
        real_ua: str = "",
    ) -> None:
        if not proxies or not raw_url:
            return
        now_t = time.time()
        with self._silent_lock:
            if raw_url not in self._silent_pool and len(self._silent_pool) >= 60:
                oldest = min(
                    self._silent_pool,
                    key=lambda k: self._silent_pool[k].get("last", 0),
                )
                del self._silent_pool[oldest]
            self._silent_pool[raw_url] = {
                "proxies": proxies,
                "raw": raw_url,
                "last": now_t,
                "uses": 1,
                "added": now_t,
                "px_cookies": px_cookies,
                "real_ua": real_ua,
            }

    def _relogin_pure_api(
        self, s, username: str, password: str, ua: str, timeout: int
    ) -> tuple[str, str, str, bool]:
        try:
            login_url = self.lic.get_core("auth_login_url")
            cont_url = self.lic.get_core("challenge_continue_url")
            pow_url = self.lic.get_core("pow_puzzle_url")
            hdrs = {
                "user-agent": ua,
                "content-type": "application/json;charset=UTF-8",
                "origin": "https://www.roblox.com",
                "referer": "https://www.roblox.com/login",
                "accept": "application/json, text/plain, */*",
            }
            payload = {
                "ctype": "Username",
                "cvalue": username,
                "password": password,
            }
            r_log = None
            for _ in range(2):
                r_log = s.post(
                    login_url, headers=hdrs, json=payload, timeout=timeout
                )
                if (
                    r_log.status_code == 403
                    and "x-csrf-token" in r_log.headers
                    and not r_log.headers.get("rblx-challenge-id")
                ):
                    hdrs["x-csrf-token"] = r_log.headers["x-csrf-token"]
                    continue
                break

            if r_log.status_code == 200:
                ck = r_log.cookies.get(".ROBLOSECURITY", "")
                if not ck:
                    m = re.search(
                        r"\.ROBLOSECURITY=([^;]+)",
                        r_log.headers.get("set-cookie", ""),
                    )
                    ck = m.group(1) if m else ""
                uid_out = str(r_log.json().get("user", {}).get("id", ""))
                return (ck, uid_out, "ReLogin OK", False)

            ct = (r_log.headers.get("rblx-challenge-type", "") or "").lower()
            cid = r_log.headers.get("rblx-challenge-id", "")
            mb64 = r_log.headers.get("rblx-challenge-metadata", "")

            if ct == "proofofwork" and cid and mb64:
                meta = json.loads(base64.b64decode(mb64).decode("utf-8"))
                sess_id = meta.get("sessionId")
                r_pz = s.get(
                    f"{pow_url}?sessionID={sess_id}",
                    headers=hdrs,
                    timeout=timeout,
                )
                if r_pz.status_code != 200:
                    return ("", "", f"PoW HTTP {r_pz.status_code}", False)
                art_raw = r_pz.json().get("artifacts", "{}")
                art = (
                    json.loads(art_raw)
                    if isinstance(art_raw, str)
                    else art_raw
                )
                sol = solve_pow_puzzle(art)
                if not sol:
                    return ("", "", "PoW timeout", False)
                r_pver = s.post(
                    pow_url,
                    headers=hdrs,
                    json={"sessionID": sess_id, "solution": sol},
                    timeout=timeout,
                )
                if r_pver.status_code != 200 or not r_pver.json().get(
                    "answerCorrect"
                ):
                    return ("", "", f"PoW submit {r_pver.status_code}", False)
                red_tok = r_pver.json().get("redemptionToken", "")
                cont_meta = json.dumps(
                    {"sessionId": sess_id, "redemptionToken": red_tok},
                    separators=(",", ":"),
                )
                r_cont = s.post(
                    cont_url,
                    headers=hdrs,
                    json={
                        "challengeId": cid,
                        "challengeType": "proofofwork",
                        "challengeMetadata": cont_meta,
                    },
                    timeout=timeout,
                )
                if r_cont.status_code == 200:
                    hdrs.update(
                        {
                            "rblx-challenge-id": cid,
                            "rblx-challenge-type": "proofofwork",
                            "rblx-challenge-metadata": base64.b64encode(
                                cont_meta.encode("utf-8")
                            ).decode("utf-8"),
                        }
                    )
                    r_log = s.post(
                        f"{login_url}?urlLocale=en_us",
                        headers=hdrs,
                        json=payload,
                        timeout=timeout,
                    )
                    if r_log.status_code == 200:
                        ck = r_log.cookies.get(".ROBLOSECURITY", "")
                        if not ck:
                            m = re.search(
                                r"\.ROBLOSECURITY=([^;]+)",
                                r_log.headers.get("set-cookie", ""),
                            )
                            ck = m.group(1) if m else ""
                        uid_out = str(r_log.json().get("user", {}).get("id", ""))
                        return (ck, uid_out, "ReLogin OK", False)

            if "captcha" in ct or "captcha" in (r_log.text or "").lower():
                return ("", "", f"ReLogin dính Captcha ({ct or 'captcha'})", False)

            txt_l = (r_log.text or "").lower()
            if any(
                k in txt_l
                for k in ("incorrect username or password", "locked", "banned")
            ):
                return ("", "", "Sai mật khẩu hoặc acc bị khóa", True)

            return (
                "",
                "",
                f"ReLogin HTTP {r_log.status_code}: {(r_log.text or '')[:60]}",
                False,
            )
        except Exception as exc:
            _log.warning("_relogin_pure_api failed for %s: %s", username, exc)
            return ("", "", "ReLogin thất bại", False)

    def _post_gamejoin(
        self,
        s,
        join_headers: dict,
        join_payload: dict,
        timeout: int,
        target_job_id: str = "",
    ):
        ep = self.lic.get_core(
            "join_instance_url" if target_job_id else "join_url"
        )
        r = s.post(ep, headers=join_headers, json=join_payload, timeout=timeout)
        return r

    def _poll_join_ready(
        self,
        s,
        join_headers: dict,
        join_payload: dict,
        first_resp,
        timeout: int,
        target_job_id: str = "",
    ) -> tuple[int, dict]:
        try:
            data = first_resp.json()
        except Exception as exc:
            _log.warning("_poll_join_ready initial JSON parse failed: %s", exc)
            return (-1, {})
        st = data.get("status", -1)
        if data.get("joinScriptUrl") or (
            isinstance(data.get("joinScript"), dict)
            and data["joinScript"].get("authenticationTicket")
        ):
            return (st, data)
        deadline = time.time() + 12.0
        while (
            st in (0, 1, 6, 11)
            and time.time() < deadline
            and not self.stop_event.is_set()
        ):
            time.sleep(1.2)
            clean_hdr = {
                k: v
                for k, v in join_headers.items()
                if not k.lower().startswith("rblx-challenge-")
            }
            r_poll = self._post_gamejoin(
                s, clean_hdr, join_payload, timeout, target_job_id
            )
            if r_poll.status_code != 200:
                break
            try:
                data = r_poll.json()
            except Exception as exc:
                _log.warning("_poll_join_ready poll JSON parse failed: %s", exc)
                break
            st = data.get("status", -1)
            if data.get("joinScriptUrl") or (
                isinstance(data.get("joinScript"), dict)
                and data["joinScript"].get("authenticationTicket")
            ):
                break
        return (st, data)

    def _record_dead(
        self,
        wid: int,
        display_user: str,
        clean_out: str,
        raw_line: str,
        orig_cookie: str,
        reason: str,
        status_lbl: str = "DEAD",
    ) -> None:
        self._append_file(OUT_JOIN_DEAD, clean_out)
        self._mark_acc_pruned(raw_line, orig_cookie, display_user)
        with stats_lock:
            self.stats["processed"] += 1
            self.stats["dead"] += 1
        self._notify(
            "on_done",
            {
                "wid": wid,
                "user": display_user,
                "status": status_lbl,
                "reason": reason,
                "stats": dict(self.stats),
            },
        )

    def process_account(
        self, wid: int, acc_tuple: tuple[str, str, str, str]
    ) -> None:
        username, password, cookie, raw_line = acc_tuple
        orig_cookie = cookie
        display_user = username or (
            f"Cookie-{cookie[-8:]}" if cookie else "?"
        )
        place_id = int(
            self.config.get("join_place_id", 606431901) or 606431901
        )
        target_job_id = str(self.config.get("join_job_id", "") or "").strip()
        timeout = max(5, int(self.config.get("join_timeout", 15)))
        max_retries = max(1, int(self.config.get("join_retries", 6)))
        show_b = bool(self.config.get("show_browser", False))

        users_auth_url = self.lic.get_core("users_auth_url")
        v2_captcha_url = self.lic.get_core("v2_captcha_url")
        cont_url = self.lic.get_core("challenge_continue_url")
        rostile_verify_url = self.lic.get_core("rostile_verify_url")
        pow_url = self.lic.get_core("pow_puzzle_url")

        last_err = "Hết lượt thử lại"
        is_dead = False
        relogin_fail_cnt = 0
        net_grace_left = 2
        init_grace_left = 2
        px_iframe_grace_left = 2
        px_shell_js = ""

        try:
            ok_lease, lease_msg, lease_data = self.lic.acquire_task_lease("join")
            if not ok_lease:
                last_err = lease_msg or last_err
                clean_out = _format_acc_out(username, password, cookie, raw_line)
                self._append_file(OUT_JOIN_FAILED, f"{clean_out} | {last_err}")
                with stats_lock:
                    self.stats["processed"] += 1
                    self.stats["failed"] += 1
                self._notify(
                    "on_done",
                    {
                        "wid": wid,
                        "user": display_user,
                        "status": "THAT BAI",
                        "reason": last_err,
                        "stats": dict(self.stats),
                    },
                )
                return
            if isinstance(lease_data, dict):
                px_shell_js = lease_data.get("px_shell_js", "")
        except Exception as ex:
            clean_out = _format_acc_out(username, password, cookie, raw_line)
            self._append_file(
                OUT_JOIN_FAILED, f"{clean_out} | {str(ex)[:80]}"
            )
            with stats_lock:
                self.stats["processed"] += 1
                self.stats["failed"] += 1
            self._notify(
                "on_done",
                {
                    "wid": wid,
                    "user": display_user,
                    "status": "THAT BAI",
                    "reason": str(ex)[:80],
                    "stats": dict(self.stats),
                },
            )
            return

        attempt = 0
        while (
            attempt < max_retries
            and not self.stop_event.is_set()
            and self.lic.is_active()
        ):
            attempt += 1
            proxies, raw_proxy_url, cached_px, cached_ua = self._pick_proxy(
                wid, attempt
            )
            ua = cached_ua or _DEFAULT_UA
            m_ver = re.search(r"Chrome/(\d+)", ua)
            maj = m_ver.group(1) if m_ver else _CHROME_MAJ
            ch_ua = (
                f'"Google Chrome";v="{maj}", '
                f'"Chromium";v="{maj}", '
                f'"Not_A Brand";v="24"'
            )
            headers = {
                "user-agent": ua,
                "accept": "application/json, text/plain, */*",
                "accept-language": "en-US,en;q=0.9",
                "origin": "https://www.roblox.com",
                "referer": f"https://www.roblox.com/games/{place_id}/",
                "sec-ch-ua": ch_ua,
                "sec-ch-ua-mobile": "?0",
                "sec-ch-ua-platform": '"Windows"',
                "sec-fetch-dest": "empty",
                "sec-fetch-mode": "cors",
                "sec-fetch-site": "same-site",
            }

            try:
                s = requests.Session(impersonate=_IMPERSONATE, proxies=proxies)
                if cookie:
                    s.cookies.set(
                        ".ROBLOSECURITY", cookie, domain=".roblox.com"
                    )
                s.cookies.set("rbx-ip2", "1", domain=".roblox.com")
                if isinstance(cached_px, dict):
                    for kn, kv in cached_px.items():
                        s.cookies.set(kn, kv, domain=".roblox.com")

                if not cookie and username and password:
                    self._notify(
                        "on_status",
                        {
                            "wid": wid,
                            "user": display_user,
                            "stage": "Đăng nhập",
                            "msg": "Đang lấy Cookie từ tk:mk...",
                        },
                    )
                    new_ck, uid, r_msg, term = self._relogin_pure_api(
                        s, username, password, ua, timeout
                    )
                    if new_ck:
                        cookie = new_ck
                        s.cookies.set(
                            ".ROBLOSECURITY", cookie, domain=".roblox.com"
                        )
                    else:
                        if term:
                            is_dead = True
                            last_err = r_msg
                            break
                        relogin_fail_cnt += 1
                        last_err = r_msg
                        continue

                self._notify(
                    "on_status",
                    {
                        "wid": wid,
                        "user": display_user,
                        "stage": f"Thử #{attempt}",
                        "msg": "Kiểm tra phiên đăng nhập...",
                    },
                )
                r_auth = s.get(users_auth_url, headers=headers, timeout=timeout)
                if r_auth.status_code == 401:
                    if username and password:
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "user": display_user,
                                "stage": "Cookie 401",
                                "msg": "Đang đăng nhập lại...",
                            },
                        )
                        new_ck, uid, r_msg, term = self._relogin_pure_api(
                            s, username, password, ua, timeout
                        )
                        if new_ck:
                            cookie = new_ck
                            s.cookies.set(
                                ".ROBLOSECURITY", cookie, domain=".roblox.com"
                            )
                            r_auth = s.get(
                                users_auth_url, headers=headers, timeout=timeout
                            )
                        else:
                            if term:
                                is_dead = True
                                last_err = r_msg
                                break
                            relogin_fail_cnt += 1
                            last_err = "Cookie 401 (đăng nhập lại thất bại)"
                            continue
                    else:
                        is_dead = True
                        last_err = "Cookie hết hạn (401)"
                        break

                if "moderated" in (r_auth.text or "").lower():
                    clean_out = _format_acc_out(
                        username, password, cookie, raw_line
                    )
                    self._record_dead(
                        wid,
                        display_user,
                        clean_out,
                        raw_line,
                        orig_cookie,
                        "Tài khoản bị khóa (Moderated)",
                        "MODERATED",
                    )
                    return

                if r_auth.status_code != 200:
                    last_err = f"Auth HTTP {r_auth.status_code}"
                    continue

                auth_json = r_auth.json()
                _ = str(auth_json.get("id", ""))
                display_user = auth_json.get("name") or display_user
                auth_csrf = r_auth.headers.get("x-csrf-token", "")

                join_headers = dict(headers)
                join_headers["content-type"] = "application/json;charset=UTF-8"
                if auth_csrf:
                    join_headers["x-csrf-token"] = auth_csrf

                attempt_uuid = (
                    f"{random.getrandbits(32):08x}-"
                    f"{random.getrandbits(16):04x}-"
                    f"4{random.getrandbits(12):03x}-"
                    f"{random.choice('89ab')}{random.getrandbits(12):03x}-"
                    f"{random.getrandbits(48):012x}"
                )
                join_payload: dict = {
                    "placeId": place_id,
                    "isTeleport": False,
                    "gameJoinAttemptId": attempt_uuid,
                }
                if target_job_id:
                    join_payload["gameId"] = target_job_id

                self._notify(
                    "on_status",
                    {
                        "wid": wid,
                        "user": display_user,
                        "stage": "Gửi JoinGame",
                        "msg": f"Place {place_id}...",
                    },
                )
                solve_mode = "Silent Join"
                px_cookies = cached_px if isinstance(cached_px, dict) else {}
                real_ua = ua

                for _ in range(4):
                    r_join = self._post_gamejoin(
                        s, join_headers, join_payload, timeout, target_job_id
                    )
                    if (
                        r_join.status_code == 403
                        and "x-csrf-token" in r_join.headers
                        and not any(
                            k.lower().startswith("rblx-challenge-")
                            for k in r_join.headers
                        )
                    ):
                        join_headers["x-csrf-token"] = r_join.headers[
                            "x-csrf-token"
                        ]
                        continue

                    if r_join.status_code == 200:
                        st_val, j_data = self._poll_join_ready(
                            s,
                            join_headers,
                            join_payload,
                            r_join,
                            timeout,
                            target_job_id,
                        )
                        job_out = str(j_data.get("jobId", "") or "")
                        msg_out = str(j_data.get("message", "") or "")
                        is_ok = bool(
                            j_data.get("joinScriptUrl")
                            or (
                                isinstance(j_data.get("joinScript"), dict)
                                and j_data["joinScript"].get(
                                    "authenticationTicket"
                                )
                            )
                        )
                        if is_ok:
                            if solve_mode in (
                                "Silent Join",
                                "CaptchaV2 Silent",
                                "PX CDP",
                            ):
                                self._record_silent_ip(
                                    proxies,
                                    raw_proxy_url,
                                    px_cookies=px_cookies,
                                    real_ua=real_ua,
                                )
                            clean_out = _format_acc_out(
                                username, password, cookie, raw_line
                            )
                            with stats_lock:
                                if clean_out not in self._written_ok:
                                    self._written_ok.add(clean_out)
                                    self._append_file(OUT_JOIN_OK, clean_out)
                                self.stats["processed"] += 1
                                self.stats["ok"] += 1
                            self._mark_acc_pruned(
                                raw_line, orig_cookie, display_user
                            )
                            self._notify(
                                "on_done",
                                {
                                    "wid": wid,
                                    "user": display_user,
                                    "status": f"OK ({solve_mode})",
                                    "reason": f"Job: {job_out[:16]}",
                                    "stats": dict(self.stats),
                                },
                            )
                            return
                        last_err = (
                            f"Chưa nhận vé (status={st_val}) {msg_out}".strip()
                        )
                        break

                    if r_join.status_code == 429:
                        last_err = "IP bị giới hạn (429)"
                        break

                    txt_j = (r_join.text or "").lower()
                    if any(
                        k in txt_j
                        for k in ("moderated", "notapproved", "banned")
                    ):
                        is_dead = True
                        last_err = f"HTTP {r_join.status_code}"
                        break

                    c_type = (
                        r_join.headers.get("rblx-challenge-type", "") or ""
                    ).lower()
                    c_id = r_join.headers.get("rblx-challenge-id", "")
                    c_meta_b64 = r_join.headers.get(
                        "rblx-challenge-metadata", ""
                    )

                    if not c_type or not c_id:
                        last_err = f"HTTP {r_join.status_code}"
                        break

                    c_id_created_ts = time.time()
                    meta = (
                        json.loads(base64.b64decode(c_meta_b64).decode("utf-8"))
                        if c_meta_b64
                        else {}
                    )

                    if c_type == "rostile":
                        hold_ms = int(meta.get("holdTimeMs", 1500) or 1500)
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "user": display_user,
                                "stage": "Xác thực Rostile",
                                "msg": f"Đang xử lý ({hold_ms}ms)...",
                            },
                        )
                        time.sleep(hold_ms / 1000.0)
                        rostile_body = {
                            "challengeId": c_id,
                            "solution": {
                                "buttonClicked": True,
                                "clickDuration": hold_ms,
                            },
                        }
                        r_ver = s.post(
                            rostile_verify_url,
                            headers=join_headers,
                            json=rostile_body,
                            timeout=timeout,
                        )
                        if r_ver.status_code != 200:
                            last_err = f"Rostile {r_ver.status_code}"
                            break
                        red_tok = r_ver.json().get("redemptionToken", "")
                        cont_meta = json.dumps(
                            {"redemptionToken": red_tok}, separators=(",", ":")
                        )
                        r_cont = s.post(
                            cont_url,
                            headers=join_headers,
                            json={
                                "challengeId": c_id,
                                "challengeType": "rostile",
                                "challengeMetadata": cont_meta,
                            },
                            timeout=timeout,
                        )
                        if r_cont.status_code != 200:
                            last_err = f"Rostile {r_cont.status_code}"
                            break
                        join_headers.update(
                            {
                                "rblx-challenge-id": c_id,
                                "rblx-challenge-type": "rostile",
                                "rblx-challenge-metadata": base64.b64encode(
                                    cont_meta.encode("utf-8")
                                ).decode("utf-8"),
                            }
                        )
                        solve_mode = "Rostile"
                        continue

                    if c_type == "proofofwork":
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "user": display_user,
                                "stage": "Xác thực PoW",
                                "msg": "Đang giải PoW...",
                            },
                        )
                        sess_id = meta.get("sessionId", "")
                        r_pz = s.get(
                            f"{pow_url}?sessionID={sess_id}",
                            headers=join_headers,
                            timeout=timeout,
                        )
                        if r_pz.status_code != 200:
                            last_err = f"PoW {r_pz.status_code}"
                            break
                        art_raw = r_pz.json().get("artifacts", "{}")
                        art = (
                            json.loads(art_raw)
                            if isinstance(art_raw, str)
                            else art_raw
                        )
                        sol = solve_pow_puzzle(art)
                        if not sol:
                            last_err = "PoW timeout"
                            break
                        r_pver = s.post(
                            pow_url,
                            headers=join_headers,
                            json={"sessionID": sess_id, "solution": sol},
                            timeout=timeout,
                        )
                        if r_pver.status_code != 200 or not r_pver.json().get(
                            "answerCorrect"
                        ):
                            last_err = f"PoW {r_pver.status_code}"
                            break
                        red_tok = r_pver.json().get("redemptionToken", "")
                        cont_meta = json.dumps(
                            {"sessionId": sess_id, "redemptionToken": red_tok},
                            separators=(",", ":"),
                        )
                        r_cont = s.post(
                            cont_url,
                            headers=join_headers,
                            json={
                                "challengeId": c_id,
                                "challengeType": "proofofwork",
                                "challengeMetadata": cont_meta,
                            },
                            timeout=timeout,
                        )
                        if r_cont.status_code != 200:
                            last_err = f"PoW {r_cont.status_code}"
                            break
                        join_headers.update(
                            {
                                "rblx-challenge-id": c_id,
                                "rblx-challenge-type": "proofofwork",
                                "rblx-challenge-metadata": base64.b64encode(
                                    cont_meta.encode("utf-8")
                                ).decode("utf-8"),
                            }
                        )
                        solve_mode = "PoW"
                        continue

                    if c_type == "captchav2":
                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "user": display_user,
                                "stage": "Xác thực PX",
                                "msg": "Đang kiểm tra /v2/captcha...",
                            },
                        )
                        cap_headers = {
                            "user-agent": ua,
                            "accept": "application/json, text/plain, */*",
                            "content-type": "application/json;charset=UTF-8",
                            "origin": "https://www.roblox.com",
                            "referer": f"https://www.roblox.com/games/{place_id}/",
                            "x-csrf-token": join_headers.get("x-csrf-token", ""),
                        }
                        r_v2 = s.post(
                            v2_captcha_url,
                            headers=cap_headers,
                            json={"challenge_id": c_id},
                            timeout=timeout,
                        )
                        red_token = ""
                        px_raw: dict = {}
                        if r_v2.status_code == 200 and "application/json" in (
                            r_v2.headers.get("content-type", "") or ""
                        ).lower():
                            px_raw = r_v2.json()
                            red_token = px_raw.get("redemption_token", "")

                        if red_token:
                            cont_meta = json.dumps(
                                {"redemptionToken": red_token},
                                separators=(",", ":"),
                            )
                            r_cont = s.post(
                                cont_url,
                                headers=join_headers,
                                json={
                                    "challengeId": c_id,
                                    "challengeType": "captchav2",
                                    "challengeMetadata": cont_meta,
                                },
                                timeout=timeout,
                            )
                            if r_cont.status_code == 200:
                                join_headers.update(
                                    {
                                        "rblx-challenge-id": c_id,
                                        "rblx-challenge-type": "captchav2",
                                        "rblx-challenge-metadata": base64.b64encode(
                                            cont_meta.encode("utf-8")
                                        ).decode("utf-8"),
                                    }
                                )
                                solve_mode = "CaptchaV2 Silent"
                                continue

                        px_meta = (
                            px_cdp.extract_px_params(px_raw)
                            if hasattr(px_cdp, "extract_px_params")
                            else {}
                        )
                        if not px_meta.get("px_app_id"):
                            px_meta["px_app_id"] = px_raw.get(
                                "appId", "PXbf8PROpW"
                            )
                        if not px_meta.get("px_main_js") and px_raw.get(
                            "jsClientSrc"
                        ):
                            px_meta["px_main_js"] = px_raw["jsClientSrc"]
                        if not px_meta.get("px_captcha_js") and px_raw.get(
                            "blockScript"
                        ):
                            px_meta["px_captcha_js"] = px_raw["blockScript"]

                        def _refresh_cid(
                            s=s,
                            join_headers=join_headers,
                            join_payload=join_payload,
                            cap_headers=cap_headers,
                        ) -> tuple[str, str, str]:
                            nonlocal c_id, c_id_created_ts, meta
                            for hk in (
                                "rblx-challenge-id",
                                "rblx-challenge-type",
                                "rblx-challenge-metadata",
                            ):
                                join_headers.pop(hk, None)
                            r_ref = self._post_gamejoin(
                                s,
                                join_headers,
                                join_payload,
                                timeout,
                                target_job_id,
                            )
                            if "x-csrf-token" in r_ref.headers:
                                new_csrf = r_ref.headers["x-csrf-token"]
                                if new_csrf:
                                    join_headers["x-csrf-token"] = new_csrf
                                    cap_headers["x-csrf-token"] = new_csrf
                            if r_ref.headers.get("rblx-challenge-id"):
                                new_cid = r_ref.headers["rblx-challenge-id"]
                                nb64 = r_ref.headers.get(
                                    "rblx-challenge-metadata", ""
                                )
                                c_id = new_cid
                                c_id_created_ts = time.time()
                                if nb64:
                                    meta = json.loads(
                                        base64.b64decode(nb64).decode("utf-8")
                                    )
                                return (
                                    new_cid,
                                    r_ref.headers.get("x-csrf-token", ""),
                                    meta.get("unifiedCaptchaId", ""),
                                )
                            return ("", "", "")

                        self._notify(
                            "on_status",
                            {
                                "wid": wid,
                                "user": display_user,
                                "stage": "Vượt PX Browser",
                                "msg": "Đang giữ nút xác minh...",
                            },
                        )
                        res_v2 = px_cdp.solve_px_via_camoufox(
                            wid=wid,
                            slot_queue=self._px_slot_queue,
                            stop_event=self.stop_event,
                            launch_lock=self._chrome_launch_lock,
                            px_meta=px_meta,
                            raw_proxy_url=raw_proxy_url,
                            ua=ua,
                            c_id=c_id,
                            csrf_token=join_headers.get("x-csrf-token", ""),
                            session_cookies=s.cookies.get_dict(),
                            unified_captcha_id=meta.get("unifiedCaptchaId", ""),
                            c_id_created_ts=c_id_created_ts,
                            show_browser=show_b,
                            refresh_challenge_cb=_refresh_cid,
                            px_shell_js=px_shell_js,
                        )
                        if not isinstance(res_v2, dict):
                            res_v2 = {}
                        if res_v2.get("_px_no_iframe"):
                            last_err = "Proxy PX chậm không tải được iframe -> Đổi IP ngay"
                            if px_iframe_grace_left > 0:
                                px_iframe_grace_left -= 1
                                attempt -= 1
                            break

                        px3 = res_v2.get("_px3", "")
                        if not px3:
                            last_err = "Khởi tạo Chrome PX chưa ổn -> Thử lại ngay"
                            if init_grace_left > 0:
                                init_grace_left -= 1
                                attempt -= 1
                            break

                        real_ua = res_v2.get("real_ua") or ua
                        if "HeadlessChrome/" in real_ua:
                            real_ua = real_ua.replace(
                                "HeadlessChrome/", "Chrome/"
                            )
                        m_v2 = re.search(r"Chrome/(\d+)", real_ua)
                        maj2 = m_v2.group(1) if m_v2 else _CHROME_MAJ
                        join_headers["user-agent"] = real_ua
                        join_headers["sec-ch-ua"] = (
                            f'"Chromium";v="{maj2}", '
                            f'"Not.A/Brand";v="24", '
                            f'"Google Chrome";v="{maj2}"'
                        )

                        px_cookies = {"_px3": px3}
                        if res_v2.get("vid"):
                            px_cookies["_pxvid"] = res_v2["vid"]
                        for kn, kv in px_cookies.items():
                            s.cookies.set(kn, kv, domain=".roblox.com")

                        browser_red = res_v2.get("redemption_token", "")
                        if browser_red:
                            cont_meta = json.dumps(
                                {"redemptionToken": browser_red},
                                separators=(",", ":"),
                            )
                            r_cont = s.post(
                                cont_url,
                                headers=join_headers,
                                json={
                                    "challengeId": c_id,
                                    "challengeType": "captchav2",
                                    "challengeMetadata": cont_meta,
                                },
                                timeout=timeout,
                            )
                            if r_cont.status_code == 200:
                                join_headers.update(
                                    {
                                        "rblx-challenge-id": c_id,
                                        "rblx-challenge-type": "captchav2",
                                        "rblx-challenge-metadata": base64.b64encode(
                                            cont_meta.encode("utf-8")
                                        ).decode("utf-8"),
                                    }
                                )
                                solve_mode = "PX CDP"
                                continue

                        last_err = (
                            f"Chưa lấy được token PX (HTTP {r_join.status_code})"
                        )
                        break

                    if c_type == "captcha":
                        is_dead = True
                        last_err = "Acc dính Arkose Captcha"
                        break

                    last_err = f"Challenge {c_type}"
                    break
            except Exception as ex:
                last_err = f"Lỗi proxy/mạng: {str(ex)[:60]}"
                if net_grace_left > 0:
                    net_grace_left -= 1
                    attempt -= 1

        clean_out = _format_acc_out(username, password, cookie, raw_line)
        if is_dead:
            self._record_dead(
                wid,
                display_user,
                clean_out,
                raw_line,
                orig_cookie,
                last_err,
                "DEAD",
            )
            return

        self._append_file(OUT_JOIN_FAILED, f"{clean_out} | {last_err}")
        with stats_lock:
            self.stats["processed"] += 1
            self.stats["failed"] += 1
        self._notify(
            "on_done",
            {
                "wid": wid,
                "user": display_user,
                "status": "THAT BAI",
                "reason": last_err,
                "stats": dict(self.stats),
            },
        )

    def start_batch(self) -> None:
        px_cdp.cleanup_orphan_jg_chromes()
        px_cdp.prewarm_px_js_cache()
        is_vis = bool(self.config.get("show_browser", False))

        def _pw(host_obj, dly: float) -> None:
            if dly > 0:
                time.sleep(dly)
            if not self.stop_event.is_set():
                try:
                    host_obj.ensure_browser(visible=is_vis)
                except Exception as exc:
                    _log.warning("ensure_browser failed: %s", exc)

        for idx_h, h in enumerate(self._px_hosts[:4]):
            threading.Thread(
                target=_pw, args=(h, idx_h * 1.5), daemon=True
            ).start()

        q_acc: queue.Queue = queue.Queue()
        for a in self.accounts:
            q_acc.put(a)

        def _refresh_api_loop() -> None:
            while not self.stop_event.is_set() and self.proxies_list:
                try:
                    fresh = proxy_core.resolve_customer_proxies(self.config)
                    if fresh:
                        self.proxies_list = fresh
                except Exception as exc:
                    _log.warning("proxy api refresh failed: %s", exc)
                self.stop_event.wait(30.0)

        if any(
            proxy_core.is_proxy_api_url(x) for x in (self.proxies_list or [])
        ):
            threading.Thread(target=_refresh_api_loop, daemon=True).start()

        def _worker(wid: int) -> None:
            while not self.stop_event.is_set() and self.lic.is_active():
                try:
                    item = q_acc.get_nowait()
                except queue.Empty:
                    self._notify("on_idle", {"wid": wid})
                    break
                try:
                    self.process_account(wid, item)
                finally:
                    q_acc.task_done()

        with ThreadPoolExecutor(
            max_workers=self.threads_cnt, thread_name_prefix="JGCli"
        ) as ex:
            futs = [
                ex.submit(_worker, wid) for wid in range(self.threads_cnt)
            ]
            for f in futs:
                try:
                    f.result()
                except Exception as exc:
                    _log.warning("worker future failed: %s", exc)

        self._flush_acc_pruning(force=True)
        self.close_all_browsers()
        self._notify("on_finished", {"stats": dict(self.stats)})
