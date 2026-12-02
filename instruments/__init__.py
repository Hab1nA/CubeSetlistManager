# -*- coding: utf-8 -*-
"""乐器插件注册表。

一个乐器插件 = 一个 .py 文件：模块级 MANIFEST（声明式描述，驱动前端界面与
触发路由）+ Instrument 类（继承 kbd_auto.InstrumentBase，实现 MIDI 协议）。

装载面：
- 内置两件随程序走（instruments/ 包，见 _builtin_modules）；
- 外部插件放 <程序目录>/plugins/*.py（打包版=exe 同级；源码版=仓库根）。
  文件名以 _ 开头跳过；装载失败只进 errors，不拖垮其它插件。

MIDI 音符/CC 号在「Keyboard Automation」口上是全局稀缺资源：两件插件
声明同一音符/控制器时先装载者胜（内置在前），冲突逐条记入 errors 并
停用该条映射——演出场景宁可少一台琴的某个键，不可两台琴收乱。
"""
import importlib
import importlib.util
import pathlib
import re
import sys

import kbd_auto

PLUGIN_API = 1
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")


def user_dir():
    """外部插件目录（打包版=exe 同级 plugins；源码版=仓库根 plugins）。"""
    base = (pathlib.Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else pathlib.Path(__file__).resolve().parent.parent)
    return base / "plugins"


def _check_manifest(m):
    """插件声明校验（信任边界：外部文件手写，坏形状必须挡在装载期）。"""
    if not isinstance(m, dict):
        raise ValueError("缺 MANIFEST dict")
    pid = m.get("id")
    if not isinstance(pid, str) or not _ID_RE.match(pid):
        raise ValueError("id 须为小写字母开头的 1-16 位 [a-z0-9_]")
    if m.get("api") != PLUGIN_API:
        raise ValueError("api 版本不符（本程序支持 %d）" % PLUGIN_API)
    if not isinstance(m.get("name"), str) or not m["name"].strip():
        raise ValueError("name 缺失")
    for k in ("configKey", "slotKey"):
        if not isinstance(m.get(k), str) or not m[k].strip():
            raise ValueError("%s 缺失" % k)
    if not isinstance(m.get("defaults"), dict):
        raise ValueError("defaults 须为 dict")
    sl = m.get("slots")
    if not isinstance(sl, dict):
        raise ValueError("slots 缺失")
    lo, hi = sl.get("from"), sl.get("to")
    for v in (lo, hi):
        if not isinstance(v, int) or isinstance(v, bool) or not 0 <= v <= 127:
            raise ValueError("slots.from/to 须为 0-127 整数")
    if lo > hi:
        raise ValueError("slots.from 不得大于 to")
    sh = m.get("shift")
    if sh is not None:
        if not isinstance(sh, dict) or not isinstance(sh.get("cc"), int) \
                or isinstance(sh.get("cc"), bool) \
                or not 0 <= sh["cc"] <= 127:
            raise ValueError("shift.cc 须为 0-127 整数")
        if not isinstance(sh.get("limit"), int) or not 1 <= sh["limit"] <= 64:
            raise ValueError("shift.limit 须为 1-64 整数")
        if sh.get("same") not in ("throttle", "skip"):
            raise ValueError("shift.same 须为 throttle/skip")
        notes = sh.get("notes")
        if not isinstance(notes, dict) or not notes:
            raise ValueError("shift.notes 须为非空 dict")
        for n, d in notes.items():
            if not isinstance(n, int) or not 0 <= n <= 127 \
                    or not isinstance(d, int) or isinstance(d, bool):
                raise ValueError("shift.notes 须 {音符: 半音数}")
    pr = m.get("preload")
    if pr is not None and (not isinstance(pr, dict)
                           or not isinstance(pr.get("cc"), int)
                           or not 0 <= pr["cc"] <= 127):
        raise ValueError("preload.cc 须为 0-127 整数")


def _load_one(src, mod, errors):
    try:
        inst = mod.Instrument()
    except Exception as e:
        errors.append("%s：无可用 Instrument 类（%s）" % (src, e))
        return None
    m = getattr(inst, "MANIFEST", None)
    try:
        _check_manifest(m)
        for attr in ("switch_msgs_for", "describe", "shift_msgs"):
            if not callable(getattr(inst, attr, None)):
                raise ValueError("Instrument 缺 %s 方法" % attr)
    except ValueError as e:
        errors.append("%s：%s" % (src, e))
        return None
    return inst


