"""预注册实验实施脚本：多锚多周期自适应日线并集预选 + 领先指数五分钟终审（multiscale-union-rerank）。

运行环境：
    /home/zxh/miniconda3/envs/resonance/bin/python research/multiscale_union_rerank_eval.py

严格约束（遵守 AGENTS.md 与 docs/research/experiment-playbook.md）：
1. 仅依赖 resonance/ 稳定层与本地缓存 parquet，零外网请求，零改动生产代码与官方 OOS 账本；
2. 入口强制调用 config.assert_no_retired 拦截已退役代码 700050.TI / 932000.CSI；
3. 先过 V4.5 对照锚校验：CTRL_D3_V45 在 MWIN（2025-09-22 起 5 相位至 2026-09-18，10bp，T+1 开盘）
   5 相位中位总收益 == +100.96%（OOS == -14.37%），CTRL_D2_V45 在 MWIN == +76.60%（OOS == -16.69%）；
4. 完整评估单轴多周期、单轴多锚并集、双轴联合网格与消融组，覆盖 P4 四风格池与 P3 生产三锚池、
   MWIN / FULL / OOS / OOS_5PH 窗口及 {0, 10, 30}bp 三档成本，并输出新启动概念与非领先锚夺冠诊断表。
"""
from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from resonance import config  # noqa: E402
from resonance.backtest import perf_stats  # noqa: E402
from resonance.v3 import (  # noqa: E402
    MinuteBarProvider,
    V3Backtester,
    V3Params,
    minute_up_resonance,
    up_resonance_scores_np,
    yearly_returns,
)

OUT_DIR = config.OUTPUTS_DIR / "multiscale_union_rerank"

POOLS = {
    "P4": ["399001.SZ", "000852.SH", "399303.SZ", "000688.SH"],
    "P3": ["399001.SZ", "399303.SZ", "000688.SH"],  # 即 D3 三锚池
    "D2": ["399001.SZ", "000852.SH"],
}

ALL_ANCHORS = ["399001.SZ", "000852.SH", "399303.SZ", "000688.SH"]
WINDOWS_MS = (5, 10, 20, 60)

WEIGHT_SCHEMES: dict[str, tuple[float, float, float, float]] = {
    "W_BASE10": (0.00, 1.00, 0.00, 0.00),  # 纯 10 日单周期对照
    "W_FAST":   (0.35, 0.35, 0.20, 0.10),  # 短中期偏重（预注册中心）
    "W_EQUAL":  (0.25, 0.25, 0.25, 0.25),  # 四周期等权邻域
    "W_SLOW":   (0.10, 0.20, 0.35, 0.35),  # 中长期偏重探针
}

V45_FROZEN_PARAMS = V3Params(
    topk=3,
    daily_top=5,
    min_hold=3,
    hl_source="leader",
    cost_bp=10.0,
    exec_price="open",
    micro_toxic_alpha=0.20,
)


# ---------------------------------------------------------------- 数据加载与向量化预计算 --

def load_market_data():
    """加载本地日线（截取 date >= '2024-08-01' 覆盖 2025-01-02 前 >100 交易日预热）与五分钟四价缓存。"""
    t0 = time.perf_counter()
    bars = pd.read_parquet(config.CACHE_DIR / "daily_bars.parquet")
    bars = bars[bars["date"] >= "2024-08-01"].copy()
    catalog = pd.read_csv(config.DATA_DIR / "concept_catalog.csv")
    sym_set = set(bars["symbol"])
    concepts = [c for c in catalog["code"] if c in sym_set]

    for pname, pool in POOLS.items():
        config.assert_no_retired(pool, context=f"风格锚池 {pname}")
    config.assert_no_retired(concepts, context="概念指数池")
    config.assert_no_retired(["883957.TI"], context="全A对照")

    close_all = bars.pivot(index="date", columns="symbol", values="close").sort_index()
    close_all.index = pd.to_datetime(close_all.index)
    open_all = bars.pivot(index="date", columns="symbol", values="open").sort_index()
    open_all.index = pd.to_datetime(open_all.index)
    open_all = open_all.reindex_like(close_all)

    m5 = pd.read_parquet(config.CACHE_DIR / "minute5_bars.parquet")
    m5["datetime"] = pd.to_datetime(m5["datetime"])
    mbp = MinuteBarProvider.from_long(m5)
    mbp._ensure_fast_index()

    print(
        f"[load] 日线(>=2024-08-01) {close_all.shape} + 5min {mbp.wide.shape} 加载完成，"
        f"耗时 {time.perf_counter() - t0:.2f}s"
    )
    return close_all, open_all, concepts, mbp


def rolling_finite_complete(arr_2d: np.ndarray, window: int) -> np.ndarray:
    """用前缀和在 O(N*M) 内判断每列近 window 行是否全部有限（等价于 rolling(window).count() == window）。"""
    fin = np.isfinite(arr_2d).astype(np.int32)
    csum = np.cumsum(fin, axis=0)
    out = np.zeros_like(fin, dtype=bool)
    if len(arr_2d) >= window:
        out[window - 1] = csum[window - 1] == window
        if len(arr_2d) > window:
            out[window:] = (csum[window:] - csum[:-window]) == window
    return out


def compound_ret_matrix(close_np: np.ndarray, rets_np: np.ndarray, window: int) -> tuple[np.ndarray, np.ndarray]:
    """计算近 window 日复合收益率矩阵与完整性掩码（严格等价于 V3Signals 的整窗非 NaN 要求）。"""
    n, m = close_np.shape
    comp = np.full((n, m), np.nan, dtype=float)
    ok = rolling_finite_complete(rets_np, window)
    if n > window:
        num = close_np[window:]
        den = close_np[:-window]
        valid_px = np.isfinite(num) & np.isfinite(den) & (den > 0)
        sub_ok = ok[window:] & valid_px
        ratio = np.where(sub_ok, num / np.where(den > 0, den, 1.0) - 1.0, np.nan)
        comp[window:] = ratio
    ok[:window] = False
    ok &= np.isfinite(comp)
    return comp, ok


def dd_tier_half_life_10d(close_s: np.ndarray, dd_window: int = 10) -> np.ndarray:
    """按指数自身近 10 日路径最大回撤定档基础半衰期（<=2%->5, <=4%->3, >4%->2；样本不足取 5）。"""
    n = len(close_s)
    hl = np.full(n, 5.0, dtype=float)
    for i in range(dd_window, n):
        sub = close_s[i - dd_window : i + 1]
        if len(sub) == dd_window + 1 and np.isfinite(sub).all() and (sub > 0).all():
            cmax = np.maximum.accumulate(sub)
            m = -float(np.min(sub / cmax - 1.0))
            if m <= 0.02:
                hl[i] = 5.0
            elif m <= 0.04:
                hl[i] = 3.0
            else:
                hl[i] = 2.0
    return hl


