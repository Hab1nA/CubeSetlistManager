# -*- coding: utf-8 -*-
"""OBS 控制器：后台连接线程（断线重连）+ 媒体源动作。

安全原则：视频联动绝不阻塞歌曲流程——所有动作失败只记 last_error，
不抛进 Cubase 任务线程。
"""
import ctypes
import glob
import os
import pathlib
import re
import socket
import sys
import threading
import time
import traceback
from ctypes import wintypes

from obs_ws import ObsWs, ObsError

_shell32 = ctypes.windll.shell32
_kernel32 = ctypes.windll.kernel32
_user32 = ctypes.windll.user32
_TH32CS_SNAPPROCESS = 0x2
_WM_CLOSE = 0x0010


class _PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [("dwSize", ctypes.c_ulong), ("cntUsage", ctypes.c_ulong),
                ("th32ProcessID", ctypes.c_ulong),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", ctypes.c_ulong), ("cntThreads", ctypes.c_ulong),
                ("th32ParentProcessID", ctypes.c_ulong),
                ("pcPriClassBase", ctypes.c_long), ("dwFlags", ctypes.c_ulong),
                ("szExeFile", ctypes.c_wchar * 260)]


def find_processes_by_prefix(prefix):
    """[(pid, exe_name)]，进程名以 prefix 开头（如 obs64）。"""
    snap = _kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    out = []
    try:
        entry = _PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(entry))
        while ok:
            if entry.szExeFile.lower().startswith(prefix):
                out.append((entry.th32ProcessID, entry.szExeFile))
            ok = _kernel32.Process32NextW(snap, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snap)
    return out


def launch_detached(exe, args=""):
    """ShellExecuteW 拉起 GUI 程序（OBS / loopMIDI 共用）；返回 <=32 为失败。
    参数独立传递，不经 shell 字符串拼接。"""
    return _shell32.ShellExecuteW(None, "open", exe, args,
                                  os.path.dirname(exe) or None, 1)


def process_windows(prefix):
    """[(hwnd, 标题)]：进程名以 prefix 开头（小写）进程的可见顶层窗口。"""
    pids = {pid for pid, _ in find_processes_by_prefix(prefix)}
    out = []
    if not pids:
        return out
    buf = ctypes.create_unicode_buffer(256)
    pid = wintypes.DWORD()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def on_win(hwnd, _lp):
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value in pids and _user32.IsWindowVisible(hwnd):
            if 0 < _user32.GetWindowTextLengthW(hwnd) < 255 \
                    and _user32.GetWindowTextW(hwnd, buf, 256):
                out.append((hwnd, buf.value))
        return True

    _user32.EnumWindows(on_win, 0)
    return out


def obs_projector_windows():
    """obs64 的顶层投影窗口。obs-websocket 5.x 没有「关闭投影器」请求，
    只能按窗口标题（含「投影」/Projector）匹配后发消息。"""
    return [(h, t) for h, t in process_windows("obs64")
            if "投影" in t or "Projector" in t]


def close_obs_projectors():
    """给所有 OBS 投影窗口发 WM_CLOSE（异步，不阻塞调用方）。返回关掉的标题。"""
    closed = []
    for hwnd, t in obs_projector_windows():
        if _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0):
            closed.append(t)
    return closed


def close_process_windows(prefix):
    """给进程名以 prefix 开头进程的所有可见顶层窗口发 WM_CLOSE（优雅关闭，
    异步不阻塞）。返回发过的窗口标题。"""
    return [t for h, t in process_windows(prefix)
            if _user32.PostMessageW(h, _WM_CLOSE, 0, 0)]


def wait_process_gone(prefix, wait_sec):
    """等前缀进程全部退出；到点仍在返回 False。"""
    deadline = time.time() + wait_sec
    while find_processes_by_prefix(prefix):
        if time.time() >= deadline:
            return False
        time.sleep(0.5)
    return True


def read_obs_websocket_password(ini_path=None):
    r"""OBS 的 WebSocket 密码自动读取：obs-websocket 5（OBS 28+ 内置）把
    密码明文存 %APPDATA%\obs-studio\global.ini 的 [WebSocketServerSettings]
    ServerPassword。config.json obs.password 留空时连接即读此处——启用鉴权
    的 OBS 免手填，未启用鉴权则无该键返回空串空密码直连；读不到（OBS 未
    装/IO 错/非默认位置）一律返回 ""，不阻塞连接循环。"""
    if ini_path is None:
        ini_path = os.path.join(os.environ.get("APPDATA", ""), "obs-studio",
                                "global.ini")
    try:
        sec = ""
        for line in pathlib.Path(ini_path).read_text(
                encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line.startswith("[") and line.endswith("]"):
                sec = line[1:-1].strip()
            elif sec == "WebSocketServerSettings" \
                    and line.startswith("ServerPassword="):
                return line.split("=", 1)[1]
    except (OSError, ValueError):
        return ""
    return ""


def close_obs_app():
    """优雅退出 OBS（窗口收 WM_CLOSE 即保存场景配置后退出；强杀会留崩溃
    标记，禁用）。返回是否已退出。"""
    close_process_windows("obs64")
    return wait_process_gone("obs64", 15)


def close_loopmidi():
    """直接终止 loopMIDI——真机实测（2026-09-24，用户确认）：WM_CLOSE 它
    只缩托盘不退出，优雅关闭无意义；虚拟 MIDI 口无用户数据，可安全强杀。
    返回是否已退出。"""
    for pid, _ in find_processes_by_prefix("loopmidi"):
        h = _kernel32.OpenProcess(0x0001, False, pid)  # PROCESS_TERMINATE
        if h:
            _kernel32.TerminateProcess(h, 0)
            _kernel32.CloseHandle(h)
    return wait_process_gone("loopmidi", 5)


class _MONITORINFOEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD),
                ("szDevice", wintypes.WCHAR * 32)]


class _DISPLAY_DEVICEW(ctypes.Structure):
    _fields_ = [("cb", wintypes.DWORD),
                ("DeviceName", wintypes.WCHAR * 32),
                ("DeviceString", wintypes.WCHAR * 128),
                ("StateFlags", wintypes.DWORD),
                ("DeviceID", wintypes.WCHAR * 128),
                ("DeviceKey", wintypes.WCHAR * 128)]


def list_screens():
    """本机显示器 [(名称, (x, y, 宽, 高))]，按 (y,x) 排序；不依赖 OBS 在线。
    名称=EDID 型号名（EnumDisplayDevices 纯配置查询），同名多屏加序号。
    ⚠ 别改用 dxva2 GetPhysicalMonitors* 取名——本机实测整屏黑死两次
    （2026-09-23，驱动监视器路径被查僵连带桌面会话黑屏）。"""
    names = {}
    dd = _DISPLAY_DEVICEW()
    dd.cb = ctypes.sizeof(dd)
    i = 0
    while _user32.EnumDisplayDevicesW(None, i, ctypes.byref(dd), 0):
        if dd.StateFlags & 1:            # ATTACHED_TO_DESKTOP=活动输出
            mon = _DISPLAY_DEVICEW()
            mon.cb = ctypes.sizeof(mon)
            if _user32.EnumDisplayDevicesW(dd.DeviceName, 0,
                                           ctypes.byref(mon), 0):
                names[dd.DeviceName] = mon.DeviceString or dd.DeviceName
        i += 1

    def _on_mon(hmon, _hdc, _rect, _data):
        mi = _MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(mi)
        if _user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            r = mi.rcMonitor
            out.append((names.get(mi.szDevice, mi.szDevice),
                        (r.left, r.top, r.right - r.left,
                         r.bottom - r.top)))
        return True

    out = []
    cb = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HMONITOR, wintypes.HDC,
                            ctypes.POINTER(wintypes.RECT), wintypes.LPARAM)
    _user32.EnumDisplayMonitors(None, None, cb(_on_mon), 0)
    out.sort(key=lambda m: (m[1][1], m[1][0]))
    seen = {}
    named = []
    for name, rect in out:
        if name in seen:            # 同型号多屏：显示名加序号，投影走排名兜底
            seen[name] += 1
            name = "%s (%d)" % (name, seen[name])
        else:
            seen[name] = 1
        named.append((name, rect))
    return named


def _screen_match(obs_name, want):
    """OBS 屏名 ↔ 本机屏名：OBS 在 EDID 名后追加 (N) 序号（如 NZ5(0)），
    我们的同名序号是「 (N)」，两者都算同屏。"""
    return (obs_name == want or obs_name.startswith(want + "(")
            or obs_name == want.rsplit(" (", 1)[0])


_num = re.compile(r"(\d+)")


def natural_key(s):
    """自然排序：'S2' 排在 'S10' 前，数字段按数值比。"""
    return tuple((0, int(t)) if t.isdigit() else (1, t) for t in _num.split(s))


VIDEO_EXTS = (".mp4", ".mkv", ".mov", ".webm", ".avi")
PRELOAD_READY_TIMEOUT = 8.0   # 预载提交等首帧上限（秒）：超时保留旧画面
READY_STALE_GRACE = 0.35      # 提交后 ENDED/STOPPED/PAUSED 的宽限（秒）：
                              # 换切两轮后隐藏侧残留上轮 ENDED，RESTART 要等
                              # OBS 下一个视频 tick 才生效，首两次轮询常读到
                              # 残留态——持续超过宽限才算真未就绪


class _Abort(Exception):
    """媒体动作中途作废（代际不符/目标被覆盖）：_act 按成功路径收尾，
    不记错误不断链。"""


