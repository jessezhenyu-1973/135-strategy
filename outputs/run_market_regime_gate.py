#!/usr/bin/env python3
"""② 大盘状态门控总敞口回测

假设: 新开仓需要大盘(沪深300)处于健康状态, 否则暂停新买入(存量仍按ATR吊灯止损离场)。
这不是个股级信号过滤(那类已被四轮实验否决), 而是组合层总敞口的择时门控——全新维度, 未验证过。

门控规则 G (可配):
  - G_none : 始终允许开新仓(=V18基线)
  - G_ma55 : 沪深300 收盘价 >= MA55 才允许开新仓
  - G_bread: 市场宽度(股票池中收盘>各自MA55 的比例) >= 40% 才允许开新仓
  - G_both : G_ma55 且 G_bread

成本口径固定为②的 S2 现实成本(费万8 + 滑点千一), 与滑点压测可比。

用法: python3 run_market_regime_gate.py [--gate all]
输出: outputs/market_regime_gate_report.md
"""
import os
import sys
import pickle
import argparse
from collections import defaultdict

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from run_param_sensitivity import get_hs300_codes, get_stock_history
from run_slippage_stress import load_datasets, get_segments, simulate, expectancy

CACHE = os.path.join(HERE, '_stress_cache_datasets.pkl')


def simulate_gated(all_segments, prices, calendar, bench_close, allow_by_date,
                   cash0=1e6, max_pos=5, fee=0.0008, slip=0.001):
    """在 simulate 的事件重放上叠加 allow_by_date[date]=True/False 开仓门控。"""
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
    skipped = 0
    for d in calendar:
        for typ, code, s in events.get(d, []):
            if typ == 'sell' and code in holdings:
                h = holdings.pop(code)
                fill = s['exit_price'] * (1 - slip) / (1 + fee)
                cash += h['shares'] * fill
                trades.append({'code': code, 'entry_date': h['entry_date'], 'exit_date': d,
                               'buy_fill': h['buy_fill'], 'sell_fill': fill,
                               'pnl_pct': (fill / h['buy_fill'] - 1) * 100})
        for typ, code, s in events.get(d, []):
            if typ != 'buy' or code in holdings or len(holdings) >= max_pos:
                continue
            if not allow_by_date.get(d, True):
                skipped += 1
                continue
            px = prices[code].get(d)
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
            holdings[code] = {'buy_fill': buy_fill, 'shares': shares, 'entry_date': d}
        eq = cash + sum(h['shares'] * prices[c].get(d, h['buy_fill']) * (1 - slip)
                        for c, h in holdings.items())
        equity_curve.append((d, eq))
    final = equity_curve[-1][1] if equity_curve else cash0
    peak, maxdd = -1e18, 0
    for _, eq in equity_curve:
        peak = max(peak, eq)
        maxdd = max(maxdd, (peak - eq) / peak)
    n = len(trades)
    wins = sum(1 for t in trades if t['pnl_pct'] > 0)
    return {'total_return': round((final - cash0) / cash0 * 100, 2),
            'n_trades': n, 'win_rate': round(wins / n * 100, 1) if n else 0,
            'max_drawdown': round(maxdd * 100, 2),
            'skipped_signals': skipped,
            'trades': trades}


def fetch_bench_tencent(code='sh000300', start='2022-06-01', end='2026-08-13'):
    """腾讯K线API取指数日线(无前复权需求, 指数即原始点位)。"""
    import json as _json
    import urllib.request
    url = (f"https://ifzq.gtimg.cn/appstock/app/fqkline/get?"
           f"param={code},day,{start},{end},1000,qfq")
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0'})
    d = _json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
    node = d['data'][code]
    rows = node.get('qfqday') or node.get('day') or []
    out = {}
    for r in rows:
        out[str(r[0]).replace('-', '')] = float(r[2])  # close
    return out


