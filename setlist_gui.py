# -*- coding: utf-8 -*-
"""Cube Setlist Manager：素材库选歌编排播放列表 + Cubase 工程"先关后开"切换 +
播完自动推进 + 键盘自动化联动 + VJ 视频联动（桥文件零改动）。
界面唯一入口=webapp 前端（webui.py 起隐藏 Tk 根承载业务栈 + pywebview 窗加载
/app 六页）；本模块的 App 是无头业务宿主——Tk 根只跑 mainloop/after 双循环
（日志排水、/state 快照、端口自愈、看门狗心跳），全部人机交互走
web_remote.py 的 HTTP 端点。
切歌=DawController.switch_to（关闭当前工程[自动保存]→打开下一个），
只认播放列表里的歌；自动推进=MTC 时码位置−左定位条 ≥ 工程时长×99%（FINISH_RATIO）且
时码断流。工程时长：启动时后台全量重探（自动来源；手动设定不覆盖）+
打开工程时重测，持久化在 playlist.json，未设定位条的在编排页手填。
直接 `python setlist_gui.py` 运行（转投 webui.main()），或 PyInstaller 打包 exe
（config.json、playlist.json 与 exe 同目录）。"""
import ctypes
import faulthandler
import json
import os
import shutil
import pathlib
import socket
import queue
import collections
import re
import subprocess
import sys
import threading
import time
from tkinter import filedialog

import advance
import cpr_meta
import daw_ctrl
import dpi
import hotspot
import instruments
import kbd_auto
import mr_ctrl
import mr_deploy
import mtc
import midi_bridge as mb
import pedal
import points
import score_server
import song_meta
import stallguard
import ui_text
import web_remote
import app_common as _ac
from obs_ctrl import ObsController, find_processes_by_prefix, \
    launch_detached, list_screens, close_obs_app, close_loopmidi

FOLLOW = ui_text.FOLLOW
TX_NAMES = {"play": "播放", "pause": "暂停", "resume": "继续",
            "stop": "停止", "rewind": "回零"}
# 移调累计值有四个写者：winmm 回调线程（触发轨音符/控制器）、主线程（网页
# 点击）、切歌收尾线程与全停线程（归零）。「读现值→算新值→写回→提交」不加锁
# 时两写者交错，琴上终态会与软件记账对不上
_SHIFT_LOCK = threading.Lock()
# 录制会话开关串行化：/kbdrecord 已移出 Tk 线程（midiInOpen 可阻塞 3s），
# 换曲 stop 与在途 start 会在两个 HTTP 线程并发——不加锁时 stop 可能先
# 执行、start 随后把会话（和输入口）重新挂上=换曲后录制口泄漏
_KBD_REC_LOCK = threading.Lock()
SHIFT_RESEND_SEC = 0.5      # JUNO 同值重发限流窗（Cubase 每次定位都补发同值）


def _shift_why(inst, total):
    """移调发送的动作描述（日志行与「最近切换」卡）：回 0 说「归零」。"""
    if not total:
        return "%s 移调归零" % inst
    return "%s 全局移调 %+d 半音" % (inst, total)


def _user_takeover(app, block=False):
    """用户接管（走带/切换/DAW 侧回零/手动跟随/全停）：作废排队中的自动
    推进（_advance 按代际丢弃）并设置/解除全停静场闩。自动起播不得调用
    （否则会把全停闩清掉）。"""
    app._user_seq = getattr(app, "_user_seq", 0) + 1
    app._advance_pending = None
    app._advance_pending_at = 0.0
    app._advance_blocked = bool(block)
    app._vj_default_pending = None   # 提交让路期间的默认上屏意图作废
    app._vj_pending_settle = None


def transport_blocked(action, tstate):
    """走带命令的状态互锁（UX 防误触守卫）：不看当前状态盲发会反向作用
    （已暂停按「暂停」、播放中按「播放/继续」、已停止按「停止/全停」）。
    返回 True=忽略该命令。rewind 不拦（回零在停止态也有意义）。"""
    if action == "play":
        return tstate == "playing"
    if action in ("pause", "stop"):
        return tstate != "playing"
    if action == "resume":
        return tstate == "playing"
    return False

# 日志级别（新前端级别体系的唯一来源，产生端定级）：err=真实故障
# （自检失败/启动失败/未恢复/不可用…）；「已停用/未启动」类有意停运
# =warn 不算错。UI 的行内级别标签/着色/三档筛选全部消费此定级。
_LOG_ERR = re.compile("失败|异常|错误|未恢复|不可用|不存在|无法|损坏")
_LOG_WARN = re.compile("未生效|超时|降级|未就绪|忽略|未启动|未选|已停用|停用")


def _log_lv(msg):
    if _LOG_ERR.search(msg):
        return "err"
    if _LOG_WARN.search(msg):
        return "warn"
    return ""


_find_cubase_exe = _ac.find_cubase_exe    # 上移 app_common（评审 I-DUP-24）


_find_s1_exe = _ac.find_s1_exe
DAW_DEFAULTS = _ac.DAW_DEFAULTS


def daw_settings(cfg, daw):
    """DAW 路径段归一（按底座子段）：dawSettings.cubase/.studioone 各自
    持 projectsRoot/dawExe，缺项落底座默认。兼容读取三层旧配置——本底座
    无子段时：旧平铺 dawSettings 键只迁给 config 活跃底座（daw 键所指，
    即平铺值实际服役的那个底座；迁给另一底座=Cubase exe 漏进 S1 段，
    启动自检拉错 DAW 的真机事故换皮）；旧 cubase 段与 cubaseExe 键仍仅
    对 cubase 生效；最后落 DAW_DEFAULTS。子段一旦写入即为权威，旧层忽略。"""
    sec = cfg.get("dawSettings") or {}
    sub = sec.get(daw)
    s = dict(sub) if isinstance(sub, dict) else {}
    if not s:
        if daw == str(cfg.get("daw") or "cubase"):
            s.update({k: v for k, v in sec.items() if isinstance(v, str)})
        if daw == "cubase":
            legacy_sec = cfg.get("cubase")
            if isinstance(legacy_sec, dict):   # 畸形旧段（手改）不崩
                s.update(legacy_sec)
            legacy = s.pop("cubaseExe", None)
            if legacy:
                s.setdefault("dawExe", legacy)
    s.setdefault("dawExe", DAW_DEFAULTS[daw]["exe"])
    s.setdefault("projectsRoot", DAW_DEFAULTS[daw]["root"])
    # 分隔符统一成本机反斜杠（tk 对话框/手输都出「/」，显示与落库一口径）
    s["dawExe"] = os.path.normpath(s["dawExe"])
    s["projectsRoot"] = os.path.normpath(s["projectsRoot"])
    return s

_HERE = _ac.HERE
CONFIG_PATH = _ac.CONFIG_PATH
PLAYLIST_PATH = _ac.HERE / "playlist.json"
_CONFIG_BAKS = _ac.CONFIG_BAKS
_CONFIG_CORRUPT = _ac.CONFIG_CORRUPT
_PLAYLIST_BAKS = (_ac.HERE / "playlist.json.bak",
                  _ac.HERE / "playlist.json.bak2",
                  _ac.HERE / "playlist.json.bak3")
_PLAYLIST_CORRUPT = _ac.HERE / "playlist.json.corrupt"
_CRASH_LOG = None                  # faulthandler 落盘句柄，防 GC
_check_in_here = _ac.check_in_here
_rotate = _ac.rotate
_err = _ac.err_str
scan_library = _ac.scan_library


def _load_config():
    """机制上移 app_common（.corrupt 隔离/fsync/滚动备份）；壳读本模块
    常量——测试 monkeypatch sg 属性换路径的调用面不变。"""
    return _ac.load_config_at(CONFIG_PATH, _CONFIG_CORRUPT)


def _save_config(cfg):
    _ac.save_config_at(cfg, CONFIG_PATH, _CONFIG_BAKS, _CONFIG_CORRUPT,
                       here=_HERE)


def _atomic_write(path, text):
    _ac.atomic_write(path, text, here=_HERE)


def _inst_cfg(cfg, manifest):
    """单台乐器的运行时配置：插件默认值 + config 段 + dev 归一。"""
    out = dict(manifest["defaults"])
    sec = cfg.get(manifest["configKey"])
    if isinstance(sec, dict):
        out.update(sec)
    out["dev"] = kbd_auto.norm_dev(out.get("dev"))
    return out


def _migrate_config_aliases(cfg, plugins):
    """旧别名键一次性迁移（如 ax09 段曾有的误写键 ax）：别名是旧版界面
    保存的最近值，覆盖主键后删除别名并尝试落盘（幂等——落盘失败时内存
    已合并，下次启动重跑同一合并结果）。返回迁移过的 configKey 列表。"""
    moved = []
    for pid, plugin in plugins.items():
        m = instruments.manifest_of(pid, plugin)
        if m is None:
            continue    # 坏插件：绝不据此动用户配置
        aliases = m.get("configAliases") or ()
        # 删除式迁移的二次防线：装载期已校验，这里再挡坏形状/保留段/
        # 自删，任何一条不合法就跳过该别名（绝不动用户配置）
        if isinstance(aliases, str) or not isinstance(
                aliases, (list, tuple, set, frozenset)):
            continue
        # set/frozenset 别名没有声明顺序：排序后再合并，避免多旧键同时
        # 存在时最终值随进程哈希随机漂移
        ordered = sorted(aliases, key=str) if isinstance(
            aliases, (set, frozenset)) else aliases
        for alias in ordered:
            if (not isinstance(alias, str) or not alias
                    or alias == m["configKey"]
                    or alias in instruments._RESERVED_CONFIG):
                continue
            sec = cfg.get(alias)
            if not isinstance(sec, dict):
                continue
            main = cfg.get(m["configKey"])
            main = dict(main) if isinstance(main, dict) else {}
            main.update(sec)
            cfg[m["configKey"]] = main
            del cfg[alias]
            moved.append("%s→%s" % (alias, m["configKey"]))
    if moved:
        try:
            _save_config(cfg)
        except (ValueError, OSError, RuntimeError):
            pass
    return moved


# ---- 文件日志（审计 #15：q 消费漏斗单点接入；专用线程异步落盘——
#     日志行已在 Tk 线程消费，磁盘 IO 再入专用线程，主线程零等待）----
_LOGDIR = pathlib.Path(os.environ.get("APPDATA") or str(_HERE)) / \
    "CubeSetlistManager" / "logs"
_LOG_KEEP_DAYS = 7


class _FileLog:
    """按日滚动日志写手：put() 由消费线程调用，写盘在专属线程排队完成；
    进程退出靠 daemon+行级 flush 尽力而为（黑匣子另有 crash/stall 链）。"""

    def __init__(self, directory):
        self._dir = pathlib.Path(directory)
        self._q = queue.Queue(maxsize=2000)
        self._fh = None
        self._day = None
        threading.Thread(target=self._run, daemon=True,
                         name="filelog").start()

    def put(self, msg, lv):
        try:
            self._q.put_nowait((time.time(), msg, lv))
        except queue.Full:
            pass                      # 洪峰丢行不阻塞消费线程

    def _open(self, day):
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
        self._dir.mkdir(parents=True, exist_ok=True)
        self._fh = open(self._dir / ("%s.log" % day), "a",
                        encoding="utf-8")
        self._day = day
        # 清 7 天前的旧日志
        cutoff = time.time() - _LOG_KEEP_DAYS * 86400
        try:
            for p in self._dir.glob("*.log"):
                if p.stat().st_mtime < cutoff:
                    p.unlink()
        except OSError:
            pass

    def _run(self):
        while True:
            t, msg, lv = self._q.get()
            day = time.strftime("%Y%m%d", time.localtime(t))
            if self._fh is None or day != self._day:
                self._open(day)
            try:
                self._fh.write("%s [%s] %s\n" % (
                    time.strftime("%H:%M:%S", time.localtime(t)),
                    lv or "I", msg))
                self._fh.flush()
            except OSError:
                pass


_FILE_LOG = None    # App.__init__ 里惰性创建（避免 import 期副作用）


# ---- OBS WebSocket 密码 DPAPI 加密（审计 #12：明文落盘泄露面=文件本身；
#     CryptProtectData 绑当前 Windows 用户，拷贝到他机不可解）----
_DPAPI_PREFIX = "dpapi:"


def _dpapi_protect(plain):
    """UTF-8 明文 → "dpapi:"+base64(CryptProtectData)。失败返回原明文
    （加密不可用时不阻断启动）。"""
    try:
        import ctypes.wintypes as wt

        class _BLOB(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("pb", ctypes.c_void_p)]

        buf = ctypes.create_string_buffer(plain.encode("utf-8"))
        pin = _BLOB(len(buf), ctypes.cast(buf, ctypes.c_void_p))
        pout = _BLOB()
        if ctypes.windll.crypt32.CryptProtectData(
                ctypes.byref(pin), None, None, None, None, 0,
                ctypes.byref(pout)):
            try:
                import base64
                return _DPAPI_PREFIX + base64.b64encode(
                    ctypes.string_at(pout.pb, pout.cb)).decode("ascii")
            finally:
                ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(pout.pb))
    except Exception:
        pass
    return plain


def _dpapi_unprotect(stored):
    """"dpapi:"+base64 → 明文；非该前缀=旧明文原样返回（迁移兼容）。"""
    if not stored or not stored.startswith(_DPAPI_PREFIX):
        return stored
    try:
        import ctypes.wintypes as wt
        import base64

        class _BLOB(ctypes.Structure):
            _fields_ = [("cb", wt.DWORD), ("pb", ctypes.c_void_p)]

        raw = base64.b64decode(stored[len(_DPAPI_PREFIX):])
        buf = ctypes.create_string_buffer(raw, len(raw))
        pin = _BLOB(len(raw), ctypes.cast(buf, ctypes.c_void_p))
        pout = _BLOB()
        if ctypes.windll.crypt32.CryptUnprotectData(
                ctypes.byref(pin), None, None, None, None, 0,
                ctypes.byref(pout)):
            try:
                # CryptProtectData 输出含终止 NUL（原文明文不含 \x00，
                # 续着进 ObsWs 握手会炸）——decode 后去掉
                return ctypes.string_at(pout.pb, pout.cb).decode(
                    "utf-8").rstrip("\x00")
            finally:
                ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(pout.pb))
    except Exception:
        pass
    return ""   # 解密失败（跨机拷贝的密文）：按空密码对待，不让连接崩


def _protect_obs_password(cfg):
    """读取链统一入口：识别 dpapi: 前缀解密；遇旧明文则原值可用并标记
    待升级（写入链在下次 _save_config 时加密落盘）。"""
    pwd = (cfg or {}).get("password") or ""
    if pwd.startswith(_DPAPI_PREFIX):
        return _dpapi_unprotect(pwd)
    return pwd


def _load_playlist(daw=""):
    """{"playlist": [key…], "durations": {key: 秒}, "durSrc": {key: manual},
    "endBeh": [与 playlist 逐位平行的行为表；""=默认播完停止]}
    durSrc 里登记的是手动设定；不在表里=自动识别；无时长=未知。
    daw 参数=当前生效底座：文件带底座标记且与它异 → 整包静默丢弃返回空
    （底座切换重启生效，重启后首次装载即弃旧歌单；盘上文件不重写，旧
    数据留 .bak 链）。丢弃包带 "discarded": True——启动自检（_probe_
    durations）见此只暖缓存不落盘，不替用户覆写旧底座文件；任何用户动
    作经 _persist 成功写盘后解除。文件缺标记=旧版文件通配接受（向后兼
    容）。兼容旧 schema 的 order 键。"""
    if PLAYLIST_PATH.exists():
        try:
            with open(PLAYLIST_PATH, encoding="utf-8") as f:
                data = json.load(f)
        except ValueError:
            # 损坏降级：空播放列表（durations 启动探测会重建）；坏文件
            # 改名 .corrupt 留证隔离，启动后 App 向用户红字提示
            data = {}
            try:
                os.replace(str(PLAYLIST_PATH), str(_PLAYLIST_CORRUPT))
            except OSError:
                pass
        except OSError:
            # 杀软/同步盘短锁等 IO 错：内容可能完全健康，只降级不改名——
            # 健康文件被误隔离（复审攻击轮 Important）
            data = {}
        # 手改毒化（合法 JSON 但形状不对）同损坏降级为空，不炸启动
        if not isinstance(data, dict):
            data = {}
        # 底座标记大小写/首尾空白不敏感（手改 "Cubase " 不得误触丢弃门）
        stored_daw = str(data.get("daw") or "").strip().casefold()
        if stored_daw and daw and stored_daw != daw:
            return {"playlist": [], "durations": {}, "endBeh": [],
                    "durSrc": {}, "daw": stored_daw, "discarded": True}
        keys = data.get("playlist") or data.get("order") or []
        if not isinstance(keys, list):
            keys = []
        raw_dur = data.get("durations")
        if not isinstance(raw_dur, dict):
            raw_dur = {}
        durations = {}
        for k, v in raw_dur.items():
            d = cpr_meta.safe_dur(v)   # 历史毒化（NaN/Infinity/超界）归零
            if d > 0:
                durations[str(k)] = d
        end_beh = _end_beh_from_file(data.get("endBeh"), keys)
        raw_src = data.get("durSrc")
        if not isinstance(raw_src, dict):
            raw_src = {}
        return {"playlist": [str(k) for k in keys],
                "durations": durations,
                "endBeh": end_beh,
                "durSrc": {k: "manual"
                           for k, v in raw_src.items()
                           if v == "manual"},
                "daw": stored_daw}
    return {"playlist": [], "durations": {}, "endBeh": [], "durSrc": {},
            "daw": ""}


def _end_beh_from_file(raw, keys):
    """endBeh 载荷 → 与 keys 等长的行为表。列表=逐位绑定播放列表条目
    （本版格式）；字典=旧格式（lib_key→行为，键归一宿主随条目走）。
    非法值/缺位补 ""（默认播完停止）。"""
    if isinstance(raw, dict):               # 旧格式：按键映射
        d = {str(k): str(v) for k, v in raw.items()
             if advance.valid_end_beh(str(v))}
        out = []
        for k in keys:
            pt = points.parse_pt_key(str(k))   # 键归一 str（手改文件防崩）
            out.append(d.get(pt[0] if pt else str(k), ""))
        return out
    if isinstance(raw, list):
        out = []
        for i, k in enumerate(keys):
            v = str(raw[i]) if i < len(raw) else ""
            out.append(str(v) if advance.valid_end_beh(str(v)) else "")
        return out
    return [""] * len(keys)


def _end_beh_expand(keys, behs, lib_key, pt_keys):
    """展开变换：歌槽位行为迁到点块末位（歌尾出口=末点，行为始终留在
    出口上——增删/重排点后行为不丢）。pt_keys 空或歌不在表=原样。"""
    if lib_key not in keys or not pt_keys:
        return list(behs)
    out = []
    for i, k in enumerate(keys):
        b = behs[i] if i < len(behs) else ""
        if k == lib_key:
            out.extend([""] * (len(pt_keys) - 1) + [b])
        else:
            out.append(b)
    return out


def _end_beh_collapse(keys, behs, lib_key):
    """收起变换：首个点块末位（出口）行为迁回歌槽位，其余点位行为丢弃。
    与 points.collapse_restore 逐分支镜像（裸条目在场=块行为丢弃；
    离散多块=仅首块出口晋升，其余块随条目位丢弃）。"""
    prefix = "pt:%s#" % lib_key
    if lib_key in keys:
        return [b for i, (k, b) in enumerate(zip(keys, behs))
                if not k.startswith(prefix)]
    out, block, promoted = [], None, False
    for i, k in enumerate(keys):
        b = behs[i] if i < len(behs) else ""
        if k.startswith(prefix):
            if block is None:
                block = []
            block.append(b)
        else:
            if block is not None:
                if not promoted:
                    out.append(block[-1])   # 出口行为迁回歌槽位（仅首块）
                block = None
                promoted = True
            out.append(b)
    if block is not None and not promoted:
        out.append(block[-1])
    return out


def save_playlist(keys, durations, dur_src, end_beh=None, daw=""):
    data = {"playlist": keys, "durations": durations, "durSrc": dur_src}
    if daw:
        data["daw"] = daw      # 底座标记：装载时异底座静默丢弃（App.__init__）
    if end_beh and any(end_beh):
        data["endBeh"] = [str(b) for b in end_beh]
    data = json.dumps(data, ensure_ascii=False, indent=2)
    _rotate(_PLAYLIST_BAKS, PLAYLIST_PATH)
    _atomic_write(PLAYLIST_PATH, data)


def _read_duration(path):
    """按工程扩展名分发时长解析：.cpr→RIFF 定位条，.song→ZIP/XML 事件终点。
    值域钳制（safe_dur）：伪造工程文件里的 inf/nan 不进 durations。"""
    return cpr_meta.safe_dur(
        song_meta.read_duration(path)
        if path.lower().endswith(".song")
        else cpr_meta.read_duration(path))


def _read_span(path):
    """(时长, 左定位条偏移)：左定位条是时码位置→歌内已播秒的换算原点
    （.song 无定位条概念 → 左=0；.cpr 解析不出 → (0, 0) 手填兜底）。
    同 _read_duration 钳制（伪造定位条 inf 不得毒化 watch/时码）。"""
    if path.lower().endswith(".song"):
        return (cpr_meta.safe_dur(song_meta.read_duration(path)), 0.0)
    loc = cpr_meta.read_locators(path)
    if not loc:
        return (0.0, 0.0)
    return (cpr_meta.safe_dur(loc[1] - loc[0]) if loc[1] > loc[0] else 0.0,
            cpr_meta.safe_dur(loc[0]))


def _reprobe(songs, durations, dur_src):
    """自动来源的工程时长全量重读工程文件 → {key: 新秒}（只收值有变化的）。
    手动设定不参与（「写入时长」受保护，要回工程内原值用「重新识别」）。"""
    out = {}
    for s in songs:
        if dur_src.get(s["key"]) == "manual":
            continue
        d = _read_duration(s["path"]) or 0.0
        if d != durations.get(s["key"]):
            out[s["key"]] = d
    return out




def _score_name(entry):
    """谱面服务器用名：定位点条目=点名本身（对端谱按点名键存），裸条目
    =工程名。"""
    return entry["point"]["name"] if entry["point"] else entry["display"]


def _score_preload(app, song):
    """谱面服务器当前条目名唯一写口（切歌完成/同工程切点/重启恢复/手动跟
    随/游离同源）：名错=对端按错曲预载、cue 时放错谱。song=None=清空
    （不发请求）。"""
    ss = getattr(app, "score_server", None)
    if ss is not None:
        ss.preload(song)


def _score_payload(app):
    """设置页谱面服务器载荷：地址/令牌取落盘值，音符/小节取运行态（热应
    用后已生效），last=最近一次信号结果，None=本次运行尚未发过。"""
    d = score_server.DEFAULT_SCORE_SERVER
    ss = getattr(app, "score_server", None)
    cfg = _load_config().get("scoreServer")
    cfg = cfg if isinstance(cfg, dict) else {}
    return {"enabled": bool(cfg.get("enabled")),
            "url": str(cfg.get("url") or ""),
            "token": str(cfg.get("token") or ""),
            "note": ss.note if ss is not None else d["note"],
            "bars": ss.bars if ss is not None else d["bars"],
            # 启动音符撞号集=翻谱口消费集（翻页命令 + 设备槽位 72-81）：
            # 前端标红与后端校验同源
            "reserved": sorted(getattr(ss, "reserved", None)
                               or score_server.TURN_NOTES),
            "last": getattr(ss, "last", None)}


