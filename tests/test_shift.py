# -*- coding: utf-8 -*-
"""全局移调回归：触发轨控制器直设（绝对值）/ 增量音符兼容 / 同值重发限流 /
跨工程归零（切歌收尾、手动跟随、全停）/ 网页步进端点。桩 App=
types.SimpleNamespace + 假收发器（只记提交），真实现经
setlist_gui.App.<方法>(app, …) 调起（test_manual_adopt 同款）。"""
import http.client
import json
import pathlib
import queue
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import kbd_auto
import instruments
import setlist_gui as sg
from plugins import ax09_lucina as ax_p
from plugins import juno_ds88 as juno_p
import web_remote

LOOP = "127.0.0.1"


class _Q(list):
    put = list.append


class _Sw:
    """假收发器：记提交；on_done 按 submit_err 同步回调（None=发送成功）。
    真收发器在发送线程回调，这里同步回调即可覆盖记账逻辑（回滚/确认）。
    submit_msgs 是移调/静音公共入口：why 含「移调」的按半音数解码记入
    shifts（与旧 submit_shift 断言同形），其余只记 raw（全停静音等）。"""

    def __init__(self, submit_err=None):
        self.shifts, self.raw, self.bumps = [], [], 0
        self.submit_err = submit_err

    def _done(self, on_done):
        if on_done:
            on_done(self.submit_err)

    def submit_msgs(self, msgs, why="", quiet=False, on_done=None):
        self.raw.append(msgs)
        if "移调" in why:
            self.shifts.append((_shift_of(msgs), quiet))
        self._done(on_done)

    @property
    def msgs(self):
        return self.raw

    def submit(self, slot, why=""):
        if not hasattr(self, "submitted"):
            self.submitted = []
        self.submitted.append(slot)

    def bump(self):
        self.bumps += 1


def _shift_of(msgs):
    """从插件消息序列反解移调半音数（JUNO=单条 SysEx 的 mm 字节、
    AX=末条弯音钉位）；测试断言用。"""
    if msgs and msgs[0][0] == "long":
        return msgs[0][1][6] - 0x40
    last = msgs[-1][1]
    v = (last >> 8 & 0x7F) | ((last >> 16 & 0x7F) << 7)
    return round(v / 8192 * 12) - 12


def _app(monkeypatch=None, plugins=None):
    """桩 App：乐器注册表（默认内置两件）+ 各一棵假收发器。给了
    monkeypatch 就把 out_present 接到桩的 _port_ok（默认在场）。"""
    plugins = plugins or (juno_p, ax_p)
    app = types.SimpleNamespace()
    app.q = _Q()
    app.ctrl = None
    app.mtc = None                    # _adopt 位置感知（段采纳）触及
    app.insts = {}
    for mod in plugins:
        plugin = mod.Instrument()
        rt = kbd_auto.InstRuntime(plugin, dict(plugin.MANIFEST["defaults"]))
        rt.switcher = _Sw()
        app.insts[rt.id] = rt
    app.plugins = {pid: rt.plugin for pid, rt in app.insts.items()}
    app._inst_routes, _errs = instruments.build_routes(app.plugins)
    app.cur_song_path = "/p1"
    app.cur_point_id = None
    app.cur = 0
    app.port = None                # _vj_cancel_transaction：无 C2 口=无操作
    app.sync = None                # VJ 媒体链路不在本测范围
    app._load_lock = threading.Lock()
    app._load_gen = 0
    app._kb_warned, app._pre_warned = set(), set()
    app._port_ok = True            # out_present 的桩开关（缺端口用例改 False）
    # SimpleNamespace 无类方法解析：显式绑定真实现（test_manual_adopt 同款）
    for name in ("_inst", "_load_inst_slots", "_clear_inst_slots",
                 "_bump_switchers", "_shift_set", "_shift_reset",
                 "_shift_step", "_shift_plan", "_shift_reachable",
                 "_shift_undo", "_shift_mark_ok", "_shift_report_blocked",
                 "_shift_report_done", "_on_kb_result", "_on_kb_msg",
                 "_kb_preload", "_vj_cancel_transaction", "_vj_point_changed"):
        app.__dict__[name] = (lambda *a, _n=name, **kw:
                              getattr(sg.App, _n)(app, *a, **kw))
    if monkeypatch is not None:
        monkeypatch.setattr(kbd_auto, "out_present",
                            lambda cfg: app._port_ok)
    return app


def _cc(app, cc, val, ch=0):
    sg.App._on_kb_msg(app, 0xB0 | ch, cc, val)



def _note(app, note, on=True):
    sg.App._on_kb_msg(app, 0x90 if on else 0x80, note, 100 if on else 0)


def _aged(app):
    """上次发出时刻拨到限流窗之前。"""
    app.insts["juno"].shift_at = time.monotonic() - sg.SHIFT_RESEND_SEC - 0.01


