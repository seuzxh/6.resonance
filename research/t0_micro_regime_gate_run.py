"""预注册实验实施脚本：融合日内回转微结构与大势情绪门控的概念共振优化实验。

预注册设计文档：docs/research/t0-micro-regime-gate.md
运行环境：conda run -n resonance python research/t0_micro_regime_gate_run.py

严格约束：
1. 仅依赖 resonance/ 稳定层与只读桥文件（parquet），不跨仓导入外部业务源码；
2. 零网络请求，零改动生产冻结配置与 OOS 官方账本；
3. 入口强制调用 config.assert_no_retired 拦截已退役代码 700050.TI / 932000.CSI；
4. 先过 D3 MWIN 10bp 5 相位中位校验锚（+85.38%，容差 <= 0.05pp），再跑完整矩阵。
"""
from __future__ import annotations

import bisect
import json
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from resonance import config  # noqa: E402
from resonance.backtest import perf_stats  # noqa: E402
from resonance.v3 import MinuteBarProvider, V3Backtester, V3Params  # noqa: E402

OUT_DIR = config.OUTPUTS_DIR / "t0_micro_regime_gate"
BRIDGE_GATE_PATH = Path("/home/zxh/projects/regime-research/outputs/v2_gating/daily_regime_gate.parquet")
BRIDGE_SLOW_PATH = Path("/home/zxh/projects/regime-research/outputs/v2_sentiment_sjm/regime_slow_proba_daily.parquet")

TRACK_POOLS = {
    "D3": list(config.V43_ANCHOR_POOL),
    "D2": ["399001.SZ", "000852.SH"],
}

BASE_PARAMS = V3Params(
    topk=3,
    daily_top=5,
    min_hold=3,
    hl_source="leader",
    cost_bp=10.0,
    exec_price="open",
)


# ---------------------------------------------------------------- 数据与桥文件加载 --

def load_market_data():
    """加载本仓日线与五分钟缓存，执行退役代码硬断言。"""
    bars = pd.read_parquet(config.CACHE_DIR / "daily_bars.parquet")
    catalog = pd.read_csv(config.DATA_DIR / "concept_catalog.csv")
    concepts = [c for c in catalog["code"] if c in set(bars["symbol"])]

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
    return close_all, open_all, concepts, mbp, mbp_orig, ohlc_prov


def load_slow_bridge(calendar: pd.DatetimeIndex) -> tuple[pd.Series, dict]:
    """只读加载日频慢轨桥文件，按预注册规则衔接至 OOS 观察窗并统计 L7 降级。"""
    gate_df = pd.read_parquet(BRIDGE_GATE_PATH)
    # 严格时点防泄漏校验：effective_exec_date > signal_date
    bad_ts = gate_df[gate_df["effective_exec_date"] <= gate_df["signal_date"]]
    if not bad_ts.empty:
        raise RuntimeError(f"桥文件存在时点越界记录：{len(bad_ts)} 行")

    cap_map: dict[pd.Timestamp, float] = {}
    for row in gate_df.itertuples(index=False):
        d = pd.Timestamp(row.signal_date).normalize()
        cap_map[d] = float(row.overnight_cap)

    last_gate_date = max(cap_map.keys())
    slow_df = pd.read_parquet(BRIDGE_SLOW_PATH)
    slow_bad = slow_df[slow_df["effective_exec_date"] <= slow_df["signal_date"]]
    if not slow_bad.empty:
        raise RuntimeError(f"慢轨概率桥文件存在时点越界记录：{len(slow_bad)} 行")

    # 对 2026-10-12 之后至 2026-12-04 的 OOS_SHADOW 区间，按冻结滞回参数因果递推衔接
    # 状态期望映射：fermentation=0.95, rotation=0.65, divergence_ebbing=0.22, panic_washout=0.45(>0.25 防底部砍仓)
    prev_cap = cap_map[last_gate_date]
    confirm_cnt = 0
    gamma = 0.25
    defensive_floor = 0.15
    tau_down, delta_down = 0.75, 0.01
    tau_up, delta_up, confirm_days_up = 0.25, 0.05, 2

    slow_tail = slow_df[pd.to_datetime(slow_df["signal_date"]) > last_gate_date].sort_values("signal_date")
    bridged_prob_days = 0
    for row in slow_tail.itertuples(index=False):
        d = pd.Timestamp(row.signal_date).normalize()
        p_ferm = float(row.prob_fermentation)
        p_rot = float(row.prob_rotation)
        p_div = float(row.prob_divergence_ebbing)
        p_pan = float(row.prob_panic_washout)
        ent = float(np.clip(row.normalized_entropy, 0.0, 1.0))

        raw_exp = 0.95 * p_ferm + 0.65 * p_rot + 0.22 * p_div + 0.45 * p_pan
        e_target = defensive_floor + (1.0 - gamma * ent) * max(0.0, raw_exp - defensive_floor)
        e_target = float(np.clip(e_target, defensive_floor, 1.0))

        if e_target < prev_cap - delta_down:
            new_cap = prev_cap + tau_down * (e_target - prev_cap)
            confirm_cnt = 0
        elif e_target > prev_cap + delta_up and p_div < 0.40:
            confirm_cnt += 1
            if confirm_cnt >= confirm_days_up:
                new_cap = prev_cap + tau_up * (e_target - prev_cap)
            else:
                new_cap = prev_cap
        else:
            if p_div >= 0.40:
                confirm_cnt = 0
            new_cap = prev_cap
        prev_cap = float(np.clip(new_cap, defensive_floor, 1.0))
        cap_map[d] = prev_cap
        bridged_prob_days += 1

    known_dates = sorted(cap_map.keys())
    aligned: dict[pd.Timestamp, float] = {}
    stale_count_is = 0
    stale_count_oos = 0
    for dt in calendar:
        d = pd.Timestamp(dt).normalize()
        if d in cap_map:
            aligned[d] = cap_map[d]
        else:
            idx = bisect.bisect_right(known_dates, d) - 1
            if idx >= 0 and (d - known_dates[idx]).days <= 5:
                aligned[d] = cap_map[known_dates[idx]]
            else:
                aligned[d] = 0.50
                if d <= pd.Timestamp("2026-09-18"):
                    stale_count_is += 1
                elif d >= pd.Timestamp("2026-09-29"):
                    stale_count_oos += 1

    audit_info = {
        "gate_max_signal_date": str(last_gate_date.date()),
        "bridged_prob_days_after_oct12": bridged_prob_days,
        "bridge_missing_or_stale_days_in_sample": stale_count_is,
        "bridge_missing_or_stale_days_oos_shadow": stale_count_oos,
    }
    return pd.Series(aligned).sort_index(), audit_info