class MultiscaleDailyPrecomputer:
    """一次性预计算 4 个风格锚 × 4 个周期 (5,10,20,60) × 全概念的逐日上涨共振矩阵。"""

    def __init__(self, close_all: pd.DataFrame, concepts: list[str]):
        t0 = time.perf_counter()
        self.cal = close_all.index
        self.n_days = len(close_all)
        self.concepts = [c for c in concepts if c in close_all.columns]
        self.n_concepts = len(self.concepts)

        rets_df = close_all.pct_change()
        c_close = close_all[self.concepts].to_numpy(dtype=float)
        c_rets = rets_df[self.concepts].to_numpy(dtype=float)
        a_close = close_all[ALL_ANCHORS].to_numpy(dtype=float)
        a_rets = rets_df[ALL_ANCHORS].to_numpy(dtype=float)
        self.anchor_idx = {a: j for j, a in enumerate(ALL_ANCHORS)}

        # 概念近 3 日复合收益 > 0 及各窗口 (5,10,20,60) 收益完整性掩码
        c_comp3, c_ok3 = compound_ret_matrix(c_close, c_rets, 3)
        self.concept_pos3 = c_ok3 & (c_comp3 > 0.0)
        self.concept_win_ok: dict[int, np.ndarray] = {
            w: rolling_finite_complete(c_rets, w) for w in WINDOWS_MS
        }

        # 锚各窗口复合收益（选 leader 与 3 日闸门用）
        self.anchor_comp3, self.anchor_ok3 = compound_ret_matrix(a_close, a_rets, 3)
        self.anchor_pos3 = self.anchor_ok3 & (self.anchor_comp3 > 0.0)
        self.anchor_comp_w: dict[int, tuple[np.ndarray, np.ndarray]] = {
            w: compound_ret_matrix(a_close, a_rets, w) for w in WINDOWS_MS
        }
        self.anchor_hl10: dict[str, np.ndarray] = {
            a: dd_tier_half_life_10d(a_close[:, j], 10) for j, a in enumerate(ALL_ANCHORS)
        }

        # 预计算 S_raw[(anchor, w, hl_mode)] -> shape (n_days, n_concepts)，不可评处为 NaN
        # hl_mode in ('prop', 'fixed')：prop 按 h10 * (w / 10.0) 等比缩放半衰期；fixed 固定用 h10 (5/3/2)
        self.scores_raw: dict[tuple[str, int, str], np.ndarray] = {}
        for j, a in enumerate(ALL_ANCHORS):
            hl_arr = self.anchor_hl10[a]
            y_full = a_rets[:, j]
            for w in WINDOWS_MS:
                c_ok_w = self.concept_win_ok[w]
                for hl_mode in ("prop", "fixed"):
                    if w == 10 and hl_mode == "fixed":
                        # w=10 时 prop 与 fixed 完全相同，直接复用引用省一半计算
                        self.scores_raw[(a, w, "fixed")] = self.scores_raw[(a, w, "prop")]
                        continue
                    mat = np.full((self.n_days, self.n_concepts), np.nan, dtype=float)
                    scale = (w / 10.0) if hl_mode == "prop" else 1.0
                    for i in range(w - 1, self.n_days):
                        yw = y_full[i - w + 1 : i + 1]
                        if not np.isfinite(yw).all():
                            continue
                        elig_c = c_ok_w[i]
                        if not elig_c.any():
                            continue
                        Xw = c_rets[i - w + 1 : i + 1, elig_c]
                        h_eff = hl_arr[i] * scale
                        df_sc = up_resonance_scores_np(yw, Xw, h_eff)
                        if not df_sc.empty:
                            mat[i, elig_c] = df_sc["score"].to_numpy(dtype=float)
                    self.scores_raw[(a, w, hl_mode)] = mat

        print(f"[precompute] 4 锚 × 4 周期日线共振矩阵预计算完成，耗时 {time.perf_counter() - t0:.2f}s")

    def composite_anchor_concept_scores(
        self,
        anchor: str,
        weight_scheme: str,
        *,
        min_win: int = 5,
        strict_all_windows: bool = False,
        hl_mode: str = "prop",
    ) -> np.ndarray:
        """计算概念相对单锚 anchor 的自适应可用周期加权合成得分矩阵 (n_days, n_concepts)。"""
        weights = WEIGHT_SCHEMES[weight_scheme]
        num = np.zeros((self.n_days, self.n_concepts), dtype=float)
        den = np.zeros((self.n_days, self.n_concepts), dtype=float)
        all_active_ok = np.ones((self.n_days, self.n_concepts), dtype=bool)

        for w, wt in zip(WINDOWS_MS, weights):
            if wt <= 0.0:
                continue
            s_mat = self.scores_raw[(anchor, w, hl_mode)]
            avail = np.isfinite(s_mat)
            num += np.where(avail, wt * s_mat, 0.0)
            den += np.where(avail, wt, 0.0)
            if strict_all_windows:
                all_active_ok &= avail

        out = np.where(den > 0.0, num / np.where(den > 0.0, den, 1.0), np.nan)
        # 候选基础资格：近 3 日复合 > 0 且满足最短要求窗口 min_win 完整
        elig = self.concept_pos3 & self.concept_win_ok[min_win]
        if strict_all_windows:
            elig &= all_active_ok
        return np.where(elig & (den > 0.0), out, np.nan)

    def select_leader_and_gate(
        self,
        pool: list[str],
        leader_mode: str = "mom10",
    ) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """返回 (has_leader, leader_pool_pos, gate_pass)，同分按池顺序取首个。"""
        p_idx = [self.anchor_idx[a] for a in pool]
        if leader_mode == "mom10":
            comp10, ok10 = self.anchor_comp_w[10]
            mom = np.where(ok10[:, p_idx], comp10[:, p_idx], -np.inf)
        elif leader_mode == "multiscale_fast":
            # 多周期日均复合动量加权选锚消融（按窗口长度归一为日均复合率后以 W_FAST 自适应合成）
            wts = WEIGHT_SCHEMES["W_FAST"]
            num = np.zeros((self.n_days, len(pool)), dtype=float)
            den = np.zeros((self.n_days, len(pool)), dtype=float)
            ok10_base = self.anchor_comp_w[10][1][:, p_idx]
            for w, wt in zip(WINDOWS_MS, wts):
                cw, okw = self.anchor_comp_w[w]
                cw_p = cw[:, p_idx] / float(w)
                ok_p = okw[:, p_idx]
                num += np.where(ok_p, wt * cw_p, 0.0)
                den += np.where(ok_p, wt, 0.0)
            mom = np.where(ok10_base & (den > 0), num / np.where(den > 0, den, 1.0), -np.inf)
        else:
            raise ValueError(f"未知 leader_mode: {leader_mode}")

        leader_pos = np.argmax(mom, axis=1)
        has_leader = np.isfinite(mom).any(axis=1) & (np.max(mom, axis=1) > -np.inf)
        rows = np.arange(self.n_days)
        safe_pos = np.where(has_leader, leader_pos, 0)
        chosen_global_j = np.array(p_idx, dtype=int)[safe_pos]
        gate = has_leader & self.anchor_pos3[rows, chosen_global_j]
        return has_leader, leader_pos, gate


# ---------------------------------------------------------------- 五分钟终审加速缓存 --

