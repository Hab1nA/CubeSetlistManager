# -*- coding: utf-8 -*-
"""乐器插件注册表。

一个乐器插件 = 一个 .py 文件：MANIFEST（模块级常量，Instrument.MANIFEST
引用；声明式描述驱动前端界面与触发路由）+ Instrument 类（继承
kbd_auto.InstrumentBase，实现 MIDI 协议）。

所有乐器（含随程序分发的 JUNO/AX）都是同一目录下的插件文件，没有内置/
外部之分：源码版扫描仓库根 `plugins/`，打包版扫描 exe 同级 `plugins/`
（安装器/构建脚本负责把随包插件放进去）。文件名以 _ 开头跳过；装载失败
只进 errors，不拖垮其它插件。

MIDI 音符/CC 号在「Keyboard Automation」口上是全局稀缺资源：两件插件
声明同一音符/控制器时先装载者胜（MANIFEST.order 小者先），冲突逐条记入
errors 并停用该条映射——演出场景宁可少一台琴的某个键，不可两台琴收乱。
"""
import importlib.util
import pathlib
import re
import sys

import kbd_auto

PLUGIN_API = 1
_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}$")


def user_dir():
    """插件目录（打包版=exe 同级 plugins；源码版=仓库根 plugins）。"""
    base = (pathlib.Path(sys.executable).resolve().parent
            if getattr(sys, "frozen", False)
            else pathlib.Path(__file__).resolve().parent.parent)
    return base / "plugins"


# config.json 顶层保留段：插件 configKey 不得占用（会覆盖核心配置）
_RESERVED_CONFIG = frozenset((
    "daw", "dawSettings", "pedal", "webRemote", "obs", "scoreServer",
    "topMost", "exitCloseApps", "launchAppsOnStart",
    "vjPortHint", "kbPortHint", "clockPortHint", "mrPortHint",
    "instrumentOrder",            # 乐器页导入顺序（插件注册表状态）
    "cubase", "studioone",        # daw_settings 兼容读取的旧顶层段
))
# keyboard_automation.json 的容器键：插件 slotKey 不得占用
_RESERVED_SLOT = frozenset(("pointSlots", "updated"))
# 移调步进白名单（与 /shift 端点接受的 delta 一致）
_SHIFT_STEPS = frozenset((-12, -1, 1, 12))
# 卡片行数固定：所有插件卡片等高、信息位一致（统一撰写规范）
CARD_ROWS = 4


def _freeze(m):
    """MANIFEST 深拷贝快照：按类型白名单逐层重建全新容器。插件对象可
    传入带执行钩子的子类（property/dict 子类覆写），装载校验只保护
    第一次访问——后续排序/路由/渲染必须读快照，不再触发插件代码。
    非白名单类型一律拒（拒绝即拒载该插件）。"""
    if isinstance(m, dict):
        return {k: _freeze(v) for k, v in m.items()}
    if isinstance(m, (list, tuple)):
        return [_freeze(v) for v in m]
    if isinstance(m, (set, frozenset)):
        return sorted(m)
    if m is None or isinstance(m, (str, int, float, bool)):
        return m
    raise ValueError("MANIFEST 含非数据类型 %s" % type(m).__name__)


