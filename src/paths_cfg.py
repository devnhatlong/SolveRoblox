"""Customer paths, country mappings, and configuration persistence."""

import json
import os
import sys

_COMP = globals().get("__compiled__")
IS_COMPILED = bool(getattr(sys, "frozen", False)) or (_COMP is not None)


def _resolve_app_dir() -> str:
    if IS_COMPILED:
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.windll.kernel32.GetModuleFileNameW(None, buf, 1024)
            if n > 0 and buf.value and os.path.exists(buf.value):
                return os.path.dirname(os.path.abspath(buf.value))
        except Exception as exc:
            sys.stderr.write(f"[paths_cfg] GetModuleFileNameW failed: {exc}\n")
    if _COMP is not None:
        for attr in ("process_exe", "original_argv0"):
            p = getattr(_COMP, attr, None)
            if p:
                return os.path.dirname(os.path.abspath(p))
        cdir = getattr(_COMP, "containing_dir", None)
        if cdir:
            return os.path.abspath(cdir)
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    here = os.path.dirname(os.path.abspath(__file__))
    parent = os.path.dirname(here)
    if not os.path.exists(os.path.join(here, "config.json")) and os.path.exists(
        os.path.join(parent, "config.json")
    ):
        return parent
    return here


APP_DIR = _resolve_app_dir()
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
LICENSE_FILE = os.path.join(APP_DIR, "license.json")
PROXIES_FILE = os.path.join(APP_DIR, "proxies.txt")
ACC_FILE = os.path.join(APP_DIR, "acc.txt")
OUT_JOIN_OK = os.path.join(APP_DIR, "joined_ok.txt")
OUT_JOIN_FAILED = os.path.join(APP_DIR, "accounts_failed.txt")
OUT_JOIN_DEAD = os.path.join(APP_DIR, "accounts_dead.txt")
OUT_REG_FULL = os.path.join(APP_DIR, "accounts_full.txt")
OUT_REG_UP = os.path.join(APP_DIR, "accounts_user_pass.txt")
OUT_REG_COOKIES = os.path.join(APP_DIR, "cookies_only.txt")

SUPPORTED_COUNTRIES = [
    ("ALL", "Đa quốc gia (Ngẫu nhiên)"),
    ("US", "US - Mỹ"),
    ("VN", "VN - Việt Nam"),
    ("SG", "SG - Singapore"),
    ("JP", "JP - Nhật Bản"),
    ("KR", "KR - Hàn Quốc"),
    ("TH", "TH - Thái Lan"),
    ("DE", "DE - Đức"),
    ("GB", "GB - Anh"),
    ("FR", "FR - Pháp"),
    ("CA", "CA - Canada"),
    ("AU", "AU - Úc"),
    ("ID", "ID - Indonesia"),
    ("PH", "PH - Philippines"),
    ("IN", "IN - Ấn Độ"),
    ("BR", "BR - Brazil"),
]

COUNTRY_CHOICES = [label for _, label in SUPPORTED_COUNTRIES]
LABEL_TO_CODE = {label: code for code, label in SUPPORTED_COUNTRIES}
CODE_TO_LABEL = {code: label for code, label in SUPPORTED_COUNTRIES}

_DEFAULT_CFG = {
    "proxy_country": "ALL",
    "proxy_api_url": "",
    "join_place_id": 606431901,
    "join_job_id": "",
    "join_threads": 25,
    "join_max_px": 12,
    "join_retries": 6,
    "join_timeout": 15,
    "auto_recycle_failed": True,
    "prune_acc": True,
    "reg_target": 50,
    "reg_threads": 25,
    "reg_max_px": 12,
    "reg_username_prefix": "",
    "reg_password_mode": "natural",
    "reg_custom_password": "",
}


def ensure_customer_files():
    for p in (
        PROXIES_FILE,
        ACC_FILE,
        OUT_JOIN_FAILED,
        OUT_JOIN_OK,
        OUT_JOIN_DEAD,
        OUT_REG_FULL,
        OUT_REG_UP,
    ):
        if not os.path.exists(p):
            with open(p, "w", encoding="utf-8"):
                pass

    cfg = dict(_DEFAULT_CFG)
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                cfg.update(loaded)
        except Exception as exc:
            sys.stderr.write(f"[paths_cfg] failed to load config.json: {exc}\n")
    return cfg


def save_customer_config(cfg):
    clean = dict(_DEFAULT_CFG)
    if isinstance(cfg, dict):
        clean.update(cfg)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(clean, f, indent=2, ensure_ascii=False)