class App:
    """业务栈根对象。界面唯一入口=webapp 前端（webui.py/pywebview）；
    App 在隐藏 Tk 根上构建的业务骨架承载轮询与业务态，web 业务面走
    HTTP 端点独立实现。"""

    def __init__(self, root):
        self.root = root
        cfg = _load_config()
        # 底座选择：config 顶层 "daw"（cubase | studioone），缺省 cubase；
        # 非法值（手改 config）启动根归一，否则 daw_settings KeyError 无声死
        daw = str(cfg.get("daw") or "cubase")
        self.daw = daw if daw in daw_ctrl.FACTS else "cubase"
        self.facts = daw_ctrl.FACTS[self.daw]
        daw_ctrl.set_active(self.facts)
        # 最小尺寸不在构造期写死：底栏一行（状态+三组按钮+退出）比任何
        # 预估都宽，写死值窄于内容需求时 grid 会压缩权重列（退出列被压
        # 没）——__init__ 尾按实际需求宽设置
        self.ccfg = daw_settings(cfg, self.daw)
        if self.ccfg["dawExe"] and not os.path.exists(self.ccfg["dawExe"]):
            # 配置钉的路径已不存在（升级 DAW/换机）→ 回退自动探测，防静默失效
            self.ccfg["dawExe"] = DAW_DEFAULTS[self.daw]["exe"]
        # 全新配置（无文件/掉配置）的默认值：端口联动一律停用（名称不再
        # 预设旧硬编码，用户在设置页按实际在线端口选）；勾选项按演出
        # 习惯给安全默认。播完行为不再有全局开关：未定义行为=播完停止
        # （2026-11-15 定案），逐曲行为在编排页详情面板定义。
        self.top_most = bool(cfg.get("topMost", True))     # 保持软件前台
        # 手动切歌确认恒开（设置项已删）：切歌是高代价动作，二次确认防误触
        self.exit_close_apps = bool(cfg.get("exitCloseApps"))  # 退出连带关被控软件
        # 启动连带开被控软件（DAW/OBS，与退出关闭对等；loopMIDI 不受此闸
        # 管：启动无条件保活、退出随 DAW 定去留）；默认开=保持历史行为
        # （此前启动序列无条件拉起）
        self.launch_apps = bool(cfg.get("launchAppsOnStart", True))
        # OBS 自动拉起独立配置（config obs.autoStart，默认开）：生效值=
        # 它 ∧ 总闸 ∧ 已配投屏位置，见 _obs_autostart_effective
        self._obs_autostart_cfg = bool(
            (cfg.get("obs") or {}).get("autoStart", True))
        # 端口提示名：空串=停用该联动（设置页下拉「无」）；缺键=无（不再
        # 回退旧硬编码端口名）
        self.vj_hint = str(cfg.get("vjPortHint") or "")
        self.kb_hint = str(cfg.get("kbPortHint") or "")
        self.clock_hint = str(cfg.get("clockPortHint") or "")
        # MIDI Remote 直控口名：空=用默认口名（与其它 hint 空=停用不同：
        # 直控无需配置即启用，口缺=动作失败报错）
        self.mr_hint = str(cfg.get("mrPortHint") or "")
        # 乐器插件注册表（随包与用户导入同为 <程序目录>/plugins 下的插件文件）：
        # 一切乐器专属知识在插件文件里，App 只持运行时状态。装载/声明
        # 冲突只降级记错（乐器页可见），不炸启动。
        self.plugins, self._inst_errors = instruments.load_plugins()
        # 撞号优先级仍按 MANIFEST.order 的确定性序（与界面顺序解耦）
        self._inst_routes, _route_errs = instruments.build_routes(self.plugins)
        self._inst_errors = self._inst_errors + _route_errs
        # 界面/运行时顺序=用户导入顺序（config.instrumentOrder）；未记录
        # 的随包/手工插件按装载器确定性序补末尾。所有 UI 都读这个 dict 序。
        _ord = cfg.get("instrumentOrder")
        self._inst_order = ([x for x in _ord if isinstance(x, str)]
                            if isinstance(_ord, list) else [])
        self.plugins, self._inst_order = instruments.order_by_import(
            self.plugins, self._inst_order)
        # 旧别名键（ax）一次性并入主键并落盘，之后只认 configKey
        self._alias_moved = _migrate_config_aliases(cfg, self.plugins)
        self.insts = {}
        for pid, plugin in self.plugins.items():
            m = instruments.manifest_of(pid, plugin)
            if m is None:
                continue
            self.insts[pid] = kbd_auto.InstRuntime(
                plugin, _inst_cfg(cfg, m), manifest=m)
        # 跨线程队列先于踩钉监听器创建：构造期就拉起设备桥（钩子须在 MIDI
        # 口打开前装），桥线程踩踏后立即入队——晚了就是 AttributeError 丢动作
        self.q = queue.Queue()          # 日志/事件
        global _FILE_LOG
        _FILE_LOG = _FileLog(_LOGDIR)   # 文件日志（审计 #15；惰性首建）
        # 数据文件损坏隔离提示（_load_config/_load_playlist 改名 .corrupt）
        for c in (_CONFIG_CORRUPT, _PLAYLIST_CORRUPT):
            if c.exists():
                self.q.put("界面异常：检测到损坏的数据文件 %s，已隔离；"
                           "本次按默认值启动，可从同名 .bak 恢复" % c.name)
        if self._alias_moved:
            self.q.put("旧配置键已迁移：%s" % "、".join(self._alias_moved))
        # 一次性后台线程（探针/装载/热应用…）的异常统一进日志：此前
        # daemon 线程死亡静默，只有 Tk 回调与排水链有兜底
        threading.excepthook = self._thread_exc
        self.calls = stallguard.BoundedCallQueue(200)   # 跨线程 GUI 调用
        self.calls_urgent = collections.deque()  # 紧急调用（全停插队）
        self.calls_advance = collections.deque()  # 自动推进（不丢，排在普通批后）
        self.pedal_hint, self.pedal_binds = pedal.load_binding(cfg)
        self.pedal_hid = pedal.load_hid(cfg)     # 蓝牙键盘型踩钉（HID 按键）
        self.pedal_device_hint, self.pedal_intercept = pedal.load_device_cfg(cfg)
        self.pedal_gestures, self.pedal_double, self.pedal_long = \
            pedal.load_gestures(cfg)
        _ped = cfg.get("pedal")                  # 手改配置非 dict 时不炸启动
        _ped = _ped if isinstance(_ped, dict) else {}
        self.pedal_remote_enabled = bool(_ped.get("remoteEnabled"))
        self._pedal_seq = {}     # 转发包去重：(device, sid) → 该会话已见最大 seq
        self._pedal_rate = {}    # 转发包限流：device → 上包时刻
        # 两表无锁的并发边界：合法部署=单平板单 worker 串行发包（键冲突
        # 不可达）；对抗性并发最坏 dict 迭代 RuntimeError→500→客户端重试
        # 自愈——LAN 信任域（/cmd 同级）内不构成升级，不为它上锁
        self._pedal_gwin = [0.0, 0]   # 全局限流窗：[窗起点, 窗内包数]
        self._pedal_gwin_lock = threading.Lock()   # gwin 非原子读改写
        # seq/rate 同为线程池并发的非原子读改写（淘汰+写回交错会漏删/多删
        # 一格）：与 gwin 各持小锁，不共用以免限流窗被去重表拖住
        self._pedal_dedup_lock = threading.Lock()
        # 监听器在构造期立即创建：设备桥的 LL 钩子安装必须发生在进程内任何
        # MIDI 口打开之前（实测在 MIDI 口活动后安装有概率挂死）
        self.pedal = pedal.PedalListener(
            on_action=lambda a: self.calls.put(
                lambda: self._pedal_action(a)),
            on_event=lambda m: self.q.put("踩钉桥：%s" % m))
        self.pedal.apply(self.pedal_hint, self.pedal_binds, self.pedal_hid,
                         self.pedal_device_hint, self.pedal_intercept,
                         self.pedal_gestures, self.pedal_double,
                         self.pedal_long)
        self.pedal.try_open()
        self._pedal_retry = 0.0
        self._link_heal_at = 0.0    # 联动端口自愈下轮时间（_tick 挂钩，10s 一轮）
        # 移动端遥控（webRemote 段；web 实例在 _startup 里起）
        self.web_cfg = dict(web_remote.DEFAULT_WEB_REMOTE)
        self.web_cfg.update(cfg.get("webRemote") or {})
        self.web = None
        self._web_snap = {}     # /state 快照（_tick_banner 每 400ms 重建）
        # 谱面服务器（scoreServer 段）：启动音符经翻谱信号口到达，见 score_server.py
        self.score_server = score_server.ScoreServer(
            cfg.get("scoreServer"), self.q.put)
        pl = _load_playlist(daw=self.daw)
        self._pl_discarded = bool(pl.get("discarded"))   # 丢弃态：探测不落盘
        self.pl_keys = pl["playlist"]   # 播放列表（用户编排，持久化）
        self.durations = pl["durations"]
        self.dur_src = pl["durSrc"]     # "manual"=手填；不在表=自动；无时长=未知
        self.end_beh = pl["endBeh"]     # 逐条目播完行为（与 pl_keys 逐位平行；""=播完停止）
        self._delay_seq = 0             # 延迟自动播放代际：任何切换/走带动作使在途失效
        self.songs = []                 # 素材库全量
        self.by_key = {}
        self.cur = None                 # 播放列表下标：已请求加载的项
        self._adopted_name = None       # 横幅已跟随的工程名（手动跟随去重）
        self._play_after_switch = False  # 切换完成后是否自动开始播放
        self._pending_switch = None     # 切换中用户点的下一首（完成后执行）
        self._adopt_pending = None      # 手动跟随补装载在途的工程路径（400ms
        #   轮询去重：装载完成前 cur_song_path 仍空，不挡会每拍重复采纳）
        self._switch_key = None         # 进行中切换的 key 快照
        self._switch_seq = None         # 并发起时的延迟起播代际（收尾比对）
        self._kb_warned = set()         # 未配置音色音符的告警去重
        self._pre_warned = set()        # 未配置预载槽位值的告警去重（同款）
        self.kb_err = ""                # 键盘自动化停用原因（监控栏显示）
        self._lib_query = ""        # 编排页搜索词（_lib_view 过滤）
        self._kb_last = "待机"      # 最近一次音色切换结果（web 键盘页显示）
        self.log_ring = collections.deque(maxlen=500)   # 新前端日志页数据源
        self.cur_point_id = None        # 已装载条目的定位点 id（裸条目=None）
        self._persist_lock = threading.Lock()   # 主/切歌/启动三线程共用写播放列表
        self._mmc_lock = threading.Lock()   # 定位输出口开/弃互斥（GOTO 补开
        #   与自愈/热切换可能并发：双开=一个句柄泄漏）
        self._obs_apply_lock = threading.Lock()  # 设置保存的 OBS 热应用串行化
        self._load_lock = threading.Lock()  # 装载代际守卫的校验+写原子化
        root.report_callback_exception = self._on_ui_error
        self.ctl = self.sync = self.port = self.ctrl = self.watch = None
        self._vj_note = None          # 常驻 VJ 音符处理器（不依赖 MIDI 口）
        self.clock_port = None
        self.mtc = None                 # 时码解码器（启动线程构造，_watch 读计数）
        self._startup_done = False       # 门控 _apply_ports：启动期禁热切换
        self._pending_ports = False      # 启动期内保存过端口（完成后补热切换）
        self.kb_port = None
        # 各琴的收发器/槽位/移调记账都在 self.insts[id]（InstRuntime），
        # 端口/状态/保存循环遍历注册表，不再有 per-乐器属性
        self.points = {}                # lib_key → 定位点数据（_load_songs 装载）
        self._goto_ack = None           # (发送前位置, 时戳, 标签)：GOTO 无回执告警
        self.mmc_out = None             # MMC 输出口句柄（定位点 GOTO）
        self.cur_song_path = None       # 已装载音色映射的工程路径（web 键盘页装载判定用）
        self._pedal_learner = None   # web 学习会话 (action, Learner, deadline)
        self._pedal_learn_gen = 0    # 学习启动世代（取消/重启即作废在途构造）
        self._pedal_learn_starting = False   # 后台构造中（轮询回 starting 态）
        self._pedal_learn_start_err = None   # 构造失败一次性错误（轮询消费）
        self._pedal_learn_start_t = 0.0      # 构造起步时刻（卡死防护计时）
        # 惰性属性双保险：__init__ 确定性初始化（评审 Minor：属性存在性
        # 不再是隐式协议）+ 访问点 getattr 容忍式（web 层鸭子类型 fake 只
        # 装配所经路径的属性，直接取属性会 AttributeError）
        self._load_gen = 0
        self._kbd_song_cache = None
        self._kbd_cache_gen = {}
        self._kbd_inflight = None
        self.start_err = ""
        self._web_status = {}        # 遥控网络状态缓存（_web_status_probe 刷新）
        # 主窗顶层 HWND 一次预取（主线程）：停摆探针 worker 侧经 lambda 读
        # _main_hwnd，禁再摸 Tk API。置顶切换不改 HWND，窗口生命周期=进程
        # 生命周期，无需失效机制。GetParent 在窗口未 realize 时实测返回 0
        # （图标缺失分支会跳过 update_idletasks），退回 widget 句柄本身兜底
        self._main_hwnd = ctypes.windll.user32.GetParent(
            self.root.winfo_id()) or self.root.winfo_id()
        # 主线程停摆黑匣子：心跳由 _tick/_drain_calls 每轮喂，专职守护线程
        # 发现停摆超 3 秒即把现场（正在执行的回调/队列深度）落盘 stall.log——
        # 黑面在用户侧是肉眼，日志侧必须有铁证（局限：卡在按钮 command 等
        # 非轮询回调里时 tag 显示「循环间隙」，队列深度证据仍在）
        self._hb = time.monotonic()     # 主线程最近心跳（monotonic）
        self._hb_tag = ""               # 正在执行的主线程回调名（取证）
        self._stall_wd = stallguard.StallWatchdog(
            heartbeat=lambda: self._hb,
            snapshot=lambda: {"calls": self.calls.qsize(),
                              "q": self.q.qsize(),
                              "dropped": getattr(self.calls, "dropped", 0),
                              "tag": self._hb_tag},
            path=_HERE / "stall.log",
            notify=self.q.put)
        self._stall_wd.start()
        self._stack_sent = stallguard.StackSentinel(_HERE / "stall_stack.log")
        self._stall_probe = stallguard.StallNativeProbe(
            heartbeat=lambda: self._hb,
            main_hwnd=lambda: self._main_hwnd,
            path=_HERE / "stall_native.log").start()
        threading.Thread(target=self._startup, daemon=True).start()
        root.after(400, self._tick)
        root.after(50, self._drain_calls)

    # ---- 退出与收尾 ----

    def _on_exit(self):
        """退出收尾 → 关 MIDI 口/停后台线程。退出确认由前端侧栏退出钮
        两段式承担（Tk 对话框跨窗口会沉底/触发 stallguard 误报，红队
        遗留教训，随旧前端一并移除）。"""
        self._stall_wd.stop()       # 退出期心跳冻结不算停摆（假条目噪声）
        self._stack_sent.stop()     # 同理断掉栈哨兵计时窗
        self._stall_probe.stop()
        for rt in self.insts.values():
            sw = rt.switcher
            if sw is not None and hasattr(sw, "stop"):
                sw.stop()           # 常驻输出口随线程归还（不 stop=句柄悬到进程退）
        for closer in ((lambda: self.port.close()),
                       (lambda: self.kb_port.close()),
                       (lambda: self.clock_port.close()),
                       (lambda: self.pedal.shutdown()),
                       (lambda: mb.close_out(self.mmc_out))):
            try:
                closer()
            except Exception:
                pass
        # 非守护线程：窗口先关、进程等收尾做完——网络动作不占主线程，
        # 不会出现点退出后窗口长时间"未响应"；先趁 OBS 在线熄屏清文件，
        # 再按需关被控软件（顺序反了熄屏会随 OBS 退出而发不出去）
        threading.Thread(target=self._exit_worker, daemon=False).start()
        self.root.destroy()

    def _exit_worker(self):
        """退出收尾（窗口已关）。先停网页遥控栈（服务/翻谱口，热点按所有权
        决定关不关——热点停止放在 daemon 线程：PS 调用卡住不拖住退出），
        熄屏并清媒体源文件，OBS 下次启动不续播。"""
        if self.web is not None:
            # 限时等待：热点 PS 调用一般 1–3 秒；卡死时最多等 8 秒就放行退出
            t = threading.Thread(target=self._web_shutdown, daemon=True)
            t.start()
            t.join(8)
        try:
            if self.ctl is not None:
                self.ctl.stop_media(clear_default=True)   # 退出：默认源也清空
                self.ctl.enabled = False
                self.ctl.shutdown()
        except Exception:
            pass
        if self.exit_close_apps:
            self._close_controlled()
        # loopMIDI 退出判定（11-04 定案）：DAW 底座仍在运行=不关（如用户
        # 在 DAW 退出弹窗按了「取消」，不能把伺候它的 loopMIDI 抽走）；
        # 退净=关。必须放在「退出时关闭被控软件」行为之后——先关 DAW 再
        # 判定，否则 DAW 恒在运行，判定恒「留」无效。
        # 2026-12-02 取证：终止 loopMIDI 会让本机蓝牙 A2DP 端点拔出约 24s；
        # 用户拍板保留本判定、接受该瞬断代价（勿擅自改为「退出不杀」）。
        if not find_processes_by_prefix(self.facts["proc_prefix"]):
            close_loopmidi()

    def _close_controlled(self):
        """两个被控软件**同时**发出关闭请求（先前是串行等待，Cubase 退出
        本身要几十秒，OBS 白等）。Cubase 的保存弹窗仍由本线程照看到退完；
        OBS 在子线程等待/兜底。loopMIDI 不在此列：去留看 DAW 底座脸色，
        判定在 _exit_worker 关完 DAW 后进行。"""
        threading.Thread(target=close_obs_app, daemon=True).start()
        daw_ctrl.close_app(log=lambda *_: None)

    def _restart(self):
        """底座切换重启：脱管拉起继任实例后走标准退出链（含 exitCloseApps
        收尾——切底座本就该关掉旧底座的被控软件）。继任带 --wait-parent
        <pid> 等本进程退出释放单实例互斥体；等待上限 90s（对齐 close_app
        60s + web 8s 收尾），超时放行撞双开框自然退出。"""
        argv = ([sys.executable] if getattr(sys, "frozen", False)
                else [sys.executable, os.path.abspath(sys.argv[0])])
        try:
            subprocess.Popen(
                argv + ["--wait-parent", str(os.getpid())],
                creationflags=(getattr(subprocess, "DETACHED_PROCESS", 0)
                               | subprocess.CREATE_NEW_PROCESS_GROUP),
                close_fds=True)
        except OSError as e:
            self.q.put("重启失败：%s，请手动退出后重开" % e)
            return
        self._on_exit()

    # ---- 后台线程：起服务 + 扫素材库 + 探时长 ----

    def _on_obs_connected(self):
        """OBS 连上（含重连）后回调（连接线程）：报状态，按设置恢复投影，
        再按规则 1 补默认背景（屏上无在播视频时）。静音不由回调重放：
        连接循环在回调前已 _set_mute 同步过（obs_ctrl「静音偏好随每次
        连接同步」，回调再发=重复 RPC+失败级联）。"""
        self.q.put("OBS 已连接")
        if self.ctl.cfg.get("projectorMonitor", "") not in ("", None, -1) \
                and not self.ctl.apply_projector():
            self.q.put("VJ显示位置未恢复：%s" % self.ctl.last_error)
        sync = self.sync
        # 代际在 blackout 检查**之前**快照：检查→OBS 往返窗里到达的
        # 102/全停（stop_media 递增代际）必须能把补屏作废（R4）
        gen = (getattr(self.ctl, "_media_gen", None)
               if sync is not None else None)
        if sync is not None and not sync.blackout_active():
            target = mb.default_target(self.ctl.cfg)
            busy = [False]
            if target and self.ctl.ensure_default_visible(
                    guard_gen=gen, busy=busy):
                if getattr(self.ctl, "_media_gen", None) != gen \
                        or sync.blackout_active():
                    return      # 补屏途中黑场/新意图已到：保持黑
                if sync.manual_paused():
                    # ensure 换切窗内用户按了暂停：上屏内容保持暂停
                    # （fallback_start 会清 manual 位，必须先读再落态）
                    sync.fallback_start(target)
                    try:
                        self.ctl.pause_default()   # 按 D 源名暂停，别冻新 cue
                    except Exception:
                        pass
                    with sync._lock:
                        if sync.current_video == target \
                                and sync._fallback_active:
                            sync.video_state = "paused"
                            sync._manual_paused = True
                    self.q.put("默认 VJ 已上屏（保持暂停）")
                    return
                if time.time() - getattr(sync, "_last_pulse", 0.0) \
                        >= mb.CLOCK_TIMEOUT:
                    sync.mark_entry_end()   # 走带停着补背景：断流不暂停
                sync.fallback_start(target)
                try:    # 重连换切窗内被 poll 暂停：补一次 PLAY 自愈
                    if not sync.manual_paused() \
                            and self.ctl.media_state() == \
                            "OBS_MEDIA_STATE_PAUSED":
                        self.ctl.resume_media()
                except Exception:
                    pass
                self.q.put("默认 VJ 已上屏")
            elif target and busy[0] and sync is not None:
                # 提交在途让路：提交收尾后由 _watch 重试补屏（R1）
                self._vj_default_pending = (
                    target, False, getattr(sync, "_last_note", 0.0),
                    getattr(self, "_user_seq", 0),
                    getattr(self, "_panic_seq", 0),
                    getattr(self.ctl, "_commit_ok_seq", 0))

    def _obs_autostart_effective(self):
        """OBS 自动拉起的生效值，三重门：obs.autoStart 独立配置 ∧
        「启动时自动打开被控软件」 ∧ 已配置 VJ 显示位置（「无」=不投屏，
        此时即使总闸开也不允许连接循环自动拉起 OBS）。"""
        if self.ctl is None:
            return False
        mon = self.ctl.cfg.get("projectorMonitor", "") or ""
        return bool(self._obs_autostart_cfg and self.launch_apps and mon)

    def _ensure_daw(self):
        """启动自检：DAW 未运行就自动拉起（Cubase 冷启动到 Hub 约 30 秒，
        之后切歌才能单实例转交）。进程在而界面全无=正在退出的空壳（上一局
        「退出关闭被控软件」的尾巴），等它退净再拉起，不算「已在运行」。
        尽力而为，失败只记日志不阻断启动。"""
        dn = self.facts["display_name"]
        try:
            if find_processes_by_prefix(self.facts["proc_prefix"]):
                if daw_ctrl.ui_alive():
                    self.q.put("%s 已在运行" % dn)
                    return
                self.q.put("%s 正在退出，退净后自动启动…" % dn)

                def launch():
                    if not daw_ctrl.wait_exit():
                        # 等待期间窗口出来了（如正处冷启动）：不算失败
                        self.q.put("%s 已在运行" % dn
                                   if daw_ctrl.ui_alive()
                                   else "%s 无界面进程迟迟未退净，未自动启动"
                                        % dn)
                        return
                    self._launch_daw("%s 已退净，已自动启动"
                                     "，冷启动约 30 秒" % dn)
                threading.Thread(target=launch, daemon=True).start()
                return
            self._launch_daw("%s 未运行，已自动启动，冷启动约 30 秒" % dn)
        except Exception as e:
            self.q.put("%s 自检失败：%s" % (dn, _err(e)))

    def _launch_daw(self, ok_msg):
        """拉起 DAW 本体（路径无效/启动失败只记日志，不抛出）。"""
        exe = self.ccfg.get("dawExe") or ""
        if not exe or not os.path.exists(exe):
            self.q.put("dawExe 路径不存在，无法自动拉起")
            return
        r = launch_detached(exe)
        if r > 32:
            self.q.put(ok_msg)
        else:
            self.q.put("%s 自动启动失败，ShellExecute 代码 %s"
                       % (self.facts["display_name"], r))

    def _startup(self):
        """后台启动：按依赖分组逐项降级——一组失败只废该组功能并记红字，
        其余服务照常起（缺什么补什么，不再一票否决）。DAW/OBS 未运行会在
        此阶段自动拉起，受「启动时自动打开被控软件」总闸控制；loopMIDI
        例外——无条件保活（11-04 定案）：Cubase 工程引用它的端口，不在场
        每次载入弹「未找到端口」，与总闸解耦。"""
        try:
            if not self.launch_apps:
                self.q.put("启动时不打开被控软件：DAW/OBS 未拉起"
                           "（loopMIDI 照常保活），需要时请手动打开")
            else:
                self._ensure_daw()   # 最慢的后端最先拉起（冷启动约 30 秒）
            # loopMIDI 无条件保活：未运行就拉起；配置了联动口名时再等端口
            # （VJ 触发/走带跟随依赖端口，同样与总闸解耦）
            try:
                hint = self.vj_hint or self.kb_hint or self.clock_hint
                if hint:
                    mb.ensure_loopmidi(hint)   # 端口缺时拉起+等端口（≤15s）
                    self.q.put("loopMIDI 端口就绪")
                elif not find_processes_by_prefix("loopmidi"):
                    exe = mb.loopmidi_exe()
                    if exe is None:
                        raise SystemExit("找不到 loopMIDI.exe")
                    if launch_detached(exe) <= 32:
                        raise SystemExit("拉起 loopMIDI 失败")
                    self.q.put("loopMIDI 已拉起")
            except SystemExit as e:  # 单项降级：缺 loopMIDI 不拖垮其余
                self.q.put("loopMIDI 未就绪：%s，VJ 触发/走带跟随不可用"
                           % e)
            if self.facts.get("via_mr"):
                try:                 # 直控部署自检：缺什么报什么（UI 设置卡
                    st = (mr_deploy.s1_status()       # +主控台引导条同数据源）
                          if self.facts["name"] == "studioone"
                          else mr_deploy.status(self.facts["proc_prefix"]))
                    daw = self.facts["display_name"]
                    if not st["script"] or st["stale"]:
                        self.q.put("%s 直控脚本未部署/有新版本"
                                   "（设置页「直控部署」卡可一键部署）" % daw)
                    elif not st["port"]:
                        self.q.put("CubeSetlist Remote 端口缺失"
                                   "（设置页「直控部署」卡可一键创建）")
                except Exception:
                    pass                 # 诊断行失败不拖垮启动
            try:                         # OBS 未运行时连接循环会自动拉起，
                if not find_processes_by_prefix("obs64"):   # 这里只补状态
                    # 与三重门口径一致（此处 ctl 未建，按同源配置组合判）
                    if self.launch_apps and self._obs_autostart_cfg and (
                            _load_config().get("obs") or {}).get(
                                "projectorMonitor", ""):
                        self.q.put("OBS 未运行，将自动拉起")
                    else:
                        self.q.put("OBS 未运行，不自动拉起：启动打开被控"
                                   "软件或 OBS 自动启动未开，或未配置投屏"
                                   "位置")
            except Exception:
                pass
            # VJ 链：OBS 客户端 → 走带同步/自动推进 → MIDI 监听（相互依赖，
            # 整链一组；链内 MIDI 口缺失仍单独降级）
            try:
                self.ctl = ObsController(_load_config().get("obs") or {})
                self.ctl.on_connected = self._on_obs_connected
                # 密码以 dpapi: 密文落盘：控制器拿解密后的明文去连接；
                # 旧明文原样通过（写入链在下次保存时升级为密文）
                self.ctl.cfg["password"] = _protect_obs_password(
                    self.ctl.cfg)
                # OBS 自动拉起生效值三重门落位（obs.autoStart ∧ 总闸 ∧
                # 已配投屏位置）：连接循环据此决定是否拉起 OBS
                self.ctl.cfg["autoStart"] = self._obs_autostart_effective()
                self.sync = mb.TransportSync(self.ctl, on_event=self.q.put)
                self.watch = advance.AdvanceWatch(
                    on_finished=self._on_watch_finished,
                    on_stop_transport=self._auto_stop_transport,
                    on_event=self.q.put,
                    clock_timeout=mb.CLOCK_TIMEOUT)
                self.watch.set_armed(True)   # 常备武装：曲尾自动停走带（未定义
                                             # 行为=播完停止），逐曲行为决定切否
                self._vj_handler()
                try:
                    if self.vj_hint:
                        self.port = mb.MidiIn(self.vj_hint, self._vj_note)
                    else:
                        self.q.put("VJ 触发监听已停用")
                except SystemExit as e:  # 没有端口/被占用：只废 VJ 触发这一项
                    self.port = None
                    self.q.put("MIDI 监听未启动：%s，每 10 秒自动重试" % e)
                # 时码监听：独立端口（与 VJ 音符口解耦，端口可各自指定）。
                # 解码器居中分髮：QF 逐条喂三态、装配位置喂推进；全帧只进位置
                self.mtc = mtc.Decoder(on_qf=self.sync.on_clock,
                                       on_position=self.watch.on_position,
                                       on_full=self._on_full_position)
                try:
                    if self.clock_hint:
                        self.clock_port = mb.MidiIn(
                            self.clock_hint, lambda n, v: None,
                            on_mtc=self.mtc.feed, on_f8=self.mtc.note_f8,
                            on_sysex=self.mtc.full_frame)
                        self.q.put("时码监听已启动：%s" % self.clock_port.name)
                    else:
                        self.mtc = None
                        self.q.put("时码监听已停用：未设时码端口，走带三态/"
                                   "已播/自动推进与停止键不可用")
                except SystemExit as e:
                    self.clock_port = None
                    self.mtc = None
                    self.q.put("时码监听未启动：%s，走带三态/自动推进暂"
                               "不可用；每 10 秒自动重试" % e)
                self.ctl.enabled = True
                self.ctl.start()
                threading.Thread(target=self._watch, daemon=True).start()
                if self.port is not None:
                    self.q.put("MIDI 监听已启动：%s" % self.port.name)
            except Exception as e:
                self.start_err = "VJ 链未启动：%s" % _err(e)
                self.q.put(self.start_err)
            # 切歌/走带控制（独立于 VJ 链）
            try:
                self.ctrl = daw_ctrl.DawController(
                    self.facts, self.ccfg["dawExe"], log=self.q.put)
            except Exception as e:
                self.q.put("%s 控制未启动：%s，切歌/走带不可用"
                           % (self.facts["display_name"], _err(e)))
            # MIDI Remote 直控口（走带/全停/关工程，双底座唯一路径）：
            # 口名缺省=默认 loopMIDI 口（CC 表双底座同表同口）
            if self.facts.get("via_mr"):
                mr_ctrl.set_port_hint(
                    self.mr_hint or mr_ctrl.PORT_HINT_DEFAULT)
            # 定位输出口（定位点 GOTO）：双底座共用同一虚拟口——Cubase=MMC
            # GOTO SysEx、S1=MTC 全帧（真机校准 2026-11-16 停止态跟随定位）；
            # mtc.Decoder 不解析 MMC/MTC 全帧回环，进本程序无害
            self._open_mmc_out()
            # 键盘自动化：各琴发送线程 + 联动端口（遍历乐器注册表）
            try:
                self._build_switchers()
                try:
                    if self.kb_hint:
                        self.kb_port = kbd_auto.RawMidiIn(self.kb_hint,
                                                          self._on_kb_msg)
                        self.q.put("键盘自动化监听已启动：%s"
                                   % self.kb_port.name)
                    else:
                        self.q.put("键盘自动化监听已停用")
                except kbd_auto.PortNotFound as e:
                    self.kb_port = None
                    self.kb_err = str(e)
                    self.q.put("键盘自动化停用：%s，每 10 秒自动重试" % e)
            except Exception as e:
                self.kb_port = None
                self.kb_err = str(e)
                self.q.put("键盘自动化未启动：%s" % _err(e))
            # 踩钉（监听器已在构造期创建并启动设备桥，这里补试 MIDI 口）
            try:
                if self.pedal.try_open():
                    self.q.put("CC 踩钉监听已启动：%s" % self.pedal.name)
                elif self.pedal_hint:
                    self.q.put("未找到踩钉口「%s」，每 10 秒自动重试"
                               % self.pedal_hint)
                if self.pedal.hid_active:
                    disp = (pedal.device_display(self.pedal_device_hint)
                            if self.pedal_device_hint else "未选择设备")
                    self.q.put("键盘踩钉监听已启动：%s" % disp)
            except Exception as e:
                self.q.put("踩钉监听未启动：%s" % _err(e))
            # 移动端遥控 + 翻谱推送（整组独立降级：总开关关=只报停用）
            try:
                self.web = web_remote.WebRemote(self, self.web_cfg)
                self.web.startup()      # 内部按总开关决定起不起（热点要数秒）
            except Exception as e:
                self.q.put("移动端遥控未启动：%s" % _err(e))
            try:
                self._load_songs()
            except Exception as e:
                self.q.put("素材库加载失败：%s" % _err(e))
        except SystemExit as e:
            self.start_err = str(e)
            self.q.put("启动失败：%s" % e)
        except Exception as e:              # 后台线程兜底：任何异常都进日志
            self.start_err = self.start_err or "启动异常：%s" % _err(e)
            self.q.put(self.start_err)
        finally:
            self._startup_done = True
            if self._pending_ports:      # 消费启动期票据：补热切换（幂等清零）
                self._pending_ports = False
                self.calls.put(self._apply_ports)
        threading.Thread(target=self._web_status_loop, daemon=True,
                         name="web-status-probe").start()

    def _web_status_loop(self):
        """遥控网络状态缓存（/settings GET 的 webStatus 数据源）：热点态
        PS 查询与端口 connect 探测都是秒级慢操作，不能在 Tk 主线程做——
        专职线程每 5 秒刷新，GET 只读缓存（GIL 原子）。"""
        while True:
            try:
                self._web_status_probe()
            except Exception:      # 单轮故障不得杀死线程（死=状态永久陈旧）
                pass
            time.sleep(5.0)

    def _web_status_probe(self):
        out = {"net": "?"}
        try:
            if str(self.web_cfg.get("mode") or "hotspot") == "lan":
                cands = [ip for ip, _n in hotspot.lan_ips()
                         if web_remote.valid_push_ip(ip)
                         and not ip.startswith("127.")]
                if self.web_cfg.get("ip") or len(cands) == 1:
                    out["net"] = "lan-ready"
                elif not cands:
                    out["net"] = "lan-none"
                else:
                    out["net"] = "lan-multi"
            else:
                st = hotspot.state()
                out["net"] = ("hot-on" if st.get("on") else
                              "hot-off" if st.get("ok") else "hot-bad")
        except Exception:
            pass
        srv_ip = "127.0.0.1"
        try:
            web = self.web
            if web is not None and web.server is not None:
                srv_ip = web.server.server_address[0]
        except Exception:          # 服务重建竞态（_stop_server 置 None）
            pass
        out["listen"] = {}
        for key, port in (("serverPort",
                           self.web_cfg.get("serverPort") or 8765),
                          ("appPort", self.web_cfg.get("appPort") or 8767)):
            try:
                s = socket.create_connection((srv_ip, port), timeout=0.8)
                s.close()
                out["listen"][key] = True
            except OSError:
                out["listen"][key] = False
        # 网卡枚举同属秒级慢操作（PS 子进程）：与状态一起在专职线程刷新，
        # _settings_get_web 只读缓存——设置页 GET 不得冻结 Tk 主线程
        out["adapters"] = [{"name": name, "ip": ip} for ip, name in
                           hotspot.lan_ips() if web_remote.valid_push_ip(ip)
                           and not ip.startswith("127.")]
        self._web_status = out

    def _entry_alive(self, key):
        """播放列表条目存活判定：pt 条目 ⇔ 宿主在库且启用且点存在；裸条目
        ⇔ 在库且未启用定位点（已启用歌的裸条目=混合态，装载即失效——
        与 add 拒入同口径）。"""
        pt = points.parse_pt_key(key)
        if pt:
            lib_key, pid = pt
            data = self.points.get(lib_key)
            return bool(data and data["enabled"]
                        and points.get_point(data, pid)
                        and lib_key in self.by_key)
        return key in self.by_key \
            and not (self.points.get(key) or {}).get("enabled")

    def _resolve_entry(self, key):
        """播放列表条目统一解析 → {display, path, lib_key, song_name,
        point|None}：显示名/切歌路径/装载时长全走这里，pt 与裸条目同一
        出口；库缺或点缺返回 None。"""
        pt = points.parse_pt_key(key)
        if pt:
            lib_key, pid = pt
            song = self.by_key.get(lib_key)
            p = points.get_point(self.points.get(lib_key)
                                 or points.empty_data(), pid)
            if song is None or p is None:
                return None
            return {"display": points.display_name(song["name"], p["name"]),
                    "path": song["path"], "lib_key": lib_key,
                    "song_name": song["name"], "point": p, "key": key}
        song = self.by_key.get(key)
        if song is None:
            return None
        return {"display": song["name"], "path": song["path"],
                "lib_key": key, "song_name": song["name"], "point": None,
                "key": key}

    def _open_mmc_out(self, quiet=False):
        """定位输出口启动（_startup 工作线程调用）：双底座（Cubase=MMC GOTO、
        S1=MTC 全帧）+ 时码口已配；找不到/打不开只降级定位点定位，不拦主
        流程。quiet=自愈轮静默重试（失败不记日志，10s 一轮防刷屏）。
        非阻塞互斥：并发调用（GOTO 补开/自愈/热切换）只让一个真正开，
        抢不到锁的走原「未就绪」告警或下轮自愈，绝不双开泄漏句柄。"""
        if not self._mmc_lock.acquire(blocking=False):
            return
        try:
            self._open_mmc_out_locked(quiet)
        finally:
            self._mmc_lock.release()

    def _open_mmc_out_locked(self, quiet=False):
        if self.mmc_out is not None:
            return              # 已有口（并发补开的下游）：不覆盖不泄漏
        self.mmc_out = None
        if not self.facts.get("via_mr") or not self.clock_hint:
            return
        dev = mb.pick(mb.out_devices(), self.clock_hint)
        if dev is None:
            if not quiet:
                self.q.put("MMC 输出口未启动：找不到含「%s」的输出端口"
                           "，定位点定位暂不可用；每 10 秒自动重试"
                           % self.clock_hint)
            return
        h, err = mb.open_out(dev[0])
        if h is None:
            if not quiet:
                self.q.put("MMC 输出口未启动：%s" % err)
            return
        self.mmc_out = h
        self.q.put("MMC 输出已启动：%s" % dev[1])

    def _load_songs(self):
        root = self.ccfg["projectsRoot"]
        if not os.path.isdir(root):
            self.q.put("工程库不存在：%s，请改 config.json 的"
                       " dawSettings.projectsRoot" % root)
            return
        songs = scan_library(root, self.facts["song_ext"])
        self.by_key = {s["key"]: s for s in songs}
        self.songs = songs
        # 定位点 sidecar 装载（工程目录级）；损坏降级为停用空表并告警。
        # 逐键装载含逐目录磁盘 IO：先建本地表再整体重绑——HTTP 线程的
        # /points、/playlist 直接迭代 self.points，边建边填会 dict
        # changed size during iteration（单次重绑对读者原子）
        pts = {}
        for s in songs:
            data, err = points.load_points(os.path.dirname(s["path"]))
            if err:
                self.q.put("《%s》%s" % (s["name"], err))
            pts[s["key"]] = data
        self.points = pts
        # 播放列表清掉已失效的项（库缺项 / 定位点停用或点已删 / 已启用歌
        # 的裸条目）；行为表逐位平行。重复键保首现——只可能来自手改文件，
        # 保首现与全部消费端 index(key) 取首现的现状一致
        seen = set()
        alive = []
        for i, k in enumerate(self.pl_keys):
            b = self.end_beh[i] if i < len(self.end_beh) else ""
            if k in seen:
                self.q.put("播放列表重复条目已忽略（保留首个）：%s" % k)
                continue
            if self._entry_alive(k):
                seen.add(k)
                alive.append((k, b))
            elif not points.parse_pt_key(k) and k in self.by_key \
                    and (self.points.get(k) or {}).get("enabled"):
                self.q.put("《%s》已启用定位点，整曲条目已从播放列表移除"
                           % k.split("/")[-1])
        self.pl_keys = [k for k, _ in alive]
        self.end_beh = [b for _, b in alive]
        # 重启恢复：Cubase 里还开着的工程按标题对回播放列表。仅启动线程
        # 执行（_startup_done 尚 False）——重扫线程触发时跳过：恢复段在
        # 后台线程直写装载态（cur/slots/watch），与主线程切歌/对位并发=
        # 绕过 _load_lock+代际协议（评审 I-LOAD-LOCK）；重扫时 Cubase 工程
        # 并没变，恢复值仍是启动时那份，无信息增益
        if not self._startup_done:
            ws = daw_ctrl.current_project()
            name = daw_ctrl.project_name_from_title(ws[1]) if ws else None
            if name:
                for i, k in enumerate(self.pl_keys):
                    e = self._resolve_entry(k)
                    if e is None or e["song_name"] != name:
                        continue
                    self.cur = i
                    d_file, left = _read_span(e["path"])
                    p = e["point"]
                    if p is not None:   # 定位点条目：装载段区间，不动 durations
                        d, left = p["end"] - p["start"], p["start"]
                    else:
                        d = self.durations.get(k) or d_file or 0.0
                        self.durations[k] = d
                    if self.watch is not None:  # watch 缺席降级态同 _switch
                        self.watch.set_duration(d, left)
                    for pid, s in self._load_inst_slots(
                            e["path"],
                            e["point"]["id"] if e["point"] else None).items():
                        rt = self.insts.get(pid)
                        if rt is not None:   # 热重载移除的乐器：丢弃该段
                            rt.slots = s
                    self.cur_song_path = e["path"]
                    self.cur_point_id = e["point"]["id"] if e["point"] else None
                    # 重启恢复=当前条目已确认：补预载，否则首歌启动音符发出
                    # 的 cue 不带歌名（对端按它自己的当前曲进，放错谱）
                    _score_preload(self, _score_name(e))
                    self.q.put("已恢复当前工程：《%s》" % name)
                    break
        self._probe_durations(songs)
        self.q.put("素材库 %d 首，播放列表 %d 首：%s"
                   % (len(songs), len(self.pl_keys), root))

    def _lib_view(self):
        """素材库视图（编排页 /playlist 数据源）：启用定位点的工程原位
        展开为点条目（裸条目隐藏）。"""
        q = self._lib_query
        out = []
        for s in self.songs:
            data = self.points.get(s["key"])
            if data and data["enabled"] and data["points"]:
                for p in data["points"]:
                    entry = dict(s, key=points.pt_key(s["key"], p["id"]),
                                 name=points.display_name(s["name"], p["name"]))
                    if not q or q in entry["name"].lower() \
                            or q in s["team"].lower():
                        out.append(entry)
            elif not q or q in s["name"].lower() or q in s["team"].lower():
                out.append(s)
        return out

    def _probe_durations(self, songs):
        """全量重探自动来源的工程时长并持久化（后台线程；65 首/66MB 实测
        约 0.15s）：在 DAW 里改过定位条/事件终点的歌，重启即跟上。手动设定
        不被覆盖；值全没变就不落盘，安静返回。解析失败（如未设定位条）由
        手填兜底。"""
        if not self.facts["probe_duration"]:
            return
        fresh = _reprobe(songs, self.durations, self.dur_src)
        if not fresh:
            return
        self.durations.update(fresh)
        if self._pl_discarded:
            # 底座切换丢弃态：只暖内存缓存不落盘——启动自检不得替用户触发
            # 「覆写旧底座文件」（否则切走再切回时旧歌单已被空表覆写出链）
            return
        self._persist()
        self.q.put("已重探工程时长：%d 首有更新，%d 首未知，需手填"
                   % (len(fresh),
                      sum(1 for s in songs
                          if not self.durations.get(s["key"]))))

    def _watch(self):
        f8_mark = None                 # F8-only 诊断：起见时刻与一次性闩锁
        f8_hinted = False
        was_live = False               # 走带在播沿：由在播→停止=取消 C2 事务
        while True:
            try:
                # watch 先于 sync：段尾两者同轮触发（断流超时同时到期），
                # sync 的 OBS 网络 IO（pause_media 秒级超时）排前会把推进
                # 判定顺延一个网络超时；watch 判完推进后 sync 慢多少都无碍
                self.watch.poll()
                self.sync.poll()
                self._vj_retry_pending()
                # DAW 里自行停止（空格/panic）不会经过本程序的 _transport：
                # 走带在播→停止的沿上取消 C2 预载事务，防 note-off 永不到达
                # 导致事务悬置、下次 off 误提交（§5.2）
                live_now = bool(self.watch is not None
                                and self.watch.is_transport_live())
                if was_live and not live_now:
                    # 只取消停止沿之前已开启的事务（断流识别有 250ms 延迟，
                    # 期间用户新按的 C2 预载不得被误杀）
                    self._vj_cancel_transaction(
                        "走带停止取消",
                        before=getattr(self.sync, "_last_pulse", None))
                    if self.sync is not None \
                            and not self.sync.entry_end_pending():
                        # 非曲终窗口的停=手动停/暂停：让路中的默认重试作废
                        self._vj_default_pending = None
                        self._vj_pending_settle = None
                was_live = live_now
                m = self.mtc
                if m is not None and m.qf_seen:
                    f8_mark = None      # 时码已到：F8 计数是残留，撤销计窗
                if not f8_hinted and m is not None and not m.qf_seen \
                        and not m.full_seen and m.f8_seen >= 8:
                    # full_seen 也要求为 0：正确配置的工程停止/定位会补发
                    # 全帧（SysEx），「停止模式时钟」的 F8 不构成时码缺失证据
                    if f8_mark is None:
                        f8_mark = time.monotonic()
                    elif time.monotonic() - f8_mark > 5.0:
                        f8_hinted = True
                        self.q.put("检测到 MIDI 时钟 F8 但未收到时码："
                                   "请在工程同步设置勾选 MTC 时码输出到"
                                   "该端口，否则走带三态/进度/自动推进"
                                   "不可用")
            except Exception as e:
                # 看门狗线程绝不允许静默死亡
                try:
                    self.q.put("后台监控异常，已自动恢复：%s" % _err(e))
                except Exception:
                    pass
            time.sleep(mb.POLL_SEC)

    def _inst(self, key):
        """乐器运行时（未知 id → None）。"""
        return self.insts.get(str(key))

    def _load_inst_slots(self, path, point_id=None):
        """读一台工程里全部乐器的槽位段 → {id: {note: slot}}（插件各按
        自己的 slotKey/旧锚点读）。"""
        out = {}
        for pid, rt in self.insts.items():
            m = rt.manifest
            out[pid] = kbd_auto.load_slots(
                path, m["slotKey"], point_id=point_id,
                legacy=m.get("legacyNotes") or frozenset())
        return out

    def _clear_inst_slots(self):
        for rt in self.insts.values():
            rt.slots = {}

    def _bump_switchers(self):
        """换歌/换点收尾：各琴作废旧代际在途槽位 + 清 bank/模式记账。"""
        for rt in self.insts.values():
            if rt.switcher is not None:
                rt.switcher.bump()

    def _shift_plan(self, key, total=0, delta=0):
        """锁内只做「读现值→算目标→判可达→写值」并返回动作；发送与回调
        都在锁外（收发器可能同步回调 on_done，持锁调用=非重入锁死锁）。
        None=无事可做（同值限流/无变化/该乐器无移调）；("blocked", 错误
        文案)=发不出去；("send", 要发的值, 是否同值重发)=照发。
        explicit=调用方明确要这个绝对值（网页归零钮 delta=0、CC 直设）：
        目标为原调 0 时不再被「双零/同值」提前返回吃掉——否则琴上手动改过
        移调（或断电复位失败）后，段首 CC16=64 永远发不出去，琴停在旧
        移调而界面显示原调（静默错音）"""
        rt = self.insts.get(key)
        if rt is None:
            return None
        sh = rt.manifest.get("shift") or {}
        if sh.get("cc") is None:    # CC0 是合法控制器，不能按 falsy 判未声明
            return None
        limit = sh.get("limit") or 0
        with _SHIFT_LOCK:
            cur = rt.shift
            goal = max(-limit, min(limit, cur + delta if delta else total))
            explicit = not delta
            same = goal == cur
            now = time.monotonic()
            if same and now - rt.shift_at < SHIFT_RESEND_SEC:
                return None      # 同值重发限流（窗外照发=面板改过后的自愈通道）
            if same and not explicit and sh.get("same") == "skip":
                return None      # AX 类弯音序列长：同值补发会堵音色队列
            rt.shift_at = now
            if not (goal or cur) and not explicit:
                return None              # 双零：没东西可发
            # 可达性在锁内判（读配置/枚举口，不阻塞；不发包不回调）
            if not self._shift_reachable(key):
                if goal == 0:
                    err = ui_text.SHIFT_RESET_UNREACHED
                    rt.shift = 0     # 归零照清账：琴接上按时间线重来
                    rt.shift_ack = 0
                    # 值确实改了：不是「失败」，按成功口吻报（避免自相矛盾）
                    return ("done", err)
                err = ui_text.SHIFT_NO_OUTPUT
                # 失败不累计：值不动
                return ("blocked", err, goal)
            rt.shift = goal
            return ("send", goal, same)

    def _shift_reachable(self, key):
        """该琴的输出通路是否可用：收发器在且未停止、配置的输出口当前在线。"""
        rt = self.insts.get(key)
        if rt is None:
            return False
        sw = rt.switcher
        if sw is None or getattr(sw, "_stopping", False):
            return False
        return kbd_auto.out_present(rt.cfg)

    def _shift_report_blocked(self, key, err, goal):
        """发不出去时的用户可见反馈（不能只写运行日志：预检拦下后界面全
        静默=用户以为点了没反应）。desc 用「想做的动作」而不是现值——
        拦截时值尚未写入，拿现值会报成上一动作（+2 被拦却显示归零失败）。
        「最近切换」卡与发送失败同一通道；网页点击由 _shift_step 另弹提示。"""
        rt = self.insts.get(key)
        self._on_kb_result(_shift_why(rt.short if rt else key, goal), err)

    def _shift_report_done(self, key, note):
        """值改成了、只是琴没收到（端口不在的归零）：按「已发送」口吻报，
        附一句说明；归零不是失败，不能拼成「归零失败」。"""
        rt = self.insts.get(key)
        self._kb_last = "已发送：%s 移调归零（%s）" % (
            rt.short if rt else key, note)

    def _shift_set(self, key, total=0, delta=0):
        """移调落到绝对值 total（delta 非零=在现值上加减），越界按插件
        声明钳位。成功才记账：输出口不在=这次必然发不出去，值不动、界面
        显示不变（失败不累计）；发送途中拔口的竞态由失败回调回滚到上次
        确认成功的值。返回 ("blocked", 文案) 供网页点击弹提示；触发轨
        路径不关心返回值。消息序列由插件 shift_msgs 构造（JUNO=SysEx 调音、
        AX=弯音钉位）。"""
        rt = self.insts.get(key)
        if rt is None:
            return None
        plan = self._shift_plan(key, total, delta)
        if not plan:
            return None
        if plan[0] == "blocked":
            self._shift_report_blocked(key, plan[1], plan[2])
            return plan
        if plan[0] == "done":                  # 归零成功清账、只是没发出去
            self._shift_report_done(key, plan[1])
            return None
        _, goal, same = plan
        if rt.switcher is None:
            return None
        # 静默重发只对 throttle 型（JUNO：SysEx 瞬时完成，拖光标刷屏须压）；
        # skip 型（AX：弯音链 0.25s，同值显式重发本就稀发）保留成功反馈，
        # 与旧 _ax_shift_set 不带 quiet 的行为一致
        quiet = same and (rt.manifest.get("shift") or {}).get("same") \
            == "throttle"
        rt.switcher.submit_msgs(
            rt.plugin.shift_msgs(goal, rt.cfg),
            why=_shift_why(rt.short, goal), quiet=quiet,
            on_done=lambda err: (self._shift_mark_ok(key, goal)
                                 if not err else self._shift_undo(key, goal)))
        return None

    def _shift_undo(self, key, sent):
        """发送失败回滚（发送线程调用）：只有「上次确认成功的值」仍是
        sent 才回滚——其后用户又改过（并发点击/触发轨补发）时新值才是
        用户想要的，不能倒回旧值。回滚不重发（发不出去才走到这里）。"""
        rt = self.insts.get(key)
        if rt is None:
            return
        with _SHIFT_LOCK:
            if rt.shift != sent:
                return
            rt.shift = rt.shift_ack

    def _shift_mark_ok(self, key, total):
        """发送成功：记为「上次确认成功」（失败回滚的落点）。"""
        rt = self.insts.get(key)
        if rt is None:
            return
        with _SHIFT_LOCK:
            if rt.shift == total:
                rt.shift_ack = total

    def _shift_reset(self):
        """全部乐器移调归零：跨工程切换收尾（旧歌的移调不得带进新歌）与
        全停。已是 0 不发包——琴没接时不必每次切歌刷一条失败日志；部分
        乐器的归零序列还会顺带重设协议参数（如 AX 弯音灵敏度），不是空操作。"""
        for pid, rt in self.insts.items():
            if rt.shift:
                self._shift_set(pid, 0)

    def _shift_step(self, inst, delta):
        """乐器页移调卡点击（主线程）：delta=±1 半音/±12 八度步进，0=归零
        （已是 0 也重发一次：琴上被手动改过时的兜底）。返回 None=已发出，
        str=错误文案（网页弹提示；发不出去不能静默）。"""
        if inst not in self.insts:
            return "未知乐器：%s" % inst
        plan = self._shift_set(inst, delta=delta)
        return plan[1] if plan and plan[0] == "blocked" else None

    def _on_kb_msg(self, status, d1, d2):
        """Keyboard Automation 端口消息（winmm 回调线程，只做记账级操作、
        不得抛）：CC→插件声明的移调控制器（绝对直设）/预载控制器；音符→
        插件声明的移调键（增量）/槽位键（查该琴映射切音色）。路由表由
        instruments.build_routes 从各插件 MANIFEST 生成（撞号先到先得）。"""
        st = status & 0xF0
        if st == 0x90 and d2 == 0:
            st = 0x80                   # Note On vel=0 等价 Note Off
        routes = self._inst_routes
        if st == 0xB0:
            key = routes["cc_shift"].get(d1)
            if key is not None:         # 不过「切歌中」门：新工程起播的补发不能丢
                self._shift_set(key, d2 - kbd_auto.SHIFT_CC_ZERO)
                return
            key = routes["preload"].get(d1)
            if key is not None:
                self._kb_preload(key, d2)
            return
        if st not in (0x90, 0x80):
            return
        down = st == 0x90
        hit = routes["shift_note"].get(d1)
        if hit is not None:
            if not down:
                return
            if self.ctrl is not None and self.ctrl.busy:
                self.q.put("切歌中，忽略移调音符 %s" % kbd_auto.note_name(d1))
                return
            self._shift_set(hit[0], delta=hit[1])
            return
        if not down:
            return
        key = routes["slot_note"].get(d1)
        if key is None:
            return
        if self.ctrl is not None and self.ctrl.busy:
            self.q.put("切歌中，忽略音色音符 %s" % kbd_auto.note_name(d1))
            return
        rt = self.insts.get(key)
        if rt is None:
            return       # 插件刚被热重载移除：静默丢弃本次触发
        # 取槽+提交须与 _reload_entry_slots 的换装+代际 bump 同锁原子序：
        # 否则读旧槽→bump→提交的交错会把旧歌槽位按新代际放行（迟到错歌）
        with self._load_lock:
            slot = rt.slots.get(d1)
            if slot and rt.switcher is not None:
                rt.switcher.submit(slot, why=kbd_auto.note_name(d1))
        if not slot:
            if d1 not in self._kb_warned:   # 循环播放时同一告警只记一次
                self._kb_warned.add(d1)
                self.q.put("音符 %s 未配置音色映射，在「编排」页录制"
                           % kbd_auto.note_name(d1))

    def _kb_preload(self, inst, val):
        """bank 预载控制器（winmm 回调线程）：值=槽位音符号，命中映射即
        提交 ToneSwitcher 预载（触发点只发 PC）。切歌中槽位已清空，静默
        忽略——新工程起播时 Cubase 补发工程里的 CC，自然自愈。值不在
        该琴槽位音域（如轨复位发的 0/64）同样静默：不刷告警。"""
        if self.ctrl is not None and self.ctrl.busy:
            return
        rt = self.insts.get(inst)
        if rt is None:
            return
        rng = rt.manifest["slots"]
        if not (rng["from"] <= val <= rng["to"]):
            return
        with self._load_lock:
            slot = rt.slots.get(val)
            if not slot:
                if val not in self._pre_warned:   # 循环补发同一告警只记一次
                    self._pre_warned.add(val)
                    self.q.put("预载值 %s 未配置音色映射，已忽略"
                               % kbd_auto.note_name(val))
                return
            if rt.switcher is not None:
                rt.switcher.submit_preload(slot, kbd_auto.note_name(val))

    def _on_kb_result(self, desc, err):
        """ToneSwitcher 线程回调：最近一次音色切换结果（只写属性）。
        失败也带动作名（音色描述/移调半音数），否则看不出哪个动作失败。
        失败原因取短句：完整原因（含端口清单）在运行日志里。"""
        self._kb_last = ("%s失败：%s" % (desc, kbd_auto.brief_err(err))) \
            if err else ("已发送：%s" % desc)

    # ---- 播放列表编排（主线程） ----

    def _switch(self, i, via, play_after=False):
        """切到播放列表第 i 项；返回 False=没开始（越界/正忙/库缺项）。"""
        if via != "自动":
            _user_takeover(self)   # 用户切换/排队回放：作废排队推进
        elif getattr(self, "_advance_blocked", False):
            return False        # 全停后静场：自动切换一律拒绝（竞态兜底）
        self._delay_play_cancel()   # 新切换使在途延迟起播失效（含本次 delay 流程再重排）
        if not (0 <= i < len(self.pl_keys)):
            if via == "自动":
                self.q.put("自动切换：已到播放列表末尾，不切换")
            elif not self.pl_keys:
                self.q.put("播放列表为空：先从素材库加入歌曲")
            else:
                self.q.put("已在播放列表末尾")
            return False
        key = self.pl_keys[i]
        entry = self._resolve_entry(key)
        if entry is None:
            self.q.put("歌单项不在素材库里：%s" % key)
            return False
        # 换工程/换定位点=现场语义切换：在途 C2 预载事务作废（§5.2）
        self._vj_op_at = time.time()   # 切换：回零检测守卫窗
        self._vj_cancel_transaction("换歌取消")
        # 「排队」回放也是用户请求：busy 期间点的裸条目在工程打开完成后
        # 回放，若不认这条快路径会立刻关掉刚打开的同一条目再开（审查实证）。
        # 不要求 i == self.cur：指针还停在旧条目（400ms 采纳窗口/失败切换
        # 残留）时点已在场的工程同样不该关开（复审 P2 实证）。
        if via in ("手动", "排队") and entry["point"] is None \
                and self._project_name_unique(entry):
            ws = daw_ctrl.current_project()
            if ws and daw_ctrl.project_name_from_title(ws[1]) \
                    == entry["song_name"]:
                if self.cur_song_path == entry["path"]:
                    self.cur = i
                    self.q.put("《%s》已是当前工程，不重载"
                               % entry["song_name"])
                    return False
                # 装载态丢失/他曲记账（首切超时/重启恢复未成/采纳窗口）：
                # 补装载映射与时长，不关开工程（真机 12-04 同族缺口）
                self._adopt_entry(i, key, entry)
                self.q.put("《%s》已是当前工程，补装载映射"
                           % entry["display"])
                return True
                # 同名多文件由外层唯一性检查挡下，落到完整切换
        # 同工程定位点：免开关工程，停走带→GOTO→按需播放（不占 ctrl.busy）
        # 活体门：DAW 已被手动关闭/崩掉时下面条件全不失效（ctrl 是本软件
        # 自己的对象、cur_song_path 是记账值）→ GOTO 发进虚空只剩 ACK
        # 告警，永不拉起；门不过走完整切换（含冷启动拉起）。用户在 DAW 里
        # 手开他工程也被此门拦截（否则 GOTO 挪错工程的光标）。
        # 「工程已在场」只认窗口标题，不再要求记账一致：程序重启/上次切换
        # 超时/用户在 DAW 里手开工程后，cur_song_path 为空而工程明明开着
        # ——按记账判会把同一工程关掉再开（真机 12-04 复现，Cubase 整工程
        # 重载）。记账不一致时走 adopt 接续装载。mmc_out 也不作门：输出口
        # 缺席时 _goto_send 会补开并告警收场，重开工程同样解决不了 GOTO。
        if entry["point"] is not None and self.ctrl is not None \
                and not self.ctrl.busy \
                and self._daw_proj_here(entry["song_name"]) \
                and (self.cur_song_path == entry["path"]
                     or self._project_name_unique(entry)):
            adopt = self.cur_song_path != entry["path"]
            # 每次 GOTO 切换都声明装载代际：连续快速切点时，早发出的
            # finish 迟到不得把指针/槽位倒退覆写（同工程同路径时
            # cur_song_path 守卫区分不出是哪一段）
            with self._load_lock:
                self._load_gen = getattr(self, "_load_gen", 0) + 1
                gen = self._load_gen
            if adopt:
                # 接续装载声明代际：GOTO/输出口补开在途时用户切走他曲，
                # 迟到的 finish 不得把旧指针/槽位写回（跨工程分支靠
                # cur_song_path 守卫，adopt 时它本就为空，须另立代际）
                # 指针前移+挂 pending：tick 同拍（_pending_switch 回放先于
                # _tick_banner）看到 want==name 且装载在途，不会抢跑式再
                # 采纳把本次 gen 顶掉（复审 P1）
                self.cur = i
                self._adopt_pending = (entry["path"], gen)
            self.q.put("切换到《%s》：工程已打开，%s" % (
                entry["display"],
                "接续装载并定位，无需重开" if adopt else "同工程定位，无需重开"))
            was_live = (self.watch is not None
                        and self.watch.is_transport_live())
            if self.watch is not None:
                self.watch.reset()  # 主线程同步闭合纪元（同跨工程分支）：
                #   finish 走 calls 异步执行，窗口内旧段坐标+旧 _reached 闩
                #   残留——GOTO 全帧把位置挪到新段起点恰好武装 played 条件，
                #   poll 先于 finish 判 finished 会把手动选的段直接跳过。
                #   停止键需求在 reset 前采样的 was_live 里（S1 开关语义）
            self._vj_leave_entry()   # 上一条目的一遍停视频让位默认 VJ
            if self.sync is not None:
                # 换条目停走带属「条目结束」：默认/循环背景在切歌空档保持
                # （手动暂停仍走 mark_manual 冻结）
                self.sync.mark_entry_end()
            threading.Thread(target=self._goto_worker,
                             args=(i, entry, play_after, was_live, adopt,
                                   gen, getattr(self, "_delay_seq", 0),
                                   via != "自动"),
                             daemon=True).start()
            return True
        if self.ctrl is None or not self.ctrl.switch_to(
                entry["path"], on_done=self._switch_done):
            if via == "手动":       # 忙时保留最后一次用户请求，完成后自动执行
                # 记 key 不记下标：排队期间列表被它端增删时，执行时刻按
                # key 重定位（switch key 防线同款），不再切到漂移后的邻位
                self._pending_switch = key
                self.q.put("切换中：《%s》已排队，完成后自动执行"
                           % entry["song_name"])
            else:
                self.q.put("正忙，忽略%s切换请求：《%s》"
                           % (via, entry["song_name"]))
            return False
        self._switch_key = key      # 快照：完成时按 key 归属，防编排变动张冠李戴
        self._play_after_switch = play_after
        # 跨工程打开前先让上一条目的一遍停视频让位默认 VJ：默认背景要
        # 跨工程保持，旧视频尾巴不得跟到新工程开头
        self._vj_leave_entry()
        if self.sync is not None:
            # 关开工程期间走带断流属「条目结束」：背景保持不被 poll 暂停
            self.sync.mark_entry_end()
        # 发起时的延迟起播代际：装载期间按停止/全停/新切换后，收尾的
        # 自动起播不得把走带拉起来（_finish_switch_common 比对）
        self._switch_seq = getattr(self, "_delay_seq", 0)
        if self.watch is not None:  # watch 没起来（VJ 链构造失败）不得炸切歌，
            self.watch.reset()      #   与 _panic 同款守卫（审计实测可达）；但
                                    #   旧工程关窗期间尾流 QF 会重灌位置——
                                    #   真正的纪元闭合在 _switch_done（彼时旧
                                    #   工程已确保关闭），此处只是早零显示
        self.cur = i
        with self._load_lock:       # 清空+代际递增原子化：堵后台装载的
            self._clear_inst_slots()   # 「校验后写入」TOCTOU 窗（复审 M3）
            self.cur_song_path = None
            self.cur_point_id = None
            self._load_gen = getattr(self, "_load_gen", 0) + 1
        self._kb_warned = set()
        self._pre_warned = set()
        self.q.put("切换到《%s》…：%s"
                   % (entry["display"], "已排队" if via == "排队" else via))
        return True

    def _project_name_unique(self, entry):
        """素材库里该歌名只对应这一个工程文件。adopt 只按窗口标题认工程
        （Cubase 无工程路径 API）：同名多文件时无法确认窗口里是哪一个，
        不冒险接续——走按路径的完整切换打开正确的那份。"""
        return not any(s["path"] != entry["path"]
                       and s["name"] == entry["song_name"]
                       for s in getattr(self, "songs", ()))

    def _daw_proj_here(self, song_name):
        """同工程免重开分支的活体门：DAW 在场且当前打开的正是这首歌的
        工程（窗口标题对名，:1332 「已是当前工程」同款口径）。枚举有成本
        但只按用户动作级频率调用。"""
        ws = daw_ctrl.current_project()
        return ws is not None and daw_ctrl.project_name_from_title(ws[1]) \
            == song_name

    def _goto_worker(self, i, entry, play_after, was_live, adopt=False,
                     gen=None, seq=None, user=True):
        """定位点切换（工作线程）：停走带→GOTO→主线程装载段区间。
        adopt=True=工程已在场但本程序记账为空（程序重启/上次切换超时/
        用户在 DAW 里手开）：同一收尾按条目重装载落账，不关开工程。
        gen=发布时的装载代际（adopt 用：GOTO/补开口在途时用户切走他曲，
        迟到的 finish 不得把旧指针/槽位写回）；seq=发布时的延迟起播代际
        （全停/新切换递增后，收尾的 resume 不起播）。
        停止键失焦偶发失败仅记日志——GOTO 在播放中落地光标仍会跳，自愈。"""
        # 已停态不发停止（_point_play 同款守卫）：显式链进行为到达时走带已停，
        # S1 停止键是开关——停了再停反起播，从旧光标位续播空档素材。
        # was_live 由 _switch 在 watch.reset 之前采样传入
        if was_live:
            self.ctrl.transport("stop")
        if adopt:
            self._shift_reset()     # 接续装载=换歌语义：旧工程移调不带过来
        cur_pos = self.mtc.position() if self.mtc is not None else None
        if not adopt and self.cur_song_path == entry["path"] \
                and self._goto_ack is None and cur_pos is not None \
                and abs(cur_pos - entry["point"]["start"]) <= 0.1:
            # 仅同工程且位置新鲜（无 GOTO 在途）才信「光标已在段头」：
            # 跨工程/接续装载时 mtc 可能还是旧工程最后位置（切歌从不清
            # Decoder），信它会跳过该发的定位
            sent = True
        else:
            sent = self._goto_send(entry["point"]["start"], entry["display"])

        def finish():
            if sent is False:
                return              # 定位没发出：光标未跳，切段坐标会误判
                #   「已播完」触发自动切歌；保持旧状态，告警已由 _goto_send 记
            if gen is not None and gen != getattr(self, "_load_gen", 0):
                return              # 已被更新的切换/装载取代：不写回旧指针
            if (not (0 <= i < len(self.pl_keys))
                    or self.pl_keys[i] != points.pt_key(
                        entry["lib_key"], entry["point"]["id"])):
                return              # 编排已变：弃本次装载
            if not adopt and self.cur_song_path != entry["path"]:
                return              # 已切走他曲：弃本次装载
            self.cur = i
            # 点粒度槽位随切点重装载（同工程≠同映射：每点可各配一组，
            # 11-13 真机翻案=此处漏装=踩钉/跳点后琴上仍发旧点音色）
            self._reload_entry_slots(entry)
            # 谱面服务器条目名随切点同步：同工程切点也是「当前条目」变更，
            # 不写=cue 带上一个条目的名（对端按错曲起拍）
            _score_preload(self, _score_name(entry))
            if self.watch is not None:
                self.watch.reset()  # 清推进闩
                # 全帧先到又被本 reset 清掉（真机 11-20 症状：段头光标显
                # 工程名+时长未知，微拖光标即愈）——回灌见 _reseed_landed
                self._reseed_landed(entry["point"]["start"])
                self.watch.set_duration(
                    entry["point"]["end"] - entry["point"]["start"],
                    entry["point"]["start"])
            if play_after and (seq is None
                               or seq == getattr(self, "_delay_seq", 0)):
                # resume 而非 play：光标已被上面的 GOTO 放在段起点，通用
                # play 的回零会打回工程头；play 也不走 _point_play 二次
                # GOTO（免重复定位与「未响应」误报）
                threading.Thread(target=self._transport_thread,
                                 args=("resume", user), daemon=True).start()
        self.calls.put(finish)

    def _goto_send(self, start, label):
        """发定位指令并登记 ACK（任意线程；1.2 秒内时码无变化则告警）。
        Cubase=MMC GOTO；S1=MTC 全帧（真机校准：S1 同步页勾选+时码源=本口，
        停止态收全帧即跟随定位，先停后定位语义与 Cubase 相同）。
        输出口缺席先就地补开：loopMIDI 晚于本程序启动时，同工程定位不能
        因暂时没口退化成重开工程（重开同样发不出 GOTO，只会更糟）。"""
        self._vj_op_at = time.time()   # 本软件发起的定位：回零检测守卫窗
        if self.mmc_out is None:
            self._open_mmc_out(quiet=True)
        if self.mmc_out is None:
            self.q.put("定位输出口未就绪：无法定位《%s》（先修端口，"
                       "同工程定位点不会重开工程）" % label)
            return False
        pre = self.mtc.position() if self.mtc is not None else None
        payload = (points.mtc_full_frame_bytes(start)
                   if self.facts.get("name") == "studioone"
                   else points.mmc_goto_bytes(start))
        err = mb.send_sysex_h(self.mmc_out, payload)
        if err:
            self.q.put("定位发送失败：%s，输出口已弃，10 秒内自愈重开" % err)
            self._drop_mmc_out()   # 输出口无热拔通知，发送失败即弃口，
            #   自愈循环按「未打开」重开（11-11）
            return False
        self._goto_ack = (pre, time.time(), label)
        return True

    def _on_full_position(self, pos):
        """全帧位置回调（mtc decode 线程）：转发看门狗；附带检测 DAW 侧
        手动回零（规则6）——位置从 >1s 跳到 ~0 且不在本软件发起动作的
        守卫窗内。本软件播放键/回零/切点 GOTO/切换都设守卫窗；循环与
        已在屏的默认由 _vj_reset_stage 自行保持，不会被误清。"""
        prev = self.watch.position() if self.watch is not None else None
        if self.watch is not None:
            self.watch.on_full_position(pos)
        if pos is None or prev is None or prev <= 1.0 or pos > 0.05:
            return
        if time.time() - getattr(self, "_vj_op_at", 0.0) <= 1.5:
            return                      # 本软件动作（含 DAW 内部回零）引起
        self.q.put("DAW 回零 → 默认 VJ")
        # DAW 侧回零=用户接管（新播放纪元）：作废排队推进并解除全停闩
        _user_takeover(self)
        # 回零=现场语义切换：在途 C2 预载事务作废（与软件回零/停止同口径，
        # 规格 §2.2）；DAW 停止/暂停态回零没有 live→dead 边，必须在此收口
        self._vj_cancel_transaction("回零取消")
        if self.watch is not None:
            # 回零=新播放纪元：清推进闩/到达闩（重播同一首才能再自动停/
            # 推进），再把刚到的 0 位回灌给显示
            self.watch.reset()
            self.watch.on_full_position(pos)
        if self.sync is not None:
            # 回零属「操作停走带」：随后的断流保持循环/默认背景（先暂停
            # 再回零由 _vj_reset_stage 的 paused 门保持暂停）
            self.sync.mark_entry_end()
        self._vj_reset_stage()

    def _drop_mmc_out(self):
        """弃定位输出口（发送失败/热切换）：开弃互斥，防与补开并发双开。"""
        with self._mmc_lock:
            h = self.mmc_out
            self.mmc_out = None
            if h is not None:
                mb.close_out(h)

    def _reseed_landed(self, start):
        """GOTO 收尾回灌：全帧先到又被收尾 reset 清掉时（finish 走 calls
        50ms 节拍，全帧往返常更快），或光标已在目标位（同位 GOTO 不补帧，
        跨工程首切光标恰在段头时退化）——用 Decoder 现值回灌 watch。门=
        |现值-目标|≤0.1s（_point_play 同位判定同门）：只认「已落位」的
        现值，切歌窗内旧播头 stale 位置一律不洗白；全帧后到则自行重灌，
        两种时序皆自洽。"""
        pos = self.mtc.position() if self.mtc is not None else None
        if pos is not None and abs(pos - start) <= 0.1 \
                and self.watch is not None:
            self.watch.on_full_position(pos)

    def _switch_done(self, name):
        key = self._switch_key
        self._switch_key = None
        play_after = self._play_after_switch
        self._play_after_switch = False
        seq = getattr(self, "_switch_seq", None)
        self._switch_seq = None
        if not key:
            return
        entry = self._resolve_entry(key)
        if entry is None:
            return
        if name is None:
            # 等待窗口超时（大工程加载可超过 120s 上限）：工程稍后才出现
            # 时不能装死——记账为空会让下一次同工程定位点再走「关工程+
            # 重开」（真机 12-04 复现）。探到目标工程确实已在场就接续收尾；
            # 同名多文件时窗口标题无法证明是哪份，不冒险装错，保持失败态。
            if not self._daw_proj_here(entry["song_name"]) \
                    or not self._project_name_unique(entry):
                return
            self.q.put("《%s》打开超时但工程已出现：接续装载"
                       % entry["display"])
        # 谱面服务器条目名立即落账：后面 _read_span（网络盘整文件读）与两次
        # load_slots 可能秒级，期间 DAW 里抢先起播的启动音符会带上一首的
        # 歌名发 cue（对端放错谱）。project 已打开=当前条目确定，先记。
        _score_preload(self, _score_name(entry))
        # 移调归零先于 GOTO：工程一开/光标一挪，Cubase 就把 CC16/17 追补
        # 成新位置的值；归零排在 GOTO 之后会把它盖回旧值（切歌后琴停在
        # 上一首的移调）。非定位点分支同样在慢 IO 之前归零。
        self._shift_reset()
        if entry["point"] is not None:
            # 定位点条目：时长=段区间（不动 durations/dur_src）；打开工程
            # 后光标停在上次保存位，必须补 GOTO 到段起点。定位未送达时
            # 不能设段时长/推进（光标不在段头，首个 QF 就可能误判播完）。
            # 同位跳过只用于同工程（_goto_worker）：这里刚开了新工程，
            # mtc 还是旧工程最后位置，信它会漏掉该发的定位
            sent = self._goto_send(entry["point"]["start"],
                                   entry["display"])
            if sent is False:
                self.q.put("《%s》定位发送失败：保持旧状态，未改段坐标"
                           % entry["display"])
                return
            if self.watch is not None:
                self.watch.reset()
                self._reseed_landed(entry["point"]["start"])  # 同位不补帧
                self.watch.set_duration(
                    entry["point"]["end"] - entry["point"]["start"],
                    entry["point"]["start"])
            self._finish_switch_common(entry, play_after, seq)
            return
        # 打开后再测一次时长；手动设定不被自动识别覆盖（需要时点「重新识别」）
        d, left = _read_span(entry["path"])
        if self.dur_src.get(key) == "manual":
            self.q.put("《%s》保留手动时长 %s：工程内为 %s，可点「重新识别」改用"
                       % (entry["song_name"], cpr_meta.fmt_mmss(self.durations.get(key)),
                          cpr_meta.fmt_mmss(d)))
        elif d and d != self.durations.get(key):
            self.durations[key] = d
            self._persist()
            self.q.put("《%s》时长更新为 %s" % (entry["song_name"],
                                                cpr_meta.fmt_mmss(d)))
        elif not d and not self.durations.get(key):
            self.q.put("《%s》时长未知：工程未设循环定位条，可用「写入时长」手填"
                       % entry["song_name"])
        d = self.durations.get(key) or d   # 手动时长优先：watch 与横幅/推进
        if self.watch is not None:  # 同 _switch：watch 缺席降级态不炸后台线程
            self.watch.reset()      #   同一坐标系（文件的 left 配手动秒数会错位）
            self.watch.set_duration(d, left)   # 纪元闭合同 _switch_done
        self._finish_switch_common(entry, play_after, seq)

    def _finish_switch_common(self, entry, play_after, seq=None):
        """切换收尾公共段（_switch_done 工作线程）：音色映射装载+焦点/自动播。"""
        pid = entry["point"]["id"] if entry["point"] else None
        loaded = self._load_inst_slots(entry["path"], pid)
        with self._load_lock:       # 写回与 _switch 清空/后台装载同锁原子化
            for ipid, s in loaded.items():   # （复审 R3-1：第三写者收编；IO 在锁外）
                rt = self.insts.get(ipid)
                if rt is not None:           # 期间热重载移除：丢弃该段
                    rt.slots = s
            self.cur_song_path = entry["path"]
            self.cur_point_id = pid
        self._bump_switchers()      # 跨歌落位：作废旧歌在途请求+清 bank/模式记账
                                    # （_reload_entry_slots 同款）
        # 只走得到这里=工程关过重开（同工程 GOTO 不走此路）：旧歌移调不带进新歌
        # （真正归零已在 _switch_done 开头、慢 IO 与 GOTO 之前完成；
        #  此处不再重复——再发一次会把 Cubase 刚追补的新歌值盖回 0）
        counts = " + ".join(
            "%s %d" % (rt.short, len(rt.slots))
            for rt in self.insts.values() if rt.slots)
        if counts:
            self.q.put(ui_text.MAP_LOADED_LOG % (entry["song_name"], counts))
        if play_after and (seq is None
                           or seq == getattr(self, "_delay_seq", 0)):
            # 等待加载的循环放后台线程，别堵主线程的状态轮询。带本次切换的
            # 条目 key（不是 self.cur 的现读值）：等待窗内它端 move/remove
            # 把指针 remap 走时，不得替新指针起播
            key = entry.get("key")
            self.calls.put(lambda: threading.Thread(
                target=self._auto_play, args=(seq, key),
                daemon=True).start())
            self.q.put("加载完成，自动开始播放")
        # 非自动播放分支不再收回焦点：daw_ctrl._switch 已还原操作前前台
        # （对抗复核：此处再 _regain_focus 会二次翻转，踩钉/手机触发的
        # 切歌把用户从原窗口拽到本软件）

    def _toggle_points(self, lib_key, on, span=None):
        """启用/停用定位点（主线程，定位点设置窗调用）：sidecar 翻 enabled +
        播放列表原位替换/还原（可逆、数据无损，不弹确认）。启用且无点时
        建初始点「定位点1」=[0:00, 工程末尾]。span=HTTP 线程预取的
        (时长, 左偏移)，None=现读（Tk 窗路径；网络盘会阻塞，回退环境接受）。"""
        song = self.by_key.get(lib_key)
        if song is None:
            return
        data = self.points.get(lib_key) or points.empty_data()
        if on and not data["points"]:
            d_file, left = span if span is not None \
                else _read_span(song["path"])
            end = left + d_file if d_file else 0.0
            data = points.initial_data(end)
            if not end:
                self.q.put("《%s》工程末尾未知：请在定位点设置里补填结束点"
                           % song["name"])
        data["enabled"] = bool(on)
        self.points[lib_key] = data
        # 切歌在途的归属键跟随变换：正在打开的歌被启用=完成后落首点；
        # 被停用=还原裸条目归属
        if self._switch_key == lib_key and on:
            keys = points.pt_keys_for(lib_key, data)
            if keys:
                self._switch_key = keys[0]
        elif self._switch_key and points.parse_pt_key(self._switch_key) \
                and not on:
            self._switch_key = lib_key
        old_keys = list(self.pl_keys)
        old_behs = list(self.end_beh)
        if on:
            pt_keys = points.pt_keys_for(lib_key, data)
            self.pl_keys = points.expand_replace(old_keys, lib_key, pt_keys)
            self.end_beh = _end_beh_expand(old_keys, old_behs, lib_key, pt_keys)
        else:
            self.pl_keys = points.collapse_restore(old_keys, lib_key)
            self.end_beh = _end_beh_collapse(old_keys, old_behs, lib_key)
        self.cur = points.remap_cur(old_keys, self.pl_keys, self.cur, lib_key)
        if on:
            self._repick_cur_by_position(lib_key)
        self._sync_watch_span()
        if self._pending_switch is not None:
            # 排队切换以 key 记账：宿主被 toggle 时跟随家族首键；它端删掉则弃
            k = self._pending_switch
            pt = points.parse_pt_key(k)
            if k == lib_key or (pt and pt[0] == lib_key):
                fam = (points.pt_keys_for(lib_key, data)
                       if data["enabled"] else [lib_key])
                self._pending_switch = fam[0] if fam else None
            elif k not in self.pl_keys:
                self._pending_switch = None
        try:
            points.save_points(os.path.dirname(song["path"]), data)
        except (OSError, ValueError) as e:
            # 回滚内存变换并重读磁盘：不留「列表已变而定义没存」的分叉
            data2, _ = points.load_points(os.path.dirname(song["path"]))
            self.points[lib_key] = data2
            self.pl_keys = old_keys
            self.end_beh = old_behs          # 行为表随列表一并还原
            self.cur = points.remap_cur(self.pl_keys, old_keys,
                                        self.cur, lib_key)
            self._sync_watch_span()
            self.q.put("定位点保存失败：%s" % e)
            return
        self._persist()
        self.q.put("《%s》定位点已%s"
                   % (song["name"], "启用" if on else "停用，条目已还原整曲"))
        # 当前曲在这家族里：装载粒度随开关变了（pt↔裸），重装载映射
        cur_key = (self.pl_keys[self.cur]
                   if self.cur is not None and self.cur < len(self.pl_keys)
                   else None)
        if cur_key and (cur_key == lib_key
                        or (points.parse_pt_key(cur_key)
                            or (None, None))[0] == lib_key):
            e = self._resolve_entry(cur_key)
            if e is not None and e["song_name"] == song["name"]:
                self._reload_entry_slots(e)
                # 谱面名随开关粒度翻转同步（pt↔裸名字不同）；同工程无自愈
                # 路径（同 _points_sync_list 补写）。path 门同上：装载去同步
                # 时写=给在播工程配错名
                if e["path"] == self.cur_song_path:
                    _score_preload(self, _score_name(e))

    def _check_goto_ack(self):
        """GOTO 无回执告警：发送 1.2 秒后时码位置无变化 → MMC 链路存疑。
        时码从未在场（ever_live=False）的会话静默——未开时码输出无从判定。"""
        ack = self._goto_ack
        if ack is None:
            return
        pre, sent, label = ack
        if time.time() - sent <= 1.2:
            return
        self._goto_ack = None
        if pre is None or self.mtc is None or not self.mtc.qf_seen:
            # 「时码从未在场」判据用 qf_seen（reset 不清）：停止态 GOTO 前
            # watch 刚 reset、ever_live 恒 False，用它会把告警永远哑掉
            return
        if self.mtc.position() == pre:
            hint = ("请检查 Studio One「选项→高级→同步」已勾同步到外部设备"
                    "且 MIDI 时间码源选为直控口"
                    if self.facts.get("name") == "studioone" else
                    "请检查 DAW 已勾 MMC Slave 且输入口与 MMC 输出口为同一虚拟口")
            self.q.put("工程未响应定位：《%s》时码未变化，%s" % (label, hint))

    # ---- 新前端（webui/平板 /app 页）命令面：主线程执行，经 calls 投递 ----

    def _sync_watch_span(self):
        """定位点定义变更/启停后的段坐标重锚：remap_cur 挪指针不改 watch
        坐标——旧段照旧计时（缩短→晚切、放长→早切、停用→段坐标当整曲用
        提前杀歌）。指针条目不属已装载工程时不动（坐标归装载路径负责）。
        ponytail: 还原整曲分支 left 取 0（左定位条未读）——自动切换最多
        提前左定位条秒数触发；要精确需 read_locators 预取。"""
        i = self.cur
        if i is None or not (0 <= i < len(self.pl_keys)) or self.watch is None:
            return
        entry = self._resolve_entry(self.pl_keys[i])
        if entry is None or self.cur_song_path != entry["path"]:
            return
        p = entry["point"]
        self.watch.reset()
        if p is not None:
            self.watch.set_duration(p["end"] - p["start"], p["start"])
        else:
            self.watch.set_duration(
                self.durations.get(entry["lib_key"], 0.0) or 0.0, 0.0)

    def _repick_cur_by_position(self, lib_key):
        """启用/定义变更后的重锚辅助：指针按当前位置落回该歌含位置的点
        条目（找不到=不动，沿用 remap_cur 落点）。100ms 推进 poll 先于
        400ms 对位 tick——盲锚首段会在位置处于后续段时误判播完（早停+
        跳回段头重播）。非该歌在播/位置未知时不动作。"""
        if self.watch is None or self.cur_song_path != \
                (self.by_key.get(lib_key) or {}).get("path"):
            return
        pos = self.watch.position()
        if pos is None:
            return
        for j, k in enumerate(self.pl_keys):
            e = self._resolve_entry(k)
            if e and e["lib_key"] == lib_key and e["point"] \
                    and points.contains(e["point"], pos):
                self.cur = j
                return

    def _points_sync_list(self, lib_key):
        """定位点定义变更后同步：落盘 + 启用态就地下架点已删的条目（不
        重排、不补新点——节目单是用户裁剪）+ 持久化刷新（/ptcmd 同链）。"""
        song = self.by_key.get(lib_key)
        data = self.points.get(lib_key)
        if song is None or data is None:
            return "工程不存在"
        try:
            points.save_points(os.path.dirname(song["path"]), data)
        except (OSError, ValueError) as e:
            data2, _ = points.load_points(os.path.dirname(song["path"]))
            self.points[lib_key] = data2          # 回读磁盘：放弃本次变更
            return "保存失败：%s" % e
        if data["enabled"]:
            old = list(self.pl_keys)
            old_behs = list(self.end_beh)

            # 节目单=用户裁剪（11-19 定案）：定义编辑不增不排——新点不
            # 自动上节目单（加段走素材库＋按钮）、定义内重排不动节目单
            # 顺序，只下架点已删的条目（其行为随行消亡——行为逐行独立，
            # 不做块出口迁移）。旧「收起→按定义全集展开」的镜像重置会
            # 复活已删段、合并离散块，废弃。
            def alive_pt(k):
                pt = points.parse_pt_key(k)
                return pt is None or pt[0] != lib_key \
                    or points.get_point(data, pt[1]) is not None

            keep = [(k, old_behs[i] if i < len(old_behs) else "")
                    for i, k in enumerate(old) if alive_pt(k)]
            self.pl_keys = [k for k, _ in keep]
            self.end_beh = [b for _, b in keep]
            self.cur = points.remap_cur(old, self.pl_keys, self.cur, lib_key)
            # 当前装载条目被下架（如删除正在播放的点）：粒度标签已死，
            # 按落点条目重装载映射——防滞留死点段（对位规则①会抑制自愈）、
            # song_key=None 的保存不再写孤儿段；落点未变（增删他点/改时码）
            # 时元组相等，零动作
            cur_key = (self.pl_keys[self.cur]
                       if self.cur is not None and self.cur < len(self.pl_keys)
                       else None)
            e = self._resolve_entry(cur_key) if cur_key else None
            pid = e["point"]["id"] if e and e["point"] else None
            if (self.cur_song_path, self.cur_point_id) != \
                    (e["path"] if e else None, pid):
                if e is not None and e["path"] == self.cur_song_path:
                    self._reload_entry_slots(e)
                else:
                    with self._load_lock:
                        self._load_gen = getattr(self, "_load_gen", 0) + 1
                    self.cur_point_id = None    # 落点非本工程/指针空：粒度
                    #   清零，映射由后续切换/对位接管（remap 不跨工程，守卫）
            # 定义变更（改起止/删点）后段坐标重锚：元组判等只管槽位粒度，
            # watch 的 duration/left 无人更新则旧段照旧计时——缩短晚切、
            # 放长早切（041556a 引入、4710c2a 改槽位时失落的调用）；删的
            # 是在播点时 remap 落同歌首个条目，先按位置选段再重锚
            self._repick_cur_by_position(lib_key)
            self._sync_watch_span()
            # 谱面名随定义变更同步：改当前点名字（恰好是对齐对端谱库的
            # 时机）/删当前点重锚落点后，cue 带的条目名必须跟上——同工程
            # 场景 _adopt 提前返回，无自愈路径，不写=cue 带旧名放错谱。
            # path 门（同 _sync_watch_span 守卫）：指针与装载可去同步（在
            # 播条目被移出节目单），不同步时写=给在播工程配错名
            cur_key = (self.pl_keys[self.cur]
                       if self.cur is not None and self.cur < len(self.pl_keys)
                       else None)
            e2 = self._resolve_entry(cur_key) if cur_key else None
            if e2 is not None and e2["lib_key"] == lib_key \
                    and e2["path"] == self.cur_song_path:
                _score_preload(self, _score_name(e2))
        self._persist()
        return None

    def span_for(self, key):
        """工程文件 (时长, 左定位条偏移)：供 HTTP 线程预取用——_read_span
        是整工程解析（网络盘秒级），不能在 Tk 线程现读；本方法无 Tk 依赖，
        任意线程可调。工程不在库返回 None。"""
        song = self.by_key.get(key)
        return _read_span(song["path"]) if song else None

    def _points_cmd_web(self, op, lib_key, payload, span=None):
        """/ptcmd：定位点增删改排（op: toggle/add/del/edit/move）。返回
        None=成功，str=错误文案（HTTP 线程经 result 队列取回）。
        span=HTTP 线程预取的 (时长, 左偏移)：_read_span 是整工程解析，
        网络盘秒级，不得在 Tk 线程现读。"""
        song = self.by_key.get(lib_key)
        if song is None:
            return "工程不存在"
        if op == "toggle":
            self._toggle_points(lib_key, bool(payload.get("on")), span=span)
            return None
        data = self.points.get(lib_key) or points.empty_data()
        if op == "add":
            d_file, left = span if span is not None \
                else _read_span(song["path"])
            start = payload.get("start")
            if start is None:
                start = self.mtc.position() if self.mtc is not None else 0.0
            else:
                start = points.finite_tc(start)
                if start is None:
                    return "开始时码必须为有限数字"
            end = payload.get("end")
            if end is None:
                end = left + d_file if d_file else 0.0
            else:
                end = points.finite_tc(end)
                if end is None:
                    return "结束时码必须为有限数字"
            pt, data = points.next_point(data, start, end)
            self.points[lib_key] = data
            return self._points_sync_list(lib_key)
        pid = payload.get("id")
        pt = points.get_point(data, int(pid or 0))
        if pt is None:
            return "定位点不存在"
        if op == "del":
            data["points"] = [q for q in data["points"]
                              if q["id"] != pt["id"]]
            try:                # 点删了它的槽位段一并清（点 id 不复用，留着
                kbd_auto.delete_point_slots(song["path"], pt["id"])
            except OSError:     # 是死数据；失败不拦删点
                pass
            self.points[lib_key] = data
            if not data["points"]:
                self._toggle_points(lib_key, False)   # 删光=自动停用
                return None
            return self._points_sync_list(lib_key)
        if op == "edit":
            start = float(payload.get("start") or 0.0)
            end = float(payload.get("end") or 0.0)
            err, _warn = points.validate_point(start, end)
            if err:
                return err
            pt["name"] = str(payload.get("name") or pt["name"]).strip() \
                or pt["name"]
            pt["start"], pt["end"] = start, end
            self.points[lib_key] = data
            return self._points_sync_list(lib_key)
        if op == "move":
            step = int(payload.get("step") or 0)
            idx = data["points"].index(pt)
            j = idx + (1 if step > 0 else -1)
            if not 0 <= j < len(data["points"]):
                return None
            data["points"][idx], data["points"][j] = \
                data["points"][j], data["points"][idx]
            self.points[lib_key] = data
            return self._points_sync_list(lib_key)
        return "未知操作"

    def _pickdir_web(self):
        """/pickdir：原生目录选择对话框（Tk 主线程执行；空串=取消）。"""
        try:
            # Tk 主窗全程 withdraw：对话框挂它名下会跟着沉底（弹了也看
            # 不见）——无父对话框独立居中置前
            path = filedialog.askdirectory(parent=None, title="选择目录")
        except Exception as e:
            return {"error": _err(e)}
        return {"path": os.path.normpath(path) if path else ""}

    def _pickfile_web(self):
        """/pickdir kind=file：原生文件选择对话框（如 Cubase 程序）。"""
        try:
            path = filedialog.askopenfilename(parent=None, title="选择程序")
        except Exception as e:
            return {"error": _err(e)}
        return {"path": os.path.normpath(path) if path else ""}

    def _settings_get_web(self):
        """设置页数据：当前生效值 + 可选列表（显示器/网卡/在线端口）。"""
        cfg = _load_config()
        obs = cfg.get("obs") or {}
        web = self._web_config_payload()
        # 服务网卡候选带 {name, ip}：前端显示名、提交 IP（后端 lan_ip 存的
        # 是 IP，只报名永远配不上）；排除环回——_rebuild_lan 不认它。
        # lan_ips 是 PS 秒级慢操作：只读专职线程 5s 刷新的缓存，不在本
        # （Tk）线程现算（首启缓存未热时给空表，用户展开下拉前必有值）
        adapters = (self._web_status or {}).get("adapters") or []
        # daw_saved=落盘底座（表单 select 显示的）：非法值回落生效底座
        daw_saved = str(cfg.get("daw") or self.daw)
        if daw_saved not in daw_ctrl.FACTS:
            daw_saved = self.daw
        shown = (self.ccfg if daw_saved == self.daw
                 else daw_settings(cfg, daw_saved))
        return {
            "clockHint": self.clock_hint, "vjHint": self.vj_hint,
            "kbHint": self.kb_hint,
            "topMost": self.top_most,
            "exitCloseApps": self.exit_close_apps,
            "launchAppsOnStart": self.launch_apps,
            # daw=落盘值（回填下拉），dawActive=生效值（落盘≠生效时前端
            # 提示重启）；root/exe 顶层键随「落盘底座」走（表单 select 显示
            # 的就是它），dawSettings=两底座各自的记忆（前端切换联动换显）
            "projectsRoot": shown.get("projectsRoot", ""),
            "dawExe": shown.get("dawExe", ""),
            "daw": daw_saved,
            "dawActive": self.daw,
            "dawSettings": {d: {k: daw_settings(cfg, d)[k]
                                for k in ("projectsRoot", "dawExe")}
                            for d in daw_ctrl.FACTS},
            "obs": {"projectorMonitor": obs.get("projectorMonitor", ""),
                    "vjMute": bool(obs.get("vjMute", True)),
                    "videoRoot": obs.get("videoRoot", ""),
                    "mediaInput": obs.get("mediaInput", "")},
            "web": {k: web.get(k) for k in
                    ("enabled", "serverPort", "appPort", "taskerPort",
                     "midiIn", "mode", "ip")},
            "score": _score_payload(self),
            "screens": [n for n, _r in list_screens()],
            "adapters": adapters,
            "ports": [n for _i, n in mb.in_devices()],
            "webStatus": dict(self._web_status),
        }

    def _apply_obs_web(self, vid, media, mon, mute):
        """OBS 设置热应用（后台线程执行；vid/media/mon/mute 为 None=该键
        不在场不动）。VJ 显示位置从「无」变为投屏且「启动时自动打开被控
        软件」开着时，OBS 未运行则拉起——连接循环连上后 on_connected 会
        按新位置恢复投影，此处无需（也无法，ws 未连）立即 apply_projector。"""
        ctl = self.ctl
        if ctl is None:
            return
        # 用户在设置页保存时刻的触发快照：retire_names/换切是慢 IO，
        # 之后才取会漏掉往返期间完成的新 VJ 触发（默认会盖掉它）
        sync0 = getattr(self, "sync", None)
        t_mark = (getattr(sync0, "_last_note", 0.0)
                  if sync0 is not None else 0.0)
        with self._obs_apply_lock:
            if mute is not None:
                ctl.cfg["vjMute"] = mute
            if vid is not None:      # 空串=显式清空（与 mediaInput 同口径）
                ctl.cfg["videoRoot"] = vid
            if media is not None:
                old = str(ctl.cfg.get("mediaInput") or "")
                ctl.cfg["mediaInput"] = media
                if old and old != media:
                    # 改名：删旧 A/B 源对（含场景项），防孤儿源叠画；删除
                    # 后就地补建新名源对（见 retire_names）。未连接=跳过
                    # （重连校准只建不删，孤儿待下次改名清理）
                    if ctl.retire_names(old):
                        sync = getattr(self, "sync", None)
                        if sync is not None:
                            # 旧源已删、新源空文件=画面归黑：状态面同步
                            # 收敛，不得滞留 playing（复审 retire 缺口）。
                            # 非显式黑场：之后配置默认仍可补屏（规则1）
                            sync.converge_stopped()
                        # 改名后新 D 源为空：有默认就按规则 1 立即补屏
                        # （不能等下一次回零/触发；演出中保存改名即黑屏）
                        target = mb.default_target(ctl.cfg)
                        if target and sync is not None \
                                and not sync.blackout_active():
                            if time.time() - getattr(
                                    sync, "_last_pulse", 0.0) \
                                    >= mb.CLOCK_TIMEOUT:
                                sync.mark_entry_end()   # 停走带补背景
                            res = self._show_default_play(
                                target, mark=t_mark)
                            if res:
                                self.q.put("媒体源已改名，默认 VJ 已上屏")
                            elif res is not None and ctl.last_error:
                                self.q.put("媒体源改名后默认 VJ 上屏失败：%s"
                                           % ctl.last_error)
            mon_prev = None
            if mon is not None:
                mon_prev = ctl.cfg.get("projectorMonitor", "") or ""
                ctl.cfg["projectorMonitor"] = mon
                # 位置变化改变「允许自动拉起」的判定，即时重算生效值
                ctl.cfg["autoStart"] = self._obs_autostart_effective()
            if mute is not None and ctl.is_connected() \
                    and not ctl.apply_mute():
                self.q.put("VJ静音未生效：%s" % ctl.last_error)
            if mon is None:
                return
            if not mon:              # 显式改「无」：停投屏（关闭投影窗）
                ctl.close_projector()
                return
            fresh = False
            if mon and not mon_prev and self.launch_apps \
                    and not find_processes_by_prefix("obs64"):
                try:                 # 冷启动 OBS 并等端口就绪（≤30s）
                    fresh = ctl.ensure_obs_running()
                except Exception as e:
                    self.q.put("OBS 自动拉起失败：%s" % _err(e))
            if fresh:
                return               # 投影恢复交给 on_connected（ws 连上后）
            if not ctl.apply_projector():
                self.q.put("VJ显示位置未生效：%s" % ctl.last_error)
            # 配置了显示器=保持投影（仅显式改「无」才关，上方分支已覆盖）；
            # 此处不得 close——否则保存任意 VJ 配置都会打灭投影

    def _set_video_mode(self, note, mode):
        """VJ 槽位三态（Tk 线程执行，/vjloop 端点经 _run_on_app 投递）：
        off=播一遍停 / loop=循环 / default=默认回落。default 全局单值：设即
        顶掉旧默认槽位；与同槽 loop 互斥（不变量在写入点强制；两标记并存
        的手改配置运行期表现为纯循环——永不 ENDED、回落不触发，下次写入
        自愈）。改运行时 cfg（琴键触发热路径即时读）→ obs 段单键合并落盘
        （不整段替换，防洗掉 host/port 等）→ 在播槽位循环热应用（OBS 网络
        动作走工作线程，不占主线程——与 panic/settings 同纪律）。None=成功
        （_run_on_app 约定），str=错误文案。"""
        if self.ctl is None:
            return "OBS 控制器未就绪"
        if mode not in ("off", "loop", "default"):
            return "mode 应为 off/loop/default"
        old_loops = dict(self.ctl.cfg.get("videoLoops") or {})
        old_default = str(self.ctl.cfg.get("videoDefault") or "")
        loops = dict(old_loops)
        cur_default = old_default
        n = str(note - 71)
        if mode == "loop":
            loops[n] = True
        else:
            loops.pop(n, None)
        new_default = n if mode == "default" else (
            "" if cur_default == n else cur_default)
        self.ctl.cfg["videoLoops"] = loops
        self.ctl.cfg["videoDefault"] = new_default
        try:
            cfg = _load_config()
            obs = cfg.get("obs") or {}
            obs["videoLoops"] = loops
            obs["videoDefault"] = new_default
            cfg["obs"] = obs
            _save_config(cfg)
        except (ValueError, OSError, RuntimeError) as e:
            # 落盘失败回滚运行时 cfg：不回滚则热路径已生效而 HTTP 400 让
            # 前端回滚——运行时/磁盘/前端三方分叉，重启后又回退（审计
            # A-P2-1）；捕获面与 _persist_config 同口径（复审 R4）
            self.ctl.cfg["videoLoops"] = old_loops
            self.ctl.cfg["videoDefault"] = old_default
            self.q.put("VJ 模式保存失败：%s" % e)
            return "保存失败：%s" % e
        # 改档代际：每次调用都递增（含 default/目标槽位已不在播的情况）——
        # 此前发出的 set_looping 线程必须被这次改档作废
        self._vj_mode_seq = getattr(self, "_vj_mode_seq", 0) + 1
        seq = self._vj_mode_seq
        cur = getattr(self.sync, "current_video", None) \
            if self.sync is not None else None
        if cur and self.sync.video_state in ("playing", "paused"):
            m = re.match(r"(\d+)", os.path.basename(str(cur)))
            if m and str(int(m.group(1))) == n:
                ctl = self.ctl
                if mode != "default" and self.sync is not None:
                    # 在播槽位被改离默认档=回落态终结：不清 _fallback_active
                    # 则旗标悬置，poll 误豁免走带暂停+新默认的 ENDED 看守
                    # 被拦死（审计 A-P1-1）。只清旗标不动三态——paused 槽位
                    # 被覆写成 playing 会冻死热开循环的复活路径（复审 R1）
                    self.sync.fallback_end()
                if mode != "default":
                    gen0 = getattr(ctl, "_media_gen", None)
                    expect = (ctl.active_source_name()
                              if hasattr(ctl, "active_source_name") else None)

                    def _apply():
                        # 锁内双重校验：代际（后发档位赢）+ 媒体代际 +
                        # 在屏源名（期间换屏/默认上屏就不再写错源）
                        if not ctl.set_looping(
                                mode == "loop",
                                guard=lambda: seq == getattr(
                                    self, "_vj_mode_seq", 0)
                                and getattr(ctl, "_media_gen", None) == gen0,
                                expect_active=expect):
                            self.q.put("循环热应用未生效：%s" % ctl.last_error)
                    threading.Thread(target=_apply, daemon=True).start()
        if old_default != new_default:
            mark = (getattr(self.sync, "_last_note", 0.0)
                    if self.sync is not None else None)
            self._apply_default_change(cur, mark)
        return None

    def _apply_default_change(self, cur, mark=None):
        """默认槽位变更的落点（规则 1/7/8）：在播旧默认→热切新默认；
        空屏且非显式黑场→立即补默认；其余→刷新默认源 D 的常驻预载。
        mark=用户改档时刻的 _last_note 快照（后台装载/改名往返期间的新
        触发不得被默认上屏盖掉）。"""
        ctl, sync = self.ctl, self.sync
        if ctl is None:
            return
        target = mb.default_target(ctl.cfg)

        def work():
            if target and sync is not None \
                    and getattr(sync, "_fallback_active", False) \
                    and not ctl.default_for(cur):
                # 强显保持随默认热切继承（停走带时新默认不被 poll 冻帧）
                res = self._show_default_play(
                    target, mark=mark,
                    forced=getattr(sync, "_forced", False))
                if res:
                    self.q.put("默认 VJ 已切换")
                elif res is not None:
                    self.q.put("默认 VJ 切换失败：%s" % ctl.last_error)
            elif target and sync is not None and not sync.blackout_active() \
                    and sync.video_state == "stopped":
                if time.time() - getattr(sync, "_last_pulse", 0.0) \
                        >= mb.CLOCK_TIMEOUT:
                    sync.mark_entry_end()   # 走带停着补背景：断流不暂停
                res = self._show_default_play(
                    target, mark=mark,
                    forced=getattr(sync, "_forced", False))
                if res:
                    self.q.put("默认 VJ 已上屏")
                elif res is not None:
                    self.q.put("默认 VJ 上屏失败：%s" % ctl.last_error)
            elif not ctl.refresh_default():
                self.q.put("默认 VJ 预载失败：%s" % ctl.last_error)

        threading.Thread(target=work, daemon=True).start()

    def _settings_apply_web(self, p):
        """设置页保存：
        热应用链（端口/工程库/OBS/遥控/持久化），取值来自 payload。
        在场检测：payload 缺席的键既不动内存也不落盘——VJ 页只发 obs
        节、设置页发全量，缺席按 False/空处理曾把四端口/行为开关/遥控
        服务跨页静默清空（互 wipe）。"""
        def hint(k):               # 端口名：None=不在场，""=停用（「无」）
            if k not in p:
                return None
            v = str(p.get(k) or "")
            return "" if v == "无" else v

        vj, kb, ck = hint("vjHint"), hint("kbHint"), hint("clockHint")
        obs_in = p.get("obs")
        obs_in = obs_in if isinstance(obs_in, dict) else {}
        mon = (None if "projectorMonitor" not in obs_in else
               "" if str(obs_in.get("projectorMonitor") or "") in ("无",)
               else str(obs_in.get("projectorMonitor") or ""))
        mute = bool(obs_in["vjMute"]) if "vjMute" in obs_in else None
        vid = (str(obs_in.get("videoRoot") or "")
               if "videoRoot" in obs_in else None)
        media = (str(obs_in.get("mediaInput") or "")
                 if "mediaInput" in obs_in else None)

        def pint(src, k, d):
            try:
                v = int(str(src.get(k, d)).strip())
                assert v > 0
                return v
            except (ValueError, AssertionError):
                return d

        web_in = p.get("web")
        web_in = web_in if isinstance(web_in, dict) else {}
        web_fields = {}
        if "enabled" in web_in:
            web_fields["enabled"] = bool(web_in["enabled"])
        if "serverPort" in web_in:
            web_fields["serverPort"] = pint(web_in, "serverPort", 8765)
        if "appPort" in web_in:
            web_fields["appPort"] = pint(web_in, "appPort", 8767)
        if "taskerPort" in web_in:
            web_fields["taskerPort"] = pint(web_in, "taskerPort", 8766)
        if "midiIn" in web_in:
            web_fields["midiIn"] = str(web_in.get("midiIn") or "")
        if "mode" in web_in:
            web_fields["mode"] = web_in.get("mode")
        if "ip" in web_in:
            web_fields["ip"] = str(web_in.get("ip") or "")
        if "authToken" in web_in:
            web_fields["authToken"] = str(web_in.get("authToken") or "")
        if "hosts" in web_in:
            web_fields["hosts"] = [str(h) for h in web_in.get("hosts") or []]
        web_changed = any(self.web_cfg.get(k) != v
                          for k, v in web_fields.items())
        # 端口互异：Windows SO_REUSEADDR 允许对活动端口二次 bind（两服务
        # 随机接客、无报错），保存时就地拒绝
        srv_p = web_fields.get("serverPort", self.web_cfg.get("serverPort"))
        app_p = web_fields.get("appPort", self.web_cfg.get("appPort"))
        if srv_p and app_p and srv_p == app_p:
            return "网页端口与 APP 端口不能相同"
        # 谱面服务器：缺席键不动；启用态先校验，不合法就地拒绝不落盘。
        # 校验必须先于任何运行时写入：此前排在 web_cfg.update 之后，驳回
        # 时内存已脏——改好 URL 再存 web_changed 变 false，_apply_web 不跑
        # （落盘新端口/翻谱口但运行态仍旧）；点遥控启用钮更会把被驳回的
        # web 配置直接热应用并落盘
        score_fields = None
        score_in = p.get("score")
        score_in = score_in if isinstance(score_in, dict) else {}
        if "enabled" in score_in:
            score_fields = {
                "enabled": bool(score_in["enabled"]),
                "url": str(score_in.get("url") or "").strip(),
                "token": str(score_in.get("token") or ""),
                # 音符/小节做值域钳位：空白表单 Number("")=0 会落成
                # note 0（任何工程都不会发）或 bars 0（到手就进歌）
                "note": max(0, min(127, score_server.cfg_int(
                    score_in.get("note"), 50))),
                "bars": max(0, min(8, score_server.cfg_int(
                    score_in.get("bars"), 2))),
            }
            if score_fields["enabled"]:
                try:
                    score_server.parse_url(score_fields["url"])
                except ValueError as e:
                    return "谱面服务器地址无效：%s" % e
                ss = getattr(self, "score_server", None)
                reserved = (ss.reserved if ss is not None
                            else score_server.TURN_NOTES)
                if score_fields["note"] in reserved:
                    return ("启动音符 %d 与翻谱音符冲突"
                            % score_fields["note"])
                # 启动音符经翻谱口到达：端口为空=启用即静默失听，保存时
                # 就地拒绝（设置页把「翻谱端口」清成「无」的场景）
                midi_in = str(web_fields.get(
                    "midiIn", self.web_cfg.get("midiIn")) or "").strip()
                if not midi_in:
                    return ("启用谱面服务器需要选择翻谱端口："
                            "在「移动端遥控」卡选「翻谱端口」")
        old_web_cfg = dict(self.web_cfg)   # 落盘失败回滚用
        self.web_cfg.update(web_fields)
        if "topMost" in p:      # 只落盘：置顶由演出模式 js_api 承担
            self.top_most = bool(p["topMost"])
        if "exitCloseApps" in p:
            self.exit_close_apps = bool(p["exitCloseApps"])
        if "launchAppsOnStart" in p:
            self.launch_apps = bool(p["launchAppsOnStart"])
            if self.ctl is not None:   # 总闸变化：OBS 拉起生效值即时重算
                self.ctl.cfg["autoStart"] = self._obs_autostart_effective()

        if obs_in and self.ctl is not None:
            threading.Thread(target=self._apply_obs_web,
                             args=(vid, media, mon, mute),
                             daemon=True).start()
        # 路径归属底座=payload 所选底座（合法时），否则当前生效底座；
        # 归属≠生效底座（切换保存）时只落盘不动运行态——ccfg/重扫属生效底座
        daw_new = str(p.get("daw") or "") if "daw" in p else ""
        if daw_new not in daw_ctrl.FACTS:
            daw_new = ""
        target = daw_new or self.daw
        proj = str(p.get("projectsRoot") or "") if "projectsRoot" in p else ""
        if proj:
            proj = os.path.normpath(proj)   # 手输「/」落库前归一（同 pickdir）
        rescan = (bool(proj) and target == self.daw
                  and proj != self.ccfg.get("projectsRoot"))
        if proj and target == self.daw:
            self.ccfg["projectsRoot"] = proj
        if rescan:
            self.q.put("工程库已变更，后台重扫…")
            threading.Thread(target=self._load_songs, daemon=True).start()
        ports_changed = any(v is not None and v != cur for v, cur in
                            ((vj, self.vj_hint), (kb, self.kb_hint),
                             (ck, self.clock_hint)))
        self._clock_changed = ck is not None and ck != self.clock_hint
        if vj is not None:
            self.vj_hint = vj
        if kb is not None:
            self.kb_hint = kb
        if ck is not None:
            self.clock_hint = ck
        try:
            cfg = _load_config()
            flags = {}
            if "topMost" in p:
                flags["topMost"] = self.top_most
            if "exitCloseApps" in p:
                flags["exitCloseApps"] = self.exit_close_apps
            if "launchAppsOnStart" in p:
                flags["launchAppsOnStart"] = self.launch_apps
            if vj is not None:
                flags["vjPortHint"] = vj
            if kb is not None:
                flags["kbPortHint"] = kb
            if ck is not None:
                flags["clockPortHint"] = ck
            cfg.update(flags)
            if obs_in:
                obs = cfg.get("obs") or {}
                if vid is not None:      # 空串=显式清空（与 mediaInput 同口径）
                    obs["videoRoot"] = vid
                if mon is not None:
                    obs["projectorMonitor"] = mon
                if mute is not None:
                    obs["vjMute"] = mute
                if media is not None:
                    obs["mediaInput"] = media
                # 密码落盘前升级为 DPAPI 密文（旧明文/未加密自动迁移）
                if obs.get("password") and \
                        not str(obs["password"]).startswith(_DPAPI_PREFIX):
                    obs["password"] = _dpapi_protect(str(obs["password"]))
                cfg["obs"] = obs
            # dawSettings 按底座子段落盘：root/exe 落入 target（表单所显
            # 底座）；旧平铺键收编进活跃底座子段后清除，段重构为纯子段
            old_ds = cfg.get("dawSettings") or {}
            new_ds = {}
            for d in daw_ctrl.FACTS:
                sub = old_ds.get(d)
                if not isinstance(sub, dict):
                    # 平铺键只迁给服役底座（cfg.daw 落盘值）与运行底座——
                    # 待重启态（两者不同）部分载荷保存不丢平铺段
                    sub = (daw_settings(cfg, d)
                           if d in (self.daw, str(cfg.get("daw") or self.daw))
                           else None)
                if d == target:
                    sub = dict(sub or {})
                    if proj:
                        sub["projectsRoot"] = proj
                    if "dawExe" in p and p.get("dawExe"):
                        sub["dawExe"] = os.path.normpath(str(p["dawExe"]))
                if sub:
                    new_ds[d] = sub
            cfg["dawSettings"] = new_ds
            # 底座切换：只落盘（重启生效），内存 facts/ctrl/MMC 口/素材库
            # 一律不动——热切换要重挂整条链，不值
            if daw_new:
                cfg["daw"] = daw_new
            if web_fields:
                cfg["webRemote"] = self._web_config_payload(**web_fields)
            if score_fields is not None:      # 整段替换：来源=表单全量
                cfg["scoreServer"] = dict(score_fields)
            _save_config(cfg)
        except (ValueError, OSError) as e:
            # 回滚运行时 web 配置：否则用同一表单重试时 web_changed 已为
            # false，_apply_web 不再跑——磁盘/表单是新端口，运行时仍旧口
            # （score-only 下 sync_midi 继续开旧口，新口永远不出声）
            self.web_cfg.clear()
            self.web_cfg.update(old_web_cfg)
            self.q.put("配置保存失败：%s" % e)
            return "配置保存失败：%s" % e
        if ports_changed:
            self._apply_ports()
        if web_changed:
            self._apply_web()
        if score_fields is not None:
            self._apply_score()
        self.q.put("设置已保存")
        return None

    def _apply_score(self):
        """谱面服务器热应用：改配置即生效（端口名/开关无需重启）。启用
        且当前有已装载曲目时补一次预载，对端不必等下一首切歌才拿到歌名。"""
        ss = getattr(self, "score_server", None)
        if ss is None:
            self.q.put("谱面服务器模块未就绪：重启程序后生效")
            return
        try:
            ss.apply(_load_config().get("scoreServer"))
        except Exception as e:      # 手改坏配置：不炸设置保存
            self.q.put("谱面服务器应用失败：%s" % _err(e))
            return
        # 谱面服务器的启动音符经翻谱口到达：开关/地址热应用后同步 MIDI 口
        # （遥控关着时也要为它单独监听；遥控开着而刚启用则补开口）
        web = getattr(self, "web", None)
        if web is not None:
            threading.Thread(target=web.sync_midi, daemon=True).start()
        if not ss.active:
            return
        cur = self.cur
        if cur is not None and 0 <= cur < len(self.pl_keys):
            e = self._resolve_entry(self.pl_keys[cur])
            if e is not None:
                ss.preload(_score_name(e))

    def _score_cue_name(self):
        """cue 即时名（启动音符命中时由翻谱口回调线程调用，只做记账级读）：
        启动音符按演出惯例画在目标段区间内（段起点提前出声若干小节，
        音符提前出声两小节），音符位置本身就是意图——**位置落在哪个段区
        间内，即将进入的就是那个段**。注册名是预测（手开多段工程停在任意
        段/拖回他段段头都会过期），信号时刻一律以反查为准。位置未知/不在
        任何段内（空档/越界/音符画错）→ None=回落注册名。按已装载工程
        （cur_song_path）反查而非指针——指针与装载可去同步。"""
        pos = self.mtc.position() if self.mtc is not None else None
        if pos is None or self.cur_song_path is None:
            return None
        lib_key = None
        for key, s in self.by_key.items():
            if s["path"] == self.cur_song_path:
                lib_key = key
                break
        if lib_key is None:
            return None
        for k in self.pl_keys:
            e = self._resolve_entry(k)
            if e is not None and e["lib_key"] == lib_key \
                    and e["point"] is not None \
                    and points.contains(e["point"], pos):
                return _score_name(e)
        return None

    def _pedal_get_web(self):
        p = self.pedal
        return {"deviceHint": self.pedal_device_hint,
                "hint": self.pedal_hint,
                "binds": self.pedal_binds, "hid": self.pedal_hid,
                "gestures": self.pedal_gestures,
                "intercept": self.pedal_intercept,
                "doubleWindow": self.pedal_double,
                "longPress": self.pedal_long,
                "remoteEnabled": self.pedal_remote_enabled,
                "connected": bool(getattr(p, "connected", False)),
                "hidActive": bool(getattr(p, "hid_active", False)),
                "deviceOnline": (p.device_online() if p is not None
                                 else False),
                "muted": bool(getattr(p, "muted", False))}

    def _pedal_devices_web(self):
        """在线键盘类设备 [(身份子串, 展示名)]（Raw Input 枚举）。已选设备
        不在场时补幽灵项（友好名查注册表，回来自动接上）。"""
        devs = pedal.pedal_list_devices_safe()
        cur = self.pedal_device_hint
        if cur and cur not in {h for h, _n in devs}:
            devs = list(devs) + [(cur, pedal.device_display(cur))]
        return {"devices": devs}

    def _pedal_learn_start_web(self, action):
        """web 学习启动：Learner 构造（逐口 midiInOpen，被占用的 BLE 口
        实测卡 3 秒）放后台线程，主线程只做瞬时状态翻转——武装时刻回主
        线程挂载（deadline 从武装起算，输入可读与「剩 X 秒」显示同步）。
        页面静音须已开（进页置位，静音已让出 MIDI 口给学习器）。"""
        if action not in dict(pedal.ACTIONS):
            return "未知动作"
        self._pedal_learn_cancel_web()
        self._pedal_learn_gen += 1
        gen = self._pedal_learn_gen
        self._pedal_learn_starting = True
        self._pedal_learn_start_err = None
        self._pedal_learn_start_t = time.time()
        threading.Thread(target=self._pedal_learn_build_web,
                         args=(gen, action), daemon=True,
                         name="pedal-learn-start").start()
        return None

    def _pedal_learn_build_web(self, gen, action):
        """后台构造学习器（winmm 开口阻塞数秒不碰 Tk），结果回主线程
        挂载或按世代作废就地关闭。"""
        try:
            learner = pedal.Learner(
                self.pedal_hint, self.pedal_device_hint, self.pedal.bridge,
                double_window=self.pedal_double,
                long_press=self.pedal_long,
                kb_ports=tuple(
                    (rt.cfg["inHint"], kbd_auto.in_dev(rt.cfg))
                    for rt in self.insts.values() if rt.cfg.get("inHint")))
        except BaseException as e:
            learner = None
            self._pedal_learn_err_raw = _err(e)   # 真实根因带出（原固定文案抹掉）
        self.calls.put(
            lambda: self._pedal_learn_arm_web(gen, action, learner))

    def _pedal_learn_arm_web(self, gen, action, learner):
        if gen != self._pedal_learn_gen:
            if learner is not None:
                learner.close()     # 启动途中被取消：构造结果就地关闭
            return
        self._pedal_learn_starting = False
        if learner is None:
            self._pedal_learn_start_err = "学习启动失败：%s" % (
                getattr(self, "_pedal_learn_err_raw", "") or "口被占用？")
            return
        self._pedal_learner = (action, learner,
                               time.time() + pedal.LEARN_TIMEOUT)

    def _pedal_learn_cancel_web(self):
        """取消学习：关学习器 + 桥配置回灌（保持页面静音，离页才恢复）。
        在途的后台构造按世代一并作废（完成回调就地关闭）。"""
        self._pedal_learn_gen += 1
        self._pedal_learn_starting = False
        self._pedal_learn_start_err = None
        tup = getattr(self, "_pedal_learner", None)
        if tup is None:
            return
        tup[1].close()
        self._pedal_learner = None
        if self.pedal is not None:
            self.pedal.apply(self.pedal_hint, self.pedal_binds,
                             self.pedal_hid, self.pedal_device_hint,
                             self.pedal_intercept, self.pedal_gestures,
                             self.pedal_double, self.pedal_long)

    def _pedal_learn_poll_web(self):
        """web 学习轮询（镜像 _tick_once 学习分支）：分类/改绑迁移/应用/落盘
        在 Tk 线程一次完成，回前端展示包。"""
        tup = getattr(self, "_pedal_learner", None)
        if tup is None:
            if getattr(self, "_pedal_learn_starting", False):
                if time.time() - self._pedal_learn_start_t > 15.0:
                    # winmm 开口卡死防护（实测被占 BLE 口 3 秒超时，15 秒
                    # 必死）：作废在途构造，按启动失败收口
                    self._pedal_learn_cancel_web()
                    return {"active": False, "done": True,
                            "error": "学习启动超时（输入口无响应）"}
                return {"active": True, "starting": True}
            err = getattr(self, "_pedal_learn_start_err", None)
            if err:
                self._pedal_learn_start_err = None
                return {"active": False, "done": True, "error": err}
            return {"active": False}
        action, learner, deadline = tup
        res = learner.result()
        if res is not None:
            kind, dev, code, gesture = res
            learner.close()
            self._pedal_learner = None
            # 改绑身份=(码, 手势)：同键同手势只能属一个动作（自旧动作摘除）
            moved = []
            if kind == "hid":
                moved = [a for a, v in self.pedal_hid.items()
                         if v == code and a != action
                         and self.pedal_gestures.get(a, "single") == gesture]
                for a in moved:
                    del self.pedal_hid[a]
                    if self.pedal_binds.get(a) is None:
                        self.pedal_gestures.pop(a, None)
                self.pedal_hid[action] = code
                label = "按键「%s」%s" % (dev, pedal._GNAME.get(gesture, ""))
            else:
                self.pedal_hint = dev
                moved = [a for a, v in self.pedal_binds.items()
                         if v == code and a != action
                         and self.pedal_gestures.get(a, "single") == gesture]
                for a in moved:
                    del self.pedal_binds[a]
                    if self.pedal_hid.get(a) is None:
                        self.pedal_gestures.pop(a, None)
                self.pedal_binds[action] = code
                label = "%s 的 CC %d%s" % (dev, code,
                                           pedal._GNAME.get(gesture, ""))
            self.pedal_gestures[action] = gesture
            if moved:
                label += "（自「%s」改绑）" % "、".join(
                    dict(pedal.ACTIONS)[a] for a in moved)
            self._pedal_apply_web({})       # 应用当前态并落盘
            return {"active": False, "done": True,
                    "result": {"action": action, "gesture": gesture,
                               "label": label}}
        if time.time() > deadline:
            self._pedal_learn_cancel_web()
            return {"active": False, "done": True, "error": (
                "学习超时：所选设备没发按键（踏板连接/模式请检查）"
                if self.pedal_device_hint
                else "学习超时：未选输入设备，没等到 MIDI CC")}
        return {"active": True, "remain": max(0.0, deadline - time.time())}

    def _pedal_mute_web(self, on):
        """页面存活期静音（进页 on / 离页 off）。
        off 先收学习会话再恢复——学习者占着候选 MIDI 口，不关则踩钉哑到
        下次进页。"""
        p = self.pedal
        if p is None:
            return None
        if on:
            self._pedal_learn_cancel_web()
            p.mute()
        else:
            self._pedal_learn_cancel_web()
            p.unmute()
            p.try_open()
        return None

    def _pedal_apply_web(self, p):
        gest = p.get("gestures")
        if gest:
            if not isinstance(gest, dict) or not all(
                    k in dict(pedal.ACTIONS) and v in pedal.GESTURES
                    for k, v in gest.items()):
                return "手势载荷非法（动作或手势名不认识）"
        for field, lo, hi in (("binds", 0, 127), ("hid", 1, 0xFF)):
            vals = p.get(field)
            if vals is None:
                continue
            if not isinstance(vals, dict) or not all(
                    k in dict(pedal.ACTIONS) and isinstance(v, int)
                    and not isinstance(v, bool) and lo <= v <= hi
                    for k, v in vals.items()):
                return "%s 载荷非法" % ("绑定（CC 0-127）" if field == "binds"
                                       else "按键绑定（VK 码）")
        self.pedal_hint = str(p.get("hint") or self.pedal_hint)
        self.pedal_device_hint = str(p.get("deviceHint")
                                     if p.get("deviceHint") is not None
                                     else self.pedal_device_hint)
        # 在场检测：清空最后一个绑定要能落下去（`or` 回退旧值会让末位
        # 清除静默失败、gestures 残条目永存）；null 与缺席同义（显式
        # JSON null 不得把整表写成 None）
        if p.get("binds") is not None:
            self.pedal_binds = p["binds"]
        if p.get("hid") is not None:
            self.pedal_hid = p["hid"]
        if p.get("gestures") is not None:
            self.pedal_gestures = p["gestures"] or {}
        self.pedal_intercept = bool(p.get("intercept", self.pedal_intercept))
        try:
            # 运行期夹取（与 load_gestures 同区间）：API 直写超界值不再
            # 带着哑窗口撑到重启
            self.pedal_double = min(1.0, max(
                0.12, float(p.get("doubleWindow", self.pedal_double))))
            self.pedal_long = min(2.0, max(
                0.15, float(p.get("longPress", self.pedal_long))))
        except (TypeError, ValueError):
            pass
        self.pedal_remote_enabled = bool(p.get("remoteEnabled",
                                               self.pedal_remote_enabled))
        self.pedal.apply(self.pedal_hint, self.pedal_binds, self.pedal_hid,
                         self.pedal_device_hint, self.pedal_intercept,
                         self.pedal_gestures, self.pedal_double,
                         self.pedal_long)
        self.pedal.try_open()
        # 键名对齐启动加载器（load_binding/load_hid/load_device_cfg）与
        # deviceHint=MIDI 口名、hidDeviceHint=设备身份
        self._persist_config(
            pedal={"deviceHint": self.pedal_hint,
                   "bindings": self.pedal_binds,
                   "hidBindings": self.pedal_hid,
                   "hidDeviceHint": self.pedal_device_hint,
                   "intercept": self.pedal_intercept,
                   "gestures": self.pedal_gestures,
                   "doubleWindow": self.pedal_double,
                   "longPress": self.pedal_long,
                   "remoteEnabled": self.pedal_remote_enabled})
        return None

    def _kbd_song_key(self):
        """当前装载映射的条目 key（cur_song_path 反查 + 装载粒度：定位点
        模式下返回 pt key；未装载/游离=None）。"""
        if not self.cur_song_path:
            return None
        for k, s in self.by_key.items():
            if s["path"] == self.cur_song_path:
                return points.pt_key(k, self.cur_point_id) \
                    if self.cur_point_id is not None else k
        return None

    def _kbd_edit_target(self, song_key):
        """槽位编辑目标解析（库 key 或 pt key）→ (path, 定位点id|None,
        显示名)；条目不存活返回 None。"""
        if points.parse_pt_key(song_key):
            e = self._resolve_entry(song_key)
            if e is None:
                return None
            return e["path"], e["point"]["id"], e["display"]
        song = self.by_key.get(song_key)
        if song is None:
            return None
        return song["path"], None, song["name"]

    def _inst_defs(self):
        """前端渲染契约（乐器插件声明 → JSON 安全形状）。"""
        return instruments.public_defs(self.plugins)

    def _desc_slot(self, plugin, slot):
        """热路径（/kbd 面板、录制轮询）的 describe 护栏：坏插件抛异常
        不得砖面板（异常经 _run_on_app 变 400，前端静默卡「装载中」）。
        回落 InstrumentBase 同款默认文案；每件告警一次。"""
        try:
            return plugin.describe(slot)
        except Exception as e:
            warned = getattr(self, "_desc_warned", None)
            if warned is None:
                warned = self._desc_warned = set()
            key = type(plugin).__name__
            if key not in warned:
                warned.add(key)
                self.q.put("音色描述异常（该乐器将显示默认文案）：%s: %s"
                           % (type(e).__name__, e))
            if not slot:
                return "未设置"
            pc = slot.get("pc", 0) if isinstance(slot, dict) else 0
            return "PC #%d" % (pc + 1) if isinstance(pc, int) else "未设置"

    def _kbd_get_web(self, song_key=None):
        """/kbd 数据面：乐器清单（前端渲染契约）+ live 态（移调/计数）+
        槽位人话描述 + 最近一次切换结果。无 song_key 时另附端口候选/命中态
        与曲目清单（乐器页用）；给定 song_key=详情视图（瘦身，端口枚举与
        曲目清单都不查），返回该曲映射（后台装载，首答 loading）。"""
        loaded = self._kbd_song_key()
        insts = {}
        for pid, rt in self.insts.items():
            insts[pid] = {"in": rt.cfg.get("inHint", ""),
                          "out": rt.cfg.get("outHint", ""),
                          "inDev": kbd_auto.in_dev(rt.cfg),
                          "outDev": rt.cfg.get("dev", 0),
                          "shift": rt.shift,
                          "count": len(rt.slots)}
        out = {"defs": self._inst_defs(),
               "insts": insts,
               "pluginErrors": list(self._inst_errors),
               "songKey": loaded}
        # 端口候选（含同名序号）与各口命中态（✔/❌ 与「第N个」）+ 曲目
        # 选择器清单 + 最近切换结果：只有乐器页/总览要。song_key 详情视图
        # 不查端口——winmm/BLE 枚举在 Tk 线程最坏 1s，旧路让编排页每 1.5s
        # 的详情轮询每 3s 陪跑一次枚举（用户实测选曲 1~2s 的冷峰来源）。
        if song_key is None:
            out["songs"] = [
                # 曲目选择器同编排页口径：启用定位点的工程展开为点条目
                #（点的音色映射独立编辑，选裸条目无入口）
                {"key": s["key"], "team": s["team"], "name": s["name"]}
                for s in self._lib_view()]
            out["lastResult"] = self._kb_last
            # 3 秒快照缓存：乐器页 1.5s 轮询不再每拍都在 Tk 线程枚举
            # winmm/BLE 端口（枚举本身快，但别给演出中的主线程加压）
            now = time.monotonic()
            snap = getattr(self, "_kbd_ports_snap", None)
            if snap and now - snap[0] < 3.0:
                out["ports"], out["portStatus"] = snap[1], snap[2]
            else:
                ins = kbd_auto.all_in_devices()
                outs = kbd_auto.all_out_devices()

                def entries(devs):
                    return [{"label": l, "name": n, "dev": k} for l, n, k
                            in kbd_auto.device_entries([n for _, n in devs])]

                def side(devs, hint, dev):
                    hit = kbd_auto.pick_hit(devs, hint, dev)
                    if hit is None:
                        return {"hit": False}
                    pos, total = kbd_auto.name_pos(devs, hit[1], hit[0])
                    return {"hit": True, "name": hit[1], "pos": pos,
                            "total": total}

                out["ports"] = {"in": entries(ins), "out": entries(outs)}
                out["portStatus"] = {
                    pid: {"in": side(ins, rt.cfg.get("inHint", ""),
                                     kbd_auto.in_dev(rt.cfg)),
                          "out": side(outs, rt.cfg.get("outHint", ""),
                                      rt.cfg.get("dev", 0))}
                    for pid, rt in self.insts.items()}
                self._kbd_ports_snap = (now, out["ports"], out["portStatus"])

        def with_desc(slots, plugin):
            return {str(n): dict(v, desc=self._desc_slot(plugin, v))
                    for n, v in (slots or {}).items()}

        def edit_song(key, name, loading, mapping):
            return {"key": key, "name": name, "loading": loading,
                    "slots": {pid: with_desc((mapping or {}).get(pid),
                                             self.insts[pid].plugin)
                              for pid in self.insts}}

        if song_key and song_key != loaded:
            tgt = self._kbd_edit_target(song_key)
            if tgt is None:
                out["editSong"] = {"key": None, "loading": False, "slots": {}}
                return out
            path, ptid, disp = tgt
            if not getattr(self, "_kbd_song_cache", None):
                self._kbd_song_cache = {}
            if song_key in self._kbd_song_cache:
                out["editSong"] = edit_song(song_key, disp, False,
                                            self._kbd_song_cache[song_key])
            else:               # 后台装载（网络盘 IO 不进 Tk 线程）；代际
                out["editSong"] = {"key": song_key, "name": disp,
                                   "loading": True, "slots": {}}
                inflight = getattr(self, "_kbd_inflight", None)
                if inflight is None:
                    self._kbd_inflight = inflight = set()
                if song_key in inflight:
                    return out  # 装载在途：不废旧代际（前端 700ms 自拉若
                                # 每次顶掉 gen，慢盘装载永不收敛）
                inflight.add(song_key)
                gen = getattr(self, "_kbd_cache_gen", None)
                if gen is None:
                    self._kbd_cache_gen = gen = {}
                gen[song_key] = gen.get(song_key, 0) + 1
                gen = self._kbd_cache_gen[song_key]

                def run():
                    try:
                        mapping = self._load_inst_slots(path, ptid)
                    finally:
                        inflight.discard(song_key)   # 抛异常也必须出队：
                        # 滞留即永久 loading（后续请求见在途不起装载）
                    try:
                        if self._kbd_cache_gen.get(song_key) != gen:
                            return    # IO 期间已保存失效：不回写旧数据
                        self._kbd_song_cache[song_key] = mapping
                    except (AttributeError, TypeError):
                        pass      # 期间插件热重载置空了缓存：丢弃旧结果
                threading.Thread(target=run, daemon=True).start()
            return out
        tgt = self._kbd_edit_target(loaded) if loaded else None
        live = {pid: rt.slots for pid, rt in self.insts.items()}
        out["editSong"] = edit_song(loaded, tgt[2] if tgt else None,
                                    False, live)
        return out

    def _kbd_record_web(self, inst, stop=False):
        """录制（琴上捕获）：
        输入口持续跟踪最近一次 BS/PC；stop 关口保留最后捕获值。
        锁内整段执行（含端口打开）：stop 等在途 start 收口后再关，
        与旧 Tk 串行语义一致（见 _KBD_REC_LOCK）。"""
        with _KBD_REC_LOCK:
            cap_old = getattr(self, "_kbd_cap", None)
            if cap_old is not None:
                try:
                    cap_old["port"].close()
                except OSError:
                    pass
            if stop:
                if cap_old is not None:
                    cap_old["closed"] = True
                else:
                    self._kbd_cap = None
                # 录制=用户在真琴面板手切音色：琴上 bank/模式已被外部改动，
                # 对应收发器记账作废（下一触发发全序列，不赌面板终态）
                rt = self.insts.get(cap_old.get("inst")) if cap_old else None
                sw = rt.switcher if rt is not None else None
                if sw is not None and hasattr(sw, "reset"):
                    sw.reset()
                return None
            rt = self.insts.get(inst)
            if rt is None:
                self._kbd_cap = None
                return "未知乐器：%s" % inst
            cfg = rt.cfg
            cap = kbd_auto.SlotCapture()
            try:
                port = kbd_auto.RawMidiIn(cfg["inHint"], cap.feed,
                                          dev=kbd_auto.in_dev(cfg))
            except kbd_auto.PortNotFound as e:
                self._kbd_cap = None
                return str(e)
            self._kbd_cap = {"inst": inst, "cap": cap, "port": port,
                             "closed": False}
            return None

    def _kbd_record_poll_web(self):
        cap = getattr(self, "_kbd_cap", None)
        if cap is None:
            return {"active": False}
        slot = cap["cap"].slot
        rt = self.insts.get(cap["inst"])
        if slot is not None and rt is not None:   # 附人话描述：弹层直读琴显编号
            slot = dict(slot, desc=self._desc_slot(rt.plugin, slot))
        return {"active": not cap["closed"], "inst": cap["inst"],
                "slot": slot}

    def _kbd_apply_web(self, p):
        """乐器端口保存：payload {insts: {id: {in, inDev, out, outDev}}}。
        兼容旧扁平键（junoIn/junoOut/…，热同步 webapp 的过渡窗）。
        落盘一律写插件声明的 configKey（旧版误写 ax 键的 bug 一并根治）。"""
        body = p.get("insts")
        body = body if isinstance(body, dict) else {}
        unknown = [str(pid) for pid in body if pid not in self.insts]
        if unknown:     # 热删后的陈旧客户端：报错胜过静默丢弃并回 200
            return "未知乐器：%s" % "、".join(unknown)
        for pid, rt in self.insts.items():
            f = body.get(pid)
            if not isinstance(f, dict):
                f = {"in": p.get(pid + "In"), "out": p.get(pid + "Out"),
                     "inDev": p.get(pid + "InDev"),
                     "outDev": p.get(pid + "OutDev")}
            if f.get("in") is not None:
                rt.cfg["inHint"] = str(f["in"])
            if f.get("out") is not None:
                rt.cfg["outHint"] = str(f["out"])
            # 同名端口序号（两只同型号盒消歧）：out 行落 dev、in 行落 inDev
            if f.get("inDev") is not None:
                rt.cfg["inDev"] = kbd_auto.norm_dev(f["inDev"])
            if f.get("outDev") is not None:
                rt.cfg["dev"] = kbd_auto.norm_dev(f["outDev"])
        self._persist_config(**{rt.manifest["configKey"]: rt.cfg
                                for rt in self.insts.values()})
        self._apply_ports_kbd(True)
        return None

    def _pickplugin_web(self):
        """/pickdir kind=py：插件导入的文件选择（仅 .py）。"""
        try:
            path = filedialog.askopenfilename(
                parent=None, title="选择乐器插件文件",
                filetypes=[("乐器插件 (.py)", "*.py")])
        except Exception as e:
            return {"error": _err(e)}
        return {"path": os.path.normpath(path) if path else ""}

    def _reload_instruments(self):
        """重扫插件目录并热重建注册表（设置页导入/删除后，主线程）：
        同名乐器保留配置/已装载槽位/移调记账；移除的乐器停收发器；新乐器
        按 config 段建默认状态。新收发器全部建好后才换引用（触发不落空窗），
        旧线程等收尾再放行（在途 SysEx/BLE 最长数秒），避免新旧并发写同一
        输出口。换引用在 _load_lock 内并抬装载代际：在途装载不会落到旧琴。"""
        plugins, errors = instruments.load_plugins()
        # 先按 MANIFEST 序建路由（撞号优先级），再按导入顺序重排展示/运行时
        routes, route_errs = instruments.build_routes(plugins)
        plugins, self._inst_order = instruments.order_by_import(
            plugins, getattr(self, "_inst_order", []))
        cfg = _load_config()
        # 热导入插件声明的遗留别名键立即并入主键（否则值要等下次重启）；
        # 幂等，与启动期同一迁移函数
        _migrate_config_aliases(cfg, plugins)
        old = self.insts
        insts = {}
        for pid, plugin in plugins.items():
            m = instruments.manifest_of(pid, plugin)
            if m is None:
                continue
            prev = old.get(pid)
            if prev is not None:
                icfg = prev.cfg
                for k, v in m["defaults"].items():
                    icfg.setdefault(k, v)   # 插件升级新增的默认键补缺
                icfg["dev"] = kbd_auto.norm_dev(icfg.get("dev"))
            else:
                icfg = _inst_cfg(cfg, m)
            rt = kbd_auto.InstRuntime(plugin, icfg, manifest=m)
            if prev is not None:
                rt.slots = prev.slots
                rt.shift = prev.shift
                rt.shift_ack = prev.shift_ack
                rt.shift_at = prev.shift_at
            else:
                # 热导入的新件必须接上当前曲已有映射：否则 live 槽位为空，
                # 前端以空快照录一个槽会整段覆盖盘上旧映射（数据破坏）。
                cur = getattr(self, "cur_song_path", None)
                if cur:
                    rt.slots = kbd_auto.load_slots(
                        cur, m["slotKey"],
                        point_id=getattr(self, "cur_point_id", None),
                        legacy=m.get("legacyNotes") or frozenset())
            try:    # 先建好再换引用：换完即时可发，无「收发器未就绪」空窗
                rt.switcher = kbd_auto.ToneSwitcher(
                    rt.plugin, rt.cfg, self.q.put,
                    on_result=self._on_kb_result)
            except Exception as e:
                self.q.put("%s 音色收发器未启动：%s" % (rt.name, _err(e)))
            insts[pid] = rt
        for rt in old.values():     # 旧线程先停并等收尾，再放新线程上场
            if rt.switcher is not None:
                try:
                    rt.switcher.stop(wait=True)
                except Exception:
                    pass
        with self._load_lock:
            self.insts = insts
            self.plugins = plugins
            self._inst_routes = routes
            self._load_gen = getattr(self, "_load_gen", 0) + 1
            self._kbd_cache_gen = {}
        self._inst_errors = list(errors) + list(route_errs)
        persist = getattr(self, "_persist_config", None)
        if persist is not None:     # 导入序列跨重启保持（测试桩可缺）
            persist(instrumentOrder=list(self._inst_order))
        self._kbd_ports_snap = None
        self._kbd_song_cache = None
        self._kb_warned, self._pre_warned = set(), set()
        self._desc_warned = set()
        self.q.put("乐器插件已重新装载：%d 件%s"
                   % (len(insts),
                      "，%d 条错误见乐器页" % len(self._inst_errors)
                      if self._inst_errors else ""))
        return None

    def _plugin_import_web(self, src):
        """导入插件文件到插件目录并热重载（主线程）。同名不覆盖；坏插件
        回滚（删文件+再重载）并返回装载错误，不留无删除入口的死文件。"""
        if not isinstance(src, str) or not src.strip():
            return "未选择插件文件"
        p = pathlib.Path(src)
        if not p.is_file() or p.suffix.lower() != ".py":
            return "请选择 .py 插件文件"
        if p.name.startswith("_"):
            return "插件文件名不能以 _ 开头"
        d = instruments.user_dir()
        dst = d / p.name
        # 导入前快照：导入绝不允许顶替/挤走已装载插件（同 id 文件名排序
        # 可能让新文件抢到装载位、把原文件记成「重复」；configKey/slotKey
        # 撞键同理）。只看新文件名的装载错误会漏掉这两种胜者情形。
        before = {pid: instruments.file_of(pid)
                  for pid in getattr(self, "plugins", {})}
        try:
            d.mkdir(parents=True, exist_ok=True)
            # 符号链接（含悬空）一律拒绝：exists/copyfile 都跟随链接，会
            # 写出到插件目录外，而删除端点按目录边界拒绝（无清理入口）
            if dst.is_symlink():
                return "同名位置已有链接，拒绝导入"
            if dst.exists():
                return "同名插件已存在：请先删除再导入"
            shutil.copyfile(p, dst)
            if dst.resolve().parent != d.resolve():
                dst.unlink()
                return "插件目录异常：目标不在插件目录内"
        except OSError as e:
            try:
                dst.unlink()
            except OSError:
                pass
            return "导入插件失败：%s" % e
        self._reload_instruments()
        after = {pid: instruments.file_of(pid) for pid in self.plugins}
        loaded = any(v and pathlib.Path(v).resolve() == dst.resolve()
                     for v in after.values())
        moved = [pid for pid, v in before.items()
                 if pid in after and after[pid] != v]
        lost = set(before) - set(after)
        bad = [e for e in self._inst_errors
               if e.startswith(dst.name + "：")]   # 文件名精确对齐：子串
        # 匹配会把 my_demo.py 的报错算进 demo.py（张冠李戴）
        if not loaded or moved or lost:
            try:
                dst.unlink()
            except OSError:
                pass
            self._reload_instruments()
            if bad:
                return "插件未装载：%s" % bad[0]
            return "插件未装载：id/configKey/slotKey 与已装载插件冲突"
        return None

    def _plugin_delete_web(self, pid):
        """删除插件文件并热重载；仅允许插件目录内文件（目录外拒绝）。"""
        rt = self.insts.get(str(pid))
        if rt is None:
            return "未知乐器：%s" % pid
        src = instruments.file_of(pid)
        if not src:
            return "插件文件未找到：%s" % pid
        p = pathlib.Path(src)
        try:
            if p.resolve().parent != instruments.user_dir().resolve():
                return "插件不在插件目录，拒绝删除"
            p.unlink()
        except OSError as e:
            return "删除插件失败：%s" % e
        self._reload_instruments()
        if str(pid) in self.insts:   # 同名 id 的另一文件顶上：不能说「已删除」
            return "已删除当前文件，但同名 id 的其它插件文件仍占用该乐器"
        return None

    def _build_switchers(self, wait=False):
        """按乐器注册表建/重建各琴发送线程（启动与端口热切换共用）。
        wait=True 等旧线程收尾再建新（热切换/热重载不并发写同一输出口）。"""
        for rt in self.insts.values():
            if rt.switcher is not None:
                try:
                    rt.switcher.stop(wait=wait)
                except Exception:
                    pass
                rt.switcher = None
        for pid, rt in self.insts.items():
            try:
                rt.switcher = kbd_auto.ToneSwitcher(
                    rt.plugin, rt.cfg, self.q.put,
                    on_result=self._on_kb_result)
            except Exception as e:
                self.q.put("%s 音色收发器未启动：%s" % (rt.name, _err(e)))

    def _apply_ports_kbd(self, kb_changed):
        """键盘自动化口/收发器热重建（_apply_ports 的键盘段抽离复用）。"""
        if kb_changed and self.kb_port is not None:
            try:
                self.kb_port.close()
            except Exception:
                pass
        if kb_changed:
            self.kb_port = None
            self._build_switchers(wait=True)
        if not self.kb_hint:
            if kb_changed:
                self.q.put("键盘自动化监听已停用")
            return
        if kb_changed or self.kb_port is None:
            try:
                self.kb_port = kbd_auto.RawMidiIn(self.kb_hint,
                                                  self._on_kb_msg)
                self.q.put("键盘自动化监听已切换：%s" % self.kb_port.name)
            except kbd_auto.PortNotFound as e:
                self.kb_err = str(e)
                self.q.put("键盘自动化停用：%s" % e)

    def _kbd_test_web(self, inst, note, song_key=None):
        """试听：向琴发送一个槽位音色。song_key 给定且非当前装载曲时，
        从该曲旁挂文件现读映射（详情面板可试任意预配曲），其余走 live。"""
        note = int(note)
        rt = self.insts.get(inst)
        if rt is None:
            return "未知乐器：%s" % inst
        m = rt.manifest
        if song_key and song_key != self._kbd_song_key():
            tgt = self._kbd_edit_target(song_key)
            if tgt is None:
                return "曲目不在素材库"
            path, ptid, _ = tgt
            slots = kbd_auto.load_slots(
                path, m["slotKey"], point_id=ptid,
                legacy=m.get("legacyNotes") or frozenset())
            slot = slots.get(note)
        else:
            slot = rt.slots.get(note)
        if slot is None:
            return "音符 %d 未配置音色映射" % note
        sw = rt.switcher
        if sw is None:
            return "收发器未就绪"
        # 端口同步预检：输出口不在场时提交也是石沉大海，直接给明确报错
        cfg = rt.cfg
        devs = kbd_auto.all_out_devices()
        hit = kbd_auto.pick_hit(devs, cfg.get("outHint", ""),
                                 cfg.get("dev", 0))
        if hit is None:
            return "未找到含「%s」的 MIDI 输出端口；现有：%s" % (
                cfg.get("outHint", ""),
                "、".join(n for _, n in devs) or "无")
        with self._load_lock:   # 取槽+提交与换装+bump 同锁原子序（防旧槽
            if not song_key or song_key == self._kbd_song_key():
                slot = rt.slots.get(note)   # 按新代际放行）；异歌分支用读盘新槽
            if slot is not None:
                sw.submit(slot, why="web 测试")
        return None

    def _slots_save_web(self, inst, slots, song_key=None):
        """槽位保存（镜像 kbd 窗 _persist_async 语义）：song_key 给定时写
        那首歌的旁挂文件（任意曲预配），缺省写当前装载曲；仅当目标=当前
        装载曲时热更新 live 映射。"""
        rt = self.insts.get(inst)
        if rt is None:
            return "未知乐器：%s" % inst
        if song_key:
            tgt = self._kbd_edit_target(song_key)
            if tgt is None:
                return "曲目不在素材库"
            path, ptid = tgt[0], tgt[1]
        else:
            if not self.cur_song_path:
                return "当前没有打开的工程"
            path, ptid = self.cur_song_path, self.cur_point_id
        key = rt.manifest["slotKey"]
        clean = {}
        for k, v in (slots or {}).items():
            if not (str(k).isdigit() and isinstance(v, dict)):
                continue
            pc = v.get("pc")
            if not isinstance(pc, int) or isinstance(pc, bool) \
                    or not 0 <= pc <= 127:
                return "PC 须为 0-127"
            slot = {"pc": pc}
            for f in ("msb", "lsb"):
                x = v.get(f)
                if x is None:
                    continue
                if not isinstance(x, int) or isinstance(x, bool) \
                        or not 0 <= x <= 127:
                    return "%s 须为 0-127" % f.upper()
                slot[f] = x
            clean[int(k)] = slot
        kbd_auto.save_slots(path, clean, key=key, point_id=ptid)
        if getattr(self, "_kbd_song_cache", None) is not None:
            self._kbd_cache_gen = getattr(self, "_kbd_cache_gen", {})
            # 代际失效键与缓存键统一：song_key=None（存当前装载曲）时按
            # 解析后的装载键作废，否则在途后台装载不被作废（陈旧映射回写）
            gen_key = song_key or self._kbd_song_key()
            self._kbd_cache_gen[gen_key] = \
                self._kbd_cache_gen.get(gen_key, 0) + 1
            # 缓存半边更新而非 pop：pop 会让下一次 /kbd?song= 必答 loading
            # → 前端整栏清空重建（滚动重置+空面板 ~700ms，用户实测卡顿源）。
            # 保存手里就有权威数据，替换该乐器的半边；无缓存项（该曲从未
            # 经编辑面板装载过）不动，下次 GET 装载一次即入缓存
            cached = self._kbd_song_cache.get(gen_key)
            if cached is not None:
                self._kbd_song_cache[gen_key] = dict(cached, **{inst: clean})
        if (path, ptid) == (self.cur_song_path, self.cur_point_id):
            with self._load_lock:
                if (path, ptid) == (self.cur_song_path,
                                    self.cur_point_id):  # 锁内复核：IO 期间切歌不串写
                    rt.slots = clean
        return None

    def _pl_cmd_web(self, op, key, payload=None):
        """/plcmd：编排动作（op: add/remove/up/down/clear/move/setdur/
        redict）。返回 None=成功。"""
        payload = payload or {}
        if op == "setend":
            # 播完行为逐行独立（0.17.0 原语义恢复）：按键套用该键的全部
            # 条目位（应用层禁同键重复；导入文件含同键多位时逐位可异、
            # 编辑面按键表达），空 beh=清除回默认（""=播完停止，默认）。队尾拦截：末位条目无下一行可推进，推进行为驳回
            beh = str(payload.get("beh") or "")
            if beh and not advance.valid_end_beh(beh):
                return "未知播完行为：%s" % beh
            idxs = [i for i, k in enumerate(self.pl_keys) if k == key]
            if not idxs:
                return "条目不在播放列表里"
            # 末位条目无下一行可推进：推进行为驳回，但显式「播完停止」放行
            # （它不是推进；UI 的「播完停止」选项即发 stop，别再被拦）
            if beh and beh != "stop" and len(self.pl_keys) - 1 in idxs:
                return "已是播放列表末尾，仅可播完停止"
            # 平行表先补齐/裁齐到 pl_keys 长度（历史漂移兜底），再逐位套用
            self.end_beh += [""] * (len(self.pl_keys) - len(self.end_beh))
            self.end_beh = self.end_beh[:len(self.pl_keys)]
            for i in idxs:
                self.end_beh[i] = beh
            self._persist()
            return None
        if op == "clear":
            self.pl_keys = []
            self.end_beh = []
            self.cur = None
            self._persist()
            return None
        if op == "setdur":        # 手动写入时长（秒数或 分:秒）
            if points.parse_pt_key(key):
                return "定位点条目时长由起止点决定，不手填"
            if key not in self.by_key:
                return "素材库里没有该工程"
            sec = cpr_meta.parse_mmss(str(payload.get("dur") or ""))
            if not sec:
                return "时长格式：秒数或 分:秒（如 213 或 3:33）"
            self.durations[key] = sec
            self.dur_src[key] = "manual"
            self._persist()
            loaded = (self.pl_keys[self.cur] if self.cur is not None
                      and self.cur < len(self.pl_keys) else None)
            if key == loaded and self.watch is not None:
                self.watch.set_duration(sec)   # watch 缺席降级态同 _switch
            self.q.put("《%s》手动时长已写为 %s"
                       % (key.split("/")[-1], cpr_meta.fmt_mmss(sec)))
            return None
        if op == "redict":        # 清手填值，重读工程内原时长（后台读文件）
            if points.parse_pt_key(key):
                return "定位点条目时长由起止点决定，无需识别"
            song = self.by_key.get(key)
            if song is None:
                return "素材库里没有该工程"
            loaded = (self.pl_keys[self.cur] if self.cur is not None
                      and self.cur < len(self.pl_keys) else None)
            path, name = song["path"], song["name"]

            def run():
                d, left = _read_span(path)
                if not d:
                    self.q.put("《%s》工程内未设循环定位条，无法识别，保留现有值"
                               % name)
                    return
                self.durations[key] = d
                self.dur_src.pop(key, None)     # 回归自动来源
                self._persist()
                if key == loaded and self.watch is not None:
                    self.watch.set_duration(d, left)
                self.q.put("已识别《%s》工程内原时长 %s"
                           % (name, cpr_meta.fmt_mmss(d)))
            threading.Thread(target=run, daemon=True).start()
            return None
        if op == "move":          # 原子重排（拖拽一次一发；from/to 0 基）
            frm, to = payload.get("from"), payload.get("to")
            if not all(isinstance(x, int) and not isinstance(x, bool)
                       for x in (frm, to)):
                return "move 参数非法"
            if not 0 <= frm < len(self.pl_keys) \
                    or not 0 <= to < len(self.pl_keys):
                return "列表刚变化，未能移动"   # 静默 200 会让前端谎报「已移动」
            # 身份校验（switch key 防线同款）：快照到执行的窗口内它端增删
            # 会使下标漂移——错移别的歌不可接受，拒绝让前端重解析重试。
            # 不带 key 视为存量调用方，维持旧行为（switch index 路径同例）
            mv_key = str(payload.get("key") or "")
            if mv_key and mv_key != self.pl_keys[frm]:
                return "列表刚变化，未能移动"
            # 行为逐行独立：随槽位走（拖走出口段=该行的过渡值跟着行走，
            # 不迁——迁=把 A 行的意图写到 B 行，逐行语义下是错的）
            item = self.pl_keys.pop(frm)
            self.pl_keys.insert(to, item)
            if frm < len(self.end_beh):
                b = self.end_beh.pop(frm)
                self.end_beh.insert(to, b if b else "")
            else:
                self.end_beh.insert(to, "")
            if self.cur is not None:
                if self.cur == frm:
                    self.cur = to
                elif frm < self.cur <= to:
                    self.cur -= 1
                elif to <= self.cur < frm:
                    self.cur += 1
            self._persist()
            return None
        if op == "add":
            pt = points.parse_pt_key(key)
            if pt is None:
                if key not in self.by_key:
                    return "素材库里没有该工程"
                # 已启用定位点的歌加裸条目=制造「裸+点块」混合态（再展开
                # 会造出重复 pt 行键）——加入走素材库的展开段条目
                if (self.points.get(key) or {}).get("enabled"):
                    return "该歌已启用定位点：请从展开的段条目加入"
            else:       # 定位点条目（素材库已展开视图的加入路径）
                song = self.by_key.get(pt[0])
                data = self.points.get(pt[0])
                if song is None:
                    return "素材库里没有该工程"
                if not (data and data["enabled"]
                        and points.get_point(data, pt[1])):
                    return "该定位点不存在或未启用"
            if key in self.pl_keys:
                return "已在播放列表里"
            self.pl_keys.append(key)
            self.end_beh.append("")      # 新条目默认（""=播完停止），行为卡再定
        else:
            try:
                i = self.pl_keys.index(key)
            except ValueError:
                return "条目不在播放列表里"
            if op == "remove":
                # 行为逐行独立：随行删（删出口段=这首歌的末行过渡值随行走，
                # 不迁——迁=把 A 行的意图写到 B 行，逐行语义下是错的）
                self.pl_keys.pop(i)
                if i < len(self.end_beh):
                    self.end_beh.pop(i)
                if self.cur is not None:
                    if i < self.cur:
                        self.cur -= 1
                    elif i == self.cur:
                        self.cur = (min(self.cur, len(self.pl_keys) - 1)
                                    if self.pl_keys else None)
            else:
                return "未知操作"
        self._persist()
        return None

    def _pl_export_web(self):
        """/plexport：播放列表导出为可携带 JSON（Tk 主线程弹保存对话框）。
        只搬歌单条目自身的信息：durations/durSrc 过滤到条目及其宿主（点
        条目的宿主歌仍是歌单曲目）——全库时长缓存不外带（键含团队/歌名，
        外带=泄露素材库清单）；daw=底座标记（导入端异底座拒收）；工程
        路径/定位点/VJ 槽位在各工程目录的 sidecar 里随工程走，不进歌单
        文件。"""
        try:
            path = filedialog.asksaveasfilename(
                parent=None, title="导出歌单",
                defaultextension=".cubesetlist.json",
                initialfile=time.strftime("歌单-%Y%m%d") + ".cubesetlist.json",
                filetypes=[("Cube 歌单", "*.cubesetlist.json"),
                           ("JSON", "*.json")])
        except Exception as e:
            return {"error": _err(e)}
        if not path:
            return {"canceled": True}
        hosts = set(self.pl_keys)
        for k in self.pl_keys:
            pt = points.parse_pt_key(k)
            if pt:
                hosts.add(pt[0])
        data = {"version": 1, "daw": self.daw, "playlist": self.pl_keys,
                "durations": {k: self.durations[k] for k in hosts
                              if k in self.durations},
                "durSrc": {k: self.dur_src[k] for k in hosts
                           if k in self.dur_src}}
        if any(self.end_beh):
            data["endBeh"] = [str(b) for b in self.end_beh]   # 逐位绑定条目
        data = json.dumps(data, ensure_ascii=False, indent=2)
        try:
            # 不走 _atomic_write：它限定程序目录内，导出路径由用户任选
            pathlib.Path(path).write_text(data, encoding="utf-8")
        except (ValueError, OSError) as e:
            return {"error": "导出失败：%s" % _err(e)}
        return {"ok": True, "count": len(self.pl_keys)}

    def _pl_import_web(self):
        """/plimport：读歌单文件整体覆盖当前播放列表（Tk 主线程弹选择框）。
        先全量校验再覆盖：坏文件不动现列表；失效条目（工程不在素材库/
        定位点缺失或未启用）跳过并逐条报给前端，不静默丢歌。"""
        try:
            path = filedialog.askopenfilename(
                parent=None, title="导入歌单",
                filetypes=[("Cube 歌单", "*.cubesetlist.json"),
                           ("JSON", "*.json")])
        except Exception as e:
            return {"error": _err(e)}
        if not path:
            return {"canceled": True}
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
        except (ValueError, OSError, UnicodeDecodeError) as e:
            return {"error": "歌单文件无效：%s" % _err(e)}
        # 全量校验先行（durations/durSrc 类型也在内）：任何不合格都在
        # 动 pl_keys 之前返回——兑现「坏文件不动现列表」
        if not isinstance(data, dict) \
                or data.get("version") != 1 \
                or not isinstance(data.get("playlist"), list) \
                or not all(isinstance(k, str) and k
                           for k in data["playlist"]) \
                or not isinstance(data.get("durations", {}), dict) \
                or not isinstance(data.get("durSrc", {}), dict) \
                or not (isinstance(data.get("endBeh"), (list, dict))
                        or data.get("endBeh") is None):
            return {"error": "歌单文件无效：不是本软件导出的歌单"}
        # 底座门：带底座标记且与当前底座异 → 拒收。异底座条目在本机库
        # 必死（扫描按底座取扩展名），先在这里报准原因，不落「全部失效」
        # 误导为文件坏；缺标记=旧版文件通配放行（向后兼容）
        fdaw = str(data.get("daw") or "").strip().casefold()
        if fdaw and fdaw != self.daw:
            # 内空格变体（"Studio One"）归一查显示名，查不到回退原文
            own = daw_ctrl.FACTS.get(fdaw.replace(" ", ""), {}).get(
                "display_name", fdaw)
            return {"error": "歌单文件是%s底座导出的，与当前%s底座不匹配，"
                    "未导入" % (own, daw_ctrl.FACTS[self.daw]["display_name"])}
        raw_beh = data.get("endBeh")
        if isinstance(raw_beh, dict):
            for k, v in raw_beh.items():
                if not (isinstance(k, str)
                        and advance.valid_end_beh(str(v))):
                    return {"error": "歌单文件无效：endBeh 段含非法值"}
        elif isinstance(raw_beh, list):
            for v in raw_beh:
                if not (isinstance(v, str) and advance.valid_end_beh(v)):
                    return {"error": "歌单文件无效：endBeh 段含非法值"}
        keys = data["playlist"]
        live, skipped, live_beh = [], [], []
        seen = set()
        for i, k in enumerate(keys):
            # 重复键保首现（消费端 index(key) 全取首现）；已启用歌的裸
            # 条目=混合态（与 add 拒入同口径），各自跳过并报给前端
            if k in seen:
                skipped.append("%s（重复条目，保留首个）" % k)
                continue
            seen.add(k)
            if not points.parse_pt_key(k) and k in self.by_key \
                    and (self.points.get(k) or {}).get("enabled"):
                skipped.append("%s（该歌已启用定位点：整曲条目不支持）" % k)
                continue
            if self._resolve_entry(k) is None:
                skipped.append("%s（%s）" % (
                    k, "定位点不存在或未启用" if points.parse_pt_key(k)
                    else "工程不在素材库"))
                continue
            live.append(k)
            # 行为按原文件位取值（失效位过滤不得引起索引错位）
            if isinstance(raw_beh, list):
                v = str(raw_beh[i]) if i < len(raw_beh) else ""
                live_beh.append(v if advance.valid_end_beh(v) else "")
            else:                   # 旧字典格式：按键归一宿主
                pt = points.parse_pt_key(k)
                d = {str(kk): str(vv) for kk, vv in
                     (raw_beh or {}).items()
                     if advance.valid_end_beh(str(vv))}
                live_beh.append(d.get(pt[0] if pt else k, ""))
        if not live and keys:      # 空歌单=合法清空（与导出端对称）
            return {"error": "歌单里 %d 个条目全部失效，未导入"
                    % len(skipped)}
        self.pl_keys = live
        self.cur = None
        # 时长合并：durations/dur_src 是全库时长缓存（素材库列三态着色
        # 的数据面），导入不得裁剪未进歌单的歌——只在本机缺值时从文件
        # 补导入条目；手动来源照搬（manual 语义跟着文件走）
        dur = dict(self.durations)
        src = dict(self.dur_src)
        for k, v in (data.get("durations") or {}).items():
            d = cpr_meta.safe_dur(v)
            if d > 0 and k in self.pl_keys and k not in dur:
                dur[k] = d
                if (data.get("durSrc") or {}).get(k) == "manual":
                    src[k] = "manual"
        self.durations, self.dur_src = dur, src
        # 播完行为=逐位替换：行为绑定条目随歌单走（不同歌单同歌可异），
        # 本机旧行为不保留——它是节目单编排决定，不是本地缓存（逐行独立，
        # 原样装载不归一）
        self.end_beh = live_beh
        self._persist()
        self.q.put("已导入歌单：%d 首%s" % (
            len(live), "，跳过失效条目 %d 个" % len(skipped)
            if skipped else ""))
        return {"ok": True, "loaded": len(live), "skipped": skipped}

    def _auto_play(self, seq=None, key=None):
        """切换完成后自动播放：窗口标题出现≠加载完成——过早发播放键会被
        未就绪的 Cubase 吞掉（实测需再点一次）。等「正在加载」浮层消失
        （至多等 45 秒）再发播放键。seq=起播代际：等待期间任何走带动作/
        停止/全停/新切换都会递增 _delay_seq，届时放弃起播（不得绕过全停）。
        key=发起时的条目键：等待窗内 _adopt/位置对位改走指针后不得替他起播。"""
        def _stale():
            if seq is not None and seq != getattr(self, "_delay_seq", 0):
                return True
            return key is not None and (
                self.cur is None or self.cur >= len(self.pl_keys)
                or self.pl_keys[self.cur] != key)

        deadline = time.time() + 45
        while time.time() < deadline:
            if self.cur is None or _stale():
                return                      # 用户已手动切走/被打断
            loading = daw_ctrl.loading_windows()
            if not loading:
                break
            time.sleep(0.5)
        # 回主线程执行：本方法跑在后台线程，_transport 会摸 Tk 状态
        def go():
            if _stale():
                return                      # 浮层等待期间被停止/全停取代
            self._transport("play", user=False)
        self.calls.put(go)

    def _persist(self):
        # 串行化：并发写会踩同一个临时文件（Windows 上报错或写出交错内容）
        with self._persist_lock:
            try:
                save_playlist(self.pl_keys, self.durations, self.dur_src,
                              getattr(self, "end_beh", None), daw=self.daw)
                self._pl_discarded = False   # 盘上已属当前底座，丢弃态解除
            except (ValueError, OSError, RuntimeError) as e:
                self.q.put("播放列表保存失败：%s" % e)

    def _next(self):
        if self.cur is None:
            # 指针置空（位置在全部点之前）时回「当前打开工程」的首个条目
            # ——节目单头可能是另一工程（位置对位④置空语义承诺的对象）
            ws = daw_ctrl.current_project()
            nm = daw_ctrl.project_name_from_title(ws[1]) if ws else None
            if nm:
                for i, k in enumerate(self.pl_keys):
                    e = self._resolve_entry(k)
                    if e is not None and e["song_name"] == nm:
                        self._switch(i, "手动")
                        return
        self._switch(0 if self.cur is None else self.cur + 1, "手动")

    def _prev(self):
        if self.cur is None:
            self._switch(0, "手动")
        elif self.cur > 0:
            self._switch(self.cur - 1, "手动")
        else:
            self.q.put("已在播放列表开头")

    def _auto_stop_transport(self):
        """watch 判到曲尾、自动停走带（看门狗线程）：先标记曲终窗口再排队
        停走带——随后走带断流按「正常曲终」处理（循环/默认背景保持，规则
        3）；非该窗口的走带中断才当手动暂停冻结一切（规则 5）。"""
        if self.sync is not None:
            self.sync.mark_entry_end()
        self.calls.put(lambda: self._transport("stop", user=False))

    def _on_watch_finished(self):
        """AdvanceWatch 判到曲终（看门狗线程）：同步补曲终标记再排队——
        同一轮紧随其后的 sync.poll 因此不会把循环/默认背景当手动暂停；
        「哪个条目播完」与全停代际随任务带走，排队窗口内的重对位/全停
        不得张冠李戴。"""
        u = getattr(self, "_user_seq", 0)     # 先取基线：mark 取锁窗内用户可接管
        if self.sync is not None:
            self.sync.mark_entry_end()
        if self.watch is not None and not self.watch.fired():
            # 窗口内回零/切换已把纪元 reset（_fired 清闩）：本次推进作废
            return
        i = self.cur
        p = getattr(self, "_panic_seq", 0)
        # 推进已判定、主线程尚未消费：对位 tick 不得在此期间改指针
        # （cur 一变，排队的 _advance 会按条目守卫静默丢弃——段界漏推进）
        self._advance_pending = (i, p)
        self._advance_pending_at = time.time()
        # 独立不可淘汰队列（排在普通 calls 之后）：普通 BoundedCallQueue 满会
        # 丢最旧，曲终推进被丢=静默漏切歌；但不能借用全停 urgent 通道
        # 抢到用户已排队动作之前
        self.calls_advance.append(lambda: self._advance(i, p, u))

    def _advance(self, ended_at=None, panic_seq=None, user_seq=None):
        """播完推进出口（AdvanceWatch 资格闩闭合后调用）：按当前条目自身的
        播完行为分发——每行=一个独立条目，行值管辖「本行播完→下一行」的
        过渡：默认（未设/非法）=播完停止；显式 stop=停止、next=切下一行
        不起播、playnext=切并起播、delay=切+延迟起播（0 秒=切并起播）。
        ended_at=判完时的条目下标（非 None 时须与当前指针一致才推进，
        防排队窗口先被位置重对位改走）；panic_seq=排队时的全停代际；
        user_seq=排队时的用户接管代际（回零/走带/切换/全停都递增——排队
        窗内用户已接管则本次推进作废）。"""
        self._advance_pending = None
        self._advance_pending_at = 0.0
        if user_seq is not None \
                and user_seq != getattr(self, "_user_seq", 0):
            return                       # 排队后用户已接管：不推进
        if getattr(self, "_advance_blocked", False):
            return                       # 全停后静场：自动推进一律作废
        if panic_seq is not None \
                and panic_seq != getattr(self, "_panic_seq", 0):
            return                       # 排队后发生过全停：推进作废
        if ended_at is not None and self.cur != ended_at:
            return                       # 指针已被重对位/他端改走
        if self.sync is not None:
            self.sync.mark_entry_end()   # 曲终窗口：循环背景不暂停（规则3）
        # 规则2：一遍停视频不得跨条目续播——条目结束即让位默认 VJ（含
        # 最后一首/列表尾：此处无 switch，必须在推进分发的公共入口做）
        self._vj_leave_entry()
        if self.ctrl is not None and self.ctrl.busy:
            self.q.put("自动切换：正在切换中，跳过")
            return
        i = self.cur + 1 if self.cur is not None else 0
        cur_key = (self.pl_keys[self.cur]
                   if self.cur is not None and 0 <= self.cur < len(self.pl_keys)
                   else None)
        e = self._resolve_entry(cur_key) if cur_key else None
        beh = (self.end_beh[self.cur]
               if self.cur is not None
               and 0 <= self.cur < len(self.end_beh) else "")
        kind, delay = advance.parse_end_beh(beh or None)
        if kind == "stop":
            self.q.put("《%s》播完停止：按条目播完行为"
                       % (e["display"] if e else "未知条目"))
            return
        if self.cur is not None and self.cur >= len(self.pl_keys) - 1:
            # 末尾无下一行可推进：拖拽重排可能把带推进行为的行换到队尾
            # （setend 已驳回的设置经 move 可达），运行时按播完停止收口
            self.q.put("《%s》已是播放列表末尾：播完停止"
                       % (e["display"] if e else "未知条目"))
            return
        if kind == "delay":
            if delay <= 0:
                # 0 秒延迟=切并起播：走 _switch 的 play_after（等 GOTO
                # 收尾后 resume）；Timer(0) 会先于 _goto_worker.finish
                # 跑而按旧指针放弃（真机可达）
                self._switch(i, "自动", play_after=True)
            elif self._switch(i, "自动"):
                self._schedule_delay_play(i, delay)
            return
        self._switch(i, "自动", play_after=(kind == "playnext"))

    def _schedule_delay_play(self, i, delay):
        """延迟自动播放（工作线程 Timer）：切到下一首后等 delay 秒再发播放。
        代际令牌防呆：其后任何切换/走带动作/全停都使在途延迟失效；到时经
        状态闸起播（见 _delay_play_fire）。"""
        self._delay_seq += 1
        seq = self._delay_seq
        key = self.pl_keys[i]
        if delay > 0:
            self.q.put("已切到下一首，%s 秒后自动开始播放"
                       % cpr_meta.fmt_mmss(delay))

        def fire():
            self.calls.put(lambda: self._delay_play_fire(seq, key))
        t = threading.Timer(delay, fire)
        t.daemon = True
        t.start()

    def _delay_play_rearm(self, seq, key, tries, ptries):
        t = threading.Timer(1.0, lambda: self.calls.put(
            lambda: self._delay_play_fire(seq, key, tries, ptries)))
        t.daemon = True
        t.start()

    def _delay_play_cancel(self):
        self._delay_seq += 1

    def _delay_play_fire(self, seq, key, tries=0, ptries=0):
        """延迟起播到时闸：代际/指针守卫 + 分状态处置——busy（工程装载中）
        与 paused（上一曲停止尾流，推进协议收尾即复位为 stopped）各自独立
        限次 1 秒重探；playing=用户已手动接管不抢；stopped=新纪元闭合，
        交 _auto_play 等「正在加载」浮层消散后再起播（窗口标题出现≠加载
        完成，过早发播放键会被未就绪的 Cubase 吞掉——与 playnext 同一条
        已验证路径，延迟路径不得更弱）。"""
        if seq != self._delay_seq:
            return                      # 已被一次新的切换/走带动作取代
        if self.cur is None or not (0 <= self.cur < len(self.pl_keys)) \
                or self.pl_keys[self.cur] != key:
            return                      # 指针已他移
        if self.ctrl is not None and self.ctrl.busy:
            if tries < 60:
                self._delay_play_rearm(seq, key, tries + 1, ptries)
            else:
                self.q.put("延迟起播放弃：工程装载超 60 秒未就绪")
            return
        st = self._transport_state()
        if st == "playing":
            return                      # 用户已手动起播：不抢
        if st == "paused":
            if ptries < 10:
                self._delay_play_rearm(seq, key, tries, ptries + 1)
            else:
                self.q.put("延迟起播放弃：间隔窗内暂停被接管")
            return
        self.q.put("延迟到时：等加载浮层消散后开始播放")
        threading.Thread(target=self._auto_play, args=(seq, key),
                         daemon=True).start()

    def _transport(self, action, user=True):
        if self.ctrl is None:
            self.q.put("服务未就绪：启动未完成")
            return
        if not user and action in ("play", "resume") \
                and getattr(self, "_advance_blocked", False):
            return                      # 全停静场：自动起播不得把走带拉回来
        self._delay_play_cancel()   # 用户/自动走带动作接管：在途延迟起播失效
        ts = self._transport_state()
        if transport_blocked(action, ts):
            self.q.put("%s：「%s」忽略，状态互锁" % (FOLLOW[ts], TX_NAMES.get(
                action, action)))
            return
        if action == "play" and not daw_ctrl.current_project():
            # 没有打开的工程：自动加载播放列表当前项（无指针则第一首）再播放
            if not self.pl_keys:
                self.q.put("播放列表为空，先从素材库加入歌曲再播放")
                return
            i = min(self.cur if self.cur is not None else 0,
                    len(self.pl_keys) - 1)
            if self._switch(i, "自动加载" if user else "自动",
                            play_after=True):
                return
        threading.Thread(target=self._transport_thread,
                         args=(action, user), daemon=True).start()

    def _pedal_action(self, action):
        """踩钉触发（MIDI CC 上升沿或 HID 按键）→ 功能分发（经 calls 队列
        在主线程执行）。"""
        if action == "pause":
            # 暂停/继续一键切换（按走带态选发）：播放中→暂停、已暂停→继续；
            # 已停止发「暂停」走互锁拦截——踩钉不意外起播（起播有「开始」）
            self._transport("pause" if self._transport_state() != "paused"
                            else "resume")
        elif action in ("play", "rewind"):
            self._transport(action)
        elif action == "prev":
            self._prev()
        elif action == "next":
            self._next()
        elif action == "panic":
            self._panic()

    def pedal_remote_inject(self, payload):
        """平板转发的踩钉事件包 → 桥注入（HTTP 线程直调：桥/引擎自带锁，
        不碰 Tk）。结构校验已在端点做；这里做键码映射与时间重定基准：
        vk=scanCode（Linux 键码，主查）、kc=Android keycode（兜底）、
        dt=距包内最后事件的毫秒偏移（保包内边沿间距）、et=本包最后事件的
        APP 端单调时戳（跨包锚定——窗内间距不被到达抖动拉伸，事件序/
        弹跳/去抖按真实间距判定；不采信平板绝对时钟，PC 侧只取相对差值
        外推。超窗迟到包任何接收端无法补救，与蓝牙直连同构）。"""
        p = getattr(self, "pedal", None)
        if p is None:
            return {"ok": False, "error": "踩钉服务未启动"}
        if payload.get("hb"):
            p.bridge.note_remote_hb()
            return {"ok": True}
        events = payload.get("events") or []
        now = time.monotonic()
        t_last = p.bridge.remote_anchor(payload.get("et"), now)
        for e in events:
            vk = pedal.remote_key_to_vk(e.get("vk"), e.get("kc"))
            if vk is None:
                p.bridge.note_remote_unknown(e.get("vk"), e.get("kc"))
                continue
            dt = e.get("dt") or 0
            p.bridge.inject(vk, bool(e.get("down")), t_last - dt / 1000.0)
        return {"ok": True, "n": len(events)}

    def _thread_exc(self, a):
        """threading.excepthook：一次性后台线程的未捕获异常统一进日志
        （此前探针/装载/热应用线程死亡静默，演出中无从察觉）。"""
        try:
            self.q.put("后台线程 %s 异常：%s"
                       % (getattr(a.thread, "name", "?"),
                          _err(a.exc_value)))
        except Exception:
            pass

    def _panic(self):
        if self.ctrl is None:
            self.q.put("服务未就绪：启动未完成")
            return
        # 全停代际：已排队未执行的自动推进（_advance）不得在静场后切歌/起播
        # 同步置阻塞闩：若看门狗恰已判定曲终但尚未读到代际，排队任务也
        # 不能漏过（捕获顺序竞态，P2）；排队中的切换请求同属旧意图
        _user_takeover(self, block=True)
        self._pending_switch = None
        self._panic_seq = getattr(self, "_panic_seq", 0) + 1
        self._delay_play_cancel()   # 全停=用户明确要静场：在途延迟起播一并作废
        skip_keys = self._transport_state() != "playing"
        ctl = self.ctl

        def run():
            # C2 事务先杀：全停=静场，静音序列/2 秒核验窗内迟到的 C2 off
            # 不得把预载目标推上屏（原顺序排在核验之后=窗内可提交）
            self._vj_cancel_transaction("全停取消")
            gen0 = getattr(ctl, "_media_gen", 0)
            if not skip_keys:
                self.ctrl.panic()
                time.sleep(2.0)         # 全停核验：停止落地+时码尾流排空
                # （保存框/后台忙时 Cubase 停得慢，1 秒窗会误报未生效）
                if self.watch is not None \
                        and self.watch.is_transport_live():
                    self.q.put("全停核验：走带仍在播放，停止键未生效，"
                               "请手动停止 DAW")
            # 对各琴发静音序列（All Notes Off/踏板抬/全发声关）：DAW 自动化
            # 轨的 CC64 延音或挂留音不随走带停止消失（QLab Panic 同款安全网）
            for rt in self.insts.values():
                sw = rt.switcher
                if sw is None:
                    continue
                try:    # 单个插件构造序列抛异常不得跳过后续乐器与归零链
                    sw.submit_msgs(rt.plugin.panic_msgs(rt.cfg), "全停静音")
                except Exception as e:
                    self.q.put("%s 全停静音序列构造失败：%s"
                               % (rt.name, _err(e)))
                if hasattr(sw, "reset"):
                    sw.reset()  # 静场=琴可能被断电/面板改动，bank/模式
                                # 记账作废，下一触发发全序列（hasattr 兼
                                # 容测试桩；真类恒有）
            # 移调归零（跨歌同款：全停=两琴回安全态）。走带已被用户重新起播
            # 则不动：段内移调是此时应有的状态，归零=演出中错音。
            # 时码不可用（端口未配/从未收到 QF）=走带状态未知：不能按
            # 「未播放」处理——没开时码的工程全停时可能真在播，此时归零
            # 等于演出中把两琴掰回原调。状态未知就不动移调。
            w = self.watch
            if w is None or (w.ever_live() and not w.is_transport_live()):
                self._shift_reset()
            if ctl is not None:
                # 顺带熄掉 OBS 视频。绝不上主线程：stop_media=2 个 WebSocket
                # 请求（各 5s 超时）且全程持 ctl._lock（与看门狗/音符线程
                # 竞争），主线程直跑=全停按钮最坏卡 10s+（黑面+指令积压）
                # 熄屏成功才 blackout 收敛（条件式）：失败保真旧态，置
                # stopped 反而让 poll 对在投画面失明。gen0 在静音/核验窗
                # 之前取：窗内用户发起的新回零/新触发（会改代际）优先于
                # 这次迟到的熄屏，不得被全停收尾打黑。
                if getattr(ctl, "_media_gen", gen0) != gen0:
                    self.q.put("全停：检测到更新的播放意图，熄屏让路")
                    return
                if ctl.stop_media():
                    self.q.put("全停：视频已熄灭")
                    if self.sync is not None \
                            and getattr(ctl, "_media_gen", gen0) == gen0 + 1:
                        self.sync.blackout()
                elif ctl.last_error:
                    self.q.put("全停：视频熄屏未生效（%s）" % ctl.last_error)
            # 焦点收口在 daw_ctrl.panic 内（还原操作前前台）；skip_keys 路
            # 径没碰 DAW 焦点，不事后抢——本就未在播放时按全停不该把用户
            # 从当前窗口拽走

        threading.Thread(target=run, daemon=True).start()
        if self.watch is not None:  # watch 可能没起来（VJ 链构造失败而 ctrl
            self.watch.suppress_advance()   #   独立成功）——裸调用会炸队列
        if skip_keys:
            known = bool(self.clock_hint) and self.clock_port is not None
            self.q.put("全停：%s，走带命令跳过（状态未知不动作）；"
                       "自动推进已抑制，视频熄屏处理中，如 DAW 仍在播放"
                       "请手动停止"
                       % ("本就未在播放" if known
                          else "时码未监听，走带状态未知"))
        else:
            self.q.put("全停：走带已停，自动推进已抑制，视频熄屏处理中")

    def _apply_ports(self):
        """设置页改了端口名称后热切换监听（主线程调用；找不到新端口只记
        红字并保留状态，改回或重启可恢复）。启动未完成时禁热切换——启动
        线程与主线程无锁交叉会泄漏句柄。"""
        if not self._startup_done:
            # 幂等票据：置位后由启动线程 finally（补投队列）或本方法的
            # 后续重入执行——谁消费谁清零，双消费路径天然互斥不双跑
            self._pending_ports = True
            self.q.put("端口名称已保存，启动完成后自动热切换")
            return
        if self.ctl is not None and self.sync is not None:
            if self.port is not None:
                # 常驻 note_handler 复用：旧口关闭前显式取消在途 C2 事务
                # （与旧「每口新建 handler 天然清态」同口径）
                self._vj_cancel_transaction("换口取消")
            try:
                if self.port is not None:
                    self.port.close()
            except Exception:
                pass
            self.port = None
            if not self.vj_hint:
                self.q.put("VJ 监听已停用")
            else:
                try:
                    self.port = mb.MidiIn(self.vj_hint, self._vj_handler())
                    self.q.put("VJ 监听已切换：%s" % self.port.name)
                except SystemExit as e:
                    self.q.put("VJ 监听未启动：%s" % e)
        else:
            self.q.put("VJ 服务未就绪：端口名称已保存，重启程序后生效")
        # 时码监听热切换（停用/换口=走带基线复位：三态回「未播放」，防旧口
        # 断流卡「已暂停」误导互锁与全停；视频跟随同步复位不误报暂停）。
        # 仅时码口实际变化才动基线——改 VJ/键盘口不动时码，进度不清零
        clock_changed = getattr(self, "_clock_changed", True)
        if clock_changed and self.clock_port is not None:
            try:
                self.clock_port.close()
            except Exception:
                pass
        if clock_changed:
            self.clock_port = None
            if self.sync is not None:
                self.sync.reset()
            if self.watch is not None:
                self.watch.reset()
            if self.mtc is not None:
                self.mtc.reset()
        if self.ctl is not None and self.sync is not None \
                and self.watch is not None:
            if not self.clock_hint:
                if clock_changed:
                    if self.mtc is not None:
                        self.mtc = None
                    self.q.put("时码监听已停用：未设时码端口，走带三态/已播/"
                               "自动推进与停止键不可用")
            elif clock_changed:
                self.mtc = self.mtc or mtc.Decoder(
                    on_qf=self.sync.on_clock,
                    on_position=self.watch.on_position,
                    on_full=self._on_full_position)
                try:
                    self.clock_port = mb.MidiIn(
                        self.clock_hint, lambda n, v: None,
                        on_mtc=self.mtc.feed, on_f8=self.mtc.note_f8,
                        on_sysex=self.mtc.full_frame)
                    self.q.put("时码监听已切换：%s" % self.clock_port.name)
                except SystemExit as e:
                    self.mtc = None
                    self.q.put("时码监听未启动：%s" % e)
        else:
            self.q.put("时码服务未就绪：端口名称已保存，重启程序后生效")
        # MMC 输出口跟随时码口热切换（同一虚拟口喂 GOTO；停用/换口即重开）
        if clock_changed:
            self._drop_mmc_out()
            if self.clock_hint:
                self._open_mmc_out()
        if self.kb_port is not None:
            try:
                self.kb_port.close()
            except Exception:
                pass
        self.kb_port = None
        if not self.kb_hint:
            self.q.put("键盘自动化监听已停用")
        else:
            try:
                self.kb_port = kbd_auto.RawMidiIn(self.kb_hint, self._on_kb_msg)
                self.q.put("键盘自动化监听已切换：%s" % self.kb_port.name)
            except kbd_auto.PortNotFound as e:
                self.kb_err = str(e)
                self.q.put("键盘自动化停用：%s" % e)

    def _heal_link_ports(self):
        """联动端口自愈（_tick 主线程执行，与 _apply_ports 同线程天然串行）：
        只补开「已配置但当前未打开」的监听口（VJ 触发/时码/MMC 输出/键盘/
        翻谱），已在场的口绝不动（不做扰动性关开）。失败静默等下一轮
        （10s，monotonic 计时防墙钟回退暂停）。热拔掉线（MIM_CLOSE→dead
        旗标）一并重开——设备拔出/loopMIDI 中途被杀重启（虚拟口删除=
        设备移除，同一通知路径），「已掉线」并入「未打开」重开，时码
        断流不再需要重启本软件。
        失败静默等下一轮，成功才记日志；单轮 2s 预算：winmm 专线被毒化时
        枚举/开口各吃 1-3s 上限，超预算弃轮防主线程停摆（对抗复审 P2）。"""
        if not self._startup_done:
            return
        _t0 = time.monotonic()
        try:
            # VJ 触发口（热拔掉线先收尾并入「未打开」重开）
            if self.port is not None and self.port.dead:
                self.q.put("VJ 触发口已掉线，自动重开")
                self._vj_cancel_transaction("换口取消")
                try:
                    self.port.close()
                except Exception:
                    pass
                self.port = None
            if (self.ctl is not None and self.sync is not None
                    and self.vj_hint and self.port is None):
                try:
                    self.port = mb.MidiIn(self.vj_hint, self._vj_handler())
                    self.q.put("VJ 监听已自动接上：%s" % self.port.name)
                except SystemExit:
                    pass
            if time.monotonic() - _t0 > 2.0:
                return
            # 时码口（热拔掉线先收尾并入「未打开」重开；启动失败路径
            #   会清掉 mtc 解码器：先重建再开口）
            if self.clock_port is not None and self.clock_port.dead:
                self.q.put("时码口已掉线，自动重开（走带基线复位）")
                try:
                    self.clock_port.close()
                except Exception:
                    pass
                self.clock_port = None
                self.sync.reset()
                self.watch.reset()
                if self.mtc is not None:    # 不变量：clock_port 非 None⇒三件套在，
                    self.mtc.reset()        #   守护是防未来新路径破坏（红队 P2-1）
            if (self.ctl is not None and self.sync is not None
                    and self.watch is not None and self.clock_hint
                    and self.clock_port is None):
                try:
                    if self.mtc is None:
                        self.mtc = mtc.Decoder(
                            on_qf=self.sync.on_clock,
                            on_position=self.watch.on_position,
                            on_full=self._on_full_position)
                    self.clock_port = mb.MidiIn(
                        self.clock_hint, lambda n, v: None,
                        on_mtc=self.mtc.feed, on_f8=self.mtc.note_f8,
                        on_sysex=self.mtc.full_frame)
                    self.q.put("时码监听已自动接上：%s"
                               % self.clock_port.name)
                except SystemExit:
                    self.clock_port = None
                    self.mtc = None
            if time.monotonic() - _t0 > 2.0:
                return
            # 定位输出口（成功时 _open_mmc_out 自带一条日志）：双底座都要
            # 自愈——_goto_send 发送失败对两底座统一弃口，只补 Cubase 会让
            # S1 弃口后永不重开，后续跳点因缺口发不出 GOTO
            if (self.facts.get("via_mr") and self.clock_hint
                    and self.mmc_out is None):
                self._open_mmc_out(quiet=True)
            # 键盘自动化口（switcher 门：收发器没起来时键盘口开了也没人
            # 消费——理论边界，ToneSwitcher 构造几乎不失败）
            if self.kb_port is not None and self.kb_port.dead:
                self.q.put("键盘自动化口已掉线，自动重开")
                try:
                    self.kb_port.close()
                except Exception:
                    pass
                self.kb_port = None
                self.kb_err = ""
            if (self.kb_hint and self.kb_port is None
                    and any(rt.switcher is not None
                            for rt in self.insts.values())):
                try:
                    self.kb_port = kbd_auto.RawMidiIn(self.kb_hint,
                                                      self._on_kb_msg)
                    self.kb_err = ""
                    self.q.put("键盘自动化监听已自动接上：%s"
                               % self.kb_port.name)
                except kbd_auto.PortNotFound:
                    pass
            # 翻谱 MIDI 口（WebRemote 内部口，同族受害场景）
            if self.web is not None:
                self.web.try_reopen_midi()
        except Exception as e:
            self.q.put("联动端口自愈异常：%s" % _err(e))

    def _transport_thread(self, action, user=True):
        # 焦点收口在 daw_ctrl.transport 内（还原操作前前台，不再事后
        # 收回本软件——踩钉/手机触发时用户原窗口可能不是本软件）
        if user:
            _user_takeover(self)   # 用户走带动作：作废排队推进/解除全停闩
        elif action in ("play", "resume") \
                and getattr(self, "_advance_blocked", False):
            return                      # 全停静场：自动起播一律放弃
        self._vj_op_at = time.time()   # 本软件走带动作：回零检测守卫窗
        if self.sync is not None:
            if action == "stop" and self.sync.entry_end_pending():
                # 曲终自动停：保留曲终窗口（规则3）；强显保持仍按手动
                # 停止清掉（循环/默认由曲终窗豁免，一遍停交 poll 冻结）
                self.sync.clear_forced()
            else:
                # 手动走带动作：解除曲终窗口（规则5）。play/resume/回零不
                # 提前清强显保持（命令发出到首帧时码之间仍有断流窗，提前清
                # 会被 poll 暂停；交给 on_clock 首帧脉冲清）；pause/stop 立即清
                self.sync.mark_manual(
                    clear_forced=action not in ("play", "resume", "rewind"))
            if action == "rewind":
                # 回零是「操作停走带」不是手动暂停：随后的断流保持循环/
                # 默认背景（规则6）。先按暂停再回零由 _vj_reset_stage 的
                # paused 门保持暂停态，不受影响。
                self.sync.mark_entry_end()
        if action in ("stop", "rewind"):
            # 停止/回零=现场语义切换：在途 C2 预载事务作废（§5.2）
            self._vj_cancel_transaction("取消")
        if action == "play" and self._point_play():
            return
        if action == "rewind" and self._point_rewind():
            self._vj_reset_stage()
            return
        ok = self.ctrl.transport(action)
        if action == "play" and ok and self.watch is not None:
            # 手动「开始」=新播放纪元：清掉上一遍的推进闩/到达闩，否则
            # 自然播完后再点开始/继续，该曲不再自动停走带/推进
            self.watch.reset()
        if action == "rewind":
            if ok and self.watch is not None:
                self.watch.reset()  # 回零=停在零点：纪元复位让显示立即归零，
                                    # 不等下一条时码（播放/暂停无需复位——
                                    # 位置自证）
            # 回零清台：熄屏归黑（或默认 VJ 回落），不再定格在旧视频画面。
            # 与 DAW 送达与否无关——清的是投影画面；GOTO 切点/工程不走此
            # 路（幕间循环不被打断，f6b035d 语义保留）
            self._vj_reset_stage()

    def _vj_reset_stage(self):
        """回零清台（_transport_thread 的 rewind 两路收口处调用）：有默认
        VJ → 回落循环它；否则熄屏归黑。循环槽位与回落中的默认不打断（它们
        是应跨曲目保持的背景，保持到新的 VJ 信号；最后一首曲终后也一样），
        只清一遍停视频的定格画面。先按暂停再回零=保持暂停态（内容与画面都
        不动，用户明确的暂停优先）。OBS 动作走工作线程（与 panic/settings
        同纪律，不占主线程）；state 收敛仅在动作成功时（与 note worker 同
        款纪律——失败画面未动，不撒谎）。"""
        ctl, sync = self.ctl, self.sync
        if ctl is None:
            return
        if sync is not None and sync.video_state == "paused" \
                and sync.manual_paused():
            # 先按暂停再回零：保持用户明确的暂停态（内容与画面都不动）；
            # 自动曲终暂停（manual_paused=False）继续走默认/熄屏清台
            return
        if sync is not None and sync.background_holding():
            return
        target = mb.default_target(ctl.cfg)
        t_mark = getattr(sync, "_last_note", 0.0) if sync is not None else 0.0

        def apply():
            # 排队期间来了新的 VJ 触发（用户按回零同时又发了槽位音符）：
            # 回落不得盖掉更新的意图——回零清台只对「清台那一刻的现场」
            # 负责，晚到的触发才是用户最后一步操作
            if sync is not None \
                    and getattr(sync, "_last_note", 0.0) != t_mark:
                return
            # 回零清台=用户最新意图，允许点亮黑场（此前已发生的熄屏不算更新
            # 意图：代际快照在本次动作之后取；排队期间新到的触发/熄屏才作废）
            if target:
                res = self._show_default_play(
                    target, allow_blackout=True, mark=t_mark,
                    forced=getattr(sync, "_forced", False))
                if res:
                    self.q.put("回零 → 默认 VJ 循环")
                    return
                if res is None:
                    return      # 更新的播放意图（显式触发/熄屏）已接管：不熄屏
                err = ctl.last_error
                if ctl.stop_media():
                    if sync is not None:
                        sync.converge_stopped()   # 画面已黑，状态面同步
                    self.q.put("回零默认回落失败：%s，已熄屏" % err)
                else:
                    self.q.put("回零默认回落失败：%s，熄屏未生效:%s"
                               % (err, ctl.last_error))
                return
            if ctl.stop_media():
                if sync is not None:
                    sync.converge_stopped()

        threading.Thread(target=apply, daemon=True).start()

    def _vj_retry_pending(self):
        """C2 提交让路后的默认上屏重试（看门狗线程，100ms 一轮）：提交
        收尾后补一次。提交失败时旧一遍停不得跨条目/回零续播（R2/R6）。"""
        p = getattr(self, "_vj_default_pending", None)
        if p is None:
            return
        ctl = self.ctl
        if ctl is None:
            return
        target, keep, t_mark, u, pseq, ok_seq = p
        sync = self.sync
        if getattr(self, "_advance_blocked", False) \
                or getattr(self, "_user_seq", 0) != u \
                or getattr(self, "_panic_seq", 0) != pseq \
                or (sync is not None and sync.blackout_active()):
            # 请求之后用户接管/全停/黑场：旧意图作废，不能借重试点亮
            self._vj_default_pending = None
            self._vj_pending_settle = None
            return
        if sync is not None and not keep and sync.manual_paused():
            # DAW 侧手动停/暂停（不走 _user_takeover）：旧默认意图作废，
            # 不得借重试把用户刚冻住的背景重新拉起来（R5）。keep=True
            # 是「手动暂停态换条目」的合法意图：暂停本来就是目标状态
            self._vj_default_pending = None
            self._vj_pending_settle = None
            return
        if getattr(ctl, "_commit_ok_seq", 0) != ok_seq:
            # 期间有提交成功=新视频已上屏：那次提交是更晚的意图，丢弃
            self._vj_default_pending = None
            self._vj_pending_settle = None
            return
        if getattr(ctl, "commit_live", lambda: False)():
            self._vj_pending_settle = None
            return
        now = time.time()
        if getattr(self, "_vj_pending_settle", None) is None:
            # 提交刚收尾：先等一个短窗让「提交成功」路径的 note_seen 落账
            # （成功计数/ _last_note 变化→丢弃），只有失败/取消才在窗后重试
            self._vj_pending_settle = now
            return
        if now - self._vj_pending_settle < 0.2:
            return
        self._vj_pending_settle = None
        self._vj_default_pending = None
        if sync is not None and getattr(sync, "_last_note", 0.0) != t_mark:
            return                  # 提交成功/新 VJ 触发：归它
        threading.Thread(target=lambda: self._show_default_play(
            target, keep_paused=keep, allow_blackout=False, mark=t_mark),
            daemon=True).start()

    def _show_default_play(self, target, keep_paused=False,
                           allow_blackout=False, mark=None, forced=False,
                           guard=None):
        """默认 VJ 上屏统一口（规则 1/2/6/7/8）：先把 sync 落成回落态，再
        动 OBS——poll 的暂停分支不会在换切窗口把刚上屏的 D 冻住；换切期间
        若被 poll 暂停且不是用户暂停则补一次 PLAY 自愈；失败还原状态面
        （画面未动不撒谎）。返回 True=已上屏 / False=失败 / None=被更新
        的播放意图（显式触发/熄屏递增代际）或有效 C2 提交在途作废——调用
        方不得再按失败兜底熄屏，否则会把新意图的新画面黑掉。
        keep_paused=上屏后立即暂停（手动暂停态换条目的 R2 让位：内容换新、
        暂停保持）；allow_blackout=回零清台是用户最新意图，允许点亮黑场；
        mark=调用方检查时的 _last_note 快照（调用方检查→本函数之间完成的
        新触发必须作废本次默认上屏）；forced=网页强显（走带停着也保持播，
        走带启动/暂停停止/黑场/新信号即清，之后回归 R5）；
        guard=可选作废判定回调（强显默认档在飞被后续取消时透传给
        ctl.show_default 回滚）。"""
        ctl, sync = self.ctl, self.sync
        if ctl is None:
            return False
        self._vj_default_pending = None     # 新请求取代旧的重试意图
        self._vj_pending_settle = None
        gen = getattr(ctl, "_media_gen", None)   # 先于黑场检查快照
        u = getattr(self, "_user_seq", 0)
        p = getattr(self, "_panic_seq", 0)
        ok_seq = getattr(ctl, "_commit_ok_seq", 0)
        if sync is not None and not allow_blackout \
                and sync.blackout_active():
            return None            # 显式黑场优先：不抢先上屏（R4）
        if mark is not None and sync is not None \
                and getattr(sync, "_last_note", 0.0) != mark:
            return None            # 调用方之后已有新触发：归它
        prev = None
        t_mark = mark if mark is not None else (
            getattr(sync, "_last_note", 0.0) if sync is not None else 0.0)
        if sync is not None:
            with sync._lock:
                prev = (sync.video_state, sync.current_video,
                        sync._fallback_active, sync._manual_paused,
                        sync._end_stop_at, getattr(sync, "_forced", False))
            sync.fallback_start(target, forced=forced)    # 状态先行：含
            #                     _manual_paused 清位
        busy = [False]
        if guard is None:
            ok = ctl.show_default(guard_gen=gen, busy=busy, pause=keep_paused)
        else:
            ok = ctl.show_default(guard_gen=gen, busy=busy, pause=keep_paused,
                                  guard=guard)
        if not ok:
            # 有效提交在途时任何默认上屏失败都按「让路」：屏上可能正是
            # 提交中新开的视频，按业务失败兜底会把它熄掉；提交失败后
            # 回落看守会重试（文件真缺则下一拍按业务失败收敛）
            superseded = (getattr(ctl, "_media_gen", None) != gen
                          or busy[0]
                          or (guard is not None and not guard())
                          or getattr(ctl, "commit_live",
                                     lambda: False)())
            if sync is not None:
                with sync._lock:
                    # 只在状态面仍是我们刚落的回落态时还原——期间新触发
                    # 的 note_playing / poll 的暂停已改现场则不得覆盖
                    if (sync.video_state == "playing"
                            and sync._fallback_active is True
                            and sync.current_video == target):
                        (sync.video_state, sync.current_video,
                         sync._fallback_active, sync._manual_paused,
                         sync._end_stop_at, sync._forced) = prev
            if busy[0] and sync is not None:
                # 有效提交让路：记住意图（连同用户/全停代际与提交成功计数），
                # 提交失败/取消后由 _watch 重试一次；成功则丢弃
                self._vj_default_pending = (target, keep_paused, t_mark,
                                            u, p, ok_seq)
            return None if superseded else False
        if sync is not None:
            if not allow_blackout and sync.blackout_active():
                # 补屏往返期间 102/全停到达：状态面归黑，并撤掉可能刚被
                # 本函数重新打开的 D（否则黑场被默认盖到下一次信号）
                sync.blackout()
                try:
                    ctl.stop_media()
                except Exception:
                    pass
                return None
            if keep_paused:
                # pause 已在 show 的 ctl 锁内按 D 源名完成（不会打到
                # 之后换上的新 cue）；这里只落状态面
                with sync._lock:
                    if sync.current_video == target and sync._fallback_active:
                        sync.video_state = "paused"
                        sync._manual_paused = True
                        sync._forced = False
                self._vj_default_pending = None
                return True
            try:
                with sync._lock:
                    # 只自愈「换切窗被 poll 冻住」这一种：用户手动暂停
                    # （manual_paused）期间不得把暂停解除（R5）；状态面
                    # 已被新触发改走也不抢
                    ours = (sync.video_state == "playing"
                            and sync._fallback_active
                            and sync.current_video == target
                            and not sync._manual_paused)
                if ours and ctl.media_state() == "OBS_MEDIA_STATE_PAUSED":
                    ctl.resume_media()     # 换切窗内被 poll 暂停：自愈
            except Exception:
                pass
        self._vj_default_pending = None
        return True

    def _vj_leave_entry(self):
        """换条目（换歌/切定位点/换工程）时，上一条目的一遍停视频不跨段
        续播：有默认 VJ 就换成它，回落态与循环槽位不打断（默认背景与幕间
        循环本就跨段保持）。不清一遍停视频则曲终暂停在最后一帧的旧视频
        会等下一曲恢复走带后续播尾巴，默认背景迟迟不上屏（真机 12-05：
        视频长度≈曲长时每次都命中）。走默认源预载换切（规则 7/8），OBS
        动作在工作线程，不占调用线程。先暂停再切条目=保持暂停（R5）。"""
        ctl, sync = self.ctl, self.sync
        if ctl is None or sync is None:
            return
        manual_paused = (sync.video_state == "paused"
                         and sync.manual_paused())
        if not sync.one_shot_playing():
            return          # 回落中的默认/循环槽位本就跨段保持
        target = mb.default_target(ctl.cfg)
        if not target:
            return
        t_mark = getattr(sync, "_last_note", 0.0)
        # 同一拍里 _advance 与 _switch 都会调本方法（列表尾推进/自动链进）：
        # 后者接管，避免两个线程各发一次默认换切（多一次无谓 RESTART）
        self._vj_leave_seq = getattr(self, "_vj_leave_seq", 0) + 1
        seq = self._vj_leave_seq

        def apply():
            # 排队期间来了新的 VJ 触发（用户换条目同时又发了槽位音符）：
            # 回落不得盖掉更新的意图（与 _vj_reset_stage 同口径）
            if getattr(sync, "_last_note", 0.0) != t_mark \
                    or seq != getattr(self, "_vj_leave_seq", 0):
                return
            # 手动暂停：内容也要让位（旧一遍停不得跨条目），但保持暂停；
            # 强显保持随默认让位继承（停走带时新默认不被 poll 冻首帧）
            res = self._show_default_play(
                target, keep_paused=manual_paused, mark=t_mark,
                forced=getattr(sync, "_forced", False))
            if res:
                self.q.put("换条目 → 默认 VJ 循环")
            elif res is not None:
                self.q.put("换条目默认回落失败：%s" % ctl.last_error)

        threading.Thread(target=apply, daemon=True).start()

    def _vj_handler(self):
        """常驻 VJ 音符处理器（只依赖 ctl/sync，不依赖 MidiIn）：VJ 链
        构造时无条件建一次；MidiIn 开/热切/自愈都复用它。网页强显因此在
        未配 VJ 端口时也可用，端口重开不丢 C2 事务状态。"""
        h = getattr(self, "_vj_note", None)
        if h is None and self.ctl is not None and self.sync is not None:
            h = self._vj_note = mb.note_handler(
                self.ctl, self.sync, report=self.q.put,
                on_force_default=self._vj_force_default)
        return h

    def _vj_force_default(self, target, guard=None):
        """强显默认档（note_handler force 事件回调）：走统一默认上屏口，
        允许点亮黑场、落 forced 保持（停走带时也能播）；guard 透传取消
        判定（强显在飞被后续操作作废时回滚）。"""
        return self._show_default_play(target, allow_blackout=True, forced=True,
                                       guard=guard)

    def _vj_force_show(self, note):
        """VJ 页每格「强显」（/vjshow 端点，Tk 线程）：校验后把请求投给
        note_handler 的 .force_show（同步取消 C2 事务 + 同 worker 串行），
        不在主线程碰 OBS 网络。返回 None=已受理；str=错误文案。"""
        if self.ctl is None or self.sync is None:
            return "VJ 服务未就绪"
        if not isinstance(note, int) or not 72 <= note <= 101:
            return "参数应为 note(72..101)"
        if not isinstance(mb.NOTE_MAP.get(note), str):
            return "该槽位不是视频"
        if hasattr(self.ctl, "is_connected") and not self.ctl.is_connected():
            return "OBS 未连接"
        handler = getattr(self, "_vj_note", None)
        if handler is None:
            port = getattr(self, "port", None)
            handler = getattr(port, "_on_note", None) if port is not None \
                else None
        if handler is None or not hasattr(handler, "force_show"):
            return "VJ 触发服务未就绪"
        if not handler.force_show(note):
            return "强显请求未受理"
        return None

    def _vj_cancel_transaction(self, why, before=None):
        """C2 预载事务取消（停止/回零/全停/换工程/熄屏同源）：不让
        迟到的 C2 off 把旧目标推上屏，也不让 C2 卡在按住态。
        before=走带停止沿时戳：沿之后才开的新事务不取消（断流识别延迟
        内的合法新预载）。"""
        port = self.port
        fn = getattr(self, "_vj_note", None)
        if fn is None:
            fn = getattr(port, "_on_note", None) if port is not None else None
        cb = getattr(fn, "cancel_transaction", None)
        if cb is not None:
            try:
                if before is None:
                    cb(why)
                else:
                    cb(why, before=before)
            except Exception as e:
                self.q.put("C2 事务取消异常：%s" % _err(e))

    def _cur_point_entry(self):
        """指针条目解析：属定位点模式且正是已装载工程时返回 entry，否则
        None（整曲歌/工程未对位/无指针/库缺项）——点感知走带的共用闸。"""
        i = self.cur
        if i is None or not (0 <= i < len(self.pl_keys)):
            return None
        entry = self._resolve_entry(self.pl_keys[i])
        if entry is None or entry["point"] is None \
                or self.cur_song_path != entry["path"]:
            return None
        return entry

    def _point_play(self):
        """定位点歌曲的「开始」：停→GOTO 段起点→原地起播。通用 play 的
        键序是停→回零→播（mr_ctrl.SEQ），回零把光标打回工程头——整曲模式
        即「从头播」，定位点模式必须改走段起点。按钮/_auto_play/_goto_worker
        的 play_after 三路都汇到 _transport_thread，在此收口一次全适配。
        非定位点情形回 False 走通用路径；mmc 未就绪时 GOTO 告警降级为
        原地起播（不回通用路径——回零到工程头更错）。"""
        entry = self._cur_point_entry()
        if entry is None:
            return False
        if self._transport_state() != "stopped" \
                and self.ctrl.transport("stop") is False:
            return True     # 停止未送达：不起播（GOTO 在播放中被 DAW 忽略）；
                            # 已停态不发停止——S1 停止键是开关，停了再停反起播
        pre = self.mtc.position() if self.mtc is not None else None
        if pre is None or abs(pre - entry["point"]["start"]) > 0.1:
            # 已停/定位会补发全帧时码：pre 即停泊位——已在段起点（切换/
            # 自动播放链路刚 GOTO 过）就不再定位，免同位 GOTO 的「未响应」
            # 误报（位置不变≠链路断）
            self._goto_send(entry["point"]["start"], entry["display"])
            time.sleep(0.15)   # GOTO 落地缓冲：START 抢在 DAW 处理 MMC 前
                               # 会从旧光标位起播，定位白做（宁稳勿快）
        if self.watch is not None:
            self.watch.reset()      # 全停抑制闩（suppress 的 _fired）随手动
            #   重播解除：残留=本段播完不停走带不推进，空档素材漏出
            self._reseed_landed(entry["point"]["start"])  # 同位不补帧/竞态
        self.ctrl.transport("resume")
        return True

    def _point_rewind(self):
        """定位点歌曲的「回零」：回段起点（GOTO）而非工程头。通用回零的
        RTZ 落工程头后，位置对位会把位置判成段前空档→指针置空（NOW 退化
        裸工程名、进度冻结、后续「继续」从段前素材起播）。按钮走 _transport，
        踩钉/网页/APP 的回零同径在此收口。"""
        entry = self._cur_point_entry()
        if entry is None:
            return False
        if self._transport_state() != "stopped" \
                and self.ctrl.transport("stop") is False:
            return True     # 停止未送达：不定位（播放中 GOTO 被 DAW 忽略）
        pre = self.mtc.position() if self.mtc is not None else None
        if pre is None or abs(pre - entry["point"]["start"]) > 0.1:
            self._goto_send(entry["point"]["start"], entry["display"])
        if self.watch is not None:
            self.watch.reset()  # 显示立即归段零（同通用回零的纪元复位；
                                # 段坐标 duration/left 原样保留）
            self._reseed_landed(entry["point"]["start"])  # 同位不补帧/竞态
        return True

    def _persist_config(self, **kv):
        try:
            cfg = _load_config()
            cfg.update(kv)
            _save_config(cfg)
        except (ValueError, OSError, RuntimeError) as e:
            self.q.put("配置保存失败：%s" % e)

    # ---- 移动端遥控 ----

    def _web_config_payload(self, **fields):
        """webRemote 持久化载荷：设备表永远取注册表现值（网页认领随时在改，
        不能被设置页的旧快照覆盖），其余字段取调用方给的最新值。"""
        cfg = dict(self.web_cfg)
        cfg.update(fields)
        if self.web is not None:
            cfg["devices"] = self.web.registry.snapshot()
        return cfg

    def _persist_web_remote(self):
        # 注册表 on_change 经 calls 队列到主线程；设置页保存也走这里合流
        self._persist_config(webRemote=self._web_config_payload())

    def _apply_web(self):
        """设置页改了遥控配置后热应用（热点 PS 调用要数秒，后台线程跑）。"""
        if self.web is None:
            self.q.put("移动端遥控模块未就绪：重启程序后生效")
            return
        wc = self.web_cfg

        def run():
            try:
                self.web.apply(enabled=bool(wc.get("enabled")),
                               serverPort=wc.get("serverPort"),
                               appPort=wc.get("appPort"),
                               taskerPort=wc.get("taskerPort"),
                               midiIn=str(wc.get("midiIn") or ""),
                               mode=wc.get("mode"),
                               ip=str(wc.get("ip") or ""),
                               authToken=str(wc.get("authToken") or ""),
                               hosts=tuple(wc.get("hosts") or ()),
                               turnSilenceMs=wc.get("turnSilenceMs"))
            except Exception as e:
                self.q.put("移动端遥控应用失败：%s" % _err(e))

        threading.Thread(target=run, daemon=True).start()

    def _web_shutdown(self):
        try:
            if self.web is not None:
                self.web.shutdown()
        except Exception:
            pass

    # ---- 主线程轮询：日志 + 跨线程调用 ----

    def _on_ui_error(self, exc, val, _tb):
        """Tk 回调异常统一进日志框：noconsole 下无 stderr，不接就"点了没反应"。"""
        self.q.put("界面异常：%s：%s" % (exc.__name__, val))

    def _log_direct(self, msg):
        """异常兜底直投：不经 self.q（排水链自身故障时再投 q 会自馈），
        内存环形与文件日志双写。"""
        try:
            self.log_ring.append((time.time(), msg, _log_lv(msg)))
            if _FILE_LOG is not None:
                _FILE_LOG.put(msg, _log_lv(msg))
        except Exception:
            pass

    def _run_call(self, fn):
        """执行单个跨线程回调：tag 供看门狗取证；按 BaseException 捕——
        MidiIn 端口降级抛 SystemExit，不在 Exception 之列，py3.14 实测漏
        过去会冲出 mainloop 终止进程（report_callback_exception 都不经过
        =闪退），而不是旧注释误记的「仅排水链死亡」。"""
        self._hb_tag = getattr(fn, "__name__", "<lambda>")
        try:
            fn()
        except BaseException as e:
            self._log_direct("动作执行异常（已恢复）：%s: %s"
                             % (type(e).__name__, _err(e)))
        self._hb_tag = ""

    def _drain_calls(self):
        """跨线程 GUI 调用队列的快速排空（50ms 独立循环）。踩钉动作从设备
        桥线程入队到执行最坏只等一个排空周期；原来搭在 400ms 状态轮询车上，
        演出中踩一脚最坏等 400ms 才起效。紧急队列（全停）优先——停摆积压
        恢复后全停必须先于陈旧普通指令；普通批次先合流（幂等回调恢复后
        成批重复，只执行最后一次）。"""
        self._hb = time.monotonic()     # 喂看门狗心跳
        self._stack_sent.feed()         # 续 C 级栈哨兵计时窗
        # 执行普通批期间用户动作可能刚入队：多排两轮再执行自动推进，
        # 保证「更早入队的用户动作」不输给曲终推进（乱序=自动抢切/起播）
        for _ in range(3):
            while self.calls_urgent:
                self._run_call(self.calls_urgent.popleft())
            batch = []
            while True:
                try:
                    batch.append(self.calls.get_nowait())
                except queue.Empty:
                    break
            if not batch:
                break
            for fn in stallguard.coalesce(batch, {"_persist_web_remote"}):
                self._run_call(fn)
        # 自动推进最后执行：独立 deque 不可淘汰。只有普通/紧急队列确实
        # 清空才跑——三轮预算耗尽仍有积压（回调继续入队/用户新动作）时
        # 留到下一周期，不能让推进反超更早入队的用户动作
        if self.calls_urgent or not self.calls.empty():
            self.root.after(50, self._drain_calls)
            return
        while self.calls_advance:
            self._run_call(self.calls_advance.popleft())
        self.root.after(50, self._drain_calls)

    def urgent(self, fn):
        """紧急 GUI 调用（全停安全阀）：插队到普通指令前执行。"""
        self.calls_urgent.append(fn)

    def _tick(self):
        self._hb = time.monotonic()     # 喂看门狗心跳
        self._stack_sent.feed()         # 续 C 级栈哨兵计时窗
        self._hb_tag = "_tick_body"
        try:
            self._tick_body()
        except BaseException as e:
            # 轮询循环绝不允许死（死一次=状态/队列全部冻结）；按
            # BaseException 捕：SystemExit 在 py3.14 实测会冲出 mainloop
            # 终止进程（report_callback_exception 都不经过），必须就地吞掉
            self._log_direct("状态刷新异常（已自动恢复）：%s" % _err(e))
        self._hb_tag = ""
        self.root.after(400, self._tick)

    def _tick_body(self):
        if (self._pending_switch is not None and self.ctrl is not None
                and not self.ctrl.busy):
            k = self._pending_switch
            self._pending_switch = None
            if k in self.pl_keys:      # 排队期间被它端删掉则弃
                self._switch(self.pl_keys.index(k), "排队")
                                            # busy 期间用户点的歌，完成后接续执行
        self._check_goto_ack()
        ped = self.pedal
        if (ped is not None and not ped.muted
                and ((ped.hint and not ped.connected)
                     or (ped.hid_binds and ped.device_hint
                         and not ped.bridge.running))   # HID 泵死了也重拉，
                and time.monotonic() > self._pedal_retry):  # 此前只盯 MIDI 口
            self._pedal_retry = time.monotonic() + 10
            if ped.try_open():
                self.q.put("CC 踩钉已连接：%s" % ped.name)
        # 联动端口自愈（同款 10s 节奏，monotonic 计时）：启动早于 loopMIDI/
        # 端口迟到的场景，配置过的口（VJ/时码/MMC/键盘/翻谱）后台补开，
        # 不再要求重启本软件
        if time.monotonic() > self._link_heal_at:
            self._link_heal_at = time.monotonic() + 10
            self._heal_link_ports()
        self._tick_banner()
        # 日志排水（纯数据）：内存环形喂新前端日志页，异步线程落文件日志；
        # 级别由产生端定级（_log_lv），消费端不重判
        while True:
            try:
                msg = self.q.get_nowait()
            except queue.Empty:
                break
            self.log_ring.append((time.time(), msg, _log_lv(msg)))
            if _FILE_LOG is not None:
                _FILE_LOG.put(msg, _log_lv(msg))   # 文件日志（异步线程）

    def _transport_state(self):
        """走带三态：playing=时码 QF 活跃；paused=收过时码但已断流；
        stopped=从未收到（未发时码工程无从判断，按未播放）。"""
        w = self.watch
        if w is None or self.ctrl is None:
            return "stopped"
        if w.is_transport_live():
            return "playing"
        return "paused" if w.ever_live() else "stopped"

    def _need_adopt(self, cur_e, want, name):
        """是否需要对位采纳：指针条目与标题漂移，或装载态丢失（切换超时/
        重启恢复未成——此时 want==name，光比名字会永远跳过，映射/段时长
        不补）。want is None 不在此判：外层 _adopted_name 去重只采纳一次，
        在此无条件 True 会让 400ms 轮询无限重复游离/重采。装载在途由
        _adopt_pending 的 (path, gen) 挡住——按 gen 精确匹配，同路径的新
        装载不会被旧装载的清理误放行。"""
        if want is not None and want != name:
            return True
        pend = self._adopt_pending
        return (cur_e is not None and want == name
                and self.cur_song_path != cur_e["path"]
                and not (isinstance(pend, tuple)
                         and pend[0] == cur_e["path"]))

    def _vj_point_changed(self):
        """条目/段指针变更的 VJ 收口（adopt/手动跟随/按位置重对位共用）：
        上一条目的一遍停视频让位默认（规则2）。不补曲终标记——本方法
        多为纯指针记账（播放中按位置对位/空档重选），曲终标记只由真正
        的条目结束路径打，否则随后的手动停止会被误当曲终、背景不冻结（R5）。"""
        if self.sync is not None:
            self._vj_leave_entry()

    def _adopt_entry(self, i, key, e):
        """按已指对的条目落位并异步装载（tick 装载缺失补、裸条目快路径
        共用）：清槽+代际、作废旧工程段坐标、预载名对齐。不动时长——
        装载半程按条目计算。"""
        self.cur = i
        with self._load_lock:   # 清空+代际递增原子化（同 _switch）
            self._clear_inst_slots()
            self.cur_point_id = None
            self._load_gen = getattr(self, "_load_gen", 0) + 1
            gen = self._load_gen
        if self.watch is not None and self.cur_song_path != e["path"]:
            # 跨工程采纳：旧工程绝对秒立即作废——装载 IO 窗口（网络盘
            # 秒级）内不得拿旧位置参与新工程对位/显示；裸条目同样要清
            # （旧时长会让新工程首个 QF 立即误判播完）
            self.watch.reset()
            self.watch.set_duration(0, 0.0)
        self._adopt_pending = (e["path"], gen)   # 装载在途去重（见 tick）
        self._adopted_load(key, gen)
        # 手动跟随也是「当前条目」变更：cue 带错歌名=谱面放错，预载
        # 与切歌路径同口径（定位点条目=点名）
        _score_preload(self, _score_name(e))
        self._vj_point_changed()     # 旧条目一遍停让位默认（规则2）

    def _adopt(self, name, changed=True):
        """手动跟随：Cubase 里的工程被人工变更（横幅发现标题对不上指针）
        → 按标题对位播放列表。命中=采纳：指针立即就位，时长/音色映射 IO
        后台装载（网络盘工程库时主线程 400ms 轮询链上做整文件读=无界卡顿，
        审计 D 项）；未命中=游离：清指针回第一首兜底、清映射、计时器清零
        （时长 0=未知=永不推进，防旧时长误切）。只改状态，不碰窗口不抢
        焦点；播放列表未载入不动。
        changed=打开的工程真的换了（标题变过）才归零移调；本函数也会因
        「工程没变、只是播放列表被编辑」被调到，那时不得动移调。"""
        if not self.pl_keys:
            return
        if changed:
            # DAW 里手开工程=用户接管：作废排队推进并解除全停闩
            _user_takeover(self)
        cur_e = (self._resolve_entry(self.pl_keys[self.cur])
                 if self.cur is not None and self.cur < len(self.pl_keys)
                 else None)
        # 短路只认「指针对且装载态也在」：切换超时/重启后指针可能已指对
        # 条目而 cur_song_path 为空（装载从未落账），此时提前返回=映射/时长
        # 永远不补，播放时琴上没音色（真机 12-04 首切超时现场）
        if cur_e is not None and cur_e["song_name"] == name \
                and self.cur_song_path == cur_e["path"]:
            return          # 当前条目（含定位点）即该工程：指针已对，不重采
        if changed:
            self._shift_reset()
        # 命中按位置感知取段：多段工程标题只对得出工程名，播放列表序首个
        # 只是猜——光标所在段（MTC 现值）先于首个；位置未知/段间空档回落
        # 首个（同旧口径）。预载与指针在采纳时刻即对齐（分叉根修），名字
        # 的最终权威仍是 cue 即时反查（_score_cue_name）
        pos = self.mtc.position() if self.mtc is not None else None
        hit = None
        for i, k in enumerate(self.pl_keys):
            e = self._resolve_entry(k)
            if e is None or e["song_name"] != name:
                continue
            if hit is None:
                hit = (i, k, e)
            if e["point"] is not None and pos is not None \
                    and points.contains(e["point"], pos):
                hit = (i, k, e)
                break
        if hit is not None:
            i, k, e = hit
            self._adopt_entry(i, k, e)
            self.q.put("已跟随手动打开：《%s》" % name)
            return
        self.cur = None
        self.cur_song_path = None
        self.cur_point_id = None
        self._adopt_pending = None
        self._clear_inst_slots()
        if self.watch is not None:
            self.watch.reset()
            self.watch.set_duration(0, 0.0)   # 游离歌坐标未知：左偏移一并清
        _score_preload(self, None)             # 游离：清歌名，cue 不再带旧名
        self.q.put("《%s》不在播放列表：不自动推进，NEXT 置空" % name)

    def _adopted_load(self, key, gen):
        """_adopt 的装载半程（后台线程）：读时长+音色映射（整文件 IO）。
        gen 由调用方在 _load_lock 内递增后传入；写回时锁内复核——「校验后
        写入」的 TOCTOU 窗（装载完成与切歌清空的交错=跨歌错装）靠同锁
        原子化关闭。写状态均为无锁属性/GIL 原子（_switch_done 同款）。"""
        e = self._resolve_entry(key)
        if e is None:
            self._adopt_pending = None   # 条目已删：清在途标记防 tick 卡住
            return
        path = e["path"]
        pt = e["point"]

        def run():
            try:
                if pt is not None:      # 定位点条目：段区间，不动 durations
                    d, left = pt["end"] - pt["start"], pt["start"]
                else:
                    d_file, left = _read_span(path)
                    d = self.durations.get(key) or d_file or 0.0
                pid = pt["id"] if pt is not None else None
                loaded = self._load_inst_slots(path, pid)
                with self._load_lock:
                    if gen != self._load_gen:
                        return          # 已被更新的一次装载/切歌取代
                    if pt is None:
                        self.durations[key] = d
                    if self.watch is not None:
                        self.watch.reset()  # 纪元闭合同 _switch_done：装载
                        #   半程的 IO 窗口里旧工程可能还在播（尾流 QF 重灌
                        #   位置），提交时刻复位兜住，旧位置不得穿越新歌
                        #   坐标系
                        if pt is None:
                            self.watch.set_duration(d, left)   # 位置自证
                        else:
                            # 定位点段坐标不在此装载：手动打开的工程停在
                            # 任意光标处，首个点条目未必含真实位置——主线程
                            # _repick_by_position 已按位置选段，此处再写会与
                            # 它竞态互相覆写（时长 0=推进暂闭，对位 tick 随后填）
                            self.watch.set_duration(0, 0.0)
                    for ipid, s in loaded.items():
                        rt = self.insts.get(ipid)
                        if rt is not None:   # 期间热重载移除：丢弃该段
                            rt.slots = s
                    self.cur_song_path = path
                    self.cur_point_id = pid
            except Exception as e:
                self.q.put("音色映射装载失败：%s" % _err(e))
            finally:
                # 按 (path, gen) 精确清理：同路径的新装载有自己的 gen，
                # 不被旧装载放行；异常路径也兜住，防 tick 永久卡住
                if self._adopt_pending == (path, gen):
                    self._adopt_pending = None
        threading.Thread(target=run, daemon=True).start()

    def _reload_entry_slots(self, e):
        """按条目粒度同步重装载音色映射（主线程；sidecar 小文件）。同工程
        点间切换的唯一槽位装载口：代际递增作废在途后台装载，提交前锁内
        复核防旧结果覆写。e= _resolve_entry 产物（point=None=工程级）。"""
        pid = e["point"]["id"] if e["point"] else None
        with self._load_lock:
            self._load_gen = getattr(self, "_load_gen", 0) + 1
            gen = self._load_gen
        loaded = self._load_inst_slots(e["path"], pid)
        with self._load_lock:
            if gen != self._load_gen:
                return          # 已被更新的装载/切歌取代：由后来者落位
            for ipid, s in loaded.items():
                rt = self.insts.get(ipid)
                if rt is not None:           # 期间热重载移除：丢弃该段
                    rt.slots = s
            self.cur_song_path = e["path"]
            self.cur_point_id = pid
            self._bump_switchers()   # 作废队列里旧代际槽位请求（防旧音色迟到）

    def _repoint(self, j, e, why):
        """指针改指同工程点条目 j（时长缓存复用；音色映射按点粒度重装载
        ——set_duration 不复位——时码绝对值自证）。日志只在走带停止时记
        （DAW 循环播放跨界会按循环周期刷屏）。"""
        self.cur = j
        self.watch.set_duration(e["point"]["end"] - e["point"]["start"],
                                e["point"]["start"])
        self._reload_entry_slots(e)
        self._vj_point_changed()
        if not self.watch.is_transport_live():
            self.q.put("%s：《%s》" % (why, e["display"]))

    def _repick_by_position(self, name, pos):
        """定位点指针随 DAW 位置对位（播放与手动拖光标同一路径，400ms
        tick；GOTO 在途（_goto_ack 1.2s 窗）不动——位置即将跳变，程序
        跳转是权威）：
        ①当前点条目区间含位置→不动（重复区间设计的稳定锚，不振荡）；
        ②否则指到同工程「含位置的播放列表序首个」点条目；
        ③位置在段间空档→指到同工程点条目中「起点≤位置」的播放列表序
          最后一个（=节目序最靠后的已进入段，NEXT=首个未进入的条目）；
          空档内段坐标清零——空档起播不属于任何段，推进暂闭（防「位置
          已过段尾」被误判唱完而杀掉手动播放），回段内由①/②恢复；
        ④位置在本工程全部点起点之前→指针置空（NOW 裸工程名、NEXT 空，
          「下一首」回当前打开工程的首个条目），位置进入任一段后自动恢复。
        指针在他曲条目上不动（归 _adopt 按 DAW 标题对位）。返回是否
        移动了指针。"""
        if pos is None or self.watch is None or not self.pl_keys \
                or self._goto_ack is not None:
            return False
        if getattr(self, "_advance_pending", None) is not None:
            # 曲终推进已排入独立不可淘汰队列：指针暂不重选（只有 _advance 执行/
            # 用户接管会清 pending，无需时间兜底）
            return False
        w = self.watch
        if w.armed and not w.fired() and w.duration > 0 \
                and w.played() >= w.duration \
                and (w.is_transport_live() or w.since_live() <= 0.5):
            return False    # 播过段尾且 QF 刚断（≤0.5s 缓冲）：停止→确认→
            #   推进协议在途（含 3 次停止重试窗）——此刻换段坐标会把
            #   「停止→已播 0 秒不切换」打成 tick/poll 相位赌局的随机死锁。
            #   缓冲盖住 live 翻假到 _goto_ack 置位的交接缝（poll 100ms +
            #   calls 50ms）；闩闭合（_fired）后的排队窗由 _advance_pending
            #   单独挡（全停抑制时指针仍可自由移动）
        # 推进闩闭合后仍可能「已判定、未消费」：_on_watch_finished 已置
        # pending，_advance 消费即清——此窗内指针不得改（否则排队任务
        # 按条目守卫静默丢弃，段界漏推进）
        cur_e = (self._resolve_entry(self.pl_keys[self.cur])
                 if self.cur is not None and 0 <= self.cur < len(self.pl_keys)
                 else None)
        if cur_e is not None and cur_e["song_name"] != name:
            return False        # 指针在他曲：标题对位（_adopt）的职责
        pt = cur_e["point"] if cur_e is not None else None
        if pt is not None and points.contains(pt, pos):
            if w.duration <= 0:     # 空档清零后回到段内：静默恢复段坐标
                w.set_duration(pt["end"] - pt["start"], pt["start"])
            return False                        # ①当前段含位置：指针已对
        same = []                               # 同工程点条目（播放列表序）
        for j, k in enumerate(self.pl_keys):
            e = self._resolve_entry(k)
            if e is not None and e["song_name"] == name \
                    and e["point"] is not None:
                same.append((j, e))
        if not same:
            return False    # 本工程无点条目（未启用/裸条目模式）：不重选
        for j, e in same:                       # ②含位置的首个
            if points.contains(e["point"], pos):
                if j != self.cur:
                    self._repoint(j, e, "按位置对位")
                    return True
                return False
        best = None                             # ③空档：起点≤位置的最后一个
        for j, e in same:
            if e["point"]["start"] - points.FRAME_TOL <= pos:
                best = (j, e)
        if best is not None:
            j, e = best
            if j != self.cur:
                self.cur = j
                w.set_duration(0, 0.0)          # 空档：推进暂闭（注③）
                self._vj_point_changed()        # 旧段一遍停让位默认（规则2）
                if not w.is_transport_live():
                    self.q.put("空档对位：《%s》" % e["display"])
                return True
            if w.duration > 0:                  # 已在最后进入段但位置在空档
                w.set_duration(0, 0.0)          #   ——同样暂闭推进
            return False
        if self.cur is not None:                # ④位置在全部起点之前
            self.cur = None
            w.set_duration(0, 0.0)
            self._vj_point_changed()        # 旧段一遍停让位默认（规则2）
            if not w.is_transport_live():
                self.q.put("位置在《%s》全部定位点之前：指针置空" % name)
            return True
        return False

    @staticmethod
    def _now_entry_display(cur_e, name, pos):
        """NOW 显示名（与 NEXT/播放列表同一套名字）：指针条目属当前工程
        且（定位点）段区间含位置 → 条目显示名「工程 · 点名」；裸条目直接
        认；空档（位置不在任何段内=没有定位点在播）、无时码（指针只是按
        标题猜的，不当事实显）与指针不属本工程 → None（调用方回落裸工程
        名，不说谎）。"""
        if cur_e and cur_e["song_name"] == name:
            p = cur_e["point"]
            if p is None or (pos is not None and points.contains(p, pos)):
                return cur_e["display"]
        return None

    def _tick_banner(self):
        """对位引擎与 /state 快照源（400ms 随 tick）：NOW=实际打开的工程
        （外部手动改工程自动跟随对位播放列表，见 _adopt）；产出快照的
        hasProj/projName 与 nextIdx，进度/剩余等由 build_snapshot 从业务态
        独立计算。"""
        has_proj = False
        proj_name = None
        if self.ctrl is not None:
            if self.ctrl.busy:
                has_proj = True      # 切歌中=过渡态（busy 标志本身上快照）
            else:
                ws = daw_ctrl.current_project()
                has_proj = bool(ws)
                if ws:
                    name = daw_ctrl.project_name_from_title(ws[1])

                    def _want():
                        return (self._resolve_entry(self.pl_keys[self.cur])
                                if self.cur is not None
                                and self.cur < len(self.pl_keys) else None)

                    cur_e = _want()
                    want = cur_e["song_name"] if cur_e else None
                    # 手动跟随：标题变化或与指针漂移（人工在 DAW 开了别的
                    # 歌、播放列表被编辑）或装载态丢失 → 按标题对位播放列表
                    # （_adopt），采纳后 want 重取；busy 走上面的过渡分支，
                    # 不与切歌流程抢跑。
                    need = self._need_adopt(cur_e, want, name)
                    if name != self._adopted_name or need:
                        changed = name != self._adopted_name   # 先取再写
                        self._adopted_name = name
                        if need:
                            if want is not None and want == name:
                                # 装载态丢失：指针已指对条目，按它补装载
                                # （不按标题重选条目；同名多文件不冒险）
                                if cur_e is not None and                                         self._project_name_unique(cur_e):
                                    self._adopt_entry(self.cur,
                                                      cur_e["key"], cur_e)
                                    self.q.put("已跟随手动打开：《%s》"
                                               % name)
                            else:
                                self._adopt(name, changed)
                            cur_e = _want()
                            want = cur_e["song_name"] if cur_e else None
                    # 定位点随位置对位：DAW 位置落在哪个点的区间里，指针
                    # /NEXT 就按哪个点算（含位置稳定锚+空档跟随+全部起点
                    # 之前置空，见 _repick_by_position 注）
                    pos = self.watch.position() \
                        if self.watch is not None else None
                    if pos is not None and self._repick_by_position(name, pos):
                        cur_e = _want()
                        want = cur_e["song_name"] if cur_e else None
                    # 下一首目标（PC 按钮/移动/网页三面单一来源）：指针置空
                    # （位置对位④）时回当前打开工程的首个条目——与 _next 同
                    # 口径；找不到（游离）兜节目单头，与 _next 的回落一致
                    self._next_idx = None
                    if self.pl_keys:
                        if self.cur is None:
                            self._next_idx = 0
                            for i, k in enumerate(self.pl_keys):
                                e2 = self._resolve_entry(k)
                                if e2 is not None \
                                        and e2["song_name"] == name:
                                    self._next_idx = i
                                    break
                        elif self.cur + 1 < len(self.pl_keys):
                            self._next_idx = self.cur + 1
                    # NOW 与 NEXT/播放列表同一套名字：指针条目属当前工程且
                    # 段含位置（裸条目/无时码信指针）→「工程 · 点名」；空档
                    # =没有定位点在播、指针不属本工程 → 裸工程名（不说谎）
                    disp = self._now_entry_display(cur_e, name, pos)
                    proj_name = disp if disp is not None else name
        # DAW 进程在场（供 /state 的 dawAlive：崩溃/误关后前端区分
        # 「已暂停」与「DAW 失联」）。枚举有成本，3s 节流（400ms 快照拍
        # 不每次都枚举）
        now_m = time.monotonic()
        if now_m - getattr(self, "_daw_alive_t", 0.0) > 3.0:
            self._daw_alive_t = now_m
            try:
                self._daw_alive = bool(
                    find_processes_by_prefix(self.facts["proc_prefix"]))
            except Exception:
                pass
        self._web_snap = web_remote.build_snapshot(self, has_proj, proj_name)