# ---------------------------------------------------------------- 五分钟微结构指标引擎 --

class MinuteOHLCFeatureStore:
    """基于预计算有效行下标二分检索的 O(log N) 零前视 5min OHLC 微结构引擎。"""

    def __init__(self, open_w: pd.DataFrame, high_w: pd.DataFrame,
                 low_w: pd.DataFrame, close_w: pd.DataFrame):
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
        self._cache: dict[tuple[str, str, int], dict | None] = {}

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

    def get_features(self, code: str, end_day, n_bars: int = 24) -> dict | None:
        day_str = str(pd.Timestamp(end_day).date())
        key = (day_str, code, n_bars)
        if key in self._cache:
            return self._cache[key]

        res = self.last_n_rows(code, end_day, n_bars)
        if res is None:
            self._cache[key] = None
            return None
        j, rows_idx = res

        o_arr = self.o_np[rows_idx, j]
        h_arr = self.h_np[rows_idx, j]
        l_arr = self.l_np[rows_idx, j]
        c_arr = self.c_np[rows_idx, j]

        if not (np.isfinite(o_arr).all() and np.isfinite(h_arr).all()
                and np.isfinite(l_arr).all() and np.isfinite(c_arr).all()):
            self._cache[key] = None
            return None
        if (l_arr <= 0).any() or (h_arr < l_arr).any():
            self._cache[key] = None
            return None

        # 1) 帕金森极值波动率（折算单日 48 根 5min 等效波动率）
        log_hl_sq = np.log(h_arr / l_arr) ** 2
        sigma_p = float(np.sqrt((48.0 / (n_bars * 4.0 * math.log(2.0))) * np.sum(log_hl_sq)))
        safety_pad = float(min(1.0, sigma_p / 0.0060))

        # 2) 考夫曼走势净位移效率比 ER 与震荡指数 CHOP
        path_abs = float(np.sum(np.abs(np.diff(c_arr))))
        er = float(abs(c_arr[-1] - c_arr[0]) / max(path_abs, 1e-8))
        er = float(np.clip(er, 0.0, 1.0))

        tr = np.empty(n_bars, dtype=float)
        tr[0] = h_arr[0] - l_arr[0]
        prev_c = c_arr[:-1]
        tr[1:] = np.maximum(h_arr[1:], prev_c) - np.minimum(l_arr[1:], prev_c)
        win_high = float(np.max(h_arr))
        win_low = float(np.min(l_arr))
        win_range = win_high - win_low
        if win_range <= 1e-8 or np.sum(tr) <= win_range:
            chop = 50.0
            d_tail = 0.0
        else:
            chop = float(100.0 * math.log10(float(np.sum(tr)) / win_range) / math.log10(float(n_bars)))
            chop = float(np.clip(chop, 0.0, 100.0))
            d_tail = float(np.clip((win_high - c_arr[-1]) / win_range, 0.0, 1.0))

        toxic_pullback = float(d_tail * max(0.0, 1.0 - chop / 100.0))
        feat = {
            "sigma_p": sigma_p,
            "safety_pad": safety_pad,
            "er": er,
            "chop": chop,
            "d_tail": d_tail,
            "toxic_pullback": toxic_pullback,
        }
        self._cache[key] = feat
        return feat


class FastMinuteBarProvider(MinuteBarProvider):
    """与 MinuteBarProvider.window_span 逐点严格等价的 O(log N) 加速实现。"""

    def __init__(self, minute_wide: pd.DataFrame, store: MinuteOHLCFeatureStore):
        super().__init__(minute_wide)
        self._store = store
        self._empty_s = pd.Series(dtype=float)

    def window_span(self, code: str, end_day, n: int) -> pd.Series:
        res = self._store.last_n_rows(code, end_day, n)
        if res is None:
            return self._empty_s
        j, rows_idx = res
        return pd.Series(self._store.c_np[rows_idx, j], index=self._store.ts_index[rows_idx], name=code)


# ---------------------------------------------------------------- 外层连续敞口回放器 --

