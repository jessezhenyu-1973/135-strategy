#!/usr/bin/env python3
"""入场纪律研究: 信号触发时 ATR吊灯止损线高于收盘价的"倒挂单"该不该砍?

定义(V18实盘口径, 与 screener_v18_atr_full_a.atr_stop_level 一致):
  stop_t = max(high, 最近20根含当日) - 2.5 * SMA(TR,14)_t
  违规单 = 信号日 stop > close (买入即处于吊灯线下方, 按纪律次日即止损)

方法:
  1) 全A(主板+创业板, 剔科创/北交/ST/次新) 2023-01~最新 向量化复刻 check_signals
     三信号; 随机抽样与权威函数逐一对照校验
  2) 每票按信号日顺序做独立持仓段(段内不重复计数), 出场用实盘吊灯口径:
     每日 stop_t(含当日高点), close < stop_t 即收盘离场; 数据末未平按MTM
  3) 成本 S2: 费万8 + 滑点千一
  4) 对照 PASS(stop<=close) vs VIOL(stop>close) 两组 笔数/均盈亏/胜率/持有天数

输出: outputs/stop_discipline_report.md
"""
import os
import sys
import random
import numpy as np
import pandas as pd
import duckdb

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
DB = '/home/jesse/.local/share/hithink-finance/market.duckdb'
SIG_START = '2023-01-01'
FEE, SLIP = 0.0008, 0.001

from screener_v18_atr_full_a import (check_signals, atr_stop_level, is_st,
                                     load_listing_dates_smart, SYMBOL_NAMES)


def get_names(con):
    rows = con.execute("SELECT thscode, exchange, name FROM v_symbol "
                       "WHERE asset_type='a-share'").fetchall()
    uni = {}
    for code, ex, name in rows:
        if ex not in ('SH', 'SZ'):
            continue
        num = code.split('.')[0]
        if num.startswith(('68', '4', '8')):
            continue
        # v_symbol.name 恒为空(已知数据层缺陷), 回退 symbol_names.json 快照
        uni[code] = name or SYMBOL_NAMES.get(code)
    return uni


def sh(a, k):
    out = np.full(len(a), np.nan, dtype='float64')
    if k < len(a):
        out[k:] = a[:len(a) - k]
    return out


def compute_events(df_all, names, listing_map, latest):
    out = []
    cut_new = pd.Timestamp(str(latest)) - pd.Timedelta(days=365)
    for code, g in df_all.groupby('thscode', sort=False):
        name = names.get(code, '')
        if is_st(code, name):
            continue
        listed = listing_map.get(code)
        if listed is not None and pd.Timestamp(listed) >= cut_new:
            continue
        if len(g) < 130:
            continue
        c = g['close'].values.astype('float64'); o = g['open'].values.astype('float64')
        v = g['volume'].values.astype('float64')
        m13 = g['ma13'].values.astype('float64'); m34 = g['ma34'].values.astype('float64')
        m55 = g['ma55'].values.astype('float64'); vm5 = g['vm5'].values.astype('float64')
        stop = g['stop'].values.astype('float64')
        dates = g['date'].values
        m13s1, m13s2, m13s5 = sh(m13, 1), sh(m13, 2), sh(m13, 5)
        m34s1, m34s2 = sh(m34, 1), sh(m34, 2)
        m55s1, m55s2, m55s5 = sh(m55, 1), sh(m55, 2), sh(m55, 5)
        with np.errstate(divide='ignore', invalid='ignore'):
            dn = ((m13 < m34) & (m34 < m55) & (m13s1 < m13s2) & (m13 < m13s1)
                  & (m34s1 < m34s2) & (m34 < m34s1)
                  & (m55s1 < m55s2) & (m55 < m55s1))
            ma55_decline_ok = ~((m55s5 - m55) / m55s5 > 0.05)  # NaN -> True(保留)
        pre = (~dn) & (c >= m55) & ma55_decline_ok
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
                a13, a34, a55 = sh(m13, k), sh(m34, k), sh(m55, k)
                x = np.maximum(np.maximum(a13, a34), a55)
                n_ = np.minimum(np.minimum(a13, a34), a55)
                sps.append(np.where(x > 0, (x - n_) / x, np.nan))
            avg_sp = np.nanmean(np.vstack(sps), axis=0)
        jg = ((spread < 0.015) & (avg_sp < 0.02) & (v > 2 * vm5)
              & (c > o) & (c > m13) & (c > m34) & (c > m55))
        sig = pre & (hx | yc | jg)
        sig[:130] = False
        sig &= ~np.isnan(stop)
        idxs = np.where(sig & (dates >= np.datetime64(SIG_START)))[0]
        busy_until = -1
        for i in idxs:
            if i <= busy_until:
                continue
            entry = c[i] * (1 + SLIP) * (1 + FEE)
            exit_j = None
            for j in range(i + 1, len(c)):
                if c[j] < stop[j]:
                    exit_j = j
                    break
            mtm = exit_j is None
            if mtm:
                exit_j = len(c) - 1
            busy_until = exit_j
            sell = c[exit_j] * (1 - SLIP) / (1 + FEE)
            out.append({'code': code, 'date': str(dates[i])[:10],
                        'sig': '+'.join(x for x, b in
                                        (('红杏出墙', hx[i]), ('一阳穿三线', yc[i]),
                                         ('揭竿而起', jg[i])) if b),
                        'close': round(float(c[i]), 3), 'stop': round(float(stop[i]), 3),
                        'viol': bool(stop[i] > c[i]),
                        'pnl_pct': round((sell / entry - 1) * 100, 2),
                        'hold_days': int(exit_j - i), 'mtm': mtm})
    return pd.DataFrame(out)


