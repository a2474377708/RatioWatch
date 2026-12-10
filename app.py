#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
agentrouter.org / anyrouter.top 每日签到 + 状态落盘

两个站的签到机制不同，按适配器分开处理：
  anyrouter    ：POST /api/user/sign_in。没密码时走浏览器模式——
                 它的前端在应用挂载时就会自动发这个请求
                 （useEffect(() => { if (userId > 0) signIn() }, [userId])），
                 所以「带着登录态打开一次页面」即等于签到。
  agentrouter  ：没有独立签到接口，签到由「账号密码登录」这个动作触发，
                 登录响应里的 data.checked_in 即结果。

用法：
    python signin.py                       # 跑所有启用的站
    python signin.py --site anyrouter      # 只跑一个
    python signin.py --login --site anyrouter   # 手动登录一次并保存登录态
    python signin.py --probe               # 只探活，不需要凭据
    python signin.py -v                    # 打印原始响应

每次运行结果写进 state.json，供 panel.py 读取。
依赖：标准库；浏览器模式需要 playwright（python -m pip install playwright）。
"""
from __future__ import annotations

import argparse
import gzip
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
LOG_PATH = BASE_DIR / "signin.log"
BROWSER_DIR = BASE_DIR / ".browser"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


# ---------------------------------------------------------------- 阿里云 WAF
# anyrouter 外层是阿里云 WAF：首次请求返回一段 JS，要求算出 acw_sc__v2 再重放。
# 算法 = arg1 按固定位序重排，再与固定 key 逐字节异或。
_POS = [0xf, 0x23, 0x1d, 0x18, 0x21, 0x10, 0x1, 0x26, 0xa, 0x9, 0x13, 0x1f, 0x28,
        0x1b, 0x16, 0x17, 0x19, 0xd, 0x6, 0xb, 0x27, 0x12, 0x14, 0x8, 0xe, 0x15,
        0x20, 0x1a, 0x2, 0x1e, 0x7, 0x4, 0x11, 0x5, 0x3, 0x1c, 0x22, 0x25, 0xc, 0x24]
_KEY = "3000176000856006061501533003690027800375"


def solve_acw(arg1: str) -> str:
    box = [""] * len(_POS)
    for idx, ch in enumerate(arg1):
        for slot, want in enumerate(_POS):
            if want == idx + 1:
                box[slot] = ch
    shuffled = "".join(box)
    return "".join("%02x" % (int(shuffled[i:i + 2], 16) ^ int(_KEY[i:i + 2], 16))
                   for i in range(0, min(len(shuffled), len(_KEY)), 2))


# ------------------------------------------------------------------- 日志
def _log(line: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    msg = f"{ts} {line}"
    try:
        if sys.stdout is not None:      # pythonw 下 stdout 是 None，不能直接 print
            print(msg, flush=True)
    except (UnicodeEncodeError, AttributeError, OSError):
        pass
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > 1_000_000:
            os.replace(LOG_PATH, LOG_PATH.with_suffix(".log.1"))
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(msg + "\n")
    except OSError as exc:
        print(f"[warn] 日志写入失败：{exc}")


# ------------------------------------------------------------------- HTTP
class Reply:
    def __init__(self, code: int, text: str):
        self.code = code
        self.text = text

    def json(self):
        try:
            return json.loads(self.text)
        except (ValueError, TypeError):
            return None


class Site:
    def __init__(self, key: str, spec: dict, timeout: int = 30, verbose: bool = False):
        self.key = key
        self.name = spec["name"]
        self.bases = [spec["base"]] + list(spec.get("mirrors", []))
        self.base = self.bases[0]
        self.kind = spec["kind"]
        self.quota_unit = 500000
        self.timeout = timeout
        self.verbose = verbose
        self.cookies = {}
        self.user_id = None      # new-api 的 /api/user/* 要求带 New-Api-User
        self.access_token = None  # 系统访问令牌，替代 cookie 登录态

    def _headers(self, has_body: bool) -> dict:
        h = {
            "User-Agent": UA,
            "Accept": "application/json, text/plain, */*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Accept-Encoding": "gzip, deflate",
            "Referer": self.base + "/",
            "Origin": self.base,
            "Connection": "keep-alive",
        }
        if has_body:
            h["Content-Type"] = "application/json"
        if self.access_token:
            h["Authorization"] = "Bearer " + self.access_token
        if self.user_id:
            h["New-Api-User"] = str(self.user_id)
        if self.cookies:
            h["Cookie"] = "; ".join(f"{k}={v}" for k, v in self.cookies.items())
        return h

    def _raw(self, base: str, path: str, payload, method: str) -> Reply:
        body = json.dumps(payload).encode() if payload is not None else None
        req = urllib.request.Request(base + path, data=body,
                                     headers=self._headers(body is not None), method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=self.timeout)
            code, raw = resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            resp, code, raw = exc, exc.code, exc.read()
        enc = resp.headers.get("Content-Encoding", "")
        if enc == "gzip":
            raw = gzip.decompress(raw)
        elif enc == "deflate":
            try:
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
            except zlib.error:
                raw = zlib.decompress(raw)
        for sc in (resp.headers.get_all("Set-Cookie") or []):
            token = sc.split(";")[0]
            name, _, value = token.partition("=")
            self.cookies[name.strip()] = value
        return Reply(code, raw.decode("utf-8", "replace"))

    def call(self, path: str, payload=None, method=None) -> Reply:
        method = method or ("POST" if payload is not None else "GET")
        reply = None
        for attempt in range(2):          # 服务端偶发 RST/SSL EOF，重试一次即可
            for base in [self.base] + [b for b in self.bases if b != self.base]:
                try:
                    reply = self._raw(base, path, payload, method)
                    self.base = base
                    break
                except urllib.error.URLError as exc:
                    if attempt == 0:
                        continue
                    _log(f"[{self.key}] {base} 不可达：{exc.reason}")
            if reply is not None:
                break
            time.sleep(1.2)
        if reply is None:
            return Reply(0, "")
        # WAF 挑战：解出来重放；重放遇到 SSL EOF/新挑战就再来一轮
        for _ in range(3):
            if "arg1=" not in reply.text:
                break
            m = re.search(r"arg1='([0-9A-Fa-f]+)'", reply.text)
            if not m:
                break
            self.cookies["acw_sc__v2"] = solve_acw(m.group(1))
            if self.verbose:
                _log(f"[{self.key}] 已解 WAF 挑战 acw={self.cookies['acw_sc__v2'][:10]}…")
            replay = None
            for wait in (0, 1.5, 3.0):
                if wait:
                    time.sleep(wait)
                try:
                    replay = self._raw(self.base, path, payload, method)
                    break
                except urllib.error.URLError as exc:
                    _log(f"[{self.key}] 重放失败：{exc.reason}")
            if replay is None:
                break
            reply = replay
        if self.verbose:
            _log(f"[{self.key}] {method} {path} -> {reply.code} {reply.text[:260]}")
        return reply

    def status(self) -> dict:
        data = (self.call("/api/status").json() or {}).get("data") or {}
        if data.get("quota_per_unit"):
            self.quota_unit = int(data["quota_per_unit"])
        return data

    def login(self, username: str, password: str):
        body = self.call("/api/user/login",
                         {"username": username, "password": password}).json() or {}
        if not body.get("success"):
            return False, {}, body.get("message") or "登录失败"
        data = body.get("data") or {}
        # 新版把用户信息放在 data.user 下，令牌放在 data 顶层，摊平一下
        info = dict(data.pop("user", None) or {})
        info.update(data)
        if info.get("access_token"):
            self.access_token = info["access_token"]
        if info.get("id"):
            self.user_id = info["id"]
        return True, info, body.get("message", "")

    SIGN_PATHS = ("/api/user/checkin", "/api/user/sign_in")   # 新版 / 旧版

    def sign_in(self):
        last_msg = ""
        for path in self.SIGN_PATHS:
            reply = self.call(path, {})
            body = reply.json() or {}
            msg = body.get("message") or ""
            if reply.code == 404:                 # 这个版本没这个路由，试下一个
                last_msg = f"{path} 不存在"
                continue
            code = body.get("code")
            if body.get("success") or code in (0, "SUCCESS") or "签到成功" in msg:
                return True, msg or "服务端返回 success（无文案）"
            if reply.code == 0 and not msg:
                time.sleep(2)
                reply = self.call(path, {})
                body = reply.json() or {}
                msg = body.get("message") or ""
                if body.get("success") or "签到成功" in msg:
                    return True, msg or "服务端返回 success（无文案）"
            if not msg:
                msg = f"HTTP {reply.code}"
            if reply.code == 403 and "<html" in reply.text[:200].lower():
                return False, "被站点风控拦截（HTTP 403，返回的是 HTML 拦截页），稍后再试"
            low = msg.lower()
            if reply.code in (401, 403) or code == "AUTH_UNAUTHORIZED" or "未登录" in msg:
                return False, "登录态无效（" + msg + "）"
            # 已签到 = 今天的目的已达成，算成功（中英文都认）
            if any(k in low for k in ("already checked", "已签到", "已经签到",
                                      "already signed", "duplicate")):
                return True, msg
            return False, msg
        return False, last_msg or "签到接口不可用"

    def checkin_status(self) -> dict | None:
        """读服务端签到状态；站点不支持这个接口时返回 None。

        只有 anyrouter 这类带 /api/user/checkin 的站才有。它比「Already checked
        in today」这种文案可靠 —— 站点改了措辞也不会判错。
        """
        try:
            reply = self.call("/api/user/checkin")
        except Exception:                              # noqa: BLE001
            return None
        data = ((reply.json() or {}).get("data") or {})
        stats = data.get("stats") or {}
        if "checked_in_today" not in stats:
            return None
        return {
            "today": bool(stats.get("checked_in_today")),
            "count": stats.get("checkin_count"),
            "award": data.get("min_quota") or data.get("max_quota"),
        }

    def me(self) -> dict:
        data = (self.call("/api/user/self").json() or {}).get("data") or {}
        if data.get("id"):
            self.user_id = data["id"]
        return data


# --------------------------------------------------------------- 站点清单
SITE_SPECS = {
    "anyrouter": {
        "name": "Any Router",
        "base": "https://anyrouter.top",
        "kind": "sign_in",
        "browser": True,       # 无密码时走浏览器模式
    },
    "agentrouter": {
        "name": "Agent Router",
        "base": "https://agentrouter.org",
        "mirrors": ["https://ps.air-outer.com"],
        "kind": "login_checkin",
        "browser": False,
    },
}


# ------------------------------------------------------------------- 配置
def guess_user_id(session_value: str) -> list[int]:
    
    try:
        import base64
        raw = base64.b64decode(session_value + "=" * (-len(session_value) % 4))
        parts = raw.split(b"|")
        if len(parts) < 2:
            return []
        inner = base64.b64decode(parts[1] + b"=" * (-len(parts[1]) % 4))
    except (ValueError, IndexError):
        return []
    marker = inner.find(b"id\x03int")
    if marker < 0:
        return []
    tail = inner[marker + 6: marker + 16]
    cands: list[int] = []
    for start in range(0, len(tail) - 2):
        value = int.from_bytes(tail[start:start + 3], "big")
        folded = value >> 1                     # gob 把符号位折进最低位
        if 1000 <= folded <= 10 ** 7:
            cands.append(folded)
    # id 通常是结构体最后一个字段，所以从尾部往前试命中率最高
    return list(dict.fromkeys(reversed(cands)))[:4]


def _resolve(value, env_name: str):
    if isinstance(value, str) and value.startswith("env:"):
        return os.environ.get(value[4:].strip()) or os.environ.get(env_name, "")
    return value or ""


def parse_cookie_blob(blob: str) -> dict:
    """把 Cookie 解析成 dict，两种格式都吃：
       1) 请求头形式：session=xxx; acw_tc=yyy
       2) Netscape 导出文件：domain\tFALSE\t/\tFALSE\texpiry\tname\tvalue
    """
    out: dict[str, str] = {}
    for raw in str(blob or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.lower().startswith("cookie:"):
            line = line.split(":", 1)[1].strip()
        if "\t" in line:                      # Netscape
            parts = line.split("\t")
            if len(parts) >= 7:
                out[parts[5].strip()] = parts[6].strip()
            elif len(parts) == 2:
                out[parts[0].strip()] = parts[1].strip()
            continue
        for piece in line.split(";"):         # 请求头形式
            if "=" not in piece:
                continue
            name, _, value = piece.partition("=")
            out[name.strip()] = value.strip()
    return out


def load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    with open(CONFIG_PATH, encoding="utf-8") as fh:
        return json.load(fh)


# 当前正在处理的账号。签到是串行跑的，用它让 save_cookies / save_token 知道
# 这次拿到的凭据该写进哪个账号，而不是一律写到站点顶上。
_ACC_CTX = {"key": None, "id": None}


def _account_holder(cfg: dict, key: str) -> dict:
    """从整份 config 里取出「当前账号」那一段，供写回 cookie / token。"""
    site = cfg.setdefault("sites", {}).setdefault(key, {})
    accounts = site.get("accounts")
    if isinstance(accounts, list) and accounts:
        want = _ACC_CTX.get("id") if _ACC_CTX.get("key") == key else None
        for item in accounts:
            if isinstance(item, dict) and want and item.get("id") == want:
                return item
        return accounts[0] if isinstance(accounts[0], dict) else site
    return site                     # 老格式：账号字段直接挂在站点上


def site_accounts(key: str) -> list[dict]:
    """某站配的所有账号。老格式（字段直接挂在站点上）自动当成一个账号。"""
    cfg = (load_config().get("sites") or {}).get(key, {})
    raw = cfg.get("accounts")
    if not isinstance(raw, list) or not raw:
        has = any(cfg.get(k) for k in ("username", "password", "cookie", "access_token"))
        raw = [cfg] if has else []
    out = []
    for i, item in enumerate(raw):
        if not isinstance(item, dict):
            continue
        n = i + 1
        user = _resolve(item.get("username"), f"{key.upper()}_USER")
        label = str(item.get("label") or "")
        out.append({
            "id": str(item.get("id") or f"{key}-{n}"),
            "label": label,
            "name": label or ("主号" if n == 1 else f"账号{n}"),
            "username": user,
            "password": _resolve(item.get("password"), f"{key.upper()}_PASS"),
            "cookie": _resolve(item.get("cookie"), f"{key.upper()}_COOKIE"),
            "user_id": item.get("user_id") or None,
            "access_token": item.get("access_token") or None,
            "auth": str(item.get("auth") or "password"),
            "enabled": item.get("enabled", True),
        })
    return out


def site_config(key: str) -> dict:
    """单账号场景用（倍率检测这类站点级操作）：返回第一个账号的凭据。"""
    cfg = (load_config().get("sites") or {}).get(key, {})
    accs = site_accounts(key)
    if not accs:
        return {"enabled": cfg.get("enabled", True), "username": "", "password": "",
                "cookie": "", "user_id": None, "access_token": None,
                "auth": "password", "label": "", "name": "", "id": ""}
    first = dict(accs[0])
    first["enabled"] = cfg.get("enabled", True) and first.get("enabled", True)
    return first


def record_state(key: str, result: dict) -> None:
    """把单站结果合并进 state.json，面板读这个文件。"""
    state = {}
    if STATE_PATH.exists():
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except ValueError:
            state = {}
    prev = (state.get("sites") or {}).get(key) or {}
    today = datetime.now().strftime("%Y-%m-%d")
    transient = ("HTTP 0" in str(result.get("message") or "")
                 or "风控" in str(result.get("message") or ""))
    if (not result.get("ok") and prev.get("ok") and transient
            and str(prev.get("checked_at") or "").startswith(today)):
        result = dict(prev)
        result["message"] = ("今日已签到；本次复查遇到网络异常："
                            + str(prev.get("message") or ""))
        result["checked_at"] = prev.get("checked_at")
        result["quota_before"] = None       # 旧快照不做前后对比，避免算出假增量
    state.setdefault("sites", {})[key] = result
    state["updated"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2),
                              encoding="utf-8")
    except OSError as exc:
        _log(f"[warn] state.json 写入失败：{exc}")


def fmt_usd(quota, unit: int = 500000) -> str:
    try:
        return f"${float(quota) / unit:,.2f}"
    except (TypeError, ValueError, ZeroDivisionError):
        return "—"


def _result(ok: bool, message: str, profile=None, mode: str = "",
            quota_before=None) -> dict:
    profile = profile or {}
    return {
        "ok": ok,
        "message": message,
        "mode": mode,
        "checked_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "username": profile.get("username", ""),
        "display_name": profile.get("display_name", ""),
        "group": profile.get("group", ""),
        "quota": profile.get("quota"),
        "used_quota": profile.get("used_quota"),
        "quota_before": quota_before,      # 本次签到前查到的余额（拿不到就是 None，不做假对比）
    }


# ------------------------------------------------------------ 接口模式
def probe(name: str, spec: dict, timeout: int) -> bool:
    site = Site(name, spec, timeout)
    data = site.status()
    if not data:
        _log(f"[{name}] 探活失败：拿不到 /api/status")
        return False
    _log(f"[{name}] 可达 OK · {data.get('system_name')} · {data.get('version', '?')} "
         f"· turnstile={data.get('turnstile_check')}")
    return True


def refresh_access_token(site: "Site", key: str) -> bool:
    """用 new_api_refresh cookie 换新 access_token，并把新 cookie/令牌写回 config。"""
    if not site.cookies.get("new_api_refresh"):
        return False
    reply = site.call("/api/user/auth/refresh", {})
    body = reply.json() or {}
    data = body.get("data") or {}
    token = data.get("access_token") or ""
    if not token:
        return False
    site.access_token = token
    save_token_to_config(key, token)
    save_cookies_to_config(key, [{"name": k, "value": v} for k, v in site.cookies.items()])
    return True


def run_site(key: str, spec: dict, cfg: dict, timeout: int, verbose: bool,
             status_only: bool = False) -> dict:
    site = Site(key, spec, timeout, verbose)
    site.status()
    label = f"[{key}]"
    cfg = cfg or {}
    username, password, cookie = cfg.get("username"), cfg.get("password"), cfg.get("cookie")
    if cfg.get("user_id"):
        try:
            site.user_id = int(cfg["user_id"])
        except (TypeError, ValueError):
            site.user_id = None
    if cfg.get("access_token"):
        site.access_token = cfg["access_token"]

    # 凭证策略：config 里每站可设 auth = "password"（账密优先）或 "cookie"（cookie 优先），
    # 默认账密优先；另一种永远作为兜底，两边任一可用即可。
    auth_mode = (cfg.get("auth") or "password").lower()
    has_pwd = bool(username and password)
    checked_in = None
    login_info = {}

    def _load_cookie() -> bool:
        if cookie:
            site.cookies.update(parse_cookie_blob(cookie))
            _log(f"{label} 使用 cookie 登录态（{', '.join(sorted(site.cookies))}）")
            if not site.user_id and not site.access_token:
                for cand in guess_user_id(site.cookies.get("session", "")):
                    site.user_id = cand
                    if (site.call("/api/user/self").json() or {}).get("success"):
                        _log(f"{label} 从 session 里解出用户 ID={cand}")
                        break
                else:
                    site.user_id = None
        return bool(cookie or site.access_token)

    def _do_login():
        ok, info, msg = site.login(username, password)
        if ok:
            login_info.update(info)
            token = info.get("access_token") or ""
            if token:
                save_token_to_config(key, token)
            # 登录会下发新的 refresh cookie，一并存下来供以后续期
            if site.cookies:
                save_cookies_to_config(
                    key, [{"name": k, "value": v} for k, v in site.cookies.items()])
        return ok, msg

    if auth_mode == "cookie":
        if not _load_cookie():
            if not has_pwd:
                msg = "config.json 里没有可用凭证（cookie / 令牌 / 密码都没有）"
                _log(f"{label} 跳过：{msg}")
                return _result(False, msg)
            _log(f"{label} 没有 cookie，改用账密登录")
            ok, msg = _do_login()
            if not ok:
                return _result(False, f"登录失败：{msg}")
    else:
        if has_pwd:
            _log(f"{label} 使用账密登录（{username}）")
            ok, msg = _do_login()
            if ok:
                _log(f"{label} 账密登录成功")
            else:
                _log(f"{label} 账密登录失败（{msg}），改用 cookie 兜底")
                if not _load_cookie():
                    return _result(False, f"账密登录失败，且没有可兜底的 cookie：{msg}")
        elif not _load_cookie():
            msg = "config.json 里没有可用凭证（cookie / 令牌 / 密码都没有）"
            _log(f"{label} 跳过：{msg}")
            return _result(False, msg)

    # 走到这里手上一定有某种登录态，先确认它真的有效
    # 顺手记下签到前的余额：这才是"本次签到"的起点，用 state.json 里的旧快照会算进隔夜消耗
    pre_me = site.me() or {}
    if not pre_me:
        if refresh_access_token(site, key):
            _log(f"{label} 登录态过期，已用 refresh cookie 续期")
            pre_me = site.me() or {}
        elif has_pwd:
            _log(f"{label} 登录态无效，改用账密重新登录")
            ok, msg = _do_login()
            if not ok:
                return _result(False, f"登录态无效，账密登录也失败：{msg}")
            pre_me = site.me() or {}
        else:
            return _result(False, "登录态无效且无其他凭证，需要在面板里重新登录一次")

    checked_in = login_info.get("checked_in")

    if status_only:
        me = pre_me or site.me()
        _log(f"{label} 仅查询余额")
        return _result(True, "仅查询", me, "http")

    if spec["kind"] == "sign_in":
        # 先看服务端状态：已经签过就别再发一次签到请求
        pre = site.checkin_status()
        if pre is not None and pre.get("today"):
            ok = True
            msg = "今日已签到"
            _log(f"{label} 接口显示今日已签到（累计 {pre.get('count')} 次），跳过签到请求")
        else:
            ok, raw = site.sign_in()
            _log(f"{label} 签到{'成功' if ok else '失败'}：{raw}")
            msg = "签到成功" if ok else raw
            # 再用状态接口复核：以 checked_in_today 为准，不赌文案
            post = site.checkin_status()
            if post is not None:
                if post.get("today"):
                    ok = True
                    if msg != "签到成功":
                        msg = "今日已签到"
                    award = post.get("award")
                    _log(f"{label} 状态确认：今日已签，累计 {post.get('count')} 次"
                         + (f"，单次奖励 {fmt_usd(award, site.quota_unit)}" if award else ""))
                elif ok:
                    ok = False
                    msg = "签到接口返回成功，但服务端状态仍是未签到"
                    _log(f"{label} 状态校验不通过，按失败处理")
    else:
        if checked_in is None:
            msg = "本站签到由登录动作触发，只给 cookie 无法触发，请补账号密码"
            _log(f"{label} 跳过签到：{msg}")
            return _result(False, msg)
        ok = bool(checked_in)
        _log(f"{label} 登录即签到：{'已签到' if ok else '未签到'}")
        msg = "签到成功" if ok else "签到未完成（登录未触发签到）"

    me = site.me()
    if me:
        _log(f"{label} 余额 {fmt_usd(me.get('quota'), site.quota_unit)}"
             f" · 已用 {fmt_usd(me.get('used_quota'), site.quota_unit)}"
             f" · 分组 {me.get('group', '?')}")
    return _result(ok, msg, me, "http", quota_before=pre_me.get("quota"))


# ------------------------------------------------------------ 浏览器模式
JS_SELF = """async (token) => {
  const headers = token ? {'Authorization': 'Bearer ' + token} : {};
  const r = await fetch('/api/user/self', {credentials: 'include', headers});
  return {status: r.status, text: await r.text()};
}"""

# 新版 New API 用 /api/user/checkin，旧版是 /api/user/sign_in，按顺序试
JS_SIGN = """async (token) => {
  const headers = token ? {'Authorization': 'Bearer ' + token} : {};
  for (const p of ['/api/user/checkin', '/api/user/sign_in']) {
    const r = await fetch(p, {method: 'POST', credentials: 'include', headers});
    if (r.status === 404) continue;
    return {path: p, status: r.status, text: await r.text()};
  }
  return {path: '', status: 0, text: ''};
}"""


JS_TOKEN = """() => {
  // 新版前端可能把 JWT 放在 localStorage 里，用 Authorization: Bearer 发请求
  for (const k of Object.keys(localStorage)) {
    const v = localStorage.getItem(k) || '';
    if (v.split('.').length === 3 && v.startsWith('eyJ')) return v;
    try {
      const o = JSON.parse(v);
      if (o && typeof o === 'object') {
        for (const kk of ['token', 'access_token', 'accessToken']) {
          if (typeof o[kk] === 'string' && o[kk].split('.').length === 3) return o[kk];
        }
      }
    } catch (e) {}
  }
  return '';
}"""


def save_config(cfg: dict) -> None:
    """原子写回 config.json。"""
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)


def save_token_to_config(key: str, token: str) -> None:
    if not token:
        return
    cfg = load_config()
    _account_holder(cfg, key)["access_token"] = token
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
        _log(f"[{key}] 访问令牌已更新并写入 config.json（{token[:12]}…）")
    except OSError as exc:
        _log(f"[{key}] 令牌写入失败：{exc}")


def save_account_field(key: str, field: str, value) -> None:
    """把 user_id 这类小字段写回当前账号，下次请求就能带上 New-Api-User。"""
    if not value:
        return
    cfg = load_config()
    _account_holder(cfg, key)[field] = value
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError:
        pass


def save_cookies_to_config(key: str, cookies: list[dict]) -> str:
    """把浏览器里拿到的 cookie 写进 config.json，之后就能走接口模式。"""
    parts = [f"{c['name']}={c['value']}" for c in cookies if c.get("name")]
    blob = "; ".join(parts)
    cfg = load_config()
    _account_holder(cfg, key)["cookie"] = blob
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError as exc:
        _log(f"[{key}] cookie 写入 config.json 失败：{exc}")
    return blob


def _json_or_empty(text: str) -> dict:
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return {}


def _open_browser(playwright, key: str, headless: bool):
    prof = BROWSER_DIR / key
    prof.mkdir(parents=True, exist_ok=True)
    return playwright.chromium.launch_persistent_context(
        user_data_dir=str(prof),
        channel="msedge",                        # 用系统自带 Edge，不下载浏览器
        headless=headless,
        locale="zh-CN",
        timezone_id="Asia/Shanghai",
        viewport={"width": 1366, "height": 900},
        args=["--disable-blink-features=AutomationControlled"],
    )


def _reply_ok(body: dict) -> bool:
    """兼容两代 API：旧版 {success:true}，新版 {code:0|SUCCESS}。"""
    if not isinstance(body, dict):
        return False
    if body.get("success") is True:
        return True
    if body.get("code") in (0, "SUCCESS", "OK"):
        return True
    return bool((body.get("data") or {}).get("id"))


def run_browser(key: str, spec: dict, timeout: int, login_only: bool = False,
                wait_login: int = 300) -> dict:
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout
    except ImportError:
        msg = "缺少 playwright：python -m pip install playwright"
        _log(f"[{key}] {msg}")
        return _result(False, msg, mode="browser")

    label = f"[{key}]"
    with sync_playwright() as p:
        ctx = _open_browser(p, key, headless=not login_only)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        captured = {}

        def on_response(resp):
            url = resp.url
            if "/api/user/checkin" in url or "/api/user/sign_in" in url:
                try:
                    captured["body"] = resp.text()
                except Exception:      # noqa: BLE001
                    pass
            elif "/api/user/self" in url:
                try:
                    captured["self"] = resp.text()
                except Exception:      # noqa: BLE001
                    pass

        def on_request(req):
            # 新版前端把 token 放在内存里，只有抓它的请求头才拿得到
            try:
                headers = {k.lower(): v for k, v in req.headers.items()}
            except Exception:          # noqa: BLE001
                return
            auth = headers.get("authorization") or ""
            if auth.lower().startswith("bearer "):
                captured["token"] = auth.split(" ", 1)[1].strip()

        page.on("response", on_response)
        page.on("request", on_request)
        loaded = False
        last_err = ""
        for attempt in range(3):
            try:
                page.goto(spec["base"] + "/console", wait_until="domcontentloaded",
                          timeout=timeout * 1000)
                loaded = True
                break
            except Exception as exc:            # noqa: BLE001 - 含 TLS/代理/超时
                last_err = f"{type(exc).__name__}: {str(exc).splitlines()[0]}"
                _log(f"{label} 第 {attempt + 1} 次打开页面失败：{last_err}")
                if attempt < 2:
                    page.wait_for_timeout(3000)
        if not loaded:
            hint = ""
            if any(k in last_err for k in ("SSL", "ERR_", "Timeout", "ECONN")):
                hint = "（网络/代理异常：检查 VPN、代理、DNS；先用浏览器打开该站看看）"
            _log(f"{label} 打不开 {spec['base']}{hint}")
            ctx.close()
            return _result(False, f"页面打不开：{last_err}{hint}", mode="browser")

        for _ in range(12):                 # 等前端自动签到那一下
            if captured.get("body") or captured.get("self"):
                break
            page.wait_for_timeout(1000)

        def self_state() -> dict:
            """带着截获到的 token 查一次自身信息。"""
            try:
                return page.evaluate(JS_SELF, captured.get("token") or "")
            except Exception as exc:        # noqa: BLE001
                return {"status": 0, "text": f'{{"error":"{type(exc).__name__}"}}'}

        raw = self_state()
        self_reply = _json_or_empty(raw.get("text", ""))
        logged_in = _reply_ok(self_reply) or _reply_ok(
            _json_or_empty(captured.get("self", "")))

        if not logged_in:
            if not login_only:
                title = ""
                try:
                    title = page.title()
                except Exception:           # noqa: BLE001
                    pass
                _log(f"{label} 没有有效登录态（/api/user/self -> HTTP {raw.get('status')}，"
                     f"标题「{title}」）")
                _log(f"{label} 需要重新手登：python signin.py --login --site {key}"
                     f"，或在面板里点「重新登录」")
                ctx.close()
                return _result(False, "登录态失效，需要重新登录一次", mode="browser")
            _log(f"{label} 请在窗口里登录，检测到后自动保存并关闭，最多等 {wait_login}s")
            _log(f"{label} 注意：如果页面显示已登录但还是报错，请先「退出登录」再重新登一次")
            deadline = time.time() + wait_login
            while time.time() < deadline:
                page.wait_for_timeout(2000)
                check = _json_or_empty(self_state().get("text", ""))
                if not _reply_ok(check):
                    check = _json_or_empty(captured.get("self", ""))
                if _reply_ok(check):
                    user = check.get("data") or {}
                    cookie_count = len(ctx.cookies())
                    save_cookies_to_config(key, ctx.cookies())
                    token = captured.get("token") or ""
                    if token:
                        save_token_to_config(key, token)
                    else:
                        try:
                            save_token_to_config(key, page.evaluate(JS_TOKEN) or "")
                        except Exception:    # noqa: BLE001
                            pass
                    _log(f"{label} 登录成功：{user.get('username')}，"
                         f"{cookie_count} 条 cookie"
                         + ("＋访问令牌" if token else "")
                         + " 已写入 config.json")
                    ctx.close()
                    return _result(True, "登录态已保存（并写入 config）", user, "browser")
            ctx.close()
            return _result(False, "等待登录超时", mode="browser")

        user = self_reply.get("data") or (_json_or_empty(captured.get("self", "")).get("data") or {})
        if login_only:
            save_cookies_to_config(key, ctx.cookies())
            token = captured.get("token") or ""
            if token:
                save_token_to_config(key, token)
            else:
                try:
                    save_token_to_config(key, page.evaluate(JS_TOKEN) or "")
                except Exception:           # noqa: BLE001
                    pass
            _log(f"{label} 已登录：{user.get('username')}，cookie"
                 + ("＋令牌" if token else "") + " 已同步到 config.json")
            ctx.close()
            return _result(True, "登录态有效（已同步 cookie）", user, "browser")

        if not captured.get("body"):
            page.wait_for_timeout(1500)
            sign_reply = page.evaluate(JS_SIGN, captured.get("token") or "")
            captured["body"] = sign_reply.get("text", "")
            if sign_reply.get("path"):
                _log(f"{label} 调用 {sign_reply['path']}（HTTP {sign_reply.get('status')}）")
        result = _json_or_empty(captured.get("body", ""))
        msg = result.get("message") or "(无返回文案)"
        ok = _reply_ok(result) or ("已签到" in msg) or ("已经签到" in msg)
        _log(f"{label} 签到{'成功' if ok else '失败'}：{msg}")
        # user 是页面加载时（签到前）抓到的，签到后重新查一次，余额才是签到后的
        before_quota = user.get("quota")
        try:
            after = page.evaluate(JS_SELF, captured.get("token") or "")
            after_user = _json_or_empty(after).get("data") or {}
            if after_user:
                user = after_user
        except Exception:               # noqa: BLE001
            pass
        _log(f"{label} 余额 {fmt_usd(user.get('quota'))}"
             f" · 已用 {fmt_usd(user.get('used_quota'))}"
             f" · 分组 {user.get('group', '?')}")
        ctx.close()
        return _result(ok, msg, user, "browser", quota_before=before_quota)


# ------------------------------------------------------------------- 主流程


# ============================================================================
#  以下合并自 watch.py —— 倍率 / 模型 / 分组变动检测
# ============================================================================

#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
倍率 / 模型 / 分组 变动监控

数据源：站点的 /api/pricing（new-api 家族都提供）
  data[]          每个模型：model_name / model_ratio / completion_ratio / model_price
                            / quota_type / enable_groups
  group_ratio     分组倍率表：{core: 0.8, default: 1}
  usable_group    分组名与标签：{core: "用户分组"}

监控四类变动：
  1. 分组倍率变化     group_ratio      core 0.8 → 1.0
  2. 分组增删         usable_group     多了 / 少了哪些分组
  3. 模型上新 / 下线   data[]           新增或消失的模型
  4. 模型倍率变化      data[]           model_ratio / completion_ratio / model_price
  5. 模型开放分组变化  enable_groups    某模型对哪个分组开了或关了

用法：
    python watch.py                # 检查一次，与上次快照对比
    python watch.py --site anyrouter
    python watch.py --baseline     # 只更新基线，不产生变动事件
    python watch.py --status       # 只看当前基线，不发请求
"""

