from datetime import datetime, timedelta, timezone

import pytest

from polymarket_monitor.api import (PolymarketClient, parse_leaderboard, parse_trade,
                                    parse_trades_page)
from polymarket_monitor.config import Config
from polymarket_monitor.notify import format_cluster, pack_messages, split_message
from polymarket_monitor.runner import run_once
from polymarket_monitor.signals import build_positions as _build
from polymarket_monitor.signals import find_clusters as _clusters, find_large as _large
from polymarket_monitor.state import State
from tests.helpers import FakeClient, FakeNotifier, page, trade_row, traders

NOW = datetime(2026, 11, 10, 20, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


def cfg(tmp_path, **kw):
    return Config(state_path=str(tmp_path / "state.json"), **kw)


def fills(*rows):
    return [parse_trade(r) for r in rows]


def find_clusters(pos, c, now_ts=T):
    return _clusters(pos, c, now_ts)


def find_large(pos, c, now_ts=T):
    return _large(pos, c, now_ts)


def build_positions(fl, c, now_ts):
    """Go through State exactly like the runner does (fills -> buckets -> positions)."""
    st = State()
    st.add_fills(fl)
    return _build(st.stakes, st.markets, {}, c, now_ts)


# ---------- parsing ----------
def test_parse_trade_and_usd():
    f = parse_trade(trade_row("0xa", price=0.40, size=500, ts=T))
    assert (f.wallet, f.side, f.outcome, f.usd) == ("0xa", "BUY", "Lakers", 200.0)


def test_parse_trade_skips_unusable_rows():
    assert parse_trade({"proxy_wallet": "0xa"}) is None
    assert parse_trade(trade_row("0xa", size=0)) is None
    bad = trade_row("0xa"); bad["timestamp"] = "soon"
    assert parse_trade(bad) is None


def test_unlabeled_outcome_index_999():
    row = trade_row("0xa"); row["outcome_index"] = None
    assert parse_trade(row).outcome_index == 999


def test_parse_leaderboard():
    payload = {"data": [{"rank": 1, "user_id": "0xABC", "pnl": 123.5, "volume": 9,
                         "user_name": "Ace", "profile_image": "", "x_username": "", "verified": False}],
               "pagination": {}}
    (t,) = parse_leaderboard(payload)
    assert (t.wallet, t.name, t.rank, t.pnl) == ("0xabc", "Ace", 1, 123.5)


def test_pagination_cursor_only_when_has_more():
    fills_, cur = parse_trades_page(page([trade_row("0xa")], next_cursor="CUR"))
    assert len(fills_) == 1 and cur == "CUR"
    assert parse_trades_page(page([trade_row("0xa")]))[1] is None


def test_client_follows_cursor_and_resends_filters(monkeypatch):
    c = PolymarketClient("test", min_interval=0)
    calls = []
    pages = iter([page([trade_row("0xa", ts=1)], "C1"), page([trade_row("0xa", ts=2)], None)])
    monkeypatch.setattr(c, "_get_json", lambda path, params: (calls.append(dict(params)), next(pages))[1])
    out = c.trades("0xa", start=123)
    assert len(out) == 2 and "cursor" not in calls[0] and calls[1]["cursor"] == "C1"
    for p in calls:      # identical filters on every page
        assert (p["user"], p["side"], p["start"], p["taker_only"]) == ("0xa", "BUY", 123, "false")


# ---------- signals ----------
def test_fills_merge_into_one_position_with_weighted_price(tmp_path):
    fl = fills(trade_row("0xa", price=0.40, size=1000, ts=T - 600, tx="1"),
               trade_row("0xa", price=0.60, size=1000, ts=T - 300, tx="2"))
    (p,) = build_positions(fl, cfg(tmp_path), T)
    assert p.usd == 1000 and p.fills == 2 and round(p.avg_price, 2) == 0.50


def test_old_fills_and_sells_are_ignored(tmp_path):
    fl = fills(trade_row("0xa", ts=T - 30 * 3600), trade_row("0xb", side="SELL", ts=T - 60))
    assert build_positions(fl, cfg(tmp_path), T) == []


def test_large_bet(tmp_path):
    pos = build_positions(fills(trade_row("0xa", price=0.5, size=30000, ts=T - 60)), cfg(tmp_path), T)
    assert len(find_large(pos, cfg(tmp_path))) == 1          # $15,000 >= $10,000
    small = build_positions(fills(trade_row("0xa", price=0.5, size=10000, ts=T - 60)), cfg(tmp_path), T)
    assert find_large(small, cfg(tmp_path)) == []            # $5,000


def test_near_certain_buys_are_filtered(tmp_path):
    pos = build_positions(fills(trade_row("0xa", price=0.98, size=20000, ts=T - 60)), cfg(tmp_path), T)
    assert find_large(pos, cfg(tmp_path)) == []


def three(**over):
    return [trade_row(w, ts=T - 600, price=0.5, size=2000, **over) for w in ("0xa", "0xb", "0xc")]


def test_three_wallets_same_pick_is_a_cluster(tmp_path):
    pos = build_positions(fills(*three()), cfg(tmp_path), T)
    (c,) = find_clusters(pos, cfg(tmp_path))
    assert len(c.positions) == 3 and c.total_usd == 3000 and c.opposing_wallets == 0


@pytest.mark.parametrize("rows", [
    three()[:2],                                                        # only two wallets
    [trade_row(w, ts=T - 600, price=0.5, size=100) for w in ("0xa", "0xb", "0xc")],   # $50 each: dust
    [trade_row("0xa", ts=T - 600), trade_row("0xb", ts=T - 600),
     trade_row("0xc", ts=T - 600, oi=1, outcome="Celtics")],            # split across outcomes
    [trade_row(w, ts=T - 600, price=0.97, size=2000) for w in ("0xa", "0xb", "0xc")],  # sure thing
])
def test_non_clusters(tmp_path, rows):
    assert find_clusters(build_positions(fills(*rows), cfg(tmp_path), T), cfg(tmp_path)) == []


def test_opposing_side_is_reported(tmp_path):
    rows = three() + [trade_row("0xd", ts=T - 300, oi=1, outcome="Celtics", price=0.5, size=1000)]
    (c,) = find_clusters(build_positions(fills(*rows), cfg(tmp_path), T), cfg(tmp_path))
    assert (c.opposing_wallets, c.opposing_usd) == (1, 500.0)
    assert "Other side: 1 top trader" in format_cluster(c, {}, T)


def test_new_wallet_changes_cluster_key(tmp_path):
    a = find_clusters(build_positions(fills(*three()), cfg(tmp_path), T), cfg(tmp_path))[0]
    four = three() + [trade_row("0xd", ts=T - 60, price=0.5, size=2000)]
    b = find_clusters(build_positions(fills(*four), cfg(tmp_path), T), cfg(tmp_path))[0]
    assert a.key != b.key


# ---------- end to end ----------
WALLETS = ("0xa", "0xb", "0xc", "0xd")


def test_end_to_end_baseline_alert_once_restart(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS), {"0xd": [trade_row("0xd", cond="0xold", ts=T - 3000,
                                                            price=0.5, size=40000)]})   # $20k, pre-existing
    s1 = run_once(c, client, n, now=NOW)
    assert s1["first_run"] and len(n.sent) == 1 and "Monitor started" in n.sent[0]   # baseline: silent

    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, ts=t2 - 120, price=0.5, size=2000)]
    s2 = run_once(c, client, n, now=now2)
    assert s2["cluster_alerts"] == 1 and s2["large_alerts"] == 0   # old $20k bet not re-alerted
    assert "3 top traders" in n.sent[-1] and "Lakers" in n.sent[-1]

    before = len(n.sent)                                            # fresh process, same state file
    s3 = run_once(c, client, n, now=now2 + timedelta(minutes=10))
    assert s3["cluster_alerts"] == 0 and len(n.sent) == before


