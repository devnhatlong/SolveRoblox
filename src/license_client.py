"""License verification, hardware binding, pinned TLS transport, and session heartbeat."""

import base64
import ctypes
import hashlib
import http.client
import json
import os
import secrets
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import winreg

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from embedded_pub import BUILD_EPOCH, _P_BYTES, _SP, _ST, _SU, _T_BYTES, _U_BYTES
from paths_cfg import APP_DIR, IS_COMPILED, LICENSE_FILE

_BAD_PROC_MARKERS = [
    "x64dbg",
    "x32dbg",
    "ida64",
    "ida.exe",
    "fiddler",
    "charles",
    "mitmweb",
    "mitmdump",
    "httpdebugger",
    "cheatengine",
    "processhacker",
]


def _load_vault_dll():
    cands = [
        os.path.join(APP_DIR, "vault_guard.dll"),
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "vault_guard.dll"),
    ]
    for p in cands:
        if os.path.exists(p):
            try:
                dll = ctypes.CDLL(p)
                dll.vg_check_integrity.argtypes = []
                dll.vg_check_integrity.restype = ctypes.c_int
                dll.vg_xor_decode.argtypes = [
                    ctypes.POINTER(ctypes.c_ubyte),
                    ctypes.c_uint,
                    ctypes.c_uint,
                    ctypes.POINTER(ctypes.c_ubyte),
                ]
                dll.vg_xor_decode.restype = ctypes.c_int
                if dll.vg_check_integrity() == 0:
                    return dll
            except Exception as exc:
                sys.stderr.write(f"[license_client] failed to load vault_guard.dll: {exc}\n")
    return None


_VG_DLL = _load_vault_dll()


def _decode_vault_bytes(enc_list: list[int], seed: int) -> str:
    if not enc_list:
        return ""
    n = len(enc_list)
    if _VG_DLL is not None:
        try:
            in_buf = (ctypes.c_ubyte * n)(*enc_list)
            out_buf = (ctypes.c_ubyte * n)()
            if _VG_DLL.vg_xor_decode(in_buf, n, seed, out_buf) == 0:
                return bytes(out_buf).decode("utf-8")
        except Exception as exc:
            sys.stderr.write(f"[license_client] vg_xor_decode failed: {exc}\n")

    state = seed & 0x7FFFFFFF
    out = bytearray()
    for i, b in enumerate(enc_list):
        state = (state * 1664525 + 1013904223) & 0x7FFFFFFF
        k = ((state >> 16) ^ (i * 73 + 41)) & 255
        out.append(b ^ k)
    return out.decode("utf-8")


_PUB_KEY: Ed25519PublicKey = serialization.load_pem_public_key(
    _decode_vault_bytes(_P_BYTES, _SP).encode("utf-8")
)


def get_server_url() -> str:
    env_u = os.environ.get("LICENSE_SERVER_URL", "").strip().rstrip("/")
    if env_u:
        return env_u
    return _decode_vault_bytes(_U_BYTES, _SU).rstrip("/")


def get_pinned_tls_sha256() -> str:
    return _decode_vault_bytes(_T_BYTES, _ST) if _T_BYTES else ""


def get_hwid() -> str:
    parts = []
    try:
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SOFTWARE\Microsoft\Cryptography",
        ) as k:
            val, _ = winreg.QueryValueEx(k, "MachineGuid")
            if val:
                parts.append(str(val).strip())
    except Exception as exc:
        sys.stderr.write(f"[license_client] MachineGuid read failed: {exc}\n")

    try:
        out = subprocess.check_output(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "(Get-CimInstance Win32_ComputerSystemProduct).UUID",
            ],
            timeout=3,
            creationflags=134217728,
        ).decode("utf-8", errors="ignore").strip()
        if out:
            parts.append(out)
    except Exception as exc:
        sys.stderr.write(f"[license_client] ComputerSystemProduct UUID failed: {exc}\n")

    try:
        vol_buf = ctypes.c_ulong(0)
        ctypes.windll.kernel32.GetVolumeInformationW(
            "C:\\", None, 0, ctypes.byref(vol_buf), None, None, None, 0
        )
        if vol_buf.value:
            parts.append(str(vol_buf.value))
    except Exception as exc:
        sys.stderr.write(f"[license_client] GetVolumeInformationW failed: {exc}\n")

    if not parts:
        parts.append(os.environ.get("COMPUTERNAME", "WIN"))

    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()


