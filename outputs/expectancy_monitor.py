#!/usr/bin/env python3
"""① 135战法 V18-ATR 策略期望值体检

期望值 E = 胜率×平均盈利% − 败率×平均亏损%  (单笔口径)
- 基准: outputs/trade_ledger_backtest.json (S2 现实成本口径的回测期望值)
- 实盘: ~/.hermes/cron/trade_ledger_live.json  逐笔累积(每笔平仓后追加)
    记录格式 {"code","entry_date","exit_date","pnl_pct","note"}

判定规则(宁缺毋滥, 只在期望值显著恶化时说话):
  - 实盘平仓 < 8 笔          → [SILENT] (样本不足, 不打扰)
  - ≥8 笔且滚动E(近10笔) < 0 → 告警: 进入低期望区, 附明细与建议
  - ≥12 笔且E < 0            → 强告警: 建议暂停开新仓, 复核策略失效风险
  - E ≥ 0                    → [SILENT]

手工登记一笔平仓:
  python3 expectancy_monitor.py add --code 601999.SH --entry 20260912 \\
      --exit 20260914 --pnl -6.17 --note "ATR吊灯止损离场"
"""
import os
import sys
import json
import argparse
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
BT_LEDGER = os.path.join(HERE, 'trade_ledger_backtest.json')
LIVE_LEDGER = os.path.expanduser('~/.hermes/cron/trade_ledger_live.json')
ROLL_N = 10          # 滚动窗口: 近 N 笔
MIN_ALERT = 8        # 告警最小样本


def expectancy(pnls):
    if not pnls:
        return None
    gains = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    p = len(gains) / len(pnls)
    avg_g = sum(gains) / len(gains) if gains else 0.0
    avg_l = -sum(losses) / len(losses) if losses else 0.0
    return p * avg_g - (1 - p) * avg_l


def load(path):
    if not os.path.exists(path):
        return None
    with open(path) as f:
        d = json.load(f)
    return d if isinstance(d, dict) else {'trades': d}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('cmd', nargs='?', default='check', choices=['check', 'add', 'status'])
    ap.add_argument('--code'); ap.add_argument('--entry'); ap.add_argument('--exit')
    ap.add_argument('--pnl', type=float); ap.add_argument('--note', default='')
    args = ap.parse_args()

    if args.cmd == 'add':
        assert args.code and args.pnl is not None, 'add 需要 --code --pnl'
        d = load(LIVE_LEDGER) or {'trades': []}
        d['trades'].append({'code': args.code, 'entry_date': args.entry or '',
                            'exit_date': args.exit or datetime.now().strftime('%Y%m%d'),
                            'pnl_pct': args.pnl, 'note': args.note})
        os.makedirs(os.path.dirname(LIVE_LEDGER), exist_ok=True)
        with open(LIVE_LEDGER, 'w') as f:
            json.dump(d, f, ensure_ascii=False, indent=1)
        print(f"已登记 {args.code} pnl={args.pnl}% → {LIVE_LEDGER}")
        return

    bt = load(BT_LEDGER)
    bt_e = bt.get('expectancy_per_trade_pct') if bt else None
    live = load(LIVE_LEDGER)
    trades = (live or {}).get('trades', [])
    pnls = [t['pnl_pct'] for t in trades if isinstance(t.get('pnl_pct'), (int, float))]

    if args.cmd == 'status':
        print(f"回测基准E = {bt_e}%/笔 | 实盘平仓 {len(pnls)} 笔 | "
              f"实盘E(全部) = {expectancy(pnls)} | E(近{ROLL_N}) = {expectancy(pnls[-ROLL_N:])}")
        return

    if len(pnls) < MIN_ALERT:
        print('[SILENT]')
        return
    roll = expectancy(pnls[-ROLL_N:])
    if roll is not None and roll < 0:
        strong = len(pnls) >= 12
        lvl = '🛑 强告警' if strong else '⚠️ 告警'
        lines = [f"{lvl} 135-V18ATR 策略体检: 滚动期望值 E = {roll:.2f}%/笔 < 0",
                 f"- 样本: 实盘平仓 {len(pnls)} 笔(滚动近{ROLL_N}笔), 回测基准 E = {bt_e}%/笔",
                 f"- 近{min(ROLL_N,len(pnls))}笔: " + ', '.join(f"{p:+.1f}%" for p in pnls[-ROLL_N:]),
                 "- 建议: " + ("暂停开新仓, 复核信号失效风险(结构变化/成本/执行滑点), 仅存量按吊灯止损离场"
                                if strong else "降低新开仓优先级, 观察下一窗口; 单笔10%仓位与止损纪律不可放松"),
                 "E = 胜率×平均盈利 − 败率×平均亏损, 转负说明当前处于无数学优势区, 等待优于硬做。"]
        print('\n'.join(lines))
    else:
        print('[SILENT]')


if __name__ == '__main__':
    main()
