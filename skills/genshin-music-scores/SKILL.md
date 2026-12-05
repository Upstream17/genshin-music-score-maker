---
name: genshin-music-scores
description: Use when analyzing, converting, arranging, or repairing Genshin music scores (.mid -> BetterGI 21-key midi JSON) using the built-in CLI and Python SDK.
---

# 原神琴谱制谱工具包（Genshin Music Scores）

## 定位与工作流
本 Skill 自包含全部制谱、诊断、编排、节奏稳拍、预览与验收脚本（位于同目录 `scripts/` 下）。
默认工作流：**`score_cli.py inspect` 看清调性/音区/节奏健康度 → 简单谱直接 `score_cli.py convert` → 复杂谱编写单曲 Python 脚本并复用 `midi_to_midijson` / `rhythm_quantize` → `score_cli.py verify` 过硬门禁 → 交付 `.json` 到 `app/index.html` 试听。**

---

## 一、核心约束（动手前先记住）

1. **琴的物理边界**：BetterGI 标准 21 键映射（`Z–M / A–J / Q–U`）= **C3–B5（MIDI 48–83，共 36 半音），纯 C 大调 7 个白键，无半音黑键**。
   - 原生 `.mid` 直接进游戏只做八度折叠、不吸附半音 → 升号音静默丢失。
   - 带和弦排的特殊乐器（上排为固定和弦按钮）仅剩 2 个音区（48–71），通用制作一律默认输出标准 21 键版。
2. **标准输出格式**：`type: "midi"` JSON，固定 `ticks: "1000", bpm: "60"`（1 tick = 1 ms）。
3. **协议硬陷阱**：
   - `D` = 按下、`U` = 抬起；同刻事件必须 **先 `U` 后 `D`**。
   - 单音最短时长 `30ms`；同键连续击键间隔必须 **≥ 30ms**（精修建议留 `35ms`），且在同键 `U -> D` 之间必须保留 `U@0` 占位符，防止触发 BetterGI 解析器的 30ms 游标漂移。
   - **单位规范**：`midi_to_midijson` 与 `rhythm_quantize` 转换接口均使用**秒（float）**；`score_cli.py excerpt --win` 与 `decode_events()` 内部事件使用**毫秒（int）**。
   - **时间轴与处理顺序规范**：**所有带时间窗的操作（分段移调定界、和声解析、节奏锚点匹配、裁剪尾段）一律在原 MIDI 时间轴上完成**；`trim_leading_silence()` 统一放在所有时间索引操作之后执行（或若先裁剪，则必须把原时间轴偏移 `shift` 加回后再比对），严禁把裁剪后时间与原 MIDI 时间混用。
   - **同音高叠置（长音未松 + 同刻重击）**：源 MIDI 常见「长音还按着、同一音高再击一次」（钢琴踏板/连奏）。拨弦琴一个键一次触键，正确做法是**把长音提前 35ms 松开，再从重击时刻按下**，保留成两个首尾相接的音块。`convert()` 合并阶段已内置该规则：起点相同的重复轨去重、起点拉得开的**截短前一条**（两次击弦都保留，不再吞音）、起点太密（< 30ms 音 + 35ms 空隙）的才合并。手工编排中间的半成品仍可调 `m2.enforce_min_gap()`。
   - **按压时长要忠实保留，别做"归一化"**：风物之诗琴是**拨弦**——按下即发声、按住不会延长、松开也不会掐断，所以时长对**听感**没有影响。但"不影响听感"不等于"该被抹掉"：按键长条在钢琴卷帘里就是"这个音多长"的可读信息，**源谱写 3.6s 就保留 3.6s**。`convert()` 默认 `max_press_s=None`（不截短）；只有想要"卷帘短条"的显示偏好时才显式传 `0.2` 之类的小值。真正要修的是**坏数据**：漏 Note-Off 拉出的跨曲长音、同 tick 的零时长音——这两类在 `parse_smf()` 里已经兜住。
   - **同音连奏的 Note-On/Note-Off 配对是歧义的**：DAW 常把第 N 个音的 Note-Off 排在第 N+1 个音的 Note-On **之后**（同 tick），此刻栈里有两个开音。`parse_smf()` 用**混合策略**：默认 FIFO（off 关最老的开音），仅当最老开音已挂超过 `PAIR_MAXAGE_S=4s`（源文件漏 Note-Off）时改关最新的；曲终仍未闭合的音按 `ORPHAN_TAIL_S=0.5s` 收束并在 stderr 告警，返回值带 `orphans`/`cascades` 计数。⚠ **不要用 LIFO**——会把刚按下的音判成 0ms 细条（`convert` 再把它垫成 30ms），同时把旧音拖成跨段长音。