def _check_manifest(m, _reserved=_RESERVED_CONFIG, _api=PLUGIN_API,
                    _id_re=_ID_RE):
    """插件声明校验（信任边界：手写文件，坏形状必须挡在装载期）。
    覆盖运行期契约：缺 inHint/outHint、ports 非 dict、legacyNotes 不可
    迭代、步进越界等都会在首帧 /kbd 或槽位装载时炸掉整个乐器面。
    判定常量取默认参数的 import 期冻结副本：插件 exec 可重绑模块属性
    毒化判定（如 _RESERVED_CONFIG 置空解除保留段防线），默认参数不受
    模块属性重绑影响。"""
    if not isinstance(m, dict):
        raise ValueError("缺 MANIFEST dict")
    pid = m.get("id")
    if not isinstance(pid, str) or not _id_re.match(pid):
        raise ValueError("id 须为小写字母开头的 1-16 位 [a-z0-9_]")
    if m.get("api") != _api:
        raise ValueError("api 版本不符（本程序支持 %d）" % _api)
    if not isinstance(m.get("name"), str) or not m["name"].strip():
        raise ValueError("name 缺失")
    if len(m["name"]) > 32:
        raise ValueError("name 须为 1-32 字（防长名顶破乐器页布局）")
    order = m.get("order", 100)
    if not isinstance(order, int) or isinstance(order, bool) \
            or not 0 <= order <= 999:
        raise ValueError("order 须为 0-999 整数")
    for k in ("configKey", "slotKey"):
        if not isinstance(m.get(k), str) or not m[k].strip():
            raise ValueError("%s 缺失" % k)
    if m["configKey"] in _reserved:
        raise ValueError("configKey %s 是程序保留段" % m["configKey"])
    if m["slotKey"] in _RESERVED_SLOT:
        raise ValueError("slotKey %s 是槽位文件保留键" % m["slotKey"])
    # 别名参与「删除式迁移」（启动时并入主键并删键），必须同受信任边界
    # 约束：类型合法、不占保留段、不等于自身主键（避免自删）或他键
    aliases = m.get("configAliases")
    if aliases is not None:
        if isinstance(aliases, str) or not isinstance(
                aliases, (list, tuple, set, frozenset)):
            raise ValueError("configAliases 须为字符串列表")
        for a in aliases:
            if not isinstance(a, str) or not a.strip():
                raise ValueError("configAliases 项须为非空字符串")
            if a in _reserved:
                raise ValueError("configAliases 占用保留段 %s" % a)
            if a == m["configKey"]:
                raise ValueError("configAliases 不得等于 configKey")
    d = m.get("defaults")
    if not isinstance(d, dict):
        raise ValueError("defaults 须为 dict")
    for k in ("inHint", "outHint"):
        if not isinstance(d.get(k), str):
            raise ValueError("defaults.%s 须为字符串" % k)
    for k in ("patchCh", "perfCh", "ch"):
        if k in d and (not isinstance(d[k], int) or isinstance(d[k], bool)
                       or not 1 <= d[k] <= 16):
            raise ValueError("defaults.%s 须为 1-16 整数" % k)
    if "deviceId" in d and (not isinstance(d["deviceId"], int)
                            or isinstance(d["deviceId"], bool)
                            or not 0 <= d["deviceId"] <= 127):
        raise ValueError("defaults.deviceId 须为 0-127 整数")
    if "dev" in d and (not isinstance(d["dev"], int)
                       or isinstance(d["dev"], bool)):
        raise ValueError("defaults.dev 须为整数")
    ports = m.get("ports")
    if ports is not None and (not isinstance(ports, dict)
                              or any(not isinstance(v, bool)
                                     for v in ports.values())):
        raise ValueError("ports 须为 {in: bool, out: bool}")
    legacy = m.get("legacyNotes")
    if legacy is not None:
        if not isinstance(legacy, (set, frozenset, list, tuple)) \
                or any(not isinstance(n, int) or isinstance(n, bool)
                       or not 0 <= n <= 127 for n in legacy):
            raise ValueError("legacyNotes 须为音符整数集合")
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
        for n, dlt in notes.items():
            if not isinstance(n, int) or isinstance(n, bool) \
                    or not 0 <= n <= 127:
                raise ValueError("shift.notes 音符须为 0-127 整数")
            if not isinstance(dlt, int) or isinstance(dlt, bool) \
                    or dlt not in _SHIFT_STEPS:
                raise ValueError("shift.notes 步进须为 -12/-1/1/12")
    card = m.get("card")
    if card is not None:
        if not isinstance(card, list) or len(card) != CARD_ROWS:
            raise ValueError("card 须为恰好 %d 行的列表" % CARD_ROWS)
        for row in card:
            if not isinstance(row, dict):
                raise ValueError("card 行须为 {label, value}")
            lab, val = row.get("label"), row.get("value")
            if not isinstance(lab, str) or not lab.strip() or len(lab) > 16:
                raise ValueError("card.label 须为 1-16 字字符串")
            if not isinstance(val, str) or not val.strip() or len(val) > 64:
                raise ValueError("card.value 须为 1-64 字字符串")
    pr = m.get("preload")
    if pr is not None:
        if not isinstance(pr, dict) or not isinstance(pr.get("cc"), int) \
                or isinstance(pr.get("cc"), bool) \
                or not 0 <= pr["cc"] <= 127:
            raise ValueError("preload.cc 须为 0-127 整数")
        if sh is not None and pr["cc"] == sh.get("cc"):
            raise ValueError("preload.cc 与 shift.cc 相同")


