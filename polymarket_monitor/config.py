from __future__ import annotations

import os
from dataclasses import dataclass

WINDOWS = ("day", "week", "month", "all")
# Esports leagues, by the first part of the Polymarket event link (polymarket.com/event/cs2-...)
ESPORTS = ("cs2", "lol", "dota2", "val", "r6siege", "ow", "mlbb", "hok", "cod", "sc2")
TENNIS = ("atp", "wta", "itf", "tennis", "challenger")
SOCCER = ("epl", "ucl", "uel", "uecl", "unl", "lal", "sea", "fl1", "bun", "bl2", "mls", "col", "col1",
          "ere", "por", "mex", "tur", "itsb", "bra", "bra2", "elc", "el1", "uwcl", "spl", "cdr", "jap",
          "es2", "bel1", "chi1", "fif", "dfb", "uae1", "arg", "afcq", "swe", "acle", "bol1", "aze1",
          "sco", "aus", "kor", "nor", "den", "aut", "sui", "gre", "rus", "ukr", "cze", "pol", "rou",
          "cro", "srb", "chn", "sau", "qat", "egy", "mar", "per", "ecu", "uru", "par", "ven", "usl",
          "conc", "copa", "wcq", "afcon", "fa", "efl", "fr2", "it2", "ligamx", "soccer")
# groups that can be named in EXCLUDE_LEAGUES; each also blocks events Polymarket tags that way,
# which catches league codes missing from the lists above
GROUPS = {"esports": ESPORTS, "soccer": SOCCER, "tennis": TENNIS}
DEFAULT_EXCLUDE = "esports,soccer,tennis"


def _get(env, key, default):
    value = env.get(key)
    return default if value is None or str(value).strip() == "" else str(value).strip()


def league_of(event_slug: str) -> str:
    return (event_slug or "").split("-", 1)[0].lower()


def parse_leagues(text: str) -> tuple:
    """Comma list of league codes. 'esports', 'soccer' and 'tennis' stand for whole lists;
    'none' excludes nothing."""
    out: list[str] = []
    for part in str(text).lower().replace(" ", "").split(","):
        if part in GROUPS:
            out.extend(GROUPS[part])
        elif part and part != "none":
            out.append(part)
    return tuple(dict.fromkeys(out))


@dataclass(frozen=True)
class Config:
    # who to follow
    category: str = "sports"
    leaderboard_window: str = "month"   # day | week | month | all
    top_n: int = 50
    refresh_hours: int = 6              # how often to re-read the leaderboard
    # what counts as a signal
    window_hours: int = 24              # bets older than this are ignored
    min_wallets: int = 3                # distinct top traders on the same pick
    cluster_window_min: int = 60        # ...who bought within this many minutes of each other
    max_alert_age_min: int = 45         # only alert if the latest buy is at most this old
    min_wallet_usd: float = 250.0       # a wallet's stake must be at least this to count
    cluster_min_usd: float = 3_000.0    # combined stake across the cluster
    large_bet_usd: float = 10_000.0     # one wallet, one pick
    max_price: float = 0.95             # ignore ~sure-thing buys (avg price above this)
    min_fill_price: float = 0.25        # buys below this price (longshots) are not counted
    max_fill_price: float = 0.85        # buys above this price (heavy favourites) are not counted
    max_pages: int = 6
    exclude_leagues: tuple = ESPORTS + SOCCER + TENNIS   # markets in these leagues are ignored
    exclude_tags: tuple = tuple(GROUPS)  # ...and events Polymarket tags as one of these sports
    timezone: str = "America/Chicago"   # for the game time shown in alerts
    # delivery / storage
    telegram_token: str = ""
    telegram_chat_id: str = ""
    state_path: str = "state/state.json"
    contact: str = ""                   # optional, added to the User-Agent

    @classmethod
    def from_env(cls, env=None) -> "Config":
        env = os.environ if env is None else env
        g = lambda k, d: _get(env, k, d)
        window = g("LEADERBOARD_WINDOW", "month").lower()
        if window not in WINDOWS:
            raise SystemExit(f"LEADERBOARD_WINDOW must be one of {WINDOWS}, got {window!r}")
        min_fill = float(g("MIN_FILL_PRICE", 0.25))
        max_fill = float(g("MAX_FILL_PRICE", 0.85))
        if not 0 <= min_fill < max_fill <= 1:
            raise SystemExit("MIN_FILL_PRICE and MAX_FILL_PRICE must satisfy "
                             f"0 <= MIN_FILL_PRICE < MAX_FILL_PRICE <= 1, got {min_fill} and {max_fill}")
        return cls(
            category=g("LEADERBOARD_CATEGORY", "sports").lower(),
            leaderboard_window=window,
            top_n=max(1, min(1000, int(g("TOP_N", 50)))),
            refresh_hours=int(g("REFRESH_HOURS", 6)),
            window_hours=int(g("WINDOW_HOURS", 24)),
            min_wallets=int(g("MIN_WALLETS", 3)),
            cluster_window_min=int(g("CLUSTER_WINDOW_MIN", 60)),
            max_alert_age_min=int(g("MAX_ALERT_AGE_MIN", 45)),
            min_wallet_usd=float(g("MIN_WALLET_USD", 250)),
            cluster_min_usd=float(g("CLUSTER_MIN_USD", 3000)),
            large_bet_usd=float(g("LARGE_BET_USD", 10000)),
            max_price=float(g("MAX_PRICE", 0.95)),
            min_fill_price=min_fill,
            max_fill_price=max_fill,
            max_pages=int(g("MAX_PAGES", 6)),
            exclude_leagues=parse_leagues(g("EXCLUDE_LEAGUES", DEFAULT_EXCLUDE)),
            exclude_tags=tuple(k for k in GROUPS
                               if k in str(g("EXCLUDE_LEAGUES", DEFAULT_EXCLUDE)).lower().replace(" ", "").split(",")),
            timezone=g("TIMEZONE", "America/Chicago"),
            telegram_token=g("TELEGRAM_BOT_TOKEN", ""),
            telegram_chat_id=g("TELEGRAM_CHAT_ID", ""),
            state_path=g("STATE_PATH", "state/state.json"),
            contact=g("CONTACT", ""),
        )

    def excluded(self, event_slug: str) -> bool:
        return league_of(event_slug) in self.exclude_leagues

    def excluded_tags(self, tags) -> bool:
        return bool(set(t.lower() for t in tags or ()) & set(self.exclude_tags))

    @property
    def user_agent(self) -> str:
        return "polymarket-monitor/1.0" + (f" ({self.contact})" if self.contact else "")

    def require_telegram(self) -> None:
        if not (self.telegram_token and self.telegram_chat_id):
            raise SystemExit("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required "
                             "(or use --dry-run).")
