# -*- coding: utf-8 -*-
"""乐器插件：Roland AX-09 Lucina。

协议要点（真机实测）：
- 只能经 USB COMPUTER 口接收（DIN 口 OUT-only），无模式概念：BS(MSB 恒
  87)+PC 直接寻址 144 个常规音色（1-128 号 LSB=0，129-144 号 LSB=1）；
  Favorite/Special Tone 不在 PC 映射表里，MIDI 不可直达；
- 不收 SysEx，调音 RPN 与 CC64 都进不了本地发声路径，唯弯音进（2026-10-18）：
  发 RPN 0,0 弯音灵敏度=12 后用弯音钉位做全局移调（灵敏度设 24 被钳回 12，
  故限 ±12）；连按累加，切音色不掉，弯音杆一碰即覆盖。
"""
import kbd_auto

# 六组各 24 个常规音色（官方 Tone List：MSB 恒 87，1-128 号 LSB=0、
# 129-144 号 LSB=1；PC 字节=(音色号-1) mod 128）
AX_GROUPS = ("SYNTH/PAD", "PIANO/KEYBOARD", "ORGAN/ACCORDION",
             "STRINGS/CHOIR", "BRASS/WINDS", "GUITAR/BASS")

MANIFEST = {
    "id": "ax",
    "order": 20,
    "name": "AX-09 Lucina",
    "short": "AX-09",             # 日志/状态行短名
    "api": 1,
    "configKey": "ax09",
    # 旧版 /kbdset 落盘误写 ax 键（读端只认 ax09）：读入兼容，保存归一
    "configAliases": ("ax",),
    "slotKey": "ax",
    "legacyNotes": frozenset(range(72, 78)),
    "defaults": dict(inHint="AX-09", outHint="AX-09", ch=1, dev=0),
    "ports": {"in": True, "out": True},
    "slots": {"from": 84, "to": 89},          # C5 起六个半音
    "shift": {"cc": 17, "limit": 12, "same": "skip",
              # F2↓半音 F#2↑半音 G2↓八度 G#2↑八度
              "notes": {53: -1, 54: 1, 55: -12, 56: 12}},
    "preload": {"cc": 19},
    "card": [
        {"label": "音色音区", "value": "C5–F5（6 槽）"},
        {"label": "移调", "value": "CC17 ±12 半音（弯音钉位）"},
        {"label": "预载", "value": "CC19（bank 预载）"},
        {"label": "接收", "value": "仅 USB COMPUTER 口"},
    ],
}


def shift_msgs(total, ch):
    """全局移调：RPN 0,0 弯音灵敏度=12 + 弯音钉位（ch 为 1 基通道）。
    真机实测（2026-10-18）：灵敏度设 24 被钳回 12；弯音值 v=round(8192×
    (12+半音)/12)，±12 边界取满舵 0/16383（+12 实为 11.99，听感等价）。"""
    s = max(-12, min(12, total))
    v = max(0, min(16383, round(8192 * (12 + s) / 12)))
    b = 0xB0 | (ch - 1)
    return [("short", b | 101 << 8, kbd_auto.RPN_GAP),            # RPN 0,0 选参
            ("short", b | 100 << 8, kbd_auto.RPN_GAP),
            ("short", b | 6 << 8 | 12 << 16, kbd_auto.RPN_GAP),   # 灵敏度 12 半音
            ("short", b | 101 << 8 | 0x7F << 16, kbd_auto.RPN_GAP),  # RPN null
            ("short", b | 100 << 8 | 0x7F << 16, kbd_auto.RPN_GAP),
            ("short", 0xE0 | (ch - 1) | (v & 0x7F) << 8
             | (v >> 7 & 0x7F) << 16, 0)]


def switch_msgs(slot, cfg):
    """切换序列：BS(MSB/LSB)+PC 单通道直发，无模式 SysEx。"""
    msb, lsb, pc = slot.get("msb"), slot.get("lsb"), slot.get("pc")
    ch = cfg["ch"] - 1
    return kbd_auto._bs_pc_msgs(msb, lsb, pc, ch)


def switch_msgs_for(slot, cfg, bank_state, mode_state):
    """带记账的切换序列（同 bank 跳过 BS）；AX 无模式概念，mode 恒透传。"""
    pc = slot.get("pc", 0)
    ch = (cfg["ch"] - 1) & 0x0F
    bs, bank = kbd_auto._bs_trimmed(slot.get("msb"), slot.get("lsb"), ch,
                                    bank_state)
    return bs + [("short", 0xC0 | ch | pc << 8, 0)], bank, mode_state


def describe(slot):
    """人话描述：'SYNTH/PAD #5'，#号=组内第几个（1-24，与面板一致）。
    纯 PC 捕获（未开 Bn）按 LSB=0 理解，仅覆盖 1-128 号音色。"""
    if not slot:
        return "未设置"
    pc = slot.get("pc")
    lsb = slot.get("lsb") or 0
    n = pc + 1 + (128 if lsb == 1 else 0)
    return ("%s #%d" % (AX_GROUPS[(n - 1) // 24], (n - 1) % 24 + 1)
            if 1 <= n <= 144 else "PC #%d" % (pc + 1))


class Instrument(kbd_auto.InstrumentBase):
    MANIFEST = MANIFEST

    def switch_msgs(self, slot, cfg):
        return switch_msgs(slot, cfg)

    def switch_msgs_for(self, slot, cfg, bank_state, mode_state):
        return switch_msgs_for(slot, cfg, bank_state, mode_state)

    def shift_msgs(self, total, cfg):
        return shift_msgs(total, cfg["ch"])

    def describe(self, slot):
        return describe(slot)

    def slot_ch(self, slot, cfg):
        return (cfg["ch"] - 1) & 0x0F
