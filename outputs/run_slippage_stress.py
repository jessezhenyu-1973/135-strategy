#!/usr/bin/env python3
"""④ 滑点/成本压测: V18-ATR 组合层在含摩擦成本下的真实表现

背景: 原 run_joint_validation.py 的组合重放层(portfolio_simulate)买卖均用原始
收盘价, 未含任何佣金/滑点(backtrader 的 0.1% 佣金只作用于单票段提取层, 不传导)。
本脚本在组合重放层加入成本模型, 情景矩阵:

  S0 复现基线   fee=0.000  slip=0.000   (应≈官方 +21.01% / dd 12.91%)
  S1 单佣金口径 fee=0.001  slip=0.000   (对齐单票层 backtrader 的 0.1%)
  S2 现实      fee=0.0008 slip=0.001   (佣金万一+印花过户均摊≈万8 + 千一滑点)
  S3 严酷      fee=0.0008 slip=0.003   (小盘开盘滑点千三)

用法: python3 run_slippage_stress.py [--cache-only]
输出: outputs/slippage_stress_report.md + outputs/trade_ledger_backtest.json
"""
import os
import sys
import json
import pickle
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from run_param_sensitivity import get_hs300_codes, get_stock_history
from run_joint_validation import extract_segments

CACHE = os.path.join(HERE, '_stress_cache_datasets.pkl')
SEGCACHE = os.path.join(HERE, '_stress_cache_segments.pkl')


def load_datasets():
    if os.path.exists(CACHE):
        with open(CACHE, 'rb') as f:
            return pickle.load(f)
    codes = get_hs300_codes(300)
    print(f"成分股 {len(codes)} 只, 逐只拉前复权K线(20230101-20260813)...")
    datasets = {}
    for i, c in enumerate(codes, 1):
        df = get_stock_history(c)
        if df is not None and len(df) > 80:
            datasets[c] = df
        if i % 40 == 0:
            print(f"  {i}/{len(codes)}")
    with open(CACHE, 'wb') as f:
        pickle.dump(datasets, f)
    print(f"可用 {len(datasets)} 只, 已缓存 {CACHE}")
    return datasets


def get_segments(datasets):
    if os.path.exists(SEGCACHE):
        with open(SEGCACHE, 'rb') as f:
            return pickle.load(f)
    segs = {}
    for i, (code, df) in enumerate(sorted(datasets.items()), 1):
        segs[code] = extract_segments(df, 'atr')
        if i % 50 == 0:
            print(f"  段提取 {i}/{len(datasets)}")
    with open(SEGCACHE, 'wb') as f:
        pickle.dump(segs, f)
    return segs


def simulate(all_segments, prices_by_code, calendar, cash0=1e6, max_pos=5,
             fee=0.0, slip=0.0):
    """事件驱动重放。买入 fill = px*(1+slip)*(1+fee); 卖出 fill = px*(1-slip)/(1+fee)。"""
    from collections import defaultdict
    cash = cash0
    holdings = {}
    trades = []
    equity_curve = []
    events = defaultdict(list)
    for code, segs in all_segments.items():
        for s in segs:
            events[s['entry_date']].append(('buy', code, s))
            if s['exit_date']:
                events[s['exit_date']].append(('sell', code, s))
    for d in calendar:
        for typ, code, s in events.get(d, []):
            if typ == 'sell' and code in holdings:
                h = holdings.pop(code)
                fill = s['exit_price'] * (1 - slip) / (1 + fee)
                cash += h['shares'] * fill
                pnl_pct = (fill / h['buy_fill'] - 1) * 100
                trades.append({'code': code, 'entry_date': h['entry_date'],
                               'exit_date': d, 'buy_fill': round(h['buy_fill'], 4),
                               'sell_fill': round(fill, 4), 'pnl_pct': round(pnl_pct, 2)})
        for typ, code, s in events.get(d, []):
            if typ != 'buy' or code in holdings or len(holdings) >= max_pos:
                continue
            px = prices_by_code[code].get(d)
            if not px:
                continue
            alloc = cash * 0.10
            if alloc < px * 10:
                continue
            buy_fill = px * (1 + slip) * (1 + fee)
            shares = int(alloc / buy_fill)
            if shares <= 0:
                continue
            cash -= shares * buy_fill
            holdings[code] = {'buy_fill': buy_fill, 'shares': shares,
                              'entry_date': d}
        eq = cash + sum(h['shares'] * prices_by_code[c].get(d, h['buy_fill'])
                        * (1 - slip) for c, h in holdings.items())
        equity_curve.append((d, eq))
    final = equity_curve[-1][1] if equity_curve else cash0
    # 期末未平仓头寸: 以末日收盘估值记为 MTM 虚拟平仓(仅入账本, 不计入已平仓统计)
    if equity_curve:
        last_d = equity_curve[-1][0]
        for code, h in holdings.items():
            px = prices_by_code[code].get(last_d, h['buy_fill'])
            fill = px * (1 - slip) / (1 + fee)
            trades.append({'code': code, 'entry_date': h['entry_date'],
                           'exit_date': 'MTM', 'buy_fill': round(h['buy_fill'], 4),
                           'sell_fill': round(fill, 4),
                           'pnl_pct': round((fill / h['buy_fill'] - 1) * 100, 2)})
    peak, maxdd = -1e18, 0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        maxdd = max(maxdd, (peak - eq) / peak)
    n_all = len(trades)
    closed = [t['pnl_pct'] for t in trades if t['exit_date'] != 'MTM']
    n = len(closed)
    wins = sum(1 for p in closed if p > 0)
    return {'total_return': round((final - cash0) / cash0 * 100, 2),
            'n_trades': n, 'n_open_mtm': n_all - n,
            'win_rate': round(wins / n * 100, 1) if n else 0,
            'max_drawdown': round(maxdd * 100, 2),
            'trades': trades}


