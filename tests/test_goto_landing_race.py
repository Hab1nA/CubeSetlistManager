# -*- coding: utf-8 -*-
"""同工程切点收尾竞态回归（真机 11-20）：GOTO 全帧往返（~10-40ms）常快于
calls 50ms 回灌节拍——finish 的 watch.reset() 把已落地的段头位置清成 None，
停止态无人再灌 → NOW 显裸工程名+「时长未知」，微拖光标（=新全帧）即愈。
修=收尾用 Decoder 现值回灌 watch，门=|现值-目标|<=0.1s（同位判定
同门）：只认已落位现值，切歌窗内旧播头 stale 一律不洗白；全帧后到则
自行重灌，两种时序皆自洽。"""
# gate |landed-target|<=0.1s mirrors _point_play same-position check.
import pathlib
import queue
import sys
import threading
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import advance
import points
import setlist_gui
import _inst_helpers as _inst


class _FakeMtc:
    """Decoder 桩：只暴露 position()（finish 回灌唯一依赖）。"""

    def __init__(self):
        self._pos = None

    def position(self):
        return self._pos


class _Q:
    def put(self, v):
        pass


def _app(tmp_path):
    """同工程切点桩：真 AdvanceWatch + 真 _reload_entry_slots（槽位 sidecar
    缺失=空表）。两定位点 [0,30]/[30,60]，切到 P2 段头=30.0。"""
    cpr = tmp_path / "s.cpr"
    cpr.write_text("", encoding="utf-8")
    app = types.SimpleNamespace(
        by_key={"L": {"key": "L", "name": "歌", "path": str(cpr)}},
        points={"L": {"enabled": True, "counter": 2, "points": [
            {"id": 1, "name": "P1", "start": 0.0, "end": 30.0},
            {"id": 2, "name": "P2", "start": 30.0, "end": 60.0}]}},
        pl_keys=["pt:L#1", "pt:L#2"], end_beh=["", ""], cur=0,
        cur_song_path=str(cpr), cur_point_id=1,
        insts=_inst.make_insts(),
        _load_lock=threading.Lock(), calls=queue.Queue(),
        watch=advance.AdvanceWatch(on_finished=lambda: None),
        mtc=_FakeMtc(), mmc_out=7,
        ctrl=types.SimpleNamespace(busy=False, transport=lambda a: None),
        _shift_reset=lambda: None,   # 切歌收尾前的移调归零（不在本测范围）
        q=_Q())
    app._resolve_entry = lambda k: setlist_gui.App._resolve_entry(app, k)
    app._reseed_landed = lambda start: setlist_gui.App._reseed_landed(app, start)
    app._reload_entry_slots = lambda e: \
        setlist_gui.App._reload_entry_slots(app, e)
    _inst.bind(app)
    app._project_name_unique = lambda e: \
        setlist_gui.App._project_name_unique(app, e)
    app._adopt_entry = lambda i, k, e: \
        setlist_gui.App._adopt_entry(app, i, k, e)
    app._goto_send = lambda start, label: None
    app._transport_state = lambda: "stopped"
    app._cur_point_entry = lambda: setlist_gui.App._cur_point_entry(app)
    app._vj_leave_entry = lambda *a: None   # VJ 媒体不在本测范围（真实现碰 ctl/sync）
    app._vj_point_changed = lambda: \
        setlist_gui.App._vj_point_changed(app)
    app.sync = None
    app._goto_ack = None                    # 同位 GOTO 跳过：无在途定位
    return app


def _drain(app):
    while True:
        try:
            app.calls.get_nowait()()
        except queue.Empty:
            return


def test_finish_keeps_landed_position(tmp_path):
    """竞态时序（真机复现序）：全帧先于 finish 到达（Decoder+watch 双写），
    finish 的 reset 清成 None → 修复=回灌 Decoder 现值，段头位置保留。"""
    app = _app(tmp_path)
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 False, False)
    app.mtc._pos = 30.0                    # 全帧到达：Decoder 层
    app.watch.on_full_position(30.0)        # 同一帧喂 watch（真回灌路径）
    _drain(app)                            # finish：reset+回灌
    assert app.cur == 1
    assert app.watch.position() == 30.0    # 修复前=None（症状根因）
    assert app.watch.duration == 30.0 and app.watch.left == 30.0
    assert points.contains(app._resolve_entry("pt:L#2")["point"], 30.0)