---

## 二、统一命令行工具（`scripts/score_cli.py`）

以下子命令均通过统一入口 `python skills/genshin-music-scores/scripts/score_cli.py <子命令>` 执行（若 Skill 被复制到独立目录，改用对应目录路径即可，无需任何外部脚本依赖）：

| 子命令 | 作用 | 常用示例 |
|---|---|---|
| `inspect` | **陌生 MIDI 首选诊断**：输出 GM 轨角色（自动标出通道 9 鼓轨）、分桶密度、24 调覆盖、转调自动分段诊断（含高/低八度越界对比）、`-6..+6` 移调表、节奏健康度（微错拍/拍点抖动/速度漂移）、顶声部音区与重复半场检测 | `score_cli.py inspect "歌.mid"`（可加 `--tracks-only` / `--structure-only`） |
| `convert` | **MIDI 转 21 键 JSON**：支持单首/批量、选轨、移调、限制同按、裁剪开头空拍、节奏去抖/稳拍（`--quantize`）与转换后顺带验收 | `score_cli.py convert "歌.mid" --name "曲名" --transpose -4 --quantize auto --trim-start --verify --outdir output` |
| `transpose` | **已有 JSON 整体平移**：最常用于 `±12` 升降八度，自带键合法性与重放强校验 | `score_cli.py transpose score.json --semitones -12 --outdir output` |
| `verify` | **交付前硬验收 / 外科手术对比**：跑 16 项硬指标（`FAIL` 退出码为 1；含「最长单音」抓漏 Note-Off 卡键、「30ms 压线音」抓同音连奏配对错误）；传 `--diff-base` 证明编辑窗外零改动 | `score_cli.py verify "output/曲名.json" --mono`<br>`score_cli.py verify new.json --diff-base old.json --windows 115.5-117.3` |
| `excerpt` | **多版争议点 A/B 剪辑**：截取多份候选的指定毫秒区间拼成短对照 JSON | `score_cli.py excerpt output/ab --src A=a.json --src B=b.json --win 56000:62500` |
| `preview` | **快速渲 MP3 试听**（需 `numpy` + `ffmpeg`）：合成为加性拨弦音频用于多版差异对比 | `score_cli.py preview output/ab --outdir output/audio --bitrate 64k` |

---

## 三、决策矩阵：直接用 CLI vs 另写 Python 脚本精修

### 情况 A：直接用 `score_cli.py convert` 即可解决
- 单轨独奏或已明确选好目标轨（`--tracks 0,3` / `--melody-only`），整首移调后黑键率为 `0%`（或仅极少量装饰音 `snap` 可接受），配合 `--trim-start`、`--max-keys`、`--quantize {none,chords,auto}` 即可交付。

### 情况 B：必须另写针对性 Python 脚本（何时写 & 怎么写）
出现以下任一情况，**不要硬调 CLI 参数**，应编写独立的单曲 Python 处理脚本，并**直接复用同目录 `midi_to_midijson` 与 `rhythm_quantize` SDK**：

