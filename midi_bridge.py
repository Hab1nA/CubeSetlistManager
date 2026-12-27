# -*- coding: utf-8 -*-
"""MIDI→OBS 触发桥：监听 loopMIDI 虚拟端口，音符→播放/停止指定视频。

链路：Cubase MIDI 轨(指定位置画音符) → loopMIDI 虚拟端口 → 本脚本
     → 复用 obs_ctrl.ObsController → obs-websocket → OBS 媒体源 A/B 双侧
     （「舞台视频」+「舞台视频 B」，双源无黑闪换切，见 obs_ctrl）
纯标准库：MIDI 收发走 win32 winmm(ctypes) 短消息，不依赖 mido/rtmidi
（python-rtmidi 1.5.8 在本机 Python 3.14 下 import 即崩，实测）。
用法：
  python midi_bridge.py               # 监听（自动拉起 OBS、断线重连）
  python midi_bridge.py --send 72     # 不经 Cubase，向 loopMIDI 发测试音符
Cubase 侧：新建 MIDI 轨（非乐器轨），输出端口选 loopMIDI Port，
在触发位置画音符：C4(72)→1.mp4、C#4(73)→2.mp4 …（只认 Note On，音符长度
无所谓；0.16.2 起锚点对齐 Cubase 显示，72 起才是 VJ 区）。
预载事务键 C2(48)：C2 on 开事务 → 事务内槽位音符选定唯一目标装入隐藏源
（不播不响）→ C2 off 首帧就绪后立即上屏（A/B 互换后台）。两种写法：
提前数拍按住 C2、到目标时刻松开（准点切换）；或与槽位音符几乎同时按下
后立即松开（按下即确认）。不按 C2 时槽位音符单独到达=直接触发（旧工程
无需改动）。一次事务只提交一个目标；停止/回零/全停/换歌/102 熄屏自动
取消事务。VJ 页格子紫色描边=待提交；格子点击仍切三态。
完整规格见 docs/VJ设计与演出复查.md §5。
视频文件名支持「编号 空格 自定义名」如 `4 开场钢琴.mp4`，按编号匹配；
纯编号 `4.mp4` 优先。
暂停跟随（可选）：走带 → 工程同步设置 → 传输，勾选“MIDI 时码输出”
（MTC），目的地选 loopMIDI Port（建议存进工程模板）。收到时码四分之一帧
=在播，断流=暂停视频（定格）；恢复=继续播放。暂停态磁吸对齐到触发音符
上起播时，以音符切换为准（短暂抑制恢复，旧视频不闪现）。
不发时码则此功能不启用。MIDI 时钟（F8）不是位置来源，只作诊断计数。
"""
import collections
import ctypes
import json
import os
import queue
import sys
import threading
import time
import winreg
from ctypes import wintypes

import mtc
from obs_ctrl import ObsController, launch_detached

PORT_HINT = "loopMIDI Port"   # 默认端口全名；不能宽匹配 loopMIDI，否则会误开「Keyboard Automation」端口
CLOCK_TIMEOUT = 0.25   # 这么久没有走带时码（QF）就视为暂停/停止
POLL_SEC = 0.1         # 看门狗轮询间隔
NOTE_SUPPRESS = 0.2    # 音符到达后此窗口内不恢复旧视频（磁吸对齐音符起播时，切换归音符管）
FALLBACK_PROBE_SEC = 0.4   # 默认回落 ENDED 探测节流：未节流时每个轮询
                           # （100ms）都会发一次 GetMediaInputStatus
ENTRY_END_GRACE = 4.0      # 曲终自动停标记的过期门：标记后走带仍持续播放
                           # 超过这么久=停走带指令没生效（不是正常曲终），
                           # 清标记。> AdvanceWatch 的 3s 停走带重试间隔，
                           # 慢停不会被误清；曲间空档无论多长都保持
# C4(72) → 1.mp4，向上每个音顺延：C#4(73) → 2.mp4 … F6(101) → 30.mp4
NOTE_MAP = {n: "%d.mp4" % (n - 71) for n in range(72, 102)}
NOTE_MAP[102] = None  # F#6 → 熄屏
# 源「已无可播画面」的媒体态：ENDED=播完、STOPPED=被外力停掉、
# ERROR=起不来。回落/暂停判定都按这组处理（STOPPED 只会在换切锁定后
# 稳定出现，不会把换切中途的瞬态误判成结束）
MEDIA_DONE = ("OBS_MEDIA_STATE_ENDED", "OBS_MEDIA_STATE_STOPPED",
              "OBS_MEDIA_STATE_ERROR")
# 预载事务键 C2(48)：C2 on 开事务 → 事务内槽位音符选定唯一目标装载到
# 隐藏侧 → C2 off 提交上屏（首帧 READY 才交换）；无 C2 时槽位音符=旧
# 行为直接触发。熄屏(102) 不受修饰。完整规则与工程写法见
# docs/VJ设计与演出复查.md §5。VJ 端口上 48 此前零定义，无冲突。
PRELOAD_KEY = 48
PRELOAD_SETTLE_SEC = 3.0   # 提交等待装载落账上限（短按场景）


def default_target(cfg):
    """cfg.obs.videoDefault 槽位号 → NOTE_MAP 名义文件（"4"→"4.mp4"，实际
    文件由 set_media/_abs_path 宽松匹配解析）；未设/非数字/槽位无效=None
    （31→102 是熄屏位：默认回落没有熄屏语义）。"""
    d = str(cfg.get("videoDefault") or "").strip()
    if not d.isdigit():
        return None
    f = NOTE_MAP.get(int(d) + 71)
    return f if isinstance(f, str) else None

_winmm = ctypes.WinDLL("winmm")
_MIM_DATA = 0x3C3         # 短消息到达（本机驱动实测：回调模式也走 MM_MIM_* 常量）
_MIM_MOREDATA = 0x3CC     # 回调跟不上时改投此码（MM_MIM_MOREDATA），载荷与
                          # DATA 相同——不同样处理就会静默丢消息。0x3C5 是
                          # MM_MIM_ERROR（Windows SDK mmsyscom.h 实证）。
_MIM_LONGDATA = 0x3C4     # SysEx 缓冲收满（须先 AddBuffer 投缓冲，否则 SysEx 被静默丢弃）
_MIM_LONGERROR = 0x3C6    # SysEx 接收错误（缓冲同样要回收重投；旧值 0x3C2 是 MIM_CLOSE，错装）
_MIM_CLOSE = 0x3C2        # 口关闭=设备被移除/loopMIDI 端口被删（winmm 热拔通知，11-11 修正）
_CALLBACK_FUNC = 0x30000
_Proc = ctypes.WINFUNCTYPE(None, wintypes.HANDLE, ctypes.c_uint,
                           ctypes.c_size_t, ctypes.c_size_t, ctypes.c_size_t)


class _MIDIHDR(ctypes.Structure):
    """midiInAddBuffer 的缓冲头。lpData/dwBytesRecorded 是回调侧只读、
    专线侧消费的字段；缓冲字节块必须与头同被 MidiIn 实例持有（ctypes
    不保活所指内存），直到 Unprepare 后随对象释放。
    dwReserved 按 SDK 是 DWORD_PTR[8]（mmeapi.h）——少声明会让 MMSYSTEM
    对系统保留区的写入越过 ctypes 分配的堆块。"""
    _fields_ = [("lpData", ctypes.c_void_p),
                ("dwBufferLength", wintypes.DWORD),
                ("dwBytesRecorded", wintypes.DWORD),
                ("dwUser", ctypes.c_size_t),
                ("dwFlags", wintypes.DWORD),
                ("lpNext", ctypes.c_void_p),
                ("reserved", ctypes.c_size_t),
                ("dwOffset", wintypes.DWORD),
                ("dwReserved", ctypes.c_size_t * 8)]


_winmm.midiInOpen.argtypes = (ctypes.POINTER(wintypes.HANDLE), ctypes.c_uint,
                              _Proc, ctypes.c_size_t, wintypes.DWORD)
_winmm.midiOutOpen.argtypes = (ctypes.POINTER(wintypes.HANDLE), ctypes.c_uint,
                               _Proc, ctypes.c_size_t, wintypes.DWORD)
_winmm.midiInPrepareHeader.argtypes = (wintypes.HANDLE,
                                       ctypes.POINTER(_MIDIHDR), wintypes.UINT)
_winmm.midiInUnprepareHeader.argtypes = (wintypes.HANDLE,
                                         ctypes.POINTER(_MIDIHDR),
                                         wintypes.UINT)
_winmm.midiInAddBuffer.argtypes = (wintypes.HANDLE, ctypes.POINTER(_MIDIHDR),
                                   wintypes.UINT)
_winmm.midiOutPrepareHeader.argtypes = (wintypes.HANDLE,
                                        ctypes.POINTER(_MIDIHDR),
                                        wintypes.UINT)
_winmm.midiOutUnprepareHeader.argtypes = (wintypes.HANDLE,
                                          ctypes.POINTER(_MIDIHDR),
                                          wintypes.UINT)
_winmm.midiOutLongMsg.argtypes = (wintypes.HANDLE, ctypes.POINTER(_MIDIHDR),
                                  wintypes.UINT)

MHDR_DONE = 0x1           # 头已由驱动回收（SysEx 发毕）
_SYSEX_DONE_TIMEOUT = 0.5  # 等驱动的上限：轮询到点强制收尾，头不泄漏
_SYSEX_STUCK = []         # DONE 超时未回收的头：驱动仍持有 lpData，Unprepare
                          # 会失败且释放缓冲=use-after-free——持引用到进程退出


