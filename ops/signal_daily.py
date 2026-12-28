"""样本外验证每日 runner（docs/ops/oos-validation-design.md，2026-09-22 启动）。

**V4.4 切换（2026-09-29 用户裁决选项 B）**：四轨即日切换 T+1 开盘成交
口径（spec/v44-open-exec-plan.md §四），评价期重启——OOS 起点由
2026-09-22 重置为 2026-09-29（空仓起步），预注册判据（≥60 信号日）从新
起点重新计数；旧收盘口径纸面产物归档于 outputs/oos_archive_close/。

**V4.5 升级（2026-12-28 用户裁决）**：启用尾盘五分钟微结构毒流折扣重排
（`micro_toxic_alpha=0.20`，spec/v45-micro-rerank-plan.md）；原 V4.4 纸面
产物完整备份归档于 outputs/oos_archive_v44/，当前账单自 2026-09-29 按 V4.5
冻结参数与本地五分钟开高低收缓存重放对齐。

用法（每日收盘后）：
    conda run -n resonance python ops/signal_daily.py            # 全部正式与生产并行轨
    conda run -n resonance python ops/signal_daily.py --date 2026-09-23
    conda run -n resonance python ops/signal_daily.py --track A9   # 单轨
    conda run -n resonance python ops/signal_daily.py --date 2026-12-25 --offline --no-publish

流程（每轨）：
1. 增量日线：缓存全部 codes 补至 --date（iFinD history_data，10/批；--offline 时跳过）；
2. 自愈分钟：OOS 窗内每日 Top5+领先的尾盘 24bar 需求检查，缺失即补采
   （下午盘省配额口径；微盘股无 HF 覆盖跳过；--offline 时跳过）；
3. 无状态重放：V3Backtester 自 OOS 起点（2026-09-29，空仓起步）重放至
   --date，冻结参数（设计文档 §二）；
4. 落盘：outputs/oos/trades_{track}.csv（逐日动作与指令）、nav_{track}.csv、
   控制台输出当日指令（T 信号 → T+1 开盘执行，V4.5 口径）。

幂等：重跑同一天结果逐位一致（无状态重放）；分钟补齐有 nocover 名单防重试。
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pandas as pd  # noqa: E402

from resonance import config  # noqa: E402
from resonance.ifind import fetch_history_data, fetch_minute_bars  # noqa: E402
from resonance.v3 import MinuteBarProvider, V3Params, V3Backtester, V3Signals  # noqa: E402

OOS_START = "2026-09-29"  # V4.4 评价期重启起点（2026-09-29 用户裁决 B；旧值 2026-09-22 归档）
OUT_DIR = config.OUTPUTS_DIR / "oos"
POOL13 = ["883957.TI", "700050.TI", "000680.SH", "399006.SZ", "000688.SH", "000016.SH",
          "899050.BJ", "932000.CSI", "000300.SH", "000905.SH", "000852.SH", "399303.SZ",
          "000015.SH", "000001.SH", "399001.SZ"]
# C1 = 固定深证成指锚（单锚冠军对照）；D3 = V4.3 生产口径（三锚动选，
# docs/spec/v43-best-plan.md，2026-09-23 用户决策）；D2 = 用户 2026-10-05
# 指令加入的生产并行纸面轨（深证成指+中证1000，不改变正式四轨判据）。
TRACKS = {"D3": list(config.V43_ANCHOR_POOL),
          "D2": ["399001.SZ", "000852.SH"],
          "A9": list(config.V41_BROAD_POOL), "B13": POOL13, "C1": ["399001.SZ"],
          # 分净值对照轨（站点净值页用，参数同冻结值，纯加法不影响预注册四轨）
          "G2": ["399303.SZ"], "K5": ["000688.SH"]}
# 无 HF 覆盖跳过名单（2026-09-25 补 932000.CSI：同请求对照复核 0 bar）。
# 两码已退役（config.RETIRED_NO_HF_CODES，用户指令禁用于新实验）；B13 为
# 预注册冻结轨不改池名单，其领先日按预注册降级回退日线排序。
NO_HF_COVER = {"700050.TI", "932000.CSI"}
# 冻结参数（oos-validation-design §二；改任何一项实验作废）。
# 2026-09-29 随 V4.4 选项 B 重冻结：成交时点收盘→开盘（评价期同步重启）；
# 2026-12-28 随 V4.5 重冻结：启用尾盘五分钟毒流折扣重排 micro_toxic_alpha=0.20
# （旧 V4.4 账单归档于 outputs/oos_archive_v44/）。
FROZEN = V3Params(topk=3, daily_top=5, hl_source="leader", cost_bp=10.0,
                  exec_price="open", micro_toxic_alpha=0.20)


# ---------------------------------------------------------------- 数据 -- 

def update_daily(end_date: str) -> None:
    """缓存全部 codes 的日线补至 end_date（断点：各 code 最后缓存日+1）。"""
    f = config.CACHE_DIR / "daily_bars.parquet"
    bars = pd.read_parquet(f)
    have_last = bars.groupby("symbol")["date"].max()
    # 补采窗口起点 = 活跃 code（末日 ≥ 全局末日−7 天）的最小末日 + 1：
    # 用 min 而非 max，保证部分批次失败后重跑能补齐落后 code（keep="last"
    # 幂等覆盖已有行）；长期停滞的僵死 code 剔除出采集集并上报。
    cutoff = pd.Timestamp(have_last.max()) - pd.Timedelta(days=7)
    active = have_last[pd.to_datetime(have_last) >= cutoff]
    lagged = sorted(set(have_last.index) - set(active.index))
    if lagged:
        print(f"[daily] 警告：{len(lagged)} 个 code 停滞 >7 天，跳过补采：{lagged[:8]}{'…' if len(lagged) > 8 else ''}")
    start = (pd.Timestamp(active.min()) + pd.Timedelta(days=1)).strftime("%Y-%m-%d")
    if start > end_date:
        print(f"[daily] 已是最新（{have_last.max()} ≥ {end_date}）")
        return
    codes = sorted(bars["symbol"].unique())
    print(f"[daily] 补采 {len(codes)} codes × {start}~{end_date}")
    frames = []
    for i in range(0, len(codes), 10):
        chunk = codes[i : i + 10]
        for attempt in range(3):
            try:
                frames.extend(fetch_history_data(chunk, start, end_date))
                break
            except Exception as ex:  # noqa: BLE001
                print(f"  批 {chunk[0]}~ 重试 {attempt + 1}: {str(ex)[:100]}")
                time.sleep(3.0)
        else:
            raise RuntimeError(f"日线补采失败：{chunk}")
        time.sleep(0.4)
    if frames:
        new = pd.concat(frames, ignore_index=True)
        out = pd.concat([bars, new], ignore_index=True)
        # keep="last"：重采覆盖旧行（2026-09-23 事故教训——盘中跑一次写入
        # 昨收快照后，收盘后重跑因保旧行无法修复）
        out = out.drop_duplicates(subset=["symbol", "date"], keep="last").sort_values(
            ["symbol", "date"]).reset_index(drop=True)
        out.to_parquet(f, index=False)
        got_days = pd.to_datetime(new["date"]).dt.date.nunique()
        print(f"[daily] +{len(new)} 行（{got_days} 个交易日）写回")


def topup_minute_for_window(close_all, concepts, pool, end_date) -> int:
    """OOS 窗内（OOS_START..end_date）每日 Top5+领先的尾盘 24bar 自愈补齐。"""
    f = config.CACHE_DIR / "minute5_bars.parquet"
    m5 = pd.read_parquet(f)
    m5["datetime"] = pd.to_datetime(m5["datetime"])
    prov = MinuteBarProvider(m5.pivot(index="datetime", columns="symbol", values="close").sort_index())
    nocover_f = config.CACHE_DIR / "oos_nocover.json"
    nocover: set[str] = set(json.loads(nocover_f.read_text())) if nocover_f.exists() else set()

    sig = V3Signals(close_all, concepts, pool, "883957.TI", FROZEN)
    cal = close_all.index
    s0 = cal.searchsorted(pd.Timestamp(OOS_START))
    s1 = cal.searchsorted(pd.Timestamp(end_date), side="right")
    # 新鲜度按"当日是否有 bar"判（2026-09-23 事故教训——window_span 跨日取到
    # 4 个交易日前旧 bar，非空误判为已覆盖，当日尾盘 24bar 从未被采到）
    have_day = set(zip(m5["symbol"], m5["datetime"].dt.normalize()))
    need: dict[str, set[str]] = {}
    for i in range(s0, s1):
        if not (sig.has_leader[i] and sig.gate[i]):
            continue
        r = sig.ranking(i)
        if r.empty:
            continue
        d = cal[i]
        leader = pool[sig.leader_idx[i]]
        for c in list(r["concept"].head(FROZEN.daily_top)) + [leader]:
            if c in NO_HF_COVER and c == leader:
                continue
            if (c, pd.Timestamp(d).normalize()) not in have_day and c not in nocover:
                need.setdefault(c, set()).add(str(d.date()))
    if not need:
        return 0
    print(f"[minute] 自愈补采 {len(need)} codes（尾盘 24bar 口径）")
    frames = []
    for c, days in sorted(need.items()):
        for day in sorted(days):
            try:
                df = fetch_minute_bars([c], day, day, interval="5", day_start="12:00:00")
            except Exception as ex:  # noqa: BLE001
                print(f"  {c} {day} 失败：{str(ex)[:100]}")
                continue
            if len(df) == 0:
                nocover.add(c)
            else:
                frames.append(df)
            time.sleep(0.3)
    if frames:
        new = pd.concat(frames, ignore_index=True)
        out = pd.concat([m5, new], ignore_index=True)
        # keep="last"：全指标新行覆盖旧 close-only 行（与日线路径同口径）
        out = out.drop_duplicates(subset=["symbol", "datetime"], keep="last").sort_values(
            ["symbol", "datetime"]).reset_index(drop=True)
        out.to_parquet(f, index=False)
        print(f"[minute] +{len(new)} bar 写回")
    nocover_f.write_text(json.dumps(sorted(nocover)))
    return len(frames)


# ---------------------------------------------------------------- 重放 -- 

def load_wide():
    bars = pd.read_parquet(config.CACHE_DIR / "daily_bars.parquet")
    catalog = pd.read_csv(config.DATA_DIR / "concept_catalog.csv")
    sym_set = set(bars["symbol"].unique())
    concepts = [c for c in catalog["code"] if c in sym_set]
    close_all = bars.pivot(index="date", columns="symbol", values="close").sort_index()
    close_all.index = pd.to_datetime(close_all.index)
    # V4.4：开盘价宽表（引擎开盘成交用；与 close_all 同构）
    open_all = bars.pivot(index="date", columns="symbol", values="open").sort_index()
    open_all.index = pd.to_datetime(open_all.index)
    return close_all, open_all, concepts


def load_minute_provider() -> MinuteBarProvider:
    """加载本地五分钟缓存并构造含开高低收宽表的 MinuteBarProvider。"""
    m5 = pd.read_parquet(config.CACHE_DIR / "minute5_bars.parquet")
    return MinuteBarProvider.from_long(m5)


def _serial_pending(pending: dict | None) -> dict | None:
    """把窗口末指令转换为 JSON 安全数据；不改变引擎成交语义。"""
    if not pending:
        return None
    out = dict(pending)
    if "signal_date" in out:
        out["signal_date"] = str(pd.Timestamp(out["signal_date"]).date())
    return out


def build_track_snapshot(bt: V3Backtester, out: dict, names: dict[str, str]) -> dict:
    """生成生产快照：持仓、仓位、滞后指令、锚筛选与最终候选榜。"""
    date = out["nav_curve"].index[-1]
    i = bt.close.index.get_loc(date)
    daily = bt.sig.ranking(i).head(FROZEN.daily_top)
    final = bt._final_ranking(i, date, {})
    final_rank = {c: j + 1 for j, c in enumerate(final["concept"])}

    candidates = []
    for _, row in daily.iterrows():
        code = str(row["concept"])
        candidates.append({
            "code": code, "name": names.get(code, code),
            "daily_score": round(float(row["score"]), 6),
            "final_rank": final_rank.get(code),
            "minute_score": (round(float(final.loc[final["concept"] == code, "score"].iloc[0]), 6)
                             if code in final_rank else None),
        })

    anchors = []
    for code in bt.broad:
        series = bt.close[code].iloc[: i + 1]
        anchors.append({
            "code": code, "name": names.get(code, code),
            "return_10d": round(float(series.iloc[-1] / series.iloc[-11] - 1.0), 6),
            "return_3d": round(float(series.iloc[-1] / series.iloc[-4] - 1.0), 6),
            "selected": bool(bt.sig.has_leader[i]
                             and bt.broad[bt.sig.leader_idx[i]] == code),
        })

    raw_holding = out["holdings"]["holding"].iloc[-1]
    holding = str(raw_holding) if pd.notna(raw_holding) and raw_holding else None
    pending = _serial_pending(out.get("pending"))
    return {
        "signal_date": str(date.date()),
        "execution": "T+1 开盘",
        "holding": holding,
        "holding_name": names.get(holding, holding) if holding else None,
        "position_weight": 1.0 if holding else 0.0,
        "pending": pending,
        "leader": (bt.broad[bt.sig.leader_idx[i]] if bt.sig.has_leader[i] else None),
        "gate_pass": bool(bt.sig.gate[i]),
        "half_life": float(bt.sig.hl[i]),
        "anchors": anchors,
        "candidates": candidates,
        "stats": {k: int(out["stats"].get(k, 0)) for k in (
            "entries", "switches", "exits", "stop_count", "flat_days",
            "minute_layer_days", "minute_fallback_leader",
            "minute_excluded", "minute_fallback_sparse",
            "minute_ohlc_fallback")},
    }


def replay_track(
    track: str,
    pool: list[str],
    end_date: str,
    *,
    offline: bool = False,
    market_cache: tuple | None = None,
) -> dict:
    if market_cache is not None:
        close_all, open_all, concepts, prov = market_cache
    else:
        close_all, open_all, concepts = load_wide()
        if not offline:
            topup_minute_for_window(close_all, concepts, pool, end_date)
        prov = load_minute_provider()

    bt = V3Backtester(close_all, concepts, broad_codes=pool, params=FROZEN,
                      minute_bars_provider=prov, open_all=open_all)
    out = bt.run(OOS_START, end_date)
    catalog = pd.read_csv(config.DATA_DIR / "concept_catalog.csv")
    names = dict(zip(catalog["code"], catalog["name"]))
    names.update(config.V43_ANCHOR_POOL)
    names.update({"000852.SH": "中证1000"})
    out["snapshot"] = build_track_snapshot(bt, out, names)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    trades = out["trades"]
    trades.to_csv(OUT_DIR / f"trades_{track}.csv", index=False)
    out["nav_curve"].to_csv(OUT_DIR / f"nav_{track}.csv")
    return out


def main() -> int:
    import argparse

    from resonance.backtest import perf_stats

    ap = argparse.ArgumentParser()
    ap.add_argument("--date", default=str(pd.Timestamp.now().date()))
    ap.add_argument("--track", choices=list(TRACKS), default=None)
    ap.add_argument("--oos-start", default=None,
                    help="OOS 起点覆盖（仅限机制测试/起点顺延；正式实验用默认 2026-09-29 = V4.4 重启起点）")
    ap.add_argument("--offline", action="store_true",
                    help="只读本地缓存离线重放，不发起任何日线或分钟外网补采")
    ap.add_argument("--no-publish", action="store_true",
                    help="只写账户与快照，不发布站点（补跑和诊断用）")
    args = ap.parse_args()

    global OOS_START
    if args.oos_start:
        OOS_START = args.oos_start

    # 盘中硬闸（2026-09-23 事故教训：11:29 运行使 iFinD 当日"收盘"返回昨收/
    # NaN，整行假数据入库且旧去重逻辑不可覆盖）
    now = pd.Timestamp.now()
    if not args.offline and str(now.date()) == args.date and now.hour * 60 + now.minute < 15 * 60 + 5:
        print("拒绝盘中运行：当日未收盘，iFinD 会以昨收/NaN 污染日线缓存。"
              "请在 15:05 后运行，或 --date 指定已收盘日期。")
        return 2

    market_cache = None
    if not args.offline:
        update_daily(args.date)
    else:
        close_all, open_all, concepts = load_wide()
        prov = load_minute_provider()
        market_cache = (close_all, open_all, concepts, prov)

    snapshots: dict[str, dict] = {}
    for track, pool in TRACKS.items():
        if args.track and track != args.track:
            continue
        out = replay_track(track, pool, args.date, offline=args.offline,
                           market_cache=market_cache)
        snapshots[track] = out["snapshot"]
        trades = out["trades"]
        nav = out["nav_curve"]
        st = perf_stats(nav)
        print(f"\n===== 轨 {track}（{len(nav)} 信号日，OOS {nav.index[0].date()}~{nav.index[-1].date()}）=====")
        print(f"纸面净值（10bp）: {st['total_return']:+.2%} | 回撤 {st['max_drawdown']:.2%} | 夏普 {st['sharpe']:.2f}")
        print(f"换仓 {out['stats']['position_changes']} | 止损 {out['stats']['stop_count']} | "
              f"分钟层日 {out['stats'].get('minute_layer_days', 0)} "
              f"(回退L {out['stats'].get('minute_fallback_leader', 0)} / "
              f"剔除 {out['stats'].get('minute_excluded', 0)} / "
              f"OHLC回退 {out['stats'].get('minute_ohlc_fallback', 0)})")
        if len(trades):
            last = trades.iloc[-1]
            holding = out["holdings"]["holding"].iloc[-1]
            print(f"最新动作: {last['date'].date()} {last['type']} {last['from']}→{last['to']} @ {last['price']:.2f}")
            print(f"当前持仓: {holding or '空仓'}")
        else:
            print("尚无交易动作（空仓等待信号）")
        print(f"[OK] 落盘 {OUT_DIR}/trades_{track}.csv / nav_{track}.csv")
    if {"D3", "D2"}.issubset(snapshots):
        production = {
            "version": 1,
            "generated_at": pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S"),
            "oos_start": OOS_START,
            "tracks": {tr: snapshots[tr] for tr in ("D3", "D2")},
        }
        (OUT_DIR / "production_snapshot.json").write_text(
            json.dumps(production, ensure_ascii=False, indent=2), encoding="utf-8")
    else:
        print("[snapshot] 单轨补跑不覆盖生产快照")
    # 发布层：产物 → site/public/data/*.json → git push（失败不影响已落盘信号）
    if args.no_publish:
        print("[publish] 已按 --no-publish 跳过")
        return 0
    try:
        from ops.publish_site import main as publish_main
        rc = publish_main([])
        if rc != 0:
            print("[publish] 发布未完成（站点停在上一版），信号数据本身已落盘")
            return 1
    except Exception as ex:  # noqa: BLE001
        print(f"[publish] 异常：{ex}（站点停在上一版）")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
