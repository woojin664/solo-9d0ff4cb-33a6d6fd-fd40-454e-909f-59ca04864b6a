#!/usr/bin/env python3
"""时差/漏采配对核对（matchcore）完工核验脚本。

覆盖交付要求的两类关键情形：
  1) 可行区间分成多个互不相交的闭区间（含在相接处合并）；
  2) 退化为单点的可行时差；
  3) 无解时第一条无法与前面记录一起配上的行，及其前缀可行分量；
  4) 内置样例真实演练 + 网页两个自测样例（分开区间 / 无解标行）；
  5) 80 条记录 × 400 候选帧的规模与耗时。

用法（系统 Python 3 即可，仅用标准库 + 同目录 simcore/matchcore）：
    python3 scripts/verify_match.py
退出码 0 表示全部断言通过。
"""
from __future__ import annotations

import json
import sys
import time
from fractions import Fraction as F
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import matchcore as mc  # noqa: E402
import simcore as s  # noqa: E402

CHECKS: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    CHECKS.append((name, bool(ok), detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))


def show_components(rep: mc.MatchReport) -> str:
    parts = []
    for c in rep.components:
        if c.is_point:
            parts.append(f"单点 Δ={mc.format_ms(c.lo)} ms")
        else:
            parts.append(f"区间 [{mc.format_ms(c.lo)}, {mc.format_ms(c.hi)}] ms")
    return "；".join(parts) if parts else "（无可行分量）"


def section(title: str) -> None:
    print(f"\n{'=' * 96}\n{title}\n{'=' * 96}")


def make_cands(spec):
    return [mc.Candidate(i + 1, f"F{i + 1}", length, F(str(t)))
            for i, (t, length) in enumerate(spec)]


def make_recs(spec):
    return [mc.CaptureRecord(i + 1, F(str(t)), length) for i, (t, length) in enumerate(spec)]


# --------------------------------------------------------------------------- #
# 场景 1：两个分开的可行区间（两种错位配对各支持一个时差簇）
# --------------------------------------------------------------------------- #
def scenario_split_intervals() -> None:
    section("场景 1：可行区间分开 —— 3 个同长出口帧(0/10/20ms)，2 条记录，ε=0.5ms")
    cs = make_cands([(0, 1500), (10, 1500), (20, 1500)])
    rs = make_recs([(100, 1500), (110, 1500)])
    rep = mc.analyze(rs, cs, F("0.5"))
    print("  全部可行分量：", show_components(rep))
    print("  推荐 Δ =", mc.format_ms(rep.chosen_delta), "ms；配对：",
          [(st.record_row, st.frame_ordinal, st.fid) for st in rep.pairing])
    check("恰有 2 个分量且都是正长度闭区间",
          len(rep.components) == 2 and all(not c.is_point for c in rep.components),
          show_components(rep))
    check("区间端点精确为 [89.5,90.5] 与 [99.5,100.5]（含端点）",
          [(c.lo, c.hi) for c in rep.components] == [(F("179/2"), F("181/2")),
                                                    (F("199/2"), F("201/2"))])
    check("最左分量代表 Δ=90 的见证配对为记录→出口序号 (2,3)",
          rep.chosen_delta == F(90)
          and [(p.record_row, p.frame_ordinal) for p in rep.pairing] == [(1, 2), (2, 3)])
    rep_b = mc.analyze(rs, cs, F("0.5"), chosen_component_index=2)
    check("点选第 2 个分量 Δ=100 的见证配对为 (1,2)",
          rep_b.chosen_delta == F(100)
          and [(p.record_row, p.frame_ordinal) for p in rep_b.pairing] == [(1, 1), (2, 2)])
    # 端点等号：在 89.5 / 90.5 上判定必须可行
    check("区间端点 89.5 与 90.5（含端点）均可配对",
          mc.greedy_pair(rs, cs, F("0.5"), F("89.5")) is not None
          and mc.greedy_pair(rs, cs, F("0.5"), F("90.5")) is not None)


# --------------------------------------------------------------------------- #
# 场景 2：单点
# --------------------------------------------------------------------------- #
def scenario_singleton() -> None:
    section("场景 2：单点 —— 残差跨度恰为 2ε，区间交坍缩为 Δ=0.5ms")
    cs = make_cands([(0, 1500), (10, 1500)])
    rs = make_recs([(0, 1500), (11, 1500)])
    rep = mc.analyze(rs, cs, F("0.5"))
    print("  全部可行分量：", show_components(rep))
    check("仅 1 个分量且为单点 Δ=0.5",
          len(rep.components) == 1 and rep.components[0].is_point
          and rep.components[0].lo == F("1/2"))
    check("单点见证配对 (1,2)，两条残差都在容差内（恰在边界）",
          [(p.record_row, p.frame_ordinal) for p in rep.pairing] == [(1, 1), (2, 2)]
          and all(abs(p.residual) <= F("1/2") for p in rep.pairing))

    section("场景 2b：ε=0 且两种等距错位 → 两个分开的单点 {99,100}")
    cs2 = make_cands([(0, 100), (1, 100), (2, 100), (3, 100)])
    rs2 = make_recs([(100, 100), (102, 100)])
    rep2 = mc.analyze(rs2, cs2, F(0))
    print("  全部可行分量：", show_components(rep2))
    check("列出两个单点 99 与 100（分别列出，不合并）",
          [c.lo for c in rep2.components] == [F(99), F(100)]
          and all(c.is_point for c in rep2.components))
    check("最左单点 Δ=99 的配对跳过出口第 1、3 帧（漏采）",
          [p.frame_ordinal for p in rep2.pairing] == [2, 4])