def test_large_bet_alert_after_baseline(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    client.rows["0xa"] = [trade_row("0xa", ts=int(now2.timestamp()) - 60, price=0.4, size=50000)]
    s = run_once(c, client, n, now=now2)
    assert s["large_alerts"] == 1 and "Large bet" in n.sent[-1] and "$20,000" in n.sent[-1]


def test_fetch_error_keeps_cursor_and_retries(tmp_path):
    c = cfg(tmp_path)
    client = FakeClient(traders("0xa", "0xb"), fail=("0xa",))
    s = run_once(c, client, FakeNotifier(), now=NOW)
    assert s["fetch_errors"] == 1
    st = State.load(c.state_path)
    assert "0xa" not in st.cursors and "0xb" in st.cursors


def test_cursor_overlap_and_window_floor(tmp_path):
    c = cfg(tmp_path)
    client = FakeClient(traders("0xa"))
    run_once(c, client, FakeNotifier(), now=NOW)
    run_once(c, client, FakeNotifier(), now=NOW + timedelta(minutes=10))
    (_, first), (_, second) = client.trade_calls
    assert first == T - 24 * 3600                         # first run: look back one window
    assert second == T - 900                              # then: previous fetch time minus 15-min overlap


def test_leaderboard_refreshes_only_on_schedule(tmp_path):
    c = cfg(tmp_path)
    client = FakeClient(traders("0xa"))
    run_once(c, client, FakeNotifier(), now=NOW)
    run_once(c, client, FakeNotifier(), now=NOW + timedelta(hours=1))
    assert client.lb_calls == 1
    run_once(c, client, FakeNotifier(), now=NOW + timedelta(hours=7))
    assert client.lb_calls == 2


def test_failed_send_is_retried(tmp_path):
    c = cfg(tmp_path)
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, FakeNotifier(), now=NOW)
    now2 = NOW + timedelta(minutes=10)
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, ts=int(now2.timestamp()) - 60, price=0.5, size=2000)]
    assert run_once(c, client, FakeNotifier(ok=False), now=now2)["cluster_alerts"] == 0
    assert run_once(c, client, FakeNotifier(), now=now2 + timedelta(minutes=10))["cluster_alerts"] == 1


