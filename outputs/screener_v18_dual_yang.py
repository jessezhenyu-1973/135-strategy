#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""135战法 V18-ATR - 收盘双信号筛选器: 同时触发「一阳穿三线 + 揭竿而起」

复用 screener_v18_atr_full_a 的信号/止损/过滤逻辑, 全市场本地 DuckDB 内存扫描,
只保留信号串同时包含 一阳穿三线 和 揭竿而起 的个股, 按量比降序取 Top N(默认5)。
收盘后运行(基于当日收盘数据, 不需要 realtime 校准)。

用法:
  python3 screener_v18_dual_yang.py            # Top5, 输出 JSON
  python3 screener_v18_dual_yang.py --top 5 --json-out /tmp/dual.json
"""
import os
import sys
import json
import time
import datetime
import argparse
import concurrent.futures as cf

import duckdb

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from screener_v18_atr_full_a import (
    DB_PATH, CONCURRENCY, NEW_STOCK_DAYS, SMALL_CAP_THRESHOLD,
    SYMBOL_NAMES, MARKET_CAP, is_st, check_signals, atr_stop_level,
    get_universe, load_all_history, load_history_mem,
    load_listing_dates_smart, is_limit_up_by_code,
)

REQUIRED = ('一阳穿三线', '揭竿而起')


def scan_one(t):
    code, name, memdict, latest, new_stock_cutoff, listing_map = t
    if is_st(code, name):
        return None
    listing = listing_map.get(code)
    if listing is not None and listing >= new_stock_cutoff:
        return None
    try:
        df = load_history_mem(memdict, code)
    except Exception:
        return None
    if df is None:
        return None
    # 停牌过滤: 最新K线日期 = 全市场最新交易日
    if df['date'].iloc[-1].date() < latest:
        return None
    sig, detail = check_signals(df)
    if not sig:
        return None
    parts = sig.split('+')
    if not all(req in parts for req in REQUIRED):
        return None
    stop = atr_stop_level(df)
    entry = detail['close']
    capinfo = MARKET_CAP.get(code)
    total_cap = capinfo['total_cap'] if capinfo else None
    return {
        'code': code,
        'name': SYMBOL_NAMES.get(code, name or ''),
        'signal': sig,
        'close': entry,
        'vol_ratio': detail['vol_ratio'],
        'atr_stop': stop,
        'stop_pct': round((stop / entry - 1) * 100, 2) if stop else None,
        'date': str(df['date'].iloc[-1]),
        'total_cap': total_cap,
        'is_small_cap': total_cap is not None and total_cap < SMALL_CAP_THRESHOLD,
    }


def main():
    import argparse as _ap
    ap = _ap.ArgumentParser()
    ap.add_argument('--top', type=int, default=5)
    ap.add_argument('--json-out', type=str, default=None)
    ap.add_argument('--db', type=str, default=DB_PATH)
    ap.add_argument('--concurrency', type=int, default=CONCURRENCY)
    from argparse import BooleanOptionalAction
    ap.add_argument('--main-board', action=BooleanOptionalAction, default=True,
                    help='默认剔除创业板(落实V18创业板-11.2%禁用, 与14:30任务口径一致); --no-main-board 恢复全池')
    args = ap.parse_args()

    t0 = time.time()
    con = duckdb.connect(args.db, read_only=True)
    universe, latest = get_universe(con, main_board_only=args.main_board)
    listing_map, listing_src = load_listing_dates_smart(con, latest)
    t_load = time.time()
    alldf, _ = load_all_history(con, days=220)
    memdict = {k: v for k, v in alldf.groupby('thscode', sort=False)}
    con.close()
    print(f"[扫描] 最新交易日: {latest}  候选池: {len(universe)} 只  "
          f"({'沪深主板(已剔创业板,V18禁用口径)' if args.main_board else '全池(含创业板,仅研究用)'})"
          f"  (上市日源: {listing_src})")
    print(f"[内存] {len(alldf)} 行 / {len(memdict)} 只, 载入{time.time()-t_load:.1f}s")

    new_stock_cutoff = latest - datetime.timedelta(days=NEW_STOCK_DAYS)
    tasks = [(c, n, memdict, latest, new_stock_cutoff, listing_map) for c, n in universe]
    hits = []
    with cf.ThreadPoolExecutor(max_workers=args.concurrency) as ex:
        for r in ex.map(scan_one, tasks):
            if r is not None:
                hits.append(r)

    hits.sort(key=lambda x: -x['vol_ratio'])
    top = hits[:args.top]

    print(f"\n{'='*60}")
    print(f"双信号命中(一阳穿三线+揭竿而起): 共 {len(hits)} 只 | 耗时{time.time()-t0:.1f}s")
    print(f"\n【Top{args.top} 按量比降序】")
    for i, h in enumerate(top, 1):
        cap = f"总市值{h['total_cap']}亿" if h['total_cap'] is not None else "市值N/A"
        small = " [小盘]" if h['is_small_cap'] else ""
        stop = f"ATR止损{h['atr_stop']} ({h['stop_pct']}%)" if h['atr_stop'] else "止损N/A"
        if h.get('stop_pct') is not None and h['stop_pct'] > 0:
            stop += " ⚠️倒挂(次日即小止损, 历史均-0.3%/3.4天)"
        print(f"{i}. {h['code']} {h['name']}{small} | {h['signal']} | "
              f"收盘{h['close']} 量比{h['vol_ratio']}x | {cap} | {stop}")

    out = args.json_out or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'screener_dual_yang_today.json')
    with open(out, 'w') as f:
        json.dump({'date': str(latest), 'scanned': len(tasks),
                   'pool': 'main_board' if args.main_board else 'all',
                   'dual_hits': len(hits), 'top': top, 'all': hits},
                  f, ensure_ascii=False, indent=2)
    print(f"\n结果已保存: {out}")
    if not top:
        print("[提示] 今日无双信号命中, 属正常(该组合信号罕见)。")


if __name__ == '__main__':
    main()
