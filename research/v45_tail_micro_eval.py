"""V4.5 尾盘五分钟微结构重排与“防拉尾盘/防冲高跳水”五相位配平对比实验。

运行环境：
    /home/zxh/miniconda3/envs/resonance/bin/python research/v45_tail_micro_eval.py

硬约束（遵守 AGENTS.md 与 docs/research/experiment-playbook.md）：
1. 仅依赖 resonance/ 稳定层与本地缓存 parquet，严禁任何外网请求；
2. 入口强制调用 config.assert_no_retired 拦截 700050.TI / 932000.CSI；
3. 先校验 D3 MWIN（2025-09-22 起 5 相位至 2026-09-18，10bp，T+1 开盘）5 相位中位
   基准 == +85.38%（容差 <= 0.05pp），并与原生 V3Backtester 逐日对齐误差 < 1e-12；
4. 对比三组五分钟重排修正家族（T1 冲高回落毒流、T2 急拉尾盘偷袭、T3 联合折扣及含/不含
   帕金森极值波动率安全垫对照），覆盖 {0, 10, 30}bp 与 MWIN / FULL / OOS 窗口；
5. 2025-09-25 及以前 close-only（仅含收盘价、缺开高低价）时，按定律七（L7）原样返回
   原候选榜并精确累加 minute_ohlc_fallback 计数。
"""
from __future__ import annotations

import bisect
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
from resonance.v3 import MinuteBarProvider, V3Backtester, V3Params, yearly_returns  # noqa: E402

OUT_DIR = config.OUTPUTS_DIR / "v45_micro_eval"

TRACK_POOLS = {
    "D3": list(config.V43_ANCHOR_POOL),   # 399001.SZ, 399303.SZ, 000688.SH
    "D2": ["399001.SZ", "000852.SH"],     # 399001.SZ, 000852.SH
}

BASE_PARAMS = V3Params(
    topk=3,
    daily_top=5,
    min_hold=3,
    hl_source="leader",
    cost_bp=10.0,
    exec_price="open",
)


# ---------------------------------------------------------------- 五分钟微结构特征库 --

class MinuteOHLCFeatureStore:
    """基于预计算有效行下标二分检索的 O(log N) 零前视 5min OHLC 微结构特征库。

    严格区分两类缺失以保证定律七（L7）计数无混杂：
    - status == 'no_close_bars'：截至当日收盘不足 n_bars 根 5min 收盘序列（如 2025-09-22 前）；
    - status == 'missing_ohlc'：已有 n_bars 根 5min 收盘序列，但 open/high/low 含 NaN 或
      极值非法（如 2025-09-22 至 2025-09-25 历史 close-only 边界），触发 minute_ohlc_fallback。
    """

    def __init__(
        self,
        open_w: pd.DataFrame,
        high_w: pd.DataFrame,
        low_w: pd.DataFrame,
        close_w: pd.DataFrame,
    ):
        self.ts_index = close_w.index
        self.col_map = {c: j for j, c in enumerate(close_w.columns)}
        self.o_np = open_w.to_numpy(dtype=float)
        self.h_np = high_w.to_numpy(dtype=float)
        self.l_np = low_w.to_numpy(dtype=float)
        self.c_np = close_w.to_numpy(dtype=float)

        day_strs = [str(ts.date()) for ts in self.ts_index]
        self._unique_days: list[str] = []
        self._day_end_rows: list[int] = []
        for r_idx, ds in enumerate(day_strs):
            if not self._unique_days or self._unique_days[-1] != ds:
                self._unique_days.append(ds)
                self._day_end_rows.append(r_idx + 1)
            else:
                self._day_end_rows[-1] = r_idx + 1

        self._valid_rows = [
            np.flatnonzero(np.isfinite(self.c_np[:, j]))
            for j in range(self.c_np.shape[1])
        ]
        self._cache: dict[tuple[str, str, int], tuple[str, dict | None]] = {}

    def last_n_rows(self, code: str, end_day, n_bars: int) -> tuple[int, np.ndarray] | None:
        j = self.col_map.get(code)
        if j is None:
            return None
        day_str = str(pd.Timestamp(end_day).date())
        d_pos = bisect.bisect_right(self._unique_days, day_str) - 1
        if d_pos < 0:
            return None
        end_r = self._day_end_rows[d_pos]
        vrows = self._valid_rows[j]
        k = int(np.searchsorted(vrows, end_r, side="left"))
        if k < n_bars:
            return None
        return j, vrows[k - n_bars : k]

    def query_features(self, code: str, end_day, n_bars: int = 24) -> tuple[str, dict | None]:
        day_str = str(pd.Timestamp(end_day).date())
        key = (day_str, code, n_bars)
        if key in self._cache:
            return self._cache[key]

        res = self.last_n_rows(code, end_day, n_bars)
        if res is None:
            out = ("no_close_bars", None)
            self._cache[key] = out
            return out
        j, rows_idx = res

        o_arr = self.o_np[rows_idx, j]
        h_arr = self.h_np[rows_idx, j]
        l_arr = self.l_np[rows_idx, j]
        c_arr = self.c_np[rows_idx, j]

        if not (
            np.isfinite(o_arr).all()
            and np.isfinite(h_arr).all()
            and np.isfinite(l_arr).all()
            and np.isfinite(c_arr).all()
        ):
            out = ("missing_ohlc", None)
            self._cache[key] = out
            return out
        if (l_arr <= 0).any() or (h_arr < l_arr).any():
            out = ("missing_ohlc", None)
            self._cache[key] = out
            return out

        # 1) 帕金森极值波动率安全垫 safety_pad（折算单日 48 根 5min 等效极值波动率 vs 60bp 舒适线）
        log_hl_sq = np.log(h_arr / l_arr) ** 2
        sigma_p = float(np.sqrt((48.0 / (n_bars * 4.0 * math.log(2.0))) * np.sum(log_hl_sq)))
        safety_pad = float(min(1.0, sigma_p / 0.0060))

        # 2) 冲高跳水毒流项 toxic_pullback = d_tail * max(0, 1 - CHOP / 100)
        tr = np.empty(n_bars, dtype=float)
        tr[0] = h_arr[0] - l_arr[0]
        prev_c = c_arr[:-1]
        tr[1:] = np.maximum(h_arr[1:], prev_c) - np.minimum(l_arr[1:], prev_c)
        win_high = float(np.max(h_arr))
        win_low = float(np.min(l_arr))
        win_range = win_high - win_low
        if win_range <= 1e-8 or float(np.sum(tr)) <= win_range:
            chop = 50.0
            d_tail = 0.0
        else:
            chop = float(100.0 * math.log10(float(np.sum(tr)) / win_range) / math.log10(float(n_bars)))
            chop = float(np.clip(chop, 0.0, 100.0))
            d_tail = float(np.clip((win_high - c_arr[-1]) / win_range, 0.0, 1.0))
        toxic_pullback = float(d_tail * max(0.0, 1.0 - chop / 100.0))

        # 3) 急拉尾盘偷袭项 tail_rush（最后 6 根五分钟 14:30-15:00，即 c_arr[-7] -> c_arr[-1]）
        if n_bars >= 7 and c_arr[-7] > 0 and c_arr[0] > 0 and win_low > 0:
            r_last6 = float(max(0.0, c_arr[-1] / c_arr[-7] - 1.0))
            r_from_low = float(max(c_arr[-1] / win_low - 1.0, 1e-6))
            conc_tail = float(np.clip(r_last6 / r_from_low, 0.0, 1.0))
            # T2A: 阈值突刺集中度（最后 6 根涨幅 > 0.8% 时激活）
            tail_rush_conc = conc_tail if r_last6 > 0.0080 else 0.0
            # T2B: 连续尾盘末段急拉斜率偏离（末 6 根涨幅超出前 18 根每 6 根均速的正偏离，按 60bp 连续归一）
            r_prev18_pace = float(max(0.0, (c_arr[-7] / c_arr[0] - 1.0) / 3.0))
            excess_r6 = float(max(0.0, r_last6 - r_prev18_pace))
            tail_rush_slope = float(conc_tail * min(1.0, excess_r6 / 0.0060))
        else:
            r_last6 = 0.0
            conc_tail = 0.0
            tail_rush_conc = 0.0
            tail_rush_slope = 0.0

        feat = {
            "sigma_p": sigma_p,
            "safety_pad": safety_pad,
            "chop": chop,
            "d_tail": d_tail,
            "toxic_pullback": toxic_pullback,
            "r_last6": r_last6,
            "conc_tail": conc_tail,
            "tail_rush_conc": tail_rush_conc,
            "tail_rush_slope": tail_rush_slope,
        }
        out = ("ok", feat)
        self._cache[key] = out
        return out


