# -*- coding: utf-8 -*-
"""移动端遥控与翻谱推送：内嵌 HTTP 服务（服务网络二选一：自动开热点绑
热点网卡 IP，或 lan 模式绑本机现有局域网网卡 IP 不碰热点）+ 翻谱 MIDI 组合
判定 + 逐设备 HTTP POST 到平板 MacroDroid（Gesture 动作点击翻页）。
翻谱链路全程不经过浏览器——网页被冻结/杀掉翻谱照常（设计第八节架构前提）。
推送安全收口（设计第七节）：目标仅限已配对设备的 私网IPv4:固定端口 固定路径，
不收网页传来的任意 URL；协议/路径常量化、禁跟重定向（防 302 借道）。
配置在 config.json「webRemote」段（DEFAULT_WEB_REMOTE）。
所有控制动作经 app.calls 队列回 Tk 主线程执行，HTTP 线程不碰 Tk。"""
import json
import os
import pathlib
import queue
import sys
import threading
import time
import http.client
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import cpr_meta
import hotspot
import instruments
import kbd_auto
import mr_deploy
import obs_ctrl
import points
import ui_text
import web_auth

CMD_PREV = 48                # C2 → 上一页命令族（屏幕左半区）
CMD_NEXT = 49                # C#2 → 下一页命令族（屏幕右半区）
DEV_NOTES = tuple(range(72, 82))   # C4–A4 → 设备槽位 1–10
_WATCHED = frozenset((CMD_PREV, CMD_NEXT) + DEV_NOTES)

if getattr(sys, "frozen", False):
    _HERE = pathlib.Path(getattr(sys, "_MEIPASS", "")) or \
        pathlib.Path(sys.executable).resolve().parent   # 打包态：_internal
else:
    _HERE = pathlib.Path(__file__).resolve().parent
COMBO_WINDOW = 0.1           # 归并窗口：从窗口首音符起算（M0 实测校准点）
PUSH_TIMEOUT = 1.5           # 推送短超时：连接池省掉了握手，但平板 Wi-Fi
                             # 省电唤醒仍可达秒级；失败只记日志不拖累别的设备
TURN_PATH = "/turn"          # 翻谱设备固定接收路径（与配置说明一致）
APP_PORT = 8767              # APP 版页面端口（浏览器版=serverPort 8765）

DEFAULT_WEB_REMOTE = {
    "enabled": False,
    "mode": "hotspot",         # 服务网络：hotspot=自动开热点 / lan=现有局域网
    "ip": "",                  # lan 模式服务地址；空=自动（唯一候选直选）
    "serverPort": 8765,
    "appPort": 8767,           # APP 版页面端口（WebView 专用，浏览器不提供）
    "taskerPort": 8766,        # 翻谱接收端口：所有设备统一，APP 内可改需两端同步
    "midiIn": "",              # 翻谱信号 loopMIDI 端口名（设置页下拉选择）
    "turnSilenceMs": 50,       # 提前判发静默尾窗（毫秒）：组合凑齐后此窗内
                               #   无新音符即推（不等满 100ms 窗）；0=禁用
                               #   提前判=完全旧行为。校准探针
                               #   tools/probe_turn_gap.py
    "devices": [],             # {slot,name,ip,enabled,screen:{w,h}（仅诊断）}
    "authToken": "",           # 可选配对令牌：非空时非回环请求必须携带
    "hosts": [],               # 额外可信 Host（默认只认 IP 字面量/localhost）
}


def _err(e):
    return str(e).strip() or type(e).__name__


def _cross_origin(origin, host):
    """CSRF 判定：Origin 与 Host 不一致=跨站。None/空=非浏览器客户端
    （curl/探针/APP 原生转发）放行；「null」等无法解析的也按跨站拒。"""
    if not origin:
        return False
    try:
        org = (urllib.parse.urlsplit(origin).netloc or "").lower()
    except ValueError:
        return True
    return org != (host or "").lower()


def _port(v, default):
    try:
        n = int(v)
        return n if n > 0 else default
    except (TypeError, ValueError):
        return default


# ---- 翻谱组合判定（纯函数，离线可测） ----

def combo_evaluate(notes):
    """窗口内音符集合 → (命令音符, 设备音符列表)；非法组合抛 ValueError
    （判定矩阵见设计第五节：恰一命令 + ≥1 设备 = 合法）。"""
    s = set(notes)
    cmd = s & {CMD_PREV, CMD_NEXT}
    devs = sorted(s & set(DEV_NOTES))
    if len(cmd) > 1:
        raise ValueError("上一页与下一页命令音符 C2/C#2 同时出现")
    if not cmd:
        raise ValueError("只有设备音符、没有命令音符 C2/C#2")
    if not devs:
        raise ValueError("命令音符没有配对设备音符 C4–A4")
    return cmd.pop(), devs


def combo_ready(notes):
    """窗口内已凑齐合法组合（恰一命令音符+≥1设备音符）→可提前判发。
    是 combo_evaluate 合法判定的充要特征：凑齐后到达的音符只可能追加
    设备或翻非法，不可能让它更合法——fire 时 evaluate 必不再抛。"""
    s = notes if isinstance(notes, (set, frozenset)) else set(notes)
    return len(s & {CMD_PREV, CMD_NEXT}) == 1 and bool(s & set(DEV_NOTES))


def parse_silence_ms(v, default=50):
    """turnSilenceMs 容错解析（手改配置/JSON 畸形值不炸启动）：非数/
    bool/None/非有限回落默认；钳 0-1000（≥100 被 COMBO_WINDOW 0.1s 封顶
    自然失效，等价禁用提前判）。"""
    if isinstance(v, bool) or v is None:
        return default
    try:
        n = float(v)
    except (TypeError, ValueError):
        return default
    if n != n or n in (float("inf"), float("-inf")):
        return default
    return int(min(1000.0, max(0.0, n)))


def valid_push_ip(ip):
    """推送目标只认点分 IPv4 的私网段（热点网段=RFC1918）与环回（本机自测
    假翻谱设备用）；Tailscale 的 100.64/10 CGNAT 段视同私网（能进 tailnet
    的都过网关认证；个别运营商网关也可能把该段下发给局域网设备，风险面
    与误接 RFC1918 共享 Wi-Fi 同类，且有开关+限流兜底）；公网与
    链路本地（169.254，含云元数据地址）一律拒发。"""
    parts = str(ip or "").split(".")
    if len(parts) != 4:
        return False
    if not all(p.isdigit() for p in parts):   # 拒前导零/符号：int("010")
        return False                          # 放行但 getaddrinfo 按八进制
    try:                                      # 解析 8.0.0.1，判定≠实际目标
        o = [int(p) for p in parts]
    except ValueError:
        return False
    if any(p < 0 or p > 255 for p in o):
        return False
    a, b = o[0], o[1]
    return (a == 10 or (a == 192 and b == 168)
            or (a == 172 and 16 <= b <= 31) or a == 127
            or (a == 100 and 64 <= b <= 127))


# 入站来源门与 valid_push_ip 同规则：/pedal/event 注入的是「按键」而非
# 页面命令，PC 误接场馆/酒店共用 WiFi 时不得被 LAN 任意主机注入走带动作。
# 既有端点（/cmd 等）未做来源门属存量行为，本端点不扩散它。
_is_private_ip = valid_push_ip


# ---- 翻谱推送：语义指令 + 持久连接 ----

# 推送连接池：PC→APP 持久 HTTP 连接，每次翻页省一次 TCP 握手（热点上这是
# 往返耗时的大头）。http.client 原生不走系统代理（私网直连，urllib 会被
# Clash 等代理劫持），目标又受 valid_push_ip 限定。任何异常弃旧连接、新
# 连接重试一次——NanoHTTPD 空闲断开或 keep-alive 退化时自动落到每请求
# 新连接，正确性不受影响；新连接即失败说明设备不可达，不重试（翻页要快）。
_push_pool = {}                  # (ip, port) → [threading.Lock(), 连接或 None]


def _push_post(ip, port, body):
    """POST /turn 并读完应答（不读完无法复用连接）。返回错误文本或 None。"""
    key = (ip, port)
    entry = _push_pool.setdefault(key, [threading.Lock(), None])

    def once(conn):
        conn.request("POST", TURN_PATH, body=body,
                     headers={"Content-Type": "application/json"})
        conn.getresponse().read()

    with entry[0]:
        conn = entry[1]
        reused = conn is not None
        if conn is None:
            conn = http.client.HTTPConnection(ip, port, timeout=PUSH_TIMEOUT)
        try:
            once(conn)
            entry[1] = conn
            return None
        except Exception as e:
            try:
                conn.close()
            except OSError:
                pass
            entry[1] = None
            if not reused:
                return _err(e)
        try:
            conn = http.client.HTTPConnection(ip, port, timeout=PUSH_TIMEOUT)
            once(conn)
            entry[1] = conn
            return None
        except Exception as e:
            try:
                conn.close()
            except OSError:
                pass
            entry[1] = None
            return _err(e)


# /turn 推送携带的配对令牌（webRemote.authToken 的镜像，由 WebRemote
# .auth_token setter 维护——赋值即热）：设备端监听口（iOS TurnHTTPServer）
# 据此拒绝 LAN 任意主机的伪造翻页；未配置=空串=不携带（设备端也不校验，
# 与旧安卓端兼容）。
_turn_token = ""


def _turn_body(dir_, test, token=None):
    """构造 /turn 请求体。纯函数便于离线测试；token=None 读当前镜像。"""
    payload = {"dir": dir_}
    if test:
        payload["test"] = 1
    tok = _turn_token if token is None else token
    if tok:
        payload["t"] = tok
    return json.dumps(payload)


def push_turn(dev, dir_, tasker_port, test=False):
    """同步向单台设备推一页（语义协议：dir=next/prev；翻页方法与坐标
    组装在 APP 端按其本机设置执行，PC 不再关心方法与分辨率）。
    返回 (ok, 日志行)。到达即算成功——应答状态码不归链路管。
    test=True：APP 端先切后台再执行手势（测试按钮在前台是 APP 自身）。"""
    name = dev.get("name") or "设备%d" % dev.get("slot")
    ip = dev.get("ip")
    if not valid_push_ip(ip):
        return False, "翻谱推送失败：%s，目标 IP 非法，仅限热点私网地址" % name
    body = _turn_body(dir_, test)
    t0 = time.monotonic()
    err = _push_post(ip, tasker_port, body)
    if err:
        return False, "翻谱推送失败 %s %s → %s：%s" % (name, dir_, ip, err)
    return True, "翻谱已推送：%s %s %dms" % (
        name, dir_, int((time.monotonic() - t0) * 1000))


def _bind_web(app, registry, tport, ip, port, page, report=None, auth=None):
    """热点刚（重）开时适配器 IPv4 可能尚未就位（PowerShell 拿到 IP 早于
    系统完成地址配置/DAD），立刻 bind 报 WinError 10049：限期重试兜底。
    地址配置通常 1–3 秒完成——只报一次等待，不逐次刷屏。"""
    deadline = time.monotonic() + 10.0
    reported = False
    while True:
        try:
            return WebServer((ip, port), app, registry, tport, page=page,
                             auth=auth)
        except OSError as e:
            if time.monotonic() >= deadline:
                raise
            if report and not reported:
                report("网卡地址配置中，等待绑定 %s:%d…" % (ip, port))
                reported = True
            time.sleep(1.0)


def push_async(dev, dir_, tasker_port, report, test=False):
    """单设备推送放独立线程：一台离线不吃 0.5s 超时拖累其余设备。
    test=True 来自「测试上一页/下一页」按钮——APP 收到后先切后台再执行。"""
    threading.Thread(target=lambda: report(
        push_turn(dev, dir_, tasker_port, test=test)[1]),
        daemon=True).start()


# ---- 翻谱 MIDI：回调入队 → worker 归并窗口判组合 → 并行推送 ----

class ScoreTurnHub:
    """沿用 note_handler 的稳定性模式：winmm 回调线程只入队，daemon worker
    按窗口收集音符判组合（设计第五节），推送每设备独立线程。凑齐即判：
    合法组合（恰一命令+≥1设备）到手且静默 silence 秒无新音符即提前推，
    不等满 COMBO_WINDOW（固定 100ms 窗保留为封顶兜底——慢链路多设备仍
    被兜住：晚于静默窗到达的后续设备音符在命令落地后 COMBO_WINDOW 内
    继承该命令补推，只有迟到命令音符另起一窗报非法；探针
    tools/probe_turn_gap.py 校准本链路的静默值）。silence=0
    禁用提前判=完全旧的固定窗行为。"""

    def __init__(self, registry, tasker_port, report, clock=None, silence=0.05):
        self.registry = registry
        self._tasker_port = tasker_port        # 函数：取当前翻谱接收端口
        self._report = report
        self._clock = clock or time.monotonic
        self._silence = max(0.0, float(silence or 0.0))
        self.q = queue.Queue()
        self._alive = True
        self._last_cmd = None                  # (命令, 命令窗截止时刻)：迟到设备继承
        threading.Thread(target=self._loop, daemon=True).start()

    def submit(self, note):
        """winmm 回调线程调用：只入队，禁止任何重活。"""
        if note in _WATCHED:
            self.q.put((self._clock(), note))

    def close(self):
        self._alive = False
        self.q.put((0.0, None))                # 哨兵唤醒阻塞中的 worker

    def _loop(self):
        while self._alive:
            try:
                first = self.q.get()
                if first[1] is None:
                    break
                batch = {first[1]}
                arrived = first[0]             # 本批最早音符入队时刻（到达时刻）
                # 窗口/静默均按出队时刻计（入队时刻只反映回调线程，worker
                # 被调度延迟时用它会把同批已入队音符误判过期拆到下一窗）
                last_at = self._clock()
                deadline = last_at + COMBO_WINDOW
                while True:                    # 固定窗口收满即判；窗口外=新组合
                    wait = deadline - self._clock()
                    if self._silence > 0 and combo_ready(batch):
                        # 静默仅对已合法的组合计窗：非法凑不齐的照旧等满
                        # 100ms 再报（乱序链路上单音符/双命令不提前判）
                        wait = min(wait, last_at + self._silence
                                   - self._clock())
                    if wait <= 0:
                        break
                    try:
                        _t, n = self.q.get(timeout=wait)
                    except queue.Empty:
                        break   # 无条件出窗：冻结时钟（离线测试）也凭真实
                                # 等待时长推进，不吊死
                    if n is None:
                        self._alive = False
                        break
                    batch.add(n)
                    arrived = min(arrived, _t)
                    last_at = self._clock()
                if not self._alive:
                    break
                self._fire(batch, arrived)
            except Exception as e:
                # worker 绝不允许静默死亡（死=翻谱推送全场失效且零日志）
                try:
                    self._report("翻谱处理异常，已恢复：%s: %s"
                                 % (type(e).__name__, e))
                except Exception:
                    pass

    def _fire(self, batch, arrived):
        s = set(batch)
        if not (s & {CMD_PREV, CMD_NEXT}) and self._last_cmd:
            # 迟到设备音符：提前判发已把同手势的先到设备推出去了，落在
            # 上一窗（首音符入队起 COMBO_WINDOW）内的后续设备继承该命令
            # 补推——与旧 100ms 固定窗的归并语义一致；迟到命令音符仍走
            # 原判定（非法另起一窗）。
            cmd, win_end = self._last_cmd
            devs = sorted(s & set(DEV_NOTES))
            if devs and arrived <= win_end:
                self._push(cmd, devs)
                return
        try:
            cmd, devs = combo_evaluate(s)
        except ValueError as e:
            self._report("翻谱组合非法，已忽略：%s" % e)
            return
        self._last_cmd = (cmd, arrived + COMBO_WINDOW)
        self._push(cmd, devs)

    def _push(self, cmd, devs):
        dir_ = "prev" if cmd == CMD_PREV else "next"
        for dev in self.registry.targets(devs):
            push_async(dev, dir_, self._tasker_port(), self._report)


# ---- 翻谱设备表（槽位 1–10） ----