class _InCaps(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD),
                ("vDriverVersion", wintypes.UINT),
                ("szPname", ctypes.c_char * 32), ("dwSupport", wintypes.DWORD)]


class _OutCaps(ctypes.Structure):
    _fields_ = [("wMid", wintypes.WORD), ("wPid", wintypes.WORD),
                ("vDriverVersion", wintypes.UINT),
                ("szPname", ctypes.c_char * 32),
                ("wTechnology", wintypes.WORD), ("wReserved1", wintypes.WORD),
                ("dwSupport", wintypes.DWORD)]


def _pick(pairs, hint=PORT_HINT):
    hits = [(i, n) for i, n in pairs if hint in n]
    return hits[0] if hits else None


# ---- 公开包装（GUI/e2e 层取端口清单与口名；业务层直取模块私有段无契约
# 保护，内部重构会无声打断——评审 Minor）----

def in_devices():
    return _in_devices()


def out_devices():
    return _out_devices()


def pick(pairs, hint=PORT_HINT):
    return _pick(pairs, hint)


def loopmidi_exe():
    return _loopmidi_exe()


# ---- winmm 专线：open/close 统一走专职线程 ----
# winmm 的 close 在 Win11 走进程级锁（见 MidiIn.close 注释），回调密集时
# 最坏无限挂死，open 同锁。这些调用此前大量落在 GUI 主线程（端口热切换/
# 退出/每 10s 踩钉重连/录制开关），一次挂死=主线程停摆=黑面+指令积压。
# 专职线程串行执行所有 winmm open/close，调用方限时等待：超时即放弃等待，
# 迟到结果由内部弃单回收（不漏句柄），主线程从此不被 winmm 挂死。
IO_TIMEOUT = 3.0
_io_q = queue.Queue()
_io_stuck = False             # 专线毒化标志：某条 job 超过等待时限仍在跑
_io_ticket = 0                # 递增 job 票号（入队时分配）
_io_done_ticket = 0           # 最近一条了结 job 的票号（毒化置位因果锚）
_io_stuck_lock = threading.Lock()


def _io_worker():
    global _io_stuck
    while True:
        job = _io_q.get()
        with _io_stuck_lock:
            _io_stuck = False    # 上一条已了结（正常完成/迟到完成/异常）
        try:
            job()
        except BaseException:
            pass                # 专线绝不死；成功/失败语义由 job 自行记账
        with _io_stuck_lock:
            _io_stuck = False


_io_thread = threading.Thread(target=_io_worker, daemon=True,
                              name="winmm-io")
_io_thread.start()


def run_io(fn, timeout=None):
    """fn 在 winmm 专线上串行执行，调用方至多等 timeout 秒（None=模块默认
    IO_TIMEOUT，调用时求值便于测试桩改写）。返回 (done, value)：
    done=False=超时（fn 仍会迟到执行，返回值弃置——需要「迟到自知」的
    操作在 fn 里读共享 state，见 open_in）。等到了异常则原样抛出。
    专线线程内重入直接执行（否则自己等自己=必然超时假象）。
    毒化熔断：挂死 job 占住串行队列时，后续操作快速失败（等了也白等），
    直到挂死 job 迟到了结自动解除——置位以票号为因果锚（复审 H1/R3-3）：
    入队时领票 _io_ticket，job 了结时回填 _io_done_ticket；超时置位仅当
    「自己的票还没被回填」，job 恰在唤醒延迟窗口内迟到完成则后到置位被
    拒（H1），前面排队的 job 先完成也不误伤本 job 的置位资格（R3-3）。
    close 类不需要等待语义，走 post_io（fire-and-forget，终审 F1）。"""
    global _io_stuck, _io_ticket, _io_done_ticket
    if timeout is None:
        timeout = IO_TIMEOUT
    if threading.current_thread() is _io_thread:
        return True, fn()
    with _io_stuck_lock:
        stuck = _io_stuck
        _io_ticket += 1
        my = _io_ticket
    if stuck:
        return False, None
    done = threading.Event()
    box = {}

    def job():
        global _io_done_ticket          # 嵌套函数须自行声明：run_io 的
        try:                            #   global 不传导到闭包内层
            box["r"] = fn()
        except BaseException as e:
            box["e"] = e
        finally:
            with _io_stuck_lock:        # 了结回填自己的票（串行队列单调）
                _io_done_ticket = my
            done.set()

    _io_q.put(job)
    if not done.wait(timeout):
        with _io_stuck_lock:
            if _io_done_ticket < my:    # 本票未回填=我们这条 job 还在跑
                _io_stuck = True
        return False, None
    if "e" in box:
        raise box["e"]
    return True, box.get("r")


def open_in(idx, proc, timeout=None):
    """在专线 midiInOpen+Start（限时等待）。返回 (HANDLE, None) 或
    (None, 错误文案)。超时弃单：job 迟到执行后自查弃单标志，即开即回收，
    绝不泄漏已打开的句柄。"""
    if timeout is None:
        timeout = IO_TIMEOUT
    h = wintypes.HANDLE()
    state = {"dead": False}
    result = {}

    def job():
        r = _winmm.midiInOpen(ctypes.byref(h), idx, proc, 0, _CALLBACK_FUNC)
        if r:
            result["err"] = "midiInOpen 失败，code %d，端口被占用？" % r
            return
        rs = _winmm.midiInStart(h)
        if rs:                      # Start 失败的口永不报错也没有数据=黑口，
            _winmm.midiInClose(h)   #   比开口失败更糟——即收尾报错
            result["err"] = "midiInStart 失败，code %d" % rs
            return
        if state["dead"]:       # 等待方已放弃：即开即回收
            _winmm.midiInStop(h)
            _winmm.midiInReset(h)
            _winmm.midiInClose(h)
            result["err"] = "打开超时 %.0f 秒，弃单已回收" % timeout
            return
        result["ok"] = True

    t0 = time.monotonic()
    done, _ = run_io(job, timeout)
    if not done:
        state["dead"] = True        # 弃单 job 本就排在队列里会迟到执行并
                                    #   自查回收——无需宽限等待（复审 R3-4：
                                    #   原 0.5s no-op 宽限是死重+毒化期队列增长源）
        # 弃单微窗兜底：job 恰在 dead 检查后落位成功（dead 检查与 result
        # 写入之间只有两条语句）——短轮询复读 50ms，迟到成功补收尾，兑现
        # 「绝不泄漏已打开的句柄」承诺（评审 Minor：弃单 TOCTOU）
        deadline = time.monotonic() + 0.05
        while not result.get("ok") and time.monotonic() < deadline:
            time.sleep(0.002)
        if result.get("ok"):
            close_in(h)
            return None, "打开超时 %.0f 秒（迟到成功已回收）" % timeout
        if time.monotonic() - t0 < timeout / 2:
            # 没等到半程就回来=专线毒化快速失败（没等也没超时），文案须可辨
            return None, "MIDI 专线忙（前序作业挂死），已快速失败弃单"
    if result.get("ok"):
        return h, None
    return None, result.get("err") or "打开超时 %.0f 秒" % timeout


_close_guard = []           # 已收尾的句柄对象：close_in 幂等守卫。存对象
_close_guard_lock = threading.Lock()   # 本身（c_void_p 不可哈希），顺带持
# 引用防 id 复用误判——句柄数值会被系统回收复用，绝不能按数值判重


def post_io(fn):
    """fire-and-forget 入队（close 类收尾专用）：不等待、不超时、不置毒化。
    收尾 job 排在专线上串行迟到照常执行；挂死占线时排在挂死 job 后，挂死
    释放后顺序收尾（终审 F1：原 run_io 等待语义让主线程每个 close 白冻
    3s——文档承诺即刻返回、返回值又无人消费，纯白等；毒化期 force 入队
    依旧保证句柄必收尾，复审 M1 语义不变）。"""
    _io_q.put(fn)


def close_in(h, teardown=None):
    """在专线按官方收尾序 Stop→Reset→[teardown]→Close 关输入口。
    fire-and-forget：调用方（含主线程）即刻返回，收尾在专线串行完成
    （终审 F1）。teardown=Reset 返回缓冲后、Close 前的钩子（longdata 头
    Unprepare 用），异常吞掉绝不阻塞关闭。
    幂等守卫：对象层 close() 虽有 _h 置空，但两线程并发 close 可同时读
    到同一句柄；句柄值被系统回收复用后二次 close 会误关无关新口。
    迟到收尾的句柄值复用问题被单线程串行结构性排除：所有 winmm open/
    close 排同一条队列，迟到 Close 必然先于任何后续 open 执行——挂死
    释放进程锁与本 job 恢复在同一线程上连续发生，中间无插入窗口。"""
    with _close_guard_lock:
        if any(g is h for g in _close_guard):
            return
        _close_guard.append(h)

    def job():
        _winmm.midiInStop(h)
        _winmm.midiInReset(h)
        if teardown:
            try:
                teardown()
            except Exception:
                pass
        _winmm.midiInClose(h)

    post_io(job)


