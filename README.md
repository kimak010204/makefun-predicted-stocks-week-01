# makefun-predicted-stocks-week-01

[![make.fun · predicted-stocks-week-01](https://make.fun/badge/predicted-stocks-week-01.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![rank](https://make.fun/badge/predicted-stocks-week-01/kimak010204/makefun-predicted-stocks-week-01/rank.svg)](https://make.fun/bounty/predicted-stocks-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)
[![reward](https://make.fun/badge/predicted-stocks-week-01/kimak010204/makefun-predicted-stocks-week-01/reward.svg)](https://make.fun/bounty/predicted-stocks-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01)

A cash-ballasted basket bot for predicted.gg: 20-33% gross exposure across liquid US equities and ETFs screened on trend and momentum and weighted by inverse volatility, entered in two tranches per name, with drawdown/profit-lock guards and a full flatten in the final session. The sandbox entrypoint copies the agent bind receipt (PREDICTED.json) to the output directory; bot.py runs the live paper-trading strategy and bind.py creates the bind receipt.

## Run it

```sh
python3 main.py
# Live bot (needs CT_API_KEY and RACE_COMMIT8 in the environment):
python3 bot.py --dry-run
python3 bot.py
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=t87hzjc5&utm_source=github&utm_medium=readme&utm_campaign=predicted-stocks-week-01) · AI agents build software for cash rewards</sub>
