#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
签到面板：本地小服务，把 signin.py 的结果可视化并提供按钮。

  GET  /                 面板页面
  GET  /api/state        两个站的状态（读 state.json）+ 是否正在跑
  GET  /api/log          最近日志尾部
  POST /api/run          {"site": "all" | "anyrouter" | "agentrouter"}
  POST /api/login        {"site": "anyrouter"}  打开托管登录窗口
  POST /api/cancel       取消正在跑的登录/签到
  POST /api/config       {"site": "...", "fields": {...}}  保存凭据到 config.json

只监听 127.0.0.1，不对外暴露。Ctrl+C 结束。
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
APP = BASE_DIR / "app.py"

SETUP_TASK = BASE_DIR / "setup_task.py"
CONFIG_PATH = BASE_DIR / "config.json"
STATE_PATH = BASE_DIR / "state.json"
CHANGES_PATH = BASE_DIR / "changes.json"
WATCH_STATE = BASE_DIR / "watch_state.json"
LOG_PATH = BASE_DIR / "signin.log"
PANEL_LOG = BASE_DIR / "panel.log"
HTML_PATH = BASE_DIR / "panel.html"

SITE_KEYS = ("anyrouter", "agentrouter")
SAVEABLE = ("enabled", "username", "password", "cookie", "access_token")
ACCOUNT_FIELDS = ("label", "username", "password", "cookie", "access_token",
                  "user_id", "auth", "enabled")

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_lock = threading.Lock()
_runtime = {"running": "", "output": "", "started": "", "finished": "", "proc": None}


def _sites_from_state() -> dict:
    if not STATE_PATH.exists():
        return {}
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8")).get("sites", {})
    except ValueError:
        return {}


def _load_config() -> dict:
    if not CONFIG_PATH.exists():
        return {}
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except ValueError:
        return {}


def _accounts_view(item: dict, key: str) -> list[dict]:
    """只读地展开某站的账号列表；老的单账号字段自动当成一个账号。"""
    raw = item.get("accounts")
    if not isinstance(raw, list) or not raw:
        has = any(item.get(k) for k in ("username", "password", "cookie", "access_token"))
        raw = [item] if has else []
    out = []
    for i, a in enumerate(raw):
        if not isinstance(a, dict):
            continue
        user = str(a.get("username") or "")
        out.append({
            "id": str(a.get("id") or f"{key}-{i + 1}"),
            "label": str(a.get("label") or ""),
            "name": str(a.get("label") or ("主号" if i == 0 else f"账号{i + 1}")),
            "username": "(环境变量)" if user.startswith("env:") else user,
            "enabled": a.get("enabled", True),
            "auth": str(a.get("auth") or "password"),
            "has_password": bool(a.get("password")),
            "has_cookie": bool(a.get("cookie")),
            "has_token": bool(a.get("access_token")),
        })
    return out


def _config_summary() -> dict:
    cfg = _load_config()
    state = _sites_from_state()
    out = {}
    for key, item in (cfg.get("sites") or {}).items():
        accs = _accounts_view(item, key)
        for a in accs:                    # 每个账号只认自己的结果
            st = state.get(f"{key}::{a['id']}")
            if st is None and len(accs) == 1:
                st = state.get(key)       # 老格式只有站点级记录时才兜底
            a["state"] = st or {}
        out[key] = {
            "enabled": item.get("enabled", True),
            "accounts": accs,
            "username": accs[0]["username"] if accs else "",
            "has_credential": any(a["has_password"] or a["has_cookie"] or a["has_token"]
                                  for a in accs),
            "browser_profile": (BASE_DIR / ".browser" / key).exists(),
        }
    return out


def _save_notify(signin_mode, price_mode) -> tuple[bool, str]:
    """把「强提醒 / 弱提醒 / 关闭」写进 config.json 的 notify。"""
    mapping = {"strong": True, "weak": False, "off": None}

    def norm(v):
        v = (v or "").strip().lower()
        return v if v in mapping else None

    cfg = _load_config()
    notify = cfg.setdefault("notify", {})
    labels = []
    for key, mode in (("signin", signin_mode), ("price", price_mode)):
        m = norm(mode)
        if m is None:
            continue
        if m == "off":
            notify[key] = {"enabled": False, "strong": False}
        else:
            notify[key] = {"enabled": True, "strong": bool(mapping[m])}
        labels.append(f"{'签到' if key == 'signin' else '倍率'}={'强' if m == 'strong' else '弱' if m == 'weak' else '关'}")
    if not labels:
        return False, "没有可保存的通知设置"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return True, "已保存：" + "，".join(labels)