def open_out(idx, timeout=None):
    """在专线 midiOutOpen（限时等待）。返回 (HANDLE, None) 或
    (None, 错误文案)。输出方向与输入同锁，同走专线（复审 P1-2）；
    超时弃单与 open_in 同款即开即回收（复审 R3-2：迟到 open 成功后
    句柄不再无人认领）。"""
    if timeout is None:
        timeout = IO_TIMEOUT
    h = wintypes.HANDLE()
    state = {"dead": False}
    result = {}

    def job():
        r = _winmm.midiOutOpen(ctypes.byref(h), idx, _Proc(), 0, 0)
        if r:
            result["err"] = "midiOutOpen 失败，code %d" % r
            return
        if state["dead"]:           # 等待方已弃单：即开即回收
            _winmm.midiOutClose(h)
            result["err"] = "打开超时 %.0f 秒，弃单已回收" % timeout
            return
        result["ok"] = True

    done, _ = run_io(job, timeout)
    if not done:
        state["dead"] = True
    if result.get("ok"):
        return h, None
    return None, result.get("err") or "打开超时 %.0f 秒" % timeout


def close_out(h):
    """在专线 midiOutClose。fire-and-forget（同 close_in，终审 F1）。"""
    def job():
        _winmm.midiOutClose(h)

    post_io(job)


def send_sysex_h(h, data, timeout=1.0):
    """在已开的 OUT 口同步发一条 SysEx（全流程一个专线 job：Prepare→
    LongMsg→轮询 MHDR_DONE→Unprepare；失败路径同样 Unprepare，头不泄漏。
    低频定长消息不做缓冲池（对照 MidiIn 收方向的池纪律：发送无回调回收
    问题，DONE 轮询上限兜底驱动不回——超时未回收的头挂 _SYSEX_STUCK 保引用，
    绝不 Unprepare 未 DONE 的缓冲=use-after-free）。返回 None 或错误文案。"""
    result = {}
    state = {"dead": False}

    def job():
        if state["dead"]:                       # 等待方已弃单：迟到不打扰 DAW
            result["err"] = "已超时弃单，迟到发送被丢弃"
            return
        n = len(data)
        buf = (ctypes.c_ubyte * n)(*data)       # 字节块与头同被 job 持有
        hdr = _MIDIHDR()
        hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
        hdr.dwBufferLength = n
        size = wintypes.UINT(ctypes.sizeof(hdr))
        if _winmm.midiOutPrepareHeader(h, ctypes.byref(hdr), size):
            result["err"] = "midiOutPrepareHeader 失败"
            return
        r = _winmm.midiOutLongMsg(h, ctypes.byref(hdr), size)
        if r:
            _winmm.midiOutUnprepareHeader(h, ctypes.byref(hdr), size)
            result["err"] = "midiOutLongMsg 失败，code %d" % r
            return
        deadline = time.time() + _SYSEX_DONE_TIMEOUT
        while not hdr.dwFlags & MHDR_DONE:
            if time.time() >= deadline:
                _SYSEX_STUCK.append((h, hdr, buf))
                result["err"] = "SysEx 完成超时，缓冲由驱动持有，进程退出回收"
                return
            time.sleep(0.002)
        _winmm.midiOutUnprepareHeader(h, ctypes.byref(hdr), size)

    done, _ = run_io(job, timeout)
    if not done:
        state["dead"] = True
        return "SysEx 发送超时 %.1f 秒" % timeout
    return result.get("err")


def send_sysex(idx, data, timeout=None):
    """一次性打开 OUT 口发一条 SysEx 再关闭（探针/命令行用；App 常驻口
    走 send_sysex_h）。返回 None 或错误文案。"""
    h, err = open_out(idx, timeout)
    if h is None:
        return err
    try:
        return send_sysex_h(h, data, timeout)
    finally:
        close_out(h)


def send_cc_h(h, ch, cc, val, timeout=1.0):
    """在已开的 OUT 口发一条 CC（midiOutShortMsg 同步短消息：无 SysEx 的
    prepare/DONE 轮询环节，同样走专线序）。返回 None 或错误文案。"""
    result = {}

    def job():
        r = _winmm.midiOutShortMsg(
            h, 0xB0 | (ch & 0xF) | ((cc & 0x7F) << 8) | ((val & 0x7F) << 16))
        if r:
            result["err"] = "midiOutShortMsg 失败，code %d" % r

    done, _ = run_io(job, timeout)
    if not done:
        return "CC 发送超时 %.1f 秒" % timeout
    return result.get("err")


def _in_devices():
    # 用 A 版查询：W 版对 teVirtualMIDI/Rubix 等驱动返回 INVALPARAM，名字拿不到
    def job():
        out = []
        for i in range(_winmm.midiInGetNumDevs()):
            c = _InCaps()
            if _winmm.midiInGetDevCapsA(ctypes.c_uint(i), ctypes.byref(c),
                                        ctypes.sizeof(c)) == 0:
                out.append((i, c.szPname.decode("mbcs")))
        return out
    return _enum_devices(job, _in_cache_holder)


def _out_devices():
    def job():
        out = []
        for i in range(_winmm.midiOutGetNumDevs()):
            c = _OutCaps()
            if _winmm.midiOutGetDevCapsA(ctypes.c_uint(i), ctypes.byref(c),
                                         ctypes.sizeof(c)) == 0:
                out.append((i, c.szPname.decode("mbcs")))
        return out
    return _enum_devices(job, _out_cache_holder)


class _CacheHolder:
    """枚举 last-good 缓存：毒化/超时时返回最近一次成功清单——调用方
    （主线程 2s 轮询、设置页下拉）拿旧名单好过拿空名单误报「未找到」，
    更好过在挂死的进程锁上陪葬（复审 M3：枚举与 open/close 共锁，
    曾是熔断外的主线程残余挂点）。"""

    __slots__ = ("value",)

    def __init__(self):
        self.value = []


def _enum_devices(job, holder, timeout=1.0):
    done, out = run_io(job, timeout)
    if done and out is not None:
        holder.value = out
        return out
    return holder.value


_in_cache_holder = _CacheHolder()
_out_cache_holder = _CacheHolder()


