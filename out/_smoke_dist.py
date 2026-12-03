# -*- coding: utf-8 -*-
"""dist 冒烟：起打包版 exe，CDP 检查 /app 页装载、导航、无 JS 错。

冒烟只验前端壳，不需要任何被控软件：启动前把 exe 同目录 config.json
临时换成最小冒烟配置（launchAppsOnStart/obs.autoStart 关、端口提示全空
→ 不拉 DAW/OBS），结束还原真实配置。loopMIDI 是产品无条件保活项
（11-04 定案，与总闸解耦），最小配置下仍可能被拉起——按 PID 快照只清
冒烟期间新出现的 loopMIDI 进程，不动用户原有进程；OBS 由最小配置保证
不拉，冒烟期间出现的必是用户自己的，不碰。"""
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import urllib.request

import websocket

CDP = 9233
EXE = os.environ.get("SMOKE_EXE") or os.path.join(
    "dist", "Cube Setlist Manager", "Cube Setlist Manager.exe")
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
    """冒烟可能连带拉起的进程 PID 表；快照失败返回 None——调用方不得
    据此清理（空表当差集会误杀用户原有进程）。"""
    try:
        r = subprocess.run(["tasklist", "/FO", "CSV", "/NH"],
                           capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    pids = {}
    for line in r.stdout.splitlines():
        parts = [p.strip('"') for p in line.split('","')]
        if len(parts) >= 2 and parts[0].lower().startswith("loopmidi"):
            pids[parts[1]] = parts[0]
    return pids


real_cfg = CFG.read_bytes() if CFG.exists() else None
pre_pids = _backend_pids()
proc = None
try:
    CFG.write_text(json.dumps(SMOKE_CFG, ensure_ascii=False, indent=1),
                   encoding="utf-8")
    env = dict(os.environ)
    env["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] = (
        "--remote-debugging-port=%d --remote-allow-origins=*" % CDP)
    proc = subprocess.Popen([EXE], env=env)
    tab = None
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
    expect = int(os.environ.get("SMOKE_INSTS", "2"))
    # 前次冒烟中途崩溃可能残留已导入的 smoke 插件：先清一次再计数
    #（best-effort，无残留时该删除请求返回业务错误属正常）
    js("await fetch('/plugins/delete',{method:'POST',"
       "headers:{'Content-Type':'application/json'},"
       "body:JSON.stringify({id:'smoke'})}).catch(()=>{})")
    checks["inst-defs"] = js(
        "const r=await fetch('/instruments');const d=await r.json();"
        "return (d.defs||[]).length===%d && (d.errors||[]).length===0"
        % expect)
    checks["inst-ui"] = js(
        "document.querySelector('.b-kbd').click();"
        "return document.querySelectorAll('#inst-ports .card').length===%d"
        " && document.querySelectorAll('#inst-shift-cols .shift-col').length"
        "===%d && document.querySelectorAll('#inst-counts span').length===%d"
        % (expect, expect, expect))
    checks["inst-cards"] = js(
        "document.querySelector('.b-kbd').click();"
        "if(document.getElementById('inst-plugin-card')===null)return false;"
        "const n=document.querySelectorAll('#inst-cards .inst-card').length;"
        "const d=document.querySelectorAll('#inst-cards .inst-del').length;"
        "const tops=[...document.querySelectorAll('#inst-cards .inst-card')]"
        ".map(c=>Math.round(c.getBoundingClientRect().top));"
        "const same=tops.every(t=>t===tops[0]);"
        "return n===%d && d===%d && same"
        " && !!document.getElementById('inst-import')"
        % (expect, expect))
    # 打包版导入/删除热重载：临时 .py → 导入后 defs+1 → 删除后回原数
    smoke_src = pathlib.Path(tempfile.gettempdir()) / (
        "smoke_plugin_%d.py" % os.getpid())
    smoke_src.write_text(
        "# -*- coding: utf-8 -*-\n"
        "import kbd_auto\n"
        "MANIFEST = {'id': 'smoke', 'name': 'Smoke', 'api': 1,\n"
        "            'configKey': 'smoke', 'slotKey': 'smoke',\n"
        "            'defaults': dict(inHint='S', outHint='S'),\n"
        "            'slots': {'from': 120, 'to': 121}}\n"
        "class Instrument(kbd_auto.InstrumentBase):\n"
        "    MANIFEST = MANIFEST\n"
        "    def switch_msgs(self, slot, cfg): return []\n"
        "    def shift_msgs(self, total, cfg): return []\n",
        encoding="utf-8")
    checks["plugin-import"] = js(
        "const r=await fetch('/plugins/import',{method:'POST',"
        "headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({path:%s})});"
        "if(!r.ok)return false;"
        "const d=await (await fetch('/instruments')).json();"
        "return (d.defs||[]).length===%d"
        % (json.dumps(str(smoke_src)), expect + 1))
    checks["plugin-delete"] = js(
        "const r=await fetch('/plugins/delete',{method:'POST',"
        "headers:{'Content-Type':'application/json'},"
        "body:JSON.stringify({id:'smoke'})});"
        "const d=await (await fetch('/instruments')).json();"
        "return r.ok && (d.defs||[]).length===%d" % expect)
    try:
        smoke_src.unlink()
    except OSError:
        pass
    checks["errs"] = js("return window.__errs||[]")
    ws.close()
    bad = [k for k, v in checks.items()
           if k != "errs" and v in (False, None)]
    print(json.dumps(checks, ensure_ascii=False, indent=1))
    if bad or checks["errs"]:
        sys.exit("SMOKE FAIL: " + str(bad) + " " + str(checks["errs"]))
    print("SMOKE PASS")
finally:
    restore_failed = False
    if proc is not None:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()
                proc.wait(timeout=10)
        except Exception:
            pass
    # 还原真实配置（原本无 config 则恢复缺席）。还原失败必须出声：
    # 此时 dist 里留着冒烟配置，下一次真跑 exe 会发现行为全不对。
    try:
        if real_cfg is not None:
            CFG.write_bytes(real_cfg)
        elif CFG.exists():
            CFG.unlink()
    except OSError as e:
        restore_failed = True
        print("WARN: 冒烟配置还原失败（%s）：%s" % (CFG, e))
        try:
            CFG.with_suffix(".smoke.bak").write_bytes(real_cfg or b"")
        except OSError:
            pass
    # 只清冒烟期间新出现的 loopMIDI（产品保活拉起的孤儿）；快照失败
    # 或本次快照失败都不清（差集不可信=会误杀用户进程）
    if pre_pids is not None:
        post = _backend_pids()
        if post is not None:
            for pid in post.keys() - pre_pids.keys():
                if pid.isdigit():
                    subprocess.run(["taskkill", "/F", "/PID", pid],
                                   capture_output=True)