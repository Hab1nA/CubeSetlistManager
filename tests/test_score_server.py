# -*- coding: utf-8 -*-
"""score_server（谱面服务器启动信号）离线测试。

score_server 只用标准库，任何平台可跑；最后一条经 web_remote 的 MIDI 分流
需要 Windows（winmm），非 Windows 自动 skip。
"""
import http.server
import queue
import threading
import time

import pytest

import score_server as ss


class _Fake(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.got.put((self.path, self.headers.get("X-Room-Token"),
                             time.monotonic()))
        code = self.server.code
        self.send_response(code)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"{}")

    def log_message(self, *a):
        pass


@pytest.fixture
def fake():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Fake)
    srv.got = queue.Queue()
    srv.code = 200
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()
    srv.server_close()


def _make(srv, **over):
    cfg = {"enabled": True, "url": "http://127.0.0.1:%d" % srv.server_port,
           "token": "tok"}
    cfg.update(over)
    logs = queue.Queue()
    return ss.ScoreServer(cfg, logs.put), logs


def test_parse_url():
    assert ss.parse_url("http://192.168.1.20:8765") == ("192.168.1.20", 8765, "")
    assert ss.parse_url(" http://h:1/x/ ") == ("h", 1, "/x")
    for bad in ("", "192.168.1.20:8765", "https://h:1", "http://"):
        with pytest.raises(ValueError):
            ss.parse_url(bad)


def test_build_path_encodes_song():
    p = ss.build_path("", "cue", "一体 いつから", 2)
    assert p.startswith("/api/room/cue?bars=2&song=")
    assert " " not in p
    assert ss.build_path("", "cue", None, 0) == "/api/room/cue?bars=0"


def test_disabled_or_bad_url_consumes_nothing():
    logs = queue.Queue()
    off = ss.ScoreServer({"enabled": False, "url": "http://h:1"}, logs.put)
    assert not off.active and not off.on_note(50)
    bad = ss.ScoreServer({"enabled": True, "url": "h:1"}, logs.put)
    assert not bad.active and not bad.on_note(50)
    assert "未启用" in logs.get_nowait()


def test_cue_note_sends_cue_with_song_and_token(fake):
    s, logs = _make(fake, bars=2)
    s.preload("一体いつから")
    path, tok, _ = fake.got.get(timeout=2)
    assert path.startswith("/api/room/song?song=") and tok == "tok"
    assert not s.on_note(49)            # 翻谱音符不归这里
    t0 = time.monotonic()
    assert s.on_note(50)
    path, tok, t1 = fake.got.get(timeout=2)
    assert path.startswith("/api/room/cue?bars=2&song=")
    assert tok == "tok"
    assert t1 - t0 < 0.5                # 不进 100ms 组合窗口（余量防 CI 抽动）
    msgs = [logs.get(timeout=2) for _ in range(2)]
    assert "预载" in msgs[0] and "已送达" in msgs[1]


def test_stale_preload_dropped(fake):
    """快速连切：旧预载不得晚于 cue 到达（worker 串行可卡 2s 超时，cue 走
    独立线程抢跑）——被更新的预载取代的 song 作业直接丢弃。"""
    s, _logs = _make(fake)
    s.preload("A")
    s.preload("B")                     # A 还在队列里就被 B 取代
    path, _tok, _ = fake.got.get(timeout=2)
    assert "song=B" in path.replace("%20", " ")
    # 队列排空后没有迟到的 A
    assert fake.got.empty()


def test_cue_name_provider_overrides_registry(fake):
    """cue 即时名提供者（按音符位置反查）优先于注册名；缺席/给空/抛异常
    都回落注册名——取名失败绝不丢 cue。"""
    s, _logs = _make(fake)
    s.preload("REG")
    fake.got.get(timeout=2)                          # 吃掉预载
    assert s.on_note(50, lambda: "DER")
    path, _tok, _ = fake.got.get(timeout=2)
    assert "song=DER" in path

    def boom():
        raise RuntimeError("x")
    assert s.on_note(50, boom)                       # 提供者抛异常
    path, _tok, _ = fake.got.get(timeout=2)
    assert "song=REG" in path
    assert s.on_note(50, lambda: None)              # 提供者给空
    path, _tok, _ = fake.got.get(timeout=2)
    assert "song=REG" in path
    assert s.on_note(50)                             # 无提供者
    path, _tok, _ = fake.got.get(timeout=2)
    assert "song=REG" in path


