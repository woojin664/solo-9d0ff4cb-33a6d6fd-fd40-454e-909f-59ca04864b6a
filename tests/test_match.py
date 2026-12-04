"""时差/漏采配对核对引擎 matchcore 的单测与 /api/match 接口测试。

核心引擎仅依赖标准库；Flask 接口测试在安装了 Flask 的环境（或带
PYTHONPATH 的自测环境）中自动启用。
"""
import json
import sys
import unittest
from fractions import Fraction as F
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import matchcore as mc  # noqa: E402


def cand(spec):
    """spec: [(time_str_or_num, length), ...] → Candidate 列表（按给定顺序编号）。"""
    return [mc.Candidate(i + 1, f"F{i + 1}", length, F(str(t))) for i, (t, length) in enumerate(spec)]


def rec(spec):
    """spec: [(time_str_or_num, length), ...] → CaptureRecord 列表。"""
    return [mc.CaptureRecord(i + 1, F(str(t)), length) for i, (t, length) in enumerate(spec)]


class TestIntervalEnumeration(unittest.TestCase):
    def test_two_separated_intervals_from_two_alignments(self):
        # 3 个同长出口帧位于 0/10/20；2 条记录可由 (1→1,2→2) 得到 Δ≈100，
        # 也可由 (1→2,2→3) 得到 Δ≈90，容差 0.5 下两个区间完全分开。
        cs = cand([(0, 1500), (10, 1500), (20, 1500)])
        rs = rec([(100, 1500), (110, 1500)])
        rep = mc.analyze(rs, cs, F("0.5"))
        self.assertTrue(rep.feasible)
        self.assertEqual(len(rep.components), 2)
        self.assertEqual(
            [(c.lo, c.hi) for c in rep.components],
            [(F("179/2"), F("181/2")), (F("199/2"), F("201/2"))],
        )
        self.assertTrue(all(not c.is_point for c in rep.components))
        # 默认取最左分量中点 Δ=90，贪心配对为记录→出口序号 (2,3)
        self.assertEqual(rep.chosen_delta, F(90))
        self.assertEqual([(s.record_row, s.frame_ordinal) for s in rep.pairing],
                         [(1, 2), (2, 3)])
        # 点选第二个分量（Δ=100）→ 配对 (1,2)
        rep2 = mc.analyze(rs, cs, F("0.5"), chosen_component_index=2)
        self.assertEqual(rep2.chosen_delta, F(100))
        self.assertEqual([(s.record_row, s.frame_ordinal) for s in rep2.pairing],
                         [(1, 1), (2, 2)])

    def test_singleton_when_intersection_collapses(self):
        # d=[0,1]、ε=0.5 → 唯一可行时差为端点交点 Δ=0.5（单点）
        cs = cand([(0, 1500), (10, 1500)])
        rs = rec([(0, 1500), (11, 1500)])
        rep = mc.analyze(rs, cs, F("0.5"))
        self.assertTrue(rep.feasible)
        self.assertEqual(len(rep.components), 1)
        self.assertTrue(rep.components[0].is_point)
        self.assertEqual((rep.components[0].lo, rep.components[0].hi), (F("1/2"), F("1/2")))
        self.assertEqual(rep.chosen_delta, F("1/2"))
        for step in rep.pairing:
            self.assertLessEqual(abs(step.residual), F("1/2"))

    def test_multiple_singletons_at_zero_tolerance_with_skips(self):
        # ε=0：两对不同的等距错位配对给出两个孤立时差点 99 与 100
        cs = cand([(0, 100), (1, 100), (2, 100), (3, 100)])
        rs = rec([(100, 100), (102, 100)])
        rep = mc.analyze(rs, cs, F(0))
        self.assertTrue(rep.feasible)
        self.assertEqual([c.lo for c in rep.components], [F(99), F(100)])
        self.assertTrue(all(c.is_point for c in rep.components))
        # 最左单点 Δ=99 的见证配对跳过了出口第 1、3 帧
        self.assertEqual([s.frame_ordinal for s in rep.pairing], [2, 4])

    def test_endpoints_are_inclusive(self):
        # 单记录：Δ 区间恰为 [r-s-ε, r-s+ε]，两个端点都必须可行
        cs = cand([(5, 1500)])
        rs = rec([(10, 1500)])
        rep = mc.analyze(rs, cs, F("0.25"))
        self.assertEqual(rep.components[0].lo, F("475/100"))  # 4.75
        self.assertEqual(rep.components[0].hi, F("525/100"))  # 5.25
        for delta in (F("4.75"), F("5.25")):
            pairs = mc.greedy_pair(rs, cs, F("0.25"), delta)
            self.assertIsNotNone(pairs)

    def test_touching_intervals_merge_into_one_closed_component(self):
        # 构造两个配对的可行区间在同一点相接：并集连通，应合并为一个分量
        cs = cand([(0, 1), (10, 1), (20, 1)])
        # 记录1 同时参与两种配对；取 ε=5 使 M(1,2) 区间与 M(2,3) 区间在 Δ=? 相接
        # M(1,2): d=(r1-0, r2-10)；M(2,3): d=(r1-10, r2-20)
        # 选 r1=10, r2=20：M(1,2) d=(10,10) → [5,15]；M(2,3) d=(0,0) → [-5,5]；
        # 两者在 5 相接（闭端点）→ 合并为 [-5,15] 一个分量。
        rs = rec([(10, 1), (20, 1)])
        rep = mc.analyze(rs, cs, F(5))
        self.assertEqual(len(rep.components), 1)
        self.assertEqual((rep.components[0].lo, rep.components[0].hi), (F(-5), F(15)))

    def test_length_mismatch_never_pairs(self):
        cs = cand([(0, 1500), (1, 64)])
        rs = rec([(0, 1200)])
        rep = mc.analyze(rs, cs, F("1"))
        self.assertFalse(rep.feasible)
        self.assertEqual(rep.first_bad_row, 1)
        self.assertIn("没有相同帧长", rep.first_bad_reason)

    def test_ordering_conflict_flags_first_bad_row(self):
        # 64B 唯一候选在出口第 2 位(s=10)，1500B 唯一候选在第 1 位(s=0)；
        # 第 1 条 64B 记录(t=20)可配第 2 帧（Δ≈10），第 2 条 1500B 只能配
        # 第 1 帧 → 下标逆序，无解，第一条坏行=2。
        cs = cand([(0, 1500), (10, 64)])
        rs = rec([(20, 64), (0, 1500)])
        rep = mc.analyze(rs, cs, F("0.5"))
        self.assertFalse(rep.feasible)
        self.assertEqual(rep.first_bad_row, 2)
        self.assertEqual(rep.prefix_row_count, 1)
        # 前 1 行（64B, t=20 ↔ s=10）单独可行，区间 [9.5,10.5]
        self.assertEqual(len(rep.prefix_components), 1)
        self.assertEqual(rep.prefix_components[0].lo, F("19/2"))
        self.assertEqual(rep.prefix_components[0].hi, F("21/2"))

    def test_first_bad_row_is_minimal_prefix_failure(self):
        # 前两行可配；4 个同长候选下前缀 2 有 3 个分开区间（错位 (3,4)/(2,3)/(1,2)）；
        # 第 3 行帧长 1200 不存在 → 第一条坏行=3。
        cs = cand([(0, 1500), (10, 1500), (20, 1500), (30, 1500)])
        rs = rec([(100, 1500), (110, 1500), (130, 1200)])
        rep = mc.analyze(rs, cs, F("0.5"))
        self.assertFalse(rep.feasible)
        self.assertEqual(rep.first_bad_row, 3)
        self.assertEqual(rep.prefix_row_count, 2)
        self.assertEqual(
            [(c.lo, c.hi) for c in rep.prefix_components],
            [(F("159/2"), F("161/2")),
             (F("179/2"), F("181/2")),
             (F("199/2"), F("201/2"))],
        )

    def test_each_candidate_used_at_most_once_and_order_strict(self):
        cs = cand([(0, 1500), (1, 1500), (2, 1500)])
        rs = rec([(100, 1500), (101, 1500)])
        pairs = mc.greedy_pair(rs, cs, F(0), F(100))
        self.assertIsNotNone(pairs)
        used = [j for _, j in pairs]
        self.assertEqual(len(used), len(set(used)))
        self.assertEqual(used, sorted(used))

    def test_records_over_limit_rejected(self):
        with self.assertRaises(mc.MatchError):
            mc.parse_records([{"t_ms": 1, "length": 14}] * 81)

    def test_parse_records_accepts_string_times_and_aliases(self):
        rs = mc.parse_records([
            {"收完时刻": "12.5", "帧长": "1500"},
            {"rx_end_ms": 3, "bytes": 64},
        ])
        self.assertEqual([r.row for r in rs], [1, 2])
        self.assertEqual(rs[0].t_end, F("12.5"))
        self.assertEqual(rs[1].length, 64)

    def test_parse_records_bad_value_raises_with_row(self):
        with self.assertRaises(mc.MatchError) as ctx:
            mc.parse_records([{"t_ms": "1", "length": 1500},
                              {"t_ms": "x", "length": 1500}])
        self.assertIn("第 2 条", str(ctx.exception))

    def test_candidates_from_frames_filters_non_delivered_and_sorts(self):
        raw = [
            {"fid": "B", "length": 1500, "tx_end_ms": 9, "status": "delivered"},
            {"fid": "D", "length": 1500, "tx_end_ms": 1, "status": "full_new"},
            {"fid": "A", "length": 64, "tx_end_ms": 5, "status": "delivered"},
        ]
        cs = mc.candidates_from_frames(raw)
        self.assertEqual([c.fid for c in cs], ["A", "B"])
        self.assertEqual([c.ordinal for c in cs], [1, 2])
        self.assertEqual([c.tx_end for c in cs], [F(5), F(9)])