_MUTEX = None


def _acquire_single_instance():
    """命名互斥体防双开：双开会双份发走带键/双份监听 MIDI，行为错乱。
    句柄存全局防 GC（句柄关闭=互斥体销毁）；进程退出内核自动释放。
    合一后单安装用固定名；不再带底座后缀——旧双版安装残留与新装并存
    时靠发布口径「先卸旧版」保证不同名互踩不再出现。"""
    global _MUTEX
    k32 = ctypes.windll.kernel32
    k32.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = k32.CreateMutexW(None, False, "Local\\CubeSetlistManager")
    return k32.GetLastError() != 183        # ERROR_ALREADY_EXISTS


def _wait_parent(pid):
    """继任实例等前任进程退出（底座重启链）：单实例互斥体随进程退出才
    释放，抢先起会撞「已在运行」弹窗。上限 90s——exitCloseApps 开时收尾
    含 close_app 60s + web 8s，15s 会低估；超时放行撞双开框自然退出。"""
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.restype = ctypes.c_void_p
    h = k32.OpenProcess(0x00100000, False, pid)      # SYNCHRONIZE
    if not h:
        return                                      # 前任已退，直接起
    k32.WaitForSingleObject(h, 90000)
    k32.CloseHandle(h)


def main():
    global _CRASH_LOG
    if "--wait-parent" in sys.argv:   # 底座重启继任实例：等前任退出
        try:
            i = sys.argv.index("--wait-parent")
            pid = int(sys.argv[i + 1])
            sys.argv[i:i + 2] = []   # 从 argv 摘除，webui 宽高解析不误吃
            _wait_parent(pid)
        except (ValueError, IndexError, OSError):
            pass
    dpi.enable()
    if not _acquire_single_instance():
        ctypes.windll.user32.MessageBoxW(
            0, "Cube Setlist Manager 已在运行", "Cube Setlist Manager", 0x30)
        return
    try:                        # noconsole exe 无 stderr：崩溃栈落 crash.log
        _cl = _HERE / "crash.log"
        if _cl.exists() and _cl.stat().st_size > 512 * 1024:   # 轮转防无限增长
            _cl.replace(_cl.with_name("crash.log.1"))
        _CRASH_LOG = open(_cl, "a", encoding="utf-8")
        faulthandler.enable(_CRASH_LOG)
    except OSError:
        pass
    try:
        import webui
    except ImportError:
        ctypes.windll.user32.MessageBoxW(
            0, "需要 pywebview 运行新前端：\npy -m pip install pywebview",
            "Cube Setlist Manager", 0x30)
        return
    webui.main()


if __name__ == "__main__":
    main()
