from __future__ import annotations

import json
import os
import tempfile

from .api import Fill, Trader

BUCKET_S = 900              # stakes are summed into 15-minute buckets (keeps state small)
SEEN_TTL_S = 6 * 3600       # remember fill ids this long, to de-duplicate re-reads
ALERT_TTL_S = 3 * 86400
EVENT_TTL_S = 12 * 3600     # re-read an event's game time / tags after this long


class State:
    """What the bot remembers between runs, so nothing is alerted twice.

    Individual fills are NOT stored: bots can make hundreds per day, so each wallet's buys on a
    pick are summed into 15-minute buckets. Only fill ids from the last few hours are kept, to
    avoid double-counting when a run re-reads its overlap window.
    """

    def __init__(self, data: dict | None = None):
        d = data or {}
        self.started: str | None = d.get("started")
        self.wallets: dict[str, dict] = dict(d.get("wallets", {}))    # wallet -> name/rank/pnl
        self.wallets_refreshed: int = int(d.get("wallets_refreshed", 0))
        self.cursors: dict[str, int] = dict(d.get("cursors", {}))     # wallet -> last fetch ts
        self.markets: dict[str, dict] = dict(d.get("markets", {}))    # cond -> title/event/outcomes
        self.stakes: dict[str, dict] = dict(d.get("stakes", {}))      # "wallet|cond|oi" -> buckets
        # buys outside the counted price band: never alerted on, but still used to spot
        # wallets that hold both sides of a market
        self.outside: dict[str, dict] = dict(d.get("outside", {}))
        self.seen: dict[str, int] = dict(d.get("seen", {}))           # fill uid -> ts
        self.alerted: dict[str, int] = dict(d.get("alerted", {}))     # alert key -> ts
        self.events: dict[str, dict] = dict(d.get("events", {}))      # event slug -> game info

    @property
    def is_new(self) -> bool:
        return not self.started

    @classmethod
    def load(cls, path: str) -> "State":
        if not os.path.exists(path):
            return cls()
        try:
            with open(path) as f:
                return cls(json.load(f))
        except json.JSONDecodeError as e:
            raise SystemExit(f"State file {path} is corrupt ({e}). "
                             "Delete it deliberately to start fresh.")

    def save(self, path: str) -> None:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
        with os.fdopen(fd, "w") as f:
            json.dump({"started": self.started, "wallets": self.wallets,
                       "wallets_refreshed": self.wallets_refreshed, "cursors": self.cursors,
                       "markets": self.markets, "stakes": self.stakes, "outside": self.outside,
                       "seen": self.seen, "events": self.events,
                       "alerted": self.alerted}, f, separators=(",", ":"), sort_keys=True)
        os.replace(tmp, path)

    def set_wallets(self, traders: list[Trader], now_ts: int) -> None:
        self.wallets = {t.wallet: {"name": t.name, "rank": t.rank, "pnl": t.pnl}
                        for t in traders}
        self.wallets_refreshed = now_ts
        self.cursors = {w: c for w, c in self.cursors.items() if w in self.wallets}

    def add_fills(self, fills: list[Fill], min_price: float = 0.0, max_price: float = 1.0) -> int:
        """Store new BUY fills. Fills priced outside [min_price, max_price] go to `outside`:
        they never count toward an alert, but still reveal two-sided wallets."""
        new = 0
        for f in fills:
            if f.side != "BUY" or f.uid in self.seen:
                continue
            self.seen[f.uid] = f.ts
            new += 1
            m = self.markets.setdefault(f.condition_id, {"t": "", "e": "", "o": {}})
            if f.title:
                m["t"] = f.title
            if f.event_slug:
                m["e"] = f.event_slug
            m["o"][str(f.outcome_index)] = f.outcome
            key = f"{f.wallet}|{f.condition_id}|{f.outcome_index}"
            book = self.stakes if min_price <= f.price <= max_price else self.outside
            b = book.setdefault(key, {}).setdefault(
                str(f.ts // BUCKET_S * BUCKET_S), [0.0, 0.0, 0, 0])
            b[0] += f.usd
            b[1] += f.size
            b[2] += 1
            b[3] = max(b[3], f.ts)
        return new

    def mark_alerted(self, key: str, now_ts: int) -> None:
        self.alerted[key] = now_ts

    def prune(self, now_ts: int, window_hours: int) -> None:
        cutoff = now_ts - window_hours * 3600
        for book in (self.stakes, self.outside):
            for key in list(book):
                kept = {b: v for b, v in book[key].items() if int(b) + BUCKET_S > cutoff}
                if kept:
                    book[key] = kept
                else:
                    del book[key]
        live = {k.split("|")[1] for k in self.stakes} | {k.split("|")[1] for k in self.outside}
        self.markets = {c: m for c, m in self.markets.items() if c in live}
        self.seen = {u: t for u, t in self.seen.items() if t >= now_ts - SEEN_TTL_S}
        self.alerted = {k: v for k, v in self.alerted.items() if v >= now_ts - ALERT_TTL_S}
        self.events = {k: v for k, v in self.events.items()
                       if v.get("fetched", 0) >= now_ts - EVENT_TTL_S}