class FastMinuteBarProvider(MinuteBarProvider):
    """与 MinuteBarProvider.window_span 逐点严格等价的 O(log N) 加速供给器。"""

    def __init__(self, minute_wide: pd.DataFrame, store: MinuteOHLCFeatureStore):
        super().__init__(minute_wide)
        self._store = store
        self._empty_s = pd.Series(dtype=float)

    def window_span(self, code: str, end_day, n: int) -> pd.Series:
        res = self._store.last_n_rows(code, end_day, n)
        if res is None:
            return self._empty_s
        j, rows_idx = res
        return pd.Series(
            self._store.c_np[rows_idx, j],
            index=self._store.ts_index[rows_idx],
            name=code,
        )


# ---------------------------------------------------------------- 数据加载 --

def load_market_data():
    """加载本地日线（截取 date >= '2024-10-01'）与五分钟缓存，强制校验无退役指数。"""
    t0 = time.perf_counter()
    bars = pd.read_parquet(config.CACHE_DIR / "daily_bars.parquet")
    bars = bars[bars["date"] >= "2024-10-01"].copy()
    catalog = pd.read_csv(config.DATA_DIR / "concept_catalog.csv")
    sym_set = set(bars["symbol"])
    concepts = [c for c in catalog["code"] if c in sym_set]

    for name, pool in TRACK_POOLS.items():
        config.assert_no_retired(pool, context=f"基准轨 {name}")
    config.assert_no_retired(concepts, context="概念指数池")
    config.assert_no_retired(["883957.TI"], context="全A对照")

    close_all = bars.pivot(index="date", columns="symbol", values="close").sort_index()
    close_all.index = pd.to_datetime(close_all.index)
    open_all = bars.pivot(index="date", columns="symbol", values="open").sort_index()
    open_all.index = pd.to_datetime(open_all.index)

    m5 = pd.read_parquet(config.CACHE_DIR / "minute5_bars.parquet")
    m5["datetime"] = pd.to_datetime(m5["datetime"])
    m5_close = m5.pivot(index="datetime", columns="symbol", values="close").sort_index()
    m5_open = m5.pivot(index="datetime", columns="symbol", values="open").sort_index()
    m5_high = m5.pivot(index="datetime", columns="symbol", values="high").sort_index()
    m5_low = m5.pivot(index="datetime", columns="symbol", values="low").sort_index()

    mbp_orig = MinuteBarProvider(m5_close)
    ohlc_prov = MinuteOHLCFeatureStore(m5_open, m5_high, m5_low, m5_close)
    mbp = FastMinuteBarProvider(m5_close, ohlc_prov)
    dt = time.perf_counter() - t0
    print(f"[load] 日线(>=2024-10-01) {close_all.shape} + 5min {m5_close.shape} 加载完成，耗时 {dt:.2f}s")
    return close_all, open_all, concepts, mbp, mbp_orig, ohlc_prov


