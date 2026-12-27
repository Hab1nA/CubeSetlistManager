# -*- coding: utf-8 -*-
"""Cube Setlist Manager 自检：python -m pytest tests/。全 assert，无需 OBS/loopMIDI/Cubase 在场。"""
import ctypes
import http.client
import json
import os
import pathlib
import queue
import socket
import struct
import tempfile
import threading
import time
import zipfile
from http.server import BaseHTTPRequestHandler

import advance
import cpr_meta
import daw_ctrl
import hotspot
import kbd_auto
from plugins import ax09_lucina as ax_p
from plugins import juno_ds88 as juno_p
import midi_ble
import midi_bridge as mb
import obs_ctrl
import pedal
import song_meta
import web_remote
from obs_ctrl import ObsController, natural_key

mb.CLOCK_TIMEOUT = 0.08


class FakeCtl:
    def __init__(self):
        self.calls = []
        self.state = None
        self.cfg = {}
    def loop_for(self, f):                          # 借真实现（只摸 self.cfg）
        return ObsController.loop_for(self, f)
    def pause_media(self):
        self.calls.append("pause")
        return True
    def resume_media(self):
        self.calls.append("resume")
        return True
    def media_state(self):
        return self.state


def test_transport_sync():
    events = []
    ctl = FakeCtl()
    s = mb.TransportSync(ctl, on_event=events.append)

    s.set_state("playing")
    s.poll()
    assert ctl.calls == []                       # 未见过时钟脉冲不得介入
    s.on_clock()
    s.poll()
    assert ctl.calls == []                       # 脉冲正常不暂停
    time.sleep(0.15)
    s.poll()
    assert ctl.calls == ["pause"] and s.video_state == "paused"
    assert events == ["走带暂停 → 视频已暂停"]

    ctl.state = "OBS_MEDIA_STATE_PAUSED"
    s.on_clock()
    s.poll()                                     # 走带恢复 → 继续
    assert ctl.calls == ["pause", "resume"] and s.video_state == "playing"

    time.sleep(0.15)
    s.poll()                                     # 再断流 → 再暂停
    ctl.state = "OBS_MEDIA_STATE_ENDED"
    s.on_clock()
    s.poll()                                     # 已播完不得复活
    assert s.video_state == "stopped"
    assert ctl.calls.count("resume") == 1

    s.set_state("paused")
    ctl.state = "OBS_MEDIA_STATE_PAUSED"
    s.note_seen()                                # 磁吸音符起播：抑制恢复
    s.on_clock()
    s.poll()
    assert ctl.calls.count("resume") == 1
    time.sleep(0.25)                             # 窗口过后兜底恢复
    s.on_clock()
    s.poll()
    assert ctl.calls.count("resume") == 2 and s.video_state == "playing"


def test_transport_sync_loop_exempt():
    """幕间循环视频不随走带暂停（切定位点/工程走带停了也持续循环）；
    解除循环标记后恢复走带跟随（运行时 cfg 热读，webapp 开关即时生效）。"""
    ctl = FakeCtl()
    ctl.cfg = {"videoLoops": {"3": True}}
    s = mb.TransportSync(ctl)

    s.set_state("playing")
    s.current_video = "3 幕间.mp4"
    s.on_clock()
    time.sleep(0.15)                     # 时钟断流（CLOCK_TIMEOUT 打桩 0.08）
    s.mark_entry_end()                   # 曲终自动停：循环背景保持（规则3）
    s.poll()
    assert ctl.calls == [] and s.video_state == "playing"

    s.current_video = "4 独奏.mp4"       # 无循环标记的槽位照常跟随走带
    s.poll()
    assert ctl.calls == ["pause"] and s.video_state == "paused"

    s.set_state("playing")
    s.current_video = "3 幕间.mp4"       # 在播循环槽位热解除循环 → 豁免即时消失
    ctl.cfg["videoLoops"] = {}
    s.poll()
    assert ctl.calls == ["pause", "pause"]


def test_loop_video_survives_song_end():
    """曲终（走带断流）时循环槽位不暂停、不被默认覆盖：最后一首曲终后
    继续循环，非最后一首的曲间空档也保持到下一个 VJ 信号。"""
    ctl = _FCtl({"videoLoops": {"3": True}, "videoDefault": "5"},
                "OBS_MEDIA_STATE_PLAYING")
    s = mb.TransportSync(ctl)
    s.note_playing("3.mp4")
    s.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s.mark_entry_end()                              # 曲终自动停（规则3）
    s._end_stop_at -= 10.0        # 曲间空档可能远长于旧 3s TTL：标记不过期
    for _ in range(5):                              # 连续多拍空档
        s.poll()
        time.sleep(0.05)
    assert ctl.pauses == [] and ctl.sets == []
    assert s.video_state == "playing" and s.current_video == "3.mp4"
    assert s.entry_end_pending()                    # 仍处曲终态


def test_entry_end_mark_expires_when_playback_continues():
    """曲终标记后走带仍持续播放（停走带指令没生效）→ 超过宽限即作废，
    之后的停/暂停按手动处理；真正曲终（断流）标记一直有效。"""
    ctl = _FCtl({"videoLoops": {"3": True}}, "OBS_MEDIA_STATE_PLAYING")
    s = mb.TransportSync(ctl)
    s.note_playing("3.mp4")
    s.mark_entry_end()
    s._end_stop_at -= mb.ENTRY_END_GRACE + 1.0
    s.on_clock()
    assert not s.entry_end_pending()


def test_transport_sync_loop_revival_and_blackout():
    """循环槽位完全脱离走带：走带停着也不保持定格（被走带定格后热开循环
    → 立即复活续循环）；程序侧熄屏经 blackout() 收敛三态，UI 不恒显播放中。"""
    ctl = FakeCtl()
    ctl.cfg = {"videoLoops": {"3": True}}
    s = mb.TransportSync(ctl)

    s.set_state("paused")                # 非循环期被走带定格
    s.current_video = "3 幕间.mp4"
    s.on_clock()
    time.sleep(0.15)                     # 走带已停（断流）
    ctl.state = "OBS_MEDIA_STATE_PAUSED"
    s.poll()                             # 无需走带恢复即复活
    assert ctl.calls == ["resume"] and s.video_state == "playing"

    ctl.state = "OBS_MEDIA_STATE_ENDED"  # 已播完的循环槽位照旧不复活
    s.set_state("paused")                # （ENDED 闸门在复活路径同样生效）
    s.poll()
    assert s.video_state == "stopped" and ctl.calls == ["resume"]

    ctl.state = "OBS_MEDIA_STATE_PAUSED"  # 音符刚触发的窗口内复活让位切换
    s.set_state("paused")
    s.note_seen()
    s.poll()
    assert ctl.calls == ["resume"] and s.video_state == "paused"

    s.blackout()                         # 全停/黑场熄屏 → 状态收敛
    assert s.video_state == "stopped" and s.current_video is None
    s.poll()                             # 收敛后不再有任何动作
    assert ctl.calls == ["resume"]


def test_numbered_match():
    """打桩 scan_videos（零文件 IO），只测匹配规则本身。"""
    fake = ["4 开场钢琴.mp4", "10 xxx.mp4", "1.mp4", "nomatch.mp4"]
    orig = obs_ctrl.scan_videos
    obs_ctrl.scan_videos = lambda root: list(fake)
    try:
        ctl = ObsController({"videoRoot": "VR", "mediaInput": "x"})
        name = lambda p: os.path.basename(p) if p else None
        assert name(ctl._abs_path("4.mp4")) == "4 开场钢琴.mp4"   # 编号+空格
        assert name(ctl._abs_path("1.mp4")) == "1.mp4"            # 纯编号优先
        assert name(ctl._abs_path("10.mp4")) == "10 xxx.mp4"      # 不误配编号1
        assert ctl._abs_path("99.mp4") is None
        assert name(ctl._abs_path("nomatch.mp4")) == "nomatch.mp4"
    finally:
        obs_ctrl.scan_videos = orig


def test_loop_for_parsing():
    """槽位循环标记解析：前导数字归一（与 /vjmap 行、_abs_path 同口径），
    无编号/无标记/缺 cfg = 播一遍停。"""
    ctl = ObsController({"videoLoops": {"3": True, "10": True}})
    assert ctl.loop_for("3.mp4") is True
    assert ctl.loop_for("03.mp4") is True          # 前导零归一
    assert ctl.loop_for("3 描述.mp4") is True
    assert ctl.loop_for("VR/sub/3.mp4") is True    # 带路径取 basename
    assert ctl.loop_for("30.mp4") is False
    assert ctl.loop_for("x.mp4") is False          # 无编号
    assert ctl.loop_for(None) is False
    assert ObsController({}).loop_for("3.mp4") is False   # cfg 无键


def test_note_loop_flag():
    """音符触发按槽位 videoLoops 取循环标记（曾写死 set_media(target, False)
    的回归锚）。逐个喂音符：worker 会倒掉积压只执行最新，连发=竞态。"""

    class _Ctl:
        def __init__(self):
            self.cfg = {"videoLoops": {"3": True}}
            self.sets = []
            self.last_error = None

        def loop_for(self, f):                     # 借真实现（只摸 self.cfg）
            return ObsController.loop_for(self, f)

        def set_media(self, f, loop):
            self.sets.append((f, loop))
            return True

        def stop_media(self):
            return True

    ctl = _Ctl()
    sync = mb.TransportSync(ctl)
    lines = []
    on_note = mb.note_handler(ctl, sync, report=lines.append)

    def fire(note, want):
        on_note(note, 100)
        deadline = time.time() + 2
        while time.time() < deadline and ctl.sets[-1:] != [want]:
            time.sleep(0.01)
        assert ctl.sets[-1] == want

    fire(74, ("3.mp4", True))                      # 槽位3 → 循环
    fire(73, ("2.mp4", False))                     # 槽位2 → 播一遍停
    fire(74, ("3.mp4", True))                      # 再触发同位仍循环


class _FCtl:
    """默认回落看守用假 ctl：cfg/实况态可控、set/pause 记账。"""
    def __init__(self, cfg=None, state=None):
        self.cfg = cfg or {}
        self.state = state
        self.sets = []
        self.pauses = []
        self.resumes = []
        self.last_error = ""
        self.on_state_query = None
        self.on_set_media = None
        self._media_gen = 0
    def loop_for(self, f):                          # 借真实现（只摸 self.cfg）
        return ObsController.loop_for(self, f)
    def hidden_file(self):
        return None
    def bump_media_gen(self):
        self._media_gen += 1
    def media_state(self):
        if self.on_state_query:
            self.on_state_query()
        return self.state
    def set_media(self, f, loop, guard_gen=None):
        if guard_gen is not None and guard_gen != self._media_gen:
            return False                            # 代际守卫：黑场优先
        self.sets.append((f, loop))
        if self.on_set_media:
            self.on_set_media()
        return True
    def show_default(self, guard_gen=None, pause=False, busy=None):
        if guard_gen is not None and guard_gen != self._media_gen:
            return False                            # 代际守卫：黑场优先
        self.sets.append((mb.default_target(self.cfg), True))
        if self.on_set_media:
            self.on_set_media()
        return True
    def pause_media(self):
        self.pauses.append(1)
        return True
    def resume_media(self):
        self.resumes.append(1)
        return True


def test_default_target():
    """videoDefault 槽位号 → NOTE_MAP 名义文件；未设/非数字/熄屏位(31)或
    音域外=None（默认回落没有熄屏语义）。"""
    assert mb.default_target({"videoDefault": "4"}) == "4.mp4"
    assert mb.default_target({"videoDefault": 4}) == "4.mp4"   # 容 int
    assert mb.default_target({"videoDefault": "30"}) == "30.mp4"
    assert mb.default_target({}) is None
    assert mb.default_target({"videoDefault": ""}) is None
    assert mb.default_target({"videoDefault": "31"}) is None   # 102=熄屏
    assert mb.default_target({"videoDefault": "0"}) is None
    assert mb.default_target({"videoDefault": "x"}) is None


def test_default_fallback_ended():
    """默认回落看守：一遍停视频 ENDED → 切默认槽位循环（playing+回落
    旗标）；旗标在=不重触发、走带停了也不暂停（poll 豁免）。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    s.poll()
    assert ctl.sets == [("3.mp4", True)]
    assert s.video_state == "playing" and s.current_video == "3.mp4"
    assert s._fallback_active is True
    ctl.sets.clear()
    s.poll()
    assert ctl.sets == [] and ctl.pauses == []     # 回落中不重触发
    s.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s.poll()                                        # 走带断流：回落不暂停
    assert ctl.pauses == []


def test_pause_ended_source_not_paused():
    """走带停止沿的 ENDED 源不得发 PAUSE（真机实测 OBS 会把它从 0 重载
    并暂停，下一曲恢复走带时整段旧视频重播、默认 VJ 被「假 paused」拦住）：
    按播完路收尾——有默认立即回落，无默认收敛 stopped。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    s.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s.poll()
    assert ctl.pauses == []                         # 不暂停 ENDED 源
    assert ctl.sets == [("3.mp4", True)]            # 默认立即接上
    assert s._fallback_active is True

    ctl2 = _FCtl({}, "OBS_MEDIA_STATE_ENDED")
    s2 = mb.TransportSync(ctl2)
    s2.note_playing("2.mp4")
    s2.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s2.poll()
    assert ctl2.pauses == [] and s2.video_state == "stopped"


def test_one_shot_playing_for_leave():
    """换条目让位判定：一遍停视频（playing/paused）让位默认 VJ；回落态
    （默认背景跨条目保持）与循环槽位（幕间循环跨点保持）不让位。"""
    ctl = _FCtl({"videoLoops": {"3": True}}, "OBS_MEDIA_STATE_PLAYING")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    assert s.one_shot_playing() == "2.mp4"
    s.note_playing("3.mp4")
    assert s.one_shot_playing() is None             # 循环槽位跨段保持
    s.fallback_start("4.mp4")
    assert s.one_shot_playing() is None             # 回落态默认不打断
    s.blackout()
    s.set_state("paused")
    s.current_video = "2.mp4"
    assert s.one_shot_playing() == "2.mp4"          # 曲终暂停的尾巴也要让位


def test_default_fallback_note_race():
    """查 ENDED 的往返窗口里新音符到达：迟到回落不得盖掉新触发
    （_last_note 双查拦截——音符到达即记，早于 worker 的 set_media）。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    ctl.on_state_query = s.note_seen                # 模拟查询期间音符到达
    s.poll()
    assert ctl.sets == []
    assert s.video_state == "playing" and s.current_video == "2.mp4"


def test_default_fallback_postcheck():
    """双查通过后、set_media 往返期间现场已变（触发/blackout 等迟到
    写者）：set_media 照发（画面由下一次触发自愈）但回落旗标不得落账
    ——状态面不撒谎（审计 A-P2-2，复验状态面覆盖非音符写者=复审 R3）。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    ctl.on_set_media = s.note_seen                  # 双查后才到的触发
    s.poll()
    assert ctl.sets == [("3.mp4", True)]            # set_media 已发
    assert s._fallback_active is False              # 但不落回落旗标
    assert s.current_video == "2.mp4"

    # 往返期间 blackout（回零清台/全停线程）：stopped 覆写同样拦截
    ctl2 = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s2 = mb.TransportSync(ctl2)
    s2.note_playing("2.mp4")
    ctl2.on_set_media = s2.blackout
    s2.poll()
    assert s2._fallback_active is False \
        and s2.video_state == "stopped"             # blackout 不被盖回 playing