class FastMinuteFinalReviewer:
    """对日线入围集合执行统一对标 leader 的尾盘 24 根五分钟上涨共振 + V4.5 毒流折扣终审。"""

    def __init__(self, mbp: MinuteBarProvider, n_bars: int = 24):
        self.mbp = mbp
        self.n_bars = n_bars
        self._span_cache: dict[tuple[str, str], pd.Series] = {}

    def get_span(self, code: str, day_str: str) -> pd.Series:
        key = (day_str, code)
        s = self._span_cache.get(key)
        if s is None:
            s = self.mbp.window_span(code, day_str, self.n_bars)
            self._span_cache[key] = s
        return s

    def apply_micro_toxic(
        self,
        codes: list[str],
        scores: np.ndarray,
        day_str: str,
        micro_alpha: float,
        st: dict,
    ) -> list[str]:
        if not codes or micro_alpha <= 0.0:
            return codes
        tox_vals = np.empty(len(codes), dtype=float)
        any_missing_ohlc = False
        for idx, c in enumerate(codes):
            status, tox = self.mbp.toxic_pullback_span(c, day_str, self.n_bars)
            if status == "no_close_bars":
                return codes
            if status == "missing_ohlc" or tox is None:
                any_missing_ohlc = True
            else:
                tox_vals[idx] = tox
        if any_missing_ohlc:
            st["minute_ohlc_fallback"] = st.get("minute_ohlc_fallback", 0) + 1
            return codes
        adj = scores * np.maximum(0.0, 1.0 - micro_alpha * tox_vals)
        order = sorted(range(len(codes)), key=lambda k: (-float(adj[k]), codes[k]))
        return [codes[k] for k in order]

    def rerank_candidates(
        self,
        daily_codes: list[str],
        daily_scores: np.ndarray,
        leader: str,
        date: pd.Timestamp,
        *,
        micro_alpha: float = 0.20,
        align_mode: str = "l7_contemp",
        fallback_top_n: int = 5,
        st: dict,
    ) -> list[str]:
        """将日线入围集合按 leader 尾盘 24bar 五分钟共振 + V4.5 毒流折扣重排。

        align_mode:
        - 'l7_contemp'（主规格，排除跨日陈旧 bar 混杂）：要求 leader 的 24bar 末根落在当日 date
          （否则计 minute_fallback_leader 并回退确定性日线基础序前 fallback_top_n 名）；仅将当日
          24bar 时间戳与 leader 完全对齐的入围概念纳入五分钟评分，其余缺当日五分钟数据的概念按
          L7 逐只剔除并计入 minute_excluded；对齐可评概念 < 2 时计 minute_fallback_sparse 并回退。
        - 'v45_strict'（原生 V3Backtester._final_ranking 字面对齐模式）：只要 window_span 非空即拼表，
          任一入围概念时间戳不齐导致整表 dropna 为空时触发 minute_fallback_sparse 回退前 5 名。
        """
        if not daily_codes:
            return []
        st["minute_layer_days"] = st.get("minute_layer_days", 0) + 1
        day_str = str(date.date())
        d_norm = date.normalize()

        fb_codes = daily_codes[:fallback_top_n]
        fb_scores = daily_scores[:fallback_top_n]

        lb = self.get_span(leader, day_str)
        if lb.empty:
            st["minute_fallback_leader"] = st.get("minute_fallback_leader", 0) + 1
            return self.apply_micro_toxic(fb_codes, fb_scores, day_str, micro_alpha, st)

        if align_mode == "l7_contemp":
            if lb.index[-1].normalize() != d_norm:
                st["minute_fallback_leader"] = st.get("minute_fallback_leader", 0) + 1
                return self.apply_micro_toxic(fb_codes, fb_scores, day_str, micro_alpha, st)
            lb_idx = lb.index
            cols = []
            col_series = {}
            for c in daily_codes:
                sb = self.get_span(c, day_str)
                if not sb.empty and sb.index.equals(lb_idx):
                    cols.append(c)
                    col_series[c] = sb
            st["minute_excluded"] = st.get("minute_excluded", 0) + (len(daily_codes) - len(cols))
            if len(cols) < 2:
                st["minute_fallback_sparse"] = st.get("minute_fallback_sparse", 0) + 1
                return self.apply_micro_toxic(fb_codes, fb_scores, day_str, micro_alpha, st)
            cbars = pd.DataFrame(col_series)
        elif align_mode == "v45_strict":
            cols = []
            col_series = {}
            for c in daily_codes:
                sb = self.get_span(c, day_str)
                if not sb.empty:
                    cols.append(c)
                    col_series[c] = sb
            st["minute_excluded"] = st.get("minute_excluded", 0) + (len(daily_codes) - len(cols))
            if len(cols) < 2:
                st["minute_fallback_sparse"] = st.get("minute_fallback_sparse", 0) + 1
                return self.apply_micro_toxic(fb_codes, fb_scores, day_str, micro_alpha, st)
            cbars = pd.DataFrame(col_series)
        else:
            raise ValueError(f"未知 align_mode: {align_mode}")

        out = minute_up_resonance(lb, cbars)
        if out.empty or len(out) < 1:
            st["minute_fallback_sparse"] = st.get("minute_fallback_sparse", 0) + 1
            return self.apply_micro_toxic(fb_codes, fb_scores, day_str, micro_alpha, st)

        m_codes = out["concept"].tolist()
        m_scores = out["score"].to_numpy(dtype=float)
        return self.apply_micro_toxic(m_codes, m_scores, day_str, micro_alpha, st)


# ---------------------------------------------------------------- 方案预计算与回测执行器 --

class VariantSignalTable:
    """对单个实验方案一次性预计算全样本逐日最终榜及新概念/非领先锚归因元数据，供多相位×三成本瞬时回放。"""

    def __init__(
        self,
        pre: MultiscaleDailyPrecomputer,
        reviewer: FastMinuteFinalReviewer,
        spec: dict,
        active_day_mask: np.ndarray,
    ):
        self.pre = pre
        self.spec = spec
        pool = POOLS[spec["pool"]]
        has_leader, leader_pos, gate = pre.select_leader_and_gate(pool, spec["leader_mode"])
        self.has_leader = has_leader
        self.leader_pos = leader_pos
        self.gate = gate
        self.pool = pool

        # 各锚日线合成得分矩阵
        anchor_mats = {
            a: pre.composite_anchor_concept_scores(
                a,
                spec["weight_scheme"],
                min_win=spec["min_win"],
                strict_all_windows=spec["strict_all_windows"],
                hl_mode=spec["hl_mode"],
            )
            for a in pool
        }

        self.day_rankings: dict[int, tuple[list[str], dict, dict]] = {}
        concepts_arr = np.array(pre.concepts, dtype=object)
        ok10_mat = pre.concept_win_ok[10]
        ok20_mat = pre.concept_win_ok[20]
        ok60_mat = pre.concept_win_ok[60]
        c_idx_map = {c: j for j, c in enumerate(pre.concepts)}

        is_union = spec["union_mode"] == "union"
        per_k = int(spec["per_anchor_k"])

        for i in np.flatnonzero(active_day_mask):
            if not (has_leader[i] and gate[i]):
                self.day_rankings[int(i)] = ([], {}, {"union_size": 0, "qual_anchors": 0})
                continue

            l_pos = int(leader_pos[i])
            leader = pool[l_pos]

            # leader 自身日线前 5 名与前 per_k 名（用于统计非领先锚贡献的分歧夺冠交易）
            l_row = anchor_mats[leader][i]
            l_valid = np.flatnonzero(np.isfinite(l_row))
            if len(l_valid) > 0:
                l_ord = sorted(l_valid, key=lambda idx_c: (-float(l_row[idx_c]), str(concepts_arr[idx_c])))
                leader_top5_set = {str(concepts_arr[idx_c]) for idx_c in l_ord[:5]}
                leader_topk_set = {str(concepts_arr[idx_c]) for idx_c in l_ord[:per_k]}
            else:
                leader_top5_set = set()
                leader_topk_set = set()

            if not is_union:
                # 单领先锚模式：仅从 leader 取前 per_k（默认 5）名
                qual_anchors = [leader]
                chosen_map: dict[str, float] = {}
                for idx_c in (l_ord[:per_k] if len(l_valid) > 0 else []):
                    chosen_map[str(concepts_arr[idx_c])] = float(l_row[idx_c])
            else:
                # 多锚并集模式：池内自身近 3 日复合 > 0 的合格锚各自推荐前 per_k 名取并集，
                # 确定性日线基础序按 max_a S_a(c) 降序、代码升序排列
                qual_anchors = [
                    a for a in pool if pre.anchor_pos3[i, pre.anchor_idx[a]]
                ]
                chosen_map = {}
                for a in qual_anchors:
                    row_a = anchor_mats[a][i]
                    v_idx = np.flatnonzero(np.isfinite(row_a))
                    if len(v_idx) == 0:
                        continue
                    ord_a = sorted(v_idx, key=lambda idx_c: (-float(row_a[idx_c]), str(concepts_arr[idx_c])))
                    for idx_c in ord_a[:per_k]:
                        code_c = str(concepts_arr[idx_c])
                        sc_c = float(row_a[idx_c])
                        if code_c not in chosen_map or sc_c > chosen_map[code_c]:
                            chosen_map[code_c] = sc_c

            if not chosen_map:
                self.day_rankings[int(i)] = (
                    [],
                    {},
                    {"union_size": 0, "qual_anchors": len(qual_anchors)},
                )
                continue

            sorted_daily = sorted(chosen_map.items(), key=lambda kv: (-kv[1], kv[0]))
            d_codes = [kv[0] for kv in sorted_daily]
            d_scores = np.array([kv[1] for kv in sorted_daily], dtype=float)

            day_st: dict[str, int] = {}
            final_codes = reviewer.rerank_candidates(
                d_codes,
                d_scores,
                leader,
                pre.cal[i],
                micro_alpha=spec["micro_alpha"],
                align_mode=spec["align_mode"],
                fallback_top_n=5,
                st=day_st,
            )

            lt60_in_union = any(not ok60_mat[i, c_idx_map[c]] for c in d_codes)
            lt20_in_union = any(not ok20_mat[i, c_idx_map[c]] for c in d_codes)
            lt10_in_union = any(not ok10_mat[i, c_idx_map[c]] for c in d_codes)
            top1_code = final_codes[0] if final_codes else None
            top1_j = c_idx_map[top1_code] if top1_code is not None else -1

            diag = {
                "union_size": len(d_codes),
                "qual_anchors": len(qual_anchors),
                "leader": leader,
                "top1": top1_code,
                "top1_not_in_leader_top5": bool(top1_code is not None and top1_code not in leader_top5_set),
                "top1_not_in_leader_topk": bool(top1_code is not None and top1_code not in leader_topk_set),
                "lt60_in_union": lt60_in_union,
                "lt20_in_union": lt20_in_union,
                "lt10_in_union": lt10_in_union,
                "top1_lt60": bool(top1_j >= 0 and not ok60_mat[i, top1_j]),
                "top1_lt20": bool(top1_j >= 0 and not ok20_mat[i, top1_j]),
                "top1_lt10": bool(top1_j >= 0 and not ok10_mat[i, top1_j]),
            }
            self.day_rankings[int(i)] = (final_codes, day_st, diag)