def _builtin_modules():
    """内置插件模块（静态 import：PyInstaller 的模块图才收得到）。"""
    from . import ax09_lucina, juno_ds88
    return (("juno_ds88", juno_ds88), ("ax09_lucina", ax09_lucina))


def load_plugins():
    """装载内置+外部插件 → (plugins: {id: Instrument}, errors: [str])。
    顺序即界面顺序：内置在前，外部按文件名排序。"""
    plugins, errors = {}, []
    mods = []
    try:
        mods.extend(_builtin_modules())
    except Exception as e:                  # 内置坏=程序缺陷，照常降级
        errors.append("内置插件装载失败：%s" % e)
    d = user_dir()
    if d.is_dir():
        for fp in sorted(d.glob("*.py")):
            if fp.name.startswith("_"):
                continue
            try:
                spec = importlib.util.spec_from_file_location(
                    "cube_plugin_%s" % fp.stem, fp)
                mod = importlib.util.module_from_spec(spec)
                # 插件里的 dataclass/typing 取 __module__ 依赖登记
                sys.modules[spec.name] = mod
                spec.loader.exec_module(mod)
                mods.append((fp.name, mod))
            except Exception as e:
                errors.append("%s 装载失败：%s: %s"
                              % (fp.name, type(e).__name__, e))
    for src, mod in mods:
        inst = _load_one(src, mod, errors)
        if inst is None:
            continue
        pid = inst.MANIFEST["id"]
        if pid in plugins:
            errors.append("%s：id %s 与已装载插件重复，已跳过" % (src, pid))
            continue
        plugins[pid] = inst
    return plugins, errors


def build_routes(plugins):
    """乐器声明 → 触发路由表（同口音符/控制器撞号先到先得，冲突记错）。

    返回 dict：cc_shift={cc: id}，preload={cc: id}，
    shift_note={note: (id, delta)}，slot_note={note: id}。
    """
    cc_shift, preload, shift_note, slot_note = {}, {}, {}, {}
    errors = []

    def claim(table, key, pid, what):
        if key in table and table[key] != pid:
            other = table[key] if not isinstance(table[key], tuple) \
                else table[key][0]
            errors.append("%s 的%s %s 与 %s 冲突，已停用该映射"
                          % (pid, what, key, other))
            return False
        table[key] = pid
        return True

    for pid, p in plugins.items():
        m = p.MANIFEST
        sh = m.get("shift") or {}
        cc = sh.get("cc")
        if cc is not None:
            claim(cc_shift, cc, pid, "移调控制器 CC")
        for n, d in sorted((sh.get("notes") or {}).items()):
            if claim(shift_note, n, pid, "移调音符"):
                shift_note[n] = (pid, d)
        pr = (m.get("preload") or {}).get("cc")
        if pr is not None:
            claim(preload, pr, pid, "预载控制器 CC")
        for n in range(m["slots"]["from"], m["slots"]["to"] + 1):
            claim(slot_note, n, pid, "槽位音符")
    return {"cc_shift": cc_shift, "preload": preload,
            "shift_note": shift_note, "slot_note": slot_note}, errors


def public_defs(plugins):
    """前端渲染契约：每台琴的显示名 / 端口 / 槽位音域 / 移调卡 / 预载号。"""
    out = []
    for pid, p in plugins.items():
        m = p.MANIFEST
        sh = m.get("shift") or {}
        ports = m.get("ports") or {}
        out.append({
            "id": pid,
            "name": str(m.get("name") or pid),
            "ports": {"in": bool(ports.get("in", True)),
                      "out": bool(ports.get("out", True))},
            "slots": [m["slots"]["from"], m["slots"]["to"]],
            "shift": ({"cc": sh["cc"], "limit": sh["limit"],
                       "zero": kbd_auto.SHIFT_CC_ZERO,
                       "same": sh["same"],
                       "notes": [[n, d] for n, d in
                                 sorted(sh["notes"].items())]}
                      if sh.get("cc") is not None else None),
            "preload": (m.get("preload") or {}).get("cc"),
        })
    return out