def _clean_dev(d):
    dev = dict(d)
    dev["slot"] = int(d["slot"])
    if not 1 <= dev["slot"] <= 10:
        raise ValueError("slot")
    dev.setdefault("name", "设备%d" % dev["slot"])
    dev.setdefault("enabled", True)
    if dev.get("ip"):
        dev["ip"] = str(dev["ip"])
    return dev


class DeviceRegistry:
    """设备表：网页 HTTP 线程认领/修改，主线程持久化读取，锁串行化。
    IP 一律取自 HTTP 连接的 client_address（不收网页报文里的 IP）。
    变更经 on_change 回调（App 注入，回 Tk 主线程写 config）。"""

    def __init__(self, devices, report):
        self._lock = threading.Lock()
        self._devices = []
        for d in list(devices)[:10]:
            try:
                self._devices.append(_clean_dev(d))
            except (KeyError, TypeError, ValueError):
                continue
        self._report = report
        self.on_change = None

    def _changed(self):
        if self.on_change is not None:
            try:
                self.on_change()
            except Exception as e:
                self._report("配置变更回调异常：%s" % e)

    def snapshot(self):
        with self._lock:
            return [dict(d) for d in self._devices]

    def by_ip(self, ip):
        with self._lock:
            return next((dict(d) for d in self._devices
                         if d.get("ip") == ip), None)

    def unregister(self, ip):
        """本机（按 IP 识别）取消登记：从设备表删除。返回 (device, err)。"""
        with self._lock:
            dev = next((d for d in self._devices if d.get("ip") == ip), None)
            if dev is None:
                return None, "本机尚未认领设备"
            self._devices.remove(dev)
            self._changed()
            self._report("设备取消登记：槽位 %d「%s」"
                         % (dev["slot"], dev["name"]))
            return dev, None

    def targets(self, notes):
        """设备音符 → 已配对且启用的设备列表；未配对/停用跳过并报告（不算
        非法，其余设备照发——设计第五节）。"""
        out, skips = [], []
        with self._lock:
            for n in notes:
                slot = n - DEV_NOTES[0] + 1
                d = next((x for x in self._devices
                          if x.get("slot") == slot), None)
                if d is None:
                    skips.append("槽位 %d 未配对，音符 %d，跳过" % (slot, n))
                elif not d.get("enabled", True):
                    skips.append("设备「%s」已停用，跳过" % d.get("name"))
                elif not d.get("ip"):
                    skips.append("设备「%s」没有 IP，跳过" % d.get("name"))
                else:
                    out.append(dict(d))
        for s in skips:
            self._report(s)
        return out

    def claim(self, ip, slot=None, name=None, screen=None):
        """认领：指定槽位（可接管）或自动取最小空槽；同 IP 重复认领=刷新
        信息（DHCP 换 IP 后重新认领即自愈）。返回 (device, err)。"""
        moved = None
        with self._lock:
            dev = next((d for d in self._devices if d.get("ip") == ip), None)
            if slot is not None and (dev is None or dev["slot"] != slot):
                if not 1 <= slot <= 10:
                    return None, "槽位号须在 1–10"
                other = next((d for d in self._devices
                              if d["slot"] == slot), None)
                if other is not None:
                    self._devices.remove(other)
                    moved = other.get("name")
            if dev is None and slot is None:
                used = {d["slot"] for d in self._devices}
                slot = next((n for n in range(1, 11) if n not in used), None)
                if slot is None:
                    return None, "槽位 1–10 已满"
            if dev is None:
                dev = {"slot": slot}
                self._devices.append(dev)
            elif slot is not None:
                dev["slot"] = slot
            if name:
                dev["name"] = str(name)[:20]
            dev.setdefault("name", "设备%d" % dev["slot"])
            dev.setdefault("enabled", True)
            if screen:
                dev["screen"] = screen
            dev["ip"] = ip
            out = dict(dev)
        if moved:
            self._report("槽位 %d 被「%s」接管，原「%s」"
                         % (out["slot"], out["name"], moved))
        self._changed()
        self._report("设备认领：槽位 %d「%s」，IP %s"
                     % (out["slot"], out["name"], ip))
        return out, None

    def update(self, ip, name=None, enabled=None):
        """本机（按 IP 识别）改名字/启停。返回 (device, err)。
        翻页方法归 APP 端本机设置（语义协议，PC 不再管）。"""
        with self._lock:
            dev = next((d for d in self._devices if d.get("ip") == ip), None)
            if dev is None:
                return None, "本机尚未认领设备"
            if name:
                dev["name"] = str(name)[:20]
            if enabled is not None:
                dev["enabled"] = bool(enabled)
            out = dict(dev)
        self._changed()
        return out, None


def _ver():
    """版本号：打包态读 exe 同目录 version.txt（build.bat 落盘）；开发态 git describe。"""
    if getattr(sys, "frozen", False):
        try:
            return pathlib.Path(sys.executable).with_name("version.txt") \
                .read_text(encoding="ascii").strip()
        except (OSError, ValueError):   # UnicodeDecodeError 系 ValueError
            return ""
    import subprocess
    try:
        out = subprocess.run(["git", "describe", "--tags"],
                             capture_output=True, text=True, timeout=3,
                             cwd=os.path.dirname(os.path.abspath(__file__)))
        return out.stdout.strip() if out.returncode == 0 else ""
    except Exception:
        return ""


_VER = None           # 首次 build_snapshot 时算一次


# ---- /state 快照（App._tick_banner 每 400ms 在 Tk 主线程重建） ----

def _fmt_dur(d):
    return cpr_meta.fmt_mmss(d) if d else ""


# loopMIDI 在场探测（状态灯真实化）：进程快照有成本，专职线程 5 秒一扫，
# build_snapshot 只读布尔（Tk 主线程零开销；GIL 原子读 bool）。
_loop_state = {"on": False, "started": False}


def _loopmidi_online():
    if not _loop_state["started"]:
        _loop_state["started"] = True

        def probe():
            while True:
                try:
                    _loop_state["on"] = bool(
                        obs_ctrl.find_processes_by_prefix("loopmidi"))
                except Exception:
                    pass
                time.sleep(5.0)
        threading.Thread(target=probe, daemon=True,
                         name="loopmidi-probe").start()
    return _loop_state["on"]


def _apk_file():
    """翻谱 APP 的 APK（程序目录下 CubeRemote.apk，构建后由 build.bat 拷入）。
    返回字节或 None。"""
    base = (os.path.dirname(sys.executable) if getattr(sys, "frozen", False)
            else os.getcwd())
    try:
        with open(os.path.join(base, "CubeRemote.apk"), "rb") as f:
            return f.read()
    except OSError:
        return None


# ---- 网页图标（浏览器标签 + 添加到主屏幕；出口小人绿底，与 exe/APP 同源） ----
_FAVICON_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAYAAACqaXHeAAAIa0lEQVR42u1be1AV1xn/nXP2PrgFihhBKwnERgFNI5CKkrEhDL5KrcZErIltfLSdNk3SmknaGTNNUjPWOCmTZsZpxliDtYn1FUmCtqUKTswD6ZCg1mQatZZmEAMqgle5zz3n9I99wPKQ54XLxTNzhr3L7s5+3/f7ft/j7CHoxfj68w9IjMBxbn0J6ekaEomC90URJJIF740i6GgRvjvZ6GgRvjsZ6WgSvitZKUb5oKPN+h1RMOoRQAZifUIIpJTYueoFZCZNgSo4KAm9Tgkh8AS8mPHS6gE/SxmMF3IoNtgVGxSpgBIyJJYTQgweBwx0SCktf/tzPxfc/M2FgOjhWRIyfBQwGJBmlCHIVXiDfjBKQXX3CvVQhlNwKSUIIfAG/Hjlvd2oOF2NIFeRmZSKp/Ifxq1jEiGkDKlbDa8CdCWs3f97VJyuNs/Xt1zCifoz2P+jTYh3xZqKClkeMByDCwFKCGrqPkfF6WoojIESAkII7IoN55sv4u2T74EQAiFFJCJA8+/api9NfzeIjwsBRinOXqzrTdU+UklQE+o23c8JISYCGKXgQiBl7ASLskakAoRu2Y5TszRHZtIUzEyZBpVzCCkhpURADWJcdBwemJ4HKWVIkysl1MJ3y+D6eUYZtn//WWw6/GccPVsDb9CP1MRkrJu3Eomx8SM3Ckj9xRvdV3DF47b4fvskR0oJRhkeyS7A3LRsxEVFI3387ZZnjLg8wCCxHf/8K14+sgvegK/HzE5DA0WsMxovLnoUc9KyIaQAIyz05XAohP+88Qv8tmw7Wv1ek+AYpWCU3vDeZo8bT5a8gn831IJRBi7EyFKAMTaUFUNICYUxM7fnQvQoEKMU3oAfP9vzOzS1XgWjtFfoCQsXEFLAxhS8+6/3UVX7KWxMQZCrKMzKx/z0WfAEfKCEoqjiTfxPj/8dheNCQGEMdc2N+MVbL2PHD54DQCD1miGsFcAog9vXipfK3wAlBFxwJMbG47kFP0SU3aEnPhfQ4G7Skp9unqNyDoUxVNV+imcPbsXGRY9q1aIkFkWFnQtQQrD56D40uq+AUQYhJZ7MewhRdgd8wQCklCgq3wlfMABCqKXaM6wb43QhKS4BKuewMQV7a8qx5cO3wSgzOYRRihinK3wQYMD47MU6/KW6DDamQBUcd028A0um3wcuOByKDf+9XI8jZz7uMr+nhIJLjm9PvQdP5BZi0Wu/RLPHDUYZisrfRFXtKTgUO2yM6a7Fw0cBRnOi2eOGXw2a59fNWwlGKYJcBaMExVUH9WNmaYBoMV+AUYYVM+ZjwldvwR+WPY2Vb7wAITVO+PDcyfCNAkxPVe++LQ2P5xYifXwKnpm/CjOSp4ILDcr1LZdQeur9Lq1vMH1+6jcxbcIkBLmK7JRp2LT4MXAhoA6StUNOgoRQrM1bjrV5yzu1yHZWl8Eb8Hdjfe26n8xe0uYOQmDxXfdCFRx//6zS7B0YfMEFHxRUKIOd/nIpzWqO6q0uISWO/ue43kXubH0uBOamZWP6xMkQ+v0GtzyYkYcHM/K65J0p65eGXypsvDyjbSzv9l5Ho7tJ+62zPTF7ftrvtvxfAHr6q4VS0WX89wR84V8OGw5w3e+FJ+jvtJ7QHhF7a8pxzecB7RAejQZpV3PENESuB7wIctV0k3hXLBZMzYGUWvxglKLB3YS9NeUhb4ENLQJ0SwbUoKW0pYTgidxCxLliLKgorjqA635vJxSErQKIbr2ecnS3r9WS7QUFR2piMh66e54pqNE7GGoU0IGQnVHhBdSgXvEJs/LTpnbc4r1m6QM6FTtUzrFyZgGiHVFmJkkIQfGxA2gdQhTQ/q7kcCHgsjuROzkLKWO/BkYpbEyxkJaNWdcKjcNoRxQA4JboOCzvgIIGdxP2Hq8YMhQo/Sl4hJT46ewlWJOzCKpQUd9yEXXNjaY7UELN6xyKDSfPn7U8w2V3QmEMUkqsyVmIPTWHdd8nJgqWZebDZXeGdFGkXwoQUuLFxY+hYGoO1pW+ivLT1Qi0y/97Q4pOm8MsaRNi4vG9rLnYVvkuoCPny6uXse/4Eaya9R1wwUPaFuuzCxRm5WNpRh7u3/or/O2zSnCh1e7G1MrWG00Kp2I3XcJAQWcuKB0SLuizAh6/txAbyrajtumCaUWVc3Ny0f00yDIjabKli5QQE9+JCy5cvYy3ThzRuSCMWmIT48YhIWYM7p+eCxvVoOlTA23WQ+csrb0P3zlhElbMWGAWPUaR0xUXvF5ZimWZc+C02UPGBX1WwInzZzAvfSbmp88yU9q2Jay+RxNyAy64cPUy9h2vwCMzC7RuczgoYOm2dZ3O7Vq9AVm3pkJI0YtlLG2pi1jCo6bI1bMWYvcnh+AJ+DTlEILXj5WiMDM/ZCigA/2yAwAUvU9HCbX07bqerJMQRshMjNW4QOhVIiUE9S2XsD+EXBA2n8kZKFiT813EOF1adKFaZNmut9JC8dlM2CjAQEFCzBj8puDHAAC/GoTKOb640oCtH70TkuxQGYwXH8xmitEKy0iagmO1pyClhC/oR7TDZUaO9p3oYVWA0bEZjJcxoM0oxa6PD6HZcw3Rjih4gn4kxY3DwjtnWz7H+4rdObwKMKz1rTsykJqYPKB1/PbNzo3/+BOKjx0w/+e02VG84td6I5WYC61bP3pn+BRgWH5OWjY2Fz4FG1MGTIBcCDx/8DXs/uSwubCSlpiMPz78DMbHjrVcX1SxE1s+KBm+alACuGfSN1C05OdQhZYC9/s7JqmlwxsP7cCedsInx4/H5sKnMS46zpIdbqssxZYPSrpsrw/5x9KRMGhvtpZF6ji3voTc3DHS2w2GkbqF7iYC+rLNNBI3UNK+7rWNtN2jtD8bjiNp6+zNzdMY5dvn/w/zkGzfiYISRwAAAABJRU5ErkJggg==")
_TOUCH_ICON_B64 = (
    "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")
# touch 图标以门框锚定重生成（下方重新赋值覆盖上面的旧版包围盒居中版）
_TOUCH_ICON_B64 = (
    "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")
_FAVICON = None                       # 首次访问解码（import 提速）


def _icon_bytes(which):
    global _FAVICON
    import base64
    if which == "fav":
        if _FAVICON is None:
            _FAVICON = base64.b64decode(_FAVICON_B64)
        return _FAVICON
    return base64.b64decode(_TOUCH_ICON_B64)


