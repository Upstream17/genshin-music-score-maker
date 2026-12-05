#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""BetterGI 原神 21 键 midi JSON 核心编排引擎与校验 SDK。

职责：
1. 唯一权威的 SMF (.mid/.midi) 解析（含 tempo map、轨名、GM Program Change）
2. BetterGI 21 键映射（C3–B5 = 48..83）、八度折叠、上下文吸附（snap/drop/raw）
3. `type:"midi"` JSON 序列化（D/U 排序、30ms 防游标偏移 `U@0` 占位）
4. 逐键按下区间回放与解析器级强校验（`verify_intervals`）
5. 常用微调积木：`cap_polyphony`、`trim_leading_silence`、`split_retriggers`、`transpose_midijson_doc`
"""
from __future__ import annotations

import bisect
import collections
import copy
import json
import os
import re
import struct
import sys

KEYMAP = {
    48: "Z", 50: "X", 52: "C", 53: "V", 55: "B", 57: "N", 59: "M",
    60: "A", 62: "S", 64: "D", 65: "F", 67: "G", 69: "H", 71: "J",
    72: "Q", 74: "W", 76: "E", 77: "R", 79: "T", 81: "Y", 83: "U",
}
LETTER2PITCH = {v: k for k, v in KEYMAP.items()}
LO, HI = min(KEYMAP), max(KEYMAP)
MAJOR_PC = {0, 2, 4, 5, 7, 9, 11}
PITCH_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]
LOW_KEYS = set("ZXCVBNM")

MIN_NOTE_MS = 30
MAX_PRESS_S = 0.20        # 仅供 convert(max_press_s=...) 显式启用时参考；默认不截短按压时长
PAIR_MAXAGE_S = 4.0       # 开音挂了超过这么久，视为源文件漏了 Note-Off（改关最新开音，防传染）
ORPHAN_TAIL_S = 0.5       # 曲终仍未闭合的音符，按这个时值收束（不再一路拉到曲尾）
ZERO_LEN_FIX_S = 0.12     # 源里 on/off 同 tick 的零时长音，补成这个时值（不得越过同键下一个音）
JSON_BPM = 60
JSON_TICKS = 1000

_PART_RE = re.compile(r"^([DU])([A-Z@]+)(\d+)$")
_WARNED_PATHS = set()      # 同一文件只告警一次（批量转换时避免刷屏）


def note_name(pitch: int) -> str:
    return f"{PITCH_NAMES[pitch % 12]}{pitch // 12 - 1}"


def _vlq(data: bytes, idx: int):
    val = 0
    while True:
        byte = data[idx]
        idx += 1
        val = (val << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return val, idx


def parse_smf(path: str) -> dict:
    """解析标准 MIDI 文件（仅支持 PPQ 时间基准，不含 pitch bend 0xE0 自动累加）。

    同音连奏的 Note-On / Note-Off 配对采用**混合策略**：默认 FIFO（off 关最老的开音），
    仅当最老开音已挂超过 `PAIR_MAXAGE_S`（源文件漏 Note-Off）时改关最新的，避免一个
    漏 off 沿该音高向后传染成长音。曲终未闭合的音按 `ORPHAN_TAIL_S` 收束，源里同 tick
    的零时长音按 `ZERO_LEN_FIX_S` 补齐（有界，不越过同键下一个音）。三类修复都会在
    stderr 告警一次，返回值额外带 `orphans` / `cascades` / `zero_fixed` 计数。
    """
    d = open(path, "rb").read()
    if d[:4] != b"MThd":
        raise ValueError("不是标准 MIDI 文件（缺 MThd）")
    hlen = struct.unpack(">I", d[4:8])[0]
    fmt, ntrks, div = struct.unpack(">HHH", d[8:14])
    if div & 0x8000:
        raise ValueError("SMPTE 时间基准，未支持")

    i = 8 + hlen
    tracks = []
    for _ in range(ntrks):
        if d[i:i + 4] != b"MTrk":
            raise ValueError("轨道头损坏")
        tl = struct.unpack(">I", d[i + 4:i + 8])[0]
        i += 8
        end, t, run, ev = i + tl, 0, None, []
        while i < end:
            dt, i = _vlq(d, i)
            t += dt
            b = d[i]
            if b == 0xFF:
                i += 1
                mt = d[i]
                i += 1
                ln, i = _vlq(d, i)
                payload = d[i:i + ln]
                i += ln
                if mt == 0x51 and ln == 3:
                    ev.append((t, "tempo", int.from_bytes(payload, "big")))
                elif mt == 0x03:
                    ev.append((t, "name", payload.decode("utf-8", "replace")))
                continue
            if b in (0xF0, 0xF7):
                i += 1
                ln, i = _vlq(d, i)
                i += ln
                continue
            if b & 0x80:
                run = b
                i += 1
            hi = run >> 4
            ch = run & 0xF
            if hi in (0x9, 0x8):
                n, v = d[i], d[i + 1]
                i += 2
                if hi == 0x9 and v > 0:
                    ev.append((t, "on", (n, v, ch)))
                else:
                    ev.append((t, "off", (n, ch)))
            elif hi in (0xA, 0xB, 0xE):
                i += 2
            elif hi == 0xC:
                ev.append((t, "prog", (d[i], ch)))
                i += 1
            elif hi == 0xD:
                i += 1
            else:
                raise ValueError(f"未知 MIDI 事件 {run:#x}")
        tracks.append(ev)
        i = end

    tempos = sorted({e[0]: (e[0], e[2]) for tr in tracks for e in tr if e[1] == "tempo"}.values())
    if not tempos:
        tempos = [(0, 500000)]

    def to_sec(tick: int) -> float:
        sec, prev, us = 0.0, 0, tempos[0][1]
        for tt, us2 in tempos:
            if tt >= tick:
                break
            sec += (tt - prev) * us / 1e6 / div
            prev, us = tt, us2
        return sec + (tick - prev) * us / 1e6 / div

    notes, opened = [], {}
    programs = {}
    orphans = cascades = 0
    for ti, tr in enumerate(tracks):
        tr_prog = {}
        for e in tr:
            if e[1] == "prog":
                prog, ch = e[2]
                tr_prog.setdefault(ch, prog)
            elif e[1] == "on":
                n, _, ch = e[2]
                # 同轨同通道同音高可以叠置（连奏/踏板）：逐个压栈，等对应的 off 来关。
                opened.setdefault((ti, ch, n), []).append(e[0])
            elif e[1] == "off":
                n, ch = e[2]
                stack = opened.get((ti, ch, n))
                if not stack:
                    continue
                # 同音连奏的 off 常与下一个 on 同 tick 且排在 on 之后，此时栈里有两个开音。
                # 约定 off 关「最老」的那个（FIFO）——关最新的会把刚按下的音判成 0ms 细条。
                # 但当最老的开音已经挂了 PAIR_MAXAGE_S 以上（源文件漏了 Note-Off），
                # 说明这个 off 本来属于新音；此时改关最新的，否则漏一处会沿着该音高
                # 后面每个音一路传染成长音。
                if len(stack) > 1 and to_sec(e[0]) - to_sec(stack[0]) > PAIR_MAXAGE_S:
                    st = stack.pop()
                    cascades += 1
                else:
                    st = stack.pop(0)
                notes.append((to_sec(st), to_sec(e[0]), n, ti, ch))
        programs[ti] = tr_prog

    last_tick = max((e[0] for tr in tracks for e in tr), default=0)
    last = to_sec(last_tick)
    for (ti, ch, n), stack in opened.items():
        for st in stack:
            # 曲终仍未闭合：按 ORPHAN_TAIL_S 收束。以前是拉到曲尾 last，
            # 一个漏掉的 Note-Off 就能造出跨全曲的幽灵长按（并把后续同键音符吞掉）。
            orphans += 1
            notes.append((to_sec(st), min(last, to_sec(st) + ORPHAN_TAIL_S), n, ti, ch))
    # 零时长音修复：源里 on/off 落在同一 tick 时，配对出来是 0 秒。
    # 拨弦琴的按压时长不参与发声，30ms 和 120ms 听感完全一样；但 30ms 会被验收
    # 误判成配对伪影，且它占住键位的时间太短没有意义。这里补一个**有界**的时值：
    # 不得超过同键下一个音的起点，避免补出来的长音把后面那次击弦合并吞掉。
    zero_fixed = 0
    if any(e - s <= 0 for s, e, n, ti, ch in notes):
        starts = collections.defaultdict(list)
        for s, e, n, ti, ch in notes:
            starts[(ti, ch, n)].append(s)
        for k in starts:
            starts[k].sort()
        fixed = []
        for s, e, n, ti, ch in notes:
            if e - s <= 0:
                lst = starts[(ti, ch, n)]
                j = bisect.bisect_right(lst, s)
                avail = (lst[j] - s) if j < len(lst) else ZERO_LEN_FIX_S
                e = s + max(min(ZERO_LEN_FIX_S, avail), MIN_NOTE_MS / 1000.0)
                zero_fixed += 1
            fixed.append((s, e, n, ti, ch))
        notes = fixed

    if (orphans or cascades or zero_fixed) and path not in _WARNED_PATHS:
        _WARNED_PATHS.add(path)
        bits = []
        if orphans:
            bits.append(f"{orphans} 个音缺 Note-Off（按 {ORPHAN_TAIL_S:.1f}s 收束）")
        if cascades:
            bits.append(f"{cascades} 处连奏配对改关最新开音")
        if zero_fixed:
            bits.append(f"{zero_fixed} 个零时长音已补 {ZERO_LEN_FIX_S:.2f}s")
        sys.stderr.write(f"[parse_smf] {os.path.basename(path)}: 源数据已修复 —— " + "、".join(bits) + "\n")

    names = [next((e[2] for e in tr if e[1] == "name"), f"轨道{ti + 1}") for ti, tr in enumerate(tracks)]
    return dict(fmt=fmt, div=div, notes=notes, tempos=tempos, last=last, names=names,
                programs=programs, orphans=orphans, cascades=cascades,
                zero_fixed=zero_fixed, pairing="hybrid")


def fold(note: int) -> int:
    while note < LO:
        note += 12
    while note > HI:
        note -= 12
    return note


def snap(note: int, context=None):
    """把半音吸附到相邻白键；返回 (目标音高, 是否发生吸附, 方向+1/-1/0)。"""
    if note in KEYMAP:
        return note, False, 0
    up, dn = note + 1, note - 1
    if up in KEYMAP and dn in KEYMAP:
        if context and context.get(up, 0) != context.get(dn, 0):
            return (up, True, 1) if context[up] > context[dn] else (dn, True, -1)
        return up, True, 1
    if up in KEYMAP:
        return up, True, 1
    if dn in KEYMAP:
        return dn, True, -1
    return note, False, 0


def _as_note5(notes):
    """兼容 (start, end, pitch) 与 (start, end, pitch, track, ch) 两种元组输入。"""
    out = []
    for item in notes:
        if len(item) == 3:
            out.append((item[0], item[1], item[2], 0, 0))
        elif len(item) >= 5:
            out.append((item[0], item[1], item[2], item[3], item[4]))
        else:
            raise ValueError(f"不支持的音符元组长度: {item}")
    return out


def cap_polyphony(notes, max_keys: int):
    """同一音头最多保留 max_keys 个最高音。"""
    notes5 = _as_note5(notes)
    if not max_keys or max_keys <= 0:
        return notes5, 0
    groups = collections.defaultdict(list)
    for n in notes5:
        groups[round(n[0] * 1000)].append(n)
    kept, dropped = [], 0
    for _, grp in sorted(groups.items()):
        if len(grp) <= max_keys:
            kept.extend(grp)
        else:
            top = sorted(grp, key=lambda x: -x[2])[:max_keys]
            kept.extend(top)
            dropped += len(grp) - len(top)
    return kept, dropped


def trim_leading_silence(notes, target_start_s: float = 0.30):
    """若首音晚于 target_start_s，整体前移时间轴让首音落在 target_start_s。"""
    notes5 = _as_note5(notes)
    if not notes5:
        return notes5, 0.0
    first = min(n[0] for n in notes5)
    shift = first - target_start_s
    if shift <= 0.05:
        return notes5, 0.0
    return [(max(0.0, s - shift), max(0.0, e - shift), p, ti, ch) for s, e, p, ti, ch in notes5], shift


def split_retriggers(intervals, gap_s: float = 0.035, min_dur_s: float = 0.030):
    """拨奏语义：对同键重叠或间隔 < gap_s 的相邻击键，缩短前音尾巴而不是合并。"""
    by_key = collections.defaultdict(list)
    for s, e, p in intervals:
        by_key[p].append((float(s), float(e)))
    out = []
    for p, lst in by_key.items():
        lst.sort()
        cur = []
        for s, e in lst:
            e = max(e, s + min_dur_s)
            if cur and s - cur[-1][0] < gap_s:
                cur[-1] = (cur[-1][0], max(cur[-1][1], e))
                continue
            if cur and cur[-1][1] > s - gap_s:
                ps = cur[-1][0]
                cur[-1] = (ps, max(ps + min_dur_s, s - gap_s))
            cur.append((s, e))
        for s, e in cur:
            out.append((s, e, p))
    out.sort()
    return out


def convert(notes, mode: str = "snap", transpose: int = 0, max_press_s=None):
    """将音符列表映射为 21 键按压区间 [(start_s, end_s, pitch), ...]，返回 (intervals, stats)。

    ⚠ **默认保留源 MIDI 的原始时值**（`max_press_s=None`）。风物之诗琴是拨弦，按住多久
    对听感没有影响——但这不等于时值该被抹掉：按键长条在钢琴卷帘里就是"这个音多长"的
    可读信息，源谱写 3.6s 就保留 3.6s。**真正要修的是坏数据**（漏 Note-Off 拉出的跨曲
    长音、同 tick 的零时长音），那两件事在 `parse_smf()` 里已经兜住了。

    同键多声部叠置在合并阶段按起点分流：起点相同（重复轨）去重、起点拉得开的**截短
    前一条**（两次击弦都保留，不吞音）、起点太密的才合并。全曲每层各自变换后再调用。

    给 `max_press_s` 传一个小值（如 0.2）才会统一截短按压时长，仅在"卷帘太长看不清"
    这类显示偏好下使用。
    """
    notes5 = _as_note5(notes)
    st = dict(
        total=0, orig_ok=0, mapped=0, mapped_notes=0, folded=0,
        snapped_up=0, snapped_down=0, dropped=0, merged=0, retrigger=0,
        truncated=0, max_chord=0, press_clamped=0,
    )
    min_dur = MIN_NOTE_MS / 1000.0
    max_press = max(float(max_press_s), min_dur) if max_press_s else float("inf")
    plan = []

    def _press(s, e):
        e2 = max(e, s + min_dur)
        if e2 - s > max_press:
            st["press_clamped"] += 1
            e2 = s + max_press
        return s, e2

    for start, end, n, _, _ in notes5:
        st["total"] += 1
        t = n + transpose
        f = fold(t)
        if f in KEYMAP:
            st["orig_ok"] += 1

        if mode == "drop":
            if f in KEYMAP:
                plan.append((*_press(start, end), f))
            else:
                st["dropped"] += 1
            continue

        folded = f != t
        if mode == "raw":
            if f in KEYMAP:
                plan.append((*_press(start, end), f))
                st["folded"] += int(folded)
            else:
                st["dropped"] += 1
            continue

        ctx = None
        if f not in KEYMAP:
            ctx = collections.Counter()
            for s2, _, n2, _, _ in notes5:
                if abs(s2 - start) <= 1.0:
                    v = fold(n2 + transpose)
                    if v in KEYMAP:
                        ctx[v] += 1
        tgt, snapped, direction = snap(f, ctx)
        if tgt not in KEYMAP:
            tgt, snapped, direction = snap(fold(tgt), ctx)
        if snapped:
            st["snapped_up" if direction > 0 else "snapped_down"] += 1
        plan.append((*_press(start, end), tgt))
        st["folded"] += int(folded)

    st["mapped_notes"] = len(plan)

    bykey = collections.defaultdict(list)
    for s, e, v in plan:
        bykey[v].append((s, e))
    # 一个键同一时刻只能有一次触键。按起点处理三种情况：
    #   起点相同（重复轨 / 复制轨）→ 合并成一条
    #   起点拉得开（够放下一个最短音 + 一次空隙）→ **把前一条截短，两次击弦都保留**
    #   起点太密（< min_dur + RETRIG_GAP）→ 物理上分辨不开，只算一次击弦
    RETRIG_GAP = 0.035
    SAME_HIT = 0.001
    intervals = []
    for v, iv in bykey.items():
        iv.sort()
        out = []
        for s, e in iv:
            if not out:
                out.append((s, e))
                continue
            ps, pe = out[-1]
            if abs(s - ps) <= SAME_HIT:
                out[-1] = (ps, max(pe, e))
                st["merged"] += 1
            elif s - ps >= min_dur + RETRIG_GAP:
                if s < pe + RETRIG_GAP:          # 前音尾巴压到后音 → 截短，别合并
                    out[-1] = (ps, s - RETRIG_GAP)
                    st["truncated"] += 1
                else:
                    st["retrigger"] += 1
                out.append((s, e))
            else:
                out[-1] = (ps, max(pe, e))
                st["merged"] += 1
        intervals.extend((s, e, v) for s, e in out)
    intervals.sort()
    st["mapped"] = len(intervals)

    ev = []
    for s, e, _ in intervals:
        ev.append((s, 1))
        ev.append((e, -1))
    ev.sort(key=lambda x: (x[0], x[1]))
    cur = mx = 0
    for _, d in ev:
        cur += d
        mx = max(mx, cur)
    st["max_chord"] = mx
    return intervals, st


def to_midijson(intervals):
    """生成 (notes_str, events)，按 ticks=1000, bpm=60 (1 tick = 1 ms) 并插入 U@0 防游标漂移。"""
    events = []
    for s, e, v in intervals:
        t0 = int(round(s * 1000))
        dur = max(int(round((e - s) * 1000)), MIN_NOTE_MS)
        events.append((t0, True, KEYMAP[v]))
        events.append((t0 + dur, False, KEYMAP[v]))
    events.sort(key=lambda x: (x[0], 0 if not x[1] else 1))

    parts, prev = [], 0
    for t, isdown, key in events:
        t = max(t, prev)
        parts.append(f"{'D' if isdown else 'U'}{key}{t - prev}")
        prev = t

    fixed = []
    for i, part in enumerate(parts):
        fixed.append(part)
        if i + 1 < len(parts):
            m1, m2 = _PART_RE.match(part), _PART_RE.match(parts[i + 1])
            if (m1 and m2 and m1.group(1) == "U" and m2.group(1) == "D"
                    and any(k in m2.group(2) for k in m1.group(2))):
                fixed.append("U@0")
    return "|".join(fixed), events


def replay(notes: str, bpm=JSON_BPM, ticks=JSON_TICKS):
    """复刻 BetterGI ParseMidiJsonTimeline（含两个 30ms 全局游标分支）。"""
    bpm_f, ticks_i = float(bpm), max(1, int(round(float(ticks))))
    out, cursor = [], 0.0
    prev_status = prev_keys = ""
    prev_was_event = False
    raw = [p for p in notes.split("|") if p]
    for i, part in enumerate(raw):
        m = _PART_RE.match(part)
        if not m:
            raise ValueError(f"事件无法解析: {part}")
        status, keys, dt = m.group(1), m.group(2), int(m.group(3))
        delay = dt * 60000.0 / (bpm_f * ticks_i)
        cursor += delay
        if status == "D" and prev_was_event and prev_status == "U" \
                and any(k in keys for k in prev_keys) and delay < 30:
            cursor += 30
        elif status == "U" and keys != "@" and delay >= 30 and i + 1 < len(raw):
            nm = _PART_RE.match(raw[i + 1])
            if nm and nm.group(1) == "D" and any(k in keys for k in nm.group(2)):
                cursor -= 30
        for k in keys:
            if k != "@":
                out.append((cursor, k, status == "D"))
        prev_status, prev_keys, prev_was_event = status, keys, True
    return out


def decode_events(notes_str: str, bpm=JSON_BPM, ticks=JSON_TICKS):
    """纯 delta 解码为 [(ms, key, is_down), ...]；支持任意 bpm/ticks 折算真实毫秒。"""
    bpm_f = float(bpm) if float(bpm) > 0 else float(JSON_BPM)
    ticks_i = max(1, int(round(float(ticks))))
    scale = 1.0 if (bpm_f == JSON_BPM and ticks_i == JSON_TICKS) else 60000.0 / (bpm_f * ticks_i)
    out, cur_ticks = [], 0
    for part in [p for p in notes_str.split("|") if p]:
        m = _PART_RE.match(part)
        if not m:
            raise ValueError(f"事件无法解析: {part}")
        cur_ticks += int(m.group(3))
        ms = cur_ticks if scale == 1.0 else int(round(cur_ticks * scale))
        is_down = m.group(1) == "D"
        for k in m.group(2):
            if k != "@":
                out.append((ms, k, is_down))
    return out


def press_intervals(events):
    """(ms, key, is_down) -> {key: [(down_ms, up_ms), ...]}，同键 FIFO 配对。"""
    opened = {}
    iv = collections.defaultdict(list)
    for t, k, down in events:
        if down:
            opened.setdefault(k, []).append(t)
        elif opened.get(k):
            iv[k].append((opened[k].pop(0), t))
    return iv


def load_json_intervals(path: str):
    """读取 type:midi JSON 并按自身 bpm/ticks 折算为真实毫秒区间。"""
    doc = json.load(open(path, "r", encoding="utf-8-sig"))
    if not isinstance(doc, dict) or not isinstance(doc.get("notes"), str):
        raise ValueError("不是合法的 type:midi JSON（缺少字符串 notes 字段）")
    bpm = doc.get("bpm", JSON_BPM)
    ticks = doc.get("ticks", JSON_TICKS)
    ev = decode_events(doc["notes"], bpm=bpm, ticks=ticks)
    by_key = press_intervals(ev)
    intervals_s = sorted((s / 1000.0, e / 1000.0, LETTER2PITCH[k])
                         for k, lst in by_key.items() if k in LETTER2PITCH for s, e in lst)
    return doc, intervals_s, by_key


def verify_intervals(intervals, notes_str: str, tol_ms: float = 2.0):
    """用 BetterGI 游标语义重放 notes_str，与源 intervals（秒）逐键比对按下区间。"""
    raw = replay(notes_str, JSON_BPM, JSON_TICKS)
    got = press_intervals(raw)
    exp = collections.defaultdict(list)
    for s, e, v in intervals:
        t0 = int(round(s * 1000))
        exp[KEYMAP[v]].append((t0, t0 + max(int(round((e - s) * 1000)), MIN_NOTE_MS)))
    max_dev, pairs, miss = 0.0, 0, 0
    for k in set(list(got) + list(exp)):
        g, x = sorted(got.get(k, [])), sorted(exp.get(k, []))
        if len(g) != len(x):
            miss += abs(len(g) - len(x))
        for (gs, ge), (xs, xe) in zip(g, x):
            max_dev = max(max_dev, abs(gs - xs), abs(ge - xe))
            pairs += 1
    return (max_dev <= tol_ms and miss == 0), max_dev, pairs, miss


def build_score_doc(name: str, notes_str: str, *, author: str = "MIDI 转换",
                    description: str = "", time_signature: str = "4/4",
                    bpm=JSON_BPM, ticks=JSON_TICKS, instrument: str = "风物之诗琴") -> dict:
    return {
        "name": name,
        "author": author,
        "instrument": instrument,
        "type": "midi",
        "description": description,
        "time_signature": time_signature,
        "bpm": str(bpm),
        "ticks": str(ticks),
        "notes": notes_str,
    }


def transpose_midijson_doc(doc: dict, semitones: int):
    """对现有 type:midi JSON 字典做整体半音平移（常用于 ±12 移八度），返回 (new_doc, stats)。"""
    notes = doc.get("notes")
    if not isinstance(notes, str):
        raise ValueError("不是 type:midi 的 MidiJson（notes 非字符串）")

    def _stats(s: str):
        d = u = tot = low = 0
        for part in s.split("|"):
            m = _PART_RE.match(part)
            if not m:
                continue
            if m.group(1) == "D":
                d += 1
            else:
                u += 1
            for k in m.group(2):
                if k == "@":
                    continue
                tot += 1
                if k in LOW_KEYS:
                    low += 1
        return d, u, tot, low

    out = []
    for part in notes.split("|"):
        m = _PART_RE.match(part)
        if not m:
            out.append(part)
            continue
        st, keys, dt = m.group(1), m.group(2), m.group(3)
        nk = []
        for k in keys:
            if k == "@":
                nk.append("@")
                continue
            if k not in LETTER2PITCH:
                raise ValueError(f"非法按键 {k}")
            p = LETTER2PITCH[k] + semitones
            if p not in KEYMAP:
                raise ValueError(f"键 {k}(音高 {LETTER2PITCH[k]}) 平移 {semitones} 后越界 ({p})")
            nk.append(KEYMAP[p])
        out.append(f"{st}{''.join(nk)}{dt}")
    new_notes = "|".join(out)

    od, ou, ot, olow = _stats(notes)
    nd, nu, nt, nlow = _stats(new_notes)
    if (od, ou, ot) != (nd, nu, nt):
        raise ValueError(f"事件数不一致: {od}/{ou}/{ot} -> {nd}/{nu}/{nt}")

    iv = press_intervals(decode_events(new_notes, bpm=JSON_BPM, ticks=JSON_TICKS))
    check_iv = [(s / 1000.0, e / 1000.0, LETTER2PITCH[k]) for k, lst in iv.items() for s, e in lst]
    ok, dev, _, miss = verify_intervals(check_iv, new_notes)
    if not ok:
        raise ValueError(f"强校验不通过: 偏差 {dev:.1f}ms, 缺 {miss}")

    new_doc = copy.deepcopy(doc)
    new_doc["notes"] = new_notes
    desc = str(new_doc.get("description") or "").rstrip("｜|")
    tag = f"整体移调（{semitones} 半音）：零折叠零吸附；低音键 {olow} → {nlow}"
    new_doc["description"] = f"{desc}｜{tag}" if desc else tag
    return new_doc, dict(total=ot, low_before=olow, low_after=nlow, dev_ms=dev)


def detect_key_segments(notes, *, switch_penalty: float = 8.0, cluster_s: float = 0.035) -> list[dict]:
    """用 Viterbi DP 在原 MIDI 时间轴上自动切分转调段落（过滤通道 9 鼓轨）。"""
    notes5 = sorted((n for n in _as_note5(notes) if n[4] != 9), key=lambda x: (x[0], x[2]))
    if not notes5:
        return []
    clusters = []
    for n in notes5:
        if not clusters or (n[0] - clusters[-1][0][0]) > cluster_s:
            clusters.append([n])
        else:
            clusters[-1].append(n)

    tps = list(range(-6, 6))
    m_len = len(clusters)
    dp = [[0.0] * 12 for _ in range(m_len)]
    back = [[0] * 12 for _ in range(m_len)]
    for ti, tp in enumerate(tps):
        dp[0][ti] = sum(1.0 for x in clusters[0] if (x[2] + tp) % 12 not in MAJOR_PC)

    for i in range(1, m_len):
        cl = clusters[i]
        emis = [sum(1.0 for x in cl if (x[2] + tp) % 12 not in MAJOR_PC) for tp in tps]
        for ti in range(12):
            best_c = dp[i - 1][ti]
            best_p = ti
            for pi in range(12):
                if pi == ti:
                    continue
                c = dp[i - 1][pi] + switch_penalty
                if c < best_c:
                    best_c = c
                    best_p = pi
            dp[i][ti] = best_c + emis[ti]
            back[i][ti] = best_p

    cur = min(range(12), key=lambda ti: dp[-1][ti])
    path = [0] * m_len
    for i in range(m_len - 1, -1, -1):
        path[i] = tps[cur]
        cur = back[i][cur]

    segs = []
    s_idx = 0
    for i in range(1, m_len + 1):
        if i == m_len or path[i] != path[s_idx]:
            tp = path[s_idx]
            seg_notes = [x for cl in clusters[s_idx:i] for x in cl]
            blacks = sum(1 for x in seg_notes if (x[2] + tp) % 12 not in MAJOR_PC)
            ps = [x[2] for x in seg_notes]
            segs.append({
                "start_s": clusters[s_idx][0][0],
                "end_s": clusters[i - 1][-1][0],
                "tp_mod12": tp,
                "count": len(seg_notes),
                "black_count": blacks,
                "white_rate": (len(seg_notes) - blacks) / max(1, len(seg_notes)),
                "lo_orig": min(ps),
                "hi_orig": max(ps),
            })
            s_idx = i
    return segs


def apply_section_transposes(notes, sections, *, orig_shift_s: float = 0.0):
    """按原 MIDI 时间轴分段移调；sections 为 [(start_s, end_s, tp), ...]。"""
    notes5 = _as_note5(notes)
    sec_list = sorted((float(a), float(b), int(tp)) for a, b, tp in sections)
    if not sec_list:
        raise ValueError("sections 不能为空")

    def _pick_tp(t_orig: float) -> int:
        for a, b, tp in sec_list:
            if a <= t_orig < b:
                return tp
        return sec_list[0][2] if t_orig < sec_list[0][0] else sec_list[-1][2]

    out = []
    over_hi = under_lo = 0
    for s, e, p, ti, ch in notes5:
        tp = _pick_tp(s + orig_shift_s)
        np = p + tp
        if np > HI:
            over_hi += 1
        elif np < LO:
            under_lo += 1
        out.append((s, e, np, ti, ch))

    register_jumps = []
    for i in range(len(sec_list) - 1):
        dtp = sec_list[i + 1][2] - sec_list[i][2]
        if abs(dtp) >= 7:
            register_jumps.append((sec_list[i], sec_list[i + 1], dtp))

    ps = [x[2] for x in out]
    stats = {
        "total": len(out),
        "over_hi": over_hi,
        "under_lo": under_lo,
        "lo_pitch": min(ps) if ps else None,
        "hi_pitch": max(ps) if ps else None,
        "register_jumps": register_jumps,
    }
    return out, stats


def resolve_accidentals_harmonically(
    notes,
    *,
    cluster_s: float = 0.035,
    passing_max_dur_s: float = 0.16,
    drop_passing: bool = True,
):
    """按并发和声协和度解析变化音黑键（先识别孤立半音经过音，再评估 ±1 协和度）。"""
    notes5 = sorted(_as_note5(notes), key=lambda x: (x[0], x[2]))
    whites = [(s, e, p) for s, e, p, _, _ in notes5 if p % 12 in MAJOR_PC]

    def _chord_score(cand_pc: int, chord_pcs: dict[int, float], bass_pc: int | None) -> float:
        score = 0.0
        for cpc, weight in chord_pcs.items():
            iv = (cand_pc - cpc) % 12
            if iv in (1, 11):
                score -= 5.0 * weight
            elif iv in (2, 10):
                score -= 1.2 * weight
            elif iv in (3, 4, 8, 9):
                score += 3.0 * weight
            elif iv in (5, 7):
                score += 2.2 * weight
            elif iv == 0:
                score += 0.5 * weight
        if bass_pc is not None:
            biv = (cand_pc - bass_pc) % 12
            if biv in (3, 4, 7):
                score += 1.5
            elif biv in (1, 11):
                score -= 3.0
        return score

    out = []
    dropped_passing = snapped_up = snapped_down = 0
    by_pc = collections.Counter()

    for idx, (s, e, p, ti, ch) in enumerate(notes5):
        if p % 12 in MAJOR_PC:
            out.append((s, e, p, ti, ch))
            continue

        # 1. 孤立纯半音经过音判定（无并发实音且前后白键呈级进夹心 p-1 / p+1）
        if drop_passing and (e - s) <= passing_max_dur_s:
            has_conc = any(
                abs(s2 - s) <= cluster_s and (j != idx)
                for j, (s2, _, _, _, _) in enumerate(notes5)
            )
            if not has_conc:
                prev_w = [q for s2, _, q in whites if cluster_s < (s - s2) <= 0.40]
                next_w = [q for s2, _, q in whites if cluster_s < (s2 - s) <= 0.40]
                if prev_w and next_w and {prev_w[-1], next_w[0]} == {p - 1, p + 1}:
                    dropped_passing += 1
                    continue

        # 2. 并发与局部和声打分
        chord_pcs: collections.Counter = collections.Counter()
        bass_p = None
        for s2, e2, q in whites:
            dt = abs(s2 - s)
            if dt <= 0.04:
                chord_pcs[q % 12] += 3.0
                if bass_p is None or q < bass_p:
                    bass_p = q
            elif dt <= 0.25 or (s2 <= s <= e2):
                chord_pcs[q % 12] += 1.0
            elif dt <= 0.55:
                chord_pcs[q % 12] += 0.35

        bass_pc = (bass_p % 12) if bass_p is not None else None
        su = _chord_score((p + 1) % 12, chord_pcs, bass_pc)
        sd = _chord_score((p - 1) % 12, chord_pcs, bass_pc)
        if abs(su - sd) > 1e-9:
            delta = 1 if su > sd else -1
        else:
            prev_w = [q for s2, _, q in whites if 0.0 <= (s - s2) <= 0.40]
            next_w = [q for s2, _, q in whites if 0.0 < (s2 - s) <= 0.40]
            adj = (next_w[0] if next_w else (prev_w[-1] if prev_w else None))
            if adj is not None and abs((p + 1) - adj) != abs((p - 1) - adj):
                delta = 1 if abs((p + 1) - adj) < abs((p - 1) - adj) else -1
            else:
                delta = -1 if (p % 12) in (3, 6, 8) else 1

        if delta > 0:
            snapped_up += 1
        else:
            snapped_down += 1
        by_pc[f"{PITCH_NAMES[p % 12]}->{delta:+d}"] += 1
        out.append((s, e, p + delta, ti, ch))

    stats = {
        "dropped_passing": dropped_passing,
        "snapped_up": snapped_up,
        "snapped_down": snapped_down,
        "by_pc": dict(by_pc),
    }
    return out, stats


def lift_low_bass(notes, *, lo: int = LO, cluster_s: float = 0.035, drop_minor2nd: bool = True):
    """把低于 C3(48) 的低音按八度上提，并剔除同簇重复或小二度刺耳碰撞（不改动音头时间）。"""
    notes5 = sorted(_as_note5(notes), key=lambda x: (x[0], x[2]))
    clusters = []
    for n in notes5:
        if not clusters or (n[0] - clusters[-1][0][0]) > cluster_s:
            clusters.append([n])
        else:
            clusters[-1].append(n)

    out = []
    kept = dropped_dup = dropped_clash = 0
    for cl in clusters:
        in_range = {n[2] for n in cl if n[2] >= lo}
        for s, e, p, ti, ch in cl:
            if p >= lo:
                out.append((s, e, p, ti, ch))
                continue
            lifted = p
            while lifted < lo:
                lifted += 12
            if lifted in in_range:
                dropped_dup += 1
                continue
            if drop_minor2nd and any(abs(lifted - q) == 1 for q in in_range):
                dropped_clash += 1
                continue
            in_range.add(lifted)
            kept += 1
            out.append((s, e, lifted, ti, ch))

    return out, {"kept": kept, "dropped_dup": dropped_dup, "dropped_clash": dropped_clash}


def enforce_min_gap(
    intervals,
    *,
    min_gap_s: float = 0.030,
    trim_gap_s: float = 0.035,
    min_dur_s: float = 0.030,
):
    """BetterGI 协议终检清理：合并 <trim_gap_s 叠击、拆解叠置重击、保证最短时长与最小间隔。"""
    by_key = collections.defaultdict(list)
    for s, e, p in intervals:
        s_f = float(s)
        e_f = max(float(e), s_f + min_dur_s)
        by_key[int(p)].append((s_f, e_f))

    merged_double = 0
    iv_merged = []
    for p, lst in by_key.items():
        lst.sort(key=lambda x: (x[0], x[1]))
        cur = []
        for s_f, e_f in lst:
            if cur and (s_f - cur[-1][0]) < trim_gap_s:
                cur[-1] = (cur[-1][0], max(cur[-1][1], e_f))
                merged_double += 1
            else:
                cur.append((s_f, e_f))
        for s_f, e_f in cur:
            iv_merged.append((s_f, e_f, p))
    iv_merged.sort()

    iv_split = split_retriggers(iv_merged, gap_s=trim_gap_s, min_dur_s=min_dur_s)

    by_key2 = collections.defaultdict(list)
    for s, e, p in iv_split:
        by_key2[p].append([float(s), max(float(e), float(s) + min_dur_s)])

    gap_trimmed = gap_dropped = 0
    iv_final = []
    for p, lst in by_key2.items():
        lst.sort(key=lambda x: (x[0], x[1]))
        cur = []
        for s_f, e_f in lst:
            if cur:
                ps, pe = cur[-1]
                if s_f - pe < min_gap_s:
                    new_pe = s_f - trim_gap_s
                    if new_pe - ps >= min_dur_s:
                        cur[-1][1] = new_pe
                        gap_trimmed += 1
                    else:
                        if (e_f - s_f) > (pe - ps):
                            cur[-1] = [s_f, e_f]
                        gap_dropped += 1
                        continue
            cur.append([s_f, e_f])
        for s_f, e_f in cur:
            iv_final.append((s_f, e_f, p))
    iv_final.sort()
    return iv_final, {
        "merged_double": merged_double,
        "gap_trimmed": gap_trimmed,
        "gap_dropped": gap_dropped,
        "count": len(iv_final),
    }