import argparse
import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path



BASE_DIR = Path(__file__).resolve().parent
WATCH_STATE_PATH = BASE_DIR / "watch_state.json"
CHANGES_PATH = BASE_DIR / "changes.json"
CHANGES_LOG = BASE_DIR / "changes.log"
ALERT = BASE_DIR / "alert.py"
ALERT_PAYLOAD = BASE_DIR / "alert_payload.json"
MAX_EVENTS = 300

# 默认触发强提醒的变动类型（可在 config.json 的 alert.types 里改）
DEFAULT_ALERT_TYPES = {"model_new", "model_gone", "model_ratio", "group_ratio",
                       "group_new", "group_gone", "user_group", "quota"}

RATIO_FIELDS = (("ratio", "输入价"), ("completion", "补全价"), ("price", "按次价"))


def load_json(path: Path, default):
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return default


def save_json(path: Path, payload) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, path)


# ------------------------------------------------------------------ 取数
def ensure_session(site, key: str, cfg: dict):
    """给检测模块用：账密优先、cookie 兜底、必要时 refresh，任一条通路成功即可。"""
    mode = (cfg.get("auth") or "password").lower()
    has_pwd = bool(cfg.get("username") and cfg.get("password"))
    if cfg.get("access_token"):
        site.access_token = cfg["access_token"]

    def _cookie():
        if cfg.get("cookie"):
            site.cookies.update(parse_cookie_blob(cfg["cookie"]))
        return bool(cfg.get("cookie") or site.access_token)

    def _login():
        ok, info, msg = site.login(cfg["username"], cfg["password"])
        if ok:
            tok = info.get("access_token") or ""
            if tok:
                site.access_token = tok
                save_token_to_config(key, tok)
            save_cookies_to_config(
                key, [{"name": k, "value": v} for k, v in site.cookies.items()])
            # /api/log/self?type=3 这类管理查询必须带 New-Api-User，
            # 登录后把 id 落到 config，下次建 Site 就有
            if not site.user_id:
                me = site.me() or {}
                if me.get("id"):
                    site.user_id = me["id"]
            if site.user_id:
                save_account_field(key, "user_id", str(site.user_id))
        return ok, msg

    if mode == "cookie":
        if not _cookie() and has_pwd:
            _login()
    elif has_pwd:
        if not _login()[0]:
            _cookie()
    else:
        _cookie()

    if site.me():
        return True, ""
    if refresh_access_token(site, key) and site.me():
        return True, ""
    if has_pwd:
        ok, msg = _login()
        if ok and site.me():
            return True, ""
        return False, f"登录失败：{msg}"
    return False, "登录态无效（需要更新 cookie）"