def build_snapshot(app, has_project, proj_name=None):
    """攒 /state 快照纯字典：整体引用替换，HTTP 线程整读（GIL 原子），
    不碰 Tk、不做 win32 枚举（has_project/proj_name 由 _tick_banner 顺路
    带出：open=有打开的工程，projName=工程标题里的真实名字，工程不一定
    在播放列表里——网页 NOW 与确认弹窗「从」名都要用它对齐 PC 横幅）。
    tstate/pos/dur：走带三态与当前工程进度（移动端状态行+进度条）。"""
    songs = []
    resolve = getattr(app, "_resolve_entry", None)
    for key in app.pl_keys:
        # 定位点条目与裸条目同一出口（显示名「工程 · 点名」+段长）；无解析
        # 能力或库缺项时回落旧路径
        e = resolve(key) if resolve is not None else None
        if e is not None:
            dur = (_fmt_dur(e["point"]["end"] - e["point"]["start"])
                   if e["point"] else _fmt_dur(app.durations.get(key)))
            songs.append({"key": key, "name": e["display"], "dur": dur})
            continue
        s = app.by_key.get(key)
        if s is None:                       # 列表有而素材库缺：还能切回，保留显示
            songs.append({"key": key, "name": key.split("/")[-1], "dur": ""})
            continue
        songs.append({"key": key, "name": s["name"],
                      "dur": _fmt_dur(app.durations.get(key))})
    cur = app.cur
    w = getattr(app, "watch", None)
    ctrl = getattr(app, "ctrl", None)
    obs_ctl = getattr(app, "ctl", None)
    web = getattr(app, "web", None)
    web_srv = getattr(web, "server", None)
    if w is None or ctrl is None:
        tstate = "stopped"
    elif w.is_transport_live():
        tstate = "playing"
    else:
        tstate = "paused" if w.ever_live() else "stopped"
    key = (app.pl_keys[cur]
           if isinstance(cur, int) and 0 <= cur < len(app.pl_keys) else None)
    cur_entry = resolve(key) if (resolve is not None and key) else None
    if cur_entry is not None and cur_entry["point"] is not None:
        p = cur_entry["point"]
        pos_raw = w.position() if w is not None else None
        # 与 PC 横幅同口径：位置在段内（含一帧容差）才算时长——空档/无
        # 时码不显进度（旧口径空档=满进度条，移动端说「唱完了」而 PC
        # 说「没在播」，两端互相矛盾）
        dur = (cpr_meta.safe_dur(p["end"] - p["start"])
               if pos_raw is not None and points.contains(p, pos_raw)
               else 0.0)
    else:
        dur = cpr_meta.safe_dur(app.durations.get(key)) if key else 0.0
    pos = min(dur, max(0.0, w.played())) if (w is not None and dur > 0) else 0.0
    # 平板转发踩钉路健康（远程注入；GIL 原子读桥上的 float 时间戳）。
    # link：心跳/事件 15 秒内有=ok，从无=never，超时=stale。
    br = getattr(getattr(app, "pedal", None), "bridge", None)
    remote = None
    if br is not None:
        now = time.monotonic()
        link_t = max(br.remote_event_t, br.remote_hb_t)
        if link_t <= 0.0:
            link = "never"
        elif now - link_t > 15.0:
            link = "stale"
        else:
            link = "ok"
        remote = {"enabled": bool(getattr(app, "pedal_remote_enabled", False)),
                  "link": link,
                  "muted": bool(getattr(app, "pedal", None) is not None
                                and app.pedal.muted),
                  "unknown": br.remote_unknown,
                  "lastEventAge": (round(now - br.remote_event_t, 1)
                                   if br.remote_event_t > 0.0 else None)}
    # VJ/监控状态块（与主窗 _tick_body 的 VJ 监控格同源同语义）：
    # follow=走带跟随（playing/paused/off，off=未启用或未收到时码）、
    # video=当前视频文件名、obsErr=OBS 错误详情/启动中过渡文本
    global _VER
    if _VER is None:
        _VER = _ver()
    vj_state = None
    sync_vj = getattr(app, "sync", None)
    start_err = getattr(app, "start_err", "")
    if sync_vj is not None or obs_ctl is not None or start_err:
        # VJ 链构造失败（ctl/sync 双 None）也要带出 start_err——否则
        # 失败原因在新 UI 永远不可见
        if sync_vj is None or not sync_vj.is_following():
            follow = "off"
        else:
            follow = sync_vj.video_state
        vj_state = {
            "follow": follow,
            "video": (getattr(sync_vj, "current_video", None)
                      if sync_vj is not None else None),
            "portOn": getattr(app, "port", None) is not None,
            "vjEnabled": bool(getattr(app, "vj_hint", "")),
            "obsErr": ((getattr(obs_ctl, "last_error", "") or "")
                       if obs_ctl is not None else "") or start_err,
        }
    return {
        "ready": ctrl is not None,
        "busy": bool(ctrl is not None and ctrl.busy),
        "open": bool(has_project),
        # DAW 进程在场（主线程 _tick_banner 3s 节流枚举后缓存到 app；
        # HTTP 线程只读缓存——快照纪律「不碰 win32 枚举」不破坏）：
        # 崩溃/被误关后前端据此区分「已暂停」与「DAW 已失联」（审计 #2）
        "dawAlive": bool(getattr(app, "_daw_alive", False)),
        "projName": proj_name,
        "confirm": True,     # 手动切歌二次确认恒开（设置项已删）
        "live": bool(app.watch is not None and app.watch.is_transport_live()),
        "tstate": tstate,
        "pos": round(pos, 1),
        "dur": round(dur, 1),
        "cur": cur,
        # 下一首目标下标（三面单一来源，_tick_banner 维护；与 App._next 同
        # 口径：指针置空回打开工程首个条目，游离兜节目单头，末尾 None）
        "nextIdx": getattr(app, "_next_idx", None),
        "songs": songs,
        "pedalRemote": remote,
        # 联动健康（状态灯真实化）：OBS=obs-websocket 连接；loop=loopMIDI 进程
        # 在场；webIp=移动端遥控服务实际绑定地址（未启用为空串）
        "obs": bool(obs_ctl is not None and obs_ctl.is_connected()),
        "vj": vj_state,
        "loop": _loopmidi_online(),
        "webIp": (web_srv.server_address[0] if web_srv is not None else ""),
        # APP 端自动纠正用：APP 若误连 serverPort，从快照得知正确 APP 端口
        "appPort": getattr(web, "app_port", None) if web is not None else None,
        "ver": _VER,
    }


# ---- 网页（单文件内嵌；ReaSetlistManager 范式：轮询+大按钮+断线徽标） ----

PAGE_COMMON = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, user-scalable=no">
<meta name="theme-color" content="#101418">
<title>Cube 遥控</title>
<link rel="icon" type="image/png" href="/favicon.ico">
<link rel="apple-touch-icon" href="/apple-touch-icon.png">
<style>
/* 设计 token 与桌面新 UI（webapp/app.css）同值：移动/APP/桌面三端
   同一设计语言（蓝=强调、绿=播放语义、暗面族配套）。桌面侧 5 个已
   改名（--bg/--panel/--panel2/--mut/--acc ↔ --sur-0/1/2/--dim/--accent），
   同值约定由 tests/test_webapp.py 的 token 测试硬校验。 */