class TestSampleDrillEndToEnd(unittest.TestCase):
    """用内置样例真实跑仿真，再做核对（不走 HTTP）。"""

    def setUp(self):
        import simcore
        sample = json.loads((ROOT / "sample_data.json").read_text(encoding="utf-8"))
        self.simcore = simcore
        cfg, specs = simcore.parse_payload(sample)
        self.sample = sample
        self.sims = {m: simcore.simulate(specs, cfg, m) for m in ("cut", "saf")}

    def test_demo_capture_with_offset_and_one_skip_recovers_pairing(self):
        cs = mc.candidates_from_sim_frames(self.sims["cut"]["frames"])
        self.assertEqual(len(cs), 9)  # 样例直通 9 个好帧送达
        # 构造 Δ=25ms、跳过出口第 4 个好帧(A3) 的抓包
        kept = [c for c in cs if c.ordinal != 4]
        rs = [mc.CaptureRecord(i + 1, c.tx_end + F(25), c.length)
              for i, c in enumerate(kept)]
        rep = mc.analyze(rs, cs, F("0.05"))
        self.assertTrue(rep.feasible)
        self.assertEqual(len(rep.components), 1)
        self.assertEqual((rep.components[0].lo, rep.components[0].hi),
                         (F("24.95"), F("25.05")))
        self.assertEqual([s.frame_ordinal for s in rep.pairing],
                         [1, 2, 3, 5, 6, 7, 8, 9])
        self.assertEqual([s.fid for s in rep.pairing],
                         ["A1", "B1", "B2", "B3", "A4", "A5", "A6", "A7"])
        paired_ords = {s.frame_ordinal for s in rep.pairing}
        self.assertEqual([c.ordinal for c in cs if c.ordinal not in paired_ords], [4])
        self.assertEqual([c.fid for c in cs if c.ordinal == 4], ["A3"])

    def test_saf_mode_has_same_nine_good_frames_but_different_times(self):
        cs_cut = mc.candidates_from_sim_frames(self.sims["cut"]["frames"])
        cs_saf = mc.candidates_from_sim_frames(self.sims["saf"]["frames"])
        self.assertEqual([c.fid for c in cs_saf], [c.fid for c in cs_cut])
        # 存储转发下发完时刻整体更晚（A1 0.24 vs 直通 0.12112）
        self.assertEqual(cs_saf[0].tx_end, F("0.24"))
        self.assertEqual(cs_cut[0].tx_end, F("0.12112"))