class MidiIn:
    """winmm MIDI 输入口。
    on_note(note, vel)  只收 Note On(vel>0)（VJ 触发）
    on_mtc(data1)       MTC 四分之一帧数据字节（时码位置流）
    on_f8()             MIDI Clock 脉冲（迁移后仅诊断计数，不是位置来源）
    on_sysex(bytes)     SysEx 缓冲原始字节（MTC 全帧等；传了才挂 longdata
                        缓冲池——VJ 音符口零改动，SysEx 照旧被驱动丢弃）"""

    POOL_N = 4          # longdata 缓冲池：全帧稀疏（定位/停止时才有），
    POOL_SIZE = 256     # 4×256B 足够；池尽=新 SysEx 被驱动丢弃（无损降级）

    def __init__(self, name_sub, on_note, on_mtc=None, on_f8=None,
                 on_sysex=None):
        found = _pick(_in_devices(), name_sub)
        if found is None:
            sys.exit("没找到 %s 端口：请先安装并运行 loopMIDI 建一个虚拟端口"
                     % name_sub)
        idx, self.name = found
        self._on_note = on_note
        # note-off 分发按需挂载：note_handler 的返回函数带 .note_off 属性
        # （C2 预载修饰键的按住判定）；其它口（翻谱/时钟）的 on_note 无
        # 此属性=note-off 照旧被丢弃，零行为变化
        self._on_note_off = getattr(on_note, "note_off", None)
        # CC（All Notes Off/All Sound Off）用于取消预载事务：DAW 里手动停止
        # 或 panic 时 note-off 可能永远不来（§5.6）
        self._on_cc = getattr(on_note, "cc", None)
        self._on_mtc = on_mtc
        self._on_f8 = on_f8
        self._on_sysex = on_sysex
        self._cb = _Proc(self._dispatch)   # 必须持有引用，防止回调被 GC
        self._closing = False        # 本方 close 中：MIM_CLOSE 回调不算死亡；
                                     # 回调可能早于 open_in 返回，须先初始化
        self._dead = False           # MIM_CLOSE（非本方 close）=口已掉线
        h, err = open_in(idx, self._cb)    # 专线上限时打开（主线程不陪葬）
        if h is None:
            sys.exit(err)
        self._h = h
        self._done = collections.deque()   # 已完成的缓冲头地址 (addr, errored)
        self._done_lock = threading.Lock()
        self._scheduled = False
        self._hdrs = []                    # (hdr, buf) 同持：ctypes 不保活 buf
        if on_sysex is not None:
            post_io(lambda hh=h: self._setup_pool(hh))   # 专线投递：不在调用
            #   线程直呼 winmm（挂死/毒化时陪葬）；开窗几毫秒内的 SysEx 被
            #   驱动丢弃可接受（全帧只在停止/定位时才有，端口刚开必无）

    def _setup_pool(self, h):
        """prepare+投递缓冲池。个别失败只缩池不致命：4 缓冲对稀疏全帧
        足够；全部失败=longdata 静默停摆（QF 主路径不受影响）。"""
        for _ in range(self.POOL_N):
            buf = (ctypes.c_ubyte * self.POOL_SIZE)()
            hdr = _MIDIHDR()
            hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
            hdr.dwBufferLength = self.POOL_SIZE
            if _winmm.midiInPrepareHeader(
                    h, ctypes.byref(hdr), ctypes.sizeof(hdr)):
                continue
            if _winmm.midiInAddBuffer(
                    h, ctypes.byref(hdr), ctypes.sizeof(hdr)):
                _winmm.midiInUnprepareHeader(
                    h, ctypes.byref(hdr), ctypes.sizeof(hdr))
                continue
            self._hdrs.append((hdr, buf))

    def _dispatch(self, h, msg, inst, p1, p2):
        # 本方已进入关闭：驱动收尾窗口内迟到的消息一律不再派发——共享
        # 常驻 note_handler 后旧口尾流不得改写新口的 C2 事务/强显状态
        if self._closing:
            return
        # 回调线程零重活：longdata 只入队+按需派工，取字节/重投在专线
        if msg in (_MIM_DATA, _MIM_MOREDATA):
            status = p1 & 0xFF
            if status == 0xF1:
                if self._on_mtc:
                    self._on_mtc((p1 >> 8) & 0xFF)
            elif status == 0xF8:
                if self._on_f8:
                    self._on_f8()
            elif status & 0xF0 == 0x90 and (p1 >> 16) & 0xFF:
                self._on_note((p1 >> 8) & 0xFF, (p1 >> 16) & 0xFF)
            elif self._on_note_off is not None and (
                    status & 0xF0 == 0x80
                    or (status & 0xF0 == 0x90
                        and not (p1 >> 16) & 0xFF)):   # 0x90 vel0=note-off
                self._on_note_off((p1 >> 8) & 0xFF)
            elif self._on_cc is not None and status & 0xF0 == 0xB0:
                self._on_cc((p1 >> 8) & 0xFF)
        elif msg in (_MIM_LONGDATA, _MIM_LONGERROR) and p1:
            self._done_push(int(p1), msg == _MIM_LONGERROR)
        elif msg == _MIM_CLOSE and not self._closing:
            self._dead = True            # 设备移除/端口被删：GUI 自愈循环据此重开

    def _done_push(self, addr, errored):
        with self._done_lock:
            self._done.append((addr, errored))
            first = not self._scheduled
            self._scheduled = True
        if first:
            post_io(self._refeed)      # 复投递走 winmm 专线（串行于 close）

    def _refeed(self):
        """专线线程：消费完成缓冲——取字节→on_sysex→Unprepare/Prepare→
        AddBuffer 重投。与 close 收尾同队列串行，互不交错；_h 已空（收尾
        中/已关）只消费不重投（缓冲随实例存亡，不提前释放）。
        派工旗标在队空时同锁复位：清旗与入队判定同锁原子，回调侧要么
        赶上本批被消费、要么看到旗已复位自派新工——无丢失唤醒窗口。"""
        while True:
            with self._done_lock:
                item = self._done.popleft() if self._done else None
                if item is None:
                    self._scheduled = False
                    return
            addr, errored = item
            hh = self._h
            if not hh:
                continue
            try:
                hdr = _MIDIHDR.from_address(addr)
                if self._on_sysex is not None and not errored \
                        and hdr.dwBytesRecorded:
                    self._on_sysex(ctypes.string_at(
                        hdr.lpData, hdr.dwBytesRecorded))
                if _winmm.midiInUnprepareHeader(
                        hh, ctypes.byref(hdr), ctypes.sizeof(hdr)) == 0 \
                    and _winmm.midiInPrepareHeader(
                        hh, ctypes.byref(hdr), ctypes.sizeof(hdr)) == 0:
                    _winmm.midiInAddBuffer(
                        hh, ctypes.byref(hdr), ctypes.sizeof(hdr))
                else:
                    # 重投失败=该缓冲永久出局，池只缩不涨（STILLPLAYING/
                    # 错误风暴时全帧通道慢性耗尽）。不抛（专线绝不死），
                    # 静默缩池是既有语义。
                    pass
            except Exception:
                pass

    @property
    def dead(self):
        """口已掉线（MIM_CLOSE 送达且非本方 close）：设备拔出/loopMIDI
        端口被删。GUI 联动端口自愈循环据此把「已掉线」并入「未打开」
        重开；物理拔线与虚拟口删除走同一通知路径。"""
        return self._dead

    def close(self):
        """官方收尾序（微软/JUCE 口径）：Stop 切断本句柄投递 → Reset 兜底
        → [longdata 头 Unprepare] → Close。裸 Close 在回调密集时与回调
        执行存在竞态窗口，且 Win11 的 close 走进程级锁，最坏挂死后续
        open/close。在 winmm 专线上 fire-and-forget：调用方（含主线程）
        即刻返回，收尾排队迟到完成；幂等（二次 close 无操作）。"""
        h = self._h
        self._h = None
        self._closing = True   # 自己的 close 也会收到 MIM_CLOSE 回调，别误标死亡
        if h:
            # teardown 按「要求过 sysex」判（_hdrs 由专线异步填充，此刻可能
            # 还空）；专线串行保证 close job 前池已投完，逐头 Unprepare
            close_in(h, teardown=(lambda hh=h: self._unprepare_pool(hh))
                     if self._on_sysex is not None else None)

    def _unprepare_pool(self, h):
        for hdr, _buf in self._hdrs:
            _winmm.midiInUnprepareHeader(h, ctypes.byref(hdr),
                                         ctypes.sizeof(hdr))