def get_app_sha256() -> str:
    cands = []
    if IS_COMPILED:
        try:
            buf = ctypes.create_unicode_buffer(1024)
            n = ctypes.windll.kernel32.GetModuleFileNameW(None, buf, 1024)
            if n > 0 and buf.value:
                cands.append(buf.value)
        except Exception as exc:
            sys.stderr.write(f"[license_client] GetModuleFileNameW failed: {exc}\n")
    comp = globals().get("__compiled__")
    if comp is not None:
        for attr in ("process_exe", "original_argv0"):
            p = getattr(comp, attr, None)
            if p:
                cands.append(p)
    if sys.executable:
        cands.append(sys.executable)
    if sys.argv and sys.argv[0]:
        cands.append(sys.argv[0])
    cands.append(os.path.abspath(__file__))

    target = None
    for p in cands:
        if p and os.path.isfile(p):
            target = p
            break

    if not target:
        return ""

    h = hashlib.sha256()
    try:
        with open(target, "rb") as f:
            while True:
                blk = f.read(65536)
                if not blk:
                    break
                h.update(blk)
        return h.hexdigest()
    except Exception as exc:
        sys.stderr.write(f"[license_client] get_app_sha256 read failed: {exc}\n")
        return ""


def check_runtime_security() -> tuple[bool, str]:
    try:
        if ctypes.windll.kernel32.IsDebuggerPresent():
            return (False, "Phát hiện trình gỡ lỗi đang gắn vào tiến trình")
        rem = ctypes.c_int(0)
        if ctypes.windll.kernel32.CheckRemoteDebuggerPresent(
            ctypes.windll.kernel32.GetCurrentProcess(), ctypes.byref(rem)
        ) and rem.value:
            return (False, "Phát hiện trình gỡ lỗi từ xa")
    except Exception as exc:
        sys.stderr.write(f"[license_client] debugger check failed: {exc}\n")

    try:
        out = subprocess.check_output(
            ["tasklist", "/FO", "CSV", "/NH"],
            timeout=2.5,
            creationflags=134217728,
        ).decode("utf-8", errors="ignore").lower()
        for bad in _BAD_PROC_MARKERS:
            if bad in out:
                return (False, f"Vui lòng đóng công cụ phân tích ({bad}) trước khi chạy")
    except Exception as exc:
        sys.stderr.write(f"[license_client] tasklist check failed: {exc}\n")

    return (True, "")


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    def __init__(self, host, port=None, expected_sha256="", **kwargs):
        super().__init__(host, port=port, **kwargs)
        self._expected_sha256 = (expected_sha256 or "").strip().lower()

    def connect(self):
        super().connect()
        if self._expected_sha256 and self.sock is not None:
            der = self.sock.getpeercert(binary_form=True)
            actual = hashlib.sha256(der).hexdigest().lower()
            if actual != self._expected_sha256:
                raise ssl.SSLError("SSL certificate pin mismatch")


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, expected_sha256=""):
        super().__init__()
        self._expected_sha256 = expected_sha256

    def https_open(self, req):
        return self.do_open(
            lambda host, **kw: _PinnedHTTPSConnection(
                host, expected_sha256=self._expected_sha256, **kw
            ),
            req,
        )


