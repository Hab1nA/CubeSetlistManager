# -*- coding: utf-8 -*-
"""谱面服务器条目名 × 定位点：cue 带的名字按条目类型取值——裸条目
=工程名、定位点条目=点名本身（用户拍板：点名以外都不要，对端谱按点名
键存）。四条写口全验：跨工程切歌（_switch_done）、同工程切点（_goto_worker）、
重启恢复（_load_songs 恢复段）、手动跟随（_adopt）。"""
import pathlib
import queue
import sys
import threading
import types

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import setlist_gui
import _inst_helpers as _inst


class _Q(list):
    put = list.append


class _FakeWatch:
    def __init__(self):
        self.durs, self.lefts, self.resets = [], [], 0

    def set_duration(self, d, left=None):
        self.durs.append(d)
        self.lefts.append(left)

    def reset(self):
        self.resets += 1

    def position(self):
        return None


def _app():
    """stub App：定位点歌 X（两点）在播放列表展开为点条目。"""
    app = types.SimpleNamespace(
        by_key={"L": {"key": "L", "name": "X", "path": "/p1"}},
        points={"L": {"enabled": True, "counter": 2, "points": [
            {"id": 1, "name": "P1", "start": 0.0, "end": 30.0},
            {"id": 2, "name": "P2", "start": 30.0, "end": 60.0}]}},
        pl_keys=["pt:L#1", "pt:L#2"], end_beh=["", ""], cur=None,
        cur_song_path="/p1", cur_point_id=None,
        insts=_inst.make_insts(), mtc=None,
        watch=_FakeWatch(), q=_Q(),
        _load_lock=threading.Lock(), calls=queue.Queue())
    app._resolve_entry = lambda k: setlist_gui.App._resolve_entry(app, k)
    app._adopt_entry = lambda i, k, e: \
        setlist_gui.App._adopt_entry(app, i, k, e)
    app.sync = None                 # VJ 媒体链路不在本测范围
    app._goto_ack = None            # 同位 GOTO 跳过：无在途定位
    app._vj_point_changed = lambda: \
        setlist_gui.App._vj_point_changed(app)
    _inst.bind(app)
    fed = []
    app.score_server = types.SimpleNamespace(preload=lambda s: fed.append(s))
    return app, fed


def test_goto_worker_point_switch_preloads_point_display():
    """同工程切点也是「当前条目」变更：谱面服务器名必须随切点改写——漏写=
    cue 带上一个条目的名（对端按错曲起拍）。"""
    app, fed = _app()
    app.cur = 0
    app._goto_send = lambda start, label: None
    app._reload_entry_slots = lambda e: None
    app._reseed_landed = lambda start: \
        setlist_gui.App._reseed_landed(app, start)
    setlist_gui.App._goto_worker(app, 1, app._resolve_entry("pt:L#2"),
                                 False, False)
    while True:                          # finish 已入 calls 队列：排干执行
        try:
            app.calls.get_nowait()()
        except queue.Empty:
            break
    assert app.cur == 1
    assert fed == ["P2"]             # 点名本身，非工程名


def test_switch_done_point_entry_preloads_point_display():
    """跨工程切到定位点条目：预载发点名而非工程名。"""
    app, fed = _app()
    app._goto_send = lambda start, label: None
    app._finish_switch_common = lambda e, p, seq=None: None
    app._reseed_landed = lambda start: \
        setlist_gui.App._reseed_landed(app, start)
    app._switch_key = "pt:L#1"
    app._play_after_switch = False
    setlist_gui.App._switch_done(app, "X")
    assert fed == ["P1"]