def replay_signal_table(
    sig_table: VariantSignalTable,
    close_np: np.ndarray,
    open_np: np.ndarray,
    col_map: dict[str, int],
    start: str,
    end: str,
    cost_bp: float,
    params: V3Params = V45_FROZEN_PARAMS,
) -> dict:
    """与 V3Backtester(exec_price='open', topk=3, min_hold=3, stop_loss=5%, cooldown=1) 逐日严格等价的执行层。"""
    cal = sig_table.pre.cal
    s = cal.searchsorted(pd.Timestamp(start))
    e = len(cal) if end is None else cal.searchsorted(pd.Timestamp(end), side="right")
    cost = cost_bp / 1e4

    nav = 1.0
    holding: str | None = None
    entry_px: float | None = None
    exec_i: int | None = None
    pending: dict | None = None
    entry_block_until = -10

    out: dict[pd.Timestamp, float] = {}
    hold_rows: list[dict] = []
    trades: list[dict] = []
    st = {
        "entries": 0,
        "switches": 0,
        "exits": 0,
        "stop_count": 0,
        "check_days": 0,
        "gate_fail_days": 0,
        "no_leader_days": 0,
        "flat_days": 0,
        "held_days": 0,
        "signal_days": 0,
        "minute_layer_days": 0,
        "minute_fallback_leader": 0,
        "minute_excluded": 0,
        "minute_fallback_sparse": 0,
        "minute_ohlc_fallback": 0,
    }
    diag_acc = {
        "active_gate_signal_days": 0,
        "union_size_sum": 0,
        "union_size_max": 0,
        "qual_anchors_sum": 0,
        "non_leader_top5_signal_days": 0,
        "non_leader_topk_signal_days": 0,
        "non_leader_top5_exec_trades": 0,
        "lt60_in_union_signal_days": 0,
        "lt20_in_union_signal_days": 0,
        "lt10_in_union_signal_days": 0,
        "lt60_top1_signal_days": 0,
        "lt20_top1_signal_days": 0,
        "lt10_top1_signal_days": 0,
        "lt60_exec_trades": 0,
        "lt20_exec_trades": 0,
        "lt10_exec_trades": 0,
    }

    def close_at(idx_i: int, code: str) -> float:
        v = close_np[idx_i, col_map[code]]
        return float(v) if pd.notna(v) else float("nan")

    def open_at(idx_i: int, code: str) -> float:
        v = open_np[idx_i, col_map[code]]
        return float(v) if pd.notna(v) else float("nan")

    def exec_pending(idx_i: int, date: pd.Timestamp) -> None:
        nonlocal nav, holding, entry_px, exec_i, pending, entry_block_until
        act = pending
        pending = None

        def overnight(code: str) -> None:
            nonlocal nav
            o, c_prev = open_at(idx_i, code), close_at(idx_i - 1, code)
            if math.isfinite(o) and math.isfinite(c_prev) and c_prev > 0:
                nav *= o / c_prev

        def entry_stop_base(code: str, fill_px: float) -> float:
            c_i = close_at(idx_i, code)
            return c_i if math.isfinite(c_i) else fill_px

        if act["type"] == "buy":
            px = open_at(idx_i, act["code"])
            if math.isfinite(px):
                nav *= 1.0 - cost
                trades.append({
                    "date": date, "type": "entry", "from": None,
                    "to": act["code"], "price": px, "nav": nav,
                    "non_leader_top5": act.get("non_leader_top5", False),
                    "lt60": act.get("lt60", False),
                })
                st["entries"] += 1
                if act.get("non_leader_top5"):
                    diag_acc["non_leader_top5_exec_trades"] += 1
                if act.get("lt60"):
                    diag_acc["lt60_exec_trades"] += 1
                if act.get("lt20"):
                    diag_acc["lt20_exec_trades"] += 1
                if act.get("lt10"):
                    diag_acc["lt10_exec_trades"] += 1
                holding = act["code"]
                entry_px = entry_stop_base(act["code"], px)
                exec_i = idx_i
        elif act["type"] == "switch":
            px_new = open_at(idx_i, act["to"])
            if math.isfinite(px_new):
                overnight(act["from"])
                nav *= (1.0 - cost) ** 2
                trades.append({
                    "date": date, "type": "switch", "from": act["from"],
                    "to": act["to"], "price": px_new, "nav": nav,
                    "non_leader_top5": act.get("non_leader_top5", False),
                    "lt60": act.get("lt60", False),
                })
                st["switches"] += 1
                if act.get("non_leader_top5"):
                    diag_acc["non_leader_top5_exec_trades"] += 1
                if act.get("lt60"):
                    diag_acc["lt60_exec_trades"] += 1
                if act.get("lt20"):
                    diag_acc["lt20_exec_trades"] += 1
                if act.get("lt10"):
                    diag_acc["lt10_exec_trades"] += 1
                holding = act["to"]
                entry_px = entry_stop_base(act["to"], px_new)
                exec_i = idx_i
        elif act["type"] == "sell":
            overnight(act["from"])
            px = open_at(idx_i, act["from"])
            nav *= 1.0 - cost
            if act["reason"] == "stop":
                st["stop_count"] += 1
                entry_block_until = idx_i + params.cooldown
            trades.append({
                "date": date,
                "type": "stop" if act["reason"] == "stop" else "exit",
                "from": act["from"], "to": None, "reason": act.get("reason"),
                "price": px, "nav": nav,
            })
            st["exits"] += 1
            holding, entry_px, exec_i = None, None, None

    def record_info(idx_i: int) -> None:
        if sig_table.has_leader[idx_i]:
            if not sig_table.gate[idx_i]:
                st["gate_fail_days"] += 1
        else:
            st["no_leader_days"] += 1

    def consume_day_signal(idx_i: int) -> tuple[list[str], dict]:
        codes, day_st, diag = sig_table.day_rankings[idx_i]
        for k_m, v_m in day_st.items():
            st[k_m] = st.get(k_m, 0) + v_m
        u_sz = diag.get("union_size", 0)
        if u_sz > 0:
            diag_acc["active_gate_signal_days"] += 1
            diag_acc["union_size_sum"] += u_sz
            if u_sz > diag_acc["union_size_max"]:
                diag_acc["union_size_max"] = u_sz
            diag_acc["qual_anchors_sum"] += diag.get("qual_anchors", 0)
            if diag.get("top1_not_in_leader_top5"):
                diag_acc["non_leader_top5_signal_days"] += 1
            if diag.get("top1_not_in_leader_topk"):
                diag_acc["non_leader_topk_signal_days"] += 1
            if diag.get("lt60_in_union"):
                diag_acc["lt60_in_union_signal_days"] += 1
            if diag.get("lt20_in_union"):
                diag_acc["lt20_in_union_signal_days"] += 1
            if diag.get("lt10_in_union"):
                diag_acc["lt10_in_union_signal_days"] += 1
            if diag.get("top1_lt60"):
                diag_acc["lt60_top1_signal_days"] += 1
            if diag.get("top1_lt20"):
                diag_acc["lt20_top1_signal_days"] += 1
            if diag.get("top1_lt10"):
                diag_acc["lt10_top1_signal_days"] += 1
        return codes, diag

    for i in range(s, e):
        date = cal[i]
        if pending is not None:
            exec_pending(i, date)
        if holding is not None and exec_i is not None and i >= exec_i:
            base = open_at(i, holding) if i == exec_i else close_at(i - 1, holding)
            c_i = close_at(i, holding)
            if math.isfinite(c_i) and math.isfinite(base) and base > 0:
                nav *= c_i / base
                st["held_days"] += 1

        if holding is not None:
            c_i = close_at(i, holding)
            do_rank = exec_i is not None and i - exec_i >= params.min_hold
            if entry_px is not None and math.isfinite(c_i) and c_i <= entry_px * (1.0 - params.stop_loss):
                pending = {"type": "sell", "from": holding, "reason": "stop", "signal_date": date}
            elif do_rank:
                st["check_days"] += 1
                record_info(i)
                st["signal_days"] += 1
                codes, diag = consume_day_signal(i)
                if not codes:
                    pending = {"type": "sell", "from": holding, "reason": "exit", "signal_date": date}
                else:
                    top = codes[: params.topk]
                    if holding not in top:
                        pending = {
                            "type": "switch",
                            "from": holding,
                            "to": top[0],
                            "signal_date": date,
                            "non_leader_top5": diag.get("top1_not_in_leader_top5", False),
                            "lt60": diag.get("top1_lt60", False),
                            "lt20": diag.get("top1_lt20", False),
                            "lt10": diag.get("top1_lt10", False),
                        }
        elif i > entry_block_until:
            record_info(i)
            st["signal_days"] += 1
            codes, diag = consume_day_signal(i)
            if codes:
                pending = {
                    "type": "buy",
                    "code": codes[0],
                    "non_leader_top5": diag.get("top1_not_in_leader_top5", False),
                    "lt60": diag.get("top1_lt60", False),
                    "lt20": diag.get("top1_lt20", False),
                    "lt10": diag.get("top1_lt10", False),
                }

        out[date] = nav
        hold_rows.append({"date": date, "holding": holding, "nav": nav})
        if holding is None:
            st["flat_days"] += 1

    st["position_changes"] = st["entries"] + st["switches"]
    curve = pd.Series(out, name="nav")
    curve.index.name = "date"
    return {
        "nav_curve": curve,
        "holdings": pd.DataFrame(hold_rows).set_index("date"),
        "trades": pd.DataFrame(trades),
        "stats": st,
        "diag": diag_acc,
        "params": params.with_(cost_bp=cost_bp),
    }