def test_resume_paused_fallback_ended_restarts_default():
    """paused+回落旗标+源已 ENDED（默认源循环丢失/被停的竞态可达态）：恢复
    时重起默认循环，不是收敛黑屏（规则1/3）；旗标保持回落态。审计 A-P2-3：
    否则回落旗标把 ENDED 看守拦死，默认永远不上屏。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.set_state("paused")                          # 竞态产生的 paused
    s._fallback_active = True                       # + 覆写残留的旗标
    s.on_clock()
    s.poll()
    assert s.video_state == "playing" and s._fallback_active is True
    assert s.current_video == "3.mp4"              # show_default 重起默认
    assert ctl.sets == [("3.mp4", True)]


def test_fallback_ended_while_playing_restarts():
    """默认在屏时自己 ENDED（循环丢失/被 OBS 停掉）：轮询自检原地重起
    循环，不等走带断流/恢复（规则1/3）。"""
    events = []
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl, on_event=events.append)
    s.fallback_start("3.mp4")
    s.on_clock()
    s.poll()
    assert s.video_state == "playing" and s._fallback_active is True
    assert ctl.sets == [("3.mp4", True)]
    assert any("重起循环" in e for e in events)
    s.poll()                        # 节流窗内不重复探测/重起
    assert ctl.sets == [("3.mp4", True)]


def test_default_fallback_missing_file():
    """默认文件缺失：失败即收敛 stopped（免百毫秒级重试风暴），只试一次。"""
    class _C(_FCtl):
        def show_default(self, guard_gen=None, pause=False, busy=None):
            self.sets.append((mb.default_target(self.cfg), True))
            self.last_error = "视频文件不存在：3.mp4"
            return False
    ctl = _C({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    s.poll()
    assert len(ctl.sets) == 1 and s.video_state == "stopped"
    s.poll()
    assert len(ctl.sets) == 1                       # stopped 门：不再重试


def test_fallback_flag_lifecycle():
    """回落旗标生命周期：未设默认不回落但 ENDED 收敛 stopped；熄屏
    （blackout）清旗标；音符触发（note_playing）终结回落态。"""
    ctl = _FCtl({}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")
    s.poll()
    assert ctl.sets == []                           # 未设默认（not armed）
    assert s.video_state == "stopped"               # 但状态面收敛（缺口 #4）
    ctl.cfg["videoDefault"] = "3"
    s.note_playing("5.mp4")
    s._fallback_probe_at = 0.0                      # 跨过节流窗（模拟下一拍）
    s.poll()
    assert ctl.sets == [("3.mp4", True)] and s._fallback_active is True
    s.blackout()                                    # 显式熄屏优先于回落
    assert s.video_state == "stopped" and s._fallback_active is False
    s.note_playing("2.mp4")                         # worker 落地路径
    assert s._fallback_active is False \
        and s.video_state == "playing"


def test_default_for_parsing():
    """槽位默认回落标记解析：与 loop_for 同编号口径、全局单值比对。"""
    ctl = ObsController({"videoDefault": "3"})
    assert ctl.default_for("3.mp4") is True
    assert ctl.default_for("03.mp4") is True        # 前导零归一
    assert ctl.default_for("3 描述.mp4") is True
    assert ctl.default_for("30.mp4") is False
    assert ctl.default_for("x.mp4") is False        # 无编号
    assert ctl.default_for(None) is False
    assert ObsController({}).default_for("3.mp4") is False


class _FakeWS:
    """A/B 双源测试桩：预设双侧场景项（A=舞台视频 可见，B=舞台视频 B
    隐藏）与各侧媒体态；settings 记录各输入 local_file（装载/对账）。"""
    def __init__(self):
        self.calls = []
        self.items = {"舞台视频": [7, True], "舞台视频 B": [9, False]}
        self.media = {"舞台视频": "OBS_MEDIA_STATE_PLAYING",
                      "舞台视频 B": "OBS_MEDIA_STATE_PLAYING"}
        self.settings = {"舞台视频": {"inputKind": "ffmpeg_source",
                                      "inputSettings": {"local_file": ""}},
                         "舞台视频 B": {"inputKind": "ffmpeg_source",
                                        "inputSettings": {"local_file": ""}}}
    def request(self, kind, payload=None, **kw):
        self.calls.append((kind, payload))
        if kind == "GetCurrentProgramScene":
            return {"currentProgramSceneName": "S"}
        if kind == "GetSceneItemList":
            return {"sceneItems": [
                {"sourceName": n, "sceneItemId": v[0],
                 "sceneItemEnabled": v[1],
                 "sceneItemTransform": {
                     "boundsType": "OBS_BOUNDS_SCALE_INNER",
                     "boundsWidth": 1920, "boundsHeight": 1080}}
                for n, v in self.items.items()]}
        if kind == "GetInputList":
            return {"inputs": [{"inputName": n} for n in self.items]}
        if kind == "GetMediaInputStatus":
            return {"mediaState": self.media.get(
                payload["inputName"], "OBS_MEDIA_STATE_PLAYING")}
        if kind == "GetInputSettings":
            if payload["inputName"] not in self.settings:
                raise obs_ctrl.ObsError("输入不存在")
            return self.settings[payload["inputName"]]
        if kind == "GetVideoSettings":
            return {"baseWidth": 1920, "baseHeight": 1080}
        if kind in ("CreateInput", "CreateSceneItem"):
            name = payload["inputName"] if kind == "CreateInput" \
                else payload["sourceName"]
            new_id = 100 + len(self.items) + len(self.calls)
            self.items[name] = [new_id, payload.get("sceneItemEnabled",
                                                    True)]
            self.settings[name] = {"inputKind": "ffmpeg_source",
                                   "inputSettings": {"local_file": ""}}
            return {"sceneItemId": new_id}
        if kind == "SetInputSettings":
            s = self.settings[payload["inputName"]]["inputSettings"]
            for k, v in payload["inputSettings"].items():
                s[k] = v
            return {}
        if kind == "SetSceneItemEnabled":
            for v in self.items.values():
                if v[0] == payload["sceneItemId"]:
                    v[1] = payload["sceneItemEnabled"]
            return {}
        if kind == "RemoveSceneItem":
            # 真协议要 sceneName + sceneItemId；坏形状必须炸出来，否则
            # 生产端删场景项静默失败也测不出来
            if "sceneName" not in payload or "sceneItemId" not in payload:
                raise obs_ctrl.ObsError("RemoveSceneItem: MissingRequestField")
            for name, v in list(self.items.items()):
                if v[0] == payload["sceneItemId"]:
                    self.items.pop(name, None)
            return {}
        if kind == "RemoveInput":
            self.settings.pop(payload["inputName"], None)
            self.items.pop(payload["inputName"], None)
            return {}
        return {}


def _ab_ctl(tmp_path, extra=None):
    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    (root / "4.mp4").write_bytes(b"x")
    cfg = {"videoRoot": str(root)}
    cfg.update(extra or {})
    ctl = ObsController(cfg)
    ws = _FakeWS()
    ctl._ws = ws
    ctl._ensure_media_input(ws)                     # 校准 ids/活动侧/默认预载
    return ctl, ws


def test_ab_swap_seamless(tmp_path):
    """A/B 双源换切：文件装载打隐藏侧 → 先开新侧 → 等新侧 PLAYING →
    后关旧侧；活动侧翻转，再切回 A 侧对称。"""
    ctl, ws = _ab_ctl(tmp_path)
    assert ctl._active == "A"
    assert ctl.set_media("3.mp4", False) is True
    s1 = [c for c in ws.calls if c[0] == "SetInputSettings"][-1]
    assert s1[1]["inputName"] == "舞台视频 B"       # 装载在隐藏侧
    assert s1[1]["inputSettings"]["local_file"].endswith("3.mp4")
    en = [c for c in ws.calls if c[0] == "SetSceneItemEnabled"]
    assert en[0][1]["sceneItemId"] == 9 \
        and en[0][1]["sceneItemEnabled"] is True    # 先开新
    assert en[1][1]["sceneItemId"] == 7 \
        and en[1][1]["sceneItemEnabled"] is False   # 后关旧
    assert ctl._active == "B"
    # 关旧前问过新侧起播态（无空窗换切的等待环节）
    assert any(c[0] == "GetMediaInputStatus"
               and c[1]["inputName"] == "舞台视频 B" for c in ws.calls)
    assert ctl.set_media("4.mp4", True) is True     # 再切：翻回 A 侧
    assert ctl._active == "A"
    s2 = [c for c in ws.calls if c[0] == "SetInputSettings"][-1]
    assert s2[1]["inputName"] == "舞台视频"
    assert s2[1]["inputSettings"]["looping"] is True


def test_stop_forget_clears_both(tmp_path):
    """熄屏清屏：A/B 都停+清文件（残文件会在下次换切开可见时自动播），
    默认源 D 停但保留预载（规则7；退出才清），三个场景项全部隐藏=真黑。"""
    ctl, ws = _ab_ctl(tmp_path)
    ctl._stop_and_forget(ws)
    clears = [c for c in ws.calls if c[0] == "SetInputSettings"]
    assert {c[1]["inputName"] for c in clears} == {"舞台视频", "舞台视频 B"}
    assert all(c[1]["inputSettings"]["local_file"] == "" for c in clears)
    stops = [c for c in ws.calls if c[0] == "TriggerMediaInputAction"]
    assert {c[1]["inputName"] for c in stops} == {
        "舞台视频", "舞台视频 B", "舞台视频 默认"}
    hidden = [c for c in ws.calls if c[0] == "SetSceneItemEnabled"]
    assert len(hidden) == 3
    assert all(c[1]["sceneItemEnabled"] is False for c in hidden)


def test_mute_both_sides(tmp_path):
    ctl, ws = _ab_ctl(tmp_path)
    ctl._set_mute(ws)
    mutes = [c for c in ws.calls if c[0] == "SetInputMute"]
    assert {c[1]["inputName"] for c in mutes} == {
        "舞台视频", "舞台视频 B", "舞台视频 默认"}


def test_manual_pause_freezes_background():
    """规则5：手动走带中断（非曲终窗口）连循环/默认背景一起冻结，恢复
    播放则恢复；曲终窗口内保持（规则3）。"""
    ctl = _FCtl({"videoLoops": {"3": True}}, "OBS_MEDIA_STATE_PLAYING")
    s = mb.TransportSync(ctl)
    s.note_playing("3.mp4")
    s.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s.poll()                            # 无曲终标记=手动暂停
    assert ctl.pauses == [1] and s.video_state == "paused"
    ctl.state = "OBS_MEDIA_STATE_PAUSED"
    s.on_clock()
    s.poll()                            # 走带恢复 → 继续
    assert s.video_state == "playing"

    ctl2 = _FCtl({"videoDefault": "5"}, "OBS_MEDIA_STATE_PLAYING")
    s2 = mb.TransportSync(ctl2)
    s2.on_clock()                       # 走带在播时回落（一遍停视频播完）
    s2.fallback_start("5.mp4")
    time.sleep(mb.CLOCK_TIMEOUT + 0.05)
    s2.poll()                           # 默认背景同样被手动暂停冻结
    assert ctl2.pauses == [1] and s2.video_state == "paused"


def test_show_default_yields_to_commit(tmp_path):
    """C2 提交在途（且仍有效）时默认上屏必须让路：不得把刚开的新侧关回；
    标记归 commit 收尾清，show 不得代为清除。已被取消的提交不挡（它注定
    收尾失败，挡着只会让回零补默认/熄屏空等）。"""
    ctl, ws = _ab_ctl(tmp_path, {"videoDefault": "3"})
    ctl._committing = True
    ctl._commit_gen = ctl._media_gen
    n0 = len(ws.calls)
    assert ctl.show_default() is False
    assert ctl.is_committing() is True          # 标记归 commit 清，show 不动
    assert not any(c[0] in ("SetInputSettings", "SetSceneItemEnabled",
                            "TriggerMediaInputAction")
                   for c in ws.calls[n0:])
    ctl.bump_media_gen()                        # 取消（回零/熄屏）已作废提交
    assert ctl.commit_live() is False
    assert ctl.show_default() is True           # 取消后的提交不再挡默认


def test_committing_flag_cleared_on_disconnect(tmp_path):
    """断链/未连接时 _committing 必须复位：收尾回调不执行也不能让默认
    回落永久让路（P1）。"""
    c = ObsController({})
    c._committing = True
    assert c._act("x", lambda ws: None) is False
    assert c.is_committing() is False

    class _WS:
        def close(self):
            pass
    c2 = ObsController({"videoDefault": "3"})
    c2._ws, c2._committing = _WS(), True
    assert c2._act("y", lambda ws: (_ for _ in ()).throw(OSError("drop"))) \
        is False
    assert c2.is_committing() is False and c2._ws is None


def test_preload_bumps_preload_gen(tmp_path):
    """预载落账递增预载代际：取消清空线程的「代际未变」复核据此识别
    「清空之前已落新预载」，不会擦掉更新的目标（P2）。不动媒体代际：
    隐藏侧预载不得作废可见的默认上屏。"""
    ctl, ws = _ab_ctl(tmp_path, {"videoDefault": "3"})
    g, m = ctl._preload_gen, ctl._media_gen
    assert ctl.preload("3.mp4") is True
    assert ctl._preload_gen == g + 1 and ctl._media_gen == m


def test_error_trigger_keeps_old_side(tmp_path):
    """触发的视频 OBS 明确 ERROR：不得关掉在播旧侧（循环/旧视频保命），
    新侧关回、活动侧记账还原；set_media 返回失败，sync 不记在播。"""
    ctl, ws = _ab_ctl(tmp_path)
    assert ctl.set_media("3.mp4", True) is True     # B 在播循环
    assert ctl._active == "B"
    ws.media["舞台视频"] = "OBS_MEDIA_STATE_ERROR"  # 下一次落 A 侧
    assert ctl.set_media("4.mp4", False) is False
    assert ctl._active == "B"                       # 活动侧还原
    assert ws.items["舞台视频 B"][1] is True         # 旧画面仍在屏
    assert ws.items["舞台视频"][1] is False          # 新侧关回
    assert "未能起播" in ctl.last_error


def test_show_default_uses_prefetched_source(tmp_path):
    """规则7/8：默认视频常驻 D 源预载；切默认只换可见性+RESTART，不重
    装载；已在屏再切=仅 RESTART。"""
    ctl, ws = _ab_ctl(tmp_path, {"videoDefault": "3"})
    dname = ctl._d_name()
    pre = [c for c in ws.calls if c[0] == "SetInputSettings"
           and c[1]["inputName"] == dname]
    assert len(pre) == 1                    # 连接校准即预载到 D
    assert pre[0][1]["inputSettings"]["looping"] is True
    n0 = len(ws.calls)
    assert ctl.show_default() is True
    assert ctl._active == "D"
    later = [c for c in ws.calls[n0:] if c[0] == "SetInputSettings"]
    assert [(c[1]["inputName"], c[1]["inputSettings"]["looping"],
             c[1]["inputSettings"]["local_file"]) for c in later] \
        == [(dname, True, str(tmp_path / "v" / "3.mp4"))]  # 同值重下发不重载
    en = [c for c in ws.calls[n0:] if c[0] == "SetSceneItemEnabled"]
    assert en[0][1]["sceneItemEnabled"] is True     # 开默认源
    assert en[1][1]["sceneItemEnabled"] is False    # 关旧侧
    n1 = len(ws.calls)
    assert ctl.show_default() is True       # 已在屏：只从头 RESTART
    assert [c for c in ws.calls[n1:] if c[0] == "SetInputSettings"
            and c[1]["inputName"] != dname] == []   # 无 A/B 装载
    assert any(c[0] == "TriggerMediaInputAction"
               and c[1]["inputName"] == dname for c in ws.calls[n1:])
    assert not any(c[0] == "SetSceneItemEnabled" for c in ws.calls[n1:])


def test_ensure_default_visible_fills_black_screen(tmp_path):
    """规则1：连接校准后屏上没有在播视频（可见源空文件）→ 默认补屏；
    有在播视频不动。"""
    ctl, ws = _ab_ctl(tmp_path, {"videoDefault": "3"})
    assert ctl.ensure_default_visible() is True
    assert ctl._active == "D"

    ctl2, ws2 = _ab_ctl(tmp_path, {"videoDefault": "3"})
    ws2.settings["舞台视频"]["inputSettings"]["local_file"] = "x.mp4"
    assert ctl2.ensure_default_visible() is not True
    assert ctl2._active == "A"              # 有视频在屏：不抢


def test_active_side_targeting(tmp_path):
    """media_state/set_looping/pause/resume 只打可见侧（活动侧随换切
    翻转）。"""
    ctl, ws = _ab_ctl(tmp_path)
    ctl.set_looping(True)
    assert [c for c in ws.calls
            if c[0] == "SetInputSettings"][-1][1]["inputName"] == "舞台视频"
    ctl.set_media("3.mp4", False)                   # 翻到 B
    ctl.set_looping(False)
    assert [c for c in ws.calls
            if c[0] == "SetInputSettings"][-1][1]["inputName"] == "舞台视频 B"
    ctl.pause_media()
    ctl.resume_media()
    acts = [c for c in ws.calls if c[0] == "TriggerMediaInputAction"]
    assert acts and all(a[1]["inputName"] == "舞台视频 B" for a in acts)
    ctl.media_state()
    assert [c for c in ws.calls if c[0] == "GetMediaInputStatus"][-1][1][
        "inputName"] == "舞台视频 B"


def test_ensure_normalizes_visibility(tmp_path):
    """连接校准：双显按记账侧归一（记账=B=断链断在换切半途，关 A 保新
    画面）；仅 B 可见=认 B（上次换切落在 B 侧）。"""
    ctl = ObsController({})
    ctl._active = "B"                               # 模拟 _swap 开新侧即翻账
    ws = _FakeWS()
    ws.items["舞台视频"][1] = True
    ws.items["舞台视频 B"][1] = True                # 双显=换切半途断链
    ctl._ensure_media_input(ws)
    assert ctl._active == "B"
    assert ws.items["舞台视频"][1] is False         # 关旧侧，保住新画面
    assert ws.items["舞台视频 B"][1] is True
    ws2 = _FakeWS()
    ws2.items["舞台视频"][1] = False
    ws2.items["舞台视频 B"][1] = True               # 上次换切落在 B
    ctl._ensure_media_input(ws2)
    assert ctl._active == "B"
    ws3 = _FakeWS()                                 # 记账 A + 双显 → 关 B
    ws3.items["舞台视频"][1] = True
    ws3.items["舞台视频 B"][1] = True
    ctl2 = ObsController({})
    ctl2._ensure_media_input(ws3)
    assert ctl2._active == "A"
    assert ws3.items["舞台视频 B"][1] is False


def test_ensure_creates_missing_sides():
    """三源缺失时在活动场景补建（A/B/D 全隐藏、等比铺满），幂等。"""

    class _W(_FakeWS):
        def __init__(self):
            super().__init__()
            self.items = {}
            self.kinds = []
        def request(self, kind, payload=None, **kw):
            self.kinds.append(kind)
            if kind == "CreateInput":
                self.items[payload["inputName"]] = [
                    100 + len(self.items), payload["sceneItemEnabled"]]
                return {"sceneItemId": self.items[payload["inputName"]][0]}
            if kind == "GetVideoSettings":
                return {"baseWidth": 1920, "baseHeight": 1080}
            return super().request(kind, payload, **kw)

    ctl = ObsController({})
    ws = _W()
    ctl._ensure_media_input(ws)
    assert set(ws.items) == {"舞台视频", "舞台视频 B", "舞台视频 默认"}
    # 三个源都以 disabled 建出：可见性只由 swap/预载/默认补屏显式控制
    assert ws.items["舞台视频"][1] is False
    assert ws.items["舞台视频 B"][1] is False
    assert ws.items["舞台视频 默认"][1] is False
    tr = [c for c in ws.calls if c[0] == "SetSceneItemTransform"][0][1]
    # v5 只认平铺字段：嵌套 position/bounds 会被静默忽略 → bounds 0×0，
    # 启用后画不出画面（2026-12-05 真机实证）
    assert tr["sceneItemTransform"]["boundsWidth"] == 1920
    assert tr["sceneItemTransform"]["boundsHeight"] == 1080
    assert tr["sceneItemTransform"]["boundsType"] == "OBS_BOUNDS_SCALE_INNER"
    assert "bounds" not in tr["sceneItemTransform"]
    assert "position" not in tr["sceneItemTransform"]
    assert ctl._active == "A"
    ctl._ensure_media_input(ws)                     # 幂等：不重建
    assert ws.kinds.count("CreateInput") == 3


def test_ensure_repairs_legacy_zero_bounds():
    """连接校准修复老版本留下的 0×0 场景项（v4 嵌套字段写不进去的遗留），
    正常项不动。SCALE_INNER + 零 bounds = 启用后也画不出画面的隐形源。"""

    class _W(_FakeWS):
        def __init__(self):
            super().__init__()
            self.tr = {
                "舞台视频": {"boundsType": "OBS_BOUNDS_STRETCH",
                             "boundsWidth": 1920, "boundsHeight": 1080},
                "舞台视频 B": {"boundsType": "OBS_BOUNDS_SCALE_INNER",
                               "boundsWidth": 0, "boundsHeight": 0}}

        def request(self, kind, payload=None, **kw):
            if kind == "GetSceneItemList":
                return {"sceneItems": [
                    {"sourceName": n, "sceneItemId": v[0],
                     "sceneItemEnabled": v[1],
                     "sceneItemTransform": self.tr.get(n, {
                         "boundsType": "OBS_BOUNDS_SCALE_INNER",
                         "boundsWidth": 1920, "boundsHeight": 1080})}
                    for n, v in self.items.items()]}
            return super().request(kind, payload, **kw)

    ctl = ObsController({})
    ws = _W()
    ctl._ensure_media_input(ws)
    fits = [c for c in ws.calls if c[0] == "SetSceneItemTransform"]
    fixed = [c for c in fits if c[1]["sceneItemId"] == 9]
    assert len(fixed) == 1                          # B 的 0×0 被修
    assert fixed[0][1]["sceneItemTransform"]["boundsWidth"] == 1920
    assert not any(c[1]["sceneItemId"] == 7 for c in fits)   # 正常 A 不动


def test_preload_loads_hidden_side(tmp_path):
    """预载：文件装载到隐藏侧（含 restart_on_activate=False——上屏重播
    由显式 RESTART 管），不换可见性、不上屏。"""
    ctl, ws = _ab_ctl(tmp_path)
    assert ctl._active == "A"
    assert ctl.preload("3.mp4") is True
    sets = [c for c in ws.calls if c[0] == "SetInputSettings"]
    assert len(sets) == 1 and sets[0][1]["inputName"] == "舞台视频 B"
    assert sets[0][1]["inputSettings"]["local_file"].endswith("3.mp4")
    # OBS 上游：restart_on_activate=true 时隐藏侧不 active → 只预取不播放；
    # 写 False 会让装载即开始播放，正式上屏从中段接续（阻断级，11-27）
    assert sets[0][1]["inputSettings"]["restart_on_activate"] is True
    assert sets[0][1]["inputSettings"]["clear_on_media_end"] is True
    assert ws.items["舞台视频 B"][1] is False     # 不开可见
    assert ctl.hidden_file() == "3.mp4"


def test_preload_then_trigger_seamless(tmp_path):
    """预载后触发的准点路径：SetInputSettings 同值（幂等零重载）+ RESTART
    + swap；装载耗时已花在预载时。"""
    ctl, ws = _ab_ctl(tmp_path)
    ctl.preload("3.mp4")
    n0 = len(ws.calls)
    assert ctl.set_media("3.mp4", False) is True
    sets = [c for c in ws.calls[n0:] if c[0] == "SetInputSettings"]
    assert sets and sets[0][1]["inputName"] == "舞台视频 B"
    assert sets[0][1]["inputSettings"]["restart_on_activate"] is True
    restarts = [c for c in ws.calls[n0:]
                if c[0] == "TriggerMediaInputAction"]
    assert restarts and restarts[0][1]["inputName"] == "舞台视频 B"
    assert restarts[0][1]["mediaAction"].endswith("RESTART")
    en = [c for c in ws.calls[n0:] if c[0] == "SetSceneItemEnabled"]
    assert en[0][1]["sceneItemEnabled"] is True     # 先开新
    assert en[1][1]["sceneItemEnabled"] is False    # 后关旧
    assert ctl._active == "B"


def test_preload_missing_file(tmp_path):
    """预载缺文件：失败记账 last_error，不动隐藏侧。"""
    ctl, _ws = _ab_ctl(tmp_path)
    assert ctl.preload("999.mp4") is False
    assert "999" in ctl.last_error


def test_swap_resets_hidden_bookkeeping(tmp_path):
    """换侧后预载记账归零（隐藏侧=旧视频文件，非用户预载意图）。"""
    ctl, _ws = _ab_ctl(tmp_path)
    ctl.preload("3.mp4")
    assert ctl.hidden_file() == "3.mp4"
    ctl.set_media("4.mp4", False)
    assert ctl.hidden_file() is None


def test_ensure_reconciles_hidden_file(tmp_path):
    """重连校准对账只降级不升级：预载意图在场时按 OBS 实况验证（源空/
    文件不符→清意图，UI 不假显）；无意图不反推——换切后隐藏侧残留的
    上一条视频不得亮成「已预载」（审计 P2-1）。"""
    ctl, ws = _ab_ctl(tmp_path)
    ctl.preload("3.mp4")
    ws.settings["舞台视频 B"]["inputSettings"]["local_file"] = ""
    ctl._ensure_media_input(ws)                     # 模拟重连校准
    assert ctl.hidden_file() is None                # 意图在但源空→清
    ws.settings["舞台视频 B"]["inputSettings"]["local_file"] = "C:/v/4.mp4"
    ctl._ensure_media_input(ws)
    assert ctl.hidden_file() is None                # 无意图不反推（P2-1）
    ctl.preload("3.mp4")
    ws.settings["舞台视频 B"]["inputSettings"]["local_file"] = "C:/v/9.mp4"
    ctl._ensure_media_input(ws)
    assert ctl.hidden_file() is None                # 意图 3 实况 9→降级清


def test_preload_forces_hidden_disabled(tmp_path):
    """预载前强制隐藏侧归位：用户手开过 B 侧可见时，装载即自动播出叠画
    （审计 P2-7）——preload 第一步先把隐藏侧 SetSceneItemEnabled=False。"""
    ctl, ws = _ab_ctl(tmp_path)
    ws.items["舞台视频 B"][1] = True                 # 模拟用户手开了 B 侧
    assert ctl.preload("3.mp4") is True
    assert ws.items["舞台视频 B"][1] is False        # 已归位再装载
    assert ctl.hidden_file() == "3.mp4"


def test_item_id_scene_scoped(tmp_path):
    """场景项缓存带 scene：用户切节目场景后同名项 id 不同，值里记 scene
    不符即重建（防旧场景 id 打新场景被拒断链，审计 P2-2）。"""

    class _W(_FakeWS):
        def __init__(self):
            super().__init__()
            self.scenes = {"S": dict(self.items), "T": None}
            self.cur = "S"
        def request(self, kind, payload=None, **kw):
            if kind == "GetCurrentProgramScene":
                self.calls.append((kind, payload))
                return {"currentProgramSceneName": self.cur}
            if kind == "GetSceneItemList":
                self.calls.append((kind, payload))
                if payload["sceneName"] == "T" and self.scenes["T"] is None:
                    self.scenes["T"] = {}           # 新场景没有媒体源项
                    return {"sceneItems": []}
                return {"sceneItems": [
                    {"sourceName": n, "sceneItemId": v[0] + 100,
                     "sceneItemEnabled": v[1]}
                    for n, v in self.scenes[payload["sceneName"]].items()]}
            return super().request(kind, payload, **kw)

    ctl = ObsController({})
    ws = _W()
    ctl._ensure_media_input(ws)
    id_s = ctl._item_id(ws, "S", "舞台视频 B")
    ws.cur = "T"                                    # 用户切了节目场景
    ctl._ensure_media_input(ws)                     # 重连校准发现 T 场景
    id_t = ctl._item_id(ws, "T", "舞台视频 B")
    assert id_s != id_t                             # 不同场景不同 id


def test_retire_names_removes_old_pair(tmp_path):
    """改名清理：旧 A/B/默认源输入连同场景项删除、缓存作废；删除后就地
    重跑校准补建新名三源（防改名后首次媒体动作对不存在输入报错断链，
    审计 P1-1）。"""
    ctl, ws = _ab_ctl(tmp_path)
    old_d = ctl._d_name()
    ctl.cfg["mediaInput"] = "新名"                   # 模拟热应用先改了名
    assert ctl.retire_names("舞台视频") is True
    assert "舞台视频" not in ws.items                # 旧三源已删
    assert old_d not in ws.items
    assert "新名" in ws.items and "新名 B" in ws.items \
        and "新名 默认" in ws.items                  # 新三源就地补建
    assert "舞台视频" not in ctl._item_ids
    assert ctl._item_ids["新名"][0] == "S"
    # 显式 RemoveSceneItem 必须真的发出（不是靠 RemoveInput 级联兜底）：
    # 生产端吞掉协议错误，只有形状严格 + 计数才能验出坏负载
    rm = [c for c in ws.calls
          if c[0] == "RemoveSceneItem" and c[1].get("sceneName") == "S"]
    assert len(rm) == 3, rm                          # 旧 A、旧 B、旧默认各一条


def test_c2_transaction():
    """C2 预载事务（docs/VJ设计与演出复查.md §5.7）：
    on 开事务 → 事务内槽位选唯一目标 → off 提交上屏；
    无事务时槽位单发=旧行为直触发；同事务后到覆盖前到；
    off 无目标 no-op；102 熄屏不受修饰且取消事务；取消后不提交不上屏。"""

    class _Ctl:
        def __init__(self):
            self.cfg = {}
            self.pre = []
            self.loops = []
            self.sets = []
            self.commits = []
            self.stops = 0
            self.gen_bumps = 0
            self.hidden = None
            self.last_error = ""
        def preload(self, f, loop=False):
            self.pre.append(f)
            self.loops.append(loop)
            self.hidden = f
            return True
        def hidden_file(self):
            return self.hidden
        def commit_preload(self):
            self.commits.append((self.hidden, self.loops[-1]
                                 if self.loops else False))
            f = self.hidden
            self.hidden = None
            return f
        def bump_media_gen(self):
            self.gen_bumps += 1
        def clear_pending_preload(self):
            self.hidden = None
        def loop_for(self, f):                  # 借真实现（只摸 self.cfg）
            return ObsController.loop_for(self, f)
        def set_media(self, f, loop):
            self.sets.append((f, loop))
            return True
        def stop_media(self):
            self.stops += 1
            return True

    def fresh():
        ctl = _Ctl()
        sync = mb.TransportSync(ctl)
        lines = []
        on = mb.note_handler(ctl, sync, report=lines.append)
        return ctl, sync, on, lines

    def wait(cond, sec=2):
        deadline = time.time() + sec
        while time.time() < deadline:
            if cond():
                return True
            time.sleep(0.005)
        return False

    # 1) C2 on + 槽位 → off：装载到隐藏侧并提交上屏，不记磁吸窗
    ctl, sync, on, lines = fresh()
    on(48, 100)
    on(74, 100)                                  # 槽位3
    assert wait(lambda: ctl.pre == ["3.mp4"])
    assert ctl.commits == [] and sync._last_note == 0.0
    on.note_off(48)
    assert wait(lambda: ctl.commits == [("3.mp4", False)])
    assert wait(lambda: sync.video_state == "playing"
                and sync.current_video == "3.mp4")
    assert ctl.sets == []                        # 提交走 commit 不走 set_media
    assert any("C2 提交 → 上屏3.mp4" in ln for ln in lines)

    # 2) 同事务两个槽位：只有最后目标可提交（事件不被静默吞掉）
    ctl, _sync, on, _lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on(73, 100)
    assert wait(lambda: ctl.pre == ["3.mp4", "2.mp4"])
    on.note_off(48)
    assert wait(lambda: ctl.commits == [("2.mp4", False)])

    # 3) off 时没有目标：无操作、不报错
    ctl, _sync, on, _lines = fresh()
    on(48, 100)
    on.note_off(48)
    time.sleep(0.08)
    assert ctl.commits == [] and ctl.sets == []

    # 4) 无 C2 事务时槽位单发 = 旧行为直接触发（记磁吸窗）
    ctl, sync, on, _lines = fresh()
    on(76, 100)
    assert wait(lambda: ctl.sets == [("5.mp4", False)])
    assert sync._last_note > 0.0 and ctl.commits == []

    # 5) 102 熄屏不受 C2 修饰，且取消事务（off 不再提交）
    ctl, sync, on, _lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on(102, 100)
    assert wait(lambda: ctl.stops == 1)
    assert wait(lambda: sync.video_state == "stopped")
    on.note_off(48)
    time.sleep(0.08)
    assert ctl.commits == [] and ctl.pre == ["3.mp4"]

    # 6) 显式取消（停止/回零/全停/换工程）：不提交、不卡键，
    #    之后的槽位音符回到旧触发语义
    ctl, sync, on, lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on.cancel_transaction("取消")
    assert wait(lambda: any("C2 预载事务已取消" in ln for ln in lines))
    on.note_off(48)                              # 迟到的 off：不提交
    time.sleep(0.08)
    assert ctl.commits == []
    on(74, 100)                                  # C2 未按住：正常触发
    assert wait(lambda: ctl.sets == [("3.mp4", False)])

    # 7) 取消会作废已发往 OBS 的在途提交（bump 代际）
    ctl, _sync, on, _lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    n0 = ctl.gen_bumps
    on.cancel_transaction("全停")
    assert ctl.gen_bumps == n0 + 1
    assert ctl.commits == []

    # 8) 提交后目标清空：重复 off 不会再上屏
    ctl, _sync, on, _lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on.note_off(48)
    assert wait(lambda: ctl.commits == [("3.mp4", False)])
    on.note_off(48)
    time.sleep(0.08)
    assert len(ctl.commits) == 1

    # 9) 事件按到达时 C2 快照判定：C2 之前到达的槽位音符不被后来的
    #    C2 改判成预载
    ctl, _sync, on, _lines = fresh()
    on(77, 100)                                  # 槽位6（C2 尚未按下）
    on(48, 100)                                  # 紧随其后的 C2 on
    assert wait(lambda: ctl.sets == [("6.mp4", False)])
    assert ctl.pre == []
    on.note_off(48)

    # 10) 提交失败（未就绪/被作废）：不记在播，旧画面保留由 ctl 层负责
    class _Bad(_Ctl):
        def commit_preload(self):
            self.last_error = "预载视频 8.0s 未就绪，旧画面保留"
            return "not_ready"
    ctl = _Bad()
    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on.note_off(48)
    assert wait(lambda: any("C2 提交未就绪" in ln for ln in lines))
    assert sync.video_state != "playing"

    # 11) 走带停止沿晚识别：边沿之后才开的合法事务不被取消
    ctl, _sync, on, _lines = fresh()
    on(48, 100)
    on(74, 100)
    assert wait(lambda: ctl.pre == ["3.mp4"])
    on.cancel_transaction("走带停止取消", before=time.time() - 10)
    on.note_off(48)
    assert wait(lambda: ctl.commits == [("3.mp4", False)])


def test_commit_preload_ready_and_cancel(tmp_path):
    """obs_ctrl 提交路径：
    1) 就绪（PLAYING+游标前进）才交换，成功后隐藏侧目标清零；
    2) 游标不动（到末帧的旧文件）不算就绪 → not_ready，旧画面保留；
    3) 代际递增（熄屏/全停）作废在途提交，不交换；
    4) 切换 OBS 节目场景后按实况校准活动侧，不隐藏可见源。"""
    import obs_ctrl as oc

    class _W(_FakeWS):
        def __init__(self):
            super().__init__()
            self.cursor = 0
            self.state = "OBS_MEDIA_STATE_PLAYING"
            self.scene = "S"
        def request(self, kind, payload=None, **kw):
            if kind == "GetCurrentProgramScene":
                return {"currentProgramSceneName": self.scene}
            if kind == "GetMediaInputStatus":
                self.cursor += 5
                return {"mediaState": self.state,
                        "mediaCursor": self.cursor}
            return super().request(kind, payload, **kw)

    ctl, ws = _ab_ctl(tmp_path)
    ws2 = _W()
    ctl._ws = ws2
    ctl._item_ids = {}
    ctl._ensure_media_input(ws2)
    assert ctl.preload("3.mp4") is True
    res = ctl.commit_preload()
    assert res == "3.mp4"
    assert ctl._active == "B"
    assert ctl.hidden_file() is None
    assert ws2.items["舞台视频 B"][1] is True
    assert ws2.items["舞台视频"][1] is False

    # 游标不前进：不是就绪，旧画面保留（不交换）
    class _Stuck(_W):
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": 0}
            return super().request(kind, payload, **kw)

    sql = ObsController({"videoRoot": str(tmp_path / "v")})
    w3 = _Stuck()
    sql._ws = w3
    sql._ensure_media_input(w3)
    assert sql.preload("4.mp4") is True
    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 0.3
    try:
        res = sql.commit_preload()
    finally:
        oc.PRELOAD_READY_TIMEOUT = old
    assert res == "not_ready"
    assert sql._active == "A"              # 未交换
    assert sql.hidden_file() == "4.mp4"    # 目标保留供重试
    # 失败后新侧必须关回去：开着=两源同屏，目标画面已在旧画面上（失败
    # 口径是「旧画面保留」，且记账侧未翻=可见性与记账分叉）
    assert w3.items["舞台视频"][1] is True
    assert w3.items["舞台视频 B"][1] is False

    # 代际递增作废在途提交：提交进行中熄屏（真实时序），立即放弃
    class _Slow(_FakeWS):
        def __init__(self, on_restart):
            super().__init__()
            self.on_restart = on_restart
        def request(self, kind, payload=None, **kw):
            if kind == "TriggerMediaInputAction" and self.on_restart:
                self.on_restart()
            return super().request(kind, payload, **kw)

    ctl2 = ObsController({"videoRoot": str(tmp_path / "v")})
    fired = []
    w4 = _Slow(lambda: (ctl2.bump_media_gen(), fired.append(1)))
    ctl2._ws = w4
    ctl2._ensure_media_input(w4)
    assert ctl2.preload("3.mp4") is True
    old_t = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 5.0        # 若未快速中止，测试会明显变慢
    try:
        t0 = time.time()
        res = ctl2.commit_preload()
        cost = time.time() - t0
    finally:
        oc.PRELOAD_READY_TIMEOUT = old_t
    assert fired == [1]
    assert res == "cancel" and cost < 1.0
    assert ctl2._active == "A"

    # 切场景后校准：新场景只有 A 可见 → 活动侧认 A，
    # 预载不应隐藏 A
    ctl3, w5 = _ab_ctl(tmp_path)
    ctl3._active = "B"                     # 旧记账：B 在前台
    class _Scene(_FakeWS):
        def __init__(self):
            super().__init__()
            self.items = {"舞台视频": [7, True], "舞台视频 B": [9, False]}
    ws6 = _Scene()
    ctl3._ws = ws6
    ctl3._item_ids = {}
    ctl3._sync_active_from_scene(ws6)
    assert ctl3._active == "A"             # 按实况改成 A


def test_commit_bounded_and_cancel_wins(tmp_path):
    """提交必须有界：未就绪时最多等 PRELOAD_READY_TIMEOUT 就放弃，不能
    无限占锁；且等待期间代际作废（全停/熄屏）能让提交立即中止。"""
    import obs_ctrl as oc

    class _Stuck(_FakeWS):
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": 0}      # 游标永不前进=未就绪
            return super().request(kind, payload, **kw)

    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    ctl = ObsController({"videoRoot": str(root)})
    w = _Stuck()
    ctl._ws = w
    ctl._ensure_media_input(w)
    assert ctl.preload("3.mp4") is True

    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 1.0
    try:
        t0 = time.time()
        res = ctl.commit_preload()
        cost = time.time() - t0
    finally:
        oc.PRELOAD_READY_TIMEOUT = old
    assert res == "not_ready"
    assert cost < 2.0, cost          # 有界，不是无限等待

    # 代际作废：等待中被全停打断 → 立即返回 cancel
    ctl2 = ObsController({"videoRoot": str(root)})
    w2 = _Stuck()
    ctl2._ws = w2
    ctl2._ensure_media_input(w2)
    assert ctl2.preload("3.mp4") is True
    import threading as _th
    oc.PRELOAD_READY_TIMEOUT = 5.0
    try:
        box = {}
        def run():
            box["res"] = ctl2.commit_preload()
        t = _th.Thread(target=run, daemon=True)
        t.start()
        time.sleep(0.25)
        ctl2.bump_media_gen()        # 等价于全停已发生
        t.join(3)
        assert box.get("res") == "cancel", box
    finally:
        oc.PRELOAD_READY_TIMEOUT = old


def test_ready_inline_persistent_ended_fails_fast(tmp_path):
    """READY 持续 ENDED 超过宽限即失败，不空转整个超时（P1-4：按住超过
    片长时不该冻结 VJ worker 8 秒）。

    注意：首次读到 ENDED **不能**立即失败——A/B 换切两轮后隐藏侧残留
    上一轮播放的 ENDED，RESTART 要等 OBS 下一视频 tick 才生效。旧实现
    首次即判死，导致第 3 次起预载提交静默失败（P0，见下一条测试）。"""
    import obs_ctrl as oc

    class _Ended(_FakeWS):
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_ENDED"}
            return super().request(kind, payload, **kw)

    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    ctl = ObsController({"videoRoot": str(root)})
    w = _Ended()
    ctl._ws = w
    ctl._ensure_media_input(w)
    assert ctl.preload("3.mp4") is True
    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 3.0
    try:
        t0 = time.time()
        res = ctl.commit_preload()
        cost = time.time() - t0
    finally:
        oc.PRELOAD_READY_TIMEOUT = old
    assert res == "not_ready"
    assert cost < 1.0, cost        # 过宽限即失败，不等满 3s


def test_ready_accepts_stale_ended_then_playing(tmp_path):
    """P0 回归：A/B 换切两轮之后，每一侧都播过——源被 deactivate 时停在
    ENDED，而预载只改文件路径不复位该 state；开可见与 RESTART 都要等
    OBS 下一个视频 tick。头一两次轮询读到残留 ENDED 属正常，必须继续等
    到 PLAYING，否则「第 3 次起每次 C2 提交都静默失败」（松开无反应）。"""
    import obs_ctrl as oc

    class _Stale(_FakeWS):
        def __init__(self):
            super().__init__()
            self.n = 0
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                self.n += 1
                if self.n <= 2:           # 残留 1-2 拍
                    return {"mediaState": "OBS_MEDIA_STATE_ENDED"}
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": self.n * 5}
            return super().request(kind, payload, **kw)

    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    ctl = ObsController({"videoRoot": str(root)})
    w = _Stale()
    ctl._ws = w
    ctl._ensure_media_input(w)
    assert ctl.preload("3.mp4") is True
    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 3.0
    try:
        res = ctl.commit_preload()
    finally:
        oc.PRELOAD_READY_TIMEOUT = old
    assert res == "3.mp4", res        # 残留 ENDED 不算失败
    assert ctl._active == "B"         # 正常换切
    assert w.items["舞台视频 B"][1] is True
    assert w.items["舞台视频"][1] is False


def test_commit_rejects_stale_hidden_target(tmp_path):
    """隐藏侧残留上一事务的文件（本事务目标装载失败）时不得冒充上屏：
    用户选槽位 4、屏上出现 3 属演出事故（P1-6）。用真实 ObsController
    走 commit_preload，验证 midi_bridge 的目标比对把它拦下。"""
    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")       # 只有 3 存在，4 缺失

    ctl = ObsController({"videoRoot": str(root)})
    w = _FakeWS()
    ctl._ws = w
    ctl._ensure_media_input(w)

    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)

    # 上一事务残留：直接预载 3（模拟上一个事务没提交也没取消）
    assert ctl.preload("3.mp4") is True
    # 新事务选槽位 4（对应 4.mp4，缺文件 → 装载失败，隐藏侧仍是 3）
    on(48, 100)
    on(76, 100)                              # 76 → 5.mp4，同样缺文件
    on.note_off(48)
    deadline = time.time() + 4
    while time.time() < deadline:
        if any("隐藏侧残留" in ln for ln in lines):
            break
        time.sleep(0.02)
    assert any("隐藏侧残留" in ln for ln in lines), lines
    assert sync.video_state != "playing"     # 不得把残留当目标上屏


def test_commit_accepts_descriptive_filename(tmp_path):
    """README 支持的「N 描述.mp4」命名必须能提交：名义名 3.mp4 解析到
    「3 开场钢琴.mp4」，只比 basename 会把这类用户全部误拒（B3）。"""
    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3 开场钢琴.mp4").write_bytes(b"x")

    class _Play(_FakeWS):
        def __init__(self):
            super().__init__()
            self._n = 0
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                self._n += 1
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": self._n * 5}   # 游标前进=真就绪
            return super().request(kind, payload, **kw)

    ctl = ObsController({"videoRoot": str(root)})
    w = _Play()
    ctl._ws = w
    ctl._ensure_media_input(w)

    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)
    on(48, 100)
    on(74, 100)                     # 74 → 名义 3.mp4
    on.note_off(48)
    deadline = time.time() + 5
    while time.time() < deadline and sync.video_state != "playing":
        time.sleep(0.02)
    assert sync.video_state == "playing", lines
    assert not any("残留" in ln for ln in lines), lines


def test_natural_sort():
    assert sorted(["10 a", "2 a", "1 a"], key=natural_key) == \
        ["1 a", "2 a", "10 a"]


def _cycle_rec(side, sec):
    """按真实 .cpr 记录布局构造定位条记录（字节模式来自全库实测）。"""
    return ("Cycle %s" % side).encode() + b"\x00" \
        + b"\x00\x02\x00\x06\x00\x00\x00\x02" \
        + struct.pack(">I", 5) + b"Time\x00" + b"\x00\x04" \
        + struct.pack(">d", sec)


def _fake_cpr(magic, left, right):
    return magic + b"\x00" * 8 + _cycle_rec("Left", left) \
        + _cycle_rec("Right", right)


def test_cpr_duration():
    for magic in (b"RIF2", b"RIFF"):
        with tempfile.NamedTemporaryFile(suffix=".cpr", delete=False) as f:
            f.write(_fake_cpr(magic, 10.0, 250.5))
            path = f.name
        try:
            assert cpr_meta.read_duration(path) == 240.5   # 右-左=时长
        finally:
            os.unlink(path)

    with tempfile.NamedTemporaryFile(suffix=".cpr", delete=False) as f:
        f.write(_fake_cpr(b"RIF2", 0.0, 0.0))              # 未设定位条
        path = f.name
    try:
        assert cpr_meta.read_duration(path) is None
    finally:
        os.unlink(path)

    with tempfile.NamedTemporaryFile(suffix=".cpr", delete=False) as f:
        f.write(b"JUNKJUNKJUNK")
        path = f.name
    try:
        assert cpr_meta.read_duration(path) is None        # 非法头
    finally:
        os.unlink(path)

    assert cpr_meta.fmt_mmss(213.7) == "3:33"
    assert cpr_meta.fmt_mmss(None) == "未知"
    assert cpr_meta.parse_mmss("3:33") == 213
    assert cpr_meta.parse_mmss("213") == 213.0
    assert cpr_meta.parse_mmss("abc") is None
    assert cpr_meta.parse_mmss("") is None


def _fake_song(path, tracks, segs=(("TempoMapSegment", "start", "0", "0.5"),),
               bpm=None):
    """构造最小 .song（ZIP 容器 + song.xml/metainfo.xml）。

    tracks: [(轨名, [(tag, start|None, length), ...]), ...]；start=None 模拟
    Part 内部相对事件（应被跳过）。segs: 节拍图段 (标签, 起点属性名, 值,
    tempo 秒/拍)；bpm 非 None 时写 metainfo 兜底、且节拍图留空。"""
    ev = ""
    for name, events in tracks:
        body = "".join(
            '<%s %s length="%s" name="e%d"/>' % (
                tag, "" if s is None else 'start="%s"' % s, l, i)
            for i, (tag, s, l) in enumerate(events))
        ev += ('<MediaTrack mediaType="Audio" name="%s">'
               '<List x:id="Events">%s</List></MediaTrack>' % (name, body))
    if segs:
        tm = "".join('<%s %s="%s" tempo="%s"/>' % (t, attr, v, spb)
                     for t, attr, v, spb in segs)
        tempo_xml = "<TempoMap>%s</TempoMap>" % tm
    else:
        tempo_xml = "<TempoMap/>"
    song_xml = ('<Song><Attributes x:id="Root" length="300"/>%s%s</Song>'
                % (tempo_xml, ev))
    meta = ('<Info><Attribute id="Media:Tempo" value="%s"/></Info>' % bpm
            if bpm else "<Info/>")
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("Song/song.xml", song_xml)
        zf.writestr("metainfo.xml", meta)


def test_song_duration():
    # 基准：两轨事件取最大终点 × 秒/拍（120BPM=0.5）；占位 Root length=300
    # （无 start，不构成事件）不参与
    with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
        path = f.name
    try:
        _fake_song(path, [
            ("Piano", [("AudioEvent", "100", "200"), ("AudioEvent", "400", "40")]),
            ("Syn", [("AudioEvent", "50", "60")]),
        ])
        assert song_meta.read_duration(path) == 440 * 0.5
    finally:
        os.unlink(path)

    # Part 语义：容器（AudioPartEvent 有 start+length）计入；内部相对
    # 事件（无 start）跳过——容器终点已是绝对口径
    with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
        path = f.name
    try:
        _fake_song(path, [("Piano", [
            ("AudioPartEvent", "1000", "500"),
            ("AudioEvent", None, "9999")])])
        assert song_meta.read_duration(path) == 1500 * 0.5
    finally:
        os.unlink(path)

    # 节拍图兼容两代标签/属性名；多段线性换算
    for tag, attr in (("TempoMapSegment", "start"),
                      ("AudioTempoMapSegment", "offset")):
        with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
            path = f.name
        try:
            _fake_song(path, [("Piano", [("AudioEvent", "300", "100")])],
                       segs=((tag, attr, "0", "0.5"),
                             (tag, attr, "200", "0.25")))
            # 0-200 拍 @0.5s/拍 =100s；200-400 拍 @0.25 =50s → 150
            assert song_meta.read_duration(path) == 150.0
        finally:
            os.unlink(path)

    # 无节拍图时退回 metainfo BPM（60/90=0.6667s/拍）
    with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
        path = f.name
    try:
        _fake_song(path, [("Piano", [("AudioEvent", "0", "90")])],
                   segs=(), bpm=90)
        assert abs(song_meta.read_duration(path) - 60.0) < 1e-9
    finally:
        os.unlink(path)

    # 节拍与 BPM 都缺 → None（手填兜底）；坏包 → None
    with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
        path = f.name
    try:
        _fake_song(path, [("Piano", [("AudioEvent", "0", "10")])], segs=())
        assert song_meta.read_duration(path) is None
    finally:
        os.unlink(path)
    with tempfile.NamedTemporaryFile(suffix=".song", delete=False) as f:
        f.write(b"JUNK")
        path = f.name
    try:
        assert song_meta.read_duration(path) is None
    finally:
        os.unlink(path)

    # 真歌冒烟（存在才验，库根走 CUBE_S1_PROJECTS_ROOT 环境变量与 e2e 同源）：
    # 数值须落在勘查实证区间
    real = (pathlib.Path(os.environ.get("CUBE_S1_PROJECTS_ROOT", ""))
            / "LinGo" / "3.21演出" / "3.21演出.song")
    if real.exists():
        d = song_meta.read_duration(str(real))
        assert d and 1500 < d < 2200     # 25~37 分钟界内（对表前宽松界）


def test_advance_watch():
    now = [1000.0]
    fired, stops = [], []
    w = advance.AdvanceWatch(lambda: fired.append(1),
                             on_stop_transport=lambda: stops.append(1),
                             clock_timeout=0.25, t=lambda: now[0])
    w.set_armed(True)
    w.poll()
    assert fired == [] and stops == []          # 没有时码不介入
    w.set_duration(100.0)
    for i in range(101):                        # 播 100 秒（位置逐秒前推）
        now[0] = 1000.0 + i
        w.on_position(float(min(i, 100)))
    w.poll()                                    # 仍在播但位置到时长
    assert len(stops) == 1 and not fired        # 程序发停止键
    w.poll()
    assert len(stops) == 1                      # 3 秒内不重试
    for i in range(1, 5):                       # 停止没生效，位置继续走
        now[0] = 1100.0 + i
        w.on_position(100.0 + i)
    w.poll()
    assert len(stops) == 2                      # 3 秒后重试停止
    for i in range(5, 11):
        now[0] = 1100.0 + i
        w.on_position(100.0 + i)
    now[0] = 1112.0                             # 停止生效：断流
    w.poll()
    assert len(fired) == 1                      # 位置 100 ≥ 99 → 推进
    w.poll()
    assert len(fired) == 1                      # 只触发一次

    w.reset()                                   # 换歌 → 纪元复位（位置未知）
    now[0] = 2000.0
    w.poll()
    assert len(fired) == 1                      # 位置未知不推进
    w.set_duration(50.0, 7.0)                   # 左定位条 7 秒
    for i in range(1, 11):                      # 位置 8→17（歌内 1→10）
        now[0] = 2000.0 + i
        w.on_position(7.0 + i)
    now[0] = 2015.0                             # 断流（不到时长就停）
    w.poll()
    assert len(fired) == 1                      # 歌内 10 < 47.5 → 不推进
    assert w.played() == 10.0                   # 已播 = 位置−左定位条

    w.set_armed(False)                          # 取消勾选 → 彻底不推进
    now[0] = 2116.0
    w.on_position(60.0)
    now[0] = 2200.0
    w.poll()
    assert len(fired) == 1


def test_advance_full_frame_not_liveness():
    """全帧（停止/定位态补发）只更新位置，绝不当播放证据——否则部分主控
    停止期间补发的全帧会把断流伪装成在播（三态卡「播放中」+推进误判）。"""
    now = [1000.0]
    w = advance.AdvanceWatch(lambda: None, clock_timeout=0.25,
                             t=lambda: now[0])
    w.on_full_position(50.0)
    assert w.played() == 50.0
    assert not w.is_transport_live() and not w.ever_live()
    now[0] = 1001.0
    w.on_position(51.0)                         # QF 才是播放证据
    assert w.is_transport_live()
    now[0] = 1100.0                             # 断流后停止态拖播放头
    w.on_full_position(52.0)
    assert not w.is_transport_live()            # 不复活活跃
    assert w.played() == 52.0


def test_advance_suppress_and_duration_keep():
    """全停抑制推进且显示保持真值；播放中改时长不复位进度。"""
    now = [1000.0]
    fired, stops = [], []
    w = advance.AdvanceWatch(lambda: fired.append(1),
                             on_stop_transport=lambda: stops.append(1),
                             clock_timeout=0.25, t=lambda: now[0])
    w.set_armed(True)
    w.set_duration(100.0)
    now[0] = 1000.5
    w.on_position(99.0)
    w.suppress_advance()                        # 全停：本曲不再推进
    now[0] = 1200.0                             # 断流（位置在阈值线上）
    w.poll()
    assert fired == [] and stops == []
    assert w.played() == 99.0                   # 显示不归零
    w.set_duration(120.0)                       # 播放中改时长（手动/重识别）
    assert w.played() == 99.0                   # 进度不清零
    w.set_armed(True)                           # 全停后重勾自动推进：
    now[0] = 1202.0
    w.on_position(99.0)
    now[0] = 1500.0                             # 断流且位置 ≥99%（阈值线上）
    w.poll()
    assert fired == []                          # 本曲闩锁不因重勾解除


def test_project_title():
    # 标题版本名随工程保存版本变：15 存的 Cubase Pro，13.0.40 存的 Cubase Version …
    assert daw_ctrl.project_name_from_title(
        "Cubase Pro 工程 - アイドル") == "アイドル"
    assert daw_ctrl.project_name_from_title(
        "Cubase Version 13.0.40 工程 - TAIDADA") == "TAIDADA"
    assert daw_ctrl.project_name_from_title("记事本") is None
    assert daw_ctrl.project_name_from_title("") is None
    assert daw_ctrl.project_windows.__doc__  # 冒烟：识别函数可用


def test_advance_drag_to_end_while_paused_no_fire():
    """暂停态拖光标到曲尾（全帧位置）：显示跟随真值但不得触发推进——
    只有播放真实到达过曲尾（QF 点亮资格闩）才允许断流推进。"""
    now = [1000.0]
    fired = []
    w = advance.AdvanceWatch(lambda: fired.append(1), clock_timeout=0.25,
                             t=lambda: now[0])
    w.set_armed(True)
    w.set_duration(100.0)
    now[0] = 1000.5
    w.on_position(60.0)                 # 播到 60 秒暂停（<99%，闩不亮）
    now[0] = 1001.0
    w.on_full_position(99.5)            # 暂停态拖光标到曲尾
    now[0] = 1200.0                     # 断流一直成立
    w.poll()
    assert fired == []                  # 拖过去≠唱完了
    assert w.played() == 99.5           # 显示跟随真值
    now[0] = 1201.0
    w.on_position(99.5)                 # 从曲尾起播：QF 点亮资格闩
    now[0] = 1300.0                     # 播 0.5 秒断流
    w.poll()
    assert fired == [1]                 # 真唱到尾→断流→推进


def test_transport_blocked():
    """走带状态互锁（UX 防误触守卫，双底座一致）：已暂停按「暂停」、
    播放中按「播放/继续」、已停止按「停止/全停」均拦。rewind 永不拦。"""
    import setlist_gui as sg
    for ts in ("playing", "paused", "stopped"):
        assert not sg.transport_blocked("rewind", ts)
    assert sg.transport_blocked("pause", "playing") is False
    assert sg.transport_blocked("pause", "paused")
    assert sg.transport_blocked("pause", "stopped")
    assert sg.transport_blocked("play", "stopped") is False
    assert sg.transport_blocked("play", "paused") is False
    assert sg.transport_blocked("play", "playing")
    assert sg.transport_blocked("resume", "paused") is False
    assert sg.transport_blocked("resume", "stopped") is False
    assert sg.transport_blocked("resume", "playing")
    assert sg.transport_blocked("stop", "playing") is False
    assert sg.transport_blocked("stop", "paused")
    assert sg.transport_blocked("stop", "stopped")


def test_pedal_pause_toggle():
    """踩钉「暂停/继续」按走带态选发：playing→暂停、paused→继续、
    stopped→发「暂停」（走互锁拦截）——踩钉不意外起播（起播有「开始」）。"""
    import setlist_gui as sg
    app = sg.App.__new__(sg.App)         # 绕构造：只测分发选发
    sent, navigated, panicked = [], [], []
    app._transport = sent.append
    app._prev = lambda: navigated.append("prev")
    app._next = lambda: navigated.append("next")
    app._panic = lambda: panicked.append("panic")
    for ts, want in (("playing", ["pause"]), ("paused", ["resume"]),
                     ("stopped", ["pause"])):
        app._transport_state = lambda ts=ts: ts
        app._pedal_action("pause")
        assert sent == want, (ts, sent)
        sent.clear()
    for action, nav in (("prev", "prev"), ("next", "next")):
        app._pedal_action(action)
        assert navigated == [nav]
        navigated.clear()
    app._pedal_action("panic")
    assert panicked == ["panic"]


def test_clock_port():
    """时码端口独立配置：预置配置必须直填时码端口（空/缺键=时码监听停用，
    走带三态/已播/自动推进全不可用——不许手滑清空静默下线）。另以源码
    锚断言接线（持久化/热切换/基线复位/解码器居中分髮）不回归。"""
    src = open(pathlib.Path(__file__).resolve().parents[1]
               / "setlist_gui.py", encoding="utf-8").read()
    # hint 读取 + 持久化 + 热切换
    assert 'cfg.get("clockPortHint")' in src
    assert "self.clock_port = mb.MidiIn(" in src
    assert "self.sync.reset()" in src            # 换口走带基线复位
    # MTC 接线：解码器分髮（QF 活跃/位置/全帧三路），不直连 on_clock
    assert "mtc.Decoder(on_qf=self.sync.on_clock" in src
    assert "on_mtc=self.mtc.feed, on_f8=self.mtc.note_f8" in src
    assert "on_sysex=self.mtc.full_frame" in src
    assert "on_clock=lambda" not in src          # 旧脉冲直连已根除
    # 持久化：web 路径逐键落 flags
    assert 'flags["clockPortHint"] = ck' in src
    for f in ("config.example.json",):
        cfg = json.load(open(pathlib.Path(__file__).resolve().parents[1] / f,
                             encoding="utf-8"))
        assert cfg.get("clockPortHint"), "%s 缺 clockPortHint" % f


def test_daw_backends():
    # 双底座事实表：Cubase 默认激活；S1 换表后标题解析跟随，用时还原
    assert daw_ctrl.ACTIVE is daw_ctrl.CUBASE
    assert daw_ctrl.FACTS["cubase"]["song_ext"] == ".cpr"
    s1 = daw_ctrl.FACTS["studioone"]
    assert s1["song_ext"] == ".song" and s1["probe_duration"]  # song_meta ZIP 解析
    assert s1.get("via_mr") and daw_ctrl.CUBASE.get("via_mr")  # 双底座走 MR
    assert s1.get("close_before_open") is False  # S1 同窗换歌不走 _close
    daw_ctrl.set_active(s1)
    try:
        assert daw_ctrl.project_name_from_title("Studio One - 優しい彗星") \
            == "優しい彗星"
        assert daw_ctrl.project_name_from_title("Studio One") is None  # Start 页
        assert daw_ctrl.project_name_from_title("记事本") is None
        # 切歌完成判定容忍脏星：手动改过的工程切走再切回，S1 保留未保存
        # 修改、连星一起恢复（真机 2026-09-29）——按星零容忍会卡满 120s
        assert daw_ctrl.title_matches("優しい彗星", "Studio One - 優しい彗星")
        assert daw_ctrl.title_matches("優しい彗星", "Studio One - 優しい彗星*")
        assert not daw_ctrl.title_matches("優しい彗星",
                                          "Studio One - 優しい彗星X")
        assert not daw_ctrl.title_matches("優しい彗星", "Studio One - 優しい")
    finally:
        daw_ctrl.set_active(daw_ctrl.CUBASE)


def test_daw_settings_compat():
    # config 兼容：旧 cubase 段（cubaseExe 键）→ dawSettings 子段优先、
    # 键名迁移
    import setlist_gui as sg
    s = sg.daw_settings({"cubase": {"cubaseExe": "C:/x.exe",
                                    "projectsRoot": "P"}}, "cubase")
    # 「/」输入读出统一成本机反斜杠（显示/落库一口径）
    assert s["dawExe"] == "C:\\x.exe" and s["projectsRoot"] == "P"
    # 子段优先；平铺旧键只迁给活跃底座（daw 键所指）——迁给另一底座
    # = Cubase exe 泄漏给 S1（真机事故：S1 自检拉起 Cubase）
    s = sg.daw_settings({"daw": "cubase",
                         "dawSettings": {"cubase": {"dawExe": "SUB"},
                                         "dawExe": "FLAT"}}, "cubase")
    assert s["dawExe"] == "SUB"
    s = sg.daw_settings({"daw": "cubase",
                         "dawSettings": {"dawExe": "FLAT-CB"}}, "cubase")
    assert s["dawExe"] == "FLAT-CB"
    # 底座隔离回归：cubase 遗留键（平铺/旧段/cubaseExe 别名）绝不能
    # 泄漏给 S1 底座——否则 S1 版启动自检会把 Cubase 拉起来（真机事故）
    s = sg.daw_settings({"daw": "cubase",
                         "dawSettings": {"dawExe": "C:/Cubase.exe"}},
                        "studioone")
    assert "Cubase" not in s["dawExe"]
    s = sg.daw_settings({"dawSettings": {"cubaseExe": "C:/Cubase.exe"}},
                        "studioone")
    assert "Cubase" not in s["dawExe"]
    s = sg.daw_settings({"cubase": {"cubaseExe": "C:/Cubase.exe",
                                    "projectsRoot": "CubaseLib"}},
                        "studioone")
    assert "Cubase" not in s["dawExe"] and s["projectsRoot"] != "CubaseLib"
    assert sg.scan_library.__doc__  # 冒烟：库扫描签名可用


def test_kbd_auto():
    # 端口匹配收紧：loopMIDI 端口全名，不得再宽匹配误开 Keyboard Automation
    assert mb.PORT_HINT == "loopMIDI Port"
    assert mb._pick([(0, "Keyboard Automation"), (1, "loopMIDI Port")])[1] \
        == "loopMIDI Port"

    # 模式推断（官方 Bank Map：85=Performance→PERFORM，其余含 GM 组→PATCH）
    # GM 组不进 GM 模式：GM Patch/鼓本质是 patch 组，进 GM 模式反被模板
    # Performance 默认音色顶掉 BS/PC（2026-11-19 真机翻案）
    assert juno_p.mode_for_msb(85) == 1
    assert juno_p.mode_for_msb(87) == 0
    assert juno_p.mode_for_msb(121) == 0
    assert juno_p.mode_for_msb(63) == 0
    assert juno_p.mode_for_msb(120) == 0
    assert juno_p.mode_for_msb(None) is None

    # 模式 SysEx：F0 41 dev 00 00 3A 12 01 00 00 00 mode ck F7（校验和实测值）
    for mode, ck in ((0, 0x7F), (1, 0x7E), (2, 0x7D), (3, 0x7C), (4, 0x7B)):
        sx = juno_p.mode_sysex(mode)
        assert len(sx) == 14 and sx[0] == 0xF0 and sx[-1] == 0xF7
        assert sx[7:11] == bytes([0x01, 0x00, 0x00, 0x00])
        assert sx[11] == mode and sx[12] == ck

    # 序列路由：Performance 组走 perfCh(16→状态字节 BF/CF)，Patch 组走 patchCh(1→B0/C0)
    cfg = dict(patchCh=1, perfCh=16, deviceId=0x10)
    m85 = juno_p.switch_msgs({"msb": 85, "lsb": 64, "pc": 3}, cfg)
    assert m85[0][0] == "long" and m85[0][1][12] == 0x7E        # PERFORM SysEx
    assert m85[1][1] == (0xBF | 85 << 16)                       # CC0 在 16 通道
    assert m85[2][1] == (0xBF | 32 << 8 | 64 << 16)             # CC32
    assert m85[3][1] == 0xCF | 3 << 8                           # PC 在 16 通道
    m87 = juno_p.switch_msgs({"msb": 87, "lsb": 73, "pc": 0}, cfg)
    assert m87[0][1][12] == 0x7F                                # PATCH SysEx
    assert m87[3][1] == 0xC0                                    # PC 在 1 通道
    m121 = juno_p.switch_msgs({"msb": 121, "lsb": 1, "pc": 80}, cfg)
    assert m121[0][1][12] == 0x7F          # GM 组同 PATCH SysEx，不进 GM 模式
    assert m121[3][1] == 0xC0 | 80 << 8    # PC 在 1 通道（patchCh）
    mpc = juno_p.switch_msgs({"pc": 7}, cfg)                  # 纯 PC：无 SysEx
    assert len(mpc) == 1 and mpc[0][1] == 0xC0 | 7 << 8

    # 捕获配对：BS 先到；PC 持续覆盖（持续录制语义），停止时保存最后一个
    cap = kbd_auto.SlotCapture()
    cap.feed(0xB0, 0, 85)
    cap.feed(0xB0, 32, 64)
    assert cap.slot is None
    cap.feed(0xC0, 40, 0)
    assert cap.slot == {"pc": 40, "msb": 85, "lsb": 64}
    cap.feed(0xC0, 41, 0)               # 类别内滚动：覆盖为最新
    assert cap.slot == {"pc": 41, "msb": 85, "lsb": 64}
    cap2 = kbd_auto.SlotCapture()
    cap2.feed(0x90, 60, 100)            # 音符不收
    cap2.feed(0xB1, 7, 100)             # 无关 CC 不收
    cap2.feed(0xC5, 5, 0)               # 任意通道的 PC 都定格
    assert cap2.slot == {"pc": 5}
    # PC 先到 BS 后到：回写配对（终态=最后一组而非新旧混搭）
    cap3 = kbd_auto.SlotCapture()
    cap3.feed(0xC0, 40, 0)
    cap3.feed(0xB0, 0, 87)
    cap3.feed(0xB0, 32, 1)
    assert cap3.slot == {"pc": 40, "msb": 87, "lsb": 1}
    cap3.feed(0xC0, 41, 0)              # 随后 PC 覆盖仍带最新 bank
    assert cap3.slot == {"pc": 41, "msb": 87, "lsb": 1}

    # 持久化 roundtrip（tempdir 充当工程文件夹）
    with tempfile.TemporaryDirectory() as d:
        cpr = os.path.join(d, "x.cpr")
        pathlib.Path(cpr).write_bytes(b"")
        assert kbd_auto.load_slots(cpr) == {}
        kbd_auto.save_slots(cpr, {72: {"msb": 85, "lsb": 64, "pc": 3},
                                  75: {"pc": 5}})
        s = kbd_auto.load_slots(cpr)
        assert s[72] == {"msb": 85, "lsb": 64, "pc": 3} and s[75] == {"pc": 5}
        assert "keyboard_automation.json" in os.listdir(d)

    # 展示
    assert juno_p.describe({"msb": 85, "lsb": 64, "pc": 3}) == \
        "PERF PRST:004"
    assert juno_p.describe({"msb": 93, "pc": 4}) == "EXP:0005"
    assert juno_p.describe({"msb": 0, "pc": 0}) == "GM:0001"
    assert juno_p.describe(None) == "未设置"
    assert kbd_auto.note_name(60) == "C3" and kbd_auto.note_name(69) == "A3"
    assert kbd_auto.note_name(72) == "C4" and kbd_auto.note_name(84) == "C5"
    assert kbd_auto.note_name(102) == "F#6"

    # 同名多口消歧：两只同型号无线 MIDI 盒在 winmm 是两个完全同名的口，
    # dev 序号决定落位（键盘自动化窗设备下拉选择即写此键）
    devs = [(0, "Rubix24"), (1, "USB-Midi"), (2, "USB-Midi"), (3, "JUNO-DS")]
    assert kbd_auto.pick_hit(devs, "USB-Midi") == (1, "USB-Midi")
    assert kbd_auto.pick_hit(devs, "USB-Midi", 1) == (2, "USB-Midi")
    assert kbd_auto.pick_hit(devs, "USB-Midi", 5) == (2, "USB-Midi")   # 越界收敛
    assert kbd_auto.pick_hit(devs, "USB-Midi", -1) == (1, "USB-Midi")  # 负数钳0
    assert kbd_auto.pick_hit(devs, "JUNO-DS") == (3, "JUNO-DS")   # 有线全名不误配
    assert kbd_auto.pick_hit(devs, "AX-09") is None
    # 前缀重名口（"USB-Midi" 与 "USB-Midi 2" 并存）：下拉存的全名必须
    # 精确命中，不被子串语义抢到对方口上；宽 hint（JUNO）走子串回退
    pv = [(0, "USB-Midi 2"), (1, "USB-Midi")]
    assert kbd_auto.pick_hit(pv, "USB-Midi") == (1, "USB-Midi")
    assert kbd_auto.pick_hit(pv, "USB-Midi 2") == (0, "USB-Midi 2")
    # 宽 hint 子串回退排除 DAW CTRL 口（BS/PC 发进 DAW 控制协议口=静默失效）；
    # 全名精确命中不受限（显式选择优先）
    jd = [(0, "JUNO-DS"), (1, "JUNO-DS DAW CTRL")]
    assert kbd_auto.pick_hit(jd, "JUNO") == (0, "JUNO-DS")
    assert kbd_auto.pick_hit(jd, "JUNO-DS DAW CTRL") == (1, "JUNO-DS DAW CTRL")
    assert kbd_auto.pick_hit([(0, "JUNO-DS DAW CTRL")], "JUNO") is None
    assert kbd_auto.pick_hit([(0, "JUNO-DS")], "JUNO") == (0, "JUNO-DS")
    # 手编 config 的敌意 dev 收敛：脏类型不炸、不静默错绑（bool 排除——
    # true 静默等于 1 会错绑第 2 个同名口）
    assert kbd_auto.norm_dev("1") == 0 and kbd_auto.norm_dev(None) == 0
    assert kbd_auto.norm_dev(True) == 0 and kbd_auto.norm_dev(0.5) == 0
    assert kbd_auto.norm_dev(2) == 2
    assert kbd_auto.pick_hit(devs, "USB-Midi", "1") == (1, "USB-Midi")
    assert kbd_auto.pick_hit(devs, "USB-Midi", True) == (1, "USB-Midi")
    # 空/非字符串 hint = 显式未配置，不命中任何口（"" 子串恒真曾打到第一个口）
    assert kbd_auto.pick_hit(devs, "") is None
    assert kbd_auto.pick_hit(devs, None) is None
    assert kbd_auto.name_pos(devs, "USB-Midi", 2) == (2, 2)
    assert kbd_auto.name_pos(devs, "JUNO-DS", 3) == (1, 1)
    es = kbd_auto.device_entries(["Rubix24", "USB-Midi", "USB-Midi"])
    assert [e[0] for e in es] == ["Rubix24", "USB-Midi · 第1个",
                                  "USB-Midi · 第2个"]
    assert [e[2] for e in es] == [0, 0, 1]
    assert kbd_auto.device_entries([]) == []
    # 默认值带 dev=0：旧 config 无此键时单设备行为不变
    assert juno_p.MANIFEST["defaults"]["dev"] == 0 and ax_p.MANIFEST["defaults"]["dev"] == 0

    # 踩钉学习候选按琴口位次精确排除（同名盒世界按名排除会连同名真踩钉
    # 口一起误伤）：kb_ports=(inHint, dev) 在同一次枚举内经 pick_hit
    # 解析设备号排除；返回三元组（设备号, 名, 同名内位次）供 Learner
    # 重开 RawMidiIn 时原位落位——重开丢位次会把排除原样打回（R2-P2）；
    # EXCLUDE 兜底名单继续滤 JUNO/AX-09 系旧接法
    orig_in = pedal.mb._in_devices
    pedal.mb._in_devices = lambda: [(0, "USB-Midi"), (1, "USB-Midi"),
                                    (2, "loopMIDI Port"), (3, "踩钉CC")]
    try:
        assert pedal.learning_candidates(
            kb_ports=(("USB-Midi", 0), ("USB-Midi", 1))) == \
            [(3, "踩钉CC", 0)]
        assert pedal.learning_candidates() == \
            [(0, "USB-Midi", 0), (1, "USB-Midi", 1), (3, "踩钉CC", 0)]
        assert pedal.learning_candidates(
            kb_ports=(("JUNO", 0),)) == \
            [(0, "USB-Midi", 0), (1, "USB-Midi", 1), (3, "踩钉CC", 0)]
        # 位次与 RawMidiIn.pick_hit 精确命中闭合：候选 (1,"USB-Midi",1)
        # 重开时落到同一设备号
        assert kbd_auto.pick_hit(pedal.mb._in_devices(), "USB-Midi", 1) \
            == (1, "USB-Midi")
    finally:
        pedal.mb._in_devices = orig_in
    # IN 侧位次：无 inDev 走旧语义（同名跟随 dev、异名退 0）；有 inDev =
    # 「MIDI 输入」行选过的独立位次，脏值经 norm_dev 收敛（R2-P3）
    assert kbd_auto.in_dev({"inHint": "A", "outHint": "A", "dev": 1}) == 1
    assert kbd_auto.in_dev({"inHint": "B", "outHint": "A", "dev": 1}) == 0
    assert kbd_auto.in_dev({"inHint": "B", "outHint": "A", "dev": 1,
                             "inDev": 2}) == 2
    assert kbd_auto.in_dev({"inHint": "A", "outHint": "A", "dev": 1,
                             "inDev": True}) == 0


def test_midi_ble():
    """BLE（WinRT）后端：全部替身化，CI 无 winrt 也跑。
    parse_short 全表 / 合成后缀 / GUID+.BLE10 过滤 / 打开弃单回收 /
    挂起上限 / 枚举缓存 / 降级 / RawMidiIn·send_slot 后端分派。"""
    # parse_short：winmm MIM_DATA 短消息口径（3字节/2字节/实时/MTC）
    assert midi_ble.parse_short(b"\x90\x3c\x40") == (0x90, 0x3C, 0x40)
    assert midi_ble.parse_short(b"\x80\x3c\x00") == (0x80, 0x3C, 0x00)
    assert midi_ble.parse_short(b"\xE0\x00\x40") == (0xE0, 0x00, 0x40)
    assert midi_ble.parse_short(b"\xC5\x07") == (0xC5, 0x07, 0)
    assert midi_ble.parse_short(b"\xD0\x33") == (0xD0, 0x33, 0)
    assert midi_ble.parse_short(b"\xF8") == (0xF8, 0, 0)
    assert midi_ble.parse_short(b"\xF1\x27") == (0xF1, 0x27, 0)
    assert midi_ble.parse_short(b"\xF0\x41\xF7") is None       # SysEx 不收
    assert midi_ble.parse_short(b"\xF7") is None
    assert midi_ble.parse_short(b"\x3c\x40") is None           # <0x80 防御
    assert midi_ble.parse_short(b"\x90\x3c") is None           # 截断防御
    assert midi_ble.parse_short(b"") is None
    # 合成后缀防重（后缀即后端标识）
    assert midi_ble._mark("JUNO-DS") == "JUNO-DS（BLE）"
    assert midi_ble._mark("JUNO-DS（BLE）") == "JUNO-DS（BLE）"

    # scan：GUID+.BLE10 双条件（KSA 字节桥同带 GUID 但必须排除——WinRT
    # 打开它会无限挂起）+ 大小写不敏感 + 按合成名稳定排序 + 空名兜底
    class _D:
        def __init__(self, i, n):
            self.id, self.name = i, n
    orig_scan_raw = midi_ble._scan_raw
    midi_ble._scan_raw = lambda g: [
        _D(r"\\?\SWD#MMDEVAPI#MIDII_2.BLE10#{" + g + "}", "AX-09"),
        _D(r"\\?\SWD#MMDEVAPI#MIDII_1.BLE10#{" + g.upper() + "}", "JUNO-DS"),
        _D(r"\\?\SWD#MMDEVAPI#MIDIU_x#{ffffffff-0000-0000-0000-000000000000}",
          "非MIDI口"),
        _D(r"\\?\SWD#MMDEVAPI#MIDIU_KSA_x_0_0#{" + g + "}", "Keyboard Auto"),
        _D(r"\\?\SWD#MMDEVAPI#MIDII_3.BLE10#{" + g + "}", "")]
    try:
        ins = midi_ble.scan("in")
        assert [n for _, n in ins] == ["AX-09（BLE）", "JUNO-DS（BLE）",
                                       "（未命名设备）（BLE）"]
    finally:
        midi_ble._scan_raw = orig_scan_raw

    # 打开弃单回收：挂起的打开限时返回（主线程不陪葬），迟到完成自查
    # 弃单即关（不泄漏已打开端口）
    opened = []

    class _Port:
        def __init__(self):
            self.closed = False
            self.handlers = []

        def add_message_received(self, h):
            self.handlers.append(h)
            return ("t", len(self.handlers))

        def remove_message_received(self, tok):
            pass

        def close(self):
            self.closed = True

    def hang_open(dev_id):
        time.sleep(0.8)                 # 远超测试限时：模拟 GATT 无应答
        p = _Port()
        opened.append(p)
        return p

    orig_raw_in, orig_flag = midi_ble._open_raw_in, midi_ble._HAS_WINRT
    midi_ble._open_raw_in = hang_open
    midi_ble._HAS_WINRT = True
    try:
        t0 = time.time()
        port, err = midi_ble.open_in("DEV", lambda *a: None, timeout=0.2)
        assert port is None and "超时" in err
        assert time.time() - t0 < 0.7               # 按时返回
        time.sleep(1.0)                             # 等迟到完成
        assert opened and opened[0].closed          # 弃单自回收
    finally:
        midi_ble._open_raw_in = orig_raw_in
        midi_ble._HAS_WINRT = orig_flag

    # 并发挂起上限：2 个挂起期间第 3 个快速拒绝；释放后名额归还
    release = threading.Event()

    def block_open(dev_id):
        release.wait(5)
        return _Port()

    midi_ble._open_raw_in = block_open
    midi_ble._HAS_WINRT = True
    try:
        for _ in range(2):          # 各自 0.1s 超时弃单，线程仍占名额
            midi_ble.open_in("D", lambda *a: None, timeout=0.1)
        port, err = midi_ble.open_in("D", lambda *a: None, timeout=0.1)
        assert port is None and "挂起过多" in err
        release.set()
        deadline = time.time() + 6
        while time.time() < deadline and midi_ble._pend:
            time.sleep(0.05)
        assert midi_ble._pend == 0
    finally:
        release.set()
        midi_ble._open_raw_in = orig_raw_in
        midi_ble._HAS_WINRT = orig_flag

    # 正常打开 + 事件派发：注册的处理器解析字节后调 on_msg（winmm 同语义）
    p = _Port()
    orig_buf, orig_flag = midi_ble._buf_bytes, midi_ble._HAS_WINRT
    midi_ble._open_raw_in = lambda dev_id: p
    midi_ble._buf_bytes = lambda b: b"\x90\x3c\x40"
    midi_ble._HAS_WINRT = True                     # 同口径打桩：不赌真环境装没装 winrt
    got = []
    try:
        port, err = midi_ble.open_in("DEV", lambda *a: got.append(a),
                                     timeout=1)
        assert err is None and port is not None

        class _Evt:
            class message:
                raw_data = object()

        port._on_event(None, _Evt())
        assert got == [(0x90, 0x3C, 0x40)]
        port.close()
        assert p.closed
    finally:
        midi_ble._buf_bytes = orig_buf
        midi_ble._open_raw_in = orig_raw_in
        midi_ble._HAS_WINRT = orig_flag

    # 枚举缓存：_refresh_once 写缓存（CI 无后台线程，同步驱动）；
    # 扫描异常保旧清单（last-good）。本机有真刷新线程并发扫同一缓存——
    # 在途位被占时 _refresh_once 会早退，故清位重驱至生效为止
    orig_scan_raw = midi_ble._scan_raw
    orig_flag = midi_ble._HAS_WINRT
    midi_ble._HAS_WINRT = True          # in_devices 门在 flag 上，同口径打桩
    fake_id = r"\\?\SWD#MMDEVAPI#MIDII_1.BLE10#{" + midi_ble.IN_GUID + "}"
    midi_ble._scan_raw = lambda g: [
        _D(fake_id, "JUNO-DS")]
    devs = []
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            with midi_ble._cache_lock:
                midi_ble._scanning = {"in": False, "out": False}
            midi_ble._refresh_once("in")
            devs = midi_ble.in_devices()
            if devs == [(fake_id, "JUNO-DS（BLE）")]:
                break
            time.sleep(0.05)
        assert devs == [(fake_id, "JUNO-DS（BLE）")]
        midi_ble._scan_raw = lambda g: (_ for _ in ()).throw(OSError("断电"))
        midi_ble._refresh_once("in")
        assert midi_ble.in_devices() == devs        # 扫描异常保旧清单
    finally:
        midi_ble._scan_raw = orig_scan_raw
        midi_ble._HAS_WINRT = orig_flag
        with midi_ble._cache_lock:
            midi_ble._cache = {"in": [], "out": []}
            midi_ble._cache_at = {"in": 0.0, "out": 0.0}

    # 降级：_HAS_WINRT=False → 清单空、打开给安装指引（CI 无 winrt 口径）
    orig_flag = midi_ble._HAS_WINRT
    midi_ble._HAS_WINRT = False
    try:
        assert midi_ble.in_devices() == [] and midi_ble.out_devices() == []
        port, err = midi_ble.open_in("x", lambda *a: None)
        assert port is None and "winrt" in err
    finally:
        midi_ble._HAS_WINRT = orig_flag

    # send_short 映射：B0 三参 / C1 两参 / 表外状态拒绝且不发送
    rec = []

    class _Msg:
        def __init__(self, *a):
            rec.append(a)

    class _P:
        def __init__(self):
            self.n = 0

        def send_message(self, m):
            self.n += 1

    orig_map = dict(midi_ble._SHORT_MSG)
    midi_ble._SHORT_MSG.clear()
    midi_ble._SHORT_MSG.update({0xB0: (_Msg, 2), 0xC0: (_Msg, 1)})
    try:
        out = midi_ble.BleOut(_P())
        assert out.send_short(0xB0 | 0 | 85 << 16) is None
        assert rec[-1] == (0, 0, 85)                # CC0 通道0 MSB85
        assert out.send_short(0xC1 | 2 << 8) is None
        assert rec[-1] == (1, 2)                    # PC 通道1 音色2
        assert "不支持" in out.send_short(0xF0)
        assert out._port.n == 2                     # 拒绝的不发送
    finally:
        midi_ble._SHORT_MSG.clear()
        midi_ble._SHORT_MSG.update(orig_map)

    # 合并清单：winmm 在前 + BLE（合成名）在后；同名跨后端 dev 序号消歧
    orig_mi, orig_mo = mb._in_devices, mb._out_devices
    orig_bi, orig_bo = midi_ble.in_devices, midi_ble.out_devices
    mb._in_devices = lambda: [(0, "JUNO-DS")]
    mb._out_devices = lambda: [(0, "JUNO-DS")]
    midi_ble.in_devices = lambda: [("SWD1", "JUNO-DS（BLE）")]
    midi_ble.out_devices = lambda: [("SWD2", "JUNO-DS（BLE）")]
    try:
        dv = kbd_auto.all_in_devices()
        assert dv == [(0, "JUNO-DS"), ("SWD1", "JUNO-DS（BLE）")]
        assert kbd_auto.pick_hit(dv, "JUNO-DS（BLE）") == \
            ("SWD1", "JUNO-DS（BLE）")
        assert kbd_auto.pick_hit(dv, "JUNO") == (0, "JUNO-DS")  # 宽 hint 恒先 USB
        assert kbd_auto.pick_hit(dv, "JUNO", 1) == \
            ("SWD1", "JUNO-DS（BLE）")                           # 第2个=BLE

        # RawMidiIn 后端分派：BLE 全名命中走 midi_ble.open_in，close 落句柄
        ble_closed = []

        class _Ble:
            def close(self):
                ble_closed.append(1)

        orig_oin = midi_ble.open_in
        midi_ble.open_in = lambda dev_id, cb, timeout=None: (_Ble(), None)
        try:
            r = kbd_auto.RawMidiIn("JUNO-DS（BLE）", lambda *a: None)
            assert r._ble is not None and r._h is None
            r.close()
            assert ble_closed == [1]
        finally:
            midi_ble.open_in = orig_oin
    finally:
        mb._in_devices, mb._out_devices = orig_mi, orig_mo
        midi_ble.in_devices, midi_ble.out_devices = orig_bi, orig_bo

    # send_slot BLE 分支：同一 msgs 序列走 BleOut，SysEx/短消息/关闭次序
    # 与通道语义（MSB87→patchCh-1=0）和 winmm 版一致
    sent = []

    class _BleOut:
        def send_short(self, p):
            sent.append(("short", p))
            return None

        def send_long(self, d):
            sent.append(("long", bytes(d)))
            return False

        def close(self):
            sent.append(("close",))

    orig_mo = mb._out_devices
    orig_bo = midi_ble.out_devices
    orig_oot = midi_ble.open_out
    mb._out_devices = lambda: []
    midi_ble.out_devices = lambda: [("SWD2", "JUNO-DS（BLE）")]
    midi_ble.open_out = lambda dev_id, timeout=None: (_BleOut(), None)
    try:
        cfg = dict(juno_p.MANIFEST["defaults"], outHint="JUNO-DS（BLE）")
        err = kbd_auto.send_slot(
            cfg, juno_p.switch_msgs({"msb": 87, "lsb": 0, "pc": 3}, cfg))
        assert err is None
        assert [e[0] for e in sent] == ["long", "short", "short", "short",
                                        "close"]
        assert sent[0][1] == juno_p.mode_sysex(0, cfg["deviceId"])
        assert sent[1] == ("short", 0xB0 | 0 | 87 << 16)
        assert sent[2] == ("short", 0xB0 | 0 | 32 << 8)
        assert sent[3] == ("short", 0xC0 | 0 | 3 << 8)
    finally:
        mb._out_devices = orig_mo
        midi_ble.out_devices = orig_bo
        midi_ble.open_out = orig_oot

    # winmm 分支回归：int 设备号走 mb.open_out + midiOutShortMsg 原路径
    # （经 mb._winmm 运行时解析——别名根修让替身首次能打进发送路径）
    class _FakeWinmm:
        def __init__(self):
            self.shorts = []
            self.longs = []

        def midiOutShortMsg(self, h, p):
            self.shorts.append(p)

        def midiOutPrepareHeader(self, h, ph, sz):
            # 模拟驱动即刻标 DONE：_send_long 的等待循环零耗时
            getattr(ph, "_obj", ph).dwFlags = 0x1
            return 0

        def midiOutLongMsg(self, h, ph, sz):
            hdr = getattr(ph, "_obj", ph)
            # 从结构体偏移直取指针：hdr.lpData 属性访问会转成遇 NUL 截断的
            # bytes，SysEx 里的 0x00 地址字节读不全
            ptr = ctypes.c_void_p.from_buffer(hdr, mb._MIDIHDR.lpData.offset)
            self.longs.append(ctypes.string_at(ptr.value, hdr.dwBufferLength))

        def midiOutUnprepareHeader(self, h, ph, sz):
            return 0

    orig_oo, orig_co, orig_fw = mb.open_out, mb.close_out, mb._winmm
    orig_mo = mb._out_devices
    fw = _FakeWinmm()
    closed = []
    mb._out_devices = lambda: [(7, "JUNO-DS")]
    mb.open_out = lambda idx, timeout=None: (idx, None)
    mb.close_out = lambda h: closed.append(h)
    mb._winmm = fw
    try:
        cfg = dict(juno_p.MANIFEST["defaults"], outHint="JUNO-DS")
        err = kbd_auto.send_slot(
            cfg, juno_p.switch_msgs({"msb": 87, "lsb": 0, "pc": 3}, cfg))
        assert err is None
        assert fw.shorts == [0xB0 | 87 << 16, 0xB0 | 32 << 8, 0xC0 | 3 << 8]
        assert fw.longs == [juno_p.mode_sysex(0, cfg["deviceId"])]
        assert closed == [7]
    finally:
        mb._out_devices = orig_mo
        mb.open_out, mb.close_out, mb._winmm = orig_oo, orig_co, orig_fw


def test_midi_ble_architecture():
    """源码锚：WinRT 只进 midi_ble；kbd_auto 不出现 winrt 符号、不剩模块级
    _winmm 别名（monkeypatch 盲区）——防旧写法复学。"""
    src = pathlib.Path(kbd_auto.__file__).read_text(encoding="utf-8")
    assert "winrt" not in src
    assert "_winmm = mb._winmm" not in src


def test_midihdr_single_source():
    """回归锚：kbd_auto 曾另立 _MIDIHDR 并覆写 winmm argtypes，两类互斥、
    后导入方生效——定位点 GOTO（send_sysex_h 传 mb 侧头）即 TypeError。"""
    for fn in ("midiOutPrepareHeader", "midiOutLongMsg",
               "midiOutUnprepareHeader"):
        assert getattr(mb._winmm, fn).argtypes[1]._type_ is mb._MIDIHDR
    assert not hasattr(kbd_auto, "_MIDIHDR")


def test_pedal():
    st = {}
    assert pedal.fire(st, 4, 127, 100.0)            # 首踩：0→127 上穿
    assert not pedal.fire(st, 4, 127, 100.05)       # 保持 127 不重复触发
    assert not pedal.fire(st, 4, 0, 100.1)          # 松开（下穿）不触发
    assert not pedal.fire(st, 4, 127, 100.12)       # 去抖窗内的再次上穿被挡
    assert not pedal.fire(st, 4, 0, 100.13)
    assert pedal.fire(st, 4, 127, 100.3)            # 去抖窗后可再次触发
    assert pedal.fire(st, 7, 127, 100.31)           # 其他 CC 独立计数

    assert pedal.load_binding({}) == ("", {})
    hint, binds = pedal.load_binding(
        {"pedal": {"deviceHint": "M-Vave", "bindings": {"play": 4, "bad": 9}}})
    assert hint == "M-Vave" and binds == {"play": 4}   # 非法动作名被滤掉

    hits = []
    pl = pedal.PedalListener(hits.append)
    pl.apply("", {"next": 4}, {})       # 生产契约：{动作: CC}（首版测试直塞
    pl._msg(0x90, 60, 100)              #   {CC: 动作} 掩盖了 apply 漏反转的 P0）
    pl._msg(0xB0, 60, 127)              # 未绑定的 CC 不触发
    pl._msg(0xB0, 4, 127)               # 绑定 CC 上升沿 → 回调
    pl._msg(0xB0, 4, 127)               # 保持不重复
    assert hits == ["next"]

    # 页面静音：停触发（silent 独立于学习通道）、让出 MIDI 口、挂起重连；
    # 取消后恢复。学习器 end_capture 只动 learning，静音不得因此失效
    hits2 = []
    pl2 = pedal.PedalListener(hits2.append)
    pl2.apply("无此口", {"next": 4}, {"next": 0xB0})
    assert pl2.bridge.binds == {0xB0: "next"}       # 换绑同步到设备桥（VK→动作）
    assert not pl2.try_open() and pl2.hid_active    # MIDI 口没有，HID 在听
    pl2.mute()
    assert pl2.muted and pl2.bridge.silent and not pl2.bridge.learning
    assert not pl2.try_open()                       # 静音期重连被挂起
    pl2.bridge._feed(0xB0, True)                    # 静音期按键：不触发
    pl2.bridge._feed(0xB0, False)
    assert hits2 == []
    cap = []
    pl2.bridge.begin_capture(lambda vk, d, t: cap.append((vk, d)))
    pl2.bridge._feed(0xB0, True)                    # 静音中的学习捕获照常转投
    pl2.bridge._feed(0xB0, False)
    assert [(v, d) for v, d in cap] == [(0xB0, True), (0xB0, False)]
    pl2.bridge.end_capture()
    pl2.bridge._feed(0xB0, True)                    # 学习结束：静音仍压制
    pl2.bridge._feed(0xB0, False)
    assert hits2 == [] and pl2.bridge.silent
    pl2.unmute()
    pl2.apply("无此口", {"next": 4}, {"next": 0xB0})
    assert not pl2.try_open() and pl2.hid_active    # 恢复后 HID 回来
    pl2.bridge._feed(0xB0, True)
    time.sleep(0.05)
    pl2.bridge._feed(0xB0, False)
    assert hits2 == ["next"]                        # 解除静音恢复触发（快路径）
    pl2.shutdown()
    assert not pl2.bridge.running

    # 配置加载：JSON true 是 bool（int 子类），不能混进 CC/VK；hint 挡 null
    assert pedal.load_binding({"pedal": {"bindings": {"play": True}}}) == ("", {})
    assert pedal.load_binding({"pedal": {"deviceHint": None}}) == ("", {})
    assert pedal.load_hid({}) == {}
    assert pedal.load_hid(
        {"pedal": {"hidBindings": {"next": 0xB0, "bad": 9}}}) == {"next": 0xB0}
    assert pedal.load_hid({"pedal": {"hidBindings": {"play": True}}}) == {}
    assert pedal.load_device_cfg({}) == ("", True)
    assert pedal.load_device_cfg(
        {"pedal": {"hidDeviceHint": None, "intercept": False}}) == ("", False)
    # 手改配置的类型错不炸启动路径：pedal 段非 dict 按空段、intercept 非
    # bool（如字符串 "false"，bool() 会变 True）回退默认；子键层同样只认 dict
    assert pedal.load_binding({"pedal": ["x"]}) == ("", {})
    assert pedal.load_hid({"pedal": ["x"]}) == {}
    assert pedal.load_device_cfg({"pedal": ["x"]}) == ("", True)
    assert pedal.load_device_cfg({"pedal": {"intercept": "false"}}) == ("", True)
    assert pedal.load_device_cfg({"pedal": {"intercept": 0}}) == ("", True)
    assert pedal.load_device_cfg({"pedal": {"intercept": ""}}) == ("", True)
    for junk in ("junk", 5, [4], True):
        assert pedal.load_binding({"pedal": {"bindings": junk}}) == ("", {})
        assert pedal.load_hid({"pedal": {"hidBindings": junk}}) == {}
    hs = {}
    assert pedal.hid_fire(hs, 0xB0, True, 200.0)    # 首按
    assert not pedal.hid_fire(hs, 0xB0, True, 200.05)   # 按住不重复
    assert not pedal.hid_fire(hs, 0xB0, False, 200.1)   # 松开不触发
    assert not pedal.hid_fire(hs, 0xB0, True, 200.12)   # 去抖窗内再按被挡
    assert not pedal.hid_fire(hs, 0xB0, False, 200.13)  # 松开
    assert pedal.hid_fire(hs, 0xB0, True, 200.3)    # 释放后重踩可再触发
    assert pedal.hid_fire(hs, 0xB1, True, 200.31)   # 其他键独立计数
    assert pedal.hid_name(0xB0) == "下一曲" and pedal.hid_name(0x70) == "F1"
    assert 0xB0 in pedal.LEARN_VKS                  # 多媒体键可学
    assert 0x0D in pedal.LEARN_VKS                  # 回车可学（首版漏掉的坑）
    assert 0x01 not in pedal.LEARN_VKS              # 鼠标键不可学
    assert 0x11 not in pedal.LEARN_VKS              # 修饰键（Ctrl）不可学
    assert 0x14 not in pedal.LEARN_VKS              # CapsLock 不可学
    assert 0xA0 not in pedal.LEARN_VKS              # 修饰键左变体不可学

    # 设备身份解析（本机真实路径形态；BLE 取 MAC，USB 取 VID&PID+接口）
    p_ble = (r"\\?\HID#{00001812-0000-1000-8000-00805f9b34fb}"
             r"_9df17da3c702&Col02#9&7bdb7a&0&0001"
             r"#{884b96c3-56ef-11d1-bc8c-00a0c91405dd}")
    p_usb = (r"\\?\HID#VID_32D7&PID_0001&MI_00&Col02#7&42fb74b&0&0001"
             r"#{884b96c3-56ef-11d1-bc8c-00a0c91405dd}")
    assert pedal.device_identity(p_ble) == "9DF17DA3C702"
    assert pedal.device_identity(p_usb) == "VID_32D7&PID_0001&MI_00"

    # ---- 设备桥：归属判定（_on_raw 过滤后 _feed 只收所选设备）+ 学习捕获 ----
    hits3 = []
    br = pedal.DeviceBridge(hits3.append)
    br.configure(binds={0x0D: "play"}, device_hint="9DF17DA3C702")
    br._feed(0x0D, True)                            # 所选设备回车按下 → 触发
    assert hits3 == ["play"]

    # 学习捕获：完整踩法（down+up），不触发动作
    br.learning = True
    cap = []
    br.capture = lambda vk, d, t: cap.append((vk, d))
    br._feed(0x0D, True)
    br._feed(0x0D, False)
    assert [(v, d) for v, d in cap] == [(0x0D, True), (0x0D, False)]
    assert hits3 == ["play"]
    br.learning = False
    br.capture = None

    # 拦截=系统热键注册：绑定键集合；未选设备=键留给系统；关拦截=不注册
    br6 = pedal.DeviceBridge(None)
    br6.configure(binds={0xB0: "next"}, device_hint="X", block=True)
    assert br6._hotkey_vks() == [0xB0]
    br6.configure(binds={0xB0: "next", 0xB1: "prev"}, block=True)
    assert br6._hotkey_vks() == [0xB0, 0xB1]        # 单踩+时序键全部注册
    br6.configure(device_hint="")                   # 未选设备：不注册
    assert br6._hotkey_vks() == []
    br6.configure(device_hint="X", block=False)     # 关拦截：不注册
    assert br6._hotkey_vks() == []
    br6.stop()                                      # 未 start 时 stop 安全

    # 拦截开启的触发路径：按下沿被热键消费（WM_HOTKEY 回执记 pending），
    # 松开沿带归属 → 合成按压对；单踩在松开沿触发
    hitsb = []
    brb = pedal.DeviceBridge(hitsb.append)
    brb.configure(binds={0xB0: "next"}, device_hint="X", block=True)
    brb._hotkeys[1] = 0xB0                          # 桩：热键已注册
    brb._wndproc(None, pedal.WM_HOTKEY, 1, 0)       # 热键回执（真 down 已被消费）
    time.sleep(0.06)                                # 真实按压时长
    brb._feed(0xB0, False)                          # 归属松开沿到达
    assert hitsb == ["next"]                        # 合成对 → 松开沿触发
    # 学习捕获同路径：合成对进示范序列
    capb = []
    brb.learning = True
    brb.capture = lambda vk, d, t: capb.append((vk, d))
    brb._wndproc(None, pedal.WM_HOTKEY, 1, 0)
    time.sleep(0.05)
    brb._feed(0xB0, False)
    assert [(v, d) for v, d in capb] == [(0xB0, True), (0xB0, False)]
    brb.learning = False
    # 失联保护：pending 超 2 秒的松开沿，按压起点不采信（折算成当下的
    # 新按压——陈旧回执不得把按压起点拉回两秒前）
    hitsb2 = []
    brb2 = pedal.DeviceBridge(hitsb2.append)
    brb2.configure(binds={}, device_hint="X", block=True, temporal={0xB0})
    brb2._hotkeys[1] = 0xB0
    capb2 = []
    brb2.learning = True
    brb2.capture = lambda vk, d, t: capb2.append((vk, d, t))
    brb2._wndproc(None, pedal.WM_HOTKEY, 1, 0)
    time.sleep(0.05)
    brb2._feed(0xB0, False)                         # 50ms 正常回执
    brb2._pending[0xB0] = time.monotonic() - 2.5    # 注入陈旧回执（2.5 秒前）
    brb2._feed(0xB0, False)
    assert [(v, d) for v, d, _t in capb2] == [(0xB0, True), (0xB0, False)] * 2
    assert 0 <= capb2[1][2] - capb2[0][2] < 0.2     # 陈旧回执：按压起点折到当下
    assert capb2[3][2] - capb2[2][2] < 0.2
    brb2.learning = False
    brb2.stop()

    # ---- 手势引擎：表驱动状态机（假定时器，手动推进） ----
    hitsg = []
    spawned = []

    class _FT:
        def __init__(s, delay, cb):
            s.delay, s.cb, s.dead = delay, cb, False

        def cancel(s):
            s.dead = True

    def fake_spawn(delay, cb):
        h = _FT(delay, cb)
        spawned.append(h)
        return h

    eng = pedal.GestureEngine(hitsg.append, spawn_timer=fake_spawn)
    eng.configure({(("hid", 0xB0), "double"): "next",
                   (("hid", 0xB0), "single"): "play",
                   (("hid", 0xB1), "double"): "panic",
                   (("midi", 4), "double"): "rewind"})
    assert eng.is_temporal(("hid", 0xB0))
    assert eng.temporal_keys("hid") == {0xB0, 0xB1}
    assert eng.temporal_keys("midi") == {4}
    # 双踩：窗内第二踩落下触发，第一踩绝不即发
    eng.feed(("hid", 0xB0), True, 100.0)
    eng.feed(("hid", 0xB0), False, 100.1)
    assert hitsg == []                              # 等双踩窗判定
    eng.feed(("hid", 0xB0), True, 100.3)
    assert hitsg == ["next"]                        # 第二踩落下即触发
    eng.feed(("hid", 0xB0), False, 100.4)           # 已消费：松开归位无输出
    # 单踩：松脚后双踩窗平静过期（假定时器推进）
    eng.feed(("hid", 0xB0), True, 106.0)
    eng.feed(("hid", 0xB0), False, 106.1)
    assert hitsg == ["next"]
    pending = [h for h in spawned if not h.dead]
    assert len(pending) == 1 and pending[0].delay == pedal.DOUBLE_WINDOW
    pending[0].cb()
    assert hitsg == ["next", "play"]
    # 单踩窗先到期结算，随后的踩踏=新序列（两次单踩不并成双踩）
    eng.feed(("hid", 0xB0), True, 200.0)
    eng.feed(("hid", 0xB0), False, 200.12)
    wt = [h for h in spawned if not h.dead][-1]
    wt.cb()                                     # 窗到期 → 单踩
    assert hitsg == ["next", "play", "play"]
    eng.feed(("hid", 0xB0), True, 201.0)        # 新序列开头（远超双踩窗）
    eng.feed(("hid", 0xB0), False, 201.12)
    assert hitsg == ["next", "play", "play"]
    # 被取消/过期的旧定时器误触发：token 静默
    for h in spawned:                           # 被取消的过期定时器
        if h.dead:
            h.cb()                              #   误触发：token 静默
    assert hitsg == ["next", "play", "play"]
    pending2 = [h for h in spawned if not h.dead][-1]
    pending2.cb()                               # 本序列窗到期 → 单踩
    assert hitsg == ["next", "play", "play", "play"]
    # 按住不放（无长踩绑的键）：松脚前零动作、零定时器（连长踩窗都不挂）
    n0 = len(spawned)
    eng.feed(("hid", 0xB1), True, 300.0)
    eng.feed(("hid", 0xB1), True, 300.2)            # 固件按住重发：忽略
    assert hitsg == ["next", "play", "play", "play"]
    assert len(spawned) == n0                       # 按住中零定时器
    eng.feed(("hid", 0xB1), False, 300.6)           # 松开 → wait2（唯一定时器=窗）
    assert len(spawned) == n0 + 1
    eng.feed(("hid", 0xB1), True, 300.8)            # 窗内第二踩=双踩
    assert hitsg[-1] == "panic"
    eng.feed(("hid", 0xB1), False, 301.0)           # held 归位
    # 单+双组合：短按松脚进窗，窗过期结算单踩、窗内第二踩=双踩
    hitsg2 = []
    eng2 = pedal.GestureEngine(hitsg2.append, spawn_timer=fake_spawn)
    eng2.configure({(("midi", 4), "single"): "play",
                    (("midi", 4), "double"): "panic"})
    eng2.feed(("midi", 4), True, 400.0)
    eng2.feed(("midi", 4), False, 400.12)
    assert hitsg2 == []                             # 进窗等待判定
    w21 = [h for h in spawned if not h.dead][-1]
    w21.cb()                                        # 窗过期 → 单踩
    assert hitsg2 == ["play"]
    eng2.feed(("midi", 4), True, 401.0)
    eng2.feed(("midi", 4), False, 401.1)
    eng2.feed(("midi", 4), True, 401.2)             # 窗内第二踩=双踩
    assert hitsg2 == ["play", "panic"]
    eng2.feed(("midi", 4), False, 401.4)            # held 归位
    # 边界重置：未决手势连同定时器一并作废（reset 后 token 失效）
    eng2.feed(("midi", 4), True, 402.0)             # 新序列开头
    eng2.reset()
    for h in spawned:
        if h.dead:
            h.cb()                                  # 过期定时器 token 静默
    assert hitsg2 == ["play", "panic"]
    eng2.feed(("midi", 4), False, 402.1)            # reset 后游离 up：忽略
    assert hitsg2 == ["play", "panic"]
    # 双踩只绑（无单踩）：短按平静过期=无输出，且不卡死后续序列
    hitsg3 = []
    eng3 = pedal.GestureEngine(hitsg3.append, spawn_timer=fake_spawn)
    eng3.configure({(("hid", 0xB2), "double"): "next"})
    eng3.feed(("hid", 0xB2), True, 500.0)
    eng3.feed(("hid", 0xB2), False, 500.1)
    wt = [h for h in spawned if not h.dead][-1]
    wt.cb()                                         # 窗过期：无单踩=无输出
    assert hitsg3 == []
    eng3.feed(("hid", 0xB2), True, 502.0)           # 不卡 wait2：新序列正常
    eng3.feed(("hid", 0xB2), False, 502.1)
    eng3.feed(("hid", 0xB2), True, 502.3)           # 窗内第二踩=双踩
    assert hitsg3 == ["next"]
    # 分断弹跳爆发：回弹重压（距上次被受理松开 <30ms）整体拒收——wait2
    # 窗保持武装，最终仍是一次完整单踩（旧「还原 down 相位」方案会在收尾
    # 弹开沿上留僵尸 down=假触发/单踩丢失，审计实测否决）
    hitsg6 = []
    eng6 = pedal.GestureEngine(hitsg6.append, spawn_timer=fake_spawn)
    eng6.configure({(("hid", 0xB0), "single"): "play",
                    (("hid", 0xB0), "double"): "next"})
    eng6.feed(("hid", 0xB0), True, 900.0)
    eng6.feed(("hid", 0xB0), False, 900.10)         # 松开 → wait2+窗定时器
    w_keep = [h for h in spawned if not h.dead][-1]
    assert eng6.feed(("hid", 0xB0), True, 900.103) is False   # 回弹重压拒收
    assert w_keep.dead is False                     # 窗定时器未被弹跳撤掉
    eng6.feed(("hid", 0xB0), False, 900.104)        # 收尾弹开沿：wait2 容错忽略
    w_keep.cb()
    assert hitsg6 == ["play"]                       # 仍是一次完整单踩
    # 窗过期后的真新序列不受弹跳史影响
    eng6.feed(("hid", 0xB0), True, 900.2)           # 距上次松开 100ms：真新踩
    eng6.feed(("hid", 0xB0), False, 900.3)
    w2 = [h for h in spawned if not h.dead][-1]
    w2.cb()
    assert hitsg6 == ["play", "play"]
    # 分叉带消除：松开后 15ms 重压拒收（=学习器同边界）、40ms 重压=真双踩
    hitsg7 = []
    eng7 = pedal.GestureEngine(hitsg7.append, spawn_timer=fake_spawn)
    eng7.configure({(("hid", 0xB0), "double"): "next"})
    eng7.feed(("hid", 0xB0), True, 950.0)
    eng7.feed(("hid", 0xB0), False, 950.10)
    assert eng7.feed(("hid", 0xB0), True, 950.115) is False   # 15ms：弹跳
    assert eng7.feed(("hid", 0xB0), True, 950.14) is True     # 40ms：真双踩
    assert hitsg7 == ["next"]
    # 仅双踩键 × 弹跳爆发：不重挂窗、不开新序列
    hitsg8 = []
    eng8 = pedal.GestureEngine(hitsg8.append, spawn_timer=fake_spawn)
    eng8.configure({(("hid", 0xB1), "double"): "panic"})
    eng8.feed(("hid", 0xB1), True, 960.0)
    eng8.feed(("hid", 0xB1), False, 960.10)         # 真松开 → wait2 挂窗
    n8 = len(spawned)
    assert eng8.feed(("hid", 0xB1), True, 960.103) is False   # 回弹重压：拒收
    assert hitsg8 == []
    assert len(spawned) == n8                       # 不重挂窗
    spawned[-1].cb()                                # 窗过期：仅双踩绑=无输出
    assert hitsg8 == []
    # 双踩触发后的 held 释放沿同理
    hitsg10 = []
    eng10 = pedal.GestureEngine(hitsg10.append, spawn_timer=fake_spawn)
    eng10.configure({(("hid", 0xB0), "double"): "next"})
    eng10.feed(("hid", 0xB0), True, 1700.0)
    eng10.feed(("hid", 0xB0), False, 1700.1)
    eng10.feed(("hid", 0xB0), True, 1700.2)         # 双踩触发 → held
    assert hitsg10 == ["next"]
    eng10.feed(("hid", 0xB0), False, 1700.218)      # 释放（设锚）
    eng10.feed(("hid", 0xB0), True, 1700.23)        # 回弹重压：拒收
    eng10.feed(("hid", 0xB0), False, 1700.24)
    assert hitsg10 == ["next"]                      # 无假双踩
    # apply(hid_binds=None) 沿用现值重分流：同键单+双不得错落快路径
    #（修复前单踩错落桥快路径而 temporal 键整体转投引擎=死绑）。
    # 动作用中性名（引擎层动作名任意字符串，不依赖 ACTIONS 白名单）
    hitsg11 = []
    pl7 = pedal.PedalListener(hitsg11.append)
    pl7.apply("无此口", {}, {"cue": 0xB2, "panic": 0xB2}, "X", True,
              gestures={"cue": "single", "panic": "double"})
    assert pl7.bridge.binds == {}                   # 同键双绑：整键进引擎
    pl7.apply("无此口", {}, None, "X", True,        # hid_binds=None：沿用现值
              gestures={"cue": "single", "panic": "double"})
    assert pl7.bridge.binds == {}                   # 修复前单踩错落快路径
    assert pl7.engine.binds.get((("hid", 0xB2), "single")) == "cue"
    pl7.bridge._feed(0xB2, True)
    time.sleep(0.05)
    pl7.bridge._feed(0xB2, False)
    time.sleep(0.45)                                # 双踩窗过期 → 单踩结算
    assert hitsg11 == ["cue"]                       # 单踩经引擎正常触发
    pl7.shutdown()
    # 非弹跳的正常第二踩（40ms，浮点安全间距）仍是双踩
    hitsg7b = []
    eng7b = pedal.GestureEngine(hitsg7b.append, spawn_timer=fake_spawn)
    eng7b.configure({(("hid", 0xB0), "double"): "next"})
    eng7b.feed(("hid", 0xB0), True, 970.0)
    eng7b.feed(("hid", 0xB0), False, 970.10)
    eng7b.feed(("hid", 0xB0), True, 970.14)         # 40ms 后：真双踩
    assert hitsg7b == ["next"]

    # 长踩：实时路=按住满阈值定时器到点即发；拦截开的合成对路=up 沿按压
    # 时长判定；短按早松=单踩即时结算且停表无残留
    hitsg9 = []
    eng9 = pedal.GestureEngine(hitsg9.append, spawn_timer=fake_spawn)
    eng9.configure({(("hid", 0xB3), "long"): "panic",
                    (("hid", 0xB3), "single"): "play"})
    eng9.feed(("hid", 0xB3), True, 600.0)
    lt = [h for h in spawned if not h.dead][-1]
    assert lt.delay == pedal.LONG_PRESS              # down 即武装长踩定时器
    eng9.feed(("hid", 0xB3), True, 600.2)            # 按住重发：忽略，不重排表
    assert [h for h in spawned if not h.dead][-1] is lt
    lt.cb()                                          # 满阈值 → 仍按住即发长踩
    assert hitsg9 == ["panic"]
    eng9.feed(("hid", 0xB3), False, 600.8)           # held 归位：无输出
    assert hitsg9 == ["panic"]
    eng9.feed(("hid", 0xB3), True, 610.0)
    eng9.feed(("hid", 0xB3), False, 610.1)           # 短按=单踩即发（无窗）
    assert hitsg9 == ["panic", "play"]
    assert spawned[-1].dead                          # 长踩表随早松停掉
    # 拦截开的合成按压对：down backdate 到热键回执时刻，两条同时喂入，
    # up 沿按压时长≥阈值=长踩（定时器刚武装即被停表，不双发）
    eng9.feed(("hid", 0xB3), True, 700.0)
    eng9.feed(("hid", 0xB3), False, 700.5)
    assert hitsg9 == ["panic", "play", "panic"]
    for h in spawned:                                # 残余定时器 token 静默
        if not h.dead:
            h.cb()
    assert hitsg9 == ["panic", "play", "panic"]
    # 长踩+双踩同键共存：短踩两下=双踩、按住=长踩，互不误触
    hitsg11 = []
    eng11 = pedal.GestureEngine(hitsg11.append, spawn_timer=fake_spawn)
    eng11.configure({(("hid", 0xB4), "long"): "panic",
                     (("hid", 0xB4), "double"): "next"})
    eng11.feed(("hid", 0xB4), True, 800.0)
    eng11.feed(("hid", 0xB4), False, 800.1)          # 短踩：停长踩表进双踩窗
    eng11.feed(("hid", 0xB4), True, 800.25)          # 窗内第二踩=双踩
    assert hitsg11 == ["next"]
    eng11.feed(("hid", 0xB4), False, 800.4)          # held 归位
    eng11.feed(("hid", 0xB4), True, 810.0)           # 再按住：满阈值=长踩
    lt11 = [h for h in spawned if not h.dead][-1]
    assert lt11.delay == pedal.LONG_PRESS
    lt11.cb()
    assert hitsg11 == ["next", "panic"]
    eng11.feed(("hid", 0xB4), False, 810.7)

    # 持续模式脉冲串（TurnerPro 真机实测波形：脉冲宽 14-15ms、周期
    # ~82ms、双踩间隔 240ms）：窄脉冲续判折叠——长踩串只发一次长踩
    # （不因第二脉冲误判双踩、尾随脉冲被 held 吸收不追加结算），单/双
    # 踩照常。只对绑长踩的键折叠（eng4 的 8ms 旧固件路径零变化）
    hitsg12 = []
    eng12 = pedal.GestureEngine(hitsg12.append, spawn_timer=fake_spawn)
    eng12.configure({(("hid", 0xB5), "single"): "play",
                     (("hid", 0xB5), "double"): "next",
                     (("hid", 0xB5), "long"): "panic"})
    t = 2000.0
    for k in range(6):                               # 长踩=6 脉冲（0.43s）
        eng12.feed(("hid", 0xB5), True, t)
        if k == 4:                                   # 第 5 脉冲续判后到阈：
            lt12 = [h for h in spawned if not h.dead][-1]
            assert abs(lt12.delay                    #   长踩表按剩余时长重挂
                       - (pedal.LONG_PRESS - 0.328)) < 1e-9
            lt12.cb()                                # 满阈值 → 长踩即发
            assert hitsg12 == ["panic"]
        eng12.feed(("hid", 0xB5), False, t + 0.014)
        t += 0.082
    for h in list(spawned):                          # 尾随脉冲全被 held
        if not h.dead:                               #   吸收，推进静默表无输出
            h.cb()
    assert hitsg12 == ["panic"]
    # 单踩=孤立窄脉冲：续判窗平静 → 双踩窗平静 → 单踩（两级延迟为持续
    # 模式固有代价）
    eng12.feed(("hid", 0xB5), True, 2100.0)
    eng12.feed(("hid", 0xB5), False, 2100.014)
    w = [h for h in spawned if not h.dead][-1]
    w.cb()                                           # 续判窗到期 → 进双踩窗
    w = [h for h in spawned if not h.dead][-1]
    assert abs(w.delay - pedal.DOUBLE_WINDOW) < 1e-9
    w.cb()
    assert hitsg12 == ["panic", "play"]
    # 双踩=两窄脉冲间隔 240ms：窗外先结算上一段、本踩即窗内第二踩
    eng12.feed(("hid", 0xB5), True, 2200.0)
    eng12.feed(("hid", 0xB5), False, 2200.014)
    eng12.feed(("hid", 0xB5), True, 2200.254)
    assert hitsg12 == ["panic", "play", "next"]
    eng12.feed(("hid", 0xB5), False, 2200.268)       # held：窄沿+长踩绑 →
    for h in list(spawned):                          #   静默表吸收不归位即漏
        if not h.dead:
            h.cb()
    assert hitsg12 == ["panic", "play", "next"]

    # 学习器折叠（实测波形）：长踩串→long；孤立脉冲→single；240ms 双脉
    # 冲→double；续判窗内双脉冲短按→single（不误判双踩）
    ln7 = object.__new__(pedal.Learner)
    ln7.cc = None
    ln7.events = []
    ln7.double_window = pedal.DOUBLE_WINDOW
    ln7.long_press = pedal.LONG_PRESS
    for k in range(6):
        ln7._raw_capture(0xB0, True, 3000.0 + k * 0.082)
        ln7._raw_capture(0xB0, False, 3000.0 + k * 0.082 + 0.014)
    ln7._clock = lambda: 3000.5
    assert ln7.result() == ("hid", "下一曲", 0xB0, "long")
    ln8 = object.__new__(pedal.Learner)
    ln8.cc = None
    ln8.events = []
    ln8.double_window = pedal.DOUBLE_WINDOW
    ln8.long_press = pedal.LONG_PRESS
    ln8._raw_capture(0xB0, True, 3100.0)
    ln8._raw_capture(0xB0, False, 3100.014)          # 孤立脉冲
    ln8._clock = lambda: 3100.5
    assert ln8.result() == ("hid", "下一曲", 0xB0, "single")
    ln9 = object.__new__(pedal.Learner)
    ln9.cc = None
    ln9.events = []
    ln9.double_window = pedal.DOUBLE_WINDOW
    ln9.long_press = pedal.LONG_PRESS
    ln9._raw_capture(0xB0, True, 3200.0)             # 240ms 双脉冲=双踩
    ln9._raw_capture(0xB0, False, 3200.014)
    ln9._raw_capture(0xB0, True, 3200.254)
    ln9._clock = lambda: 3200.4
    assert ln9.result() == ("hid", "下一曲", 0xB0, "double")
    ln10 = object.__new__(pedal.Learner)
    ln10.cc = None
    ln10.events = []
    ln10.double_window = pedal.DOUBLE_WINDOW
    ln10.long_press = pedal.LONG_PRESS
    ln10._raw_capture(0xB0, True, 3300.0)            # 66ms 间隔双脉冲=同脚
    ln10._raw_capture(0xB0, False, 3300.014)         #   短按 → 单踩
    ln10._raw_capture(0xB0, True, 3300.08)
    ln10._raw_capture(0xB0, False, 3300.094)
    ln10._clock = lambda: 3300.5
    assert ln10.result() == ("hid", "下一曲", 0xB0, "single")

    # 示范式学习分类（双踩/单踩/超窗二踩/MIDI 通道）
    ln = object.__new__(pedal.Learner)              # 绕过 __init__ 不开真端口
    ln.cc = None
    ln.events = []
    ln.double_window = pedal.DOUBLE_WINDOW
    ln.long_press = pedal.LONG_PRESS
    ln._clock = lambda: 300.2                       # 假钟：按下后 0.2s
    ln._raw_capture(0xB0, True, 300.0)
    assert ln.result() is None                      # 还按着：等松脚再判
    ln._raw_capture(0xB0, False, 300.12)
    assert ln.result() is None                      # 等双踩窗平静过期
    ln._raw_capture(0xB0, True, 300.3)              # 窗内第二踩 → 双踩
    assert ln.result() == ("hid", "下一曲", 0xB0, "double")
    ln.cc = None
    ln.events = [(("hid", 0x0D), True, 400.0)]      # 只按住未松
    ln._clock = lambda: 400.55
    assert ln.result() is None                # 按住期间不出结果：等松脚定时长
    ln.cc = None
    ln.events = [(("hid", 0x0D), True, 500.0),
                 (("hid", 0x0D), False, 500.1),
                 (("hid", 0x0D), True, 502.0)]      # 超窗的第二踩=误触
    ln._clock = lambda: 502.1
    assert ln.result() == ("hid", "回车", 0x0D, "single")
    ln.cc = None
    ln.events = [(("midi", 4), True, 600.0),
                 (("midi", 4), False, 600.1),
                 (("midi", 4), True, 600.25)]
    ln._midi_name = "Rubix USB"
    ln._clock = lambda: 600.3
    assert ln.result() == ("midi", "Rubix USB", 4, "double")  # MIDI 同款
    # 长踩学习：首踩按压时长≥阈值 → long（合成对/实时边沿/MIDI 同款）
    ln.cc = None
    ln.events = [(("hid", 0xB0), True, 700.0),
                 (("hid", 0xB0), False, 700.6)]
    ln._clock = lambda: 700.7
    assert ln.result() == ("hid", "下一曲", 0xB0, "long")
    ln.cc = None
    ln.events = [(("midi", 4), True, 800.0),
                 (("midi", 4), False, 800.5)]
    ln._midi_name = "Rubix USB"
    ln._clock = lambda: 800.6
    assert ln.result() == ("midi", "Rubix USB", 4, "long")
    ln.cc = None
    ln.events = [(("hid", 0xB0), True, 810.0),
                 (("hid", 0xB0), False, 810.1)]
    ln._clock = lambda: 810.6
    assert ln.result() == ("hid", "下一曲", 0xB0, "single")  # 短按不越长踩阈

    # 手势配置加载：只认真动作名/手势名；阈值夹区间
    g, dw, lp = pedal.load_gestures(
        {"pedal": {"gestures": {"next": "double", "bad": "double",
                                "next2": "triple"},
                   "longPress": 0.6, "doubleWindow": "junk"}})
    assert g == {"next": "double"} and dw == pedal.DOUBLE_WINDOW
    assert lp == 0.6
    assert pedal.load_gestures({}) == ({}, pedal.DOUBLE_WINDOW,
                                       pedal.LONG_PRESS)
    # 长踩恢复合法：手势与绑定照常装载（超界阈值夹回区间）
    assert pedal.load_hid({"pedal": {"hidBindings": {"panic": 0xB1},
                                     "gestures": {"panic": "long"}}}) \
        == {"panic": 0xB1}
    assert pedal.load_binding({"pedal": {"bindings": {"panic": 7},
                                         "gestures": {"panic": "long"}}}) \
        == ("", {"panic": 7})
    assert pedal.load_gestures({"pedal": {"longPress": 99.0}})[2] \
        == pedal.LONG_PRESS
    # 同码去重按 (码, 手势) 身份：同键不同手势共存是特性
    binds_g = {"play": 0xB0, "next": 0xB0}
    assert pedal.load_hid({"pedal": {"hidBindings": binds_g,
                                     "gestures": {"play": "single",
                                                  "next": "double"}}}) \
        == {"play": 0xB0, "next": 0xB0}             # 同键不同手势都保留
    assert pedal.load_hid({"pedal": {"hidBindings": binds_g}}) \
        == {"play": 0xB0}                           # 同码同手势：保首个
    # 监听器分流：仅单踩走桥快路径，时序键进引擎（HID+MIDI 双通道）
    hits7 = []
    pl4 = pedal.PedalListener(hits7.append)
    pl4.apply("无此口", {"rewind": 4}, {"next": 0xB0}, "X", True,
              gestures={"next": "double", "rewind": "double"},
              double_window=0.35)
    assert pl4.bridge.binds == {}                   # 无单踩快路径键
    assert pl4.engine.temporal_keys("hid") == {0xB0}
    assert pl4.engine.temporal_keys("midi") == {4}
    pl4._msg(0xB0, 4, 127)                          # MIDI 上升沿=按下
    assert hits7 == []                              # 时序键不再按下即发
    time.sleep(0.05)                                # 按压时长（松开沿同龄闸）
    pl4._msg(0xB0, 4, 0)                            # 下降沿=松开
    time.sleep(0.06)                                # 抖动闸 30ms：真双踩间隔
    pl4._msg(0xB0, 4, 127)                          # 窗内第二踩 → 双踩
    assert hits7 == ["rewind"]
    pl4.shutdown()
    assert not pl4.bridge.running

    # 同键「单踩+双踩」共存：单踩兄弟必须随键进引擎窗后触发（P1 回归——
    # 修复前单踩留在桥快路径被 temporal 分流整体吞掉=死绑）
    hits8 = []
    pl5 = pedal.PedalListener(hits8.append)
    pl5.apply("无此口", {}, {"play": 0xB0, "next": 0xB0}, "X", True,
              gestures={"play": "single", "next": "double"})
    assert pl5.bridge.binds == {}                   # temporal 键不进快路径
    assert pl5.engine.temporal_keys("hid") == {0xB0}
    assert pl5.engine.binds.get((("hid", 0xB0), "single")) == "play"
    assert pl5.engine.binds.get((("hid", 0xB0), "double")) == "next"
    pl5.bridge._feed(0xB0, True)                    # 按下：不即发
    assert hits8 == []
    time.sleep(0.05)                                # 真实踩踏的按压时长
    pl5.bridge._feed(0xB0, False)                   # 松开，等双踩窗
    time.sleep(0.45)
    assert hits8 == ["play"]                        # 窗过期 → 单踩经引擎
    pl5.bridge._feed(0xB0, True)                    # 双踩：down/up/down
    time.sleep(0.05)
    pl5.bridge._feed(0xB0, False)
    time.sleep(0.05)
    pl5.bridge._feed(0xB0, True)
    time.sleep(0.15)
    assert hits8 == ["play", "next"]
    pl5.shutdown()
    assert not pl5.bridge.running
    # 脉冲式固件（TurnerPro 实测）：真松开沿距按下仅 7-16ms——8ms 的 up
    # 是真松开，快踩进窗后照常结算单踩（同龄闸已按校准探针结论删除）
    hitsg4 = []
    eng4 = pedal.GestureEngine(hitsg4.append, spawn_timer=fake_spawn)
    eng4.configure({(("hid", 0xB0), "single"): "play",
                    (("hid", 0xB0), "double"): "panic"})
    eng4.feed(("hid", 0xB0), True, 600.0)
    eng4.feed(("hid", 0xB0), False, 600.008)        # 8ms 快踩：真松开 → 进窗
    assert hitsg4 == []                             # 等窗判定
    spawned[-1].cb()
    assert hitsg4 == ["play"]                       # 窗过期结算单踩
    eng4.feed(("hid", 0xB0), True, 601.0)           # 真按住：无长踩定时器
    n4 = len(spawned)
    eng4.feed(("hid", 0xB0), False, 601.6)          # 按住 0.6s 松开 → 进窗
    assert hitsg4 == ["play"] and len(spawned) == n4 + 1
    spawned[-1].cb()
    assert hitsg4 == ["play", "play"]               # 无第二踩：单踩
    # 学习器同款抖动闸：一次触点抖动不得学成双踩
    ln2 = object.__new__(pedal.Learner)
    ln2.cc = None
    ln2.events = []
    ln2.double_window = pedal.DOUBLE_WINDOW
    ln2.long_press = pedal.LONG_PRESS
    ln2._clock = lambda: 800.4
    ln2._raw_capture(0xB0, True, 800.0)
    ln2._raw_capture(0xB0, False, 800.008)          # 假 up：闸掉
    ln2._raw_capture(0xB0, True, 800.016)           # 密集重 down：闸掉
    ln2._raw_capture(0xB0, False, 800.3)            # 真松开
    ln2._clock = lambda: 800.7                      # 窗平静过期后判定
    assert ln2.result() == ("hid", "下一曲", 0xB0, "single")
    # 分断弹跳：回弹重压距上一松开 <30ms，不并成假双踩
    ln3 = object.__new__(pedal.Learner)
    ln3.cc = None
    ln3.events = []
    ln3.double_window = pedal.DOUBLE_WINDOW
    ln3.long_press = pedal.LONG_PRESS
    ln3._raw_capture(0xB0, True, 950.0)
    ln3._raw_capture(0xB0, False, 950.10)
    ln3._raw_capture(0xB0, True, 950.103)           # 3ms 回弹重压：闸掉
    ln3._raw_capture(0xB0, False, 950.3)            # 真松开
    ln3._clock = lambda: 950.8
    assert ln3.result() == ("hid", "下一曲", 0xB0, "single")
    # F1 回归：≥30ms 的迟到弹跳 down（引擎当按住重发、不后移 up 闸锚），
    # 学习器同语义——真 up 按「按压武装时刻」判龄，不误拆按压
    ln4 = object.__new__(pedal.Learner)
    ln4.cc = None
    ln4.events = []
    ln4.double_window = pedal.DOUBLE_WINDOW
    ln4.long_press = pedal.LONG_PRESS
    ln4._raw_capture(0xB0, True, 1000.0)
    ln4._raw_capture(0xB0, True, 1000.0308)         # 迟到弹跳重压：按住重发
    ln4._raw_capture(0xB0, False, 1000.053)         # 真 up（距武装 53ms）
    ln4._clock = lambda: 1000.5
    assert ln4.result() == ("hid", "下一曲", 0xB0, "single")
    # F2 回归：点学习时脚已在踏板上——游离首 up 不入账，双踩照常可学
    ln5 = object.__new__(pedal.Learner)
    ln5.cc = None
    ln5.events = []
    ln5.double_window = pedal.DOUBLE_WINDOW
    ln5.long_press = pedal.LONG_PRESS
    ln5._raw_capture(0xB0, False, 1100.0)           # 游离首 up：不入账
    ln5._raw_capture(0xB0, True, 1100.2)
    ln5._raw_capture(0xB0, False, 1100.3)
    ln5._raw_capture(0xB0, True, 1100.5)            # 距真松开 0.2s：双踩
    ln5._clock = lambda: 1100.6
    assert ln5.result() == ("hid", "下一曲", 0xB0, "double")
    # F3 回归：学习器 MIDI 同款迟滞——阈值附近振荡零假边沿（按压不拆碎）
    ln6 = object.__new__(pedal.Learner)
    ln6.cc = None
    ln6.events = []
    ln6.double_window = pedal.DOUBLE_WINDOW
    ln6.long_press = pedal.LONG_PRESS
    f = ln6._make("T")
    f(0xB0, 4, 70)                                  # 按下
    for v in (60, 70, 60, 70):                      # 44-63 悬停振荡
        f(0xB0, 4, v)
    assert ln6.events == [(("midi", 4), True, ln6.events[0][2])]
    f(0xB0, 4, 30)                                  # 真松开（真时刻入账）
    assert len(ln6.events) == 2                     # 一次干净按压、零假边沿
    # 游离 up 不后移抖动闸锚：其后 20ms 的真 down 仍受理（P3 回归）
    hitsga = []
    enga = pedal.GestureEngine(hitsga.append, spawn_timer=fake_spawn)
    enga.configure({(("hid", 0xB0), "single"): "play"})
    enga.feed(("hid", 0xB0), True, 1400.0)
    enga.feed(("hid", 0xB0), False, 1400.1)         # 正常松开（锚=1400.1）
    enga.feed(("hid", 0xB0), False, 1400.2)         # 游离 up：不后移锚
    assert enga.feed(("hid", 0xB0), True, 1400.22) is True   # 距锚 120ms
    enga.feed(("hid", 0xB0), False, 1400.5)
    assert hitsga == ["play", "play"]   # 受理的新踩松开照常触发（两次单踩）
    # MIDI 手势键迟滞：44-63 悬停区间振荡零假边沿（迟滞与抖动闸不失步）
    hitsm = []
    plm = pedal.PedalListener(hitsm.append)
    plm.apply("无此口", {"next": 4}, {}, "X", True,
              gestures={"next": "double"})
    plm._msg(0xB0, 4, 70)                           # 按下（≥64）
    time.sleep(0.05)                                # 按压时长
    for v in (60, 70, 60, 70):                      # 悬停区间振荡
        plm._msg(0xB0, 4, v)
    assert hitsm == []                              # 零假边沿
    time.sleep(0.02)                                # 按压时长 ≥30ms
    plm._msg(0xB0, 4, 0)                            # <44 才算松开
    time.sleep(0.06)                                # 双踩间隔
    plm._msg(0xB0, 4, 70)                           # 第二踩 → 双踩
    time.sleep(0.15)
    assert hitsm == ["next"]
    plm.shutdown()
    # 对照：纯单踩键仍走快路径零延迟（不受同库其他 temporal 键牵连）
    hits9 = []
    pl6 = pedal.PedalListener(hits9.append)
    pl6.apply("无此口", {}, {"play": 0xB0, "next": 0xB1}, "X", True,
              gestures={"play": "single", "next": "double"})
    assert pl6.bridge.binds == {0xB0: "play"}       # 0xB0 纯单踩=快路径
    pl6.bridge._feed(0xB1, True)                    # temporal 键：不即发
    time.sleep(0.05)
    assert hits9 == []
    pl6.bridge._feed(0xB0, True)                    # 纯单踩键：按下即发
    assert hits9 == ["play"]
    pl6.shutdown()

    # Learner hint 分支三元组（R3-P1 回归：三元组改造漏改本分支时，
    # 已选踩钉设备的学习主流程构造即 ValueError）。mock 枚举+open_in
    # 不触真设备（假口开不成→PortNotFound→跳过）。
    orig_in = pedal.mb._in_devices
    orig_open = pedal.mb.open_in
    pedal.mb._in_devices = lambda: [(0, "M-Vave"), (1, "loopMIDI Port")]
    pedal.mb.open_in = lambda idx, cb: (None, "mocked")
    try:
        lr = pedal.Learner("M-Vave", "", kb_ports=(("JUNO", 0),))
        assert lr.ports == []                # 构造本身不炸
    finally:
        pedal.mb._in_devices = orig_in
        pedal.mb.open_in = orig_open


def test_hotspot_logic():
    """ensure_on 状态机：未开→start→was_on=False；已开→只查→was_on=True。"""
    fake = {"ok": True, "on": False, "ssid": "X", "key": "K", "ip": None}
    calls = []

    def fake_run(mode, timeout):
        calls.append(mode)
        if mode == "start":
            fake["on"] = True
            fake["ip"] = "192.168.137.1"
        return dict(fake)       # state：返回当前 fake（start 后即 on）

    orig = hotspot._run
    hotspot._run = fake_run
    try:
        st = hotspot.ensure_on()
        assert st["ok"] and st["on"] and st["was_on"] is False and st["ip"]
        calls.clear()
        st = hotspot.ensure_on()
        assert st["was_on"] is True and calls == ["state"]
    finally:
        hotspot._run = orig

    # 结构化失败透传
    hotspot._run = lambda mode, timeout: {"ok": False, "err": "无网卡"}
    try:
        assert hotspot.ensure_on().get("err") == "无网卡"
    finally:
        hotspot._run = orig


def test_hotspot_script():
    """PS 脚本语法可编译（CI/本机都跑）；state/lan_ips 查询只读，失败也须
    结构化。"""
    import subprocess
    for script in (hotspot._PS, hotspot._PS_IPS):
        with tempfile.NamedTemporaryFile("w", suffix=".ps1", delete=False,
                                         encoding="utf-8-sig") as f:
            f.write(script)
            path = f.name
        try:
            ok = False
            detail = ""
            for attempt in range(2):    # 本机突发窗口下 CreateProcess 偶发
                try:                    #   WinError 50/6（EDR 交互），重试一次
                    p = subprocess.run(
                        ["powershell", "-NoProfile", "-Command",
                         "[void][scriptblock]::Create((Get-Content -Raw "
                         "-LiteralPath '%s')); 'SYNTAX_OK'" % path],
                        capture_output=True, timeout=90,
                        stdin=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
                    ok = b"SYNTAX_OK" in p.stdout
                    detail = p.stderr.decode("utf-8", "replace")
                except OSError as e:
                    detail = str(e)
                if ok:
                    break
                time.sleep(0.5)
            assert ok, detail
        finally:
            os.unlink(path)
    r = hotspot._run("state", timeout=60)
    assert isinstance(r, dict) and isinstance(r.get("ok"), bool), r
    st = hotspot.state()
    assert isinstance(st, dict) and isinstance(st.get("ok"), bool), st
    ips = hotspot.lan_ips()
    # 环回恒在（PS 层只排 APIPA）。state 正常而 ips 空=真回归（脚本输出
    # 坏掉会退化为空列表）；两者同败=本机 EDR 偶发拦 PS 子进程的窗口期
    # （WinError 50/6，同上方语法检查重试先例），此时不作枚举判定。
    if st.get("ok"):
        assert ips and all(
            isinstance(i, str) and i and isinstance(n, str)
            for i, n in ips), (st, ips)


class _FakeWebApp:
    """web_remote 需要的 App 侧接口：calls/q 队列 + 状态属性 + 控制方法。"""

    def __init__(self):
        self.calls = queue.Queue()
        self.q = queue.Queue()
        self.calls_urgent = queue.Queue()   # App.urgent 替身通道
        self.web_cfg = dict(web_remote.DEFAULT_WEB_REMOTE)
        self.cur = None
        self.ctrl = None
        self.watch = None
        self.pl_keys = ["A队/歌一", "B队/歌二"]
        self.by_key = {"A队/歌一": {"name": "歌一"},
                       "B队/歌二": {"name": "歌二"}}
        self.durations = {"A队/歌一": 213.0}
        self._web_snap = {}
        self.done = []
        # 远程踩钉转发（/pedal/event）所需状态
        self.pedal = None
        self.pedal_remote_enabled = False
        self._pedal_seq = {}
        self._pedal_rate = {}
        self._pedal_gwin = [0.0, 0]
        self._pedal_gwin_lock = threading.Lock()
        self.inj = []

    def pedal_remote_inject(self, payload):
        self.inj.append(payload)
        return {"ok": True}

    def _transport(self, a):
        self.done.append(("transport", a))

    def _next(self):
        self.done.append("next")

    def _prev(self):
        self.done.append("prev")

    def _panic(self):
        self.done.append("panic")

    def _switch(self, i, via, play_after=False):
        self.done.append(("switch", i, via))

    def _persist_web_remote(self):
        pass                        # 测试里绝不写真 config.json

    def urgent(self, fn):
        """App.urgent 替身：紧急调用（全停）走独立通道。"""
        self.calls_urgent.put(fn)


class _FakeDevice(BaseHTTPRequestHandler):
    """假翻谱设备：收 /turn 推送并记录 body。"""
    hits = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        _FakeDevice.hits.append(json.loads(self.rfile.read(n)))
        self.send_response(200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *a):
        pass


_LOOPBACK = "127.0.0.1"     # 测试请求只打本机回环：主机名钉死，端口/路径显式校验


def _http_req(method, port, path, body=None, host=_LOOPBACK):
    """测试专用请求：主机字面量显式传入（默认回环），端口/路径显式校验。"""
    assert isinstance(port, int) and 0 < port < 65536
    assert isinstance(path, str) and path.startswith("/")
    conn = http.client.HTTPConnection(host, port, timeout=3)
    try:
        conn.request(method, path, body=body,
                     headers={"Content-Type": "application/json"}
                     if body else {})
        r = conn.getresponse()
        data = r.read().decode("utf-8")
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, {"raw": data}
    finally:
        conn.close()


def _http_get(port, path, host=_LOOPBACK):
    return _http_req("GET", port, path, host=host)


def _http_post(port, path, obj=None, raw=None):
    return _http_req("POST", port, path,
                     raw if raw is not None else json.dumps(obj or {}))


def _start_fake_device():
    srv = web_remote.ThreadingHTTPServer((_LOOPBACK, 0), _FakeDevice)
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    return srv, srv.server_address[1]


def test_web_api():
    """HTTP API 全链路（离线）：state/cmd/claim/update/test + 假设备收包。"""
    app = _FakeWebApp()
    app._web_snap = web_remote.build_snapshot(app, True, "歌一")
    thsrv = _start_fake_device()         # 假翻谱设备（回环随机端口）
    reg = web_remote.DeviceRegistry([], app.q.put)
    srv = web_remote.WebServer((_LOOPBACK, 0), app, reg, lambda: thsrv[1])
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        # 页面可取、APK 下载桩验证、未知路径 404
        assert _http_get(port, "/")[0] == 200
        real_apk = web_remote._apk_file
        web_remote._apk_file = lambda: b"PKxx"
        try:
            code, j = _http_get(port, "/app.apk")
            assert code == 200 and j["raw"].startswith("PK")
        finally:
            web_remote._apk_file = real_apk
        web_remote._apk_file = lambda: None
        try:
            assert _http_get(port, "/app.apk")[0] == 404
        finally:
            web_remote._apk_file = real_apk
        assert _http_get(port, "/nope")[0] == 404
        for icon_path in ("/favicon.ico", "/apple-touch-icon.png"):
            conn = http.client.HTTPConnection(_LOOPBACK, port, timeout=3)
            conn.request("GET", icon_path)
            r = conn.getresponse()
            raw = r.read()
            conn.close()
            assert r.status == 200 and raw[:4] == b"\x89PNG", icon_path
        # 双版页面：浏览器版无翻谱面板、APP 版承载翻谱设置
        assert "/app.apk" in web_remote.PAGE_BROWSER
        assert "翻谱设置" not in web_remote.PAGE_BROWSER
        assert "翻谱设置" in web_remote.PAGE_APP
        assert "取消登记" in web_remote.PAGE_APP
        # /state 快照
        code, snap = _http_get(port, "/state")
        assert code == 200 and snap["open"] and snap["confirm"]
        assert snap["projName"] == "歌一"
        assert snap["tstate"] == "stopped"   # 假 app 无 watch → 未在播放
        assert snap["pos"] == 0 and snap["dur"] == 0
        assert snap["songs"][0]["name"] == "歌一"
        assert snap["songs"][0]["dur"] == "3:33"
        assert snap["songs"][0]["key"] == "A队/歌一"   # 行键直取（防漂移）
        # NOW/弹窗「从」名用真实工程名（对齐 PC 横幅），不再按 cur 查《？》
        assert "st.projName" in web_remote.PAGE_COMMON
        # /cmd：入队后在"主线程"执行
        assert _http_post(port, "/cmd", {"action": "next"})[1]["ok"]
        app.calls.get_nowait()()
        assert app.done == ["next"]
        assert _http_post(port, "/cmd",
                          {"action": "switch", "index": 1})[0] == 200
        app.calls.get_nowait()()
        assert app.done == ["next", ("switch", 1, "手动")]
        # 非法输入
        assert _http_post(port, "/cmd",
                          {"action": "switch", "index": 9})[0] == 400
        assert _http_post(port, "/cmd",
                          {"action": "switch", "index": True})[0] == 400
        assert _http_post(port, "/cmd", {"action": "wat"})[0] == 400
        assert _http_post(port, "/cmd", raw=b"not json")[0] == 400
        # 切换中：普通动作 409，全停放行
        app._web_snap = dict(app._web_snap, busy=True)
        assert _http_post(port, "/cmd", {"action": "play"})[0] == 409
        assert _http_post(port, "/cmd", {"action": "panic"})[0] == 200
        app.calls_urgent.get_nowait()()     # 全停走紧急通道（App.urgent）
        assert app.done[-1] == "panic"
        app._web_snap = dict(app._web_snap, busy=False)
        # 设备认领：自动槽位 + IP 来自连接 + 幂等
        code, j = _http_post(port, "/device/claim",
                             {"name": "主谱台", "screen": {"w": 1280, "h": 800}})
        assert code == 200 and j["device"]["slot"] == 1
        assert j["device"]["ip"] == _LOOPBACK
        assert len(reg.snapshot()) == 1
        code, j = _http_post(port, "/device/claim", {"name": "主谱台2"})
        assert len(reg.snapshot()) == 1 and j["device"]["name"] == "主谱台2"
        # 改名字 + 测试推送（假设备收包）：语义协议 body 只有 dir+test，
        # 翻页方法与坐标组装在 APP 端本机设置里（/device/test 是测试按钮
        # → test:1，APP 端先切后台再执行）
        assert _http_post(port, "/device/update", {"name": "主谱台X"})[0] == 200
        assert reg.snapshot()[0]["name"] == "主谱台X"
        _FakeDevice.hits = []
        assert _http_post(port, "/device/test", {"dir": "next"})[0] == 200
        dl = time.monotonic() + 2.0    # 异步推送 deadline 轮询（评审 I-FLAKE2）
        while not _FakeDevice.hits and time.monotonic() < dl:
            time.sleep(0.02)
        assert _FakeDevice.hits == [{"dir": "next", "test": 1}]
        _FakeDevice.hits = []
        assert _http_post(port, "/device/test", {"dir": "prev"})[0] == 200
        dl = time.monotonic() + 2.0
        while not _FakeDevice.hits and time.monotonic() < dl:
            time.sleep(0.02)
        assert _FakeDevice.hits == [{"dir": "prev", "test": 1}]
        assert _http_post(port, "/device/test", {"dir": "bad"})[0] == 400
        # 取消登记：记录删除、幂等二次 400
        assert _http_post(port, "/device/unregister", {})[0] == 200
        assert len(reg.snapshot()) == 0
        assert _http_post(port, "/device/unregister", {})[0] == 400
        # 未认领设备不能改
        reg2 = web_remote.DeviceRegistry([], app.q.put)
        srv2 = web_remote.WebServer((_LOOPBACK, 0), app, reg2,
                                    lambda: thsrv[1])
        port2 = srv2.server_address[1]
        threading.Thread(target=srv2.serve_forever,
                         kwargs={"poll_interval": 0.05}, daemon=True).start()
        try:
            assert _http_post(port2, "/device/update",
                              {"name": "x"})[0] == 400
        finally:
            srv2.shutdown()
            srv2.server_close()
    finally:
        srv.shutdown()
        srv.server_close()
        thsrv[0].shutdown()
        thsrv[0].server_close()


def test_bind_retry():
    """热点 IP 未就位（bind 报 WinError 10049）应限期重试而非放弃。"""
    real = web_remote.WebServer
    calls = []

    def flaky(*a, **k):
        calls.append(1)
        if len(calls) == 1:
            raise OSError(10049, "在其上下文中，该请求的地址无效")
        return real(*a, **k)

    web_remote.WebServer = flaky
    try:
        srv = web_remote._bind_web(None, None, lambda: 0, _LOOPBACK, 0,
                                   web_remote.PAGE_BROWSER)
        srv.server_close()
        assert len(calls) == 2, calls
    finally:
        web_remote.WebServer = real


def test_webremote_lifecycle():
    """总开关生命周期：开=起服务；关=服务停；热点按所有权关。
    hotspot 打桩，服务绑 127.0.0.1，翻谱端口未配=优雅降级。"""
    st = {"was_on": False, "stops": []}

    def fake_ensure():
        return {"ok": True, "on": True, "was_on": st["was_on"],
                "ssid": "S", "key": "K", "ip": _LOOPBACK}

    def fake_stop():
        st["stops"].append(1)
        return {"ok": True}

    orig = (hotspot.ensure_on, hotspot.stop)
    hotspot.ensure_on, hotspot.stop = fake_ensure, fake_stop
    app = _FakeWebApp()
    try:
        wr = web_remote.WebRemote(
            app, {"enabled": True, "serverPort": 0, "taskerPort": 8766,
                  "midiIn": "", "devices": []})
        wr.apply()                      # was_on=False → 热点是我们开的
        assert wr.server is not None and wr.hotspot_owner
        assert _http_get(wr.server.server_address[1], "/state")[0] == 200
        # 总开关关：服务停、热点按所有权关闭
        wr.apply(enabled=False)
        assert wr.server is None and wr.hotspot_owner is False
        assert st["stops"] == [1]
        # 热点开不出来：整组降级且不崩
        hotspot.ensure_on = lambda: {"ok": False, "err": "无网卡"}
        wr = web_remote.WebRemote(
            app, {"enabled": True, "serverPort": 0, "taskerPort": 8766,
                  "midiIn": "", "devices": []})
        wr.apply()
        assert wr.server is None
        assert any("无网卡" in str(m) for m in list(app.q.queue))
    finally:
        hotspot.ensure_on, hotspot.stop = orig


def _local_lan_ip():
    """本机真实局域网 IP（UDP connect 不发包只查路由源地址）：lan 模式测试
    的服务地址必须是本机真网卡 IP，bind 才会成功。"""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("192.168.50.1", 9))
        ip = s.getsockname()[0]
    finally:
        s.close()
    assert web_remote.valid_push_ip(ip) and not ip.startswith("127."), \
        "测试机没有可绑定的局域网地址（%r），lan 模式用例无法执行" % ip
    return ip


def test_webremote_lan_mode():
    """lan 服务模式：全程不碰热点；地址选取=显式配置>唯一候选自动>多候选
    待选>无候选降级，环回候选被过滤；hotspot→lan 切换收掉自开热点。"""
    orig = (hotspot.ensure_on, hotspot.stop, hotspot.lan_ips)

    def boom(*a, **k):
        raise AssertionError("lan 模式不得调用热点")

    def fake_stop():
        stops.append(1)
        return {"ok": True}

    lan_ip = _local_lan_ip()
    hotspot.ensure_on = boom
    stops = []
    hotspot.stop = fake_stop
    try:
        # 唯一候选（环回被过滤）：自动选用，服务起在候选 IP 上，热点零调用
        hotspot.lan_ips = lambda: [(lan_ip, "以太网"), ("127.0.0.1", "环回")]
        app = _FakeWebApp()
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "lan", "serverPort": 0,
                  "taskerPort": 8766, "midiIn": "", "devices": []})
        wr.apply()
        assert wr.server is not None
        assert wr.server.server_address[0] == lan_ip
        assert not wr.hotspot_owner and stops == []
        assert _http_get(wr.server.server_address[1], "/state",
                         host=lan_ip)[0] == 200
        wr.shutdown()
        assert wr.server is None and stops == []   # lan 模式退出不动热点
        # 多候选未指定：不猜，整套不起并报出全部候选
        hotspot.lan_ips = lambda: [(lan_ip, "以太网"), ("10.1.2.3", "WLAN")]
        app = _FakeWebApp()
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "lan", "serverPort": 0,
                  "taskerPort": 8766, "midiIn": "", "devices": []})
        wr.apply()
        assert wr.server is None
        msgs = " ".join(str(m) for m in list(app.q.queue))
        assert lan_ip in msgs and "10.1.2.3" in msgs
        # 多候选 + 显式配置地址生效（免去「多个待选」拦截）
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "lan", "ip": lan_ip,
                  "serverPort": 0, "taskerPort": 8766, "midiIn": "",
                  "devices": []})
        wr.apply()
        assert wr.server is not None
        assert wr.server.server_address[0] == lan_ip
        wr.shutdown()
        # 显式配置地址失效：回落候选规则（唯一候选自愈并提示）
        hotspot.lan_ips = lambda: [(lan_ip, "以太网")]
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "lan", "ip": "192.168.1.99",
                  "serverPort": 0, "taskerPort": 8766, "midiIn": "",
                  "devices": []})
        wr.apply()
        assert wr.server.server_address[0] == lan_ip
        assert any("192.168.1.99" in str(m) for m in list(app.q.queue))
        wr.shutdown()
        # 无候选：整套不起且明说
        hotspot.lan_ips = lambda: []
        app = _FakeWebApp()
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "lan", "serverPort": 0,
                  "taskerPort": 8766, "midiIn": "", "devices": []})
        wr.apply()
        assert wr.server is None
        assert any("局域网" in str(m) for m in list(app.q.queue))
        # 未知 mode 值保守回退 hotspot 路径
        hotspot.ensure_on = lambda: {"ok": True, "on": True, "was_on": True,
                                     "ssid": "S", "key": "K", "ip": _LOOPBACK}
        wr = web_remote.WebRemote(
            app, {"enabled": True, "mode": "weird", "serverPort": 0,
                  "taskerPort": 8766, "midiIn": "", "devices": []})
        wr.apply()
        assert wr.mode == "hotspot" and wr.server is not None
        wr.shutdown()
        # hotspot→lan 热切换：此前自开的热点当场收掉，lan 服务接管
        hotspot.ensure_on = lambda: {"ok": True, "on": True, "was_on": False,
                                     "ssid": "S", "key": "K", "ip": _LOOPBACK}
        hotspot.lan_ips = lambda: [(lan_ip, "以太网")]
        wr = web_remote.WebRemote(
            app, {"enabled": True, "serverPort": 0, "taskerPort": 8766,
                  "midiIn": "", "devices": []})
        wr.apply()
        assert wr.hotspot_owner
        wr.apply(mode="lan")
        assert stops == [1] and not wr.hotspot_owner
        assert wr.server.server_address[0] == lan_ip
        wr.shutdown()
        assert stops == [1]                # 已收过，退出不再重复关
    finally:
        hotspot.ensure_on, hotspot.stop, hotspot.lan_ips = orig


def test_score_combo():
    """判定矩阵（设计第五节）：恰一命令+≥1设备=合法；其余非法。"""
    f = web_remote.combo_evaluate
    assert f({48, 72}) == (48, [72])
    assert f({49, 74, 81}) == (49, [74, 81])
    assert f({48, 72, 73, 81}) == (48, [72, 73, 81])   # 窗口内多设备
    for bad in ({48}, {72, 81}, {48, 49, 72}, {49, 82}):
        try:
            f(bad)
            raise AssertionError("应判非法：%r" % bad)
        except ValueError:
            pass


def test_score_push_ip():
    """推送收口：只认私网/环回点分 IPv4，公网/链路本地/主机名全拒。"""
    ok = web_remote.valid_push_ip
    assert ok("192.168.137.2") and ok("10.0.0.5") and ok("127.0.0.1")
    assert ok("172.16.1.1") and ok("172.31.255.255")
    assert ok("100.64.0.1") and ok("100.127.255.254")   # Tailscale CGNAT
    for bad in ("8.8.8.8", "169.254.169.254", "172.32.0.1",
                "100.63.0.1", "100.128.0.1", "100.0.0.1",
                "abc", "", None, "300.1.1.1", "192.168.1", "pad.local"):
        assert not ok(bad), bad


def test_score_window():
    """归并窗口：同窗归并去重、跨窗成新组合、非法组合只报不推。"""
    now = [0.0]
    pushed, reports = [], []
    reg = web_remote.DeviceRegistry(
        [{"slot": 1, "name": "A", "ip": "192.168.137.2",
          "method": "single", "enabled": True, "screen": {"w": 1000, "h": 500}},
         {"slot": 2, "name": "B", "ip": "192.168.137.3",
          "enabled": False, "screen": {"w": 800, "h": 600}}],
        reports.append)
    hub = web_remote.ScoreTurnHub(reg, lambda: 8766, reports.append,
                                  clock=lambda: now[0])
    orig = web_remote.push_async
    web_remote.push_async = lambda dev, d, port, rep: pushed.append(
        (dev["name"], d))
    try:
        # 同窗 48+72+73 → A 上一页；B（音符73/槽位2）停用跳过
        hub.submit(48)
        time.sleep(0.04)
        now[0] = 0.05
        hub.submit(72)
        hub.submit(73)
        time.sleep(0.25)
        assert pushed == [("A", "prev")], pushed
        assert any("停用" in m for m in reports)
        # 窗口外重复命令 = 新组合；49 → 下一页
        now[0] = 0.5
        hub.submit(49)
        hub.submit(72)              # 去重：同窗重复设备音符只发一次
        hub.submit(72)
        time.sleep(0.25)
        assert pushed == [("A", "prev"), ("A", "next")], pushed
        # 非法：仅设备音符 / 48+49 同发
        now[0] = 1.0
        hub.submit(72)
        time.sleep(0.25)
        now[0] = 1.5
        hub.submit(48)
        hub.submit(49)
        time.sleep(0.25)
        assert pushed == [("A", "prev"), ("A", "next")]
        assert sum("非法" in m for m in reports) >= 2
    finally:
        web_remote.push_async = orig
        hub.close()


def test_pedal_remote():
    """远程踩钉转发：LKC/AKC 双表映射 + DeviceBridge.inject（重定基准注入/
    学习捕获/静音/跨源去重/pending 隔离）+ RemoteClock 跨包锚定 +
    HTTP /pedal/event 端点 + /state 快照 pedalRemote。"""
    # ---- 键码映射：期望值取自 AOSP《Keyboard devices》码表与 Windows VK
    # 常量（外部知识），不取自被测表自身——表错测试必须红 ----
    # scanCode = Linux 键码（getScanCode 实况）：
    assert pedal.remote_key_to_vk(164, 85) == 0xB3   # KEY_PLAYPAUSE → 播放暂停
    assert pedal.remote_key_to_vk(163, 87) == 0xB0   # KEY_NEXTSONG → 下一曲
    assert pedal.remote_key_to_vk(165, 88) == 0xB1   # KEY_PREVIOUSSONG → 上一曲
    assert pedal.remote_key_to_vk(166, 86) == 0xB2   # KEY_STOPCD → 停止
    assert pedal.remote_key_to_vk(104, 92) == 0x21   # KEY_PAGEUP → 上翻页
    assert pedal.remote_key_to_vk(109, 93) == 0x22   # KEY_PAGEDOWN → 下翻页
    assert pedal.remote_key_to_vk(28, 66) == 0x0D    # KEY_ENTER → 回车
    assert pedal.remote_key_to_vk(1, 111) == 0x1B    # KEY_ESC
    assert pedal.remote_key_to_vk(14, 67) == 0x08    # KEY_BACKSPACE
    assert pedal.remote_key_to_vk(15, 61) == 0x09    # KEY_TAB
    assert pedal.remote_key_to_vk(57, 62) == 0x20    # KEY_SPACE
    assert pedal.remote_key_to_vk(30, 29) == 0x41    # KEY_A → 'A'（LKC 30 非 usage '1'）
    assert pedal.remote_key_to_vk(2, 8) == 0x31      # KEY_1 → '1'（LKC 2 非 usage '2'）
    assert pedal.remote_key_to_vk(11, 7) == 0x30     # KEY_0 → '0'
    assert pedal.remote_key_to_vk(59, 131) == 0x70   # F1
    assert pedal.remote_key_to_vk(68, 140) == 0x79   # F10
    assert pedal.remote_key_to_vk(87, 143) == 0x7A   # LKC 87=F11（≠AKC 87=下一曲）
    assert pedal.remote_key_to_vk(183, 143) == 0x7C  # F13（kc=143 是 NumLock，
    assert pedal.remote_key_to_vk(None, 143) is None  #   绝不映射成 F13——
    assert pedal.remote_key_to_vk(None, 149) is None  #   小键盘键码非 F 键）
    assert pedal.remote_key_to_vk(None, 326) == 0x7C  # AKC F13（Android 16+）
    assert pedal.remote_key_to_vk(None, 337) == 0x87  # AKC F24
    assert pedal.remote_key_to_vk(194, None) == 0x87  # LKC F24
    assert pedal.remote_key_to_vk(113, 164) == 0xAD  # KEY_MUTE → 静音
    assert pedal.remote_key_to_vk(115, 24) == 0xAF   # KEY_VOLUMEUP
    assert pedal.remote_key_to_vk(119, 121) == 0x13  # KEY_PAUSE/BREAK → VK_PAUSE
    # scanCode 不可用时按 Android keycode 兜底（个别栈 scanCode 报 0）：
    assert pedal.remote_key_to_vk(None, 85) == 0xB3
    assert pedal.remote_key_to_vk(None, 92) == 0x21
    assert pedal.remote_key_to_vk(None, 29) == 0x41
    assert pedal.remote_key_to_vk(None, 7) == 0x30
    assert pedal.remote_key_to_vk(None, 131) == 0x70
    # 命名空间隔离：LKC 87=F11，绝不能落进 AKC 87=下一曲的映射
    assert pedal.remote_key_to_vk(87, None) == 0x7A
    assert pedal.remote_key_to_vk(True, None) is None
    assert pedal.remote_key_to_vk(0x999, 0x999) is None

    # ---- RemoteClock：跨包锚定（APP 单调时戳差值外推，抖动/重试不进窗） ----
    clk = pedal.RemoteClock()
    t0 = 100.0
    assert clk.anchor(10000, t0) == t0              # 首包锚在到达时刻
    assert clk.anchor(10200, t0 + 0.5) == t0 + 0.2  # +200ms 外推（到达抖动 0.3s 被剔）
    assert clk.anchor(10500, t0 + 1.0) == t0 + 0.5  # 累计单调
    assert clk.anchor(4000, t0 + 2.0) == t0 + 2.0   # et 回跳=APP 重启：重锚在到达时刻
    clk2 = pedal.RemoteClock()
    assert clk2.anchor(None, 7.0) == 7.0            # et 缺失退回到达时刻
    assert clk2.anchor(True, 8.0) == 8.0            # bool 拒收

    # ---- inject：单踩快路径（重定基准时间戳，去抖一致） ----
    hits = []
    br = pedal.DeviceBridge(hits.append)
    br.configure(binds={0xB0: "next"}, device_hint="X")
    now = time.monotonic()
    assert br.inject(0xB0, True, now - 0.010)       # down 沿（10ms 前）即触发
    assert hits == ["next"]
    assert br.inject(0xB0, False, now)              # up 沿照常喂入（返回值≠触发）
    assert hits == ["next"]
    br.inject(0xB0, True, now + 0.05)               # 去抖窗内第二踩：喂入但不触发
    assert hits == ["next"]
    br.inject(0xB0, False, now + 0.06)              # 松开沿归位（真实序列必有 up）
    assert hits == ["next"]
    time.sleep(0.16)
    assert br.inject(0xB0, True)                    # t 缺省=当下；窗后可再触发
    assert hits == ["next", "next"]

    # 跨源去重：同键 down 沿距本地蓝牙沿 <0.15s → 丢弃远程份（双输出保险）
    hits4 = []
    br4 = pedal.DeviceBridge(hits4.append)
    br4.configure(binds={0xB0: "next"}, device_hint="X")
    br4._last_hid_down = (0xB0, time.monotonic() - 0.05)
    assert not br4.inject(0xB0, True)
    assert hits4 == [] and br4.remote_event_t == 0.0  # 被去重不算事件（健康口径）
    br4._last_hid_down = (0xB0, time.monotonic() - 0.5)
    assert br4.inject(0xB0, True)
    assert hits4 == ["next"] and br4.remote_event_t > 0.0

    # 学习捕获：注入走 _feed 同层 → capture 直传（重定基准 t，包内间距保留）
    cap = []
    br.learning = True
    br.capture = lambda vk, d, t: cap.append((vk, d, t))
    base = time.monotonic()
    br.inject(0x0D, True, base - 0.012)
    br.inject(0x0D, False, base)
    assert [(v, d) for v, d, _t in cap] == [(0x0D, True), (0x0D, False)]
    assert 0.010 <= cap[1][2] - cap[0][2] <= 0.014  # 12ms 按压间距不被抹平
    # pending 隔离：拦截开启时本地蓝牙按下沿留有回执配对，远程 up 绝不
    # 消费它合成出从未发生的按压对（P2-7）
    br.capture = lambda vk, d, t: cap.append((vk, d, t))
    br._pending[0x0D] = time.monotonic()            # 伪造本地热键回执
    br.inject(0x0D, False, base)
    assert cap[-1] == (0x0D, False, base)           # 直传，未配对成按压对
    br.learning = False
    br.capture = None

    # 静音：注入被丢（与本地路径同语义），事件时间戳仍更新（健康显示）
    hits5 = []
    br5 = pedal.DeviceBridge(hits5.append)
    br5.configure(binds={0xB0: "next"}, device_hint="X")
    br5.silent = True
    br5.inject(0xB0, True)
    assert hits5 == [] and br5.remote_event_t > 0.0

    # temporal 键：注入进引擎，包内 dt 重定基准供双踩窗判定
    hitsg = []

    class _FT:
        def __init__(s, delay, cb):
            s.delay, s.cb, s.dead = delay, cb, False

        def cancel(s):
            s.dead = True

    eng = pedal.GestureEngine(hitsg.append,
                              spawn_timer=lambda d, c: _FT(d, c))
    eng.configure({(("hid", 0xB0), "double"): "next",
                   (("hid", 0xB0), "single"): "play"})
    br6 = pedal.DeviceBridge(hitsg.append)
    br6.configure(binds={}, device_hint="X", engine=eng, temporal={0xB0})
    t1d = time.monotonic() - 0.2
    br6.inject(0xB0, True, t1d)                     # 第一踩
    br6.inject(0xB0, False, t1d + 0.012)
    assert hitsg == []                              # 等双踩窗判定
    br6.inject(0xB0, True)                          # 0.188s 后第二踩落下
    assert hitsg == ["next"]                        # 双踩即触发（单踩定时器被取消）

    # ---- HTTP /pedal/event 端点 ----
    app = _FakeWebApp()
    reg = web_remote.DeviceRegistry([], app.q.put)
    srv = web_remote.WebServer((_LOOPBACK, 0), app, reg, lambda: 8766)
    port = srv.server_address[1]
    threading.Thread(target=srv.serve_forever,
                     kwargs={"poll_interval": 0.05}, daemon=True).start()
    try:
        pkt = {"device": "tp", "seq": 5, "et": 12345,
               "events": [{"vk": 163, "kc": 87, "down": True, "dt": 0},
                          {"vk": 163, "kc": 87, "down": False, "dt": 12}]}
        # 开关关闭 → 403（转发端识别后停发）
        assert _http_post(port, "/pedal/event", pkt)[0] == 403
        app.pedal_remote_enabled = True
        code, j = _http_post(port, "/pedal/event", pkt)
        assert code == 200 and j["ok"] and len(app.inj) == 1
        assert app.inj[0]["events"][0]["vk"] == 163      # LKC 原样透传给 App 层
        assert app.inj[0]["et"] == 12345
        app._pedal_rate.clear()         # 逐包隔离 20ms 限流（不赌真实连发间隔）
        code, j = _http_post(port, "/pedal/event", dict(pkt))
        assert code == 200 and j.get("dup") is True and len(app.inj) == 1
        app._pedal_rate.clear()
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 6, "hb": True})
        assert code == 200 and j["ok"] and len(app.inj) == 2
        app._pedal_rate.clear()
        # seq 回退=APP 进程重启：不判 dup，作为新会话照常收包
        app._pedal_rate.clear()
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 2, "hb": True})
        assert code == 200 and not j.get("dup") and len(app.inj) == 3
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 2, "hb": True})
        assert code == 200 and j.get("dup") is True and len(app.inj) == 3
        app._pedal_rate.clear()
        # et 上界=JSON 安全整数 2^53（uptimeMillis 是 long）：长醒时设备
        # （累计 >24.8 天后 et 超 2^31）不得被拒——否则每脚 400 静默丢弃
        # 而心跳照常 200，链路绿灯踩钉全灭
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 13, "sid": "oldtab",
                              "et": 2 ** 31,
                              "events": [{"vk": 163, "kc": 87, "down": True,
                                          "dt": 0}]})
        assert code == 200 and j["ok"], (code, j)
        app._pedal_rate.clear()
        # 上界本身钉住：2^53（JSON 安全整数）放行、2^53+1 拒收
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 14, "sid": "oldtab",
                              "et": 2 ** 53,
                              "events": [{"vk": 163, "kc": 87, "down": True,
                                          "dt": 0}]})
        assert code == 200 and j["ok"], (code, j)
        code, j = _http_post(port, "/pedal/event",
                             {"device": "tp", "seq": 15, "sid": "oldtab",
                              "et": 2 ** 53 + 1,
                              "events": [{"vk": 163, "kc": 87, "down": True,
                                          "dt": 0}]})
        assert code == 400, (code, j)
        # 坏结构 400：vk/et 传 JSON true（bool 是 int 子类，必须显式拒）
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 7, "et": 1,
                               "events": [{"vk": True, "kc": 87, "down": True}]})
        assert code == 400
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 8, "et": True,
                               "events": [{"vk": 163, "kc": 87, "down": True}]})
        assert code == 400
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 9, "events": []})
        assert code == 400
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 10, "events":
                               [{"vk": 163, "kc": 87, "down": 1}]})
        assert code == 400
        # 限流 429：伪造成 20ms 内刚发过包（确定性，不赌真实连发间隔）。
        # 预支 60s：handler 侧 now-t 为负恒 <0.02——老写法 t=当前时刻，
        # elapsed=HTTP 往返时延，机器负载一高超过 20ms 就偶发 200
        app._pedal_rate.clear()
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 11, "hb": True})
        assert code == 200
        app._pedal_rate["tp"] = time.monotonic() + 60
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "tp", "seq": 12, "hb": True})
        assert code == 429
        # 设备数上限：填满 32 席后第 33 个 device 起 429（防未知设备名刷爆
        # 去重/限流表）
        time.sleep(1.05)                # 越过全局限流窗（40 包/秒），隔离断言
        app._pedal_seq.clear()
        for i in range(32):
            code, _j = _http_post(port, "/pedal/event",
                                  {"device": "d%d" % i, "seq": 1, "hb": True})
            assert code == 200, i
        code, _j = _http_post(port, "/pedal/event",
                              {"device": "overflow", "seq": 1, "hb": True})
        assert code == 429
    finally:
        srv.shutdown()

    # ---- 生产路径 App.pedal_remote_inject 直测（绕过 Tk 构造） ----
    import setlist_gui as sg
    app3 = object.__new__(sg.App)
    app3.q = queue.Queue()
    hits7 = []
    br7 = pedal.DeviceBridge(hits7.append)
    br7.configure(binds={0xB0: "next"}, device_hint="X")
    app3.pedal = pedal.PedalListener.__new__(pedal.PedalListener)
    app3.pedal.bridge = br7
    # 媒体键实况值（LKC 163）→ VK_NEXT → next；et 锚定不抛错
    r = app3.pedal_remote_inject({"device": "tp", "et": 5000, "events": [
        {"vk": 163, "kc": 87, "down": True, "dt": 0},
        {"vk": 163, "kc": 87, "down": False, "dt": 10}]})
    assert r["ok"] and hits7 == ["next"]
    hb_before = br7.remote_hb_t
    app3.pedal_remote_inject({"device": "tp", "hb": True})
    assert br7.remote_hb_t >= hb_before
    n0 = br7.remote_unknown
    app3.pedal_remote_inject({"device": "tp", "et": 9000, "events": [
        {"vk": 555, "kc": 555, "down": True, "dt": 0},
        {"vk": 555, "kc": 555, "down": False, "dt": 5}]})
    assert br7.remote_unknown == n0 + 2 and hits7 == ["next"]   # 丢弃且计数
    # 跨包锚定：包间到达隔 ≥300ms，但 APP 时差 250ms——捕获到的 down/up
    # 间距=250ms（网络抖动/延迟不进手势窗）
    cap2 = []
    br7.learning = True
    br7.capture = lambda vk, d, t: cap2.append((vk, d, t))
    app3.pedal_remote_inject({"device": "tp", "et": 20000, "events": [
        {"vk": 163, "kc": 87, "down": True, "dt": 0}]})
    time.sleep(0.3)
    app3.pedal_remote_inject({"device": "tp", "et": 20250, "events": [
        {"vk": 163, "kc": 87, "down": False, "dt": 0}]})
    gap = cap2[1][2] - cap2[0][2]
    assert 0.24 <= gap <= 0.26, gap

    # ---- /state 快照 pedalRemote 三态 ----
    app2 = _FakeWebApp()
    app2._web_snap = web_remote.build_snapshot(app2, True, "歌一")
    assert app2._web_snap["pedalRemote"] is None    # 无 pedal 对象：字段缺省
    app2.pedal = type("P", (), {"bridge": pedal.DeviceBridge(None),
                                "muted": False})()
    snap = web_remote.build_snapshot(app2, True, "歌一")
    assert snap["pedalRemote"] == {"enabled": False, "muted": False,
                                   "link": "never",
                                   "unknown": 0, "lastEventAge": None}
    app2.pedal.bridge.note_remote_hb()
    app2.pedal.bridge.inject(0xB0, True)
    snap = web_remote.build_snapshot(app2, True, "歌一")
    pr = snap["pedalRemote"]
    assert pr["link"] == "ok" and 0.0 <= pr["lastEventAge"] <= 1.0
    app2.pedal.bridge.remote_unknown = 3
    app2.pedal.bridge.remote_hb_t = time.monotonic() - 20.0
    app2.pedal.bridge.remote_event_t = time.monotonic() - 20.0
    assert web_remote.build_snapshot(app2, True,
                                     "歌一")["pedalRemote"]["link"] == "stale"


if __name__ == "__main__":
    test_transport_sync()
    test_numbered_match()
    test_natural_sort()
    test_cpr_duration()
    test_advance_watch()
    test_project_title()
    test_kbd_auto()
    test_midi_ble()
    test_midi_ble_architecture()
    test_pedal()
    test_pedal_remote()
    test_score_combo()
    test_score_push_ip()
    test_score_window()
    test_hotspot_logic()
    test_web_api()
    test_bind_retry()
    test_webremote_lifecycle()
    test_webremote_lan_mode()
    test_hotspot_script()
    print("test_bridge：全部通过")


def test_learn_vk_whitelist_wired():
    """LEARN_VKS 护栏已接线（11-13 评审定谳死护栏后的行为锚）：修饰键
    （Ctrl 左 0xA0）按下松开不进学习事件，多媒体键照常进。"""
    orig_in = pedal.mb._in_devices
    orig_open = pedal.mb.open_in
    pedal.mb._in_devices = lambda: [(0, "M-Vave"), (1, "loopMIDI Port")]
    pedal.mb.open_in = lambda idx, cb: (None, "mocked")
    try:
        lr = pedal.Learner("M-Vave", "", kb_ports=())
        lr._note(("hid", 0xA0), True, 10.0, None)    # Ctrl 左：白名单外
        lr._note(("hid", 0xA0), False, 11.0, None)
        lr._note(("hid", 0xB0), True, 20.0, None)    # 下一曲：白名单内
        lr._note(("hid", 0xB0), False, 20.1, None)
        keys = [k for k, _d, _t in lr.events]
        assert ("hid", 0xA0) not in keys, "白名单外键被学成踩钉"
        assert ("hid", 0xB0) in keys
    finally:
        pedal.mb._in_devices = orig_in
        pedal.mb.open_in = orig_open


def test_ready_accepts_null_cursor(tmp_path):
    """mediaCursor 协议上「未播放时为 null」，部分 OBS 版本刚 RESTART 后
    也短暂给 null：连续 PLAYING+null 必须视为就绪，否则每次提交都干等
    超时误判 not_ready（50a0984 的修复在 658f6eb 重写中丢失，此处锚定）。"""
    import obs_ctrl as oc

    class _Null(_FakeWS):
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": None}
            return super().request(kind, payload, **kw)

    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    ctl = ObsController({"videoRoot": str(root)})
    w = _Null()
    ctl._ws = w
    ctl._ensure_media_input(w)
    assert ctl.preload("3.mp4") is True
    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 3.0
    try:
        t0 = time.time()
        res = ctl.commit_preload()
        cost = time.time() - t0
    finally:
        oc.PRELOAD_READY_TIMEOUT = old
    assert res == "3.mp4", res            # 视为就绪并交换
    assert cost < 1.0, cost               # 不干等满超时
    assert ctl._active == "B"


def test_ready_wait_does_not_block_watchdog(tmp_path):
    """提交等首帧的整段等待不得持 _act 锁：看门狗每 100ms 要查
    media_state/pause，全停/熄屏也要插进来。原实现把
    enable+RESTART+等首帧全塞进一个临界区，慢视频（网络盘）会让暂停
    跟随与黑场冻结最长 8 秒。（658f6eb 删掉了同款测试，此处恢复）"""
    import threading as _th
    import obs_ctrl as oc

    class _Slow(_FakeWS):
        """永远 PLAYING 且游标不动：触发 8s 等待窗口。"""
        def request(self, kind, payload=None, **kw):
            if kind == "GetMediaInputStatus":
                return {"mediaState": "OBS_MEDIA_STATE_PLAYING",
                        "mediaCursor": 0}
            return super().request(kind, payload, **kw)

    root = tmp_path / "v"
    root.mkdir(exist_ok=True)
    (root / "3.mp4").write_bytes(b"x")
    ctl = ObsController({"videoRoot": str(root)})
    w = _Slow()
    ctl._ws = w
    ctl._ensure_media_input(w)
    assert ctl.preload("3.mp4") is True
    old = oc.PRELOAD_READY_TIMEOUT
    oc.PRELOAD_READY_TIMEOUT = 8.0
    box = {}
    try:
        t = _th.Thread(target=lambda: box.setdefault("r",
                                                    ctl.commit_preload()),
                       daemon=True)
        t.start()
        time.sleep(0.4)                 # 已在等待窗口内
        t0 = time.time()
        assert ctl.media_state() is not None   # 看门狗要的查询必须能进
        cost = time.time() - t0
        assert cost < 0.6, "media_state 被等首帧阻塞 %.2fs" % cost
        ctl.bump_media_gen()            # 全停插进来：应快速中止
        t.join(3)
        assert box.get("r") == "cancel"
    finally:
        oc.PRELOAD_READY_TIMEOUT = old


def test_switch_msgs_for_matrix():
    """带记账裁剪：冷启动全序列（与原 switch_msgs 逐条等价）、同 bank 同
    模式只发 PC、跨模式必重发 BS（CC0/CC32 只作用于当前模式）、纯 PC
    槽位不动记账、AX 无 SysEx、未知 MSB 无模式 SysEx。"""
    cfg = dict(patchCh=1, perfCh=16, deviceId=0x10)
    ax = dict(ch=3)
    slot = {"msb": 87, "lsb": 0, "pc": 5}
    m, b, md = juno_p.switch_msgs_for(slot, cfg, None, None)
    assert [(k, p) for k, p, _ in m] == \
        [(k, p) for k, p, _ in juno_p.switch_msgs(slot, cfg)]
    assert b == (87, 0, 0) and md == 0
    m2, b2, md2 = juno_p.switch_msgs_for(slot, cfg, b, md)
    assert m2 == [("short", 0xC0 | 5 << 8, 0)] and b2 == b and md2 == 0
    # 跨模式：即使 bank 元组相同也必发 BS（Performance 组走 perfCh=16）
    m3, b3, md3 = juno_p.switch_msgs_for({"msb": 85, "lsb": 64, "pc": 3},
                                            cfg, b, md)
    assert [k for k, _, _ in m3] == ["long", "short", "short", "short"]
    assert m3[1][1] == 0xBF | 85 << 16
    assert md3 == 1 and b3 == (85, 64, 15)
    # 纯 PC 槽位：不动 bank/模式记账
    mp, bp, mdp = juno_p.switch_msgs_for({"pc": 7}, cfg, b3, md3)
    assert mp == [("short", 0xC0 | 7 << 8, 0)] and bp == b3 and mdp == 1
    # AX：无 SysEx、模式记账透传、同 bank 裁剪
    ma, ba, mda = ax_p.switch_msgs_for({"msb": 87, "lsb": 1, "pc": 15},
                                           ax, None, None)
    assert [k for k, _, _ in ma] == ["short", "short", "short"]
    assert mda is None and ba == (87, 1, 2)
    ma2, ba2, _ = ax_p.switch_msgs_for({"msb": 87, "lsb": 1, "pc": 16},
                                           ax, ba, None)
    assert ma2 == [("short", 0xC0 | 2 | 16 << 8, 0)] and ba2 == ba
    # 未知 MSB：无模式 SysEx，mode 记账沿用
    mu, _, mdu = juno_p.switch_msgs_for({"msb": 99, "lsb": 0, "pc": 1},
                                          cfg, None, 0)
    assert [k for k, _, _ in mu] == ["short", "short", "short"] and mdu == 0


def test_send_slot_keep(monkeypatch):
    """winmm 常驻句柄：复用只开一次、热拔设备号漂移弃旧开新、口消失/
    BLE 分支/发送失败全路径弃句柄、句柄 0 合法（is not None 判）、
    keep=None 保持一次性开-关原语义。"""
    opened, closed, devs = [], [], [(0, "JUNO X")]

    class _W:
        @staticmethod
        def midiOutShortMsg(h, p):
            return 0

    monkeypatch.setattr(kbd_auto, "all_out_devices", lambda: list(devs))
    monkeypatch.setattr(mb, "open_out", lambda idx: (opened.append(idx)
                                                     or idx, None))
    monkeypatch.setattr(mb, "close_out", lambda h: closed.append(h))
    monkeypatch.setattr(mb, "_winmm", _W())
    cfg = dict(outHint="JUNO", dev=0)
    msgs = [("short", 0xC0 | 5 << 8, 0)]
    keep = {}
    assert kbd_auto.send_slot(cfg, msgs, keep=keep) is None
    assert kbd_auto.send_slot(cfg, msgs, keep=keep) is None
    assert opened == [0] and closed == []      # 复用：只开一次，不关
    devs[:] = [(1, "JUNO X")]                  # 热拔重插：设备号漂移
    assert kbd_auto.send_slot(cfg, msgs, keep=keep) is None
    assert opened == [0, 1] and closed == [0]   # 弃旧开新
    devs[:] = []                               # 输出口消失
    assert kbd_auto.send_slot(cfg, msgs, keep=keep)
    assert closed == [0, 1] and not keep        # 常驻句柄弃（防死句柄复用）
    # BLE 分支：先持 winmm 句柄再回落 BLE → winmm 句柄让位
    devs[:] = [(2, "JUNO X")]
    keep2 = {}
    assert kbd_auto.send_slot(cfg, msgs, keep=keep2) is None
    ble = []
    monkeypatch.setattr(kbd_auto, "_send_slot_ble",
                        lambda d, m: ble.append(d) or None)
    devs[:] = [("ble-1", "JUNO BLE")]
    assert kbd_auto.send_slot(cfg, msgs, keep=keep2) is None
    assert ble == ["ble-1"] and closed == [0, 1, 2] and not keep2
    # 句柄 0 合法：两次发送只开一次（真值判会把 0 当空反复重开）
    devs[:] = [(2, "JUNO X")]
    opened.clear()
    monkeypatch.setattr(mb, "open_out", lambda idx: (opened.append(idx)
                                                     or 0, None))
    keep3 = {}
    assert kbd_auto.send_slot(cfg, msgs, keep=keep3) is None
    assert kbd_auto.send_slot(cfg, msgs, keep=keep3) is None
    assert opened == [2] and keep3["h"] == 0
    # 发送失败：常驻句柄弃
    class _Bad:
        @staticmethod
        def midiOutShortMsg(h, p):
            return 5

    monkeypatch.setattr(mb, "_winmm", _Bad())
    assert kbd_auto.send_slot(cfg, msgs, keep=keep3)
    assert not keep3 and closed[-1] == 0
    # keep=None：原一次性语义（每次开-关）
    opened.clear()
    monkeypatch.setattr(mb, "open_out", lambda idx: (opened.append(idx)
                                                     or idx, None))
    monkeypatch.setattr(mb, "_winmm", _W())
    assert kbd_auto.send_slot(cfg, msgs) is None
    assert kbd_auto.send_slot(cfg, msgs) is None
    assert opened == [2, 2] and closed[-2:] == [2, 2]


def test_combo_ready_and_silence_parse():
    """凑齐判定的充要特征 + turnSilenceMs 容错解析（bool/None/非数/
    非有限回落默认，负数钳 0，超界钳 1000）。"""
    ok = web_remote.combo_ready
    assert ok({48, 72}) and ok({49, 81}) and ok({48, 72, 73, 81})
    assert not ok({48}) and not ok({72}) and not ok({48, 49, 72})
    ps = web_remote.parse_silence_ms
    assert ps(50) == 50 and ps("80") == 80 and ps(0) == 0 and ps(50.7) == 50
    assert ps(None) == 50 and ps(True) == 50 and ps(False) == 50
    assert ps("abc") == 50 and ps(float("nan")) == 50
    assert ps(-5) == 0 and ps(2000) == 1000 and ps(float("inf")) == 50


def test_score_window_early_fire(monkeypatch):
    """凑齐即判：合法组合静默 50ms 提前推（绝对窗未满即 fire——用冻结
    时钟证明 fire 由静默路径而非窗口到期触发）；silence=0 完全不查
    combo_ready（短路证明禁用路径）。"""
    now = [0.0]
    reports, pushed = [], []
    reg = web_remote.DeviceRegistry(
        [{"slot": 1, "name": "A", "ip": "192.168.137.2",
          "enabled": True, "screen": {"w": 1000, "h": 500}}],
        reports.append)
    calls = {"n": 0}
    orig_ready = web_remote.combo_ready

    def counting(notes):
        calls["n"] += 1
        return orig_ready(notes)

    monkeypatch.setattr(web_remote, "combo_ready", counting)
    orig_push = web_remote.push_async
    monkeypatch.setattr(web_remote, "push_async",
                        lambda dev, d, port, rep: pushed.append(d))
    hub = web_remote.ScoreTurnHub(reg, lambda: 8766, reports.append,
                                  clock=lambda: now[0], silence=0.05)
    try:
        hub.submit(48)
        time.sleep(0.02)            # 让 worker 先进入窗口等待
        now[0] = 0.005
        hub.submit(72)
        assert _wait(lambda: pushed), "凑齐+静默后未提前推"
        assert now[0] < web_remote.COMBO_WINDOW   # 绝对窗未满即推
        assert calls["n"] > 0
    finally:
        hub.close()
    # silence=0：短路不查 combo_ready（禁用提前判）
    calls["n"] = 0
    pushed2 = []
    monkeypatch.setattr(web_remote, "push_async",
                        lambda dev, d, port, rep: pushed2.append(d))
    now[0] = 100.0
    hub2 = web_remote.ScoreTurnHub(reg, lambda: 8766, reports.append,
                                   clock=lambda: now[0], silence=0)
    try:
        hub2.submit(49)
        time.sleep(0.02)
        now[0] = 100.005
        hub2.submit(72)
        assert _wait(lambda: pushed2)    # 固定窗到期照常推（Empty 出窗）
        assert calls["n"] == 0           # 禁用态从未走静默判定
    finally:
        hub2.close()
        monkeypatch.setattr(web_remote, "push_async", orig_push)
        monkeypatch.setattr(web_remote, "combo_ready", orig_ready)


def _wait(cond, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if cond():
            return True
        time.sleep(0.02)
    return cond()


def test_score_late_device_inherits_cmd(monkeypatch):
    """提前判发把先到设备推走后，封顶窗内迟到的第二个设备音符继承同一
    命令补推（旧 100ms 固定窗的归并语义）；不得报组合非法。"""
    reports, pushed = [], []
    reg = web_remote.DeviceRegistry(
        [{"slot": 1, "name": "A", "ip": "192.168.137.2", "enabled": True},
         {"slot": 2, "name": "B", "ip": "192.168.137.3", "enabled": True}],
        reports.append)
    monkeypatch.setattr(
        web_remote, "push_async",
        lambda dev, d, port, rep: pushed.append((dev["slot"], d)))
    hub = web_remote.ScoreTurnHub(reg, lambda: 8766, reports.append,
                                  silence=0.05)
    try:
        hub.submit(48)
        hub.submit(72)                    # 设备 1：凑齐即判先推
        assert _wait(lambda: (1, "prev") in pushed), "先到设备未提前推"
        hub.submit(73)                    # 封顶窗内迟到的设备 2
        assert _wait(lambda: (2, "prev") in pushed), "迟到设备未继承命令补推"
        assert "翻谱组合非法" not in "".join(reports)
    finally:
        hub.close()


def test_score_worker_delay_keeps_batch(monkeypatch):
    """worker 被上一批推送阻塞期间入队的整组音符：出队时不得按入队时刻
    判过期拆窗（拆窗=命令与设备分开成窗、整组翻页丢失）。"""
    reports, pushed = [], []
    reg = web_remote.DeviceRegistry(
        [{"slot": 1, "name": "A", "ip": "192.168.137.2", "enabled": True},
         {"slot": 2, "name": "B", "ip": "192.168.137.3", "enabled": True},
         {"slot": 3, "name": "C", "ip": "192.168.137.4", "enabled": True}],
        reports.append)
    gate = threading.Event()
    calls = {"n": 0}

    def slow_push(dev, d, port, rep):
        pushed.append((dev["slot"], d))
        calls["n"] += 1
        if calls["n"] == 1:
            gate.wait(1.0)                # 卡住 worker 出队循环

    monkeypatch.setattr(web_remote, "push_async", slow_push)
    hub = web_remote.ScoreTurnHub(reg, lambda: 8766, reports.append,
                                  silence=0.05)
    try:
        hub.submit(48)
        hub.submit(72)                    # 第一批：fire 后 push 阻塞
        assert _wait(lambda: calls["n"] >= 1)
        hub.submit(49)
        hub.submit(73)                    # 第二组在阻塞期整体入队
        hub.submit(74)
        time.sleep(0.2)                   # 入队时刻比出队早 > COMBO_WINDOW
        gate.set()
        assert _wait(lambda: (2, "next") in pushed and (3, "next") in pushed), \
            "同组音符被按入队时刻拆窗，设备翻页丢失"
        assert "翻谱组合非法" not in "".join(reports)
    finally:
        gate.set()
        hub.close()


def test_ended_no_default_converges():
    """无默认时一遍停视频 ENDED：状态面收敛 stopped（OBS 已黑，页面不得
    恒显播放中，复查缺口 #4）；循环槽位/回落中不探测不收敛；节流生效。"""
    events = []
    ctl = _FCtl({}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl, on_event=events.append)
    s.note_playing("2.mp4")
    s.poll()
    assert s.video_state == "stopped" and ctl.sets == []
    assert events == ["视频播完 → 已黑场（未设默认 VJ）"]
    # 循环槽位永不 ENDED：即使 OBS 误报也不收敛（豁免走 loop_for）
    ctl2 = _FCtl({"videoLoops": {"2": True}}, "OBS_MEDIA_STATE_ENDED")
    s2 = mb.TransportSync(ctl2)
    s2.note_playing("2.mp4")
    s2.poll()
    assert s2.video_state == "playing"
    # 节流：同一拍内第二次 poll 不再查 OBS
    ctl3 = _FCtl({}, "OBS_MEDIA_STATE_ENDED")
    s3 = mb.TransportSync(ctl3)
    s3.note_playing("2.mp4")
    s3.poll()
    n = [0]
    ctl3.on_state_query = lambda: n.__setitem__(0, n[0] + 1)
    s3.note_playing("4.mp4")
    s3.poll()
    assert n[0] == 0