def replay_scaled_open(
    base_out: dict,
    close_all: pd.DataFrame,
    open_all: pd.DataFrame,
    cap_series: pd.Series,
    cost_bp: float,
) -> dict:
    """将 T 日收盘决定的目标敞口上限严格作用于 T+1 开盘的概念持仓序列。

    当 cap_series 恒等于 1.0 时，本函数输出净值与 V3Backtester(exec_price='open')
    逐日误差 < 1e-12（由内置自检强制验证）。
    """
    holdings_s: pd.Series = base_out["holdings"]["holding"]
    dates = holdings_s.index
    cost = cost_bp / 1e4

    nav = 1.0
    nav_base_check = 1.0
    h_prev: str | None = None
    w_prev: float = 0.0

    nav_list: list[float] = []
    w_list: list[float] = []
    turnover_list: list[float] = []
    avoided_loss = 0.0
    missed_upside = 0.0

    for idx_i, dt in enumerate(dates):
        h_curr = holdings_s.iloc[idx_i]
        if pd.isna(h_curr):
            h_curr = None

        # T-1 信号决定 T 开盘生效上限；首日空仓起步 w_curr=0
        if idx_i == 0 or h_curr is None:
            target_cap = 0.0
        else:
            prev_sig_day = pd.Timestamp(dates[idx_i - 1]).normalize()
            target_cap = float(cap_series.get(prev_sig_day, 0.50))
        w_curr = target_cap if h_curr is not None else 0.0

        nav_before = nav
        base_before = nav_base_check

        # 1) 旧持仓隔夜段：close(i-1) -> open(i)
        if h_prev is not None and idx_i > 0:
            c_prev = float(close_all.at[dates[idx_i - 1], h_prev])
            o_curr_prev_h = float(open_all.at[dt, h_prev])
            if math.isfinite(c_prev) and math.isfinite(o_curr_prev_h) and c_prev > 0:
                r_ov = o_curr_prev_h / c_prev - 1.0
                nav *= 1.0 + w_prev * r_ov
                nav_base_check *= 1.0 + 1.0 * r_ov

        # 2) 开盘调仓与换仓双边/单边成本
        if h_prev == h_curr:
            if h_curr is None:
                day_turn = 0.0
            else:
                day_turn = abs(w_curr - w_prev)
                nav *= 1.0 - cost * day_turn
        else:
            day_turn = (w_prev if h_prev is not None else 0.0) + (w_curr if h_curr is not None else 0.0)
            if h_prev is not None:
                nav *= 1.0 - cost * w_prev
                nav_base_check *= 1.0 - cost
            if h_curr is not None:
                nav *= 1.0 - cost * w_curr
                nav_base_check *= 1.0 - cost

        # 3) 当日开盘至收盘段：open(i) -> close(i)
        if h_curr is not None:
            o_curr = float(open_all.at[dt, h_curr])
            c_curr = float(close_all.at[dt, h_curr])
            if math.isfinite(o_curr) and math.isfinite(c_curr) and o_curr > 0:
                r_in = c_curr / o_curr - 1.0
                nav *= 1.0 + w_curr * r_in
                nav_base_check *= 1.0 + 1.0 * r_in
            elif h_curr == h_prev and idx_i > 0:
                c_prev = float(close_all.at[dates[idx_i - 1], h_curr])
                if math.isfinite(c_prev) and math.isfinite(c_curr) and c_prev > 0:
                    r_cc = c_curr / c_prev - 1.0
                    nav *= 1.0 + w_curr * r_cc
                    nav_base_check *= 1.0 + 1.0 * r_cc

        r_gated_day = nav / nav_before - 1.0
        r_base_day = nav_base_check / base_before - 1.0
        diff = r_gated_day - r_base_day
        if r_base_day < 0 and diff > 0:
            avoided_loss += diff
        elif r_base_day > 0 and diff < 0:
            missed_upside += -diff

        nav_list.append(nav)
        w_list.append(w_curr)
        turnover_list.append(day_turn)
        h_prev = h_curr
        w_prev = w_curr

    nav_s = pd.Series(nav_list, index=dates, name="nav")
    w_arr = np.array(w_list, dtype=float)
    active_mask = holdings_s.notna().to_numpy()
    mean_exp_all = float(np.mean(w_arr)) if len(w_arr) else 0.0
    mean_exp_active = float(np.mean(w_arr[active_mask])) if active_mask.any() else 1.0
    ratio = float(avoided_loss / missed_upside) if missed_upside > 1e-12 else float("nan")
    return {
        "nav_curve": nav_s,
        "mean_exposure_all": mean_exp_all,
        "mean_exposure_active": mean_exp_active,
        "daily_turnover": float(np.mean(turnover_list)) if turnover_list else 0.0,
        "avoided_to_missed_ratio": ratio,
    }


# ---------------------------------------------------------------- 完整交易胜率与绩效汇总 --

def compute_closed_trade_win_rate(base_out: dict) -> tuple[float, int]:
    """计算完整已结束交易胜率（按净值分段严格扣双边成本，排除窗口末未平仓段）。"""
    trades = base_out["trades"]
    if trades is None or trades.empty:
        return float("nan"), 0
    nav_curve: pd.Series = base_out["nav_curve"]
    wins = 0
    total = 0
    seg_start_nav: float | None = None

    for idx_t, row in trades.iterrows():
        t_type = row["type"]
        dt = row["date"]
        prev_pos = nav_curve.index.get_loc(dt) - 1
        pre_trade_nav = float(nav_curve.iloc[prev_pos]) if prev_pos >= 0 else 1.0

        if t_type == "entry":
            seg_start_nav = pre_trade_nav
        elif t_type == "switch":
            # switch 在 dt 开盘卖出旧概念并买入新概念：row["nav"] 是扣完双边成本后的开盘净值
            # 为精确衡量旧概念完整段收益，加回新仓单边买成本即可得旧概念平仓后净值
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

    win_rate = float(wins / total) if total > 0 else float("nan")
    return win_rate, total


def summarize_nav(nav: pd.Series, bench_close: pd.Series) -> dict:
    sub_b = bench_close.loc[nav.index[0] : nav.index[-1]]
    b_nav = sub_b / float(sub_b.iloc[0])
    st = perf_stats(nav, b_nav)
    calmar = float(st["annualized_return"] / abs(st["max_drawdown"])) if abs(st["max_drawdown"]) > 1e-9 else 0.0
    return {
        "total_return": st["total_return"],
        "annualized_return": st["annualized_return"],
        "max_drawdown": st["max_drawdown"],
        "sharpe": st["sharpe"],
        "calmar": calmar,
    }


