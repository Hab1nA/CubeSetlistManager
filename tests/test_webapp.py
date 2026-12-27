# -*- coding: utf-8 -*-
"""新前端端点测试：/playlist /points /log /plcmd /ptcmd 走真 WebServer +
stub App（test_manual_adopt/_FakeWebApp 同款手法，不启 Tk）。"""
import http.client
import json
import os
import pathlib
import queue
import shutil
import sys
import threading
import time
import types

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import kbd_auto
import midi_bridge as mb
import obs_ctrl
import pedal
import setlist_gui as sg
import web_remote
import _inst_helpers as _inst
from plugins import ax09_lucina as ax_p
from plugins import juno_ds88 as juno_p

_LOOPBACK = "127.0.0.1"


def _rt(mod):
    plugin = mod.Instrument()
    return kbd_auto.InstRuntime(plugin,
                                dict(plugin.MANIFEST["defaults"]))




class _Q:
    put = None

    def __init__(self):
        self._l = []

    def put(self, v):
        self._l.append(v)


class _FakeWebApp:
    """只备齐被测端点触及的属性。"""

    def __init__(self):
        self.calls = queue.Queue()
        self.q = _Q()
        self.pl_keys = ["A/歌一", "pt:A/歌一#1", "pt:A/歌一#2", "B/歌二"]
        self.end_beh = ["next", "", "delay:5", ""]
        self.durations = {"A/歌一": 120.0}
        self.by_key = {"A/歌一": {"key": "A/歌一", "team": "A", "name": "歌一",
                                 "path": "/p1"},
                       "B/歌二": {"key": "B/歌二", "team": "B", "name": "歌二",
                                 "path": "/p2"}}
        self.points = {"A/歌一": {
            "enabled": True, "counter": 2, "points": [
                {"id": 1, "name": "定位点1", "start": 0.0, "end": 60.0},
                {"id": 2, "name": "定位点2", "start": 60.0, "end": 120.0}]}}
        # 2 元组=旧形状（lenient 兼容），3 元组=产生端定级
        self.log_ring = [(100.0, "启动", ""),
                         (105.0, "界面异常：X", "err"),
                         (106.0, "热点已停用")]
        self.cur = 0
        self._lib_view = lambda: [self.by_key["A/歌一"], self.by_key["B/歌二"]]

        def resolve(key):
            if key.startswith("pt:"):
                head, _, tail = key[3:].rpartition("#")
                p = (self.points.get(head) or {}).get("points", [])
                p = next((x for x in p if x["id"] == int(tail)), None)
                if p is None:
                    return None
                return {"display": "歌一 · " + p["name"], "path": "/p1",
                        "lib_key": head, "song_name": "歌一", "point": p}
            s = self.by_key.get(key)
            if s is None:
                return None
            return {"display": s["name"], "path": s["path"], "lib_key": key,
                    "song_name": s["name"], "point": None}

        self._resolve_entry = resolve
        self.pl_log = []

        def pl_cmd(op, key, payload=None):
            self.pl_log.append((op, key))
            return None

        self._pl_cmd_web = pl_cmd

        def pt_cmd(op, key, payload, span=None):
            self.pl_log.append((op, key, payload))
            return None

        self._points_cmd_web = pt_cmd
        self._pickdir_web = lambda: {"path": "D:/选目录"}
        self._pickfile_web = lambda: {"path": "C:/Cubase/Cubase13.exe"}
        self.learn_cancels = []
        self._pedal_learn_cancel_web = \
            lambda: self.learn_cancels.append(1)
        self.switch_log = []

        def _switch(i, why):
            self.switch_log.append((i, why))

        self._switch = _switch


def _drain(app):
    """模拟 Tk 主线程的 calls 排空循环（_run_on_app 的结果通路）。"""
    while True:
        try:
            fn = app.calls.get(timeout=0.2)
        except queue.Empty:
            continue
        fn()


def _req(method, port, path, body=None):
    """测试专用请求：主机字面量显式传入（回环），端口/路径显式校验。"""
    assert isinstance(port, int) and 0 < port < 65536
    assert isinstance(path, str) and path.startswith("/")
    conn = http.client.HTTPConnection(_LOOPBACK, port, timeout=5)
    try:
        conn.request(method, path, body=json.dumps(body).encode() if body
                     else None,
                     headers={"Content-Type": "application/json"} if body
                     else {})
        r = conn.getresponse()
        data = r.read().decode("utf-8")
        return r.status, (json.loads(data) if data.startswith("{")
                          else {"raw": data})
    finally:
        conn.close()


def _get(port, path):
    return _req("GET", port, path)[1]


def _post(port, path, body):
    return _req("POST", port, path, body)[1]


def test_cross_origin_gate():
    """CSRF 门：同源（Origin==Host）与无 Origin 放行，跨站/空源 403。"""
    assert web_remote._cross_origin("http://evil.example", "192.168.1.5:8765")
    assert web_remote._cross_origin("null", "127.0.0.1:60416")
    assert not web_remote._cross_origin(None, "192.168.1.5:8765")
    assert not web_remote._cross_origin(
        "http://192.168.1.5:8765", "192.168.1.5:8765")
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:
        conn = http.client.HTTPConnection(_LOOPBACK, port, timeout=5)
        try:
            conn.request("POST", "/cmd", body=b'{"action":"panic"}',
                         headers={"Content-Type": "text/plain",
                                  "Origin": "http://evil.example"})
            r = conn.getresponse()
            assert r.status == 403, r.read()
        finally:
            conn.close()
        assert app.calls.qsize() == 0          # 命令未入队
        # 同源放行：Host 与 Origin 一致（本服务页面的正常请求形态）
        st, resp = _req("POST", port, "/cmd", {"action": "switch", "index": 0,
                                               "key": "A/歌一"})
        assert st == 200 and resp["ok"] is True
        app.calls.get(timeout=2)()
        assert app.switch_log == [(0, "手动")]
    finally:
        srv.shutdown()


def test_switch_key_toctou():
    """key→下标必须在主线程执行时刻解析：HTTP 线程解完再入队=确认窗/
    pickdir 阻塞期间排在前面的 remove 先改表，陈旧下标切到邻曲。"""
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:                      # 不起 _drain：手工控制主线程执行时机
        assert _post(port, "/cmd", {"action": "switch", "index": 0,
                                    "key": "B/歌二"})["ok"] is True
        fn = app.calls.get(timeout=2)          # 已入队、未执行
        app.pl_keys.remove("B/歌二")           # 队列间隙被它端移除
        fn()                                   # 主线程此刻执行
        assert app.switch_log == []            # 静默跳过，绝不错切邻曲
        # 在列表内的 key 正常按 key 落位（不受传入 index 干扰）
        assert _post(port, "/cmd", {"action": "switch", "index": 0,
                                    "key": "A/歌一"})["ok"] is True
        app.calls.get(timeout=2)()
        assert app.switch_log == [(0, "手动")]
    finally:
        srv.shutdown()


def test_playlist_points_log_endpoints():
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        pl = _get(port, "/playlist")
        assert [x["key"] for x in pl["pl"]] == app.pl_keys
        assert pl["pl"][1]["pt"] is True and pl["pl"][1]["name"] == "歌一 · 定位点1"
        assert len(pl["lib"]) == 2
        # 行为逐行携带（逐行独立语义）：各显示各的值
        assert [x["beh"] for x in pl["pl"]] == ["next", "", "delay:5", ""]
        assert "endBeh" not in pl

        pts = _get(port, "/points")
        assert pts["projects"]["A/歌一"]["enabled"] is True
        assert pts["projects"]["A/歌一"]["points"][0]["end"] == 60.0

        lg = _get(port, "/log")
        assert lg["lines"][1]["msg"] == "界面异常：X"
        assert lg["lines"][1]["lv"] == "err"      # 产生端定级透传
        assert lg["lines"][2]["lv"] == ""          # 旧 2 元组 lenient 兜底

        assert _post(port, "/plcmd",
                     {"op": "add", "key": "B/歌二"})["ok"] is True
        assert app.pl_log[0] == ("add", "B/歌二")
        assert _post(port, "/ptcmd", {"op": "toggle",
                                      "key": "A/歌一",
                                      "payload": {"on": False}})["ok"] is True
        assert app.pl_log[1][0] == "toggle"

        # /cmd switch：key 优先解析（多端重排后下标漂移的根治）；
        # 陈旧下标 + 正确 key → 按 key 落位；key 已被移除 → 400 拒发
        assert _post(port, "/cmd", {"action": "switch", "index": 0,
                                    "key": "B/歌二"})["ok"] is True
        for _ in range(50):
            if app.switch_log:
                break
            time.sleep(0.02)
        assert app.switch_log[-1] == (3, "手动")   # 不是 index 0
        app.pl_keys = ["A/歌一"]                    # 模拟另一端移除该曲
        st, r = _req("POST", port, "/cmd",
                     {"action": "switch", "index": 0, "key": "B/歌二"})
        assert st == 400 and "不在播放列表" in r["error"]
        n = len(app.switch_log)
        for _ in range(10):
            time.sleep(0.05)
        assert len(app.switch_log) == n             # 未入队执行
        app.pl_keys = ["A/歌一", "pt:A/歌一#1", "B/歌二"]
    finally:
        srv.shutdown()


def test_pickdir_endpoint():
    """/pickdir：主线程对话框结果回传；kind=file 走文件选择。"""
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/pickdir", {}) == {"path": "D:/选目录"}
        assert _post(port, "/pickdir", {"kind": "file"}) == \
            {"path": "C:/Cubase/Cubase13.exe"}
        # 宿主无文件选择能力：明确 403 而非静默回落目录选择
        del app._pickfile_web
        code, body = _req("POST", port, "/pickdir", {"kind": "file"})
        assert code == 403 and "文件" in body["error"]
    finally:
        srv.shutdown()


def test_log_level_classifier():
    """产生端日志定级：err 先于 warn 判定，普通信息为空串。"""
    import setlist_gui
    assert setlist_gui._log_lv("VJ 显示位置未恢复") == "err"
    assert setlist_gui._log_lv("控制未启动：端口不可用") == "err"
    assert setlist_gui._log_lv("热点已停用") == "warn"
    assert setlist_gui._log_lv("翻谱推送未生效") == "warn"
    assert setlist_gui._log_lv("切换到《歌一》") == ""


def test_pedal_learn_cancel_endpoint():
    """/pedal/learn cancel:true → 主线程取消学习器（再点行/离页收口）。"""
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/pedal/learn",
                     {"cancel": True})["ok"] is True
        assert app.learn_cancels == [1]
    finally:
        srv.shutdown()


def test_vjmap_endpoint(tmp_path):
    """/vjmap：音符↔视频对应表——固定规则 31 行（72-101 视频音 + 102 熄屏），
    视频库宽松匹配（精确 basename / 「编号+空格」前缀）；行带 loop 循环
    标记（videoLoops 槽位口径）。"""
    app = _FakeWebApp()
    vroot = tmp_path / "videos"
    vroot.mkdir()
    (vroot / "1 开场钢琴.mp4").write_bytes(b"x")
    app.ctl = obs_ctrl.ObsController(
        {"videoRoot": str(vroot), "videoLoops": {"1": True},
         "videoDefault": "2"})
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:
        d = _get(port, "/vjmap")
        assert d["videoRoot"] == str(vroot) and d["files"] == 1
        assert len(d["rows"]) == 31
        r72 = next(r for r in d["rows"] if r["note"] == 72)
        assert r72["name"] == "C4" and r72["file"] == "1 开场钢琴.mp4"
        assert r72["hit"] and r72["blackout"] is False
        assert r72["loop"] is True                    # 槽位1 已标循环
        assert r72["default"] is False
        r2 = next(r for r in d["rows"] if r["note"] == 73)
        assert r2["name"] == "C#4" and r2["file"] == "2.mp4"
        assert r2["hit"] is None and r2["loop"] is False   # 库里没有
        assert r2["default"] is True                   # 槽位2 = 默认回落
        assert r2["preloaded"] is False
        app.ctl.cfg["videoDefault"] = ""               # 清默认便于下方断言
        app.ctl._hidden_file = "3.mp4"                 # 模拟已预载槽位3
        d = _get(port, "/vjmap")
        r74 = next(r for r in d["rows"] if r["note"] == 74)
        assert r74["preloaded"] is True
        assert r74["ready"] is False                   # 未连接：装载中子态
        r72b = next(r for r in d["rows"] if r["note"] == 72)
        assert r72b["preloaded"] is False and r72b["ready"] is False
        app.ctl.preload_ready = lambda: True           # 模拟首帧已预取
        d = _get(port, "/vjmap")
        r74r = next(r for r in d["rows"] if r["note"] == 74)
        assert r74r["preloaded"] is True and r74r["ready"] is True
        r72r = next(r for r in d["rows"] if r["note"] == 72)
        assert r72r["ready"] is False                  # 就绪只归预载目标
        app.ctl.cfg["videoLoops"] = {"2": True}        # 手改出并存（槽2 双标）
        d = _get(port, "/vjmap")
        r2x = next(r for r in d["rows"] if r["note"] == 73)
        assert r2x["loop"] is True \
            and r2x["default"] is False                # 徽标按真实语义归一
        r102 = next(r for r in d["rows"] if r["note"] == 102)
        assert r102["name"] == "F#6" and r102["blackout"] is True
        assert r102["file"] == "熄屏"
        assert r102["loop"] is False                  # 熄屏无循环语义
        assert r102["default"] is False               # 也无默认回落语义
    finally:
        srv.shutdown()


def test_vjloop_endpoint():
    """/vjloop：格子点击三态——合法载荷经 calls 投递到 App 方法；熄屏
    音符/非法 mode/旧 on 载荷 400。"""
    app = _FakeWebApp()
    got = []
    app._set_video_mode = lambda note, mode: got.append(
        (note, mode)) or None
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/vjloop",
                     {"note": 74, "mode": "loop"})["ok"] is True
        assert got == [(74, "loop")]
        assert _post(port, "/vjloop",
                     {"note": 101, "mode": "default"})["ok"] is True
        assert got == [(74, "loop"), (101, "default")]
        assert _post(port, "/vjloop",
                     {"note": 101, "mode": "off"})["ok"] is True
        assert got[-1] == (101, "off")
        code, _b = _req("POST", port, "/vjloop",
                        {"note": 102, "mode": "loop"})
        assert code == 400                            # 熄屏无循环语义
        code, _b = _req("POST", port, "/vjloop", {"note": 74, "mode": "on"})
        assert code == 400                            # 旧 on 载荷已废
        code, _b = _req("POST", port, "/vjloop", {"note": 71, "mode": "off"})
        assert code == 400                            # 音域外
    finally:
        srv.shutdown()


def test_vjshow_endpoint():
    """/vjshow：VJ 格强显——合法 note 经 calls 投递到 App._vj_force_show；
    熄屏 102/音域外/旧 C2 键/非整数 400；App 拒绝文案透传 400。"""
    app = _FakeWebApp()
    got = []
    app._vj_force_show = lambda note: got.append(note) or None
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/vjshow", {"note": 74})["ok"] is True
        assert got == [74]
        assert _post(port, "/vjshow", {"note": 101})["ok"] is True
        assert got[-1] == 101
        for bad in (102, 71, 48, "74", None, True):
            code, _b = _req("POST", port, "/vjshow", {"note": bad})
            assert code == 400, (bad, code)
        app._vj_force_show = lambda note: "OBS 未连接"
        code, body = _req("POST", port, "/vjshow", {"note": 74})
        assert code == 400 and "OBS 未连接" in body["error"]
    finally:
        srv.shutdown()


def test_vj_force_show_method():
    """App._vj_force_show：校验 note/连接/处理器，受理即投 force_show；
    常驻 _vj_note 优先，旧夹具 port._on_note 兜底。"""
    class _H:
        def __init__(self):
            self.notes = []
        def force_show(self, n):
            self.notes.append(n)
            return True

    class _C:
        def __init__(self, conn=True):
            self.conn = conn
        def is_connected(self):
            return self.conn

    h = _H()
    app = types.SimpleNamespace(ctl=_C(), sync=object(), _vj_note=h)
    assert sg.App._vj_force_show(app, 74) is None
    assert h.notes == [74]
    assert "72..101" in sg.App._vj_force_show(app, 102)
    assert "72..101" in sg.App._vj_force_show(app, 71)
    app.ctl = _C(False)
    assert "OBS 未连接" in sg.App._vj_force_show(app, 74)
    app2 = types.SimpleNamespace(ctl=None, sync=None)
    assert "未就绪" in sg.App._vj_force_show(app2, 74)
    app3 = types.SimpleNamespace(ctl=_C(), sync=object(), port=None)
    assert "未就绪" in sg.App._vj_force_show(app3, 74)
    class _NoForce:
        pass
    app4 = types.SimpleNamespace(
        ctl=_C(), sync=object(),
        port=types.SimpleNamespace(_on_note=_NoForce()))
    assert "未就绪" in sg.App._vj_force_show(app4, 74)
    class _Reject:
        def force_show(self, n):
            return False
    app5 = types.SimpleNamespace(
        ctl=_C(), sync=object(),
        port=types.SimpleNamespace(_on_note=_Reject()))
    assert "未受理" in sg.App._vj_force_show(app5, 74)