class TransportSync:
    """跟随 Cubase 走带同步视频：收到走带脉冲=在播放；脉冲断流=暂停/停止。
    幕间循环视频例外：不随走带暂停（切定位点/工程走带停了也持续循环），
    只被新的 VJ 触发音符/熄屏/全停打断。
    默认回落（videoDefault）同族例外：一遍停视频播完（ENDED）后自动切到
    默认槽位循环填画面，回落中的视频同样不随走带暂停（_fallback_active
    旗标），只被新触发/熄屏/全停/回零收敛打断。
    首个脉冲到来才启用——没开时钟发送的工程行为与旧版完全一致（不会误暂停）。
    video_state: playing(在播) / paused(被走带暂停) / stopped(未触发或已熄屏)。
    回调线程只记账，所有 OBS 操作都在看门狗线程做（winmm 回调里禁网络）。"""

    def __init__(self, ctl, on_event=None):
        self.ctl = ctl
        self.on_event = on_event or (lambda msg: None)
        self._enabled = False
        self._last_pulse = 0.0
        self._last_note = 0.0
        self._fallback_probe_at = 0.0   # 默认回落探测节流时刻
        self.video_state = "stopped"
        self.current_video = None   # 最近成功触发的视频文件名（仅展示用）
        self._fallback_active = False   # 在播的是默认回落（poll 豁免判它）
        # 网页「强显」保持（VJ 页点击时走带停着也能播起来）：只豁免 poll
        # 的无脉冲暂停分支；走带一启动（on_clock 首帧）/暂停/停止/黑场/
        # 全停/新触发即清（play/resume/回零到首帧时码或后续动作才清，
        # 防命令发出到首帧间断流窗误暂停），之后完全回归 R5 走带跟随。
        self._forced = False
        # 曲终自动停标记：watch 判到条目结束→停走带期间置标记，走带断流按
        # 「正常曲终」处理（循环/默认背景不暂停，规则3）；非该窗口的走带
        # 中断=手动暂停/停止（循环/默认也冻结，规则5）。标记不按时间过期：
        # 曲间空档可以任意长（默认背景必须一直在屏），只在播放重新持续
        # ENTRY_END_GRACE 秒后（=停走带没生效）或本软件手动动作时清除。
        self._end_stop_at = 0.0
        # 手动暂停标记：非曲终窗口的走带中断冻结了在播视频（规则5）。
        # 置位后在走带恢复前不得被循环/默认背景豁免自动复活。
        self._manual_paused = False
        # 显式黑场标记（102/全停）：规则1的默认补屏不得覆盖，直到新 VJ
        # 信号/回零（规则4）
        self._blackout = False
        self._lock = threading.Lock()

    def is_following(self):
        return self._enabled

    def set_state(self, state):
        with self._lock:
            self.video_state = state
            if state != "paused":
                self._manual_paused = False
            self._forced = False

    def note_seen(self):
        with self._lock:
            self._last_note = time.time()

    def blackout(self):
        """显式黑场（102/全停/黑场按钮）状态收敛：stopped+清回落旗标+
        置显式黑场标记——规则1的默认补屏不得把它盖掉，直到新 VJ 信号或
        回零（规则4）。"""
        with self._lock:
            self.video_state = "stopped"
            self.current_video = None
            self._fallback_active = False
            self._blackout = True
            self._manual_paused = False
            self._forced = False

    def converge_stopped(self):
        """非显式黑场的收敛（无默认/默认缺失/改名清屏）：state 回 stopped
        但不置显式黑场标记——之后配置了默认仍可补屏（规则1）。"""
        with self._lock:
            self.video_state = "stopped"
            self.current_video = None
            self._fallback_active = False
            self._manual_paused = False
            self._forced = False

    def blackout_active(self):
        with self._lock:
            return self._blackout

    def mark_entry_end(self):
        """条目到结尾（自动停走带/推进）：随后断流属正常曲终，循环/默认
        背景保持（规则3）。标记一直有效到「播放重新持续 ENTRY_END_GRACE
        秒」或本软件手动动作——曲间空档多长都不误暂停背景。"""
        with self._lock:
            self._end_stop_at = time.time()

    def entry_end_pending(self):
        with self._lock:
            return self._end_stop_at > 0.0

    def mark_manual(self, clear_forced=True):
        """用户手动走带动作（本软件暂停/停止/播放/回零）：解除曲终标记
        ——随后的断流按手动暂停处理（规则5）。clear_forced=True（默认，
        暂停/停止）同时解除强显保持；play/resume/回零传 False：命令发出
        到首帧 MTC 脉冲之间仍有断流窗口，提前清会让 poll 把强显视频暂停
        （定位点 play 的 GOTO 等待窗必现），交给 on_clock 首帧脉冲清。"""
        with self._lock:
            self._end_stop_at = 0.0
            if clear_forced:
                self._forced = False

    def clear_forced(self):
        """只清强显保持、不动曲终窗口（曲终窗内用户仍按停止：窗口归 R3
        保住循环/默认背景，强显一遍停的保持交给 poll 正常冻结）。"""
        with self._lock:
            self._forced = False

    def manual_paused(self):
        with self._lock:
            return self._manual_paused

    def on_clock(self):
        now = time.time()
        with self._lock:
            self._enabled = True
            self._last_pulse = now
            # 走带真的跑起来了：强显保持交还走带跟随（之后断流按 R5 暂停）
            self._forced = False
            # 曲终标记后走带又持续播放了 GRACE 秒：停走带指令没生效，
            # 这不是正常曲终，标记作废（之后的停/暂停按手动处理）
            if self._end_stop_at and now - self._end_stop_at > ENTRY_END_GRACE:
                self._end_stop_at = 0.0

    def reset(self):
        """跟随基线复位（时码端口热切换时调用）：跟随态与脉冲计时清零，
        三态回「未播放」——旧口断流不再卡「已暂停」误导互锁/全停。
        video_state 不动：OBS 视频保持现场（在播不误停、暂停不被误拉起），
        新口时钟到来后按实况对齐。"""
        with self._lock:
            self._enabled = False
            self._last_pulse = 0.0

    def note_playing(self, target, forced=False):
        """触发落地（note worker 成功后）：先落 current_video 再翻 playing
        （poll 的循环豁免判定读它，反序的微窗口会把刚触发的循环视频当旧
        槽位暂停掉）；回落旗标同步清零（音符触发=回落态终结）。
        forced=True 仅网页强显用：走带停着时豁免 poll 无脉冲暂停。"""
        with self._lock:
            self.current_video = target
            self.video_state = "playing"
            self._fallback_active = False
            self._blackout = False
            self._manual_paused = False
            self._forced = bool(forced)

    def fallback_start(self, target, forced=False):
        """默认回落起播（ENDED 看守/回零收敛共用）：playing+回落旗标——
        poll 的走带暂停豁免判旗标（该槽位自身 loop 标记 False，loop_for
        判不到它）。不碰曲终标记：该标记只由真正的条目结束路径
        （mark_entry_end）打——把「此刻无脉冲」当曲终会把手动停止伪装成
        曲终窗口，循环/默认背景在手动停止后反而继续播（规则5）。
        forced=True 仅网页强显默认档用（同 note_playing）。"""
        with self._lock:
            self.current_video = target
            self.video_state = "playing"
            self._fallback_active = True
            self._blackout = False
            self._manual_paused = False
            self._forced = bool(forced)

    def fallback_end(self):
        """回落态终结（UI 改档热应用等写点）：只清回落旗标，不动
        video_state/current_video——paused 在播槽位被 note_playing 覆写
        成 playing 会冻死「热开循环立即复活」的 poll 路径（复审 R1）。"""
        with self._lock:
            self._fallback_active = False

    def one_shot_playing(self):
        """换条目时要让位的一遍停视频：返回 current_video 或 None。回落态
        （默认背景本就要跨条目保持）与循环槽位（幕间循环跨点保持）都不让
        位；未播放/已停止不动。暂停态的一遍停同样让位——否则曲终暂停在
        最后一帧的旧视频会在下一曲开头续播尾巴，默认背景迟迟不上屏。"""
        with self._lock:
            cur, state, fallback = (self.current_video, self.video_state,
                                    self._fallback_active)
        if fallback or state not in ("playing", "paused") or not cur \
                or self.ctl is None:
            return None
        return None if self.ctl.loop_for(cur) else cur

    def background_holding(self):
        """在屏的是应跨曲目/条目保持的背景：循环槽位或默认回落（未播放
        =False）。曲终走带停止、换条目、回零清台都不打断它——循环视频
        保持到新的 VJ 信号到达（最后一首曲终之后也继续循环）。"""
        with self._lock:
            cur, state, fallback = (self.current_video, self.video_state,
                                    self._fallback_active)
        if fallback:
            return True
        return bool(cur and state in ("playing", "paused")
                    and self.ctl is not None and self.ctl.loop_for(cur))

    def poll(self):
        with self._lock:
            enabled, live = self._enabled, (
                time.time() - self._last_pulse < CLOCK_TIMEOUT)
        res = self._default_fallback()   # 回落看守先于暂停判定：走带恰在视频播完
        #   的同一拍停也不丢回落（先暂停会把结束源记成 paused、看守
        #   只认 playing）；看守不依赖走带跟随（无时钟工程的 VJ 触发同样
        #   需要默认回落），放在 enabled 门外
        fell_back = res == "fallback"
        if not enabled:
            return
        if not live and self.video_state == "playing":
            with self._lock:
                forced = self._forced
            if forced:
                return          # 网页强显保持：走带停着也先播（走带启动/
                                # 手动走带动作/新信号清标志后回归 R5）
            end_stop = self.entry_end_pending()     # 曲终自动停窗口
            # 幕间循环/默认回落视频：曲终自动停（entry_end 窗口）不随走带
            # 暂停——保持到新的 VJ 信号（规则3）；手动暂停/停止（窗口外）
            # 则连循环/默认一起冻结（规则5）。
            if (self._fallback_active or self.ctl.loop_for(self.current_video)) \
                    and end_stop:
                return
            if fell_back:
                # 本拍刚从结束态补上默认：这是「播完」不是用户暂停沿，
                # 不能马上把它冻在第一帧（下一拍仍无曲终标记才按暂停处理）
                return
            # ENDED 源绝不能发 PAUSE：真机实测（2026-12-05）OBS 会把播完
            # 的源从 0 重新装载并暂停，走带恢复时整段旧视频重播到新歌上、
            # 默认 VJ 也被这枚「假 paused」拦住。按播完路收尾（默认回落/
            # 黑场收敛），画面保持清黑而不是悄悄回到第一帧。
            if self.ctl.media_state() in MEDIA_DONE:
                self._default_fallback(force=True)
                return
            with self._lock:
                # 发暂停前锁内复核：复核到发送的微窗口里回零收敛可能已
                # 改现场（迟到 pause 会把刚起的默认视频冻一帧；复活分支
                # 自愈）。默认回落不再豁免——规则5：手动暂停连它一起冻结。
                if self.video_state != "playing":
                    return
                cur, t_note = self.current_video, self._last_note
            if self.ctl.pause_media():
                with self._lock:
                    # 网络往返期间新触发/黑场可能已改现场（换侧、note_playing、
                    # blackout）：pause 可能打到了新视频。条件翻牌 + 事后
                    # 双查，别把"OBS 在播而软件记暂停"的撕裂态写进去。
                    changed = (self.video_state != "playing"
                               or self.current_video != cur
                               or self._last_note != t_note)
                    if not changed:
                        self.video_state = "paused"
                        # 非曲终窗口=手动暂停：循环/默认背景在走带恢复前
                        # 不得被豁免自动复活（规则5）
                        self._manual_paused = not end_stop
                if changed:
                    # 迟到的 pause 打到了新的在播源：补一次 PLAY 自愈
                    with self._lock:
                        heal = self.video_state == "playing"
                    if heal:
                        self.ctl.resume_media()
                else:
                    self.on_event("走带暂停 → 视频已暂停")
        elif self.video_state == "paused" and (
                live or (not self._manual_paused and (
                    self._fallback_active
                    or self.ctl.loop_for(self.current_video)))):
            # 循环槽位/默认回落脱离走带（非手动暂停）：走带停着也保持播放
            # （热开循环立即复活）；手动暂停则等走带恢复（规则5）。
            self._resume_if_worth("走带恢复" if live else (
                "默认回落" if self._fallback_active else "循环槽位"))

    def _default_fallback(self, force=False):
        """默认 VJ 回落看守 + 状态收敛：一遍停视频播完/被停/起不来
        （MEDIA_DONE）后自动切到默认槽位循环，把「黑屏等下一条触发」填成
        默认画面；未设默认时也要收敛 stopped——否则 OBS 已黑而页面恒显
        「播放中」（复查缺口 #4）。只认 playing 态——熄屏/全停/回零收敛置
        stopped 天然抑制（显式熄屏优先于回落），暂停定格也不抢；循环槽位
        正常不经此路。默认自身在屏时也自检（looping 丢失/被外力停掉即原地
        重起循环，不等下一次断流）。探测按 FALLBACK_PROBE_SEC 节流（每
        100ms 轮询一次会白烧 10 RPC/s，还会拉长看门狗与其它 OBS 动作的
        锁等待）；force=调用方已确认源结束（走带停止沿/恢复沿），跳过节流
        与循环槽位门立即收尾（不让黑场多等一拍、也不把结束源交给 PAUSE）。

        返回：'fallback'=回落已接管 / 'converged'=无默认已收敛 stopped /
        'declined'=让路（提交在途/更新意图/实况已非结束/循环槽位）。
        调用方据此决定要不要再收敛——无条件 converge 会盖掉刚完成的
        新触发或提交在途的现场（P1）。"""
        now = time.time()
        if not force and now - getattr(self, "_fallback_probe_at", 0.0) \
                < FALLBACK_PROBE_SEC:
            return "declined"
        with self._lock:
            if self.video_state != "playing":
                return "declined"
            cur, t_note = self.current_video, self._last_note
            fb = self._fallback_active
            forced = self._forced
        self._fallback_probe_at = now
        if fb:
            # 在屏默认源自检：looping 丢失/被外力停掉后画面会停在黑场，
            # 不等到下一次走带断流——原地重起循环（规则1/3）。show_default
            # 会重下发源设置，顺带把被改掉的 looping 修回来
            gen = getattr(self.ctl, "_media_gen", None)   # 先于 media_state
            if self.ctl.media_state() not in MEDIA_DONE:
                return "declined"
            target = default_target(self.ctl.cfg)
            busy = [False]
            if target and self.ctl.show_default(guard_gen=gen, busy=busy):
                with self._lock:
                    if (self.video_state != "playing"
                            or self.current_video != cur
                            or self._last_note != t_note):
                        return "declined"   # 往返期间新触发已接管：归它
                self.fallback_start(target, forced=forced)
                self.on_event("默认 VJ 停在片尾 → 已重起循环")
                return "fallback"
            if busy[0] or getattr(self.ctl, "_media_gen", None) != gen:
                return "declined"   # 提交在途/更新意图：让路，下一拍再试
            # 业务失败（默认文件缺失/坏文件/断连）：收敛并报错，免 0.4s
            # 重试风暴（与普通回落失败同口径）
            self.converge_stopped()
            self.on_event("默认 VJ 重起失败：%s" % self.ctl.last_error)
            return "converged"
        if getattr(self.ctl, "commit_live", lambda: False)():
            # C2 提交在途（开新侧到收尾）：回落让路——否则 _sync_active_
            # from_scene 会把刚开的新侧关回、finish 记账错位
            return "declined"
        if not force and self.ctl.loop_for(cur):
            # 循环槽位正常永不结束：不探测（误报也不收敛）；force=调用方
            # 已确认结束（循环标记丢失的异常态）时照常回落
            return "declined"
        target = default_target(self.ctl.cfg)
        # C2 待提交目标不再挡住回落：默认视频有专用源 D，回落走 D 的预载
        # 换切，不碰隐藏视频侧的 C2 目标（规则 1/2/7）。
        # 代际快照必须在 media_state **之前**取（对抗审查 P2）：media_state
        # 与 stop_media 同持 ctl._lock 串行——快照后完成的熄屏必被守卫拦下；
        # 快照前已完成的熄屏则 media_state 读到的是停后态（非结束）直接返回。
        # 若放在双查之后取，「双查→快照」窗里完成的熄屏会拿到新代际放行，
        # 黑场后默认视频重新上屏（复查缺口 #1）
        gen = getattr(self.ctl, "_media_gen", None)
        if self.ctl.media_state() not in MEDIA_DONE:
            return "declined"
        with self._lock:
            # 双查：查 OBS 的往返期间新触发/熄屏可能已改现场——迟到的回落
            # 不得盖掉更新的意图（_last_note 在音符到达即记，早于 worker
            # 的 set_media）
            if (self.video_state != "playing" or self.current_video != cur
                    or self._last_note != t_note):
                return "declined"
        if target is None:
            # 无默认：画面已黑，收敛状态面（条件翻牌，迟到写不盖新现场）
            if self._set_state_if("playing", "stopped"):
                self.on_event("视频播完 → 已黑场（未设默认 VJ）")
                return "converged"
            return "declined"
        busy = [False]
        if self.ctl.show_default(guard_gen=gen, busy=busy):
            # show_default 的网络往返期间新触发/回零清台可能已改现场
            # （双查之后到达的迟到者）：复验磁吸窗（触发意图已记）与
            # 状态面（blackout 等非音符写者）——只拦回落旗标落账。
            # 预载音符不记磁吸窗（on_note 口径）不会被误算（复审 R2/R3）
            with self._lock:
                if (self._last_note != t_note
                        or self.video_state != "playing"
                        or self.current_video != cur):
                    return "declined"
            self.fallback_start(target, forced=forced)
            self.on_event("视频播完 → 默认 VJ 循环")
            return "fallback"
        if busy[0] or getattr(self.ctl, "_media_gen", None) != gen \
                or getattr(self.ctl, "commit_live", lambda: False)():
            # 提交在途=让路（不是业务失败，收敛会把刚上屏的画面记错）；
            # 代际作废=黑场/取消/更新触发优先，收敛归熄屏路径
            return "declined"
        # 默认文件缺失/断连：收敛 stopped 免百毫秒级重试风暴（画面
        # 本已黑/定格），失败原因浮 last_error。非显式黑场（不置
        # blackout 标记）：修好默认文件后规则1的补屏仍可生效。
        self.converge_stopped()
        self.on_event("默认 VJ 回落失败：%s" % self.ctl.last_error)
        return "converged"

    def _resume_if_worth(self, why="走带恢复"):
        """恢复前先问 OBS 实况：已播完/已停/出错的视频不复活——PLAY 会把
        播完的视频从头再放一遍盖在画面上；只有真在暂停态才继续。
        刚收到触发音符（磁吸对齐音符起播的瞬间）则不恢复，切换归音符管。
        OBS 查不到（重启中）就等下一轮轮询。why=事件文案语境（走带恢复/
        循环槽位）。"""
        with self._lock:
            if time.time() - self._last_note < NOTE_SUPPRESS:
                return
        gen = getattr(self.ctl, "_media_gen", None)   # 先于 media_state 快照
        st = self.ctl.media_state()
        if st == "OBS_MEDIA_STATE_PAUSED":
            # 翻牌前复核仍处 paused：resume 的网络往返期间熄屏（blackout）
            # 可能已把三态收敛为 stopped，迟到回写不得盖掉它
            if self.ctl.resume_media() and self._set_state_if("paused",
                                                              "playing"):
                self.on_event("%s → 视频继续" % why)
        elif st == "OBS_MEDIA_STATE_PLAYING":
            self._set_state_if("paused", "playing")   # 实况在播，对齐本地标记
        elif st is not None:
            if st not in MEDIA_DONE:
                self.converge_stopped()
                self.on_event("视频已播完或停止，不随走带恢复")
                return
            # 源已播完/被停/起不来：按播完路收尾。paused+DONE 是暂停/片尾
            # 竞态可达态（先暂停后源自己结束），漏了它默认永远不上屏。
            if not self._set_state_if("paused", "playing"):
                return          # 已被黑场/其它写者收敛：不复活
            with self._lock:
                was_fb = self._fallback_active
            if was_fb:
                # 在屏的默认源自己结束了（looping 丢失/源被停）：
                # 重起默认循环（R1/R3），不是收敛黑屏
                target = default_target(self.ctl.cfg)
                busy = [False]
                if target and self.ctl.show_default(guard_gen=gen, busy=busy):
                    # 不在此合成曲终标记：真实条目结束才 mark（on_finished/
                    # 切换），否则 show 期间用户手动 Stop 会被盖成曲终窗口
                    self.fallback_start(target)
                    return
                if busy[0] or getattr(self.ctl, "_media_gen", None) != gen \
                        or getattr(self.ctl, "commit_live",
                                   lambda: False)():
                    return      # 更新的触发/熄屏/提交在途已接管：不改状态面
                self.converge_stopped()
                self.on_event("默认 VJ 重起失败：%s"
                              % (self.ctl.last_error or "未知原因"))
                return
            # 非回落：交回落看守按实况收尾（无默认才收敛 stopped；
            # 提交在途/新触发已接管则保持现场——不得无条件覆盖，P1）
            self._default_fallback(force=True)
            return

    def _set_state_if(self, expect, new):
        """条件翻牌：仅当仍处 expect 态才置 new（与 blackout 的迟到写竞态
        收口）。"""
        with self._lock:
            if self.video_state == expect:
                self.video_state = new
                if new != "paused":
                    self._manual_paused = False
                self._forced = False
                return True
        return False