class _MediaFail(Exception):
    """媒体动作的业务失败（未配置默认/文件缺失/屏幕不足等）：只记
    last_error，绝不按协议错断链（否则缺一次文件会把健康的 OBS 连接踢掉）。"""


class _Busy(Exception):
    """动作让路（C2 提交在途）：不是业务失败——调用方不得据此收敛/熄屏。"""


def autodetect_obs():
    hits = glob.glob(os.path.join(
        r"C:\Program Files\obs-studio", "bin", "64bit", "obs64.exe"))
    return hits[0] if hits else ""


def scan_videos(root):
    """递归扫视频文件，返回相对路径（正斜杠），自然排序。"""
    out = []
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            if f.lower().endswith(VIDEO_EXTS):
                rel = os.path.relpath(os.path.join(dirpath, f), root)
                out.append(rel.replace("\\", "/"))
    return sorted(out, key=natural_key)


class ObsController:
    """一条到本机 obs-websocket 的常驻连接；enabled 由设置开关控制。"""

    def __init__(self, cfg):
        self.cfg = cfg
        self.enabled = False          # Bridge 按设置拨动
        self.on_connected = None      # 连上（含重连）后回调，Bridge 用来恢复幕间
        self._ws = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self.last_error = ""
        # 连接纪元标志：只在「断开→连上」跃迁时通知（全部断开路径都要复位，
        # 动作失败/探活失败/停用/循环异常漏复位=重连后投影不恢复，11-13 C2）
        self._connected_notified = False
        # 三源：A=mediaInput、B=mediaInput+" B"（触发视频的 A/B 换切对）、
        # D=mediaInput+" 默认"（默认 VJ 专用源，常驻预载默认视频）。_active
        # =当前可见源（A/B/D）；_last_video_side=最近一次在屏的 A/B 侧
        # （D 在屏时 C2 预载选另一侧落点）；_default_loaded=D 上已装载的
        # 默认视频绝对路径（规范化），None=无；_item_ids=输入名→(scene,
        # sceneItemId)（连接期校准，断链作废，值带 scene 防跨场景用旧 id）；
        # _hidden_file=隐藏视频侧当前待提交目标文件名（展示+提交校验）、
        # _hidden_path=其绝对路径；_media_gen=媒体动作代际（熄屏/全停递增，
        # 作废在途提交：黑场后旧事务不得重新上屏）
        self._active = "A"
        self._last_video_side = "A"
        self._default_loaded = None
        self._committing = False      # C2 提交进行中：回落看守让路
        self._commit_gen = None       # 该提交的媒体代际（判断是否已被取消）
        self._commit_ok_seq = 0       # 提交成功计数（GUI 让路重试据此辨认结果）
        self._item_ids = {}
        self._hidden_file = None
        self._hidden_path = None
        self._media_gen = 0
        self._preload_gen = 0   # 隐藏侧预载代际（清空线程的“新预载后不清”复核）
        # 预载首帧探测缓存 (时刻, (文件名,路径), 就绪?)：/vjmap 5s 轮询紫框
        # 子态用，节流防白烧 RPC；_load_hidden 每次装载主动失效
        self._ready_cache = (0.0, None, False)

    # ---- 生命周期 ----

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._connect_loop, daemon=True)
        self._thread.start()

    def shutdown(self):
        self._stop.set()
        with self._lock:
            if self._ws:
                self._ws.close()
                self._ws = None
            self._connected_notified = False
            self._committing = False

    def is_connected(self):
        return bool(self._ws)

    def is_committing(self):
        """C2 提交在途（开新侧到收尾）：默认回落看守必须让路，否则会按
        场景实况把刚开的新侧关回、把 _active 记错。"""
        return bool(self._committing)

    def commit_live(self):
        """该提交是否仍然有效（未被取消/熄灭等递增代际作废）：被取消的
        提交只等收尾，不再挡默认上屏/回落（否则回零后的补默认/熄屏会
        空等一次注定失败的提交）。"""
        return bool(self._committing and self._commit_gen == self._media_gen)

    # ---- 对外动作（永不抛） ----

    def set_media(self, file_rel, loop, guard_gen=None, guard=None):
        """切到 file_rel 从头播放；loop=True 即幕间循环模式。A/B 双源换切
        （无黑闪）：文件先装载到隐藏侧（装载不可见；同值合并不重载——
        预载过的槽位零装载开销），显式 RESTART 从头起播（不赌
        restart_on_activate 默认值，装载时已统一关掉该隐式重播），开新侧、
        等真正起播、再关旧侧——旧画面持续在屏直到新画面就绪，消除单源
        换文件的重载空窗（黑闪根因，2026-11-22 改双源；11-23 加预载）。
        guard_gen=调用方快照的媒体代际：入锁后不符即作废（熄屏/全停已
        递增代际，黑场后迟到的回落不得重新上屏）；guard=可选作废判定回调
        （网页强显在飞期间被后续换歌/回零/全停取消时，等待起播/关旧侧
        阶段即中止并回滚到换切前画面，不递增代际、不冒充上屏）；音符触发
        不传——新的显式触发允许点亮黑场。"""
        path = self._abs_path(file_rel)
        if path is None:
            self.last_error = "视频文件不存在：%s" % file_rel
            return False

        def alive():
            if guard_gen is not None and guard_gen != self._media_gen:
                return False
            return guard is None or bool(guard())

        def do(ws):
            if not alive():
                raise _Abort()
            new_name = self._hidden_name()
            self._load_hidden(ws, new_name, path, loop)
            if not alive():
                # 装载往返期被取消：新侧未上屏，清隐藏记账（源清空由
                # clear_pending_preload 线程/下次装载负责）
                self._hidden_file = None
                self._hidden_path = None
                raise _Abort()
            ws.request("TriggerMediaInputAction", {
                "inputName": new_name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"})
            waited[0] = self._swap(ws, new_name, restart=True, guard=alive)
            # 显式触发上屏=最新意图：作废在途的默认上屏/预载提交（它们
            # 已排队等锁、代际快照更旧；不递增会把旧默认盖到新视频上）
            self._media_gen += 1
        waited = [None]
        ok = self._act(file_rel + ("（循环）" if loop else ""), do,
                       abort_ok=guard_gen is not None or guard is not None)
        if ok and waited[0] is False:
            # ERROR=源明确起不来：不得谎报 playing（坏文件/不支持编码），
            # 让回落看守按「无在播视频」补默认或收敛
            self.last_error = "视频未能起播：%s" % file_rel
            return False
        return ok

    def preload(self, file_rel, loop=False):
        """预载：把 file_rel 装载到隐藏侧（disabled 场景项不播不响=纯装载），
        提交时同值合并零重载、RESTART 毫秒级起播=准点切换。装载耗时（大头）
        提前到预载时花掉。幂等：重复预载/换预载目标都是覆盖。
        装载前按**场景实况**校准活动侧并强制隐藏侧归位——用户在 OBS 里切过
        节目场景或手动点开过 B 侧时，按陈旧记账操作会隐藏正在看的画面
        （P1-5/P2-7）。loop=槽位循环三态，装载即写入，提交后照常循环（P1-2）。"""
        path = self._abs_path(file_rel)
        if path is None:
            self.last_error = "视频文件不存在：%s" % file_rel
            return False
        gen = self._media_gen          # 入锁前快照：取消会递增代际
        def do(ws):
            self._sync_active_from_scene(ws)   # 先校准，防隐藏可见侧
            name = self._hidden_name()
            scene = ws.request("GetCurrentProgramScene")[
                "currentProgramSceneName"]
            ws.request("SetSceneItemEnabled", {
                "sceneName": scene,
                "sceneItemId": self._item_id(ws, scene, name),
                "sceneItemEnabled": False})
            # 装载期间事务可能已被取消（cancel 递增代际 + 清目标）：
            # 迟到写回会把「待提交」重新点亮，随后 clear 线程看到非空
            # 目标又跳过清理——紫框永久残留，默认回落也被它挡住
            if gen != self._media_gen:
                raise _Abort()
            self._load_hidden(ws, name, path, bool(loop))
            if gen != self._media_gen:
                # 装载往返期间事务被取消：不让这次预载冒充“取消之后的新
                # 预载”——清记账、不递增预载代际（让清空线程照常擦源），
                # 否则紫框/隐藏源残留到下一次操作
                self._hidden_file = None
                self._hidden_path = None
                raise _Abort()
            # 预载落账也是一次隐藏侧状态变更：递增预载代际，让「取消
            # 清空」线程的复核能识别自己晚于本次预载（否则它按旧代际把
            # 新目标的隐藏源清空，C2 off 提交空源必失败）。不动媒体代际：
            # 预载是隐藏侧意图，不该作废可见默认上屏（P3）
            self._preload_gen += 1
        return self._act("预载%s" % file_rel, do, abort_ok=True)

    def hidden_file(self):
        """隐藏侧当前装载的文件名（预载态展示；None=未装载/未连接）。"""
        return self._hidden_file

    def hidden_path(self):
        """隐藏侧当前装载的绝对路径（提交前按路径比对目标身份）。"""
        return self._hidden_path

    def resolve_path(self, file_rel):
        """名义文件名 → 视频库中的绝对路径（宽松匹配同 _abs_path）。"""
        return self._abs_path(file_rel)

    def clear_pending_preload(self):
        """放弃「待提交」目标（事务取消时）：隐藏侧文件一并清空，紫框随之
        消隐——否则界面仍显示「松开 C2 上屏」，而 C2 早已松开（P1-9）。
        不递增代际（调用方负责），不报错：清空失败只是展示层残留。
        OBS 清源走后台线程（调用方含主线程的切歌/手动跟随，网络 IO 不得
        上主线程）；记账同步清=UI 立即正确。

        清源执行前复核代际未变：代际变了=其后又落了新预载（preload 只在
        代际未变时才写目标），此时不得清——否则擦掉更新的意图。用代际而
        不是 `_hidden_file is not None`：后者在同步清空之后恒为 None，
        永远拦不住迟到写回（取消与在途 preload 的竞态会让紫框永久残留、
        并挡住默认回落）。"""
        self._hidden_file = None
        self._hidden_path = None
        gen = self._preload_gen

        def run():
            try:
                def do(ws):
                    if gen != self._preload_gen:
                        return          # 期间落了新预载：不清
                    name = self._hidden_name()
                    ws.request("SetInputSettings", {
                        "inputName": name,
                        "inputSettings": {"local_file": "",
                                          "is_local_file": True},
                        "overlay": True})
                self._act("清空预载目标", do, abort_ok=True)
            except Exception:
                pass

        threading.Thread(target=run, daemon=True).start()

    def bump_media_gen(self):
        """作废在途媒体提交（熄屏/全停/回零/换工程调用）：已在飞的
        commit_preload 完成时发现代际不符即放弃交换，黑场后不得复活。
        锁外递增（调用方可能在其它动作回调里触发）：增广赋值非单字节码，
        并发 bump 理论上可丢一次递增——丢失不可用于复活（真实 stop 在
        锁内还会再 bump，事务有效性另由锁内代际比对守卫）。"""
        self._media_gen += 1

    def preload_state(self):
        """预载态快照：(目标文件名, 已装载?)；未预载=(None, False)。"""
        with self._lock:
            return self._hidden_file, self._hidden_file is not None

    def preload_ready(self):
        """预载目标首帧是否已预取（紫框「就绪」子态展示；ERROR/查不到=
        False）。隐藏侧不 active，预取完成后源停在首帧（PAUSED/游标>0）
        ——与提交路径的 PLAYING+游标前进判据不同，这里只做展示级近似，
        提交时仍由 _wait_ready_inline 严格判定。1s 节流缓存，键=(文件名,
        路径)且每次装载主动失效（同 basename 换文件/重预载不得误报就绪）；
        未预载/未连接零 RPC。RPC 必须持 _lock——ObsWs 线程不安全，锁外
        发请求会窃取看门狗/动作的响应致其超时断链（对抗审查 P1）。"""
        now = time.time()
        with self._lock:
            name, path = self._hidden_file, self._hidden_path
            if not name or self._ws is None:
                return False
            t, key, r = self._ready_cache
            if key == (name, path) and now - t < 1.0:
                return r
            try:
                st = self._ws.request("GetMediaInputStatus",
                                      {"inputName": self._hidden_name()},
                                      timeout=0.5)
            except (ObsError, OSError):
                return False    # 失败不缓存：下一轮再探
            pos = st.get("mediaCursor")
            ready = (st.get("mediaState") != "OBS_MEDIA_STATE_ERROR"
                     and pos is not None and pos > 0)
            self._ready_cache = (now, (name, path), ready)
            return ready

    def commit_preload(self):
        """提交预载目标（C2 note off）：**在开可见之后**才 RESTART 并等首帧。

        OBS 上游语义决定了顺序（obs-ffmpeg-source.c）：
        - `ffmpeg_source_restart` 只在 `obs_source_showing()` 为真时才真正
          起播，隐藏侧调用等于 no-op（只强置 mediaState）；
        - `restart_on_activate=True` 时 `update` 只在源 active 才 start，
          所以预载阶段隐藏侧**不播放**（只预取）。
        因此必须：开新侧可见 → RESTART（此时 showing 为真）→ 等首帧 →
        再关旧侧。若在开可见前就去 RESTART/等 READY，会永远等不到
        （2026-11-27 复查阻断项）。

        返回 "<file>"（成功）/ "cancel"（被作废）/ "not_ready"（未就绪，
        旧画面保留）/ False（失败，last_error）。"""
        with self._lock:
            gen = self._media_gen
            name = self._hidden_file
            path = self._hidden_path
            new_name = self._hidden_name()
        if not name or not path:
            self.last_error = "无预载目标：先按 C2 + 槽位音符预载"
            return False
        ready = [False]
        swapped = [False]
        bumped = [False]    # finish 内成功 bump 过媒体代际（收尾后 stale 判据）
        ctx = {}

        def swap(ws):
            if gen != self._media_gen:
                raise _Abort()
            # 场景实况校准：用户切了 OBS 节目场景时 _active 可能陈旧，
            # 不能把当前可见源当隐藏侧操作
            self._sync_active_from_scene(ws)
            if new_name != self._hidden_name():
                raise _Abort()          # 校准后隐藏侧变了：本次作废
            scene = ws.request("GetCurrentProgramScene")[
                "currentProgramSceneName"]
            new_id = self._item_id(ws, scene, new_name)
            old_name = self._active_name()
            old_id = (self._item_id(ws, scene, old_name)
                      if old_name != new_name else None)
            # 从这里到 finish 收尾是「提交在途」：回落看守必须让路，
            # 否则会按场景实况把刚开的新侧关回/把 _active 记错
            self._committing = True
            self._commit_gen = gen
            # 1) 先开新侧（旧侧仍压着画面，装载期不可见）
            ws.request("SetSceneItemEnabled", {
                "sceneName": scene, "sceneItemId": new_id,
                "sceneItemEnabled": True})
            # 2) showing 已为真，RESTART 才真正从头起播
            ws.request("TriggerMediaInputAction", {
                "inputName": new_name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"})
            # 记账：等首帧在锁外（见下方），此处只留待收尾用的 id
            ctx.update(scene=scene, new_id=new_id, old_id=old_id,
                       prev_active=self._active,
                       prev_video=self._last_video_side)
        ctx = {}
        ok = self._act("提交预载%s" % name, swap, abort_ok=True)
        if not ok:
            with self._lock:
                self._committing = False    # 开新侧前作废：没有 finish 收尾
        if ok and ctx:
            # 从这里到收尾结束，_committing 必须无条件复位：等待期断链
            # 会让收尾 _act 走 no-ws 分支直接返回，finish 根本不执行——
            # 标志卡 True 会让默认回落永久让路（P1）
            try:
                # 3) 等首帧：**锁外**——每轮只短暂持锁做一次请求，
                #    看门狗（100ms 的 pause/STATE）与全停/熄屏可以插进来
                ready[0] = self._wait_ready_inline(new_name, gen=gen)

                def finish(ws):
                    try:
                        if not ready[0]:
                            # 未就绪/被作废：把刚开的新侧关回去——否则两源
                            # 同时可见，新侧（z 序在上时）已把目标画面推上屏，
                            # 与「旧画面保留」的失败口径相反。作废（代际已变）
                            # 同样要关：黑场已全隐时关一次是无害幂等。
                            try:
                                ws.request("SetSceneItemEnabled", {
                                    "sceneName": ctx["scene"],
                                    "sceneItemId": ctx["new_id"],
                                    "sceneItemEnabled": False})
                            except (ObsError, OSError):
                                pass
                            return
                        if gen != self._media_gen:
                            try:
                                ws.request("SetSceneItemEnabled", {
                                    "sceneName": ctx["scene"],
                                    "sceneItemId": ctx["new_id"],
                                    "sceneItemEnabled": False})
                            except (ObsError, OSError):
                                pass
                            raise _Abort()  # 等待期被全停/熄屏作废
                        side = self._side_of(new_name)
                        self._active = side or "A"
                        if self._active in ("A", "B"):
                            self._last_video_side = self._active
                        self._hidden_file = None
                        self._hidden_path = None
                        swapped[0] = True
                        old_id = ctx["old_id"]
                        if gen != self._media_gen:
                            # 关旧侧前再验：等待收尾期间已被取消（熄屏/
                            # 新触发）→ 新侧关回、旧画面保留，按 cancel 上报
                            try:
                                ws.request("SetSceneItemEnabled", {
                                    "sceneName": ctx["scene"],
                                    "sceneItemId": ctx["new_id"],
                                    "sceneItemEnabled": False})
                            except (ObsError, OSError):
                                pass
                            self._active = ctx["prev_active"]
                            self._last_video_side = ctx["prev_video"]
                            raise _Abort()
                        if old_id is not None:   # 4) 新画面就绪，关旧侧
                            ws.request("SetSceneItemEnabled", {
                                "sceneName": ctx["scene"],
                                "sceneItemId": old_id,
                                "sceneItemEnabled": False})
                        if gen != self._media_gen:
                            # 关旧侧往返期内被取消：关新侧并把旧侧重新打开
                            # （回滚到提交前现场）——取消方（102/停止/新
                            # 触发）随后按自己的语义接管；不能两侧全关留
                            # 黑屏而 sync 还记着旧循环在播（R3/R1 分叉）
                            try:
                                ws.request("SetSceneItemEnabled", {
                                    "sceneName": ctx["scene"],
                                    "sceneItemId": ctx["new_id"],
                                    "sceneItemEnabled": False})
                            except (ObsError, OSError):
                                pass
                            if old_id is not None:
                                try:
                                    ws.request("SetSceneItemEnabled", {
                                        "sceneName": ctx["scene"],
                                        "sceneItemId": old_id,
                                        "sceneItemEnabled": True})
                                except (ObsError, OSError):
                                    pass
                            self._active = ctx["prev_active"]
                            self._last_video_side = ctx["prev_video"]
                            raise _Abort()
                        # 成功上屏=新可见状态：在锁内递增代际，任何在
                        # finish 之后才开始的上屏/热应用都看得到；失败
                        # 路径不递增（不能让失败提交冒充“新意图”）
                        self._media_gen += 1
                        self._commit_ok_seq += 1
                        bumped[0] = True
                    finally:
                        # _act 持锁执行本函数：此处不得再取 _lock（自死锁）。
                        # 布尔标记只被 is_committing() 无锁读取，直赋即可
                        self._committing = False
                ok = self._act("提交预载%s 收尾" % name, finish,
                               abort_ok=True)
            finally:
                self._committing = False
        with self._lock:
            # 成功收尾自己递增的那一代不算作废；其它来源的代际变化=取消
            stale = (gen != self._media_gen) and not bumped[0]
        if stale:
            return "cancel"
        if not ok:
            # ok=False 且代际没变、也从未进入成功收尾=swap 在校准处
            # _Abort（用户切了 OBS 节目场景，隐藏侧换了）：不是故障而是
            # 现场已变，按 cancel 报，别让操作者看到「C2 提交失败：未知
            # 原因」去反复重载
            if not swapped[0] and not ready[0]:
                return "cancel"
            return False
        if not ready[0]:
            self.last_error = ("预载视频 %.1fs 未就绪，旧画面保留"
                               % PRELOAD_READY_TIMEOUT)
            return "not_ready"
        return name

    def _wait_ready_inline(self, name, timeout=None, gen=None):
        """等新侧首帧：必须看到游标前进（PLAYING 但游标不动=末帧残留）。
        ERROR 立即失败。

        ENDED/STOPPED/PAUSED 给一段宽限再判失败：A/B 换切两轮之后，每一侧
        都被播放过——`ffmpeg_source_deactivate` 会把它置 ENDED，而预载的
        `SetInputSettings` 只改文件路径、不复位这个 state。开可见与 RESTART
        都只是把动作排进 OBS 的下一个视频 tick，头一两次 `GetMediaInputStatus`
        常常读到的还是上一轮残留的 ENDED（约 16–33ms 一帧内）。原实现首次
        读到 ENDED 就判死，导致「第 3 次起预载提交静默失败」。
        只有持续 ENDED/STOPPED 超过宽限（或 ERROR）才算真失败。

        仅在 swap 的 _act 锁内调用，内部不再取 self._lock（避免自锁）。
        代际变了（全停/熄屏）立即返回，黑场要即时。

        锁纪律（2026-11-27 复查 P1）：本函数每轮只做一次请求，调用方在
        **等待期间不得持 _act 锁**——否则 8 秒等待会把看门狗（每 100ms 的
        pause/STATE 查询）和全停/熄屏全部堵住。故 commit_preload 分两段：
        开新侧+RESTART 在锁内，等首帧在锁外，关旧侧再回锁内复验。"""
        deadline = time.time() + (timeout if timeout is not None
                                  else PRELOAD_READY_TIMEOUT)
        # 宽限起点=首次读到非就绪非错误态的时刻；宽限内继续轮询
        stalled_since = None
        first = True
        last_pos = None
        null_runs = 0
        while time.time() < deadline:
            if gen is not None and gen != self._media_gen:
                return False                 # 已被作废：立即放弃
            # 每次请求短暂持锁：看门狗/全停能插进来（单次超时 0.5s 上限）
            with self._lock:
                if not self._ws:
                    return False
                try:
                    r = self._ws.request("GetMediaInputStatus",
                                         {"inputName": name}, timeout=0.5)
                except (ObsError, OSError):
                    return False
            st = r.get("mediaState")
            if st == "OBS_MEDIA_STATE_PLAYING":
                stalled_since = None
                pos = r.get("mediaCursor")
                # 必须看到游标真的前进：PLAYING 但游标停住=源停在末帧
                # （旧文件 ENDED 后重播前的残留），交换上去就是黑屏
                if not first and pos is not None and pos != last_pos:
                    return True
                # mediaCursor 在协议里「未播放时为 null」，部分版本刚
                # RESTART 后也短暂给 null：连续多次 PLAYING+null 视为
                # 已就绪，否则每次提交都干等超时误判 not_ready
                # （50a0984 修复在 658f6eb 重写时丢失，此处恢复）
                if pos is None:
                    null_runs += 1
                    if null_runs >= 5:
                        return True
                else:
                    null_runs = 0
                first = False
                last_pos = pos
            elif st == "OBS_MEDIA_STATE_ERROR":
                return False
            elif st in ("OBS_MEDIA_STATE_STOPPED", "OBS_MEDIA_STATE_ENDED",
                        "OBS_MEDIA_STATE_PAUSED"):
                # 残留态：给宽限等 RESTART 生效；持续不翻身才是真失败
                if stalled_since is None:
                    stalled_since = time.time()
                elif time.time() - stalled_since >= READY_STALE_GRACE:
                    return False
            time.sleep(0.02)
        return False

    def _sync_active_from_scene(self, ws):
        """按当前节目场景实况重校 _active（防切场景后旧记账把可见源当
        隐藏侧）：仅一侧可见=认该侧；多显=按记账侧归一（关其余）；全隐
        不动。三源=A/B 触发视频 + D 默认源。"""
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        names = {"A": self._a_name(), "B": self._b_name(),
                 "D": self._d_name()}
        items = ws.request("GetSceneItemList", {"sceneName": scene})
        ena = {i["sourceName"]: i["sceneItemEnabled"]
               for i in items["sceneItems"] if i["sourceName"] in names.values()}
        vis = [s for s, n in names.items() if ena.get(n)]
        if len(vis) == 1:
            self._active = vis[0]
            if vis[0] in ("A", "B"):
                self._last_video_side = vis[0]
        elif len(vis) > 1:
            keep = self._active if self._active in vis else vis[0]
            self._active = keep
            if keep in ("A", "B"):
                self._last_video_side = keep
            for s in vis:
                if s == keep:
                    continue
                other = names[s]
                self._item_ids.pop(other, None)
                ws.request("SetSceneItemEnabled", {
                    "sceneName": scene,
                    "sceneItemId": self._item_id(ws, scene, other),
                    "sceneItemEnabled": False})

    # ---- 三源辅助 ----

    def _a_name(self):
        return self.cfg.get("mediaInput", "舞台视频")

    def _b_name(self):
        return self._a_name() + " B"

    def _d_name(self):
        return self._a_name() + " 默认"

    def _name_of(self, side):
        return {"A": self._a_name(), "B": self._b_name(),
                "D": self._d_name()}[side]

    def _side_of(self, name):
        for s in ("A", "B", "D"):
            if self._name_of(s) == name:
                return s
        return None

    def _active_name(self):
        return self._name_of(self._active)

    def _hidden_name(self):
        """C2 预载/下一段触发视频的落点：永远是 A/B 之一（D 留给默认
        VJ，绝不占用）。D 在屏时用最近在屏视频侧的另一侧。"""
        if self._active == "A":
            return self._b_name()
        if self._active == "B":
            return self._a_name()
        return self._b_name() if self._last_video_side == "A" else self._a_name()

    def _default_path(self):
        """cfg.videoDefault 槽位 → 默认视频绝对路径（与 midi_bridge.
        default_target 同口径：槽位号 N → N.mp4，实际文件宽松匹配）。
        未设/非法/31(熄屏位)=None。"""
        d = str(self.cfg.get("videoDefault") or "").strip()
        if not d.isdigit():
            return None
        n = int(d)
        if not 1 <= n <= 30:
            return None
        return self._abs_path("%d.mp4" % n)

    def _fill_side(self, ws, name, path):
        """装载/清空一个媒体源，但不记 _hidden_file（不是 C2 待提交目标）。
        默认源 D 常驻预载走这里；C2 目标仍走 _load_hidden。"""
        ws.request("SetInputSettings", {
            "inputName": name,
            "inputSettings": {"local_file": path or "",
                              "is_local_file": True,
                              "looping": True,
                              "restart_on_activate": True,
                              "clear_on_media_end": True},
            "overlay": True})

    def _reconcile_default(self, ws):
        """D 源（默认 VJ 专用源）内容维护：隐藏时按 cfg.videoDefault 装载
        （或清空）；在屏时不动（屏上可能是被改档成循环的旧默认视频）。
        幂等；换切/连接/改默认后调用=规则 7 的「时刻预载」。"""
        if self._active == "D" and self._default_loaded:
            # 在屏且已有内容（可能是被改档成循环的旧默认）：不动它；
            # 在屏但为空（重连/改名后的空源）则必须补装载，否则黑屏
            return
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        name = self._d_name()
        self._item_id(ws, scene, name)      # 确保源/场景项在场
        path = self._default_path()
        norm = os.path.normcase(os.path.abspath(path)) if path else None
        if norm == self._default_loaded:
            return
        if norm is None and self._default_loaded is None:
            return          # 从未装过默认：不必多发一次空写
        self._fill_side(ws, name, path)
        self._default_loaded = norm
        if norm is None and str(self.cfg.get("videoDefault") or "").strip():
            self.last_error = ("默认 VJ 文件不存在：%s"
                               % self.cfg.get("videoDefault"))

    def _show_default_locked(self, ws, guard_gen=None, pause=False, guard=None):
        """默认 VJ 上屏（调用方持 _act 锁）：D 源已预载则只换可见性；
        未预载/配置已变则先装载；已在屏=从头 RESTART（回零语义）。
        pause=同锁内把 D 停到首帧（手动暂停态换条目：内容换新但保持暂停，
        避免 pause 落到刚上屏的新 cue 上）；guard=可选作废判定回调（网页
        强显默认档在飞被取消时，等待/换切阶段中止并回滚）。"""
        if (guard_gen is not None and guard_gen != self._media_gen) \
                or (guard is not None and not guard()):
            raise _Abort()
        if self.commit_live():
            # C2 提交在途且仍有效（开新侧到收尾）：默认上屏必须让路——
            # 此时 _sync_active_from_scene 会把刚开的新侧关回、finish
            # 记账错位。已被取消的提交（代际已变）不挡：它注定收尾失败
            raise _Busy()
        path = self._default_path()
        if path is None:
            raise _MediaFail("未配置默认 VJ（视频页设「默认回落」）")
        self._sync_active_from_scene(ws)
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        name = self._d_name()
        self._item_id(ws, scene, name)
        norm = os.path.normcase(os.path.abspath(path))
        # 每次上屏都重下发一次源设置（同值合并不重载）：修复 D 的 looping
        # 被热应用改掉/源被重建后的设置漂移，仍保持零媒体重载
        self._fill_side(ws, name, path)
        self._default_loaded = norm
        # 按场景实况判在屏（黑场全隐后 _active 记账仍是旧值，不能信）
        vis = next((i["sceneItemEnabled"] for i in
                    ws.request("GetSceneItemList",
                               {"sceneName": scene})["sceneItems"]
                    if i["sourceName"] == name), False)
        if vis:
            ws.request("TriggerMediaInputAction", {
                "inputName": name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"})
            waited = self._wait_playing(ws, name, guard=guard)
            if waited is False:
                raise _MediaFail("默认视频未能起播（OBS 报错）：%s"
                                 % os.path.basename(path))
        else:
            waited = self._swap(ws, name, restart=True, guard=guard)
            if waited is False:
                # OBS 明确 ERROR（坏文件/不支持编码）：按业务失败上报，
                # 让调用方收敛/提示，不能谎报已上屏（R1 的兜底也救不了
                # 一个起不来的文件）
                raise _MediaFail("默认视频未能起播（OBS 报错）：%s"
                                 % os.path.basename(path))
        if pause and waited is True:
            if guard is not None and not guard():
                raise _Abort()
            # 同锁内按名暂停 D：调用方在 show 之后再发 pause 会打到可能
            # 已换上的新 cue 上（锁竞争）；起播未知（超时）不暂停
            ws.request("TriggerMediaInputAction", {
                "inputName": name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"})

    def show_default(self, guard_gen=None, pause=False, busy=None, guard=None):
        """把默认 VJ 切上屏（规则 2/6/7/8）：D 源常驻预载，换切无装载
        空窗。guard_gen=媒体代际守卫（回落用：黑场后迟到的回落作废）；
        guard=可选作废判定回调（强显默认档在飞被后续操作取消时中止/回滚）。
        缺配置/文件缺失=业务失败（只记 last_error，不断 OBS 连接）。
        pause=上屏后同锁内暂停（保持用户暂停态换内容）；busy=[bool] 出参：
        True=因有效 C2 提交在途让路（不是业务失败，调用方不得收敛/熄屏）。"""
        if self._default_path() is None:
            self.last_error = ("未配置默认 VJ 或文件不存在：%s"
                               % (self.cfg.get("videoDefault") or ""))
            return False
        def do(ws):
            try:
                self._show_default_locked(ws, guard_gen, pause, guard)
            except _Busy:
                if busy is not None:
                    busy[0] = True
                raise _Abort()
        return self._act("默认 VJ", do, abort_ok=True)

    def refresh_default(self):
        """默认配置变更后的 D 源预载刷新（隐藏时装载/清空；在屏不动——
        在屏的切换由 show_default 负责）。"""
        return self._act("默认 VJ 预载",
                         lambda ws: self._reconcile_default(ws))

    def pause_default(self):
        """按 D 源名暂停（不是当前可见源）：重连补屏后兑现用户暂停，期间
        新触发换源也不会误冻新 cue。"""
        name = self._d_name()
        return self._act("暂停默认 VJ", lambda ws: ws.request(
            "TriggerMediaInputAction", {
                "inputName": name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"}))

    def ensure_default_visible(self, guard_gen=None, busy=None):
        """规则 1：屏幕（可见源）上没有在播/暂停视频时补默认 VJ（启动/
        重连）。已有在播视频（含循环/默认）不动；显式黑场由调用方先挡。
        guard_gen=调用方快照的媒体代际：黑场/新触发先到即作废（黑场后
        迟到的补屏不得把 D 重新打开）。busy=[bool] 出参：True=有效 C2 提交
        在途让路（调用方应稍后重试，不是“屏上有视频”）。返回 True=上屏。"""
        if self._default_path() is None:
            return False
        shown = [False]

        def do(ws):
            self._sync_active_from_scene(ws)
            name, f, ms = self._active_name(), "", None
            try:
                st = ws.request("GetInputSettings", {"inputName": name})
                f = (st.get("inputSettings") or {}).get("local_file") or ""
                if f:
                    ms = ws.request("GetMediaInputStatus", {
                        "inputName": name}).get("mediaState")
            except (ObsError, OSError):
                pass
            if f and ms in ("OBS_MEDIA_STATE_PLAYING",
                            "OBS_MEDIA_STATE_PAUSED"):
                return              # 屏上有视频（含循环）：不抢
            try:
                self._show_default_locked(ws, guard_gen)
            except _Busy:
                if busy is not None:
                    busy[0] = True
                return              # 提交在途：本轮不补屏，调用方稍后重试
            shown[0] = True

        self._act("补默认 VJ", do, abort_ok=guard_gen is not None)
        return shown[0]

    def _load_hidden(self, ws, name, path, loop):
        """装载（或清空）隐藏侧文件。OBS 上游语义（obs-ffmpeg-source.c）：
        restart_on_activate=true 时，update 只在源 active 才开始播放——隐藏
        侧（场景项 disabled）不 active，因此**仅预取不解码播放**；等到提交
        开可见后由显式 RESTART 从头起播。若写 False，update 会立刻在隐藏侧
        开始播放，正式上屏就从视频中段接续（阻断级缺陷，2026-11-27 定案）。
        clear_on_media_end=True：一遍停播完清屏=真黑（审计 A-P2-6）。同值
        合并不触发重载=预载的核心机制。成功后记账 _hidden_file/_hidden_path。"""
        ws.request("SetInputSettings", {
            "inputName": name,
            "inputSettings": {"local_file": path, "is_local_file": True,
                              "looping": bool(loop),
                              "restart_on_activate": True,
                              "clear_on_media_end": True},
            "overlay": True})
        self._hidden_file = os.path.basename(path) if path else None
        self._hidden_path = path or None
        # 重载即失效就绪缓存：残留态（上一文件的 ENDED/游标>0）不得误报
        self._ready_cache = (0.0, None, False)

    def _swap(self, ws, new_name, restart=False, guard=None):
        """可见性换切到 new_name：先开新侧（旧侧还压着画面，装载/起播都
        不可见），等新侧 PLAYING 再关旧侧——装载期旧画面持续在屏，无空窗。
        开新侧即翻活动侧记账：断链恰在换切半途（新侧已开旧侧未关）时，
        重连归一按记账侧=换切意图的落点侧走，不会把关到一半的新画面关掉。
        等不到 PLAYING（大文件超时/静图/错误态）2 秒后照常收尾：最坏退化
        为旧画面多停 2 秒，不卡死切换。返回 _wait_playing 结果：
        True=已起播 / False=OBS 明确 ERROR / None=等待超时（未知）。
        guard=可选作废判定回调（等待起播/关旧侧期间代际失效即回滚到换切
        前画面并抛 _Abort，不关旧侧、不冒充成功）。
        z 序不管理：新侧在上=装载期透明透
        出旧画面，在下=关旧侧时新侧已在播，两种摆位都无黑帧。"""
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        old_name = self._active_name() if new_name != self._active_name() \
            else None
        new_id = self._item_id(ws, scene, new_name)
        old_id = self._item_id(ws, scene, old_name) if old_name else None
        ws.request("SetSceneItemEnabled", {
            "sceneName": scene, "sceneItemId": new_id,
            "sceneItemEnabled": True})
        if restart:
            # 显式起播：restart_on_activate 对「被 STOP 过」的出屏源不可靠
            # （真机 12-05：黑场后重新显示停留 STOPPED），开可见后补一发
            ws.request("TriggerMediaInputAction", {
                "inputName": new_name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_RESTART"})
        side = self._side_of(new_name)
        prev_active = self._active
        prev_video_side = self._last_video_side
        self._active = side or "A"
        if self._active in ("A", "B"):
            self._last_video_side = self._active
            # A/B 目标一旦装上屏，隐藏槽位内容即被消费（此刻清记账；
            # 等首帧/回落维护若抛错断开，也不得残留「待提交」假象）
            self._hidden_file = None
            self._hidden_path = None

        def _rollback_new():
            """关回新侧并还原活动侧记账（旧侧尚未关，画面保持原样）。"""
            try:
                ws.request("SetSceneItemEnabled", {
                    "sceneName": scene, "sceneItemId": new_id,
                    "sceneItemEnabled": False})
            except (ObsError, OSError):
                pass
            self._active = prev_active
            self._last_video_side = prev_video_side

        def _alive():
            return guard is None or bool(guard())

        try:
            waited = self._wait_playing(ws, new_name, guard=guard)
        except _Abort:
            _rollback_new()
            raise
        if waited is False:
            # OBS 明确 ERROR：新侧起不来。**不得关旧侧**——否则在播的
            # 循环/旧视频被一个坏文件毁掉，状态面却还记着旧的在播，
            # 默认又被循环门挡住（黑屏到下一次停走带）。关回新侧并恢复
            # 活动侧记账，旧画面原样保留
            _rollback_new()
            return False
        if not _alive():
            _rollback_new()
            raise _Abort()
        if old_id is not None:
            ws.request("SetSceneItemEnabled", {
                "sceneName": scene, "sceneItemId": old_id,
                "sceneItemEnabled": False})
            if old_name == self._d_name():
                # 默认源被换下（现在隐藏）：按当前配置恢复默认预载，
                # 保证下一次切默认仍是预载换切（规则 7）
                self._reconcile_default(ws)
        if not _alive():
            # 关旧侧往返期内被取消：把现场回滚到换切前（开旧侧、关新侧、
            # 还原活动侧记账），由后续取消方按自己的语义接管
            if old_id is not None:
                try:
                    ws.request("SetSceneItemEnabled", {
                        "sceneName": scene, "sceneItemId": old_id,
                        "sceneItemEnabled": True})
                except (ObsError, OSError):
                    pass
            try:
                ws.request("SetSceneItemEnabled", {
                    "sceneName": scene, "sceneItemId": new_id,
                    "sceneItemEnabled": False})
            except (ObsError, OSError):
                pass
            self._active = prev_active
            self._last_video_side = prev_video_side
            raise _Abort()
        return waited

    def _wait_playing(self, ws, name, timeout=2.0, guard=None):
        """等新侧真正起播（装载+解码开）再关旧侧；拿不到 PLAYING（超时/
        静图/错误态）照常收尾（旧画面多停 timeout 秒，不卡死切换）。持
        _act 锁最长约 timeout 秒——切换期间其它 OBS 动作排队等（切换优先
        于走带暂停）；单请求 timeout 收紧到 0.5s，防 OBS 假死时单次请求
        5s 阻塞越出 deadline（审计 P2-6）。guard=可选作废判定回调：失效
        时立即抛 _Abort（不等满窗，调用方负责回滚）。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            if guard is not None and not guard():
                raise _Abort()
            r = ws.request("GetMediaInputStatus", {"inputName": name},
                           timeout=0.5)
            st = r.get("mediaState")
            if st == "OBS_MEDIA_STATE_PLAYING":
                return True
            if st == "OBS_MEDIA_STATE_ERROR":
                return False    # 明确起不来（坏文件/不支持编码）：别等满窗
            time.sleep(0.02)
        if guard is not None and not guard():
            raise _Abort()
        return None             # 超时=慢起播未知：沿用旧口径照常收尾

    def _item_id(self, ws, scene, name):
        """输入 name 在 scene 的场景项 id（缓存键=输入名、缓存值带 scene
        ——sceneItemId 是 (scene, item) 二元标识，用户切节目场景后同名项
        id 不同，值里记 scene 不符即重建，防旧场景 id 打新场景被拒断链；
        审计 P2-2）。"""
        hit = self._item_ids.get(name)
        if hit is not None and hit[0] == scene:
            # 校验缓存 id 在场景里仍存在：用户重组/删除场景项后旧 id
            # 打过去会被协议拒绝 → 断链（P1-5）
            items = ws.request("GetSceneItemList", {"sceneName": scene})
            if any(i["sceneItemId"] == hit[1]
                   for i in items["sceneItems"]):
                return hit[1]
        hit = (scene, self._ensure_side(ws, scene, name))
        self._item_ids[name] = hit
        return hit[1]

    def _ensure_side(self, ws, scene, name):
        """输入+场景项双确保在场，返回场景项 id（幂等）。**一律以 disabled
        建出**：可见性只由 swap/预载显式控制。A 侧若 enabled 建出，在切过
        节目场景/分组场景等情形下可能带着残留文件直接上屏（P1-5）；
        空源虽无画面，但多一到三个往返的窗口足够闪帧，且禁用失败即持续可见。"""
        items = ws.request("GetSceneItemList", {"sceneName": scene})
        hit = next((i for i in items["sceneItems"]
                    if i["sourceName"] == name), None)
        if hit is not None:
            self._fit_side(ws, scene, hit)
            return hit["sceneItemId"]
        have = any(i["inputName"] == name
                   for i in ws.request("GetInputList")["inputs"])
        if have:
            item = ws.request("CreateSceneItem", {
                "sceneName": scene, "sourceName": name,
                "sceneItemEnabled": False})
        else:
            item = ws.request("CreateInput", {
                "sceneName": scene, "inputName": name,
                "inputKind": "ffmpeg_source",
                "inputSettings": {"is_local_file": True,
                                  "clear_on_media_end": True},
                "sceneItemEnabled": False})
        self._fit_side(ws, scene, item)
        return item["sceneItemId"]

    def _fit_side(self, ws, scene, item):
        """等比铺满画布（v5 平铺字段）。**不得用 v4 的嵌套 position/bounds**
        ——obs-websocket v5 只读 positionX/positionY/boundsWidth/boundsHeight，
        嵌套键被静默忽略：boundsType 生效而 bounds 仍是 0×0，SCALE_INNER 零
        尺寸项启用也画不出任何画面（2026-12-05 真机取证：B 侧一直是 0×0，
        A/B 预载从未真正显示过）。已正常的项不动（尊重手调）；老版本留下的
        0 尺寸项在此顺手修复。"""
        tr = item.get("sceneItemTransform") or {}
        bt = tr.get("boundsType")
        w = float(tr.get("boundsWidth") or 0)
        h = float(tr.get("boundsHeight") or 0)
        # 已有有效尺寸就不动（含 SCALE_TO_WIDTH/HEIGHT 只用一维、另一维
        # 为 0 的合法配置）；两维全 0 的非 NONE 项=当年嵌套字段写丢的
        # 隐形源，必须修复
        if bt not in (None, "", "OBS_BOUNDS_NONE") and (w > 0 or h > 0):
            return
        cv = self._canvas(ws)
        ws.request("SetSceneItemTransform", {
            "sceneName": scene, "sceneItemId": item["sceneItemId"],
            "sceneItemTransform": {
                "alignment": 5, "boundsAlignment": 0,
                "boundsType": "OBS_BOUNDS_SCALE_INNER",
                "boundsWidth": cv["x"], "boundsHeight": cv["y"],
                "positionX": 0.0, "positionY": 0.0}})

    def _canvas(self, ws):
        vid = ws.request("GetVideoSettings")
        return {"x": vid["baseWidth"], "y": vid["baseHeight"]}

    def loop_for(self, file_rel):
        """槽位编号查循环标记：basename 前导数字（与 _abs_path 宽松匹配、
        /vjmap 行同编号口径）；无标记/无编号 = False（播一遍停）。"""
        m = re.match(r"(\d+)", os.path.basename(str(file_rel or "")))
        loops = self.cfg.get("videoLoops") or {}
        return bool(m and loops.get(str(int(m.group(1)))))

    def default_for(self, file_rel):
        """槽位编号查默认回落标记（全局单值 videoDefault，与 videoLoops
        同编号口径）：命中=该槽位是默认 VJ——其它触发视频播完（ENDED）后
        回落循环它，而不是黑屏等下一条触发。"""
        m = re.match(r"(\d+)", os.path.basename(str(file_rel or "")))
        d = self.cfg.get("videoDefault")
        return bool(m and d == str(int(m.group(1))))

    def set_looping(self, on, guard=None, expect_active=None):
        """热应用循环标记到在播媒体源（仅合并 looping，不重载——正在播
        的画面零中断）。真机实证 2026-11-17：在播源合并 looping 即时生效，
        越过视频末尾续播；ENDED 定格不因合并复活，该态语义=下次触发生效。
        guard=调用方代际校验；expect_active=发起时在屏的源名（锁内比对：
        期间换了源——触发/提交/默认上屏——就不再写错源）。"""
        def do(ws):
            if guard is not None and not guard():
                raise _Abort()
            name = self._active_name()
            if expect_active is not None and name != expect_active:
                raise _Abort()
            ws.request("SetInputSettings", {
                "inputName": name,
                "inputSettings": {"looping": bool(on)}, "overlay": True})
        return self._act("循环%s" % ("开" if on else "关"), do,
                         abort_ok=guard is not None or expect_active is not None)

    def active_source_name(self):
        """当前在屏源名（A/B/D）：热应用类动作的锁内期望源快照用。"""
        return self._active_name()

    def _stop_and_forget(self, ws, clear_default=False):
        """熄屏/退出：停 A/B/D 三源并隐藏三个场景项（真黑，规则 4）。
        A/B 文件一律清空（媒体源存着文件会随场景激活自动播）；默认源 D
        默认**保留预载**（规则 7：回零/回落切默认仍是瞬时换切），只有退出
        （clear_default=True）才清空，根治下次 OBS 启动续播。"""
        for name in (self._a_name(), self._b_name()):
            ws.request("SetInputSettings", {
                "inputName": name,
                "inputSettings": {"local_file": "", "is_local_file": True},
                "overlay": True})
            ws.request("TriggerMediaInputAction", {
                "inputName": name,
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"})
        d = self._d_name()
        ws.request("TriggerMediaInputAction", {
            "inputName": d,
            "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_STOP"})
        if clear_default:
            ws.request("SetInputSettings", {
                "inputName": d,
                "inputSettings": {"local_file": "", "is_local_file": True},
                "overlay": True})
            self._default_loaded = None
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        for name in (self._a_name(), self._b_name(), d):
            try:
                ws.request("SetSceneItemEnabled", {
                    "sceneName": scene,
                    "sceneItemId": self._item_id(ws, scene, name),
                    "sceneItemEnabled": False})
            except (ObsError, OSError):
                pass
        self._hidden_file = None
        self._hidden_path = None
        self._media_gen += 1      # 作废在途预载提交：黑场后不得复活

    def stop_media(self, clear_default=False):
        """熄屏：停三源并隐藏（真黑）；默认源保留预载，退出时清空。"""
        return self._act("熄屏", lambda ws: self._stop_and_forget(
            ws, clear_default))

    def pause_media(self):
        """暂停媒体源（画面定格在当前位置；只动可见侧）。"""
        return self._act("暂停", lambda ws: ws.request(
            "TriggerMediaInputAction", {
                "inputName": self._active_name(),
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PAUSE"}))

    def resume_media(self):
        """恢复媒体源（从暂停位置继续播；只动可见侧）。"""
        return self._act("恢复", lambda ws: ws.request(
            "TriggerMediaInputAction", {
                "inputName": self._active_name(),
                "mediaAction": "OBS_WEBSOCKET_MEDIA_INPUT_ACTION_PLAY"}))

    def _set_mute(self, ws):
        """勾选=静音播放：输入静音+关监听；不勾=取消静音+开监听（监视器并
        输出，声音进 OBS「设置→音频→高级→监视输出设备」，默认=系统默认
        播放设备）。媒体源默认监听是关的——声音只进混音器/录制，不进任何
        播放设备，所以听不听得到由监听决定，两者一起按勾选状态同步。"""
        # 缺省 True=静音：与三处 UI（Tk 两版/webapp）的 get("vjMute", True)
        # 同口径——原缺省 False 使「从未保存过 OBS 设置」的运行态与勾选态
        # 相反（UI 显示静音、实际每轮连接强写不静音+开监听）
        mute = bool(self.cfg.get("vjMute", True))
        for name in (self._a_name(), self._b_name(), self._d_name()):
            ws.request("SetInputMute", {"inputName": name,
                                        "inputMuted": mute})
            ws.request("SetInputAudioMonitorType", {
                "inputName": name,
                "monitorType": "OBS_MONITORING_TYPE_NONE" if mute
                else "OBS_MONITORING_TYPE_MONITOR_AND_OUTPUT"})

    def apply_mute(self):
        """按 cfg['vjMute'] 同步媒体源静音/监听（设置页勾选即时生效；连接
        时也会同步一次）。"""
        return self._act("VJ静音", self._set_mute)

    def _ensure_media_input(self, ws):
        """OBS 里缺媒体源（A/B 触发视频对 + D 默认源）时在当前活动场景
        自动补建（等比铺满画布），连接后即可用，无需手动摆源；并按 OBS
        实况校准活动侧：单侧可见=认该侧；多显（断链断在换切半途）=按记账
        侧归一——_swap 开新侧即翻账，记账侧=换切意图的落点侧，关掉其余；
        全隐只记账不动可见性。默认源内容按 cfg 对账（规则 7 常驻预载）。
        预载记账也按 OBS 实况对账（OBS 重启=源重建为空，防 UI 假显「已
        预载」）。幂等。"""
        scene = ws.request("GetCurrentProgramScene")["currentProgramSceneName"]
        ids = {self._a_name(): (scene, self._ensure_side(
                   ws, scene, self._a_name())),
               self._b_name(): (scene, self._ensure_side(
                   ws, scene, self._b_name())),
               self._d_name(): (scene, self._ensure_side(
                   ws, scene, self._d_name()))}
        self._item_ids = ids
        items = ws.request("GetSceneItemList", {"sceneName": scene})
        ena = {i["sourceName"]: i["sceneItemEnabled"]
               for i in items["sceneItems"] if i["sourceName"] in ids}
        names = {"A": self._a_name(), "B": self._b_name(),
                 "D": self._d_name()}
        vis = [s for s, n in names.items() if ena.get(n)]
        if len(vis) == 1:
            self._active = vis[0]
            if vis[0] in ("A", "B"):
                self._last_video_side = vis[0]
        elif len(vis) > 1:
            keep = self._active if self._active in vis else vis[0]
            self._active = keep
            if keep in ("A", "B"):
                self._last_video_side = keep
            for s in vis:
                if s != keep:
                    ws.request("SetSceneItemEnabled", {
                        "sceneName": scene,
                        "sceneItemId": ids[names[s]][1],
                        "sceneItemEnabled": False})
        # 默认源预载记账按 D 的实际内容对账：OBS 重启/切场景集后 D 可能
        # 为空或已被换文件；只记路径的旧记账会让"路径相同"误跳过装载，
        # 把空源上屏（规则 1/7）
        try:
            st = ws.request("GetInputSettings", {"inputName": self._d_name()})
            f = (st.get("inputSettings") or {}).get("local_file") or ""
            self._default_loaded = (os.path.normcase(os.path.abspath(f))
                                    if f else None)
        except (ObsError, OSError, KeyError):
            self._default_loaded = None
        try:
            self._reconcile_default(ws)     # D 隐藏时装载/清空默认视频
        except (ObsError, OSError) as e:
            self.last_error = "默认 VJ 预载失败：%s" % e
        try:
            st = ws.request("GetInputSettings", {
                "inputName": self._hidden_name()})
            f = st.get("inputSettings", {}).get("local_file") or ""
            # 对账只降级不升级：预载意图在场时按 OBS 实况验证（OBS 重启
            # 源重建为空→清意图，UI 不假显）；无意图不反推——换切后隐藏
            # 侧残留的上一条视频不得亮成「已预载」（与 _swap 归零口径
            # 一致，审计 P2-1）
            if self._hidden_file is not None and \
                    (os.path.basename(f) if f else None) != self._hidden_file:
                self._hidden_file = None
                self._hidden_path = None
        except (ObsError, OSError, KeyError):
            self._hidden_file = None
            self._hidden_path = None

    def retire_names(self, old_a):
        """mediaInput 改名后的旧源对清理（设置保存链调用，工作线程执行）：
        旧 A/旧 B/旧默认源输入连同场景项删除——留着会在场景里成为孤儿源。
        删除后就地重跑连接校准补建新名三源并摆正可见性——连接校准只在
        重连时自动跑，此处不补建的话改名后首次媒体动作会对不存在的输入
        报错断链（审计 P1-1）。"""
        if not old_a:
            return
        def do(ws):
            for name in (old_a, old_a + " B", old_a + " 默认"):
                try:
                    ws.request("GetInputSettings", {"inputName": name})
                except (ObsError, OSError):
                    continue                       # 本来就不存在
                scene = ws.request("GetCurrentProgramScene")[
                    "currentProgramSceneName"]
                items = ws.request("GetSceneItemList", {"sceneName": scene})
                for it in items["sceneItems"]:
                    if it["sourceName"] == name:
                        try:
                            # obs-websocket 要 sceneName + sceneItemId；
                            # 传整条列表项（旧写法）会 MissingRequestField
                            # 被拒——删除静默失败，全靠 RemoveInput 的级联
                            ws.request("RemoveSceneItem", {
                                "sceneName": scene,
                                "sceneItemId": it["sceneItemId"]})
                        except (ObsError, OSError):
                            pass
                ws.request("RemoveInput", {"inputName": name})
                self._item_ids.pop(name, None)
            self._hidden_file = None
            self._hidden_path = None
            self._default_loaded = None     # D 源已删：预载记账作废
            self._active = "A"              # 旧源已删：活动侧记账归零，
            self._last_video_side = "A"     # 否则 _reconcile_default 见
            #                                 "_active==D" 跳过新 D 的预载
            self._media_gen += 1      # 名字已换：在途提交作废
            self._ensure_media_input(ws)           # 就地补建新名三源
        return self._act("清理旧媒体源", do)

    def media_state(self):
        """查媒体源实况（OBS_MEDIA_STATE_* 字符串，可见侧），连不上返回
        None。"""
        with self._lock:
            if not self._ws:
                return None
            try:
                return self._ws.request("GetMediaInputStatus", {
                    "inputName": self._active_name()
                }, timeout=0.5).get("mediaState")
            except (ObsError, OSError):
                return None

    def apply_projector(self):
        """按 cfg['projectorMonitor']（本机屏名，空=无）把节目画面全屏投影
        过去；开成新投影后才关旧投影（换屏不留双份；OBS 侧屏数不符开不成时
        旧投影保留不黑场）。屏名对 OBS 侧先按名匹配，取不到再按 (y,x) 排名
        兜底；配置的屏本机都不在了只报错不动手。"""
        val = self.cfg.get("projectorMonitor", "")
        if isinstance(val, int):        # 旧版语义（OBS 索引）：-1=无
            if val < 0:
                return self.close_projector()
            return self._act("投影", lambda ws: ws.request(
                "OpenVideoMixProjector", {
                    "videoMixType": "OBS_WEBSOCKET_VIDEO_MIX_TYPE_PROGRAM",
                    "monitorIndex": val}))
        name = (val or "").strip()
        if not name or name == "无":
            return self.close_projector()
        wins = list_screens()
        me = next((m for m in wins if m[0] == name), None)
        if me is None:
            self.last_error = "配置的显示器「%s」当前不在线" % name
            return False
        rank = wins.index(me)           # 屏名对不上 OBS 命名时按整序排名兜底

        def do(ws):
            obss = ws.request("GetMonitorList")["monitors"]
            obss.sort(key=lambda m: (m["monitorPositionY"],
                                     m["monitorPositionX"]))
            hits = [m for m in obss if _screen_match(m["monitorName"], name)]
            # 命中子集按 (y,x) 排序取首：本机同名屏已在 list_screens 加 (N)
            # 序号唯一化，配置名只对应唯一物理屏
            if hits:
                hits.sort(key=lambda m: (m["monitorPositionY"],
                                         m["monitorPositionX"]))
                idx = hits[0]["monitorIndex"]
            elif rank < len(obss):
                idx = obss[rank]["monitorIndex"]
            else:
                raise _MediaFail("OBS 只见到 %d 块屏" % len(obss))
            ws.request("OpenVideoMixProjector", {
                "videoMixType": "OBS_WEBSOCKET_VIDEO_MIX_TYPE_PROGRAM",
                "monitorIndex": idx})

        # 打开前快照旧投影窗句柄：新投影窗与旧窗同匹配器（标题含投影/
        # Projector），成功后全量扫射会把新窗一起误杀=全场无投影（复审
        # 攻击轮 Critical）——只对快照里的旧窗发 WM_CLOSE
        old_wins = obs_projector_windows()
        ok = self._act("投影", do)
        if ok:
            for hwnd, _t in old_wins:
                _user32.PostMessageW(hwnd, _WM_CLOSE, 0, 0)
        return ok

    def close_projector(self):
        """关掉全部 OBS 投影窗口（协议无关闭请求，走 WM_CLOSE）。永不抛。"""
        try:
            close_obs_projectors()
            return True
        except Exception as e:          # EnumWindows/消息异常不进主线程
            self.last_error = "关闭投影窗口失败：%s" % e
            return False

    def _act(self, label, fn, abort_ok=False):
        with self._lock:
            if not self._ws:
                self.last_error = "未连接 OBS：启动中或断线"
                self._committing = False    # 断链=提交必作废，标志不得卡死
                return False
            try:
                fn(self._ws)
                self.last_error = ""
                return True
            except _Abort:
                if not abort_ok:
                    self.last_error = "%s：已作废" % label
                return False
            except _MediaFail as e:
                self.last_error = "%s：%s" % (label, e)
                return False
            except (ObsError, OSError) as e:
                self.last_error = "%s：%s" % (label, e)
                try:
                    self._ws.close()
                except OSError:
                    pass
                self._ws = None
                self._connected_notified = False   # 断链=纪元复位，重连必再通知
                self._item_ids = {}    # 场景项 id 缓存作废：重连后按实况重建
                # 断线后 OBS 场景可能已变（重启/切场景集）：默认预载与活动侧
                # 记账作废，重连校准时按实况重建（防空 D 源被"零装载"上屏）
                self._default_loaded = None
                self._active = "A"
                self._last_video_side = "A"
                self._committing = False    # 断链=在途提交作废
                return False

    def _abs_path(self, file_rel):
        root = self.cfg.get("videoRoot", "")
        if not root:
            return None     # 根未设/已清空：不落到进程 CWD 探测
        cand = os.path.join(root, file_rel)
        if os.path.exists(cand):
            return os.path.abspath(cand)
        # 允许只填文件名：在视频库里按 basename 找（全库精确优先），宽松
        # 匹配「编号+空格」开头（`4 开场钢琴.mp4` ↔ 4.mp4）其次，同编号
        # 多个取自然排序第一个——库清单只扫一遍复用（原两次全量 os.walk，
        # 大库每切歌翻两遍树）
        name = os.path.basename(file_rel)
        m = re.match(r"(\d+)", name)
        files = scan_videos(root)       # 单扫复用
        for rel in files:
            if os.path.basename(rel) == name:
                return os.path.abspath(os.path.join(root, rel))
        if m is not None:
            for rel in files:
                bm = re.match(r"(\d+)\s", os.path.basename(rel))
                if bm and bm.group(1) == m.group(1):
                    return os.path.abspath(os.path.join(root, rel))
        return None

    # ---- 连接循环（RESYNC） ----

    def _connect_loop(self):
        while not self._stop.is_set():
            if not self.enabled:
                time.sleep(1)
                continue
            try:
                fresh = self._ensure_obs_running()
                ws = ObsWs(self.cfg.get("host", "127.0.0.1"),
                           int(self.cfg.get("port", 4455)),
                           (self.cfg.get("password", "")
                            or read_obs_websocket_password()), timeout=5)
                ws.request("GetVersion")  # 探活
                self._ensure_media_input(ws)  # 缺「舞台视频」源就在活动场景补建
                if fresh:                 # 本次拉起的 OBS：掐掉上次退出时
                    try:                  # 残留文件的自动续播
                        self._stop_and_forget(ws)
                    except (ObsError, OSError):
                        pass
                mute_err = ""
                try:                      # 静音偏好随每次连接同步（回调前，
                    self._set_mute(ws)    # 契约=Tk 回调不重放静音）
                except (ObsError, OSError) as e:
                    # 不断链（连接健康，仅该请求失败——老版 OBS 无
                    # SetInputAudioMonitorType 即此症状）：接管时浮出到
                    # last_error，不静默吞
                    mute_err = "VJ静音同步失败：%s" % e
                if self._stop.is_set():       # 退出竞态：握手完成也别再接管
                    try:
                        ws.close()
                    except OSError:
                        pass
                    break
                with self._lock:
                    self._ws = ws
                    self.last_error = mute_err
                    first_notify = not self._connected_notified
                    self._connected_notified = True
                if first_notify and self.on_connected:
                    try:
                        self.on_connected()
                    except Exception as e:
                        self.last_error = "连接通知回调异常: %s" % e
                # 挂起等断线/停用：探活健康=保持现有连接。探活成功若落回
                # 循环顶部会每 healthSec 整轮重建连接+重同步静音，OBS 混音器
                # 手动调整 ≤30s 被打回=「VJ 静音不稳定」根因（11-15 定案）
                while not self._stop.is_set():
                    self._stop.wait(self.cfg.get("healthSec", 30))
                    if self._stop.is_set():
                        break
                    if not self.enabled:  # 被关掉：主动断开，下轮睡眠
                        with self._lock:
                            if self._ws:
                                self._ws.close()
                                self._ws = None
                            self._connected_notified = False
                            self._committing = False
                        break
                    with self._lock:
                        if not self._ws:
                            break         # 动作失败断链：回外循环重连
                        try:
                            self._ws.request("GetVersion", timeout=3)
                        except (ObsError, OSError):
                            try:
                                self._ws.close()
                            except OSError:
                                pass
                            self._ws = None
                            self.last_error = "连接已断开，正在重连…"
                            self._connected_notified = False
                            self._committing = False
                            break
                if self._stop.is_set():
                    break
            except (ObsError, OSError) as e:
                self.last_error = str(e)
                with self._lock:
                    self._ws = None
                    self._connected_notified = False
                    self._committing = False
                self._stop.wait(self.cfg.get("retrySec", 5))
            except Exception as e:
                # 重连线程绝不允许静默死亡（死=OBS 永不重连、VJ 链全灭且
                # 零日志）：捕获面以外的逃逸者（obs_ws json.loads 的
                # ValueError 族、_ensure_media_input 的 KeyError 等响应
                # 形状异常）同样按断线处理进重连；last_error 带异常源行，
                # 逃逸面至少能定位到行
                origin = ""
                tb = traceback.extract_tb(sys.exc_info()[2])
                if tb:
                    f = tb[-1]
                    origin = "%s:%d " % (os.path.basename(f.filename),
                                         f.lineno)
                self.last_error = "连接循环异常，已恢复：%s%s: %s" % (
                    origin, type(e).__name__, e)
                with self._lock:
                    self._ws = None
                    self._connected_notified = False
                    self._committing = False
                try:
                    self._stop.wait(self.cfg.get("retrySec", 5))
                except Exception:
                    time.sleep(5)

    def _ensure_obs_running(self):
        """OBS 没跑就拉起并等端口就绪；返回是否由本次拉起（True=冷启动）。"""
        if find_processes_by_prefix("obs64"):
            return False
        exe = self.cfg.get("obsExe") or autodetect_obs()
        if not exe or not os.path.exists(exe):
            raise ObsError("找不到 obs64.exe，请在 config.json obs.obsExe 指定")
        if not self.cfg.get("autoStart", True):
            raise ObsError("OBS 未运行")
        r = launch_detached(exe, "--disable-shutdown-check --minimize")
        if r <= 32:
            raise ObsError("启动 OBS 失败，代码 %s" % r)
        # 等端口就绪（OBS 起来要几秒）
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                with socket.create_connection(
                        (self.cfg.get("host", "127.0.0.1"),
                         int(self.cfg.get("port", 4455))), timeout=1):
                    return True
            except OSError:
                time.sleep(1)
        raise ObsError("OBS 已启动但 30 秒内 4455 端口没就绪，"
                       "请检查 OBS 的 WebSocket 服务器设置是否启用")

    # 公开别名：GUI/web 层冷启动拉起用，不直取私有段（评审 Minor）
    ensure_obs_running = _ensure_obs_running