def _load_one(src, mod, errors):
    # 插件构造/MANIFEST 属性也是不可信代码：SystemExit 不得冲出装载器
    # （否则启动线程直接死亡、程序起不来；导入端点也来不及回滚文件）
    try:
        inst = mod.Instrument()
    except (Exception, SystemExit) as e:
        errors.append("%s：无可用 Instrument 类（%s: %s）"
                      % (src, type(e).__name__, e))
        return None
    try:
        m = getattr(inst, "MANIFEST", None)
        _check_manifest(m)
        # 声明 shift 却未覆写 shift_msgs：移调卡可点、记账会推进，琴上
        # 零消息——静默漂移，必须在装载期挡下
        if m.get("shift") is not None and \
                type(inst).shift_msgs is kbd_auto.InstrumentBase.shift_msgs:
            raise ValueError("声明 shift 但 Instrument 未覆写 shift_msgs")
        for attr in ("switch_msgs_for", "describe", "shift_msgs"):
            if not callable(getattr(inst, attr, None)):
                raise ValueError("Instrument 缺 %s 方法" % attr)
        snap = _freeze(m)          # 后续一律读快照：二次属性访问不再
                                   # 触发插件代码（见 _freeze）
    except ValueError as e:
        errors.append("%s：%s" % (src, e))
        return None
    except (Exception, SystemExit) as e:
        errors.append("%s：装载声明异常（%s: %s）"
                      % (src, type(e).__name__, e))
        return None
    return inst, snap


# 插件文件表（id → 绝对路径）与 MANIFEST 快照表（id → 冻结 dict）：
# 不写实例属性——合规的 frozen dataclass 或 __slots__ Instrument 赋值会抛
# 异常，不能拖垮装载。装载全程构建局部新表、末尾一次性重绑（原子替换，
# 不留 clear 后的空表窗口——HTTP 线程的 /instruments、删除端点随时在读）。
_FILES = {}
_MANS = {}


def file_of(pid):
    """插件文件路径（未知 id → None）。"""
    return _FILES.get(str(pid))


def manifest_of(pid, p):
    """运行期 MANIFEST 读取唯一安全口：快照表命中直接返回；未命中
    （绕过 load_plugins 直接构造的测试/宿主）现读现冻结，异常返回
    None（调用方记错跳过，不得炸面板/启动）。兜底只保证「不再触发
    插件代码」，不重复信任校验——坏插件在装载期已被拒，快照表之外
    只有宿主自造的可信对象。"""
    m = _MANS.get(str(pid))
    if m is not None:
        return m
    try:
        return _freeze(getattr(p, "MANIFEST", None))
    except (Exception, SystemExit):
        return None