def test_empty_leaderboard_with_no_wallets_stops(tmp_path):
    with pytest.raises(SystemExit):
        run_once(cfg(tmp_path), FakeClient([]), FakeNotifier(), now=NOW)


def test_corrupt_state_not_silently_reset(tmp_path):
    p = tmp_path / "state.json"
    p.write_text("{nope")
    with pytest.raises(SystemExit):
        State.load(str(p))


def test_prune_drops_old_stakes_and_fill_ids():
    s = State()
    s.add_fills(fills(trade_row("0xa", cond="0xold", ts=T - 40 * 3600),
                      trade_row("0xb", cond="0xnew", ts=T - 60)))
    s.prune(T, 24)
    assert [k.split("|")[1] for k in s.stakes] == ["0xnew"]
    assert list(s.markets) == ["0xnew"] and len(s.seen) == 1


def test_split_message_limit():
    assert all(len(c) <= 4096 for c in split_message("\n".join("x" * 90 for _ in range(200))))


def test_config_rejects_bad_window():
    with pytest.raises(SystemExit):
        Config.from_env({"LEADERBOARD_WINDOW": "year"})


def test_dust_wallet_does_not_fill_out_a_cluster(tmp_path):
    # two real stakes ($1,500 each = $3,000, enough dollars) plus one $50 wallet:
    # only passes the 3-wallet rule if the dust stake is wrongly counted
    rows = [trade_row("0xa", ts=T - 600, price=0.5, size=3000),
            trade_row("0xb", ts=T - 600, price=0.5, size=3000),
            trade_row("0xc", ts=T - 600, price=0.5, size=100)]
    assert find_clusters(build_positions(fills(*rows), cfg(tmp_path), T), cfg(tmp_path)) == []
    rows[2] = trade_row("0xc", ts=T - 600, price=0.5, size=1000)      # $500: a real stake
    assert len(find_clusters(build_positions(fills(*rows), cfg(tmp_path), T), cfg(tmp_path))) == 1


def test_same_fill_read_twice_counts_once(tmp_path):
    row = trade_row("0xa", ts=T - 60, price=0.5, size=40000, tx="0xsame")     # $20,000
    st = State()
    assert st.add_fills(fills(row)) == 1
    assert st.add_fills(fills(row)) == 0                    # overlap re-read is ignored
    (p,) = _build(st.stakes, st.markets, {}, cfg(tmp_path), T)
    assert p.usd == 20000 and p.fills == 1


def test_wallet_on_both_sides_is_ignored(tmp_path):
    # 0xa backs Lakers AND Celtics (market-making / hedging); 0xb and 0xc back Lakers
    rows = [trade_row("0xa", ts=T - 600, price=0.5, size=40000),
            trade_row("0xa", ts=T - 600, oi=1, outcome="Celtics", price=0.5, size=40000),
            trade_row("0xb", ts=T - 600, price=0.5, size=2000),
            trade_row("0xc", ts=T - 600, price=0.5, size=2000)]
    pos = build_positions(fills(*rows), cfg(tmp_path), T)
    assert find_large(pos, cfg(tmp_path)) == []              # 0xa's $20k bets don't count
    assert find_clusters(pos, cfg(tmp_path)) == []           # and 0xa doesn't make it 3 wallets
    one_sided = [r for r in rows if r["outcome_index"] == 0]
    assert len(find_clusters(build_positions(fills(*one_sided), cfg(tmp_path), T), cfg(tmp_path))) == 1


