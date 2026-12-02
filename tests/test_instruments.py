# -*- coding: utf-8 -*-
"""乐器插件框架：内置装载/公开声明/外部插件投放/坏文件隔离/撞号拒绝。"""
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import instruments

GOOD = '''# -*- coding: utf-8 -*-
import kbd_auto

MANIFEST = {
    "id": "demo",
    "name": "Demo Synth",
    "api": 1,
    "configKey": "demo",
    "slotKey": "demo",
    "legacyNotes": frozenset(),
    "defaults": dict(inHint="DEMO", outHint="DEMO", ch=2, dev=0),
    "ports": {"in": True, "out": True},
    "slots": {"from": 92, "to": 93},
    "shift": {"cc": 20, "limit": 12, "same": "skip",
              "notes": {64: -1, 65: 1}},
    "preload": {"cc": 21},
}


class Instrument(kbd_auto.InstrumentBase):
    MANIFEST = MANIFEST

    def switch_msgs(self, slot, cfg):
        return kbd_auto._bs_pc_msgs(slot.get("msb"), slot.get("lsb"),
                                    slot.get("pc", 0), cfg["ch"] - 1)

    def shift_msgs(self, total, cfg):
        return []
'''

COLLIDE = '''# -*- coding: utf-8 -*-
import kbd_auto

MANIFEST = {
    "id": "clash",
    "name": "Clash",
    "api": 1,
    "configKey": "clash",
    "slotKey": "clash",
    "defaults": dict(inHint="C", outHint="C", ch=1, dev=0),
    "slots": {"from": 72, "to": 73},          # 与 JUNO 槽位音符撞号
    "shift": {"cc": 16, "limit": 12, "same": "skip",
              "notes": {48: -1}},             # 与 JUNO 移调 CC/音符撞号
}


class Instrument(kbd_auto.InstrumentBase):
    MANIFEST = MANIFEST

    def switch_msgs(self, slot, cfg):
        return []

    def shift_msgs(self, total, cfg):
        return []
'''

BAD_API = GOOD.replace('"api": 1', '"api": 99').replace(
    '"id": "demo"', '"id": "old"')
BAD_SHAPE = GOOD.replace('"slots": {"from": 92, "to": 93}',
                         '"slots": {"from": 95, "to": 90}').replace(
    '"id": "demo"', '"id": "bad"')
NO_INST = "MANIFEST = {}\n"
RAISES = "raise RuntimeError('boom')\n"


def test_builtins_load_and_public_defs():
    plugins, errors = instruments.load_plugins()
    assert errors == []
    assert list(plugins) == ["juno", "ax"]
    defs = instruments.public_defs(plugins)
    assert [d["id"] for d in defs] == ["juno", "ax"]
    juno = defs[0]
    # 插件自述卡片行（统一 label/value 规范，1-8 行）
    assert juno["card"][0] == {"label": "音色音区",
                               "value": "C4–A4（10 槽）"}
    assert len(juno["card"]) == 4 and len(defs[1]["card"]) == 4
    assert juno["name"] == "JUNO DS-88"
    assert juno["slots"] == [72, 81] and juno["preload"] == 18
    assert juno["shift"]["cc"] == 16 and juno["shift"]["limit"] == 24
    assert juno["shift"]["zero"] == 64
    assert [n for n, _d in juno["shift"]["notes"]] == [48, 49, 50, 51]
    ax = defs[1]
    assert ax["slots"] == [84, 89] and ax["preload"] == 19
    assert ax["shift"]["same"] == "skip"


def test_public_defs_source_flags(tmp_path, monkeypatch):
    """声明清单带来源：内置=builtin，外部带文件名（前端据此给删除按钮）。"""
    defs = instruments.public_defs(instruments.load_plugins()[0])
    assert [d["source"] for d in defs] == ["builtin", "builtin"]
    assert defs[0]["file"] is None
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "demo_synth.py").write_text(GOOD, encoding="utf-8")
    plugins, _errs = instruments.load_plugins()
    ext = [d for d in instruments.public_defs(plugins) if d["id"] == "demo"][0]
    assert ext["source"] == "file" and ext["file"] == "demo_synth.py"


FROZEN = """# -*- coding: utf-8 -*-
import kbd_auto
from dataclasses import dataclass

MANIFEST = {
    "id": "frozen", "name": "Frozen", "api": 1,
    "configKey": "frozen", "slotKey": "frozen",
    "defaults": dict(inHint="F", outHint="F"),
    "slots": {"from": 112, "to": 113},
}


@dataclass(frozen=True)
class Instrument(kbd_auto.InstrumentBase):
    MANIFEST = MANIFEST

    def switch_msgs(self, slot, cfg):
        return []

    def shift_msgs(self, total, cfg):
        return []
"""