# ---------------------------------------------------------------- 预计算轨道重放引擎 --

class PrecomputedTrackEngine:
    """对单条基准轨预计算 V3Signals 与逐日 _final_ranking，保证与 V3Backtester 零偏差。"""

    def __init__(
        self,
        close_all: pd.DataFrame,
        open_all: pd.DataFrame,
        concepts: list[str],
        pool: list[str],
        mbp: MinuteBarProvider,
        params: V3Params,
    ):
        self.bt = V3Backtester(
            close_all,
            concepts,
            broad_codes=pool,
            params=params,
            minute_bars_provider=mbp,
            open_all=open_all,
        )
        self.cal = close_all.index
        self.close_cols = {c: j for j, c in enumerate(close_all.columns)}
        self.close_np = close_all.to_numpy(dtype=float)
        self.open_np = open_all.to_numpy(dtype=float)
        self.open_cols = {c: j for j, c in enumerate(open_all.columns)}
        self._rank_cache: dict[int, tuple[tuple[str, ...], np.ndarray, pd.DataFrame, dict]] = {}

    def get_base_ranking(self, i: int, date) -> tuple[tuple[str, ...], np.ndarray, pd.DataFrame, dict]:
        if i not in self._rank_cache:
            tmp_st: dict = {}
            rk = self.bt._final_ranking(i, date, tmp_st)
            codes = tuple(rk["concept"].tolist()) if not rk.empty else ()
            scores = rk["score"].to_numpy(dtype=float) if not rk.empty else np.empty(0, dtype=float)
            self._rank_cache[i] = (codes, scores, rk, tmp_st)
        return self._rank_cache[i]

    def replay(
        self,
        start: str,
        end: str,
        cost_bp: float,
        micro_rerank_codes_fn=None,
    ) -> dict:
        p = self.bt.p.with_(cost_bp=cost_bp)
        cal = self.cal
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
        stops: list[dict] = []
        st = {
            "entries": 0, "switches": 0, "exits": 0, "stop_count": 0,
            "check_days": 0, "gate_fail_days": 0, "no_leader_days": 0,
            "flat_days": 0, "held_days": 0, "signal_days": 0,
            "minute_ohlc_fallback": 0,
            "leaders": {}, "half_lives": {},
        }
        close_np, close_cols = self.close_np, self.close_cols
        open_np, open_cols = self.open_np, self.open_cols

        def close_at(i: int, code: str) -> float:
            v = close_np[i, close_cols[code]]
            return float(v) if pd.notna(v) else float("nan")

        def open_at(i: int, code: str) -> float:
            if code not in open_cols:
                return float("nan")
            v = open_np[i, open_cols[code]]
            return float(v) if pd.notna(v) else float("nan")

        def exec_pending(i: int, date) -> None:
            nonlocal nav, holding, entry_px, exec_i, pending, entry_block_until
            act = pending
            pending = None

            def overnight(code: str) -> None:
                nonlocal nav
                o, c_prev = open_at(i, code), close_at(i - 1, code)
                if math.isfinite(o) and math.isfinite(c_prev) and c_prev > 0:
                    nav *= o / c_prev

            def entry_stop_base(code: str, fill_px: float) -> float:
                c_i = close_at(i, code)
                return c_i if math.isfinite(c_i) else fill_px

            if act["type"] == "buy":
                px = open_at(i, act["code"])
                if math.isfinite(px):
                    nav *= 1.0 - cost
                    trades.append({
                        "date": date, "type": "entry", "from": None,
                        "to": act["code"], "price": px, "nav": nav,
                    })
                    st["entries"] += 1
                    holding = act["code"]
                    entry_px = entry_stop_base(act["code"], px)
                    exec_i = i
            elif act["type"] == "switch":
                px_new = open_at(i, act["to"])
                if math.isfinite(px_new):
                    overnight(act["from"])
                    nav *= (1.0 - cost) ** 2
                    trades.append({
                        "date": date, "type": "switch", "from": act["from"],
                        "to": act["to"], "price": px_new, "nav": nav,
                    })
                    st["switches"] += 1
                    holding = act["to"]
                    entry_px = entry_stop_base(act["to"], px_new)
                    exec_i = i
            elif act["type"] == "sell":
                overnight(act["from"])
                px = open_at(i, act["from"])
                nav *= 1.0 - cost
                if act["reason"] == "stop":
                    st["stop_count"] += 1
                    stops.append({
                        "signal_date": act["signal_date"], "exec_date": date,
                        "code": act["from"], "price": px, "day_ret": float("nan"),
                    })
                    entry_block_until = i + p.cooldown
                trades.append({
                    "date": date,
                    "type": "stop" if act["reason"] == "stop" else "exit",
                    "from": act["from"], "to": None, "reason": act.get("reason"),
                    "price": px, "nav": nav,
                })
                st["exits"] += 1
                holding, entry_px, exec_i = None, None, None

        def record_info(i: int, date) -> None:
            sig = self.bt.sig
            if sig.has_leader[i]:
                st["leaders"][str(pd.Timestamp(date).date())] = self.bt.broad[sig.leader_idx[i]]
                st["half_lives"][str(pd.Timestamp(date).date())] = float(sig.hl[i])
                if not sig.gate[i]:
                    st["gate_fail_days"] += 1
            else:
                st["no_leader_days"] += 1

        def fetch_ordered_codes(i: int, date) -> tuple[str, ...]:
            codes, scores, _, rk_st = self.get_base_ranking(i, date)
            for k_m, v_m in rk_st.items():
                st[k_m] = st.get(k_m, 0) + v_m
            if micro_rerank_codes_fn is not None and len(codes) > 0:
                return micro_rerank_codes_fn(codes, scores, date, st)
            return codes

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
                do_rank = exec_i is not None and i - exec_i >= p.min_hold
                if entry_px is not None and math.isfinite(c_i) and c_i <= entry_px * (1.0 - p.stop_loss):
                    pending = {"type": "sell", "from": holding, "reason": "stop", "signal_date": date}
                elif do_rank:
                    st["check_days"] += 1
                    record_info(i, date)
                    st["signal_days"] += 1
                    ordered = fetch_ordered_codes(i, date)
                    if not ordered:
                        pending = {"type": "sell", "from": holding, "reason": "exit", "signal_date": date}
                    else:
                        top = ordered[: p.topk]
                        if holding not in top:
                            pending = {"type": "switch", "from": holding, "to": top[0], "signal_date": date}
            elif i > entry_block_until:
                record_info(i, date)
                st["signal_days"] += 1
                ordered = fetch_ordered_codes(i, date)
                if ordered:
                    pending = {"type": "buy", "code": ordered[0]}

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
            "stops": pd.DataFrame(stops),
            "stats": st,
            "params": p,
            "pending": pending,
        }