def test_transport_thread_keeps_forced_on_play_resume():
    """play/resume/回零的 mark_manual 不提前清强显保持（命令发出到首帧
    时码的断流窗里 poll 不得暂停强显视频）；pause/stop 立即清。"""
    class _S:
        def __init__(self, end=False):
            self.end = end
            self.calls = []
        def entry_end_pending(self):
            return self.end
        def mark_manual(self, clear_forced=True):
            self.calls.append(("manual", clear_forced))
        def clear_forced(self):
            self.calls.append(("clear_forced",))
        def mark_entry_end(self):
            self.calls.append(("entry_end",))
    class _C:
        def transport(self, a):
            return True
    class _W:
        def reset(self):
            pass
    for action, want in (("play", False), ("resume", False),
                         ("rewind", False), ("pause", True), ("stop", True)):
        sync = _S()
        app = types.SimpleNamespace(
            sync=sync, ctrl=_C(), watch=_W(), q=_Q(),
            _point_play=lambda: False, _point_rewind=lambda: False,
            _vj_cancel_transaction=lambda *a: None,
            _vj_reset_stage=lambda: None)
        sg.App._transport_thread(app, action)
        assert ("manual", want) in sync.calls, (action, sync.calls)

    # 曲终窗口内按停止：保留曲终标记不动，但清掉强显保持
    sync = _S(end=True)
    app = types.SimpleNamespace(
        sync=sync, ctrl=_C(), watch=_W(), q=_Q(),
        _point_play=lambda: False, _point_rewind=lambda: False,
        _vj_cancel_transaction=lambda *a: None,
        _vj_reset_stage=lambda: None)
    sg.App._transport_thread(app, "stop")
    assert ("clear_forced",) in sync.calls
    assert not any(c[0] == "manual" for c in sync.calls)


def test_vj_leave_entry_keeps_forced_hold():
    """强显保持跨默认让位继承：停走带时强显一遍停经换条目/切定位点让位
    默认后，新默认不得被下一次 poll 暂停/冻首帧（R2/R7）。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    sync = mb.TransportSync(ctl)
    sync.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.03)
    sync.note_playing("2.mp4", forced=True)
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(
        app, t, **kw)
    sg.App._vj_leave_entry(app)
    assert _wait(lambda: ctl.sets == [("3.mp4", True)])
    assert sync.current_video == "3.mp4" and sync._fallback_active is True
    assert sync._forced is True
    sync.poll()
    assert ctl.pauses == 0 and sync.video_state == "playing"


def test_apply_default_change_keeps_forced_hold():
    """在播默认热切到新默认槽位：强显保持同样继承（停走带时不冻新默认）。"""
    ctl = _ResetCtl({"videoDefault": "5"})
    sync = mb.TransportSync(ctl)
    sync.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.03)
    sync.fallback_start("3.mp4", forced=True)
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(
        app, t, **kw)
    sg.App._apply_default_change(app, "3.mp4")
    assert _wait(lambda: ctl.sets == [("5.mp4", True)])
    assert sync.current_video == "5.mp4" and sync._fallback_active is True
    assert sync._forced is True
    sync.poll()
    assert ctl.pauses == 0 and sync.video_state == "playing"


def test_vj_cancel_transaction_uses_resident_handler():
    """常驻 _vj_note 在 port=None（VJ 口未配/重开失败）时也承接取消：
    停/回零/全停/强显在飞取消不因无口漏取消。"""
    import midi_bridge as _mb

    class _C:
        def __init__(self):
            self.cfg = {}
            self.bump = 0
            self.clear = 0
            self.last_error = ""
        def bump_media_gen(self):
            self.bump += 1
        def clear_pending_preload(self):
            self.clear += 1

    ctl = _C()
    on = _mb.note_handler(ctl, types.SimpleNamespace(),
                          report=lambda *a: None)
    app = types.SimpleNamespace(port=None, _vj_note=on, q=_Q())
    assert sg.App._vj_cancel_transaction(app, "取消") is None
    assert ctl.bump >= 1 and ctl.clear >= 1


def test_show_default_play_forced_flag():
    """_show_default_play(forced=True)：成功落 TransportSync._forced
    （停走带也保持播）；失败还原 prev 状态面（含 _forced）不撒谎。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync)
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(
        app, t, **kw)
    assert sg.App._show_default_play(app, "3.mp4", forced=True) is True
    assert sync._fallback_active is True and sync._forced is True

    ctl2 = _ResetCtl({"videoDefault": "9"}, ok=False)
    sync2 = mb.TransportSync(ctl2)
    sync2.note_playing("2.mp4", forced=True)
    app2 = types.SimpleNamespace(ctl=ctl2, sync=sync2)
    app2._show_default_play = lambda t, **kw: sg.App._show_default_play(
        app2, t, **kw)
    assert sg.App._show_default_play(app2, "9.mp4", forced=True) is False
    assert sync2.video_state == "playing" \
        and sync2.current_video == "2.mp4" \
        and sync2._fallback_active is False and sync2._forced is True


def test_set_video_mode_method(monkeypatch):
    """App._set_video_mode：改运行时 cfg（琴键热路径即时读）+ obs 段单键
    合并落盘（不洗 host 等既有键）；default 全局单值顶掉旧默认、与同槽
    loop 互斥（不变量在写入点强制）；sync 缺席=无热应用分支。"""
    import obs_ctrl as _oc
    store = {"obs": {"host": "127.0.0.1", "port": 4455,
                     "videoLoops": {"2": True}}}
    monkeypatch.setattr(sg, "_load_config",
                        lambda: json.loads(json.dumps(store)))
    saved = []
    monkeypatch.setattr(sg, "_save_config", lambda cfg: saved.append(cfg))
    app = types.SimpleNamespace(
        ctl=_oc.ObsController({"videoLoops": {"2": True}}),
        q=_Q(), sync=None)
    app._apply_default_change = lambda cur, mark=None: \
        sg.App._apply_default_change(app, cur)
    assert sg.App._set_video_mode(app, 76, "loop") is None   # 槽位5 开循环
    assert app.ctl.cfg["videoLoops"] == {"2": True, "5": True}
    assert saved[-1]["obs"]["host"] == "127.0.0.1"          # 单键合并不洗段
    assert saved[-1]["obs"]["videoLoops"] == {"2": True, "5": True}
    assert sg.App._set_video_mode(app, 73, "off") is None   # 槽位2 关循环
    assert app.ctl.cfg["videoLoops"] == {"5": True}         # 关=删键
    assert saved[-1]["obs"]["videoLoops"] == {"5": True}
    assert sg.App._set_video_mode(app, 76, "default") is None  # 槽位5=默认
    assert app.ctl.cfg["videoLoops"] == {}                  # 互斥：清同槽 loop
    assert app.ctl.cfg["videoDefault"] == "5"
    assert saved[-1]["obs"]["videoDefault"] == "5"
    assert sg.App._set_video_mode(app, 78, "default") is None  # 换默认槽位
    assert app.ctl.cfg["videoDefault"] == "7"               # 单值：顶掉旧默认
    assert sg.App._set_video_mode(app, 78, "loop") is None  # 槽位7=循环
    assert app.ctl.cfg["videoDefault"] == ""                # 互斥：清同槽默认
    assert app.ctl.cfg["videoLoops"] == {"7": True}
    assert isinstance(sg.App._set_video_mode(app, 74, "bad"), str)  # 坏 mode
    app2 = types.SimpleNamespace(ctl=None, q=_Q(), sync=None)
    app2._apply_default_change = lambda cur, mark=None: \
        sg.App._apply_default_change(app2, cur)
    assert isinstance(sg.App._set_video_mode(app2, 74, "loop"), str)


def test_set_video_mode_terminates_fallback(monkeypatch):
    """改档终结回落态：回落中（旗标 True）把在播默认槽位切 off/loop →
    fallback_end 只清旗标（否则悬置旗标拦死新默认的 ENDED 看守+poll 误
    豁免走带暂停，审计 A-P1-1）；三态与 current_video 不动——paused 槽位
    被覆写成 playing 会冻死热开循环的复活路径（复审 R1）；切 default 不
    动回落态。"""
    import obs_ctrl as _oc
    monkeypatch.setattr(sg, "_load_config", lambda: {"obs": {}})
    monkeypatch.setattr(sg, "_save_config", lambda cfg: None)
    ctl = _oc.ObsController({})
    ctl.set_looping = lambda on, guard=None, expect_active=None: True    # 打桩
    sync = mb.TransportSync(ctl)
    sync.fallback_start("3.mp4")                    # 槽位3 回落中
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    app._apply_default_change = lambda cur, mark=None: \
        sg.App._apply_default_change(app, cur)
    assert sg.App._set_video_mode(app, 74, "off") is None   # 74=槽位3
    assert sync._fallback_active is False \
        and sync.video_state == "playing" \
        and sync.current_video == "3.mp4"
    sync.fallback_start("3.mp4")
    assert sg.App._set_video_mode(app, 74, "loop") is None
    assert sync._fallback_active is False
    sync.fallback_start("3.mp4")
    assert sg.App._set_video_mode(app, 74, "default") is None
    assert sync._fallback_active is True            # default 档回落态保持
    # paused 槽位改档：三态保持 paused（不被覆写成 playing）
    sync2 = mb.TransportSync(ctl)
    sync2.set_state("paused")
    sync2.current_video = "3.mp4"
    sync2._fallback_active = True
    app2 = types.SimpleNamespace(ctl=ctl, sync=sync2, q=_Q())
    app2._apply_default_change = lambda cur, mark=None: \
        sg.App._apply_default_change(app2, cur)
    assert sg.App._set_video_mode(app2, 74, "loop") is None
    assert sync2.video_state == "paused" \
        and sync2.current_video == "3.mp4" \
        and sync2._fallback_active is False


