# -*- coding: utf-8 -*-
"""键盘音色自动化通用机制：监听 loopMIDI「Keyboard Automation」端口，
把触发轨上的音符/控制器按「乐器插件」路由到各台琴（Bank Select+Program
Change 切音色、全局移调、bank 预载）。

乐器知识（协议字节、音区、CC 号、模式规则、人话描述）全部住在
instruments/ 下的插件文件里（JUNO DS-88 / AX-09 Lucina 为内置两件）；
本模块只提供与具体琴无关的基础设施：

- 插件基类 InstrumentBase / 运行时状态 InstRuntime；
- 槽位持久化：工程文件夹里的 keyboard_automation.json，按插件声明的
  slotKey 分段（"slots"=JUNO，"ax"=AX-09；旧文件零迁移），定位点段=懒继承；
- MIDI 端口选择/同名消歧/BLE 合并清单；winmm 长消息收发；
- ToneSwitcher 串行发送线程：队列/代际/bank·模式记账/预载裁剪/失败清账。

触发音符/CC 的路由表由 instruments.build_routes 从插件声明生成（撞号
先到先得），App 在启动时装配。
"""
import ctypes
import json
import os
import pathlib
import queue
import tempfile
import threading
import time
import midi_ble
import midi_bridge as mb

KB_PORT_HINT = "Keyboard Automation"
SHIFT_CC_ZERO = 64
_NOTE_CHR = ("C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B")
MSG_GAP = 0.02                              # BS→PC 间隔（原 0.05 压缩：触发点
                                            #   延迟敏感，真机连发压测校准）
RPN_GAP = 0.05                              # RPN 链间隔（移调非延迟敏感）
SYSEX_GAP = 0.03                            # 模式 SysEx→BS 间隔（原 0.1）
SLOT_FILE = "keyboard_automation.json"      # 存在工程（歌）文件夹里
WHDR_DONE = 0x1
ABSENT_MARK = " · 当前不可用"               # 设备下拉幽灵项：已选名字不在在线清单
                                            # （文案与设置页 _ABSENT 同款；本模块不能
                                            #   反向 import setlist_gui，就地同文）