@pytest.fixture(autouse=True)
def _ports_present(monkeypatch):
    """本文件默认「输出端口在场」：移调发送前的可达性预检恒过。测端口缺
    席的用例在用例体内再 monkeypatch 成 False 覆盖（后设生效）。"""
    monkeypatch.setattr(kbd_auto, "out_present", lambda cfg: True)


# ---- 纯换算 ----

def test_cc_shift_mapping():
    """CC/音符路由由插件声明生成；绝对值换算在 App 层（d2-64，钳在计划层）。"""
    routes, errs = instruments.build_routes(
        {"juno": juno_p.Instrument(), "ax": ax_p.Instrument()})
    assert not errs
    assert routes["cc_shift"] == {16: "juno", 17: "ax"}
    assert routes["preload"] == {18: "juno", 19: "ax"}
    assert routes["shift_note"][48] == ("juno", -1)
    assert routes["shift_note"][56] == ("ax", 12)
    assert routes["slot_note"][72] == "juno"
    assert routes["slot_note"][89] == "ax"
    app = _app()
    _cc(app, 16, 127)                                  # 越界由计划层钳 ±24
    assert app.insts["juno"].shift == 24
    _cc(app, 17, 0)
    assert app.insts["ax"].shift == -12
    _cc(app, 64, 66)                                   # 延音等他人控制器：丢弃
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (24, -12)


# ---- 控制器直设：绝对值；旧音符仍是增量 ----

def test_cc_sets_absolute_value():
    app = _app()
    _cc(app, 16, 66)
    assert app.insts["juno"].shift == 2 and app.insts["juno"].switcher.shifts == [(2, False)]
    _cc(app, 16, 64)                                   # 段尾写回 64=归零
    assert app.insts["juno"].shift == 0 and app.insts["juno"].switcher.shifts[-1] == (0, False)
    _cc(app, 16, 127)                                  # 越界钳位
    assert app.insts["juno"].shift == 24
    _cc(app, 16, 0)
    assert app.insts["juno"].shift == -24
    assert app.insts["ax"].shift == 0 and app.insts["ax"].switcher.msgs == []


def test_cc_channel_ignored_and_other_cc_dropped():
    app = _app()
    _cc(app, 16, 70, ch=5)                             # 通道不参与（同音符口径）
    assert app.insts["juno"].shift == 6
    _cc(app, 64, 127)                                  # 非移调控制器：丢弃
    _cc(app, 1, 100)
    assert app.insts["juno"].shift == 6 and len(app.insts["juno"].switcher.shifts) == 1


def test_legacy_notes_still_delta_on_top_of_cc():
    app = _app()
    _cc(app, 16, 70)                                   # 控制器设底：+6
    _note(app, 49)                                     # C#2 升半音
    assert app.insts["juno"].shift == 7
    _note(app, 48)                                     # C2 降半音
    assert app.insts["juno"].shift == 6
    _note(app, 51)                                     # D#2 升八度
    assert app.insts["juno"].shift == 18
    _note(app, 50)                                     # D2 降八度
    assert app.insts["juno"].shift == 6
    _note(app, 49, on=False)                           # 音符抬起不触发
    assert app.insts["juno"].shift == 6 and len(app.insts["juno"].switcher.shifts) == 5
    assert [t for t, _q in app.insts["juno"].switcher.shifts] == [6, 7, 6, 18, 6]
    assert not any(q for _t, q in app.insts["juno"].switcher.shifts)  # 变值从不静默


def test_ax_cc_clamps_and_uses_bend_sequence():
    app = _app()
    _cc(app, 17, 52)
    assert app.insts["ax"].shift == -12
    _cc(app, 17, 127)
    assert app.insts["ax"].shift == 12
    _note(app, 54)                                     # F#2 升半音：顶在 +12
    assert app.insts["ax"].shift == 12
    assert app.insts["ax"].switcher.msgs == [ax_p.shift_msgs(-12, 1),
                                    ax_p.shift_msgs(12, 1)]
    assert app.insts["juno"].shift == 0


def test_cc_not_gated_by_busy_but_notes_are():
    """切歌中控制器照收（新工程起播的补发不能丢）；旧音符仍被「切歌中」拦。"""
    app = _app()
    app.ctrl = types.SimpleNamespace(busy=True)
    _cc(app, 16, 67)
    assert app.insts["juno"].shift == 3
    _note(app, 49)
    assert app.insts["juno"].shift == 3
    assert any("切歌中，忽略移调音符" in m for m in app.q)


# ---- 同值重发 ----

def test_juno_same_value_resend_throttled_and_quiet():
    app = _app()
    _cc(app, 16, 66)
    _cc(app, 16, 66)                                   # 拖光标连发：窗内丢弃
    assert app.insts["juno"].switcher.shifts == [(2, False)]
    _aged(app)
    _cc(app, 16, 66)                                   # 窗外：静默重发（自愈通道）
    assert app.insts["juno"].switcher.shifts == [(2, False), (2, True)]
    assert not any("全局移调" in m for m in app.q)       # 不走日志队列
    _cc(app, 16, 68)
    assert app.insts["juno"].switcher.shifts[-1] == (4, False)
    _cc(app, 16, 66)                                   # 变回：值变了，不限流
    assert app.insts["juno"].switcher.shifts[-1] == (2, False)