def test_startup_restore_point_entry_preloads_display(monkeypatch, tmp_path):
    """重启恢复到定位点条目（演出第一首的常态路径）：补预载也须发点名，
    否则首歌启动音符的 cue 带工程名（对端不识别）。"""
    app, fed = _app()
    app._startup_done = False            # 启动线程（恢复段唯一入口）
    app.ccfg = {"projectsRoot": str(tmp_path)}
    app.facts = {"song_ext": ".cpr"}
    app._lib_query = ""
    app._probe_durations = lambda songs: None
    app.dur_src = {}
    app.cur_song_path = None
    app.songs = []
    app._persist = lambda: None
    app._entry_alive = lambda k: True
    monkeypatch.setattr(setlist_gui, "scan_library",
                        lambda root, ext: [{"key": "L", "name": "X",
                                            "path": "/p1"}])
    monkeypatch.setattr(setlist_gui.points, "load_points",
                        lambda d: (app.points["L"], None))
    monkeypatch.setattr(setlist_gui.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, **kw: {})
    monkeypatch.setattr(setlist_gui.cpr_meta, "read_locators",
                        lambda p: (0.0, 120.0))
    monkeypatch.setattr(setlist_gui.daw_ctrl, "current_project",
                        lambda: (1, "Cubase Pro 工程 - X"))
    setlist_gui.App._load_songs(app)
    assert app.cur == 0
    assert fed == ["P1"]             # 恢复即预载点名（非工程名 X）


def test_adopt_point_entry_preloads_display(monkeypatch):
    """手动跟随命中定位点条目：预载发该条目显示名（与切歌路径同口径）。"""
    monkeypatch.setattr(setlist_gui.cpr_meta, "read_locators",
                        lambda p: (0.0, 120.0))
    monkeypatch.setattr(setlist_gui.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, **kw: {})
    app, fed = _app()
    app.cur = None                       # 游离后跟随：命中首条=点条目
    app._adopted_load = lambda key, gen: \
        setlist_gui.App._adopted_load(app, key, gen)
    setlist_gui.App._adopt(app, "X")
    assert fed == ["P1"]


def test_adopt_position_aware_picks_current_segment(monkeypatch):
    """手动跟随命中多段歌：采纳与预载按光标所在段取，不再是盲取播放列表
    首个（11-29 P2 分叉根修——指针与谱面名在采纳时刻即对齐）。"""
    monkeypatch.setattr(setlist_gui.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, **kw: {})
    app, fed = _app()
    app.cur = None
    app.mtc = types.SimpleNamespace(position=lambda: 45.0)   # 光标在 P2 段内
    app._adopted_load = lambda key, gen: None
    setlist_gui.App._adopt(app, "X")
    assert app.cur == 1 and fed == ["P2"]


def test_adopt_position_unknown_keeps_first(monkeypatch):
    """位置未知（刚开工程全帧未到）：回落播放列表序首个（同旧口径）。"""
    monkeypatch.setattr(setlist_gui.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, **kw: {})
    app, fed = _app()
    app.cur = None
    app.mtc = None
    app._adopted_load = lambda key, gen: None
    setlist_gui.App._adopt(app, "X")
    assert app.cur == 0 and fed == ["P1"]


def test_score_cue_name_derives_next_segment():
    """cue 即时名反查（演出惯例：段起点提前出声 4 小节、启动音符画提前
    2 小节处 → 音符恒在目标段区间内）：音符位置落在哪个段内即进哪个段；
    不在任何段内（空档/越界/音符画错）→ None=回落注册名。"""
    app, _fed = _app()
    app.mtc = types.SimpleNamespace(position=lambda: 38.0)   # P2 段内的 D2
    assert setlist_gui.App._score_cue_name(app) == "P2"
    app.mtc = types.SimpleNamespace(position=lambda: 5.0)    # P1 段内的 D2
    assert setlist_gui.App._score_cue_name(app) == "P1"
    app.mtc = types.SimpleNamespace(position=lambda: 61.0)   # 已过全部段
    assert setlist_gui.App._score_cue_name(app) is None
    app.mtc = types.SimpleNamespace(position=lambda: 38.0)
    app.cur_song_path = "/other.cpr"      # 装载工程不在库/去同步
    assert setlist_gui.App._score_cue_name(app) is None