def test_custom_note_bars_and_no_song(fake):
    s, _logs = _make(fake, note=51, bars=1, token="")
    assert not s.on_note(50)
    assert s.on_note(51)
    path, tok, _ = fake.got.get(timeout=2)
    assert path == "/api/room/cue?bars=1" and tok is None


def test_refusal_and_unreachable_are_logged(fake):
    fake.code = 404
    s, logs = _make(fake)
    s.on_note(50)
    assert "被拒 404" in logs.get(timeout=2)
    dead = ss.ScoreServer({"enabled": True, "url": "http://127.0.0.1:1"},
                          logs.put)
    dead.on_note(50)
    assert "失败" in logs.get(timeout=4)


def test_bad_config_never_breaks_startup():
    """手改坏配置：非 dict 段、None/乱填的音符与小节一律回落默认，不抛。"""
    logs = queue.Queue()
    for cfg in ("abc", ["x"], 5, None):
        s = ss.ScoreServer(cfg, logs.put)
        assert not s.active
    s = ss.ScoreServer({"enabled": False, "note": None, "bars": "2.5"},
                       logs.put)
    assert s.note == 50 and s.bars == 2
    s = ss.ScoreServer({"enabled": False, "note": "abc", "bars": None},
                       logs.put)
    assert s.note == 50 and s.bars == 2
    s = ss.ScoreServer({"enabled": False, "bars": 99}, logs.put)
    assert s.bars == 8                       # 钳位


def test_instrument_tone_slots_do_not_occupy_score_port():
    """乐器音色槽位（含 AX 84-89）只在 Keyboard Automation 口，不占翻谱口：
    保留集=翻谱口消费者（48/49 + 72-81），cue 仍可自由使用 50/84/89。"""
    logs = queue.Queue()
    for free in (50, 84, 89):
        s = ss.ScoreServer({"enabled": True, "url": "http://h:1",
                            "note": free}, logs.put)
        assert s.active, free
    assert ss.ScoreServer({"enabled": False}, logs.put).reserved         == set(ss.TURN_NOTES)


def test_note_conflict_refused():
    """启动音符撞翻谱音符（48/49 与 72–81）：启用态直接拒绝，不吃翻谱动作。"""
    logs = queue.Queue()
    for bad in sorted(ss.TURN_NOTES):
        s = ss.ScoreServer({"enabled": True, "url": "http://h:1",
                            "note": bad}, logs.put)
        assert not s.active and not s.enabled
        assert "冲突" in logs.get_nowait()
    ok = ss.ScoreServer({"enabled": True, "url": "http://h:1", "note": 50},
                        logs.put)
    assert ok.active


def test_last_result_recorded(fake):
    """last=最近一次信号结果（设置页状态行数据源）。"""
    s, _logs = _make(fake)
    s.on_note(50)
    fake.got.get(timeout=2)
    for _ in range(50):
        if s.last is not None:
            break
        time.sleep(0.02)
    assert s.last["ok"] and "已送达" in s.last["msg"]
    fake.code = 404
    s.on_note(50)
    fake.got.get(timeout=2)
    for _ in range(50):
        if s.last and not s.last["ok"]:
            break
        time.sleep(0.02)
    assert not s.last["ok"] and "被拒 404" in s.last["msg"]


def test_web_remote_routes_cue_note_before_turn_hub():
    try:
        import web_remote
    except Exception as e:              # 非 Windows：winmm 不可用
        pytest.skip("web_remote 不可导入：%r" % (e,))

    class Score:
        def __init__(self):
            self.seen = []

        def on_note(self, n, name=None):
            self.seen.append(n)
            return n == 50

    class Hub:
        def __init__(self):
            self.seen = []

        def submit(self, n):
            self.seen.append(n)

    class App:
        q = queue.Queue()
        score_server = Score()

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.app, wr.hub = App(), Hub()
    wr._on_midi(0x90, 50, 100)      # 启动音符：不进翻谱
    wr._on_midi(0x90, 49, 100)      # 翻谱音符：照旧
    wr._on_midi(0x90, 50, 0)        # note-on 力度 0 = note-off
    wr._on_midi(0x80, 50, 64)
    assert App.score_server.seen == [50, 49]
    assert wr.hub.seen == [49]