def test_ax_same_value_skipped():
    """AX 弯音序列 0.25s 且与音色切换同队列：同值补发一个都不发。"""
    app = _app()
    _cc(app, 17, 70)
    _cc(app, 17, 70)
    _aged(app)
    _cc(app, 17, 70)
    assert len(app.insts["ax"].switcher.msgs) == 1
    _cc(app, 17, 64)
    assert len(app.insts["ax"].switcher.msgs) == 2


def test_original_pitch_explicit_send_heals_stuck_keyboard(monkeypatch):
    """原调（CC=64 / 归零钮）是显式绝对值，不得被「双零/同值」提前返回
    吃掉：琴被面板改过或上次复位没送到时，段首 CC16=64 必须真发一条，
    否则琴停在旧移调、界面显示原调（静默错音一整套）。"""
    app = _app()
    # JUNO：值已是 0 仍要发（限流窗外；同值=静默重发，不刷日志）
    _aged(app)
    _cc(app, 16, 64)
    assert app.insts["juno"].switcher.shifts == [(0, True)]
    # AX：同上（限流窗外）
    app.insts["ax"].shift_at = time.monotonic() - sg.SHIFT_RESEND_SEC - 0.01
    _cc(app, 17, 64)
    assert len(app.insts["ax"].switcher.msgs) == 1
    # 归零钮（delta=0）在已是 0 时同样重发 = 琴上被手动改过的兜底
    _aged(app)
    sg.App._shift_step(app, "juno", 0)
    assert app.insts["juno"].switcher.shifts[-1] == (0, True)
    # 限流窗内连拖光标仍被吃掉（弯音序列不许堵音色队列）
    app.insts["ax"].shift_at = time.monotonic()
    _cc(app, 17, 64)
    assert len(app.insts["ax"].switcher.msgs) == 1


def test_shift_cc_zero_is_declared():
    """CC0 是合法控制器：MANIFEST.shift.cc=0 不能被 falsy 判成未声明，
    否则界面有移调卡、/shift 却静默 no-op。"""
    class _P:
        MANIFEST = {"id": "z", "name": "Z", "short": "Z",
                    "shift": {"cc": 0, "limit": 12, "same": "skip",
                              "notes": {48: -1}}}

        def shift_msgs(self, total, cfg):
            return []

    rt = kbd_auto.InstRuntime(_P(), {})
    app = types.SimpleNamespace(insts={"z": rt},
                                _shift_reachable=lambda k: True)
    assert sg.App._shift_plan(app, "z", delta=1) == ("send", 1, False)
    assert rt.shift == 1


def test_switcher_absent_does_not_accumulate(monkeypatch):
    """收发器/端口不在：值不累计、不显示假音高（旧实现先记账再发送，连点
    会一路加到最大值而琴上毫无反应）；接上后按时间线重来。"""
    app = _app()
    monkeypatch.setattr(kbd_auto, "out_present", lambda cfg: False)
    app.insts["juno"].switcher = None
    _cc(app, 16, 66)
    assert app.insts["juno"].shift == 0                         # 失败不累计
    # 用户可见：卡上失败短句（旧实现只进日志=界面全静默，用户以为没反应）
    assert app._kb_last == ("JUNO 全局移调 +2 半音失败："
                            "输出端口未接，移调未发送")
    _cc(app, 16, 66)                                   # 连点：值仍不动
    assert app.insts["juno"].shift == 0
    # 网页点击路径另返回错误串（→ /shift 400 → 前端 toast）
    assert sg.App._shift_step(app, "juno", 1) == sg.ui_text.SHIFT_NO_OUTPUT
    app.insts["juno"].switcher = _Sw()                               # 端口接上了：按时间线落地
    monkeypatch.setattr(kbd_auto, "out_present", lambda cfg: True)
    _cc(app, 16, 66)
    assert app.insts["juno"].shift == 2
    assert app.insts["juno"].switcher.shifts == [(2, False)]
    assert sg.App._shift_step(app, "juno", 1) is None   # 通了就不再报错


def test_unreachable_reset_still_clears(monkeypatch):
    """归零时端口不在：值仍清零（不必留一个永远发不出去的值），且用户
    可见地说明（不是静默）——文案说明「已清零，接上后按时间线重来」，
    不能只说「输出端口未接」（看不出值到底改没改）。"""
    app = _app()
    app.insts["juno"].shift = 5
    app.insts["juno"].shift_ack = 5
    monkeypatch.setattr(kbd_auto, "out_present", lambda cfg: False)
    sg.App._shift_reset(app)
    assert app.insts["juno"].shift == 0 and app.insts["juno"].shift_ack == 0
    assert app._kb_last == ("已发送：JUNO 移调归零（%s）"
                            % sg.ui_text.SHIFT_RESET_UNREACHED)
    assert "已清零" in app._kb_last
    assert app.insts["juno"].switcher.shifts == []


