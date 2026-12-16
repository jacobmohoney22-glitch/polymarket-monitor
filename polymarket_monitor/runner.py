from __future__ import annotations

from datetime import datetime, timezone

import requests

from .config import Config
from .notify import SEPARATOR, format_cluster, format_large, is_top_pick, pack_messages
from .signals import build_positions, find_clusters, find_large
from .state import SEEN_TTL_S, State

OVERLAP_S = 900   # re-read the last 15 min each run: absorbs indexing lag; uid dedupe handles repeats


def game_info(state, client, event_slug: str, condition_id: str, now_ts: int) -> dict:
    """{"start": epoch|None, "type": market type, "tags": [...]} for one pick, cached in state.
    A failed lookup returns what is known (nothing) and is retried on the next run."""
    if not event_slug:
        return {}
    ev = state.events.get(event_slug)
    lookup = getattr(client, "event_info", None)
    if ev is None and lookup is not None:
        try:
            info = lookup(event_slug)
        except (requests.RequestException, ValueError):
            info = None
        if info is not None:
            ev = state.events[event_slug] = {**info, "fetched": now_ts}
    if not ev:
        return {}
    m = (ev.get("markets") or {}).get(condition_id) or {}
    return {"start": m.get("start") or ev.get("start"), "type": m.get("type", ""),
            "tags": ev.get("tags", [])}


def run_once(cfg: Config, client, notifier, now: datetime | None = None,
             persist: bool = True) -> dict:
    now = now or datetime.now(timezone.utc)
    now_ts = int(now.timestamp())
    state = State.load(cfg.state_path)
    first_run = state.is_new
    summary = {"first_run": first_run, "wallets": 0, "new_fills": 0, "fetch_errors": 0,
               "cluster_alerts": 0, "large_alerts": 0, "alert_messages": 0,
               "truncated_wallets": 0, "excluded_fills": 0, "excluded_alerts": 0,
               "top_picks": 0}

    # 1. who are we following? (refresh the leaderboard every few hours)
    if not state.wallets or now_ts - state.wallets_refreshed >= cfg.refresh_hours * 3600:
        traders = client.leaderboard(cfg.category, cfg.leaderboard_window, cfg.top_n)
        if traders:
            state.set_wallets(traders, now_ts)
        elif not state.wallets:
            raise SystemExit("Leaderboard returned no traders; nothing to follow.")
    summary["wallets"] = len(state.wallets)

    # 2. new BUY fills from each followed wallet
    window_start = now_ts - cfg.window_hours * 3600
    for wallet in list(state.wallets):
        cursor = state.cursors.get(wallet)
        if cursor is None:
            since = window_start                 # new wallet: look back one full window
        else:                                    # never re-read past what fill-id memory covers
            since = max(cursor - OVERLAP_S, window_start, now_ts - (SEEN_TTL_S - 3600))
        try:
            fills = client.trades(wallet, since, cfg.max_pages)
        except requests.RequestException:
            summary["fetch_errors"] += 1
            continue                      # cursor not advanced -> retried next run
        kept = [f for f in fills if not cfg.excluded(f.event_slug or f.slug)]
        summary["excluded_fills"] += len(fills) - len(kept)
        summary["new_fills"] += state.add_fills(kept, cfg.min_fill_price, cfg.max_fill_price)
        if getattr(client, "last_truncated", False):
            summary["truncated_wallets"] += 1
        state.cursors[wallet] = now_ts

    # 3. signals (only fresh ones: stale news is never alerted)
    # (the league check here also covers buys saved before a league was excluded)
    positions = [p for p in build_positions(state.stakes, state.markets, state.wallets, cfg, now_ts)
                 if not cfg.excluded(p.event_slug)]
    others = [p for p in build_positions(state.outside, state.markets, state.wallets, cfg, now_ts)
              if not cfg.excluded(p.event_slug)]
    pending = []                                          # (sort_usd, key, text, counter, top)
    for p in find_large(positions, cfg, now_ts, others):
        key = f"large:{p.wallet}:{p.condition_id}:{p.outcome_index}"
        if key not in state.alerted:
            g = game_info(state, client, p.event_slug, p.condition_id, now_ts)
            if cfg.excluded_tags(g.get("tags")):          # e.g. a soccer league not in the list
                summary["excluded_alerts"] += 1
                continue
            pending.append((p.usd, key, format_large(p, state.wallets, now_ts, g, cfg.timezone),
                            "large_alerts", False))
    for c in find_clusters(positions, cfg, now_ts, others):
        key = f"cluster:{c.key}"
        if key in state.alerted:
            continue
        g = game_info(state, client, c.event_slug, c.condition_id, now_ts)
        if cfg.excluded_tags(g.get("tags")):
            summary["excluded_alerts"] += 1
            continue
        prefix = f"cluster:{c.condition_id}:{c.outcome_index}:"
        update = any(k.startswith(prefix) for k in state.alerted)   # same pick alerted before
        pending.append((c.total_usd, key,
                        format_cluster(c, state.wallets, now_ts, update, g, cfg.timezone),
                        "cluster_alerts", is_top_pick(c, g)))
    # top picks first, each in its own message so it gets its own notification
    pending.sort(key=lambda x: (x[4], x[0]), reverse=True)

    if first_run:
        for _, key, _, _, _ in pending:
            state.mark_alerted(key, now_ts)    # baseline: don't blast what already happened
    else:
        texts = [t for _, _, t, _, _ in pending]
        tops = [i for i, x in enumerate(pending) if x[4]]
        rest = [i for i, x in enumerate(pending) if not x[4]]
        groups = [[i] for i in tops] + [[rest[j] for j in g] for g in pack_messages([texts[i] for i in rest])]
        for group in groups:                   # bundles: one notification per burst of alerts
            if notifier.send(SEPARATOR.join(texts[i] for i in group)):
                summary["alert_messages"] += 1
                for i in group:                # only mark what was actually delivered
                    _, key, _, counter, top = pending[i]
                    state.mark_alerted(key, now_ts)
                    summary[counter] += 1
                    summary["top_picks"] += int(top)

    if first_run:
        state.started = now.isoformat()
        notifier.send(f"\U0001F3B2 POLYMARKET \u00b7 Monitor started. Following the top "
                      f"{summary['wallets']} {cfg.category} traders ({cfg.leaderboard_window} PnL), "
                      f"counting buys priced {cfg.min_fill_price:.2f}-{cfg.max_fill_price:.2f}"
                      + (f", skipping {', '.join(cfg.exclude_leagues)}" if cfg.exclude_leagues else "")
                      + ". "
                      f"Baseline loaded from {summary['new_fills']} recent buys; alerts begin "
                      f"with the next run.")

    state.prune(now_ts, cfg.window_hours)
    if persist:
        state.save(cfg.state_path)
    return summary