:root{--bg:#101418;--panel:#171c22;--panel2:#1f262e;--line:#262d36;
  --fg:#e8eaed;--mut:#8a929c;--ok:#7fd487;--warn:#e8c268;--err:#ef8080;
  --acc:#4aa3ff;--ok-bg:#1d3a26;--ok-bg-hi:#245030;--ok-line:#2c5c3a;
  --ok-bg-dim:#16281e;--err-bg:#402024;--err-line:#6b3439;
  --input-bg:#0d1116}
*{margin:0;padding:0;box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{background:var(--bg);color:var(--fg);min-height:100vh;
  font-family:"Microsoft YaHei","PingFang SC",system-ui,"Segoe UI",sans-serif;
  user-select:none;-webkit-user-select:none;
  padding-bottom:calc(158px + env(safe-area-inset-bottom))}
button{font:inherit;color:inherit;background:none;border:0;cursor:pointer;
  transition:background-color 120ms,color 120ms,border-color 120ms}

header{display:flex;align-items:center;gap:10px;padding:12px 16px 0}
.badge{display:inline-flex;align-items:center;gap:6px;font-size:12px;color:var(--err)}
.badge .dot{width:8px;height:8px;border-radius:50%;background:var(--err)}
.badge.on{color:var(--ok)}
.badge.on .dot{background:var(--ok)}
.spacer{flex:1}
.ghost{font-size:13px;color:var(--mut);border:1px solid var(--line);
  border-radius:8px;padding:7px 12px;background:var(--panel)}
.ghost:active{background:var(--panel2)}

.hero{padding:18px 20px 8px}
.lbl{font-size:12px;letter-spacing:.14em;color:var(--mut);font-weight:700}
.strow{display:flex;align-items:baseline;justify-content:space-between}
.tstate{font-weight:700}
.tstate.playing{color:var(--ok)}
.tstate.paused{color:var(--warn)}
.tstate.stopped{color:var(--mut)}
.tstate.err{color:var(--err)}
.nowrow{display:flex;align-items:baseline;gap:12px}
.nowrow .now{flex:1;min-width:0}
/* 尺寸壳在外（断点显隐）、状态字在内（JS 只改状态类）——字号走
   「壳→字」继承，JS 重建内层类名也不会把尺寸抹掉 */
.tstate-mini .tstate{font-size:12px}
.tstate-big .tstate{font-size:30px;font-weight:800}
/* 设备适配断点（CSS px）：手机竖屏 360–480、平板 ≥600，取 640 分界。
   手机：状态用小字（NOW 标签行右端，tstate-mini）、设置面板单列；
   平板：状态升为 NOW 歌名同规格同行（tstate-big）、面板保持两列 */
.tstate-mini{display:inline-block}
/* 设置面板双列：左列（连接/翻谱两组设置）自适应、右列（所有设备）固定
   30% 等高；手机断点下 devcols 退化单列。此前只写了断点覆盖规则漏了
   这组基础规则，所有设备都退化成了单列 */
.devcols{display:flex;gap:14px;align-items:stretch}
.devcols-l{flex:1;min-width:0}
.devcols-r{width:30%;flex:none;display:flex;flex-direction:column}
/* 翻谱地址行：平板与原版同构（addr-ctl=display:contents，子元素直接
   参与父行 flex）；手机竖屏一行摆不下 → addr-ctl 整体折为第二行
   （第二行端口贴左、指示器 margin-left:auto 与「应用」贴右） */
.addr-ctl{display:contents}
@media (max-width:640px){
  .tstate-big{display:none}
  .devcols{display:block}
  .devcols-r{width:auto;margin-top:12px}
  .fld-addr{flex-wrap:wrap}
  .fld-addr .addr-ctl{display:flex;flex:1 1 100%;align-items:center;gap:8px}
  .fld-addr #t-ip{white-space:nowrap}
  /* 第二行：端口贴左，指示器 margin-left:auto 把它与「应用」推到贴右 */
}
@media (min-width:641px){
  .tstate-mini{display:none}
}
.now{font-size:30px;font-weight:800;line-height:1.25;margin:4px 0 10px;
  word-break:break-all}
.prow{display:flex;align-items:center;gap:10px;margin:-4px 0 10px}
.pbar{flex:1;height:6px;background:var(--panel2);border-radius:3px;
  overflow:hidden}
.pbar i{display:block;height:100%;width:0;background:var(--ok)}
.ptime{flex:none;font-size:12px;color:var(--mut);
  font-variant-numeric:tabular-nums}
.nextrow{display:flex;align-items:baseline;gap:10px;font-size:16px;min-height:24px}
.next{color:var(--mut);word-break:break-all}

.list{list-style:none;margin:14px 12px 0;border:1px solid var(--line);
  border-radius:10px;overflow:hidden;background:var(--panel)}
.list li{display:flex;align-items:center;gap:12px;padding:13px 14px;
  border-bottom:1px solid var(--line);font-size:15px}
.list li:last-child{border-bottom:0}
.list li:active{background:var(--panel2)}
.list .no{width:22px;color:var(--mut);font-size:13px;flex:none;
  font-variant-numeric:tabular-nums}
.list .nm{flex:1;min-width:0;line-height:1.35}
.list .du{color:var(--mut);font-size:13px;flex:none;
  font-variant-numeric:tabular-nums}
.list li.cur{background:var(--ok-bg-dim)}
.list li.cur .no,.list li.cur .du{color:var(--ok)}
.list li.cur .nm{color:var(--ok);font-weight:700}
.empty{padding:44px 16px;text-align:center;color:var(--mut);font-size:14px}

.bar{position:fixed;left:0;right:0;bottom:0;background:var(--panel);
  border-top:1px solid var(--line);
  padding:10px 12px calc(10px + env(safe-area-inset-bottom))}
.bar .row{display:grid;grid-template-columns:repeat(4,1fr);gap:8px}
.bar .row.row3{grid-template-columns:repeat(3,1fr)}
.bar .row+.row{margin-top:8px}
.tbtn{height:52px;border-radius:8px;background:var(--panel2);
  border:1px solid var(--line);font-size:15px;font-weight:600;
  display:inline-flex;align-items:center;justify-content:center;gap:6px}
.tbtn .ic{width:1em;height:1em;flex:none;fill:none;stroke:currentColor;
  stroke-width:1.6;stroke-linecap:round;stroke-linejoin:round}
.tbtn:active{background:var(--panel2)}
.tbtn[disabled]{opacity:.35}
.tbtn.panic{background:var(--err-bg);border-color:var(--err-line);
  color:var(--err)}
.tbtn.go{background:var(--ok-bg);border-color:var(--ok-line);color:var(--ok)}
.tbtn.go:active{background:var(--ok-bg-hi)}

.mask{position:fixed;inset:0;background:rgba(0,0,0,.55);display:none;
  align-items:flex-end;z-index:20}
.mask.center{align-items:center}
.mask.show{display:flex}
.sheet{width:100%;background:var(--panel);border-radius:10px 10px 0 0;
  padding:16px 16px calc(20px + env(safe-area-inset-bottom));
  max-height:88vh;overflow-y:auto}
.sheet h2,.dlg h2{font-size:15px;margin-bottom:4px}
.sub{font-size:12px;color:var(--mut);line-height:1.6}
.grp{border:1px solid var(--line);border-radius:10px;padding:12px;margin-top:12px}
.fld{display:flex;align-items:center;gap:8px;margin-top:10px;font-size:13px}
.fld:first-of-type{margin-top:0}
.fld label{width:60px;color:var(--mut);font-size:13px;flex:none}
.fld input[type=text],.fld select{flex:1;min-width:0;background:var(--input-bg);
  color:var(--fg);border:1px solid var(--line);border-radius:6px;
  padding:9px 10px;font:inherit}
.fld input[type=checkbox]{width:18px;height:18px;accent-color:var(--ok)}
.btn{background:var(--panel2);border:1px solid var(--line);border-radius:8px;
  padding:10px 14px;font-size:14px;font-weight:600;color:inherit;
  text-decoration:none}
.btn.pri{background:var(--ok-bg);color:var(--ok);border-color:var(--ok-line)}
.btn.on{background:var(--ok-bg);color:var(--ok);border-color:var(--ok-line);
  font-weight:700}
.btn:active{filter:brightness(1.12)}
.btns{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}
.dlg .btn,.dlg .btns .btn{flex:1;text-align:center}
.dv{display:flex;align-items:center;gap:8px;padding:8px 0;font-size:14px;
  border-top:1px solid var(--line)}
.dv:first-of-type{border-top:0}
.dv .no{color:var(--mut);font-size:12px;width:34px;flex:none}
.dv .st{margin-left:auto;font-size:12px;color:var(--mut);flex:none}
.dv .st.on{color:var(--ok)}
.notice{margin-top:12px;margin-bottom:2px;padding:10px 16px;font-size:13px;color:var(--warn);
  background:rgba(251,191,36,.10);border-bottom:1px solid var(--line)}
.ind{flex:none;font-size:12px;padding:4px 10px;border-radius:99px;
  border:1px solid var(--line);color:var(--mut)}
.ind.ok{color:var(--ok);border-color:rgba(74,222,128,.45)}
.ind.bad{color:var(--err);border-color:rgba(248,113,113,.45)}
.mono{color:var(--fg);font-variant-numeric:tabular-nums}
.dlg{margin:auto;width:min(92vw,380px);background:var(--panel);
  border:1px solid var(--line);border-radius:10px;padding:18px}
.dlg p{font-size:15px;line-height:1.7;margin:8px 0 4px}
#toast{position:fixed;left:50%;bottom:calc(180px + env(safe-area-inset-bottom));
  transform:translateX(-50%);background:rgba(16,20,24,.9);color:var(--fg);
  font-size:13px;border-radius:99px;padding:9px 16px;opacity:0;
  transition:opacity .25s;pointer-events:none;z-index:40;max-width:80vw}
#toast.show{opacity:1}
</style>
</head>
<body>
<header>
  <span class="badge" id="badge"><span class="dot"></span>
    <span id="bt">连接中</span></span>
  <span class="spacer"></span>
  __ACC_IND__
  __RIGHT_BTN__
</header>

<div class="notice" id="env-notice" data-page="__PAGE_TYPE__" hidden></div>

<section class="hero">
  <div class="strow"><span class="lbl">NOW</span>
    <span class="tstate-mini"><span class="tstate stopped" id="tstate">未在播放</span></span></div>
  <div class="nowrow"><span class="now" id="now">—</span>
    <span class="tstate-big"><span class="tstate stopped">未在播放</span></span></div>
  <div class="prow" id="prow" hidden>
    <div class="pbar"><i id="pfill"></i></div>
    <span class="ptime" id="ptime"></span></div>
  <div class="nextrow"><span class="lbl">NEXT</span>
    <span class="next" id="next">—</span></div>
</section>

<ol class="list" id="list"></ol>
<div class="empty" id="empty" hidden>播放列表为空</div>

<footer class="bar">
  <div class="row row3">
    <button class="tbtn go" data-cmd="play"><svg class="ic" viewBox="0 0 16 16"><path d="M6 3.6v8.8L13 8z"/></svg>开始</button>
    <button class="tbtn" data-cmd="pause" id="b-pause"><svg class="ic" viewBox="0 0 16 16"><path d="M5.7 4v8M10.3 4v8"/></svg>暂停</button>
    <button class="tbtn" data-cmd="resume"><svg class="ic" viewBox="0 0 16 16"><path d="M6 3.6v8.8L13 8z"/></svg>继续</button>
  </div>
  <div class="row">
    <button class="tbtn" data-cmd="prev"><svg class="ic" viewBox="0 0 16 16"><path d="M4.2 4v8"/><path d="M12.6 4.2v7.6L6.5 8z"/></svg>上一首</button>
    <button class="tbtn" data-cmd="rewind"><svg class="ic" viewBox="0 0 16 16"><path d="M2.6 3.2v4.2h4.2"/><path d="M3.3 11.9a5.6 5.6 0 1 0 .8-6.9L2.6 6.6"/></svg>回零</button>
    <button class="tbtn" data-cmd="next"><svg class="ic" viewBox="0 0 16 16"><path d="M11.8 4v8"/><path d="M3.4 4.2v7.6L9.5 8z"/></svg>下一首</button>
    <button class="tbtn panic" data-cmd="panic"><svg class="ic" viewBox="0 0 16 16"><rect x="4.4" y="4.4" width="7.2" height="7.2" rx="1"/></svg>全停</button>
  </div>
</footer>

<div class="mask" id="m-confirm">
  <div class="dlg">
    <h2>切换工程</h2>
    <p id="c-text"></p>
    <div class="btns">
      <button class="btn" id="c-no">取消</button>
      <button class="btn pri" id="c-yes">确定切换</button>
    </div>
  </div>
</div>

__DEV_PANEL__

<div id="toast"></div>

<script>
"use strict";
var st=null,conn=null,pend=-1,pendK="",toastT=null,lastSig=null;

function $(id){return document.getElementById(id)}
function el(tag,cls,txt){var e=document.createElement(tag);
  if(cls)e.className=cls;if(txt!=null)e.textContent=txt;return e}

function toast(m){var t=$("toast");t.textContent=m;t.classList.add("show");
  clearTimeout(toastT);toastT=setTimeout(function(){
    t.classList.remove("show")},1800)}

/* 安卓返回手势/返回键经桥调 uiBack：关闭最上层浮层（.mask.show，
 * DOM 靠后=视觉在上，倒序找第一个）——设置面板、「选择谱面 App」及
 * 未来新增的二级/三级页面只要用 .mask 结构就自动被覆盖；
 * 无浮层可关返回 false，原生侧走默认行为 */
function uiBack(){
  var ms=document.querySelectorAll(".mask");
  for(var i=ms.length-1;i>=0;i--)
    if(ms[i].classList.contains("show")){
      ms[i].classList.remove("show");
      return "true";
    }
  return "false";
}

function post(path,body){return fetch(path,{method:"POST",
  headers:{"Content-Type":"application/json"},
  body:JSON.stringify(body||{})}).then(function(r){
    return r.json().then(function(j){return{code:r.status,j:j}})})}

function setConn(on){if(on===conn)return;conn=on;
  var b=$("badge");b.classList.toggle("on",on);
  $("bt").textContent=on?"已连接":"连接断开，重试中"}

function render(){
  if(!st)return;
  var cur=typeof st.cur==="number"?st.cur:-1;
  var sig=[st.busy,st.ready,st.live,cur,st.projName,
    JSON.stringify(st.songs)].join("|");
  if(sig===lastSig)return;      // 无变化不动 DOM：切歌期间每次重绘都是
  lastSig=sig;                  // 一次帧提交（Chromium 合成过渡会闪白）
  var s=st.songs?st.songs[cur]:null;
  // NOW/NEXT 对齐 PC 横幅：显示真实打开的工程名（工程可能不在播放列表
  // 里，cur 为空时按歌名索引查不到）。切歌期间保持切歌前的歌名不动
  // （当前状态行已提示「切换中…」，这里不再重复），切完刷成新值
  if(!st.busy){
    $("now").textContent=st.projName?st.projName:
      (st.ready?"（无打开的工程）":"启动中…");
    var n=cur>=0&&st.songs?st.songs[cur+1]:null;
    $("next").textContent=n?n.name:(cur>=0&&s?"（末尾）":"（无）");
  }
  var L=$("list");L.textContent="";
  for(var i=0;i<(st.songs||[]).length;i++){
    var li=el("li");if(i===cur)li.className="cur";
    li.appendChild(el("span","no",String(i+1)));
    li.appendChild(el("span","nm",st.songs[i].name));
    li.appendChild(el("span","du",st.songs[i].dur||""));
    li.addEventListener("click",onRow.bind(null,i,
      st.songs[i].key||""));
    L.appendChild(li);
  }
  $("empty").hidden=st.songs?st.songs.length>0:true;
  var bs=document.querySelectorAll(".tbtn");
  for(var k=0;k<bs.length;k++){var b=bs[k];
    b.disabled=!!st.busy&&b.dataset.cmd!=="panic";
    if(!st.ready&&b.dataset.cmd!=="panic")b.disabled=true;}
}

function fmtT(s){s=Math.max(0,Math.floor(s));return Math.floor(s/60)+":"+
  ("0"+(s%60)).slice(-2)}

/* 播放状态行 + 进度条：pos 每 tick 都变，独立于 render 的大 sig 门
   （render 会重建整个列表 DOM，跟着 pos 刷会一秒两抖），只动这几个节点。
   状态两副本（手机小字/平板大字，断点显隐），一并更新 */
function renderLive(){
  if(!st)return;
  var ts=st.busy?"busy":(st.tstate||"stopped");
  var txt={__TSTATE_MAP__,busy:"切换中…"}[ts];
  var cls="tstate "+(ts==="busy"?"paused":ts);
  // DAW 进程失联与「已暂停」在手机上不可辨（桌面端审计 #2 同款）：优先报失联
  if(st.dawAlive===false&&!st.busy){txt="DAW 未运行";cls="tstate err"}
  var tes=document.querySelectorAll(".tstate");
  for(var i=0;i<tes.length;i++){
    tes[i].textContent=txt;
    tes[i].className=cls;
  }
  var prow=$("prow");
  var cur=typeof st.cur==="number"?st.cur:-1;
  var d=typeof st.dur==="number"?st.dur:0;
  if(cur<0||!d){prow.hidden=true;return}
  prow.hidden=false;
  var pos=typeof st.pos==="number"?st.pos:0;
  $("pfill").style.width=Math.min(100,pos/d*100)+"%";
  $("ptime").textContent=fmtT(pos)+" | "+fmtT(d-pos);
}

function onRow(i,k){
  if(!st||st.busy||!st.ready)return;
  if(st.confirm&&st.open&&i!==st.cur){
    pend=i;pendK=k||"";
    // 「从」名与 PC 弹窗同源：真实工程名优先（cur 为空也拿得到）
    var a=st.projName||(st.songs[st.cur]&&st.songs[st.cur].name),
        b=st.songs[i];
    $("c-text").textContent="确定从《"+(a||"？")+"》切换到《"+
      b.name+"》？当前工程将被关闭：Cubase 弹保存框自动保存，"
      +"Studio One 未存修改不保留，切歌前请自行保存。";
    $("m-confirm").classList.add("show");
  }else cmd("switch",i,k);
}
$("c-no").addEventListener("click",function(){
  $("m-confirm").classList.remove("show")});
$("c-yes").addEventListener("click",function(){
  $("m-confirm").classList.remove("show");
  if(pend>=0){
    var i=pend,k=pendK;pend=-1;pendK="";
    /* 确认窗内列表可能被它端重排：按 key 现场重解析，key 失效即中止
       （与桌面新前端同一防线；旧后端 songs 无 key 时按原下标发） */
    if(k&&st&&st.songs){
      var f=-1;
      for(var q=0;q<st.songs.length;q++)
        if(st.songs[q].key===k){f=q;break}
      if(f<0){toast("该曲目已不在播放列表");return}
      i=f}
    cmd("switch",i,k)}
});

var tbs=document.querySelectorAll(".tbtn");
for(var ti=0;ti<tbs.length;ti++){
  tbs[ti].addEventListener("click",function(){cmd(this.dataset.cmd)});
}

function cmd(action,index,key){
  post("/cmd",{action:action,index:index,key:key||undefined})
  .then(function(r){
    if(!r.j||!r.j.ok)toast((r.j&&r.j.error)||"操作失败");
    refresh();
  },function(){setConn(false);toast("发送失败")});
}

function refresh(){
  fetch("/state",{cache:"no-store"}).then(function(r){
      if(!r.ok){setConn(false);
        if(r.status===401)$("bt").textContent="需要配对令牌（401）";
        return null}
      return r.json()})
    .then(function(j){if(!j)return;st=j;setConn(true);render();renderLive()},
          function(){setConn(false)});
    // 断线只靠徽标表达（每秒重试 toast 会常驻闪现且暴露原始错误文案）
  try{if(window.updateAcc)updateAcc()}catch(e){}
  try{if(window.refreshUsageTip)refreshUsageTip()}catch(e){}
  try{if(window.refreshTarget)refreshTarget()}catch(e){}
  try{refreshEnv()}catch(e){}
  // APP 内误连网页端口时自动纠正（端口从 /state 动态获取，不写死）
  try{if(window.CubeApp&&st&&typeof st.appPort==="number"&&st.appPort>0
      &&(location.port||"80")!==String(st.appPort))
    CubeApp.switchToAppPort(String(st.appPort))}catch(e){}
}

function refreshEnv(){
  var n=$("env-notice");if(!n)return;
  var page=n.getAttribute("data-page");
  var inApp=!!window.CubeApp;         // 桥存在=运行在 APP 的 WebView 内
  var msg=null;
  if(page==="app"&&!inApp)
    msg="本页在浏览器中打开——翻谱功能请在 Cube Remote 内使用";
  if(page==="browser"&&inApp){
    var ap=(st&&typeof st.appPort==="number")?st.appPort:null;
    msg=ap===null?"正在获取 APP 连接端口…"
      :"检测到 APP 连接端口为 "+ap+"——正在自动切换…";
  }
  if(msg){n.hidden=false;n.textContent=msg}
  else n.hidden=true;
}
try{refreshEnv()}catch(e){}

__DEV_JS__
setInterval(refresh,1000);
document.addEventListener("visibilitychange",function(){
  if(!document.hidden)refresh()});
refresh();
</script>
</body>
</html>
"""

# ---- 双版页面：浏览器端无翻谱功能（右上角下载 APP）；
# APP 端（8767）承载全部翻谱设置 ----

BTN_BROWSER = """<a class="ghost" href="/app.apk" style="color:var(--acc);
  text-decoration:none">下载 APP</a>"""

BTN_APP = """<button class="ghost" id="b-dev">设置</button>"""

DEV_PANEL_APP = """
<div class="mask" id="m-dev">
  <div class="sheet">
    <h2>设置</h2>
    <div class="devcols">
      <!-- 左列：连接设置 + 翻谱设置（手机断点下 devcols 变单列） -->
      <div class="devcols-l">
        <div class="grp">
          <div class="sub">连接设置</div>
          <div class="fld" style="margin-top:12px"><label>地址</label>
            <input type="text" id="c-addr"></div>
          <div class="btns" style="margin-top:12px">
            <button class="btn pri" id="c-save" style="flex:1;text-align:center">保存并重启</button>
          </div>
          <div class="sub" style="margin-top:10px">修改地址后需重启本 APP 生效；
            取消则保持原地址不变。</div>
        </div>
        <div class="grp">
          <div class="sub">翻谱设置</div>
          <div class="sub" id="ios-note" style="display:none;margin-top:8px">
            iOS 版通过 CoreMIDI 虚拟源「Cube Remote」发送音符翻页：先在谱面
            App 的 MIDI 翻页设置里学习“下一页 / 上一页”音符（本 APP 原生设置页
            可改，默认下一页=C2、上一页=C#2，与电脑端锚点同口径）。电脑端推来的翻谱信号会
            写入本机 CoreMIDI。iOS 不允许模拟触摸或无全局媒体键，因此不再提供
            “翻页方法 / 谱面 App 选择”。</div>
      <div class="sub android-only" style="margin-top:8px">认领本机并按谱面 App 支持情况
        选择翻页方法（存在本机，立即生效）。无障碍未开启时点按/滑动不可用
        （仅媒体键可用）。</div>
          <div class="sub android-only" style="margin-top:6px">提高服务存活：建议开启系统
            「无障碍快捷方式」，并允许本 APP 的电池优化豁免（首次启动会请求）。</div>
      <div id="dev-own" class="android-only" style="margin-top:10px"></div>
      <div class="fld android-only" style="margin-top:10px"><label>翻页方法</label>
        <div id="m-method" class="btns" style="flex:1;margin-top:0;gap:6px">
          <button class="btn m-opt" data-v="tap"
            style="flex:1;text-align:center;padding:9px 0">点按</button>
          <button class="btn m-opt" data-v="double"
            style="flex:1;text-align:center;padding:9px 0">双击</button>
          <button class="btn m-opt" data-v="swipe"
            style="flex:1;text-align:center;padding:9px 0">滑动</button>
          <button class="btn m-opt" data-v="media"
            style="flex:1;text-align:center;padding:9px 0">媒体键</button>
        </div>
      </div>
      <div class="fld" style="margin-top:10px"><label>踩钉转发</label>
        <div id="m-pedal" class="btns" style="flex:1;margin-top:0;gap:6px">
          <button class="btn p-opt" data-v="0"
            style="flex:1;text-align:center;padding:9px 0">关</button>
          <button class="btn p-opt" data-v="1"
            style="flex:1;text-align:center;padding:9px 0">开</button>
        </div>
      </div>
      <div class="sub" id="pedal-desc" style="margin-top:8px">踏板用 USB-C 线连本机时，把按键
        经 Wi-Fi 转发给电脑（蓝牙路径的备份）。电脑端「踩钉」页的「平板转发
        链路」卡需先点「启用」。APP 升级后若踩下无反应，请到系统设置把本 APP
        的无障碍关闭再开启（按键捕获能力在升级后可能需重开生效）。电脑端
        未开启时踏板键会透传给前台谱面 App。</div>
      <div class="fld android-only" style="margin-top:10px"><label>谱面 App</label>
            <span id="t-target" class="mono">自动检测</span>
            <button class="btn" id="t-pick" style="margin-left:auto;flex:none;padding:9px 12px">选择</button>
          </div>
          <div class="sub" style="margin-top:8px">翻页测试会自动切回指定的谱面
            APP，并执行翻页手势。</div>
          <div class="sub android-only" id="usage-tip" style="margin-top:6px;color:var(--warn)"
            >未授权「使用情况访问」——无法自动切回谱面 App，将退回切到桌面。</div>
          <div class="btns android-only" id="usage-btns" style="margin-top:8px">
            <button class="btn" id="usage-grant">去授权使用情况访问</button>
          </div>
          <div class="fld fld-addr" style="margin-top:10px"><label>翻谱地址</label>
            <span id="t-ip" class="mono"></span>
            <span class="addr-ctl">
              <input type="text" id="t-port" style="width:70px;flex:none">
              <span class="ind" id="t-ind" style="margin-left:auto;flex:none">…</span>
              <button class="btn" id="t-apply" style="flex:none;padding:9px 12px">应用</button>
            </span>
          </div>
          <div class="sub" style="margin-top:8px">电脑端向乐队所有设备推送翻谱信号
            统一使用此端口——请确保电脑端与所有移动设备的此端口设置一致。</div>
        </div>
      </div>
      <!-- 右列：所有设备（等高，宽度显著小于左列；手机断点堆叠在下方） -->
      <div class="devcols-r">
        <div class="grp" style="flex:1">
          <div class="sub">所有设备</div>
          <div id="dev-all" style="margin-top:6px"></div>
        </div>
      </div>
    </div>
    <div class="sub" style="margin-top:14px;text-align:center">APP 版本 <span id="app-ver"></span></div>
  </div>
</div>

<div class="mask" id="m-apps">
  <div class="sheet">
    <h2>选择谱面 App</h2>
    <div class="sub">测试翻页与自动切回的目标应用</div>
    <div id="apps-list" style="margin-top:10px;max-height:50vh;overflow-y:auto"></div>
    <div class="btns" style="margin-top:12px">
      <button class="btn" id="apps-clear">清除（自动检测）</button>
      <button class="btn" id="apps-close" style="flex:1;text-align:center">关闭</button>
    </div>
  </div>
</div>
"""

DEV_JS_APP = """
/* ---- 设置面板（仅 APP 版页面）：连接设置 + 翻谱设置 ---- */
var CUBE_IOS = !!(window.CubeApp && window.CubeApp.platform
                  && window.CubeApp.platform()==="ios");
function applyPlatform(){
  if(!CUBE_IOS)return;
  var els=document.querySelectorAll(".android-only");
  for(var i=0;i<els.length;i++)els[i].style.display="none";
  var n=$("ios-note");if(n)n.style.display="block";
  var pd=$("pedal-desc");
  if(pd)pd.textContent="踏板用 USB 或蓝牙 MIDI 连本机时，把按键经 Wi-Fi 转发给"
    +"电脑。电脑端「踩钉」页的「平板转发链路」卡需先点「启用」；音符按音高"
    +"类映射为 F13–F24，电脑端学习到的就是这些键。";
  var t=$("t-ip");if(t)t.textContent="本机 http://"+location.hostname+":";
}
function updateAcc(){
  if(!window.CubeApp)return;
  var i=$("acc-ind");if(!i)return;
  if(CUBE_IOS){i.textContent="MIDI 翻页";i.className="ind ok";return}
  var ok=CubeApp.accEnabled()===true;
  i.textContent=ok?"无障碍开":"无障碍关";
  i.className="ind"+(ok?" ok":" bad");
}
function refreshUsageTip(){
  if(!window.CubeApp||CUBE_IOS)return;
  var tip=$("usage-tip"),btns=$("usage-btns");if(!tip)return;
  if(CubeApp.usageAccess()===true){tip.style.display="none";btns.style.display="none"}
  else{tip.style.display="block";btns.style.display="flex"}
}
function refreshTarget(){
  if(!window.CubeApp||CUBE_IOS)return;
  var t=$("t-target");if(!t)return;
  var name=CubeApp.turnTarget();
  t.textContent=name||"自动检测（最近使用的第三方应用）";
}
$("t-pick").addEventListener("click",function(){
  if(!window.CubeApp)return;
  var apps=JSON.parse(CubeApp.listApps());
  var box=$("apps-list");box.textContent="";
  for(var i=0;i<apps.length;i++){(function(app){
    var row=el("div","dv");row.style.cursor="pointer";
    row.appendChild(el("span",null,app.name));
    row.addEventListener("click",function(){
      CubeApp.setTurnTarget(app.pkg,app.name);
      $("m-apps").classList.remove("show");
      refreshTarget();toast("谱面 App："+app.name);
    });
    box.appendChild(row);
  })(apps[i])}
  $("m-apps").classList.add("show");
});
$("apps-clear").addEventListener("click",function(){
  if(window.CubeApp)CubeApp.clearTurnTarget();
  $("m-apps").classList.remove("show");
  refreshTarget();toast("已清除，使用自动检测");
});
$("apps-close").addEventListener("click",function(){
  $("m-apps").classList.remove("show")});
$("usage-grant").addEventListener("click",function(){
  if(window.CubeApp)CubeApp.openUsageAccess()});
$("b-acc").addEventListener("click",function(){
  if(window.CubeApp)CubeApp.openAccSettings()});
/* b-dev 判空防御：DOM 缺件时不杀死整个 script 块 */
var _bd=$("b-dev");if(_bd)_bd.addEventListener("click",openDev);
/* 翻页方法：四选一分段按钮，选中态存 APP 本机（语义协议由 APP 组装动作） */
function renderMethod(){
  if(!window.CubeApp)return;
  var cur=null;try{cur=CubeApp.turnMethod()}catch(e){}
  var bs=document.querySelectorAll(".m-opt");
  for(var i=0;i<bs.length;i++)
    bs[i].classList.toggle("on",bs[i].getAttribute("data-v")===cur);
}
var _mbs=document.querySelectorAll(".m-opt");
for(var _mi=0;_mi<_mbs.length;_mi++)(function(b){
  b.addEventListener("click",function(){
    if(!window.CubeApp)return;
    if(CubeApp.setTurnMethod(b.getAttribute("data-v"))){
      renderMethod();toast("翻页方法："+b.textContent);
    }else toast("设置失败");
  });
})(_mbs[_mi]);
/* 踩钉转发：有线踏板接本机时捕获按键转发给电脑（电脑端「踩钉」页
   「平板转发链路」卡需先启用；两开关默认都关） */
function renderPedal(){
  if(!window.CubeApp)return;
  var cur=false;try{cur=CubeApp.pedalForward()===true}catch(e){}
  var bs=document.querySelectorAll(".p-opt");
  for(var i=0;i<bs.length;i++)
    bs[i].classList.toggle("on",bs[i].getAttribute("data-v")===(cur?"1":"0"));
}
var _pbs=document.querySelectorAll(".p-opt");
for(var _pi=0;_pi<_pbs.length;_pi++)(function(b){
  b.addEventListener("click",function(){
    if(!window.CubeApp)return;
    var on=b.getAttribute("data-v")==="1";
    if(CubeApp.setPedalForward(on)){
      renderPedal();toast(on?"踩钉转发：开":"踩钉转发：关");
    }else toast("设置失败");
  });
})(_pbs[_pi]);
// 触摸遮罩（面板区域以外）关闭：移动端标准交互
$("m-dev").addEventListener("click",function(e){
  if(e.target===this)$("m-dev").classList.remove("show")});
$("m-apps").addEventListener("click",function(e){
  if(e.target===this)$("m-apps").classList.remove("show")});

function openDev(){
  $("m-dev").classList.add("show");
  $("c-addr").value=location.href;
  refreshInd();
  refreshUsageTip();
  refreshTarget();
  renderMethod();
  renderPedal();
  try{$("app-ver").textContent=CubeApp?CubeApp.version():"?"}catch(e){}
  fetch("/devices",{cache:"no-store"}).then(function(r){return r.json()})
    .then(function(d){renderDev(d);
      $("t-ip").textContent="http://"+d.you+":";},
      function(){toast("取设备列表失败")});
}

applyPlatform();
function setInd(ok,text){var i=$("t-ind");i.textContent=text;
  i.className="ind"+(ok?" ok":" bad")}

function refreshInd(){
  if(!window.CubeApp)return;
  var p=CubeApp.turnPort();
  $("t-port").value=p;
  setInd(!!p,p?p+" 端口监听中":"未监听");
}

$("t-apply").addEventListener("click",function(){
  if(!window.CubeApp)return;
  var p=$("t-port").value.trim();
  if(!/^[0-9]{2,5}$/.test(p)||parseInt(p,10)<1024||parseInt(p,10)>65535){
    setInd(false,"端口非法");return}
  var ok=CubeApp.setTurnPort(p);
  setInd(ok,ok?p+" 端口监听中":"端口不可用");
  toast(ok?"端口已应用：请同步电脑端「APP 翻谱地址」":"端口被占用或无法监听");
});

$("c-save").addEventListener("click",function(){
  if(!window.CubeApp){toast("桥未就绪");return}
  var url=$("c-addr").value.trim();
  if(!url){toast("地址不能为空");return}
  var r=CubeApp.requestAddressChange(url);
  if(r==="restart"){toast("地址已保存，重启中…")}
  else if(r==="same"){toast("地址未变化");$("c-addr").value=location.href}
  else{toast("已取消：地址保持原值");$("c-addr").value=location.href}
});

function dpr(){return window.devicePixelRatio||1}
function phys(){return{w:Math.round(screen.width*dpr()),
  h:Math.round(screen.height*dpr())}}

function devTest(dir){
  post("/device/test",{dir:dir}).then(function(r){
    toast(r.j&&r.j.ok?"测试已发送：已切到后台":((r.j&&r.j.error)||"发送失败"));
  },function(){toast("发送失败")});
}

function renderDev(d){
  var all=d.devices||[],own=null;
  for(var i=0;i<all.length;i++)if(all[i].ip===d.you)own=all[i];
  var g=el("div","grp");
  if(!own){
    g.appendChild(el("div","sub","本机未登记"));
    var f1=el("div","fld");f1.appendChild(el("label",null,"名字"));
    var inp=el("input");inp.type="text";inp.value="谱台";inp.id="d-name";
    f1.appendChild(inp);g.appendChild(f1);
    var f2=el("div","fld");f2.appendChild(el("label",null,"槽位"));
    var sel=el("select");sel.id="d-slot";
    sel.appendChild(new Option("自动",""));
    for(var s=1;s<=10;s++)sel.appendChild(new Option(String(s),String(s)));
    f2.appendChild(sel);g.appendChild(f2);
  var bts=el("div","btns");
  var bb=el("button","btn pri","认领本机");
  bb.addEventListener("click",function(){
    var body={name:$("d-name").value.trim()||"谱台",screen:phys()};
    var sv=$("d-slot").value;if(sv)body.slot=parseInt(sv,10);
      post("/device/claim",body).then(function(r){
        if(r.j&&r.j.ok){toast("已认领槽位 "+r.j.device.slot);openDev();}
        else toast((r.j&&r.j.error)||"认领失败");
      },function(){toast("认领失败")});
    });
    bts.appendChild(bb);g.appendChild(bts);
  }else{
    g.appendChild(el("div","sub",
      "本机：槽位 "+own.slot+"（"+(own.ip||"")+"）"));
    var f1=el("div","fld");f1.appendChild(el("label",null,"名字"));
    var inp=el("input");inp.type="text";inp.value=own.name;inp.id="d-name";
    f1.appendChild(inp);g.appendChild(f1);
    var f2=el("div","fld");f2.appendChild(el("label",null,"启用"));
    var ck=el("input");ck.type="checkbox";ck.id="d-en";
    ck.checked=own.enabled!==false;
    f2.appendChild(ck);g.appendChild(f2);
    var bts=el("div","btns");
    var b1=el("button","btn","保存修改");
    b1.addEventListener("click",function(){
      post("/device/update",{name:$("d-name").value.trim(),
        enabled:$("d-en").checked})
        .then(function(r){toast(r.j&&r.j.ok?"已保存":
          ((r.j&&r.j.error)||"保存失败"));if(r.j&&r.j.ok)openDev();},
          function(){toast("保存失败")});
    });
    var b0=el("button","btn","取消登记");
    b0.addEventListener("click",function(){
      post("/device/unregister",{}).then(function(r){
        toast(r.j&&r.j.ok?"已取消登记":((r.j&&r.j.error)||"操作失败"));
        if(r.j&&r.j.ok)openDev();
      },function(){toast("操作失败")});
    });
    var b2=el("button","btn","测试上一页");
    b2.addEventListener("click",function(){devTest("prev")});
    var b3=el("button","btn","测试下一页");
    b3.addEventListener("click",function(){devTest("next")});
    bts.appendChild(b1);bts.appendChild(b0);
    bts.appendChild(b2);bts.appendChild(b3);
    g.appendChild(bts);
  }
  var box=$("dev-own");box.textContent="";box.appendChild(g);
  var allbox=$("dev-all");allbox.textContent="";
  if(!all.length)allbox.appendChild(el("div","sub","还没有任何设备登记"));
  for(var j=0;j<all.length;j++){
    var dd=all[j],row=el("div","dv");
    row.appendChild(el("span","no","#"+dd.slot));
    row.appendChild(el("span",null,dd.name+(dd.ip===d.you?"（本机）":"")));
    row.appendChild(el("span","st"+(dd.enabled!==false?" on":""),
      dd.enabled!==false?"启用":"停用"));
    allbox.appendChild(row);
  }
}
"""

_TSTATE_JS = ",".join('%s:"%s"' % (k, v)
                      for k, v in ui_text.FOLLOW.items())

PAGE_BROWSER = (PAGE_COMMON
                .replace("__TSTATE_MAP__", _TSTATE_JS)
                .replace("__PAGE_TYPE__", "browser")
                .replace("__RIGHT_BTN__", BTN_BROWSER)
                .replace("__ACC_IND__", "")
                .replace("__DEV_PANEL__", "")
                .replace("__DEV_JS__", ""))
PAGE_APP = (PAGE_COMMON
            .replace("__TSTATE_MAP__", _TSTATE_JS)
            .replace("__PAGE_TYPE__", "app")
            .replace("__RIGHT_BTN__", BTN_APP)
            .replace("__ACC_IND__",
                     '<span class="ind" id="acc-ind">无障碍…</span>\n'
                     '  <button class="ghost" id="b-acc" style="margin-left:8px">无障碍</button>')
            .replace("__DEV_PANEL__", DEV_PANEL_APP)
            .replace("__DEV_JS__", DEV_JS_APP))

# ---- HTTP 服务 ----

class WebServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr, app, registry, tasker_port, page=PAGE_BROWSER,
                 allowed_hosts=(), auth_token="", auth=None):
        self.app = app
        self.registry = registry
        self.tasker_port = tasker_port      # 函数：取当前翻谱接收端口
        self.page = page
        # 门参数活取（与 tasker_port 同款惯例）：WebRemote 传 auth 回调，
        # 改 authToken/hosts 即刻生效、不重建服务；直构服务（测试/探针）
        # 落到构造快照兜底。回调返回 (allowed_hosts, auth_token)。
        if auth is None:
            hosts = tuple(allowed_hosts or ())
            token = str(auth_token or "")

            def auth():
                return hosts, token
        self.auth = auth
        self._diag_gwin = [0.0, 0]          # /diag 全局限流窗：[窗起点, 窗内包数]
        self._diag_gwin_lock = threading.Lock()
        super().__init__(addr, _Handler)

    def handle_error(self, request, client_address):
        # 平板切后台/刷新会硬断 keep-alive 连接：常态，不刷 stderr
        import sys
        if isinstance(sys.exc_info()[1],
                      (ConnectionError, BrokenPipeError, TimeoutError)):
            return
        super().handle_error(request, client_address)


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "CubeSetlist/1.0"
    # 死连接回收：APP 掉网（Wi-Fi 断开无 FIN）时 handler 线程会永久阻塞在
    # keep-alive 的 readline 上，僵尸线程逐个累积。30 秒无请求即优雅关连接
    # （http.server 对超时自带关连接处理）；活跃 APP/网页每秒轮询，打不到
    # 这个超时。WebServer.handle_error 已静音 TimeoutError。
    timeout = 30

    _cookie = None

    def log_message(self, fmt, *args):
        pass                                # /state 每秒轮询，不能刷 GUI 日志

    # -- 边界校验（Host 白名单 + 可选令牌）--

    def _guard(self, path):
        self._cookie = None
        provided = web_auth.extract_token(
            self.headers, urllib.parse.urlsplit(self.path).query)
        allowed_hosts, auth_token = self.server.auth()
        verdict = web_auth.check_request(
            self.headers.get("Host"),
            allowed_hosts,
            auth_token,
            self.client_address[0], path, provided)
        if verdict == "ok":
            return True
        self.close_connection = True
        if verdict == "host":
            self._json(403, {"error": "Host 不被信任（疑似 DNS 重绑定）"})
        else:
            self._json(401, {"error": "需要配对令牌：用带 ?t= 的链接打开",
                             "needToken": True})
        return False

    def _cookie_from_query(self):
        """页面 URL 带 ?t=<token> 时种 HttpOnly Cookie，后续 fetch 自动带。"""
        token = self.server.auth()[1]
        if not token:
            return
        q = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
        raw = (q.get("t") or q.get("token") or [""])[0]
        if raw and web_auth.token_ok(raw, token):
            self._cookie = "%s=%s; Path=/; Max-Age=31536000; HttpOnly; SameSite=Strict" % (
                web_auth.COOKIE_NAME, urllib.parse.quote(raw, safe=""))

    # -- 应答小工具 --

    def _send(self, code, ctype, data, dispo=None, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        if dispo:
            self.send_header("Content-Disposition", dispo)
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        if self._cookie:
            self.send_header("Set-Cookie", self._cookie)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except (ConnectionError, BrokenPipeError):
            pass                            # 平板切后台轮询断开：常态，不报

    def _json(self, code, obj):
        self._send(code, "application/json; charset=utf-8",
                   json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    # -- 新前端静态托管（/app）--

    def _h_app_asset(self, path):
        """webapp/ 静态文件（新前端壳）。白名单后缀、目录恒定——无穿越面；
        文件缺失回 404 JSON（与既有 API 风格一致）。"""
        rel = path[len("/app"):].lstrip("/") or "index.html"
        if rel not in ("index.html", "app.css", "app.js"):
            self._json(404, {"error": "未知资源"})
            return
        fp = _HERE / "webapp" / rel
        try:
            data = fp.read_bytes()
        except OSError:
            self._json(404, {"error": "新前端文件缺失：%s" % rel})
            return
        ctype = ("text/html; charset=utf-8" if rel.endswith(".html")
                 else "text/css; charset=utf-8" if rel.endswith(".css")
                 else "text/javascript; charset=utf-8")
        # 前端三件套迭代频繁且无版本化 URL：禁缓存，防 WebView2 磁盘缓存
        # 供旧样式（间距返工曾因此实测纹丝不动）
        self._send(200, ctype, data,
                   extra={"Cache-Control": "no-cache"})

    # -- GET --

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        # 兜底与 do_POST 对称：handler 异常回 500 JSON，而非无响应掐断
        # 连接被前端当断连（曾因 /log /points 迭代竞态 RuntimeError 实发）
        try:
            if not self._guard(path):
                return
            self._do_get(path)
        except Exception as e:
            self._json(500, {"error": _err(e)})

    def _do_get(self, path):
        if path == "/":
            self._cookie_from_query()
            self._send(200, "text/html; charset=utf-8",
                       self.server.page.encode("utf-8"))
        elif path == "/app" or path.startswith("/app/"):
            self._cookie_from_query()
            self._h_app_asset(path)
        elif path == "/playlist":
            self._h_playlist()
        elif path == "/points":
            self._h_points()
        elif path == "/log":
            self._h_log()
        elif path == "/vjmap":
            self._h_vjmap()
        elif path == "/settings":
            self._run_on_app(lambda: None,
                             result_fn=self.server.app._settings_get_web)
        elif path == "/mrdeploy":
            f = self._daw_facts()
            kind = f.get("name") or "cubase"
            st = (mr_deploy.s1_status() if kind == "studioone"
                  else mr_deploy.status(f.get("proc_prefix") or "cubase"))
            st["kind"] = kind
            self._json(200, st)
        elif path == "/pedal":
            self._run_on_app(lambda: None,
                             result_fn=self.server.app._pedal_get_web)
        elif path == "/pedal/devices":
            self._run_on_app(lambda: None,
                             result_fn=self.server.app._pedal_devices_web)
        elif path == "/pedal/learn":
            self._run_on_app(lambda: None,
                             result_fn=self.server.app._pedal_learn_poll_web)
        elif path == "/kbd":
            song = self.path.split("?", 1)
            song_key = None
            if len(song) > 1:
                for kv in song[1].split("&"):
                    if kv.startswith("song="):
                        song_key = urllib.parse.unquote(kv[5:])
            self._run_on_app(lambda: None, result_fn=lambda:
                             self.server.app._kbd_get_web(song_key))
        elif path == "/kbd/record":
            # 纯内存读（录制会话快照）：HTTP 线程直出。轮询 300ms 一拍
            # 不再经 Tk 排队（主线程忙时轮询被顺延）
            try:
                self._json(200, self.server.app._kbd_record_poll_web())
            except Exception as e:
                self._json(500, {"error": _err(e)})
        elif path == "/instruments":
            # 乐器插件面（乐器页栏）：声明清单 + 装载错误 + 插件目录。
            # 纯内存快照，HTTP 线程直出（不碰 Tk）
            app = self.server.app
            defs = getattr(app, "_inst_defs", None)
            self._json(200, {"defs": defs() if defs else [],
                             "errors": list(getattr(app, "_inst_errors",
                                                    []) or []),
                             "dir": str(instruments.user_dir())})
        elif path == "/state":
            snap = getattr(self.server.app, "_web_snap", None) or {}
            self._json(200, snap)
        elif path == "/devices":
            self._json(200, {"devices": self.server.registry.snapshot(),
                             "you": self.client_address[0]})
        elif path == "/favicon.ico":
            self._send(200, "image/png", _icon_bytes("fav"))
        elif path == "/apple-touch-icon.png":
            self._send(200, "image/png", _icon_bytes("touch"))
        elif path == "/app.apk":
            apk = _apk_file()
            if apk is None:
                self._json(404, {"error": "APK 未找到（先在 mobile/ 跑 "
                                          "gradlew assembleRelease 并拷贝）"})
                return
            self._send(200, "application/vnd.android.package-archive", apk,
                       dispo="attachment; filename=CubeRemote.apk")
        else:
            self._json(404, {"error": "未知路径"})

    # -- POST --

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if not self._guard(path):
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length > (1 << 20):
            # 超 1MB：明确回 413 并关连接——静默截断会让剩余字节被 keep-alive
            # 当作下一个请求解析，造成会话错乱
            self._json(413, {"error": "请求体超限（>1MB）"})
            self.close_connection = True
            return
        try:
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self._json(400, {"error": "请求体不是合法 JSON"})
            return
        ip = self.client_address[0]
        # CSRF 门：浏览器对 POST 恒发 Origin——同源页（本服务加载的桌面/
        # 平板/APP 页面）与 Host 一致即放行，跨站「简单请求」（text/plain
        # 免预检）为攻击者域，拒。无 Origin=非浏览器客户端（curl/探针/
        # APP 原生转发），放行。
        if _cross_origin(self.headers.get("Origin"), self.headers.get("Host")):
            self._json(403, {"error": "跨站请求被拒绝"})
            return
        try:
            for fn, p in ((self._h_cmd, "/cmd"),
                          (self._h_claim, "/device/claim"),
                          (self._h_update, "/device/update"),
                          (self._h_unregister, "/device/unregister"),
                          (self._h_test, "/device/test"),
                          (self._h_diag, "/diag"),
                          (self._h_pedal, "/pedal/event"),
                          (self._h_plcmd, "/plcmd"),
                          (self._h_plexport, "/plexport"),
                          (self._h_plimport, "/plimport"),
                          (self._h_ptcmd, "/ptcmd"),
                          (self._h_settings_set, "/settings"),
                          (self._h_mrdeploy, "/mrdeploy"),
                          (self._h_pickdir, "/pickdir"),
                          (self._h_pedal_set, "/pedalset"),
                          (self._h_pedal_learn, "/pedal/learn"),
                          (self._h_pedal_mute, "/pedal/mute"),
                          (self._h_exit, "/exit"),
                          (self._h_restart, "/restart"),
                          (self._h_kbd_set, "/kbdset"),
                          (self._h_kbd_test, "/kbdtest"),
                          (self._h_kbd_record, "/kbdrecord"),
                          (self._h_checkpath, "/checkpath"),
                          (self._h_slot_set, "/slotset"),
                          (self._h_plugin_import, "/plugins/import"),
                          (self._h_plugin_delete, "/plugins/delete"),
                          (self._h_vjloop, "/vjloop"),
                          (self._h_vjshow, "/vjshow"),
                          (self._h_shift, "/shift")):
                if path == p:
                    fn(body, ip)
                    return
            self._json(404, {"error": "未知路径"})
        except Exception as e:
            self._json(500, {"error": _err(e)})

    # -- 新前端（/app）数据与命令端点 --

    def _h_vjmap(self):
        """VJ 音符 ↔ 视频对应表：NOTE_MAP 固定规则（音符 N → N-71.mp4，
        102=熄屏）+ 视频库实际文件宽松匹配（精确 basename 或「编号+空格」
        前缀）。只读快照，无 App 状态，HTTP 线程直出。"""
        app = self.server.app
        import re as _re
        ctl = getattr(app, "ctl", None)
        root = (ctl.cfg.get("videoRoot", "") if ctl is not None else "") or ""
        files = (obs_ctrl.scan_videos(root)
                 if root and os.path.isdir(root) else [])
        by_base, by_num = {}, {}
        for rel in files:
            b = os.path.basename(rel)
            by_base.setdefault(b, rel)
            m = _re.match(r"(\d+)\s", b)
            if m:
                by_num.setdefault(m.group(1), rel)
        rows = []
        pre_file = os.path.basename(str(ctl.hidden_file() or "")) \
            if ctl else ""
        m_pre = _re.match(r"(\d+)", pre_file)
        pre_slot = str(int(m_pre.group(1))) if m_pre else None
        # 紫框子态：装载中/首帧就绪可区分（复查缺口 #6）。只对预载目标
        # 探一次（内部 1s 节流缓存），其余行零 RPC
        pre_ready = bool(pre_slot and ctl is not None
                         and getattr(ctl, "preload_ready",
                                     lambda: False)())
        for n in range(72, 103):
            f = __import__("midi_bridge").NOTE_MAP[n]
            nm = kbd_auto.note_name(n)
            if f is None:
                rows.append({"note": n, "name": nm, "file": "熄屏",
                             "blackout": True, "hit": None, "loop": False,
                             "default": False, "preloaded": False,
                             "ready": False})
                continue
            base = os.path.basename(f)
            num = _re.match(r"(\d+)", base)
            hit = by_base.get(base) or (by_num.get(num.group(1))
                                        if num else None)
            slot = num.group(1) if num else None
            is_loop = bool(ctl.loop_for(f)) if ctl else False
            rows.append({"note": n, "name": nm, "file": hit or base,
                         "blackout": False, "hit": hit,
                         "loop": is_loop,
                         # 两标记并存=手改配置：运行期表现为纯循环（永不
                         # ENDED、回落不触发），徽标按真实语义归一（审计
                         # A-P2-8）
                         "default": (not is_loop
                                     and (bool(ctl.default_for(f))
                                          if ctl else False)),
                         "preloaded": slot is not None and slot == pre_slot,
                         "ready": (slot is not None and slot == pre_slot
                                   and pre_ready)})
        self._json(200, {"videoRoot": root, "files": len(files),
                         "rows": rows})

    def _h_vjloop(self, body, _ip):
        """VJ 槽位三态（webapp 格子点击）：note 72..101（102=熄屏无循环
        语义，拒绝）、mode=off/loop/default；执行在 Tk 线程（含落盘与热
        应用）。"""
        app = self.server.app
        note, mode = body.get("note"), body.get("mode")
        if not isinstance(note, int) or not 72 <= note <= 101 \
                or mode not in ("off", "loop", "default"):
            self._json(400, {"error": "参数应为 note(72..101) 与 "
                                      "mode(off/loop/default)"})
            return
        self._run_on_app(lambda: app._set_video_mode(note, mode))

    def _h_vjshow(self, body, _ip):
        """VJ 格「强显」按钮：note 72..101（102=熄屏无视频，拒绝）；
        服务端按 NOTE_MAP 映射目标（不接受客户端路径），校验与入队走
        Tk 线程（只投 note_handler worker，不在主线程做 OBS 网络）。"""
        app = self.server.app
        note = body.get("note")
        if not isinstance(note, int) or not 72 <= note <= 101:
            self._json(400, {"error": "参数应为 note(72..101)"})
            return
        self._run_on_app(lambda: app._vj_force_show(note))

    def _h_shift(self, body, _ip):
        """乐器页移调卡点击：inst=乐器插件 id（juno/ax/导入插件），
        delta=±1 半音/±12 八度步进，0=归零；执行在 Tk 线程。"""
        app = self.server.app
        inst, delta = body.get("inst"), body.get("delta")
        insts = getattr(app, "insts", None) or {}
        # bool 是 int 子类：True 会被当成 1 步进，显式拒
        if not isinstance(inst, str) or inst not in insts \
                or isinstance(delta, bool) \
                or not isinstance(delta, int) \
                or delta not in (-12, -1, 0, 1, 12):
            self._json(400, {"error": "参数应为 inst(已装载乐器) 与 "
                                      "delta(-12/-1/0/1/12)"})
            return
        self._run_on_app(lambda: app._shift_step(inst, delta))

    def _h_playlist(self):
        """编排页全量：素材库视图（启用定位点的工程已展开为点条目）+
        播放列表解析视图 + 当前指针。只读快照（GIL 原子性足够，与 /state
        同一容错语义）。durSec/durSrc 供前端时长三态着色（自动绿/手动黄/
        未知红，定位点=段长）。"""
        app = self.server.app
        resolve = getattr(app, "_resolve_entry", None)
        if resolve is None:
            self._json(403, {"error": "无编排遥控"})
            return
        durations = getattr(app, "durations", {})
        dur_src = getattr(app, "dur_src", {})

        def dur_info(key, point):
            if point is not None:
                return cpr_meta.safe_dur(point["end"] - point["start"]), "pt"
            d = cpr_meta.safe_dur(durations.get(key))
            if not d:
                return 0.0, "unknown"
            return d, "manual" if dur_src.get(key) == "manual" else "auto"

        def view(key, name, beh=""):
            e = resolve(key)
            p = e["point"] if e else None
            if e is None:
                return {"key": key, "name": name or key.split("/")[-1],
                        "dur": "", "durSec": 0.0, "durSrc": "unknown",
                        "pt": False, "beh": ""}
            sec, src = dur_info(key, p)
            return {"key": key, "name": e["display"], "dur": _fmt_dur(sec),
                    "durSec": sec, "durSrc": src, "pt": p is not None,
                    "beh": beh}

        lib, pl = [], []
        for _ in range(3):    # 迭代中 Tk 线程重建列表 → RuntimeError；重取（与 /log 同款）
            try:
                end_beh = getattr(app, "end_beh", []) or []
                for s in getattr(app, "_lib_view", list)():
                    v = view(s["key"], s["name"])
                    v["team"] = s["team"]
                    lib.append(v)
                pl = []
                for i, k in enumerate(app.pl_keys):
                    b = end_beh[i] if i < len(end_beh) else ""
                    pl.append(view(k, None, b))
                break
            except RuntimeError:
                lib, pl = [], []
                continue
        self._json(200, {"lib": lib, "pl": pl, "cur": app.cur})

    def _h_points(self):
        """定位点定义：全部工程的 sidecar 数据 + 启用态。"""
        app = self.server.app
        pts = getattr(app, "points", None)
        if pts is None:
            self._json(403, {"error": "无定位点"})
            return
        out = {}
        for _ in range(3):    # 迭代中 Tk 线程重建 dict → RuntimeError；重取（与 /log 同款）
            try:
                out = {}
                for key, data in pts.items():
                    song = app.by_key.get(key)
                    out[key] = {"name": song["name"] if song else key,
                                "enabled": bool(data["enabled"]),
                                # 出口防御：内存毒化值（NaN/Infinity）不得进 JSON
                                "points": [{"id": p["id"], "name": p["name"],
                                            "start": cpr_meta.safe_dur(p["start"]),
                                            "end": cpr_meta.safe_dur(p["end"])}
                                           for p in data["points"]]}
                break
            except RuntimeError:
                continue
        self._json(200, {"projects": out,
                         # 定位点能力位：仅 Cubase 支持；MMC 输出口就绪与否
                         "cubase": bool(getattr(
                             app.facts, "get", lambda *_: None)("name")
                             == "cubase") if getattr(app, "facts", None)
                         else False,
                         "mmcReady": getattr(app, "mmc_out", None)
                         is not None})

    def _h_log(self):
        """日志环形缓冲（App 主线程 q 消费处追加，含产生端定级 lv；
        lenient 兼容无级别的旧元组）。"""
        app = self.server.app
        ring = getattr(app, "log_ring", None)
        if ring is None:
            self._json(403, {"error": "无日志"})
            return
        lines = None
        for _ in range(3):    # 迭代中 Tk 线程 append → RuntimeError；重取
            try:
                lines = [{"t": it[0], "msg": it[1],
                          "lv": it[2] if len(it) > 2 else ""} for it in ring]
                break
            except RuntimeError:
                continue
        self._json(200, {"lines": lines or []})

    def _run_on_app(self, fn, result_fn=None, timeout=8.0):
        """经 calls 投递主线程执行并同步取回结果：result_fn=None 时 fn 的
        返回值即语义（None=成功 → {ok:true}；str=错误 → 400）；给了
        result_fn 则其返回值作为 JSON 200 载荷（GET 型数据端点）。
        timeout 可调（目录选择等交互型端点给长窗）。"""
        app = self.server.app
        done = threading.Event()
        box = {}

        def job():
            try:
                box["r"] = result_fn() if result_fn is not None else fn()
            except Exception as e:
                box["err"] = _err(e)
            done.set()

        app.calls.put(job)
        if not done.wait(timeout):
            self._json(504, {"error": "主线程响应超时"})
            return
        if "err" in box:
            self._json(400, {"error": box["err"]})
            return
        if result_fn is not None:
            self._json(200, box.get("r") or {})
            return
        r = box.get("r")
        if r:
            self._json(400, {"error": r})
        else:
            self._ok()

    def _h_plcmd(self, body, _ip):
        app = self.server.app
        self._run_on_app(lambda: app._pl_cmd_web(
            str(body.get("op") or ""), str(body.get("key") or ""),
            body.get("payload") or {}))

    def _h_plexport(self, body, ip):
        """/plexport：歌单导出（Tk 主线程弹保存对话框，阻塞至用户操作，
        长超时窗）；仅限本机 loopback（与 /pickdir 同门）。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        fn = getattr(app, "_pl_export_web", None)
        if fn is None:
            self._json(403, {"error": "当前宿主不支持歌单导出"})
            return
        self._run_on_app(lambda: None, result_fn=fn, timeout=180.0)

    def _h_plimport(self, body, ip):
        """/plimport：歌单导入（Tk 主线程弹选择框）；仅限本机 loopback。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        fn = getattr(app, "_pl_import_web", None)
        if fn is None:
            self._json(403, {"error": "当前宿主不支持歌单导入"})
            return
        self._run_on_app(lambda: None, result_fn=fn, timeout=180.0)

    def _h_ptcmd(self, body, _ip):
        app = self.server.app
        op = str(body.get("op") or "")
        key = str(body.get("key") or "")
        # add/toggle 的默认结束点要整工程解析（网络盘秒级）：在 HTTP 线程
        # 预取（纯文件读取不碰 Tk，慢只慢本请求），Tk 线程只收现成值
        span = None
        if op in ("add", "toggle"):
            try:
                span = app.span_for(key)
            except Exception:
                span = None    # 预取失败回退主线程现读（旧行为）
        self._run_on_app(lambda: app._points_cmd_web(
            op, key, body.get("payload") or {}, span=span))

    def _h_settings_set(self, body, _ip):
        self._run_on_app(lambda: self.server.app._settings_apply_web(body))

    def _daw_facts(self):
        """生效底座 facts（mr_deploy 快照用；无 facts 视为 cubase）。"""
        return getattr(self.server.app, "facts", {}) or {}

    def _h_mrdeploy(self, body, _ip):
        """直控部署动作（双底座）：{action:"deploy"|"port"}，deploy 按底座
        kind 分派到 Cubase driver / S1 控制器脚本。mr_deploy 无 App 状态
        依赖，HTTP 线程直出（立口重启 loopMIDI ~5s，不冻结 UI）；改系统态
        （写文件/重启进程）照 /pickdir 同门=仅限本机。"""
        if not self.client_address[0].startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        action = str(body.get("action") or "")
        if action == "deploy":
            msg = (mr_deploy.deploy_s1_driver()
                   if self._daw_facts().get("name") == "studioone"
                   else mr_deploy.deploy_driver())
        elif action == "port":
            msg = mr_deploy.create_port()
        else:
            self._json(400, {"error": "未知 action"})
            return
        f = self._daw_facts()
        kind = f.get("name") or "cubase"
        self._json(200, {"msg": msg,
                         "status": (mr_deploy.s1_status()
                                    if kind == "studioone"
                                    else mr_deploy.status(
                                        f.get("proc_prefix") or "cubase"))})

    def _h_pickdir(self, body, ip):
        """目录/文件选择：原生对话框在 Tk 主线程弹出（阻塞至用户选择/取消，
        长超时窗）——LAN 侧触发=远程冻结整套 UI+骚扰现场操作员，仅限本机
        loopback（与 /checkpath、/exit 同门）。body.kind="file"
        走文件选择（如 Cubase 程序）。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        kind = str(body.get("kind") or "")
        if kind == "file":
            fn = getattr(app, "_pickfile_web", None)
            if fn is None:
                self._json(403, {"error": "当前宿主不支持文件选择"})
                return
        elif kind == "py":
            fn = getattr(app, "_pickplugin_web", None)
            if fn is None:
                self._json(403, {"error": "当前宿主不支持插件导入"})
                return
        else:
            fn = getattr(app, "_pickdir_web", None)
            if fn is None:
                self._json(403, {"error": "当前宿主不支持目录选择"})
                return
        self._run_on_app(lambda: None, result_fn=fn, timeout=180.0)

    def _h_plugin_import(self, body, ip):
        """导入乐器插件：把 .py 复制进插件目录并热重载。安装代码=高权
        动作，仅限本机 loopback（与 /pickdir、/exit 同门）。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        fn = getattr(app, "_plugin_import_web", None)
        if fn is None:
            self._json(403, {"error": "当前宿主不支持插件导入"})
            return
        self._run_on_app(lambda: fn(body.get("path")), timeout=30.0)

    def _h_plugin_delete(self, body, ip):
        """删除乐器插件文件（仅插件目录内，目录外拒绝）：与导入同门。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        fn = getattr(app, "_plugin_delete_web", None)
        if fn is None:
            self._json(403, {"error": "当前宿主不支持插件删除"})
            return
        self._run_on_app(lambda: fn(body.get("id")), timeout=30.0)

    def _h_pedal_set(self, body, _ip):
        self._run_on_app(lambda: self.server.app._pedal_apply_web(body))

    def _h_pedal_learn(self, body, _ip):
        if body.get("cancel"):   # 再点学习中的行/离页收口（前端取消通道）
            self._run_on_app(
                lambda: self.server.app._pedal_learn_cancel_web())
            return
        self._run_on_app(lambda: self.server.app._pedal_learn_start_web(
            str(body.get("action") or "")))

    def _h_pedal_mute(self, body, _ip):
        self._run_on_app(lambda: self.server.app._pedal_mute_web(
            bool(body.get("on"))))

    def _h_kbd_set(self, body, _ip):
        self._run_on_app(lambda: self.server.app._kbd_apply_web(body))

    def _def_inst(self, app, body):
        """载荷缺 inst：取注册表首个乐器（前端恒带；兼容旧客户端）。
        非字符串 id 一律回报空串（下游 400 未知乐器），不得静默落到首件。"""
        inst = body.get("inst")
        if isinstance(inst, str) and inst:
            return inst
        if inst not in (None, ""):
            return ""
        insts = getattr(app, "insts", None) or {}
        return next(iter(insts), "")

    def _h_kbd_test(self, body, _ip):
        note = body.get("note")
        if isinstance(note, bool) or not isinstance(note, int):
            self._json(400, {"error": "note 应为整数"})
            return
        app = self.server.app
        self._run_on_app(lambda: app._kbd_test_web(
            self._def_inst(app, body), note,
            song_key=body.get("songKey") or None))

    def _h_slot_set(self, body, _ip):
        app = self.server.app
        self._run_on_app(lambda: app._slots_save_web(
            self._def_inst(app, body), body.get("slots") or {},
            song_key=body.get("songKey") or None))

    def _h_checkpath(self, body, ip):
        """路径存在性探测（设置页即时校验）：仅限本机 loopback——目录
        存在性属主机信息，LAN 平板不得探测。"""
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        path = body.get("path")
        if not isinstance(path, str) or not path.strip():
            self._json(400, {"error": "path 必填"})
            return
        import os as _os
        self._json(200, {"ok": True, "exists": _os.path.exists(path),
                         "isdir": _os.path.isdir(path)})

    def _h_exit(self, _body, ip):
        """退出程序（侧栏退出钮）：仅限本机 loopback——LAN 平板不得遥控
        关闭电脑端。走 Tk 主线程 _on_exit（含退出确认弹窗与收尾链）。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        app.calls.put(app._on_exit)
        self._ok()

    def _h_restart(self, _body, ip):
        """重启程序（设置页底座切换生效钮）：仅限本机 loopback，与 /exit
        同门。走 Tk 主线程 _restart：拉起 --wait-parent 继任实例+标准退出链。"""
        app = self.server.app
        if not ip.startswith("127."):
            self._json(403, {"error": "仅限本机操作"})
            return
        app.calls.put(app._restart)
        self._ok()

    def _h_kbd_record(self, body, _ip):
        """录制（琴上捕获）：POST 启动/停止（stop=true 关口保留最后值）。
        不走 Tk 线程：midiInOpen 在设备未连/口被占时实测阻塞 3s+（run_io
        超时窗），旧路把整个主线程（走带轮询/界面）一起冻住；这里在 HTTP
        线程等，前端录制定格态不受影响。"""
        app = self.server.app
        try:
            r = app._kbd_record_web(
                self._def_inst(app, body), stop=bool(body.get("stop")))
        except Exception as e:
            self._json(400, {"error": _err(e)})
            return
        if r:
            self._json(400, {"error": r})
        else:
            self._ok()

    def _h_pedal(self, body, ip):
        """平板转发的踩钉事件包（远程踩钉冗余路）：有线踏板接平板 → APP
        捕获 → HTTP → 注入本地踩钉桥。信任级别与 /cmd 相同（热点内网），
        但本端点注入的是「按键」而非页面命令，加私网来源门——PC 若误接
        场馆/酒店共用 WiFi，LAN 任意主机不得注入走带动作。开关默认关
        （踩钉控制页勾选），关闭时回 403——转发端识别后停发。"""
        app = self.server.app
        if not _is_private_ip(ip):
            self._json(403, {"error": "仅限私网来源"})
            return
        if not getattr(app, "pedal_remote_enabled", False):
            self._json(403, {"error": "电脑端未开启平板转发"})
            return
        # 全局限流兜底（per-device 桶可被设备名轮换绕过）：40 包/秒。
        # 置于结构校验之前——LAN 垃圾包风暴同样受窗约束。非原子读改写
        # 由 _pedal_gwin_lock 串行（HTTP handler 线程池并发）
        now = time.monotonic()
        gwin = app._pedal_gwin
        with app._pedal_gwin_lock:
            if now - gwin[0] >= 1.0:
                gwin[0], gwin[1] = now, 1
            else:
                gwin[1] += 1
                if gwin[1] > 40:
                    self._json(429, {"error": "包率超限"})
                    return
        device = body.get("device")
        if not isinstance(device, str) or not device or len(device) > 64:
            device = "remote"
        seq = body.get("seq")
        if isinstance(seq, bool) or not isinstance(seq, int):
            self._json(400, {"error": "seq 非法"})
            return
        events = None
        if not body.get("hb"):
            events = body.get("events")
            if not isinstance(events, list) or not events or len(events) > 32:
                self._json(400, {"error": "events 为空或超长"})
                return
            for e in events:
                if not isinstance(e, dict) \
                        or isinstance(e.get("vk"), bool) \
                        or not isinstance(e.get("vk"), int) \
                        or not isinstance(e.get("down"), bool):
                    self._json(400, {"error": "事件结构非法"})
                    return
                dt = e.get("dt", 0)
                if isinstance(dt, bool) or not isinstance(dt, int) \
                        or not 0 <= dt <= 5000:
                    self._json(400, {"error": "dt 非法"})
                    return
            et = body.get("et", 0)
            # et=SystemClock.uptimeMillis（Java long，无上界）：上界取 JSON
            # 安全整数 2^53——收紧到 2^31 会把累计醒时超 24.8 天的平板全部
            # 拒之门外（每脚 400 静默丢弃而心跳照常 200=链路绿灯踩钉全灭）
            if isinstance(et, bool) or not isinstance(et, int) \
                    or not 0 <= et <= 2 ** 53:
                self._json(400, {"error": "et 非法"})
                return
        # 会话去重：键=(device, sid)。sid 为 APP 每进程随机生成——同进程内
        # 单 worker 串行发送，同包重发 seq 必相等（幂等确认）；进程重启 sid
        # 更换即新会话，seq 归 1 不会被旧基准误吞（演出中途 APP 崩溃重启的
        # 第一脚往往是救场动作，绝不能丢）。席位：device ≤32、每 device 的
        # sid ≤4（淘汰最旧会话）——防未知设备名/轮换 sid 刷爆去重表
        sid = body.get("sid")
        if not isinstance(sid, str) or len(sid) > 32:
            sid = ""
        key = (device, sid)
        # 去重/限流读改写在并发线程池下串行；getattr 兜底防测试替身缺锁
        import contextlib
        _lk = getattr(app, "_pedal_dedup_lock", None)
        with (_lk if _lk is not None else contextlib.nullcontext()):
            if key not in app._pedal_seq:
                devs = [k for k in app._pedal_seq if k[0] == device]
                if not devs and len({k[0] for k in app._pedal_seq}) >= 32:
                    self._json(429, {"error": "设备数超限"})
                    return
                if len(devs) >= 4:
                    del app._pedal_seq[devs[0]]     # dict 保序：最旧会话先出
            last = app._pedal_seq.get(key)
            if last is not None and seq == last:
                # dup 查在 per-device 限流之前（刻意）：已送达包的重试拿到
                # 即时幂等 ack，不耗限流窗；dup 不触碰任何状态
                self._ok(dup=True)
                return
            if now - app._pedal_rate.get(device, 0.0) < 0.02:
                self._json(429, {"error": "包率超限"})
                return
            if device not in app._pedal_rate \
                    and len(app._pedal_rate) >= 32:
                del app._pedal_rate[next(iter(app._pedal_rate))]
            app._pedal_rate[device] = now
            app._pedal_seq[key] = seq
        # 注入抛异常（→ dispatcher 500）同样回滚 seq：重试不被 dup 吞
        try:
            r = app.pedal_remote_inject(
                {"hb": True} if events is None else
                {"device": device, "events": events, "et": body.get("et", 0)})
        except Exception:
            if _lk is not None:
                with _lk:
                    app._pedal_seq.pop(key, None)
            else:
                app._pedal_seq.pop(key, None)
            raise
        if not r.get("ok"):
            # 注入失败不烧 seq：回滚记录，客户端同 seq 重试可再次注入
            # （否则重试被 dup 收下=该批按键永久丢失）
            app._pedal_seq.pop(key, None)
            self._json(503, {"error": r.get("error", "注入失败")})
            return
        self._ok(**{k: v for k, v in r.items() if k != "ok"})

    def _ok(self, **kw):
        self._json(200, dict(ok=True, **kw))

    def _h_cmd(self, body, _ip):
        app = self.server.app
        action = body.get("action")
        # 全停永远可用（切换卡住时的安全阀），其余动作切换中禁用（设计第四节）
        if action == "panic":
            app.urgent(app._panic)   # 紧急通道：停摆积压恢复后全停插队
        elif getattr(app, "_web_snap", {}).get("busy"):
            self._json(409, {"error": "切换中，稍候再操作"})
            return
        elif action in ("play", "pause", "resume", "rewind"):
            app.calls.put(lambda a=action: app._transport(a))
        elif action == "next":
            app.calls.put(app._next)
        elif action == "prev":
            app.calls.put(app._prev)
        elif action == "switch":
            i = body.get("index")
            # key 优先：按 key 定向（红队 P0：多端重排后下标漂移错切歌）。
            # key→下标必须留到主线程执行时刻解析（结论攻击实证：HTTP 线程
            # 解完再入队=TOCTOU——队列里排在前面的 remove/move 会先改表，
            # 陈旧下标切到邻曲且服务端照样回 ok）。key 不在列表=已移除，
            # 拒发让前端提示；执行时刻再消失=静默跳过（列表已是最新态）
            key = body.get("key")
            if isinstance(key, str) and key:
                if key not in app.pl_keys:
                    self._json(400, {"error": "该曲目已不在播放列表"})
                    return
                # ValueError 兜底：后台重扫线程重建 pl_keys 的瞬间，in
                # 判断已过而 index 抛错时静默跳过，不打穿排空循环
                def _go(k=key):
                    try:
                        app._switch(app.pl_keys.index(k), "手动")
                        return True
                    except ValueError:
                        return False
                app.calls.put(_go)
                self._ok()
                return
            if not isinstance(i, int) or isinstance(i, bool) \
                    or not 0 <= i < len(app.pl_keys):
                self._json(400, {"error": "index 越界"})
                return
            app.calls.put(lambda i=i: app._switch(i, "手动"))
        else:
            self._json(400, {"error": "未知 action"})
            return
        self._ok()

    def _h_claim(self, body, ip):
        screen = body.get("screen") or {}
        try:
            screen = {"w": int(screen["w"]), "h": int(screen["h"])}
        except (KeyError, TypeError, ValueError):
            screen = None
        slot = body.get("slot")
        if isinstance(slot, bool) or not isinstance(slot, int):
            slot = None
        dev, err = self.server.registry.claim(
            ip, slot=slot, name=body.get("name"), screen=screen)
        if err:
            self._json(400, {"error": err})
            return
        self._ok(device=dev)

    def _h_update(self, body, ip):
        dev, err = self.server.registry.update(
            ip, name=body.get("name"), enabled=body.get("enabled"))
        if err:
            self._json(400, {"error": err})
            return
        self._ok(device=dev)

    def _h_unregister(self, body, ip):
        dev, err = self.server.registry.unregister(ip)
        if err:
            self._json(400, {"error": err})
            return
        self._ok(device=dev)

    def _h_diag(self, body, ip):
        """APP 侧诊断回传：把翻谱推送处理时的内部状态直接打进电脑日志。
        写的是主线程消费队列（无界），加私网来源门 + 全局限流窗——误接
        公共 WiFi 时 LAN 任意主机（含同网段）不得灌日志。"""
        if not valid_push_ip(ip):   # 含环回；公网/链路本地拒
            self._json(403, {"error": "仅限私网来源"})
            return
        # 全局限流（与 /pedal/event 同窗构架）：diag 合法量极小，20/s 足够
        now = time.monotonic()
        gwin = self.server._diag_gwin
        with self.server._diag_gwin_lock:
            if now - gwin[0] >= 1.0:
                gwin[0], gwin[1] = now, 1
            else:
                gwin[1] += 1
                if gwin[1] > 20:
                    self._json(429, {"error": "包率超限"})
                    return
        msg = str(body.get("msg") or "")[:500]
        if msg:
            self.server.app.q.put("APP 诊断：%s" % msg)
        self._ok()

    def _h_test(self, body, ip):
        dir_ = body.get("dir")
        if dir_ not in ("prev", "next"):
            self._json(400, {"error": "dir 只能是 prev 或 next"})
            return
        dev = self.server.registry.by_ip(ip)
        if dev is None:
            self._json(400, {"error": "本机尚未认领设备"})
            return
        push_async(dev, dir_, self.server.tasker_port(),
                   self.server.app.q.put, test=True)
        self._ok()


# ---- 生命周期管理（App 持有一个实例） ----

_ATTR = {"enabled": "enabled", "serverPort": "server_port",
         "appPort": "app_port",
         "taskerPort": "tasker_port", "midiIn": "midi_hint",
         "mode": "mode", "ip": "lan_ip",
         "authToken": "auth_token", "hosts": "allowed_hosts",
         "turnSilenceMs": "turn_silence_ms"}


class WebRemote:
    """遥控栈：网络（热点自动开关 / lan 现有局域网）→ HTTP 服务 → 翻谱
    MIDI 监听。设置页保存/程序启动时 apply()；总开关关=服务+端口停（热点
    按所有权决定关不关）。apply 总在后台线程跑（热点/网卡 PowerShell 调用
    要数秒），锁保证同一时刻只做一份。"""

    def __init__(self, app, cfg):
        self.app = app
        self.enabled = bool(cfg.get("enabled"))
        self.mode = "lan" if cfg.get("mode") == "lan" else "hotspot"
        self.lan_ip = str(cfg.get("ip") or "")
        self.server_port = _port(cfg.get("serverPort"), 8765)
        self.app_port = _port(cfg.get("appPort"), 8767)
        self.tasker_port = _port(cfg.get("taskerPort"), 8766)
        self.midi_hint = str(cfg.get("midiIn") or "")
        self.auth_token = str(cfg.get("authToken") or "")
        self.allowed_hosts = tuple(cfg.get("hosts") or ())
        self.turn_silence_ms = parse_silence_ms(cfg.get("turnSilenceMs"))
        self.registry = DeviceRegistry(cfg.get("devices") or [], app.q.put)
        self.registry.on_change = self._persist
        self.server = None
        self.app_server = None
        self.midi_port = None
        self.hub = None
        self.hotspot_owner = False       # 热点是否本程序开的（退出时决定关不关）
        self._lock = threading.Lock()

    _auth_token = ""

    @property
    def auth_token(self):
        """配对令牌（唯一写口=本属性）：setter 同步 _turn_token 镜像，
        /turn 推送体与 HTTP 门随改随热。"""
        return self._auth_token

    @auth_token.setter
    def auth_token(self, value):
        self._auth_token = str(value or "")
        global _turn_token
        _turn_token = self._auth_token

    def _auth_snapshot(self):
        """HTTP 门参数活取（服务持有本回调，逐请求读现值——与
        tasker_port 活引用同惯例，改令牌不重建服务不断连接）。"""
        return self.allowed_hosts, self.auth_token

    def _report(self, msg):
        self.app.q.put(msg)

    def _score_midi(self):
        """谱面服务器是否需要翻谱口：它没有自己的 MIDI 输入，启动音符经
        本模块的翻谱口到达（score_server.py 信号链）。启用态独立于「移动
        端遥控」总开关——只开谱面服务器是合法配置。"""
        ss = getattr(self.app, "score_server", None)
        return ss is not None and bool(getattr(ss, "active", False))

    def _midi_needed(self):
        return self.enabled or self._score_midi()

    def _start_midi_only(self, why):
        """网络服务起不来/未就绪时仍保住翻谱口：谱面服务器的启动音符与
        翻谱命令都只有这一个 MIDI 入口，网络问题不该连坐（真机 12-04
        13:01 LAN 多网卡早退后 5 秒静默真空）。"""
        if self._midi_needed():
            self._report("%s：翻谱口独立监听" % why)
            if self.midi_port is None:
                self._start_midi()

    def _persist(self):
        # 注册表变更来自 HTTP 线程：回 Tk 主线程写 config（保证单写者）
        self.app.calls.put(self.app._persist_web_remote)

    def startup(self):
        """程序启动（后台线程）：按总开关决定整套起不起。"""
        self.apply()

    def apply(self, **fields):
        with self._lock:
            for k, v in fields.items():
                if v is not None and k in _ATTR:
                    setattr(self, _ATTR[k], v)
            # 纯门参数变更走活引用已即时生效，服务在跑就免整套重建
            # （令牌轮换不断连接、不触发热点 PS 探测）
            if (fields and set(fields) <= {"authToken", "hosts"}
                    and (self.server is not None
                         or self.app_server is not None)):
                return
            self._rebuild()

    def shutdown(self):
        """退出收尾（后台线程）：停服务/翻谱口，按所有权关热点。"""
        with self._lock:
            self._stop_server()
            self._stop_midi()
            self._hotspot_off()

    # -- 内部：_rebuild 起止整套；各 _stop 幂等 --

    def _rebuild(self):
        self._stop_server()
        self._stop_midi()
        # 网络探测/热点开关是几十秒的 PowerShell 级慢操作（热点 60s/关
        # 热点 30s）：翻谱口先护住再动网络，探测期间 D2 照样能进来；正常
        # 路径后面的 _start_midi 幂等确认
        if self._midi_needed():
            self._start_midi()
        if not self.enabled:
            self._hotspot_off()
            self._report("移动端遥控已停用：谱面服务器单独监听翻谱口"
                         if self._midi_needed() else "移动端遥控已停用")
            return
        if self.mode == "lan":
            self._rebuild_lan()
            return
        self._report("移动端遥控：开启热点…")
        st = hotspot.ensure_on()
        if not st.get("ok"):
            self._report("移动端遥控不可用：%s" % st.get("err", "未知错误"))
            self._start_midi_only("网络服务不可用")
            return
        self.hotspot_owner = not st.get("was_on", False)
        ip = st.get("ip")
        self._report("热点已开：%s%s" % (
            st.get("ssid") or "无 SSID",
            "，本机 IP %s" % ip if ip else "，未取到本机热点 IP"))
        if not ip:
            self._report("网页服务未启动：没有热点网卡 IP")
            self._start_midi_only("网络服务不可用")
            return
        self._start_server(ip)
        self._start_midi()

    def _rebuild_lan(self):
        """lan 模式：不碰热点，服务绑本机现有局域网网卡 IP（路由器组网；
        手动开过热点时其网卡 IP 同在候选里——本模式语义即「用现有网络」）。
        地址选取确定性不瞎猜：显式配置>唯一候选自动>多候选待选>无候选降级。"""
        self._hotspot_off()     # 模式切走：此前本程序开的热点不再服务，收掉
        self.hotspot_owner = False
        infos = [(ip, name) for ip, name in hotspot.lan_ips()
                 if valid_push_ip(ip) and not ip.startswith("127.")]
        cands = [ip for ip, _name in infos]
        ip = self.lan_ip if self.lan_ip in cands else ""
        if not ip and self.lan_ip:
            self._report("配置的服务地址 %s 本机已不存在，改按候选选取"
                         % self.lan_ip)
        if not ip:
            if len(cands) == 1:
                ip = cands[0]
            elif cands:
                self._report("网页服务未启动：本机有多个局域网网卡 %s，"
                             "在设置页「服务网卡」指定一个"
                             % "、".join("%s %s" % (name, i)
                                         for i, name in infos))
                self._start_midi_only("网络服务未就绪")
                return
            else:
                self._report("网页服务未启动：没有可用的局域网地址"
                             "（先接入路由器网络）")
                self._start_midi_only("网络服务未就绪")
                return
        self._report("移动端遥控：局域网模式，服务地址 %s" % ip)
        self._start_server(ip)
        self._start_midi()

    def _hotspot_off(self):
        if not self.hotspot_owner:
            return
        self.hotspot_owner = False
        r = hotspot.stop()
        self._report("热点已关闭" if r.get("ok")
                     else "热点关闭失败：%s" % r.get("err"))

    def _start_server(self, ip):
        page_web, page_app = PAGE_BROWSER, PAGE_APP
        try:
            self.server = _bind_web(self.app, self.registry,
                                    lambda: self.tasker_port, ip,
                                    self.server_port, page_web,
                                    self._report,
                                    auth=self._auth_snapshot)
        except OSError as e:
            self._report("网页服务在 %s:%d 启动失败：%s"
                         % (ip, self.server_port, _err(e)))
            return
        threading.Thread(target=self.server.serve_forever,
                         kwargs={"poll_interval": 0.5},
                         daemon=True).start()
        self._report("网页遥控已就绪：http://%s:%d/"
                     % (ip, self.server_port))
        # APP 版页面（appPort）：承载翻谱设置；浏览器版（serverPort）无翻谱功能
        try:
            self.app_server = _bind_web(self.app, self.registry,
                                        lambda: self.tasker_port, ip,
                                        self.app_port, page_app, self._report,
                                        auth=self._auth_snapshot)
        except OSError as e:
            self._report("APP 页面服务在 %s:%d 启动失败：%s"
                         % (ip, self.app_port, _err(e)))
            return
        threading.Thread(target=self.app_server.serve_forever,
                         kwargs={"poll_interval": 0.5},
                         daemon=True).start()
        self._report("APP 页面已就绪：http://%s:%d/" % (ip, self.app_port))

    def _stop_server(self):
        for attr in ("server", "app_server"):
            srv = getattr(self, attr, None)
            if srv is None:
                continue
            try:
                srv.shutdown()          # serve_forever 循环退出
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
            setattr(self, attr, None)

    def _start_midi(self):
        if self.midi_port is not None:
            return                  # 已开：_rebuild 提前护口后正常路径幂等返回
        if not self.midi_hint:
            self._report("翻谱信号监听未配置端口")
            return
        if self.hub is None and self.enabled:
            # hub=翻页命令/设备槽位推送。遥控关闭（只开谱面服务器）时
            # 不建：不向已配对设备推送、不消费 48/49/72-81，只留启动音符
            self.hub = ScoreTurnHub(self.registry, lambda: self.tasker_port,
                                    self._report,
                                    silence=parse_silence_ms(
                                        self.turn_silence_ms) / 1000.0)
        try:
            self.midi_port = kbd_auto.RawMidiIn(self.midi_hint, self._on_midi)
        except kbd_auto.PortNotFound as e:
            self.midi_port = None
            self._report("翻谱信号监听未启动：%s，每 10 秒自动重试" % e)
        else:
            self._report("翻谱信号监听已启动：%s" % self.midi_port.name)

    def try_reopen_midi(self):
        """翻谱 MIDI 口自愈（App 联动端口自愈轮 10s 调用）：口未开/热拔
        掉线时补开；两个开关都关（或翻谱口被清空）时收口——sync_midi 抢
        _lock 让路时会丢掉「停口」意图，本轮回兜住，不留残留 hub 向已配
        对设备推 48/49/72-81。失败静默（成功才记日志，10s 节奏防刷屏）。
        非阻塞抢 _lock：设置页 apply 重建期间让路，下轮再来。"""
        if not self._lock.acquire(blocking=False):
            return False
        try:
            if not (self._midi_needed() and self.midi_hint):
                if self.midi_port is not None:
                    self._stop_midi()
                    self._report("翻谱信号监听已停用")
                return False
            if self.midi_port is not None and self.midi_port.dead:
                self._stop_midi()     # 热拔掉线：收尾并入「未打开」重开
            if self.midi_port is not None:
                return False          # 双检：抢锁间隙已被 apply 起好
            try:
                if self.hub is None and self.enabled:
                    self.hub = ScoreTurnHub(
                        self.registry, lambda: self.tasker_port,
                        self._report,
                        silence=parse_silence_ms(
                            self.turn_silence_ms) / 1000.0)
                self.midi_port = kbd_auto.RawMidiIn(self.midi_hint,
                                                    self._on_midi)
            except kbd_auto.PortNotFound:
                return False
            self._report("翻谱信号监听已自动接上：%s" % self.midi_port.name)
            return True
        finally:
            self._lock.release()

    def sync_midi(self):
        """谱面服务器开关/地址热应用后同步翻谱口（只动 MIDI，不重建网络
        服务）：刚启用=补开口，刚停用=收口。非阻塞抢锁——网络重建在后台
        跑时让路，10s 自愈轮会补上；调用方不阻塞 UI。"""
        if not self._lock.acquire(blocking=False):
            return
        try:
            need = self._midi_needed() and self.midi_hint
            if need and self.midi_port is None:
                self._midi_hint_warned = False
                self._start_midi()
            elif not need and self.midi_port is not None:
                self._stop_midi()
                self._report("翻谱信号监听已停用")
            elif self._midi_needed() and not self.midi_hint \
                    and self.midi_port is None \
                    and not getattr(self, "_midi_hint_warned", False):
                # 启用态但翻谱端口为空：不吭声=用户以为已生效
                self._midi_hint_warned = True
                self._report("谱面服务器/翻谱已启用，但未配置翻谱端口："
                             "在设置页「移动端遥控」卡选择端口")
        finally:
            self._lock.release()

    def _stop_midi(self):
        if self.midi_port is not None:
            try:
                self.midi_port.close()
            except Exception:
                pass
        self.midi_port = None
        if self.hub is not None:
            self.hub.close()
            self.hub = None

    def _on_midi(self, status, d1, d2):
        # winmm 回调线程：只滤 note-on 入队，禁止重活（note_handler 铁律）
        if status & 0xF0 != 0x90 or d2 == 0:
            return
        # 谱面服务器启动音符先于翻谱组合窗口：到达即发，不陪等 100ms；
        # 名字按音符位置即时反查（_score_cue_name，缺席=回落注册名）
        score = getattr(self.app, "score_server", None)
        if score is not None and score.on_note(
                d1, getattr(self.app, "_score_cue_name", None)):
            return
        if self.hub is not None:
            self.hub.submit(d1)