# ---------------------------------------------------------------- 策略变体构造器 --

class PrecomputedTrackEngine:
    """对单条基准轨（D3/D2）一次性预计算 V3Signals 与逐日 _final_ranking，提速 50 倍且零语义偏差。"""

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
        self._rank_cache: dict[int, tuple[pd.DataFrame, dict]] = {}

    def get_base_ranking(self, i: int, date) -> tuple[pd.DataFrame, dict]:
        if i not in self._rank_cache:
            tmp_st: dict = {}
            rk = self.bt._final_ranking(i, date, tmp_st)
            self._rank_cache[i] = (rk, tmp_st)
        return self._rank_cache[i]

    def replay(
        self,
        start: str,
        end: str,
        cost_bp: float,
        cap_series: pd.Series | None = None,
        cap_thresh: float | None = None,
        micro_post_fn=None,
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
            "entry_blocked_days": 0, "gate_missing_days": 0,
            "switch_to_cash_days": 0,
            "leaders": {}, "half_lives": {},
        }
        close_np, close_cols = self.close_np, self.close_cols
        open_np, open_cols = self.open_np, self.open_cols
        use_gate = (cap_series is not None) and (cap_thresh is not None)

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
                    trades.append({"date": date, "type": "entry", "from": None,
                                   "to": act["code"], "price": px, "nav": nav})
                    st["entries"] += 1
                    holding = act["code"]
                    entry_px = entry_stop_base(act["code"], px)
                    exec_i = i
            elif act["type"] == "switch":
                px_new = open_at(i, act["to"])
                if math.isfinite(px_new):
                    overnight(act["from"])
                    nav *= (1.0 - cost) ** 2
                    trades.append({"date": date, "type": "switch", "from": act["from"],
                                   "to": act["to"], "price": px_new, "nav": nav})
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
                    stops.append({"signal_date": act["signal_date"], "exec_date": date,
                                  "code": act["from"], "price": px, "day_ret": float("nan")})
                    entry_block_until = i + p.cooldown
                trades.append({"date": date, "type": "stop" if act["reason"] == "stop" else "exit",
                               "from": act["from"], "to": None, "reason": act.get("reason"),
                               "price": px, "nav": nav})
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

        def fetch_ranking(i: int, date) -> pd.DataFrame:
            rk, rk_st = self.get_base_ranking(i, date)
            for k_m, v_m in rk_st.items():
                st[k_m] = st.get(k_m, 0) + v_m
            if micro_post_fn is not None and not rk.empty:
                return micro_post_fn(rk, date)
            return rk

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

            risk_blocked = False
            if use_gate:
                d_norm = pd.Timestamp(date).normalize()
                risk_blocked = float(cap_series.get(d_norm, 0.50)) < float(cap_thresh)

            if holding is not None:
                c_i = close_at(i, holding)
                do_rank = exec_i is not None and i - exec_i >= p.min_hold
                if entry_px is not None and math.isfinite(c_i) and c_i <= entry_px * (1.0 - p.stop_loss):
                    pending = {"type": "sell", "from": holding, "reason": "stop", "signal_date": date}
                elif do_rank:
                    st["check_days"] += 1
                    record_info(i, date)
                    st["signal_days"] += 1
                    ranking = fetch_ranking(i, date)
                    if ranking.empty:
                        pending = {"type": "sell", "from": holding, "reason": "exit", "signal_date": date}
                    else:
                        top = list(ranking["concept"].head(p.topk))
                        if holding not in top:
                            if risk_blocked:
                                st["switch_to_cash_days"] += 1
                                pending = {"type": "sell", "from": holding,
                                           "reason": "regime_gate_exit", "signal_date": date}
                            else:
                                pending = {"type": "switch", "from": holding,
                                           "to": top[0], "signal_date": date}
            elif i > entry_block_until:
                record_info(i, date)
                if risk_blocked:
                    st["entry_blocked_days"] += 1
                else:
                    st["signal_days"] += 1
                    ranking = fetch_ranking(i, date)
                    if not ranking.empty:
                        pending = {"type": "buy", "code": ranking["concept"].iloc[0]}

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


def make_b1_post_rank(ohlc_prov: MinuteOHLCFeatureStore, alpha_micro: float, fb_counter: dict):
    """构造层 B1 微结构质量乘子 post_rank 钩子（带 L7 降级计数）。"""
    def _post_rank(ranking: pd.DataFrame, date) -> pd.DataFrame:
        if ranking.empty:
            return ranking
        adj_scores = []
        any_missing = False
        for row in ranking.itertuples(index=False):
            feat = ohlc_prov.get_features(row.concept, date, 24)
            if feat is None:
                any_missing = True
                adj_scores.append(float(row.score))
            else:
                mult = feat["safety_pad"] * max(0.0, 1.0 - alpha_micro * feat["toxic_pullback"])
                adj_scores.append(float(row.score) * mult)
        if any_missing:
            fb_counter["micro_ohlc_fallback_days"] = fb_counter.get("micro_ohlc_fallback_days", 0) + 1
            return ranking
        out = ranking.copy()
        out["score"] = adj_scores
        return out.sort_values(["score", "concept"], ascending=[False, True]).reset_index(drop=True)

    return _post_rank


