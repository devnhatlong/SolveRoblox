"""Proxy parsing, API fetching, gateway formatting, and health testing."""

import json
import os
import random
import re
import sys
import time
import urllib.request
import uuid

from curl_cffi import requests as cffi_requests

from paths_cfg import PROXIES_FILE

_RANDOM_COUNTRIES = [
    "us", "vn", "th", "sg", "jp", "kr", "de", "gb", "fr", "ca", "au", "id", "ph",
]


def is_proxy_api_url(line):
    """Nhan dien link API lay proxy (co http/https + duong dan '/' hoac query '?'), khong phai proxy gateway thong thuong."""
    s = (line or "").strip()
    if not s.startswith(("http://", "https://")):
        return False
    if "@" in s or "{session}" in s.lower():
        return False
    rest = s.split("://", 1)[1]
    if "/" in rest and len(rest.split("/", 1)[1].strip("/")) > 0:
        return True
    return "?" in rest


def _extract_proxies_from_obj(obj):
    out = []
    if isinstance(obj, str):
        for ln in obj.splitlines():
            s = ln.strip()
            if s and ":" in s:
                out.append(s)
    elif isinstance(obj, list):
        for item in obj:
            out.extend(_extract_proxies_from_obj(item))
    elif isinstance(obj, dict):
        ip = obj.get("ip") or obj.get("host") or obj.get("proxy_address")
        port = obj.get("port") or obj.get("http_port") or obj.get("socks5_port")
        if ip and port:
            u = str(obj.get("username") or obj.get("user") or "").strip()
            pw = str(obj.get("password") or obj.get("pass") or "").strip()
            if u and pw:
                out.append(f"{u}:{pw}@{ip}:{port}")
            else:
                out.append(f"{ip}:{port}")
        else:
            for k in ("https", "http", "socks5", "proxy", "data", "proxies", "results", "list"):
                if k in obj:
                    out.extend(_extract_proxies_from_obj(obj[k]))
    return out


def fetch_proxy_api(api_url, timeout=10):
    u = (api_url or "").strip()
    if not u.startswith(("http://", "https://")):
        return []
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            u,
            headers={
                "User-Agent": "Mozilla/5.0",
                "Accept": "application/json, text/plain, */*",
            },
        )
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore").strip()
    except Exception as exc:
        sys.stderr.write(f"[proxy_core] fetch_proxy_api failed for {u}: {exc}\n")
        return []

    parsed = None
    if raw.startswith("{") or raw.startswith("["):
        try:
            parsed = json.loads(raw)
        except Exception as exc:
            sys.stderr.write(f"[proxy_core] json.loads failed for {u}: {exc}\n")
            parsed = None

    if parsed is not None:
        raw_list = _extract_proxies_from_obj(parsed)
    else:
        raw_list = _extract_proxies_from_obj(raw)

    seen = set()
    clean = []
    for p in raw_list:
        if p not in seen:
            seen.add(p)
            clean.append(p)
    return clean


def load_customer_proxies(path=PROXIES_FILE):
    out = []
    seen = set()
    if not os.path.exists(path):
        return out
    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                s = ln.strip()
                if not s or s.startswith("#"):
                    continue
                if s not in seen:
                    seen.add(s)
                    out.append(s)
    except Exception as exc:
        sys.stderr.write(f"[proxy_core] load_customer_proxies failed for {path}: {exc}\n")
    return out


def save_customer_proxies(text, path=PROXIES_FILE):
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    with open(path, "w", encoding="utf-8") as f:
        if lines:
            f.write("\n".join(lines) + "\n")


def resolve_customer_proxies(cfg, path=PROXIES_FILE):
    raw_lines = load_customer_proxies(path)
    api_urls = []
    out = []
    for ln in raw_lines:
        if is_proxy_api_url(ln):
            if ln not in api_urls:
                api_urls.append(ln)
        else:
            out.append(ln)

    extra_api = (cfg or {}).get("proxy_api_url", "")
    if extra_api:
        for part in re.split(r"[\r\n,;]+", str(extra_api)):
            u = part.strip()
            if u and u.startswith(("http://", "https://")) and u not in api_urls:
                api_urls.append(u)

    for api_u in api_urls:
        for p in fetch_proxy_api(api_u):
            if p not in out:
                out.append(p)
    return out


