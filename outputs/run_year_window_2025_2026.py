#!/usr/bin/env python3
"""V18-ATR 按自然年切窗回测: 2025 / 2026 / 2025-2026 连续

口径完全沿用 2026-12-20 ATR退出重验研究(该研究已作废 README 的 +21%):
- 信号入场: 复刻 JointStrategy._buy_signal, 信号次日收盘建仓(诚实口径)
- 退出: 主口径 E2 实盘现行 roll20+SMA(吊灯 max(high,20)-2.5*SMA(TR,14));
        对照 E1 官方 static+Wilder
- 组合: 10%×5 先到先得, S2 成本(fee万8+滑点千一), 期末 MTM 虚拟平仓
- 切窗规则: 只保留入场日在窗口内的持仓段(每年独立起步、不复用上年资金);
  跨窗 exits 一律按窗口末日收盘 MTM 截断; 连续窗口则跨年持仓自然延续

用法: python3 run_year_window_2025_2026.py
输出: stdout 表格 + outputs/year_window_2025_2026.md + year_window_trades.json
"""
import os
import sys
import json
import pickle
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

DATASETS = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, '_stress_cache_datasets.pkl')
FEE, SLIP = 0.0008, 0.001
ATR_MULT, COOL = 2.5, 10

# ---- 以下 signals/walk/wilder_atr/sma_atr 与 run_atr_exit_revalidation.py 逐字一致,
#      内联复制以免连带 import backtrader/hithink 数据源依赖 ----


def wilder_atr(tr, period=14):
    n = len(tr)
    out = np.full(n, np.nan)
    if n < period:
        return out
    out[period - 1] = tr[:period].mean()
    for i in range(period, n):
        out[i] = (out[i - 1] * (period - 1) + tr[i]) / period
    return out


def sma_atr(tr, period=14):
    return pd.Series(tr).rolling(period).mean().values


def signals(h, l, c, o, v):
    s = pd.Series
    m13 = s(c).rolling(13).mean().values
    m34 = s(c).rolling(34).mean().values
    m55 = s(c).rolling(55).mean().values
    vm5 = s(v).rolling(5).mean().values

    def sh(a, k):
        out = np.full(len(a), np.nan)
        if k < len(a):
            out[k:] = a[:len(a) - k]
        return out
    m13s1, m13s2, m55s1, m55s2, m55s5 = sh(m13, 1), sh(m13, 2), sh(m55, 1), sh(m55, 2), sh(m55, 5)
    m34s1, m34s2 = sh(m34, 1), sh(m34, 2)
    with np.errstate(divide='ignore', invalid='ignore'):
        dn = ((m13 < m34) & (m34 < m55) & (m13s1 < m13s2) & (m13 < m13s1)
              & (m34s1 < m34s2) & (m34 < m34s1) & (m55s1 < m55s2) & (m55 < m55s1))
        decline_ok = ~((m55s5 - m55) / m55s5 > 0.05)
    pre = (~dn) & (c >= m55) & decline_ok
    hx = ((m13s2 <= m13s1) & (m13 > m13s1) & (c > m13) & (c > o)
          & (v > vm5) & (m13 > m34) & (m34 > m55))
    yc = ((c > o) & (o < m55) & (o < m34) & (o < m13)
          & (c > m55) & (c > m34) & (c > m13) & (v > 2 * vm5))
    with np.errstate(divide='ignore', invalid='ignore'):
        mx = np.maximum(np.maximum(m13, m34), m55)
        mn = np.minimum(np.minimum(m13, m34), m55)
        spread = (mx - mn) / mx
        sps = []
        for k in range(5):
            x = np.maximum(np.maximum(sh(m13, k), sh(m34, k)), sh(m55, k))
            n_ = np.minimum(np.minimum(sh(m13, k), sh(m34, k)), sh(m55, k))
            sps.append(np.where(x > 0, (x - n_) / x, np.nan))
        avg_sp = np.nanmean(np.vstack(sps), axis=0)
    jg = ((spread < 0.015) & (avg_sp < 0.02) & (v > 2 * vm5)
          & (c > o) & (c > m13) & (c > m34) & (c > m55))
    sig = pre & (hx | yc | jg)
    sig[:59] = False
    return sig


