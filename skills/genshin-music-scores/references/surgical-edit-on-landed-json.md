# 在「已落库的成品」上做局部外科手术

适用：用户试听后点名具体位置要修改（例如删掉某时刻的错音、把某段空白用低音线填补、同时保持其余区域完全不变）。这是后续迭代的默认形态（比重新构建更可控）。

## 铁律

1. **直接在当前已确认的 JSON 上改，不要从源 MIDI 重跑构建**。重跑可能因启发式规则变化导致大量无关音符变动，破坏用户已认可的部分。
2. **先定位到具体按键事件再动手**：把目标时刻前后 `±2~3` 秒内的按下事件按时间列出来，带键字母、音高、按下时长。用户口述的时间通常有 `±0.5s` 误差，先打印事件列表再动刀。
3. **动手前先扫全曲同模式并报数**：只改用户点名的位置，其余同类位置列出时刻询问是否一并处理。
4. **改完必须证明「编辑窗外零改动」**（见第 5 步），并在交付时给出验证结论。
5. **要重拨一个还在响的键，先把它的尾巴截短**（`>= 40ms` 空隙）—— 否则同键重叠会被 `convert` 合并，导致重拨消失。

## 接口与单位

| 函数 | 输入/输出单位 | 说明 |
|---|---|---|
| `m2.parse_smf(path)` | 吐 **秒** | 源 MIDI：`notes` = `(start, end, pitch, track, ch)` |
| `m2.decode_events(notes)` | 吐 **毫秒** | `(时刻, 键字母, 是否按下)` —— 键在第 2 字段 |
| `m2.press_intervals(ev)` | 吐 **毫秒** | `{键字母: [(按下, 抬起), …]}`，按键索引 |
| `m2.convert(notes, mode, transpose)` | 吃 **秒** | notes = `(start, end, pitch, 0, 0)` |
| `m2.to_midijson(conv)` / `m2.verify_intervals` | — | 生成 D/U 串 / 强校验 |

键字母与音高映射：`REV = {v: k for k, v in m2.KEYMAP.items()}`。

⚠ **建议使用 `write_file` 编写独立 Python 脚本执行修改，避免在 shell heredoc 中拼接引号与中文路径出错**。

## 操作步骤

```python
import io, json, sys
sys.path.insert(0, "skills/genshin-music-scores/scripts")
import midi_to_midijson as m2
REV = {v: k for k, v in m2.KEYMAP.items()}

d0 = json.load(io.open(current_json_path, encoding="utf-8"))
iv0 = m2.press_intervals(m2.decode_events(d0["notes"]))
P = sorted((s / 1000.0, e / 1000.0, REV[k]) for k, lst in iv0.items() for s, e in lst)  # 秒
```

1. **定位**：打印目标窗口内的所有按键事件，确认待修改音符的精确 `(s, e, pitch)`。
2. **删音**：按 `(音高, 时刻)` 过滤掉目标事件。
3. **填空白（续接低音声部脉冲，而非整组和弦重按）**：
   只延续低音区（`C3–B3`）的重复音型与脉冲间隔，不补主旋律与内声部和弦：

```python
GAP_MIN, PW, DUR = 1.5, 4.0, 0.22  # 空白阈值 / 回看秒数 / 补音时长

onsets = sorted({s for s, _, _ in P})
gaps = [(a, b) for a, b in zip(onsets, onsets[1:]) if b - a > GAP_MIN]
for a, b in gaps:
    near = sorted((s, v) for s, e, v in P if v <= 59 and a - PW <= s <= a)
    if len(near) < 4:
        continue
    ivs = sorted(y[0] - x[0] for x, y in zip(near, near[1:]))
    pulse = ivs[len(ivs) // 2]
    pat = [v for _, v in near[-6:]]
    t, i = a + pulse, 0
    while t < b - 0.05:
        P.append((t, t + DUR, pat[i % len(pat)]))
        i += 1
        t += pulse
```

   要点：
   - 每个补音给短时值（约 `220ms`），避免形成一串叠音；
   - 若补音与空白起始处仍在响的同键长音重叠，先把该长音截短至补音前 `40ms`（截后不足 `30ms` 则跳过该补音）。

4. **重发与写盘**：使用 `m2.enforce_min_gap()`、`m2.convert(..., "raw", 0)`、`m2.to_midijson()` 重新序列化，头部字段（`ticks=1000` / `bpm=60` 等）沿用原档，并在 `description` 中记录本次修改内容。
5. **证明编辑窗外零改动**：

```powershell
python skills/genshin-music-scores/scripts/score_cli.py verify 新.json --diff-base 旧.json --windows t0-t1,t2-t3
```

   确认输出中编辑区外逐键一致（如有跨窗长音尾巴截短，需如实向用户列出）。退出码非 0 说明存在非预期差异，不得覆盖交付。
6. **常规强校验**：执行 `score_cli.py verify 新.json` 确认 `FAIL 0`。
7. **交付说明**：明确告知用户改了哪些键/时刻、填充了哪几处空白及使用的低音音型脉冲、区外共有 `N` 个按键逐键一致（以及如有 `M` 个截短尾巴清单），并提醒在 `app/index.html` 中直接试听确认。