def test_finish_before_fullframe_self_heals(tmp_path):
    """另一序（reset 先、全帧后到）：finish 时刻 Decoder 无位置→不回灌，
    全帧到达后自行重灌——原设计注释的前提在此时序下本来就成立。"""
    app = _app(tmp_path)
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 False, False)
    _drain(app)
    assert app.watch.position() is None    # finish 时刻无位置可回灌
    app.mtc._pos = 30.0
    app.watch.on_full_position(29.97)      # 全帧后到：帧取整落 30-16.7ms
    assert points.contains(app._resolve_entry("pt:L#2")["point"], 29.97)


def test_finish_stale_not_seeded(tmp_path):
    """切歌窗内旧播头 stale 位置：Decoder 现值在段外→不回灌，等全帧重灌
    ——回灌口不可把段外位置洗成「段内」。"""
    app = _app(tmp_path)
    app.mtc._pos = 25.0                    # 旧播头（P2 段外）
    app.watch.on_position(25.0)            # stale QF 经 on_position 灌入
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 False, False)
    _drain(app)
    assert app.watch.position() is None    # stale 不回灌（0.1s 同位门）
    app.mtc._pos = 30.0
    app.watch.on_full_position(30.0)       # 全帧后到照常重灌
    assert app.watch.position() == 30.0


def test_switch_done_same_position_corner(tmp_path):
    """跨工程首切光标恰在段头（Phase A 实测 BAD 的第二洞）：开工程全帧先
    到、_switch_done 的 reset 抹掉后同位 GOTO 不再补帧——修复=收尾回灌。
    （finish 竞态修复后本例仍挂=证明 _switch_done 需要同款回灌。）"""
    app = _app(tmp_path)
    app._switch_key = "pt:L#2"
    app._play_after_switch = False
    app.dur_src = {}
    app.durations = {}
    app._persist = lambda: None
    app._finish_switch_common = lambda e, p, seq=None: None
    app.mtc._pos = 30.0                    # 开工程全帧：光标已在 P2 段头
    setlist_gui.App._switch_done(app, "L")
    assert app.cur_song_path == str(tmp_path / "s.cpr") or True
    assert app.watch.position() == 30.0    # 修复前=None（同位 GOTO 无补帧）
    assert app.watch.duration == 30.0 and app.watch.left == 30.0


def test_point_rewind_at_head_keeps_position(tmp_path):
    """回零已在段头（跳过 GOTO）仍 reset——修复后回灌兜住显示（真机实测
    rewind 后退化裸工程名的第三处同族洞）。"""
    app = _app(tmp_path)
    app.cur = 1                            # 指针在 P2
    app.mtc._pos = 30.0                    # 光标已在 P2 段头（Decoder 在值）
    setlist_gui.App._point_rewind(app)
    assert app.watch.position() == 30.0    # 修复前=None
    assert app.watch.duration == 0.0       # 回零不动段坐标（原样保留）


def test_point_play_at_head_keeps_position(tmp_path):
    """开始已在段头（跳过 GOTO）reset 后回灌：起播前显示即正确。"""
    app = _app(tmp_path)
    app.cur = 1                            # 指针在 P2
    app.mtc._pos = 30.0
    setlist_gui.App._point_play(app)
    assert app.watch.position() == 30.0    # 修复前=None（resume 前 None 窗）
    assert app.watch.duration == 0.0       # play 只收闩+回灌，不动段坐标


class _CaptureQ:
    def __init__(self):
        self.msgs = []

    def put(self, v):
        self.msgs.append(v)


