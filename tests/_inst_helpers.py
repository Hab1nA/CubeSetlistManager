# -*- coding: utf-8 -*-
"""测试桩共用：乐器注册表（内置两件）+ 注册表相关 App 方法绑定。

SimpleNamespace 桩没有类方法解析：被测方法内部再调 self._x 时必须预先
绑定真实现（各测试文件原有的 lambda 绑定手法，此处收拢成一处）。
"""
import kbd_auto
import setlist_gui
from instruments import ax09_lucina as ax_p
from instruments import juno_ds88 as juno_p

BIND_NAMES = (
    "_inst", "_load_inst_slots", "_clear_inst_slots", "_bump_switchers",
    "_shift_set", "_shift_reset", "_shift_plan", "_shift_reachable",
    "_shift_undo", "_shift_mark_ok", "_shift_report_blocked",
    "_shift_report_done", "_on_kb_result",
)


class FakeSwitcher:
    """假收发器：只记提交/代际，不碰 MIDI。"""

    def __init__(self):
        self.slots, self.msgs, self.bumps = [], [], 0

    def submit(self, slot, why=""):
        self.slots.append(slot)

    def submit_preload(self, slot, why=""):
        self.slots.append(slot)

    def submit_msgs(self, msgs, why="", quiet=False, on_done=None):
        self.msgs.append(msgs)
        if on_done:
            on_done(None)

    def bump(self):
        self.bumps += 1

    def reset(self):
        pass

    def stop(self, wait=False):
        self.stopped = True
        self.stop_wait = wait


def make_insts():
    """{id: InstRuntime}（juno/ax），各带一棵 FakeSwitcher。"""
    out = {}
    for mod in (juno_p, ax_p):
        plugin = mod.Instrument()
        rt = kbd_auto.InstRuntime(plugin, dict(plugin.MANIFEST["defaults"]))
        rt.switcher = FakeSwitcher()
        out[rt.id] = rt
    return out


def bind(app, names=BIND_NAMES):
    """把真实现绑到 SimpleNamespace 桩（已绑的不覆盖）。"""
    for name in names:
        if name in app.__dict__:
            continue
        app.__dict__[name] = (lambda *a, _n=name, **kw:
                              getattr(setlist_gui.App, _n)(app, *a, **kw))
    return app