def load_plugins():
    """扫描插件目录 → (plugins: {id: Instrument}, errors: [str])。
    先按 MANIFEST.order（同 order 按 id）排序再判重复/撞键：order 决定
    撞号优先级与「未记录导入顺序」时的兜底排序，与文件名无关。界面顺序
    由 order_by_import 按持久化的用户导入序列重排。"""
    plugins, errors = {}, []
    new_files, new_mans = {}, {}
    d = user_dir()
    loaded = []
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
            except (Exception, SystemExit) as e:
                errors.append("%s 装载失败：%s: %s"
                              % (fp.name, type(e).__name__, e))
                continue
            one = _load_one(fp.name, mod, errors)
            if one is not None:
                loaded.append((fp,) + one)
    loaded.sort(key=lambda fis: (fis[2].get("order", 100), fis[2]["id"]))
    for fp, inst, snap in loaded:
        pid = snap["id"]
        if pid in plugins:
            errors.append("%s：id %s 与已装载插件重复，已跳过"
                          % (fp.name, pid))
            continue
        # 配置键命名空间跨插件唯一：configKey/别名/slotKey 任一撞键都会让
        # 保存或别名迁移互相覆盖（configKey 字典折叠只落最后一个；slotKey
        # 覆盖对方槽位段；别名迁移会把对方段删掉）
        mine = {snap["configKey"]} | set(snap.get("configAliases") or ())
        clash = None
        for q_pid, q_snap in new_mans.items():
            qkeys = {q_snap["configKey"]} | set(
                q_snap.get("configAliases") or ())
            if mine & qkeys or q_snap["slotKey"] == snap["slotKey"]:
                clash = q_pid
                break
        if clash is not None:
            errors.append("%s：configKey/slotKey 与插件 %s 冲突，已跳过"
                          % (fp.name, clash))
            continue
        plugins[pid] = inst
        new_files[pid] = str(fp.resolve())
        new_mans[pid] = snap
    global _FILES, _MANS
    _FILES, _MANS = new_files, new_mans
    # 摘除本轮未命中的插件模块：删除/改名后 sys.modules 条目不再复用
    #（模块与代码对象随导入删除循环累积驻留）
    for name in [n for n in sys.modules
                 if n.startswith("cube_plugin_")
                 and n[len("cube_plugin_"):] not in
                 {pathlib.Path(v).stem for v in new_files.values()}]:
        del sys.modules[name]
    return plugins, errors


def order_by_import(plugins, order):
    """按用户导入顺序重排注册表 → (有序 {id: Instrument}, 新 id 序列)。

    order=config.instrumentOrder 持久化的导入序列；未记录的插件（随包
    初装/手工投放/旧配置）按 load_plugins 的确定性序补在末尾。删除后序列
    自动修剪，重导的 id 视为新导入、追加到末尾。所有前端展示（端口卡/
    计数/移调列/插件卡/编排音色栏）都按此 dict 顺序渲染。"""
    seq, seen = [], set()
    for pid in order or ():
        if isinstance(pid, str) and pid in plugins and pid not in seen:
            seen.add(pid)
            seq.append(pid)
    seq.extend(pid for pid in plugins if pid not in seen)
    return {pid: plugins[pid] for pid in seq}, seq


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
        m = manifest_of(pid, p)
        if m is None:
            errors.append("%s：MANIFEST 读取异常，已停用" % pid)
            continue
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
    # 跨类撞号：同一音符既是移调键又是槽位键 / 同一 CC 既是移调又是预载。
    # 派发优先级固定（移调先判），后者静默不可达——逐条报错让乐器页可见
    for n in sorted(set(shift_note) & set(slot_note)):
        errors.append("音符 %d 同时声明为移调键与槽位键（%s/%s），按移调优先"
                      % (n, shift_note[n][0], slot_note[n]))
    for cc in sorted(set(cc_shift) & set(preload)):
        errors.append("控制器 CC%d 同时声明为移调与预载（%s/%s），按移调优先"
                      % (cc, cc_shift[cc], preload[cc]))
    return {"cc_shift": cc_shift, "preload": preload,
            "shift_note": shift_note, "slot_note": slot_note}, errors


def public_defs(plugins):
    """前端渲染契约：名称/文件/端口/槽位音域/移调卡/预载号/卡片行。"""
    out = []
    files = _FILES        # 单次取引用：装载重绑不中断本次渲染（跨表
                          # check-then-act 在 HTTP 线程可撞上热重载）
    for pid, p in plugins.items():
        m = manifest_of(pid, p)
        if m is None:
            continue
        sh = m.get("shift") or {}
        ports = m.get("ports") or {}
        out.append({
            "id": pid,
            "name": str(m.get("name") or pid),
            "file": pathlib.Path(files[pid]).name
                    if pid in files else None,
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
            # 插件自述卡片行（恰好 CARD_ROWS 行 label/value）；缺省=None，
            # 前端回落宿主生成的 4 行（兼容旧插件）
            "card": ([{"label": r["label"], "value": r["value"]}
                      for r in m["card"]] if m.get("card") else None),
        })
    return out