def fetch_snapshot(key: str, spec: dict, timeout: int) -> dict:
    """返回该站当前的倍率快照；失败时 snapshot 里带 error 字段。"""
    site = Site(key, spec, timeout)
    site.status()
    cfg = site_config(key)
    ok, err = ensure_session(site, key, cfg)
    if not ok:
        return {"fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "error": err}

    reply = site.call("/api/pricing")
    body = reply.json() or {}
    if not body.get("success") and not isinstance(body.get("data"), list):
        reason = body.get("message") or f"HTTP {reply.code}"
        if body.get("code") == "AUTH_UNAUTHORIZED" or reply.code == 401:
            reason = "登录态无效（需要更新 cookie）"
        return {"fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "error": reason}

    models: dict[str, dict] = {}
    seen_groups: set[str] = set()
    for item in body.get("data") or []:
        name = item.get("model_name") or item.get("model")
        if not name:
            continue
        enabled = sorted(item.get("enable_groups") or [])
        seen_groups.update(enabled)
        models[name] = {
            "ratio": item.get("model_ratio"),
            "completion": item.get("completion_ratio"),
            "price": item.get("model_price"),
            "quota_type": item.get("quota_type"),
            "groups": enabled,
        }
    # 站点定义过的分组 = 倍率表 ∪ 分组标签 ∪ 所有模型的 enable_groups
    # 后两类能让「只对某些模型开放、你没权限」的分组也进入监控
    groups = body.get("group_ratio") or {}
    labels = body.get("usable_group") or {}
    known = set(groups) | set(labels) | seen_groups
    me = site.me() or {}
    user_group = me.get("group") or ""
    return {
        "fetched_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "groups": groups,
        "group_labels": labels,
        "known_groups": sorted(known),
        "user_group": user_group,
        "user_group_ratio": groups.get(user_group) if user_group else None,
        "models": models,
        "error": "",
    }


# ------------------------------------------------------------------ 对比
def _event(site_key: str, kind: str, title: str, detail: str, level: str) -> dict:
    return {"ts": datetime.now().strftime("%Y-%m-%d %H:%M:%S"), "site": site_key,
            "type": kind, "title": title, "detail": detail, "level": level}


def _fmt(value) -> str:
    if value is None:
        return "—"
    return f"{value:g}" if isinstance(value, (int, float)) else str(value)


# new-api 的计价约定：每 100 万 token 的美元价 = 倍率 × 2
# （quota = tokens × ratio，且 500000 quota = $1，所以 1e6 token 正好是 2×ratio 美元）
def _money(value: float, per_call: bool = False) -> str:
    return f"${value:,.4g}/次" if per_call else f"${value:,.2f}/M"


def _model_price(m: dict, gmul: float) -> str:
    """一个模型的展示价：按次计费的报单价，按 token 的报输入/补全每百万单价。"""
    try:
        if m.get("quota_type") == 1 and m.get("price"):
            return _money(float(m["price"]), per_call=True)
        inp = float(m.get("ratio") or 0) * 2 * gmul
        out = inp * float(m.get("completion") or 0)
        return f"输入 {_money(inp)} · 补全 {_money(out)}"
    except (TypeError, ValueError):
        return ""


def _price_of(m: dict, field: str, gmul: float) -> float | None:
    try:
        if field == "price":
            return float(m.get("price") or 0)
        if field == "ratio":
            return float(m.get("ratio") or 0) * 2 * gmul
        return float(m.get("ratio") or 0) * float(m.get("completion") or 0) * 2 * gmul
    except (TypeError, ValueError):
        return None


def diff_snapshot(site_key: str, old: dict, new: dict) -> list[dict]:
    events: list[dict] = []

    # 1) 分组：倍率 / 增删（倍率表、中文标签、模型的 enable_groups 三处合起来看）
    old_groups, new_groups = old.get("groups") or {}, new.get("groups") or {}
    old_labels, labels = old.get("group_labels") or {}, new.get("group_labels") or {}
    old_known = set(old.get("known_groups") or [])
    new_known = set(new.get("known_groups") or [])
    legacy = "known_groups" not in old          # 老基线没这个字段，别误报「新增分组」

    old_ug = (old.get("user_group") or "").strip()
    new_ug = (new.get("user_group") or "").strip()
    old_ug_ratio = old.get("user_group_ratio")
    new_ug_ratio = new.get("user_group_ratio")
    moved = bool(old_ug and new_ug and old_ug != new_ug)   # 自己换组了
    own_group_names = {g for g in (old_ug, new_ug) if g}

    for name in sorted(set(old_groups) | set(new_groups) | set(old_labels)
                       | set(labels) | old_known | new_known):
        if name in own_group_names:
            continue                             # 自己所在的组由下面的 user_group 事件统一表述
        known_before = (name in old_groups or name in old_labels
                        or (not legacy and name in old_known))
        known_now = (name in new_groups or name in labels
                     or (not legacy and name in new_known))
        a, b = old_groups.get(name), new_groups.get(name)

        if not known_before and known_now:
            detail = (f"新增 {name} {_fmt(b)}" if b is not None
                      else f"{name}（仅模型标签，无倍率记录）")
            events.append(_event(site_key, "group_new", f"新增分组 {name}", detail, "info"))
        elif known_before and not known_now:
            events.append(_event(site_key, "group_gone", f"分组消失 {name}",
                                 f"{name} {_fmt(a)} → 消失", "warn"))
        elif a != b:
            level = "good" if (isinstance(b, (int, float)) and isinstance(a, (int, float))
                               and b < a) else "warn"
            events.append(_event(site_key, "group_ratio", f"分组倍率变化 {name}",
                                 f"{name} {_fmt(a)} → {name} {_fmt(b)}", level))

    # 自己所在的组：换组 or 倍率变动，统一成「旧组 旧倍率 → 新组 新倍率」
    if moved or (old_ug and new_ug and old_ug_ratio != new_ug_ratio):
        try:
            better = (float(new_ug_ratio or 0) < float(old_ug_ratio or 0))
        except (TypeError, ValueError):
            better = False
        title = "用户组变更" if moved else "用户组倍率变动"
        detail = f"{old_ug} {_fmt(old_ug_ratio)} → {new_ug} {_fmt(new_ug_ratio)}"
        events.append(_event(site_key, "user_group", title, detail,
                             "good" if better else "warn"))

    # 3) 模型上新 / 下线
    # 3) 模型上新 / 下线
    gmul = 1.0
    try:
        gmul = float(new.get("user_group_ratio") or 1)
    except (TypeError, ValueError):
        gmul = 1.0

    old_models, new_models = old.get("models") or {}, new.get("models") or {}
    for name in sorted(set(new_models) - set(old_models)):
        m = new_models[name]
        price = _model_price(m, gmul) or f"输入价 {_fmt(m.get('ratio'))}"
        events.append(_event(site_key, "model_new", f"新模型 {name}", price, "good"))
    for name in sorted(set(old_models) - set(new_models)):
        events.append(_event(site_key, "model_gone", f"模型下线 {name}",
                             "已从定价表移除", "warn"))

    # 4) 模型倍率 / 5) 开放分组
    for name in sorted(set(old_models) & set(new_models)):
        a, b = old_models[name], new_models[name]
        for field, label in RATIO_FIELDS:
            if a.get(field) != b.get(field):
                before = _price_of(a, field, gmul)
                after = _price_of(b, field, gmul)
                if before is None or after is None:
                    detail = f"{_fmt(a.get(field))} → {_fmt(b.get(field))}"
                else:
                    per_call = field == "price"
                    detail = f"{_money(before, per_call)} → {_money(after, per_call)}"
                events.append(_event(site_key, "model_ratio", f"{name} {label}变动",
                                     detail, "warn"))
        if (a.get("groups") or []) != (b.get("groups") or []):
            added = set(b.get("groups") or []) - set(a.get("groups") or [])
            removed = set(a.get("groups") or []) - set(b.get("groups") or [])
            bits = []
            if added:
                bits.append("开放给 " + ", ".join(sorted(added)))
            if removed:
                bits.append("关闭给 " + ", ".join(sorted(removed)))
            events.append(_event(site_key, "model_groups", f"{name} 可用分组变化",
                                 "；".join(bits), "info"))
    return events


# ------------------------------------------------------------------ 强提醒
def _pythonw() -> str:
    exe = Path(sys.executable)
    win = exe.with_name("pythonw.exe")
    return str(win if win.exists() else exe)


def notify_pref(kind: str) -> tuple[bool, bool]:
    """返回 (是否启用, 是否强提醒)。kind = signin / price。"""
    conf = (load_config().get("notify") or {})
    raw = conf.get(kind)
    default_strong = (kind == "price")
    if isinstance(raw, dict):
        return bool(raw.get("enabled", True)), bool(raw.get("strong", default_strong))
    if isinstance(raw, bool):
        return raw, default_strong
    return True, default_strong


def maybe_alert(events: list[dict]) -> None:
    """模型上新 / 价格变动等命中时，拉起置顶弹窗（独立进程，不阻塞本脚本）。"""
    conf = (load_config().get("alert") or {})
    if conf.get("enabled") is False:
        return
    types = set(conf.get("types") or DEFAULT_ALERT_TYPES)
    hits = [e for e in events if e.get("type") in types]
    if not hits:
        return

    # 固定三行：新增模型 / 价格变动 / 用户组倍率变动
    buckets = (
        ("新增模型", {"model_new"}),
        ("模型下线", {"model_gone"}),
        ("价格变动", {"model_ratio", "model_groups"}),
        ("用户组倍率变动", {"group_ratio", "user_group"}),
        ("可用分组变动", {"group_new", "group_gone"}),
        ("额度调整", {"quota"}),
    )

    def _item(e: dict) -> str:
        kind = e.get("type")
        detail = (e.get("detail") or "").strip()
        # 分组类事件的 detail 已经自解释（「core 0.8 → core 1」「新增 pro 0.6」）
        if kind in ("group_ratio", "group_new", "group_gone", "user_group"):
            return detail
        title = e.get("title", "")
        for pre in ("新模型 ", "模型下线 ", "模型 "):
            if title.startswith(pre):
                title = title[len(pre):]
                break
        title = title.replace("变动", "").strip()
        return f"{title}　{detail}".strip() if detail else title

    sections = []
    used = set()
    for label, kinds in buckets:
        items = [_item(e) for e in hits if e.get("type") in kinds]
        used |= {e.get("type") for e in hits if e.get("type") in kinds}
        sections.append({"label": label, "items": items})
    rest = [e for e in hits if e.get("type") not in used]
    if rest:
        sections.append({"label": "其他", "items": [_item(e) for e in rest]})

    sites = sorted({e.get("site", "") for e in hits})
    payload = {
        "title": f"检测到 {len(hits)} 项变动",
        "ts": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "site_hint": " · ".join(sites),
        "sections": sections,
        "events": hits,
    }
    alive, strong = notify_pref("price")
    if not alive:
        _log("[notify] 价格提醒已关闭，跳过弹窗")
        return

    rows = []
    for label, kinds in buckets:
        picked = [e for e in hits if e.get("type") in kinds]
        for ev in picked:
            it = _item(ev)
            name, detail = it.split("　", 1) if "　" in it else (it, "")
            rows.append({"tag": label, "text": name, "detail": detail,
                         "site": ev.get("site", "")})
    used_types = {e.get("type") for e in hits}
    rest = [e for e in hits if e.get("type") not in used_types]
    for ev in rest:
        it = _item(ev)
        name, detail = it.split("　", 1) if "　" in it else (it, "")
        rows.append({"tag": "其他", "text": name, "detail": detail,
                     "site": ev.get("site", "")})
    if not rows:
        return
    title = f"检测到 {len(hits)} 项变动"
    _log(f"[notify] {title}｜{rows[0]['text']}")
    notify_system(title, strong=strong, accent="#D93F3F", items=rows, kind="price")


# ------------------------------------------------------------------ 主流程

# ============================================================================
#  签到主流程
# ============================================================================
def main_signin(argv=None) -> int:
    if sys.stdout is None:                  # pythonw：无控制台，别让 print 炸掉
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
            sys.stderr = sys.stdout
        except OSError:
            pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    ap = argparse.ArgumentParser(description="agentrouter / anyrouter 每日签到")
    ap.add_argument("--site", action="append", choices=list(SITE_SPECS))
    ap.add_argument("--probe", action="store_true", help="只探活，不需要凭据")
    ap.add_argument("--status", action="store_true", help="只看余额，不签到")
    ap.add_argument("--login", action="store_true", help="打开浏览器手动登录一次并保存")
    ap.add_argument("--wait-login", type=int, default=300)
    ap.add_argument("--timeout", type=int, default=45)
    ap.add_argument("--no-notify", action="store_true", help="不发送签到通知")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args(argv)

    enabled = load_config().get("sites") or {}
    targets = args.site or [k for k in SITE_SPECS if enabled.get(k, {}).get("enabled", True)]

    _log("=" * 58)
    if args.probe:
        ok = [probe(k, SITE_SPECS[k], args.timeout) for k in targets]
        for k in targets:
            if SITE_SPECS[k].get("browser"):
                mark = ("配置目录已存在（有效性未验证）" if (BROWSER_DIR / k).exists()
                        else "尚未创建，需先 --login")
                _log(f"[{k}] 浏览器登录态：{mark}")
        _log(f"探活结果：{sum(ok)}/{len(ok)} 个站点可用")
        return 0 if all(ok) else 1

    # 总开关：关掉后定时任务与手动签到都不再真正跑
    # （探活 / 查状态 / 登录配置不受影响，否则关掉后连账号都改不了）
    if load_config().get("enabled", True) is False and not args.login:
        _log("总开关已关闭（config.enabled=false），本次签到跳过")
        return 0

    # 跑之前先把上一次的余额记下来：卡片上要显示「上次 → 这次」
    prev_quota = dict((load_json(STATE_PATH, {"sites": {}}).get("sites") or {}))
    results = {}
    for key in targets:
        spec = SITE_SPECS[key]
        site_cfg = (load_config().get("sites") or {}).get(key, {})
        if site_cfg.get("enabled", True) is False and not args.site:
            _log(f"[{key}] config 中已禁用，跳过")
            continue

        # 浏览器手动登录是站点级的（profile 按站点存），整套只跑一次
        if args.login:
            if not spec.get("browser"):
                _log(f"[{key}] 本站不需要浏览器登录，直接填账号密码即可")
                continue
            _log(f"[{key}] 浏览器登录模式")
            res = run_browser(key, spec, args.timeout, login_only=True,
                              wait_login=args.wait_login)
            if not res["ok"]:
                results[f"{key}::login"] = res
                continue
            # 登录后立刻用刚存下的 cookie/令牌走一次接口模式，顺手签到
            _log(f"[{key}] 登录完成，接着走接口模式签到")
            accs0 = site_accounts(key)
            cfg0 = accs0[0] if accs0 else site_config(key)
            res2 = run_site(key, spec, cfg0, args.timeout, args.verbose, False)
            if res2["ok"]:
                res = res2
            else:
                _log(f"[{key}] 接口模式未成功：{res2['message']}")
            results[f"{key}::login"] = res
            continue

        accs = site_accounts(key)
        if not accs:
            # 一个账号都没配：退回浏览器模式，复用站点级登录态
            _log(f"[{key}] 没配置账号，走浏览器模式（复用 .browser/{key}）")
            try:
                res = run_browser(key, spec, args.timeout)
            except Exception as exc:                   # noqa: BLE001
                _log(f"[{key}] 异常：{type(exc).__name__}: {exc}")
                res = _result(False, f"异常：{type(exc).__name__}: {exc}")
            record_state(key, res)
            results[key] = res
            continue

        multi = len(accs) > 1
        for acc in accs:
            if acc.get("enabled") is False:
                _log(f"[{key}/{acc['name']}] 账号已停用，跳过")
                continue
            acc_key = f"{key}::{acc['id']}"
            _ACC_CTX.update(key=key, id=acc["id"])
            try:
                if multi:
                    _log(f"[{key}/{acc['name']}] 开始签到")
                res = run_site(key, spec, acc, args.timeout, args.verbose, args.status)
                if (not res["ok"] and spec.get("browser")
                        and any(m in (res.get("message") or "")
                                for m in ("登录态无效", "登录态失效", "无法自动续期"))
                        and (BROWSER_DIR / key).exists()):
                    _log(f"[{key}/{acc['name']}] 接口模式登录态失效，改用浏览器模式重试")
                    res = run_browser(key, spec, args.timeout)
            except Exception as exc:                   # noqa: BLE001
                _log(f"[{key}/{acc['name']}] 异常：{type(exc).__name__}: {exc}")
                res = _result(False, f"异常：{type(exc).__name__}: {exc}")
            res["account_id"] = acc["id"]
            res["account_name"] = acc["name"] if multi else ""
            record_state(acc_key, res)
            results[acc_key] = res
        _ACC_CTX.update(key=None, id=None)

    if not args.login:
        bad = [k for k, r in results.items() if not r.get("ok")]
        _log(f"汇总：成功 {len(results) - len(bad)} / 共 {len(results)}"
             + (f"；失败 {', '.join(bad)}" if bad else ""))
        alive, strong = notify_pref("signin")
        if alive and not getattr(args, "no_notify", False):
            title, items = signin_items(results, prev_quota)
            _log(f"[notify] {title}｜" + " / ".join(
                f"{it['tag']} {it['text']}" for it in items))
            notify_system(title, "", strong=strong, items=items, kind="signin")
        return 0 if not bad else 1
    return 0



# ============================================================================
#  检测主流程
# ============================================================================
def fetch_balance_events(key: str, spec: dict, state: dict,
                         timeout: int) -> list[dict]:
    """余额突增兜底：站点不给看管理日志时，用余额变化反推「有人加钱了」。

    只报告扣掉签到之后的净增量 —— 每天固定 +$25 的签到不算加钱，
    所以先把上次检测至今的签到记录捞出来抵扣。
    阈值 0.5 美元，挡掉汇率/取整的零头。
    """
    store = state.setdefault("balance", {})
    prev = store.get(key) or {}
    signed = 0.0
    try:
        site = Site(key, spec, timeout)
        site.status()
        ok, _err = ensure_session(site, key, site_config(key))
        if not ok:
            return []
        me = site.me()
        if not me or me.get("quota") is None:
            return []
        cur = int(me.get("quota") or 0)
        prev_ts = int(prev.get("ts") or 0)
        if prev_ts:
            reply = site.call("/api/log/self?p=1&page_size=10&type=4")
            for x in (((reply.json() or {}).get("data") or {}).get("items") or []):
                if int(x.get("created_at") or 0) <= prev_ts:
                    continue
                content = str(x.get("content") or "")
                low = content.lower()
                if "签到" not in content and "check-in" not in low and "checkin" not in low:
                    continue
                m = re.search(r"[￥$＄]\s*([\d,]+(?:\.\d+)?)", content)
                if m:
                    signed += float(m.group(1).replace(",", ""))
        store[key] = {"quota": cur, "ts": int(time.time())}
    except Exception:                                  # noqa: BLE001
        return []

    if not prev.get("quota"):
        return []                                      # 第一次只记基线
    net = (cur - int(prev["quota"])) / 500000 - signed
    if net <= 0.5:
        return []
    return [_event(key, "quota", "账户额度增加", f"+${net:,.2f}", "good")]


def _admin_log_to_event(item: dict, key: str) -> dict:
    """把一条管理日志转成通知事件：标题精简，金额单独算一个 +/−$x.xx。"""
    content = str(item.get("content") or "").strip()
    low = content.lower()
    quota = int(item.get("quota") or 0)
    amount = None
    m = re.search(r"[￥$＄]\s*([\d,]+(?:\.\d+)?)", content)
    if m:
        amount = float(m.group(1).replace(",", ""))
    elif quota:
        amount = abs(quota) / 500000
    detail = ""
    if amount is not None:
        sign = "+" if quota >= 0 else "−"
        detail = f"{sign}${amount:,.2f}"
    if "增加" in content or "add" in low:
        title = "管理员增加额度"
    elif "减少" in content or "扣除" in content or "deduct" in low:
        title = "管理员减少额度"
    else:
        title = (content[:24] or "管理员调整了额度")
    return _event(key, "quota", title, detail, "good")


def fetch_admin_log_events(key: str, spec: dict, state: dict,
                           timeout: int) -> list[dict]:
    """顺带看一眼管理类日志（管理员加/减额度），把金额写成事件。

    去重按 created_at 时间戳：日志的 id 是全局流水号（跨用户），大小和时间无关，
    按 id 去重会把新记录当成旧的漏掉 —— 12-08 那条 $103.11 就是这么漏的。
    首次运行只记基线，不把历史记录全弹一遍。
    """
    store = state.setdefault("admin_log", {})
    prev = store.get(key)
    if isinstance(prev, dict):
        last_ts = int(prev.get("ts") or 0)
    elif isinstance(prev, (int, float)) and prev:
        last_ts = 0                      # 旧格式存的是 id，直接重建基线
    else:
        last_ts = 0

    try:
        site = Site(key, spec, timeout)
        site.status()
        ok, _err = ensure_session(site, key, site_config(key))
        if not ok:
            _log(f"[{key}] 管理日志跳过：会话未建立（{_err}）")
            return []
        reply = site.call("/api/log/self?p=1&page_size=20&type=3")
        body = reply.json() or {}
        if not body.get("success", True):
            _log(f"[{key}] 管理日志被拒：{body.get('message') or '未知'}")
            return []
        items = ((body.get("data") or {}).get("items") or [])
    except Exception as exc:                           # noqa: BLE001
        _log(f"[{key}] 管理日志查询异常：{type(exc).__name__}: {exc}")
        return []
    if not items:
        return []

    stamps = [int(x.get("created_at") or 0) for x in items]
    newest_ts = max(stamps)
    if last_ts == 0:                     # 首次只建基线
        store[key] = {"ts": newest_ts}
        return []

    fresh = [x for x in items if int(x.get("created_at") or 0) > last_ts]
    store[key] = {"ts": max(newest_ts, last_ts)}
    if not fresh:
        return []
    return [_admin_log_to_event(x, key)
            for x in sorted(fresh, key=lambda r: int(r.get("created_at") or 0))]


def main_watch(argv=None) -> int:
    if sys.stdout is None:
        try:
            sys.stdout = open(os.devnull, "w", encoding="utf-8")
            sys.stderr = sys.stdout
        except OSError:
            pass
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    ap = argparse.ArgumentParser(description="倍率 / 模型 / 分组变动监控")
    ap.add_argument("--site", action="append", choices=list(SITE_SPECS))
    ap.add_argument("--baseline", action="store_true", help="只重建基线，不产生事件")
    ap.add_argument("--status", action="store_true", help="只看当前基线")
    ap.add_argument("--timeout", type=int, default=45)
    args = ap.parse_args(argv)

    # 总开关：关掉后不再拉取检测（只看状态 --status 不受影响）
    if load_config().get("enabled", True) is False and not args.status:
        _log("总开关已关闭（config.enabled=false），本次检测跳过")
        return 0

    state = load_json(WATCH_STATE_PATH, {"sites": {}})
    changes = load_json(CHANGES_PATH, {"events": []})
    sites = state.setdefault("sites", {})
    targets = args.site or list(SITE_SPECS)

    if args.status:
        for key in targets:
            snap = sites.get(key)
            if not snap:
                _log(f"[{key}] 还没有基线")
                continue
            _log(f"[{key}] {snap.get('fetched_at')} · 模型 {len(snap.get('models') or {})} 个"
                 f" · 分组 {len(snap.get('groups') or {})} 个"
                 + (f" · 错误：{snap['error']}" if snap.get("error") else ""))
        return 0

    _log("=" * 58)
    new_events: list[dict] = []
    for key in targets:
        spec = SITE_SPECS[key]
        _log(f"[{key}] 拉取 /api/pricing …")
        try:
            snap = fetch_snapshot(key, spec, args.timeout)
        except Exception as exc:                       # noqa: BLE001
            _log(f"[{key}] 取数异常：{type(exc).__name__}: {exc}")
            continue

        if snap.get("error"):
            _log(f"[{key}] 取数失败：{snap['error']}")
            sites.setdefault(key, {})["error"] = snap["error"]
            sites[key]["checked_at"] = snap["fetched_at"]
            continue

        old = sites.get(key) or {}
        fresh = not old.get("models")
        if old.get("error"):
            snap["error"] = ""
        if fresh or args.baseline:
            _log(f"[{key}] 建立基线：模型 {len(snap['models'])} 个 · 分组 {len(snap.get('known_groups') or snap['groups'])} 个")
        else:
            events = diff_snapshot(key, old, snap)
            for ev in events:
                _log(f"[{key}] {ev['title']}　{ev['detail']}")
            if not events:
                _log(f"[{key}] 无变动（模型 {len(snap['models'])} 个 · "
                     f"分组 {len(snap.get('known_groups') or snap['groups'])} 个）")
            new_events.extend(events)
        snap["error"] = ""
        sites[key] = snap

        # 额度变动：能看管理日志就看日志，看不到就用余额反推
        admin_events = fetch_admin_log_events(key, spec, state, args.timeout)
        if not admin_events:
            admin_events = fetch_balance_events(key, spec, state, args.timeout)
        for ev in admin_events:
            _log(f"[{key}] {ev['title']}　{ev['detail']}")
            new_events.append(ev)

    state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    save_json(WATCH_STATE_PATH, state)

    if new_events:
        batch = state["last_run"]
        for ev in new_events:
            ev["batch"] = batch          # 同一批变动共享一个批次号，面板只显示最新一批
        events = (changes.get("events") or []) + new_events
        changes["events"] = events[-MAX_EVENTS:]
        changes["batch"] = batch
        changes["updated"] = batch
        save_json(CHANGES_PATH, changes)
        try:
            with open(CHANGES_LOG, "a", encoding="utf-8") as fh:
                for ev in new_events:
                    fh.write(f"{ev['ts']} [{ev['site']}] {ev['title']}　{ev['detail']}\n")
        except OSError:
            pass

    _log(f"完成：本次变动 {len(new_events)} 项 · 基线已更新")
    if new_events:
        maybe_alert(new_events)
    return 0



# ============================================================================
#  统一入口
# ============================================================================
USAGE = """用法:
  python app.py                先签到，再检查倍率变动
  python app.py signin         只签到
  python app.py watch          只检查变动（有变动弹窗）
  python app.py setup          交互式配置账号
  python app.py status         查看状态
  python app.py install        安装计划任务
  python app.py demo           预览提醒弹窗
"""


def setup_wizard() -> int:
    cfg = load_config()
    sites = cfg.setdefault("sites", {})
    print("填账号信息，直接回车表示跳过（保留原值）\n")
    for key, spec in SITE_SPECS.items():
        cur = sites.setdefault(key, {})
        for field in ("enabled", "username", "password", "cookie", "access_token"):
            cur.setdefault(field, True if field == "enabled" else "")
        print(f"--- {spec['name']} ({key}) ---")
        ask_u = input(f"  用户名 [{cur.get('username') or '空'}]: ").strip()
        if ask_u:
            cur["username"] = ask_u
        ask_p = input("  密码（回车跳过，输入时可见）: ").strip()
        if ask_p:
            cur["password"] = ask_p
        print()
    save_config(cfg)
    print("已写入 config.json。接着可以跑：python app.py")
    return 0


def show_status() -> int:
    st = load_json(STATE_PATH, {"sites": {}})
    print("== 签到 ==")
    for key, v in (st.get("sites") or {}).items():
        quota = (v.get("quota") or 0) / 500000
        flag = "OK " if v.get("ok") else "FAIL"
        print(f"  [{flag}] {key}: {v.get('checked_at')} | {str(v.get('message'))[:44]}"
              f" | ${quota:.2f}")
    ws = load_json(WATCH_STATE_PATH, {})
    print(f"\n== 变动监控 ==\n  上次检查: {ws.get('last_run') or '从未'}")
    for key, v in (ws.get("sites") or {}).items():
        print(f"  {key}: 模型 {len(v.get('models') or {})} 个"
              f" | 分组 {len(v.get('known_groups') or [])} 个"
              f" | {v.get('error') or '正常'}")
    return 0


def launch_demo() -> int:
    alert = BASE_DIR / "alert.py"
    if not alert.exists():
        print("同目录下没有 alert.py，无法预览弹窗")
        return 1
    return subprocess.call([sys.executable, "-X", "utf8", str(alert), "--demo"])


def install_tasks() -> int:
    script = BASE_DIR / "setup_task.py"
    if not script.exists():
        print("同目录下没有 setup_task.py，无法安装计划任务")
        return 1
    return subprocess.call([sys.executable, "-X", "utf8", str(script)])


def notify_system(title: str, body: str = "", strong: bool = False,
                  accent: str = "#0F8A4D", items=None, kind: str = "other") -> str:
    """弹一张角落卡片；items 给定时按「标签 + 标题 + 详情」行式渲染。

    kind 区分卡片类型：同类型新卡顶掉旧卡，不同类型共存（签到不被变动挤掉）。
    """
    script = BASE_DIR / "notify.py"
    if not script.exists():
        return "missing"
    exe = _pythonw() if sys.platform == "win32" else sys.executable
    cmd = [exe, "-X", "utf8", str(script), "--title", title, "--accent", accent,
           "--kind", kind]
    if items:
        cmd += ["--items", json.dumps(items, ensure_ascii=False)]
    else:
        cmd += ["--body", body]
    if strong:
        cmd.append("--strong")
    try:
        subprocess.Popen(cmd, cwd=str(BASE_DIR), close_fds=True)
        return "sent"
    except Exception as exc:              # noqa: BLE001
        _log(f"[notify] 发送失败：{type(exc).__name__}: {exc}")
        return "failed"


def signin_items(results: dict, prev: dict | None = None) -> tuple[str, list]:
    """签到卡片：每站一行，站点胶囊 + 签到后余额（大字号）+ 签到前余额说明。

    左边优先用本次签到前实时查到的值（quota_before）—— 那是签到前一两秒的真实余额。
    只有拿不到实时值时才退回 state 里的旧快照，否则隔夜的正常消耗会被当成签到扣钱。
    """
    prev = prev or {}
    ok_n = sum(1 for r in results.values() if r.get("ok"))
    order = {k: i for i, k in enumerate(SITE_SPECS)}

    def sort_key(k: str):
        return (order.get(k.split("::")[0], 99), k)

    items = []
    for key in sorted(results, key=sort_key):
        r = results[key]
        base = key.split("::")[0]
        acc = r.get("account_name") or ""
        tag = f"{base} · {acc}" if acc else base
        after = r.get("quota")
        if not r.get("ok") and not after:
            items.append({"tag": tag, "text": "签到失败",
                          "detail": str(r.get("message") or "")})
            continue
        if after is None:
            items.append({"tag": tag, "text": "—"})
            continue
        before = r.get("quota_before")
        if before is None:              # 老记录没有实时值，才退回旧快照
            before = (prev.get(key) or {}).get("quota")
            if before is None:
                sibs = [k for k in results if k.split("::")[0] == base]
                if len(sibs) == 1:      # 只在该站只有一个账号时才用站点级旧值
                    before = (prev.get(base) or {}).get("quota")
        text = f"${int(after) / 500000:,.2f}"
        if before is not None and int(before) != int(after):
            text = (f"${int(before) / 500000:,.2f} → "
                    f"${int(after) / 500000:,.2f}")
        items.append({"tag": tag, "text": text, "amount": True})
    title = (f"签到完成 {ok_n}/{len(results)}" if ok_n == len(results)
             else f"签到 {ok_n}/{len(results)}，有站点失败")
    return title, items


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv:
        rc = main_signin([])
        main_watch([])
        return rc
    cmd, rest = argv[0], argv[1:]
    if cmd == "signin":
        return main_signin(rest)
    if cmd == "watch":
        return main_watch(rest)
    if cmd == "setup":
        return setup_wizard()
    if cmd == "status":
        return show_status()
    if cmd == "install":
        return install_tasks()
    if cmd == "demo":
        return launch_demo()
    if cmd in ("-h", "--help", "help"):
        print(USAGE)
        return 0
    return main_signin(argv)          # 兼容旧用法：--site / --login


if __name__ == "__main__":
    sys.exit(main())