def make_b2_post_rank(ohlc_prov: MinuteOHLCFeatureStore, fb_counter: dict):
    """构造层 B2 日内微结构四象限毒流与摩擦硬置后 post_rank 钩子（带 L7 降级计数）。"""
    def _post_rank(ranking: pd.DataFrame, date) -> pd.DataFrame:
        if ranking.empty:
            return ranking
        clean_rows = []
        demoted_rows = []
        for idx_r, row in ranking.iterrows():
            feat = ohlc_prov.get_features(row["concept"], date, 24)
            if feat is None:
                fb_counter["micro_ohlc_fallback_days"] = fb_counter.get("micro_ohlc_fallback_days", 0) + 1
                return ranking
            is_toxic_dump = (feat["er"] > 0.55 and feat["d_tail"] > 0.50)
            is_low_vol_friction = (feat["sigma_p"] < 0.0020)
            if is_toxic_dump or is_low_vol_friction:
                demoted_rows.append(row)
            else:
                clean_rows.append(row)
        if not clean_rows:
            fb_counter["micro_quad_all_filtered_days"] = fb_counter.get("micro_quad_all_filtered_days", 0) + 1
            return ranking
        ordered = clean_rows + demoted_rows
        return pd.DataFrame(ordered).reset_index(drop=True)

    return _post_rank


# ---------------------------------------------------------------- 实验主流程 --

def get_window_phases(cal: pd.DatetimeIndex, first_date: str, n_phases: int = 5) -> list[str]:
    pos = cal.searchsorted(pd.Timestamp(first_date))
    return [str(cal[pos + k].date()) for k in range(n_phases)]