def test_frozen_dataclass_plugin_loads(tmp_path, monkeypatch):
    """合规的 frozen dataclass Instrument 不能被来源标记打崩（曾直接写
    实例属性→FrozenInstanceError→load_plugins 抛异常拖垮启动）。"""
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "frozen.py").write_text(FROZEN, encoding="utf-8")
    plugins, errors = instruments.load_plugins()
    assert errors == []
    assert "frozen" in plugins
    assert instruments.source_of("frozen") == (False,
                                               str(tmp_path / "frozen.py"))
    d = [x for x in instruments.public_defs(plugins) if x["id"] == "frozen"][0]
    assert d["source"] == "file" and d["file"] == "frozen.py"


def test_external_drop_in_and_bad_file_isolation(tmp_path, monkeypatch):
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "demo_synth.py").write_text(GOOD, encoding="utf-8")
    (tmp_path / "raises.py").write_text(RAISES, encoding="utf-8")
    (tmp_path / "noinst.py").write_text(NO_INST, encoding="utf-8")
    (tmp_path / "badapi.py").write_text(BAD_API, encoding="utf-8")
    (tmp_path / "badshape.py").write_text(BAD_SHAPE, encoding="utf-8")
    (tmp_path / "_private.py").write_text(RAISES, encoding="utf-8")
    plugins, errors = instruments.load_plugins()
    assert list(plugins) == ["juno", "ax", "demo"]   # 外置按文件名排序在后
    assert plugins["demo"].MANIFEST["name"] == "Demo Synth"
    joined = "\n".join(errors)
    for f in ("raises.py", "noinst.py", "badapi.py", "badshape.py"):
        assert f in joined, f
    assert "_private.py" not in joined               # 下划线开头跳过


def test_duplicate_id_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "dup.py").write_text(
        GOOD.replace('"id": "demo"', '"id": "juno"'), encoding="utf-8")
    plugins, errors = instruments.load_plugins()
    assert list(plugins) == ["juno", "ax"]
    assert any("重复" in e for e in errors)


def test_route_collision_first_wins(tmp_path, monkeypatch):
    """两件插件声明同一音符/控制器：先装载者保留，冲突逐条报错。"""
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "clash.py").write_text(COLLIDE, encoding="utf-8")
    plugins, _errs = instruments.load_plugins()
    routes, errors = instruments.build_routes(plugins)
    assert routes["slot_note"][72] == "juno"         # 内置优先
    assert routes["cc_shift"][16] == "juno"
    assert routes["shift_note"][48] == ("juno", -1)
    # 未撞的声明仍生效
    assert routes["slot_note"][73] == "juno"
    assert len(errors) == 4                          # CC16/音符48/槽位72、73


def test_route_preload_cc_from_manifest(tmp_path, monkeypatch):
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    (tmp_path / "demo_synth.py").write_text(GOOD, encoding="utf-8")
    plugins, _errs = instruments.load_plugins()
    routes, errors = instruments.build_routes(plugins)
    assert errors == []
    assert routes["preload"][21] == "demo"
    assert routes["slot_note"][92] == "demo"
    assert routes["shift_note"][65] == ("demo", 1)

BAD_PORTS = GOOD.replace('"ports": {"in": True, "out": True},',
                         '"ports": "yes",').replace('"id": "demo"',
                                                    '"id": "badports"')
NO_HINT = GOOD.replace('"defaults": dict(inHint="DEMO", outHint="DEMO",',
                       '"defaults": dict(').replace('"id": "demo"',
                                                   '"id": "nohint"')
BAD_LEGACY = GOOD.replace('"legacyNotes": frozenset(),',
                          '"legacyNotes": 5,').replace('"id": "demo"',
                                                       '"id": "badlegacy"')
BAD_STEP = GOOD.replace('"notes": {64: -1, 65: 1}',
                        '"notes": {64: -1, 65: 2}').replace(
    '"id": "demo"', '"id": "badstep"')
RESERVED_CFG = GOOD.replace('"configKey": "demo"',
                            '"configKey": "webRemote"').replace(
    '"id": "demo"', '"id": "rescfg"')
RESERVED_SLOT = GOOD.replace('"slotKey": "demo"',
                             '"slotKey": "pointSlots"').replace(
    '"id": "demo"', '"id": "resslot"')
DUP_CFG = GOOD.replace('"id": "demo"', '"id": "dupcfg"').replace(
    '"configKey": "demo"', '"configKey": "juno"')