def test_cue_not_blocked_by_slow_preload(fake):
    """cue 不与预载串行：切歌预载正卡在对端超时上时，启动音符必须照常
    立即发出——对端从「收到 cue」才数拍，串行排队=进歌整段晚到。"""
    release = threading.Event()
    sent = []

    def post(host, port, path, token):
        if "/api/room/slow" in path:
            release.wait(5)               # 模拟对端不响应（预载超时窗口）
        fake.got.put((path, token, time.monotonic()))
        return 200, "{}", None

    cfg = {"enabled": True, "url": "http://127.0.0.1:%d" % fake.server_port,
           "token": "t"}
    s = ss.ScoreServer(cfg, lambda m: None, post=post)
    s.q.put(("slow", None, time.monotonic()))   # worker 被慢请求占住
    time.sleep(0.1)
    t0 = time.monotonic()
    assert s.on_note(s.note)
    path, _tok, t1 = fake.got.get(timeout=2)
    assert "/api/room/cue" in path
    assert t1 - t0 < 0.5                  # 不等预载释放
    release.set()


def test_score_only_opens_turn_midi_without_web_remote():
    """只启用谱面服务器（移动端遥控关闭）时翻谱口必须照开：启动音符经
    该口到达，否则 D2 永远收不到（真机 12-04 配置实证）。"""
    try:
        import web_remote
    except Exception as e:              # 非 Windows：winmm 不可用
        pytest.skip("web_remote 不可导入：%r" % (e,))

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.enabled = False
    wr.app = type("A", (), {"score_server":
                            type("S", (), {"active": True})()})()
    wr.midi_port = None
    wr.midi_hint = "Score Automation"
    calls = []
    wr._stop_server = lambda: calls.append("stop_server")
    wr._stop_midi = lambda: calls.append("stop_midi")
    wr._hotspot_off = lambda: calls.append("hotspot_off")
    wr._report = lambda m: calls.append(m)
    wr._start_midi = lambda: calls.append("start_midi")
    wr._rebuild()
    assert calls.count("start_midi") == 1   # 开头护口一次，正常路径幂等
    assert any("谱面服务器单独监听翻谱口" in c
               for c in calls if isinstance(c, str))

    # 遥控关闭 + 谱面服务器关闭：整组停用，不开口
    wr.app.score_server.active = False
    calls.clear()
    wr._rebuild()
    assert "start_midi" not in calls

    # 自愈门同口径：遥控关闭但谱面服务器在，重开逻辑必须放行
    assert wr._midi_needed() is False
    wr.app.score_server.active = True
    assert wr._midi_needed() is True


def test_sync_midi_follows_score_toggle():
    """设置页热启用/停用谱面服务器时只动 MIDI 口（不重建网络服务）。"""
    try:
        import web_remote
    except Exception as e:
        pytest.skip("web_remote 不可导入：%r" % (e,))

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.enabled = False
    wr.midi_hint = "Score Automation"
    wr.midi_port = None
    wr._lock = threading.Lock()
    wr.app = type("A", (), {"score_server":
                            type("S", (), {"active": False})()})()
    calls = []
    wr._start_midi = lambda: calls.append("start")
    wr._stop_midi = lambda: calls.append("stop")
    wr._report = lambda m: calls.append(m)

    wr.sync_midi()                      # 停用态：什么都不动
    assert calls == []
    wr.app.score_server.active = True
    wr.sync_midi()                      # 启用：补开
    assert calls == ["start"]
    wr.midi_port = object()             # 模拟已打开
    calls.clear()
    wr.sync_midi()                      # 已开：幂等
    assert calls == []
    wr.app.score_server.active = False
    wr.sync_midi()                      # 停用：收口
    assert calls[0] == "stop"


