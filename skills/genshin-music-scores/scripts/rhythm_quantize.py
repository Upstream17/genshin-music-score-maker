#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""通用节奏诊断与两级去抖稳拍模块（保留有意扫弦与连奏琶音）。

职责：
1. `diagnose_timing(notes)`: 诊断微错拍比例、主拍脉搏、局部节拍抖动（MAD ms）与前后速度漂移（%）。
2. `align_chords_and_strums(notes, ...)`: 一级和弦去抖——合并孤立双手错拍、对齐普通和弦内手指先后抖动，
   同时保留单调升降的快速扫弦（>=3 不同音头）。
3. `quantize_rhythm(notes, ...)`: 二级全曲稳拍——分离节拍骨架与短链装饰/琶音，
   支持无锚点有界 DP 与段落锚点 DP，把骨架对齐至均匀十六分音符网格并按比例无损还原装饰琶音。
4. `make_cadence_arpeggio(...)`: 生成结尾跨音区琶音收束音符。
"""
from __future__ import annotations

import collections
import math
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import midi_to_midijson as m2  # noqa: E402


def _cluster_raw(notes5, chord_window_s: float = 0.035):
    clusters = []
    for n in sorted(notes5, key=lambda x: (x[0], x[2])):
        if not clusters or (n[0] - clusters[-1][0][0]) > chord_window_s:
            clusters.append([n])
        else:
            clusters[-1].append(n)
    return clusters


def _estimate_pulse(c_t: list[float]) -> tuple[float, float]:
    """从聚类音头序列自动估计主八分/拍脉搏 P (0.22..0.65s) 与十六分步长 sub_s = P/2。"""
    iois = [c_t[i] - c_t[i - 1] for i in range(1, len(c_t)) if 0.12 <= (c_t[i] - c_t[i - 1]) <= 0.70]
    if len(iois) < 8:
        return 0.175, 0.350
    bins = collections.Counter(round(dt, 2) for dt in iois if 0.22 <= dt <= 0.65)
    if not bins:
        med = statistics.median(iois)
        p = max(0.22, min(0.65, med))
        return p / 2.0, p
    best_p = max(
        bins.keys(),
        key=lambda b: bins.get(round(b - 0.01, 2), 0) + 2 * bins[b] + bins.get(round(b + 0.01, 2), 0),
    )
    near = [dt for dt in iois if abs(dt - best_p) <= 0.22 * best_p]
    p = statistics.median(near) if near else best_p
    return p / 2.0, p


def _is_fast_strum(cl, strum_span_s: float = 0.020) -> bool:
    if len(cl) < 3:
        return False
    s_cl = sorted(cl, key=lambda x: (x[0], x[2]))
    distinct_onsets = len({round(x[0], 4) for x in s_cl})
    if distinct_onsets < 3 or (s_cl[-1][0] - s_cl[0][0]) < strum_span_s:
        return False
    ps = [x[2] for x in s_cl]
    return all(ps[k] < ps[k + 1] for k in range(len(ps) - 1)) or all(
        ps[k] > ps[k + 1] for k in range(len(ps) - 1)
    )


def _merge_two_hand_splits(raw_clusters, split_merge_s: float, roll_cut_s: float):
    if not raw_clusters:
        return [], 0
    c_t_raw = [statistics.median(x[0] for x in cl) for cl in raw_clusters]

    def is_roll_step(idx: int) -> bool:
        t0, t1 = c_t_raw[idx - 1], c_t_raw[idx]
        if (t1 - t0) > split_merge_s:
            return True
        pdt = (t0 - c_t_raw[idx - 2]) if idx >= 2 else 9.9
        ndt = (c_t_raw[idx + 1] - t1) if idx + 1 < len(raw_clusters) else 9.9
        if pdt <= roll_cut_s or ndt <= roll_cut_s:
            return True
        if (len(raw_clusters[idx - 1]) == 1 and len(raw_clusters[idx]) == 1
                and 0 < (raw_clusters[idx][0][2] - raw_clusters[idx - 1][0][2]) <= 7):
            return True
        return False

    clusters = [raw_clusters[0][:]]
    merged_2hand = 0
    for i in range(1, len(raw_clusters)):
        t_prev = statistics.median(x[0] for x in clusters[-1])
        if (c_t_raw[i] - t_prev) <= split_merge_s and not is_roll_step(i):
            clusters[-1].extend(raw_clusters[i])
            merged_2hand += 1
        else:
            clusters.append(raw_clusters[i][:])
    return clusters, merged_2hand


def diagnose_timing(notes) -> dict:
    """分析 MIDI 节奏健康度（过滤通道 9 鼓轨），识别真人录制抖动与速度漂移。"""
    notes5 = [n for n in m2._as_note5(notes) if n[4] != 9]
    notes5.sort(key=lambda x: (x[0], x[2]))
    if len(notes5) < 12:
        return {
            "micro_stagger_ratio": 0.0,
            "pulse_s": 0.350,
            "sub_s": 0.175,
            "est_bpm": 85.7,
            "jitter_ms": 0.0,
            "tempo_drift_pct": 0.0,
            "needs_chord_align": False,
            "needs_quantize": False,
            "summary": "音符过少，跳过节奏诊断",
        }

    ons = [n[0] for n in notes5]
    gaps = [b - a for a, b in zip(ons, ons[1:])]
    micro_cnt = sum(1 for g in gaps if 0.0 < g <= 0.035)
    micro_stagger_ratio = micro_cnt / max(1, len(gaps))

    raw_cl = _cluster_raw(notes5, 0.035)
    c_t = [statistics.median(x[0] for x in cl) for cl in raw_cl]
    sub_s, pulse_s = _estimate_pulse(c_t)
    est_bpm = 15.0 / sub_s

    beat_pairs = []
    for i in range(1, len(c_t)):
        dt = c_t[i] - c_t[i - 1]
        if 0.72 * pulse_s <= dt <= 1.28 * pulse_s:
            beat_pairs.append((c_t[i - 1], dt))

    abs_devs = []
    for t, dt in beat_pairs:
        loc = [d for t2, d in beat_pairs if abs(t2 - t) <= 10.0]
        ref = statistics.median(loc) if len(loc) >= 4 else pulse_s
        abs_devs.append(abs(dt - ref))
    mad_s = statistics.median(abs_devs) if abs_devs else 0.0
    jitter_ms = mad_s * 1.4826 * 1000.0

    t_min, t_max = ons[0], ons[-1]
    span = t_max - t_min
    third_bpms = []
    if span >= 24.0:
        for k in range(3):
            a = t_min + k * span / 3.0
            b = t_min + (k + 1) * span / 3.0
            seg = [d for t, d in beat_pairs if a <= t < b]
            if len(seg) >= 4:
                third_bpms.append(30.0 / statistics.median(seg))
    tempo_drift_pct = ((max(third_bpms) - min(third_bpms)) / est_bpm * 100.0) if len(third_bpms) >= 2 else 0.0

    needs_chord_align = micro_stagger_ratio >= 0.20
    needs_quantize = (micro_stagger_ratio >= 0.20 and jitter_ms >= 10.0) or jitter_ms >= 14.0 or tempo_drift_pct >= 8.0
    summary = (
        f"微错拍 {micro_stagger_ratio * 100:.1f}%｜实测脉搏 ≈{est_bpm:.1f}BPM"
        f"｜拍点抖动 {jitter_ms:.1f}ms｜段落速度漂移 {tempo_drift_pct:.1f}%"
    )
    return {
        "micro_stagger_ratio": micro_stagger_ratio,
        "pulse_s": pulse_s,
        "sub_s": sub_s,
        "est_bpm": est_bpm,
        "jitter_ms": jitter_ms,
        "tempo_drift_pct": tempo_drift_pct,
        "needs_chord_align": needs_chord_align,
        "needs_quantize": needs_quantize,
        "summary": summary,
    }


def align_chords_and_strums(
    notes,
    *,
    chord_window_s: float = 0.035,
    split_merge_s: float = 0.046,
    strum_span_s: float = 0.020,
    strum_step_s: float = 0.018,
    roll_cut_s: float | None = None,
):
    """一级和弦去抖：对齐同时和弦内手指微错拍，合并孤立双手错拍，同时保留单调扫弦。"""
    notes5 = m2._as_note5(notes)
    if not notes5:
        return [], [], {"clusters": 0, "merged_2hand": 0, "fast_strums": 0}

    raw_cl = _cluster_raw(notes5, chord_window_s)
    c_t_raw = [statistics.median(x[0] for x in cl) for cl in raw_cl]
    sub_s, pulse_s = _estimate_pulse(c_t_raw)
    if roll_cut_s is None:
        roll_cut_s = min(0.135, max(0.095, 0.72 * sub_s))

    clusters, merged_2hand = _merge_two_hand_splits(raw_cl, split_merge_s, roll_cut_s)
    aligned = []
    clusters_meta = []
    fast_strums = 0

    for cl in clusters:
        s_cl = sorted(cl, key=lambda x: (x[0], x[2]))
        c_t = statistics.median(x[0] for x in s_cl)
        strum = _is_fast_strum(s_cl, strum_span_s=strum_span_s)
        if strum:
            fast_strums += 1
        base_t = s_cl[0][0] if strum else c_t
        new_cl = []
        for idx, (s, e, p, ti, ch) in enumerate(s_cl):
            ns = base_t + (idx * strum_step_s if strum else 0.0)
            dur = max(0.030, e - s)
            item = (ns, ns + dur, p, ti, ch)
            new_cl.append(item)
            aligned.append(item)
        clusters_meta.append({
            "t": c_t,
            "is_strum": strum,
            "orig_notes": s_cl,
            "aligned_notes": new_cl,
        })

    stats = {
        "clusters": len(clusters),
        "merged_2hand": merged_2hand,
        "fast_strums": fast_strums,
        "pulse_s": pulse_s,
        "sub_s": sub_s,
        "roll_cut_s": roll_cut_s,
    }
    return aligned, clusters_meta, stats


def _huber(x: float, delta: float = 0.40) -> float:
    ax = abs(x)
    return 0.5 * ax * ax if ax <= delta else delta * (ax - 0.5 * delta)


def quantize_rhythm(
    notes,
    *,
    bpm: float | None = None,
    target_start_s: float = 0.30,
    anchors: list[tuple[float, int]] | None = None,
    ritardando_factors: list[float] | None = None,
    chord_window_s: float = 0.035,
    split_merge_s: float = 0.046,
    strum_step_s: float = 0.018,
):
    """二级全曲稳拍：分离骨架与连奏琶音/倚音，Viterbi DP 对齐十六分网格并还原装饰音比例。"""
    notes5 = m2._as_note5(notes)
    if len(notes5) < 4:
        return notes5, {"target_bpm": bpm or 0.0, "skeleton_count": len(notes5), "rolls_preserved": 0}

    _, meta, st1 = align_chords_and_strums(
        notes5,
        chord_window_s=chord_window_s,
        split_merge_s=split_merge_s,
        strum_step_s=strum_step_s,
    )
    clusters = [m["orig_notes"] for m in meta]
    c_t = [m["t"] for m in meta]
    s_sub_glob = st1["sub_s"]
    p_glob = st1["pulse_s"]
    roll_cut = st1["roll_cut_s"]

    if len(clusters) < 2:
        return [x for m in meta for x in m["aligned_notes"]], {
            "target_bpm": bpm or (15.0 / s_sub_glob),
            "est_bpm": 15.0 / s_sub_glob,
            "merged_2hand": st1["merged_2hand"],
            "fast_strums": st1["fast_strums"],
            "skeleton_count": len(clusters),
            "rolls_preserved": 0,
            "step_err_med_ms": 0.0,
            "step_err_p90_ms": 0.0,
            "step_err_max_ms": 0.0,
            "end_grid_time": target_start_s,
        }

    # 分离节拍骨架与短链连奏琶音/倚音
    is_skel = [True] * len(clusters)
    i = 0
    chains = 0
    while i < len(clusters):
        j = i
        while j + 1 < len(clusters) and (c_t[j + 1] - c_t[j]) < roll_cut:
            j += 1
        if j > i:
            chains += 1
            span = c_t[j] - c_t[i]
            if span <= 0.88 * s_sub_glob:
                def _score_anc(k: int):
                    has_bass = any(x[2] < 60 for x in clusters[k])
                    return (1 if has_bass else 0, len(clusters[k]), -1 if k == i else (0 if k == j else -2))
                best_k = max(range(i, j + 1), key=_score_anc)
                for k in range(i, j + 1):
                    if k != best_k:
                        is_skel[k] = False
            else:
                last_k = i
                for k in range(i + 1, j + 1):
                    if (c_t[k] - c_t[last_k]) >= 0.82 * s_sub_glob:
                        last_k = k
                    else:
                        if (any(x[2] < 60 for x in clusters[k]) and len(clusters[k]) >= 2
                                and len(clusters[last_k]) == 1 and last_k > i):
                            is_skel[last_k] = False
                            last_k = k
                        else:
                            is_skel[k] = False
        i = j + 1

    # 若提供了段落锚点，确保对应实音簇强制进入骨架
    anc_skel_pos = None
    virtual_end = None
    if anchors and len(anchors) >= 2:
        anchors_sorted = sorted(anchors, key=lambda x: x[1])
        anc_c_idxs = []
        # 末锚点若晚于最后一个簇 + 0.5*s_sub_glob，视为虚拟收束终点
        has_virtual_tail = anchors_sorted[-1][0] > c_t[-1] + 0.5 * s_sub_glob
        real_anchors = anchors_sorted[:-1] if has_virtual_tail else anchors_sorted
        for t_a, g_a in real_anchors:
            bi = min(range(len(c_t)), key=lambda idx: abs(c_t[idx] - t_a))
            is_skel[bi] = True
            anc_c_idxs.append((bi, c_t[bi], g_a))
        skel_idxs = [idx for idx, ok in enumerate(is_skel) if ok]
        anc_skel_pos = [(skel_idxs.index(bi), t_b, g_a) for bi, t_b, g_a in anc_c_idxs]
        if has_virtual_tail:
            virtual_end = (anchors_sorted[-1][0], anchors_sorted[-1][1])
            anc_skel_pos.append((len(skel_idxs), virtual_end[0], virtual_end[1]))
    else:
        skel_idxs = [idx for idx, ok in enumerate(is_skel) if ok]

    def local_s_sub(t: float) -> float:
        near = [
            c_t[skel_idxs[k]] - c_t[skel_idxs[k - 1]]
            for k in range(1, len(skel_idxs))
            if abs(c_t[skel_idxs[k - 1]] - t) <= 10.0
            and 0.72 * p_glob <= (c_t[skel_idxs[k]] - c_t[skel_idxs[k - 1]]) <= 1.28 * p_glob
        ]
        return (statistics.median(near) / 2.0) if len(near) >= 4 else s_sub_glob

    skel_grid: dict[int, int] = {}
    step_errs: list[float] = []

    if anc_skel_pos and len(anc_skel_pos) >= 2:
        # 分段锚点精确 DP
        for s_i in range(len(anc_skel_pos) - 1):
            p0, _, g0 = anc_skel_pos[s_i]
            p1, t1, g1 = anc_skel_pos[s_i + 1]
            span_g = g1 - g0
            is_last_real = (s_i == len(anc_skel_pos) - 2) and (virtual_end is None)
            if is_last_real:
                seq_t = [c_t[skel_idxs[p]] for p in range(p0, p1 + 1)]
            else:
                seq_t = [c_t[skel_idxs[p]] for p in range(p0, p1)] + [t1]
            m_len = len(seq_t) - 1
            if m_len <= 0:
                skel_grid[skel_idxs[p0]] = g0
                continue
            dp: list[dict[int, float]] = [{} for _ in range(m_len + 1)]
            back: list[dict[int, int]] = [{} for _ in range(m_len + 1)]
            dp[0][0] = 0.0
            for k in range(1, m_len + 1):
                dt = seq_t[k] - seq_t[k - 1]
                s16 = local_s_sub(0.5 * (seq_t[k] + seq_t[k - 1]))
                est = dt / s16
                cands = list(range(max(1, int(math.floor(est - 1.5))), max(2, int(math.ceil(est + 1.5))) + 1))
                for gp, cp in dp[k - 1].items():
                    for dg in cands:
                        gc = gp + dg
                        if gc > span_g or (k == m_len and gc != span_g):
                            continue
                        err = (dt - dg * s16) / s16
                        cost = (0.5 * err * err) if (dg == 1 and err > 0.50) else _huber(err, 0.40)
                        if dg >= 2 and err > 0.35:
                            cost *= 0.65
                        if (k < m_len or is_last_real) and (gc % 2 == 0) and len(clusters[skel_idxs[p0 + k]]) >= 2:
                            cost -= 0.015
                        tot = cp + cost
                        if gc not in dp[k] or tot < dp[k][gc]:
                            dp[k][gc] = tot
                            back[k][gc] = gp
            if span_g not in dp[m_len]:
                raise ValueError(f"锚点区间 {g0}->{g1} 无法对齐（事件数 {m_len}）")
            path = [0] * (m_len + 1)
            cur = span_g
            for k in range(m_len, -1, -1):
                path[k] = cur
                if k > 0:
                    cur = back[k][cur]
            count_place = m_len + 1 if is_last_real else m_len
            for k in range(count_place):
                skel_grid[skel_idxs[p0 + k]] = g0 + path[k]
            for k in range(1, m_len + 1):
                dg = path[k] - path[k - 1]
                dt = seq_t[k] - seq_t[k - 1]
                s16 = local_s_sub(0.5 * (seq_t[k] + seq_t[k - 1]))
                step_errs.append(abs((dt - dg * s16) * 1000.0))
        # 若末锚点后面仍有尾声骨架，按无锚点推进接续
        last_p = anc_skel_pos[-1][0]
        if virtual_end is None and last_p < len(skel_idxs) - 1:
            cur_g = skel_grid[skel_idxs[last_p]]
            for p in range(last_p + 1, len(skel_idxs)):
                dt = c_t[skel_idxs[p]] - c_t[skel_idxs[p - 1]]
                s16 = local_s_sub(0.5 * (c_t[skel_idxs[p]] + c_t[skel_idxs[p - 1]]))
                dg = max(1, round(dt / s16))
                cur_g += dg
                skel_grid[skel_idxs[p]] = cur_g
                step_errs.append(abs((dt - dg * s16) * 1000.0))
    else:
        # 无锚点有界 DP
        st_times = [c_t[idx] for idx in skel_idxs]
        m_len = len(st_times) - 1
        g_est = [0.0] * (m_len + 1)
        for k in range(1, m_len + 1):
            s16 = local_s_sub(0.5 * (st_times[k] + st_times[k - 1]))
            g_est[k] = g_est[k - 1] + (st_times[k] - st_times[k - 1]) / s16

        dp = [{0: 0.0}] + [{} for _ in range(m_len)]
        back = [{} for _ in range(m_len + 1)]
        for k in range(1, m_len + 1):
            dt = st_times[k] - st_times[k - 1]
            s16 = local_s_sub(0.5 * (st_times[k] + st_times[k - 1]))
            est = dt / s16
            cands = list(range(max(1, int(math.floor(est - 1.5))), max(2, int(math.ceil(est + 1.5))) + 1))
            g_center = round(g_est[k])
            for gp, cp in dp[k - 1].items():
                for dg in cands:
                    gc = gp + dg
                    if abs(gc - g_center) > 6:
                        continue
                    err = (dt - dg * s16) / s16
                    cost = (0.5 * err * err) if (dg == 1 and err > 0.50) else _huber(err, 0.40)
                    if dg >= 2 and err > 0.35:
                        cost *= 0.65
                    if (gc % 2 == 0) and len(clusters[skel_idxs[k]]) >= 2:
                        cost -= 0.015
                    cost += 0.002 * ((gc - g_est[k]) ** 2)
                    tot = cp + cost
                    if gc not in dp[k] or tot < dp[k][gc]:
                        dp[k][gc] = tot
                        back[k][gc] = gp
        best_end = min(dp[m_len].keys(), key=lambda g: dp[m_len][g])
        path = [0] * (m_len + 1)
        cur = best_end
        for k in range(m_len, -1, -1):
            path[k] = cur
            if k > 0:
                cur = back[k][cur]
        for k in range(m_len + 1):
            skel_grid[skel_idxs[k]] = path[k]
        for k in range(1, m_len + 1):
            dg = path[k] - path[k - 1]
            dt = st_times[k] - st_times[k - 1]
            s16 = local_s_sub(0.5 * (st_times[k] + st_times[k - 1]))
            step_errs.append(abs((dt - dg * s16) * 1000.0))

    target_bpm = float(bpm) if bpm else (15.0 / s_sub_glob)
    s_sub_target = 60.0 / (target_bpm * 4.0)
    max_grid = max(skel_grid.values())
    if virtual_end is not None:
        max_grid = max(max_grid, virtual_end[1])

    rit = list(ritardando_factors or [])
    rit_start = max_grid - len(rit)

    def grid_to_time(g: int) -> float:
        if not rit or g <= rit_start:
            return target_start_s + g * s_sub_target
        base = target_start_s + rit_start * s_sub_target
        steps = min(len(rit), int(g) - rit_start)
        return base + sum(rit[:steps]) * s_sub_target

    cluster_target_t = [0.0] * len(clusters)
    for c_idx, g in skel_grid.items():
        cluster_target_t[c_idx] = grid_to_time(g)

    end_grid_time = grid_to_time(max_grid)
    for c_idx in range(len(clusters)):
        if is_skel[c_idx]:
            continue
        left_cands = [p for p in range(c_idx) if is_skel[p]]
        right_cands = [p for p in range(c_idx + 1, len(clusters)) if is_skel[p]]
        if not left_cands and right_cands:
            rp = right_cands[0]
            cluster_target_t[c_idx] = cluster_target_t[rp] - (c_t[rp] - c_t[c_idx]) * (s_sub_target / max(1e-6, local_s_sub(c_t[rp])))
            continue
        prev_pos = left_cands[-1]
        t_a, ta_out = c_t[prev_pos], cluster_target_t[prev_pos]
        if right_cands:
            next_pos = right_cands[0]
            t_b, tb_out = c_t[next_pos], cluster_target_t[next_pos]
        elif virtual_end is not None:
            t_b, tb_out = virtual_end[0], end_grid_time
        else:
            cluster_target_t[c_idx] = ta_out + (c_t[c_idx] - t_a) * (s_sub_target / max(1e-6, local_s_sub(t_a)))
            continue
        ratio = (c_t[c_idx] - t_a) / max(1e-6, t_b - t_a)
        cluster_target_t[c_idx] = ta_out + ratio * (tb_out - ta_out)

    out_notes = []
    for c_idx, m in enumerate(meta):
        tq = cluster_target_t[c_idx]
        s16_loc = local_s_sub(c_t[c_idx])
        dur_scale = min(1.25, max(0.80, s_sub_target / s16_loc))
        strum = m["is_strum"]
        for k_in_cl, (s, e, p, ti, ch) in enumerate(m["orig_notes"]):
            ns = max(0.0, tq + (k_in_cl * strum_step_s if strum else 0.0))
            dur = max(0.030, (e - s) * dur_scale)
            out_notes.append((ns, ns + dur, p, ti, ch))

    errs_sorted = sorted(step_errs) if step_errs else [0.0]
    stats = {
        "target_bpm": target_bpm,
        "est_bpm": 15.0 / s_sub_glob,
        "merged_2hand": st1["merged_2hand"],
        "fast_strums": st1["fast_strums"],
        "skeleton_count": len(skel_idxs),
        "rolls_preserved": len(clusters) - len(skel_idxs),
        "roll_chains": chains,
        "total_grid": max_grid,
        "step_err_med_ms": statistics.median(errs_sorted),
        "step_err_p90_ms": errs_sorted[int(len(errs_sorted) * 0.90)],
        "step_err_max_ms": errs_sorted[-1],
        "end_grid_time": end_grid_time,
    }
    return out_notes, stats


def make_cadence_arpeggio(
    start_s: float,
    pitches: tuple[int, ...] | list[int] = (48, 55, 60, 64, 67, 72),
    step_s: float = 0.055,
    hold_s: float = 2.40,
) -> list[tuple[float, float, int, int, int]]:
    """生成结尾跨音区琶音收束 5 元组列表（默认 C 大调 C3-G3-C4-E4-G4-C5）。"""
    end_s = start_s + max(0.030, hold_s)
    return [(start_s + i * step_s, max(end_s, start_s + i * step_s + 0.030), int(p), 0, 0)
            for i, p in enumerate(pitches)]