def test_set_video_mode_hot_swaps_default(monkeypatch):
    """在播旧默认被改默认到别的槽位：立即换新默认（老默认 looping 永不
    ENDED，不主动换就一直占屏）；同槽重设默认不重复起播。"""
    monkeypatch.setattr(sg, "_load_config", lambda: {"obs": {}})
    monkeypatch.setattr(sg, "_save_config", lambda cfg: None)

    class _C:
        def __init__(self):
            self.cfg = {"videoDefault": "3", "videoLoops": {}}
            self.sets = []
            self.last_error = ""
        def loop_for(self, f):
            return obs_ctrl.ObsController.loop_for(self, f)
        def default_for(self, f):
            return obs_ctrl.ObsController.default_for(self, f)
        def set_media(self, f, loop):
            self.sets.append((f, loop))
            return True
        def show_default(self, guard_gen=None, pause=False, busy=None):
            self.sets.append((mb.default_target(self.cfg), True))
            return True

    ctl = _C()
    sync = mb.TransportSync(ctl)
    sync.fallback_start("3.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    app._apply_default_change = lambda cur, mark=None: \
        sg.App._apply_default_change(app, cur)
    assert sg.App._set_video_mode(app, 78, "default") is None   # 槽位7=默认
    for _ in range(100):
        if ctl.sets:
            break
        time.sleep(0.01)
    assert ctl.sets == [("7.mp4", True)]
    assert sync.current_video == "7.mp4" and sync._fallback_active is True
    ctl.sets.clear()
    assert sg.App._set_video_mode(app, 78, "default") is None   # 同槽重设
    time.sleep(0.05)
    assert ctl.sets == []


def test_daw_rewind_detection():
    """DAW 侧手动回零（全帧位置从 >1s 跳到 ~0）→ 默认 VJ（规则6）；
    本软件走带/GOTO 动作的守卫窗内不误触发。"""
    class _W:
        def __init__(self):
            self.pos = 42.0
            self.set = []
        def position(self):
            return self.pos
        def on_full_position(self, p):
            self.set.append(p)
            self.pos = p
        def reset(self):
            pass

    calls = []
    app = types.SimpleNamespace(
        watch=_W(), q=_Q(), _vj_op_at=0.0,
        sync=types.SimpleNamespace(mark_entry_end=lambda: None),
        _vj_cancel_transaction=lambda *a: None,
        _vj_reset_stage=lambda: calls.append(1))
    sg.App._on_full_position(app, 0.0)       # 42→0：DAW 回零
    assert calls == [1] and app.watch.set == [0.0, 0.0]  # 转发+reset 后回灌
    calls.clear()
    app._vj_op_at = time.time()              # 本软件动作守卫窗内
    app.watch.pos = 42.0
    sg.App._on_full_position(app, 0.0)
    assert calls == []


def test_vj_leave_entry_swaps_one_shot_to_default():
    """换条目（歌/定位点/工程）时一遍停视频让位默认 VJ：默认背景跨条目
    保持，旧视频尾巴不跟到新条目；回落态/循环槽位不打断（幕间循环本就
    跨段保持）。"""
    class _C:
        def __init__(self):
            self.cfg = {"videoDefault": "3"}
            self.sets = []
            self.last_error = ""
        def loop_for(self, f):
            return obs_ctrl.ObsController.loop_for(self, f)
        def set_media(self, f, loop):
            self.sets.append((f, loop))
            return True
        def show_default(self, guard_gen=None, pause=False, busy=None):
            self.sets.append((mb.default_target(self.cfg), True))
            return True

    ctl = _C()
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_leave_entry(app)
    for _ in range(100):
        if ctl.sets:
            break
        time.sleep(0.01)
    assert ctl.sets == [("3.mp4", True)]
    assert sync._fallback_active is True and sync.current_video == "3.mp4"
    ctl.sets.clear()
    sg.App._vj_leave_entry(app)                     # 回落态：不重复起播
    time.sleep(0.05)
    assert ctl.sets == []

    ctl2 = _C()
    ctl2.cfg["videoLoops"] = {"2": True}
    sync2 = mb.TransportSync(ctl2)
    sync2.note_playing("2.mp4")
    app2 = types.SimpleNamespace(ctl=ctl2, sync=sync2, q=_Q())
    app2._show_default_play = lambda t, **kw: sg.App._show_default_play(app2, t, **kw)
    sg.App._vj_leave_entry(app2)                    # 循环槽位：跨段保持
    time.sleep(0.05)
    assert ctl2.sets == []


def test_vj_leave_entry_auto_end_pause_swaps_default():
    """自动曲终把一遍停视频记成 paused（manual_paused=False）时仍须让位
    默认（R2/R3）；只有用户手动暂停才保持画面不动（R5）。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    sync.set_state("paused")            # 曲终自动停后的 paused 记账
    assert sync.manual_paused() is False
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_leave_entry(app)
    assert _wait(lambda: ctl.sets == [("3.mp4", True)])
    assert sync._fallback_active is True

    ctl2 = _ResetCtl({"videoDefault": "3"})
    sync2 = mb.TransportSync(ctl2)
    sync2.note_playing("2.mp4")
    sync2.set_state("paused")
    sync2._manual_paused = True         # 用户手动暂停：保持暂停但换内容（R2）
    app2 = types.SimpleNamespace(ctl=ctl2, sync=sync2, q=_Q())
    app2._show_default_play = lambda t, **kw: sg.App._show_default_play(app2, t, **kw)
    sg.App._vj_leave_entry(app2)
    assert _wait(lambda: ctl2.sets == [("3.mp4", True)])
    assert _wait(lambda: sync2.video_state == "paused"
                 and sync2.current_video == "3.mp4"
                 and sync2.manual_paused() is True)
    assert ctl2.pauses == 1            # 上屏后立即暂停，停在首帧


def test_paused_slot_loop_revive():
    """paused 槽位热开循环 → poll 立即复活续循环（f6b035d 行为回归锚：
    改档收敛不得把它冻死，复审 R1）。"""

    class _C(_ResetCtl):
        def __init__(self):
            super().__init__({"videoLoops": {"3": True}})
            self.resumes = 0
        def loop_for(self, f):                      # 借真实现（只摸 self.cfg）
            return obs_ctrl.ObsController.loop_for(self, f)
        def resume_media(self):
            self.resumes += 1
            return True
        def media_state(self):
            return "OBS_MEDIA_STATE_PAUSED"

    ctl = _C()
    sync = mb.TransportSync(ctl)
    sync.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)             # 走带断流
    sync.set_state("paused")
    sync.current_video = "3.mp4"
    sync.poll()                                     # 循环槽位脱离走带：复活
    assert ctl.resumes == 1 and sync.video_state == "playing"


def test_set_video_mode_rollback_on_save_failure(monkeypatch):
    """落盘失败回滚运行时 cfg（不回滚则热路径已生效而 400 让前端回滚=
    三方分叉，审计 A-P2-1）。"""
    import obs_ctrl as _oc
    monkeypatch.setattr(sg, "_load_config", lambda: {"obs": {}})

    def boom(cfg):
        raise OSError("disk full")
    monkeypatch.setattr(sg, "_save_config", boom)
    ctl = _oc.ObsController({"videoLoops": {"2": True}})
    app = types.SimpleNamespace(ctl=ctl, sync=None, q=_Q())
    r = sg.App._set_video_mode(app, 76, "loop")     # 槽位5 开循环
    assert isinstance(r, str)
    assert ctl.cfg["videoLoops"] == {"2": True}     # 回滚（5 未留）
    assert ctl.cfg.get("videoDefault", "") == ""


class _ResetCtl:
    """回零清台用假 ctl：set/stop/pause 记账，成败可配。"""
    def __init__(self, cfg=None, ok=True, stop_ok=True):
        self.cfg = cfg or {}
        self.sets = []
        self.stops = 0
        self.pauses = 0
        self.ok = ok
        self.stop_ok = stop_ok
        self.last_error = ""
    def set_media(self, f, loop):
        self.sets.append((f, loop))
        if not self.ok:
            self.last_error = "视频文件不存在：9.mp4"
        return self.ok
    def show_default(self, guard_gen=None, pause=False, busy=None):
        self.sets.append((mb.default_target(self.cfg), True))
        if not self.ok:
            self.last_error = "视频文件不存在：%s" % mb.default_target(self.cfg)
            return False
        if pause:
            self.pauses += 1        # show 的同锁内暂停（keep_paused）
        return True
    def media_state(self):
        return "OBS_MEDIA_STATE_PLAYING"
    def stop_media(self):
        self.stops += 1
        if not self.stop_ok:
            self.last_error = "OBS 未连接"
        return self.stop_ok
    def pause_media(self):
        self.pauses += 1
        return True
    def loop_for(self, f):                          # 借真实现（只摸 self.cfg）
        return obs_ctrl.ObsController.loop_for(self, f)
    def default_for(self, f):
        return obs_ctrl.ObsController.default_for(self, f)


def _wait(cond, sec=3.0):
    deadline = time.time() + sec
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_rewind_keeps_background():
    """播放中直接按回零：随后的断流不得把默认/循环背景暂停（回零是操作
    停走带不是暂停）；先暂停再回零：保持暂停态、不动内容。"""
    ctl = _ResetCtl({"videoDefault": "5"})
    sync = mb.TransportSync(ctl)
    sync.fallback_start("5.mp4")
    sync.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    sync.mark_manual()          # _transport_thread：手动动作先解除曲终窗
    sync.mark_entry_end()       # 回零=操作停走带，重新标记保持背景
    sync.poll()
    assert ctl.pauses == 0 and sync.video_state == "playing"

    ctl2 = _ResetCtl({"videoDefault": "5"})
    sync2 = mb.TransportSync(ctl2)
    sync2.set_state("paused")
    sync2.current_video = "5.mp4"
    sync2._fallback_active = True
    sync2._manual_paused = True       # 用户先按暂停：回零保持暂停
    app = types.SimpleNamespace(ctl=ctl2, sync=sync2, q=_Q())
    sg.App._vj_reset_stage(app)
    time.sleep(0.1)
    assert ctl2.sets == [] and ctl2.stops == 0
    assert sync2.video_state == "paused"


def test_vj_default_pending_retries_after_commit():
    """提交让路时的默认上屏意图在提交收尾后补做（旧一遍停不得跨条目/回零
    续播）；让路期间不动作。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    ctl._media_gen, ctl._commit_gen = 0, 0
    ctl._committing = True
    ctl.commit_live = lambda: bool(ctl._committing
                                   and ctl._commit_gen == ctl._media_gen)
    sync = mb.TransportSync(ctl)
    sync.set_state("playing")               # 待重试场景=在播的旧一遍停
    calls = []
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._vj_default_pending = ("3.mp4", False, 0.0, 0, 0, 0)
    app._show_default_play = lambda t, **kw: calls.append(t)
    sg.App._vj_retry_pending(app)
    assert calls == []                      # 有效提交在途：继续让路
    ctl._media_gen += 1                     # 提交被取消/收尾失败
    app._vj_pending_settle = time.time() - 1.0   # 已过成功落账窗
    sg.App._vj_retry_pending(app)
    time.sleep(0.05)
    assert calls == ["3.mp4"]               # 收尾后补上默认


def test_vj_reset_stage_auto_end_pause_resets():
    """自动曲终的 paused（manual_paused=False）不是用户暂停：回零仍须清掉
    一遍停定格、让默认上屏（R6/R2）；只有手动暂停才整段保持。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    sync.set_state("paused")            # 曲终自动停后的 paused 记账
    assert sync.manual_paused() is False
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(
        app, t, **kw)
    sg.App._vj_reset_stage(app)
    assert _wait(lambda: ctl.sets == [("3.mp4", True)])
    assert _wait(lambda: sync.video_state == "playing"
                 and sync._fallback_active is True)


def test_vj_reset_stage_keeps_loop():
    """回零清台不得打断循环背景：循环槽位在播时回零不清台、不换默认
    （循环要保持到新的 VJ 信号；最后一首曲终后的回零同样）。"""
    ctl = _ResetCtl({"videoLoops": {"3": True}, "videoDefault": "5"})
    sync = mb.TransportSync(ctl)
    sync.note_playing("3.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    time.sleep(0.1)
    assert ctl.sets == [] and ctl.stops == 0
    assert sync.video_state == "playing" and sync.current_video == "3.mp4"


def test_vj_reset_stage_keeps_default():
    """回落中的默认背景回零不动（已经是应保持的背景，不重复起播）。"""
    ctl = _ResetCtl({"videoDefault": "5"})
    sync = mb.TransportSync(ctl)
    sync.fallback_start("5.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    time.sleep(0.1)
    assert ctl.sets == [] and ctl.stops == 0
    assert sync._fallback_active is True and sync.current_video == "5.mp4"


def test_vj_reset_stage_default():
    """回零清台：有默认 VJ → 回落循环它（playing+回落旗标，走带停了也
    不被 poll 暂停）；不熄屏。"""
    ctl = _ResetCtl({"videoDefault": "3"})
    sync = mb.TransportSync(ctl)
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    assert _wait(lambda: ctl.sets == [("3.mp4", True)])
    assert _wait(lambda: sync.video_state == "playing"
                 and sync._fallback_active is True
                 and sync.current_video == "3.mp4")
    assert ctl.stops == 0
    sync.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    sync.mark_entry_end()                           # 曲终自动停（规则3）
    sync.poll()                                     # 走带断流：回落豁免
    assert ctl.pauses == 0


def test_vj_reset_stage_black():
    """回零清台：无默认 VJ → 熄屏归黑（stopped+旗标清）。"""
    ctl = _ResetCtl({})
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    assert _wait(lambda: ctl.stops == 1 and ctl.sets == [])
    assert _wait(lambda: sync.video_state == "stopped"
                 and sync._fallback_active is False)


def test_vj_reset_stage_superseded_no_blackout():
    """默认上屏被更新意图（显式触发/熄屏递增代际）作废时不兜底熄屏：
    否则回零排队期间刚到的新视频会被 stop_media 黑掉；状态面还原为在播
    的旧视频（新触发的 note_playing 随其后落账）。"""
    class _C(_ResetCtl):
        def show_default(self, guard_gen=None, pause=False, busy=None):
            self.sets.append((mb.default_target(self.cfg), True))
            self._media_gen += 1            # 更晚的触发/熄屏
            return False                    # 守卫作废，不是业务失败

    ctl = _C({"videoDefault": "3"})
    ctl._media_gen = 0
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    assert sg.App._show_default_play(types.SimpleNamespace(
        ctl=ctl, sync=sync, q=_Q()), "3.mp4") is None
    assert ctl.stops == 0
    assert sync.video_state == "playing" and sync.current_video == "2.mp4"


def test_vj_reset_stage_default_missing_file():
    """回零清台：默认文件缺失 → 退熄屏归黑（不卡在失败重试）。"""
    ctl = _ResetCtl({"videoDefault": "9"}, ok=False)
    sync = mb.TransportSync(ctl)
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    assert _wait(lambda: ctl.sets == [("9.mp4", True)] and ctl.stops == 1)
    assert _wait(lambda: sync.video_state == "stopped")
    assert _wait(lambda: any("已熄屏" in m for m in app.q._l))


def test_vj_reset_stage_obs_down_no_early_blackout_claim():
    """回零清台：默认缺失且 OBS 断开（stop 也失败）→ 日志不得提前宣称
    「已熄屏」，须报熄屏未生效；state 不收敛（画面未动，不撒谎）。"""
    ctl = _ResetCtl({"videoDefault": "9"}, ok=False, stop_ok=False)
    sync = mb.TransportSync(ctl)
    sync.note_playing("2.mp4")
    app = types.SimpleNamespace(ctl=ctl, sync=sync, q=_Q())
    app._show_default_play = lambda t, **kw: sg.App._show_default_play(app, t, **kw)
    sg.App._vj_reset_stage(app)
    assert _wait(lambda: ctl.stops == 1)
    assert _wait(lambda: any("熄屏未生效" in m for m in app.q._l))
    assert not any("已熄屏" in m for m in app.q._l)
    assert sync.video_state == "playing"            # 未确认不动 state


def test_daw_proj_here(monkeypatch):
    """同工程免重开分支的活体门：DAW 不在=过不了门（走完整切换含冷启动
    拉起，11-22 修「DAW 关闭后同工程切点永不拉起」）；窗口在且标题对名
    =过门；手开了别的工程=拦截（GOTO 不挪错工程光标）。"""
    monkeypatch.setattr(sg.daw_ctrl, "project_name_from_title",
                        lambda t: t.split(".cpr")[0] if ".cpr" in t else None)
    app = types.SimpleNamespace()
    monkeypatch.setattr(sg.daw_ctrl, "current_project", lambda: None)
    assert sg.App._daw_proj_here(app, "歌一") is False    # DAW 已关/崩
    monkeypatch.setattr(sg.daw_ctrl, "current_project",
                        lambda: (1, "歌一.cpr*"))
    assert sg.App._daw_proj_here(app, "歌一") is True     # 在场且对名
    monkeypatch.setattr(sg.daw_ctrl, "current_project",
                        lambda: (1, "歌二.cpr"))
    assert sg.App._daw_proj_here(app, "歌一") is False    # 手开了他工程
def test_vj_cancel_transaction_wiring():
    """停止/回零/全停/换歌都要取消 C2 预载事务（§5.2）：
    入口经 MidiIn._on_note.cancel_transaction 到达处理器；取消必须真的
    落到收发器（代际递增 + 清待提交目标），不能只验证「没抛异常」——
    桩缺方法时异常被内部 catch 吞掉，旧断言永远为真。"""
    import midi_bridge as _mb

    class _Ctl:
        def __init__(self):
            self.cfg = {}
            self.last_error = ""
            self.gen_bumps = 0
            self.cleared = 0
            self.hidden = None
            self.sets, self.pre = [], []

        def bump_media_gen(self):
            self.gen_bumps += 1

        def clear_pending_preload(self):
            self.cleared += 1
            self.hidden = None

        def hidden_file(self):
            return self.hidden

        def preload(self, f, loop=False):
            self.pre.append(f)
            self.hidden = f
            return True

        def loop_for(self, f):
            return False

    class _Sync:
        def note_seen(self): pass
        def note_playing(self, t): pass
        def on_event(self, m): pass

    ctl = _Ctl()
    lines = []
    on = _mb.note_handler(ctl, _Sync(), report=lines.append)

    class _Port:
        _on_note = on

    app = types.SimpleNamespace(port=_Port(), q=_Q())
    # 开事务并选目标（按住 C2 + 槽位）
    on(48, 100)
    on(74, 100)
    deadline = time.monotonic() + 2.0
    while ctl.hidden is None and time.monotonic() < deadline:
        time.sleep(0.01)
    assert ctl.hidden == "3.mp4"            # 预载已落账
    assert sg.App._vj_cancel_transaction(app, "取消") is None
    assert ctl.gen_bumps >= 1               # 代际递增（作废在途提交）
    assert ctl.cleared >= 1 and ctl.hidden is None   # 待提交目标真清了
    assert not any(m.startswith("C2 事务取消异常") for m in app.q._l), app.q._l

    # 无 port（VJ 未启用）与口上无取消属性：都不得抛
    app2 = types.SimpleNamespace(port=None, q=_Q())
    assert sg.App._vj_cancel_transaction(app2, "取消") is None
    class _OldPort:
        _on_note = lambda n, v: None
    app3 = types.SimpleNamespace(port=_OldPort(), q=_Q())
    assert sg.App._vj_cancel_transaction(app3, "取消") is None


def test_checkpath_endpoint(tmp_path):
    """/checkpath：路径存在性探测（设置页即时校验）；仅 loopback、
    缺 path 400。"""
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:
        d = _post(port, "/checkpath", {"path": str(tmp_path)})
        assert d == {"ok": True, "exists": True, "isdir": True}
        d = _post(port, "/checkpath",
                  {"path": str(tmp_path / "nope.cpr")})
        assert d["exists"] is False and d["isdir"] is False
        code, _b = _req("POST", port, "/checkpath", {})
        assert code == 400
    finally:
        srv.shutdown()


def test_app_asset_whitelist():
    app = _FakeWebApp()
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    try:
        code, body = _req("GET", port, "/app")
        assert code == 200 and b"app.js" in body["raw"].encode()
        code, _b = _req("GET", port, "/app/%2e%2e/secret")
        assert code == 404, "穿越路径必须 404"
    finally:
        srv.shutdown()


def _pl_app():
    app = types.SimpleNamespace(
        pl_keys=["B/歌二"], end_beh=[""], cur=0,
        by_key={"A/歌一": {"key": "A/歌一", "team": "A", "name": "歌一",
                           "path": "/p1"},
                "B/歌二": {"key": "B/歌二", "team": "B", "name": "歌二",
                           "path": "/p2"}},
        points={"A/歌一": {"enabled": True, "counter": 1, "points": [
            {"id": 1, "name": "定位点1", "start": 0.0, "end": 60.0}]}},
        durations={}, dur_src={}, watch=None, q=_Q(),
        _persist=lambda: None, _refresh=lambda: None)
    app._resolve_entry = lambda k: sg.App._resolve_entry(app, k)
    return app


def test_plcmd_add_pt_key():
    """A6：素材库点条目（pt: 键）可加入；点已删/未启用/库缺则拒绝。"""
    app = _pl_app()
    assert sg.App._pl_cmd_web(app, "add", "pt:A/歌一#1") is None
    assert app.pl_keys == ["B/歌二", "pt:A/歌一#1"]
    app2 = _pl_app()
    app2.points["A/歌一"]["enabled"] = False
    assert sg.App._pl_cmd_web(app2, "add", "pt:A/歌一#1") \
        == "该定位点不存在或未启用"
    assert sg.App._pl_cmd_web(app2, "add", "X/不在库") == "素材库里没有该工程"


def test_plcmd_setdur_and_move():
    """B5/B6：setdur 手动时长、move 原子重排（cur 跟随）、redict 拒绝分支。"""
    app = _pl_app()
    app.pl_keys = ["B/歌二", "A/歌一", "pt:A/歌一#1"]
    app.cur = 2
    assert sg.App._pl_cmd_web(app, "setdur", "A/歌一",
                              {"dur": "1:30"}) is None
    assert app.durations["A/歌一"] == 90
    assert app.dur_src["A/歌一"] == "manual"
    assert sg.App._pl_cmd_web(app, "setdur", "pt:A/歌一#1",
                              {"dur": "10"}) is not None   # pt 条目拒手填
    assert sg.App._pl_cmd_web(app, "setdur", "A/歌一",
                              {"dur": "abc"}) is not None
    # 毒化输入一律拒绝（红队 P0：inf/nan/负数曾可打穿并炸 /playlist）
    for bad in ("inf", "nan", "-5", "0", "1e400", "0:00", "99999999999:0",
                "²:00"):
        assert sg.App._pl_cmd_web(app, "setdur", "A/歌一",
                                  {"dur": bad}) is not None, bad
    assert app.durations["A/歌一"] == 90     # 合法值不被毒化输入覆盖
    assert sg.App._pl_cmd_web(app, "move", "", {"from": 2, "to": 0}) is None
    assert app.pl_keys == ["pt:A/歌一#1", "B/歌二", "A/歌一"]
    assert app.cur == 0                     # 移动的就是当前曲：跟随到位
    assert sg.App._pl_cmd_web(app, "move", "", {"from": 0, "to": 2}) is None
    assert app.pl_keys == ["B/歌二", "A/歌一", "pt:A/歌一#1"]
    assert app.cur == 2
    app.pl_keys = ["a", "b", "c", "d"]      # 区间修正：d 移到首，b 顺移
    app.cur = 1
    assert sg.App._pl_cmd_web(app, "move", "", {"from": 3, "to": 0}) is None
    assert app.pl_keys == ["d", "a", "b", "c"] and app.cur == 2
    assert sg.App._pl_cmd_web(app, "move", "", {"from": 9,
                                                "to": 0}) == "列表刚变化，未能移动"
    assert sg.App._pl_cmd_web(app, "redict", "X/无", {}) is not None
    assert sg.App._pl_cmd_web(app, "redict", "pt:A/歌一#1", {}) is not None


class _PedalStub:
    def __init__(self):
        self.calls = []
        self.connected = False
        self.hid_active = False
        self.muted = False
        self.bridge = None

    def apply(self, *a):
        self.calls.append(("apply",) + a)

    def try_open(self):
        self.calls.append(("try_open",))
        return False

    def mute(self):
        self.calls.append(("mute",))

    def unmute(self):
        self.calls.append(("unmute",))

    def device_online(self):
        return False


class _SyncCalls:
    """calls 队列替身：立即执行（生产为主线程队列，逻辑同构）。"""

    def put(self, job):
        job()


class _PedalApp:
    """挂真方法的最小 app：mute→learn_cancel→apply 跨方法互调可解析。"""

    _pedal_apply_web = sg.App._pedal_apply_web
    _pedal_learn_cancel_web = sg.App._pedal_learn_cancel_web
    _pedal_mute_web = sg.App._pedal_mute_web
    _pedal_learn_start_web = sg.App._pedal_learn_start_web
    _pedal_learn_build_web = sg.App._pedal_learn_build_web
    _pedal_learn_arm_web = sg.App._pedal_learn_arm_web
    _pedal_learn_poll_web = sg.App._pedal_learn_poll_web

    def __init__(self):
        self.pedal = _PedalStub()
        self.pedal_hint = "h"
        self.pedal_binds = {"pause": 74}
        self.pedal_hid = {"next": 0xB0}
        self.pedal_device_hint = ""
        self.pedal_intercept = True
        self.pedal_gestures = {"pause": "double"}
        self.pedal_double = 0.35
        self.pedal_long = 0.45
        self.pedal_remote_enabled = False
        self._pedal_learner = None
        self._pedal_learn_gen = 0
        self._pedal_learn_starting = False
        self._pedal_learn_start_err = None
        self._pedal_learn_start_t = 0.0
        self.calls = _SyncCalls()
        self.insts = {r.id: r for r in (_rt(juno_p), _rt(ax_p))}
        self._persist_config = lambda **k: None
        self.q = _Q()


def test_pedal_web_validation_and_learn():
    """C3 载荷校验 / C1-C2 学习入口 / C5 静音（真方法 + pedal 替身）。"""
    fake = _PedalApp()
    # C3：非法手势（旧 P0：动作名当手势值写入→引擎全哑火）/越界绑定拒绝
    assert sg.App._pedal_apply_web(fake, {"gestures": {"play": "play"}})
    assert sg.App._pedal_apply_web(fake, {"gestures": {"xx": "single"}})
    assert sg.App._pedal_apply_web(fake, {"binds": {"pause": 999}})
    assert sg.App._pedal_apply_web(fake, {"binds": {"pause": True}})
    assert sg.App._pedal_apply_web(fake, {"hid": {"next": 0}})
    assert fake.pedal.calls == []          # 非法载荷不得触达应用链
    # 合法保存即应用（不再需重启）+ 落盘 schema 对齐启动加载器
    saved = {}
    fake._persist_config = lambda **k: saved.update(k)
    assert sg.App._pedal_apply_web(
        fake, {"hint": "h2", "gestures": {"pause": "single"},
               "binds": {"pause": 74}, "hid": {"next": 0xB0},
               "doubleWindow": 0.4}) is None
    assert fake.pedal_hint == "h2"
    assert [c[0] for c in fake.pedal.calls] == ["apply", "try_open"]
    ped = saved["pedal"]
    assert ped["deviceHint"] == "h2" and ped["bindings"] == {"pause": 74}
    assert ped["hidBindings"] == {"next": 0xB0}
    assert "hidDeviceHint" in ped and "hint" not in ped
    # 双踩窗运行期夹取（load_gestures 同区间 0.12-1.0）
    assert sg.App._pedal_apply_web(fake, {"doubleWindow": 5.0}) is None
    assert fake.pedal_double == 1.0
    # 长踩阈值运行期夹取（load_gestures 同区间 0.15-2.0）
    assert sg.App._pedal_apply_web(fake, {"longPress": 0.01}) is None
    assert fake.pedal_long == 0.15
    # 清空最后一个绑定能落下去（`or` 回退会让末位清除静默失败）；
    # 显式 JSON null 与缺席同义（不得把整表写成 None）
    assert sg.App._pedal_apply_web(
        fake, {"binds": {}, "hid": {}, "gestures": {}}) is None
    assert (fake.pedal_binds == {} and fake.pedal_hid == {}
            and fake.pedal_gestures == {})
    assert saved["pedal"]["bindings"] == {}
    assert sg.App._pedal_apply_web(
        fake, {"binds": {"pause": 74}, "gestures": {"pause": "double"}}) \
        is None
    assert sg.App._pedal_apply_web(fake, {"binds": None,
                                          "gestures": None}) is None
    assert fake.pedal_binds == {"pause": 74}
    assert fake.pedal_gestures == {"pause": "double"}
    # 学习：未知动作拒；无会话轮询 → inactive
    assert sg.App._pedal_learn_start_web(fake, "xx") == "未知动作"
    assert sg.App._pedal_learn_poll_web(fake) == {"active": False}
    # 静音开关（进页/离页）；off 先收学习会话（镜像旧窗 _close 顺序）
    class _LearnerStub:
        closed = False

        def close(self):
            _LearnerStub.closed = True

    fake._pedal_learner = ("play", _LearnerStub(), 0)
    assert sg.App._pedal_mute_web(fake, True) is None
    assert _LearnerStub.closed and fake._pedal_learner is None
    assert fake.pedal.calls[-1][0] == "mute"
    fake._pedal_learner = ("play", _LearnerStub(), 0)
    assert sg.App._pedal_mute_web(fake, False) is None
    # 尾序：apply（学习取消回灌）、unmute、try_open
    assert fake.pedal.calls[-2][0] == "unmute"
    assert fake.pedal.calls[-1][0] == "try_open"


def test_pedal_learn_async_start():
    """学习启动异步化：starting 态 → 武装挂载（deadline 从武装起算）→
    构造途中取消作废（迟到构造就地关闭）→ 构造失败经轮询一次性回传。"""
    fake = _PedalApp()
    assert sg.App._pedal_learn_start_web(fake, "xx") == "未知动作"
    real_learner = pedal.Learner
    made = []

    class _Stub:
        delay = 0.0
        boom = False

        def __init__(self, *a, **k):
            made.append(self)
            self.closed = False
            time.sleep(_Stub.delay)
            if _Stub.boom:
                raise OSError("口被占用")

        def close(self):
            self.closed = True

        def result(self):
            return None

    pedal.Learner = _Stub
    try:
        # 正常武装：轮询 starting → 武装后 active+remain
        assert sg.App._pedal_learn_start_web(fake, "pause") is None
        for _ in range(150):
            if fake._pedal_learner is not None:
                break
            time.sleep(0.02)
        assert fake._pedal_learner is not None
        assert fake._pedal_learner[0] == "pause"
        assert not fake._pedal_learn_starting
        d = sg.App._pedal_learn_poll_web(fake)
        assert d["active"] and not d.get("starting") \
            and 0 < d["remain"] <= pedal.LEARN_TIMEOUT
        sg.App._pedal_learn_cancel_web(fake)
        assert fake._pedal_learner is None and made[-1].closed
        # 构造途中取消：starting 态可见、迟到构造就地关闭不挂载
        _Stub.delay = 0.3
        assert sg.App._pedal_learn_start_web(fake, "next") is None
        assert sg.App._pedal_learn_poll_web(fake) == {"active": True,
                                                      "starting": True}
        sg.App._pedal_learn_cancel_web(fake)
        for _ in range(150):
            if made and made[-1].closed:
                break
            time.sleep(0.02)
        assert made[-1].closed and fake._pedal_learner is None
        assert sg.App._pedal_learn_poll_web(fake) == {"active": False}
        # 构造失败：轮询一次性回传错误，其后回到 inactive
        _Stub.delay = 0.0
        _Stub.boom = True
        assert sg.App._pedal_learn_start_web(fake, "play") is None
        for _ in range(150):
            d = sg.App._pedal_learn_poll_web(fake)
            if not d.get("active") and d.get("done"):
                break
            time.sleep(0.02)
        assert d["done"] and "失败" in d["error"]
        assert sg.App._pedal_learn_poll_web(fake) == {"active": False}
    finally:
        pedal.Learner = real_learner


def test_kbd_web_song_slots_and_validation(tmp_path):
    """D1/D5：songKey 定向保存任意曲、装载曲热更新、MSB/LSB 校验、
    脏缓存失效（缓存形状=按乐器的字典）。"""
    import kbd_auto
    a_cpr = tmp_path / "a.cpr"
    a_cpr.write_text("", encoding="utf-8")
    b_cpr = tmp_path / "b.cpr"
    b_cpr.write_text("", encoding="utf-8")
    juno_rt, ax_rt = _rt(juno_p), _rt(ax_p)
    fake = types.SimpleNamespace(
        by_key={"A/歌一": {"key": "A/歌一", "team": "A", "name": "歌一",
                           "path": str(a_cpr)},
                "B/歌二": {"key": "B/歌二", "team": "B", "name": "歌二",
                           "path": str(b_cpr)}},
        insts={"juno": juno_rt, "ax": ax_rt},
        cur_song_path=str(a_cpr), cur_point_id=None,
        _load_lock=threading.Lock(), _kbd_song_key=lambda: "A/歌一")
    fake._kbd_edit_target = (
        lambda k: (fake.by_key[k]["path"], None, fake.by_key[k]["name"])
        if k in fake.by_key else None)
    fake._desc_slot = (
        lambda plugin, slot: sg.App._desc_slot(fake, plugin, slot))
    fake._kbd_song_cache = {"B/歌二": {"juno": {}, "ax": {}}}
    # 未装载目标曲也能保存（song_key 定向）
    assert sg.App._slots_save_web(
        fake, "ax", {"84": {"pc": 5, "msb": 87}}, song_key="B/歌二") is None
    loaded = kbd_auto.load_slots(str(b_cpr), "ax")
    assert loaded[84]["msb"] == 87
    assert ax_rt.slots == {}              # 非装载曲：live 映射不动
    # 脏缓存=半边原位更新（权威数据直接回写）：下次 GET 不再走 loading 往返
    assert fake._kbd_song_cache["B/歌二"] == {
        "juno": {}, "ax": {84: {"pc": 5, "msb": 87}}}
    # 装载曲保存：热更新 live
    assert sg.App._slots_save_web(
        fake, "juno", {"72": {"pc": 63}}, song_key="A/歌一") is None
    assert juno_rt.slots == {72: {"pc": 63}}
    assert kbd_auto.load_slots(str(a_cpr))[72]["pc"] == 63
    # D5 校验：PC/MSB/LSB 越界拒绝
    for bad in ({"72": {"pc": 128}}, {"72": {"pc": 5, "msb": 128}},
                {"72": {"pc": 5, "lsb": -1}}, {"72": {"pc": True}}):
        assert sg.App._slots_save_web(fake, "juno", bad) is not None, bad
    assert sg.App._slots_save_web(fake, "juno", {},
                                  song_key="X/不在库") == "曲目不在素材库"
    # 装载曲缺省路径（song_key=None）沿用旧行为
    assert sg.App._slots_save_web(fake, "juno", {}) is None
    # 未知乐器 id：明确报错（外部插件被删后的陈旧前端）
    assert sg.App._slots_save_web(fake, "ghost", {}) == "未知乐器：ghost"


class _DemoPlugin(kbd_auto.InstrumentBase):
    MANIFEST = {"id": "demo", "name": "Demo", "configKey": "demo",
                "slotKey": "demo",
                "defaults": {"inHint": "D", "outHint": "D"},
                "slots": {"from": 100, "to": 101}}

    def switch_msgs(self, slot, cfg):
        return []

    def shift_msgs(self, total, cfg):
        return []


def test_reload_instruments_preserves_state(monkeypatch):
    """热重载：同名乐器保留配置/槽位/移调记账，移除的乐器停收发器（等
    收尾），新增按 config 段建默认；新收发器在换引用前建好；端口快照与
    编辑缓存作废，装载代际抬升。"""
    juno_rt, ax_rt = _rt(juno_p), _rt(ax_p)
    juno_rt.switcher = _inst.FakeSwitcher()
    ax_rt.switcher = _inst.FakeSwitcher()
    juno_rt.slots = {72: {"pc": 1}}
    juno_rt.shift, juno_rt.shift_ack = 3, 3
    ax_rt.slots = {84: {"pc": 2}}
    old_juno_sw, old_ax_sw = juno_rt.switcher, ax_rt.switcher
    created = []

    class _NewSw:
        def __init__(self, plugin, cfg, log, on_result=None):
            self.plugin, self.cfg = plugin, cfg
            self.stopped = False
            created.append(self)

        def stop(self, wait=False):
            self.stopped = True

    app = types.SimpleNamespace(
        insts={"juno": juno_rt, "ax": ax_rt}, q=_Q(),
        _inst_errors=[], _inst_routes={}, _on_kb_result=lambda d, e: None,
        _load_lock=threading.Lock(), _load_gen=7,
        _kbd_ports_snap=(1, 2, 3), _kbd_song_cache={"A": {}},
        _kbd_cache_gen={"A": 1}, _kb_warned={1}, _pre_warned={2})
    monkeypatch.setattr(sg.instruments, "load_plugins",
                        lambda: ({"juno": juno_p.Instrument(),
                                  "demo": _DemoPlugin()}, ["warn"]))
    # mock 装载同步清快照表：防其它测试真实装载的残留快照改判这里的桩
    monkeypatch.setattr(sg.instruments, "_MANS", {})
    monkeypatch.setattr(sg.kbd_auto, "ToneSwitcher", _NewSw)
    monkeypatch.setattr(sg, "_load_config",
                        lambda: {"demo": {"inHint": "D2"}})
    assert sg.App._reload_instruments(app) is None
    assert set(app.insts) == {"juno", "demo"}
    assert app.insts["juno"].slots == {72: {"pc": 1}}       # 槽位保留
    assert app.insts["juno"].shift == 3                     # 移调记账保留
    assert app.insts["demo"].cfg["inHint"] == "D2"          # 新琴读 config 段
    assert old_juno_sw.stopped and old_ax_sw.stopped        # 旧线程停
    assert old_juno_sw.stop_wait and old_ax_sw.stop_wait    # 等收尾再换引用
    # 新收发器在换引用前已建好（触发无「未就绪」空窗）
    assert all(rt.switcher in created for rt in app.insts.values())
    assert app._inst_errors == ["warn"]
    assert app._load_gen == 8                               # 装载代际抬升
    assert app._kbd_ports_snap is None and app._kbd_song_cache is None
    assert app._kbd_cache_gen == {} and app._kb_warned == set()


def test_reload_persists_import_order(monkeypatch):
    """热导入按用户导入顺序追加并落盘 instrumentOrder；UI 用的 self.plugins
    顺序随之变化（先导入的 AX 在前）。"""
    class _Sw:
        def __init__(self, plugin, cfg, log, on_result=None):
            self.stopped = False

        def stop(self, wait=False):
            self.stopped = True

    saved = {}
    app = types.SimpleNamespace(
        insts={}, q=_Q(), _inst_errors=[], _inst_routes={},
        _on_kb_result=lambda d, e: None, _load_lock=threading.Lock(),
        _load_gen=0, _kbd_ports_snap=None, _kbd_song_cache=None,
        _kbd_cache_gen={}, _kb_warned=set(), _pre_warned=set(),
        _inst_order=["ax"], _persist_config=lambda **kw: saved.update(kw))
    monkeypatch.setattr(sg.instruments, "load_plugins",
                        lambda: ({"juno": juno_p.Instrument(),
                                  "ax": ax_p.Instrument()}, []))
    monkeypatch.setattr(sg.instruments, "_MANS", {})   # 同上：mock 装载
    monkeypatch.setattr(sg.kbd_auto, "ToneSwitcher", _Sw)
    monkeypatch.setattr(sg, "_load_config", lambda: {})
    assert sg.App._reload_instruments(app) is None
    assert list(app.plugins) == ["ax", "juno"]     # 导入序列优先
    assert saved["instrumentOrder"] == ["ax", "juno"]


def test_reload_instruments_loads_new_plugin_slots(tmp_path, monkeypatch):
    """热导入的新插件要接上当前曲已有映射：live 槽位为空会让前端以空
    快照录一个槽，整段覆盖盘上旧映射（数据破坏）。"""
    cpr = tmp_path / "SongA.cpr"
    cpr.write_text("RIF2", encoding="utf-8")
    kbd_auto.save_slots(cpr, {100: {"msb": 1, "lsb": 2, "pc": 5}},
                        key="demo")

    class _Sw:
        def __init__(self, plugin, cfg, log, on_result=None):
            self.stopped = False

        def stop(self, wait=False):
            self.stopped = True

    app = types.SimpleNamespace(
        insts={}, q=_Q(), _inst_errors=[], _inst_routes={},
        _on_kb_result=lambda d, e: None, _load_lock=threading.Lock(),
        _load_gen=0, _kbd_ports_snap=None, _kbd_song_cache=None,
        _kbd_cache_gen={}, _kb_warned=set(), _pre_warned=set(),
        cur_song_path=str(cpr), cur_point_id=None)
    monkeypatch.setattr(sg.instruments, "load_plugins",
                        lambda: ({"demo": _DemoPlugin()}, []))
    monkeypatch.setattr(sg.instruments, "_MANS", {})   # 同上：mock 装载
    monkeypatch.setattr(sg.kbd_auto, "ToneSwitcher", _Sw)
    monkeypatch.setattr(sg, "_load_config", lambda: {})
    assert sg.App._reload_instruments(app) is None
    assert app.insts["demo"].slots == {100: {"msb": 1, "lsb": 2, "pc": 5}}


def test_plugin_import_rolls_back_bad_file(tmp_path, monkeypatch):
    """坏插件回滚：文件复制后装载报错即删文件并再重载，不留无删除入口
    的死文件；返回装载错误。"""
    pdir = tmp_path / "plugins"
    monkeypatch.setattr(sg.instruments, "user_dir", lambda: pdir)
    reloads = []
    app = types.SimpleNamespace(_inst_errors=[], plugins={})

    def reload():
        reloads.append(1)
        app._inst_errors = ["bad.py 装载失败：SyntaxError"]
        app.plugins = {}

    app._reload_instruments = reload
    src = tmp_path / "bad.py"
    src.write_text("x = 1", encoding="utf-8")
    msg = sg.App._plugin_import_web(app, str(src))
    assert msg and "插件未装载" in msg
    assert not (pdir / "bad.py").exists()
    assert len(reloads) == 2


def test_plugin_import_rejects_symlink(tmp_path, monkeypatch):
    """同名位置是符号链接（含悬空）时拒绝导入：copyfile 会跟随链接写出
    到插件目录外，删除端点又按目录边界拒绝（无清理入口）。"""
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    monkeypatch.setattr(sg.instruments, "user_dir", lambda: pdir)
    target = tmp_path / "outside_target.py"
    link = pdir / "evil.py"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("本机无创建符号链接权限")
    src = tmp_path / "evil.py"
    src.write_text("x = 1", encoding="utf-8")
    app = types.SimpleNamespace(_reload_instruments=lambda: None)
    assert "链接" in sg.App._plugin_import_web(app, str(src))
    assert not target.exists()          # 未写出到目录外


def test_plugin_endpoints_dispatch():
    """/plugins/import|delete 与 /pickdir kind=py 的 HTTP 派发：成功 200、
    方法错误串 400；pickdir 成功响应只有 path（前端按 HTTP 码判断，无 ok
    字段，锁住契约防回归）。"""
    calls = []
    app = types.SimpleNamespace(calls=queue.Queue())
    app._plugin_import_web = lambda path: calls.append(("import", path))
    app._pickplugin_web = lambda: {"path": "C:/tmp/x.py"}

    def _del(pid):
        if pid == "juno":
            return "内置插件不可删除"
        calls.append(("delete", pid))
        return None

    app._plugin_delete_web = _del
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None, lambda: 0,
                               page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        code, _b = _req("POST", port, "/plugins/import",
                        {"path": "C:/tmp/x.py"})
        assert code == 200 and calls == [("import", "C:/tmp/x.py")]
        code, body = _req("POST", port, "/plugins/delete", {"id": "juno"})
        assert code == 400 and "内置" in body["error"]
        code, _b = _req("POST", port, "/plugins/delete", {"id": "gm"})
        assert code == 200 and calls[-1] == ("delete", "gm")
        code, body = _req("POST", port, "/pickdir", {"kind": "py"})
        assert code == 200 and body == {"path": "C:/tmp/x.py"}
    finally:
        srv.shutdown()


def test_plugin_import_and_delete(tmp_path, monkeypatch):
    """导入/删除插件文件：.py 校验、同名不覆盖、删除按来源表只认外部
    目录内文件。"""
    pdir = tmp_path / "plugins"
    monkeypatch.setattr(sg.instruments, "user_dir", lambda: pdir)
    reloads = []
    files = {}
    app = types.SimpleNamespace(_inst_errors=[], plugins={}, insts={})

    def reload():
        reloads.append(1)
        # 模拟真装载器：文件在=该 id 装载成功；不在=注册表为空
        if (pdir / "demo_synth.py").exists():
            app.plugins = {"demo": object()}
            app.insts["demo"] = object()
            files["demo"] = str(pdir / "demo_synth.py")
        else:
            app.plugins, files["demo"] = {}, None
            app.insts.pop("demo", None)

    app._reload_instruments = reload
    monkeypatch.setattr(sg.instruments, "file_of", lambda pid: files.get(pid))
    src = tmp_path / "demo_synth.py"
    src.write_text("x = 1", encoding="utf-8")
    assert sg.App._plugin_import_web(app, str(src)) is None
    assert (pdir / "demo_synth.py").read_text(encoding="utf-8") == "x = 1"
    assert reloads == [1]
    assert "同名" in sg.App._plugin_import_web(app, str(src))   # 不覆盖
    txt = tmp_path / "note.txt"
    txt.write_text("x", encoding="utf-8")
    assert ".py" in sg.App._plugin_import_web(app, str(txt))
    hid = tmp_path / "_hidden.py"
    hid.write_text("x", encoding="utf-8")
    assert "_" in sg.App._plugin_import_web(app, str(hid))
    assert "未选择" in sg.App._plugin_import_web(app, "")
    # 删除：文件表判定（目录外拒绝 / 文件缺失拒绝 / 目录内删除并重载）
    outside = tmp_path / "outside.py"
    outside.write_text("x", encoding="utf-8")
    app.insts = {"juno": object(), "out": object(), "demo": object(),
                 "nofile": object()}
    filemap = {"out": str(outside),
               "demo": str(pdir / "demo_synth.py")}
    monkeypatch.setattr(sg.instruments, "file_of",
                        lambda pid: filemap.get(str(pid)))
    assert "未知乐器" in sg.App._plugin_delete_web(app, "ghost")
    assert "拒绝删除" in sg.App._plugin_delete_web(app, "out")
    assert outside.exists()
    assert "文件未找到" in sg.App._plugin_delete_web(app, "nofile")
    assert sg.App._plugin_delete_web(app, "demo") is None
    assert not (pdir / "demo_synth.py").exists()
    assert reloads == [1, 1]


def test_plugin_import_never_replaces_existing(tmp_path, monkeypatch):
    """导入绝不能顶替/挤走已装载插件：同 id 且文件名排序在前的副本会抢到
    装载位、把原文件记成「重复」（旧实现只看新文件名，漏判后返回 200，
    删除时删的也是副本）；同 configKey/slotKey 的新件把原插件挤掉同理。"""
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    shutil.copyfile(juno_p.__file__, pdir / "juno_ds88.py")
    monkeypatch.setattr(sg.instruments, "user_dir", lambda: pdir)
    app = types.SimpleNamespace(_inst_errors=[], plugins={}, insts={})

    def reload():
        app.plugins, app._inst_errors = sg.instruments.load_plugins()

    app._reload_instruments = reload
    try:
        reload()
        assert list(app.plugins) == ["juno"]
        orig = sg.instruments.file_of("juno")
        # 1) 同 id、文件名排序在前（juno_copy < juno_ds88）：会赢装载位
        dup = tmp_path / "juno_copy.py"
        shutil.copyfile(juno_p.__file__, dup)
        msg = sg.App._plugin_import_web(app, str(dup))
        assert msg and "插件未装载" in msg
        assert not (pdir / "juno_copy.py").exists()      # 已回滚
        assert list(app.plugins) == ["juno"]
        assert sg.instruments.file_of("juno") == orig    # 原文件复位
        assert app._inst_errors == []
        # 2) 新 id 但 configKey/slotKey 撞车且 order 在前：把原插件挤掉
        clash = JUNO_ALT
        cfile = tmp_path / "zzz_juno2.py"
        cfile.write_text(clash, encoding="utf-8")
        msg = sg.App._plugin_import_web(app, str(cfile))
        assert msg and "插件未装载" in msg
        assert not (pdir / "zzz_juno2.py").exists()
        assert list(app.plugins) == ["juno"]
        assert sg.instruments.file_of("juno") == orig
    finally:
        sg.instruments._FILES.clear()


JUNO_ALT = pathlib.Path(juno_p.__file__).read_text(
    encoding="utf-8").replace(
        '"id": "juno"', '"id": "juno2"').replace(
        '"order": 10', '"order": 0')


def test_delete_reports_same_id_file_still_loaded(tmp_path, monkeypatch):
    """同 id 两个文件（手工投放）时删掉胜者，落选文件顶上：必须如实报错，
    不能让前端 toast「插件已删除」而卡片仍在。"""
    pdir = tmp_path / "plugins"
    pdir.mkdir()
    shutil.copyfile(juno_p.__file__, pdir / "juno_ds88.py")
    shutil.copyfile(juno_p.__file__, pdir / "aa_juno.py")
    monkeypatch.setattr(sg.instruments, "user_dir", lambda: pdir)
    app = types.SimpleNamespace(_inst_errors=[], plugins={}, insts={})

    def reload():
        app.plugins, app._inst_errors = sg.instruments.load_plugins()
        app.insts = {pid: object() for pid in app.plugins}

    app._reload_instruments = reload
    try:
        reload()
        assert list(app.plugins) == ["juno"]        # aa_juno 排序在前
        msg = sg.App._plugin_delete_web(app, "juno")
        assert msg and "同名 id" in msg
        assert not (pdir / "aa_juno.py").exists()   # 胜者已删
        assert (pdir / "juno_ds88.py").exists()     # 落选者顶上
        assert "juno" in app.insts
    finally:
        sg.instruments._FILES.clear()


def test_config_alias_migration(monkeypatch):
    """旧 ax 键一次性并入主键 ax09（别名=旧版界面最近写入，覆盖主键）
    并删除别名、尝试落盘；无别名时不写盘（幂等）。"""
    plugins = {"juno": juno_p.Instrument(), "ax": ax_p.Instrument()}
    cfg = {"ax09": {"inHint": "AX-09", "dev": 0},
           "ax": {"inHint": "USER-RECENT", "dev": 1},
           "juno": {"inHint": "J"}}
    saved = {}
    monkeypatch.setattr(sg, "_save_config", lambda c: saved.update(c))
    moved = sg._migrate_config_aliases(cfg, plugins)
    assert moved == ["ax→ax09"]
    assert cfg["ax09"] == {"inHint": "USER-RECENT", "dev": 1}
    assert "ax" not in cfg
    assert saved["ax09"]["inHint"] == "USER-RECENT"
    saved.clear()
    assert sg._migrate_config_aliases(cfg, plugins) == []
    assert saved == {}


def test_alias_migration_defensive(monkeypatch):
    """迁移函数自身的二次防线：即使坏 manifest 绕过装载校验（类型坏/
    保留段/自删别名），也绝不动或删用户配置。"""
    class _P:
        MANIFEST = {"configKey": "p",
                    "configAliases": ("webRemote", "p", 7)}

    cfg = {"webRemote": {"enabled": True}, "p": {"inHint": "X"}}
    monkeypatch.setattr(sg, "_save_config",
                        lambda c: (_ for _ in ()).throw(AssertionError("不应写盘")))
    assert sg._migrate_config_aliases(cfg, {"p": _P()}) == []
    assert cfg == {"webRemote": {"enabled": True}, "p": {"inHint": "X"}}


def test_alias_set_migration_deterministic(monkeypatch):
    """set/frozenset 别名无声明顺序：排序合并，避免多旧键同时存在时
    最终值随进程哈希随机漂移。"""
    class _P:
        MANIFEST = {"configKey": "p",
                    "configAliases": frozenset(("aaa", "zzz"))}

    cfg = {"aaa": {"v": "A"}, "zzz": {"v": "Z"}}
    monkeypatch.setattr(sg, "_save_config", lambda c: None)
    assert sg._migrate_config_aliases(cfg, {"p": _P()}) == [
        "aaa→p", "zzz→p"]
    assert cfg["p"] == {"v": "Z"}      # 排序后者覆盖前者（稳定口径）
    assert "aaa" not in cfg and "zzz" not in cfg


def test_kbd_apply_web_persists_config_key():
    """端口保存：按 insts 字典写入各插件 cfg，落盘键=插件 configKey
    （ax09 而非历史误写键 ax）；旧扁平键兼容热同步窗口。"""
    juno_rt, ax_rt = _rt(juno_p), _rt(ax_p)
    saved = {}
    fake = types.SimpleNamespace(
        insts={"juno": juno_rt, "ax": ax_rt},
        _persist_config=lambda **k: saved.update(k))
    fake._apply_ports_kbd = lambda changed: None
    assert sg.App._kbd_apply_web(fake, {"insts": {
        "juno": {"in": "J1", "out": "J2", "inDev": 1, "outDev": 2},
        "ax": {"in": "A1", "out": "A2", "inDev": 0, "outDev": 3}}}) is None
    assert juno_rt.cfg["inHint"] == "J1" and juno_rt.cfg["dev"] == 2
    assert juno_rt.cfg["outHint"] == "J2" and juno_rt.cfg["inDev"] == 1
    assert ax_rt.cfg["outHint"] == "A2" and ax_rt.cfg["dev"] == 3
    assert set(saved) == {"juno", "ax09"}
    assert saved["ax09"]["outHint"] == "A2"
    # 旧扁平键（junoIn/axOut…）兼容：热同步 webapp 时的过渡窗
    saved.clear()
    assert sg.App._kbd_apply_web(
        fake, {"junoIn": "X", "axOut": "Y"}) is None
    assert juno_rt.cfg["inHint"] == "X" and ax_rt.cfg["outHint"] == "Y"
    assert set(saved) == {"juno", "ax09"}
    # 热删后的陈旧客户端：带未知 id 的保存明确报错，不静默丢弃并回 200
    assert sg.App._kbd_apply_web(
        fake, {"insts": {"ghost": {}}}) == "未知乐器：ghost"


def test_def_inst_rejects_non_string():
    """载荷 inst 非字符串不得静默落到注册表首件（否则 /kbdtest 等会
    操作错琴）；缺失/空串仍按旧客户端兼容取首件。"""
    app = types.SimpleNamespace(insts={"juno": object(), "ax": object()})
    f = web_remote._Handler._def_inst
    assert f(None, app, {}) == "juno"
    assert f(None, app, {"inst": ""}) == "juno"
    assert f(None, app, {"inst": "ax"}) == "ax"
    assert f(None, app, {"inst": 123}) == ""
    assert f(None, app, {"inst": True}) == ""
    assert f(None, types.SimpleNamespace(insts={}), {}) == ""


def test_kbd_test_web_song_key(tmp_path, monkeypatch):
    """R5：试听带 songKey——未装载曲从旁挂文件现读，装载曲走 live；
    未配置给明确报错（红队 P1-5）。"""
    import kbd_auto
    a_cpr = tmp_path / "a.cpr"
    a_cpr.write_text("", encoding="utf-8")
    b_cpr = tmp_path / "b.cpr"
    b_cpr.write_text("", encoding="utf-8")
    kbd_auto.save_slots(str(b_cpr), {72: {"pc": 70, "msb": 87}}, "slots")

    class _Sw:
        def __init__(self):
            self.sent = []

        def submit(self, slot, why=""):
            self.sent.append(slot)

    sw = _Sw()
    juno_rt, ax_rt = _rt(juno_p), _rt(ax_p)
    juno_rt.slots = {72: {"pc": 63}}
    juno_rt.switcher = sw
    fake = types.SimpleNamespace(
        by_key={"B/歌二": {"key": "B/歌二", "team": "B", "name": "歌二",
                           "path": str(b_cpr)}},
        insts={"juno": juno_rt, "ax": ax_rt},
        cur_song_path=str(a_cpr), cur_point_id=None,
        _kbd_song_key=lambda: None, _load_lock=threading.Lock())
    fake._kbd_edit_target = (
        lambda k: (fake.by_key[k]["path"], None, fake.by_key[k]["name"])
        if k in fake.by_key else None)
    fake._desc_slot = (
        lambda plugin, slot: sg.App._desc_slot(fake, plugin, slot))
    # 端口预检确定性：输出口恒在场
    monkeypatch.setattr(kbd_auto, "all_out_devices",
                        lambda: [(0, "JUNO-DS")])
    # 未装载曲：按旁挂文件发（pc 70），不是装载曲的 pc 63
    assert sg.App._kbd_test_web(fake, "juno", 72, song_key="B/歌二") is None
    assert sw.sent == [{"pc": 70, "msb": 87}]
    # 无 song_key：走 live（装载曲映射）
    fake._kbd_song_key = lambda: None
    assert sg.App._kbd_test_web(fake, "juno", 72) is None
    assert sw.sent[-1] == {"pc": 63}
    # 未配置槽位：明确报错
    assert "未配置" in sg.App._kbd_test_web(fake, "juno", 73,
                                            song_key="B/歌二")
    assert "不在素材库" in sg.App._kbd_test_web(fake, "juno", 72,
                                                song_key="X/无")
    # 未知乐器：明确报错
    assert "未知乐器" in sg.App._kbd_test_web(fake, "ghost", 72)


def test_desc_slot_bad_plugin_falls_back():
    """坏插件 describe 抛异常（热路径 /kbd 面板与录制轮询）：回落默认
    文案并告警一次，不得让异常经 400 静默砖掉详情面板。"""
    class _Boom(kbd_auto.InstrumentBase):
        MANIFEST = {"id": "boom", "name": "Boom", "api": 1,
                    "configKey": "boom", "slotKey": "boom",
                    "defaults": {"inHint": "B", "outHint": "B"},
                    "slots": {"from": 120, "to": 121}}

        def describe(self, slot):
            raise KeyError("msb")

    fake = types.SimpleNamespace(q=_Q(), _desc_warned=set())
    assert sg.App._desc_slot(fake, _Boom(), {"pc": 3}) == "PC #4"
    assert sg.App._desc_slot(fake, _Boom(), None) == "未设置"
    assert sg.App._desc_slot(fake, _Boom(), {"pc": 1}) == "PC #2"
    assert len(fake.q._l) == 1 and "音色描述异常" in fake.q._l[0]


def test_kbd_record_and_get_shape(monkeypatch):
    """D3/D4：录制会话启动/停止；/kbd GET 附 defs/insts/ports/portStatus/
    songs/editSong/lastResult；editSong.slots 按乐器 id 字典。"""
    juno_rt, ax_rt = _rt(juno_p), _rt(ax_p)
    fake = types.SimpleNamespace(
        insts={"juno": juno_rt, "ax": ax_rt},
        plugins={"juno": juno_rt.plugin, "ax": ax_rt.plugin},
        _inst_errors=[], cur_song_path=None, by_key={}, songs=[],
        _kb_last="待机", _kbd_cap=None,
        cur_point_id=None, _lib_view=lambda: [])
    fake._kbd_edit_target = (
        lambda k: (fake.by_key[k]["path"], None, fake.by_key[k]["name"])
        if k in fake.by_key else None)
    fake._desc_slot = (
        lambda plugin, slot: sg.App._desc_slot(fake, plugin, slot))
    fake._load_inst_slots = lambda p, pt=None: {"juno": {}, "ax": {}}
    fake._inst_defs = lambda: [
        {"id": "juno", "name": "JUNO DS-88", "ports": {"in": True,
                                                       "out": True},
         "slots": [72, 81], "shift": None, "preload": 18},
        {"id": "ax", "name": "AX-09 Lucina", "ports": {"in": True,
                                                       "out": True},
         "slots": [84, 89], "shift": None, "preload": 19}]
    juno_rt.cfg["inHint"] = "不存在的测试口XYZ"   # 确定性：端口必不在场
    fake._kbd_song_key = lambda: None
    # 启动（端口不存在→报错）；停止（无会话→幂等）
    err = sg.App._kbd_record_web(fake, "juno")
    assert err and "未找到" in err
    assert fake._kbd_cap is None
    assert sg.App._kbd_record_web(fake, "juno", stop=True) is None
    assert sg.App._kbd_record_poll_web(fake) == {"active": False}
    # 活动会话带人话描述（录制弹层直读琴显编号，不再手填数字）
    fake._kbd_cap = {"inst": "juno", "closed": False, "port": None,
                     "cap": types.SimpleNamespace(
                         slot={"pc": 5, "msb": 87, "lsb": 0})}
    poll = sg.App._kbd_record_poll_web(fake)
    assert poll["active"] and poll["slot"]["desc"] == "USER:0506"
    # GET shape（pick_hit/device_entries 为纯函数，端口枚举在本机跑）
    out = sg.App._kbd_get_web(fake)
    for k in ("defs", "insts", "ports", "portStatus", "songs", "editSong",
              "lastResult", "songKey"):
        assert k in out, k
    assert set(out["ports"]) == {"in", "out"}
    assert set(out["portStatus"]) == {"juno", "ax"}
    assert set(out["portStatus"]["juno"]) == {"in", "out"}
    assert set(out["insts"]["juno"]) == {"in", "out", "inDev", "outDev",
                                         "shift", "count"}
    # pt: 间接 key 且无定位点定义（本桩无 points）：空壳编辑面不装载；
    # 真实 App 的 pt key 经 _kbd_edit_target 解析到点粒度段
    fake.by_key = {"A/歌一": {"name": "歌一", "path": "/p/a.cpr",
                              "team": "A", "key": "A/歌一"}}
    # 详情视图不得碰端口枚举（winmm/BLE 在 Tk 线程最坏 1s，之前让编排页
    # 1.5s 轮询每 3s 陪跑一次=选曲 1~2s 的主要来源）
    def _no_ports():
        raise AssertionError("详情视图不应枚举端口")
    monkeypatch.setattr(sg.kbd_auto, "all_in_devices", _no_ports)
    monkeypatch.setattr(sg.kbd_auto, "all_out_devices", _no_ports)
    out = sg.App._kbd_get_web(fake, song_key="pt:A#1")
    assert out["editSong"] == {"key": None, "loading": False, "slots": {}}
    out = sg.App._kbd_get_web(fake, song_key="A/歌一")
    assert out["editSong"]["key"] == "A/歌一" and out["editSong"]["loading"]
    # 详情视图瘦身：不查端口快照/曲目清单（编排页 1.5s 轮询不再每 3s
    # 陪跑一次 winmm/BLE 枚举，那是选曲 1~2s 冷峰的主要来源）
    assert "ports" not in out and "portStatus" not in out
    assert "songs" not in out


def test_snapshot_vj_block():
    """E1/E2：/state vj 状态块契约（五键、跟随源缺席时 off）。"""
    import web_remote

    def mk_app(**over):
        base = dict(
            pl_keys=[], durations={}, cur=None, switch_confirm=False,
            watch=None, ctrl=None,
            ctl=types.SimpleNamespace(is_connected=lambda: False,
                                      last_error="boom"),
            sync=types.SimpleNamespace(
                is_following=lambda: True, video_state="playing",
                current_video="开场.mp4"),
            web=None,
            port=types.SimpleNamespace(name="VJ口"), vj_hint="VJ口",
            start_err="", pedal=None)
        base.update(over)
        return types.SimpleNamespace(**base)

    snap = web_remote.build_snapshot(mk_app(), True, "x")
    assert snap["vj"] == {"follow": "playing", "video": "开场.mp4",
                          "portOn": True, "vjEnabled": True,
                          "obsErr": "boom"}
    # 跟随源缺席 → off
    snap2 = web_remote.build_snapshot(
        mk_app(sync=None, port=None, vj_hint=""), True, None)
    assert snap2["vj"]["follow"] == "off"
    assert snap2["vj"]["portOn"] is False and snap2["vj"]["vjEnabled"] is False
    # stopped 值域（首个时码脉冲即 following、视频未触发——现场常见态）
    snap3 = web_remote.build_snapshot(
        mk_app(sync=types.SimpleNamespace(
            is_following=lambda: True, video_state="stopped",
            current_video="x.mp4")), True, None)
    assert snap3["vj"]["follow"] == "stopped"
    # VJ 链构造失败（ctl/sync 双 None + start_err）：错误必须带出
    snap4 = web_remote.build_snapshot(
        mk_app(ctl=None, sync=None, start_err="VJ 链未启动：boom"),
        True, None)
    assert snap4["vj"]["follow"] == "off"
    assert snap4["vj"]["obsErr"] == "VJ 链未启动：boom"
    # ctl 在场时 last_error 优先于 start_err
    snap5 = web_remote.build_snapshot(
        mk_app(start_err="旧错"), True, None)
    assert snap5["vj"]["obsErr"] == "boom"


def test_ptcmd_poison_rejected():
    """定位点通道毒化防御（红队第 3 轮 P0）：edit/add 的 NaN/Infinity
    一律拒绝，validate_point 对 NaN 失明的老洞补 finite 检查。"""
    app = _pl_app()
    app.mtc = None
    assert sg.App._points_cmd_web(app, "edit", "A/歌一",
                                  {"id": 1, "start": float("nan"),
                                   "end": float("inf")}) is not None
    assert sg.App._points_cmd_web(app, "edit", "A/歌一",
                                  {"id": 1, "start": 0.0,
                                   "end": float("nan")}) is not None
    assert app.points["A/歌一"]["points"][0]["start"] == 0.0  # 未被污染
    assert sg.App._points_cmd_web(app, "add", "A/歌一",
                                  {"start": float("nan")}) is not None
    assert sg.App._points_cmd_web(app, "add", "A/歌一",
                                  {"end": float("-inf")}) is not None
    assert len(app.points["A/歌一"]["points"]) == 1


def test_points_load_poison_filter(tmp_path):
    """sidecar 历史毒化（NaN/Infinity/负数）读回跳行。"""
    import points as pts_mod
    f = tmp_path / pts_mod.SIDECAR
    f.write_text('{"enabled": true, "counter": 3, "points": ['
                 '{"id":1,"name":"ok","start":0,"end":60},'
                 '{"id":2,"name":"bad","start":NaN,"end":Infinity},'
                 '{"id":3,"name":"neg","start":-5,"end":60}]}',
                 encoding="utf-8")
    data, err = pts_mod.load_points(str(tmp_path))
    assert err is None
    assert [p["id"] for p in data["points"]] == [1]
    assert pts_mod.finite_tc(float("inf")) is None
    assert pts_mod.finite_tc(True) is None
    assert pts_mod.finite_tc(120) == 120.0


def test_load_playlist_poison_filter(tmp_path, monkeypatch):
    """历史毒化时长（NaN/Infinity/超界/负数，红队第 2 轮）读回归零。"""
    import cpr_meta
    f = tmp_path / "playlist.json"
    f.write_text('{"playlist": ["a"], "durations": {"a": NaN, '
                 '"b": Infinity, "c": 1e400, "d": -3, "e": 120}}',
                 encoding="utf-8")
    monkeypatch.setattr(sg, "PLAYLIST_PATH", f)
    pl = sg._load_playlist()
    assert pl["durations"] == {"e": 120.0}
    assert cpr_meta.parse_mmss("166667:00") is None   # 冒号分支同样有界
    assert cpr_meta.parse_mmss("99999:59") == 99999 * 60 + 59
    assert cpr_meta.safe_dur(float("nan")) == 0.0
    assert cpr_meta.safe_dur(1e12) == 0.0




def test_dpapi_roundtrip_and_migration(monkeypatch):
    """OBS 密码：dpapi: 密文可解回；旧明文原样通过（写入链负责升级）；
    解密失败（跨机密文）按空密码。"""
    plain = "obs-pass-123"
    prot = sg._dpapi_protect(plain)
    assert prot.startswith("dpapi:")            # Windows 上必然加密成功
    assert sg._dpapi_unprotect(prot) == plain
    assert sg._dpapi_unprotect(plain) == plain  # 旧明文直通
    fake = {"password": prot}
    assert sg._protect_obs_password(fake) == plain
    # 伪造密文（dpapi: 前缀+非法 base64 内容）→ 解密失败按空密码，不崩
    import base64 as _b64
    bogus = "dpapi:" + _b64.b64encode(b"not-a-real-blob").decode()
    fake2 = {"password": bogus}
    assert sg._protect_obs_password(fake2) == ""


def test_file_log_writes_and_rotates(tmp_path):
    """文件日志：put 后写手线程落盘；按日文件名；队列洪峰不炸。"""
    d = tmp_path / "logs"
    fl = sg._FileLog(d)
    fl.put("启动测试行", "")
    fl.put("界面异常：X", "err")
    import time as _t
    deadline = _t.time() + 5
    day = _t.strftime("%Y%m%d")
    while _t.time() < deadline:
        f = d / ("%s.log" % day)
        if f.exists() and "启动测试行" in f.read_text(encoding="utf-8"):
            break
        _t.sleep(0.1)
    txt = (d / ("%s.log" % day)).read_text(encoding="utf-8")
    assert "启动测试行" in txt and "界面异常：X" in txt
    assert "[I]" in txt and "[err]" in txt   # lv 空串→I 档；lv 原样透传
    for _i in range(3000):
        fl.put("洪峰 %d" % _i, "")
    # 洪峰后进程仍健康（队列 Full 静默丢行）


def test_state_snapshot_daw_alive():
    """/state 快照携带 dawAlive（app 无缓存属性时=False 不炸）。"""
    fake = types.SimpleNamespace(
        pl_keys=[], songs=[], cur=None, switch_confirm=False,
        exit_close_apps=False, launch_apps=True, top_most=True,
        watch=None)
    snap = web_remote.build_snapshot(fake, False, None)
    assert "dawAlive" in snap and snap["dawAlive"] is False


def test_panic_quiet_msgs_covers_all_channels():
    """全停静音序列（插件提供）：JUNO 覆盖 patchCh/perfCh 双通道、AX 走
    ch；每通道 CC123→CC64=0→CC120；通道字节 0 基。"""
    juno = {"patchCh": 1, "perfCh": 16, "ch": 1}
    ax = {"ch": 5}
    out = juno_p.Instrument().panic_msgs(juno)         + ax_p.Instrument().panic_msgs(ax)
    short = [m for k, m, _g in out if k == "short"]
    # JUNO 双通道 + AX 单通道，各 3 条
    assert len(out) == 9 and len(short) == 9
    chans = sorted({m & 0x0F for m in short})
    assert chans == [0, 4, 15]
    for ch in (0, 4, 15):
        base = 0xB0 | ch
        assert (base | 123 << 8) in short    # All Notes Off
        assert (base | 64 << 8) in short     # Sustain Off
        assert (base | 120 << 8) in short    # All Sound Off


def test_config_backup_and_corrupt_isolation(monkeypatch, tmp_path):
    """写前滚动 .bak×3；损坏 json 改名 .corrupt 留证并降级默认。"""
    cfgp = tmp_path / "config.json"
    monkeypatch.setattr(sg, "CONFIG_PATH", cfgp)
    monkeypatch.setattr(sg, "_CONFIG_BAKS",
                        (tmp_path / "config.json.bak",
                         tmp_path / "config.json.bak2",
                         tmp_path / "config.json.bak3"))
    monkeypatch.setattr(sg, "_CONFIG_CORRUPT",
                        tmp_path / "config.json.corrupt")
    monkeypatch.setattr(sg, "_HERE", tmp_path)
    # 连续三次保存 → bak/bak2/bak3 各留前序版本
    for i in range(3):
        sg._save_config({"n": i})
    import json as _json
    assert _json.loads((tmp_path / "config.json.bak").read_text())["n"] == 1
    assert _json.loads((tmp_path / "config.json.bak2").read_text())["n"] == 0
    assert _json.loads(cfgp.read_text())["n"] == 2
    # 损坏 → .corrupt 留证 + 降级 {}
    cfgp.write_text("{broken", encoding="utf-8")
    assert sg._load_config() == {}
    assert (tmp_path / "config.json.corrupt").read_text() == "{broken"
    assert not cfgp.exists()
    # playlist 同款
    plp = tmp_path / "playlist.json"
    monkeypatch.setattr(sg, "PLAYLIST_PATH", plp)
    monkeypatch.setattr(sg, "_PLAYLIST_CORRUPT",
                        tmp_path / "playlist.json.corrupt")
    plp.write_text("{bad", encoding="utf-8")
    pl = sg._load_playlist()
    assert pl["playlist"] == []
    assert (tmp_path / "playlist.json.corrupt").read_text() == "{bad"


def test_thread_excepthook_logs():
    """threading.excepthook 钩子把一次性后台线程异常送进日志队列。"""
    app = types.SimpleNamespace(q=_Q(), )
    app._thread_exc = types.MethodType(sg.App._thread_exc, app)
    args = types.SimpleNamespace(
        exc_type=ValueError, exc_value=ValueError("探针线程炸了"),
        exc_traceback=None, thread=types.SimpleNamespace(name="probe"))
    app._thread_exc(args)
    assert any("后台线程 probe 异常" in m and "探针线程炸了" in m
               for m in app.q._l)
    # 异常消息为空时退回类名（_err 口径）
    args2 = types.SimpleNamespace(
        exc_type=KeyError, exc_value=KeyError(), exc_traceback=None,
        thread=types.SimpleNamespace(name="w"))
    app._thread_exc(args2)
    assert any("KeyError" in m for m in app.q._l)


def _launch_fixture(monkeypatch, obs_running):
    """launchApps 测试夹具：fake app + fake ctl + 进程枚举可控。"""
    launches = []

    class _Ctl:
        def __init__(self):
            self.cfg = {"projectorMonitor": "", "autoStart": False}
            self.last_error = ""
            self.ensured = 0
            self.projected = 0
            self.closed = 0

        def is_connected(self):
            return False

        def apply_mute(self):
            return True

        def apply_projector(self):
            self.projected += 1
            return True

        def close_projector(self):
            self.closed += 1

        def ensure_obs_running(self):   # 公开名（obs_ctrl 公开别名同步）
            # 模拟真实门：生效 autoStart=False 时拒绝拉起（ObsError 路径）
            if not self.cfg.get("autoStart"):
                self.ensured += 1
                raise RuntimeError("OBS 未运行")
            self.ensured += 1
            launches.append(1)
            return True          # 拉起成功（fresh）

    fake = types.SimpleNamespace(
        launch_apps=True, _obs_autostart_cfg=True,
        _obs_apply_lock=threading.Lock(), q=_Q(), ctl=_Ctl())
    fake._obs_autostart_effective = types.MethodType(
        sg.App._obs_autostart_effective, fake)
    monkeypatch.setattr(sg, "find_processes_by_prefix",
                        lambda prefix: [(1, "obs64.exe")] if obs_running
                        else [])
    return fake, launches


def test_launch_apps_vj_monitor_relaunch(monkeypatch):
    """VJ 显示位置「无→投屏」+ 总闸开 + OBS 未运行 → 拉起；其余组合不拉。"""
    fake, launches = _launch_fixture(monkeypatch, obs_running=False)
    app = sg.App
    # 1) 无→投屏：拉起
    app._apply_obs_web(fake, None, None, "DP-1", None)
    assert launches == [1] and fake.ctl.cfg["projectorMonitor"] == "DP-1"
    assert fake.ctl.cfg["autoStart"] is True      # 三重门重算后放行
    # 2) 已是投屏位置再保存：不重复拉，且不打灭投影
    app._apply_obs_web(fake, None, None, "DP-1", None)
    assert launches == [1] and fake.ctl.projected == 1   # 直接 apply_projector
    assert fake.ctl.closed == 0
    # 3) 改回「无」：只关投影，不拉起
    app._apply_obs_web(fake, None, None, "", None)
    assert launches == [1] and fake.ctl.closed == 1
    assert fake.ctl.cfg["autoStart"] is False
    # 4) 总闸关：即使无→投屏也不拉
    fake.launch_apps = False
    app._apply_obs_web(fake, None, None, "DP-1", None)
    assert launches == [1]
    # 5) obs.autoStart 关（三重门不放行）：拉起被拒且进日志
    fake3, launches3 = _launch_fixture(monkeypatch, obs_running=False)
    fake3._obs_autostart_cfg = False
    fake3._obs_autostart_effective = types.MethodType(
        sg.App._obs_autostart_effective, fake3)
    app._apply_obs_web(fake3, None, None, "DP-1", None)
    assert launches3 == [] and fake3.ctl.ensured == 1
    assert any("OBS 自动拉起失败" in m for m in fake3.q._l)


def test_launch_apps_guards(monkeypatch):
    """拉起的其余门：OBS 已运行不拉；obs.autoStart 关不拉（三重门）。"""
    fake, launches = _launch_fixture(monkeypatch, obs_running=True)
    app = sg.App
    app._apply_obs_web(fake, None, None, "DP-1", None)   # OBS 已运行
    assert launches == [] and fake.ctl.projected == 1
    fake2, launches2 = _launch_fixture(monkeypatch, obs_running=False)
    fake2._obs_autostart_cfg = False                     # obs.autoStart 关
    app._apply_obs_web(fake2, None, None, "DP-1", None)
    assert launches2 == [] and fake2.ctl.ensured == 1
    assert any("OBS 自动拉起失败" in m for m in fake2.q._l)
    # 三重门纯逻辑
    assert app._obs_autostart_effective(fake2) is False


def test_launch_apps_setting_persist(monkeypatch):
    """launchAppsOnStart 在场检测：部分载荷只动该键，内存+磁盘跟随。"""
    disk = {"topMost": True,
    "exitCloseApps": False,
            "launchAppsOnStart": True,
            "vjPortHint": "VJ1", "kbPortHint": "KB1", "clockPortHint": "CK1",
            "obs": {"projectorMonitor": "DP-1", "vjMute": True,
                    "videoRoot": "D:/v", "mediaInput": "Old"},
            "webRemote": dict(web_remote.DEFAULT_WEB_REMOTE)}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    fake = types.SimpleNamespace(
        vj_hint="VJ1", kb_hint="KB1", clock_hint="CK1",
        top_most=True,
        switch_confirm=True, exit_close_apps=False, launch_apps=True,
        _obs_autostart_cfg=True, daw="cubase", ccfg={"projectsRoot": "C:/x"},
        web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE), web=None, ctl=None,
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        root=types.SimpleNamespace(attributes=lambda *_a, **_k: None),
        _apply_ports=lambda: None,
        _apply_web=lambda: None,
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f),
        _load_songs=lambda: None)
    assert sg.App._settings_apply_web(
        fake, {"launchAppsOnStart": False}) is None
    assert fake.launch_apps is False and disk["launchAppsOnStart"] is False
    assert disk["exitCloseApps"] is False
    assert disk["obs"]["projectorMonitor"] == "DP-1"   # 其余键零波及
    # 三重门：ctl 缺席=False（构造前无 OBS 连接循环可影响）
    assert sg.App._obs_autostart_effective(fake) is False


def test_settings_partial_payload_no_wipe(monkeypatch):
    """B1：VJ 页只发 obs 节 → 其余内存/磁盘字段逐项不变；设置页全量
    载荷才更新对应字段（在场检测）。"""
    disk = {"topMost": True,
    "exitCloseApps": False,
            "vjPortHint": "VJ1", "kbPortHint": "KB1", "clockPortHint": "CK1",
            "obs": {"projectorMonitor": "DP-1", "vjMute": True,
                    "videoRoot": "D:/v", "mediaInput": "Old"},
            "webRemote": dict(web_remote.DEFAULT_WEB_REMOTE)}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    calls = []
    fake = types.SimpleNamespace(
        vj_hint="VJ1", kb_hint="KB1", clock_hint="CK1",
        top_most=True,
        switch_confirm=True, exit_close_apps=False,
        daw="cubase",
        ccfg={"projectsRoot": "C:/x", "dawExe": "e"},
        web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE), web=None, ctl=None,
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        root=types.SimpleNamespace(attributes=lambda *_a, **_k: None),
        _apply_ports=lambda: calls.append("ports"),
        _apply_web=lambda: calls.append("web"),
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f),
        _load_songs=lambda: None)
    # VJ 页载荷：只有 obs 节
    assert sg.App._settings_apply_web(fake, {
        "obs": {"mediaInput": "Media34", "vjMute": False,
                "projectorMonitor": "DP-2"}}) is None
    assert (fake.vj_hint, fake.kb_hint, fake.clock_hint) == \
        ("VJ1", "KB1", "CK1")
    assert fake.top_most is True and fake.exit_close_apps is False
    assert disk["obs"] == {"projectorMonitor": "DP-2", "vjMute": False,
                           "videoRoot": "D:/v", "mediaInput": "Media34"}
    assert disk["vjPortHint"] == "VJ1" and disk["kbPortHint"] == "KB1"
    assert disk["clockPortHint"] == "CK1"
    assert disk["webRemote"]["enabled"] is False
    assert calls == []                       # 端口/遥控未动：不触发热切换
    # 设置页全量载荷：web.enabled 翻转 → 热应用触发、磁盘跟随
    disk["webRemote"]["ip"] = "192.168.1.9"
    fake.web = types.SimpleNamespace(
        registry=types.SimpleNamespace(snapshot=lambda: []))
    assert sg.App._settings_apply_web(fake, {
        "clockHint": "CK1", "vjHint": "VJ1", "kbHint": "KB1",
        "topMost": True,
"exitCloseApps": False,
        "projectsRoot": "C:/x", "dawExe": "e",
        "web": {"enabled": True, "serverPort": 8765, "appPort": 8767,
                "taskerPort": 8766, "midiIn": "", "mode": "lan",
                "ip": "192.168.1.9"}}) is None
    assert fake.web_cfg["enabled"] is True
    assert disk["webRemote"]["enabled"] is True
    assert calls == ["web"]


def test_score_payload_reserved_from_runtime(monkeypatch):
    """设置页载荷带启动音符撞号集（前端标红与后端校验同源）。"""
    monkeypatch.setattr(sg, "_load_config", lambda: {"scoreServer": {}})
    ss = types.SimpleNamespace(note=50, bars=2, last=None,
                               reserved={48, 49} | set(range(72, 82)))
    out = sg._score_payload(types.SimpleNamespace(score_server=ss))
    assert out["note"] == 50 and 50 not in out["reserved"]
    assert 72 in out["reserved"] and 84 not in out["reserved"]


def test_settings_score_roundtrip(monkeypatch):
    """谱面服务器设置往返：非法地址/撞翻谱音符就地拒绝（不落盘不热应用）；
    合法载荷整段落盘并触发热应用；缺席键不动已存段。"""
    disk = {"scoreServer": {"enabled": True, "url": "http://old:1",
                            "token": "t0", "note": 50, "bars": 2}}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    calls = []
    fake = types.SimpleNamespace(
        vj_hint="", kb_hint="", clock_hint="", top_most=True,
        exit_close_apps=False, launch_apps=True, daw="cubase",
        ccfg={"projectsRoot": "C:/x"}, web=None, ctl=None, cur=None,
        pl_keys=[], web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE,
                                 midiIn="Score Automation"),
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        # 保留集=翻谱口消费者（翻页命令 + 设备槽位 72-81）
        score_server=types.SimpleNamespace(
            reserved={48, 49} | set(range(72, 82))),
        _apply_ports=lambda: calls.append("ports"),
        _apply_web=lambda: calls.append("web"),
        _apply_score=lambda: calls.append("score"),
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f))
    # 非法地址：拒绝，磁盘不动
    err = sg.App._settings_apply_web(fake, {"score": {
        "enabled": True, "url": "192.168.1.20:8765", "note": 50, "bars": 2}})
    assert err and "地址无效" in err
    assert disk["scoreServer"]["url"] == "http://old:1"
    assert calls == []
    # 撞翻谱音符（49=翻页）：拒绝
    err = sg.App._settings_apply_web(fake, {"score": {
        "enabled": True, "url": "http://h:1", "note": 49, "bars": 2}})
    assert err and "冲突" in err
    assert calls == []
    # 未选翻谱端口：启动音符无处到达，拒绝（不落盘不热应用）
    fake.web_cfg["midiIn"] = ""
    err = sg.App._settings_apply_web(fake, {"score": {
        "enabled": True, "url": "http://h:1", "note": 50, "bars": 2}})
    assert err and "翻谱端口" in err
    assert calls == []
    fake.web_cfg["midiIn"] = "Score Automation"
    # 合法：整段落盘 + 热应用
    assert sg.App._settings_apply_web(fake, {"score": {
        "enabled": True, "url": " http://192.168.1.20:8765 ",
        "token": "tok", "note": "52", "bars": "1"}}) is None
    assert disk["scoreServer"] == {"enabled": True,
                                   "url": "http://192.168.1.20:8765",
                                   "token": "tok", "note": 52, "bars": 1}
    assert calls == ["score"]
    # 缺席 score 键（其它页/旧前端载荷）：已存段不动
    assert sg.App._settings_apply_web(fake, {"topMost": True}) is None
    assert disk["scoreServer"]["note"] == 52


def test_rejected_score_save_leaves_web_cfg_untouched(monkeypatch):
    """谱面服务器校验驳回时不得留下半截运行时写入：此前 web_cfg 在
    校验之前就 update 了——用户改好 URL 再存时 web_changed 已变 false，
    新端口/翻谱口只落盘不热应用；点遥控启用钮更会把被驳回的 web 配置
    直接应用并落盘。"""
    disk = {"scoreServer": {"enabled": True, "url": "http://old:1",
                            "token": "t0", "note": 50, "bars": 2}}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    calls = []
    before = dict(web_remote.DEFAULT_WEB_REMOTE)
    fake = types.SimpleNamespace(
        vj_hint="", kb_hint="", clock_hint="", top_most=True,
        exit_close_apps=False, launch_apps=True, daw="cubase",
        ccfg={"projectsRoot": "C:/x"}, web=None, ctl=None, cur=None,
        pl_keys=[], web_cfg=dict(before),
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        # 保留集=翻谱口消费者（翻页命令 + 设备槽位 72-81）
        score_server=types.SimpleNamespace(
            reserved={48, 49} | set(range(72, 82))),
        _apply_ports=lambda: calls.append("ports"),
        _apply_web=lambda: calls.append("web"),
        _apply_score=lambda: calls.append("score"),
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f))
    err = sg.App._settings_apply_web(fake, {
        "web": {"serverPort": 9005, "midiIn": "loopMIDI Port",
                "mode": "lan"},
        "score": {"enabled": True, "url": "192.168.1.20:8765",
                  "note": 50, "bars": 2}})
    assert err and "地址无效" in err
    assert fake.web_cfg == before          # 驳回=运行时零写入
    assert disk["scoreServer"]["url"] == "http://old:1"
    assert calls == []
    # 改好地址重存：web 改动仍被识别并热应用（不是静默落盘不生效）
    assert sg.App._settings_apply_web(fake, {
        "web": {"serverPort": 9005, "midiIn": "loopMIDI Port",
                "mode": "lan"},
        "score": {"enabled": True, "url": "http://192.168.1.20:8765",
                  "note": 50, "bars": 2}}) is None
    assert "web" in calls and "score" in calls
    assert fake.web_cfg["serverPort"] == 9005


def test_score_payload_reads_runtime(monkeypatch):
    """设置页载荷：URL/令牌取落盘值，音符/小节取运行态，last 直通。"""
    monkeypatch.setattr(sg, "_load_config", lambda: {"scoreServer": {
        "enabled": True, "url": "http://h:1", "token": "t",
        "note": 50, "bars": 2}})
    ss = types.SimpleNamespace(note=52, bars=1, active=True,
                               last={"ok": True, "msg": "m"})
    app = types.SimpleNamespace(score_server=ss)
    d = sg._score_payload(app)
    assert (d["url"], d["token"], d["note"], d["bars"]) == \
        ("http://h:1", "t", 52, 1)
    assert d["last"]["msg"] == "m"
    assert "active" not in d            # 前端无消费者的死载荷已删
    # 手改坏段（非 dict）：回落默认值不炸
    monkeypatch.setattr(sg, "_load_config",
                        lambda: {"scoreServer": "bogus"})
    app = types.SimpleNamespace(score_server=None)
    d = sg._score_payload(app)
    assert d["enabled"] is False and d["note"] == 50 and d["bars"] == 2


def test_design_tokens_shared_values():
    """移动页内嵌 CSS 与桌面 app.css 共享 token 同值：三端同一设计语言是
    手工同步约定，必须有硬校验（5 个 token 桌面侧已改名，按别名映射）。"""
    import re
    root = pathlib.Path(__file__).resolve().parents[1]
    desktop = (root / "webapp" / "app.css").read_text(encoding="utf-8")
    md = re.search(r":root\s*\{(.*?)\}", desktop, re.S)
    d_tokens = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", md.group(1)))
    src = (root / "web_remote.py").read_text(encoding="utf-8")
    mm = re.search(r":root\{(.*?)\}", src, re.S)   # 首块=移动/APP 页；
    m_tokens = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", mm.group(1)))
    alias = {"--bg": "--sur-0", "--panel": "--sur-1", "--panel2": "--sur-2",
             "--mut": "--dim", "--acc": "--accent"}
    assert m_tokens, "移动端 token 块解析失败"
    for name, value in m_tokens.items():
        dname = alias.get(name, name)
        assert dname in d_tokens, "桌面缺 token：%s（别名 %s）" % (name, dname)
        assert d_tokens[dname].strip() == value.strip(), \
            "token 漂移：移动 %s=%s vs 桌面 %s=%s" % (
                name, value, dname, d_tokens[dname])


def test_daw_setting_persist(monkeypatch):
    """daw 在场检测：白名单值落盘，非法值忽略，缺席键零波及（其它设置
    不被底座切换跨页静默清空）。dawSettings 按底座子段落盘：root/exe 落
    payload 所选底座，旧平铺键收编进活跃底座子段后清除。"""
    disk = {"daw": "cubase",
            "dawSettings": {"projectsRoot": "C:/cb", "dawExe": "C:/cb.exe"},
            "launchAppsOnStart": True,
            "obs": {"projectorMonitor": "DP-1", "vjMute": True}}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    rescans = []
    fake = types.SimpleNamespace(
        vj_hint="VJ1", kb_hint="CK1", clock_hint="CK1",
        top_most=True,
        switch_confirm=True, exit_close_apps=False, launch_apps=True,
        _obs_autostart_cfg=True, daw="cubase",
        ccfg={"projectsRoot": "C:/cb", "dawExe": "C:/cb.exe"},
        web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE), web=None, ctl=None,
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        root=types.SimpleNamespace(attributes=lambda *_a, **_k: None),
        _apply_ports=lambda: None,
        _apply_web=lambda: None,
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f),
        _load_songs=lambda: rescans.append(1))
    # 切底座+目标底座路径：落 studioone 子段；cubase 平铺收编进子段
    assert sg.App._settings_apply_web(
        fake, {"daw": "studioone", "projectsRoot": "D:/songs",
               "dawExe": "D:/S1.exe"}) is None
    assert disk["daw"] == "studioone"
    ds = disk["dawSettings"]
    assert set(ds) == {"cubase", "studioone"}          # 平铺键已清
    # 路径「/」归一成本机反斜杠（POST 落库与 daw_settings 读出同一口径）
    assert ds["cubase"] == {"projectsRoot": "C:\\cb", "dawExe": "C:\\cb.exe"}
    assert ds["studioone"]["projectsRoot"] == "D:\\songs"
    assert ds["studioone"]["dawExe"] == "D:\\S1.exe"
    # 归属≠生效底座：运行态 ccfg/重扫不动（重启后按新底座起）
    assert fake.ccfg["projectsRoot"] == "C:/cb"
    assert rescans == []
    # 非法值静默忽略
    assert sg.App._settings_apply_web(fake, {"daw": "foobar"}) is None
    assert disk["daw"] == "studioone"
    # 缺席键不动现有底座（与既有设置同包保存互不 wipe）
    assert sg.App._settings_apply_web(
        fake, {"launchAppsOnStart": False}) is None
    assert disk["daw"] == "studioone" and disk["launchAppsOnStart"] is False


def test_settings_get_web_daw_fields(monkeypatch):
    """/settings GET 底座键：daw=落盘值优先（回填防刷回），dawActive=生效值
    （提示重启），root/exe 顶层键随落盘底座走（表单所显），dawSettings=两
    底座各自记忆（前端联动换显）；平铺旧键只迁给活跃底座不外溢。"""
    fake = types.SimpleNamespace(
        clock_hint="", vj_hint="", kb_hint="", watch=None,
        top_most=False, switch_confirm=True,
        exit_close_apps=False, launch_apps=True,
        ccfg={"projectsRoot": "S:/songs", "dawExe": "S:/so.exe"},
        daw="studioone",
        _web_status={}, _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f))
    # 落盘=cubase（待重启切换），平铺 cubase 路径待收编
    monkeypatch.setattr(sg, "_load_config", lambda: {
        "daw": "cubase",
        "dawSettings": {"projectsRoot": "C:/cb", "dawExe": "C:/cb.exe"}})
    monkeypatch.setattr(sg, "list_screens", lambda: [])
    monkeypatch.setattr(sg.mb, "_in_devices", lambda: [])
    d = sg.App._settings_get_web(fake)
    assert d["daw"] == "cubase"           # 落盘值优先（回填用）
    assert d["dawActive"] == "studioone"  # 生效值（重启生效语义）
    assert d["projectsRoot"] == "C:\\cb"  # 表单随落盘底座（非生效 ccfg）
    assert d["dawSettings"]["cubase"] == {"projectsRoot": "C:\\cb",
                                          "dawExe": "C:\\cb.exe"}
    # 平铺 cubase 键不外溢：studioone 记忆=本底座默认
    assert d["dawSettings"]["studioone"]["projectsRoot"] == \
        sg.DAW_DEFAULTS["studioone"]["root"]


def test_daw_settings_branches():
    """daw_settings 兼容层分支：子段缺 dawExe 键落默认、子段 None 按缺失、
    畸形旧 cubase 段（非 dict）不崩。"""
    s = sg.daw_settings({"dawSettings": {"cubase": {"projectsRoot": "P"}}},
                        "cubase")
    assert s["projectsRoot"] == "P"
    assert s["dawExe"] == sg.DAW_DEFAULTS["cubase"]["exe"]
    s = sg.daw_settings({"dawSettings": {"cubase": None}}, "cubase")
    assert s == {"dawExe": sg.DAW_DEFAULTS["cubase"]["exe"],
                 "projectsRoot": sg.DAW_DEFAULTS["cubase"]["root"]}
    s = sg.daw_settings({"cubase": "bogus", "daw": "cubase"}, "cubase")
    assert s["projectsRoot"] == sg.DAW_DEFAULTS["cubase"]["root"]


def test_wait_parent_process():
    """_wait_parent：pid=0（OpenProcess 必败）秒回；真子进程存活期阻塞、
    退出后放行（等进程而非互斥体——mutex 无人持有时 wait 立即成功）。"""
    import subprocess as _sp
    import sys as _sys
    sg._wait_parent(0)                    # 前任已退态：立即返回
    p = _sp.Popen([_sys.executable, "-c", "import time; time.sleep(1.2)"])
    done = []
    import threading as _th
    t = _th.Thread(target=lambda: (sg._wait_parent(p.pid), done.append(1)),
                   daemon=True)
    t.start()
    time.sleep(0.4)
    assert done == []                     # 前任存活=阻塞中
    p.wait()
    t.join(2)
    assert done == [1]                    # 前任退出=放行


def test_webui_window_size_argv():
    """webui 宽高解析：旗标跳过（底座重启继任 --wait-parent 不吃成宽高——
    曾 int(pid) 启动即崩/窗口宽=PID）。"""
    try:
        import webui
    except ImportError:                   # CI 无 pywebview 时跳过
        import pytest
        pytest.skip("pywebview 未安装")
    assert webui._window_size(["--wait-parent"]) == (1280, 800)
    assert webui._window_size(["1440", "900"]) == (1440, 900)
    assert webui._window_size([]) == (1280, 800)


def test_settings_port_conflict_web(monkeypatch):
    """web 保存路径端口互异：serverPort 改成与 appPort 同值就地拒绝
    （SO_REUSEADDR 下两服务会双绑随机接客）；不涉端口的部分载荷不触发。"""
    fake = types.SimpleNamespace(
        web_cfg={"serverPort": 8765, "appPort": 8767, "enabled": True})
    err = sg.App._settings_apply_web(
        fake, {"web": {"serverPort": 8767}})
    assert err == "网页端口与 APP 端口不能相同"
    err = sg.App._settings_apply_web(
        fake, {"web": {"appPort": 8765}})
    assert err == "网页端口与 APP 端口不能相同"
    # 不动端口的载荷不触发校验，正常走完链（持久化打桩，fake 备齐后续
    # 链所需——同 test_settings_partial_payload_no_wipe 手法）
    disk = {"dawSettings": {}, "webRemote": dict(web_remote.DEFAULT_WEB_REMOTE)}
    monkeypatch.setattr(sg, "_load_config", lambda: json.loads(
        json.dumps(disk)))
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    fake2 = types.SimpleNamespace(
        daw="cubase", ccfg={"projectsRoot": "C:/x"},
        vj_hint="V1", kb_hint="K1", clock_hint="C1", _clock_changed=False,
        web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE),
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f),
        _apply_web=lambda: None, q=_Q())
    assert sg.App._settings_apply_web(fake2, {"web": {"midiIn": "X"}}) is None
    assert disk["webRemote"]["midiIn"] == "X"


class _PlApp:
    """_pl_export/_import_web 单测宿主：只备方法触及的属性，filedialog
    monkeypatch 掉（不启 Tk）。"""

    def __init__(self):
        self.q = _Q()
        self.daw = "cubase"
        self.pl_keys = ["A/歌一", "pt:A/歌一#1", "B/歌二"]
        self.durations = {"A/歌一": 120.0, "B/歌二": 90.0}
        self.dur_src = {"A/歌一": "manual"}
        self.end_beh = {}
        self.cur = 1
        self.persists = 0
        fake = _FakeWebApp()
        self.by_key, self.points = fake.by_key, fake.points
        self._resolve_entry = fake._resolve_entry

    def _persist(self):
        self.persists += 1


def test_pl_export_and_import_roundtrip(tmp_path, monkeypatch):
    """/plexport /plimport：导出→导入内容往返一致；坏文件/全失效不动现列表；
    失效条目跳过并逐条报告。"""
    out = tmp_path / "歌单.cubesetlist.json"
    monkeypatch.setattr(sg.filedialog, "asksaveasfilename",
                        lambda **kw: str(out))
    a = _PlApp()
    a.end_beh = ["stop", "", "next"]
    a.durations["D/歌四"] = 55.0                # 非歌单条目：不得外带
    r = sg.App._pl_export_web(a)
    assert r == {"ok": True, "count": 3}
    data = json.loads(out.read_text(encoding="utf-8"))
    assert data["version"] == 1 and data["playlist"] == a.pl_keys
    assert data["daw"] == "cubase"              # 底座标记随文件携带
    assert data["durations"]["A/歌一"] == 120.0
    assert "D/歌四" not in data["durations"]    # 只记歌单条目信息
    assert data["endBeh"] == ["stop", "", "next"]   # 行为逐位随歌单携带

    # 导入到新宿主（不含 pt:B/歌二#9 与 C/不存在 两条毒键；A/歌一 已启用
    # 定位点，用 pt 键导入——裸键属混合态被跳过）；行为表随 playlist 逐位
    # 对齐重写（C 的 next 随失效位落空）
    data["playlist"] = ["B/歌二", "C/不存在", "pt:B/歌二#9", "pt:A/歌一#1"]
    data["endBeh"] = ["", "next", "", "stop"]
    bad = tmp_path / "bad.cubesetlist.json"
    bad.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename", lambda **kw: str(bad))
    b = _PlApp()
    b.end_beh = ["", "playnext", ""]            # 本机旧行为将被整表替换
    b.durations["D/歌四"] = 55.0                # 未进本次歌单的库内缓存
    r = sg.App._pl_import_web(b)
    assert r["ok"] is True and r["loaded"] == 2
    assert b.pl_keys == ["B/歌二", "pt:A/歌一#1"] and b.cur is None
    assert b.persists == 1 and len(r["skipped"]) == 2
    assert b.durations["B/歌二"] == 90.0 and b.dur_src["A/歌一"] == "manual"
    assert b.durations["D/歌四"] == 55.0        # 未进歌单的库内歌时长不裁剪
    # 行为逐位替换：本机旧行为不保留（行为绑定条目随歌单走）
    assert b.end_beh == ["", "stop"]

    # 用户取消：canceled、零副作用
    monkeypatch.setattr(sg.filedialog, "askopenfilename", lambda **kw: "")
    assert sg.App._pl_import_web(b) == {"canceled": True}
    assert b.pl_keys == ["B/歌二", "pt:A/歌一#1"] and b.persists == 1

    # 坏文件：现列表原封不动
    junk = tmp_path / "junk.json"
    junk.write_text("not json", encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename", lambda **kw: str(junk))
    assert "歌单文件无效" in sg.App._pl_import_web(b)["error"]
    (tmp_path / "nv.json").write_text(json.dumps({"playlist": ["B/歌二"]}),
                                      encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "nv.json"))
    assert "歌单文件无效" in sg.App._pl_import_web(b)["error"]

    # 全失效：拒绝导入，现列表不动
    dead = tmp_path / "dead.json"
    dead.write_text(json.dumps({"version": 1, "playlist": ["C/缺"]},
                               ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename", lambda **kw: str(dead))
    assert "全部失效" in sg.App._pl_import_web(b)["error"]
    assert b.pl_keys == ["B/歌二", "pt:A/歌一#1"] and b.persists == 1

    # endBeh 段校验（独立宿主：不扰动上面 b 的取消/坏文件断言）：
    # 非法值拒绝、null 视同缺省
    data["playlist"] = ["B/歌二"]
    data["endBeh"] = {"B/歌二": "hax"}
    (tmp_path / "badbeh.json").write_text(json.dumps(data, ensure_ascii=False),
                                          encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "badbeh.json"))
    assert "endBeh 段含非法值" in sg.App._pl_import_web(_PlApp())["error"]
    data["endBeh"] = None
    (tmp_path / "nullbeh.json").write_text(json.dumps(data, ensure_ascii=False),
                                           encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "nullbeh.json"))
    assert sg.App._pl_import_web(_PlApp())["ok"] is True

    # 重复键保首现（与消费端 index(key) 取首现一致）；已启用歌的裸条目
    # =混合态，跳过并逐条报告
    data["playlist"] = ["B/歌二", "B/歌二", "A/歌一"]
    data["endBeh"] = ["stop", "", "delay:5"]
    (tmp_path / "dup.json").write_text(json.dumps(data, ensure_ascii=False),
                                       encoding="utf-8")
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "dup.json"))
    c = _PlApp()
    r = sg.App._pl_import_web(c)
    assert r["ok"] is True and r["loaded"] == 1
    assert c.pl_keys == ["B/歌二"] and c.end_beh == ["stop"]   # 首现位的值
    msgs = "；".join(r["skipped"])
    assert "重复条目，保留首个" in msgs and "已启用定位点：整曲条目不支持" in msgs


def test_plimport_daw_gate(tmp_path, monkeypatch):
    """/plimport 底座门：异底座文件拒收并报准原因（异底座条目在本机库
    必死，不落「全部失效」误导）；未知底座名同样拒收；同底座与缺标记
    （旧版文件）放行。"""
    a = _PlApp()
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "x.json"))

    def feed(obj):
        (tmp_path / "x.json").write_text(
            json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return sg.App._pl_import_web(a)

    base = {"version": 1, "playlist": ["B/歌二"],
            "durations": {"B/歌二": 90.0}, "durSrc": {}}
    # 异底座：拒收报准双方底座名，现列表零副作用
    r = feed(dict(base, daw="studioone"))
    assert "底座不匹配" in r["error"]
    assert "Studio One" in r["error"] and "Cubase" in r["error"]
    assert a.pl_keys == ["A/歌一", "pt:A/歌一#1", "B/歌二"] and a.persists == 0
    # 手改文件填未知底座名：同样拒收，原文报出
    r = feed(dict(base, daw="foobar"))
    assert "底座不匹配" in r["error"] and "foobar" in r["error"]
    # 同底座放行；大小写/尾空白变体归一后放行；缺标记=旧版文件通配放行
    # （条目用未启用定位点的裸键——已启用歌的裸键按混合态跳过）
    r = feed(dict(base, daw="cubase"))
    assert r["ok"] is True and r["loaded"] == 1
    assert a.pl_keys == ["B/歌二"] and a.persists == 1
    a = _PlApp()
    assert feed(dict(base, daw="Cubase "))["ok"] is True
    a = _PlApp()
    assert feed({"version": 1, "playlist": ["B/歌二"]})["ok"] is True
    assert a.pl_keys == ["B/歌二"]


def test_load_playlist_daw_discard(tmp_path, monkeypatch):
    """playlist.json 底座标记：异底座整包静默丢弃（底座切换重启生效，
    重启后首次装载即弃旧；durations/durSrc 一并弃）；缺标记=旧文件通配。"""
    f = tmp_path / "playlist.json"
    monkeypatch.setattr(sg, "PLAYLIST_PATH", f)

    def write(daw):
        data = {"playlist": ["A/歌一"], "durations": {"A/歌一": 120.0}}
        if daw:
            data["daw"] = daw
        f.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    write("cubase")
    assert sg._load_playlist("studioone")["playlist"] == []      # 异底座丢弃
    pl = sg._load_playlist("cubase")
    assert pl["playlist"] == ["A/歌一"] and pl["durations"] == {"A/歌一": 120.0}
    assert sg._load_playlist()["playlist"] == ["A/歌一"]   # 无参=通配（旧测试口径）
    write("Cubase ")            # 大小写/尾空白变体：归一后不误触也不漏弃
    assert sg._load_playlist("studioone")["playlist"] == []
    assert sg._load_playlist("cubase")["playlist"] == ["A/歌一"]
    write("")                                              # 旧版文件无标记
    assert sg._load_playlist("studioone")["playlist"] == ["A/歌一"]
    write("cubase")
    assert sg._load_playlist("studioone") == {
        "playlist": [], "durations": {}, "endBeh": [], "durSrc": {},
        "daw": "cubase", "discarded": True}   # 丢弃包连缓存一并弃，存 daw+discarded
    # 毒化形状（合法 JSON 但类型不对）降级为空，不炸启动
    for shape in ({"playlist": 5, "daw": "cubase"}, {"durations": 5},
                  {"durSrc": [1]}, []):
        f.write_text(json.dumps(shape), encoding="utf-8")
        assert sg._load_playlist("cubase")["playlist"] == []
    # 写→读闭环：save_playlist 落 daw 标记，读侧据此丢弃
    monkeypatch.setattr(sg, "_HERE", tmp_path)   # _atomic_write 越界校验基点
    monkeypatch.setattr(sg, "_PLAYLIST_BAKS",
                        (tmp_path / "a.bak", tmp_path / "b.bak"))  # 备份链隔离
    sg.save_playlist(["A/歌一"], {"A/歌一": 30.0}, {}, [], daw="studioone")
    assert json.loads(f.read_text(encoding="utf-8"))["daw"] == "studioone"
    assert sg._load_playlist("cubase")["playlist"] == []
    assert sg._load_playlist("studioone")["playlist"] == ["A/歌一"]


def test_plexport_plimport_endpoints():
    """/plexport /plimport：主线程结果回传。"""
    app = _FakeWebApp()
    app._pl_export_web = lambda: {"ok": True, "count": 2}
    app._pl_import_web = lambda: {"error": "歌单文件无效：X"}
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/plexport", {}) == {"ok": True, "count": 2}
        assert "歌单文件无效" in _post(port, "/plimport", {})["error"]
    finally:
        srv.shutdown()


def test_pl_import_poison_and_empty(tmp_path, monkeypatch):
    """P1/P2 回归：毒 durations 类型/顶层数组/空歌单/全失效不动现列表。"""
    a = _PlApp()
    monkeypatch.setattr(sg.filedialog, "askopenfilename",
                        lambda **kw: str(tmp_path / "x.json"))

    def feed(obj):
        (tmp_path / "x.json").write_text(
            json.dumps(obj, ensure_ascii=False), encoding="utf-8")
        return sg.App._pl_import_web(a)

    # durations 是 list：校验先行，现列表原封不动（P1 曾是半套用崩溃）
    assert "歌单文件无效" in feed({"version": 1, "playlist": ["A/歌一"],
                                   "durations": [1, 2]})["error"]
    assert a.pl_keys == ["A/歌一", "pt:A/歌一#1", "B/歌二"] and a.persists == 0
    # 顶层 JSON 是数组
    assert "歌单文件无效" in feed([1, 2])["error"]
    # durSrc 非 dict 同门
    assert "歌单文件无效" in feed({"version": 1, "playlist": [],
                                  "durSrc": None})["error"]
    # 空歌单=合法清空（与导出端对称）
    r = feed({"version": 1, "playlist": [], "durations": {},
              "durSrc": {}})
    assert r == {"ok": True, "loaded": 0, "skipped": []}
    assert a.pl_keys == [] and a.cur is None and a.persists == 1
    # 全库时长缓存不随清空裁剪（素材库列三态着色数据面）
    assert a.durations == {"A/歌一": 120.0, "B/歌二": 90.0}
    # 全失效：拒绝且不动（此刻现列表已空，换回非空再验）
    a.pl_keys, a.persists = ["B/歌二"], 0
    assert "全部失效" in feed({"version": 1, "playlist": ["C/缺"]})["error"]
    assert a.pl_keys == ["B/歌二"] and a.persists == 0


def test_plimport_missing_method_rejected():
    """/plimport 宿主缺方法拒绝（与 /plexport 同门）。"""
    app = _FakeWebApp()
    app._pl_import_web = lambda: {"ok": True, "loaded": 0, "skipped": []}
    srv = web_remote.WebServer(("127.0.0.1", 0), app, None,
                               lambda: 0, page="")
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.2}, daemon=True).start()
    threading.Thread(target=_drain, args=(app,), daemon=True).start()
    try:
        assert _post(port, "/plimport", {})["ok"] is True
        del app._pl_import_web
        code, body = _req("POST", port, "/plimport", {})
        assert code == 403 and "导入" in body["error"]
    finally:
        srv.shutdown()


def test_heal_reopens_goto_out_for_both_daws():
    """定位输出口自愈双底座：_goto_send 发送失败对两底座统一弃口，
    自愈轮只补 Cubase 会让 S1 弃口后永不重开（复查缺口 #3）。"""
    for name in ("cubase", "studioone"):
        calls = []
        app = types.SimpleNamespace(
            _startup_done=True, port=None, ctl=None, sync=None,
            watch=None, clock_port=None, clock_hint="Clock",
            vj_hint="", kb_port=None, kb_hint="", switcher=None,
            web=None, mmc_out=None, facts={"name": name, "via_mr": True},
            q=_Q(), _open_mmc_out=lambda quiet=False: calls.append(quiet))
        sg.App._heal_link_ports(app)
        assert calls == [True], name


def test_goto_ack_hint_per_daw():
    """GOTO 无回执告警文案分底座：S1 走 MTC 全帧，不得误导去勾
    MMC Slave（复查缺口 #3）。"""
    for name, want, unwanted in (
            ("cubase", "MMC Slave", "时间码源"),
            ("studioone", "时间码源", "MMC Slave")):
        q = _Q()
        mtc = types.SimpleNamespace(qf_seen=True, position=lambda: 5.0)
        app = types.SimpleNamespace(
            _goto_ack=(5.0, time.time() - 2.0, "歌一"),
            mtc=mtc, facts={"name": name}, q=q)
        sg.App._check_goto_ack(app)
        assert len(q._l) == 1 and want in q._l[0] and unwanted not in q._l[0]


def test_apply_obs_rename_converges_state():
    """媒体源改名 retire 成功=旧源删、新源空文件画面归黑：状态面必须
    收敛 stopped，不得滞留 playing（复审 retire 缺口）；retire 失败
    （未连接跳过）画面未动不收敛。"""
    class _Ctl:
        def __init__(self, ok):
            self.cfg = {"mediaInput": "旧名"}
            self.ok = ok
        def retire_names(self, old):
            return self.ok

    class _Sync:
        def __init__(self):
            self.blacks = 0
        def blackout(self):
            self.blacks += 1
        def converge_stopped(self):
            self.blacks += 1

    for ok, want in ((True, 1), (False, 0)):
        sync = _Sync()
        app = types.SimpleNamespace(
            ctl=_Ctl(ok), sync=sync, _obs_apply_lock=threading.Lock(),
            q=_Q())
        sg.App._apply_obs_web(app, None, "新名", None, None)
        assert sync.blacks == want


def test_failed_save_rolls_back_web_cfg(monkeypatch):
    """落盘失败必须回滚运行时 web 配置：否则同一表单重试时 web_changed
    已为 false，_apply_web 不再跑——磁盘/表单是新端口，运行时仍旧口
    （score-only 下 sync_midi 继续开旧口，新口永远不出声；复审 P2）。"""
    disk = {"scoreServer": {"enabled": True, "url": "http://old:1",
                            "token": "t0", "note": 50, "bars": 2}}
    monkeypatch.setattr(sg, "_load_config",
                        lambda: json.loads(json.dumps(disk)))
    calls = []
    fake = types.SimpleNamespace(
        vj_hint="", kb_hint="", clock_hint="", top_most=True,
        exit_close_apps=False, launch_apps=True, daw="cubase",
        ccfg={"projectsRoot": "C:/x"}, web=None, ctl=None, cur=None,
        pl_keys=[], web_cfg=dict(web_remote.DEFAULT_WEB_REMOTE,
                                 midiIn="Score Automation"),
        _obs_apply_lock=threading.Lock(), _clock_changed=False, q=_Q(),
        score_server=types.SimpleNamespace(
            reserved={48, 49} | set(range(72, 82))),
        _apply_ports=lambda: calls.append("ports"),
        _apply_web=lambda: calls.append("web"),
        _apply_score=lambda: calls.append("score"),
        _web_config_payload=lambda **f: dict(
            web_remote.DEFAULT_WEB_REMOTE, **f))

    def boom(cfg):
        raise OSError("disk full")

    monkeypatch.setattr(sg, "_save_config", boom)
    err = sg.App._settings_apply_web(fake, {"web": {"midiIn": "NewPort"}})
    assert err and "disk full" in err
    assert fake.web_cfg["midiIn"] == "Score Automation"    # 运行时回滚
    assert calls == []
    # 重试成功：新端口仍被识别为变更并热应用
    monkeypatch.setattr(sg, "_save_config",
                        lambda cfg: disk.clear() or disk.update(cfg))
    assert sg.App._settings_apply_web(
        fake, {"web": {"midiIn": "NewPort"}}) is None
    assert fake.web_cfg["midiIn"] == "NewPort"
    assert "web" in calls
