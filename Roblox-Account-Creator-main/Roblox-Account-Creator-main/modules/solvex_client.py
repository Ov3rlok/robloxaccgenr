from __future__ import annotations

import os
import time
from typing import Any
from urllib.parse import unquote, urlparse

import requests


class SolverError(Exception):
    pass


_DEFAULT_BASE = "https://api.solvex.run"

_DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)

_PORT_TO_PROXY_TYPE = {1080: "socks5", 8080: "http"}


def _parse_proxy(proxy: str | None) -> dict:
    if not proxy:
        return {}
    u = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    host = u.hostname
    port = u.port
    if not host or not port:
        return {}
    scheme = (u.scheme or "").lower()
    if scheme == "socks5h":
        scheme = "socks5"
    elif scheme == "socks4a":
        scheme = "socks4"
    proxy_type = _PORT_TO_PROXY_TYPE.get(port, scheme or "http")
    out: dict[str, Any] = {
        "proxyType":    proxy_type,
        "proxyAddress": host,
        "proxyPort":    port,
    }
    if u.username:
        out["proxyLogin"] = unquote(u.username)
    if u.password:
        out["proxyPassword"] = unquote(u.password)
    return out


class SolvexClient:
    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        poll_interval: float = 0.5,
        timeout_s: float = 120.0,
        user_agent: str | None = None,
        use_http3: bool = True,
    ):
        self.base          = (base_url or os.environ.get("SOLVEX_URL", _DEFAULT_BASE)).rstrip("/")
        self.key           = api_key or os.environ.get("SOLVEX_API_KEY")
        self.poll_interval = poll_interval
        self.timeout_s     = timeout_s
        self.user_agent    = user_agent or _DEFAULT_UA
        self.use_http3     = use_http3
        if not self.key:
            raise SolverError(
                "Solvex API key missing — set [solvex].api_key in config.toml "
                "or the SOLVEX_API_KEY environment variable."
            )

    def arkose(
        self,
        public_key: str,
        surl: str,
        site: str,
        blob: str,
        cookies: str | None = None,
        proxy: str | None = None,
        location_href: str | None = None,
        referrer: str | None = None,
        solve_pow: bool = False,
        user_agent: str | None = None,
    ) -> dict[str, Any]:
        task: dict[str, Any] = {
            "type":             "FunCaptchaTask",
            "websiteURL":       location_href or site,
            "websitePublicKey": public_key,
            "userAgent":        user_agent or self.user_agent,
            "useHttp3":         self.use_http3,
            "solvePow":         bool(solve_pow),
        }
        if blob:
            task["data"] = blob
        if cookies:
            task["cookies"] = cookies
        task.update(_parse_proxy(proxy))

        body = {"clientKey": self.key, "task": task}
        try:
            r = requests.post(
                f"{self.base}/createTask",
                json=body,
                headers={"Content-Type": "application/json"},
                timeout=30,
            )
        except requests.RequestException as e:
            return _fail(f"createTask network error: {e}")

        envelope = _decode(r, "createTask")
        if "error" in envelope:
            return envelope

        task_id = envelope.get("taskId")
        if not task_id:
            return _fail(f"createTask returned no taskId: {envelope}")

        return self._poll(task_id)

    def _poll(self, task_id: str) -> dict[str, Any]:
        deadline = time.time() + self.timeout_s
        body = {"clientKey": self.key, "taskId": task_id}

        while time.time() < deadline:
            try:
                r = requests.post(
                    f"{self.base}/getTaskResult",
                    json=body,
                    headers={"Content-Type": "application/json"},
                    timeout=30,
                )
            except requests.RequestException as e:
                return _fail(f"poll network error: {e}")

            js = _decode(r, "poll")
            if "error" in js:
                return js

            if js.get("status") == "ready":
                sol             = js.get("solution") or {}
                token           = sol.get("token")
                challenge_type  = (sol.get("challengeType") or "").lower()
                verified        = bool(sol.get("verified", True))
                pow_required    = challenge_type == "pow"
                suppressed      = challenge_type == "suppressed" or (pow_required and verified)

                if not token or not verified:
                    return {
                        "status":       "done",
                        "token":        token,
                        "suppressed":   False,
                        "pow_required": pow_required,
                        "pow_solved":   False,
                        "error":        f"unverified token (challenge={challenge_type})",
                    }
                return {
                    "status":       "done",
                    "token":        token,
                    "suppressed":   suppressed,
                    "pow_required": pow_required,
                    "pow_solved":   pow_required and verified,
                }

            time.sleep(self.poll_interval)

        return _fail(f"timeout waiting for task {task_id} after {self.timeout_s:.0f}s")


def _fail(msg: str) -> dict[str, Any]:
    return {
        "status":       "failed",
        "error":        msg,
        "suppressed":   False,
        "pow_required": False,
        "token":        None,
    }


def _decode(r: requests.Response, label: str) -> dict[str, Any]:
    if r.status_code >= 400:
        return _fail(f"{label} HTTP {r.status_code}: {r.text[:200]}")
    try:
        js = r.json()
    except ValueError:
        return _fail(f"{label} invalid JSON: {r.text[:200]}")
    err_id = js.get("errorId")
    if err_id:
        desc = js.get("errorDescription") or js.get("errorCode") or f"errorId={err_id}"
        return _fail(f"{label}: {desc}")
    return js