# ---------------------------------------------------------------- 绩效统计辅助 --

def compute_closed_trade_win_rate(base_out: dict) -> tuple[float, int]:
    trades = base_out["trades"]
    if trades is None or trades.empty:
        return float("nan"), 0
    nav_curve: pd.Series = base_out["nav_curve"]
    wins = 0
    total = 0
    seg_start_nav: float | None = None

    for _, row in trades.iterrows():
        t_type = row["type"]
        dt = row["date"]
        prev_pos = nav_curve.index.get_loc(dt) - 1
        pre_trade_nav = float(nav_curve.iloc[prev_pos]) if prev_pos >= 0 else 1.0

        if t_type == "entry":
            seg_start_nav = pre_trade_nav
        elif t_type == "switch":
            cost = base_out["params"].cost_bp / 1e4
            exit_nav_old = float(row["nav"]) / (1.0 - cost) if cost < 1.0 else float(row["nav"])
            if seg_start_nav is not None and seg_start_nav > 0:
                total += 1
                if exit_nav_old / seg_start_nav - 1.0 > 0:
                    wins += 1
            seg_start_nav = exit_nav_old
        elif t_type in ("exit", "stop"):
            exit_nav = float(row["nav"])
            if seg_start_nav is not None and seg_start_nav > 0:
                total += 1
                if exit_nav / seg_start_nav - 1.0 > 0:
                    wins += 1
            seg_start_nav = None

    return (float(wins / total) if total > 0 else float("nan")), total


def summarize_nav(nav: pd.Series, bench_close: pd.Series) -> dict:
    sub_b = bench_close.loc[nav.index[0] : nav.index[-1]]
    b_nav = sub_b / float(sub_b.iloc[0])
    st = perf_stats(nav, b_nav)
    calmar = (
        float(st["annualized_return"] / abs(st["max_drawdown"]))
        if abs(st["max_drawdown"]) > 1e-9
        else 0.0
    )
    yr = yearly_returns(nav)
    y25 = yr.get("2025", float("nan"))
    y26 = yr.get("2026", float("nan"))
    min_y25_y26 = float(min(y25, y26)) if (math.isfinite(y25) and math.isfinite(y26)) else float("nan")
    return {
        "total_return": st["total_return"],
        "annualized_return": st["annualized_return"],
        "max_drawdown": st["max_drawdown"],
        "sharpe": st["sharpe"],
        "calmar": calmar,
        "ret_2025": y25,
        "ret_2026": y26,
        "min_y25_y26": min_y25_y26,
    }


def get_window_phases(cal: pd.DatetimeIndex, first_date: str, n_phases: int = 5) -> list[str]:
    pos = cal.searchsorted(pd.Timestamp(first_date))
    return [str(cal[pos + k].date()) for k in range(n_phases)]


# ---------------------------------------------------------------- 预注册实验方案矩阵 --