1. **多轨编曲旋律轮换 / 存在延迟回声轨**：主旋律在不同乐器轨道间互补接力，或存在带延迟的复制回声轨。详见 [`references/multitrack-gm-midi-melody-extraction.md`](references/multitrack-gm-midi-melody-extraction.md)。
2. **高密度单轨 / 双手钢琴谱三层缩编**：
   - 单轨跨 5–6 个八度且全曲被复制两遍时，截去重复半场、按顶声部主音区过滤抽旋律。
   - 双手钢琴谱按三层结构提取声部：
     - **主旋律层**：锁定右手主音区；遇到八度双音峰值超出 `B5(83)` 时，优先取同组内范围内（`C3–B5`）的八度音，或用统一低八度移调保持旋律轮廓连贯。
     - **句间过门层**：主旋律空档期保留中音区连接音与分解和弦，保持乐句衔接流畅。
     - **和弦与低音层**：在主旋律下方适度保留内声部和弦音与低音支撑（控制 `max_keys <= 5`）。
3. **带弯音轮（Pitch Bend）的旋律**：`parse_smf()` 默认跳过 `0xE0` 字节与 RPN；当单音高频重复而原音频有音高起伏时，需自写小型 SMF 解析读取 `0xE0` 累加音高偏移。
4. **音区统一与零折叠原则**：
   - 先求旋律不超出 `[48, 83]` 的可行移调集合，按“**旋律轮廓完整与调性高低方向正确 > 零逐音折叠 > 黑键最少**”选定移调量，**绝不拆开伴奏和旋律单独硬折**，也不为省几个黑键而把本该抬升的副歌倒挂降到主歌下方。
   - 当高音区超过 `B5` 需要整体下移一个八度（`-12`）时，落到 `< C3(48)` 的低音调用 `m2.lift_low_bass()` 按八度回抬并**自动剔除同簇重复与小二度刺耳碰撞**（如 `B3+C4`、`E3+F3`）。
5. **和声感知黑键处理**：
   - 严禁按固定时长阈值（如 `<= 200ms`）盲目删黑键（易误删短时值旋律音），也严禁只看最高音走势盲目吸附（易把七和弦三音吸成主音冲突）。
   - 优先调用 `m2.resolve_accidentals_harmonically()`：先仅删除无并发实音的孤立半音经过音，再依据并发和弦/低音的三度、五度、六度协和度决定 `+1/-1` 归位方向；对特定曲目的离调/借用和弦，可结合和声分析做显式白键代换。
6. **中途转调歌曲**：`inspect` 提示最高调式覆盖率 `< 95%` 时，先看 `m2.detect_key_segments()` 输出的原时间轴自动分段诊断，再在候选边界前后逐簇核对实音确立精确换调点；使用 `m2.apply_section_transposes()` 执行分段移调（若出现 `register_jumps` 警告需核对是否导致段落音区倒挂）。详见 [`references/modulated-song-arrangement.md`](references/modulated-song-arrangement.md)。
7. **真人录制 / 非节拍器 MIDI 稳拍**：当 `inspect` 提示微错拍比例高、拍点抖动或速度漂移较大时，调用 `rhythm_quantize.align_chords_and_strums()`（仅消和弦微错拍）或 `rhythm_quantize.quantize_rhythm()`（全曲稳拍，支持无锚点有界 DP 与段落锚点 DP），自动保留单调扫弦与连奏琶音比例。详见 [`references/live-recording-rhythm-stabilization.md`](references/live-recording-rhythm-stabilization.md)。
8. **超长重复尾段裁剪与自然收束**：若用户希望精简长曲或去除末尾多次重复副歌，应在结构小节线（如属和弦推进结束/主歌尾拍）精确切断，并在收束拍接上轻微渐慢（`ritardando_factors`）与 `rhythm_quantize.make_cadence_arpeggio()` 生成的跨音区主和弦琶音收尾。
9. **多源谱面协同 & 局部微调 / 无损调速**：
   - 同时拥有 MIDI 与五线谱 PDF 时，以 MIDI 为主源，五线谱用于核对调号、转调边界与主旋律轮廓。
   - **局部外科手术**：直接在已确认的 `.json` 上按 [`references/surgical-edit-on-landed-json.md`](references/surgical-edit-on-landed-json.md) 修改，并用 `score_cli.py verify --diff-base` 证明窗外零变化。
   - **无损调速**：整体偏快或偏慢时**严禁手动硬改音符时间戳**，只修改 JSON 顶层 `bpm`/`ticks`（`1 tick = 60000 / (bpm * ticks)` ms），`notes` 原封不动。

