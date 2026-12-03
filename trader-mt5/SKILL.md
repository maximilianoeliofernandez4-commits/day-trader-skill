---
name: trader-mt5
description: >-
  MT5 Risk Manager for Axi. Sizes every MetaTrader 5 trade in lots from your
  max loss per trade and the distance to the stop, and checks it against
  your limits before it can reach the Axi MT5 connector: a stop is required,
  the loss at the stop must fit your max loss per trade, reward:risk must
  meet your minimum, today's realized loss plus the loss at the stop of
  every open position and pending order plus this trade must fit your daily
  loss limit, no more than your trades per day, no position open without a
  stop, lots inside the symbol's limits, the market open for that direction,
  and no new entries late on Friday. Works for forex, gold, indices and
  crosses (converts the profit currency to dollars). Demo accounts only
  unless you allow live. Prints PASS or BLOCK with the reason. Use when the
  user says "how many lots", "size this MT5 trade", "check my MT5 order",
  "can I take this trade on Axi", "how much have I lost today on MT5", or
  before opening any MT5 position, always.
argument-hint: "[symbol side stop target]"
---

# trader-mt5

The MT5 Risk Manager does for an Axi MetaTrader 5 account what trader-risk
and trader-budget do for stocks at Alpaca: it turns a stop into a size, and
it is the gate between a trade idea and the order. A BLOCK is final for that
trade: it is not shown to the user for a yes, and it is not sent. Most people
who trade forex with leverage lose money. These limits keep each loss and
each day's losses small. They do not make a trade win.

`${CLAUDE_SKILL_DIR}` below is this skill's folder (where this SKILL.md lives).

```bash
python3 "${CLAUDE_SKILL_DIR}/mt5.py" size --write   # lots for trader/mt5/plan.json, written into it
python3 "${CLAUDE_SKILL_DIR}/mt5.py" check          # PASS or BLOCK; writes trader/mt5/state/risk.json
python3 "${CLAUDE_SKILL_DIR}/mt5.py" check --json
python3 "${CLAUDE_SKILL_DIR}/mt5.py" check --now 2026-12-03T11:10:00Z   # pin the clock (UTC)
```

## Step 1: set the rules once

If `trader/mt5/config.json` does not exist, copy `config.example.json` from
this folder into it and ask the user for each value in plain words:

| key | default | what |
| --- | --- | --- |
| `max_loss_per_trade_usd` | 5 | the most one trade may lose if the stop is hit |
| `max_daily_loss_usd` | 15 | the most the day may lose: realized, plus every open stop, plus this trade |
| `max_trades_per_day` | 5 | new positions per trading day (pending orders count) |
| `min_reward_risk` | 1.0 | target distance / stop distance |
| `require_stop` | true | no trade without a stop loss |
| `max_lots` | 1.0 | a hard cap on size, whatever the math says |
| `max_spread_pct_of_stop` | 20 | warn when the spread is a big part of the stop distance |
| `no_entries_after_friday` | "15:00" | New York time; nothing new into the weekend gap |
| `day_starts` | "17:00" | New York time; Axi's server day starts at 17:00 New York |
| `blocked` | [] | symbols the user never wants to trade |
| `allow_live` | false | keep false until the user has watched it work on a demo account |

Never change a limit yourself. Only the user does, in their own words.

## Step 2: save what the connector says

Use the Axi MT5 connector (the `Mt5` tools) and save each answer unchanged,
as JSON, in `trader/mt5/`:

| file | tool |
| --- | --- |
| `account.json` | `get_account`, plus `login` and `accountType` copied from that account's row in `get_accounts` |
| `market.json` | `get_mt5_available_markets` with `symbolFilter` for the plan's symbol and for the symbol of every open position and pending order (a list of entries) |
| `quote.json` | `get_mt5_quote` for the plan's symbol, fetched right before the check |
| `positions.json` | `get_mt5_positions` |
| `orders.json` | `get_mt5_orders` |
| `fills.json` | `get_mt5_fills` from the start of the trading day (17:00 New York the evening before) to now |
| `rates.json` | only for crosses: `{"GBP": 1.2710}`, the dollar value of one unit of the profit currency, from a quote (GBPUSD bid for EURGBP; 1 / USDJPY for a JPY cross) |

Never show the user the internal account `id`. Name the account by login and
type (Demo or Live). If `get_accounts` shows the account as Expired, stop and
say so.

## Step 3: write the plan and size it

Write `trader/mt5/plan.json` from the user's idea:

```json
{"symbol": "EURUSD", "side": "buy", "type": "market", "stop": 1.0817, "target": 1.0862}
```

`type` is `market` (fills now at the ask for a buy, the bid for a sell),
`limit` or `stop` (both need an `entry` price). Then run `mt5.py size
--write`. It works out the dollars lost per lot at the stop and gives the
most lots that fit the smaller of your max loss per trade and what is left of
today's daily limit, rounded down to the symbol's lot step. If even the
smallest lot is too much, it says 0 lots: the stop is too far for your
limits. Offer a closer stop or no trade. Never round up.

