#!/usr/bin/env python3
"""ATR 退出规则重验：回测口径 vs 实盘口径（2×2 因子分解）

背景: run_joint_validation/run_slippage_stress 的段提取里 highest_price 入场后
从不随新高上移(=信号日收盘固定), 且用 bt.ind.ATR(Wilder); 而实盘盯盘/扫描器是
rolling max(high,20) - 2.5*SMA(TR,14) 每日重算。+21% 官方数字验证的不是实盘规则。

设计: 同一数据集(_stress_cache_datasets.pkl, HS300当前成分股266只, 2023-01~2026-08)、
同一信号入场(复刻 JointStrategy._buy_signal, 信号日次日为入场日)、同一组合重放
(stress simulate: 10%×5, 先卖后买, S2成本 fee0.0008+slip0.001, MTM虚拟平仓),
只切换退出规则两个因子:
  highest ∈ {static(信号日收盘固定), roll20(近20日最高含当日)}
  ATR     ∈ {wilder(bt.ind.ATR同式), sma(实盘 TR 14日均值)}
  E1 = static+wilder  (官方回测原样, 复现锚点, 对照 S2 +3.59%)
  E2 = roll20+sma     (实盘现行口径)
  E3 = static+sma     E4 = roll20+wilder

复刻要点(与 backtrader 管线一致): 首根可信号 bar=59(len>=60); 入场日=信号日+1
(组合层按入场日收盘成交, 与原 portfolio_simulate 相同); 离场=入场日起首个
close<stop(t) 的收盘; 离场后10根bar冷却; 期末未平仓按末日收盘 MTM。
"""
import os
import sys
import json
import pickle
import numpy as np
import pandas as pd

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from run_slippage_stress import simulate  # 复用同一组合重放(含MTM虚拟平仓)

DATASETS = os.path.join(HERE, '_stress_cache_datasets.pkl')
SEGCACHE = os.path.join(HERE, '_stress_cache_segments.pkl')
FEE, SLIP = 0.0008, 0.001
ATR_MULT, COOL = 2.5, 10


def wilder_atr(tr, period=14):
    """bt.ind.ATR 同式: 首值 SMA(TR[0:14]), 之后 RMA 递推。"""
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
    """单票按信号顺序生成互不重叠持仓段(复刻 JointStrategy 时序)。"""
    c, h, atr = seqs['c'], seqs['h'], atr_series
    sig = seqs['sig']
    n = len(c)
    segs = []
    busy_until = -1
    for t0 in np.where(sig)[0]:
        if t0 <= busy_until or t0 >= n - 1:
            continue
        t1 = t0 + 1  # 入场日
        if highest_mode == 'static':
            base = c[t0]
            stopf = lambda t: base - ATR_MULT * atr[t]  # noqa: E731
        else:  # roll20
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