def build_gates(datasets, calendar):
    """返回 {gate_name: {date: allow_bool}}。bench_close 用沪深300指数(腾讯K线)。"""
    bench = fetch_bench_tencent()
    # MA55 基于指数收盘序列(按日期排序)
    ds = sorted(bench)
    closes = [bench[d] for d in ds]
    ma55 = {}
    for i in range(54, len(ds)):
        ma55[ds[i]] = sum(closes[i - 54:i + 1]) / 55.0
    # 市场宽度: 池内 收盘>MA55 的比例
    breadth = {}
    above_cnt = defaultdict(int)
    tot_cnt = defaultdict(int)
    for code, df in datasets.items():
        ma55s = df['close'].rolling(55).mean()
        a = (df['close'] > ma55s)
        for d, ok in zip(df.index.strftime('%Y%m%d'), a):
            tot_cnt[d] += 1
            if ok:
                above_cnt[d] += 1
    for d in tot_cnt:
        breadth[d] = above_cnt[d] / tot_cnt[d] if tot_cnt[d] else 0

    g = {'G_none': {}, 'G_ma55': {}, 'G_bread': {}, 'G_both': {}}
    n_na = 0
    for d in calendar:
        bc, bm = bench.get(d), ma55.get(d)
        if bc is None or bm is None:
            n_na += 1
            ma_ok = True  # 指数数据缺失日保守放行
        else:
            ma_ok = bc >= bm
        br_ok = breadth.get(d, 0.5) >= 0.40
        g['G_none'][d] = True
        g['G_ma55'][d] = bool(ma_ok)
        g['G_bread'][d] = bool(br_ok)
        g['G_both'][d] = bool(ma_ok and br_ok)
    cov = (len(calendar) - n_na) / len(calendar)
    return g, round(cov * 100, 1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--gate', default='all')
    args = ap.parse_args()
    datasets = load_datasets()
    segs = get_segments(datasets)
    prices = {c: dict(zip(df.index.strftime('%Y%m%d'), df['close']))
              for c, df in datasets.items()}
    calendar = sorted(set(d for df in datasets.values() for d in df.index.strftime('%Y%m%d')))
    gates, cov = build_gates(datasets, calendar)
    print(f"沪深300 覆盖 {cov}% 交易日")

    rows = []
    for name in ['G_none', 'G_ma55', 'G_bread', 'G_both']:
        r = simulate_gated(segs, prices, calendar, None, gates[name])
        ratio = round(r['total_return'] / r['max_drawdown'], 2) if r['max_drawdown'] else 0
        rows.append((name, r, ratio))
        print(f"{name:<8} 收益{r['total_return']:>7.2f}% 回撤{r['max_drawdown']:>6.2f}% "
              f"比值{ratio:>6.2f} 笔数{r['n_trades']:>3} 挡掉的信号{r['skipped_signals']}")

    rep = os.path.join(HERE, 'market_regime_gate_report.md')
    desc = {'G_none': '无门控(基线)', 'G_ma55': '沪深300收盘≥MA55',
            'G_bread': '市场宽度≥40%', 'G_both': '两者都要'}
    with open(rep, 'w') as f:
        f.write("# ② 大盘状态门控总敞口回测 (S2现实成本: 费万8+滑点千一)\n\n")
        f.write(f"- 股票池 {len(datasets)} 只, 窗口 2023-01~2026-08\n")
        f.write(f"- 门控只挡【新开仓】, 存量持仓仍按 ATR 吊灯止损离场\n\n")
        f.write("| 门控 | 含义 | 总收益% | 最大回撤% | 收益/回撤 | 平仓笔数 | 挡掉买入信号 |\n")
        f.write("|---|---|---|---|---|---|---|\n")
        for name, r, ratio in rows:
            f.write(f"| {name} | {desc[name]} | {r['total_return']} | {r['max_drawdown']} | "
                    f"{ratio} | {r['n_trades']} | {r['skipped_signals']} |\n")
    print(f"报告: {rep}")


if __name__ == '__main__':
    main()