def note_handler(ctl, sync, report=print, on_force_default=None):
    """音符→OBS 动作的标准处理器；report 输出事件行（print 或 GUI 日志）。
    winmm 回调线程只记带入队，OBS 网络动作由内部串行工作线程执行——
    回调里做网络会拖住同一端口的时钟投递（winmm 按序回调），时钟停
    超 CLOCK_TIMEOUT 就误判暂停。

    C2(48)=预载事务键（设计见 docs/VJ设计与演出复查.md §5）：
      C2 on  开事务（清上一目标）；
      事务内槽位音符 = 选唯一目标装载到隐藏侧（后一个覆盖前一个）；
      C2 off 提交：首帧 READY 才交换上屏；
      无事务时槽位音符 = 旧行为直接触发；
      102 熄屏不受修饰且取消事务。
    每条事件在**到达时**带上 C2 快照与序号（不读 worker 处理时的全局
    状态），避免历史音符被按后来的 C2 状态误判。
    取消入口挂在返回函数的 .cancel_transaction 属性上（停止/回零/全停/
    换工程调用）；note-off 判定同样经 .note_off 属性挂载。
    网页强显入口挂在 .force_show 属性上（VJ 页每格按钮）：语义=无 C2 的
    直接触发，先同步取消 C2 事务再进同一 worker 串行（不与预载/提交
    抢隐藏侧）；默认档走 on_force_default（App 的 _show_default_play）。"""
    q = queue.Queue()
    lock = threading.Lock()
    st = {
        "held": False,      # C2 是否按住（事务是否开启）
        "gen": 0,           # 事务代际：取消/新事务递增，作废在途提交
        "target": None,     # 事务内已选目标（名义文件名）
        "started": 0.0,     # 本事务开启时刻（走带停止沿的取消只清它之前的）
        "force_gen": 0,     # 强显代际：取消/102/新强显递增，作废在飞/排队强显
        "force_at": 0.0,    # 最近一次强显点击时刻（走带停止沿沿规则同 C2）
    }

    def snapshot():
        with lock:
            return st["held"], st["gen"]

    def on_note(note, vel):
        if note == PRELOAD_KEY:
            with lock:
                st["held"] = True
                st["gen"] += 1      # 新事务：作废旧事务的在途动作
                st["target"] = None
                st["started"] = time.time()
            with lock:
                gen = st["gen"]
            if ctl is not None:
                ctl.bump_media_gen()   # 作废旧事务在途 commit（P1-2）
            q.put(("open", None, (True, gen)))
            return
        if note in NOTE_MAP:
            if NOTE_MAP[note] is None:
                # 102 熄屏=黑场安全阀：回调线程同步作废在途媒体提交与
                # 在飞/排队强显（worker 可能正卡在 C2 提交等首帧里，最多 8s）
                with lock:
                    st["force_gen"] += 1
                if ctl is not None:
                    ctl.bump_media_gen()
            # 磁吸窗（note_seen）由 worker 触发分支记——C2 组合预载不换
            # 画面不得记（复审 R2 语义），判定后才知情
            snap = snapshot()
            if snap[0] and NOTE_MAP[note] is not None:
                # C2 按住：到达即登记名义目标。短按（off 早于 worker 处理）
                # 时 note-off 也能拿到目标提交，不静默丢失（P1-1）
                with lock:
                    if st["held"] and snap[1] == st["gen"]:
                        st["target"] = NOTE_MAP[note]
            q.put(("slot", note, snap))
        elif 60 <= note <= 90:   # 旧口径触发号（锚点已升八度）：点名提示
            report("音符 %d 不在 VJ 映射：触发音已整体升八度，请检查工程" % note)

    def on_note_off(note):
        if note == PRELOAD_KEY:
            with lock:
                if not st["held"]:
                    return          # C2 本就没按住（重复 off/被取消）：不提交
                st["held"] = False
                target = st["target"]
                gen = st["gen"]
            q.put(("commit", target, (False, gen)))

    def cancel_transaction(why="取消", before=None):
        """停止/回零/全停/换工程/熄屏/换口：中止 C2 事务与在飞/排队强显，
        不提交、不卡键。before=走带停止沿的时戳：该沿之后才开启的新事务/
        新强显不归这次取消管（QF 断流要 250ms 才被识别，期间用户合法按下
        的下一段预载/强显不能被误杀）。"""
        with lock:
            c2_skip = before is not None and st["started"] > before
            had = False
            if not c2_skip:
                had = st["held"] or st["target"] is not None
                st["held"] = False
                st["target"] = None
                st["gen"] += 1
            if before is None or st["force_at"] <= before:
                st["force_gen"] += 1
        if not c2_skip and ctl is not None:
            ctl.bump_media_gen()     # 作废已发往 OBS 的在途提交
            ctl.clear_pending_preload()   # 紫框「待提交」随之消隐
        if had:
            report("C2 预载事务已%s" % why)

    def force_show(note):
        """网页 VJ 格「强显」：同步作废在途 C2 事务与旧强显（代际递增/
        bump_media_gen → 等首帧的提交快速退出、迟到 C2 off 不再提交旧目标、
        旧强显在飞回滚），再把 force 事件投进同一 worker 串行执行（不直接
        调 set_media，避免与提交收尾抢隐藏侧）。返回 False=非法槽位/服务
        未就绪。"""
        if ctl is None or sync is None \
                or not isinstance(NOTE_MAP.get(note), str):
            return False
        cancel_transaction("强显取消")
        with lock:
            gen = st["gen"]
            fgen = st["force_gen"]
            st["force_at"] = time.time()
        q.put(("force", note, (False, gen, fgen)))
        return True

    pending = []

    def worker():
        while True:
            # FIFO：pending 里暂存的事件必须按到达顺序先处理，
            # 否则 commit 可能抢到 slot 前面（短按丢提交，P1-1 根因）
            ev = pending.pop(0) if pending else q.get()
            try:
                # 积压合并只针对「普通触发」槽位：连发切换归最新一个。
                # 事务事件（open/commit）与事务内槽位（C2 选目标）不得被
                # 静默吞掉——否则 C2 on 紧随槽位时目标丢失（§5.2）
                while True:
                    kind0, _n0, snap0 = ev
                    try:
                        nxt = q.get_nowait()
                    except queue.Empty:
                        break
                    ok_pair = (kind0 in ("slot", "force")
                               and nxt[0] in ("slot", "force")
                               and not snap0[0] and not nxt[2][0]
                               # 102 熄屏是黑场安全阀：绝不参与合并
                               and NOTE_MAP.get(_n0) is not None
                               and NOTE_MAP.get(nxt[1]) is not None)
                    if ok_pair:
                        ev = nxt          # 两个直接触发：留最新（force 同
                        continue          # 普通触发；最新事件定 forced）
                    pending.append(nxt)   # 其它事件按序排队，本轮后处理
                    break
                kind, note, extra = ev
                held_at_arrival, gen = extra[0], extra[1]
                if kind == "open":
                    continue            # 开事务本身不动作（目标由槽位音符选）
                if kind == "cancel":
                    if ctl is not None:
                        ctl.bump_media_gen()
                        ctl.clear_pending_preload()
                    continue
                if kind == "commit":
                    _commit(note, gen)
                    continue
                if kind == "force":
                    _force(note, extra[2] if len(extra) > 2 else None)
                    continue
                _slot(note, held_at_arrival, gen)
            except Exception as e:
                # 工作线程绝不允许静默死亡（死=VJ 触发全场失效且零日志）
                try:
                    report("音符处理异常，已恢复：%s: %s"
                           % (type(e).__name__, e))
                except Exception:
                    pass

    def _commit(target, gen):
        """C2 note off 提交：目标必须仍是当前事务目标（同一事务后到覆盖
        前到），且未被取消。"""
        with lock:
            alive = gen == st["gen"] and not st["held"]
        if not alive:
            return                  # 已被取消/被新事务取代：静默作废
        if target is None:
            return                  # 事务内无目标：无操作
        # 短按时提交可能早于装载完成：有界等待目标落账（§5.2 允许
        # 「按下即确认」写法，不能因为抢跑就丢弃）
        deadline = time.time() + PRELOAD_SETTLE_SEC
        cur = getattr(ctl, "hidden_file", lambda: None)()
        while not cur and time.time() < deadline:
            with lock:
                if gen != st["gen"]:      # 期间被取消/新事务：作废
                    return
            time.sleep(0.01)
            cur = getattr(ctl, "hidden_file", lambda: None)()
        if not cur:
            report("C2 提交失败：目标未装载成功（%s）" % target)
            ctl.clear_pending_preload()
            return
        # 目标身份按「解析后的路径」比对：视频库支持「N 描述.mp4」宽松
        # 匹配，名义名 3.mp4 ↔ 实际 3 开场钢琴.mp4（只比 basename 会把
        # 正常命名全部误拒）。拿不到解析路径时退回名字比对。
        tgt_path = getattr(ctl, "resolve_path", lambda _f: None)(target)
        cur_path = getattr(ctl, "hidden_path", lambda: None)()
        if tgt_path is not None and cur_path is not None:
            same_target = (os.path.normcase(os.path.abspath(cur_path))
                           == os.path.normcase(os.path.abspath(tgt_path)))
        else:
            same_target = (os.path.basename(str(cur))
                           == os.path.basename(str(target)))
        if not same_target:
            # 隐藏侧残留的是上一事务的文件（上一事务 off 丢失/目标装载
            # 失败）：不得冒充本事务目标上屏（P1-6）
            report("C2 提交失败：隐藏侧残留 %s，非本次目标 %s"
                   % (cur, target))
            ctl.clear_pending_preload()
            return
        res = ctl.commit_preload()
        with lock:
            # 提交返回后先判是否已换事务：若已开新事务（B），target/gen
            # 归 B 所有，绝不能在这里清掉/再加代际（否则 B 静默失效）
            stale = gen != st["gen"]
            if not stale:
                st["target"] = None
                st["gen"] += 1
        err = ""
        if res == "cancel":
            err = "C2 提交已作废（停止/全停/现场变化），旧画面保留"
        elif res == "not_ready":
            err = "C2 提交未就绪，旧画面保留"
        elif res:
            if stale:
                # 画面已换但三态已被 blackout 收敛：不写回「播放中」（P1-1）
                report("C2 上屏完成但事务已作废（停止/全停），状态不改写")
                return
            sync.note_seen()
            sync.note_playing(res)
            report("C2 提交 → 上屏%s" % res)
            return
        else:
            err = "C2 提交失败：%s" % (ctl.last_error or "未知原因")
        # 失败必须走事件通道（GUI 状态面可见），不只是日志（P1-4）
        report(err)
        try:
            sync.on_event(err)
        except Exception:
            pass
        ctl.clear_pending_preload()   # 紫框不能停在「待提交」骗人

    def _force(note, fgen=None):
        """网页强显落地：按点击时的当前配置分流档位（不信前端旧行）。
        默认档（且非循环）必须走默认上屏口——其 loop_for=False，若走
        set_media 会被当一遍停、换条目/回零时被重启；其余档位与普通直接
        触发同路（set_media + note_playing，forced=True 让走带停着也能播）。
        fgen=本次强显代际：排队期间/在飞期间被后续取消（换歌/回零/全停/
        102/新强显）即作废——set_media/show_default 传 guard 回滚，不冒充
        上屏、不把代际推进度写给全停核验窗。"""
        target = NOTE_MAP[note]
        if target is None:
            return

        def alive():
            if fgen is None:
                return True
            with lock:
                return fgen == st["force_gen"]

        if not alive():
            report("强显 %d → %s 已作废（后续操作优先）" % (note, target))
            return
        sync.note_seen()
        if ctl.default_for(target) and not ctl.loop_for(target):
            if on_force_default is not None:
                res = on_force_default(target, guard=alive)
                if res:
                    report("强显 %d → 默认 VJ %s" % (note, target))
                elif res is not None and alive():
                    report("强显 %d → %s失败：%s"
                           % (note, target, ctl.last_error or "未知原因"))
                elif res is not None:
                    report("强显 %d → 默认 VJ 已作废（后续操作优先）" % note)
                return
            gen = getattr(ctl, "_media_gen", None)
            busy = [False]
            ok = ctl.show_default(guard_gen=gen, busy=busy, guard=alive)
            if ok:
                sync.fallback_start(target, forced=True)
                report("强显 %d → 默认 VJ %s" % (note, target))
            elif not alive():
                report("强显 %d → 默认 VJ 已作废（后续操作优先）" % note)
            else:
                report("强显 %d → 默认 VJ 失败：%s"
                       % (note, ctl.last_error or "未知原因"))
            return
        ok = ctl.set_media(target, ctl.loop_for(target), guard=alive)
        if ok:
            sync.note_playing(target, forced=True)
            report("强显 %d → %s" % (note, target))
        elif not alive():
            report("强显 %d → %s 已作废（后续操作优先）" % (note, target))
        else:
            report("强显 %d → %s 失败：%s"
                   % (note, target, ctl.last_error or "未知原因"))

    def _slot(note, held_at_arrival, gen):
        target = NOTE_MAP[note]
        if target is not None and held_at_arrival:
            with lock:              # 只按代际判事务仍有效
                # 不能同时要求 st["held"]：短按时 note-off 已把 held 置
                # False，但本事件在到达时确属该事务（P1-1 根因）
                if gen != st["gen"]:
                    return          # 事务已取消/被取代：迟到的槽位不再预载
            ok = ctl.preload(target, ctl.loop_for(target))
            if ok:
                with lock:
                    if gen == st["gen"]:
                        st["target"] = target
            report("C2+音符 %d → 预载%s%s" % (
                note, target, "" if ok else " 失败：%s" % ctl.last_error))
            return
        sync.note_seen()
        if target is None:
            # 熄屏：不受 C2 修饰，且取消事务——之后迟到的 C2 off 不得把
            # 已预载目标重新推上屏
            with lock:
                st["held"] = False
                st["target"] = None
                st["gen"] += 1
            if ctl is not None:
                ctl.bump_media_gen()
            ok = ctl.stop_media()
            if ok:
                sync.blackout()      # stopped+清回落旗标（熄屏优先）
        else:
            ok = ctl.set_media(target, ctl.loop_for(target))
            if ok:
                sync.note_playing(target)
        report("音符 %d → %s%s" % (
            note, "熄屏" if target is None else target,
            "" if ok else " 失败：%s" % ctl.last_error))

    threading.Thread(target=worker, daemon=True).start()
    def on_cc(cc):
        # All Sound Off(120)/All Notes Off(123)：只取消事务，不提交。
        # 回调线程禁止做 OBS 网络（文件头硬规则）：只改状态+入队，
        # 由 worker 执行清目标（P1-3）
        if cc in (120, 123):
            with lock:
                had = st["held"] or st["target"] is not None
                st["held"] = False
                st["target"] = None
                st["gen"] += 1
            q.put(("cancel", None, (False, st["gen"])))
            if had:
                report("C2 预载事务已取消（All Notes Off）")

    on_note.note_off = on_note_off
    on_note.cc = on_cc
    on_note.cancel_transaction = cancel_transaction
    on_note.force_show = force_show
    return on_note