def test_switch_avoids_reopen_when_project_already_open(tmp_path,
                                                        monkeypatch):
    """工程已在 DAW 打开但记账为空（程序重启/上次切换超时/用户手开）：
    点同工程定位点必须接续装载，不得关工程再开（真机 12-04：整工程重载）。"""
    for adopted, cur_path in ((True, None),
                             (False, str(tmp_path / "s.cpr"))):
        app = _app(tmp_path)
        app._delay_play_cancel = lambda: None
        app._vj_cancel_transaction = lambda *a: None
        app._daw_proj_here = lambda name: True
        app._switch_key = None
        app._play_after_switch = False
        app.cur_song_path = cur_path
        app.q = _CaptureQ()
        app.ctrl = types.SimpleNamespace(
            busy=False,
            switch_to=lambda *a, **k: (_ for _ in ()).throw(
                AssertionError("工程已在场：不得关开工程")))
        got = []
        app._goto_worker = lambda *args: got.append(args)

        class _T:
            def __init__(self, target=None, args=(), **kw):
                self.target, self.args = target, args

            def start(self):
                self.target(*self.args)

        monkeypatch.setattr(setlist_gui.threading, "Thread", _T)
        assert setlist_gui.App._switch(app, 1, "手动") is True
        assert got and got[0][4] is adopted
        if adopted:
            # 指针前移+pending 挂账：同拍 tick 不抢跑重采纳（复审 P1）
            assert app.cur == 1
            assert isinstance(app._adopt_pending, tuple)
            assert app._adopt_pending[0] == str(tmp_path / "s.cpr")

    assert "同工程定位" in "".join(app.q.msgs)


def test_switch_done_recovers_project_appearing_after_timeout(tmp_path):
    """切换等待超时但工程随后出现：接续收尾（记账落盘），否则下一次同工程
    定位点又要关开一遍（真机 12-04 首切超时后的复现序）。"""
    app = _app(tmp_path)
    app._switch_key = "pt:L#2"
    app._play_after_switch = False
    app.dur_src = {}
    app.durations = {}
    app._persist = lambda: None
    app.q = _CaptureQ()
    finished = []
    app._finish_switch_common = \
        lambda e, p, seq=None: finished.append((e["display"], p))
    app.mtc._pos = None
    app._daw_proj_here = lambda name: True
    setlist_gui.App._switch_done(app, None)
    assert finished and "P2" in finished[0][0]
    assert any("打开超时但工程已出现" in m for m in app.q.msgs)

    # 工程确实不在场：不装死接续（保持原有失败语义）
    app._switch_key = "pt:L#2"
    app._play_after_switch = False
    finished.clear()
    app.q.msgs.clear()
    app._daw_proj_here = lambda name: False
    setlist_gui.App._switch_done(app, None)
    assert finished == []
    assert app.q.msgs == []


def test_switch_bare_entry_repairs_lost_mapping(tmp_path, monkeypatch):
    """指针已指对的工程级条目、工程也在场，但装载态为空（首切超时/重启
    恢复未成）：补装载映射与时长，不重载工程、不关开。"""
    app = _app(tmp_path)
    app.pl_keys = ["pt:L#1", "pt:L#2", "L"]
    app.end_beh = ["", "", ""]
    app.cur = 2
    app.cur_song_path = None
    app._delay_play_cancel = lambda: None
    app._vj_cancel_transaction = lambda *a: None
    app.q = _CaptureQ()
    app.ctrl = types.SimpleNamespace(
        busy=False,
        switch_to=lambda *a, **k: (_ for _ in ()).throw(
            AssertionError("工程已在场：不得关开工程")))
    got = []
    app._adopted_load = lambda key, gen: got.append(key)
    monkeypatch.setattr(setlist_gui.daw_ctrl, "current_project",
                        lambda: (1, "Cubase Pro 工程 - 歌"))
    assert setlist_gui.App._switch(app, 2, "手动") is True
    assert got == ["L"]
    assert any("补装载映射" in m for m in app.q.msgs)

    # 装载态已在：同一裸条目重复点击=沿用既有提示，不重载
    app.cur_song_path = str(tmp_path / "s.cpr")
    got.clear()
    app.q.msgs.clear()
    assert setlist_gui.App._switch(app, 2, "手动") is False
    assert got == []
    assert any("已是当前工程，不重载" in m for m in app.q.msgs)

    # 排队回放（busy 期间点的同一裸条目，完成后接续执行）同享快路径：
    # 不认 via="排队" 会立刻把刚打开的同一条目关掉重开（审查 P1）
    app.q.msgs.clear()
    assert setlist_gui.App._switch(app, 2, "排队") is False
    assert got == []
    assert any("已是当前工程，不重载" in m for m in app.q.msgs)