def validate_vectorized(df_all, names, sample_n=200, seed=7):
    """随机抽(票,日), 权威 check_signals/atr_stop_level 对照(独立重算口径)。"""
    rng = random.Random(seed)
    codes = df_all['thscode'].unique().tolist()
    bounds = df_all.groupby('thscode', sort=False).indices
    cols = ['date', 'open', 'high', 'low', 'close', 'volume']
    ok = bad = tried = 0
    for _ in range(sample_n * 5):
        if tried >= sample_n:
            break
        code = rng.choice(codes)
        idx = bounds.get(code)
        if idx is None or len(idx) < 220 or names.get(code) is None:
            continue
        sub = df_all.iloc[idx].sort_values('date').reset_index(drop=True)[cols].copy()
        for cc in cols[1:]:
            sub[cc] = sub[cc].astype('float64')
        i = rng.randrange(130, len(sub) - 1)
        win = sub.iloc[max(0, i - 119):i + 1].reset_index(drop=True)
        if len(win) < 120:
            continue
        tried += 1
        sig_ref, _ = check_signals(win)
        stop_ref = atr_stop_level(win)
        # 向量化口径(单票重算, 与主流程同式)
        c = sub['close'].values; o = sub['open'].values
        v = sub['volume'].values.astype('float64'); h = sub['high'].values
        s = pd.Series
        m13 = s(c).rolling(13).mean(); m34 = s(c).rolling(34).mean()
        m55 = s(c).rolling(55).mean(); vm5 = s(v).rolling(5).mean()
        prev_c = s(c).shift(1)
        tr = pd.concat([s(h) - s(sub['low'].values), (s(h) - prev_c).abs(),
                        (s(sub['low'].values) - prev_c).abs()], axis=1).max(axis=1)
        atr = tr.rolling(14).mean()
        stop_vec = round(float(s(h).rolling(20).max().iloc[i] - 2.5 * atr.iloc[i]), 2)
        stop_ok = stop_ref is None or abs(stop_vec - stop_ref) < 0.03
        (a13, a34, a55, avm) = (m13.iloc[i], m34.iloc[i], m55.iloc[i], vm5.iloc[i])
        dn = (a13 < a34 < a55 and m13.iloc[i-1] < m13.iloc[i-2] and a13 < m13.iloc[i-1]
              and m34.iloc[i-1] < m34.iloc[i-2] and a34 < m34.iloc[i-1]
              and m55.iloc[i-1] < m55.iloc[i-2] and a55 < m55.iloc[i-1])
        pre = (not dn) and c[i] >= a55 and (m55.iloc[i-5] - a55) / m55.iloc[i-5] <= 0.05
        hx = (m13.iloc[i-2] <= m13.iloc[i-1] and a13 > m13.iloc[i-1] and c[i] > a13
              and c[i] > o[i] and v[i] > avm and a13 > a34 > a55)
        yc = (c[i] > o[i] and o[i] < a55 and o[i] < a34 and o[i] < a13
              and c[i] > a55 and c[i] > a34 and c[i] > a13 and v[i] > 2 * avm)
        mx, mn = max(a13, a34, a55), min(a13, a34, a55)
        sps = []
        for k in range(5):
            b13, b34, b55 = m13.iloc[i-k], m34.iloc[i-k], m55.iloc[i-k]
            x = max(b13, b34, b55); n_ = min(b13, b34, b55)
            sps.append((x - n_) / x if x > 0 else 0)
        jg = ((mx - mn) / mx < 0.015 and sum(sps) / 5 < 0.02 and v[i] > 2 * avm
              and c[i] > o[i] and c[i] > a13 and c[i] > a34 and c[i] > a55)
        sig_vec = bool(pre and (hx or yc or jg))
        if bool(sig_ref) == sig_vec and stop_ok:
            ok += 1
        else:
            bad += 1
            if bad <= 3:
                print(f"  MISMATCH {code} {sub['date'].iloc[i]} ref={sig_ref} vec={sig_vec} "
                      f"stopref={stop_ref} stopvec={stop_vec}", flush=True)
    return ok, bad


def gstats(df, label):
    n = len(df)
    if n == 0:
        return f"| {label} | 0 | — | — | — | — |"
    return (f"| {label} | {n} | {df['pnl_pct'].mean():.2f}% | "
            f"{(df['pnl_pct'] > 0).mean() * 100:.1f}% | "
            f"{df['pnl_pct'].median():.2f}% | {df['hold_days'].mean():.1f} |")


