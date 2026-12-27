# sunda-perp-steady

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Akd170396/sunda-perp-steady/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Akd170396/sunda-perp-steady/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Sunda Perp Steady — a cash-ballasted BTC/ETH/SOL perpetual trend bot for
predicted.gg, shaped for annualized MPPM(gamma=10) over eight UTC
calendar-day splits: gross exposure capped at 70% of equity (effective
leverage under 0.7x, liquidation structurally out of reach), direction
per coin from the bot's own mark history (12h/3h trend blend, near flat
in chop), staged tranches on entry, a daily-split lock that trims a
good UTC day and cuts a bad one, hard equity stops, and a flatten ramp
that finishes well before the deadline with the flat state verified on
the server. Every race order is tagged `mf1.<commit8>.<n>`; timed-out
orders are verified by tag before any retry.

## Run it

```sh
# sandbox entrypoint: copies PREDICTED.json to /output/PREDICTED.json
python3 main.py

# live tick bot (one tick per invocation, cron-driven; keys via env/file)
PREDICTED_CRED_FILE=/path/to/cred.json RACE_COMMIT8=<commit8> \
  STATE_FILE=/path/to/tick-state.json python3 python/main.py

# offline signal/brake sanity checks
python3 python/main.py --self-test
```

---

<sub>Entered on [make.fun](https://make.fun/?ref=s3svssng&utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
