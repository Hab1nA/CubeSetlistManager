# -*- coding: utf-8 -*-
"""乐器插件：Roland JUNO DS-88。

协议要点（官方 MIDI Implementation + 真机实测）：
- BS/PC 只在当前声音模式语境生效，且 Performance 组只认 Performance
  Control 通道、其余组只认 Patch Rx/Tx 通道——按 MSB 推断模式
  （85→PERFORM、其余含 GM 组→PATCH）先发模式 SysEx（DT1 写
  Setup:Sound Mode，地址 01 00 00 00，设备 ID 默认 17=0x10），再按组
  路由通道发 BS/PC，消息间留间隔；
- GM 组不进 GM 声音模式：官方 Bank Map 里 GM Patch/鼓本质是 patch 组，
  面板 Favorite 就在 PATCH 模式直选；进 GM 模式反而装载模板 Performance
  且琴停在默认音色 Piano 1、BS/PC 不生效（2026-11-19 真机翻案）；
- 全局移调 = GM 通用 SysEx Master Coarse Tuning（官方文档明说写入
  SYSTEM:Master Key Shift，±24 半音，模式无关）。
"""
import kbd_auto

# MSB → (组名, {LSB: 子库名}, 声音模式 0=PATCH 1=PERFORM 2=GM1 3=GM2 4=GS)
# 组表来自官方 Bank Map（PC 列 1 基，显示时 +1）；Sound Mode 官方值序=
# PATCH/PERFORM/GM1/GM2/GS；GM 组归 PATCH 直选不进 GM 模式（见文件头）
BANK_MAP = {
    85: ("Performance", {0: "用户", 64: "预置"}, 1),
    86: ("鼓组", {0: "用户", 64: "预置", 65: "DS"}, 0),
    87: ("Patch", {0: "用户", 1: "用户", 64: "PRST", 65: "PRST", 66: "PRST",
                   67: "PRST", 68: "PRST", 69: "PRST", 70: "PRST", 71: "PRST",
                   72: "PRST", 73: "DS", 74: "DS"}, 0),
    92: ("EXP 鼓组", {}, 0),
    93: ("EXP Patch", {}, 0),
    0: ("GM", {}, 0), 63: ("GM", {}, 0), 121: ("GM", {}, 0),
    120: ("GM 鼓", {}, 0),
}

MANIFEST = {
    "id": "juno",
    "order": 10,
    "name": "JUNO DS-88",
    "short": "JUNO",              # 日志/状态行短名
    "api": 1,
    "configKey": "juno",
    "configAliases": (),
    "slotKey": "slots",
    # 2026-11-09 触发音锚点整体升八度（对齐 Cubase 显示口径）：旧工程
    # 槽位文件 60-69 读入自动 +12（旧新混存时旧号原地保留，见 load_slots）
    "legacyNotes": frozenset(range(60, 70)),
    "defaults": dict(inHint="JUNO", outHint="JUNO", dev=0,
                     patchCh=1, perfCh=16, deviceId=0x10),
    "ports": {"in": True, "out": True},
    "slots": {"from": 72, "to": 81},          # C4 起十个半音
    "shift": {"cc": 16, "limit": 24, "same": "throttle",
              # C2↓半音 C#2↑半音 D2↓八度 D#2↑八度
              "notes": {48: -1, 49: 1, 50: -12, 51: 12}},
    "preload": {"cc": 18},
    # 设置页/乐器页插件卡的展示行（统一规范：label/value 文本行）
    "card": [
        {"label": "音色音区", "value": "C4–A4（10 槽）"},
        {"label": "移调", "value": "CC16 ±24 半音（SysEx 调音）"},
        {"label": "预载", "value": "CC18（bank 预载）"},
        {"label": "切换", "value": "SysEx 模式 + BS/PC 双通道"},
    ],
}


def mode_for_msb(msb):
    return BANK_MAP[msb][2] if msb in BANK_MAP else None


def mode_sysex(mode, device_id=0x10):
    """DT1 写 Setup:Sound Mode（地址 01 00 00 00）；校验和=128−地址与数据字节和。"""
    ck = (0x80 - ((sum(bytes([0x01, 0x00, 0x00, 0x00])) + mode) & 0x7F)) & 0x7F
    return bytes([0xF0, 0x41, device_id, 0x00, 0x00, 0x3A, 0x12,
                  0x01, 0x00, 0x00, 0x00, mode, ck, 0xF7])


def shift_msgs(total):
    """全局移调：GM 通用 SysEx Master Coarse Tuning（官方文档明说写入
    SYSTEM:Master Key Shift），mm=28H-40H-58H=±24 半音，越界钳位。"""
    mm = min(0x58, max(0x28, 0x40 + total))
    return [("long", bytes([0xF0, 0x7F, 0x7F, 0x04, 0x04, 0x00, mm, 0xF7]), 0)]


def switch_msgs(slot, cfg):
    """切换序列 [(kind, payload, gap)]；kind: 'long'=SysEx, 'short'=短消息。
    通道按组路由：MSB 85(Performance)→perfCh，其余→patchCh。"""
    msb, lsb, pc = slot.get("msb"), slot.get("lsb"), slot.get("pc")
    ch = cfg["perfCh"] - 1 if msb == 85 else cfg["patchCh"] - 1
    out = []
    mode = mode_for_msb(msb)
    if mode is not None:
        out.append(("long", mode_sysex(mode, cfg["deviceId"]), kbd_auto.SYSEX_GAP))
    return out + kbd_auto._bs_pc_msgs(msb, lsb, pc, ch)


