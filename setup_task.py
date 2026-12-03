#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
安装 / 卸载 Windows 计划任务。

装两个任务：
  1. DailySignIn_anyrouter_agentrouter  每天 09:05 与 21:05 各签到一次
  2. RatioWatch_anyrouter_agentrouter   每 60 分钟检查一次倍率 / 模型 / 分组变动（--every 可改）

    python setup_task.py                 # 安装
    python setup_task.py --times 09:05   # 只改签到时间点
    python setup_task.py --every 30      # 倍率检查改成每 30 分钟
    python setup_task.py --run           # 两个任务都立刻触发一次
    python setup_task.py --status        # 看状态
    python setup_task.py --delete        # 全部卸载
    python setup_task.py --disable       # 总开关关闭：禁用两个任务
    python setup_task.py --enable        # 总开关打开：恢复两个任务

两个任务都用 pythonw.exe 执行，不弹窗口；脚本跑完自己退出。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from xml.sax.saxutils import escape

BASE_DIR = Path(__file__).resolve().parent
APP = BASE_DIR / "app.py"          # 单文件入口，靠子命令区分签到/检测

SIGN_TASK = "DailySignIn_anyrouter_agentrouter"
WATCH_TASK = "RatioWatch_anyrouter_agentrouter"


def find_pythonw() -> Path:
    cands: list[Path] = []
    cands += [p for p in Path.home().glob(
        ".workbuddy/binaries/python/versions/*/pythonw.exe") if p.exists()]
    cands += [p for p in Path.home().glob(
        "AppData/Local/Programs/Python/Python3*/pythonw.exe") if p.exists()]
    if cands:
        return sorted(cands)[-1]
    beside = Path(sys.executable).with_name("pythonw.exe")
    return beside if beside.exists() else Path(sys.executable)


def current_user() -> str:
    domain = os.environ.get("USERDOMAIN") or ""
    name = os.environ.get("USERNAME") or ""
    return f"{domain}\\{name}" if domain and name else name


def interval_span(minutes: int) -> str:
    """把分钟数转成 ISO8601 间隔：30→PT30M，60→PT1H，90→PT1H30M。"""
    minutes = int(minutes)
    if minutes <= 0:
        return "PT60M"
    hours, mins = divmod(minutes, 60)
    if hours and mins:
        return f"PT{hours}H{mins}M"
    if hours:
        return f"PT{hours}H"
    return f"PT{mins}M"


def build_xml(script: Path, times: list[str], description: str,
              every_minutes: int | None = None, extra: str = "") -> str:
    today = datetime.now().strftime("%Y-%m-%d")   # 今天就开始，否则要等到明天才触发
    triggers = []
    for t in times:
        repetition = ""
        if every_minutes:
            repetition = (f"\n      <Repetition><Interval>{interval_span(every_minutes)}</Interval>"
                          f"<Duration>P1D</Duration><StopAtDurationEnd>false"
                          f"</StopAtDurationEnd></Repetition>")
        triggers.append(f"""
    <CalendarTrigger>
      <StartBoundary>{today}T{t}:00</StartBoundary>
      <Enabled>true</Enabled>{repetition}
      <ScheduleByDay>
        <DaysInterval>1</DaysInterval>
      </ScheduleByDay>
    </CalendarTrigger>""")
    pythonw = find_pythonw()
    return f"""<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>{escape(description)}</Description>
  </RegistrationInfo>
  <Triggers>{"".join(triggers)}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{escape(current_user())}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <ExecutionTimeLimit>PT20M</ExecutionTimeLimit>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{escape(str(pythonw))}</Command>
      <Arguments>-X utf8 "{escape(str(script))}" {escape(extra)}</Arguments>
      <WorkingDirectory>{escape(str(BASE_DIR))}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""


def _powershell(script: str, timeout: int = 120) -> tuple[int, str]:
    """跑一段 PowerShell，返回 (退出码, 输出)，不弹窗口。

    计划任务统一走 PowerShell 的 ScheduledTasks 模块。只用 schtasks.exe 的话，
    某些机器上它被安全策略禁用，面板点了「保存」会静默失败 —— 配置改了、
    任务还是老的，等于没改。
    """
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive",
             "-ExecutionPolicy", "Bypass", "-Command", script],
            capture_output=True, timeout=timeout, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:      # noqa: BLE001
        return 1, f"调不起 PowerShell：{type(exc).__name__}: {exc}"
    out = ((proc.stdout or b"") + (proc.stderr or b"")).decode("cp936", "replace").strip()
    return proc.returncode, out


def schtasks(*args: str) -> tuple[int, str]:
    """老路径，仅当 PowerShell 不可用时兜底。"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
    try:
        proc = subprocess.run(["schtasks", *args], capture_output=True, creationflags=flags)
    except (OSError, subprocess.SubprocessError) as exc:      # noqa: BLE001
        return 1, f"调不起 schtasks：{type(exc).__name__}: {exc}"
    return proc.returncode, ((proc.stdout or b"") + (proc.stderr or b"")).decode(
        "cp936", "replace").strip()