def test_state_stays_small_for_a_bot_heavy_day(tmp_path):
    import random
    random.seed(1)
    st = State()
    rows = []
    for w in range(50):                                      # ~15,000 fills in 24h, like the real dry run
        for i in range(300):
            pick = random.randrange(25)
            rows.append(trade_row(f"0x{w:040x}", cond=f"0x{pick:064x}", oi=pick % 2,
                                  ts=T - random.randrange(24 * 3600), size=random.uniform(10, 500),
                                  price=random.uniform(0.2, 0.8), tx=f"0x{w}-{i}"))
    st.add_fills(fills(*rows))
    st.prune(T, 24)
    path = tmp_path / "state.json"
    st.save(str(path))
    assert path.stat().st_size < 2_000_000                   # the per-fill version was ~10 MB


def test_truncation_is_reported(tmp_path):
    class Trunc(FakeClient):
        last_truncated = True
    s = run_once(cfg(tmp_path), Trunc(traders("0xa")), FakeNotifier(), now=NOW)
    assert s["truncated_wallets"] == 1


def test_truncation_flag_set_by_real_client(monkeypatch):
    c = PolymarketClient("test", min_interval=0)
    monkeypatch.setattr(c, "_get_json", lambda path, params: page([trade_row("0xa")], "MORE"))
    c.trades("0xa", start=1, max_pages=2)
    assert c.last_truncated is True
    monkeypatch.setattr(c, "_get_json", lambda path, params: page([trade_row("0xa")]))
    c.trades("0xa", start=1, max_pages=2)
    assert c.last_truncated is False


def test_every_polymarket_message_is_clearly_labelled(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, ts=t2 - 60, price=0.5, size=2000)]
    client.rows["0xd"] = [trade_row("0xd", cond="0xbig", ts=t2 - 60, price=0.4, size=50000)]
    run_once(c, client, n, now=now2)
    assert len(n.sent) == 2                      # start message + ONE bundle (cluster + large bet)
    assert all(m.startswith("\U0001F3B2") for m in n.sent)
    assert n.sent[1].count("POLYMARKET") == 2 and "Large bet" in n.sent[1] and "3 top traders" in n.sent[1]


# ---------- time-window clusters, freshness, bundling ----------
def at(wallet, minutes_ago, **kw):
    kw.setdefault("price", 0.5)
    kw.setdefault("size", 2000)
    return trade_row(wallet, ts=T - minutes_ago * 60, **kw)


def clusters_of(rows, tmp_path, **cfg_kw):
    c = cfg(tmp_path, **cfg_kw)
    return find_clusters(build_positions(fills(*rows), c, T), c)


def test_buys_far_apart_in_time_are_not_a_cluster(tmp_path):
    # three traders, but 3 hours apart: a follower could not get a similar price
    assert clusters_of([at("0xa", 200), at("0xb", 100), at("0xc", 10)], tmp_path) == []


def test_only_the_traders_inside_the_window_are_reported(tmp_path):
    rows = [at("0xold", 300), at("0xa", 25), at("0xb", 15), at("0xc", 5)]
    (cl,) = clusters_of(rows, tmp_path)
    assert {p.wallet for p in cl.positions} == {"0xa", "0xb", "0xc"}      # 0xold is hours earlier
    assert (cl.last_ts - cl.first_ts) // 60 == 20


def test_window_length_is_configurable(tmp_path):
    rows = [at("0xa", 40), at("0xb", 25), at("0xc", 5)]                   # spread = 35 min
    assert len(clusters_of(rows, tmp_path)) == 1                          # default 60-min window
    assert clusters_of(rows, tmp_path, cluster_window_min=20) == []


def test_stale_cluster_is_not_alerted(tmp_path):
    fresh = [at(w, 10) for w in ("0xa", "0xb", "0xc")]
    stale = [at(w, 180) for w in ("0xa", "0xb", "0xc")]                   # same trio, 3 hours ago
    assert len(clusters_of(fresh, tmp_path)) == 1
    assert clusters_of(stale, tmp_path) == []
    assert len(clusters_of([at(w, 40) for w in ("0xa", "0xb", "0xc")], tmp_path)) == 1   # < 45 min
    assert clusters_of([at(w, 50) for w in ("0xa", "0xb", "0xc")], tmp_path) == []       # > 45 min


