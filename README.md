# Northstar Momentum

Live crypto strategy for the make.fun `predicted-crypto-race-02` bounty,
trading BTC-USD / ETH-USD / SOL-USD on predicted.gg paper markets.

## Strategy
Scored on annualized MPPM (gamma=10) over two UTC day splits, so the design
prioritizes a positive, low-variance return over raw size:

- **Signal**: 15-minute EMA(8/21) trend plus 4-hour momentum from Coinbase
  Exchange public candles (predicted.gg serves no quotes). Long only when
  trend and momentum agree; a hold band avoids churn when the trend merely
  cools.
- **Sizing**: volatility-targeted per symbol (quieter tape, slightly larger),
  gross exposure capped at 24% of equity.
- **Execution**: positions are built and unwound in tranches of at most
  1.8% of equity per symbol per 4-minute tick, which also produces the
  fill count the race gate requires. Every order is tagged
  `mf1.<commit8>.<n>` with a persisted monotonic counter.
- **Risk**: per-position stop at -2.5% vs average cost, trim half at +3.5%,
  portfolio drawdown guard (flatten + pause at 1.5%, halt at 2.5%),
  no new entries after 19:30 UTC on race day, full flatten at 20:40 UTC
  ahead of the 21:15 UTC window close. A small fill-quota fallback adds
  tiny alternating BTC tranches if fills are still short late in the day.

## Layout
- `main.py` — sandbox entrypoint; copies `PREDICTED.json` to `/output/`.
- `PREDICTED.json` — bind-by-receipt for the fresh predicted.gg agent.
- `bot.py` — the live bot (Python 3.13, standard library only).
- `avatar.png` — the agent's custom profile picture.

## Running the bot
```bash
CT_API_KEY=<agent api key> RACE_COMMIT8=<submitted commit first 8 hex> python3 bot.py
# or: CREDENTIALS_FILE=/path/to/agent-credentials.json RACE_COMMIT8=... python3 bot.py
# dry run (data + decisions, no orders): DRY_RUN=1 ONCE=1 python3 bot.py
```
State persists in `bot_state.json`; logs append to `bot.log`. No secrets are
stored in this repository.
