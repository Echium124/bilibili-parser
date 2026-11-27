"""Pure Python stdlib Bilibili Web API client with WBI signing and QR login."""

from __future__ import annotations

import hashlib
import http.cookiejar
import ipaddress
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from pathlib import Path
from typing import Any

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

TRUSTED_COOKIE_HOSTS = frozenset({"api.bilibili.com", "passport.bilibili.com", "www.bilibili.com"})
TRUSTED_SHORTLINK_SUFFIXES = (".b23.tv", ".bili2233.cn", ".bilibili.com")
TRUSTED_SUBTITLE_SUFFIXES = (".hdslb.com", ".bilibili.com", ".bilivideo.com", ".bilivideo.cn")
_FAKE_IP_V4_NET = ipaddress.IPv4Network("198.18.0.0/15")

MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

PLUGIN_ROOT = Path(__file__).resolve().parents[3]
AUTH_DIR = PLUGIN_ROOT / ".auth"
COOKIES_FILE = AUTH_DIR / "cookies.json"
PENDING_QR_FILE = AUTH_DIR / "pending_qr.json"
CACHE_DIR = PLUGIN_ROOT / ".cache"
SESSION_META_FILE = CACHE_DIR / "session_meta.json"
VENV_DIR = PLUGIN_ROOT / ".venv"

_VENV_BOOTSTRAPPED = False


def bootstrap_venv_site_packages() -> bool:
    """Append the plugin's isolated .venv site-packages to sys.path if present."""
    global _VENV_BOOTSTRAPPED
    if _VENV_BOOTSTRAPPED:
        return True

    candidates = [
        VENV_DIR / "Lib" / "site-packages",  # Windows
        *sorted((VENV_DIR / "lib").glob("python*/site-packages")),  # POSIX
    ]
    for path in candidates:
        if path.is_dir():
            path_str = str(path)
            if path_str not in sys.path:
                sys.path.append(path_str)
            _VENV_BOOTSTRAPPED = True
            return True
    return False


def get_mixin_key(img_key: str, sub_key: str) -> str:
    """Derive the 32-char WBI mixin key from img_key and sub_key."""
    orig = img_key + sub_key
    return "".join(orig[i] for i in MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def sign_wbi(
    params: dict[str, Any],
    img_key: str,
    sub_key: str,
    wts: int | None = None,
) -> str:
    """Sign query parameters using Bilibili's WBI algorithm."""
    mixin_key = get_mixin_key(img_key, sub_key)
    signed = dict(params)
    signed["wts"] = int(time.time()) if wts is None else int(wts)
    sorted_items = sorted(signed.items(), key=lambda kv: kv[0])
    filtered = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in sorted_items
    }
    query = urllib.parse.urlencode(filtered, quote_via=urllib.parse.quote)
    w_rid = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return f"{query}&w_rid={w_rid}"


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def parse_timestamp(value: str | int | float) -> float:
    """Parse seconds, MM:SS, or HH:MM:SS into float seconds."""
    if isinstance(value, (int, float)):
        if value < 0:
            raise ValueError(f"Timestamp must be non-negative: {value}")
        return float(value)

    text = str(value).strip()
    if not text:
        raise ValueError("Empty timestamp")

    if re.fullmatch(r"\d+(\.\d+)?", text):
        return float(text)

    parts = text.split(":")
    if len(parts) not in (2, 3):
        raise ValueError(f"Invalid timestamp format: {value!r} (expected SS, MM:SS, or HH:MM:SS)")

    try:
        nums = [float(p) for p in parts]
    except ValueError as exc:
        raise ValueError(f"Invalid timestamp numbers: {value!r}") from exc

    if any(n < 0 for n in nums):
        raise ValueError(f"Negative component in timestamp: {value!r}")

    if len(nums) == 2:
        minutes, secs = nums
        return minutes * 60.0 + secs
    hours, minutes, secs = nums
    return hours * 3600.0 + minutes * 60.0 + secs


def _extract_url_from_text(raw_text: str) -> str | None:
    match = re.search(r"https?://[^\s<>\"'\]）】]+", raw_text)
    if not match:
        return None
    return match.group(0).rstrip(".,;:!?)】）'\"")


def _follow_short_url(url: str, timeout: int = 15) -> str:
    req_headers = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    }
    with safe_urlopen(
        url,
        headers=req_headers,
        timeout=timeout,
        allowed_host_suffixes=TRUSTED_SHORTLINK_SUFFIXES,
        allow_cookies=False,
    ) as resp:
        return resp.geturl()


def resolve_input(raw_text: str, follow_redirect: bool = True) -> dict[str, Any]:
    """Resolve URL, short link, mobile share text, BV/av ID, and page index."""
    text = (raw_text or "").strip()
    if not text:
        raise ValueError("Input cannot be empty")

    url = _extract_url_from_text(text)
    resolved_url = url

    if url and follow_redirect:
        parsed = urllib.parse.urlparse(url)
        host = (parsed.hostname or "").lower()
        if host in {"b23.tv", "bili2233.cn"} or host.endswith(".b23.tv"):
            try:
                resolved_url = _follow_short_url(url)
            except Exception as exc:
                raise ValueError(f"Failed to resolve short link {url}: {exc}") from exc

    target_str = resolved_url or text

    # Bangumi detection (ep / ss)
    bangumi_match = re.search(r"/bangumi/play/((?:ep|ss)\d+)", target_str, re.IGNORECASE)
    if bangumi_match:
        ep_or_ss = bangumi_match.group(1)
        return {
            "media_type": "bangumi",
            "bangumi_id": ep_or_ss,
            "resolved_url": resolved_url or target_str,
            "error": (
                f"Detected Bilibili Bangumi/PGC link ({ep_or_ss}). "
                "This parser supports UGC videos (BV/av); Bangumi episodes often have region/DRM/VIP restrictions."
            ),
        }

    # Page index (?p=N)
    page = 1
    if resolved_url:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(resolved_url).query)
        if "p" in qs and qs["p"]:
            try:
                page = max(1, int(qs["p"][0]))
            except ValueError:
                page = 1
    else:
        p_match = re.search(r"[?&]p=(\d+)", target_str)
        if p_match:
            page = max(1, int(p_match.group(1)))

    bv_match = re.search(r"(BV[0-9A-Za-z]{10})", target_str)
    if bv_match:
        return {
            "media_type": "video",
            "bvid": bv_match.group(1),
            "aid": None,
            "page": page,
            "resolved_url": resolved_url or f"https://www.bilibili.com/video/{bv_match.group(1)}",
        }

    av_match = re.search(r"(?:^|[^0-9A-Za-z_])av(\d+)", target_str, re.IGNORECASE)
    if av_match:
        aid = int(av_match.group(1))
        return {
            "media_type": "video",
            "bvid": None,
            "aid": aid,
            "page": page,
            "resolved_url": resolved_url or f"https://www.bilibili.com/video/av{aid}",
        }

    raise ValueError(f"Could not find a valid Bilibili BV/av ID or URL in: {raw_text!r}")