def test_apply_score_preloads_point_name(monkeypatch):
    """设置页热应用（改地址/令牌后保存）补的预载也要发点名：当前条目是
    定位点时发工程名=对端 cue 后按错曲放错谱。"""
    monkeypatch.setattr(setlist_gui, "_load_config",
                        lambda: {"scoreServer": {"enabled": True,
                                                 "url": "http://1.2.3.4:8765"}})
    app, fed = _app()
    app.cur = 1                          # 当前条目=pt:L#2
    app.score_server = types.SimpleNamespace(
        active=True,
        apply=lambda cfg: None,
        preload=lambda s: fed.append(s))
    setlist_gui.App._apply_score(app)
    assert fed == ["P2"]


def _lib_app(tmp_path, monkeypatch):
    """带真实 sidecar 目录的 stub App（_points_sync_list/_toggle_points
    要真落盘）：库 L 两点、当前装载 pt:L#1。"""
    import kbd_auto
    cpr = tmp_path / "song.cpr"
    cpr.write_text("", encoding="utf-8")
    monkeypatch.setattr(setlist_gui.kbd_auto, "load_slots",
                        lambda p, kind=None, point_id=None, **kw: {})
    app, fed = _app()
    app.by_key = {"L": {"key": "L", "name": "X", "path": str(cpr)}}
    app.cur = 0
    app.cur_song_path = str(cpr)
    app.cur_point_id = 1
    app.slots = {}
    app._switch_key = None              # _toggle_points 触及
    app._pending_switch = None
    app.durations = {}                  # 整曲分支 _sync_watch_span 触及
    app.dur_src = {}
    app._repick_cur_by_position = lambda k: \
        setlist_gui.App._repick_cur_by_position(app, k)
    app._sync_watch_span = lambda: \
        setlist_gui.App._sync_watch_span(app)
    app._persist = lambda: None
    app._reload_entry_slots = lambda e: \
        setlist_gui.App._reload_entry_slots(app, e)
    return app, fed


def test_point_edit_rename_updates_score_name(tmp_path, monkeypatch):
    """改当前点名字：谱面名须跟上新点名——改名恰是对齐对端谱库的时机，
    不写=cue 带旧名（同工程 _adopt 提前返回，无自愈）。"""
    app, fed = _lib_app(tmp_path, monkeypatch)
    app.points["L"]["points"][0]["name"] = "REN"
    assert setlist_gui.App._points_sync_list(app, "L") is None
    assert fed == ["REN"]


def test_point_edit_desynced_pointer_writes_nothing(tmp_path, monkeypatch):
    """指针与装载去同步（在播条目被移出节目单）：编辑他歌点名不得覆写
    在播工程的谱面名（path 门）。"""
    app, fed = _lib_app(tmp_path, monkeypatch)
    app.cur_song_path = "/other.cpr"    # 装载=他工程，指针仍指 pt:L#1
    app.points["L"]["points"][0]["name"] = "REN"
    assert setlist_gui.App._points_sync_list(app, "L") is None
    assert fed == []


def test_point_del_current_updates_score_name(tmp_path, monkeypatch):
    """删正在播放的点：remap 落同歌首个条目，谱面名随落点条目改写。"""
    app, fed = _lib_app(tmp_path, monkeypatch)
    app.points["L"]["points"] = app.points["L"]["points"][1:]  # 删 P1
    assert setlist_gui.App._points_sync_list(app, "L") is None
    assert fed == ["P2"]


def test_toggle_points_updates_score_name(tmp_path, monkeypatch):
    """启停定位点：粒度翻转（pt↔裸）名字不同，谱面名随当前条目改写。"""
    app, fed = _lib_app(tmp_path, monkeypatch)
    setlist_gui.App._toggle_points(app, "L", False)
    assert fed == ["X"]                  # 停用→整曲条目=工程名
    setlist_gui.App._toggle_points(app, "L", True)
    assert fed == ["X", "P1"]            # 启用→回落首个点条目=点名
