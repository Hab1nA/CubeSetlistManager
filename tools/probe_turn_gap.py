# -*- coding: utf-8 -*-
"""翻谱口音符到达间隔分布探针：校准 ScoreTurnHub 静默尾窗（turnSilenceMs）。

用法（须先关主程序——winmm 输入口独占，主程序开着探针拿不到口）：
    py -u tools/probe_turn_gap.py [端口名子串]     # 默认 loopMIDI

在 DAW 触发轨画一条翻谱组合（48/49 + 72-81 同时触发，像演出一样一串），
本探针记录每个 note-on 的到达时刻，Ctrl+C 结束后打印：
  - 同一组合内相邻音符的间隔分布（决定静默尾窗下限：尾窗必须大于
    你链路上最慢设备的尾音符间隔，否则慢设备会被漏进下一窗）
  - 每个音符各自的首末到达抖动（同一音符多次触发的时间稳定性）

校准方法：取「组合内最大间隔」的 P95，向上取 10ms 档位即为该链路的
安全 turnSilenceMs；软件默认 50ms 是无实测数据时的保守值。
"""
import collections
import os
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import kbd_auto

WATCHED = frozenset((48, 49) + tuple(range(72, 82)))
GAP_NS = 0.12          # 组间分隔判据：相邻到达间隔超过此值=新组合（比
                        # COMBO_WINDOW 0.1s 略宽，容少量迟到抖动）


def main():
    hint = sys.argv[1] if len(sys.argv) > 1 else "loopMIDI"
    arrivals = []       # [(monotonic, note)]
    lock_on = [False]

    def on_msg(status, d1, d2):
        if status & 0xF0 != 0x90 or d2 == 0 or d1 not in WATCHED:
            return
        arrivals.append((time.monotonic(), d1))
        if not lock_on[0]:
            lock_on[0] = True
            print("已收到首个音符（%s），继续触发若干组合后 Ctrl+C 结束"
                  % kbd_auto.note_name(d1), flush=True)

    try:
        port = kbd_auto.RawMidiIn(hint, on_msg)
    except kbd_auto.PortNotFound as e:
        print("开口失败：%s" % e, flush=True)
        print("提示：主程序运行时独占输入口，请先关闭主程序再跑本探针",
              flush=True)
        return
    print("监听 %s …（组合=48/49+72-81 同时触发；Ctrl+C 结束）" % port.name,
          flush=True)
    try:
        while True:
            time.sleep(0.2)
    except KeyboardInterrupt:
        port.close()

    if len(arrivals) < 2:
        print("样本不足（%d 个音符），再来一次" % len(arrivals), flush=True)
        return

    # 组切分 → 组内间隔
    bursts, cur = [], [arrivals[0]]
    for prev, nxt in zip(arrivals, arrivals[1:]):
        if nxt[0] - prev[0] > GAP_NS:
            bursts.append(cur)
            cur = []
        cur.append(nxt)
    bursts.append(cur)
    singles = [b for b in bursts if len(b) >= 2]
    gaps = [b[i + 1][0] - b[i][0] for b in singles for i in range(len(b) - 1)]
    per_note = collections.defaultdict(list)
    for b in singles:
        t0 = b[0][0]
        for t, n in b:
            per_note[n].append(t - t0)

    def stats(v):
        v = sorted(v)
        if not v:
            return "n=0"
        p = lambda q: v[min(len(v) - 1, int(len(v) * q))]
        return "n=%d min=%.1f P50=%.1f P95=%.1f max=%.1f ms" % (
            len(v), v[0] * 1e3, p(0.5) * 1e3, p(0.95) * 1e3, v[-1] * 1e3)

    print("\n组合数=%d（多音符组合=%d）总音符=%d" % (
        len(bursts), len(singles), len(arrivals)), flush=True)
    print("组内相邻间隔（静默尾窗校准依据，尾窗须 > P95）：")
    print("  %s" % (stats(gaps) if gaps else "  无多音符组合"), flush=True)
    if gaps:
        safe = sorted(gaps)[min(len(gaps) - 1, int(len(gaps) * 0.95))] * 1e3
        print("  建议 turnSilenceMs ≥ %d ms" % (
            (int(safe // 10) + 1) * 10), flush=True)
    print("各音符相对组首的到达延迟：")
    for n in sorted(per_note):
        print("  %s: %s" % (kbd_auto.note_name(n), stats(per_note[n])),
              flush=True)


if __name__ == "__main__":
    main()