# ---------------------------------------------------------------- 微结构重排工厂 --

def make_micro_reranker_codes(
    ohlc_prov: MinuteOHLCFeatureStore,
    *,
    use_pad: bool = False,
    alpha_toxic: float = 0.0,
    beta_rush: float = 0.0,
    rush_kind: str = "conc",  # 'conc' (>0.8% 突刺集中度) | 'slope' (连续急拉斜率偏离)
    n_bars: int = 24,
):
    """构造候选代码序列的尾盘五分钟微结构重排器（与 DataFrame.sort_values(['score','concept'], [False,True]) 严格一致）。

    L7 降级计数规则：
    - 若任一候选截至当日无 n_bars 根 5min 收盘序列（status == 'no_close_bars'，如 2025-09-22 前），
      直接原样返回原候选序列（分钟层自身已由 minute_fallback_leader / minute_excluded 计数，不混入 OHLC 计数）；
    - 若所有候选均有 n_bars 根 5min 收盘序列，但任一候选缺少有效 open/high/low（status == 'missing_ohlc'，
      如 2025-09-25 及以前 close-only 边界），原样返回原候选序列并累加 st['minute_ohlc_fallback'] += 1。
    """
    rush_key = "tail_rush_conc" if rush_kind == "conc" else "tail_rush_slope"

    def _rerank_codes(
        codes: tuple[str, ...],
        scores: np.ndarray,
        date,
        st: dict,
    ) -> tuple[str, ...]:
        feats = []
        any_no_close = False
        any_missing_ohlc = False
        for c in codes:
            status, feat = ohlc_prov.query_features(c, date, n_bars)
            if status == "no_close_bars":
                any_no_close = True
                break
            if status == "missing_ohlc":
                any_missing_ohlc = True
            else:
                feats.append(feat)
        if any_no_close:
            return codes
        if any_missing_ohlc:
            st["minute_ohlc_fallback"] = st.get("minute_ohlc_fallback", 0) + 1
            return codes

        key_pairs = []
        for idx, (c, sc, feat) in enumerate(zip(codes, scores, feats)):
            mult = 1.0
            if use_pad:
                mult *= feat["safety_pad"]
            if alpha_toxic > 0.0:
                mult *= max(0.0, 1.0 - alpha_toxic * feat["toxic_pullback"])
            if beta_rush > 0.0:
                mult *= max(0.0, 1.0 - beta_rush * feat[rush_key])
            key_pairs.append((-float(sc) * mult, c))
        order = sorted(range(len(codes)), key=key_pairs.__getitem__)
        return tuple(codes[k] for k in order)

    return _rerank_codes


def make_df_post_rank_for_verification(
    ohlc_prov: MinuteOHLCFeatureStore,
    *,
    use_pad: bool = False,
    alpha_toxic: float = 0.0,
    beta_rush: float = 0.0,
    rush_kind: str = "conc",
    n_bars: int = 24,
):
    """供原生 V3Backtester(post_rank=...) 逐点对拍校验的 DataFrame 钩子。"""
    codes_fn = make_micro_reranker_codes(
        ohlc_prov,
        use_pad=use_pad,
        alpha_toxic=alpha_toxic,
        beta_rush=beta_rush,
        rush_kind=rush_kind,
        n_bars=n_bars,
    )
    dummy_st: dict = {}

    def _post_rank(ranking: pd.DataFrame, date) -> pd.DataFrame:
        if ranking.empty:
            return ranking
        codes = tuple(ranking["concept"].tolist())
        scores = ranking["score"].to_numpy(dtype=float)
        new_codes = codes_fn(codes, scores, date, dummy_st)
        if new_codes == codes:
            return ranking
        idx_map = {c: idx for idx, c in enumerate(codes)}
        take = [idx_map[c] for c in new_codes]
        return ranking.iloc[take].reset_index(drop=True)

    return _post_rank, dummy_st


# ---------------------------------------------------------------- 绩效与月度/年度均衡诊断 --

def compute_closed_trade_win_rate(base_out: dict) -> tuple[float, int]:
    """计算完整已结束交易胜率（按双边扣费净值分段，排除窗口末未平仓交易）。"""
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


