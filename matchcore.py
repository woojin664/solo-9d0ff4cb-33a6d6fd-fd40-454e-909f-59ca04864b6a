"""抓包记录 × 演练出口好帧 的时差/漏采配对核对引擎（仅标准库）。

需求口径（与网页「⑤ 抓包时差与漏采核对」一致）
------------------------------------------------
* 候选帧只取**所选转发模式下已送达的好帧**（simcore.ST_DELIVERED），按
  **出口发完时刻**先后排序，赋予从 1 开始的「出口序号」。
* 抓包记录按**抓到的顺序**录入，最多 ``MAX_RECORDS`` 条；每条含收完时刻
  ``t_rec``（ms）与帧长 ``length``（字节）。
* 配对要求：记录与候选帧**帧长相同**，且配对下标严格递增（记录顺序对应出口
  发完顺序）；可以跳过未抓到的出口帧（漏采），每个出口帧最多配一次；每条
  记录都必须配上一帧。
* 所有记录共用一个固定时差 Δ（ms）。约定：

      校正后的抓包收完时刻 = t_rec − Δ
      约束：|(t_rec − Δ) − t_tx_end| ≤ ε（时间容差，ms）

  对一条配对边 (i, j)，Δ 的可行区间为

      Δ ∈ [t_rec_i − t_tx_end_j − ε, t_rec_i − t_tx_end_j + ε]。

  一个完整配对 M 的可行时差集合是其所有边区间的交；全部配对的可行时差集合
  是这些交的并。本模块用关键值扫描**精确列出并集的全部连通分量**：闭区间
  端点含等号；退化为一点的分量按「单点」列出，互不相交的分量分开列出。
* 整批无解时，用前缀可行性的单调性二分找出**第一条无法与前面记录一起配上
  的记录行号**（1-based）。

时间全部用 ``fractions.Fraction`` 精确运算，避免浮点在端点容差判定上出错。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, field
from fractions import Fraction
from math import lcm
from typing import Any, Sequence

MAX_RECORDS = 80

# 候选帧状态白名单：只有「好帧送达」进入配对
CANDIDATE_STATUS_OK = {"delivered", "good", "ok"}


class MatchError(ValueError):
    """抓包核对输入不合法。"""


# --------------------------------------------------------------------------- #
# 数据结构与解析
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Candidate:
    """一个可被配对的出口好帧（按出口发完顺序编号）。"""

    ordinal: int          # 出口发完顺序序号，从 1 开始
    fid: str              # 演练帧号，如 A1 / B3
    length: int           # 帧长（字节）
    tx_end: Fraction      # 出口发完时刻（ms）


@dataclass(frozen=True)
class CaptureRecord:
    """一条抓包记录，row 为录入行号（从 1 开始，即抓到的顺序）。"""

    row: int
    t_end: Fraction       # 接收端收完时刻（ms）
    length: int           # 帧长（字节）


@dataclass(frozen=True)
class Component:
    """可行时差并集的一个连通分量（闭区间；lo == hi 时为单点）。"""

    lo: Fraction
    hi: Fraction

    @property
    def is_point(self) -> bool:
        return self.lo == self.hi

    @property
    def representative(self) -> Fraction:
        """用于给出逐条配对的代表时差：区间取中点，单点取该点。"""
        return self.lo if self.is_point else (self.lo + self.hi) / 2


@dataclass(frozen=True)
class PairStep:
    record_row: int
    record_t: Fraction
    record_length: int
    frame_ordinal: int
    fid: str
    frame_length: int
    tx_end: Fraction
    delta: Fraction

    @property
    def residual(self) -> Fraction:
        """t_rec − Δ − t_tx_end，校正后记录与发完时刻的差。"""
        return self.record_t - self.delta - self.tx_end


@dataclass
class MatchReport:
    feasible: bool
    tolerance: Fraction
    records: list[CaptureRecord]
    candidates: list[Candidate]
    components: list[Component] = field(default_factory=list)
    chosen_delta: Fraction | None = None
    pairing: list[PairStep] = field(default_factory=list)
    first_bad_row: int | None = None
    first_bad_reason: str = ""
    prefix_components: list[Component] = field(default_factory=list)
    prefix_row_count: int = 0


def parse_ms(value: Any, label: str) -> Fraction:
    """把网页/API 传来的毫秒时间解析为精确 Fraction（接受数字或小数字符串）。"""
    if isinstance(value, bool):
        raise MatchError(f"{label}不能是布尔值")
    if value is None or (isinstance(value, str) and not value.strip()):
        raise MatchError(f"{label}缺少时间值（单位 ms）")
    try:
        t = Fraction(str(value).strip())
    except (ValueError, ArithmeticError):
        raise MatchError(f"{label}「{value}」不是合法数字（单位 ms）") from None
    if abs(t) > Fraction(10_000_000):
        raise MatchError(f"{label}「{value}」过大，请确认单位是 ms")
    return t


def parse_length(value: Any, label: str, *, minimum: int = 1) -> int:
    if isinstance(value, bool):
        raise MatchError(f"{label}帧长不能是布尔值")
    if isinstance(value, int):
        n = value
    else:
        if value is None or (isinstance(value, str) and not value.strip()):
            raise MatchError(f"{label}缺少帧长（字节）")
        try:
            q = Fraction(str(value).strip())
        except (ValueError, ArithmeticError):
            raise MatchError(f"{label}帧长「{value}」不是合法整数") from None
        if q.denominator != 1:
            raise MatchError(f"{label}帧长必须是整数（当前 {value}）")
        n = q.numerator
    if n < minimum:
        raise MatchError(f"{label}帧长 {n} 字节小于下限 {minimum}")
    if n > 1_000_000:
        raise MatchError(f"{label}帧长过大（上限 1,000,000 字节）")
    return n


def parse_tolerance(value: Any) -> Fraction:
    if value is None or (isinstance(value, str) and not value.strip()):
        return Fraction(0)
    eps = parse_ms(value, "时间容差")
    if eps < 0:
        raise MatchError("时间容差不能为负（单位 ms）")
    return eps


_TIME_KEYS = ("t_ms", "t", "rx_end_ms", "recv_end_ms", "receive_end_ms",
              "end_ms", "finish_ms", "收完时刻")
_LEN_KEYS = ("length", "bytes", "len", "size", "frame_len", "帧长")


def _pick(d: dict[str, Any], keys: Sequence[str]) -> Any:
    for k in keys:
        if k in d and d[k] is not None:
            return d[k]
    return None


def parse_records(raw: Any) -> list[CaptureRecord]:
    if not isinstance(raw, list):
        raise MatchError("records 必须是记录数组")
    if not raw:
        raise MatchError("请至少填写 1 条抓包记录")
    if len(raw) > MAX_RECORDS:
        raise MatchError(f"抓包记录最多 {MAX_RECORDS} 条（当前 {len(raw)} 条）")
    records: list[CaptureRecord] = []
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise MatchError(f"第 {idx} 条记录不是对象")
        t_val = _pick(item, _TIME_KEYS)
        if t_val is None:
            raise MatchError(f"第 {idx} 条记录缺少收完时刻（t_ms）")
        len_val = _pick(item, _LEN_KEYS)
        if len_val is None:
            raise MatchError(f"第 {idx} 条记录缺少帧长（length）")
        t_end = parse_ms(t_val, f"第 {idx} 条记录的收完时刻")
        length = parse_length(len_val, f"第 {idx} 条记录的")
        records.append(CaptureRecord(row=idx, t_end=t_end, length=length))
    return records


def candidates_from_frames(raw: Any) -> list[Candidate]:
    """从直接给出的出口帧 JSON 数组构造候选（按发完时刻排序并编号）。

    每项可含 ``fid``、``length``、``tx_end_ms``（或别名）、可选 ``status``；
    带 ``status`` 且不是 delivered/good/ok 的行被视为非好帧剔除。
    """
    if not isinstance(raw, list):
        raise MatchError("frames 必须是出口帧数组")
    parsed: list[tuple[Fraction, int, str]] = []
    for idx, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise MatchError(f"候选帧第 {idx} 项不是对象")
        status = item.get("status")
        if status is not None and str(status).strip().lower() not in CANDIDATE_STATUS_OK:
            continue
        end_val = _pick(item, ("tx_end_ms", "tx_end", "send_end_ms",
                               "egress_end_ms", "end_ms", "发完时刻"))
        if end_val is None:
            raise MatchError(f"候选帧 {item.get('fid', f'#{idx}')} 缺少出口发完时刻 tx_end_ms")
        len_val = _pick(item, _LEN_KEYS)
        if len_val is None:
            raise MatchError(f"候选帧 {item.get('fid', f'#{idx}')} 缺少帧长 length")
        tx_end = parse_ms(end_val, f"候选帧 {item.get('fid', f'#{idx}')} 的发完时刻")
        length = parse_length(len_val, f"候选帧 {item.get('fid', f'#{idx}')} 的")
        fid = str(item.get("fid") or item.get("id") or f"F{idx}")
        parsed.append((tx_end, length, fid))
    # 出口发完顺序：时刻优先；同刻用帧号保证可复现
    parsed.sort(key=lambda x: (x[0], x[2]))
    return [Candidate(ordinal=i + 1, fid=fid, length=length, tx_end=t)
            for i, (t, length, fid) in enumerate(parsed)]


def candidates_from_sim_frames(frames: Sequence[Any]) -> list[Candidate]:
    """从 simcore 运行期 ``Frame`` 对象（Fraction 时间）提取送达好帧。"""
    delivered = [
        f for f in frames
        if getattr(f, "result", None) == "delivered" and f.tx_end is not None
    ]
    delivered.sort(key=lambda f: (
        f.tx_end,
        f.tx_start or Fraction(0),
        f.spec.port,
        f.spec.row,
    ))
    return [
        Candidate(ordinal=i + 1, fid=f.fid, length=f.length, tx_end=f.tx_end)
        for i, f in enumerate(delivered)
    ]


# --------------------------------------------------------------------------- #
# 固定时差下的顺序配对（贪心即完备）
# --------------------------------------------------------------------------- #

def _length_groups(candidates: Sequence[Candidate]):
    """返回 length -> (候选下标列表[按出口顺序], 对应发完时刻列表)。"""
    index_groups: dict[int, list[int]] = {}
    for j, c in enumerate(candidates):
        index_groups.setdefault(c.length, []).append(j)
    time_groups: dict[int, list[Fraction]] = {
        length: [candidates[j].tx_end for j in idxs]
        for length, idxs in index_groups.items()
    }
    return index_groups, time_groups


def greedy_pair(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
    delta: Fraction,
) -> list[tuple[int, int]] | None:
    """给定 Δ，求记录→候选的严格递增同帧长配对。

    每条记录取「满足时间窗口且下标大于上一配对」的最左候选。该贪心对任意
    逐记录允许集合都是完备的：若存在可行配对 x_i，归纳可得贪心第 i 步取到的
    下标 g_i ≤ x_i，因此贪心失败当且仅当不存在任何配对。
    """
    if not records or not candidates:
        return None
    index_groups, time_groups = _length_groups(candidates)
    pairs: list[tuple[int, int]] = []
    prev_global = -1
    for rec in records:
        idxs = index_groups.get(rec.length)
        if not idxs:
            return None
        times = time_groups[rec.length]
        low = rec.t_end - delta - eps
        high = rec.t_end - delta + eps
        p = bisect_left(times, low)
        q = bisect_right(times, high)
        # 组内下标按全局候选下标递增；先跳过 ≤ 上一配对的候选
        g_start = bisect_right(idxs, prev_global)
        start = max(p, g_start)
        if start >= q:
            return None
        j = idxs[start]
        pairs.append((rec.row - 1, j))
        prev_global = j
    return pairs


def build_steps(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    pairs: Sequence[tuple[int, int]],
    delta: Fraction,
    eps: Fraction,
) -> list[PairStep]:
    steps: list[PairStep] = []
    for rec_idx, cand_idx in pairs:
        rec = records[rec_idx]
        cand = candidates[cand_idx]
        step = PairStep(
            record_row=rec.row,
            record_t=rec.t_end,
            record_length=rec.length,
            frame_ordinal=cand.ordinal,
            fid=cand.fid,
            frame_length=cand.length,
            tx_end=cand.tx_end,
            delta=delta,
        )
        if abs(step.residual) > eps:
            # 防御性断言：贪心只可能返回容差内的边
            raise MatchError("内部错误：配对残差超出容差")
        steps.append(step)
    return steps


# --------------------------------------------------------------------------- #
# 关键值扫描：枚举全部可行时差连通分量
# --------------------------------------------------------------------------- #

def critical_values(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
) -> list[Fraction]:
    """所有同帧长边的 Δ 区间端点（Fraction），去重排序（用于输出分量端点）。"""
    values: set[Fraction] = set()
    for rec in records:
        for cand in candidates:
            if cand.length != rec.length:
                continue
            center = rec.t_end - cand.tx_end
            values.add(center - eps)
            values.add(center + eps)
    return sorted(values)


def _integer_scale(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
) -> tuple[int, list[int], list[int], int]:
    """取统一整数坐标尺度 U = 2·LCM(所有时间分母)。

    于是每条记录/候选/容差/关键端点乘以 U 都是整数；相邻关键整数至少差 2，
    胞腔内部可用整数点 A+1 精确代表（Δ=(A+1)/U），点判定直接用关键整数。
    返回 (U, 记录时刻整数数组, 候选发完时刻整数数组, 容差整数)。
    """
    denoms = [eps.denominator]
    denoms.extend(r.t_end.denominator for r in records)
    denoms.extend(c.tx_end.denominator for c in candidates)
    common = 1
    for d in denoms:
        common = lcm(common, d)
    u = common * 2

    def scale(x: Fraction) -> int:
        return x.numerator * (u // x.denominator)

    return (
        u,
        [scale(r.t_end) for r in records],
        [scale(c.tx_end) for c in candidates],
        scale(eps),
    )


def _int_groups(candidates: Sequence[Candidate], times_int: Sequence[int]):
    """帧长 -> (候选全局下标列表[升序], 对应整数发完时刻列表)。"""
    index_groups: dict[int, list[int]] = {}
    for j, c in enumerate(candidates):
        index_groups.setdefault(c.length, []).append(j)
    time_groups = {
        length: [times_int[j] for j in idxs]
        for length, idxs in index_groups.items()
    }
    return index_groups, time_groups


def _greedy_int(
    record_times: Sequence[int],
    record_lengths: Sequence[int],
    index_groups: dict[int, list[int]],
    time_groups: dict[int, list[int]],
    eps_int: int,
    delta_int: int,
) -> bool:
    """整数坐标下的固定 Δ 顺序配对判定（贪心完备性同 greedy_pair）。"""
    prev_global = -1
    for i, rec_len in enumerate(record_lengths):
        idxs = index_groups.get(rec_len)
        if not idxs:
            return False
        times = time_groups[rec_len]
        ri = record_times[i]
        low = ri - delta_int - eps_int
        high = ri - delta_int + eps_int
        p = bisect_left(times, low)
        q = bisect_right(times, high)
        g = bisect_right(idxs, prev_global)
        start = p if p > g else g
        if start >= q:
            return False
        prev_global = idxs[start]
    return True


def _merge_closed(pieces: Sequence[tuple[Fraction, Fraction]]) -> list[Component]:
    """合并闭区间并集；端点相接（lo <= cur_hi）即连通为一个分量。"""
    if not pieces:
        return []
    ordered = sorted(pieces, key=lambda x: (x[0], x[1]))
    comps: list[Component] = []
    cur_lo, cur_hi = ordered[0]
    for lo, hi in ordered[1:]:
        if lo <= cur_hi:
            if hi > cur_hi:
                cur_hi = hi
        else:
            comps.append(Component(cur_lo, cur_hi))
            cur_lo, cur_hi = lo, hi
    comps.append(Component(cur_lo, cur_hi))
    return comps


def enumerate_components(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
) -> list[Component]:
    """返回全部可行时差连通分量（升序，闭区间；单点 lo==hi）。"""
    if not records or not candidates:
        return []

    c_values = critical_values(records, candidates, eps)
    k = len(c_values)
    if k == 0:
        return []

    u, r_int, s_int, e_int = _integer_scale(records, candidates, eps)
    c_int = [c.numerator * (u // c.denominator) for c in c_values]
    rec_lengths = [r.length for r in records]
    index_groups, time_groups = _int_groups(candidates, s_int)

    pieces: list[tuple[Fraction, Fraction]] = []

    # 1) 相邻关键值之间的开胞腔：允许边集合恒定，内部整数点可行 ⇒ 整个闭胞腔
    #    [C_k, C_{k+1}] 都被某个配对的可行交区间覆盖（其端点必为关键值）。
    cell_ok = [False] * (k - 1)
    for idx in range(k - 1):
        left, right = c_int[idx], c_int[idx + 1]
        test_delta = left + 1  # U=2·LCM 保证 right-left ≥ 2，该点严格在胞腔内
        if _greedy_int(r_int, rec_lengths, index_groups, time_groups, e_int, test_delta):
            cell_ok[idx] = True
            pieces.append((c_values[idx], c_values[idx + 1]))

    # 2) 关键值本身（闭端点）：若不与任何可行胞腔相邻，则做精确点判定，
    #    捕捉「仅在端点成立」的孤立单点。
    for idx, point in enumerate(c_values):
        adjacent_cell = (idx > 0 and cell_ok[idx - 1]) or (
            idx < k - 1 and cell_ok[idx]
        )
        if adjacent_cell:
            continue
        if _greedy_int(r_int, rec_lengths, index_groups, time_groups, e_int, c_int[idx]):
            pieces.append((point, point))

    return _merge_closed(pieces)


def has_solution(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
) -> bool:
    """前缀可行性的快速布尔判定（整数扫描，找到任意可行原子即返回）。"""
    if not records or not candidates:
        return False

    u, r_int, s_int, e_int = _integer_scale(records, candidates, eps)
    rec_lengths = [r.length for r in records]
    index_groups, time_groups = _int_groups(candidates, s_int)

    # 直接在整数坐标收集关键端点（同帧长边的 Δ 区间端点）
    crit: set[int] = set()
    for i, rec in enumerate(records):
        ri = r_int[i]
        for j, c in enumerate(candidates):
            if c.length != rec.length:
                continue
            center = ri - s_int[j]
            crit.add(center - e_int)
            crit.add(center + e_int)
    c_int = sorted(crit)
    k = len(c_int)
    if k == 0:
        return False

    for idx in range(k - 1):
        if _greedy_int(r_int, rec_lengths, index_groups, time_groups, e_int,
                       c_int[idx] + 1):
            return True
    for point in c_int:
        if _greedy_int(r_int, rec_lengths, index_groups, time_groups, e_int, point):
            return True
    return False


def find_first_bad_row(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
) -> int:
    """第一条使前缀 [1..row] 无解的记录行号（调用方已知整批无解）。

    前缀可行性关于行数单调：若前 k 行无解，则前 k+1 行必无解（任何 k+1 行
    的配对截掉末行仍是前 k 行的配对）。据此二分。
    """
    m = len(records)
    lo, hi = 1, m
    while lo < hi:
        mid = (lo + hi) // 2
        if has_solution(records[:mid], candidates, eps):
            lo = mid + 1
        else:
            hi = mid
    return lo


def _bad_reason(row: CaptureRecord, candidates: Sequence[Candidate],
                 prefix_rows: int, eps: Fraction) -> str:
    same_len = [c for c in candidates if c.length == row.length]
    if not candidates:
        return ("所选转发模式下没有任何「好帧送达」的出口帧，"
                "抓包记录无候选帧可配（请确认模式与演练结果，或该模式好帧全部被丢）。")
    if not same_len:
        lengths = sorted({c.length for c in candidates})
        shown = "、".join(str(x) for x in lengths[:12])
        more = " …" if len(lengths) > 12 else ""
        return (f"第 {row.row} 条记录帧长为 {row.length} 字节，但该模式已送达的 "
                f"{len(candidates)} 个好帧中没有相同帧长的出口帧"
                f"（候选帧长集合：{shown}{more}）；同帧长配对规则下该行无法配上。")
    if prefix_rows == 0:
        return f"第 {row.row} 条记录虽有同帧长候选，但在当前容差 {format_ms(eps)} ms 下无法配对。"
    return (
        f"第 {row.row} 条记录（收完 {format_ms(row.t_end)} ms、{row.length} 字节）"
        f"无法与前面 {prefix_rows} 条记录在同一个固定时差、容差 "
        f"{format_ms(eps)} ms 内按出口发完顺序配对：可能是帧长序列、严格递增"
        "的出口顺序或时差容差区间冲突；前面的记录单独仍可配。"
    )


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #

def analyze(
    records: Sequence[CaptureRecord],
    candidates: Sequence[Candidate],
    eps: Fraction,
    chosen_delta: Fraction | None = None,
    chosen_component_index: int | None = None,
) -> MatchReport:
    """执行完整核对：枚举全部可行分量，并给出一个可行时差与逐条配对。

    选择推荐时差的优先级：显式 ``chosen_delta``（API 指定值）>
    ``chosen_component_index``（点选第几个分量，取其精确代表值：区间中点/
    单点本身）> 最左侧分量的代表值。
    """
    records = list(records)
    candidates = list(candidates)
    if len(records) > MAX_RECORDS:
        raise MatchError(f"抓包记录最多 {MAX_RECORDS} 条")
    if eps < 0:
        raise MatchError("时间容差不能为负")

    components = enumerate_components(records, candidates, eps)

    if components:
        if chosen_delta is None and chosen_component_index is not None:
            if not isinstance(chosen_component_index, int) or isinstance(chosen_component_index, bool):
                raise MatchError("component_index 必须是整数序号")
            if not (1 <= chosen_component_index <= len(components)):
                raise MatchError(
                    f"component_index={chosen_component_index} 超出可行分量范围（共 {len(components)} 个）"
                )
            chosen_delta = components[chosen_component_index - 1].representative
        if chosen_delta is None:
            chosen_delta = components[0].representative
        pairs = greedy_pair(records, candidates, eps, chosen_delta)
        if pairs is None:
            # 指定时差不可行（理论上只可能来自外部传入）
            raise MatchError(
                f"指定时差 {format_ms(chosen_delta)} ms 不在任何可行时差区间内，"
                "请选择列出的区间/单点后重试"
            )
        steps = build_steps(records, candidates, pairs, chosen_delta, eps)
        return MatchReport(
            feasible=True, tolerance=eps, records=records, candidates=candidates,
            components=components, chosen_delta=chosen_delta, pairing=steps,
        )

    # 无解：定位第一条坏行，并附上其前一可行前缀的可行区间供页面展示
    first_bad = find_first_bad_row(records, candidates, eps)
    bad_row = records[first_bad - 1]
    prefix = records[:first_bad - 1]
    prefix_components = (
        enumerate_components(prefix, candidates, eps) if prefix else []
    )
    reason = _bad_reason(bad_row, candidates, len(prefix), eps)
    return MatchReport(
        feasible=False, tolerance=eps, records=records, candidates=candidates,
        components=[], chosen_delta=None, pairing=[],
        first_bad_row=first_bad, first_bad_reason=reason,
        prefix_components=prefix_components, prefix_row_count=len(prefix),
    )


# --------------------------------------------------------------------------- #
# 序列化（JSON 友好；同时给精确到 9 位小数的文本与数值）
# --------------------------------------------------------------------------- #

def format_ms(x: Fraction, digits: int = 9) -> str:
    """把 Fraction 毫秒四舍五入到 ``digits`` 位小数并去掉多余尾零。"""
    scale = 10 ** digits
    num = x.numerator * scale
    den = x.denominator
    # 四舍五入到整数个 1e-digits（半值向上）
    rounded = (2 * num + den) // (2 * den)
    sign = "-" if rounded < 0 else ""
    rounded = abs(rounded)
    whole, frac = divmod(rounded, scale)
    text = f"{sign}{whole}.{frac:0{digits}d}".rstrip("0").rstrip(".")
    return text if text else "0"


def ms_number(x: Fraction) -> float:
    return round(float(x), 9)


def component_dict(comp: Component, index: int) -> dict[str, Any]:
    if comp.is_point:
        return {
            "index": index,
            "kind": "point",
            "lo_ms": ms_number(comp.lo),
            "hi_ms": ms_number(comp.hi),
            "value_ms": ms_number(comp.lo),
            "lo_text": format_ms(comp.lo),
            "hi_text": format_ms(comp.hi),
            "value_text": format_ms(comp.lo),
            "representative_ms": ms_number(comp.representative),
            "representative_text": format_ms(comp.representative),
        }
    return {
        "index": index,
        "kind": "interval",
        "lo_ms": ms_number(comp.lo),
        "hi_ms": ms_number(comp.hi),
        "lo_text": format_ms(comp.lo),
        "hi_text": format_ms(comp.hi),
        "value_ms": None,
        "value_text": None,
        "representative_ms": ms_number(comp.representative),
        "representative_text": format_ms(comp.representative),
    }


def candidate_dict(c: Candidate, paired_ordinals: set[int] | None = None) -> dict[str, Any]:
    return {
        "ordinal": c.ordinal,
        "fid": c.fid,
        "length": c.length,
        "tx_end_ms": ms_number(c.tx_end),
        "tx_end_text": format_ms(c.tx_end),
        "paired": bool(paired_ordinals is not None and c.ordinal in paired_ordinals),
    }


def serialize_report(
    report: MatchReport,
    *,
    mode: str,
    mode_label: str,
    tolerance_raw: Any = None,
) -> dict[str, Any]:
    paired_ordinals = {s.frame_ordinal for s in report.pairing}
    components = [component_dict(c, i + 1) for i, c in enumerate(report.components)]
    intervals = [c for c in components if c["kind"] == "interval"]
    points = [c for c in components if c["kind"] == "point"]

    pairing = [
        {
            "record_row": s.record_row,
            "record_t_ms": ms_number(s.record_t),
            "record_t_text": format_ms(s.record_t),
            "record_length": s.record_length,
            "frame_ordinal": s.frame_ordinal,
            "fid": s.fid,
            "frame_length": s.frame_length,
            "tx_end_ms": ms_number(s.tx_end),
            "tx_end_text": format_ms(s.tx_end),
            "delta_ms": ms_number(s.delta),
            "delta_text": format_ms(s.delta),
            "residual_ms": ms_number(s.residual),
            "residual_text": format_ms(s.residual),
            "abs_residual_ms": ms_number(abs(s.residual)),
            "within_tolerance": abs(s.residual) <= report.tolerance,
        }
        for s in report.pairing
    ]

    skipped = [
        candidate_dict(c, paired_ordinals)
        for c in report.candidates
        if c.ordinal not in paired_ordinals
    ]

    prefix_components = [
        component_dict(c, i + 1) for i, c in enumerate(report.prefix_components)
    ]

    return {
        "ok": True,
        "feasible": report.feasible,
        "mode": mode,
        "mode_label": mode_label,
        "offset_convention": (
            "Δ 为抓包时钟相对演练时钟的固定时差（ms）；校正收完时刻 = 收完时刻 − Δ，"
            "配对约束 |(t_收完 − Δ) − t_出口发完| ≤ 容差 ε；区间端点含等号"
        ),
        "tolerance_ms": ms_number(report.tolerance),
        "tolerance_text": format_ms(report.tolerance),
        "tolerance_raw": tolerance_raw,
        "record_count": len(report.records),
        "candidate_count": len(report.candidates),
        "candidates": [candidate_dict(c, paired_ordinals) for c in report.candidates],
        "components": components,
        "intervals": intervals,
        "points": points,
        "interval_count": len(intervals),
        "point_count": len(points),
        "component_count": len(components),
        "chosen_delta_ms": ms_number(report.chosen_delta) if report.chosen_delta is not None else None,
        "chosen_delta_text": format_ms(report.chosen_delta) if report.chosen_delta is not None else None,
        "pairing": pairing,
        "paired_frame_ordinals": sorted(paired_ordinals),
        "skipped_frames": skipped,
        "skipped_count": len(skipped),
        "first_bad_row": report.first_bad_row,
        "first_bad_reason": report.first_bad_reason,
        "prefix_row_count": report.prefix_row_count,
        "prefix_components": prefix_components,
        "prefix_interval_count": sum(1 for c in report.prefix_components if not c.is_point),
        "prefix_point_count": sum(1 for c in report.prefix_components if c.is_point),
    }