def _proxy_userpass(proxy: str | None) -> str | None:
    """http://user:pass@host:port -> user:pass@host:port (CaptchaSolv 'proxy' formatı)."""
    if not proxy:
        return None
    u = urlparse(proxy if "://" in proxy else f"http://{proxy}")
    if not u.hostname or not u.port:
        return None
    userpass = ""
    if u.username:
        userpass = unquote(u.username)
    if u.password:
        userpass = (userpass + ":" if userpass else "") + unquote(u.password)
    if userpass:
        return f"{userpass}@{u.hostname}:{u.port}"
    return f"{u.hostname}:{u.port}"


_COOKIE_ATTRS = {"path", "domain", "expires", "max-age", "samesite", "secure", "httponly"}


def parse_cookie_string(cookie_str: str) -> dict[str, str]:
    """'_pxvid=...; _px3=...; pxcts=...' -> {'_pxvid': ..., '_px3': ..., 'pxcts': ...}"""
    out: dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        name, value = part.split("=", 1)
        name = name.strip()
        if not name or name.lower() in _COOKIE_ATTRS:
            continue
        out[name] = value.strip()
    return out


class CaptchaSolvClient:
    """
    CaptchaSolv v2 API (https://v2.captchasolv.com) istemcisi.
    POST /solve senkron bloke eder ve çözümün geldiği sırada döner.
    """

    def __init__(
        self,
        api_key: str | None = None,
        base_url: str | None = None,
        timeout_s: float = 90.0,
        user_agent: str | None = None,
    ):
        self.base = (base_url or os.environ.get("CAPTCHASOLV_URL", "https://v2.captchasolv.com")).rstrip("/")
        self.key = api_key or os.environ.get("CAPTCHASOLV_API_KEY")
        self.timeout_s = float(timeout_s)
        self.user_agent = user_agent or _DEFAULT_UA

    def humsec(
        self,
        site_url: str,
        proxy: str | None = None,
        user_agent: str | None = None,
        data: dict | None = None,
        timeout_secs: float | None = None,
        init_cookies: dict[str, str] | str | None = None,
    ) -> dict[str, Any]:
        """
        HUMAN Security / PerimeterX press-and-hold çözümü.
        Döndürür: {"status": "done", "cookie": "_px3=...", "cookies": {...}, "userAgent": "...", ...}
        veya {"status": "failed", "error": "..."}.

        init_cookies: çağrı öncesi aynı oturum/proxy ile hedeften yakalanan
        başlangıç çerezleri (_pxvid, pxcts vb.). Varsa CaptchaSolv'e iletilir.
        """
        if not self.key:
            return _fail("CaptchaSolv API key missing")

        timeout_secs = int(timeout_secs or self.timeout_s)
        data_payload: dict[str, Any] = dict(data or {})

        if init_cookies:
            if isinstance(init_cookies, str):
                init_cookie_str = init_cookies
            else:
                init_cookie_str = "; ".join(
                    f"{k}={v}" for k, v in init_cookies.items() if v
                )
            if init_cookie_str:
                data_payload["cookies"] = init_cookie_str
                if isinstance(init_cookies, dict):
                    if init_cookies.get("_pxvid") and not data_payload.get("vid"):
                        data_payload["vid"] = init_cookies["_pxvid"]
                    if init_cookies.get("_pxvid"):
                        data_payload["_pxvid"] = init_cookies["_pxvid"]
                    if init_cookies.get("pxcts"):
                        data_payload["pxcts"] = init_cookies["pxcts"]

        payload: dict[str, Any] = {
            "api_key":        self.key,
            "type":           "HumanSecurity",
            "site_url":       site_url,
            "proxy":          _proxy_userpass(proxy),
            "useragent":      user_agent or self.user_agent,
            "auto_timezone":  True,
            "timeout_secs":   timeout_secs,
            "data":           data_payload,
        }
        if data_payload.get("cookies"):
            payload["cookies"] = data_payload["cookies"]

        try:
            r = requests.post(
                f"{self.base}/solve",
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout_secs + 15,
            )
        except requests.RequestException as e:
            return _fail(f"captchasolv network error: {e}")

        if r.status_code >= 400:
            return _fail(f"captchasolv HTTP {r.status_code}: {r.text[:200]}")

        try:
            js = r.json()
        except ValueError:
            return _fail(f"captchasolv invalid JSON: {r.text[:200]}")

        if js.get("errorId"):
            return _fail(f"captchasolv errorId={js.get('errorId')}: {js.get('errorMessage') or js}")

        if js.get("status") != "ready":
            return _fail(f"captchasolv status={js.get('status')}")

        resp_data = js.get("data") or {}
        solution = resp_data.get("solution") or {}
        cookie = solution.get("cookie") or solution.get("token") or ""
        if not cookie:
            return _fail("captchasolv solution contained no cookie")

        cookies = parse_cookie_string(cookie)
        if not cookies:
            return _fail(f"captchasolv cookie could not be parsed: {cookie[:120]}")

        return {
            "status":    "done",
            "cookie":    cookie,
            "cookies":   cookies,
            "userAgent": (
                resp_data.get("useragent")
                or solution.get("userAgent")
                or solution.get("useragent")
                or user_agent
                or self.user_agent
            ),
            "language":  resp_data.get("language"),
        }
