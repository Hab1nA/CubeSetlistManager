# -*- coding: utf-8 -*-
"""dist 冒烟：起打包版 exe，CDP 检查 /app 页装载、导航、无 JS 错。

冒烟只验前端壳，不需要任何被控软件：启动前把 exe 同目录 config.json
临时换成最小冒烟配置（launchAppsOnStart/obs.autoStart 关、端口提示全空
→ 不拉 DAW/OBS），结束还原真实配置。loopMIDI 是产品无条件保活项
（11-04 定案，与总闸解耦），最小配置下仍可能被拉起——按 PID 快照只清
冒烟期间新出现的 loopMIDI/OBS 进程，不动用户原有进程。"""
import json
import os
import pathlib
import subprocess
import sys
import time
import urllib.request

import websocket

CDP = 9233
EXE = os.path.join("dist", "Cube Setlist Manager",
                   "Cube Setlist Manager.exe")
assert os.path.exists(EXE), EXE
CFG = pathlib.Path(EXE).parent / "config.json"

SMOKE_CFG = {
    "daw": "cubase",
    "launchAppsOnStart": False,      # 不拉 DAW
    "exitCloseApps": False,
    "obs": {"autoStart": False, "projectorMonitor": ""},   # 三重门全关
    "webRemote": {"enabled": False},
    "vjPortHint": "", "kbPortHint": "", "clockPortHint": "",
    "mrPortHint": "",
    "dawSettings": {"cubase": {"dawExe": "", "projectsRoot": ""},
                    "studioone": {"dawExe": "", "projectsRoot": ""}},
    "topMost": False,
}


def _backend_pids():
    """loopMIDI/OBS 进程 PID 表（冒烟前后快照比对用）。"""
    out = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                         capture_output=True, text=True).stdout
    pids = {}
    for line in out.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower().startswith(
                ("loopmidi", "obs64", "obs32")):
            pids[parts[1]] = parts[0]
    return pids


real_cfg = CFG.read_bytes() if CFG.exists() else None
pre_pids = _backend_pids()
CFG.write_text(json.dumps(SMOKE_CFG, ensure_ascii=False, indent=1),
               encoding="utf-8")
env = dict(os.environ)
env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
    "--remote-debugging-port=%d --remote-allow-origins=*" % CDP)
proc = subprocess.Popen([EXE], env=env)
tab = None
try:
    for _ in range(50):
        time.sleep(1.0)
        try:
            tabs = json.load(urllib.request.urlopen(
                "http://127.0.0.1:%d/json" % CDP, timeout=2))
            tab = next((t for t in tabs if t.get("type") == "page"
                        and "/app" in t.get("url", "")), None)
            if tab:
                break
        except Exception:
            pass
    if not tab:
        sys.exit("SMOKE FAIL: no /app tab")
    time.sleep(2.5)
    ws = websocket.create_connection(tab["webSocketDebuggerUrl"], timeout=10)
    _n = [0]

    def send(method, params=None):
        _n[0] += 1
        ws.send(json.dumps({"id": _n[0], "method": method,
                            "params": params or {}}))
        while True:
            m = json.loads(ws.recv())
            if m.get("id") == _n[0]:
                return m.get("result", {})

    def js(expr):
        r = send("Runtime.evaluate",
                 {"expression": "(async()=>{" + expr + "})()",
                  "awaitPromise": True, "returnByValue": True})
        if r.get("exceptionDetails"):
            return {"__throw": str(r["exceptionDetails"])[:200]}
        return r.get("result", {}).get("value")

    checks = {}
    checks["state"] = js("const r=await fetch('/state');"
                         "return r.ok && (await r.json()).ready !== undefined")
    for pg in ["setlist", "pedal", "kbd", "vj", "settings", "console"]:
        checks["nav-" + pg] = js(
            "document.querySelector('.b-%s').click();"
            "return document.querySelector('.page.on').id" % pg)
    checks["nav-setlist"] = js(
        "document.querySelector('.b-setlist').click();return 1")
    time.sleep(1.0)
    checks["cols"] = js(
        "return {three:document.querySelectorAll('.cols .col').length,"
        "dt:!!document.getElementById('dt-body'),"
        "logCard:!!document.getElementById('logcard')&&"
        "!!document.getElementById('logcard').closest('#p-console')}")
    checks["errs"] = js("return window.__errs||[]")
    ws.close()
    bad = [k for k, v in checks.items()
           if k != "errs" and v in (False, None)]
    print(json.dumps(checks, ensure_ascii=False, indent=1))
    if bad or checks["errs"]:
        sys.exit("SMOKE FAIL: " + str(bad) + " " + str(checks["errs"]))
    print("SMOKE PASS")
finally:
    proc.terminate()
    try:
        proc.wait(timeout=10)
    except Exception:
        proc.kill()
    # 还原真实配置（原本无 config 则恢复缺席）
    if real_cfg is not None:
        CFG.write_bytes(real_cfg)
    elif CFG.exists():
        CFG.unlink()
    # 只清冒烟期间新出现的 loopMIDI/OBS（产品保活拉起的孤儿）；
    # DAW 由最小配置保证不拉，新出现的 DAW 必是用户自己的，不动
    for pid in _backend_pids().keys() - pre_pids.keys():
        subprocess.run(["taskkill", "/F", "/PID", pid],
                       capture_output=True)