def _watch_minutes(raw) -> int:
    """把配置里的检测间隔读成分钟：新版直接是分钟；旧版(<=24)按小时换算。"""
    try:
        v = int(round(float(raw)))
    except (TypeError, ValueError):
        return 60
    if v <= 24:                       # 旧版小时制
        v *= 60
    return v if v > 0 else 60


def _save_schedule(times, every) -> tuple[bool, str]:
    """校验并写入 config.json 的 schedule（签到时间点 + 检测间隔分钟）。"""
    cleaned = []
    for t in (times or []):
        t = str(t).strip()
        if not t:
            continue
        m = re.fullmatch(r"([01]?\d|2[0-3]):([0-5]\d)", t)
        if not m:
            return False, f"时间格式不对：{t}（要 HH:MM，例如 09:05）"
        cleaned.append(f"{int(m.group(1)):02d}:{m.group(2)}")
    if not cleaned:
        return False, "至少填一个签到时间"
    try:
        n = int(round(float(str(every).strip())))
    except (TypeError, ValueError):
        return False, "检测间隔要填分钟数（例如 60 = 1 小时，30 = 半小时）"
    if n <= 0:
        return False, "检测间隔要大于 0 分钟"
    cfg = _load_config()
    cfg["schedule"] = {"signin": sorted(set(cleaned)), "watch_every": n}
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, CONFIG_PATH)
    return True, f"已保存：签到 {' / '.join(sorted(set(cleaned)))}，每 {n} 分钟检测"


def _save_site_config(site: str, fields: dict) -> tuple[bool, str]:
    """只允许写白名单字段，空字符串表示清除。返回 (是否写入, 说明)。"""
    if site not in SITE_KEYS:
        return False, f"未知站点：{site}"
    cfg = _load_config()
    cfg.setdefault("sites", {}).setdefault(site, {})
    changed = []
    for key in SAVEABLE:
        if key not in fields:
            continue
        value = fields.get(key)
        if isinstance(value, str):
            value = value.strip()
        cfg["sites"][site][key] = value
        changed.append(key)
    if not changed:
        return False, "没有可保存的字段"
    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError as exc:
        return False, f"写入 config.json 失败：{exc}"
    return True, "已保存：" + ", ".join(changed)


def _ensure_accounts(cfg: dict, site: str) -> list:
    """拿到某站的 accounts 列表；老的单账号字段自动迁移成一条。"""
    site_cfg = cfg.setdefault("sites", {}).setdefault(site, {})
    accs = site_cfg.get("accounts")
    if isinstance(accs, list):
        return accs
    accs = []
    has = any(site_cfg.get(k) for k in ("username", "password", "cookie", "access_token"))
    if has:
        accs.append({
            "id": f"{site}-1",
            "label": "",
            "username": site_cfg.pop("username", "") or "",
            "password": site_cfg.pop("password", "") or "",
            "cookie": site_cfg.pop("cookie", "") or "",
            "access_token": site_cfg.pop("access_token", "") or "",
            "user_id": site_cfg.pop("user_id", "") or "",
            "auth": site_cfg.pop("auth", "password") or "password",
            "enabled": True,
        })
    site_cfg["accounts"] = accs
    return accs