def note_name(note):
    """音名与 DAW 底座界面同口径：60=C3、72=C4（Cubase/Studio One 显示约定）。"""
    return "%s%d" % (_NOTE_CHR[note % 12], note // 12 - 2)


class InstrumentBase:
    """乐器插件基类。插件文件 = 模块级 MANIFEST + Instrument 子类；
    拷贝任一内置插件改协议字节即可接入新乐器（前端界面由 MANIFEST 驱动）。"""

    MANIFEST = None

    def switch_msgs(self, slot, cfg):
        """完整切换序列 [(kind, payload, gap)]；kind: 'long'=SysEx,
        'short'=短消息。直接发送场景（录制回放/试听）用。"""
        raise NotImplementedError

    def switch_msgs_for(self, slot, cfg, bank_state, mode_state):
        """带记账裁剪的切换序列 → (msgs, 新 bank 记账, 新 mode 记账)。
        默认=不裁剪（mode 透传）；有模式/记账概念实现 override。"""
        return self.switch_msgs(slot, cfg), None, mode_state

    def shift_msgs(self, total, cfg):
        """全局移调到绝对值 total（半音）的预构造消息序列。"""
        return []

    def describe(self, slot):
        """槽位人话描述（映射列/录制结果卡）。"""
        return "未设置" if not slot else "PC #%d" % (slot.get("pc", 0) + 1)

    def slot_ch(self, slot, cfg):
        """槽位 BS/PC 的 0 基 MIDI 通道（预载/裁剪记账共用）。"""
        return (cfg.get("ch", 1) - 1) & 0x0F

    def preload_ok(self, slot, cfg, mode_state):
        """此槽位现在能不能预载（默认可以；JUNO 要求发声模式已立且匹配）。"""
        return True

    def preload_msgs(self, slot, cfg):
        """预载序列：只发 BS（CC0/CC32），PC 归触发音符。"""
        msb, lsb = slot.get("msb"), slot.get("lsb")
        ch = self.slot_ch(slot, cfg)
        out = []
        if msb is not None:
            out.append(("short", 0xB0 | ch | msb << 16, MSG_GAP))
        if lsb is not None:
            out.append(("short", 0xB0 | ch | 32 << 8 | lsb << 16, MSG_GAP))
        return out

    def panic_msgs(self, cfg):
        """全停静音序列：对配置里出现的全部通道发 CC123/CC64=0/CC120。"""
        chs = []
        for key in ("patchCh", "perfCh", "ch"):
            v = cfg.get(key)
            if isinstance(v, int) and not isinstance(v, bool) and v not in chs:
                chs.append(v)
        out = []
        for ch in chs or [1]:
            b = (ch - 1) & 0x0F
            out.append(("short", 0xB0 | b | 123 << 8, 0))
            out.append(("short", 0xB0 | b | 64 << 8, 0))
            out.append(("short", 0xB0 | b | 120 << 8, 0))
        return out


class InstRuntime:
    """单台乐器的运行时状态：插件 + 配置 + 已装载槽位 + 移调记账 + 收发器。"""

    def __init__(self, plugin, cfg, manifest=None):
        # manifest=装载期冻结快照（instruments._freeze）：运行期读插件
        # MANIFEST 属性可再触发插件代码（property 等不受装载校验保护）；
        # 缺省回落属性读取仅供测试直接构造（宿主路径一律传快照）
        self.plugin = plugin
        self._manifest = manifest if manifest is not None \
            else plugin.MANIFEST
        self.id = self._manifest["id"]
        self.cfg = cfg
        self.slots = {}            # 音符(int) → {"msb","lsb","pc"}
        self.shift = 0             # 全局移调累计值（半音）=上次发出的绝对值
        self.shift_at = 0.0        # 上次发出时刻（monotonic）：同值重发限流
        self.shift_ack = 0         # 上次确认「发送成功」的值：失败回滚落点
        self.switcher = None       # ToneSwitcher（启动/热重建后装配）

    @property
    def manifest(self):
        return self._manifest

    @property
    def name(self):
        return self.manifest.get("name") or self.id

    @property
    def short(self):
        """日志/状态行短名（manifest.short，缺省用全名）。"""
        return self.manifest.get("short") or self.name


def _bs_pc_msgs(msb, lsb, pc, ch):
    """BS(MSB/LSB)+PC 短消息组：插件共用骨架。"""
    out = []
    if msb is not None:
        out.append(("short", 0xB0 | ch | msb << 16, MSG_GAP))      # CC0 = MSB
    if lsb is not None:
        out.append(("short", 0xB0 | ch | 32 << 8 | lsb << 16, MSG_GAP))  # CC32
    out.append(("short", 0xC0 | ch | pc << 8, 0))                  # PC
    return out


def _bs_trimmed(msb, lsb, ch, bank_state, force=False):
    """按记账裁剪 BS（CC0/CC32）组：与琴上已就位 bank 相同则跳过（触发点
    延迟敏感）。force=跨模式必发——CC0/CC32 只作用于琴的当前发声模式，
    切完模式后旧 bank 不延续。返回 (消息列表, 新记账值)；未发送时记账
    沿用旧值；纯 PC 槽位（msb/lsb 全空）不动记账。"""
    has_bs = msb is not None or lsb is not None
    cur = (msb, lsb, ch)
    if not has_bs or (cur == bank_state and not force):
        return [], bank_state
    out = []
    if msb is not None:
        out.append(("short", 0xB0 | ch | msb << 16, MSG_GAP))
    if lsb is not None:
        out.append(("short", 0xB0 | ch | 32 << 8 | lsb << 16, MSG_GAP))
    return out, cur


def slot_raw(slot):
    """原始 MIDI 字节串（仅诊断用）：'MSB85 LSB64 PC3'。"""
    return "MSB%s LSB%s PC%d" % (
        slot.get("msb") if slot.get("msb") is not None else "-",
        slot.get("lsb") if slot.get("lsb") is not None else "-",
        slot.get("pc"))


# ---- 持久化：工程文件夹里的 keyboard_automation.json ----

def _slot_path(cpr_path):
    return pathlib.Path(cpr_path).resolve().parent / SLOT_FILE


def load_slots(cpr_path, key="slots", point_id=None, legacy=frozenset()):
    """读槽位段。point_id 给定且该定位点在 pointSlots 里有本段（含空段
    =该点显式清空）则读点段，否则回落工程级段——懒继承：旧文件零迁移，
    停用/复用定位点模式不丢数据。key=插件 slotKey（"slots"/"ax"/自定）；
    legacy=该插件旧触发音锚点集合（读入自动 +12 对齐新音区）。"""
    p = _slot_path(cpr_path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.resolve().read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        raw = None
        if point_id is not None:
            pts = data.get("pointSlots")
            if isinstance(pts, dict):
                sec = pts.get(str(point_id))
                if isinstance(sec, dict):
                    raw = sec.get(key)
                    if not isinstance(raw, dict):   # 段内叶子写坏（真值
                        raw = None                  # 非 dict）：回落工程级
        if raw is None:
            raw = data.get(key)
        if not isinstance(raw, dict):   # 手改 JSON 把段写成真值非 dict
            raw = {}                    # （"abc"/[1,2]）时 .items() 会炸
        out = {}
        for k, v in (raw or {}).items():
            # 类型全验：手改 JSON 把 pc/msb/lsb 写成 null/字符串时，此前只
            # 验 "pc" in v，describe 做 501+pc 才炸（且会炸死发送线程）
            if not (str(k).isdigit() and isinstance(v, dict)):
                continue
            pc = v.get("pc")
            if not isinstance(pc, int) or isinstance(pc, bool):
                continue
            slot = {"pc": pc}
            for f in ("msb", "lsb"):
                x = v.get(f)
                if x is None:
                    continue
                if not isinstance(x, int) or isinstance(x, bool):
                    slot = None
                    break
                slot[f] = x
            if slot is not None:
                out[int(k)] = slot
        # 2026-11-09 触发音锚点整体升八度（对齐 Cubase 显示口径）；旧工程
        # 槽位文件读入自动迁移，段落独立判别（检测到旧号即整段 +12）。
        # 旧新混存（手改/双版本写）时 +12 目标可能撞上已有新号：该旧号原地
        # 保留（落死区不触发，数据零丢失；盲迁移会静默顶掉新号）
        if legacy and any(k in legacy for k in out):
            out = {((k + 12) if (k in legacy and (k + 12) not in out) else k): v
                   for k, v in out.items()}
        return out
    except (OSError, ValueError):
        return {}


_STORE_LOCK = threading.Lock()    # 同进程串行化读改写（web 线程/后台落盘
                                  # 线程并发写会把对方整段抹掉）；跨进程靠
                                  # 临时名防交错，无版本比对属已知取舍


def save_slots(cpr_path, slots, key="slots", point_id=None):
    with _STORE_LOCK:
        return _save_slots_locked(cpr_path, slots, key, point_id)


def _save_slots_locked(cpr_path, slots, key, point_id):
    p = _slot_path(cpr_path).resolve()
    if p.parent != pathlib.Path(cpr_path).resolve().parent:  # 只准落在工程文件夹
        raise ValueError("音色映射文件路径越界：%s" % p)
    try:                                    # 读改写：其它琴的段原样保留
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    if point_id is not None:                # 定位点段：空段保留（=该点显式
        pts = data.get("pointSlots")        # 清空，不回落）；孤儿清理只走
        if not isinstance(pts, dict):       # delete_point_slots（删点时调用）
            pts = data["pointSlots"] = {}
        sec = pts.get(str(point_id))
        if not isinstance(sec, dict):
            sec = pts[str(point_id)] = {}
        sec[key] = {str(k): slots[k] for k in sorted(slots)}
    else:
        data[key] = {str(k): slots[k] for k in sorted(slots)}
    data["updated"] = time.strftime("%Y-%m-%d %H:%M:%S")
    # 先写临时再替换：断电不截断原文件。临时名带进程+线程标识——Tk 线程
    # 与后台保存线程（及双开进程）并发写同一固定 .tmp 会交错损坏
    tmp = p.with_name("%s.%d-%d.tmp"
                      % (p.name, os.getpid(), threading.get_ident()))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(str(tmp), str(p))


def delete_point_slots(cpr_path, point_id):
    """定位点删除时清掉它的槽位段（防孤儿段随删点-重建累积；点 id 不复用，
    留着只会是死数据）。文件不存在/无段=无操作。"""
    with _STORE_LOCK:
        _delete_point_slots_locked(cpr_path, point_id)


def _delete_point_slots_locked(cpr_path, point_id):
    p = _slot_path(cpr_path)
    if not p.exists():
        return
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(data, dict):
        return
    pts = data.get("pointSlots")
    if not isinstance(pts, dict) or str(point_id) not in pts:
        return
    del pts[str(point_id)]
    if not pts:
        del data["pointSlots"]
    tmp = p.with_name("%s.%d-%d.tmp"
                      % (p.name, os.getpid(), threading.get_ident()))
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    os.replace(str(tmp), p.resolve())


# ---- MIDI 收发（winmm；输入只收短消息，输出支持 SysEx 长消息） ----

class PortNotFound(Exception):
    pass


def norm_dev(v):
    """config 手编敌意值收敛：dev 只认 int（bool 是 int 子类须排除——
    true 会静默等于 1 错绑第 2 个同名口）；字符串/null/浮点一律回 0。
    配置值进门即校验、不在使用点炸（load_slots pc:null 事故同族口径）。"""
    return v if isinstance(v, int) and not isinstance(v, bool) else 0


def in_dev(cfg):
    """IN 侧位次：inDev 是用户在「MIDI 输入」下拉里选的同名序（选过才落
    键，不进 DEFAULT——装载处强建会废掉旧配置的 dev 跟随语义）；无 inDev
    时 dev 只在 inHint 与 outHint 同名（同一台盒的一对口）时对 IN 组有
    意义；异名退回首命中——一个序号不跨两组用。"""
    if "inDev" in cfg:
        return norm_dev(cfg["inDev"])
    return cfg["dev"] if cfg["inHint"] == cfg["outHint"] else 0


def pick_hit(devs, hint, dev=0):
    """名字命中第 dev 个端口（同名多口消歧）。hint 非字符串或空 → None
    （显式未配置态；"" 子串对一切口恒真，曾会打到第一个口）。全名精确
    命中优先——下拉存的是完整端口名，防止「USB-Midi」子串误配到
    「USB-Midi 2」这类前缀重名口；无精确命中再回退子串（兼容「JUNO」
    这类手写宽 hint）。dev 脏类型经 norm_dev 收敛，越界收敛到末位——
    选了「第2个」后拔掉一只，剩余选择仍落在真实端口上而不是报错。
    返回 (设备号, 端口名) 或 None。纯函数，发送/打开/状态行/下拉共用。"""
    if not isinstance(hint, str) or not hint:
        return None
    hits = ([(i, n) for i, n in devs if n == hint]
            or [(i, n) for i, n in devs
                if hint in n and "DAW CTRL" not in n])
    # 子串回退排除 DAW CTRL 口：宽 hint（如「JUNO」）同时命中「JUNO-DS」
    # 与「JUNO-DS DAW CTRL」，winmm 枚举序随插拔漂移时可把 BS/PC 静默发进
    # DAW 控制协议口（发送成功表象+音色不动，GM 案同构失效）。全名精确
    # 命中不受限（显式选择优先）
    if not hits:
        return None
    return hits[min(max(norm_dev(dev), 0), len(hits) - 1)]


def name_pos(devs, name, idx):
    """端口在同名端口中的位次与总数（1 基）——状态行与下拉标注「第N个」用。"""
    same = [i for i, n in devs if n == name]
    return same.index(idx) + 1, len(same)


def device_entries(names):
    """在线端口名清单 → 下拉项 [(显示名, 端口名, 同名序 0 基)]。唯一名字
    显示全名；同名 N 个逐项带 · 第N个。纯函数，UI 与测试共用。"""
    total = {}
    for n in names:
        total[n] = total.get(n, 0) + 1
    seen = {}
    out = []
    for n in names:
        seen[n] = seen.get(n, 0) + 1
        out.append((n if total[n] == 1 else "%s · 第%d个" % (n, seen[n]),
                    n, seen[n] - 1))
    return out


def all_in_devices():
    """winmm 输入口 + BLE 端点（合成「名（BLE）」后缀，见 midi_ble.BLE_MARK）。
    winmm 恒在前：手写宽 hint（如「JUNO」）先落 USB 口，行为与旧版一致；
    BLE 追加使同名跨后端口以 dev 序号消歧——与两只同型号无线盒同款语义。
    两向都用缓存读（BLE 侧后台刷新），主线程绝不阻塞。"""
    return mb._in_devices() + midi_ble.in_devices()


def all_out_devices():
    """winmm 输出口 + BLE 端点，同 all_in_devices。"""
    return mb._out_devices() + midi_ble.out_devices()


def out_present(cfg):
    """配置的输出口当前在不在。发送前的同步预检（枚举有缓存，代价可忽
    略）：不在=这次必然发不出去，调用方据此不记账、不动界面显示的值。"""
    return pick_hit(all_out_devices(), cfg.get("outHint"),
                    cfg.get("dev", 0)) is not None


class RawMidiIn:
    """按名字子串打开 MIDI 输入口；on_msg(status, d1, d2) 只收短消息。
    open/close 走 midi_bridge 的 winmm 专线（限时+弃单回收）——主线程
    （热切换/录制/学习期）不再被进程级 close 锁挂死。
    后端分派：命中设备的设备号是 int=winmm 序号（原路径），str=BLE 端点
    id（走 midi_ble，一次性线程限时打开+弃单自回收）。"""

    def __init__(self, hint, on_msg, dev=0):
        """dev：名字命中多个端口时取第 dev 个（见 pick_hit）——录槽捕获
        从 cfg["dev"] 传入，保证收发落在同一序号的那只盒子上；序号在
        合并清单（winmm 在前、BLE 在后）上统一编号。"""
        devs = all_in_devices()
        hit = pick_hit(devs, hint, dev)
        if hit is None:
            raise PortNotFound("未找到含「%s」的 MIDI 输入端口；现有：%s" % (
                hint, "、".join(n for _, n in devs) or "无"))
        tok, self.name = hit
        self._on_msg = on_msg
        self._ble = None
        self._h = None
        self._closing = False        # 本方 close 中：MIM_CLOSE 分支不算死亡
        self._dead = False           # MIM_CLOSE（非本方 close）=口已掉线
        if isinstance(tok, str):    # BLE 端点：设备号是端点 id 字符串
            port, err = midi_ble.open_in(tok, on_msg)
            if port is None:
                raise PortNotFound(err)
            self._ble = port
            return
        self._cb = mb._Proc(self._dispatch)   # 持引用防 GC
        h, err = mb.open_in(tok, self._cb)
        if h is None:
            raise PortNotFound(err)
        self._h = h

    def _dispatch(self, h, msg, inst, p1, p2):
        if msg in (mb._MIM_DATA, mb._MIM_MOREDATA):
            self._on_msg(p1 & 0xFF, (p1 >> 8) & 0xFF, (p1 >> 16) & 0xFF)
        elif msg == mb._MIM_CLOSE and not self._closing:
            self._dead = True        # 设备移除/端口被删：自愈循环据此重开

    @property
    def dead(self):
        """口已掉线（MIM_CLOSE 送达且非本方 close）。自愈/try_open 据此重开。"""
        return self._dead

    def close(self):
        if self._ble is not None:
            self._ble.close()
            self._ble = None
            return
        h = self._h
        self._h = None
        self._closing = True   # 自己的 close 也会收到 MIM_CLOSE 回调，别误标死亡
        if h:
            mb.close_in(h)   # 官方收尾序，见 midi_bridge.close_in


_LONG_STUCK = []        # unprepare 失败的 SysEx 头引用保底：驱动仍占缓冲时
                        # 局部 hdr/buf 随 GC 释放=理论 UAF，保引用不回收
                        # （与 midi_bridge._SYSEX_STUCK 同口径）


def _send_long(h, data):
    """SysEx 走 midiOutLongMsg；缓冲在驱动标 DONE 前必须保持有效。
    头结构复用 mb._MIDIHDR：曾在此另立同名类并覆写 winmm argtypes——
    两类互斥使后导入方生效，send_sysex_h 传 mb 侧头即 TypeError。"""
    buf = ctypes.create_string_buffer(bytes(data), len(data))
    hdr = mb._MIDIHDR()
    hdr.lpData = ctypes.cast(buf, ctypes.c_void_p)
    hdr.dwBufferLength = len(data)
    if mb._winmm.midiOutPrepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(hdr)):
        return True
    r = mb._winmm.midiOutLongMsg(h, ctypes.byref(hdr), ctypes.sizeof(hdr))
    if r:                  # 未入队：头可立即回收，不必等 DONE 白耗 2s
        mb._winmm.midiOutUnprepareHeader(h, ctypes.byref(hdr),
                                         ctypes.sizeof(hdr))
        return True
    deadline = time.time() + 2
    while not (hdr.dwFlags & WHDR_DONE) and time.time() < deadline:
        time.sleep(0.005)
    if mb._winmm.midiOutUnprepareHeader(h, ctypes.byref(hdr), ctypes.sizeof(hdr)):
        _LONG_STUCK.append((hdr, buf))   # 驱动仍占缓冲：保引用防 GC 理论 UAF
    return False


def brief_err(err):
    """send_slot 错误的状态行短句（「最近切换」卡）：端口清单是排障细节，
    只进日志。整句进状态卡有卡片四倍宽，会被跑马灯带着整行滑走。"""
    if not err:
        return err
    if err.startswith("未找到含「"):
        return "输出端口未找到"
    return err.partition("；现有：")[0]


def _drop_keep(keep):
    """弃常驻输出句柄（口消失/换口/BLE 分支/发送失败/线程退出）。
    句柄用 is not None 判：winmm 句柄 0 合法，真值判会把它当空。"""
    if keep is None:
        return
    h = keep.pop("h", None)
    keep.pop("hit", None)
    if h is not None:
        mb.close_out(h)


def send_slot(cfg, msgs, keep=None):
    """按 cfg 向输出端口发整段预构造消息序列；返回错误文案，None=成功。
    open/close 走 midi_bridge 输出专线（与输入同锁同队列）——Win11 进程
    级锁挂死时发送线程限时失败不再陪葬。后端分派：命中设备的设备号
    str=BLE 端点（_send_slot_ble，走 midi_ble 输出），int=winmm 序号。
    keep=发送线程自持 dict 时 winmm 句柄跨次复用（省每次开口的专线调度
    开销）；每次发送重枚举端口，热拔后设备号漂移即弃旧开新。"""
    devs = all_out_devices()
    hit = pick_hit(devs, cfg["outHint"], cfg.get("dev", 0))
    if hit is None:
        _drop_keep(keep)       # 输出口整体消失：常驻句柄已死，弃之
        return "未找到含「%s」的 MIDI 输出端口；现有：%s" % (
            cfg["outHint"], "、".join(n for _, n in devs) or "无")
    if isinstance(hit[0], str):
        _drop_keep(keep)       # BLE 分支：winmm 常驻句柄让位
        return _send_slot_ble(hit[0], msgs)
    h = keep.get("h") if keep is not None else None
    if h is None or (keep is not None and keep.get("hit") != hit):
        _drop_keep(keep)       # 首次发送/热拔后设备号漂移：弃旧开新
        h, err = mb.open_out(hit[0])
        if h is None:
            return err
    ok = False
    try:
        for kind, payload, gap in msgs:
            if kind == "long":
                if _send_long(h, payload):
                    return "SysEx 发送失败"
            else:
                r = mb._winmm.midiOutShortMsg(h, payload)
                if r:              # 热拔/驱动失联：不检查=失败静默报成功
                    return "短消息发送失败，code %d" % r
            if gap:
                time.sleep(gap)
        ok = True
    finally:
        if keep is None:
            mb.close_out(h)
        elif not ok:
            _drop_keep(keep)   # 失败/异常：常驻句柄可能已死，弃之
    if ok and keep is not None:
        keep["h"], keep["hit"] = h, hit
    return None


def _send_slot_ble(dev_id, msgs):
    """BLE 输出分支：同一 msgs 序列走 BleOut（短/长消息后端分派在句柄上），
    间隔 sleep 复用——调用方是 ToneSwitcher 串行发送线程，不占主线程。"""
    h, err = midi_ble.open_out(dev_id)
    if h is None:
        return err
    try:
        for kind, payload, gap in msgs:
            if kind == "long":
                if h.send_long(payload):
                    return "SysEx 发送失败"
            else:
                e = h.send_short(payload)
                if e:
                    return e
            if gap:
                time.sleep(gap)
    finally:
        h.close()
    return None


class ToneSwitcher:
    """串行发送线程：发送含 sleep（约 0.2s/次），不能在 winmm 回调线程做。
    plugin=乐器插件（协议知识来源），on_result(描述, 错误文案|None) 在发送
    线程回调，供监控栏显示最近结果。"""

    def __init__(self, plugin, cfg, log, on_result=None):
        self.plugin = plugin
        self.cfg = cfg
        self._log = log
        self.on_result = on_result
        self.epoch = 0             # 代际：换歌/换点装载新槽位时 bump，队列里
                                   # 旧代际槽位请求作废（防切歌后旧歌音色迟到）
        self._stopping = False
        self._bank = None          # 琴上已就位 bank 记账 (msb,lsb,ch)；None=未知
        self._mode = None          # 琴上已就位发声模式；None=未知（清账后）
        self._state_lock = threading.Lock()
        self._state_ver = 0        # 记账代际：bump/reset 作废在途发送的写回
        self._keep = {}            # winmm 输出口常驻句柄（口消失/失败/换口即弃）
        self._q = queue.Queue()
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def bump(self):
        """槽位换装完成时调用：作废队列中旧代际的槽位请求（移调/全停静音
        等 msgs 项为全局意图不代际，照发）。琴上 bank/模式记账一并作废
        ——换装间隔里现场可能被外部改动过（面板手切/断电），下一触发按
        未知状态发全序列，宁可慢一次不错音。"""
        self.epoch += 1
        self._forget_state()

    def reset(self):
        """琴上 bank/模式记账作废（全停/录制收尾调）：面板手切/断电后的
        失步自愈入口。只作废记账不动队列——在途全局意图照常发送。"""
        self._forget_state()

    def _forget_state(self):
        with self._state_lock:
            self._bank = self._mode = None
            self._state_ver += 1

    def stop(self, wait=False):
        """重建收发器前调用：唤醒并结束旧发送线程（无 stop 时旧线程携 cfg
        活引用驻留，重建窗口可与新线程并发发送）。同步抬 epoch：队列里
        还没轮到的旧槽位/预载直接跳过，早点让出独占的输出驱动口。
        wait=True：热重载换线程时等旧线程收尾（在途 SysEx/BLE 最长数秒），
        避免新旧两条线程并发写同一输出口；退出链用默认不等待。"""
        if not self._stopping:
            self._stopping = True
            self.epoch += 1
            self._q.put(None)      # 哨兵
        if wait and self._t.is_alive() and self._t is not threading.current_thread():
            # 在途上限≈4s（SysEx 等 DONE 2s + 消息 gap + open_out IO 超时），
            # 低于它只是收窄并发窗而非保证收尾
            self._t.join(timeout=4.0)
            if self._t.is_alive():
                self._log("旧音色发送线程 4s 未收尾，放行重建（在途消息"
                          "可能与新线程并发写输出口）")

    def submit(self, slot, why=""):
        if slot:
            self._q.put((slot, why, self.epoch))

    def submit_preload(self, slot, why=""):
        """CC19/18 bank 预载：把槽位的 BS 提前发给琴，触发音符到达时只发
        PC。代际门同槽位（bump 后旧预载作废——BS 不发声，作废仅省发）。"""
        if slot and not self._stopping:
            self._q.put(("preload", slot, why, self.epoch))

    def submit_msgs(self, msgs, why="", quiet=False, on_done=None):
        """预构造消息序列（全局移调/全停静音）：全局意图不代际，永不作废。
        quiet=同值重发（Cubase 每次定位/起播都补发同一个控制器值）：成功
        不写日志不回调，失败照常报——否则拖一次光标刷一屏日志。
        on_done(错误文案|None) 在发送线程收尾时调用（成功失败都调）：
        移调用它把「发送失败」回滚成上次确认成功的值（失败不累计）。
        已 stop 的收发器直接回调失败：线程已退、队列无人消费，静默入队
        会让移调值前进而琴永远收不到（端口热重建窗口内可撞上）。"""
        if self._stopping:
            if on_done:
                on_done("收发器已停止")
            return
        self._q.put((msgs, why, None, quiet, on_done))

    def _loop(self):
        while True:
            got = self._q.get()
            if got is None:        # stop 哨兵
                _drop_keep(self._keep)   # 常驻句柄随线程归还
                return
            if not isinstance(got, tuple) or len(got) < 3:
                continue           # 畸形队列项：解包在 try 外，不拦=发送线程即死
            # 预载先分派：got[0]=="preload" 是字符串标签，槽位项是 dict、
            # msgs 项是 list，天然不撞。此分支必须先于下方 got[:3] 通解——
            # 通解会把第 3 元素 why 当 gen，预载被代际门整批静默丢弃
            if got[0] == "preload":
                if len(got) < 4:
                    continue
                try:
                    self._send_preload(got[1], got[2], got[3])
                except Exception as e:
                    # 预载绝不许静默杀死发送线程（同主分支纪律）；异常时
                    # 可能已发出部分 BS，琴上实况未知，清账保守
                    self._forget_state()
                    try:
                        self._log("音色预载异常，已恢复：%s: %s"
                                  % (type(e).__name__, e))
                    except Exception:
                        pass
                continue
            item, why, gen = got[:3]
            quiet = len(got) > 3 and got[3]
            on_done = got[4] if len(got) > 4 else None
            is_msgs = isinstance(item, list)
            if gen is not None and gen != self.epoch:
                continue           # 换歌/换点后旧歌槽位请求已过期：静默丢弃
            try:
                if is_msgs:                     # 预构造序列（全局移调）
                    err = send_slot(self.cfg, item)
                    if err or not quiet:
                        self._log("%s%s" % (
                            why, "失败：%s" % err if err else ""))
                        if self.on_result:
                            self.on_result(why, err)
                    if on_done:        # 成功失败都要通知（移调记账要据此回滚）
                        on_done(err)
                    continue
                slot = item
                # 裁剪必须以发送前的记账快照判定；发送耗时数秒（BLE/超时），
                # 期间 bump/reset 清账后写回会被 _state_ver 拦下（重置丢失
                # 曾是实锤竞态），宁可下次重发全序列
                with self._state_lock:
                    bank, mode, ver = self._bank, self._mode, self._state_ver
                msgs, nb, nm = self.plugin.switch_msgs_for(
                    slot, self.cfg, bank, mode)
                err = send_slot(self.cfg, msgs, keep=self._keep)
                if err:
                    self._forget_state()   # 部分发送后失败：琴上实况未知，清账
                else:
                    with self._state_lock:
                        if ver == self._state_ver:
                            self._bank, self._mode = nb, nm
                desc = self.plugin.describe(slot)
                self._log("音色切换%s → %s%s" % (
                    "：%s" % why if why else "", desc,
                    "失败：%s" % err if err else ""))
                if self.on_result:
                    self.on_result(desc, err)
            except Exception as e:
                # 发送线程绝不允许静默死亡：死一次=音色切换/移调全场
                # 失效且零日志（load_slots 类型洞曾可经 describe 炸死）
                self._forget_state()
                try:
                    self._log("音色发送异常，已恢复：%s: %s"
                              % (type(e).__name__, e))
                except Exception:
                    pass
                if self.on_result:
                    try:
                        self.on_result(why or "音色切换",
                                       "内部异常：%s" % e)
                    except Exception:
                        pass
                if on_done and is_msgs:
                    # 移调序列在发送路径抛异常：不回滚=值已进、琴没收到
                    # （「失败不累计」在这条路上曾经失效）
                    try:
                        on_done("内部异常：%s" % e)
                    except Exception:
                        pass

    def _send_preload(self, slot, why, gen):
        """bank 预载（发送线程）：只发 BS，PC 归触发音符。同 bank 幂等
        跳过。插件判前置（JUNO：模式未立/不匹配整体跳过）——BS 只作用于
        琴的当前发声模式，发进错模式的 bank 既无效又会污染记账、误导触发
        跳过必需的重发；首个触发音符立模式后，同段后续预载自然生效。
        预载不写 on_result：真实切换还没发生，卡片不得先跳。"""
        if gen != self.epoch:
            return
        msb, lsb = slot.get("msb"), slot.get("lsb")
        if msb is None and lsb is None:
            return                       # 纯 PC 槽位：无可预载
        with self._state_lock:
            mode = self._mode
        if not self.plugin.preload_ok(slot, self.cfg, mode):
            return
        ch = self.plugin.slot_ch(slot, self.cfg)
        with self._state_lock:
            if (msb, lsb, ch) == self._bank:
                return                   # 已就位：幂等跳过
        msgs = self.plugin.preload_msgs(slot, self.cfg)
        err = None
        try:
            err = send_slot(self.cfg, msgs, keep=self._keep)
        except Exception:
            raise                        # 交由 _loop 预载分支兜底记日志
        if err:
            self._forget_state()         # 发送失败：琴上实况未知，清账保守
            self._log("音色预载%s 失败：%s" % (why, err))
        else:
            with self._state_lock:
                if gen == self.epoch:    # 期间 bump（换歌）：记账交清账点
                    self._bank = (msb, lsb, ch)
            self._log("音色预载%s 就位，触发只发 PC" % why)


class SlotCapture:
    """录制：持续跟踪最近一次音色选择——每次 Program Change 都覆盖
    （配上最近收到的 CC0/CC32，BS 可能缺失）；停止录制时保存最后一个。"""

    def __init__(self):
        self.msb = self.lsb = None
        self.slot = None

    def feed(self, status, d1, d2):
        st = status & 0xF0
        if st == 0xB0:
            if d1 == 0:
                self.msb = d2
                if self.slot is not None:
                    self.slot["msb"] = d2   # PC 先到 BS 后到：回写配对，终态=
                                            # 最后一组（BS,PC）而非新旧混搭
            elif d1 == 32:
                self.lsb = d2
                if self.slot is not None:
                    self.slot["lsb"] = d2
        elif st == 0xC0:
            self.slot = {"pc": d1}
            if self.msb is not None:
                self.slot["msb"] = self.msb
            if self.lsb is not None:
                self.slot["lsb"] = self.lsb


if __name__ == "__main__":
    # 离线自检：通用机制（端口消歧/裁剪/存储往返；乐器协议字节断言见
    # tests/test_bridge.py 的 JUNO/AX 插件用例）
    assert note_name(69) == "A3" and note_name(72) == "C4"
    assert note_name(60) == "C3" and note_name(84) == "C5"
    assert note_name(48) == "C2" and note_name(51) == "D#2"
    assert note_name(53) == "F2" and note_name(56) == "G#2"
    assert note_name(102) == "F#6"
    dv = [(0, "Rubix24"), (1, "USB-Midi"), (2, "USB-Midi"), (3, "JUNO-DS")]
    assert pick_hit(dv, "USB-Midi") == (1, "USB-Midi")
    assert pick_hit(dv, "USB-Midi", 1) == (2, "USB-Midi")
    assert pick_hit(dv, "USB-Midi", 5) == (2, "USB-Midi")      # 越界收敛末位
    assert pick_hit(dv, "JUNO-DS") == (3, "JUNO-DS")
    assert pick_hit(dv, "AX-09") is None
    pv = [(0, "USB-Midi 2"), (1, "USB-Midi")]
    assert pick_hit(pv, "USB-Midi") == (1, "USB-Midi")
    assert pick_hit(pv, "USB-Midi 2") == (0, "USB-Midi 2")
    assert pick_hit([(0, "JUNO-DS")], "JUNO") == (0, "JUNO-DS")  # 宽 hint 回退
    assert norm_dev("1") == 0 and norm_dev(True) == 0 and norm_dev(2) == 2
    assert pick_hit(dv, "") is None and pick_hit(dv, None) is None
    assert name_pos(dv, "USB-Midi", 2) == (2, 2)
    assert in_dev({"inHint": "A", "outHint": "A", "dev": 1}) == 1
    assert in_dev({"inHint": "B", "outHint": "A", "dev": 1}) == 0
    assert in_dev({"inHint": "B", "outHint": "A", "dev": 1, "inDev": 2}) == 2
    assert in_dev({"inHint": "A", "outHint": "A", "dev": 1,
                    "inDev": True}) == 0
    assert device_entries(["A", "B", "B"])[1:] == [
        ("B · 第1个", "B", 0), ("B · 第2个", "B", 1)]
    b, bk = _bs_trimmed(87, 0, 0, (87, 0, 0))
    assert b == [] and bk == (87, 0, 0)
    b, bk = _bs_trimmed(87, 1, 0, (87, 0, 0))
    assert len(b) == 2 and bk == (87, 1, 0)
    b, bk = _bs_trimmed(None, None, 0, (87, 0, 0))
    assert b == [] and bk == (87, 0, 0)
    with tempfile.TemporaryDirectory() as td:
        cpr = os.path.join(td, "s.cpr")
        save_slots(cpr, {72: {"msb": 85, "pc": 1}}, "slots")
        save_slots(cpr, {84: {"msb": 87, "lsb": 1, "pc": 0}}, "ax")
        assert load_slots(cpr)[72]["msb"] == 85
        assert load_slots(cpr, "ax")[84]["lsb"] == 1
        save_slots(cpr, {}, "slots")           # 清空一段不得动另一段
        assert load_slots(cpr) == {} and len(load_slots(cpr, "ax")) == 1
        save_slots(cpr, {60: {"msb": 85, "pc": 1}}, "slots")
        assert load_slots(cpr, legacy=frozenset(range(60, 70))) \
            == {72: {"msb": 85, "pc": 1}}  # 旧号读入升八度
    print("kbd_auto self-check OK")