def test_send_failure_rolls_back(monkeypatch):
    """预检通过但发送失败（运行中拔口）：回滚到上次确认成功的值，不累计。"""
    app = _app()
    _cc(app, 16, 66)                                   # +2 成功
    assert (app.insts["juno"].shift, app.insts["juno"].shift_ack) == (2, 2)
    app.insts["juno"].switcher.submit_err = "未找到含「JUNO」的 MIDI 输出端口"
    app.insts["juno"].switcher.shifts.clear()
    _cc(app, 16, 68)                                   # 想 +4，发送失败
    assert app.insts["juno"].shift == 2                         # 回到确认值，不是 4
    assert app.insts["juno"].switcher.shifts == [(4, False)]
    app.insts["juno"].switcher.submit_err = None
    _cc(app, 16, 66)                                   # 恢复后再改：正常
    assert app.insts["juno"].shift == 2


# ---- 归零 ----

def test_shift_reset_only_sends_when_nonzero():
    app = _app()
    sg.App._shift_reset(app)                           # 两琴都是 0：零发包
    assert app.insts["juno"].switcher.shifts == [] and app.insts["ax"].switcher.msgs == []
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    sg.App._shift_reset(app)
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (0, 0)
    assert app.insts["juno"].switcher.shifts == [(0, False)]
    assert app.insts["ax"].switcher.msgs == [ax_p.shift_msgs(0, 1)]


def test_switch_done_resets_before_goto(monkeypatch):
    """跨工程切换：移调归零在 GOTO 之前发出——Cubase 追补 CC16/17 会随
    GOTO 到达，归零排在后面会把新值盖回 0（切歌后琴停在旧移调）。"""
    monkeypatch.setattr(sg.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, legacy=None: {})
    app = _app(monkeypatch)
    order = []
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    orig_shift = app.insts["juno"].switcher.submit_msgs

    def shift_send(msgs, why="", quiet=False, on_done=None):
        order.append(("shift", _shift_of(msgs)))
        orig_shift(msgs, why, quiet, on_done)

    app.insts["juno"].switcher.submit_msgs = shift_send
    app._goto_send = lambda start, label: order.append(("goto", start))
    app._reseed_landed = lambda pos: None
    app.mtc = None
    app._finish_switch_common = lambda entry, play_after, seq=None: None
    app._switch_key = "a"
    app._play_after_switch = False
    ents = {"a": {"path": "/p2", "song_name": "S", "point": None,
                  "display": "S 段1"}}
    # 定位点条目：走 GOTO 分支
    ents["a"]["point"] = {"id": "p1", "name": "段1",
                          "start": 10.0, "end": 90.0}
    app._resolve_entry = lambda k: ents.get(k)
    app.watch = types.SimpleNamespace(
        reset=lambda: None, set_duration=lambda d, left=None: None,
        ever_live=lambda: True, is_transport_live=lambda: False)
    app.durations = {}
    app.dur_src = {}
    app._persist = lambda: None
    sg.App._switch_done(app, "S")
    assert ("shift", 0) in order and ("goto", 10.0) in order
    assert order.index(("shift", 0)) < order.index(("goto", 10.0))
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (0, 0)


def test_finish_switch_common_does_not_repeat_reset(monkeypatch):
    """收尾公共段不再补归零：归零已在 _switch_done 开头、GOTO 之前发出，
    重复发会把 Cubase 刚追补的新歌移调值盖回 0。"""
    monkeypatch.setattr(sg.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, legacy=None: {})
    app = _app(monkeypatch)
    app.insts["juno"].shift, app.insts["ax"].shift = 2, 1      # 模拟 Cubase 已追补新歌的值
    sg.App._finish_switch_common(
        app, {"path": "/p2", "song_name": "S", "point": None}, False)
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (2, 1)
    assert app.insts["juno"].switcher.shifts == []
    assert app.cur_song_path == "/p2"


def test_reload_entry_slots_never_resets(monkeypatch):
    """同工程定位点跳转/对位只重装槽位：移调不动。"""
    monkeypatch.setattr(sg.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, legacy=None: {})
    app = _app(monkeypatch)
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    sg.App._reload_entry_slots(app, {"path": "/p1", "point": None})
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (7, 5)
    assert app.insts["juno"].switcher.shifts == [] and app.insts["ax"].switcher.msgs == []
    assert app.insts["juno"].switcher.bumps == 1


def _adopt_app():
    app = _app()
    app.pl_keys = ["a", "b"]
    ents = {"a": {"song_name": "X", "display": "X", "path": "/p1", "point": None},
            "b": {"song_name": "Y", "display": "Y", "path": "/p2", "point": None}}
    app._resolve_entry = lambda k: ents.get(k)
    app.watch = types.SimpleNamespace(reset=lambda: None,
                                      set_duration=lambda d, left=None: None)
    app.loaded = []
    app._adopted_load = lambda k, gen: app.loaded.append(k)
    app._adopt_entry = lambda i, k, e: \
        sg.App._adopt_entry(app, i, k, e)
    return app