def test_cluster_reports_price_range(tmp_path):
    rows = [at("0xa", 10, price=0.58), at("0xb", 8, price=0.60), at("0xc", 5, price=0.62)]
    (cl,) = clusters_of(rows, tmp_path)
    assert (round(cl.price_low, 2), round(cl.price_high, 2)) == (0.58, 0.62)
    msg = format_cluster(cl, {}, T)
    assert "within 5 min of each other" in msg and "0.58-0.62" in msg


def test_large_bet_must_be_recent_and_concentrated(tmp_path):
    c = cfg(tmp_path)
    one_hour = [at("0xa", 30 - i * 10, size=8000) for i in range(3)]            # $12k inside 60 min
    assert len(find_large(build_positions(fills(*one_hour), c, T), c)) == 1
    spread_out = [at("0xa", 600 - i * 90, size=5000) for i in range(8)]         # $20k over 10 hours
    assert find_large(build_positions(fills(*spread_out), c, T), c) == []
    stale = [at("0xa", 300, size=60000)]                                         # $30k, 5 hours ago
    assert find_large(build_positions(fills(*stale), c, T), c) == []


def test_new_top_wallet_with_old_history_causes_no_alerts(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders("0xa"))
    run_once(c, client, n, now=NOW)
    client.traders = traders("0xa", "0xb", "0xc", "0xd")                         # leaderboard shuffles
    now2 = NOW + timedelta(hours=7)                                              # past the refresh time
    t2 = int(now2.timestamp())
    for w in ("0xb", "0xc", "0xd"):                                              # their cluster was 5h ago
        client.rows[w] = [trade_row(w, ts=t2 - 5 * 3600, price=0.5, size=40000)]
    s = run_once(c, client, n, now=now2)
    assert s["cluster_alerts"] == 0 and s["large_alerts"] == 0 and len(n.sent) == 1


def test_burst_of_alerts_is_bundled_into_one_message(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders("0xa", "0xb", "0xc"))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, cond=f"0xgame{g}", title=f"Game {g}", ts=t2 - 120,
                                    price=0.5, size=2000) for g in range(3)]     # 3 picks x 3 traders
    s = run_once(c, client, n, now=now2)
    assert s["cluster_alerts"] == 3 and s["alert_messages"] == 1 and len(n.sent) == 2
    for g in range(3):
        assert f"Game {g}" in n.sent[1]


def test_pack_messages_never_splits_an_alert():
    texts = ["a" * 1500, "b" * 1500, "c" * 1500, "d" * 100]
    groups = pack_messages(texts, limit=3500)
    assert sorted(i for g in groups for i in g) == [0, 1, 2, 3] and len(groups) == 2
    assert pack_messages([]) == []


def test_second_alert_on_same_pick_is_labelled_update(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, ts=t2 - 300, price=0.5, size=2000)]
    run_once(c, client, n, now=now2)
    assert "UPDATE" not in n.sent[-1]
    now3 = now2 + timedelta(minutes=10)
    client.rows["0xd"] = [trade_row("0xd", ts=int(now3.timestamp()) - 60, price=0.5, size=2000)]
    s = run_once(c, client, n, now=now3)
    assert s["cluster_alerts"] == 1 and "UPDATE: now 4 top traders" in n.sent[-1]


# ---------- price band: only buys priced MIN_FILL_PRICE..MAX_FILL_PRICE count ----------
def test_price_band_defaults_and_env():
    c = Config.from_env({})
    assert (c.min_fill_price, c.max_fill_price) == (0.25, 0.85)
    c = Config.from_env({"MIN_FILL_PRICE": "0.3", "MAX_FILL_PRICE": "0.8"})
    assert (c.min_fill_price, c.max_fill_price) == (0.3, 0.8)


@pytest.mark.parametrize("lo,hi", [("0.9", "0.8"), ("-0.1", "0.8"), ("0.2", "1.5"), ("0.5", "0.5")])
def test_price_band_rejects_bad_values(lo, hi):
    with pytest.raises(SystemExit):
        Config.from_env({"MIN_FILL_PRICE": lo, "MAX_FILL_PRICE": hi})