def precompute(df):
    df = df.sort_values(['thscode', 'date']).reset_index(drop=True)
    for col in ('open', 'high', 'low', 'close', 'volume'):
        df[col] = df[col].astype('float32')
    g = df.groupby('thscode', sort=False)
    df['ma13'] = g['close'].transform(lambda s: s.rolling(13).mean()).astype('float32')
    df['ma34'] = g['close'].transform(lambda s: s.rolling(34).mean()).astype('float32')
    df['ma55'] = g['close'].transform(lambda s: s.rolling(55).mean()).astype('float32')
    df['vm5'] = g['volume'].transform(lambda s: s.rolling(5).mean()).astype('float32')
    prev_c = g['close'].shift(1)
    tr = np.maximum(df['high'] - df['low'],
                    np.maximum((df['high'] - prev_c).abs(), (df['low'] - prev_c).abs()))
    atr = tr.groupby(df['thscode']).transform(lambda s: s.rolling(14).mean())
    max20 = g['high'].transform(lambda s: s.rolling(20).max())
    df['stop'] = (max20 - 2.5 * atr).astype('float32')
    return df


def main():
    import gc
    con = duckdb.connect(DB, read_only=True)
    latest = con.execute("SELECT MAX(date) FROM v_daily").fetchone()[0]
    names = get_names(con)
    listing_map, _ = load_listing_dates_smart(con, latest)
    cut = pd.Timestamp(str(latest)) - pd.Timedelta(days=int(365 * 4.4))
    # 先按名字/次新过滤股票, 减少载入量(低内存机器友好)
    cut_new = pd.Timestamp(str(latest)) - pd.Timedelta(days=365)
    keep = [c for c, n in names.items()
            if not is_st(c, n) and not (listing_map.get(c) is not None
                                        and pd.Timestamp(listing_map.get(c)) >= cut_new)]
    print(f"候选 {len(keep)} 只 (已预剔ST/次新/科创/北交), 分块处理 2023-01~{latest}", flush=True)

    ok = bad = 0
    all_rows = []
    CH = 700
    for ci in range(0, len(keep), CH):
        chunk = keep[ci:ci + CH]
        df = con.execute("""
            SELECT thscode, date, open, high, low, close, volume FROM v_daily
            WHERE date >= ? AND thscode = ANY(?)""",
                         [cut.date(), chunk]).fetchdf()
        df = precompute(df)
        if ci == 0:
            print("校验向量化复刻(权威函数对照)...", flush=True)
            o, b = validate_vectorized(df, names)
            ok += o; bad += b
            print(f"  对照: {o} 一致 / {b} 不一致", flush=True)
        rows = compute_events(df, names, listing_map, latest)
        all_rows.append(rows)
        print(f"  块 {ci//CH+1}/{(len(keep)+CH-1)//CH}: {len(df)}行 -> 累计事件 {sum(len(x) for x in all_rows)}", flush=True)
        del df, rows
        gc.collect()
    con.close()
    ev = pd.concat(all_rows, ignore_index=True)
    print(f"信号事件(独立持仓段口径): {len(ev)} 笔", flush=True)

    p, v = ev[~ev['viol']], ev[ev['viol']]
    rep = os.path.join(HERE, 'stop_discipline_report.md')
    with open(rep, 'w') as f:
        f.write("# 入场纪律研究: 吊灯止损倒挂单 (stop>close) 该不该砍\n\n")
        f.write(f"- 窗口 {SIG_START}~{latest}, 全A主板+创业板(剔科创/北交/ST/次新)\n")
        f.write("- 出场=实盘吊灯口径(每日 rolling max20-2.5ATR, close<stop 离场); 成本=费万8+滑点千一\n")
        f.write(f"- 向量化复刻对照权威函数: {ok}/{ok+bad} 一致\n\n")
        f.write("| 组 | 笔数 | 均盈亏 | 胜率 | 中位盈亏 | 均持有(日) |\n|---|---|---|---|---|---|\n")
        f.write(gstats(p, 'PASS (stop≤close)') + '\n')
        f.write(gstats(v, 'VIOL (stop>close 倒挂)') + '\n\n')
        f.write("## 分信号\n\n| 组 | 笔数 | 均盈亏 | 胜率 | 中位盈亏 | 均持有 |\n|---|---|---|---|---|---|\n")
        for sg in ['红杏出墙', '一阳穿三线', '揭竿而起']:
            m = ev['sig'].str.contains(sg, na=False)
            f.write(gstats(ev[m & ~ev['viol']], f'{sg}·PASS') + '\n')
            f.write(gstats(ev[m & ev['viol']], f'{sg}·VIOL') + '\n')
        if len(v):
            f.write(f"\n倒挂单占比 {len(v)/len(ev)*100:.1f}%"
                    f" | 倒挂单期末仍持仓(MTM) {v['mtm'].mean()*100:.0f}%"
                    f" | PASS组MTM {p['mtm'].mean()*100:.0f}%\n")
    print(open(rep).read())


if __name__ == '__main__':
    main()