How a lot becomes dollars: one lot moving 1.0 in price is worth
`contractSize` units of `currencyProfit` (100,000 for a forex pair, so a
0.0001 move is $10 a lot on EURUSD). In dollars that is x1 when the profit
currency is USD, divided by the price when the base currency is USD (USDJPY,
USDCAD), or the rate in `rates.json`. A buy fills at the ask and its stop
triggers on the bid, so the loss from the entry to the stop already carries
the spread.

## Step 4: check it

Run `mt5.py check`. Exit code 0 means PASS, 1 means BLOCK.

| check | blocks when |
| --- | --- |
| account | a Live account while `allow_live` is false; no `accountType` saved |
| format | no symbol, side not buy or sell, type not market / limit / stop, no lots, a pending order with no entry |
| market | `tradeMode` disabled, closeonly, or the wrong direction (longonly / shortonly); the session is closed for a market order |
| blocked | the symbol is on the `blocked` list |
| volume | lots under `volumeMinLots`, over `volumeMaxLots` or `max_lots`, or not a multiple of `volumeStepLots` |
| stop | no stop while `require_stop` is true; a stop on the wrong side of the entry; closer than the symbol's `stopsLevel` |
| loss | lots x the loss per lot at the stop over `max_loss_per_trade_usd` |
| reward:risk | under `min_reward_risk`, a target on the wrong side, or no target while a minimum is set |
| daily loss | today's realized net loss (profit + swap + commission of every fill since `day_starts`) + the loss at the stop of every open position and pending order + this trade over `max_daily_loss_usd` |
| open risk | an open position or pending order with no stop loss (its loss has no limit), or one whose market spec or rate is missing |
| trades | `max_trades_per_day` entries already filled today, pending orders included |
| friday | after `no_entries_after_friday` New York time on a Friday |

Warnings do not block, but say them to the user: a Live account, a wide
spread for the stop, a session state that was not reported.

A win earlier in the day offsets a loss: the daily limit is on the day's net
result. A stop already moved into profit counts as 0 at risk.

## Step 5: only then, the order

Tell the user the result in plain words: the lots, the max loss at the stop,
reward:risk, and how much of today's limit and trades it uses. On a BLOCK,
give the reason and the fix (fewer lots, a closer stop, wait, or skip it).

On a PASS, show the account login and type and every parameter of the
order, and ask for an explicit yes for that one order. Only after the yes,
and only if `trader/mt5/state/risk.json` has a PASS for this exact order
(same fingerprint, checked minutes ago, not yesterday), call
`open_mt5_position` (market) or `place_mt5_order` (limit / stop) with the
plan's symbol, side, lots, stop as `priceSL` and target as `priceTP`. If the
price moved or anything in the order changed, refresh the quote and run the
check again first. Afterwards, confirm with `get_mt5_positions` or
`get_mt5_orders` and tell the user what filled.

## Example: the demo account on 2026-12-03

Demo account 10079154 at 11:10 UTC: two USDJPY and USDCAD stops were hit
overnight (-$4.96 net with swap), and a 0.01-lot EURUSD sell is open with its
stop $2.66 away. A EURUSD buy at the 1.08376 ask, stop 1.0817, target 1.0862:

```
SIZE  buy EURUSD market
      entry 1.08376, stop 1.0817: $206.00 lost a lot at the stop
      allowed loss $5.00 (left today: $7.38)
      lots 0.02, max loss $4.12 (bound by loss)

PASS  buy EURUSD 0.02 lots market, account 10079154 (Demo)
        entry 1.08376 (the ask now), stop 1.0817, target 1.0862: 0.02 lots x $206.00 a lot = max loss $4.12 (limit $5.00)
        reward:risk 1.18 (min 1)
        today since 2026-12-02T22:00:00Z: realized -$4.96, at the stops of what is open $2.66, 0 of 5 trades
        daily loss if every stop is hit: $11.74 of $15.00
```

At 0.03 lots it is blocked: $6.18 at the stop is over the $5 max loss per
trade ($4.96 + $2.66 + $6.18 = $13.80 still fits the day). At 0.04 lots
($8.24) the daily limit blocks it too: $15.86 is over $15.

## Rules

- A PASS only means the trade may be shown to the user. It is not a yes.
- Every number comes from the config, the plan or the connector's answers.
- A stop can fill worse than its price in a fast market or over a weekend gap.

## What it never does

It never places an order, never edits a plan to make it pass, never loosens a
limit, never treats a PASS as the user's yes, and never closes a position on
its own. Closing a position or moving a stop closer is always allowed: it
only lowers the risk.

## Safety

- Education and tooling, not financial advice. A PASS is a rules check, not a recommendation.
- Demo accounts by default (`"allow_live": false`). Going live is the user's own decision, in their own config.
- No MT5 order without all three: this check passed that exact order, the user typed an explicit yes
  for that one order in the chat, and the user approved Claude's own permission card for the order tool
  (keep `open_mt5_position` and `place_mt5_order` on "Needs approval", never "Always allow").
- Leverage at Axi can be 1:1000: the margin is tiny, the loss is not. Size from the stop, never from the margin.