def walk(seqs, highest_mode, atr_series):
    c, h, atr = seqs['c'], seqs['h'], atr_series
    sig = seqs['sig']
    n = len(c)
    segs = []
    busy_until = -1
    for t0 in np.where(sig)[0]:
        if t0 <= busy_until or t0 >= n - 1:
            continue
        t1 = t0 + 1
        if highest_mode == 'static':
            base = c[t0]
            stopf = lambda t: base - ATR_MULT * atr[t]  # noqa: E731
        else:
            stopf = lambda t: h[max(0, t - 19):t + 1].max() - ATR_MULT * atr[t]  # noqa: E731
        te = None
        for t in range(t1, n):
            a = atr[t]
            if np.isfinite(a) and c[t] < stopf(t):
                te = t
                break
        if te is None:
            segs.append({'entry_date': None, 'exit_date': None, 'exit_price': c[-1],
                         'mtm_open': True, 't1': t1})
            busy_until = n
        else:
            segs.append({'t0': int(t0), 't1': int(t1), 'te': int(te)})
            busy_until = te + COOL
    return segs


def simulate(all_segments, prices_by_code, calendar, cash0=1e6, max_pos=5,
             fee=0.0, slip=0.0):
    """与 run_slippage_stress.simulate 相同(复制以免引入数据源依赖)。"""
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
            'avg_closed_pct': round(float(np.mean(closed)), 2) if closed else 0,
            'best_pct': round(max(closed), 2) if closed else 0,
            'worst_pct': round(min(closed), 2) if closed else 0,
            'equity_curve': equity_curve, 'trades': trades}


def window_segments(raw_by_code, dates_by_code, lo, hi):
    """把全历史段裁剪进 [lo, hi] 窗口: 入场须在窗内; 出窗 exit 转 MTM(末日收盘)."""
    out = {}
    for code, raw in raw_by_code.items():
        dates = dates_by_code[code]
        # 窗口内该票最后一个 bar 的收盘(用于 MTM 截断)
        keep = []
        for r in raw:
            t1 = r['t1']
            d_in = dates[t1]
            if d_in < lo or d_in > hi:
                continue
            if r.get('mtm_open') or dates[r['te']] > hi:
                # 未平仓或出场跨窗 → 按窗口内末日收盘 MTM
                te_win = max(t for t in range(len(dates)) if dates[t] <= hi)
                keep.append({'entry_date': d_in, 'exit_date': None,
                             'exit_price': None, '_mtm_at_te_win': te_win})
            else:
                keep.append({'entry_date': d_in, 'exit_date': dates[r['te']],
                             'exit_price': r['_exit_price']})
        if keep:
            out[code] = keep
    return out