try:
    import flask  # noqa: F401
except ImportError:  # 系统 Python 无 Flask 时跳过接口测试
    flask = None


@unittest.skipIf(flask is None, "当前 Python 环境未安装 Flask")
class TestMatchApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import app as flask_app
        flask_app.app.config.update(TESTING=True)
        cls.client = flask_app.app.test_client()

    def test_match_api_separated_intervals(self):
        payload = {
            "mode": "cut",
            "tolerance_ms": 0.5,
            "frames": [
                {"fid": "F1", "length": 1500, "tx_end_ms": 0},
                {"fid": "F2", "length": 1500, "tx_end_ms": 10},
                {"fid": "F3", "length": 1500, "tx_end_ms": 20},
            ],
            "records": [
                {"t_ms": 100, "length": 1500},
                {"t_ms": 110, "length": 1500},
            ],
        }
        r = self.client.post("/api/match", json=payload)
        self.assertEqual(r.status_code, 200, r.data)
        d = r.get_json()
        self.assertTrue(d["feasible"])
        self.assertEqual(d["interval_count"], 2)
        self.assertEqual([c["kind"] for c in d["components"]], ["interval", "interval"])
        self.assertEqual(d["components"][0]["lo_text"], "89.5")
        self.assertEqual(d["components"][0]["hi_text"], "90.5")
        self.assertEqual(d["pairing"][0]["fid"], "F2")
        # 点选第二个分量
        r2 = self.client.post("/api/match", json={**payload, "component_index": 2})
        d2 = r2.get_json()
        self.assertEqual(d2["chosen_delta_text"], "100")
        self.assertEqual([p["fid"] for p in d2["pairing"]], ["F1", "F2"])

    def test_match_api_no_solution_first_bad_row(self):
        payload = {
            "mode": "cut",
            "tolerance_ms": 0.5,
            "frames": [
                {"fid": "X64", "length": 64, "tx_end_ms": 0},
                {"fid": "Y1500", "length": 1500, "tx_end_ms": 10},
            ],
            "records": [
                {"t_ms": 100, "length": 1500},
                {"t_ms": 0, "length": 64},
            ],
        }
        r = self.client.post("/api/match", json=payload)
        self.assertEqual(r.status_code, 200)
        d = r.get_json()
        self.assertFalse(d["feasible"])
        self.assertEqual(d["first_bad_row"], 2)
        self.assertEqual(d["prefix_row_count"], 1)
        self.assertTrue(d["prefix_components"])

    def test_match_api_with_sim_payload_sample(self):
        sample = json.loads((ROOT / "sample_data.json").read_text(encoding="utf-8"))
        records = [
            {"t_ms": "25.12112", "length": 1500},
            {"t_ms": "25.24112", "length": 1500},
            {"t_ms": "25.48112", "length": 1500},
        ]
        # 默认返回最左分量的见证（可能是错位配对）；指定真实时差 Δ=25 时
        # 贪心取最左可行帧，应恢复 A1/B1/B2。
        r0 = self.client.post("/api/match", json={
            "mode": "cut", "tolerance_ms": "0.05",
            "records": records, "sim_payload": sample,
        })
        self.assertEqual(r0.status_code, 200, r0.data)
        d0 = r0.get_json()
        self.assertTrue(d0["feasible"])
        self.assertEqual(len(d0["pairing"]), 3)
        r = self.client.post("/api/match", json={
            "mode": "cut", "tolerance_ms": "0.05",
            "records": records, "sim_payload": sample, "offset_ms": "25",
        })
        self.assertEqual(r.status_code, 200, r.data)
        d = r.get_json()
        self.assertTrue(d["feasible"])
        self.assertEqual(d["chosen_delta_text"], "25")
        self.assertEqual(d["pairing"][0]["fid"], "A1")
        self.assertEqual([p["fid"] for p in d["pairing"]], ["A1", "B1", "B2"])
        # Δ=25 必须落在某个列出的分量内
        self.assertTrue(
            any(c["lo_ms"] <= 25 <= c["hi_ms"] for c in d["components"])
        )

    def test_match_api_validation_errors(self):
        r = self.client.post("/api/match", json={"mode": "nope", "records": []})
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/match", json={
            "mode": "cut", "tolerance_ms": -1,
            "records": [{"t_ms": 1, "length": 14}], "frames": [],
        })
        self.assertEqual(r.status_code, 400)
        r = self.client.post("/api/match", json={
            "mode": "cut",
            "records": [{"t_ms": 1, "length": 14}],
        })
        self.assertEqual(r.status_code, 400)
        self.assertIn("sim_payload", r.get_json()["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