# --------------------------------------------------------------------------- #
# 场景 3：无解与第一条坏行
# --------------------------------------------------------------------------- #
def scenario_no_solution() -> None:
    section("场景 3：无解标行 —— 64B 唯一帧在出口第 2 位(s=10)、1500B 唯一帧在第 1 位(s=0)，记录逆序")
    cs = make_cands([(0, 1500), (10, 64)])
    rs = make_recs([(20, 64), (0, 1500)])
    rep = mc.analyze(rs, cs, F("0.5"))
    print("  feasible =", rep.feasible, "| first_bad_row =", rep.first_bad_row)
    print("  原因：", rep.first_bad_reason)
    prefix_rep = mc.MatchReport(
        feasible=True, tolerance=rep.tolerance, records=rep.records[:1],
        candidates=rep.candidates, components=rep.prefix_components,
    )
    print("  前 1 行可行分量：", show_components(prefix_rep))
    check("整批无解", not rep.feasible)
    check("第一条无法与前面记录共配的是第 2 行", rep.first_bad_row == 2)
    check("前 1 行（64B, t=20 ↔ s=10）仍可行，前缀区间 [9.5,10.5]",
          rep.prefix_row_count == 1 and len(rep.prefix_components) == 1
          and (rep.prefix_components[0].lo, rep.prefix_components[0].hi) == (F("19/2"), F("21/2")))

    section("场景 3b：第 3 行帧长在候选中不存在 → 第一条坏行=3")
    cs2 = make_cands([(0, 1500), (10, 1500), (20, 1500), (30, 1500)])
    rs2 = make_recs([(100, 1500), (110, 1500), (130, 1200)])
    rep2 = mc.analyze(rs2, cs2, F("0.5"))
    print("  first_bad_row =", rep2.first_bad_row, "|", rep2.first_bad_reason[:120])
    check("第一条坏行=3，且原因指出无同帧长候选",
          rep2.first_bad_row == 3 and "没有相同帧长" in rep2.first_bad_reason
          and rep2.prefix_row_count == 2 and len(rep2.prefix_components) == 3
          and [(c.lo, c.hi) for c in rep2.prefix_components] == [
              (F("159/2"), F("161/2")), (F("179/2"), F("181/2")),
              (F("199/2"), F("201/2"))])