def main():
    with open(DATASETS, 'rb') as f:
        datasets = pickle.load(f)
    all_dates = sorted(set(d for df in datasets.values()
                           for d in df.index.strftime('%Y%m%d')))
    print(f"数据集 {len(datasets)} 只, 日历 {all_dates[0]} ~ {all_dates[-1]}", flush=True)

    # 预计算信号与两条 ATR(全历史, 保证均线预热)
    seqs_all = {}
    for code, df in datasets.items():
        c = df['close'].values.astype('float64')
        h = df['high'].values.astype('float64')
        l = df['low'].values.astype('float64')
        prev_c = np.concatenate([[np.nan], c[:-1]])
        tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
        tr = np.nan_to_num(tr, nan=0.0)
        tr[0] = h[0] - l[0]
        seqs_all[code] = {
            'c': c, 'h': h, 'dates': df.index.strftime('%Y%m%d'),
            'sig': signals(h, l, c, df['open'].values.astype('float64'),
                           df['volume'].values.astype('float64')),
            'atr_w': wilder_atr(tr), 'atr_s': sma_atr(tr),
        }
    n_sig = sum(int(s['sig'].sum()) for s in seqs_all.values())
    print(f"原始信号 bar 数(全史): {n_sig}", flush=True)

    prices_by_code = {code: dict(zip(df.index.strftime('%Y%m%d'), df['close']))
                      for code, df in datasets.items()}

    windows = [('2025 单年', '20250101', '20251231'),
               ('2026 单年(至数据末日)', '20260101', '20261231'),
               ('2025-2026 连续', '20250101', '20261231')]
    rules = [('E2 实盘口径 roll20+SMA', 'roll20', 'atr_s'),
             ('E1 官方口径 static+Wilder', 'static', 'atr_w')]

    results, all_trades = [], {}
    for wname, lo, hi in windows:
        cal = [d for d in all_dates if lo <= d <= hi]
        for rname, hm, ak in rules:
            raw_by_code, dates_by_code = {}, {}
            for code, s in seqs_all.items():
                raw = walk(s, hm, s[ak])
                # 预取 exit_price(c[te]); mtm_open 段用序列末收盘
                out = []
                for r in raw:
                    if r.get('mtm_open'):
                        out.append({'mtm_open': True, 't1': r['t1']})
                    elif r['te'] > r['t1']:
                        out.append({'t1': r['t1'], 'te': r['te'],
                                    '_exit_price': s['c'][r['te']]})
                    # te==t1: 入场日收盘已触发吊灯止损(倒挂单), 组合重放层同日买卖
                    # 会被 sell-before-buy 顺序吞成假 MTM 持仓, 按 0 收益段直接剔除
                raw_by_code[code] = out
                dates_by_code[code] = s['dates']
            segs_w = window_segments(raw_by_code, dates_by_code, lo, hi)
            # MTM 截断段: exit_price 填窗口末日收盘
            for code, segs in segs_w.items():
                dates = dates_by_code[code]
                for s in segs:
                    if s.get('exit_date') is None and '_mtm_at_te_win' in s:
                        s['exit_price'] = datasets[code]['close'].values[s.pop('_mtm_at_te_win')]
            res = simulate(segs_w, prices_by_code, cal, fee=FEE, slip=SLIP)
            results.append((wname, rname, res))
            all_trades[f"{wname}|{rname}"] = res['trades']
            print(f"[{wname}] {rname}: 收益{res['total_return']}% "
                  f"回撤{res['max_drawdown']}% 平仓{res['n_trades']}笔 "
                  f"MTM{res['n_open_mtm']} 胜率{res['win_rate']}% "
                  f"均盈亏{res['avg_closed_pct']}% 最佳{res['best_pct']}% "
                  f"最差{res['worst_pct']}%", flush=True)

    rep = os.path.join(HERE, 'year_window_2025_2026.md')
    with open(rep, 'w', encoding='utf8') as f:
        f.write("# V18-ATR 2025/2026 切窗回测\n\n")
        f.write(f"- 数据集: 沪深300可用 {len(datasets)} 只, 前复权, "
                f"数据范围 {all_dates[0]}~{all_dates[-1]}\n")
        f.write("- 口径: 信号次日收盘入场 / 10%×5 组合 / S2成本(费万8+滑点千一) / 期末MTM\n")
        f.write("- 切窗: 每年独立起步(100万), 只计窗口内入场的段; 跨窗持仓按末日收盘MTM\n\n")
        f.write("| 窗口 | 退出规则 | 组合收益% | 最大回撤% | 收益/回撤 | 平仓笔数 | MTM | 胜率% | 均盈亏%/笔 | 最佳% | 最差% |\n")
        f.write("|---|---|---|---|---|---|---|---|---|---|---|\n")
        for wname, rname, r in results:
            rr = round(r['total_return'] / r['max_drawdown'], 2) if r['max_drawdown'] else 0
            f.write(f"| {wname} | {rname} | {r['total_return']} | {r['max_drawdown']} | {rr} "
                    f"| {r['n_trades']} | {r['n_open_mtm']} | {r['win_rate']} "
                    f"| {r['avg_closed_pct']} | {r['best_pct']} | {r['worst_pct']} |\n")
    print(f"报告: {rep}")
    with open(os.path.join(HERE, 'year_window_trades.json'), 'w', encoding='utf8') as f:
        json.dump(all_trades, f, ensure_ascii=False, indent=1)
    # 资金曲线摘要(主口径 E2)
    print("\nE2 口径年度账本已写 year_window_trades.json")


if __name__ == '__main__':
    main()
