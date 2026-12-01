#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
非侵入式通知：右下角静默卡片。

    python notify.py --title "签到完成" --body "anyrouter ✓ $344.08 · agentrouter ✓ $187.73"
    python notify.py --demo

特点（为什么不用系统 Toast）：
  - 不抢焦点：窗口带 WS_EX_NOACTIVATE，正在打字/开会都不会被打断；
  - 不自动消失：一直挂到你自己点掉为止，不会「人不在就错过」；
  - 不进 Alt+Tab：带 WS_EX_TOOLWINDOW，只在屏幕上占一个小角；
  - 不依赖通知中心设置：Toast 会被勿扰模式静默吞掉，这个不会。

实现在 notify.ps1（PowerShell + WinForms），本文件只负责拉起它。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
LOG_PATH = BASE_DIR / "notify.log"
SCRIPT = BASE_DIR / "notify.ps1"
NO_WINDOW = 0x08000000         # 不弹黑色控制台窗口
BREAKAWAY = 0x01000000         # 脱离父进程所在的作业对象，父进程退出也不被回收


def _log(line: str) -> None:
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
    except OSError:
        pass


def _powershell() -> str:
    for name in ("powershell.exe", "powershell", "pwsh.exe", "pwsh"):
        found = shutil.which(name)
        if found:
            return found
    default = Path(r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe")
    return str(default) if default.exists() else ""


def notify(title: str, body: str = "", seconds: int = 0, shot: str = "",
           strong: bool = False, accent: str = "#0F8A4D", items=None) -> str:
    """弹出角落卡片，返回 card / none。seconds=0 表示一直留着直到点击。"""
    ps = _powershell()
    if not ps or not SCRIPT.exists():
        _log(f"[none] {title} | {body}")
        return "none"

    # 中文走 UTF-8 JSON 文件传给脚本：cmd 的代码页是 GBK，直接把中文塞进命令行会乱码
    stamp = f"{os.getpid()}-{int(datetime.now().timestamp() * 1000) % 100000}"
    tmpdir = Path(os.environ.get("TEMP", str(BASE_DIR)))
    payload_path = tmpdir / f"quiet-notify-{stamp}.json"
    payload = {"title": title, "accent": accent,
               "topmost": bool(strong), "force": bool(strong)}
    if items:
        payload["items"] = items          # 行式：彩色标签 + 标题 + 详情
    else:
        payload["body"] = body
    if seconds > 0:
        payload["seconds"] = seconds
    if shot:
        payload["shot"] = shot
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")

    # 用 VBS 以「窗口样式 0（隐藏）」拉起 PowerShell：
    # 之前走 .cmd + start，会额外闪出一个黑控制台窗口（管理员身份时标题显示「管理员:」）。
    vbs = tmpdir / f"quiet-notify-{stamp}.vbs"
    inner = (f'-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden '
             f'-File "{SCRIPT}" -Json "{payload_path}"')
    vbs.write_text(
        'Set sh = CreateObject("WScript.Shell")' + chr(13) + chr(10)
        + 'sh.Run "' + ps + ' ' + inner.replace('"', '""') + '", 0, False'
        + chr(13) + chr(10),
        encoding="ascii")

    try:
        subprocess.Popen(["explorer.exe", str(vbs)], close_fds=True)
        _log(f"[card] {title} | {body}")
        return "card"
    except Exception as exc:            # noqa: BLE001
        _log(f"[explorer失败] {type(exc).__name__}: {exc}")

    # 兜底：直接拉起（CREATE_NO_WINDOW，同样不留控制台）
    for flags in (NO_WINDOW | BREAKAWAY, NO_WINDOW):
        try:
            subprocess.Popen([ps, "-NoProfile", "-ExecutionPolicy", "Bypass",
                              "-WindowStyle", "Hidden",
                              "-File", str(SCRIPT), "-Json", str(payload_path)],
                             cwd=str(BASE_DIR), close_fds=True, creationflags=flags)
            _log(f"[card-direct flags={flags}] {title} | {body}")
            return "card"
        except OSError as exc:
            last = exc
    _log(f"[card失败] {type(last).__name__}: {last}")
    return "none"


def main() -> int:
    ap = argparse.ArgumentParser(description="右下角静默通知卡片")
    ap.add_argument("--title", default="签到完成")
    ap.add_argument("--body", default="", help="多行用 || 分隔")
    ap.add_argument("--seconds", type=int, default=0, help="0 = 一直留着直到点击")
    ap.add_argument("--demo", action="store_true")
    ap.add_argument("--shot", default="", help="把卡片渲染成 PNG（自检用）")
    ap.add_argument("--strong", action="store_true", help="强提醒：置顶并抢焦点")
    ap.add_argument("--accent", default="#0F8A4D", help="左侧竖条与标题颜色")
    ap.add_argument("--items", default="", help="JSON 数组：[{tag,text,detail}]")
    ap.add_argument("--debug", action="store_true", help="前台运行并打印脚本输出")
    args = ap.parse_args()

    if args.demo:
        title = "签到完成 2/2"
        body = "anyrouter　　$319.08 - $344.08||agentrouter　$175.33 - $187.73"
    else:
        title, body = args.title, args.body

    if args.debug:
        exe = _powershell()
        proc = subprocess.run([exe, "-NoProfile", "-ExecutionPolicy", "Bypass",
                               "-File", str(SCRIPT), "-Title", title, "-Body", body]
                              + (["-Seconds", str(args.seconds)] if args.seconds else [])
                              + (["-Shot", args.shot] if args.shot else []),
                              capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60)
        print("退出码:", proc.returncode)
        print("stdout:", (proc.stdout or "").strip()[:800])
        print("stderr:", (proc.stderr or "").strip()[:1200])
        return 0

    items = json.loads(args.items) if args.items else None
    how = notify(title, body, args.seconds, args.shot, args.strong,
                 args.accent, items)
    print(f"通知方式：{how}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