def switch_msgs_for(slot, cfg, bank_state, mode_state):
    """带记账的切换序列：与琴上已就位的 bank/发声模式相同的部分跳过，
    触发点只发必需消息（配合 CC18 预载后常态=单条 PC）。返回
    (msgs, 新 bank 记账, 新 mode 记账)；bank_state/mode_state=None=未知
    （清账后）→全序列。纯函数：记账由 ToneSwitcher 持有，代际防写回竞态。"""
    pc = slot.get("pc", 0)
    msb, lsb = slot.get("msb"), slot.get("lsb")
    ch = (cfg["perfCh"] - 1 if msb == 85 else cfg["patchCh"] - 1) & 0x0F
    mode = mode_for_msb(msb)
    need_mode = mode is not None and mode_state != mode
    bs, bank = kbd_auto._bs_trimmed(msb, lsb, ch, bank_state, force=need_mode)
    out = []
    if need_mode:
        out.append(("long", mode_sysex(mode, cfg["deviceId"]),
                    kbd_auto.SYSEX_GAP))
    out.extend(bs)
    out.append(("short", 0xC0 | ch | pc << 8, 0))
    return out, bank, (mode if mode is not None else mode_state)


def _patch_desc(lsb, pc):
    """Patch 的琴显编号（官方 PC Map，MSB=87）：USER 0501-0756、
    PRST 0001-1088、DS 0001-0184，四位零填充与琴面板一致。"""
    if lsb == 0:
        return "USER:%04d" % (501 + pc)
    if lsb == 1:
        return "USER:%04d" % (629 + pc)
    if 64 <= lsb <= 71:
        return "PRST:%04d" % (128 * (lsb - 64) + 1 + pc)
    if lsb == 72:
        return "PRST:%04d" % (1025 + pc)
    if lsb == 73:
        return "DS:%04d" % (1 + pc)
    if lsb == 74:
        return "DS:%04d" % (129 + pc)
    return None


def describe(slot):
    """人话描述：Patch 用琴显编号（如 USER:0521），Performance 用组名；
    未设置→'未设置'。原始字节只在录制结果状态里出现一次，不进映射列。"""
    if not slot:
        return "未设置"
    msb, lsb, pc = slot.get("msb"), slot.get("lsb"), slot.get("pc")
    if msb == 87:
        desc = _patch_desc(lsb, pc)
        if desc:
            return desc
    if msb == 85:
        # Performance：面板显示如「USER 065」（用户 001-128/预置 001-064）
        sub = {0: "USER", 64: "PRST"}.get(lsb)
        if sub:
            return "PERF %s:%03d" % (sub, pc + 1)
    if msb in (0, 63, 121, 120):
        # GM 真机实测（2026-09-25）：MSB 0/121=标准组 0001-0128（PC0→Piano 1），
        # MSB 63=扩展组 0129-0256（PC0→European Pf）、120=鼓组（PC0→GM2
        # STANDARD 套鼓）。编号为程序内区分口径；录制与回放字节对称（捕获
        # 即面板 Favorite TX 原样），面板以 PATCH 模式直选
        if msb == 63:
            return "GM:%04d" % (129 + pc)
        if msb == 120:
            return "GM Drum:%04d" % (1 + pc)
        return "GM:%04d" % (1 + pc)
    if msb == 93:
        return "EXP:%04d" % (pc + 1)
    if msb == 92:
        return "EXP Drum:%04d" % (pc + 1)
    if msb == 86:
        # 鼓组编号按 +500 用户/1 基预置推断（未真机验证，捕获后以触发为准）
        sub = {0: ("USER", 501), 64: ("PRST", 1), 65: ("DS", 1)}.get(lsb)
        if sub:
            return "DRUM %s:%04d" % (sub[0], sub[1] + pc)
    if msb in BANK_MAP:
        gname, subs, _ = BANK_MAP[msb]
        sub = subs.get(lsb)
        return "%s%s #%d" % (gname, "·" + sub if sub else "", pc + 1)
    return "PC #%d" % (pc + 1)


class Instrument(kbd_auto.InstrumentBase):
    MANIFEST = MANIFEST

    def switch_msgs(self, slot, cfg):
        return switch_msgs(slot, cfg)

    def switch_msgs_for(self, slot, cfg, bank_state, mode_state):
        return switch_msgs_for(slot, cfg, bank_state, mode_state)

    def shift_msgs(self, total, cfg):
        return shift_msgs(total)

    def describe(self, slot):
        return describe(slot)

    def slot_ch(self, slot, cfg):
        """槽位 BS/PC 通道（与 switch_msgs_for 同路由：Performance 组走
        perfCh，其余 patchCh）。"""
        msb = slot.get("msb")
        return (cfg["perfCh"] - 1 if msb == 85 else cfg["patchCh"] - 1) & 0x0F

    def preload_ok(self, slot, cfg, mode_state):
        """模式未立/不匹配时不预载：BS 只作用于琴的当前发声模式，发进错
        模式既无效又会污染记账、误导触发跳过必需的重发。"""
        m = mode_for_msb(slot.get("msb"))
        return m is None or mode_state == m