def task_exists(name: str) -> bool:
    code, _ = _powershell(
        f"if (Get-ScheduledTask -TaskName '{name}' -ErrorAction SilentlyContinue) "
        "{ exit 0 } else { exit 3 }", timeout=60)
    return code == 0


def register_task(task_name: str, xml: str) -> tuple[int, str]:
    """注册/覆盖任务：PowerShell 优先，schtasks 兜底。"""
    tmp = Path(tempfile.gettempdir()) / f"{task_name}.xml"
    tmp.write_text(xml, encoding="utf-16")
    try:
        script = ("$ErrorActionPreference = 'Stop'; "
                  f"$taskXml = Get-Content -Raw -Encoding Unicode '{tmp}'; "
                  f"Register-ScheduledTask -TaskName '{task_name}' -Xml $taskXml -Force "
                  "| Out-Null")
        code, out = _powershell(script)
        if code == 0:
            return 0, out
        ps_err = out or f"退出码 {code}"
        code2, out2 = schtasks("/Create", "/TN", task_name, "/XML", str(tmp), "/F")
        if code2 == 0:
            return 0, out2
        return 1, f"PowerShell: {ps_err}\nschtasks: {out2 or f'退出码 {code2}'}"
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def create(task_name: str, script: Path, times: list[str], description: str,
           every_minutes: int | None = None, extra: str = "") -> int:
    xml = build_xml(script, times, description, every_minutes, extra)
    code, out = register_task(task_name, xml)
    if code != 0:
        print(f"[失败] {task_name}")
        print(out)
        return code
    span = f"每天 {' 与 '.join(times)}"
    if every_minutes:
        span += f"（每 {every_minutes} 分钟重复）"
    print(f"[OK] {task_name}\n     执行：{script.name}　时间：{span}")
    return 0


def install(times: list[str], every_minutes: int) -> int:
    print(f"解释器：{find_pythonw()}\n")
    rc = create(SIGN_TASK, APP, times, "每天自动签到 anyrouter.top 与 agentrouter.org",
                extra="signin")
    rc |= create(WATCH_TASK, APP, ["08:00"],
                 f"每 {every_minutes} 分钟检查倍率 / 模型 / 分组变动",
                 every_minutes=every_minutes, extra="watch")
    if rc == 0:
        print("\n两个任务都已就绪。错过时间会在下次开机/登录后补跑；全程无窗口。")
        print("验证：python setup_task.py --run   （立刻各跑一次）")
    else:
        print("\n有任务没建成。常见原因：系统策略禁用计划任务，或需要管理员权限。")
    return rc