def test_adopt_resets_only_when_project_changed():
    app = _adopt_app()
    app.insts["juno"].shift = 4
    sg.App._adopt(app, "Y", True)                      # 人工在 DAW 开了别的工程
    assert app.loaded == ["b"] and app.insts["juno"].shift == 0
    assert app.insts["juno"].switcher.shifts == [(0, False)]

    app = _adopt_app()                                 # 工程没变、播放列表被编辑
    app.insts["juno"].shift = 4
    sg.App._adopt(app, "Y", False)
    assert app.loaded == ["b"] and app.insts["juno"].shift == 4
    assert app.insts["juno"].switcher.shifts == []

    app = _adopt_app()                                 # 开了歌单外的工程：游离也归零
    app.insts["juno"].shift = 4
    sg.App._adopt(app, "Z", True)
    assert app.loaded == [] and app.cur is None and app.insts["juno"].shift == 0


def _panic_app():
    app = _app()
    app.ctrl = types.SimpleNamespace(panic=lambda: None)
    app.ctl = app.sync = None
    app.clock_hint, app.clock_port = "", None
    app.live = False
    app.ever = True             # 本工程收到过 QF=走带状态已知（未配时码=未知）
    app.watch = types.SimpleNamespace(
        is_transport_live=lambda: app.live, ever_live=lambda: app.ever,
        suppress_advance=lambda: None)
    app._delay_play_cancel = lambda: None
    app._transport_state = lambda: sg.App._transport_state(app)
    return app


def _wait(cond):
    deadline = time.monotonic() + 3.0
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_panic_resets_shift():
    app = _panic_app()
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    sg.App._panic(app)
    assert _wait(lambda: app.insts["juno"].shift == 0 and app.insts["ax"].shift == 0)
    assert app.insts["juno"].switcher.shifts == [(0, False)]


def test_panic_keeps_shift_when_transport_state_unknown():
    """时码端口未配/本工程从未收到 QF=走带未知：全停不得把移调归零——
    没开时码的工程全停时可能真在播，归零=演出中把两琴掰回原调。"""
    app = _panic_app()
    app.ever = False                       # 从未收到过 QF
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    sg.App._panic(app)
    assert _wait(lambda: bool(app.insts["juno"].switcher.msgs))   # 静音序列已发=线程跑完
    time.sleep(0.05)
    assert app.insts["juno"].shift == 7 and app.insts["ax"].shift == 5
    assert app.insts["juno"].switcher.shifts == []


def test_panic_cancels_c2_before_quiet_window():
    """全停立刻取消 C2 预载事务（2 秒走带核验窗内迟到的 C2 off 不得
    把预载目标推上屏）；取消发生在发走带停止之前。"""
    calls = []

    class _Port:
        class _On:
            def cancel_transaction(self, why):
                calls.append(("cancel", why))
        _on_note = _On()

    app = _panic_app()
    app.port = _Port()

    def panic():
        calls.append(("panic", None))
    app.ctrl = types.SimpleNamespace(panic=panic)
    app.live = True                 # 播放中：走核验+发停止路径
    sg.App._panic(app)
    assert _wait(lambda: any(c[0] == "cancel" for c in calls))
    assert [c[0] for c in calls].index("cancel") \
        < [c[0] for c in calls].index("panic")


def test_panic_keeps_shift_if_transport_restarted():
    """全停后 2 秒内核验窗内用户重新起播：段内移调是应有状态，不得归零。"""
    app = _panic_app()
    app.insts["juno"].shift, app.insts["ax"].shift = 7, 5
    live_after_quiet = False
    orig = app.insts["ax"].switcher.submit_msgs

    def quiet_then_live(msgs, why="", quiet=False):
        nonlocal live_after_quiet
        orig(msgs, why, quiet)
        live_after_quiet = True                   # 静音序列发完=走带已恢复
        app.live = True

    app.insts["ax"].switcher.submit_msgs = quiet_then_live
    sg.App._panic(app)
    assert _wait(lambda: live_after_quiet)
    time.sleep(0.2)
    assert (app.insts["juno"].shift, app.insts["ax"].shift) == (7, 5)
    assert app.insts["juno"].switcher.shifts == []


# ---- 发送器：静默重发 ----