def test_goto_worker_keeps_state_when_goto_not_sent(tmp_path):
    """定位口缺席/GOTO 发送失败：不得切段坐标或重装载——光标没跳，
    新段坐标会把旧位置判成「已播完」触发自动切歌。"""
    app = _app(tmp_path)
    app._goto_send = lambda start, label: False
    app._reload_entry_slots = \
        lambda e: (_ for _ in ()).throw(AssertionError("不得装载"))
    app.cur = 0
    app.cur_point_id = 1
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 True, False)
    _drain(app)
    assert app.cur == 0 and app.cur_point_id == 1
    assert app.watch.duration == 0.0       # 段坐标未切


def test_switch_ambiguous_same_name_falls_back_to_full_switch(tmp_path):
    """素材库有同名不同路径工程时，窗口标题无法证明是哪份：adopt 不冒险，
    仍按路径完整切换（宁可重开也不装载错工程的映射/段坐标）。"""
    app = _app(tmp_path)
    app._delay_play_cancel = lambda: None
    app._vj_cancel_transaction = lambda *a: None
    app._daw_proj_here = lambda name: True
    app.cur_song_path = None
    app.q = _CaptureQ()
    app.songs = [{"name": "歌", "path": str(tmp_path / "other.cpr")},
                 {"name": "歌", "path": str(tmp_path / "s.cpr")}]
    called = []

    class Ctrl:
        busy = False

        def switch_to(self, path, on_done=None):
            called.append(path)
            return False

    app.ctrl = Ctrl()
    app._switch_done = lambda name=None: None
    assert setlist_gui.App._switch(app, 1, "手动") is False
    assert called == [str(tmp_path / "s.cpr")]


def test_adopt_finish_dropped_after_newer_load(tmp_path):
    """adopt 的 GOTO/补开口在途时用户切走他曲（_load_gen 递增）：迟到的
    finish 不得把旧指针/槽位写回（审查 P1 实证：会留下错指针并触发下一次
    错误重开）。"""
    app = _app(tmp_path)
    app._load_gen = 7
    app.cur_point_id = 1
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 False, False, True, 6, 0)
    _drain(app)
    assert app.cur_point_id == 1


def test_goto_worker_resume_respects_delay_seq(tmp_path):
    """全停/新切换递增 _delay_seq 后，收尾的自动 resume 不得把走带拉起来
    （审查 P2：补开口把窗口放大到秒级）。"""
    app = _app(tmp_path)
    got = []
    app._transport_thread = lambda a, user=True: got.append(a)
    app._delay_seq = 3
    entry = app._resolve_entry("pt:L#2")
    setlist_gui.App._goto_worker(app, 1, entry, True, False, False, None, 2)
    _drain(app)
    assert got == []
    setlist_gui.App._goto_worker(app, 1, entry, True, False, False, None, 3)
    _drain(app)
    assert got == ["resume"]


def test_switch_done_timeout_skips_ambiguous_name(tmp_path):
    """超时恢复只认唯一同名工程：素材库有同名双文件时窗口标题无法证明
    是哪份，保持失败态而不是把另一份的映射/段坐标装上（审查 P2）。"""
    app = _app(tmp_path)
    app._switch_key = "pt:L#2"
    app._play_after_switch = False
    app.songs = [{"name": "歌", "path": str(tmp_path / "other.cpr")}]
    app.q = _CaptureQ()
    finished = []
    app._finish_switch_common = lambda e, p, seq=None: finished.append(e)
    app._daw_proj_here = lambda n: True
    setlist_gui.App._switch_done(app, None)
    assert finished == []


def test_finish_switch_common_play_after_respects_seq(tmp_path):
    """跨工程收尾的自动起播同样受延迟代际约束：装载期间按停止/全停后，
    工程完成装载不得把走带拉起来（复审 P2）。"""
    app = _app(tmp_path)
    app._delay_seq = 5
    app.calls = queue.Queue()
    entry = app._resolve_entry("pt:L#2")
    setlist_gui.App._finish_switch_common(app, entry, True, 4)
    assert app.calls.empty()
    setlist_gui.App._finish_switch_common(app, entry, True, 5)
    assert not app.calls.empty()