def show_status() -> int:
    for name in (SIGN_TASK, WATCH_TASK):
        print(f"--- {name}")
        if not task_exists(name):
            print("   不存在")
            continue
        script = (
            f"$t = Get-ScheduledTask -TaskName '{name}'; "
            f"$i = Get-ScheduledTaskInfo -TaskName '{name}'; "
            "Write-Output ('   状态: ' + $t.State); "
            "Write-Output ('   触发器: ' + @($t.Triggers).Count + ' 个'); "
            "foreach ($tr in $t.Triggers) { "
            "Write-Output ('     从 ' + $tr.StartBoundary + "
            "' 每 ' + $tr.Repetition.Interval) }; "
            "Write-Output ('   上次运行: ' + $i.LastRunTime); "
            "Write-Output ('   上次结果: ' + $i.LastTaskResult); "
            "Write-Output ('   下次运行: ' + $i.NextRunTime)"
        )
        code, out = _powershell(script)
        print(out if code == 0 else f"   查询失败：{out}")
    return 0


def toggle_tasks(enable: bool) -> int:
    """总开关联动：禁用/启用两个计划任务（保留任务本身，只是不触发）。"""
    label = "启用" if enable else "禁用"
    verb = "Enable-ScheduledTask" if enable else "Disable-ScheduledTask"
    rc = 0
    for name in (SIGN_TASK, WATCH_TASK):
        if not task_exists(name):
            if enable:
                print(f"[失败] {name} 不存在，无法启用（先运行一次安装）")
                rc = 1
            else:
                print(f"[OK] {name} 本来就不存在，无需禁用")
            continue
        code, out = _powershell(f"{verb} -TaskName '{name}' | Out-Null")
        if code == 0:
            print(f"[OK] 已{label} {name}")
        else:
            print(f"[失败] {label} {name}：{out or f'退出码 {code}'}")
            rc |= code
    return rc


def main() -> int:
    ap = argparse.ArgumentParser(description="安装/卸载每日签到与倍率监控任务")
    sched = {}
    try:
        cfg_path = BASE_DIR / "config.json"
        if cfg_path.exists():
            sched = (json.loads(cfg_path.read_text(encoding="utf-8")).get("schedule") or {})
    except (ValueError, OSError):
        sched = {}

    ap.add_argument("--times", nargs="+",
                    default=sched.get("signin") or ["09:05", "21:05"])
    # 兼容旧配置：旧版 watch_every 存小时（1~24），新版存分钟（自己填，推荐 60 以上）
    raw_every = sched.get("watch_every") or 60
    try:
        every_default = int(round(float(raw_every)))
        if every_default <= 24:                # 旧版小时制 → 换成分钟
            every_default *= 60
    except (TypeError, ValueError):
        every_default = 60
    ap.add_argument("--every", type=int,
                    default=every_default,
                    help="倍率检查间隔分钟数，默认 60（=1 小时），推荐 60 以上避免风控")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--status", action="store_true")
    ap.add_argument("--delete", action="store_true")
    ap.add_argument("--enable", action="store_true", help="启用两个计划任务")
    ap.add_argument("--disable", action="store_true", help="禁用两个计划任务（不删除）")
    args = ap.parse_args()

    if args.status:
        return show_status()
    if args.enable or args.disable:
        return toggle_tasks(enable=bool(args.enable))
    if args.delete:
        rc = 0
        for name in (SIGN_TASK, WATCH_TASK):
            if not task_exists(name):
                print(f"[跳过] {name} 本来就不存在")
                continue
            code, out = _powershell(
                f"Unregister-ScheduledTask -TaskName '{name}' -Confirm:$false")
            print(f"[{'OK' if code == 0 else '失败'}] 删除 {name}"
                  + ("" if code == 0 else f"：{out}"))
            rc |= code
        return rc
    if args.run:
        for name in (SIGN_TASK, WATCH_TASK):
            if not task_exists(name):
                print(f"[跳过] {name} 不存在")
                continue
            code, out = _powershell(f"Start-ScheduledTask -TaskName '{name}'")
            print(f"[{'OK' if code == 0 else '失败'}] 触发 {name}"
                  + ("" if code == 0 else f"：{out}"))
        print("几秒后看 signin.log / changes.log，或直接开面板。")
        return 0
    mins = int(args.every)
    if mins <= 0:
        print("检测间隔必须大于 0 分钟，已按 60 分钟处理")
        mins = 60
    return install(args.times, mins)


if __name__ == "__main__":
    sys.exit(main())
