#!/usr/bin/env python3
"""Localhost-only review-action bridge for the status panel.

Serves panel.html, status-data.js, now-playing.js and static assets from one folder on
127.0.0.1 only, and forwards Fid's Accept / Send back clicks as a signed HTTPS POST to
Chief of Staff's webhook routine. Python 3 standard library only (Windows + Linux).

  python panel_server.py [--port 8765] [--dir DIR] [--config PATH] [--log PATH]
                         [--allow-local-webhook] [--folded-width 380] [--expanded-width 1120]
"""
import argparse
import datetime
import hashlib
import hmac
import html
import ipaddress
import json
import mimetypes
import os
import re
import secrets
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
MAX_BODY = 16384
WEBHOOK_TIMEOUT_S = 10
RECENT_WINDOW_S = 48 * 3600
LOOPBACK = {"127.0.0.1", "::1"}
AUTH_MODES = ("stripe_hmac", "hmac_sha256", "bearer", "header")

TICKET_RE = re.compile(r"^M-\d{1,9}$")
HASH_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
IDEM_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
ALLOWED_FIELDS = {"action", "ticket", "hash", "title", "note", "idempotency_key"}

# Files that are never served, even if they sit in the served folder.
DENY_NAMES = {
    "panel_server.py", "review-actions-log.jsonl", "start-panel-server.ps1",
    "review-bridge.secret.example.json", "window-state.json",
}
DENY_SUFFIXES = (".secret.json", ".key", ".pem", ".py", ".pyc", ".ps1", ".jsonl", ".log", ".pid", ".bak")
DENY_PREFIXES = (".",)
DENY_CONTAINS = (".before-", ".secret.")

MIME = {
    ".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json; charset=utf-8",
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".webp": "image/webp",
    ".gif": "image/gif", ".svg": "image/svg+xml", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf",
}


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------------------------------------------------------- bridge config
class BridgeConfig:
    def __init__(self, path):
        self.path = path
        self.url = ""
        self.secret = ""
        self.header = "X-Webhook-Signature"
        self.mode = "stripe_hmac"
        self.error = ""
        self.load()

    def load(self):
        if not self.path or not os.path.isfile(self.path):
            self.error = "config file not found"
            return
        try:
            with open(self.path, "r", encoding="utf-8-sig") as f:
                cfg = json.load(f)
        except Exception as e:  # noqa: BLE001
            self.error = "config unreadable: %s" % type(e).__name__
            return
        if not isinstance(cfg, dict):
            self.error = "config must be a JSON object"
            return
        self.url = str(cfg.get("webhook_url") or "").strip()
        self.secret = str(cfg.get("signing_secret") or "")
        self.header = str(cfg.get("signature_header") or "X-Webhook-Signature").strip() or "X-Webhook-Signature"
        self.mode = str(cfg.get("auth_mode") or "stripe_hmac").strip().lower()
        if self.mode not in AUTH_MODES:
            self.error = "unknown auth_mode"
        elif not self.url:
            self.error = "webhook_url missing"
        elif not self.secret or self.secret.startswith("REPLACE"):
            self.error = "signing_secret missing"

    @property
    def configured(self):
        return not self.error


def check_webhook_url(url, allow_local):
    """Return None if the URL is acceptable, else a reason."""
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return "bad webhook url"
    if u.scheme == "https" and u.hostname:
        return None
    if u.scheme == "http" and allow_local and u.hostname in ("127.0.0.1", "localhost", "::1"):
        return None
    return "webhook url must be https (http allowed only for 127.0.0.1 with --allow-local-webhook)"