# --------------------------------------------------------------------------- #
# 场景 4：内置样例真实演练 + 网页预置样例
# --------------------------------------------------------------------------- #
def scenario_sample_and_presets() -> None:
    sample = json.loads((ROOT / "sample_data.json").read_text(encoding="utf-8"))
    cfg, specs = s.parse_payload(sample)
    sim_cut = s.simulate(specs, cfg, s.MODE_CUT)
    sim_saf = s.simulate(specs, cfg, s.MODE_SAF)
    cut = mc.candidates_from_sim_frames(sim_cut["frames"])
    saf = mc.candidates_from_sim_frames(sim_saf["frames"])
    print("\n  样例直通模式送达好帧（出口发完顺序）：")
    for c in cut:
        print(f"    #{c.ordinal} {c.fid:>3} len={c.length:5d} tx_end={mc.format_ms(c.tx_end)} ms")
    check("两模式各有 9 个送达好帧且帧号顺序一致",
          len(cut) == 9 and len(saf) == 9
          and [c.fid for c in saf] == [c.fid for c in cut])

    section("场景 4a：真实抓包演示（Δ=25ms，跳过出口第 4 个好帧 A3，ε=0.05）")
    kept = [c for c in cut if c.ordinal != 4]
    rs = [mc.CaptureRecord(i + 1, c.tx_end + F(25), c.length) for i, c in enumerate(kept)]
    rep = mc.analyze(rs, cut, F("0.05"))
    print("  可行分量：", show_components(rep))
    print("  推荐 Δ =", mc.format_ms(rep.chosen_delta), "配对：",
          [(p.record_row, p.frame_ordinal, p.fid) for p in rep.pairing])
    print("  未配对（漏采）：", [(c.ordinal, c.fid) for c in rep.candidates
                              if c.ordinal not in {p.frame_ordinal for p in rep.pairing}])
    check("唯一可行区间 [24.95,25.05]，推荐 Δ=25",
          rep.feasible and len(rep.components) == 1
          and (rep.components[0].lo, rep.components[0].hi) == (F("24.95"), F("25.05"))
          and rep.chosen_delta == F(25))
    check("8 条记录逐条配到 [1,2,3,5,6,7,8,9]，帧号 A1,B1,B2,B3,A4,A5,A6,A7",
          [p.frame_ordinal for p in rep.pairing] == [1, 2, 3, 5, 6, 7, 8, 9]
          and [p.fid for p in rep.pairing] == ["A1", "B1", "B2", "B3", "A4", "A5", "A6", "A7"])
    check("漏采帧恰为出口序号 4 / A3，每个出口帧最多配一次",
          [c.fid for c in cut if c.ordinal not in {p.frame_ordinal for p in rep.pairing}] == ["A3"]
          and len({p.frame_ordinal for p in rep.pairing}) == len(rep.pairing))

    section("场景 4b：网页「多个分开区间」自测样例（2 条 1500B 记录，ε=0.01）")
    preset_split = mc.parse_records([
        {"t_ms": "0.12112", "length": 1500},
        {"t_ms": "0.24112", "length": 1500},
    ])
    rep_s = mc.analyze(preset_split, cut, F("0.01"))
    print("  可行分量：", show_components(rep_s))
    check("得到 4 个互相分开的闭区间（网页区间列表与数轴可逐段点选）",
          rep_s.feasible and len(rep_s.components) == 4
          and all(not c.is_point for c in rep_s.components)
          and all(rep_s.components[i].hi < rep_s.components[i + 1].lo
                  for i in range(len(rep_s.components) - 1)),
          show_components(rep_s))

    section("场景 4c：网页「无解标行」自测样例（64B 后接 1200B，ε=0.01）")
    preset_bad = mc.parse_records([
        {"t_ms": "0.94224", "length": 64},
        {"t_ms": "0.81712", "length": 1200},
    ])
    rep_b = mc.analyze(preset_bad, cut, F("0.01"))
    print("  feasible =", rep_b.feasible, "| first_bad_row =", rep_b.first_bad_row)
    print("  原因：", rep_b.first_bad_reason)
    prefix_rep_b = mc.MatchReport(
        feasible=True, tolerance=rep_b.tolerance, records=preset_bad[:1],
        candidates=cut, components=rep_b.prefix_components,
    )
    print("  前缀分量：", show_components(prefix_rep_b))
    check("无解且第一条坏行=第 2 行，前缀第 1 行区间 [-0.01,0.01]",
          not rep_b.feasible and rep_b.first_bad_row == 2
          and len(rep_b.prefix_components) == 1
          and (rep_b.prefix_components[0].lo, rep_b.prefix_components[0].hi) == (F("-0.01"), F("0.01")))


# --------------------------------------------------------------------------- #
# 场景 5：规模/耗时
# --------------------------------------------------------------------------- #
def scenario_scale() -> None:
    section("场景 5：规模冒烟 —— 80 条记录 × 400 个候选帧（密集关键值）")
    import random
    random.seed(7)
    cs = [mc.Candidate(i + 1, f"F{i + 1}", 1500, F(i * 123 + random.randint(0, 50), 1000))
          for i in range(400)]
    rs = [mc.CaptureRecord(i + 1, F(random.randint(0, 50000), 1000), 1500)
          for i in range(80)]
    t0 = time.time()
    rep = mc.analyze(rs, cs, F("0.05"))
    dt = time.time() - t0
    print(f"  analyze 耗时 {dt:.2f}s；feasible={rep.feasible}；"
          f"components={len(rep.components)}；first_bad={rep.first_bad_row}")
    check("80×400 规模 15 秒内完成（含无解二分定位）", dt < 15, f"{dt:.2f}s")

    t0 = time.time()
    rs2 = [mc.CaptureRecord(i + 1, cs[i].tx_end + F(7), 1500) for i in range(80)]
    rep2 = mc.analyze(rs2, cs, F("0.02"))
    dt2 = time.time() - t0
    print(f"  可配情形 analyze 耗时 {dt2:.2f}s；components={len(rep2.components)}；配对 {len(rep2.pairing)} 条")
    check("可配 80 条全部配对且 10 秒内完成",
          rep2.feasible and len(rep2.pairing) == 80 and dt2 < 10, f"{dt2:.2f}s")


def main() -> int:
    scenario_split_intervals()
    scenario_singleton()
    scenario_no_solution()
    scenario_sample_and_presets()
    scenario_scale()
    print(f"\n{'#' * 96}\n核验断言汇总：{sum(1 for _, ok, _ in CHECKS if ok)}/{len(CHECKS)} 通过\n{'#' * 96}")
    failed = [name for name, ok, _ in CHECKS if not ok]
    if failed:
        print("失败项：")
        for name in failed:
            print("  -", name)
        return 1
    print("全部核验通过。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