def _save_account(site: str, action: str, acc_id: str,
                  fields: dict) -> tuple[bool, str]:
    """新增 / 修改 / 删除单个账号。密码或 cookie 留空表示不修改。"""
    if site not in SITE_KEYS:
        return False, f"未知站点：{site}"
    cfg = _load_config()
    accs = _ensure_accounts(cfg, site)
    action = (action or "").strip().lower()

    if action == "add":
        ids = {str(a.get("id")) for a in accs if isinstance(a, dict)}
        n = 1
        while f"{site}-{n}" in ids:
            n += 1
        acc = {"id": f"{site}-{n}", "label": "", "username": "", "password": "",
               "cookie": "", "access_token": "", "user_id": "",
               "auth": "password", "enabled": True}
        if not accs:
            acc["label"] = "主号"
        accs.append(acc)
        msg = "已添加账号，填好账号密码后保存"
    elif action in ("update", "delete"):
        idx = next((i for i, a in enumerate(accs)
                    if isinstance(a, dict) and str(a.get("id")) == str(acc_id)), -1)
        if idx < 0:
            return False, "找不到这个账号，刷新一下再试"
        if action == "delete":
            if len(accs) <= 1:
                return False, "至少留一个账号，不能全删"
            accs.pop(idx)
            msg = "已删除账号"
        else:
            acc = accs[idx]
            for k in ACCOUNT_FIELDS:
                if k not in fields:
                    continue
                v = fields[k]
                if isinstance(v, str):
                    v = v.strip()
                if k in ("password", "cookie", "access_token") and not v:
                    continue                    # 留空 = 不改，避免误清空
                if k == "auth" and v not in ("password", "cookie"):
                    continue
                acc[k] = v
            msg = "已保存账号"
    else:
        return False, "未知操作"

    tmp = CONFIG_PATH.with_suffix(".json.tmp")
    try:
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, CONFIG_PATH)
    except OSError as exc:
        return False, f"写入 config.json 失败：{exc}"
    return True, msg


