# -*- coding: utf-8 -*-
"""E2E 探针：乐器音色全链路（无 JUNO 硬件）。
真实构造 setlist_gui.App（GUI 线程不进 mainloop，后台启动线程照常跑），
向 Keyboard Automation 端口注入音符 72（已配置）/73（未配置），验证：
  监听端口 → App._on_kb_msg 分发 → 查 slots → ToneSwitcher 串行线程
  → send_slot 对 JUNO 缺席的优雅降级（错误进日志，不崩）。
用法：py -u probe_kb_pipeline.py"""
import os
import pathlib
import sys
import time
import tkinter as tk

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import midi_bridge as mb
import setlist_gui

OK = True


def wait(fn, timeout, desc):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if fn():
            return True
        time.sleep(0.3)
    print("FAIL（%.0fs 超时）：%s" % (timeout, desc), flush=True)
    return False


def main():
    global OK
    root = tk.Tk()
    root.withdraw()                     # 无界面跑
    app = setlist_gui.App(root)
    if not wait(lambda: app.kb_port is not None, 30,
                "Keyboard Automation 监听启动"):
        OK = False
    juno = app.insts["juno"]
    if not wait(lambda: juno.switcher is not None, 5, "发送线程创建"):
        OK = False

    # 模拟已录制的映射（C4=72 起，锚点自 0.16.2 升八度）
    juno.slots = {72: {"msb": 85, "lsb": 64, "pc": 3}}

    hits = [(i, n) for i, n in mb._out_devices()
            if "Keyboard Automation" in n]
    assert hits, "Keyboard Automation 输出端口不存在"
    mb.send_note(hits[0][0], 72)        # 已配置 → 走完整链路 → JUNO 缺席报错
    if not wait(lambda: any("音色切换" in m and "Performance" in m
                            for m in drain(app)), 10, "note72 切换日志"):
        OK = False
    mb.send_note(hits[0][0], 73)        # 未配置 → 忽略并提示
    if not wait(lambda: any("未配置音色映射" in m for m in drain(app)),
                10, "note73 未配置提示"):
        OK = False

    # AX-09 全局移调键：F2(53)=降1半音、F#2(54)=升1半音，连按累加；
    # 断言用 app._kb_last 属性（发送线程直接写）：不与主线程抢日志队列
    def wait_last(tag):
        return wait(lambda: tag in app._kb_last[0], 10, "%s 结果" % tag)

    mb.send_note(hits[0][0], 53)        # ax_shift=-1 → 弯音钉位
    if not wait_last("AX-09 全局移调 -1"):
        OK = False
    mb.send_note(hits[0][0], 54)        # 连按累加回 0 → 弯音回中
    if not wait_last("AX-09 全局移调 +0"):
        OK = False
    mb.send_note(hits[0][0], 55)        # 降1八度 → 钳位边界路径
    if not wait_last("AX-09 全局移调 -12"):
        OK = False
    snap = app._kb_last                 # 松开移调键（Note Off）→ 不重发
    mb.send_note(hits[0][0], 55, vel=0)
    time.sleep(1.5)
    if app._kb_last is not snap:
        OK = False
        print("FAIL：移调键松开不应重发（_kb_last 被更新）", flush=True)

    logs = drain(app)
    print("---- GUI 日志（全部）----", flush=True)
    for m in logs:
        print(" ", m, flush=True)
    root.destroy()
    print("结论：%s" % ("全链路 ✓" if OK else "存在问题 ✗"), flush=True)
    sys.exit(0 if OK else 1)


ALL = []


def drain(app):
    while True:
        try:
            ALL.append(app.q.get_nowait())
        except Exception:
            return ALL


if __name__ == "__main__":
    main()