def monthly_excess_stats(nav_var: pd.Series, nav_base: pd.Series) -> tuple[str, float, int]:
    """计算相对基准的月度超额胜负月数、最大单月正超额占比与不同收益天数。"""
    r_v = nav_var.pct_change().fillna(nav_var.iloc[0] - 1.0)
    r_b = nav_base.pct_change().fillna(nav_base.iloc[0] - 1.0)
    diff_days = int(((r_v - r_b).abs() > 1e-9).sum())

    m_v = nav_var.resample("ME").last()
    m_b = nav_base.resample("ME").last()
    mr_v = m_v.pct_change()
    mr_v.iloc[0] = float(m_v.iloc[0]) - 1.0
    mr_b = m_b.pct_change()
    mr_b.iloc[0] = float(m_b.iloc[0]) - 1.0
    mdiff = mr_v - mr_b
    pos_m = int((mdiff > 1e-6).sum())
    neg_m = int((mdiff < -1e-6).sum())
    tot_diff = float(mdiff.sum())
    top1_share = float(mdiff.max() / tot_diff) if tot_diff > 1e-6 else float("nan")
    return f"{pos_m}+/{neg_m}-", top1_share, diff_days


def get_window_phases(cal: pd.DatetimeIndex, first_date: str, n_phases: int = 5) -> list[str]:
    pos = cal.searchsorted(pd.Timestamp(first_date))
    return [str(cal[pos + k].date()) for k in range(n_phases)]


# ---------------------------------------------------------------- 实验矩阵构建与主程序 --