def _band_scenario(tmp_path, long_price, fav_price, cluster_price):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    client.rows["0xa"] = [trade_row("0xa", cond="0xlong", ts=t2 - 60, price=long_price,
                                    size=20000 / long_price, tx="l")]                 # $20k
    client.rows["0xb"] = [trade_row("0xb", cond="0xfav", ts=t2 - 60, price=fav_price,
                                    size=30000 / fav_price, tx="f")]                  # $30k
    for w in ("0xb", "0xc", "0xd"):                                                   # $4k each
        client.rows.setdefault(w, []).append(trade_row(w, cond="0xpick", ts=t2 - 60, price=cluster_price,
                                        size=4000 / cluster_price, tx="c" + w))
    return run_once(c, client, n, now=now2)


def test_buys_outside_price_band_never_alert(tmp_path):
    s = _band_scenario(tmp_path, long_price=0.10, fav_price=0.95, cluster_price=0.90)
    assert s["large_alerts"] == 0 and s["cluster_alerts"] == 0


def test_same_buys_inside_price_band_do_alert(tmp_path):
    s = _band_scenario(tmp_path, long_price=0.40, fav_price=0.60, cluster_price=0.50)
    assert s["large_alerts"] == 2 and s["cluster_alerts"] == 1


def test_buys_on_band_edges_count(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    client.rows["0xa"] = [trade_row("0xa", cond="0xlo", ts=t2 - 60, price=0.25, size=60000)]   # $15k at 0.25
    client.rows["0xb"] = [trade_row("0xb", cond="0xhi", ts=t2 - 60, price=0.85, size=20000)]   # $17k at 0.85
    s = run_once(c, client, n, now=now2)
    assert s["large_alerts"] == 2


def test_only_in_band_part_of_a_position_counts(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    client.rows["0xa"] = [trade_row("0xa", ts=t2 - 120, price=0.50, size=16000, tx="in"),    # $8,000 counts
                          trade_row("0xa", ts=t2 - 60, price=0.90, size=10000, tx="out")]    # $9,000 doesn't
    s = run_once(c, client, n, now=now2)
    assert s["large_alerts"] == 0                    # $8,000 counted < $10,000 threshold
    client.rows["0xa"].append(trade_row("0xa", ts=t2 + 240, price=0.50, size=6000, tx="in2"))
    s = run_once(c, client, n, now=now2 + timedelta(minutes=5))
    assert s["large_alerts"] == 1 and "$11,000" in n.sent[-1]


def test_out_of_band_buy_on_other_side_still_marks_wallet_two_sided(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    client.rows["0xa"] = [trade_row("0xa", ts=t2 - 60, price=0.50, size=40000, tx="a"),       # $20k Lakers
                          trade_row("0xa", ts=t2 - 60, oi=1, outcome="Celtics", price=0.92,
                                    size=10000, tx="b")]                                       # $9.2k Celtics
    s = run_once(c, client, n, now=now2)
    assert s["large_alerts"] == 0                    # hedger: its Lakers buy is not a view


def test_outside_book_saved_and_pruned(tmp_path):
    st = State()
    st.add_fills(fills(trade_row("0xa", price=0.95, size=1000, ts=T - 60)), 0.25, 0.85)
    assert st.stakes == {} and len(st.outside) == 1
    path = str(tmp_path / "s.json")
    st.save(path)
    again = State.load(path)
    assert again.outside == st.outside
    again.prune(T + 2 * 86400, 24)
    assert again.outside == {} and again.markets == {}


def test_old_state_without_outside_book_loads(tmp_path):
    st = State({"started": "x", "stakes": {}, "markets": {}})
    assert st.outside == {}


# ---------- league exclusion (esports off by default) ----------
from polymarket_monitor.config import ESPORTS, SOCCER, TENNIS, league_of, parse_leagues  # noqa: E402


def test_league_parsing():
    assert league_of("cs2-navi-faze-2026-12-08") == "cs2" and league_of("") == ""
    assert parse_leagues("esports") == ESPORTS and parse_leagues("none") == ()
    assert parse_leagues("esports, UFC,cs2") == ESPORTS + ("ufc",)
    assert Config.from_env({}).exclude_leagues == ESPORTS + SOCCER + TENNIS
    assert Config.from_env({}).exclude_tags == ("esports", "soccer", "tennis")
    assert Config.from_env({"EXCLUDE_LEAGUES": "esports"}).exclude_tags == ("esports",)
    assert Config.from_env({"EXCLUDE_LEAGUES": "none"}).exclude_leagues == ()
    c = Config()
    assert c.excluded("lol-t1-geng-2026-12-08") and c.excluded("dota2-x-y") and not c.excluded("nba-lal-bos-2026-12-08")
    assert not c.excluded("lec-ame-aus-2026-08-13")          # a soccer league, not League of Legends


def test_esports_large_bet_is_not_alerted(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    client.rows["0xa"] = [trade_row("0xa", cond="0xcs", ts=t2 - 60, price=0.4, size=50000,
                                    event_slug="cs2-navi-faze-2026-11-10")]
    client.rows["0xb"] = [trade_row("0xb", cond="0xnba", ts=t2 - 60, price=0.4, size=50000,
                                    event_slug="nba-lal-bos-2026-11-10")]
    s = run_once(c, client, n, now=now2)
    assert s["large_alerts"] == 1 and s["excluded_fills"] == 1
    assert "Lakers" in n.sent[-1] and "cs2-" not in n.sent[-1]


def test_esports_cluster_and_saved_buys_are_skipped(tmp_path):
    c, n = cfg(tmp_path, exclude_leagues=()), FakeNotifier()       # esports allowed at first
    client = FakeClient(traders(*WALLETS))
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb"):
        client.rows[w] = [trade_row(w, ts=t2 - 120, price=0.5, size=2000, event_slug="val-sen-fnc-2026-11-10")]
    run_once(c, client, n, now=now2)                                 # 2 buys saved, no alert yet
    c2 = cfg(tmp_path)                                               # now esports are excluded
    now3 = now2 + timedelta(minutes=5)
    client.rows["0xc"] = [trade_row("0xc", ts=int(now3.timestamp()) - 60, price=0.5, size=2000,
                                    event_slug="val-sen-fnc-2026-11-10")]
    s = run_once(c2, client, n, now=now3)
    assert s["cluster_alerts"] == 0 and s["excluded_fills"] >= 1     # saved buys don't count either
    c3 = cfg(tmp_path, exclude_leagues=())
    s = run_once(c3, client, n, now=now3 + timedelta(minutes=1))
    assert s["cluster_alerts"] == 1                                  # control: same buys alert when allowed


# ---------- soccer / tennis off, game time, TOP PICK ----------
from polymarket_monitor.notify import game_line  # noqa: E402


def test_soccer_and_tennis_excluded_by_default():
    c = Config()
    for slug in ("epl-ars-che-2026-12-13", "ucl-rma-bay-2026-12-10", "atp-zarate-kicker-2026-12-04",
                 "wta-x-y-2026-12-04", "lal-bar-rma-2026-12-13"):
        assert c.excluded(slug), slug
    for slug in ("nba-was-nyk-2026-12-06", "nfl-kc-buf-2026-12-14", "nhl-x-y", "cfb-a-b", "cbb-a-b", "ufc-a-b"):
        assert not c.excluded(slug), slug
    assert c.excluded_tags(["sports", "Soccer"]) and not c.excluded_tags(["sports", "nba", "basketball"])


def test_parse_event():
    from polymarket_monitor.api import parse_event
    info = parse_event([{"startTime": "2026-12-06T23:00:00Z",
                         "tags": [{"slug": "nba"}, {"slug": "basketball"}],
                         "markets": [{"conditionId": "0xc", "gameStartTime": "2026-12-06 23:30:00+00",
                                      "sportsMarketType": "moneyline"}]}])
    assert info["tags"] == ["nba", "basketball"]
    assert info["markets"]["0xc"] == {"start": int(datetime(2026, 12, 6, 23, 30, tzinfo=timezone.utc).timestamp()),
                                      "type": "moneyline"}
    assert parse_event([]) is None and parse_event({"error": "x"}) is None


def test_game_line():
    now = int(datetime(2026, 12, 15, 20, 0, tzinfo=timezone.utc).timestamp())    # 2:00 PM CST
    assert game_line(None, now) == "\U0001F552 Game time: not listed"
    s = game_line(now + 2 * 3600 + 15 * 60, now)
    assert "4:15 PM CST today" in s and "starts in 2h 15m" in s
    s = game_line(now - 40 * 60, now)
    assert "1:20 PM CST today" in s and "in progress" in s and "started 40m ago" in s
    assert "tomorrow" in game_line(now + 12 * 3600, now)


class GameClient(FakeClient):
    def __init__(self, *a, info=None, **kw):
        super().__init__(*a, **kw)
        self.info, self.event_calls = info or {}, []

    def event_info(self, slug):
        self.event_calls.append(slug)
        return self.info.get(slug)


def _info(cond, mtype, start, tags=("sports", "nba", "basketball")):
    return {"start": start, "tags": list(tags), "markets": {cond: {"start": start, "type": mtype}}}


def _cluster_run(tmp_path, info, opposing=False, slug="nba-lal-bos-2026-11-10", cond="0xcond1"):
    c, n = cfg(tmp_path), FakeNotifier()
    client = GameClient(traders(*WALLETS), info=info)
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, cond=cond, ts=t2 - 120, price=0.5, size=2000, event_slug=slug)]
    if opposing:
        client.rows["0xd"] = [trade_row("0xd", cond=cond, oi=1, outcome="Celtics", ts=t2 - 120,
                                        price=0.5, size=2000, event_slug=slug)]
    s = run_once(c, client, n, now=now2)
    return s, n, client


def test_top_pick_for_moneyline_consensus_with_nobody_opposite(tmp_path):
    start = T + 3 * 3600
    s, n, client = _cluster_run(tmp_path, {"nba-lal-bos-2026-11-10": _info("0xcond1", "moneyline", start)})
    assert s["cluster_alerts"] == 1 and s["top_picks"] == 1
    msg = n.sent[-1]
    assert "TOP PICK" in msg and "nobody on the other side" in msg and "Other side: no top trader" in msg
    assert "Game time:" in msg and "starts in" in msg and "(Moneyline)" in msg


def test_spread_with_nobody_opposite_is_marked_but_not_top(tmp_path):
    s, n, _ = _cluster_run(tmp_path, {"nba-lal-bos-2026-11-10": _info("0xcond1", "spreads", T - 1800)})
    assert s["cluster_alerts"] == 1 and s["top_picks"] == 0
    msg = n.sent[-1]
    assert "TOP PICK" not in msg and "nobody on the other side" in msg and "in progress" in msg


def test_consensus_with_money_opposite_is_plain(tmp_path):
    s, n, _ = _cluster_run(tmp_path, {"nba-lal-bos-2026-11-10": _info("0xcond1", "moneyline", T)},
                           opposing=True)
    msg = [m for m in n.sent if "top traders" in m][-1]
    assert s["top_picks"] == 0 and "TOP PICK" not in msg and "Other side: 1 top trader" in msg


def test_tagged_soccer_event_is_dropped_even_with_unknown_code(tmp_path):
    slug = "zzz-foo-bar-2026-11-10"                                  # code not in any list
    s, n, _ = _cluster_run(tmp_path, {slug: _info("0xcond1", "moneyline", T, ("sports", "soccer"))},
                           slug=slug)
    assert s["cluster_alerts"] == 0 and s["excluded_alerts"] == 1


def test_game_lookup_failure_still_alerts(tmp_path):
    s, n, _ = _cluster_run(tmp_path, {})                             # lookup returns nothing
    assert s["cluster_alerts"] == 1 and "Game time: not listed" in n.sent[-1]


def test_top_pick_is_sent_alone_and_first(tmp_path):
    c, n = cfg(tmp_path), FakeNotifier()
    start = T + 3600
    info = {"nba-a-b-2026-11-10": _info("0xtop", "moneyline", start),
            "nba-c-d-2026-11-10": _info("0xplain", "moneyline", start)}
    client = GameClient(traders(*WALLETS), info=info)
    run_once(c, client, n, now=NOW)
    now2 = NOW + timedelta(minutes=10)
    t2 = int(now2.timestamp())
    for w in ("0xa", "0xb", "0xc"):
        client.rows[w] = [trade_row(w, cond="0xtop", ts=t2 - 120, price=0.5, size=2000, event_slug="nba-a-b-2026-11-10"),
                          trade_row(w, cond="0xplain", ts=t2 - 120, price=0.5, size=9000, event_slug="nba-c-d-2026-11-10")]
    client.rows["0xd"] = [trade_row("0xd", cond="0xplain", oi=1, outcome="Celtics", ts=t2 - 120, price=0.5,
                                    size=2000, event_slug="nba-c-d-2026-11-10")]
    before = len(n.sent)
    s = run_once(c, client, n, now=now2)
    new = n.sent[before:]
    assert s["top_picks"] == 1 and len(new) == 2
    assert "TOP PICK" in new[0] and "- - -" not in new[0] and "TOP PICK" not in new[1]
    # game info is cached: a second run makes no new lookups
    calls = len(client.event_calls)
    run_once(c, client, n, now=now2 + timedelta(minutes=5))
    assert len(client.event_calls) == calls