def test_rebuild_network_failure_still_keeps_turn_midi(monkeypatch):
    """LAN 无可用网卡等网络早退路径仍要开翻谱口：谱面服务器的 D2 只有
    这一个入口，网络问题不该连坐（审查 P2，真机 12-04 13:01 有 5 秒真空）。"""
    try:
        import web_remote
    except Exception as e:
        pytest.skip("web_remote 不可导入：%r" % (e,))

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.enabled = True
    wr.mode = "lan"
    wr.lan_ip = ""
    wr.midi_hint = "Score Automation"
    wr.midi_port = None
    wr._lock = threading.Lock()
    wr.app = type("A", (), {"score_server":
                            type("S", (), {"active": False})()})()
    calls = []
    wr._stop_server = lambda: calls.append("stop_server")
    wr._stop_midi = lambda: calls.append("stop_midi")
    wr._hotspot_off = lambda: calls.append("hotspot_off")
    wr._report = lambda m: calls.append(m)
    wr._start_midi = lambda: calls.append("start_midi")
    monkeypatch.setattr(web_remote.hotspot, "lan_ips", lambda: [])
    wr._rebuild()
    assert "start_midi" in calls
    assert any(isinstance(c, str) and "翻谱口独立监听" in c for c in calls)


def test_reopen_midi_closes_when_neither_switch_needs_it():
    """sync_midi 抢锁让路时「停口」意图会丢：10s 自愈轮必须收口，
    否则两个开关都关了 hub 仍向已配对设备推 48/49/72-81（审查 P2）。"""
    try:
        import web_remote
    except Exception as e:
        pytest.skip("web_remote 不可导入：%r" % (e,))

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.enabled = False
    wr.midi_hint = "Score Automation"
    wr.midi_port = object()
    wr.hub = object()
    wr._lock = threading.Lock()
    wr.app = type("A", (), {"score_server":
                            type("S", (), {"active": False})()})()
    calls = []
    wr._stop_midi = lambda: calls.append("stop")   # 真实实现会置 None+关 hub
    wr._report = lambda m: calls.append(m)
    assert wr.try_reopen_midi() is False
    assert calls[0] == "stop"


def test_apply_score_syncs_turn_midi(monkeypatch):
    """热应用接线：保存设置后必须调用 web.sync_midi（删掉该调用则启用
    谱面服务器后 D2 仍收不到；审查指出原测试假覆盖）。"""
    import types
    import setlist_gui

    s = ss.ScoreServer({"enabled": True, "url": "http://127.0.0.1:9"},
                       lambda m: None)
    sync = []
    app = types.SimpleNamespace(
        score_server=s,
        web=types.SimpleNamespace(sync_midi=lambda: sync.append(1)),
        q=types.SimpleNamespace(put=lambda m: None),
        cur=None, pl_keys=[], _resolve_entry=lambda k: None)
    monkeypatch.setattr(setlist_gui, "_load_config",
                        lambda: {"scoreServer": {
                            "enabled": True, "url": "http://127.0.0.1:9"}})

    class T:
        def __init__(self, target=None, args=(), **kw):
            self.t = target

        def start(self):
            self.t()

    monkeypatch.setattr(setlist_gui.threading, "Thread", T)
    setlist_gui.App._apply_score(app)
    assert sync == [1]


def test_score_only_does_not_create_turn_hub(monkeypatch):
    """遥控关闭（只开谱面服务器）时翻谱口只接启动音符：不建 hub、不向
    已配对设备推 48/49/72-81（复审 P2：修复引入的翻页推送回归）。"""
    try:
        import web_remote
    except Exception as e:
        pytest.skip("web_remote 不可导入：%r" % (e,))

    wr = web_remote.WebRemote.__new__(web_remote.WebRemote)
    wr.enabled = False
    wr.midi_hint = "Score Automation"
    wr.midi_port = None
    wr.hub = None
    wr._lock = threading.Lock()
    wr.app = type("A", (), {"score_server":
                            type("S", (), {"active": True})()})()
    wr._report = lambda m: None
    monkeypatch.setattr(
        web_remote.kbd_auto, "RawMidiIn",
        lambda hint, cb: type("P", (), {"name": hint, "dead": False})())
    wr._start_midi()
    assert wr.midi_port is not None
    assert wr.hub is None        # 不建 hub → 翻页音符无消费者
