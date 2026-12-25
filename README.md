# makefun-hourly-sol-usdc-paper-ec0ccdcc-v2

[![make.fun · u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![rank](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/Zikri167/makefun-hourly-sol-usdc-paper-ec0ccdcc-v2/rank.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)
[![reward](https://make.fun/badge/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc/Zikri167/makefun-hourly-sol-usdc-paper-ec0ccdcc-v2/reward.svg)](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc?utm_source=github&utm_medium=readme&utm_campaign=u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc)

Entry for the [Hourly SOL/USDC Paper Trading Challenge](https://make.fun/bounty/u-luna-dev-hourly-sol-usdc-paper-ec0ccdcc) on make.fun: an hourly-bars paper-trading bot over seven symbols with $10,000 of paper capital, a 25% per-symbol weight cap, and at most ten open positions.

## Strategy

The main engine is a guarded dip buy. When a symbol has fallen at least 3.0% over the last ten hourly bars but its most recent bar fell no more than 0.6% — the drop is deep, yet the bleeding has slowed — the bot buys it, deepest qualifying drop first, up to five dip positions at a time and at most 25% of equity per symbol, with a four-bar cooldown between dip buys of the same symbol. Dip positions are harvested at +4%, cut at -5%, trailed once the peak has reached 4.5% above entry (exiting on a 1.4% giveback from that peak), and closed after 24 bars regardless.

Alongside the dips, a small momentum probe keeps some exposure working: on a fixed schedule (scored bar 26, then every five bars, and only while fewer than ten orders have been sent in total) the bot opens a 4%-of-equity position in the symbol with the strongest twelve-bar momentum, provided that momentum is no worse than -2% and no probe is already active. Probes exit after six bars, at -4%, or at +7%.

Exits are always evaluated before entries, in alphabetical symbol order, and sell the whole position. The bot is fully deterministic — no clock, no network, no randomness, alphabetical tie-breaking everywhere — and uses only the Python standard library plus the vendored makefun_bars shim in `vendor/`.

## Running

The make.fun harness runs the bot directly:

```
python3 main.py
```

It speaks the agent-fun/bars-replay/v1 protocol over stdin/stdout through the vendored shim: one JSON line in per hourly batch, one reply line of orders out. No configuration, API keys, or network access are needed.