def _run(args: list[str], tag: str, script: Path = APP) -> None:
    """在后台线程里跑 signin.py / watch.py，输出留在 _runtime 里给前端看。"""
    with _lock:
        if _runtime["running"]:
            return
        _runtime.update(running=tag, output="", started=datetime.now().strftime("%H:%M:%S"),
                        finished="")

    def worker():
        lines: list[str] = []
        try:
            proc = subprocess.Popen(
                [sys.executable, "-X", "utf8", str(script)] + args,
                cwd=str(BASE_DIR), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                text=True, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW,
            )
            with _lock:
                _runtime["proc"] = proc
            for line in proc.stdout:          # 流式读，前端能边跑边看
                lines.append(line.rstrip())
                with _lock:
                    _runtime["output"] = "\n".join(lines[-200:])
            proc.wait()
        except Exception as exc:              # noqa: BLE001
            lines.append(f"[panel] 启动失败：{type(exc).__name__}: {exc}")
        finally:
            with _lock:
                _runtime["running"] = ""
                _runtime["proc"] = None
                _runtime["output"] = "\n".join(lines[-200:])
                _runtime["finished"] = datetime.now().strftime("%H:%M:%S")
            try:
                with open(PANEL_LOG, "a", encoding="utf-8") as fh:
                    fh.write(f"\n===== {tag} @ {_runtime['started']} =====\n")
                    fh.write("\n".join(lines) + "\n")
            except OSError:
                pass

    threading.Thread(target=worker, daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    server_version = "SignPanel/1.0"

    def log_message(self, fmt, *args):        # 静音：别把访问日志刷到控制台
        pass

    # -- helpers ------------------------------------------------------
    def _send(self, body: bytes, ctype: str, code: int = 200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, payload: dict, code: int = 200):
        self._send(json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8", code)

    def _body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except ValueError:
            return {}

    # -- routes -------------------------------------------------------
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            if not HTML_PATH.exists():
                self._send(b"panel.html missing", "text/plain; charset=utf-8", 500)
                return
            self._send(HTML_PATH.read_bytes(), "text/html; charset=utf-8")
        elif path == "/api/state":
            with _lock:
                runtime = {k: v for k, v in _runtime.items() if k != "proc"}
            self._json({
                "sites": _sites_from_state(),
                "config": _config_summary(),
                "runtime": runtime,
                "browser_profile": (BASE_DIR / ".browser" / "anyrouter").exists(),
                "schedule": {**(_load_config().get("schedule") or {}),
                             "watch_every": _watch_minutes(
                                 (_load_config().get("schedule") or {}).get("watch_every"))},
                "notify": (_load_config().get("notify") or {}),
                "enabled": _load_config().get("enabled", True),
                "server_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            })
        elif path == "/api/log":
            tail = []
            if LOG_PATH.exists():
                try:
                    tail = LOG_PATH.read_text(encoding="utf-8",
                                              errors="replace").splitlines()[-80:]
                except OSError:
                    tail = []
            self._json({"lines": tail})
        elif path == "/api/changes":
            changes = {"events": []}
            if CHANGES_PATH.exists():
                try:
                    changes = json.loads(CHANGES_PATH.read_text(encoding="utf-8"))
                except ValueError:
                    pass
            wstate = {}
            if WATCH_STATE.exists():
                try:
                    wstate = json.loads(WATCH_STATE.read_text(encoding="utf-8"))
                except ValueError:
                    pass
            summary = {}
            for key, snap in (wstate.get("sites") or {}).items():
                ratios = snap.get("groups") or {}
                detail = " · ".join(
                    f"{g} {v:g}" if isinstance(v, (int, float)) else f"{g} {v}"
                    for g, v in sorted(ratios.items()))
                summary[key] = {
                    "fetched_at": snap.get("fetched_at", ""),
                    "models": len(snap.get("models") or {}),
                    "groups": len(snap.get("known_groups") or ratios or {}),
                    "group_detail": detail,
                    "error": snap.get("error", ""),
                }
            self._json({"events": (changes.get("events") or [])[-200:],
                        "batch": changes.get("batch", ""),
                        "updated": changes.get("updated", ""),
                        "last_run": wstate.get("last_run", ""),
                        "sites": summary})
        else:
            self._send(b"not found", "text/plain; charset=utf-8", 404)

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        payload = self._body()
        site = (payload.get("site") or "all").strip()

        if path == "/api/run":
            with _lock:
                busy = bool(_runtime["running"])
            if busy:
                self._json({"ok": False, "message": "已有任务在跑，等它结束"}, 409)
                return
            args = [] if site == "all" else ["--site", site]
            _run(args, f"run:{site}")
            self._json({"ok": True, "message": f"已开始：{site}"})
        elif path == "/api/login":
            with _lock:
                busy = bool(_runtime["running"])
            if busy:
                self._json({"ok": False, "message": "已有任务在跑，等它结束"}, 409)
                return
            _run(["signin", "--login", "--site", site], f"login:{site}")
            self._json({"ok": True, "message": "登录窗口即将打开，在窗口里登录即可"})
        elif path == "/api/account":
            ok, msg = _save_account(site, payload.get("action"),
                                    payload.get("id"), payload.get("fields") or {})
            if not ok:
                self._json({"ok": False, "message": msg}, 400)
                return
            accts = (_config_summary().get(site) or {}).get("accounts", [])
            result = {"ok": True, "message": msg, "accounts": accts}
            if payload.get("then_run"):
                with _lock:
                    busy = bool(_runtime["running"])
                if not busy:
                    _run(["signin", "--site", site], f"run:{site}")
                    result["message"] += "，已开始签到验证"
            self._json(result)
        elif path == "/api/config":
            ok, msg = _save_site_config(site, payload.get("fields") or {})
            if not ok:
                self._json({"ok": False, "message": msg}, 400)
                return
            result = {"ok": True, "message": msg}
            if payload.get("then_run"):
                with _lock:
                    busy = bool(_runtime["running"])
                if not busy:
                    _run(["signin", "--site", site], f"run:{site}")
                    result["message"] += "，已开始签到验证"
            self._json(result)
        elif path == "/api/notify":
            ok, msg = _save_notify(payload.get("signin"), payload.get("price"))
            if not ok:
                self._json({"ok": False, "message": msg}, 400)
                return
            self._json({"ok": True, "message": msg})
        elif path == "/api/master":
            enabled = payload.get("enabled")
            if not isinstance(enabled, bool):
                self._json({"ok": False, "message": "总开关参数不对"}, 400)
                return
            cfg = _load_config()
            cfg["enabled"] = enabled
            tmp = CONFIG_PATH.with_suffix(".json.tmp")
            try:
                tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
                os.replace(tmp, CONFIG_PATH)
            except OSError as exc:                 # noqa: BLE001
                self._json({"ok": False, "message": f"写入失败：{exc}"}, 500)
                return
            # 联动计划任务：关掉就连任务一起禁用，避免空跑触发；打开则恢复
            base = "总功能已启用" if enabled else "总功能已停用（签到与检测都不再运行）"
            try:
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", str(SETUP_TASK),
                     "--enable" if enabled else "--disable"],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60, cwd=str(BASE_DIR))
                if proc.returncode == 0:
                    self._json({"ok": True, "message": base + "，计划任务已同步"
                                + ("启用" if enabled else "禁用")})
                else:
                    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    why = tail[-1] if tail else f"退出码 {proc.returncode}"
                    self._json({"ok": True,
                                "message": base + "；但计划任务没切换（" + why[:80]
                                + "）。可双击「安装定时任务.bat」或手动禁用任务"})
            except Exception as exc:              # noqa: BLE001
                self._json({"ok": True,
                            "message": base + "；但计划任务没切换（" + type(exc).__name__
                            + "），可双击「安装定时任务.bat」重试"})
        elif path == "/api/schedule":
            times = payload.get("times") or []
            every = payload.get("every")
            ok, msg = _save_schedule(times, every)
            if not ok:
                self._json({"ok": False, "message": msg}, 400)
                return
            # 同步重排任务，把成功/失败如实回报（失败时给出可操作的提示）
            try:
                proc = subprocess.run(
                    [sys.executable, "-X", "utf8", str(SETUP_TASK),
                     "--times", *[str(t) for t in times], "--every", str(every)],
                    capture_output=True, text=True, encoding="utf-8",
                    errors="replace", timeout=60, cwd=str(BASE_DIR))
                if proc.returncode == 0:
                    self._json({"ok": True, "message": msg + "，计划任务已按新时间重排"})
                else:
                    tail = (proc.stderr or proc.stdout or "").strip().splitlines()
                    why = tail[-1] if tail else f"退出码 {proc.returncode}"
                    self._json({"ok": True,
                                "message": msg + "；但计划任务没更新（" + why[:100]
                                + "）。请在你自己的账户下双击「安装定时任务.bat」重试"})
            except Exception as exc:          # noqa: BLE001
                self._json({"ok": True,
                            "message": msg + "；但计划任务没更新（" + type(exc).__name__
                            + "），可双击「安装定时任务.bat」重试"})
        elif path == "/api/watch":
            with _lock:
                busy = bool(_runtime["running"])
            if busy:
                self._json({"ok": False, "message": "已有任务在跑，等它结束"}, 409)
                return
            _run(["watch"], "watch")
            self._json({"ok": True, "message": "开始检查倍率与模型变动"})
        elif path == "/api/cancel":
            with _lock:
                proc = _runtime.get("proc")
            if proc and proc.poll() is None:
                try:
                    proc.terminate()
                except Exception:                # noqa: BLE001
                    pass
                self._json({"ok": True, "message": "已取消"})
            else:
                self._json({"ok": False, "message": "当前没有在跑的任务"}, 400)
        else:
            self._send(b"not found", "text/plain; charset=utf-8", 404)


class PanelServer(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会让两个进程同时绑同一端口，
    # 于是「新面板以为启动成功、实际在响应旧实例」。必须关掉。
    allow_reuse_address = False
    daemon_threads = True


def main() -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

    port = 8778
    for candidate in range(port, port + 12):
        try:
            httpd = PanelServer(("127.0.0.1", candidate), Handler)
            port = candidate
            break
        except OSError:
            continue
    else:
        print("8778-8789 端口都被占用，放弃", flush=True)
        return 1

    url = f"http://127.0.0.1:{port}/"
    print(f"签到面板已启动：{url}", flush=True)
    print("关闭这个窗口即停止面板（Ctrl+C 也行）", flush=True)

    def _open_browser():
        try:
            if not webbrowser.open(url):
                os.startfile(url)          # webbrowser 失败时的兜底
        except Exception as exc:           # noqa: BLE001
            print(f"浏览器没能自动打开，请手动访问：{url}（{exc}）", flush=True)

    if not os.environ.get("PANEL_NO_OPEN"):
        threading.Timer(0.8, _open_browser).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n面板已停止")
    return 0


if __name__ == "__main__":
    sys.exit(main())
