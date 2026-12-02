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
    assert juno["name"] == "JUNO DS-88"
    assert juno["slots"] == [72, 81] and juno["preload"] == 18
    assert juno["shift"]["cc"] == 16 and juno["shift"]["limit"] == 24
    assert juno["shift"]["zero"] == 64
    assert [n for n, _d in juno["shift"]["notes"]] == [48, 49, 50, 51]
    ax = defs[1]
    assert ax["slots"] == [84, 89] and ax["preload"] == 19
    assert ax["shift"]["same"] == "skip"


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