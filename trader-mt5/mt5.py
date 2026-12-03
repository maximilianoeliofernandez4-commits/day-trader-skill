#!/usr/bin/env python3
"""Lot sizing and pre-trade risk check for MT5 at Axi (trader-mt5).
Standard library only, no network.

Claude reads the account through the Axi MT5 connector and saves each tool's
answer, unchanged, into trader/mt5/. This script only reads those files:

    account.json    get_account, plus "login" and "accountType" from get_accounts
    market.json     get_mt5_available_markets entries (the plan's symbol, and
                    the symbol of every open position and pending order)
    quote.json      get_mt5_quote for the plan's symbol
    positions.json  get_mt5_positions
    orders.json     get_mt5_orders (pending orders, optional)
    fills.json      get_mt5_fills since the start of the trading day
    rates.json      optional: {"GBP": 1.2710, "JPY": 0.00623}, the USD value of
                    one unit of a currency, for crosses like EURGBP or GBPJPY
    plan.json       the trade: {"symbol", "side", "type", "entry", "stop", "target", "lots"}
    config.json     your limits (copy config.example.json from this folder)

    python3 mt5.py size            # the most lots your limits allow for plan.json
    python3 mt5.py size --write    # and write them into plan.json
    python3 mt5.py check           # PASS or BLOCK; writes trader/mt5/state/risk.json
    python3 mt5.py check --now 2026-12-03T11:10:00Z --json

The money at risk. MT5 has no tick value in the connector, so one lot moving
1.0 in price is worth contractSize units of currencyProfit. That is turned
into dollars: 1 when currencyProfit is USD, 1 / price when the base currency is
USD (USDJPY, USDCAD), else rates.json. Without a rate the trade is blocked.
A buy fills at the ask and its stop triggers on the bid; a sell the other way
round, so the loss at the stop (entry to stop) already carries the spread.

The trading day is Axi's server day: it starts at 17:00 New York (day_starts).

What blocks a new trade:

  account       a live account while "allow_live" is false, or no account type saved
  format        no symbol, side not buy or sell, type not market / limit / stop,
                no lots, a pending order with no entry price
  market        the symbol is not tradeable now: tradeMode disabled / closeonly or
                the wrong direction, or the trade session is closed
  blocked       the symbol is on your "blocked" list
  volume        lots under volumeMinLots, over volumeMaxLots or max_lots, or not
                a multiple of volumeStepLots
  stop          no stop while "require_stop" is true; a stop on the wrong side;
                a stop closer than the symbol's stopsLevel
  loss          lots x stop distance x contractSize x the dollar rate over
                max_loss_per_trade_usd
  reward:risk   (target - entry) / (entry - stop) under min_reward_risk
  daily loss    the day's realized net loss (profit + swap + commission of every
                fill since day_starts), plus the loss at the stop of every open
                position and pending order, plus this trade, over max_daily_loss_usd
  open risk     an open position or pending order without a stop: its loss has no limit
  trades        max_trades_per_day entries already filled today (pending orders count too)
  friday        after no_entries_after_friday (New York) on a Friday, so nothing
                is left open into the weekend gap

Exit code 0 on PASS, 1 on BLOCK or an error.
"""

import argparse
import datetime
import hashlib
import json
import math
import os
import re
import sys

DEFAULTS = {
    "max_loss_per_trade_usd": 5, "max_daily_loss_usd": 15, "max_trades_per_day": 5,
    "min_reward_risk": 1.0, "require_stop": True, "max_lots": 1.0, "max_spread_pct_of_stop": 20,
    "no_entries_after_friday": "15:00", "day_starts": "17:00", "blocked": [], "allow_live": False,
    "account_currency": "USD",
}
TYPES = ("market", "limit", "stop")
HHMM = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")
EPS = 1e-9
FILES = ("account", "market", "quote", "positions", "orders", "fills", "rates", "plan")


class MT5Error(Exception):
    pass


