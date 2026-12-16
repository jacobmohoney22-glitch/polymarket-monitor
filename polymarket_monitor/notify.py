from __future__ import annotations

import html
from datetime import datetime, timedelta, timezone

import requests

from .signals import Cluster, Position

TELEGRAM_LIMIT = 4096


def _esc(s: str) -> str:
    return html.escape(s or "", quote=False)


def _usd(v: float) -> str:
    return f"${v:,.0f}"


def _ago(ts: int, now_ts: int) -> str:
    m = max(0, (now_ts - ts) // 60)
    return f"{m}m ago" if m < 90 else f"{m // 60}h ago"


def _who(p: Position, traders: dict) -> str:
    t = traders.get(p.wallet, {})
    name = t.get("name") or p.name or f"{p.wallet[:6]}...{p.wallet[-4:]}"
    return f"{_esc(name)} (#{t['rank']})" if t.get("rank") else _esc(name)


def _link(event_slug: str) -> str:
    if not event_slug:
        return ""
    url = html.escape(f"https://polymarket.com/event/{event_slug}", quote=True)
    return f'\n<a href="{url}">View market</a>'


MONEYLINE = ("moneyline", "child_moneyline", "first_half_moneyline")
MTYPE = {"moneyline": "Moneyline", "child_moneyline": "Moneyline", "first_half_moneyline":
         "1st-half moneyline", "spreads": "Spread", "first_half_spreads": "1st-half spread",
         "totals": "Over/under", "first_half_totals": "1st-half over/under",
         "team_totals": "Team total"}


def _zone(name: str):
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:                          # no tz database: fall back to US Central
        return timezone(timedelta(hours=-6), "CT")


def _span(sec: int) -> str:
    m = max(0, sec) // 60
    if m < 60:
        return f"{m}m"
    return f"{m // 60}h {m % 60:02d}m" if m < 24 * 60 else f"{m // 1440}d {m % 1440 // 60}h"


def game_line(start_ts: int | None, now_ts: int, tz: str = "America/Chicago") -> str:
    """When the game starts (or started), in the user's time zone."""
    if not start_ts:
        return "\U0001F552 Game time: not listed"
    z = _zone(tz)
    when, now = datetime.fromtimestamp(start_ts, z), datetime.fromtimestamp(now_ts, z)
    hour = when.strftime("%I:%M %p").lstrip("0")
    day = ("today" if when.date() == now.date() else
           "tomorrow" if when.date() == now.date() + timedelta(days=1) else
           "yesterday" if when.date() == now.date() - timedelta(days=1) else when.strftime("%a %b %d"))
    stamp = f"{hour} {when.strftime('%Z')} {day}".strip()
    if start_ts > now_ts:
        return f"\U0001F552 Game time: {stamp} (starts in {_span(start_ts - now_ts)})"
    return f"\U0001F552 Game time: {stamp} \u2014 <b>in progress</b> (started {_span(now_ts - start_ts)} ago)"


def is_top_pick(c: Cluster, game: dict | None) -> bool:
    """Consensus with nobody on the other side, on a moneyline: the best alert type in review."""
    return c.opposing_wallets == 0 and (game or {}).get("type") in MONEYLINE


def format_cluster(c: Cluster, traders: dict, now_ts: int, update: bool = False,
                   game: dict | None = None, tz: str = "America/Chicago") -> str:
    n = len(c.positions)
    game = game or {}
    mtype = MTYPE.get(game.get("type") or "", "")
    if is_top_pick(c, game):
        what = f"UPDATE: now {n} top traders" if update else f"{n} top traders"
        head = ("\u2B50\u2B50\u2B50 <b>TOP PICK \u00b7 POLYMARKET</b> \u2B50\u2B50\u2B50\n"
                f"<b>{what} on the same moneyline \u2014 nobody on the other side</b>")
    elif c.opposing_wallets == 0:
        what = f"UPDATE: now {n} top traders" if update else f"{n} top traders"
        head = (f"\u2B50 <b>POLYMARKET \u00b7 {what} on the same pick \u2014 nobody on the other side</b>"
                + (f" ({mtype.lower()})" if mtype else ""))
    else:
        head = (f"\U0001F3B2 <b>POLYMARKET \u00b7 UPDATE: now {n} top traders on the same pick</b>" if update
                else f"\U0001F3B2 <b>POLYMARKET \u00b7 {n} top traders on the same pick</b>")
    spread = max(1, round((c.last_ts - c.first_ts) / 60))
    price = (f"{c.price_low:.2f}" if round(c.price_low, 2) == round(c.price_high, 2)
             else f"{c.price_low:.2f}-{c.price_high:.2f}")
    lines = [head, f"{_esc(c.title)}" + (f"  ({mtype})" if mtype else ""),
             game_line(game.get("start"), now_ts, tz),
             f"Pick: <b>{_esc(c.outcome)}</b>  |  {_usd(c.total_usd)} combined",
             f"Bought within {spread} min of each other  |  price {price}", ""]
    for p in c.positions:
        lines.append(f"\u2022 {_who(p, traders)}: {_usd(p.usd)} @ {p.avg_price:.2f} "
                     f"({p.fills} fill{'s' if p.fills != 1 else ''}, last {_ago(p.last_ts, now_ts)})")
    if c.opposing_wallets:
        lines += ["", f"Other side: {c.opposing_wallets} top trader"
                      f"{'s' if c.opposing_wallets != 1 else ''}, {_usd(c.opposing_usd)}"]
    else:
        lines += ["", "Other side: no top trader"]
    return "\n".join(lines) + _link(c.event_slug)


def format_large(p: Position, traders: dict, now_ts: int, game: dict | None = None,
                 tz: str = "America/Chicago") -> str:
    game = game or {}
    mtype = MTYPE.get(game.get("type") or "", "")
    return (f"🎲 <b>POLYMARKET · Large bet by a top trader</b>\n"
            f"{_who(p, traders)}: {_usd(p.usd)} @ {p.avg_price:.2f} "
            f"({p.fills} fill{'s' if p.fills != 1 else ''}, last {_ago(p.last_ts, now_ts)})\n"
            f"{_esc(p.title)}" + (f"  ({mtype})" if mtype else "") + "\n"
            + game_line(game.get("start"), now_ts, tz) + "\n"
            f"Pick: <b>{_esc(p.outcome)}</b>") + _link(p.event_slug)


SEPARATOR = "\n\n- - - - - - - - - -\n\n"


def pack_messages(texts: list[str], limit: int = 3500) -> list[list[int]]:
    """Group whole alerts into as few Telegram messages as fit (an alert is never split),
    so a burst of alerts is one notification instead of many."""
    groups, cur, size = [], [], 0
    for i, t in enumerate(texts):
        add = len(t) + len(SEPARATOR)
        if cur and size + add > limit:
            groups.append(cur)
            cur, size = [], 0
        cur.append(i)
        size += add
    if cur:
        groups.append(cur)
    return groups


def split_message(text: str, limit: int = TELEGRAM_LIMIT - 100) -> list[str]:
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        cut = limit if cut <= 0 else cut
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    chunks.append(text)
    return chunks


class ConsoleNotifier:
    def send(self, text: str) -> bool:
        print("---- ALERT ----\n" + text + "\n")
        return True


class TelegramNotifier:
    def __init__(self, token: str, chat_id: str, session: requests.Session | None = None):
        self.url = f"https://api.telegram.org/bot{token}/sendMessage"
        self.chat_id = chat_id
        self.session = session or requests.Session()

    def send(self, text: str) -> bool:
        ok = True
        for chunk in split_message(text):
            try:
                r = self.session.post(self.url, timeout=20, json={
                    "chat_id": self.chat_id, "text": chunk, "parse_mode": "HTML",
                    "disable_web_page_preview": True})
                if r.status_code != 200:
                    ok = False
                    print(f"telegram send failed: HTTP {r.status_code} {r.text[:200]}")
            except requests.RequestException as e:
                ok = False
                print(f"telegram send failed: {type(e).__name__}")   # never print the URL (token)
        return ok