def test_tone_switcher_quiet_resend(monkeypatch):
    logs, results, ret = [], [], {"v": None}
    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append,
                               on_result=lambda d, e: results.append((d, e)))
    monkeypatch.setattr(kbd_auto, "send_slot", lambda *a, **kw: ret["v"])
    try:
        sw.submit_msgs(juno_p.shift_msgs(2),
                       why="JUNO 全局移调 +2 半音", quiet=True)   # 静默成功
        sw.submit_msgs(juno_p.shift_msgs(3),
                       why="JUNO 全局移调 +3 半音")                # 变值照常
        assert _wait(lambda: len(results) >= 1)   # 前两单已消费（FIFO）
        assert logs == ["JUNO 全局移调 +3 半音"]    # 静默成功那单无痕
        ret["v"] = "端口没了"
        sw.submit_msgs(juno_p.shift_msgs(3),
                       why="JUNO 全局移调 +3 半音", quiet=True)   # 静默失败必报
        assert _wait(lambda: len(results) >= 2)
        assert logs == ["JUNO 全局移调 +3 半音",
                        "JUNO 全局移调 +3 半音失败：端口没了"]
        assert results == [("JUNO 全局移调 +3 半音", None),
                           ("JUNO 全局移调 +3 半音", "端口没了")]
    finally:
        sw.stop()


def test_tone_switcher_survives_malformed_item(monkeypatch):
    """队列里混进非 3 元组的项：解包在 try 外，此前一个畸形项就让发送线程
    永久死亡（此后音色/移调全哑且零日志）。现在跳过并继续消费。"""
    logs = []
    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append)
    monkeypatch.setattr(kbd_auto, "send_slot", lambda *a, **kw: None)
    try:
        sw._q.put(((0.0, None), "quit-marker"))
        sw.submit_msgs(juno_p.shift_msgs(2), why="t-after-malformed")
        assert _wait(lambda: logs == ["t-after-malformed"])
    finally:
        sw.stop()


# ---- 「最近切换」卡：失败原因只留短句 ----

def test_brief_err():
    be = kbd_auto.brief_err
    assert be(None) is None and be("") == ""
    assert be("未找到含「JUNO」的 MIDI 输出端口；现有：A、B") == "输出端口未找到"
    assert be("SysEx 发送失败") == "SysEx 发送失败"
    assert be("短消息发送失败，code 5") == "短消息发送失败，code 5"
    assert be("超时；现有：X") == "超时"


def test_shift_why_zero_says_reset():
    assert sg._shift_why("JUNO", 0) == "JUNO 移调归零"
    assert sg._shift_why("JUNO", 2) == "JUNO 全局移调 +2 半音"
    assert sg._shift_why("AX-09", -12) == "AX-09 全局移调 -12 半音"


def test_kb_result_short_for_status_card():
    app = _app()
    sg.App._on_kb_result(app, "JUNO 移调归零",
                         "未找到含「JUNO」的 MIDI 输出端口；现有：A、B、C")
    assert app._kb_last == "JUNO 移调归零失败：输出端口未找到"
    sg.App._on_kb_result(app, "音色切换", "SysEx 发送失败")
    assert app._kb_last == "音色切换失败：SysEx 发送失败"
    sg.App._on_kb_result(app, "JUNO 移调归零", None)
    assert app._kb_last == "已发送：JUNO 移调归零"


def test_port_missing_failure_keeps_card_short_log_full(monkeypatch):
    """端到端：预检过后发送才失败（运行中拔口）→ 运行日志留全文，「最近
    切换」卡只拿短句。整句进卡有卡片四倍宽，会被跑马灯带着整行滑走
    （11-25 真机实测 3.5s 后卡片空白）。"""
    monkeypatch.setattr(kbd_auto, "all_out_devices",
                        lambda: [(0, "Loop A"), (1, "Loop B")])
    app = _app(monkeypatch)
    logs = []
    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append,
                               on_result=lambda d, e: sg.App._on_kb_result(
                                   app, d, e))
    try:
        app.insts["juno"].switcher = sw
        app.insts["juno"].shift, app.insts["juno"].shift_ack = 0, 0
        # all_out_devices 只列「Loop」，配置却要「JUNO」：预检放行由 autouse
        # fixture 给，发送器实际找不到口=走失败路径（等价运行中拔口）
        sg.App._shift_step(app, "juno", 1)
        assert _wait(lambda: bool(logs))
    finally:
        sw.stop()
    assert logs == ["JUNO 全局移调 +1 半音失败：未找到含「JUNO」的 MIDI "
                    "输出端口；现有：Loop A、Loop B"]
    assert app._kb_last == "JUNO 全局移调 +1 半音失败：输出端口未找到"
    assert app.insts["juno"].shift == 0                         # 失败不累计


# ---- 网页步进 ----

def test_shift_step_direct():
    app = _app()
    assert sg.App._shift_step(app, "juno", 1) is None
    assert app.insts["juno"].shift == 1
    sg.App._shift_step(app, "juno", 12)
    sg.App._shift_step(app, "juno", -1)
    assert app.insts["juno"].shift == 12
    sg.App._shift_step(app, "juno", 0)                 # 归零
    assert app.insts["juno"].shift == 0 and app.insts["juno"].switcher.shifts[-1] == (0, False)
    sg.App._shift_step(app, "ax", 12)
    assert app.insts["ax"].shift == 12
    sg.App._shift_step(app, "ax", 0)
    assert app.insts["ax"].shift == 0 and len(app.insts["ax"].switcher.msgs) == 2
    app.insts["ax"].switcher = None                             # 没配输出口：报错不记账
    assert sg.App._shift_step(app, "ax", 1) == sg.ui_text.SHIFT_NO_OUTPUT
    assert app.insts["ax"].shift == 0
    assert "未知乐器" in sg.App._shift_step(app, "ghost", 1)   # 插件已删的陈旧前端


