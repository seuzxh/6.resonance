"""V4.5 尾盘五分钟微结构重排离线单元测试（合成数据，零网络）。

验证合同：
1. 默认参数（micro_toxic_alpha=0.0）下与 V4.4 开盘口径净值逐日误差 < 1e-12；
2. 合成尾盘冲高跳水 K 线下毒流折扣方向正确，而稳步上攻守住最高点零折扣；
3. 开高低收含 NaN 或缺失宽表时严格按定律七（L7）回退原分钟榜并精确累加
   stats["minute_ohlc_fallback"]，且不与无分钟收盘序列降级混计；
4. 运行层 ops/signal_daily.py 离线重放零网络调用，快照 JSON 合法且记录降级计数。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import numpy as np
import pandas as pd
import pytest

import ops.signal_daily as sd
from resonance.v3 import (
    MinuteBarProvider,
    MinuteOHLCProvider,
    V3Backtester,
    V3Params,
    minute_toxic_pullback,
)


def _day_24bars_index(day_str: str) -> pd.DatetimeIndex:
    return pd.date_range(f"{day_str} 13:05", periods=24, freq="5min")


def _synthetic_daily_and_minute(n_days: int = 24):
    """构造 1 锚 + 2 概念 + 全A 的合成日线与尾盘 24 根五分钟开高低收数据。"""
    days = pd.bdate_range("2026-01-05", periods=n_days)
    rng = np.random.default_rng(42)

    ldr_ret = np.full(n_days, 0.010)
    c_steady_ret = np.full(n_days, 0.013)
    c_dump_ret = np.full(n_days, 0.014)

    close_all = pd.DataFrame({
        "LDR": 100.0 * np.cumprod(1.0 + ldr_ret),
        "C_STEADY": 100.0 * np.cumprod(1.0 + c_steady_ret),
        "C_DUMP": 100.0 * np.cumprod(1.0 + c_dump_ret),
        "883957.TI": 100.0 * np.cumprod(1.0 + np.full(n_days, 0.005)),
    }, index=days)
    open_all = close_all.shift(1).fillna(close_all.iloc[0]) * (
        1.0 + pd.DataFrame(rng.normal(0.0, 0.0005, close_all.shape),
                           index=days, columns=close_all.columns)
    )

    m_rows = []
    for d in days:
        d_str = str(d.date())
        ts_idx = _day_24bars_index(d_str)
        # LDR：前 20 根稳步上行（19 段正收益），末 4 根微幅横盘回吐（不计入同涨分母）
        ldr_c = np.concatenate([np.linspace(100.0, 102.0, 20),
                                np.linspace(101.98, 101.92, 4)])
        for k, ts in enumerate(ts_idx):
            o = ldr_c[k - 1] if k > 0 else 99.9
            c = ldr_c[k]
            m_rows.append(("LDR", ts, o, max(o, c) + 0.02, min(o, c) - 0.02, c))

        # C_STEADY：全程稳步上行，末根收盘即全窗最高价（d_tail = 0 -> toxic_pullback = 0）
        st_c = np.linspace(100.0, 102.4, 24)
        for k, ts in enumerate(ts_idx):
            o = st_c[k - 1] if k > 0 else 99.9
            c = st_c[k]
            h = c
            lo = min(o, c) - 0.02
            m_rows.append(("C_STEADY", ts, o, h, lo, c))

        # C_DUMP：前 20 根急拉至 102.6（正部捕获率 1.30 高于 C_STEADY 的 1.20，使原分钟分第 1），
        # 末 4 根单边跳水砸至 100.1（高 d_tail 且低 CHOP -> 高 toxic_pullback，0.20 折扣后降至第 2）
        dp_c = np.concatenate([np.linspace(100.0, 102.6, 20),
                               np.linspace(101.9, 100.1, 4)])
        for k, ts in enumerate(ts_idx):
            o = dp_c[k - 1] if k > 0 else 99.9
            c = dp_c[k]
            h = max(o, c) + (0.05 if k == 19 else 0.01)
            lo = min(o, c) - 0.01
            m_rows.append(("C_DUMP", ts, o, h, lo, c))

    m5 = pd.DataFrame(m_rows, columns=["symbol", "datetime", "open", "high", "low", "close"])
    return close_all, open_all, m5


def test_default_params_zero_regression_against_v44():
    """默认参数（micro_toxic_alpha=0.0）无论是否传入开高低宽表，与 V4.4 净值逐日误差 < 1e-12。"""
    assert V3Params().micro_toxic_alpha == 0.0
    close_all, open_all, m5 = _synthetic_daily_and_minute(n_days=28)
    m5_close = m5.pivot(index="datetime", columns="symbol", values="close").sort_index()
    prov_close_only = MinuteBarProvider(m5_close)
    prov_full_ohlc = MinuteOHLCProvider.from_long(m5)

    p_v44 = V3Params(topk=3, daily_top=5, hl_source="leader", cost_bp=10.0, exec_price="open")
    out_v44 = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=p_v44, minute_bars_provider=prov_close_only, open_all=open_all,
    ).run(close_all.index[12], close_all.index[-1])

    out_default_with_ohlc = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=p_v44, minute_bars_provider=prov_full_ohlc, open_all=open_all,
    ).run(close_all.index[12], close_all.index[-1])

    max_diff = float((out_v44["nav_curve"] - out_default_with_ohlc["nav_curve"]).abs().max())
    assert max_diff < 1e-12
    assert out_default_with_ohlc["stats"].get("minute_ohlc_fallback", 0) == 0
    pd.testing.assert_frame_equal(out_v44["trades"], out_default_with_ohlc["trades"])


def test_toxic_pullback_formula_and_rerank_direction():
    """验证稳步守高零折扣、冲高跳水大于高震荡同回落折扣，并在引擎中反转诱多概念排名。"""
    # 1) 稳步上攻且末根收于最高价 -> d_tail = 0 -> toxic_pullback = 0
    c_up = np.linspace(100.0, 104.0, 24)
    o_up = np.concatenate([[99.9], c_up[:-1]])
    h_up = c_up.copy()
    l_up = o_up - 0.02
    tox_up = minute_toxic_pullback(o_up, h_up, l_up, c_up)
    assert tox_up == pytest.approx(0.0, abs=1e-12)

    # 2) 单边冲高后尾盘急跌回落 -> d_tail 接近 1 且 CHOP 低 -> toxic_pullback 显著大于 0
    c_spike = np.concatenate([np.linspace(100.0, 106.0, 18), np.linspace(105.0, 100.2, 6)])
    o_spike = np.concatenate([[99.9], c_spike[:-1]])
    h_spike = np.maximum(o_spike, c_spike)
    l_spike = np.minimum(o_spike, c_spike)
    tox_spike = minute_toxic_pullback(o_spike, h_spike, l_spike, c_spike)
    assert tox_spike is not None and tox_spike > 0.55

    # 3) 相同窗口极值与末根收盘位置，但来回锯齿高震荡 -> CHOP 更高 -> toxic_pullback 更小
    c_chop = np.array([106.0 if k % 2 == 0 else 100.0 for k in range(23)] + [100.2])
    o_chop = np.concatenate([[100.0], c_chop[:-1]])
    h_chop = np.full(24, 106.0)
    l_chop = np.full(24, 100.0)
    tox_chop = minute_toxic_pullback(o_chop, h_chop, l_chop, c_chop)
    assert tox_chop is not None and 0.0 <= tox_chop < tox_spike

    # 4) 接入 V3Backtester：alpha=0 选冲高高捕获的 C_DUMP，生产档 alpha=0.20 毒流折扣后改选稳步守高的 C_STEADY
    close_all, open_all, m5 = _synthetic_daily_and_minute(n_days=20)
    prov = MinuteBarProvider.from_long(m5)
    bt_raw = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=V3Params(topk=1, daily_top=5, hl_source="leader", exec_price="open", micro_toxic_alpha=0.0),
        minute_bars_provider=prov, open_all=open_all,
    )
    bt_v45 = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=V3Params(topk=1, daily_top=5, hl_source="leader", exec_price="open", micro_toxic_alpha=0.20),
        minute_bars_provider=prov, open_all=open_all,
    )
    rk_raw = bt_raw._final_ranking(12, close_all.index[12], {})
    rk_v45 = bt_v45._final_ranking(12, close_all.index[12], {})
    assert rk_raw["concept"].iloc[0] == "C_DUMP"
    assert rk_v45["concept"].iloc[0] == "C_STEADY"
    # C_STEADY 零毒流分数不变，C_DUMP 分数被严格打折
    raw_steady = float(rk_raw.loc[rk_raw["concept"] == "C_STEADY", "score"].iloc[0])
    v45_steady = float(rk_v45.loc[rk_v45["concept"] == "C_STEADY", "score"].iloc[0])
    raw_dump = float(rk_raw.loc[rk_raw["concept"] == "C_DUMP", "score"].iloc[0])
    v45_dump = float(rk_v45.loc[rk_v45["concept"] == "C_DUMP", "score"].iloc[0])
    assert v45_steady == pytest.approx(raw_steady, abs=1e-12)
    assert v45_dump < raw_dump


def test_l7_ohlc_nan_fallback_and_no_close_separation():
    """验证开高低含 NaN 或缺宽表时精确触发 minute_ohlc_fallback，且无收盘日不混计。"""
    close_all, open_all, m5 = _synthetic_daily_and_minute(n_days=20)
    sig_day_0 = close_all.index[12]
    sig_day_1 = close_all.index[13]

    # 场景 A：移除首信号日之前全部五分钟数据（无分钟收盘序列 -> minute_fallback_leader，不计 minute_ohlc_fallback）
    # 并在 sig_day_1 当日令 C_DUMP 的 high 出现 NaN（模拟 close-only 缺极值 -> 计 minute_ohlc_fallback = 1）
    m5_sub = m5[m5["datetime"] >= pd.Timestamp(sig_day_1.date())].copy()
    mask_nan = (
        (m5_sub["symbol"] == "C_DUMP")
        & (m5_sub["datetime"].dt.normalize() == pd.Timestamp(sig_day_1.date()))
    )
    m5_sub.loc[mask_nan, "high"] = np.nan

    prov_nan = MinuteBarProvider.from_long(m5_sub)
    p = V3Params(
        topk=1, daily_top=5, min_hold=1, hl_source="leader",
        exec_price="open", micro_toxic_alpha=0.50,
    )
    bt = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=p, minute_bars_provider=prov_nan, open_all=open_all,
    )

    # sig_day_0：无分钟收盘序列 -> minute_fallback_leader=1, minute_ohlc_fallback=0
    st0: dict = {}
    rk0 = bt._final_ranking(12, sig_day_0, st0)
    assert not rk0.empty
    assert st0.get("minute_fallback_leader", 0) == 1
    assert st0.get("minute_ohlc_fallback", 0) == 0

    # sig_day_1：有 24 根收盘但 C_DUMP 的 high 为 NaN -> 整日回退原分钟榜并计 minute_ohlc_fallback=1
    st1: dict = {}
    rk1 = bt._final_ranking(13, sig_day_1, st1)
    assert rk1["concept"].iloc[0] == "C_DUMP"  # 回退至未打折的原分钟第 1 名
    assert st1.get("minute_ohlc_fallback", 0) == 1

    # 场景 B：仅提供 close 宽表（未传 open/high/low）-> 每个有分钟收盘的信号日均触发 minute_ohlc_fallback
    m5_close = m5.pivot(index="datetime", columns="symbol", values="close").sort_index()
    bt_close_only = V3Backtester(
        close_all, ["C_STEADY", "C_DUMP"], broad_codes=["LDR"],
        params=p, minute_bars_provider=MinuteBarProvider(m5_close), open_all=open_all,
    )
    out_co = bt_close_only.run(close_all.index[12], close_all.index[16])
    assert out_co["stats"]["minute_ohlc_fallback"] == out_co["stats"]["signal_days"]
    assert out_co["stats"]["minute_ohlc_fallback"] >= 2


def test_signal_daily_offline_replay_no_network_and_valid_json(tmp_path, monkeypatch):
    """验证 signal_daily.py --offline 零网络请求、冻结参数为 0.20 且生产快照无 NaN。"""
    assert sd.FROZEN.micro_toxic_alpha == pytest.approx(0.20)

    close_all, open_all, m5 = _synthetic_daily_and_minute(n_days=22)
    # 构造覆盖 D3 与 D2 锚池代码的最小离线缓存
    extra_anchors = ["399001.SZ", "399303.SZ", "000688.SH", "000852.SH"]
    daily_rows = []
    for dt in close_all.index:
        d_str = str(dt.date())
        for col in ["C_STEADY", "C_DUMP", "883957.TI"]:
            daily_rows.append((col, d_str, float(open_all.at[dt, col]), float(close_all.at[dt, col])))
        for anc in extra_anchors:
            daily_rows.append((anc, d_str, float(open_all.at[dt, "LDR"]), float(close_all.at[dt, "LDR"])))
    pd.DataFrame(daily_rows, columns=["symbol", "date", "open", "close"]).to_parquet(
        tmp_path / "daily_bars.parquet", index=False
    )

    m5_parts = [m5[m5["symbol"].isin(["C_STEADY", "C_DUMP"])]]
    ldr_m5 = m5[m5["symbol"] == "LDR"]
    for anc in extra_anchors:
        cp = ldr_m5.copy()
        cp["symbol"] = anc
        m5_parts.append(cp)
    pd.concat(m5_parts, ignore_index=True).to_parquet(tmp_path / "minute5_bars.parquet", index=False)

    data_dir = tmp_path / "data_meta"
    data_dir.mkdir()
    pd.DataFrame([("C_STEADY", "稳步概念"), ("C_DUMP", "跳水概念")],
                 columns=["code", "name"]).to_csv(data_dir / "concept_catalog.csv", index=False)
    out_oos = tmp_path / "oos_out"

    monkeypatch.setattr(sd.config, "CACHE_DIR", tmp_path, raising=False)
    monkeypatch.setattr(sd.config, "DATA_DIR", data_dir, raising=False)
    monkeypatch.setattr(sd, "OUT_DIR", out_oos, raising=False)
    monkeypatch.setattr(sd, "TRACKS", {"D3": ["399001.SZ", "399303.SZ", "000688.SH"],
                                       "D2": ["399001.SZ", "000852.SH"]})
    monkeypatch.setattr(sd, "update_daily", lambda *a, **kw: pytest.fail("offline 模式严禁触发 update_daily"))
    monkeypatch.setattr(sd, "topup_minute_for_window",
                        lambda *a, **kw: pytest.fail("offline 模式严禁触发 topup_minute_for_window"))

    oos_start = str(close_all.index[12].date())
    end_date = str(close_all.index[-1].date())
    argv_bak = sys.argv
    sys.argv = ["signal_daily.py", "--date", end_date, "--oos-start", oos_start,
                "--offline", "--no-publish"]
    try:
        rc = sd.main()
    finally:
        sys.argv = argv_bak
    assert rc == 0

    snap_text = (out_oos / "production_snapshot.json").read_text(encoding="utf-8")
    assert "NaN" not in snap_text
    snap = json.loads(snap_text)
    for tr in ("D3", "D2"):
        assert "minute_ohlc_fallback" in snap["tracks"][tr]["stats"]
        assert snap["tracks"][tr]["holding"] == "C_STEADY"