def _load_with(tmp_path, monkeypatch, **files):
    monkeypatch.setattr(instruments, "user_dir", lambda: tmp_path)
    for name, text in files.items():
        (tmp_path / (name + ".py")).write_text(text, encoding="utf-8")
    return instruments.load_plugins()


def test_manifest_runtime_contract_validation(tmp_path, monkeypatch):
    """坏声明挡在装载期：缺端口提示/ports 非 dict/legacyNotes 非集合/
    步进越界/保留 configKey/保留 slotKey 全部拒装。"""
    plugins, errors = _load_with(
        tmp_path, monkeypatch, badports=BAD_PORTS, nohint=NO_HINT,
        badlegacy=BAD_LEGACY, badstep=BAD_STEP, rescfg=RESERVED_CFG,
        resslot=RESERVED_SLOT)
    assert list(plugins) == ["juno", "ax"]
    joined = chr(10).join(errors)
    for f in ("badports.py", "nohint.py", "badlegacy.py", "badstep.py",
              "rescfg.py", "resslot.py"):
        assert f in joined, f
    assert "保留" in joined


def test_config_slot_key_uniqueness(tmp_path, monkeypatch):
    """configKey/slotKey 跨插件唯一：撞键会让保存互相覆盖，后者拒装。"""
    plugins, errors = _load_with(tmp_path, monkeypatch, dup=DUP_CFG)
    assert list(plugins) == ["juno", "ax"]
    assert any("dup.py" in e and "冲突" in e for e in errors)


CROSS = GOOD.replace(
    '"slots": {"from": 92, "to": 93},',
    '"slots": {"from": 64, "to": 64},')  # 槽位音符 64 撞自己的移调键
CROSS = CROSS.replace('"cc": 20', '"cc": 18')  # 移调 CC18 撞 JUNO 预载


def _with_alias(alias_lit):
    return GOOD.replace(
        '"slotKey": "demo",',
        '"slotKey": "demo",' + chr(10)
        + '    "configAliases": ' + alias_lit + ',')


ALIAS_RESERVED = _with_alias('("webRemote",)').replace(
    '"id": "demo"', '"id": "aliasres"')
ALIAS_SELF = _with_alias('("demo",)').replace(
    '"id": "demo"', '"id": "aliasself"')
ALIAS_BAD = _with_alias("5").replace(
    '"id": "demo"', '"id": "aliasbad"')
CFG_AX = GOOD.replace('"configKey": "demo"', '"configKey": "ax"').replace(
    '"id": "demo"', '"id": "cfgax"')
PRELOAD_EQ_CC = GOOD.replace('"preload": {"cc": 21}',
                             '"preload": {"cc": 20}').replace(
    '"id": "demo"', '"id": "preloadclash"')
BAD_CARD = GOOD.replace(
    '"slotKey": "demo",',
    '"slotKey": "demo",' + chr(10) + '    "card": [{"label": 1, "value": "x"}],'
).replace('"id": "demo"', '"id": "badcard"')


def test_alias_declaration_guarded(tmp_path, monkeypatch):
    """configAliases 参与删除式迁移：保留段别名/自删别名/坏类型/
    占用他插件命名空间（内置 AX 的别名 ax）全部拒装。"""
    plugins, errors = _load_with(
        tmp_path, monkeypatch, aliasres=ALIAS_RESERVED,
        aliasself=ALIAS_SELF, aliasbad=ALIAS_BAD, cfgax=CFG_AX,
        preloadclash=PRELOAD_EQ_CC, badcard=BAD_CARD)
    assert list(plugins) == ["juno", "ax"]
    joined = chr(10).join(errors)
    for f in ("aliasres.py", "aliasself.py", "aliasbad.py", "cfgax.py",
              "preloadclash.py", "badcard.py"):
        assert f in joined, f


def test_cross_table_collisions_reported(tmp_path, monkeypatch):
    """同一音符既是移调键又是槽位键 / 同一 CC 既是移调又是预载：
    派发优先级固定但必须逐条报错（否则设置页零提示）。"""
    plugins, _errs = _load_with(tmp_path, monkeypatch, cross=CROSS)
    routes, errors = instruments.build_routes(plugins)
    assert routes["shift_note"][64][0] == "demo"
    assert routes["slot_note"][64] == "demo"
    assert routes["cc_shift"][18] == "demo"
    assert routes["preload"][18] == "juno"
    joined = chr(10).join(errors)
    assert "音符 64 同时声明" in joined
    assert "CC18 同时声明" in joined