def _drain(app):
    while True:
        try:
            fn = app.calls.get(timeout=0.2)
        except queue.Empty:
            continue
        fn()


def _req(port, path, body):
    conn = http.client.HTTPConnection(LOOP, port, timeout=5)
    try:
        conn.request("POST", path, body=json.dumps(body).encode(),
                     headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        data = r.read().decode("utf-8")
        return r.status, (json.loads(data) if data.startswith("{")
                          else {"raw": data})
    finally:
        conn.close()


def test_shift_endpoint():
    """/shift：合法载荷经 calls 投递到 App 方法（真 _shift_step）；非法
    inst/delta、bool、浮点、旧形状 400；方法回错误串=400。"""
    app = _app()
    app.calls = queue.Queue()
    app._shift_step = lambda inst, delta: sg.App._shift_step(app, inst, delta)
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None, lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        code, body = _req(port, "/shift", {"inst": "juno", "delta": 1})
        assert code == 200 and body["ok"] is True and app.insts["juno"].shift == 1
        code, _b = _req(port, "/shift", {"inst": "juno", "delta": 12})
        assert code == 200 and app.insts["juno"].shift == 13
        code, _b = _req(port, "/shift", {"inst": "ax", "delta": -12})
        assert code == 200 and app.insts["ax"].shift == -12
        code, _b = _req(port, "/shift", {"inst": "juno", "delta": 0})
        assert code == 200 and app.insts["juno"].shift == 0
        for bad in ({"inst": "x", "delta": 1}, {"inst": "juno", "delta": 2},
                    {"inst": "juno", "delta": True}, {"inst": "juno"},
                    {"inst": "juno", "delta": 1.0}, {"delta": 1},
                    {"note": 49, "on": True}):
            code, _b = _req(port, "/shift", bad)
            assert code == 400, bad
        assert (app.insts["juno"].shift, app.insts["ax"].shift) == (0, -12)   # 非法载荷不动记账
        app.insts["ax"].switcher = None
        code, body = _req(port, "/shift", {"inst": "ax", "delta": 1})
        assert code == 400 and body["error"] == sg.ui_text.SHIFT_NO_OUTPUT
    finally:
        srv.shutdown()


# ---- CC18/19 bank 预载：管线（模式门/幂等/代际/清账）与触发点裁剪 ----

def test_preload_pipeline_and_trimmed_trigger(monkeypatch):
    """预载全链：模式未立不预载→全序列触发立模式→同 bank 预载幂等跳过→
    跨 bank 预载发 BS 落账→触发裁剪成单条 PC→bump 清账回全序列。"""
    logs, sent = [], []
    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append)
    monkeypatch.setattr(kbd_auto, "send_slot",
                        lambda cfg, msgs, keep=None:
                        (sent.append(msgs) or None))
    slot = {"msb": 87, "lsb": 0, "pc": 5}
    slot2 = {"msb": 87, "lsb": 1, "pc": 6}
    try:
        sw.submit_preload(slot, "E4")        # 模式未立：静默跳过
        time.sleep(0.15)
        assert sent == [] and not any("预载" in m for m in logs)
        sw.submit(slot, "E4")                # 全序列触发：立模式+bank
        assert _wait(lambda: sw._mode == 0 and len(sent) >= 1)
        assert len(sent[0]) == 4             # SysEx+CC0+CC32+PC
        sent.clear()
        sw.submit_preload(slot, "E4")        # 同 bank：幂等跳过
        time.sleep(0.15)
        assert sent == [] and not any("就位" in m for m in logs)
        sw.submit_preload(slot2, "F4")       # 跨 bank：发 BS 落账
        assert _wait(lambda: sw._bank == (87, 1, 0))
        assert sent == [[("short", 0xB0 | 87 << 16, kbd_auto.MSG_GAP),
                         ("short", 0xB0 | 32 << 8 | 1 << 16,
                          kbd_auto.MSG_GAP)]]
        assert any("就位" in m for m in logs)
        sent.clear()
        sw.submit(slot2, "F4")               # 触发点裁剪：单条 PC
        assert _wait(lambda: len(sent) >= 1)
        assert sent == [[("short", 0xC0 | 6 << 8, 0)]]
        sw.bump()                            # 清账：下一触发回全序列
        time.sleep(0.05)
        sw.submit(slot, "E4")
        assert _wait(lambda: len(sent) >= 2 and len(sent[1]) == 4)
        # 全序列本身就是清账证据；此处顺验触发后重新立账
        assert _wait(lambda: sw._mode == 0 and sw._bank == (87, 0, 0))
    finally:
        sw.stop()