# ---------------------------------------------------------------- time (New York, no tz files)

def _nth_sunday(year, month, n):
    d = datetime.date(year, month, 1)
    d += datetime.timedelta(days=(6 - d.weekday()) % 7)
    return d + datetime.timedelta(weeks=n - 1)


def eastern_offset(utc):
    """-4 in US daylight time (second Sunday of March to first Sunday of November), else -5."""
    y = utc.year
    start = datetime.datetime.combine(_nth_sunday(y, 3, 2), datetime.time(7, 0))
    end = datetime.datetime.combine(_nth_sunday(y, 11, 1), datetime.time(6, 0))
    return -4 if start <= utc.replace(tzinfo=None) < end else -5


def to_eastern(utc):
    return utc.replace(tzinfo=None) + datetime.timedelta(hours=eastern_offset(utc))


def eastern_to_utc(local):
    for off in (-4, -5):
        utc = local - datetime.timedelta(hours=off)
        if eastern_offset(utc) == off:
            return utc
    return local + datetime.timedelta(hours=5)


def parse_utc(text):
    """ISO time -> naive UTC. A time without an offset is taken as UTC."""
    if not text:
        return None
    t = str(text).strip().replace("Z", "+00:00")
    t = re.sub(r"(\.\d{6})\d+", r"\1", t)  # .4244119 -> .424411 (fromisoformat takes 6 digits)
    m = re.match(r"^(.*\.)(\d{1,5})([+-].*)?$", t)
    if m:  # .995 -> .995000
        t = m.group(1) + m.group(2).ljust(6, "0") + (m.group(3) or "")
    try:
        dt = datetime.datetime.fromisoformat(t)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        dt = (dt - dt.utcoffset()).replace(tzinfo=None)
    return dt


def hhmm(value, key):
    if value in (None, "", False):
        return None
    m = HHMM.match(str(value))
    if not m:
        raise MT5Error("%s must be a New York time like \"17:00\", got %r" % (key, value))
    return datetime.time(int(m.group(1)), int(m.group(2)))


def day_start(now_utc, cfg):
    """The UTC start of the trading day that contains now (Axi: 17:00 New York)."""
    t = hhmm(cfg.get("day_starts"), "day_starts") or datetime.time(0, 0)
    et = to_eastern(now_utc)
    start = datetime.datetime.combine(et.date(), t)
    if et < start:
        start -= datetime.timedelta(days=1)
    return eastern_to_utc(start)


# ---------------------------------------------------------------- files and numbers

def read_json(path, what, required=True):
    if not path or not os.path.exists(path):
        if required:
            raise MT5Error("no %s at %s" % (what, path))
        return None
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except ValueError as e:
        raise MT5Error("%s is not valid JSON: %s" % (path, e))


def load_dir(folder):
    out = {}
    for name in FILES:
        out[name] = read_json(os.path.join(folder, name + ".json"), name, required=False)
    return out


def _f(x):
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def money(x):
    s = "{:,.2f}".format(abs(float(x)))
    return ("-$" if float(x) < -0.004 else "$") + s


def as_list(doc, key=None):
    if doc is None:
        return []
    if isinstance(doc, dict):
        for k in (key, "items", "data", "results"):
            if k and isinstance(doc.get(k), list):
                return doc[k]
        return [doc]
    return list(doc) if isinstance(doc, list) else []


def side_of(text):
    """'buy', 'positionsell', 'dealbuy', 'buy_limit' -> 'buy' / 'sell' / None."""
    s = str(text or "").lower()
    if "sell" in s:
        return "sell"
    if "buy" in s:
        return "buy"
    return None


def specs(market_doc):
    out = {}
    for m in as_list(market_doc):
        if isinstance(m, dict) and m.get("symbol"):
            out[str(m["symbol"]).upper()] = m
    return out