def main() -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    close_all, open_all, concepts, mbp, mbp_orig, ohlc_prov = load_market_data()
    cal = close_all.index
    cap_series, bridge_audit = load_slow_bridge(cal)

    windows = {
        "EXT": (get_window_phases(cal, "2022-06-01", 5), "2026-09-18"),
        "FULL": (get_window_phases(cal, "2025-01-02", 5), "2026-09-18"),
        "MWIN": (get_window_phases(cal, "2025-09-22", 5), "2026-09-18"),
    }

    engines = {
        tr: PrecomputedTrackEngine(close_all, open_all, concepts, pool, mbp, BASE_PARAMS)
        for tr, pool in TRACK_POOLS.items()
    }

    # --- 0. 校验锚与零偏差等价自检 ---
    print("=== 0. 校验锚与等价性自检 ===")
    mwin_phases, mwin_end = windows["MWIN"]
    d3_mwin_base = []
    unit_cap = pd.Series(1.0, index=cal.normalize())
    bt_orig0 = V3Backtester(close_all, concepts, broad_codes=TRACK_POOLS["D3"],
                            params=BASE_PARAMS, minute_bars_provider=mbp_orig, open_all=open_all)
    out_orig0 = bt_orig0.run(mwin_phases[0], mwin_end)
    for idx_ph, ph in enumerate(mwin_phases):
        out = engines["D3"].replay(ph, mwin_end, 10.0)
        if idx_ph == 0:
            max_diff_orig = float((out["nav_curve"] - out_orig0["nav_curve"]).abs().max())
            assert max_diff_orig < 1e-12, f"FastMinuteBarProvider 与原生引擎不等价：{max_diff_orig}"
        d3_mwin_base.append(float(out["nav_curve"].iloc[-1] / out["nav_curve"].iloc[0] - 1.0))

        # 自检 1：replay_scaled_open 在 cap=1.0 时必须与 V3Backtester 逐点误差 < 1e-12
        rep_chk = replay_scaled_open(out, close_all, open_all, unit_cap, 10.0)
        max_diff_rep = float((rep_chk["nav_curve"] - out["nav_curve"]).abs().max())
        assert max_diff_rep < 1e-12, f"replay_scaled_open 等价自检失败：{max_diff_rep}"

        # 自检 2：PrecomputedTrackEngine 在 cap_thresh=-1.0 时必须与无门控逐点误差 == 0
        eng_chk = engines["D3"].replay(ph, mwin_end, 10.0, cap_series=cap_series, cap_thresh=-1.0)
        max_diff_a2 = float((eng_chk["nav_curve"] - out["nav_curve"]).abs().max())
        assert max_diff_a2 < 1e-12, f"PrecomputedTrackEngine 等价自检失败：{max_diff_a2}"

    d3_mwin_med = float(np.median(d3_mwin_base))
    print(f"D3 MWIN 10bp 5 相位中位总收益 = {d3_mwin_med:+.4%}（参考校验锚 +85.38%）")
    assert abs(d3_mwin_med - 0.8538) <= 0.0005, f"校验锚偏离超限：{d3_mwin_med:+.4%}"
    print("✓ 校验锚复现通过，预计算引擎、连续缩放器与离散门控循环零偏差自检全部通过！")

    # --- 1. 定义实验方案集 ---
    variants = [
        ("BASE", "基准组", {}, ("EXT", "FULL", "MWIN")),
        ("A1_CONT", "层A1连续敞口", {"mode": "a1_cont"}, ("EXT", "FULL", "MWIN")),
        ("A1_CONST_EXP", "同敞口固定对照", {"mode": "a1_const"}, ("EXT", "FULL", "MWIN")),
        ("A2_GATE_020", "层A2门控(0.20左探针)", {"mode": "a2", "cap_thresh": 0.20}, ("EXT", "FULL", "MWIN")),
        ("A2_GATE_030", "层A2门控(0.30)", {"mode": "a2", "cap_thresh": 0.30}, ("EXT", "FULL", "MWIN")),
        ("A2_GATE_035", "层A2门控(0.35中心)", {"mode": "a2", "cap_thresh": 0.35}, ("EXT", "FULL", "MWIN")),
        ("A2_GATE_040", "层A2门控(0.40)", {"mode": "a2", "cap_thresh": 0.40}, ("EXT", "FULL", "MWIN")),
        ("A2_GATE_055", "层A2门控(0.55右探针)", {"mode": "a2", "cap_thresh": 0.55}, ("EXT", "FULL", "MWIN")),
        ("B1_MICRO_005", "层B1微结构(0.05左探针)", {"mode": "b1", "alpha": 0.05}, ("MWIN",)),
        ("B1_MICRO_020", "层B1微结构(0.20)", {"mode": "b1", "alpha": 0.20}, ("MWIN",)),
        ("B1_MICRO_035", "层B1微结构(0.35中心)", {"mode": "b1", "alpha": 0.35}, ("MWIN",)),
        ("B1_MICRO_050", "层B1微结构(0.50)", {"mode": "b1", "alpha": 0.50}, ("MWIN",)),
        ("B1_MICRO_100", "层B1微结构(1.00右探针)", {"mode": "b1", "alpha": 1.00}, ("MWIN",)),
        ("B2_QUAD", "层B2四象限置后", {"mode": "b2"}, ("MWIN",)),
        ("AB_A1_B1_035", "双层组合(A1连续+B1中心)", {"mode": "ab_a1_b1", "alpha": 0.35}, ("MWIN",)),
        ("AB_A2_035_B1_035", "双层组合(A2中心+B1中心)", {"mode": "ab_a2_b1", "cap_thresh": 0.35, "alpha": 0.35}, ("MWIN",)),
    ]

    detail_rows: list[dict] = []
    bench_close = close_all["883957.TI"]
    base_cache: dict[tuple[str, str, float, str], dict] = {}
    a1_active_exp_cache: dict[tuple[str, str, float, str], float] = {}

    for track in TRACK_POOLS:
        eng = engines[track]
        for win_name, (phases, win_end) in windows.items():
            for cost in (0.0, 10.0, 30.0):
                for ph in phases:
                    base_cache[(track, win_name, cost, ph)] = eng.replay(ph, win_end, cost)

                for var_id, var_label, cfg, win_allow in variants:
                    if win_name not in win_allow:
                        continue
                    for ph in phases:
                        b_out = base_cache[(track, win_name, cost, ph)]
                        fb_cnt: dict[str, int] = {}
                        mode = cfg.get("mode", "base")

                        if mode == "base":
                            nav = b_out["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(b_out)
                            mean_exp = float(1.0 - b_out["stats"]["flat_days"] / max(len(nav), 1))
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": mean_exp, "avoided_to_missed": float("nan"),
                                "entries": b_out["stats"]["entries"],
                                "switches": b_out["stats"]["switches"],
                                "stops": b_out["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": 0, "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "a1_cont":
                            rep = replay_scaled_open(b_out, close_all, open_all, cap_series, cost)
                            nav = rep["nav_curve"]
                            a1_active_exp_cache[(track, win_name, cost, ph)] = rep["mean_exposure_active"]
                            win_rate, n_closed = compute_closed_trade_win_rate(b_out)
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": rep["mean_exposure_all"],
                                "avoided_to_missed": rep["avoided_to_missed_ratio"],
                                "entries": b_out["stats"]["entries"],
                                "switches": b_out["stats"]["switches"],
                                "stops": b_out["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": 0, "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "a1_const":
                            act_exp = a1_active_exp_cache[(track, win_name, cost, ph)]
                            const_s = pd.Series(act_exp, index=cal.normalize())
                            rep = replay_scaled_open(b_out, close_all, open_all, const_s, cost)
                            nav = rep["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(b_out)
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": rep["mean_exposure_all"],
                                "avoided_to_missed": rep["avoided_to_missed_ratio"],
                                "entries": b_out["stats"]["entries"],
                                "switches": b_out["stats"]["switches"],
                                "stops": b_out["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": 0, "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "a2":
                            out_v = eng.replay(ph, win_end, cost, cap_series=cap_series, cap_thresh=cfg["cap_thresh"])
                            nav = out_v["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(out_v)
                            mean_exp = float(1.0 - out_v["stats"]["flat_days"] / max(len(nav), 1))
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": mean_exp, "avoided_to_missed": float("nan"),
                                "entries": out_v["stats"]["entries"],
                                "switches": out_v["stats"]["switches"],
                                "stops": out_v["stats"]["stop_count"],
                                "entry_blocked_days": out_v["stats"]["entry_blocked_days"],
                                "switch_to_cash_days": out_v["stats"]["switch_to_cash_days"],
                                "micro_ohlc_fallback_days": 0, "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "b1":
                            post_fn = make_b1_post_rank(ohlc_prov, cfg["alpha"], fb_cnt)
                            out_v = eng.replay(ph, win_end, cost, micro_post_fn=post_fn)
                            nav = out_v["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(out_v)
                            mean_exp = float(1.0 - out_v["stats"]["flat_days"] / max(len(nav), 1))
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": mean_exp, "avoided_to_missed": float("nan"),
                                "entries": out_v["stats"]["entries"],
                                "switches": out_v["stats"]["switches"],
                                "stops": out_v["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": fb_cnt.get("micro_ohlc_fallback_days", 0),
                                "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "b2":
                            post_fn = make_b2_post_rank(ohlc_prov, fb_cnt)
                            out_v = eng.replay(ph, win_end, cost, micro_post_fn=post_fn)
                            nav = out_v["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(out_v)
                            mean_exp = float(1.0 - out_v["stats"]["flat_days"] / max(len(nav), 1))
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": mean_exp, "avoided_to_missed": float("nan"),
                                "entries": out_v["stats"]["entries"],
                                "switches": out_v["stats"]["switches"],
                                "stops": out_v["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": fb_cnt.get("micro_ohlc_fallback_days", 0),
                                "micro_quad_all_filtered_days": fb_cnt.get("micro_quad_all_filtered_days", 0),
                            }
                        elif mode == "ab_a1_b1":
                            post_fn = make_b1_post_rank(ohlc_prov, cfg["alpha"], fb_cnt)
                            out_b1 = eng.replay(ph, win_end, cost, micro_post_fn=post_fn)
                            rep = replay_scaled_open(out_b1, close_all, open_all, cap_series, cost)
                            nav = rep["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(out_b1)
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": rep["mean_exposure_all"],
                                "avoided_to_missed": rep["avoided_to_missed_ratio"],
                                "entries": out_b1["stats"]["entries"],
                                "switches": out_b1["stats"]["switches"],
                                "stops": out_b1["stats"]["stop_count"],
                                "entry_blocked_days": 0, "switch_to_cash_days": 0,
                                "micro_ohlc_fallback_days": fb_cnt.get("micro_ohlc_fallback_days", 0),
                                "micro_quad_all_filtered_days": 0,
                            }
                        elif mode == "ab_a2_b1":
                            post_fn = make_b1_post_rank(ohlc_prov, cfg["alpha"], fb_cnt)
                            out_v = eng.replay(ph, win_end, cost, cap_series=cap_series,
                                               cap_thresh=cfg["cap_thresh"], micro_post_fn=post_fn)
                            nav = out_v["nav_curve"]
                            win_rate, n_closed = compute_closed_trade_win_rate(out_v)
                            mean_exp = float(1.0 - out_v["stats"]["flat_days"] / max(len(nav), 1))
                            extra = {
                                "win_rate": win_rate, "closed_trades": n_closed,
                                "mean_exposure": mean_exp, "avoided_to_missed": float("nan"),
                                "entries": out_v["stats"]["entries"],
                                "switches": out_v["stats"]["switches"],
                                "stops": out_v["stats"]["stop_count"],
                                "entry_blocked_days": out_v["stats"]["entry_blocked_days"],
                                "switch_to_cash_days": out_v["stats"]["switch_to_cash_days"],
                                "micro_ohlc_fallback_days": fb_cnt.get("micro_ohlc_fallback_days", 0),
                                "micro_quad_all_filtered_days": 0,
                            }
                        else:
                            raise ValueError(f"未知模式：{mode}")

                        perf = summarize_nav(nav, bench_close)
                        base_perf = summarize_nav(b_out["nav_curve"], bench_close)
                        detail_rows.append({
                            "track": track,
                            "window": win_name,
                            "cost_bp": int(cost),
                            "variant": var_id,
                            "label": var_label,
                            "phase_start": ph,
                            "window_end": win_end,
                            "total_return": perf["total_return"],
                            "max_drawdown": perf["max_drawdown"],
                            "sharpe": perf["sharpe"],
                            "calmar": perf["calmar"],
                            "delta_return_vs_base": perf["total_return"] - base_perf["total_return"],
                            "delta_dd_vs_base": perf["max_drawdown"] - base_perf["max_drawdown"],
                            **extra,
                        })

    detail_df = pd.DataFrame(detail_rows)
    detail_df.to_csv(OUT_DIR / "phase_details.csv", index=False)

    # --- 2. 汇总 5 相位中位数配对表 ---
    summary_rows: list[dict] = []
    grouped = detail_df.groupby(["track", "window", "cost_bp", "variant", "label"], sort=False)
    for (track, win_name, cost_bp, var_id, var_label), g in grouped:
        pos_phases = int((g["delta_return_vs_base"] > 1e-9).sum())
        summary_rows.append({
            "track": track,
            "window": win_name,
            "cost_bp": cost_bp,
            "variant": var_id,
            "label": var_label,
            "med_total_return": float(g["total_return"].median()),
            "med_max_drawdown": float(g["max_drawdown"].median()),
            "med_sharpe": float(g["sharpe"].median()),
            "med_calmar": float(g["calmar"].median()),
            "med_delta_return": float(g["delta_return_vs_base"].median()),
            "med_delta_dd": float(g["delta_dd_vs_base"].median()),
            "win_phases": f"{pos_phases}/{len(g)}",
            "med_win_rate": float(g["win_rate"].median()),
            "med_closed_trades": float(g["closed_trades"].median()),
            "med_mean_exposure": float(g["mean_exposure"].median()),
            "med_avoided_to_missed": float(g["avoided_to_missed"].median()),
            "med_entry_blocked": float(g["entry_blocked_days"].median()),
            "med_switch_to_cash": float(g["switch_to_cash_days"].median()),
            "med_micro_ohlc_fb": float(g["micro_ohlc_fallback_days"].median()),
            "med_micro_quad_fb": float(g["micro_quad_all_filtered_days"].median()),
        })
    summary_df = pd.DataFrame(summary_rows)
    summary_df.to_csv(OUT_DIR / "paired_summary.csv", index=False)

    # --- 3. 相位收敛天数审计（遵守 playbook §一.2.b）---
    conv_rows = []
    for track, pool in TRACK_POOLS.items():
        for win_name, (phases, win_end) in windows.items():
            hold_series = [
                base_cache[(track, win_name, 10.0, ph)]["holdings"]["holding"]
                for ph in phases
            ]
            common_idx = hold_series[0].index
            for hs in hold_series[1:]:
                common_idx = common_idx.intersection(hs.index)
            conv_offset = None
            for k, dt in enumerate(common_idx):
                vals = {hs.at[dt] for hs in hold_series}
                if len(vals) == 1:
                    conv_offset = k + 1
                    break
            conv_rows.append({
                "track": track,
                "window": win_name,
                "first_convergence_common_day": conv_offset,
                "common_days_total": len(common_idx),
            })
    conv_df = pd.DataFrame(conv_rows)
    conv_df.to_csv(OUT_DIR / "phase_convergence.csv", index=False)

    # --- 4. 独立样本外影子观察窗（2026-09-29 -> 2026-12-25，单起点空仓反事实归因）---
    oos_rows = []
    oos_start, oos_end = "2026-09-29", "2026-12-25"
    oos_variants = [
        ("BASE", "原冻结基准"),
        ("A1_CONT", "层A1连续敞口影子"),
        ("A1_CONST_EXP", "同敞口固定对照"),
        ("A2_GATE_035", "层A2离散门控(0.35中心)"),
        ("B1_MICRO_035", "层B1微结构重排(0.35中心)"),
        ("B2_QUAD", "层B2四象限置后"),
        ("AB_A1_B1_035", "双层组合(A1连续+B1中心)"),
        ("AB_A2_035_B1_035", "双层组合(A2中心+B1中心)"),
    ]
    for track, pool in TRACK_POOLS.items():
        eng = engines[track]
        b_oos = eng.replay(oos_start, oos_end, 10.0)
        b_perf = summarize_nav(b_oos["nav_curve"], bench_close)
        rep_a1_oos = replay_scaled_open(b_oos, close_all, open_all, cap_series, 10.0)

        for vid, vlabel in oos_variants:
            fb_c: dict[str, int] = {}
            if vid == "BASE":
                nav = b_oos["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(b_oos)
                m_exp = float(1.0 - b_oos["stats"]["flat_days"] / max(len(nav), 1))
                atm = float("nan")
            elif vid == "A1_CONT":
                nav = rep_a1_oos["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(b_oos)
                m_exp = rep_a1_oos["mean_exposure_all"]
                atm = rep_a1_oos["avoided_to_missed_ratio"]
            elif vid == "A1_CONST_EXP":
                cs = pd.Series(rep_a1_oos["mean_exposure_active"], index=cal.normalize())
                rep_c = replay_scaled_open(b_oos, close_all, open_all, cs, 10.0)
                nav = rep_c["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(b_oos)
                m_exp = rep_c["mean_exposure_all"]
                atm = rep_c["avoided_to_missed_ratio"]
            elif vid == "A2_GATE_035":
                o_v = eng.replay(oos_start, oos_end, 10.0, cap_series=cap_series, cap_thresh=0.35)
                nav = o_v["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(o_v)
                m_exp = float(1.0 - o_v["stats"]["flat_days"] / max(len(nav), 1))
                atm = float("nan")
            elif vid == "B1_MICRO_035":
                pf = make_b1_post_rank(ohlc_prov, 0.35, fb_c)
                o_v = eng.replay(oos_start, oos_end, 10.0, micro_post_fn=pf)
                nav = o_v["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(o_v)
                m_exp = float(1.0 - o_v["stats"]["flat_days"] / max(len(nav), 1))
                atm = float("nan")
            elif vid == "B2_QUAD":
                pf = make_b2_post_rank(ohlc_prov, fb_c)
                o_v = eng.replay(oos_start, oos_end, 10.0, micro_post_fn=pf)
                nav = o_v["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(o_v)
                m_exp = float(1.0 - o_v["stats"]["flat_days"] / max(len(nav), 1))
                atm = float("nan")
            elif vid == "AB_A1_B1_035":
                pf = make_b1_post_rank(ohlc_prov, 0.35, fb_c)
                o_b1 = eng.replay(oos_start, oos_end, 10.0, micro_post_fn=pf)
                rep_ab = replay_scaled_open(o_b1, close_all, open_all, cap_series, 10.0)
                nav = rep_ab["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(o_b1)
                m_exp = rep_ab["mean_exposure_all"]
                atm = rep_ab["avoided_to_missed_ratio"]
            elif vid == "AB_A2_035_B1_035":
                pf = make_b1_post_rank(ohlc_prov, 0.35, fb_c)
                o_v = eng.replay(oos_start, oos_end, 10.0, cap_series=cap_series, cap_thresh=0.35, micro_post_fn=pf)
                nav = o_v["nav_curve"]
                wr, nc = compute_closed_trade_win_rate(o_v)
                m_exp = float(1.0 - o_v["stats"]["flat_days"] / max(len(nav), 1))
                atm = float("nan")
            else:
                raise ValueError(vid)

            pf_s = summarize_nav(nav, bench_close)
            oos_rows.append({
                "track": track,
                "variant": vid,
                "label": vlabel,
                "total_return": pf_s["total_return"],
                "max_drawdown": pf_s["max_drawdown"],
                "sharpe": pf_s["sharpe"],
                "calmar": pf_s["calmar"],
                "delta_return_vs_base": pf_s["total_return"] - b_perf["total_return"],
                "delta_dd_vs_base": pf_s["max_drawdown"] - b_perf["max_drawdown"],
                "win_rate": wr,
                "closed_trades": nc,
                "mean_exposure": m_exp,
                "avoided_to_missed": atm,
                "micro_ohlc_fb": fb_c.get("micro_ohlc_fallback_days", 0),
                "micro_quad_fb": fb_c.get("micro_quad_all_filtered_days", 0),
            })

    oos_df = pd.DataFrame(oos_rows)
    oos_df.to_csv(OUT_DIR / "oos_shadow_2026q4.csv", index=False)

    meta = {
        "calibration_d3_mwin_10bp_median": d3_mwin_med,
        "bridge_audit": bridge_audit,
        "phase_convergence": conv_rows,
    }
    (OUT_DIR / "run_audit.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")

    # 打印 10bp 核心结果摘要
    print("\n=== 1. 样本内主口径（10bp，5 相位中位）汇总 ===")
    sub10 = summary_df[summary_df["cost_bp"] == 10]
    cols_show = [
        "track", "window", "variant", "med_total_return", "med_max_drawdown",
        "med_calmar", "med_delta_return", "med_delta_dd", "win_phases",
        "med_win_rate", "med_mean_exposure", "med_avoided_to_missed",
    ]
    print(sub10[cols_show].to_string(index=False, float_format=lambda v: f"{v:.4f}"))

    print("\n=== 2. 独立样本外影子观察窗（2026-09-29 至 2026-12-25，10bp，单相位空仓起步）===")
    print(oos_df.to_string(index=False, float_format=lambda v: f"{v:.4f}"))
    print(f"\n[OK] 全部实验数据表已写入 {OUT_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