def test_preload_failure_and_stale_generation(monkeypatch):
    """预载失败清账（琴上实况未知，下一触发全序列）+ 旧代际预载静默作废。"""
    logs, ret = [], {"err": None}
    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append)
    monkeypatch.setattr(kbd_auto, "send_slot", lambda *a, **kw: ret["err"])
    try:
        sw._mode = 0                         # 直立模式（省一轮全序列）
        sw.submit_preload({"msb": 87, "lsb": 0, "pc": 5}, "E4")
        assert _wait(lambda: sw._bank == (87, 0, 0))
        ret["err"] = "端口没了"
        sw.submit_preload({"msb": 87, "lsb": 2, "pc": 9}, "F4")
        assert _wait(lambda: sw._bank is None)
        assert any("预载" in m and "失败" in m for m in logs)
        # 旧代际（bump 前入队的预载）：静默丢弃，不发送不落账
        sw._bank = (87, 9, 0)
        sw._q.put(("preload", {"msb": 87, "lsb": 3, "pc": 1}, "旧代际",
                   sw.epoch - 1))
        time.sleep(0.2)
        assert sw._bank == (87, 9, 0)
        assert not any("旧代际" in m for m in logs)
    finally:
        sw.stop()


def test_preload_exception_not_fires_stale_on_done(monkeypatch):
    """E-1 回归：上一单 msgs 带 on_done，随后预载发送路径抛异常——异常
    兜底不得误触发上一轮的 on_done（is_msgs/on_done 跨迭代残留）。"""
    logs, fired = [], []
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return None

    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append)
    monkeypatch.setattr(kbd_auto, "send_slot", flaky)
    try:
        sw._mode = 0                        # 预立模式：过模式门才到发送路径
        sw.submit_msgs(juno_p.shift_msgs(2),
                           on_done=lambda err: fired.append(err))
        sw.submit_preload({"msb": 87, "lsb": 0, "pc": 5}, "E4")
        assert _wait(lambda: calls["n"] >= 2)
        time.sleep(0.15)
        assert fired == [None]               # 只有第一单；预载异常不串台
        assert any("预载异常" in m for m in logs)
    finally:
        sw.stop()


def test_preload_exception_forgets_state(monkeypatch):
    """预载发送路径抛异常：可能已发出部分 BS，琴上实况未知，必须清账
    （否则下一触发被裁成单条 PC，可能落进错误 bank）。"""
    logs = []
    calls = {"n": 0}

    def flaky(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("boom")
        return None

    sw = kbd_auto.ToneSwitcher(juno_p.Instrument(),
                                   dict(juno_p.MANIFEST["defaults"]), logs.append)
    monkeypatch.setattr(kbd_auto, "send_slot", flaky)
    try:
        sw._mode = 0
        sw.submit_preload({"msb": 87, "lsb": 0, "pc": 5}, "E4")
        assert _wait(lambda: sw._bank == (87, 0, 0))
        sw.submit_preload({"msb": 87, "lsb": 2, "pc": 9}, "F4")
        assert _wait(lambda: sw._bank is None), "预载异常未清账"
        assert any("预载异常" in m for m in logs)
    finally:
        sw.stop()


def test_kb_preload_cc_end_to_end():
    """CC18/19 入口：命中映射提交预载、未映射告警一次、非槽位值静默
    （轨复位 0/区外音）、切歌中（ctrl.busy）静默忽略。"""
    app = _app()
    app._pre_warned = set()
    app._kb_preload = (lambda inst, val:
                       sg.App._kb_preload(app, inst, val))
    sub = []
    app.insts["juno"].slots = {72: {"msb": 87, "lsb": 0, "pc": 5}}
    app.insts["juno"].switcher = types.SimpleNamespace(
        submit_preload=lambda slot, why: sub.append((slot, why)))
    _cc(app, 18, 72)                        # ctrl=None：非切歌中，放行
    assert sub == [({"msb": 87, "lsb": 0, "pc": 5}, "C4")]
    _cc(app, 18, 75)                        # 槽位音符但未映射：告警一次
    assert len(sub) == 1 and len(app.q) == 1
    _cc(app, 18, 75)
    assert len(app.q) == 1                   # 同值不重复告警
    for bad in (60, 0, 64, 127):             # 非槽位值：全静默
        _cc(app, 18, bad)
    assert len(app.q) == 1
    app.ctrl = types.SimpleNamespace(busy=True)
    _cc(app, 18, 72)                        # 切歌中：静默忽略
    assert len(sub) == 1
    # AX：CC19 走 ax 槽位表/ax 收发器
    app.ctrl = None
    app.insts["ax"].slots = {84: {"msb": 87, "lsb": 1, "pc": 3}}
    app.insts["ax"].switcher = types.SimpleNamespace(
        submit_preload=lambda slot, why: sub.append(("ax", slot, why)))
    _cc(app, 19, 84)
    assert sub[-1] == ("ax", {"msb": 87, "lsb": 1, "pc": 3},
                       kbd_auto.note_name(84))