### 自定义精修脚本的标准复用骨架（严格按原时间轴优先顺序）

```python
import sys, json
sys.path.insert(0, "skills/genshin-music-scores/scripts")
import midi_to_midijson as m2
import rhythm_quantize as rq

# 1. 解析源 MIDI（始终保留原时间轴，待时间索引操作全部完成后再裁开头空拍）
smf = m2.parse_smf("input.mid")
notes = sorted(n for n in smf["notes"] if n[4] != 9)

# 2. 按需截取结构长度 / 分段移调（原时间轴）
# segs = m2.detect_key_segments(notes)
sections = [(0.0, t_cut, tp1), (t_cut, 1e9, tp2)]
notes, sec_st = m2.apply_section_transposes(notes, sections, orig_shift_s=0.0)

# 3. 按和声功能解决黑键 + 干净上提 <C3 低音
notes, acc_st = m2.resolve_accidentals_harmonically(notes)
notes, bass_st = m2.lift_low_bass(notes)

# 4. 可选：真人录制 MIDI 稳拍（保留扫弦与连奏琶音；若无需稳拍可改用 trim_leading_silence）
# notes, q_st = rq.quantize_rhythm(notes, bpm=None, target_start_s=0.30)
notes, _ = m2.trim_leading_silence(notes, target_start_s=0.30)

# 5. BetterGI 协议清理与强校验
iv_raw = [(s, e, p) for s, e, p, _, _ in notes]
iv_clean, gap_st = m2.enforce_min_gap(iv_raw)
intervals, st = m2.convert(iv_clean, mode="raw", transpose=0)
assert st["dropped"] == 0 and st["folded"] == 0, st

notes_str, _ = m2.to_midijson(intervals)
ok, max_dev, pairs, miss = m2.verify_intervals(intervals, notes_str)
assert ok, (max_dev, pairs, miss)

doc = m2.build_score_doc("曲名", notes_str, description="...")
with open("output/曲名.json", "w", encoding="utf-8") as f:
    json.dump(doc, f, ensure_ascii=False, indent=1)
```

---

## 四、交付验收与文件管理规范

1. **交付硬门槛**：每次交付前必须同时满足 `m2.verify_intervals()` 通过且 `score_cli.py verify <成品.json>` 无 `FAIL`（纯单声部加 `--mono`）。
2. **试听交付方式**：优先交付 `.json` 引导用户在网页端 `app/index.html` 拖入直接试听，并**明确列出重点检查时间点**；需要对比局部版本差异时，再用 `excerpt` + `preview` 剪出短 MP3 对照；存在半音吸附或改编删减时如实写入 `description`。
3. **目录管理纪律**：
   - `output/`（已被 `.gitignore` 忽略）：默认转换输出目录；单曲多轮打磨放入独立子目录 `output/<曲名>/`，候选文件名写明具体处理做法（如 `曲名_-4调.json`、`曲名_精简稳拍版.json`），避免 `v1/v2/新版` 等模糊命名。
   - `library/`：公开示范曲库，**只存放确认定稿的 `.json`**，一首一档；同曲多改编在文件名和 `name` 字段带清楚限定词；覆盖修订后清理临时脚本或留在 `output/<曲名>/`，不污染仓库根目录。