def format_subtitle_lines(body: list[dict[str, Any]]) -> str:
    """Convert Bilibili subtitle JSON body items into compact [MM:SS] lines."""
    lines: list[str] = []
    for item in body:
        content = str(item.get("content", "")).strip()
        if not content:
            continue
        start_sec = float(item.get("from", 0.0) or 0.0)
        lines.append(f"[{format_timestamp(start_sec)}] {content}")
    return "\n".join(lines)


def parse_danmaku_xml(raw_bytes: bytes, duration: int, top_windows: int = 6) -> dict[str, Any]:
    """Decompress Bilibili danmaku list.so bytes and summarize high-density windows."""
    xml_bytes = raw_bytes
    for wbits in (-zlib.MAX_WBITS, zlib.MAX_WBITS, 16 + zlib.MAX_WBITS):
        try:
            xml_bytes = zlib.decompress(raw_bytes, wbits)
            break
        except zlib.error:
            continue

    xml_text = xml_bytes.decode("utf-8", errors="replace")
    root = ET.fromstring(xml_text)
    entries: list[tuple[float, str]] = []
    for elem in root.findall("d"):
        p_attr = elem.attrib.get("p", "")
        text = (elem.text or "").strip()
        if not p_attr or not text:
            continue
        try:
            sec = float(p_attr.split(",", 1)[0])
        except ValueError:
            continue
        entries.append((max(0.0, sec), text))

    total_count = len(entries)
    if total_count == 0:
        return {"total_count": 0, "bucket_sec": 0, "windows": []}

    eff_duration = max(1, int(duration or 0), int(max(sec for sec, _ in entries)) + 1)
    bucket_sec = max(15, min(60, eff_duration // 15 or 15))
    buckets: dict[int, list[str]] = {}
    for sec, text in entries:
        idx = int(sec // bucket_sec)
        buckets.setdefault(idx, []).append(text)

    ranked = sorted(buckets.items(), key=lambda kv: len(kv[1]), reverse=True)[:top_windows]
    windows: list[dict[str, Any]] = []
    for idx, texts in sorted(ranked, key=lambda kv: kv[0]):
        start_sec = idx * bucket_sec
        end_sec = min(eff_duration, (idx + 1) * bucket_sec)
        freq: dict[str, int] = {}
        for t in texts:
            norm = re.sub(r"\s+", " ", t).strip()
            if norm:
                freq[norm] = freq.get(norm, 0) + 1
        samples = [
            k for k, _ in sorted(freq.items(), key=lambda kv: kv[1], reverse=True)[:5]
        ]
        windows.append(
            {
                "start_sec": start_sec,
                "end_sec": end_sec,
                "start_ts": format_timestamp(start_sec),
                "end_ts": format_timestamp(end_sec),
                "count": len(texts),
                "samples": samples,
            }
        )

    return {
        "total_count": total_count,
        "bucket_sec": bucket_sec,
        "windows": windows,
    }


def _read_json_file(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _write_json_file(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def _parse_cookie_string(raw: str) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for part in raw.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                cookies[k.strip()] = v.strip()
    return cookies


class BiliAPIError(RuntimeError):
    """Raised when Bilibili returns an API-level error."""

    def __init__(self, code: int | str, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"Bilibili API error {code}: {message}")


def _host_matches_suffixes(host: str, suffixes: tuple[str, ...]) -> bool:
    norm = host.rstrip(".").lower()
    for suffix in suffixes:
        s = suffix.lower()
        base = s.lstrip(".")
        if norm == base or norm.endswith(s):
            return True
    return False


def _is_forbidden_ip(
    ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address,
    allow_fake_ip: bool = False,
) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped:
        ip_obj = ip_obj.ipv4_mapped
    if ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast or ip_obj.is_unspecified:
        return True
    if allow_fake_ip and isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _FAKE_IP_V4_NET:
        return False
    return bool(ip_obj.is_private or ip_obj.is_reserved)


def validate_url_target(
    url: str,
    *,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    allowed_hosts: frozenset[str] | None = None,
    allowed_host_suffixes: tuple[str, ...] | None = None,
    require_https: bool = False,
) -> urllib.parse.ParseResult:
    """Validate URL scheme, host boundary, and resolved IP addresses before opening."""
    parsed = urllib.parse.urlparse(url)
    scheme = (parsed.scheme or "").lower()
    eff_schemes = ("https",) if require_https else tuple(s.lower() for s in allowed_schemes)
    if scheme not in eff_schemes:
        raise BiliAPIError("UNSAFE_URL", f"Disallowed URL scheme: {scheme or '<empty>'}")

    host = (parsed.hostname or "").rstrip(".").lower()
    if not host:
        raise BiliAPIError("UNSAFE_URL", f"URL missing host: {url}")
    if host == "localhost" or host.endswith(".localhost") or host.endswith(".local"):
        raise BiliAPIError("UNSAFE_URL", f"Refusing local hostname: {host}")

    if allowed_hosts is not None and host not in {h.lower() for h in allowed_hosts}:
        raise BiliAPIError("UNSAFE_URL", f"Untrusted host for this operation: {host}")
    if allowed_host_suffixes is not None and not _host_matches_suffixes(host, allowed_host_suffixes):
        raise BiliAPIError("UNSAFE_URL", f"Host outside allowed domain suffixes: {host}")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip, allow_fake_ip=False):
            raise BiliAPIError("UNSAFE_URL", f"Refusing forbidden IP address: {host}")
        return parsed

    proxies = urllib.request.getproxies()
    has_proxy = bool(proxies.get(scheme) or proxies.get("all"))
    allow_fake_ip_env = os.environ.get("BILIBILI_ALLOW_PROXY_FAKE_IP", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    allow_fake_ip = has_proxy or allow_fake_ip_env
    port = parsed.port or (443 if scheme == "https" else 80)
    try:
        addr_infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        if has_proxy:
            return parsed
        raise BiliAPIError("UNSAFE_URL", f"Failed to resolve host {host}: {exc}") from exc

    for info in addr_infos:
        ip_str = str(info[4][0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_str)
        except ValueError:
            continue
        if _is_forbidden_ip(ip_obj, allow_fake_ip=allow_fake_ip):
            raise BiliAPIError("UNSAFE_URL", f"Host {host} resolved to forbidden IP {ip_str}")

    return parsed


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Redirect handler enforcing per-hop URL validation and cross-host cookie stripping."""

    def __init__(
        self,
        *,
        allowed_schemes: tuple[str, ...],
        allowed_hosts: frozenset[str] | None,
        allowed_host_suffixes: tuple[str, ...] | None,
        max_redirects: int = 5,
    ) -> None:
        super().__init__()
        self.allowed_schemes = allowed_schemes
        self.allowed_hosts = allowed_hosts
        self.allowed_host_suffixes = allowed_host_suffixes
        self.max_redirects = max_redirects

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target_url = urllib.parse.urljoin(req.full_url, newurl)
        new_parsed = validate_url_target(
            target_url,
            allowed_schemes=self.allowed_schemes,
            allowed_hosts=self.allowed_hosts,
            allowed_host_suffixes=self.allowed_host_suffixes,
        )
        new_req = super().redirect_request(req, fp, code, msg, headers, target_url)
        if new_req is None:
            return None

        old_parsed = urllib.parse.urlparse(req.full_url)
        old_host = (old_parsed.hostname or "").rstrip(".").lower()
        new_host = (new_parsed.hostname or "").rstrip(".").lower()
        old_port = old_parsed.port or (443 if (old_parsed.scheme or "").lower() == "https" else 80)
        new_port = new_parsed.port or (443 if (new_parsed.scheme or "").lower() == "https" else 80)
        cookie_safe = (
            new_parsed.scheme.lower() == "https"
            and new_host in TRUSTED_COOKIE_HOSTS
            and new_host == old_host
            and old_port == new_port
        )
        if not cookie_safe:
            for hdr_dict in (new_req.headers, new_req.unredirected_hdrs):
                for key in list(hdr_dict.keys()):
                    if key.lower() in {"cookie", "authorization"}:
                        hdr_dict.pop(key, None)
        return new_req


def safe_urlopen(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    timeout: int = 20,
    allowed_schemes: tuple[str, ...] = ("http", "https"),
    allowed_hosts: frozenset[str] | None = None,
    allowed_host_suffixes: tuple[str, ...] | None = None,
    allow_cookies: bool = False,
    cookie_jar: http.cookiejar.CookieJar | None = None,
    max_redirects: int = 5,
):
    """Open an HTTP/HTTPS URL through a restricted opener with strict cookie boundaries."""
    req_headers = dict(headers or {})
    has_cookie_hdr = any(k.lower() == "cookie" for k in req_headers)
    if has_cookie_hdr and not allow_cookies:
        for key in list(req_headers.keys()):
            if key.lower() == "cookie":
                req_headers.pop(key, None)
        has_cookie_hdr = False

    if allow_cookies:
        validate_url_target(
            url,
            allowed_schemes=("https",),
            allowed_hosts=TRUSTED_COOKIE_HOSTS,
            require_https=True,
        )

    validate_url_target(
        url,
        allowed_schemes=allowed_schemes,
        allowed_hosts=allowed_hosts,
        allowed_host_suffixes=allowed_host_suffixes,
    )

    redirect_handler = _SafeRedirectHandler(
        allowed_schemes=allowed_schemes,
        allowed_hosts=allowed_hosts,
        allowed_host_suffixes=allowed_host_suffixes,
        max_redirects=max_redirects,
    )
    redirect_handler.max_redirections = max_redirects
    handlers: list[urllib.request.BaseHandler] = [
        urllib.request.ProxyHandler(),
        urllib.request.UnknownHandler(),
        urllib.request.HTTPHandler(),
        urllib.request.HTTPSHandler(),
        urllib.request.HTTPDefaultErrorHandler(),
        redirect_handler,
        urllib.request.HTTPErrorProcessor(),
    ]
    if cookie_jar is not None:
        handlers.append(urllib.request.HTTPCookieProcessor(cookie_jar))

    opener = urllib.request.OpenerDirector()
    for handler in handlers:
        opener.add_handler(handler)

    req = urllib.request.Request(url, headers=req_headers, method="GET")
    return opener.open(req, timeout=timeout)


def invalidate_inspect_caches() -> int:
    """Remove all cached inspect JSON files when auth state changes."""
    if not CACHE_DIR.is_dir():
        return 0
    removed = 0
    for path in CACHE_DIR.glob("*/inspect*.json"):
        if path.is_file():
            path.unlink(missing_ok=True)
            removed += 1
    return removed


class BiliClient:
    """Stateful Bilibili Web API client handling buvid3, WBI keys, and SESSDATA."""

    def __init__(
        self,
        timeout: int = 20,
        *,
        load_auth: bool = True,
        cookies: dict[str, str] | None = None,
    ) -> None:
        self.timeout = timeout
        self.cookies: dict[str, str] = {}
        self.cookie_source: str = "anonymous"
        self._session_meta: dict[str, Any] = _read_json_file(SESSION_META_FILE)
        if load_auth:
            self._load_auth_cookies()
        else:
            clean = {str(k): str(v) for k, v in (cookies or {}).items() if v}
            if clean:
                self.cookies.update(clean)
                self.cookie_source = "candidate"
            for key in ("buvid3", "buvid4"):
                if not self.cookies.get(key) and self._session_meta.get(key):
                    self.cookies[key] = str(self._session_meta[key])

    def _load_auth_cookies(self) -> None:
        env_cookie = os.environ.get("BILIBILI_COOKIE", "").strip()
        env_sessdata = os.environ.get("BILIBILI_SESSDATA", "").strip()

        if env_cookie:
            self.cookies.update(_parse_cookie_string(env_cookie))
            if self.cookies.get("SESSDATA"):
                self.cookie_source = "env:BILIBILI_COOKIE"
        elif env_sessdata:
            self.cookies["SESSDATA"] = env_sessdata
            self.cookie_source = "env:BILIBILI_SESSDATA"
        else:
            stored = _read_json_file(COOKIES_FILE)
            saved_cookies = stored.get("cookies") if isinstance(stored.get("cookies"), dict) else {}
            if saved_cookies.get("SESSDATA"):
                self.cookies.update({str(k): str(v) for k, v in saved_cookies.items() if v})
                self.cookie_source = "file:.auth/cookies.json"

        # Merge cached buvid3/buvid4 if not already present
        for key in ("buvid3", "buvid4"):
            if not self.cookies.get(key) and self._session_meta.get(key):
                self.cookies[key] = str(self._session_meta[key])

    def has_login_cookie(self) -> bool:
        return bool(self.cookies.get("SESSDATA"))

    def auth_cache_key(self) -> str:
        """Return a stable, non-secret cache scope identifier for the active session."""
        if not self.has_login_cookie():
            return "anon"
        sess_hash = hashlib.sha256(self.cookies.get("SESSDATA", "").encode("utf-8")).hexdigest()[:8]
        uid_raw = str(self.cookies.get("DedeUserID", "") or "")
        uid_clean = re.sub(r"[^0-9A-Za-z]+", "", uid_raw)
        if uid_clean:
            return f"uid{uid_clean}_{sess_hash}"
        return f"auth_{sess_hash}"

    def _cookie_header(self) -> str:
        return "; ".join(f"{k}={v}" for k, v in self.cookies.items() if v)

    def _request_bytes(
        self,
        url: str,
        referer: str = "https://www.bilibili.com/",
        include_cookies: bool = True,
        allowed_hosts: frozenset[str] | None = None,
        allowed_host_suffixes: tuple[str, ...] | None = None,
    ) -> bytes:
        headers = {
            "User-Agent": UA,
            "Referer": referer,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        }
        allow_cookies = False
        if include_cookies:
            cookie_str = self._cookie_header()
            if cookie_str:
                headers["Cookie"] = cookie_str
                allow_cookies = True

        try:
            with safe_urlopen(
                url,
                headers=headers,
                timeout=self.timeout,
                allowed_hosts=allowed_hosts,
                allowed_host_suffixes=allowed_host_suffixes,
                allow_cookies=allow_cookies,
            ) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            if exc.code == 412:
                raise BiliAPIError(
                    412,
                    "HTTP 412 Precondition Failed (Bilibili rate-limit/risk control). "
                    "Try again shortly or authenticate via `login`.",
                ) from exc
            raise BiliAPIError(exc.code, f"HTTP {exc.code}: {exc.reason}") from exc

    def _request_json(
        self,
        url: str,
        referer: str = "https://www.bilibili.com/",
        include_cookies: bool = True,
        allowed_hosts: frozenset[str] | None = None,
        allowed_host_suffixes: tuple[str, ...] | None = None,
    ) -> dict[str, Any]:
        raw = self._request_bytes(
            url,
            referer=referer,
            include_cookies=include_cookies,
            allowed_hosts=allowed_hosts,
            allowed_host_suffixes=allowed_host_suffixes,
        )
        return json.loads(raw.decode("utf-8"))

    def ensure_buvid(self, force_refresh: bool = False, persist: bool = True) -> None:
        now = time.time()
        expires_at = float(self._session_meta.get("buvid_expires_at", 0) or 0)
        if not force_refresh and self.cookies.get("buvid3") and now < expires_at:
            return

        try:
            res = self._request_json(
                "https://api.bilibili.com/x/frontend/finger/spi",
                include_cookies=False,
            )
            data = res.get("data") or {}
            b_3 = data.get("b_3", "")
            b_4 = data.get("b_4", "")
            if b_3:
                self.cookies["buvid3"] = b_3
                self._session_meta["buvid3"] = b_3
            if b_4:
                self.cookies["buvid4"] = b_4
                self._session_meta["buvid4"] = b_4
            self._session_meta["buvid_expires_at"] = now + 24 * 3600
            if persist:
                _write_json_file(SESSION_META_FILE, self._session_meta)
        except Exception:
            # Non-fatal if already present or transient network hiccup
            pass

    def ensure_wbi_keys(self, force_refresh: bool = False) -> tuple[str, str]:
        self.ensure_buvid()
        now = time.time()
        expires_at = float(self._session_meta.get("wbi_expires_at", 0) or 0)
        cached_img = self._session_meta.get("img_key", "")
        cached_sub = self._session_meta.get("sub_key", "")
        if not force_refresh and cached_img and cached_sub and now < expires_at:
            return str(cached_img), str(cached_sub)

        nav = self._request_json("https://api.bilibili.com/x/web-interface/nav")
        wbi_img = (nav.get("data") or {}).get("wbi_img") or {}
        img_url = str(wbi_img.get("img_url", ""))
        sub_url = str(wbi_img.get("sub_url", ""))
        img_key = img_url.rsplit("/", 1)[-1].split(".")[0] if img_url else ""
        sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0] if sub_url else ""
        if not img_key or not sub_key:
            raise BiliAPIError(-1, "Failed to extract WBI keys from nav endpoint")

        self._session_meta["img_key"] = img_key
        self._session_meta["sub_key"] = sub_key
        self._session_meta["wbi_expires_at"] = now + 6 * 3600
        _write_json_file(SESSION_META_FILE, self._session_meta)
        return img_key, sub_key

    def _get_json_wbi(
        self,
        base_url: str,
        params: dict[str, Any],
        referer: str = "https://www.bilibili.com/",
    ) -> dict[str, Any]:
        for attempt in range(2):
            img_key, sub_key = self.ensure_wbi_keys(force_refresh=(attempt > 0))
            qs = sign_wbi(params, img_key, sub_key)
            data = self._request_json(f"{base_url}?{qs}", referer=referer)
            if data.get("code") == -352 and attempt == 0:
                continue
            return data
        return {}

    def get_auth_status(self, persist_session_meta: bool = True) -> dict[str, Any]:
        self.ensure_buvid(persist=persist_session_meta)
        nav = self._request_json("https://api.bilibili.com/x/web-interface/nav")
        data = nav.get("data") or {}
        is_login = bool(data.get("isLogin"))
        vip_label = ((data.get("vip") or {}).get("label") or {}).get("text") or ""
        return {
            "logged_in": is_login,
            "has_cookie": self.has_login_cookie(),
            "source": self.cookie_source,
            "uname": data.get("uname") if is_login else None,
            "mid": data.get("mid") if is_login else None,
            "vip_label": vip_label if is_login else None,
        }

    def get_video_info(self, bvid: str | None = None, aid: int | None = None) -> dict[str, Any]:
        self.ensure_buvid()
        if bvid:
            query = urllib.parse.urlencode({"bvid": bvid})
        elif aid is not None:
            query = urllib.parse.urlencode({"aid": aid})
        else:
            raise ValueError("Either bvid or aid must be provided")

        res = self._request_json(f"https://api.bilibili.com/x/web-interface/view?{query}")
        code = res.get("code")
        if code != 0:
            raise BiliAPIError(code, res.get("message", "Failed to fetch video info"))

        d = res.get("data") or {}
        pages = [
            {
                "page": int(p.get("page", idx + 1)),
                "cid": int(p.get("cid", 0)),
                "part": str(p.get("part", "")),
                "duration": int(p.get("duration", 0)),
                "duration_ts": format_timestamp(int(p.get("duration", 0))),
            }
            for idx, p in enumerate(d.get("pages") or [])
        ]
        owner = d.get("owner") or {}
        stat = d.get("stat") or {}
        rights = d.get("rights") or {}

        return {
            "bvid": d.get("bvid"),
            "aid": int(d.get("aid", 0)),
            "cid": int(d.get("cid", 0)),
            "title": str(d.get("title", "")),
            "desc": str(d.get("desc", "")),
            "duration": int(d.get("duration", 0)),
            "duration_ts": format_timestamp(int(d.get("duration", 0))),
            "pubdate": int(d.get("pubdate", 0)),
            "pic": str(d.get("pic", "")),
            "tname": str(d.get("tname", "")),
            "owner": {
                "mid": int(owner.get("mid", 0)),
                "name": str(owner.get("name", "")),
            },
            "stat": {
                "view": int(stat.get("view", 0)),
                "danmaku": int(stat.get("danmaku", 0)),
                "reply": int(stat.get("reply", 0)),
                "favorite": int(stat.get("favorite", 0)),
                "coin": int(stat.get("coin", 0)),
                "like": int(stat.get("like", 0)),
            },
            "rights": {
                "is_stein_gate": bool(rights.get("is_stein_gate")),
                "is_cooperation": bool(rights.get("is_cooperation")),
                "ugc_pay": bool(rights.get("ugc_pay")),
                "elec": bool(rights.get("elec")),
            },
            "is_upower_exclusive": bool(d.get("is_upower_exclusive")),
            "pages": pages,
        }

    def get_subtitles(self, bvid: str, cid: int) -> dict[str, Any]:
        referer = f"https://www.bilibili.com/video/{bvid}"
        try:
            res = self._get_json_wbi(
                "https://api.bilibili.com/x/player/wbi/v2",
                {"bvid": bvid, "cid": cid},
                referer=referer,
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, BiliAPIError) else "NETWORK_ERROR"
            return {
                "status": "upstream_error",
                "available": False,
                "need_login_subtitle": False,
                "track_count": 0,
                "tracks": [],
                "language": None,
                "language_doc": None,
                "text": "",
                "error_code": err_code,
                "error": str(exc),
            }

        code = res.get("code")
        if code != 0:
            status = "login_required" if (code == -101 and not self.has_login_cookie()) else "upstream_error"
            return {
                "status": status,
                "available": False,
                "need_login_subtitle": code == -101,
                "track_count": 0,
                "tracks": [],
                "language": None,
                "language_doc": None,
                "text": "",
                "error_code": code,
                "error": str(res.get("message") or f"Subtitle API error {code}"),
            }

        data = res.get("data") or {}
        need_login = bool(data.get("need_login_subtitle"))
        raw_subs = (data.get("subtitle") or {}).get("subtitles") or []
        tracks = [
            {
                "lan": str(s.get("lan", "")),
                "lan_doc": str(s.get("lan_doc", "")),
                "subtitle_url": (
                    f"https:{s['subtitle_url']}"
                    if str(s.get("subtitle_url", "")).startswith("//")
                    else str(s.get("subtitle_url", ""))
                ),
            }
            for s in raw_subs
            if s.get("subtitle_url")
        ]

        if not tracks:
            status = "login_required" if (need_login and not self.has_login_cookie()) else "absent"
            return {
                "status": status,
                "available": False,
                "need_login_subtitle": need_login,
                "track_count": 0,
                "tracks": [],
                "language": None,
                "language_doc": None,
                "text": "",
            }

        priority = ["zh-CN", "zh-Hans", "zh-Hant", "ai-zh", "en-US", "ai-en"]
        chosen = tracks[0]
        for lan in priority:
            match = next((t for t in tracks if t["lan"] == lan), None)
            if match:
                chosen = match
                break

        try:
            sub_json = self._request_json(
                chosen["subtitle_url"],
                referer=referer,
                include_cookies=False,
                allowed_host_suffixes=TRUSTED_SUBTITLE_SUFFIXES,
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, BiliAPIError) else "NETWORK_ERROR"
            return {
                "status": "upstream_error",
                "available": False,
                "need_login_subtitle": need_login,
                "track_count": len(tracks),
                "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"]} for t in tracks],
                "language": chosen["lan"],
                "language_doc": chosen["lan_doc"],
                "text": "",
                "error_code": err_code,
                "error": f"Failed to download subtitle track: {exc}",
            }

        if not isinstance(sub_json, dict):
            return {
                "status": "upstream_error",
                "available": False,
                "need_login_subtitle": need_login,
                "track_count": len(tracks),
                "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"]} for t in tracks],
                "language": chosen["lan"],
                "language_doc": chosen["lan_doc"],
                "text": "",
                "error_code": "INVALID_SUBTITLE_PAYLOAD",
                "error": "Subtitle track payload is not a JSON object.",
            }

        sub_code = sub_json.get("code")
        if sub_code not in (0, None):
            return {
                "status": "upstream_error",
                "available": False,
                "need_login_subtitle": need_login,
                "track_count": len(tracks),
                "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"]} for t in tracks],
                "language": chosen["lan"],
                "language_doc": chosen["lan_doc"],
                "text": "",
                "error_code": sub_code,
                "error": str(sub_json.get("message") or f"Subtitle payload error {sub_code}"),
            }

        body = sub_json.get("body")
        if not isinstance(body, list) or any(not isinstance(item, dict) for item in body):
            return {
                "status": "upstream_error",
                "available": False,
                "need_login_subtitle": need_login,
                "track_count": len(tracks),
                "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"]} for t in tracks],
                "language": chosen["lan"],
                "language_doc": chosen["lan_doc"],
                "text": "",
                "error_code": "INVALID_SUBTITLE_PAYLOAD",
                "error": "Subtitle track payload missing valid 'body' list.",
            }

        formatted = format_subtitle_lines(body)
        return {
            "status": "available" if formatted else "absent",
            "available": bool(formatted),
            "need_login_subtitle": need_login,
            "track_count": len(tracks),
            "tracks": [{"lan": t["lan"], "lan_doc": t["lan_doc"]} for t in tracks],
            "language": chosen["lan"],
            "language_doc": chosen["lan_doc"],
            "text": formatted,
        }

    def get_ai_conclusion(self, bvid: str, cid: int, up_mid: int) -> dict[str, Any]:
        if not self.has_login_cookie():
            return {"status": "login_required", "available": False, "summary": "", "outline": []}
        referer = f"https://www.bilibili.com/video/{bvid}"
        try:
            res = self._get_json_wbi(
                "https://api.bilibili.com/x/web-interface/view/conclusion/get",
                {"bvid": bvid, "cid": cid, "up_mid": up_mid},
                referer=referer,
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, BiliAPIError) else "NETWORK_ERROR"
            return {
                "status": "upstream_error",
                "available": False,
                "summary": "",
                "outline": [],
                "error_code": err_code,
                "error": str(exc),
            }

        code = res.get("code")
        if code == -101:
            return {"status": "login_required", "available": False, "summary": "", "outline": []}
        if code != 0:
            return {
                "status": "upstream_error",
                "available": False,
                "summary": "",
                "outline": [],
                "error_code": code,
                "error": str(res.get("message") or f"AI conclusion API error {code}"),
            }

        model_result = (res.get("data") or {}).get("model_result") or {}
        summary = str(model_result.get("summary") or "").strip()
        outline_raw = model_result.get("outline") or []
        outline: list[dict[str, Any]] = []
        for sec in outline_raw:
            part_outline = []
            for p in sec.get("part_outline") or []:
                ts = int(p.get("timestamp", 0))
                part_outline.append(
                    {
                        "timestamp": ts,
                        "ts": format_timestamp(ts),
                        "content": str(p.get("content", "")).strip(),
                    }
                )
            outline.append(
                {
                    "title": str(sec.get("title", "")).strip(),
                    "timestamp": int(sec.get("timestamp", 0)),
                    "ts": format_timestamp(int(sec.get("timestamp", 0))),
                    "items": part_outline,
                }
            )

        if not summary and not outline:
            return {"status": "absent", "available": False, "summary": "", "outline": []}
        return {"status": "available", "available": True, "summary": summary, "outline": outline}

    def get_top_comments_result(self, aid: int, bvid: str, limit: int = 10) -> dict[str, Any]:
        if limit <= 0:
            return {"status": "skipped", "available": False, "items": []}
        referer = f"https://www.bilibili.com/video/{bvid}"
        try:
            res = self._get_json_wbi(
                "https://api.bilibili.com/x/v2/reply/wbi/main",
                {
                    "type": 1,
                    "oid": aid,
                    "mode": 3,
                    "plat": 1,
                    "seek_rpid": "",
                    "web_location": "1315875",
                },
                referer=referer,
            )
        except Exception as exc:
            err_code = exc.code if isinstance(exc, BiliAPIError) else "NETWORK_ERROR"
            return {
                "status": "upstream_error",
                "available": False,
                "items": [],
                "error_code": err_code,
                "error": str(exc),
            }

        code = res.get("code")
        if code == 12002:
            return {"status": "absent", "available": False, "items": [], "note": "Comments closed"}
        if code != 0:
            return {
                "status": "upstream_error",
                "available": False,
                "items": [],
                "error_code": code,
                "error": str(res.get("message") or f"Comments API error {code}"),
            }

        data = res.get("data") or {}
        collected: list[dict[str, Any]] = []
        seen_rpid: set[int] = set()

        def _append_reply(rep: dict[str, Any], is_pinned: bool = False) -> None:
            rpid = int(rep.get("rpid", 0))
            if rpid in seen_rpid:
                return
            msg = str((rep.get("content") or {}).get("message", "")).strip()
            if not msg or (len(msg) < 4 and not is_pinned):
                return
            seen_rpid.add(rpid)
            member = rep.get("member") or {}
            collected.append(
                {
                    "is_pinned": is_pinned,
                    "author": str(member.get("uname", "")),
                    "like": int(rep.get("like", 0)),
                    "message": msg[:500] + ("..." if len(msg) > 500 else ""),
                }
            )

        top_upper = (data.get("top") or {}).get("upper")
        if isinstance(top_upper, dict):
            _append_reply(top_upper, is_pinned=True)

        for rep in data.get("replies") or []:
            if len(collected) >= limit:
                break
            if isinstance(rep, dict):
                _append_reply(rep, is_pinned=False)

        items = collected[:limit]
        return {
            "status": "available" if items else "absent",
            "available": bool(items),
            "items": items,
        }

    def get_top_comments(self, aid: int, bvid: str, limit: int = 10) -> list[dict[str, Any]]:
        return self.get_top_comments_result(aid, bvid, limit=limit)["items"]

    def get_danmaku_highlights(self, cid: int, duration: int) -> dict[str, Any]:
        raw = self._request_bytes(
            f"https://api.bilibili.com/x/v1/dm/list.so?oid={cid}",
            include_cookies=False,
        )
        return parse_danmaku_xml(raw, duration=duration)

    def get_danmaku_highlights_result(self, cid: int, duration: int) -> dict[str, Any]:
        try:
            dm = self.get_danmaku_highlights(cid, duration=duration)
        except Exception as exc:
            err_code = exc.code if isinstance(exc, BiliAPIError) else "NETWORK_ERROR"
            return {
                "status": "upstream_error",
                "available": False,
                "total_count": 0,
                "bucket_sec": 0,
                "windows": [],
                "error_code": err_code,
                "error": str(exc),
            }
        has_dm = dm.get("total_count", 0) > 0
        return {
            "status": "available" if has_dm else "absent",
            "available": has_dm,
            **dm,
        }

    def get_playurl_dash(self, bvid: str, cid: int, qn: int = 32) -> dict[str, Any]:
        referer = f"https://www.bilibili.com/video/{bvid}"
        res = self._get_json_wbi(
            "https://api.bilibili.com/x/player/wbi/playurl",
            {
                "bvid": bvid,
                "cid": cid,
                "qn": qn,
                "fnval": 4048,
                "fnver": 0,
                "fourk": 0,
            },
            referer=referer,
        )
        if res.get("code") != 0:
            raise BiliAPIError(res.get("code", -1), res.get("message", "Failed to get playurl"))

        data = res.get("data") or {}
        dash = data.get("dash") or {}

        def _norm_stream(s: dict[str, Any]) -> dict[str, Any]:
            urls: list[str] = []
            if s.get("baseUrl"):
                urls.append(str(s["baseUrl"]))
            elif s.get("base_url"):
                urls.append(str(s["base_url"]))
            for bu in s.get("backupUrl") or s.get("backup_url") or []:
                if bu and bu not in urls:
                    urls.append(str(bu))
            return {
                "id": int(s.get("id", 0)),
                "width": int(s.get("width", 0) or 0),
                "height": int(s.get("height", 0) or 0),
                "bandwidth": int(s.get("bandwidth", 0) or 0),
                "codecs": str(s.get("codecs", "")),
                "urls": urls,
            }

        return {
            "accept_quality": data.get("accept_quality") or [],
            "is_preview": bool(data.get("is_preview")),
            "timelength": int(data.get("timelength", 0) or 0),
            "videos": [_norm_stream(v) for v in (dash.get("video") or []) if v.get("baseUrl") or v.get("base_url")],
            "audios": [_norm_stream(a) for a in (dash.get("audio") or []) if a.get("baseUrl") or a.get("base_url")],
        }

    def get_playurl_html5(self, bvid: str, cid: int, qn: int = 32) -> dict[str, Any]:
        referer = f"https://www.bilibili.com/video/{bvid}"
        res = self._get_json_wbi(
            "https://api.bilibili.com/x/player/wbi/playurl",
            {
                "bvid": bvid,
                "cid": cid,
                "qn": qn,
                "fnval": 1,
                "platform": "html5",
                "high_quality": 1,
            },
            referer=referer,
        )
        if res.get("code") != 0:
            raise BiliAPIError(res.get("code", -1), res.get("message", "Failed to get HTML5 playurl"))

        data = res.get("data") or {}
        durl_list = []
        for item in data.get("durl") or []:
            urls = []
            if item.get("url"):
                urls.append(str(item["url"]))
            for bu in item.get("backup_url") or []:
                if bu and bu not in urls:
                    urls.append(str(bu))
            if urls:
                durl_list.append(
                    {
                        "size": int(item.get("size", 0) or 0),
                        "length_ms": int(item.get("length", 0) or 0),
                        "urls": urls,
                    }
                )
        return {
            "is_preview": bool(data.get("is_preview")),
            "timelength": int(data.get("timelength", 0) or 0),
            "durl": durl_list,
        }

    # --- Official Web QR Code Login ---

    def qr_login_generate(self) -> dict[str, Any]:
        res = self._request_json(
            "https://passport.bilibili.com/x/passport-login/web/qrcode/generate",
            include_cookies=False,
        )
        if res.get("code") != 0:
            raise BiliAPIError(res.get("code", -1), res.get("message", "Failed to generate QR code"))
        data = res.get("data") or {}
        now = int(time.time())
        payload = {
            "url": str(data.get("url", "")),
            "qrcode_key": str(data.get("qrcode_key", "")),
            "created_at": now,
            "expires_at": now + 180,
        }
        _write_json_file(PENDING_QR_FILE, payload)
        return payload

    def render_qr(self, url: str, png_path: Path | None = None) -> dict[str, Any]:
        bootstrap_venv_site_packages()
        result: dict[str, Any] = {"url": url, "png_path": None, "ascii_qr": None}
        try:
            import io
            import qrcode  # type: ignore

            qr = qrcode.QRCode(border=2)
            qr.add_data(url)
            qr.make(fit=True)

            buf = io.StringIO()
            qr.print_ascii(out=buf, invert=True)
            result["ascii_qr"] = buf.getvalue()

            if png_path is not None:
                png_path.parent.mkdir(parents=True, exist_ok=True)
                img = qr.make_image(fill_color="black", back_color="white")
                img.save(str(png_path))
                result["png_path"] = str(png_path)
        except Exception as exc:
            result["qr_render_note"] = (
                f"QR library unavailable ({exc}); run setup_media.py or open the URL directly."
            )
        return result

    def qr_login_poll_once(self, qrcode_key: str) -> dict[str, Any]:
        jar = http.cookiejar.CookieJar()
        poll_url = (
            "https://passport.bilibili.com/x/passport-login/web/qrcode/poll?"
            + urllib.parse.urlencode({"qrcode_key": qrcode_key})
        )
        headers = {
            "User-Agent": UA,
            "Referer": "https://passport.bilibili.com/login",
        }
        with safe_urlopen(
            poll_url,
            headers=headers,
            timeout=self.timeout,
            allowed_hosts=TRUSTED_COOKIE_HOSTS,
            allow_cookies=False,
            cookie_jar=jar,
        ) as resp:
            res = json.loads(resp.read().decode("utf-8"))

        data = res.get("data") or {}
        code = int(data.get("code", -1))
        message = str(data.get("message", ""))

        if code == 0:
            new_cookies: dict[str, str] = {}
            for cookie in jar:
                if cookie.name in {"SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"}:
                    new_cookies[cookie.name] = cookie.value

            # Fallback: extract query params from data.url if Set-Cookie omitted any
            login_url = str(data.get("url", ""))
            if login_url:
                parsed_qs = urllib.parse.parse_qs(urllib.parse.urlparse(login_url).query)
                for key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
                    if not new_cookies.get(key) and parsed_qs.get(key):
                        new_cookies[key] = parsed_qs[key][0]

            if not new_cookies.get("SESSDATA"):
                return {
                    "status": "error",
                    "code": -1,
                    "message": "Login confirmed by server, but SESSDATA cookie was missing.",
                }

            self.save_cookies(new_cookies, refresh_token=str(data.get("refresh_token", "")))
            if PENDING_QR_FILE.is_file():
                PENDING_QR_FILE.unlink(missing_ok=True)
            return {"status": "success", "code": 0, "message": "Login succeeded"}

        if code == 86101:
            return {"status": "waiting_scan", "code": code, "message": "Waiting for QR scan"}
        if code == 86090:
            return {"status": "scanned_wait_confirm", "code": code, "message": "QR scanned, please confirm on Bilibili app"}
        if code == 86038:
            if PENDING_QR_FILE.is_file():
                PENDING_QR_FILE.unlink(missing_ok=True)
            return {"status": "expired", "code": code, "message": "QR code expired; generate a new one"}
        return {"status": "error", "code": code, "message": message or f"Unexpected poll code {code}"}

    def save_cookies(self, cookies: dict[str, str], refresh_token: str = "") -> None:
        for stale_key in ("SESSDATA", "bili_jct", "DedeUserID", "DedeUserID__ckMd5", "sid"):
            self.cookies.pop(stale_key, None)
        clean = {str(k): str(v) for k, v in cookies.items() if v}
        self.cookies.update(clean)
        self.cookie_source = "file:.auth/cookies.json"
        _write_json_file(
            COOKIES_FILE,
            {
                "updated_at": int(time.time()),
                "cookies": clean,
                "refresh_token": refresh_token,
            },
        )
        # Refresh WBI keys and invalidate stale inspect caches under authenticated state
        self._session_meta.pop("wbi_expires_at", None)
        self._session_meta["auth_epoch"] = int(self._session_meta.get("auth_epoch", 0) or 0) + 1
        _write_json_file(SESSION_META_FILE, self._session_meta)
        invalidate_inspect_caches()

    def logout(self) -> dict[str, Any]:
        removed = False
        for path in (COOKIES_FILE, PENDING_QR_FILE):
            if path.is_file():
                path.unlink(missing_ok=True)
                removed = True
        self.cookies.pop("SESSDATA", None)
        self.cookies.pop("bili_jct", None)
        self.cookies.pop("DedeUserID", None)
        self.cookies.pop("DedeUserID__ckMd5", None)
        self.cookies.pop("sid", None)
        self.cookie_source = "anonymous"
        self._session_meta.pop("wbi_expires_at", None)
        self._session_meta["auth_epoch"] = int(self._session_meta.get("auth_epoch", 0) or 0) + 1
        _write_json_file(SESSION_META_FILE, self._session_meta)
        invalidated_caches = invalidate_inspect_caches()
        return {"ok": True, "removed_credentials": removed, "invalidated_caches": invalidated_caches}