def usd_per_unit(spec, price, rates, acct_ccy="USD"):
    """Dollars for one unit of the symbol's profit currency, or None (and why)."""
    prof = str(spec.get("currencyProfit") or "").upper()
    base = str(spec.get("currencyBase") or "").upper()
    if not prof:
        return None, "the market has no currencyProfit"
    if prof == acct_ccy:
        return 1.0, ""
    if base == acct_ccy and price:
        return 1.0 / price, ""
    r = _f((rates or {}).get(prof))
    if r and r > 0:
        return r, ""
    return None, "no %s->%s rate: add {\"%s\": <USD value of 1 %s>} to rates.json" % (prof, acct_ccy, prof, prof)


def loss_at_stop(side, entry, stop, lots, spec, rates, acct_ccy="USD"):
    """(loss in dollars, None) or (None, reason). Negative distance (a stop in profit) is 0."""
    contract = _f(spec.get("contractSize"))
    if not contract:
        return None, "the market has no contractSize"
    dist = (entry - stop) if side == "buy" else (stop - entry)
    conv, why = usd_per_unit(spec, stop, rates, acct_ccy)  # the rate where the loss is taken
    if conv is None:
        return None, why
    return max(0.0, dist) * contract * lots * conv, None


def step_floor(x, step):
    if not step or step <= 0:
        return x
    n = math.floor(x / step + EPS)
    return round(n * step, 8)


def is_step(x, step):
    if not step or step <= 0:
        return True
    n = x / step
    return abs(n - round(n)) < 1e-6