def load_obs_cfg():
    if getattr(sys, "frozen", False):   # PyInstaller exe：配置放 exe 同目录
        here = os.path.dirname(sys.executable)
    else:
        here = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(here, "config.json")
    if not os.path.exists(path):
        sys.exit("找不到 %s：请把 config.json 和程序放在一起" % path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)["obs"]


def send_note(idx, note, vel=127):
    h = wintypes.HANDLE()
    r = _winmm.midiOutOpen(ctypes.byref(h), idx, _Proc(), 0, 0)
    if r:
        sys.exit("midiOutOpen 失败，code %d" % r)
    _winmm.midiOutShortMsg(h, 0x90 | (note << 8) | (vel << 16))
    _winmm.midiOutClose(h)


def _loopmidi_exe():
    """安装路径：优先开机自启 Run 键（=本机真实位置），退回约定位置。"""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
            exe = winreg.QueryValueEx(k, "loopMIDI")[0]
        if os.path.exists(exe):
            return exe
    except OSError:
        pass
    for p in (r"C:\Program Files (x86)\Tobias Erichsen\loopMIDI\loopMIDI.exe",
              r"C:\Program Files\Tobias Erichsen\loopMIDI\loopMIDI.exe"):
        if os.path.exists(p):
            return p
    return None


def loopmidi_ports():
    """loopMIDI 已配置的全部虚拟端口名（读它自己的注册表名单，建口/改名
    即时反映；loopMIDI 未装或名单读不到返回空集）。名单是 Ports 键下的
    值（值名=端口名），不是子键。"""
    names = set()
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Tobias Erichsen\loopMIDI\Ports") as k:
            i = 0
            while True:
                try:
                    names.add(winreg.EnumValue(k, i)[0])
                    i += 1
                except OSError:
                    break
    except OSError:
        pass
    return names