def _post_direct_json(url, body, timeout=10.0):
    handlers = [urllib.request.ProxyHandler({})]
    pin = get_pinned_tls_sha256()
    if url.startswith("https://") and pin:
        handlers.append(_PinnedHTTPSHandler(pin))

    opener = urllib.request.build_opener(*handlers)
    data = json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="ignore")
            return (resp.status, json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", errors="ignore")
            return (e.code, json.loads(raw) if raw else {"detail": f"HTTP {e.code}"})
        except Exception as inner_exc:
            sys.stderr.write(f"[license_client] HTTPError parse failed: {inner_exc}\n")
            return (e.code, {"detail": f"HTTP {e.code}"})
    except Exception as ex:
        return (0, {"detail": f"Không kết nối được máy chủ bản quyền: {ex}"})


def _verify_ed25519(payload, sig_b64) -> bool:
    try:
        canonical = json.dumps(
            payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode("utf-8")
        sig = base64.b64decode(sig_b64)
        _PUB_KEY.verify(sig, canonical)
        return True
    except Exception as exc:
        sys.stderr.write(f"[license_client] Ed25519 verify failed: {exc}\n")
        return False


def _decrypt_blob_v2(blob_b64, license_key, hwid, nonce, session_token) -> dict:
    mat = f"{license_key}|{hwid}|{nonce}|{session_token}|apijoingame_khach_v2".encode("utf-8")
    aes_key = hashlib.sha256(mat).digest()
    raw = base64.b64decode(blob_b64)
    iv, ct = raw[:12], raw[12:]
    pt = AESGCM(aes_key).decrypt(iv, ct, None)
    return json.loads(pt.decode("utf-8"))


class LicenseSession:
    def __init__(self, on_revoked_cb=None):
        self.key = ""
        self.hwid = get_hwid()
        self.app_hash = get_app_sha256()
        self.session_token = ""
        self.label = ""
        self.watermark_id = ""
        self.features = ["all"]
        self.max_threads = 50
        self.daily_quota = 0
        self.tasks_today = 0
        self.expires_at = 0
        self.core_cfg = {}
        self._active = False
        self._revoked_reason = ""
        self._lock = threading.Lock()
        self._stop_hb = threading.Event()
        self._hb_thread = None
        self.on_revoked_cb = on_revoked_cb

    @staticmethod
    def load_saved_key() -> str:
        if not os.path.exists(LICENSE_FILE):
            return ""
        try:
            with open(LICENSE_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            return str(d.get("key", "")).strip().upper()
        except Exception as exc:
            sys.stderr.write(f"[license_client] load_saved_key failed: {exc}\n")
            return ""

    @staticmethod
    def save_key(key: str):
        try:
            with open(LICENSE_FILE, "w", encoding="utf-8") as f:
                json.dump({"key": str(key or "").strip().upper()}, f, indent=2)
        except Exception as exc:
            sys.stderr.write(f"[license_client] save_key failed: {exc}\n")

    def _send_telemetry(self, key: str, event: str, detail: str = ""):
        srv = get_server_url()
        try:
            _post_direct_json(
                f"{srv}/api/v2/telemetry",
                {
                    "key": key,
                    "hwid": self.hwid,
                    "event": event,
                    "detail": detail,
                    "app_sha256": self.app_hash,
                },
                timeout=3.0,
            )
        except Exception as exc:
            sys.stderr.write(f"[license_client] _send_telemetry failed: {exc}\n")

    def is_active(self) -> bool:
        with self._lock:
            if not self._active:
                return False
            if self.expires_at and time.time() > self.expires_at:
                self._active = False
                self._revoked_reason = "Key đã hết hạn sử dụng"
                return False
            return True

    def get_core(self, field=None, default=None):
        if not self.is_active():
            raise RuntimeError("Phiên bản quyền chưa được kích hoạt")
        if field is None:
            return dict(self.core_cfg)
        return self.core_cfg.get(field, default)

    def can_use(self, feature: str) -> bool:
        return self.is_active() and ("all" in self.features or feature in self.features)

    def expiry_text(self) -> str:
        if not self.expires_at:
            return "Vĩnh viễn"
        rem = int(self.expires_at - time.time())
        if rem <= 0:
            return "Hết hạn"
        d = rem // 86400
        h = (rem % 86400) // 3600
        return f"Còn {d}d {h}h"

    def quota_text(self) -> str:
        if not self.daily_quota:
            return "Không giới hạn lượt"
        return f"Lượt hôm nay: {self.tasks_today}/{self.daily_quota}"

    def activate(self, license_key: str) -> tuple[bool, str]:
        key = (license_key or "").strip().upper()
        if not key:
            return (False, "Vui lòng nhập Key bản quyền")

        ok_sec, sec_msg = check_runtime_security()
        if not ok_sec:
            threading.Thread(
                target=self._send_telemetry,
                args=(key, "debug", sec_msg),
                daemon=True,
            ).start()
            return (False, sec_msg)

        nonce = secrets.token_hex(12)
        srv = get_server_url()
        code, data = _post_direct_json(
            f"{srv}/api/v2/auth",
            {
                "key": key,
                "hwid": self.hwid,
                "nonce": nonce,
                "app_sha256": self.app_hash,
                "build_epoch": BUILD_EPOCH,
                "version": "2.0",
            },
            timeout=10.0,
        )
        if code != 200:
            return (False, f"Từ chối ({data.get('detail', f'HTTP {code}')})")

        payload = data.get("payload")
        sig = data.get("signature")
        if not isinstance(payload, dict) or not sig or not _verify_ed25519(payload, sig):
            return (False, "Chữ ký máy chủ không hợp lệ hoặc dữ liệu bị can thiệp")

        if payload.get("hwid") != self.hwid or payload.get("nonce") != nonce:
            return (False, "Phản hồi máy chủ không khớp phiên xác thực")

        try:
            sess_tok = payload.get("session_token", "")
            core_cfg = _decrypt_blob_v2(
                payload["encrypted_config"], key, self.hwid, nonce, sess_tok
            )
        except Exception as e:
            return (False, f"Lỗi giải mã cấu hình: {e}")

        with self._lock:
            self.key = key
            self.session_token = sess_tok
            self.label = payload.get("label", "")
            self.watermark_id = payload.get("watermark_id", "")
            self.features = payload.get("features", ["all"])
            self.max_threads = max(1, min(100, int(payload.get("max_threads", 50))))
            self.daily_quota = int(payload.get("daily_quota", 0))
            self.tasks_today = int(payload.get("tasks_today", 0))
            self.expires_at = float(payload.get("expires_at", 0))
            self.core_cfg = core_cfg
            self._active = True
            self._revoked_reason = ""

        self.save_key(key)
        self._start_heartbeat()
        return (True, "Kích hoạt thành công")

    def acquire_task_lease(self, task_type: str):
        """Xin tem phien bat buoc cho moi luot chay va giai ma PX JS dong tu Server."""
        if not self.is_active():
            return (False, "Phiên bản quyền chưa được kích hoạt", None)

        t_nonce = secrets.token_hex(12)
        srv = get_server_url()
        code, data = _post_direct_json(
            f"{srv}/api/v2/task/lease",
            {
                "key": self.key,
                "hwid": self.hwid,
                "session_token": self.session_token,
                "task_type": task_type,
                "task_nonce": t_nonce,
            },
            timeout=8.0,
        )
        if code != 200:
            msg = data.get("detail", f"HTTP {code}")
            if code in (401, 403, 426, 429):
                self._mark_revoked(msg)
            return (False, f"Từ chối cấp tem ({msg})", None)

        payload = data.get("payload")
        sig = data.get("signature")
        if (
            not isinstance(payload, dict)
            or not sig
            or not _verify_ed25519(payload, sig)
            or payload.get("task_nonce") != t_nonce
        ):
            return (False, "Dữ liệu tem phiên không hợp lệ", None)

        try:
            lease_sec = _decrypt_blob_v2(
                payload["encrypted_lease"],
                self.key,
                self.hwid,
                t_nonce,
                self.session_token,
            )
            rem = int(payload.get("tasks_remaining", -1))
            if self.daily_quota and rem >= 0:
                self.tasks_today = max(0, self.daily_quota - rem)
            return (
                True,
                "",
                {
                    "task_token": payload.get("task_token", ""),
                    "px_shell_js": lease_sec.get("px_shell_js", ""),
                    "tasks_remaining": rem,
                },
            )
        except Exception as e:
            return (False, f"Dữ liệu tem phiên không hợp lệ: {e}", None)

    def fetch_rostile(self, challenge_id: str):
        if not self.is_active():
            return (False, "Phiên đã hết hiệu lực", None)

        srv = get_server_url()
        code, data = _post_direct_json(
            f"{srv}/api/v2/challenge/rostile",
            {
                "key": self.key,
                "hwid": self.hwid,
                "session_token": self.session_token,
                "challenge_id": challenge_id,
            },
            timeout=8.0,
        )
        if code != 200:
            msg = data.get("detail", "Rostile server error")
            if code in (401, 403, 426):
                self._mark_revoked(msg)
            return (False, msg, None)

        payload = data.get("payload")
        sig = data.get("signature")
        if not isinstance(payload, dict) or not sig or not _verify_ed25519(payload, sig):
            return (False, "Rostile server error", None)

        return (
            True,
            "",
            {
                "hold_ms": payload.get("hold_ms"),
                "rostile": payload.get("rostile"),
            },
        )

    def _mark_revoked(self, reason: str):
        with self._lock:
            was_active = self._active
            self._active = False
            self._revoked_reason = reason
        self._stop_hb.set()
        if was_active and self.on_revoked_cb is not None:
            try:
                self.on_revoked_cb(reason)
            except Exception as exc:
                sys.stderr.write(f"[license_client] on_revoked_cb failed: {exc}\n")

    def _start_heartbeat(self):
        self._stop_hb.set()
        stop_ev = threading.Event()
        self._stop_hb = stop_ev

        def _loop():
            srv = get_server_url()
            while not stop_ev.wait(90.0):
                ok_sec, sec_msg = check_runtime_security()
                if not ok_sec:
                    self._send_telemetry(self.key, "debug", sec_msg)
                    self._mark_revoked(sec_msg)
                    break
                code, data = _post_direct_json(
                    f"{srv}/api/v2/heartbeat",
                    {
                        "key": self.key,
                        "hwid": self.hwid,
                        "session_token": self.session_token,
                        "app_sha256": self.app_hash,
                    },
                    timeout=8.0,
                )
                if code != 200:
                    self._mark_revoked(
                        data.get("detail", "Key đã hết hạn hoặc đăng nhập ở máy khác")
                    )
                    break

        self._hb_thread = threading.Thread(target=_loop, daemon=True)
        self._hb_thread.start()

    def close(self):
        self._stop_hb.set()


LicenseClient = LicenseSession