def format_proxy(raw_proxy, country_code="ALL"):
    s = (raw_proxy or "").strip()
    if not s:
        return None

    sess = uuid.uuid4().hex[:10]
    cc = (country_code or "ALL").strip().upper()
    if cc in ("ALL", "RANDOM", "MULTI", ""):
        cc_pick = random.choice(_RANDOM_COUNTRIES)
        cc_711 = "GB"
    elif len(cc) == 2 and cc.isalpha():
        cc_pick = cc.lower()
        cc_711 = cc.upper()
    else:
        cc_pick = random.choice(_RANDOM_COUNTRIES)
        cc_711 = "GB"

    for tok in ("{session}", "{SESSION}", "[session]", "[SESSION]", "{rand}", "{RAND}"):
        s = s.replace(tok, sess)
    for tok in ("{country}", "{COUNTRY}", "[country]", "[COUNTRY]"):
        s = s.replace(tok, cc_pick)

    scheme = "http"
    lower = s.lower()
    for pfx in ("socks5h://", "socks5://", "socks4://", "https://", "http://"):
        if lower.startswith(pfx):
            scheme = pfx.rstrip(":/")
            s = s[len(pfx):]
            break

    s = re.sub(r"([-_]session[-_])[a-zA-Z0-9]+", r"\g<1>" + sess, s, flags=re.IGNORECASE)
    s = re.sub(r"([-_]sess[-_])[a-zA-Z0-9]+", r"\g<1>" + sess, s, flags=re.IGNORECASE)
    if re.search(r"([-_]country[-_])[a-zA-Z0-9]+", s, flags=re.IGNORECASE):
        s = re.sub(r"([-_]country[-_])[a-zA-Z0-9]+", r"\g<1>" + cc_pick, s, flags=re.IGNORECASE)

    is_711_gw = "711proxy" in lower or "trustsource.live" in lower
    is_rot_gw = any(k in lower for k in ("flashproxy", "711proxy", "trustsource.live"))

    def _inject_gw(user_str):
        u = user_str
        if is_711_gw:
            if "-region-" in u or "_region-" in u:
                u = re.sub(r"[-_]region[-_][a-zA-Z0-9]+", f"-region-{cc_711}", u, flags=re.IGNORECASE)
            elif "-zone-custom-region-" not in u:
                u = f"{u}-zone-custom-region-{cc_711}"
            if "-session-" in u or "_session-" in u:
                u = re.sub(r"[-_]session[-_][a-zA-Z0-9]+", f"-session-{sess}", u, flags=re.IGNORECASE)
            elif "-session-sess" not in u:
                u = f"{u}-session-sess{sess}"
        elif is_rot_gw:
            if "-country-" not in u and "_country-" not in u:
                u = f"{u}-country-{cc_pick}"
            if "-session-" not in u and "_session-" not in u:
                u = f"{u}-session-{sess}"
        return u

    if "@" in s:
        left, right = s.rsplit("@", 1)
        r_parts = right.split(":")
        l_parts = left.split(":")
        if len(r_parts) == 2 and r_parts[1].isdigit():
            auth_str, host_str = left.strip(), right.strip()
        elif len(l_parts) == 2 and l_parts[1].isdigit():
            auth_str, host_str = right.strip(), left.strip()
        else:
            auth_str, host_str = left.strip(), right.strip()

        if ":" in auth_str:
            au, apw = auth_str.split(":", 1)
            au = _inject_gw(au.strip())
            url = f"{scheme}://{au}:{apw.strip()}@{host_str}"
        else:
            url = f"{scheme}://{_inject_gw(auth_str)}@{host_str}"
    else:
        parts = s.split(":")
        if len(parts) == 4:
            h, pt, u, pw = (p.strip() for p in parts)
            u = _inject_gw(u)
            url = f"{scheme}://{u}:{pw}@{h}:{pt}"
        elif len(parts) == 2 and parts[1].strip().isdigit():
            url = f"{scheme}://{parts[0].strip()}:{parts[1].strip()}"
        else:
            return None

    return {"http": url, "https": url}


def test_single_proxy(raw_proxy, country_code="ALL", timeout=10):
    target = (raw_proxy or "").strip()
    if is_proxy_api_url(target):
        fetched = fetch_proxy_api(target, timeout=timeout)
        if not fetched:
            return (False, "Link API không trả về proxy nào")
        target = fetched[0]

    p_dict = format_proxy(target, country_code=country_code)
    if not p_dict:
        return (False, "Định dạng Proxy không hợp lệ")

    t0 = time.time()
    try:
        r = cffi_requests.get(
            "https://api.ipify.org?format=json",
            proxies=p_dict,
            timeout=timeout,
        )
        ms = int((time.time() - t0) * 1000)
        if r.status_code == 200:
            ip = r.json().get("ip", "?")
            return (True, f"Sống ({ip} | {ms}ms)")
        return (False, f"HTTP {r.status_code}")
    except Exception as e:
        return (False, f" ({str(e)[:80]})")