def ensure_loopmidi(hint=PORT_HINT):
    """端口不存在时拉起 loopMIDI 程序，等虚拟端口出现。启动方式与
    obs_ctrl 拉起 OBS 一致：launch_detached（ShellExecuteW），路径来自
    本机注册表/约定位置，不含外部输入。"""
    if _pick(_in_devices(), hint):
        return
    exe = _loopmidi_exe()
    if exe is None:
        sys.exit("没有 %s 端口也找不到 loopMIDI.exe："
                 "请先安装 loopMIDI（tobias-erichsen.de/software/loopmidi.html）"
                 % hint)
    print("loopMIDI 未运行，正在拉起…", flush=True)
    r = launch_detached(exe)
    if r <= 32:
        sys.exit("拉起 loopMIDI 失败（ShellExecute 代码 %s）" % r)
    deadline = time.time() + 15
    while time.time() < deadline:
        if _pick(_in_devices(), hint):
            return
        time.sleep(0.5)
    sys.exit("loopMIDI 已拉起但 15 秒内没出现 %s 端口；"
             "请打开 loopMIDI 检查端口列表是否为空" % hint)


def main():
    ensure_loopmidi()
    if len(sys.argv) == 3 and sys.argv[1] == "--send":
        note = int(sys.argv[2])
        hit = _pick(_out_devices())
        if hit is None:
            sys.exit("没找到 %s 输出端口" % PORT_HINT)
        m = NOTE_MAP.get(note)
        if note == PRELOAD_KEY:
            # C2 是事务键：单发 on 会把运行中的桥永久留在「按住」态。
            # 调试口自动配对 on/off（空事务，不提交任何目标），
            # 要测完整预载请用 --vjtx <槽位音符>
            send_note(hit[0], note)
            time.sleep(0.15)
            send_note(hit[0], note, vel=0)
            print("已发 C2 on/off（空事务，不提交；完整预载用 "
                  "--vjtx <槽位音符>）", flush=True)
            return
        send_note(hit[0], note)
        print("已发 note %d（映射 %s）" % (note, m), flush=True)
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--vjtx":
        # 完整预载事务：C2 on → 槽位 → C2 off（首帧就绪后上屏）
        slot = int(sys.argv[2])
        hit = _pick(_out_devices())
        if hit is None:
            sys.exit("没找到 %s 输出端口" % PORT_HINT)
        send_note(hit[0], PRELOAD_KEY)
        time.sleep(0.05)
        send_note(hit[0], slot)
        print("已发 C2 on + %d（预载中，0.8s 后松开提交）" % slot,
              flush=True)
        time.sleep(0.8)
        send_note(hit[0], PRELOAD_KEY, vel=0)
        print("已发 C2 off（提交上屏）", flush=True)
        return
    ctl = ObsController(load_obs_cfg())
    sync = TransportSync(ctl, on_event=lambda m: print(m, flush=True))
    dec = mtc.Decoder(
        on_qf=sync.on_clock,
        on_position=lambda sec: print("MTC %d:%06.3f" % (
            int(sec) // 60, sec % 60), flush=True))
    h = note_handler(ctl, sync)
    port = MidiIn(PORT_HINT, h, on_mtc=dec.feed,
                  on_f8=dec.note_f8, on_sysex=dec.full_frame)
    ctl.enabled = True
    ctl.start()
    threading.Thread(target=_watchdog, args=(
        sync, getattr(h, "cancel_transaction", None)), daemon=True).start()
    print("监听 %s：%s（Ctrl+C 退出）" % (port.name, NOTE_MAP), flush=True)
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        port.close()


def _watchdog(sync, cancel=None):
    """CLI 看门狗：单轮异常不得杀死线程；走带在播→停止沿取消 C2 事务
    （与 GUI _watch 同口径，防 note-off 永不到达导致事务悬置）。"""
    was_live = False
    while True:
        try:
            sync.poll()
            live = bool(sync._enabled and
                        time.time() - sync._last_pulse < CLOCK_TIMEOUT)
            if was_live and not live and cancel is not None:
                # 只取消停止沿之前已开启的事务：断流识别有 250ms 延迟，
                # 期间用户新按的 C2 预载不得被误杀
                cancel("走带停止取消", before=sync._last_pulse)
            was_live = live
        except Exception:
            pass
        time.sleep(POLL_SEC)


if __name__ == "__main__":
    main()