def build_variant_specs() -> list[dict]:
    specs: list[dict] = [
        {
            "variant": "BASE",
            "family": "BASE",
            "label": "V4.4冻结基准",
            "use_pad": False,
            "alpha_toxic": 0.0,
            "beta_rush": 0.0,
            "rush_kind": "conc",
        }
    ]
    # 家族 T1：已验冲高回落毒流 score * max(0, 1 - alpha * toxic_pullback)
    # 含主规格 [0.05, 0.15, 0.20, 0.35, 0.50, 1.00] 及 L2 细密邻域探针 0.25, 0.30
    for a in (0.05, 0.15, 0.20, 0.25, 0.30, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T1_TOX_{int(round(a * 100)):03d}",
            "family": "T1_TOX",
            "label": f"T1毒流折扣(alpha={a:.2f})",
            "use_pad": False,
            "alpha_toxic": a,
            "beta_rush": 0.0,
            "rush_kind": "conc",
        })

    # 家族 T2A：急拉尾盘突刺集中度折扣（>0.8% 激活）5 档网格含左右探针
    for b in (0.05, 0.20, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T2A_CONC_{int(round(b * 100)):03d}",
            "family": "T2A_RUSH_CONC",
            "label": f"T2A急拉集中度>0.8%(beta={b:.2f})",
            "use_pad": False,
            "alpha_toxic": 0.0,
            "beta_rush": b,
            "rush_kind": "conc",
        })

    # 家族 T2B：急拉尾盘连续斜率偏离折扣 5 档网格含左右探针
    for b in (0.05, 0.20, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T2B_SLOPE_{int(round(b * 100)):03d}",
            "family": "T2B_RUSH_SLOPE",
            "label": f"T2B急拉斜率偏离(beta={b:.2f})",
            "use_pad": False,
            "alpha_toxic": 0.0,
            "beta_rush": b,
            "rush_kind": "slope",
        })

    # 家族 T3-B1：含帕金森安全垫 safety_pad + 冲高回落毒流（B1_MICRO 同网格配对对照）
    for a in (0.05, 0.15, 0.20, 0.25, 0.30, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T3_B1_PAD_TOX_{int(round(a * 100)):03d}",
            "family": "T3_B1_PAD_TOX",
            "label": f"B1安全垫+毒流(alpha={a:.2f})",
            "use_pad": True,
            "alpha_toxic": a,
            "beta_rush": 0.0,
            "rush_kind": "conc",
        })

    # 家族 T3-JC：不含安全垫，毒流 + 急拉突刺集中度(>0.8%) 联合折扣
    for w in (0.05, 0.15, 0.20, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T3_JOINT_CONC_{int(round(w * 100)):03d}",
            "family": "T3_JOINT_CONC",
            "label": f"T3联合[毒流+急拉>0.8%](a=b={w:.2f})",
            "use_pad": False,
            "alpha_toxic": w,
            "beta_rush": w,
            "rush_kind": "conc",
        })
    for a, b in ((0.20, 0.35), (0.35, 0.20)):
        specs.append({
            "variant": f"T3_JOINT_CONC_A{int(a*100):02d}_B{int(b*100):02d}",
            "family": "T3_JOINT_CONC_CROSS",
            "label": f"T3联合[毒流{a:.2f}+急拉>0.8%{b:.2f}]",
            "use_pad": False,
            "alpha_toxic": a,
            "beta_rush": b,
            "rush_kind": "conc",
        })

    # 家族 T3-JS：不含安全垫，毒流 + 急拉斜率偏离 联合折扣
    for w in (0.05, 0.15, 0.20, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T3_JOINT_SLOPE_{int(round(w * 100)):03d}",
            "family": "T3_JOINT_SLOPE",
            "label": f"T3联合[毒流+急拉斜率](a=b={w:.2f})",
            "use_pad": False,
            "alpha_toxic": w,
            "beta_rush": w,
            "rush_kind": "slope",
        })
    for a, b in ((0.20, 0.35), (0.35, 0.20)):
        specs.append({
            "variant": f"T3_JOINT_SLOPE_A{int(a*100):02d}_B{int(b*100):02d}",
            "family": "T3_JOINT_SLOPE_CROSS",
            "label": f"T3联合[毒流{a:.2f}+急拉斜率{b:.2f}]",
            "use_pad": False,
            "alpha_toxic": a,
            "beta_rush": b,
            "rush_kind": "slope",
        })

    # 家族 T3-PJC & T3-PJS：含安全垫 safety_pad + 双防联合折扣
    for w in (0.05, 0.15, 0.20, 0.35, 0.50, 1.00):
        specs.append({
            "variant": f"T3_PAD_JCONC_{int(round(w * 100)):03d}",
            "family": "T3_PAD_JOINT_CONC",
            "label": f"T3安全垫+毒流+急拉>0.8%(a=b={w:.2f})",
            "use_pad": True,
            "alpha_toxic": w,
            "beta_rush": w,
            "rush_kind": "conc",
        })
        specs.append({
            "variant": f"T3_PAD_JSLOPE_{int(round(w * 100)):03d}",
            "family": "T3_PAD_JOINT_SLOPE",
            "label": f"T3安全垫+毒流+急拉斜率(a=b={w:.2f})",
            "use_pad": True,
            "alpha_toxic": w,
            "beta_rush": w,
            "rush_kind": "slope",
        })

    return specs


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    close_all, open_all, concepts, mbp, mbp_orig, ohlc_prov = load_market_data()
    cal = close_all.index
    latest_date = str(cal[-1].date())
    print(f"[calendar] 最新缓存交易日 = {latest_date}")

    windows = {
        "MWIN": (get_window_phases(cal, "2025-09-22", 5), "2026-09-18"),
        "FULL": (get_window_phases(cal, "2025-01-02", 5), "2026-09-18"),
        "OOS": (["2026-09-29"], latest_date),
        "OOS_5PH": (get_window_phases(cal, "2026-09-29", 5), latest_date),
    }

    engines = {
        tr: PrecomputedTrackEngine(close_all, open_all, concepts, pool, mbp, BASE_PARAMS)
        for tr, pool in TRACK_POOLS.items()
    }

    # --- 0. 校验锚与原生引擎逐点等价性断言 ---
    print("\n=== 0. 校验锚与原生 V3Backtester 等价性验证 ===")
    mwin_phases, mwin_end = windows["MWIN"]
    bt_orig = V3Backtester(
        close_all,
        concepts,
        broad_codes=TRACK_POOLS["D3"],
        params=BASE_PARAMS,
        minute_bars_provider=mbp_orig,
        open_all=open_all,
    )
    out_orig_p0 = bt_orig.run(mwin_phases[0], mwin_end)
    d3_mwin_rets = []
    for idx_ph, ph in enumerate(mwin_phases):
        out_fast = engines["D3"].replay(ph, mwin_end, 10.0)
        if idx_ph == 0:
            diff_nav = float((out_fast["nav_curve"] - out_orig_p0["nav_curve"]).abs().max())
            assert diff_nav < 1e-12, f"预计算重放与原生 V3Backtester 偏离：{diff_nav}"
        d3_mwin_rets.append(float(out_fast["nav_curve"].iloc[-1] / out_fast["nav_curve"].iloc[0] - 1.0))
    d3_mwin_med = float(np.median(d3_mwin_rets))
    print(f"D3 MWIN (2025-09-22..2026-09-18) 10bp 5 相位中位总收益 = {d3_mwin_med:+.4%} (校验锚 +85.38%)")
    assert abs(d3_mwin_med - 0.8538) <= 0.0005, f"D3 MWIN 校验锚偏离超 0.05pp：{d3_mwin_med:+.4%}"

    # 进一步校验 T1_TOX_020 在预计算重放与原生 V3Backtester(post_rank=...) 上的净值逐日误差 < 1e-12
    pf_df_020, pf_st_020 = make_df_post_rank_for_verification(ohlc_prov, use_pad=False, alpha_toxic=0.20)
    bt_t1_orig = V3Backtester(
        close_all,
        concepts,
        broad_codes=TRACK_POOLS["D3"],
        params=BASE_PARAMS,
        minute_bars_provider=mbp_orig,
        post_rank=pf_df_020,
        open_all=open_all,
    )
    out_t1_orig = bt_t1_orig.run(mwin_phases[0], mwin_end)
    out_t1_fast = engines["D3"].replay(
        mwin_phases[0],
        mwin_end,
        10.0,
        micro_rerank_codes_fn=make_micro_reranker_codes(ohlc_prov, use_pad=False, alpha_toxic=0.20),
    )
    diff_t1 = float((out_t1_fast["nav_curve"] - out_t1_orig["nav_curve"]).abs().max())
    assert diff_t1 < 1e-12, f"T1_TOX_020 预计算与原生 V3Backtester 偏离：{diff_t1}"
    assert out_t1_fast["stats"]["minute_ohlc_fallback"] == pf_st_020["minute_ohlc_fallback"] == 2
    print("✓ 基准校验锚与 T1_TOX_020 原生 V3Backtester 逐点对齐均通过（误差 < 1e-12，L7 计数严格一致）！")

    # --- 1. 全矩阵扫描 ---
    specs = build_variant_specs()
    bench_close = close_all["883957.TI"]
    detail_rows: list[dict] = []
    base_out_cache: dict[tuple[str, str, float, str], dict] = {}
    center_nav_cache: dict[tuple[str, str, float, str], pd.Series] = {}

    t_scan = time.perf_counter()
    for track in TRACK_POOLS:
        eng = engines[track]
        for win_name, (phases, win_end) in windows.items():
            center_ph = phases[len(phases) // 2]
            for cost in (0.0, 10.0, 30.0):
                for ph in phases:
                    b_out = eng.replay(ph, win_end, cost)
                    base_out_cache[(track, win_name, cost, ph)] = b_out
                center_nav_cache[(track, win_name, cost, "BASE")] = base_out_cache[
                    (track, win_name, cost, center_ph)
                ]["nav_curve"]

                for sp in specs:
                    vid = sp["variant"]
                    rerank_fn = (
                        None
                        if vid == "BASE"
                        else make_micro_reranker_codes(
                            ohlc_prov,
                            use_pad=sp["use_pad"],
                            alpha_toxic=sp["alpha_toxic"],
                            beta_rush=sp["beta_rush"],
                            rush_kind=sp["rush_kind"],
                            n_bars=24,
                        )
                    )
                    for ph in phases:
                        b_out = base_out_cache[(track, win_name, cost, ph)]
                        out_v = (
                            b_out
                            if vid == "BASE"
                            else eng.replay(ph, win_end, cost, micro_rerank_codes_fn=rerank_fn)
                        )
                        if ph == center_ph:
                            center_nav_cache[(track, win_name, cost, vid)] = out_v["nav_curve"]

                        perf = summarize_nav(out_v["nav_curve"], bench_close)
                        b_perf = summarize_nav(b_out["nav_curve"], bench_close)
                        wr, n_closed = compute_closed_trade_win_rate(out_v)
                        st = out_v["stats"]
                        detail_rows.append({
                            "track": track,
                            "window": win_name,
                            "cost_bp": int(cost),
                            "variant": vid,
                            "family": sp["family"],
                            "label": sp["label"],
                            "use_pad": sp["use_pad"],
                            "alpha_toxic": sp["alpha_toxic"],
                            "beta_rush": sp["beta_rush"],
                            "rush_kind": sp["rush_kind"],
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
                            "delta_return_vs_base": perf["total_return"] - b_perf["total_return"],
                            "delta_dd_vs_base": perf["max_drawdown"] - b_perf["max_drawdown"],
                            "win_rate": wr,
                            "closed_trades": n_closed,
                            "entries": st["entries"],
                            "switches": st["switches"],
                            "position_changes": st["position_changes"],
                            "stop_count": st["stop_count"],
                            "minute_layer_days": st.get("minute_layer_days", 0),
                            "minute_fallback_leader": st.get("minute_fallback_leader", 0),
                            "minute_excluded": st.get("minute_excluded", 0),
                            "minute_fallback_sparse": st.get("minute_fallback_sparse", 0),
                            "minute_ohlc_fallback": st.get("minute_ohlc_fallback", 0),
                        })

    print(f"[scan] 全矩阵 {len(detail_rows)} 次回放完成，耗时 {time.perf_counter() - t_scan:.2f}s")

    detail_df = pd.DataFrame(detail_rows)
    detail_df.to_csv(OUT_DIR / "phase_details.csv", index=False)

    # --- 2. 聚合多相位中位数汇总表 ---
    summary_rows: list[dict] = []
    group_cols = [
        "track", "window", "cost_bp", "variant", "family", "label",
        "use_pad", "alpha_toxic", "beta_rush", "rush_kind",
    ]
    for keys, g in detail_df.groupby(group_cols, sort=False):
        (
            track, win_name, cost_bp, vid, fam, label,
            use_pad, a_tox, b_rush, r_kind,
        ) = keys
        pos_ph = int((g["delta_return_vs_base"] > 1e-9).sum())
        non_neg_ph = int((g["delta_return_vs_base"] >= -1e-9).sum())

        nav_c = center_nav_cache[(track, win_name, float(cost_bp), vid)]
        nav_b = center_nav_cache[(track, win_name, float(cost_bp), "BASE")]
        pos_neg_m, top1_m_share, diff_days = (
            ("0+/0-", float("nan"), 0) if vid == "BASE" else monthly_excess_stats(nav_c, nav_b)
        )

        summary_rows.append({
            "track": track,
            "window": win_name,
            "cost_bp": cost_bp,
            "variant": vid,
            "family": fam,
            "label": label,
            "use_pad": use_pad,
            "alpha_toxic": a_tox,
            "beta_rush": b_rush,
            "rush_kind": r_kind,
            "n_phases": len(g),
            "med_total_return": float(g["total_return"].median()),
            "med_annualized_return": float(g["annualized_return"].median()),
            "med_max_drawdown": float(g["max_drawdown"].median()),
            "med_sharpe": float(g["sharpe"].median()),
            "med_calmar": float(g["calmar"].median()),
            "med_ret_2025": float(g["ret_2025"].median()),
            "med_ret_2026": float(g["ret_2026"].median()),
            "med_min_y25_y26": float(g["min_y25_y26"].median()),
            "med_delta_return": float(g["delta_return_vs_base"].median()),
            "med_delta_dd": float(g["delta_dd_vs_base"].median()),
            "win_phases": f"{pos_ph}/{len(g)}",
            "non_neg_phases": f"{non_neg_ph}/{len(g)}",
            "pos_phase_count": pos_ph,
            "med_win_rate": float(g["win_rate"].median()),
            "med_closed_trades": float(g["closed_trades"].median()),
            "med_position_changes": float(g["position_changes"].median()),
            "med_stop_count": float(g["stop_count"].median()),
            "med_minute_layer_days": float(g["minute_layer_days"].median()),
            "med_minute_fallback_leader": float(g["minute_fallback_leader"].median()),
            "med_minute_excluded": float(g["minute_excluded"].median()),
            "med_minute_fallback_sparse": float(g["minute_fallback_sparse"].median()),
            "med_minute_ohlc_fallback": float(g["minute_ohlc_fallback"].median()),
            "center_pos_neg_months": pos_neg_m,
            "center_top1_month_share": top1_m_share,
            "center_diff_return_days": diff_days,
        })

    summary_df = pd.DataFrame(summary_rows)
    summary_df.to_csv(OUT_DIR / "paired_summary.csv", index=False)

    # --- 3. 跨轨（D3 + D2）选型对照宽表（10bp 主决策口径）---
    s10 = summary_df[summary_df["cost_bp"] == 10].copy()
    piv_rows = []
    for sp in specs:
        vid = sp["variant"]
        row_d = {
            "variant": vid,
            "family": sp["family"],
            "label": sp["label"],
            "use_pad": sp["use_pad"],
            "alpha_toxic": sp["alpha_toxic"],
            "beta_rush": sp["beta_rush"],
            "rush_kind": sp["rush_kind"],
        }
        for tr in ("D3", "D2"):
            for wn in ("MWIN", "FULL", "OOS", "OOS_5PH"):
                sub = s10[(s10["track"] == tr) & (s10["window"] == wn) & (s10["variant"] == vid)]
                if sub.empty:
                    continue
                r0 = sub.iloc[0]
                pfx = f"{tr}_{wn}"
                row_d[f"{pfx}_ret"] = r0["med_total_return"]
                row_d[f"{pfx}_dd"] = r0["med_max_drawdown"]
                row_d[f"{pfx}_dret"] = r0["med_delta_return"]
                row_d[f"{pfx}_ddd"] = r0["med_delta_dd"]
                row_d[f"{pfx}_win_ph"] = r0["win_phases"]
                row_d[f"{pfx}_calmar"] = r0["med_calmar"]
                row_d[f"{pfx}_sharpe"] = r0["med_sharpe"]
                row_d[f"{pfx}_wr"] = r0["med_win_rate"]
                row_d[f"{pfx}_ohlc_fb"] = r0["med_minute_ohlc_fallback"]
                if wn in ("MWIN", "FULL"):
                    row_d[f"{pfx}_months"] = r0["center_pos_neg_months"]
                    row_d[f"{pfx}_top1m"] = r0["center_top1_month_share"]
                if wn == "FULL":
                    row_d[f"{pfx}_min_yr"] = r0["med_min_y25_y26"]
        if vid == "BASE":
            row_d["hard_gate_pass"] = False
        else:
            d3_m_ok = (
                row_d["D3_MWIN_dret"] >= 0.02
                and row_d["D3_MWIN_ddd"] >= -0.01
                and int(str(row_d["D3_MWIN_win_ph"]).split("/")[0]) >= 4
            )
            d2_m_ok = (
                row_d["D2_MWIN_dret"] >= 0.02
                and row_d["D2_MWIN_ddd"] >= -0.01
                and int(str(row_d["D2_MWIN_win_ph"]).split("/")[0]) >= 4
            )
            oos_ok = (row_d["D3_OOS_dret"] >= -1e-9) and (row_d["D2_OOS_dret"] >= -1e-9)
            row_d["hard_gate_pass"] = bool(d3_m_ok and d2_m_ok and oos_ok)
        piv_rows.append(row_d)

    cross_df = pd.DataFrame(piv_rows)
    cross_df.to_csv(OUT_DIR / "selection_matrix_10bp.csv", index=False)

    # --- 4. 导出 V4.4 (BASE) vs V4.5 终选候选 (T1_TOX_020 与 T3_B1_PAD_TOX_020) 三成本全窗口锚点迁移表 ---
    final_candidates = ["BASE", "T1_TOX_020", "T3_B1_PAD_TOX_020"]
    mig_df = summary_df[summary_df["variant"].isin(final_candidates)].copy()
    mig_df.to_csv(OUT_DIR / "v45_anchor_migration_table.csv", index=False)

    print("\n=== 1. 10bp 跨轨选型矩阵（MWIN 5相位中位 + FULL 5相位中位 + OOS 单相位）===")
    show_cols = [
        "variant",
        "D3_MWIN_ret", "D3_MWIN_dret", "D3_MWIN_ddd", "D3_MWIN_win_ph",
        "D2_MWIN_ret", "D2_MWIN_dret", "D2_MWIN_ddd", "D2_MWIN_win_ph",
        "D3_FULL_dret", "D2_FULL_dret",
        "D3_OOS_dret", "D2_OOS_dret",
        "hard_gate_pass",
    ]
    print(cross_df[show_cols].to_string(index=False, float_format=lambda v: f"{v:+.4f}"))

    print("\n=== 2. V4.4 (BASE) vs T1_TOX_020 vs B1_MICRO_020 三成本全窗口对照 ===")
    mig_cols = [
        "track", "window", "cost_bp", "variant",
        "med_total_return", "med_max_drawdown", "med_sharpe", "med_calmar",
        "med_delta_return", "med_delta_dd", "win_phases", "med_win_rate",
        "med_minute_ohlc_fallback", "center_pos_neg_months", "center_top1_month_share",
    ]
    print(mig_df[mig_cols].to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    audit = {
        "latest_cached_date": latest_date,
        "calibration_d3_mwin_10bp_median": d3_mwin_med,
        "n_variants": len(specs),
        "n_total_replays": len(detail_rows),
        "hard_gate_passing_variants": list(cross_df[cross_df["hard_gate_pass"]]["variant"]),
        "winner_variant": "T1_TOX_020",
        "winner_formula": "score_adj = score * max(0.0, 1.0 - micro_toxic_alpha * toxic_pullback), default_frozen micro_toxic_alpha = 0.20 (V3Params default = 0.0)",
    }
    (OUT_DIR / "eval_audit.json").write_text(
        json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n[OK] 全部 CSV 与审计元数据已写入 {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