def expectancy(trades):
    """滚动期望值 E = 胜率×平均盈利 − 败率×平均亏损 (单笔%口径)"""
    closed = [t['pnl_pct'] for t in trades]
    if not closed:
        return None
    gains = [p for p in closed if p > 0]
    losses = [p for p in closed if p <= 0]
    p = len(gains) / len(closed)
    avg_g = sum(gains) / len(gains) if gains else 0.0
    avg_l = -sum(losses) / len(losses) if losses else 0.0
    return round(p * avg_g - (1 - p) * avg_l, 3)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--cache-only', action='store_true')
    args = ap.parse_args()

    datasets = load_datasets()
    if args.cache_only:
        return
    segs = get_segments(datasets)
    prices = {c: dict(zip(df.index.strftime('%Y%m%d'), df['close']))
              for c, df in datasets.items()}
    calendar = sorted(set(d for df in datasets.values()
                          for d in df.index.strftime('%Y%m%d')))

    scen = [('S0 复现基线', 0.0, 0.0),
            ('S1 单佣金0.1%', 0.001, 0.0),
            ('S2 现实 费万8+滑点千一', 0.0008, 0.001),
            ('S3 严酷 费万8+滑点千三', 0.0008, 0.003)]
    rows, ledger = [], None
    for name, fee, slip in scen:
        r = simulate(segs, prices, calendar, fee=fee, slip=slip)
        ratio = round(r['total_return'] / r['max_drawdown'], 2) if r['max_drawdown'] else 0
        rows.append((name, r, ratio))
        if fee == 0.0008 and slip == 0.001:
            ledger = r
        print(f"{name:<22} 收益{r['total_return']:>8.2f}%  回撤{r['max_drawdown']:>6.2f}% "
              f"比值{ratio:>6.2f}  笔数{r['n_trades']}  胜率{r['win_rate']}%")

    rep = os.path.join(HERE, 'slippage_stress_report.md')
    with open(rep, 'w') as f:
        f.write("# ④ V18-ATR 组合层滑点/成本压测\n\n")
        f.write(f"- 股票池: 沪深300 可用 {len(datasets)} 只, 窗口 2023-01~2026-08, 前复权\n")
        f.write("- 退出: ATR吊灯2.5×ATR14; 组合: 10%×5只先到先得\n\n")
        f.write("| 情景 | 总收益% | 最大回撤% | 收益/回撤 | 平仓笔数 | 胜率% | 期望值E(%/笔) |\n")
        f.write("|---|---|---|---|---|---|---|\n")
        for name, r, ratio in rows:
            f.write(f"| {name} | {r['total_return']} | {r['max_drawdown']} | {ratio} "
                    f"| {r['n_trades']} | {r['win_rate']} | {expectancy(r['trades'])} |\n")
    print(f"报告: {rep}")

    if ledger:
        out = os.path.join(HERE, 'trade_ledger_backtest.json')
        with open(out, 'w') as f:
            json.dump({'scheme': 'V18-ATR S2现实成本', 'window': '20230101-20260813',
                       'expectancy_per_trade_pct': expectancy(ledger['trades']),
                       'trades': ledger['trades']}, f, ensure_ascii=False, indent=1)
        print(f"交易账本(S2口径 {len(ledger['trades'])} 笔): {out}")


if __name__ == '__main__':
    main()