def build_experiment_specs() -> list[dict]:
    specs: list[dict] = []

    def add(
        vid: str,
        family: str,
        label: str,
        pool: str,
        union_mode: str,
        weight_scheme: str,
        per_anchor_k: int,
        *,
        min_win: int = 5,
        strict_all_windows: bool = False,
        hl_mode: str = "prop",
        leader_mode: str = "mom10",
        micro_alpha: float = 0.20,
        align_mode: str = "l7_contemp",
    ) -> None:
        specs.append({
            "variant": vid,
            "family": family,
            "label": label,
            "pool": pool,
            "union_mode": union_mode,
            "weight_scheme": weight_scheme,
            "per_anchor_k": per_anchor_k,
            "min_win": min_win,
            "strict_all_windows": strict_all_windows,
            "hl_mode": hl_mode,
            "leader_mode": leader_mode,
            "micro_alpha": micro_alpha,
            "align_mode": align_mode,
        })

    # 0. 官方 V4.5 对照组（v45_strict 与原生 V3Backtester 逐点误差 < 1e-12）与同覆盖当日对齐对照
    add("CTRL_D3_V45", "0_CONTROL", "现行生产主轨D3(V4.5基准)", "P3", "single", "W_BASE10", 5, min_win=10, align_mode="v45_strict")
    add("CTRL_D2_V45", "0_CONTROL", "现行并行轨D2(V4.5基准)", "D2", "single", "W_BASE10", 5, min_win=10, align_mode="v45_strict")
    add("CTRL_P4_SINGLE_V45", "0_CONTROL", "四风格池P4单领先锚10日(V4.5)", "P4", "single", "W_BASE10", 5, min_win=10, align_mode="v45_strict")
    add("CTRL_P3_CONTEMP_V45", "0_CONTROL_CONTEMP", "P3单领先锚10日(当日对齐同覆盖对照)", "P3", "single", "W_BASE10", 5, min_win=10, align_mode="l7_contemp")
    add("CTRL_P4_CONTEMP_V45", "0_CONTROL_CONTEMP", "P4单领先锚10日(当日对齐同覆盖对照)", "P4", "single", "W_BASE10", 5, min_win=10, align_mode="l7_contemp")

    for pool in ("P4", "P3"):
        # 1. 纯轴 1（固定单领先锚 Top5，仅将 10 日单周期替换为多周期自适应加权）
        for ws in ("W_FAST", "W_EQUAL", "W_SLOW"):
            add(
                f"{pool}_SINGLE_{ws}",
                f"1_SINGLE_MS_{pool}",
                f"{pool}单领先锚多周期({ws},top5)",
                pool,
                "single",
                ws,
                5,
            )

        # 2. 纯轴 2（固定 10 日单周期 W_BASE10，开启多锚并集预选 + leader 五分钟终审）
        for k in (2, 3, 5, 8):
            add(
                f"{pool}_UNION_BASE10_K{k}",
                f"2_UNION_10D_{pool}",
                f"{pool}多锚并集纯10日(k={k})",
                pool,
                "union",
                "W_BASE10",
                k,
                min_win=10,
            )

        # 3. 主架构联合网格：多周期自适应加权 × 多锚并集 + leader 五分钟 V4.5 终审
        # 3a) 预注册中心权重 W_FAST × per_anchor_k in [2, 3(预注册中心), 5, 8]
        for k in (2, 3, 5, 8):
            tag_center = "★预注册中心" if (ws_ := "W_FAST") == "W_FAST" and k == 3 else ""
            add(
                f"{pool}_MS_UNION_W_FAST_K{k}",
                f"3_MS_UNION_{pool}",
                f"{pool}多锚多周期(W_FAST,k={k}){tag_center}",
                pool,
                "union",
                "W_FAST",
                k,
            )
        # 3b) 邻域与边缘探针权重 W_EQUAL / W_SLOW × per_anchor_k in [2, 3, 5]
        for ws in ("W_EQUAL", "W_SLOW"):
            for k in (2, 3, 5):
                add(
                    f"{pool}_MS_UNION_{ws}_K{k}",
                    f"3_MS_UNION_{pool}",
                    f"{pool}多锚多周期({ws},k={k})",
                    pool,
                    "union",
                    ws,
                    k,
                )

        # 4. 围绕预注册中心 (W_FAST, k=3) 的五项正交机制消融
        add(
            f"{pool}_ABL_FAST_K3_MINWIN10",
            f"4_ABLATION_{pool}",
            f"{pool}消融:固定10日起跳(min_win=10)",
            pool,
            "union",
            "W_FAST",
            3,
            min_win=10,
        )
        add(
            f"{pool}_ABL_FAST_K3_STRICT60",
            f"4_ABLATION_{pool}",
            f"{pool}消融:硬要求满60日(禁用方案A重归一)",
            pool,
            "union",
            "W_FAST",
            3,
            min_win=60,
            strict_all_windows=True,
        )
        add(
            f"{pool}_ABL_FAST_K3_HL_FIXED",
            f"4_ABLATION_{pool}",
            f"{pool}消融:半衰期不随窗口缩放(固定5/3/2)",
            pool,
            "union",
            "W_FAST",
            3,
            hl_mode="fixed",
        )
        add(
            f"{pool}_ABL_FAST_K3_LEADER_MS",
            f"4_ABLATION_{pool}",
            f"{pool}消融:领先指数改用多周期复合动量选出",
            pool,
            "union",
            "W_FAST",
            3,
            leader_mode="multiscale_fast",
        )
        add(
            f"{pool}_ABL_FAST_K3_NOMICRO",
            f"4_ABLATION_{pool}",
            f"{pool}消融:关闭V4.5尾盘毒流折扣(alpha=0)",
            pool,
            "union",
            "W_FAST",
            3,
            micro_alpha=0.0,
        )
        add(
            f"{pool}_ABL_FAST_K3_V45STRICT",
            f"4_ABLATION_{pool}",
            f"{pool}消融:V4.5字面全列dropna拼表模式",
            pool,
            "union",
            "W_FAST",
            3,
            align_mode="v45_strict",
        )

    return specs


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    close_all, open_all, concepts, mbp = load_market_data()
    cal = close_all.index
    latest_date = str(cal[-1].date())
    print(f"[calendar] 最新缓存交易日 = {latest_date}")

    windows = {
        "MWIN": (get_window_phases(cal, "2025-09-22", 5), "2026-09-18"),
        "FULL": (get_window_phases(cal, "2025-01-02", 5), "2026-09-18"),
        "OOS": (["2026-09-29"], latest_date),
        "OOS_5PH": (get_window_phases(cal, "2026-09-29", 5), latest_date),
    }

    # 标记所有回测窗口覆盖到的交易日下标（从 2025-01-02 至 latest_date）
    s_earliest = cal.searchsorted(pd.Timestamp("2025-01-02"))
    active_mask = np.zeros(len(cal), dtype=bool)
    active_mask[s_earliest:] = True

    pre = MultiscaleDailyPrecomputer(close_all, concepts)
    reviewer = FastMinuteFinalReviewer(mbp, n_bars=24)
    specs = build_experiment_specs()

    close_np = close_all.to_numpy(dtype=float)
    open_np = open_all.to_numpy(dtype=float)
    col_map = {c: j for j, c in enumerate(close_all.columns)}
    bench_close = close_all["883957.TI"]

    t_sig = time.perf_counter()
    sig_tables: dict[str, VariantSignalTable] = {}
    for sp in specs:
        sig_tables[sp["variant"]] = VariantSignalTable(pre, reviewer, sp, active_mask)
    print(f"[signals] {len(specs)} 组方案逐日最终榜预计算完成，耗时 {time.perf_counter() - t_sig:.2f}s")

    # --- 0. 官方 V4.5 对照锚与原生 V3Backtester 逐点零误差断言 ---
    print("\n=== 0. V4.5 基准校验锚与原生引擎等价性验证 ===")
    for ctrl_id, pool_key, exp_mwin, exp_oos in (
        ("CTRL_D3_V45", "P3", 1.0096, -0.1437),
        ("CTRL_D2_V45", "D2", 0.7660, -0.1669),
    ):
        bt_native = V3Backtester(
            close_all,
            concepts,
            broad_codes=POOLS[pool_key],
            params=V45_FROZEN_PARAMS,
            minute_bars_provider=mbp,
            open_all=open_all,
        )
        mwin_phases, mwin_end = windows["MWIN"]
        out_nat_p0 = bt_native.run(mwin_phases[0], mwin_end)
        m_rets = []
        for idx_p, ph in enumerate(mwin_phases):
            out_rep = replay_signal_table(sig_tables[ctrl_id], close_np, open_np, col_map, ph, mwin_end, 10.0)
            if idx_p == 0:
                max_diff = float((out_rep["nav_curve"] - out_nat_p0["nav_curve"]).abs().max())
                assert max_diff < 1e-12, f"{ctrl_id} 与原生 V3Backtester 偏离：{max_diff}"
            m_rets.append(float(out_rep["nav_curve"].iloc[-1] / out_rep["nav_curve"].iloc[0] - 1.0))
        med_m = float(np.median(m_rets))
        out_oos = replay_signal_table(sig_tables[ctrl_id], close_np, open_np, col_map, "2026-09-29", latest_date, 10.0)
        out_oos_nat = bt_native.run("2026-09-29", latest_date)
        assert float((out_oos["nav_curve"] - out_oos_nat["nav_curve"]).abs().max()) < 1e-12
        ret_oos = float(out_oos["nav_curve"].iloc[-1] / out_oos["nav_curve"].iloc[0] - 1.0)
        print(f"  {ctrl_id}: MWIN 10bp 5相位中位 = {med_m:+.4%} (参考 {exp_mwin:+.2%}) | OOS 10bp = {ret_oos:+.4%} (参考 {exp_oos:+.2%})")
        assert abs(med_m - exp_mwin) <= 0.0005, f"{ctrl_id} MWIN 偏离超限：{med_m:+.4%}"
        assert abs(ret_oos - exp_oos) <= 0.0005, f"{ctrl_id} OOS 偏离超限：{ret_oos:+.4%}"
    print("✓ CTRL_D3_V45 (+100.96% / -14.37%) 与 CTRL_D2_V45 (+76.60% / -16.69%) 逐日误差 < 1e-12 校验通过！")

    # --- 1. 全矩阵回放（49 组方案 × 4 窗口 × 3 成本 = 2,352 次回放）---
    t_rep = time.perf_counter()
    detail_rows: list[dict] = []
    diag_rows: list[dict] = []

    # 先缓存现行生产主轨 CTRL_D3_V45 在各 (window, cost, phase) 的绩效，作为全表统一主比较基准；
    # 同时缓存同池单锚对照（P3->CTRL_D3_V45, P4->CTRL_P4_SINGLE_V45, D2->CTRL_D2_V45）用于剥离机制净贡献
    ctrl_perf_cache: dict[tuple[str, str, float, str], dict] = {}
    for cid in ("CTRL_D3_V45", "CTRL_D2_V45", "CTRL_P4_SINGLE_V45", "CTRL_P3_CONTEMP_V45", "CTRL_P4_CONTEMP_V45"):
        for win_name, (phases, win_end) in windows.items():
            for cost in (0.0, 10.0, 30.0):
                for ph in phases:
                    o_c = replay_signal_table(sig_tables[cid], close_np, open_np, col_map, ph, win_end, cost)
                    ctrl_perf_cache[(cid, win_name, cost, ph)] = summarize_nav(o_c["nav_curve"], bench_close)

    for sp in specs:
        vid = sp["variant"]
        st_tbl = sig_tables[vid]
        same_pool_ctrl = (
            "CTRL_D3_V45" if sp["pool"] == "P3"
            else ("CTRL_P4_SINGLE_V45" if sp["pool"] == "P4" else "CTRL_D2_V45")
        )

        for win_name, (phases, win_end) in windows.items():
            center_ph = phases[len(phases) // 2]
            for cost in (0.0, 10.0, 30.0):
                for ph in phases:
                    out_v = replay_signal_table(st_tbl, close_np, open_np, col_map, ph, win_end, cost)
                    perf = summarize_nav(out_v["nav_curve"], bench_close)
                    base_d3 = ctrl_perf_cache[("CTRL_D3_V45", win_name, cost, ph)]
                    base_pool = ctrl_perf_cache[(same_pool_ctrl, win_name, cost, ph)]
                    wr, n_closed = compute_closed_trade_win_rate(out_v)
                    st = out_v["stats"]
                    dg = out_v["diag"]
                    act_days = max(dg["active_gate_signal_days"], 1)

                    detail_rows.append({
                        "variant": vid,
                        "family": sp["family"],
                        "label": sp["label"],
                        "pool": sp["pool"],
                        "union_mode": sp["union_mode"],
                        "weight_scheme": sp["weight_scheme"],
                        "per_anchor_k": sp["per_anchor_k"],
                        "min_win": sp["min_win"],
                        "hl_mode": sp["hl_mode"],
                        "leader_mode": sp["leader_mode"],
                        "micro_alpha": sp["micro_alpha"],
                        "align_mode": sp["align_mode"],
                        "window": win_name,
                        "cost_bp": int(cost),
                        "phase_start": ph,
                        "window_end": win_end,
                        "total_return": perf["total_return"],
                        "annualized_return": perf["annualized_return"],
                        "max_drawdown": perf["max_drawdown"],
                        "sharpe": perf["sharpe"],
                        "calmar": perf["calmar"],
                        "ret_2025": perf["ret_2025"],
                        "ret_2026": perf["ret_2026"],
                        "min_y25_y26": perf["min_y25_y26"],
                        "delta_ret_vs_d3_v45": perf["total_return"] - base_d3["total_return"],
                        "delta_dd_vs_d3_v45": perf["max_drawdown"] - base_d3["max_drawdown"],
                        "delta_ret_vs_pool_single": perf["total_return"] - base_pool["total_return"],
                        "delta_dd_vs_pool_single": perf["max_drawdown"] - base_pool["max_drawdown"],
                        "win_rate": wr,
                        "closed_trades": n_closed,
                        "position_changes": st["position_changes"],
                        "stop_count": st["stop_count"],
                        "minute_layer_days": st["minute_layer_days"],
                        "minute_fallback_leader": st["minute_fallback_leader"],
                        "minute_excluded": st["minute_excluded"],
                        "minute_fallback_sparse": st["minute_fallback_sparse"],
                        "minute_ohlc_fallback": st["minute_ohlc_fallback"],
                        "union_size_mean": dg["union_size_sum"] / act_days,
                        "non_leader_top5_exec_trades": dg["non_leader_top5_exec_trades"],
                        "lt60_exec_trades": dg["lt60_exec_trades"],
                    })

                    if int(cost) == 10 and ph == center_ph and win_name in ("MWIN", "FULL", "OOS"):
                        diag_rows.append({
                            "variant": vid,
                            "family": sp["family"],
                            "label": sp["label"],
                            "pool": sp["pool"],
                            "union_mode": sp["union_mode"],
                            "weight_scheme": sp["weight_scheme"],
                            "per_anchor_k": sp["per_anchor_k"],
                            "window": win_name,
                            "center_phase": ph,
                            "active_gate_signal_days": dg["active_gate_signal_days"],
                            "qual_anchors_mean": dg["qual_anchors_sum"] / act_days,
                            "union_size_mean": dg["union_size_sum"] / act_days,
                            "union_size_max": dg["union_size_max"],
                            "non_leader_top5_signal_days": dg["non_leader_top5_signal_days"],
                            "non_leader_topk_signal_days": dg["non_leader_topk_signal_days"],
                            "non_leader_top5_exec_trades": dg["non_leader_top5_exec_trades"],
                            "lt60_in_union_signal_days": dg["lt60_in_union_signal_days"],
                            "lt20_in_union_signal_days": dg["lt20_in_union_signal_days"],
                            "lt10_in_union_signal_days": dg["lt10_in_union_signal_days"],
                            "lt60_top1_signal_days": dg["lt60_top1_signal_days"],
                            "lt20_top1_signal_days": dg["lt20_top1_signal_days"],
                            "lt10_top1_signal_days": dg["lt10_top1_signal_days"],
                            "lt60_exec_trades": dg["lt60_exec_trades"],
                            "lt20_exec_trades": dg["lt20_exec_trades"],
                            "lt10_exec_trades": dg["lt10_exec_trades"],
                            "total_position_changes": st["position_changes"],
                        })

    print(f"[replay] 全矩阵 {len(detail_rows)} 次回放完成，耗时 {time.perf_counter() - t_rep:.2f}s")

    detail_df = pd.DataFrame(detail_rows)
    detail_df.to_csv(OUT_DIR / "phase_details.csv", index=False)

    diag_df = pd.DataFrame(diag_rows)
    diag_df.to_csv(OUT_DIR / "new_concept_and_divergence_diagnostics.csv", index=False)

    # --- 2. 聚合多相位中位数汇总表 ---
    summary_rows: list[dict] = []
    g_cols = [
        "variant", "family", "label", "pool", "union_mode", "weight_scheme",
        "per_anchor_k", "min_win", "hl_mode", "leader_mode", "micro_alpha",
        "align_mode", "window", "cost_bp",
    ]
    for keys, g in detail_df.groupby(g_cols, sort=False):
        (
            vid, fam, label, pool, umode, ws, pk, mwin_req,
            hlm, ldm, malpha, amode, win_name, cost_bp,
        ) = keys
        pos_d3 = int((g["delta_ret_vs_d3_v45"] > 1e-9).sum())
        pos_pool = int((g["delta_ret_vs_pool_single"] > 1e-9).sum())
        summary_rows.append({
            "variant": vid,
            "family": fam,
            "label": label,
            "pool": pool,
            "union_mode": umode,
            "weight_scheme": ws,
            "per_anchor_k": pk,
            "min_win": mwin_req,
            "hl_mode": hlm,
            "leader_mode": ldm,
            "micro_alpha": malpha,
            "align_mode": amode,
            "window": win_name,
            "cost_bp": cost_bp,
            "n_phases": len(g),
            "med_total_return": float(g["total_return"].median()),
            "med_annualized_return": float(g["annualized_return"].median()),
            "med_max_drawdown": float(g["max_drawdown"].median()),
            "med_sharpe": float(g["sharpe"].median()),
            "med_calmar": float(g["calmar"].median()),
            "med_ret_2025": float(g["ret_2025"].median()),
            "med_ret_2026": float(g["ret_2026"].median()),
            "med_min_y25_y26": float(g["min_y25_y26"].median()),
            "med_delta_ret_vs_d3_v45": float(g["delta_ret_vs_d3_v45"].median()),
            "med_delta_dd_vs_d3_v45": float(g["delta_dd_vs_d3_v45"].median()),
            "win_phases_vs_d3_v45": f"{pos_d3}/{len(g)}",
            "med_delta_ret_vs_pool_single": float(g["delta_ret_vs_pool_single"].median()),
            "med_delta_dd_vs_pool_single": float(g["delta_dd_vs_pool_single"].median()),
            "win_phases_vs_pool_single": f"{pos_pool}/{len(g)}",
            "med_win_rate": float(g["win_rate"].median()),
            "med_closed_trades": float(g["closed_trades"].median()),
            "med_position_changes": float(g["position_changes"].median()),
            "med_stop_count": float(g["stop_count"].median()),
            "med_minute_layer_days": float(g["minute_layer_days"].median()),
            "med_minute_fallback_leader": float(g["minute_fallback_leader"].median()),
            "med_minute_excluded": float(g["minute_excluded"].median()),
            "med_minute_fallback_sparse": float(g["minute_fallback_sparse"].median()),
            "med_minute_ohlc_fallback": float(g["minute_ohlc_fallback"].median()),
            "med_union_size": float(g["union_size_mean"].median()),
            "med_non_leader_exec_trades": float(g["non_leader_top5_exec_trades"].median()),
            "med_lt60_exec_trades": float(g["lt60_exec_trades"].median()),
        })

    summary_df = pd.DataFrame(summary_rows)
    summary_df.to_csv(OUT_DIR / "paired_summary.csv", index=False)

    # --- 3. 10bp 主决策口径全窗口（MWIN / FULL / OOS / OOS_5PH）横评矩阵 ---
    s10 = summary_df[summary_df["cost_bp"] == 10].copy()
    mat_rows = []
    for sp in specs:
        vid = sp["variant"]
        row_d = {
            "variant": vid,
            "family": sp["family"],
            "label": sp["label"],
            "pool": sp["pool"],
            "union_mode": sp["union_mode"],
            "weight_scheme": sp["weight_scheme"],
            "per_anchor_k": sp["per_anchor_k"],
        }
        for wn in ("MWIN", "FULL", "OOS", "OOS_5PH"):
            sub = s10[(s10["variant"] == vid) & (s10["window"] == wn)]
            if sub.empty:
                continue
            r0 = sub.iloc[0]
            row_d[f"{wn}_ret"] = r0["med_total_return"]
            row_d[f"{wn}_dd"] = r0["med_max_drawdown"]
            row_d[f"{wn}_calmar"] = r0["med_calmar"]
            row_d[f"{wn}_wr"] = r0["med_win_rate"]
            row_d[f"{wn}_dret_d3"] = r0["med_delta_ret_vs_d3_v45"]
            row_d[f"{wn}_ddd_d3"] = r0["med_delta_dd_vs_d3_v45"]
            row_d[f"{wn}_wph_d3"] = r0["win_phases_vs_d3_v45"]
            row_d[f"{wn}_dret_pool"] = r0["med_delta_ret_vs_pool_single"]
            row_d[f"{wn}_wph_pool"] = r0["win_phases_vs_pool_single"]
            row_d[f"{wn}_excl"] = r0["med_minute_excluded"]
            row_d[f"{wn}_fbL"] = r0["med_minute_fallback_leader"]
            row_d[f"{wn}_fbS"] = r0["med_minute_fallback_sparse"]
            row_d[f"{wn}_fbOHLC"] = r0["med_minute_ohlc_fallback"]
            if wn == "FULL":
                row_d["FULL_min_yr"] = r0["med_min_y25_y26"]
            if wn == "MWIN":
                row_d["MWIN_union_sz"] = r0["med_union_size"]
                row_d["MWIN_nonlead_tr"] = r0["med_non_leader_exec_trades"]
                row_d["MWIN_lt60_tr"] = r0["med_lt60_exec_trades"]

        # 预注册晋级硬门槛检验（相对生产主轨 CTRL_D3_V45：MWIN +2pp、>=4/5 相位、回撤劣化<=1pp、FULL 劣化<=10pp、OOS >= 0）
        if vid.startswith("CTRL_"):
            row_d["pass_vs_d3_v45"] = False
        else:
            mwin_ok = (
                row_d["MWIN_dret_d3"] >= 0.02
                and row_d["MWIN_ddd_d3"] >= -0.01
                and int(str(row_d["MWIN_wph_d3"]).split("/")[0]) >= 4
            )
            full_ok = row_d["FULL_dret_d3"] >= -0.10
            oos_ok = row_d["OOS_dret_d3"] >= -1e-9
            row_d["pass_vs_d3_v45"] = bool(mwin_ok and full_ok and oos_ok)
        mat_rows.append(row_d)

    mat_df = pd.DataFrame(mat_rows)
    mat_df.to_csv(OUT_DIR / "selection_matrix_10bp.csv", index=False)

    print("\n=== 1. 10bp 全矩阵横评表（相对生产主轨 CTRL_D3_V45 与同池单锚对照）===")
    cols_print = [
        "variant",
        "MWIN_ret", "MWIN_dd", "MWIN_dret_d3", "MWIN_ddd_d3", "MWIN_wph_d3", "MWIN_dret_pool",
        "FULL_ret", "FULL_dret_d3",
        "OOS_ret", "OOS_dret_d3",
        "MWIN_union_sz", "MWIN_nonlead_tr", "MWIN_lt60_tr",
        "pass_vs_d3_v45",
    ]
    print(mat_df[cols_print].to_string(index=False, float_format=lambda v: f"{v:+.4f}"))

    print("\n=== 2. 新启动概念（<60/<20/<10日）覆盖与非领先锚分歧夺冠诊断表（MWIN & FULL 中心相位，10bp）===")
    d_show = diag_df[diag_df["window"].isin(["MWIN", "OOS"])][
        [
            "variant", "window", "active_gate_signal_days", "qual_anchors_mean",
            "union_size_mean", "union_size_max",
            "non_leader_top5_signal_days", "non_leader_top5_exec_trades",
            "lt60_in_union_signal_days", "lt60_top1_signal_days", "lt60_exec_trades",
            "lt20_in_union_signal_days", "lt10_in_union_signal_days",
        ]
    ]
    print(d_show.to_string(index=False, float_format=lambda v: f"{v:.2f}"))

    audit = {
        "latest_cached_date": latest_date,
        "n_variants": len(specs),
        "n_total_replays": len(detail_rows),
        "passing_variants_vs_d3_v45": list(mat_df[mat_df["pass_vs_d3_v45"]]["variant"]),
        "preregistered_centers": ["P4_MS_UNION_W_FAST_K3", "P3_MS_UNION_W_FAST_K3"],
    }
    (OUT_DIR / "eval_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[OK] 全部实验数据表已落盘至 {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