def main():
    with open(DATASETS, 'rb') as f:
        datasets = pickle.load(f)
    print(f"数据集 {len(datasets)} 只", flush=True)

    # 预计算每票序列
    seqs_all = {}
    for code, df in datasets.items():
        c = df['close'].values.astype('float64')
        tr = np.maximum(df['high'].values - df['low'].values,
                        np.maximum(np.abs(df['high'].values - np.concatenate([[np.nan], c[:-1]])),
                                   np.abs(df['low'].values - np.concatenate([[np.nan], c[:-1]]))))
        tr = np.nan_to_num(tr, nan=0.0)
        tr[0] = df['high'].values[0] - df['low'].values[0]  # bt.TrueRange 首bar=h-l
        seqs_all[code] = {
            'c': c, 'h': df['high'].values.astype('float64'),
            'dates': df.index.strftime('%Y%m%d'),
            'sig': signals(df['high'].values.astype('float64'),
                           df['low'].values.astype('float64'), c,
                           df['open'].values.astype('float64'),
                           df['volume'].values.astype('float64')),
            'atr_w': wilder_atr(tr), 'atr_s': sma_atr(tr),
        }
    n_sig = sum(int(s['sig'].sum()) for s in seqs_all.values())
    print(f"原始信号 bar 数: {n_sig}", flush=True)

    prices_by_code = {code: dict(zip(df.index.strftime('%Y%m%d'), df['close']))
                      for code, df in datasets.items()}
    calendar = sorted(set(d for df in datasets.values() for d in df.index.strftime('%Y%m%d')))

    combos = [
        ('E1 官方原样 static+Wilder', 'static', 'atr_w'),
        ('E2 实盘现行 roll20+SMA', 'roll20', 'atr_s'),
        ('E3 static+SMA', 'static', 'atr_s'),
        ('E4 roll20+Wilder', 'roll20', 'atr_w'),
    ]
    # E0 官方原始段缓存: 每票≤1段(backtrader仓位从未平掉, 无法再入场), 入场=信号日收盘
    anchor = None
    e0 = None
    try:
        with open(SEGCACHE, 'rb') as f:
            old = pickle.load(f)
        anchor = sum(len(v) for v in old.values())
        e0 = simulate(old, prices_by_code, calendar, fee=FEE, slip=SLIP)
        print(f"E0 官方原段: 段{anchor} 已平{e0['n_trades']} MTM{e0['n_open_mtm']} "
              f"收益{e0['total_return']}% DD{e0['max_drawdown']}%", flush=True)
    except Exception as e:
        print("E0 缓存不可用:", e)

    results = []
    seg_stats = {}
    for label, hm, ak in combos:
        all_segs = {}
        n_mtm = 0
        for code, s in seqs_all.items():
            raw = walk(s, hm, s[ak])
            out = []
            for r in raw:
                if r.get('mtm_open'):
                    n_mtm += 1
                    out.append({'entry_date': s['dates'][r['t1']], 'exit_date': None,
                                'exit_price': r['exit_price']})
                else:
                    out.append({'entry_date': s['dates'][r['t1']],
                                'exit_date': s['dates'][r['te']],
                                'exit_price': s['c'][r['te']],
                                '_hold': r['te'] - r['t1']})
            all_segs[code] = out
        holds = [x['_hold'] for v in all_segs.values() for x in v if '_hold' in x]
        res = simulate(all_segs, prices_by_code, calendar, fee=FEE, slip=SLIP)
        closed = [t['pnl_pct'] for t in res['trades'] if t['exit_date'] != 'MTM']
        allp = [t['pnl_pct'] for t in res['trades']]
        results.append((label, res, np.mean(closed) if closed else 0,
                        np.mean(holds) if holds else 0))
        seg_stats[label] = (sum(len(v) for v in all_segs.values()), n_mtm)
        print(f"{label}: 段{sum(len(v) for v in all_segs.values())} 已平{res['n_trades']} "
              f"MTM{res['n_open_mtm']} 收益{res['total_return']}% DD{res['max_drawdown']}% "
              f"胜率{res['win_rate']}%", flush=True)

    # 对照锚点: 官方段缓存的段数
    try:
        with open(SEGCACHE, 'rb') as f:
            old = pickle.load(f)
        anchor = sum(len(v) for v in old.values())
    except Exception:
        anchor = None

    rep = os.path.join(HERE, 'atr_exit_revalidation_report.md')
    with open(rep, 'w') as f:
        f.write("# ATR 退出规则重验：回测口径 vs 实盘口径（2×2 因子）\n\n")
        f.write("- 同一数据集(HS300成分266只 2023-01~2026-08)、同一信号入场(信号次日收盘建仓,诚实口径)、同一组合重放(10%×5, S2成本, MTM虚拟平仓)\n")
        f.write("- 变量: 最高价口径 static(信号日收盘固定)/roll20(近20日最高) × ATR平滑 Wilder/SMA\n")
        f.write("- **已证实的官方管线缺陷**: JointStrategy 退出分支无 `self.close()` → backtrader 仓位永不清掉 → 每股≤1段、永不复入;\n")
        f.write("  入场记在信号日收盘(半前瞻); highest 固定; ATR 用 Wilder。官方 +21% 验证的**不是** V18 实盘策略。\n\n")
        f.write("| 退出规则 | 持仓段 | 已平仓 | MTM | 组合收益 | 最大回撤 | 已平胜率 | 已平均盈亏/笔 | 均持有(bar) |\n")
        f.write("|---|---|---|---|---|---|---|---|---|\n")
        if e0 is not None:
            c0 = [t['pnl_pct'] for t in e0['trades'] if t['exit_date'] != 'MTM']
            f.write(f"| E0 官方原段(每股≤1段+信号日收盘入场) | {anchor} | {e0['n_trades']} | "
                    f"{e0['n_open_mtm']} | {e0['total_return']}% | {e0['max_drawdown']}% | "
                    f"{e0['win_rate']}% | {np.mean(c0):.2f}% | — |\n")
        for (label, res, eavg, hold), (nseg, nm) in zip(results, seg_stats.values()):
            f.write(f"| {label} | {nseg} | {res['n_trades']} | {res['n_open_mtm']} | "
                    f"{res['total_return']}% | {res['max_drawdown']}% | {res['win_rate']}% | "
                    f"{eavg:.2f}% | {hold:.1f} |\n")
        f.write("\n注: 「已平均盈亏/笔」为已平仓口径(剔除MTM); 组合收益含期末未平仓 MTM 市值。\n")
        f.write("E1 与 E0 差距说明官方缺陷量级: E1 按官方退出公式但恢复复入+诚实入场, 段数从 265→918。\n")
    print(open(rep).read())
    # 落 E2 账本
    lab, res2 = results[1][0], results[1][1]
    with open(os.path.join(HERE, 'trade_ledger_exit_live.json'), 'w') as f:
        json.dump({'rule': 'E2 roll20+SMA (实盘口径)', 'fee': FEE, 'slip': SLIP,
                   'expectancy_closed_pct': round(float(np.mean(
                       [t['pnl_pct'] for t in res2['trades'] if t['exit_date'] != 'MTM'])), 3),
                   'trades': res2['trades']}, f, ensure_ascii=False, indent=1)


if __name__ == '__main__':
    main()