def fingerprint(account, plan):
    core = {"login": str((account or {}).get("login") or ""), "symbol": str(plan.get("symbol", "")).upper(),
            "side": plan.get("side"), "type": plan.get("type", "market"), "lots": _f(plan.get("lots")),
            "entry": _f(plan.get("entry")) if plan.get("type", "market") != "market" else None,
            "stop": _f(plan.get("stop")), "target": _f(plan.get("target"))}
    blob = json.dumps(core, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------- the day so far

def today_so_far(d, cfg, now):
    """Realized net, entries, and the loss at the stop of every open position and pending order."""
    start = day_start(now, cfg)
    acct_ccy = str(cfg.get("account_currency") or "USD").upper()
    sp = specs(d.get("market"))
    rates = d.get("rates") or {}
    realized, entries = 0.0, 0
    for f in as_list(d.get("fills")):
        t = parse_utc(f.get("time"))
        if t is None or t < start or t > now + datetime.timedelta(minutes=5):
            continue
        if side_of(f.get("action")) is None:
            continue  # balance, credit and other non-trade deals
        realized += (_f(f.get("profit")) or 0) + (_f(f.get("swap")) or 0) + (_f(f.get("commission")) or 0)
        if str(f.get("entry", "")).lower() in ("entryin", "in"):
            entries += 1
    open_risk, items, problems = 0.0, [], []
    for kind, doc, lots_key, entry_key in (("position", d.get("positions"), "volumeLots", "priceOpen"),
                                           ("order", d.get("orders"), "volumeCurrentLots", "priceOrder")):
        for p in as_list(doc):
            sym = str(p.get("symbol") or "").upper()
            side = side_of(p.get("direction") or p.get("type"))
            lots = _f(p.get(lots_key)) or _f(p.get("volumeLots")) or _f(p.get("volumeInitialLots")) or 0
            entry = _f(p.get(entry_key))
            sl = _f(p.get("priceSL"))
            label = "%s %s %s %g lots" % (kind, sym, side, lots)
            if not sl:
                problems.append("%s has no stop loss: its loss has no limit" % label)
                continue
            if sym not in sp:
                problems.append("%s: no market spec for %s in market.json" % (label, sym))
                continue
            loss, why = loss_at_stop(side, entry, sl, lots, sp[sym], rates, acct_ccy)
            if loss is None:
                problems.append("%s: %s" % (label, why))
                continue
            open_risk += loss
            items.append({"what": label, "stop": sl, "loss_at_stop": round(loss, 2)})
            if kind == "order":
                entries += 1
    return {"day_start_utc": start.strftime("%Y-%m-%dT%H:%M:%SZ"), "realized": round(realized, 2),
            "realized_loss": round(max(0.0, -realized), 2), "entries": entries,
            "open_risk": round(open_risk, 2), "open_items": items, "problems": problems}


# ---------------------------------------------------------------- the plan

def resolve(d, cfg):
    """Plan fields made concrete: side, type, entry (ask / bid for a market order), spec, dollar rate."""
    plan = d.get("plan") or {}
    sym = str(plan.get("symbol") or "").upper()
    side = str(plan.get("side") or "").lower()
    typ = str(plan.get("type") or "market").lower()
    quote = d.get("quote") or {}
    if isinstance(quote, list):
        quote = next((q for q in quote if str(q.get("symbol", "")).upper() == sym), {})
    spec = specs(d.get("market")).get(sym)
    entry = _f(plan.get("entry"))
    if typ == "market":
        live = _f(quote.get("ask")) if side == "buy" else _f(quote.get("bid"))
        if live:
            entry = live
    return {"plan": plan, "symbol": sym, "side": side, "type": typ, "quote": quote, "spec": spec,
            "entry": entry, "stop": _f(plan.get("stop")), "target": _f(plan.get("target")),
            "lots": _f(plan.get("lots"))}


def per_lot_loss(r, d, cfg):
    acct_ccy = str(cfg.get("account_currency") or "USD").upper()
    return loss_at_stop(r["side"], r["entry"], r["stop"], 1.0, r["spec"], d.get("rates") or {}, acct_ccy)


def size(d, cfg, now):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    r = resolve(d, c)
    if not r["symbol"] or r["side"] not in ("buy", "sell"):
        raise MT5Error("plan.json needs a symbol and a side (buy or sell)")
    if not r["spec"]:
        raise MT5Error("no market spec for %s in market.json (get_mt5_available_markets)" % r["symbol"])
    if not r["entry"]:
        raise MT5Error("no entry: a market order needs quote.json, a limit or stop order an entry price")
    if not r["stop"]:
        raise MT5Error("plan.json has no stop: size comes from the distance to the stop")
    per, why = per_lot_loss(r, d, c)
    if per is None:
        raise MT5Error(why)
    if per <= 0:
        raise MT5Error("the stop %s is on the wrong side of the entry %s for a %s" % (r["stop"], r["entry"], r["side"]))
    day = today_so_far(d, c, now)
    max_trade = _f(c.get("max_loss_per_trade_usd")) or 0
    max_day = _f(c.get("max_daily_loss_usd")) or 0
    allowed = max_trade if max_trade > 0 else float("inf")
    day_left = None
    if max_day > 0:
        day_left = max(0.0, max_day - day["realized_loss"] - day["open_risk"])
        allowed = min(allowed, day_left)
    if allowed == float("inf"):
        raise MT5Error("set max_loss_per_trade_usd or max_daily_loss_usd: size needs a dollar limit")
    spec = r["spec"]
    step = _f(spec.get("volumeStepLots")) or 0.01
    lots = step_floor(allowed / per, step)
    vmax = min(x for x in (_f(spec.get("volumeMaxLots")), _f(c.get("max_lots"))) if x) \
        if (_f(spec.get("volumeMaxLots")) or _f(c.get("max_lots"))) else None
    bound = "loss"
    if vmax and lots > vmax + EPS:
        lots, bound = step_floor(vmax, step), "max lots"
    vmin = _f(spec.get("volumeMinLots")) or step
    note = ""
    if lots + EPS < vmin:
        note = ("even the smallest size, %g lots, loses %s at the stop, over the %s allowed: "
                "use a closer stop or skip the trade" % (vmin, money(vmin * per), money(allowed)))
        lots = 0.0
    return {"symbol": r["symbol"], "side": r["side"], "type": r["type"], "entry": r["entry"],
            "stop": r["stop"], "target": r["target"], "loss_per_lot": round(per, 2),
            "allowed_loss": round(allowed, 2), "daily_left": None if day_left is None else round(day_left, 2),
            "lots": lots, "loss_at_stop": round(lots * per, 2), "bound": bound, "note": note, "day": day}


# ---------------------------------------------------------------- the check

def check(d, cfg, now):
    c = dict(DEFAULTS)
    c.update(cfg or {})
    r = resolve(d, c)
    blocks, warns, info = [], [], []
    acct = d.get("account") or {}
    plan = r["plan"]

    # account
    atype = str(acct.get("accountType") or "").lower()
    if not atype:
        blocks.append("account: no accountType in account.json (copy login and accountType from get_accounts)")
    elif atype != "demo" and not c.get("allow_live"):
        blocks.append("account: %s is a %s account and \"allow_live\" is false" % (acct.get("login", "?"), atype))
    elif atype != "demo":
        warns.append("LIVE account %s: real money" % acct.get("login", "?"))

    # format
    if not r["symbol"]:
        blocks.append("format: no symbol")
    if r["side"] not in ("buy", "sell"):
        blocks.append("format: side must be buy or sell")
    if r["type"] not in TYPES:
        blocks.append("format: type must be market, limit or stop")
    if not r["lots"] or r["lots"] <= 0:
        blocks.append("format: no lots (run `mt5.py size --write` first)")
    if r["type"] != "market" and not _f(plan.get("entry")):
        blocks.append("format: a %s order needs an entry price" % r["type"])
    spec, quote = r["spec"], r["quote"]
    if r["symbol"] and not spec:
        blocks.append("market: no market spec for %s in market.json" % r["symbol"])
    if r["type"] == "market" and not (_f(quote.get("ask")) and _f(quote.get("bid"))):
        blocks.append("market: no bid / ask for %s in quote.json" % r["symbol"])
    if blocks:
        return finish(r, acct, blocks, warns, info, None, now)

    # market state
    mode = str(quote.get("tradeMode") or spec.get("tradeMode") or "").lower()
    if mode in ("disabled", "closeonly"):
        blocks.append("market: %s is %s, no new positions" % (r["symbol"], mode))
    elif mode == "longonly" and r["side"] == "sell" or mode == "shortonly" and r["side"] == "buy":
        blocks.append("market: %s is %s right now" % (r["symbol"], mode))
    session = quote.get("tradeSessionOpen", spec.get("tradeSessionOpen"))
    if session is False and r["type"] == "market":
        blocks.append("market: the %s session is closed (opens %s)" % (r["symbol"], quote.get("tradeSessionOpens", "?")))
    elif session is None:
        warns.append("the trade session state was not reported: check it before sending")
    if r["symbol"] in [str(b).upper() for b in c.get("blocked") or []]:
        blocks.append("blocked: %s is on your blocked list" % r["symbol"])

    # volume
    lots = r["lots"]
    step, vmin, vmax = _f(spec.get("volumeStepLots")), _f(spec.get("volumeMinLots")), _f(spec.get("volumeMaxLots"))
    if vmin and lots + EPS < vmin:
        blocks.append("volume: %g lots is under the %g minimum" % (lots, vmin))
    if vmax and lots > vmax + EPS:
        blocks.append("volume: %g lots is over the %g maximum" % (lots, vmax))
    if _f(c.get("max_lots")) and lots > _f(c["max_lots"]) + EPS:
        blocks.append("volume: %g lots is over your max_lots %g" % (lots, _f(c["max_lots"])))
    if step and not is_step(lots, step):
        blocks.append("volume: %g lots is not a multiple of %g" % (lots, step))

    # stop, loss, reward:risk
    entry, stop, target = r["entry"], r["stop"], r["target"]
    loss = None
    sign = 1 if r["side"] == "buy" else -1
    if not stop:
        if c.get("require_stop"):
            blocks.append("stop: no stop loss, and your rules require one")
        else:
            warns.append("no stop loss: the loss has no limit")
    elif (entry - stop) * sign <= 0:
        blocks.append("stop: %s is on the wrong side of the entry %s for a %s" % (stop, entry, r["side"]))
    else:
        point = _f(quote.get("point")) or (10 ** -int(spec["digits"]) if spec.get("digits") is not None else None)
        lvl = _f(spec.get("stopsLevel")) or 0
        if point and lvl and abs(entry - stop) < lvl * point - EPS:
            blocks.append("stop: %s is closer than the %g-point stops level" % (stop, lvl))
        per, why = per_lot_loss(r, d, c)
        if per is None:
            blocks.append("loss: " + why)
        else:
            loss = per * lots
            cap = _f(c.get("max_loss_per_trade_usd")) or 0
            info.append("entry %s%s, stop %s%s: %g lots x %s a lot = max loss %s (limit %s)" % (
                entry, " (the %s now)" % ("ask" if r["side"] == "buy" else "bid") if r["type"] == "market" else "",
                stop, ", target %s" % target if target else "", lots, money(per), money(loss),
                money(cap) if cap else "off"))
            if cap and loss > cap + 0.005:
                blocks.append("loss: %s at the stop, over your %s max loss per trade" % (money(loss), money(cap)))
            spread = _f(quote.get("spread"))
            pct = _f(c.get("max_spread_pct_of_stop"))
            if spread and pct and spread / abs(entry - stop) * 100 > pct:
                warns.append("the spread (%g) is %.0f%% of the stop distance: a wide spread for this stop"
                             % (spread, spread / abs(entry - stop) * 100))
        minrr = _f(c.get("min_reward_risk")) or 0
        if target:
            if (target - entry) * sign <= 0:
                blocks.append("reward:risk: the target %s is on the wrong side of the entry" % target)
            else:
                rr = abs(target - entry) / abs(entry - stop)
                info.append("reward:risk %.2f (min %g)" % (rr, minrr))
                if minrr and rr + EPS < minrr:
                    blocks.append("reward:risk: %.2f, under your %g minimum" % (rr, minrr))
        elif minrr:
            blocks.append("reward:risk: no target, so reward:risk cannot be checked")

    # the day
    day = today_so_far(d, c, now)
    for p in day["problems"]:
        blocks.append("open risk: " + p)
    maxday = _f(c.get("max_daily_loss_usd")) or 0
    used = day["realized_loss"] + day["open_risk"]
    info.append("today since %s: realized %s, at the stops of what is open %s, %d of %s trades" % (
        day["day_start_utc"], money(day["realized"]), money(day["open_risk"]), day["entries"],
        c.get("max_trades_per_day") or "unlimited"))
    if maxday and loss is not None:
        total = used + loss
        info.append("daily loss if every stop is hit: %s of %s" % (money(total), money(maxday)))
        if total > maxday + 0.005:
            blocks.append("daily loss: %s lost today + %s open at the stops + %s this trade = %s, over your %s"
                          % (money(day["realized_loss"]), money(day["open_risk"]), money(loss), money(total),
                             money(maxday)))
    maxt = int(_f(c.get("max_trades_per_day")) or 0)
    if maxt and day["entries"] >= maxt:
        blocks.append("trades: %d of %d trades already taken today" % (day["entries"], maxt))

    # friday
    cut = hhmm(c.get("no_entries_after_friday"), "no_entries_after_friday")
    et = to_eastern(now)
    if cut and et.weekday() == 4 and et.time() >= cut:
        blocks.append("friday: no new entries after %s New York on Friday (weekend gap)" % cut.strftime("%H:%M"))
    return finish(r, acct, blocks, warns, info, loss, now, day)


def finish(r, acct, blocks, warns, info, loss, now, day=None):
    return {"verdict": "BLOCK" if blocks else "PASS", "fingerprint": fingerprint(acct, r["plan"]),
            "account": {"login": acct.get("login"), "accountType": acct.get("accountType")},
            "order": {"symbol": r["symbol"], "side": r["side"], "type": r["type"], "lots": r["lots"],
                      "entry": r["entry"], "stop": r["stop"], "target": r["target"]},
            "loss_at_stop": None if loss is None else round(loss, 2), "blocks": blocks, "warnings": warns,
            "info": info, "day": day, "checked_for": now.strftime("%Y-%m-%dT%H:%M:%SZ")}


# ---------------------------------------------------------------- output

def report_size(s):
    out = ["SIZE  %s %s %s" % (s["side"], s["symbol"], s["type"]),
           "      entry %s, stop %s: %s lost a lot at the stop" % (s["entry"], s["stop"], money(s["loss_per_lot"])),
           "      allowed loss %s%s" % (money(s["allowed_loss"]),
                                         "" if s["daily_left"] is None else " (left today: %s)" % money(s["daily_left"])),
           "      lots %g, max loss %s (bound by %s)" % (s["lots"], money(s["loss_at_stop"]), s["bound"])]
    if s["note"]:
        out.append("      " + s["note"])
    return "\n".join(out)


def report_check(res):
    o = res["order"]
    out = ["%-5s %s %s %g lots %s, account %s (%s)" % (res["verdict"], o["side"], o["symbol"], o["lots"] or 0,
                                                     o["type"], res["account"].get("login"),
                                                     res["account"].get("accountType"))]
    out += ["        " + x for x in res["info"]]
    out += ["      - " + x for x in res["blocks"]]
    out += ["      ! " + x for x in res["warnings"]]
    return "\n".join(out)


def main(argv=None):
    ap = argparse.ArgumentParser(description="MT5 lot sizing and risk check (trader-mt5).")
    ap.add_argument("command", choices=("size", "check"))
    ap.add_argument("--dir", default="trader/mt5", help="the folder with the saved connector answers")
    ap.add_argument("--config", help="default: <dir>/config.json")
    ap.add_argument("--now", help="pretend it is this time (ISO, UTC without an offset)")
    ap.add_argument("--write", action="store_true", help="size: write the lots into plan.json")
    ap.add_argument("--no-write", action="store_true", help="check: do not record the verdict")
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    try:
        now = parse_utc(a.now) if a.now else datetime.datetime.now(datetime.timezone.utc).replace(
            microsecond=0, tzinfo=None)
        if now is None:
            raise MT5Error("--now wants an ISO time like 2026-12-03T11:10:00Z")
        d = load_dir(a.dir)
        cfg = read_json(a.config or os.path.join(a.dir, "config.json"), "config", required=False) or {}
        if not d.get("plan"):
            raise MT5Error("no plan.json in %s" % a.dir)
        if a.command == "size":
            res = size(d, cfg, now)
            if a.write:
                plan = dict(d["plan"])
                plan["lots"] = res["lots"]
                path = os.path.join(a.dir, "plan.json")
                with open(path + ".tmp", "w", encoding="utf-8") as fh:
                    json.dump(plan, fh, indent=2)
                    fh.write("\n")
                os.replace(path + ".tmp", path)
            print(json.dumps(res, indent=2) if a.json else report_size(res))
            return 0 if res["lots"] > 0 else 1
        res = check(d, cfg, now)
        if not a.no_write:
            sd = os.path.join(a.dir, "state")
            os.makedirs(sd, exist_ok=True)
            path = os.path.join(sd, "risk.json")
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(res, fh, indent=2)
                fh.write("\n")
            os.replace(path + ".tmp", path)
    except MT5Error as e:
        print("mt5.py: %s" % e, file=sys.stderr)
        return 1
    print(json.dumps(res, indent=2) if a.json else report_check(res))
    return 1 if res["verdict"] == "BLOCK" else 0


if __name__ == "__main__":
    sys.exit(main())