def test_fallback_gen_guard_blackout_wins():
    """双查之后、show_default 入锁之前熄屏递增代际：回落必须作废不发送
    （黑场后默认视频不得重新上屏，复查缺口 #1）；状态面保持 stopped。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")

    def blackout_then_bump():
        s.blackout()
        ctl.bump_media_gen()          # 熄屏 stop_media 的代际递增
    ctl.on_state_query = blackout_then_bump
    # 双查会因 blackout 拦截——改用 show_default 前最后一刻 bump 模拟
    # 「双查已过、OBS 入锁前」的真实窗口
    ctl.on_state_query = None
    orig = ctl.show_default
    def race(guard_gen=None, **kw):
        ctl.bump_media_gen()          # 双查后到达的熄屏
        return orig(guard_gen=guard_gen, **kw)
    ctl.show_default = race
    s.poll()
    assert ctl.sets == []             # 守卫生效：回落未发
    assert s._fallback_active is False


def test_set_media_guard_gen_obs_level(tmp_path):
    """obs_ctrl.set_media 代际守卫：入锁后代际不符即作废（不装载不换切）；
    不传守卫（音符触发/回零清台）不受代际影响。"""
    ctl, ws = _ab_ctl(tmp_path)
    ctl.bump_media_gen()
    assert ctl.set_media("3.mp4", False, guard_gen=0) is False
    assert ws.calls == [] or not any(
        c[0] == "SetInputSettings" for c in ws.calls)
    assert ctl.set_media("3.mp4", False) is True    # 无守卫照常
    g = ctl._media_gen
    assert ctl.set_media("4.mp4", True, guard_gen=g) is True


def test_set_media_guard_aborts_mid_swap_and_rolls_back(tmp_path):
    """强显/守卫回调在等起播期间失效：关新侧/还原记账/不递增代际/
    旧画面保持，不冒充上屏。"""
    ctl, ws = _ab_ctl(tmp_path)
    alive = [True]
    orig = ws.request

    def req(kind, payload=None, **kw):
        r = orig(kind, payload, **kw)
        if kind == "GetMediaInputStatus" \
                and payload.get("inputName") == "舞台视频 B":
            alive[0] = False                 # 等首帧期间被后续操作取消
        return r

    ws.request = req
    g = ctl._media_gen
    assert ctl.set_media("3.mp4", False, guard=lambda: alive[0]) is False
    assert ctl._media_gen == g                # 未递增：不伪装成新播放意图
    assert ws.items["舞台视频"][1] is True
    assert ws.items["舞台视频 B"][1] is False
    assert ctl._active == "A" and ctl.last_error == ""
    assert ctl._hidden_file is None


def test_set_media_guard_rolls_back_after_old_close(tmp_path):
    """关旧侧往返期内被取消：回滚到换切前（重开旧侧/关新侧/恢复记账）。"""
    ctl, ws = _ab_ctl(tmp_path)
    alive = [True]
    orig = ws.request

    def req(kind, payload=None, **kw):
        r = orig(kind, payload, **kw)
        if kind == "SetSceneItemEnabled" \
                and payload.get("sceneItemId") == 7 \
                and payload.get("sceneItemEnabled") is False:
            alive[0] = False
        return r

    ws.request = req
    g = ctl._media_gen
    assert ctl.set_media("3.mp4", False, guard=lambda: alive[0]) is False
    assert ctl._media_gen == g
    assert ws.items["舞台视频"][1] is True
    assert ws.items["舞台视频 B"][1] is False
    assert ctl._active == "A" and ctl._last_video_side == "A"


def test_show_default_guard_aborts_and_rolls_back(tmp_path):
    """默认档强显在飞被取消：show_default 的 guard 在等首帧/换切阶段
    中止并回滚，D 不留在屏上，活动侧/旧画面不变。"""
    ctl, ws = _ab_ctl(tmp_path, {"videoDefault": "4"})
    alive = [True]
    orig = ws.request

    def req(kind, payload=None, **kw):
        r = orig(kind, payload, **kw)
        if kind == "GetMediaInputStatus" \
                and payload.get("inputName") == "舞台视频 默认":
            alive[0] = False
        return r

    ws.request = req
    assert ctl.show_default(guard=lambda: alive[0]) is False
    assert ws.items["舞台视频"][1] is True
    assert ws.items["舞台视频 默认"][1] is False
    assert ctl._active == "A" and ctl.last_error == ""


def test_preload_ready_probe(tmp_path):
    """预载首帧探测（紫框子态）：预取完成（游标>0）=就绪；ERROR/未预载/
    未连接=False；1s 节流缓存，换目标即失效。"""
    ctl, ws = _ab_ctl(tmp_path)
    assert ctl.preload_ready() is False             # 未预载零 RPC
    n0 = len(ws.calls)
    assert ctl.preload_ready() is False
    assert len(ws.calls) == n0
    assert ctl.preload("3.mp4") is True
    ws.media["舞台视频 B"] = "OBS_MEDIA_STATE_PAUSED"

    class _Cur(_FakeWS):
        pass
    # _FakeWS 不带游标：包一层给隐藏侧游标
    orig = ws.request
    def with_cursor(kind, payload=None, **kw):
        r = orig(kind, payload, **kw)
        if kind == "GetMediaInputStatus":
            r = dict(r, mediaCursor=120)
        return r
    ws.request = with_cursor
    assert ctl.preload_ready() is True
    n1 = len(ws.calls)
    assert ctl.preload_ready() is True              # 缓存命中不再发 RPC
    assert len(ws.calls) == n1
    ws.media["舞台视频 B"] = "OBS_MEDIA_STATE_ERROR"
    ctl._ready_cache = (0.0, None, False)           # 跨节流窗
    assert ctl.preload_ready() is False             # ERROR=未就绪
    ctl._ws = None
    assert ctl.preload_ready() is False             # 断连零 RPC


def test_fallback_gen_guard_window_a():
    """窗 A（对抗审查 P2）：熄屏在 media_state 往返期间完成（快照已取、
    双查尚未收敛）——守卫必须拦下回落。快照若放在双查之后取，此窗会
    拿到新代际放行，黑场后默认视频重新上屏。"""
    ctl = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s = mb.TransportSync(ctl)
    s.note_playing("2.mp4")

    def stop_during_probe():
        ctl.bump_media_gen()          # stop_media 完成（gen++）
        s.blackout()                  # sync.blackout 紧随其后
    ctl.on_state_query = stop_during_probe
    s.poll()
    assert ctl.sets == []             # 快照早于熄屏 → 守卫作废
    assert s.video_state == "stopped" and s._fallback_active is False


def test_invalidate_forces_ble_rescan():
    """invalidate 只清时间戳不动清单：后台线程 ≤0.5s 内即触发重扫
    （原 test_kbd_refresh 的通用件，automator 移除时迁此）。"""
    midi_ble._cache_at["in"] = midi_ble._cache_at["out"] = 999.0
    midi_ble.invalidate()
    assert midi_ble._cache_at["in"] == 0.0
    assert midi_ble._cache_at["out"] == 0.0


class _ForceCtl:
    """强显测试用假 ctl：preload/commit/set_media/show_default 全记账。"""

    def __init__(self, cfg=None):
        self.cfg = cfg or {}
        self.sets = []
        self.pre = []
        self.commits = []
        self.last_error = ""
        self._media_gen = 0
        self.hidden = None
        self.cleared = 0
        self.gen_bumps = 0

    def loop_for(self, f):
        return ObsController.loop_for(self, f)

    def default_for(self, f):
        return ObsController.default_for(self, f)

    def set_media(self, f, loop, guard_gen=None, guard=None):
        if guard is not None and not guard():
            return False
        self.sets.append((f, loop))
        return True

    def preload(self, f, loop=False):
        self.pre.append((f, loop))
        self.hidden = f
        return True

    def hidden_file(self):
        return self.hidden

    def bump_media_gen(self):
        self.gen_bumps += 1
        self._media_gen += 1

    def clear_pending_preload(self):
        self.cleared += 1
        self.hidden = None

    def commit_preload(self):
        self.commits.append(self.hidden)
        return "cancel"

    def show_default(self, guard_gen=None, pause=False, busy=None, guard=None):
        if guard is not None and not guard():
            return False
        self.sets.append((mb.default_target(self.cfg) or "?", True))
        return True


def _force_wait(cond, sec=2.0):
    deadline = time.time() + sec
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.005)
    return False


def test_force_show_direct_cancels_c2_transaction():
    """网页强显=无 C2 直接触发：先作废在途 C2 事务（清预载+bump 代际，
    迟到 C2 off 不得再提交旧目标），再由同一 worker 串行上屏；循环档
    照 loop_for 带 looping；不非法音符返回 False。"""
    ctl = _ForceCtl({"videoLoops": {"3": True}})
    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)
    assert on.force_show(102) is False               # 熄屏位无视频
    assert on.force_show(71) is False                # 音域外
    on(48, 100)                                      # C2 on + 槽位3 预载
    on(74, 100)
    assert _force_wait(lambda: ctl.hidden == "3.mp4")
    assert on.force_show(73) is True                 # 强显槽位2
    assert ctl.cleared >= 1 and ctl.hidden is None   # 事务取消/预载清空
    assert _force_wait(lambda: ctl.sets == [("2.mp4", False)])
    assert sync.video_state == "playing" \
        and sync.current_video == "2.mp4"
    assert sync._forced is True and sync._last_note > 0.0
    on.note_off(48)                                  # 迟到 C2 off：不得提交
    time.sleep(0.05)
    assert ctl.commits == []
    assert on.force_show(74) is True                 # 循环槽位
    assert _force_wait(lambda: ctl.sets[-1] == ("3.mp4", True))
    assert any("强显 73" in ln for ln in lines)


def test_force_show_default_uses_default_path():
    """默认档（且非循环）强显必须走默认上屏口而非 A/B set_media；
    手改 loop+default 并存时按运行期纯循环语义走 set_media(loop=True)。"""
    ctl = _ForceCtl({"videoDefault": "5"})
    sync = mb.TransportSync(ctl)
    calls = []
    lines = []
    def on_default(target, guard=None):
        if guard is not None and not guard():
            return False
        calls.append(target)
        sync.fallback_start(target, forced=True)
        return True
    on = mb.note_handler(ctl, sync, report=lines.append,
                         on_force_default=on_default)
    assert on.force_show(76) is True                 # 槽位5=默认
    assert _force_wait(lambda: calls == ["5.mp4"])
    assert ctl.sets == []                            # 不走 A/B 直接触发
    assert sync._fallback_active is True and sync._forced is True
    assert sync.current_video == "5.mp4"

    ctl2 = _ForceCtl({"videoDefault": "5"})          # 无回调兜底走 show_default
    sync2 = mb.TransportSync(ctl2)
    on2 = mb.note_handler(ctl2, sync2, report=lines.append)
    assert on2.force_show(76) is True
    assert _force_wait(lambda: sync2._fallback_active is True)
    assert ctl2.sets == [("5.mp4", True)] and sync2._forced is True

    ctl3 = _ForceCtl({"videoLoops": {"5": True}, "videoDefault": "5"})
    sync3 = mb.TransportSync(ctl3)
    on3 = mb.note_handler(ctl3, sync3, report=lines.append)
    assert on3.force_show(76) is True
    assert _force_wait(lambda: ctl3.sets == [("5.mp4", True)])
    assert sync3._fallback_active is False


def test_force_show_queued_after_inflight_commit_cancel():
    """强显点击时 C2 提交正卡在等首帧：cancel 先 bump 代际让提交按
    cancel 收尾，force 事件在同一 worker FIFO 排在其后执行（不与提交
    收尾抢隐藏侧/不被收尾回滚关掉）。"""
    class _SlowCommit(_ForceCtl):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.gate = threading.Event()
        def commit_preload(self):
            self.entered.set()
            self.gate.wait(2.0)
            self.hidden = None
            self.commits.append("cancel")
            return "cancel"

    ctl = _SlowCommit()
    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)
    on(48, 100)
    on(74, 100)
    assert _force_wait(lambda: ctl.hidden == "3.mp4")
    on.note_off(48)
    assert ctl.entered.wait(2.0)                     # 提交已卡进等首帧
    assert on.force_show(73) is True                 # 提交在途时强显槽位2
    ctl.gate.set()                                   # 提交按 cancel 收尾
    assert _force_wait(lambda: ctl.sets == [("2.mp4", False)])
    assert ctl.commits == ["cancel"]
    assert sync.current_video == "2.mp4" and sync._forced is True


def test_force_show_inflight_aborted_by_later_cancel():
    """强显在飞（set_media 等首帧）期间来的取消（换歌/回零/全停同源
    cancel_transaction）必须作废它：不留下 set_media 成功、不写状态面/
    forced，不把代际推进度写给全停核验窗。"""
    class _Block(_ForceCtl):
        def __init__(self):
            super().__init__({"videoDefault": "8"})
            self.entered = threading.Event()
            self.gate = threading.Event()
        def set_media(self, f, loop, guard_gen=None, guard=None):
            self.entered.set()
            self.gate.wait(2.0)
            if guard is not None and not guard():
                return False
            self.sets.append((f, loop))
            return True

    ctl = _Block()
    sync = mb.TransportSync(ctl)
    lines = []
    on = mb.note_handler(ctl, sync, report=lines.append)
    assert on.force_show(73) is True
    assert ctl.entered.wait(2.0)             # set_media 已进入等首帧
    on.cancel_transaction("换歌取消")        # 后续操作取消现场意图
    ctl.gate.set()
    assert _force_wait(lambda: any("作废" in ln for ln in lines))
    time.sleep(0.05)
    assert ctl.sets == []
    assert sync.video_state == "stopped" and sync.current_video is None
    assert sync._forced is False


def test_forced_hold_survives_stopped_transport():
    """强显保持只豁免 poll 无脉冲暂停：走带真启动（on_clock）/手动动作/
    黑场/收敛/普通触发都清掉，之后断流按 R5 正常暂停。"""
    ctl = _FCtl({}, "OBS_MEDIA_STATE_PLAYING")
    s = mb.TransportSync(ctl)
    s.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.03)
    s.note_playing("2.mp4", forced=True)
    s.poll()                                         # 走带停着：不暂停
    assert ctl.pauses == [] and s.video_state == "playing"
    s.on_clock()                                     # 走带真启动 → 清保持
    assert s._forced is False
    time.sleep(mb.CLOCK_TIMEOUT + 0.03)
    s.poll()                                         # 再断流=正常暂停
    assert ctl.pauses == [1] and s.video_state == "paused"

    s2 = mb.TransportSync(_FCtl({}, "OBS_MEDIA_STATE_PLAYING"))
    s2.note_playing("2.mp4", forced=True)
    s2.mark_manual(clear_forced=False)               # play/resume/回零：交给
    assert s2._forced is True and s2._end_stop_at == 0.0   # on_clock 清
    s2.mark_manual()
    assert s2._forced is False
    s2.note_playing("2.mp4", forced=True)
    s2.blackout()
    assert s2._forced is False
    s2.note_playing("2.mp4", forced=True)
    s2.converge_stopped()
    assert s2._forced is False
    s2.note_playing("2.mp4", forced=True)
    s2.note_playing("3.mp4")                         # 普通触发不带 forced
    assert s2._forced is False

    # 强显的一遍停视频自然播完 → 默认回落继承保持（停走带也不冻在首帧）
    ctl3 = _FCtl({"videoDefault": "3"}, "OBS_MEDIA_STATE_ENDED")
    s3 = mb.TransportSync(ctl3)
    s3.on_clock()
    time.sleep(mb.CLOCK_TIMEOUT + 0.03)
    s3.note_playing("2.mp4", forced=True)
    s3.poll()
    assert ctl3.sets == [("3.mp4", True)]
    assert s3.current_video == "3.mp4" and s3._fallback_active is True
    assert s3._forced is True
    ctl3.state = "OBS_MEDIA_STATE_PLAYING"
    s3._fallback_probe_at = 0.0
    s3.poll()                                        # 走带仍停：默认不暂停
    assert ctl3.pauses == [] and s3.video_state == "playing"
    # 在屏默认自己停在片尾 → 自愈重起也继承 forced（停走带不冻首帧）
    ctl3.state = "OBS_MEDIA_STATE_ENDED"
    s3._fallback_probe_at = 0.0
    s3.poll()
    assert len(ctl3.sets) == 2 and s3._forced is True
    assert ctl3.pauses == [] and s3.video_state == "playing"