def sign_headers(cfg, body):
    h = {"Content-Type": "application/json", "User-Agent": "fid-status-panel-bridge/1"}
    if cfg.mode == "stripe_hmac":
        t = str(int(time.time()))
        mac = hmac.new(cfg.secret.encode("utf-8"), t.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()
        h[cfg.header] = "t=%s,v1=%s" % (t, mac)
    elif cfg.mode == "hmac_sha256":
        h[cfg.header] = "sha256=" + hmac.new(cfg.secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    elif cfg.mode == "bearer":
        h["Authorization"] = "Bearer " + cfg.secret
    elif cfg.mode == "header":
        h[cfg.header] = cfg.secret
    return h


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # never forward the signed body elsewhere
        return None


def post_webhook(cfg, payload, allow_local):
    """Returns (ok, status_or_reason)."""
    reason = check_webhook_url(cfg.url, allow_local)
    if reason:
        return False, reason
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(cfg.url, data=body, method="POST", headers=sign_headers(cfg, body))
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(req, timeout=WEBHOOK_TIMEOUT_S) as resp:
            code = resp.getcode()
            return 200 <= code < 300, code
    except urllib.error.HTTPError as e:
        return False, e.code
    except Exception as e:  # noqa: BLE001  (timeouts, DNS, TLS)
        return False, type(e).__name__


# ---------------------------------------------------------------- action store
class ActionStore:
    """Successful actions, persisted to a local JSONL file (never web-served)."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.by_idem = {}
        self.by_tah = {}
        self.inflight = set()
        self.records = []
        self._load()

    @staticmethod
    def tah(ticket, action, h):
        return (ticket, action, (h or "").lower())

    def _load(self):
        if not os.path.isfile(self.path):
            return
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if rec.get("result") == "sent":
                        self._remember(rec)
        except OSError:
            pass

    def _remember(self, rec):
        self.records.append(rec)
        if rec.get("idempotency_key"):
            self.by_idem[rec["idempotency_key"]] = rec
        self.by_tah[self.tah(rec["ticket"], rec["action"], rec.get("hash", ""))] = rec

    def append(self, rec):
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(self.path, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                os.fsync(f.fileno())
        except OSError:
            pass

    def find_duplicate(self, idem, ticket, action, h):
        if idem and idem in self.by_idem:
            return self.by_idem[idem]
        h = (h or "").lower()
        exact = self.by_tah.get(self.tah(ticket, action, h))
        if exact:
            return exact
        # Same ticket + same action already delivered: a repeat with no hash, or a repeat of an
        # earlier no-hash submission, is the same decision. A different non-empty hash is a new version.
        for (t, a, oh), rec in self.by_tah.items():
            if t == ticket and a == action and (h == "" or oh == ""):
                return rec
        return None

    def record_sent(self, rec):
        self.append(rec)
        self._remember(rec)

    def recent(self):
        cutoff = time.time() - RECENT_WINDOW_S
        out = []
        for r in self.records:
            if r.get("epoch", 0) >= cutoff:
                out.append({k: r.get(k, "") for k in ("action", "ticket", "hash", "title", "note", "submitted_at", "idempotency_key")})
        return out[-200:]


# ---------------------------------------------------------------- window expand / fold
# Resizes ONLY Fid's Chrome --app= status panel window on Windows. Never touches normal
# Chrome tab windows (their titles end with " - Google Chrome") or OBS.
FOLDED_WIDTH_DEFAULT = 380
EXPANDED_WIDTH_DEFAULT = 1120
NARROW_THRESHOLD = 700
PANEL_WINDOW_CLASS = "Chrome_WidgetWin_1"
BROWSER_TAB_SUFFIXES = (" - google chrome", " - chromium", " - microsoft edge")


def is_panel_app_window(title, cls, visible):
    """True only for the Chrome --app= status panel window.

    --app= windows carry the page <title> exactly ("twitch.tv/fidencio \u2014 Status Panel");
    a normal tabbed Chrome window appends " - Google Chrome".
    """
    if not visible or cls != PANEL_WINDOW_CLASS:
        return False
    t = (title or "").strip()
    low = t.lower()
    if any(low.endswith(sfx) for sfx in BROWSER_TAB_SUFFIXES):
        return False
    return "twitch.tv/fidencio" in low and "status panel" in low


def _clamp_vertical(top, height, work):
    wl, wt, wr, wb = work
    if height > wb - wt:
        return wt
    if top + height > wb:
        top = wb - height
    if top < wt:
        top = wt
    return top


def compute_expand(rect, work, expanded_width):
    """rect=(left, top, width, height); work=(l, t, r, b) monitor work area."""
    left, top, width, height = rect
    wl, wt, wr, wb = work
    target_w = max(1, min(expanded_width, wr - wl))
    target_x = min(left, wr - target_w)
    target_x = max(target_x, wl)
    return (target_x, _clamp_vertical(top, height, work), target_w, height)


def compute_fold(current, saved, folded_width, work):
    wl, wt, wr, wb = work
    if saved:
        left, top, width, height = saved
    else:
        left, top, width, height = current
        # keep the right edge where it is, so a window that was shifted left to fit
        # slides back toward its folded spot
        right = left + width
        width = min(folded_width, wr - wl)
        left = right - width
    width = max(1, min(width, wr - wl))
    if left + width > wr:
        left = wr - width
    left = max(left, wl)
    return (left, _clamp_vertical(top, height, work), width, height)


class WindowController:
    """Interface: list_windows() -> [(id, title, class, visible)], get_rect(id), get_work_area(id), set_rect(id, rect)."""
    supported = False

    def list_windows(self):
        return []

    def get_rect(self, wid):
        raise NotImplementedError

    def get_work_area(self, wid):
        raise NotImplementedError

    def set_rect(self, wid, rect):
        raise NotImplementedError

    def set_dwm_attribute(self, wid, attr, value):
        raise NotImplementedError

    def refresh_frame(self, wid):
        return None


class Win32WindowController(WindowController):
    supported = True

    def __init__(self):
        import ctypes
        from ctypes import wintypes
        self.ctypes = ctypes
        self.wintypes = wintypes
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        try:  # physical pixels on mixed-DPI multi-monitor setups
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 == (HANDLE)-4.
            # Without argtypes, 64-bit Python raises ArgumentError and falls back.
            dpi = self.user32.SetProcessDpiAwarenessContext
            dpi.argtypes = [ctypes.c_void_p]
            dpi.restype = ctypes.c_bool
            dpi(ctypes.c_void_p(-4))
        except Exception:  # noqa: BLE001
            try:
                ctypes.WinDLL("shcore").SetProcessDpiAwareness(2)
            except Exception:  # noqa: BLE001
                pass
        u = self.user32
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HANDLE
        u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]

    def list_windows(self):
        ctypes, wintypes = self.ctypes, self.wintypes
        out = []
        proto = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

        def cb(hwnd, _lp):
            tb = ctypes.create_unicode_buffer(512)
            cb_ = ctypes.create_unicode_buffer(256)
            self.user32.GetWindowTextW(hwnd, tb, 512)
            self.user32.GetClassNameW(hwnd, cb_, 256)
            out.append((int(hwnd), tb.value, cb_.value, bool(self.user32.IsWindowVisible(hwnd))))
            return True

        self.user32.EnumWindows(proto(cb), 0)
        return out

    def get_rect(self, wid):
        r = self.wintypes.RECT()
        if not self.user32.GetWindowRect(wid, self.ctypes.byref(r)):
            raise OSError("GetWindowRect failed")
        return (r.left, r.top, r.right - r.left, r.bottom - r.top)

    def get_work_area(self, wid):
        ctypes, wintypes = self.ctypes, self.wintypes

        class MONITORINFO(ctypes.Structure):
            _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT), ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]

        mon = self.user32.MonitorFromWindow(wid, 2)  # MONITOR_DEFAULTTONEAREST
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not mon or not self.user32.GetMonitorInfoW(mon, ctypes.byref(mi)):
            raise OSError("GetMonitorInfo failed")
        w = mi.rcWork
        return (w.left, w.top, w.right, w.bottom)

    def set_rect(self, wid, rect):
        SWP_NOZORDER, SWP_NOACTIVATE = 0x0004, 0x0010
        left, top, width, height = rect
        if not self.user32.SetWindowPos(wid, None, int(left), int(top), int(width), int(height), SWP_NOZORDER | SWP_NOACTIVATE):
            raise OSError("SetWindowPos failed")

    def _dwm(self):
        if getattr(self, "dwmapi", None) is None:
            ctypes, wintypes = self.ctypes, self.wintypes
            self.dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
            self.dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
            self.dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        return self.dwmapi

    def set_dwm_attribute(self, wid, attr, value):
        ctypes, wintypes = self.ctypes, self.wintypes
        v = wintypes.DWORD(int(value) & 0xFFFFFFFF)
        hr = self._dwm().DwmSetWindowAttribute(wid, int(attr), ctypes.byref(v), ctypes.sizeof(v))
        return int(hr)

    def refresh_frame(self, wid):
        # Repaint the non-client frame so a caption/border change shows immediately.
        SWP_NOSIZE, SWP_NOMOVE, SWP_NOZORDER, SWP_NOACTIVATE, SWP_FRAMECHANGED = 0x0001, 0x0002, 0x0004, 0x0010, 0x0020
        self.user32.SetWindowPos(wid, None, 0, 0, 0, 0, SWP_NOSIZE | SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)


def make_window_controller():
    if sys.platform == "win32":
        try:
            return Win32WindowController()
        except Exception:  # noqa: BLE001
            return WindowController()
    return WindowController()


def hex_to_colorref(value):
    """'#RRGGBB' -> Windows COLORREF 0x00BBGGRR."""
    s = str(value or "").strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) != 6 or any(c not in "0123456789abcdefABCDEF" for c in s):
        raise ValueError("expected #RRGGBB")
    r = int(s[0:2], 16)
    g = int(s[2:4], 16)
    b = int(s[4:6], 16)
    return (b << 16) | (g << 8) | r


# Exact panel surfaces. Caption = card/header background. Border = subtle --line.
# Text colors are the requested header-text pair.
THEME_DWM = {
    "dark": {
        "immersive_dark": 1,
        "border": "#232836",
        "caption": "#12151C",
        "text": "#F1F5F9",
    },
    "light": {
        "immersive_dark": 0,
        "border": "#E2E8F0",
        "caption": "#FFFFFF",
        "text": "#0F172A",
    },
}

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_BORDER_COLOR = 34
DWMWA_CAPTION_COLOR = 35
DWMWA_TEXT_COLOR = 36


def theme_dwm_attributes(theme):
    spec = THEME_DWM[theme]
    return [
        (DWMWA_USE_IMMERSIVE_DARK_MODE, int(spec["immersive_dark"])),
        (DWMWA_BORDER_COLOR, hex_to_colorref(spec["border"])),
        (DWMWA_CAPTION_COLOR, hex_to_colorref(spec["caption"])),
        (DWMWA_TEXT_COLOR, hex_to_colorref(spec["text"])),
    ]


class WindowManager:
    """Expand / fold the panel app window, remembering the folded rect."""

    def __init__(self, controller, folded_width=FOLDED_WIDTH_DEFAULT, expanded_width=EXPANDED_WIDTH_DEFAULT, state_path=None):
        self.ctl = controller
        self.folded_width = folded_width
        self.expanded_width = expanded_width
        self.state_path = state_path
        self.lock = threading.Lock()
        self.saved = {}  # str(window id) -> folded rect
        self._load()

    def _load(self):
        if not self.state_path or not os.path.isfile(self.state_path):
            return
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k, v in data.items():
                    if isinstance(v, list) and len(v) == 4 and all(isinstance(x, int) and not isinstance(x, bool) for x in v):
                        self.saved[str(k)] = tuple(v)
        except (OSError, ValueError):
            pass

    def _save(self):
        if not self.state_path:
            return
        try:
            tmp = self.state_path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({k: list(v) for k, v in self.saved.items()}, f)
            os.replace(tmp, self.state_path)
        except OSError:
            pass

    def find(self):
        matches = [w for w in self.ctl.list_windows() if is_panel_app_window(w[1], w[2], w[3])]
        return matches

    def apply_theme(self, theme):
        """Tint the single panel --app= window via DWM. No-op if 0 or >1 match, or not Windows."""
        with self.lock:
            if theme not in THEME_DWM:
                return {"ok": False, "applied": False, "reason": "bad_theme"}
            if not self.ctl.supported:
                return {"ok": True, "supported": False, "applied": False, "reason": "unsupported_platform", "theme": theme}
            try:
                matches = self.find()
                if not matches:
                    return {"ok": True, "supported": True, "applied": False, "reason": "window_not_found", "theme": theme}
                if len(matches) > 1:
                    return {"ok": True, "supported": True, "applied": False, "reason": "ambiguous_windows", "matches": len(matches), "theme": theme}
                wid = matches[0][0]
                attrs = theme_dwm_attributes(theme)
                results = []
                for attr, value in attrs:
                    hr = self.ctl.set_dwm_attribute(wid, attr, value)
                    results.append({"attr": attr, "value": value, "hr": int(hr) if hr is not None else 0})
                try:
                    self.ctl.refresh_frame(wid)
                except Exception:  # noqa: BLE001
                    pass
                ok = all(r["hr"] == 0 for r in results)
                return {"ok": True, "supported": True, "applied": ok, "theme": theme, "attributes": results,
                        **({} if ok else {"reason": "dwm_error"})}
            except Exception as e:  # noqa: BLE001  never crash the server over a window call
                return {"ok": True, "supported": True, "applied": False, "reason": "window_error", "detail": type(e).__name__, "theme": theme}

    def apply(self, expanded):
        with self.lock:
            if not self.ctl.supported:
                return {"ok": True, "supported": False, "resized": False, "reason": "unsupported_platform"}
            try:
                matches = self.find()
                if not matches:
                    return {"ok": True, "supported": True, "resized": False, "reason": "window_not_found"}
                if len(matches) > 1:
                    return {"ok": True, "supported": True, "resized": False, "reason": "ambiguous_windows", "matches": len(matches)}
                wid = matches[0][0]
                key = str(wid)
                cur = tuple(self.ctl.get_rect(wid))
                work = tuple(self.ctl.get_work_area(wid))
                if expanded:
                    if cur[2] < NARROW_THRESHOLD:
                        self.saved[key] = cur
                        self._save()
                        target = compute_expand(cur, work, self.expanded_width)
                    elif key in self.saved:
                        target = compute_expand(self.saved[key], work, self.expanded_width)
                    else:
                        target = compute_expand(cur, work, self.expanded_width)
                else:
                    target = compute_fold(cur, self.saved.get(key), self.folded_width, work)
                if tuple(target) != cur:
                    self.ctl.set_rect(wid, target)
                return {"ok": True, "supported": True, "resized": tuple(target) != cur, "expanded": expanded,
                        "before": list(cur), "rect": list(target), "work_area": list(work)}
            except Exception as e:  # noqa: BLE001  never crash the server over a window call
                return {"ok": True, "supported": True, "resized": False, "reason": "window_error", "detail": type(e).__name__}


WINDOW_FIELDS = {"expanded", "client_width", "client_height"}


def validate_theme(data):
    if not isinstance(data, dict):
        return "payload must be a JSON object", None
    if set(data) != {"theme"}:
        extra = set(data) - {"theme"}
        if extra:
            return "unexpected field(s): %s" % ", ".join(sorted(map(str, extra)))[:120], None
        return "theme is required", None
    if data["theme"] not in ("light", "dark"):
        return "theme must be light or dark", None
    return None, {"theme": data["theme"]}


def validate_window(data):
    if not isinstance(data, dict):
        return "payload must be a JSON object", None
    extra = set(data) - WINDOW_FIELDS
    if extra:
        return "unexpected field(s): %s" % ", ".join(sorted(map(str, extra)))[:120], None
    if "expanded" not in data or not isinstance(data["expanded"], bool):
        return "expanded must be true or false", None
    for k in ("client_width", "client_height"):
        if k in data and data[k] is not None:
            v = data[k]
            if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= 100000):
                return "%s must be an integer" % k, None
    return None, {"expanded": data["expanded"]}


# ---------------------------------------------------------------- HTTP handler
class PanelServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def __init__(self, addr, handler, state):
        super().__init__(addr, handler)
        self.state = state


class Handler(BaseHTTPRequestHandler):
    server_version = "FidPanelBridge/1"
    sys_version = ""
    protocol_version = "HTTP/1.1"

    # ---- helpers
    @property
    def st(self):
        return self.server.state

    def log_message(self, fmt, *args):
        if self.st.get("verbose"):
            sys.stderr.write("%s %s\n" % (now_iso(), fmt % args))

    def _send(self, code, body=b"", ctype="application/json; charset=utf-8", extra=None, head_only=False):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not head_only and body:
            self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj), extra={"Connection": "close"} if code >= 400 else None)
        if code >= 400:
            self.close_connection = True

    def _remote_ok(self):
        ip = self.client_address[0]
        try:
            return ipaddress.ip_address(ip.split("%")[0]).is_loopback
        except ValueError:
            return False

    def _allowed_hosts(self):
        p = self.st["port"]
        return {"127.0.0.1:%d" % p, "localhost:%d" % p}

    def _host_ok(self):
        return (self.headers.get("Host") or "").strip().lower() in self._allowed_hosts()

    def _token_ok(self):
        tok = self.headers.get("X-Review-Token") or ""
        return bool(tok) and hmac.compare_digest(tok.encode("utf-8"), self.st["csrf"].encode("ascii"))

    # ---- GET
    def do_HEAD(self):
        self._get(head_only=True)

    def do_GET(self):
        self._get(head_only=False)

    def _get(self, head_only):
        if not self._remote_ok():
            return self._json(403, {"ok": False, "error": "loopback only"})
        if not self._host_ok():
            return self._json(403, {"ok": False, "error": "bad host"})
        parts = urllib.parse.urlsplit(self.path)
        path = parts.path
        if path == "/api/health":
            cfg = self.st["config"]
            return self._send(200, json.dumps({
                "ok": True,
                "bind": "127.0.0.1:%d" % self.st["port"],
                "webhook_configured": cfg.configured,
                "auth_mode": cfg.mode if cfg.configured else "none",
                "uptime_s": int(time.time() - self.st["started"]),
            }), head_only=head_only)
        if path == "/api/recent-actions":
            if not self._token_ok():
                return self._json(403, {"ok": False, "error": "bad or missing review token"})
            store = self.st["store"]
            with store.lock:
                acts = store.recent()
            return self._send(200, json.dumps({"ok": True, "actions": acts}), head_only=head_only)
        if path.startswith("/api/"):
            return self._json(404, {"ok": False, "error": "not found"})
        return self._static(path, urllib.parse.parse_qs(parts.query), head_only)

    def _resolve(self, path):
        """Map a URL path to a file inside the served root, or None."""
        try:
            rel = urllib.parse.unquote(path, errors="strict")
        except UnicodeDecodeError:
            return None
        if "\x00" in rel or "\\" in rel or ":" in rel:
            return None
        if rel in ("", "/"):
            rel = "/panel.html"
        segs = [s for s in rel.split("/") if s not in ("", ".")]
        if any(s == ".." for s in segs):
            return None
        for s in segs:
            low = s.lower()
            if low in DENY_NAMES or low.startswith(DENY_PREFIXES) or low.endswith(DENY_SUFFIXES) or any(c in low for c in DENY_CONTAINS):
                return "denied"
        root = self.st["root"]
        full = os.path.realpath(os.path.join(root, *segs))
        try:
            if os.path.commonpath([root, full]) != root:
                return None
        except ValueError:
            return None
        # deny if the real target's own name is sensitive (e.g. a symlink to a secret)
        base = os.path.basename(full).lower()
        if base in DENY_NAMES or base.startswith(".") or base.endswith(DENY_SUFFIXES) or ".secret." in base or ".before-" in base:
            return "denied"
        if not os.path.isfile(full):
            return None
        return full

    def _static(self, path, query, head_only):
        target = self._resolve(path)
        if target == "denied":
            return self._json(403, {"ok": False, "error": "forbidden"})
        if target is None:
            return self._json(404, {"ok": False, "error": "not found"})
        ext = os.path.splitext(target)[1].lower()
        ctype = MIME.get(ext) or mimetypes.guess_type(target)[0] or "application/octet-stream"
        try:
            with open(target, "rb") as f:
                data = f.read()
        except OSError:
            return self._json(404, {"ok": False, "error": "not found"})
        if os.path.basename(target).lower() == "panel.html":
            data = self._inject(data, readonly=(query.get("readonly", ["0"])[0] == "1"))
            ctype = "text/html; charset=utf-8"
        self._send(200, data, ctype, head_only=head_only)

    def _inject(self, data, readonly):
        text = data.decode("utf-8")
        if readonly:
            snippet = '<script>window.__REVIEW_BRIDGE__ = { enabled: false, readonly: true };</script>\n'
        else:
            token = html.escape(self.st["csrf"], quote=True)
            snippet = ('<meta name="review-csrf" content="%s">\n'
                       '<script>window.__REVIEW_BRIDGE__ = { enabled: true, readonly: false };</script>\n') % token
        i = text.lower().find("</head>")
        text = text[:i] + snippet + text[i:] if i >= 0 else snippet + text
        return text.encode("utf-8")

    # ---- POST
    def do_POST(self):
        if not self._remote_ok():
            return self._json(403, {"ok": False, "error": "loopback only"})
        if not self._host_ok():
            return self._json(403, {"ok": False, "error": "bad host"})
        path = urllib.parse.urlsplit(self.path).path
        if path not in ("/api/review-action", "/api/window-state", "/api/window-theme"):
            return self._json(404, {"ok": False, "error": "not found"})
        port = self.st["port"]
        origin = (self.headers.get("Origin") or "").strip().lower()
        if origin not in ("http://127.0.0.1:%d" % port, "http://localhost:%d" % port):
            return self._json(403, {"ok": False, "error": "bad origin"})
        sfs = self.headers.get("Sec-Fetch-Site")
        if sfs is not None and sfs.strip().lower() != "same-origin":
            return self._json(403, {"ok": False, "error": "cross-site request refused"})
        if not self._token_ok():
            return self._json(403, {"ok": False, "error": "bad or missing review token"})
        ctype = (self.headers.get("Content-Type") or "").strip().lower()
        if not ctype.startswith("application/json"):
            return self._json(415, {"ok": False, "error": "Content-Type must be application/json"})
        if self.headers.get("Transfer-Encoding"):
            return self._json(411, {"ok": False, "error": "Content-Length required"})
        try:
            n = int(self.headers.get("Content-Length") or "")
        except ValueError:
            return self._json(411, {"ok": False, "error": "Content-Length required"})
        if n < 0 or n > MAX_BODY:
            # drain small overruns so the client can read the error
            return self._json(413, {"ok": False, "error": "body too large"})
        raw = self.rfile.read(n) if n else b""
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return self._json(400, {"ok": False, "error": "invalid JSON"})
        if path == "/api/window-theme":
            err, clean = validate_theme(data)
            if err:
                return self._json(400, {"ok": False, "error": err})
            return self._json(200, self.st["windows"].apply_theme(clean["theme"]))
        if path == "/api/window-state":
            err, clean = validate_window(data)
            if err:
                return self._json(400, {"ok": False, "error": err})
            res = self.st["windows"].apply(clean["expanded"])
            for k in ("client_width", "client_height"):
                if isinstance(data.get(k), int):
                    res[k] = data[k]
            return self._json(200, res)
        err, clean = validate(data)
        if err:
            return self._json(400, {"ok": False, "error": err})
        return self._handle_action(clean)

    def _handle_action(self, a):
        store = self.st["store"]
        key = store.tah(a["ticket"], a["action"], a["hash"])
        with store.lock:
            dup = store.find_duplicate(a["idempotency_key"], a["ticket"], a["action"], a["hash"])
            if dup:
                return self._json(200, {"ok": True, "duplicate": True, "action": dup["action"], "ticket": dup["ticket"],
                                        "hash": dup.get("hash", ""), "submitted_at": dup.get("submitted_at", "")})
            ta = ("ta", a["ticket"], a["action"])
            if key in store.inflight or ta in store.inflight or (a["idempotency_key"] and ("i:" + a["idempotency_key"]) in store.inflight):
                return self._json(409, {"ok": False, "error": "same action already being sent"})
            store.inflight.add(key)
            store.inflight.add(ta)
            if a["idempotency_key"]:
                store.inflight.add("i:" + a["idempotency_key"])
        try:
            cfg = self.st["config"]
            submitted = now_iso()
            base = {"action": a["action"], "ticket": a["ticket"], "hash": a["hash"], "title": a["title"],
                    "note": a["note"], "idempotency_key": a["idempotency_key"], "submitted_at": submitted,
                    "epoch": time.time()}
            if not cfg.configured:
                with store.lock:
                    store.append(dict(base, result="failed", reason="bridge not configured"))
                return self._json(200, {"ok": False, "delivered": False, "error": "Review bridge is not configured on this PC"})
            payload = {"event": "panel.review_action", "source": "desktop-status-panel",
                       "action": a["action"], "ticket": a["ticket"], "hash": a["hash"], "title": a["title"],
                       "note": a["note"], "idempotency_key": a["idempotency_key"], "submitted_at": submitted,
                       "host": socket.gethostname()}
            ok, status = post_webhook(cfg, payload, self.st["allow_local_webhook"])
            if not ok:
                with store.lock:
                    store.append(dict(base, result="failed", reason=str(status)))
                return self._json(200, {"ok": False, "delivered": False, "error": "Chief of Staff webhook did not accept the action (%s)" % status})
            with store.lock:
                store.record_sent(dict(base, result="sent", webhook_status=status))
            return self._json(200, {"ok": True, "duplicate": False, "action": a["action"], "ticket": a["ticket"],
                                    "hash": a["hash"], "submitted_at": submitted})
        finally:
            with store.lock:
                store.inflight.discard(key)
                store.inflight.discard(("ta", a["ticket"], a["action"]))
                if a["idempotency_key"]:
                    store.inflight.discard("i:" + a["idempotency_key"])

    # other methods
    def do_PUT(self):
        self._json(405, {"ok": False, "error": "method not allowed"})

    do_DELETE = do_PUT
    do_PATCH = do_PUT
    do_OPTIONS = do_PUT


def _bad_chars(s):
    return any(ord(c) < 32 and c not in "\n\t" for c in s) or "\x7f" in s


def validate(data):
    if not isinstance(data, dict):
        return "payload must be a JSON object", None
    extra = set(data) - ALLOWED_FIELDS
    if extra:
        return "unexpected field(s): %s" % ", ".join(sorted(map(str, extra)))[:120], None
    action = data.get("action")
    if action not in ("accept", "send_back"):
        return "action must be accept or send_back", None
    ticket = data.get("ticket")
    if not isinstance(ticket, str) or not TICKET_RE.match(ticket):
        return "ticket must look like M-123", None
    h = data.get("hash", "")
    if h is None:
        h = ""
    if not isinstance(h, str) or (h != "" and not HASH_RE.match(h)):
        return "hash must be 7-64 hex characters or empty", None
    title = data.get("title", "")
    if title is None:
        title = ""
    if not isinstance(title, str) or len(title) > 240 or _bad_chars(title):
        return "title must be a string of at most 240 characters", None
    note = data.get("note", "")
    if note is None:
        note = ""
    if not isinstance(note, str) or len(note) > 1000 or _bad_chars(note):
        return "note must be a string of at most 1000 characters", None
    idem = data.get("idempotency_key", "")
    if idem is None:
        idem = ""
    if not isinstance(idem, str) or (idem and not IDEM_RE.match(idem)):
        return "idempotency_key must be 1-128 characters of letters, digits, . _ : -", None
    if action == "accept":
        note = note  # allowed but not required
    return None, {"action": action, "ticket": ticket, "hash": h.lower(), "title": title.strip(),
                  "note": note.strip(), "idempotency_key": idem}


# ---------------------------------------------------------------- main
def default_config_path():
    env = os.environ.get("REVIEW_BRIDGE_CONFIG")
    if env:
        return env
    return os.path.join(HERE, "review-bridge.secret.json")


def default_log_path(config_path):
    # keep the audit log next to the secret config (outside synced folders), not in the served folder
    return os.path.join(os.path.dirname(os.path.abspath(config_path)), "review-actions-log.jsonl")


def build_state(args):
    root = os.path.realpath(args.dir or HERE)
    cfg_path = args.config or default_config_path()
    log_path = args.log or default_log_path(cfg_path)
    return {
        "root": root,
        "port": args.port,
        "csrf": secrets.token_hex(32),
        "config": BridgeConfig(cfg_path),
        "config_path": cfg_path,
        "store": ActionStore(log_path),
        "allow_local_webhook": bool(args.allow_local_webhook),
        "started": time.time(),
        "verbose": bool(args.verbose),
        "windows": WindowManager(
            getattr(args, "window_controller", None) or make_window_controller(),
            folded_width=getattr(args, "folded_width", FOLDED_WIDTH_DEFAULT),
            expanded_width=getattr(args, "expanded_width", EXPANDED_WIDTH_DEFAULT),
            state_path=os.path.join(os.path.dirname(os.path.abspath(log_path)), "window-state.json"),
        ),
    }


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description="Localhost status-panel review bridge")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=int(os.environ.get("PANEL_PORT", "8765")))
    ap.add_argument("--dir", default=os.environ.get("PANEL_DIR") or HERE)
    ap.add_argument("--config", default=None)
    ap.add_argument("--log", default=None)
    ap.add_argument("--allow-local-webhook", action="store_true", help="tests only: allow http://127.0.0.1 webhook URL")
    ap.add_argument("--verbose", action="store_true")
    ap.add_argument("--folded-width", type=int, default=FOLDED_WIDTH_DEFAULT)
    ap.add_argument("--expanded-width", type=int, default=EXPANDED_WIDTH_DEFAULT)
    return ap.parse_args(argv)


def main(argv=None):
    args = parse_args(argv)
    if args.host != "127.0.0.1":
        sys.stderr.write("refusing to bind to %r: this server is loopback-only (127.0.0.1)\n" % args.host)
        return 2
    if not (1 <= args.port <= 65535):
        sys.stderr.write("bad port\n")
        return 2
    if not os.path.isdir(args.dir):
        sys.stderr.write("served folder not found: %s\n" % args.dir)
        return 2
    if not (200 <= args.folded_width <= 4000) or not (args.folded_width < args.expanded_width <= 8000):
        sys.stderr.write("bad --folded-width / --expanded-width\n")
        return 2
    state = build_state(args)
    try:
        srv = PanelServer(("127.0.0.1", args.port), Handler, state)
    except OSError as e:
        sys.stderr.write("cannot listen on 127.0.0.1:%d: %s\n" % (args.port, e))
        return 2
    state["port"] = srv.server_address[1]
    cfg = state["config"]
    print("panel server on http://127.0.0.1:%d/panel.html  (served folder: %s)" % (state["port"], state["root"]), flush=True)
    print("review bridge: %s%s" % ("configured, auth_mode=%s" % cfg.mode if cfg.configured else "NOT configured",
                                   "" if cfg.configured else " (%s)" % cfg.error), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
