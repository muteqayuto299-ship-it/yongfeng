"""Load Databento CBOT outright futures OHLCV and optional open interest."""

import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from itertools import islice
import os
import re
from zoneinfo import ZoneInfo


DATASET = "GLBX.MDP3"
ROOTS = ("ZS", "ZL", "ZM", "ZC", "ZW")
MONTHS = {letter: month for month, letter in enumerate("FGHJKMNQUVXZ", 1)}
SYMBOL = re.compile(r"(ZS|ZL|ZM|ZC|ZW)([FGHJKMNQUVXZ])(\d{1,2}|\d{4})")
UPSERT = """
    INSERT INTO public.daily_data AS old (
        contract_code, trade_date, root_code, raw_symbol, delivery_month,
        open, high, low, close, vol
    ) VALUES %s
    ON CONFLICT (contract_code, trade_date) DO UPDATE SET
        raw_symbol = EXCLUDED.raw_symbol, open = EXCLUDED.open,
        high = EXCLUDED.high, low = EXCLUDED.low, close = EXCLUDED.close,
        vol = EXCLUDED.vol, roll_rule = EXCLUDED.roll_rule, updated_at = now()
    WHERE (old.raw_symbol, old.open, old.high, old.low, old.close, old.vol, old.roll_rule)
       IS DISTINCT FROM
          (EXCLUDED.raw_symbol, EXCLUDED.open, EXCLUDED.high, EXCLUDED.low,
           EXCLUDED.close, EXCLUDED.vol, EXCLUDED.roll_rule)
"""


def parse_contract(raw_symbol, trade_date):
    match = SYMBOL.fullmatch(raw_symbol)
    if not match:
        return None

    root, month_code, year_suffix = match.groups()
    month = MONTHS[month_code]
    year = int(year_suffix)
    if len(year_suffix) < 4:
        # Map the exchange suffix to the next matching, unexpired delivery month.
        period = 10 ** len(year_suffix)
        year = trade_date.year - trade_date.year % period + year
        if (year, month) < (trade_date.year, trade_date.month):
            year += period
    if (year, month) < (trade_date.year, trade_date.month) or year > trade_date.year + 8:
        raise ValueError(f"Unexpected delivery month for {raw_symbol} on {trade_date}")
    return root, f"{root}{month_code}{year}", date(year, month, 1)


def resolve_symbols(client, instrument_ids, start, end):
    mappings = {}
    remaining = iter(sorted(set(instrument_ids)))
    while batch := list(islice(remaining, 1000)):
        response = client.symbology.resolve(
            dataset=DATASET, symbols=batch, stype_in="instrument_id", stype_out="raw_symbol",
            start_date=start, end_date=end,
        )
        for key, intervals in response["result"].items():
            mappings[int(key)] = [
                (date.fromisoformat(item["d0"]), date.fromisoformat(item["d1"]), item["s"])
                for item in intervals
            ]
    return mappings


def resolve_symbol_on(mappings, instrument_id, trade_date):
    matches = {
        symbol for start, end, symbol in mappings.get(instrument_id, ())
        if start <= trade_date < end
    }
    if len(matches) != 1:
        raise ValueError(f"Unresolved instrument {instrument_id} on {trade_date}")
    return next(iter(matches))


def resolve_intraday_definitions(client, instrument_ids, session_start, available_end):
    target = session_start.date()
    mappings = {}
    remaining = iter(sorted(set(instrument_ids)))
    while batch := list(islice(remaining, 1000)):
        definitions = client.timeseries.get_range(
            dataset=DATASET, schema="definition", stype_in="instrument_id", symbols=batch,
            start=session_start, end=available_end,
        ).to_df(map_symbols=False)
        pairs = definitions[["instrument_id", "raw_symbol"]].drop_duplicates()
        for instrument_id, symbol in pairs.itertuples(index=False, name=None):
            mappings.setdefault(instrument_id, []).append((target, target + timedelta(days=1), symbol))
    return mappings


def build_rows(bars, mappings, roots):
    rows = {}
    for bar in bars.itertuples():
        # These CBOT grain sessions begin and end within the bar's UTC date.
        trade_date = bar.Index.date()
        if trade_date.weekday() >= 5:
            continue
        raw_symbol = resolve_symbol_on(mappings, bar.instrument_id, trade_date)
        contract = parse_contract(raw_symbol, trade_date)
        if contract is None or contract[0] not in roots or bar.volume == 0:
            continue
        root, code, delivery_month = contract
        prices = tuple(Decimal(int(price)).scaleb(-9) for price in (bar.open, bar.high, bar.low, bar.close))
        key = code, trade_date
        row = (*key, root, raw_symbol, delivery_month, *prices, int(bar.volume))
        if rows.setdefault(key, row) != row:
            raise ValueError(f"Conflicting bars for {code} on {trade_date}")
    return sorted(rows.values(), key=lambda row: (row[1], row[2], row[4]))


def fetch_open_interest(client, parents, roots, start, end, publication_end, publication_start=None):
    import pandas as pd
    from databento import BentoClientError, StatType

    available = client.metadata.get_dataset_range(DATASET)
    statistics_end = available.get("schema", {}).get("statistics", {}).get("end", available["end"])
    query_end = min(pd.to_datetime(publication_end, utc=True), pd.to_datetime(statistics_end, utc=True))
    query_start = pd.to_datetime(publication_start or start, utc=True)
    if query_end <= query_start:
        return [], None
    query = dict(
        dataset=DATASET, symbols=parents, stype_in="parent", schema="statistics",
        start=query_start,
    )
    try:
        result = client.timeseries.get_range(**query, end=query_end)
    except BentoClientError as exc:
        permitted = re.search(r"end time before (\d{4}-\d\d-\d\dT[\d:.]+Z)", str(exc))
        if not permitted:
            raise
        cutoff = pd.Timestamp(permitted[1]).floor("s") - pd.Timedelta(seconds=1)
        if not query_start < cutoff < query_end:
            raise
        result = client.timeseries.get_range(**query, end=cutoff)
        query_end = cutoff
    print(f"Statistics publication data through {query_end.isoformat()}", flush=True)
    statistics = result.to_df(price_type="fixed", map_symbols=False)
    if statistics.empty:
        return [], query_end.floor("us").to_pydatetime()
    print(f"Statistics API fields: {statistics.index.name}, {', '.join(statistics.columns)}", flush=True)
    print(f"Statistics API types: {sorted(statistics['stat_type'].unique().tolist())}", flush=True)

    interest = statistics.loc[statistics["stat_type"] == int(StatType.OPEN_INTEREST)].copy()
    interest["trade_date"] = interest["ts_ref"].dt.date
    interest = interest.loc[
        interest["trade_date"].between(start, end) & (interest["ts_ref"].dt.day_of_week < 5)
    ]
    # The last publication for a reference date may correct an earlier value.
    interest = interest.sort_values([statistics.index.name, "sequence"], kind="stable")
    interest = interest.drop_duplicates(["instrument_id", "trade_date"], keep="last")
    mappings = {}
    if not interest.empty:
        first_ref, last_ref = interest["trade_date"].min(), interest["trade_date"].max()
        last_start = datetime.combine(last_ref, time(), timezone.utc)
        if last_start + timedelta(days=1) > query_end:
            prior = interest.loc[interest["trade_date"] < last_ref]
            mappings = resolve_symbols(client, prior["instrument_id"].tolist(), first_ref, last_ref)
            recent_ids = interest.loc[interest["trade_date"] == last_ref, "instrument_id"].tolist()
            recent = resolve_intraday_definitions(client, recent_ids, last_start, query_end)
            for instrument_id, intervals in recent.items():
                mappings.setdefault(instrument_id, []).extend(intervals)
        else:
            mappings = resolve_symbols(client, interest["instrument_id"].tolist(), first_ref, last_ref + timedelta(days=1))
    rows = {}
    for stat in interest.itertuples():
        if stat.update_action == 2 or pd.isna(stat.quantity) or not 0 <= stat.quantity < 2**63 - 1:
            continue
        symbol = resolve_symbol_on(mappings, stat.instrument_id, stat.trade_date)
        contract = parse_contract(symbol, stat.trade_date)
        if contract is None or contract[0] not in roots:
            continue
        _, code, _ = contract
        key = code, stat.trade_date
        quantity = int(stat.quantity)
        if rows.setdefault(key, quantity) != quantity:
            raise ValueError(f"Conflicting open interest for {code} on {stat.trade_date}")
    return [(*key, qty) for key, qty in sorted(rows.items(), key=lambda item: (item[0][1], item[0][0]))], query_end.floor("us").to_pydatetime()


def store_rows(url, rows, open_interest=None, watermarks=None):
    import psycopg2
    from psycopg2.extras import execute_values

    with psycopg2.connect(url, connect_timeout=15) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('public.daily_data'))")
            if rows:
                execute_values(cursor, UPSERT, rows, page_size=1000)
            if open_interest:
                updated = execute_values(cursor, """
                    UPDATE public.daily_data d SET oi = incoming.oi, updated_at = now()
                    FROM (VALUES %s) AS incoming(contract_code, trade_date, oi)
                    WHERE d.contract_code = incoming.contract_code AND d.trade_date = incoming.trade_date
                      AND d.roll_rule IS NULL AND d.oi IS DISTINCT FROM incoming.oi
                    RETURNING d.contract_code
                """, open_interest, page_size=1000, fetch=True)
                print(f"Updated open interest on {len(updated)} matching daily rows", flush=True)
            if watermarks:
                execute_values(cursor, """
                    INSERT INTO public.databento_daily_watermark AS prior (root_code, publication_through)
                    VALUES %s ON CONFLICT (root_code) DO UPDATE
                    SET publication_through = GREATEST(prior.publication_through, EXCLUDED.publication_through)
                """, watermarks)


# Before this session four products used a continuous contract. Historical
# expansion is an explicit backfill, never part of the recurring download.
OUTRIGHT_START = date(2026, 11, 30)
DAY = timedelta(days=1)


def grain_sessions(start, end):
    """CBOT grains full closures. Short sessions are still trading dates."""
    from pandas.tseries.holiday import (
        AbstractHolidayCalendar, GoodFriday, Holiday, USLaborDay,
        USMartinLutherKingJr, USMemorialDay, USPresidentsDay,
        USThanksgivingDay, nearest_workday, sunday_to_monday,
    )

    if end < start:
        return []
    calendar = AbstractHolidayCalendar(rules=[
        Holiday("New Year", month=1, day=1, observance=sunday_to_monday),
        USMartinLutherKingJr, USPresidentsDay, GoodFriday, USMemorialDay,
        Holiday("Juneteenth", month=6, day=19, observance=nearest_workday),
        Holiday("Independence Day", month=7, day=4, observance=nearest_workday),
        USLaborDay, USThanksgivingDay,
        Holiday("Christmas", month=12, day=25, observance=nearest_workday),
    ])
    closed = set(calendar.holidays(start, end).date)
    days = (start + i * DAY for i in range((end - start).days + 1))
    return [day for day in days if day.weekday() < 5 and day not in closed]


def missing_sessions(sessions, roots, coverage):
    # A later successful run must not hide an earlier hole.
    for day in reversed(sessions):
        missing = [root for root in roots if (day, root) not in coverage]
        if missing:
            yield day, missing


def session_rows(client, day, products, cutoff):
    start = datetime.combine(day, time(), timezone.utc)
    end = min(start + DAY, cutoff)
    close = datetime.combine(day, time(13, 20), ZoneInfo("America/Chicago"))
    if end <= close:
        return []
    bars = client.timeseries.get_range(
        dataset=DATASET, symbols=[f"{root}.FUT" for root in products],
        stype_in="parent", schema="ohlcv-1d", start=start, end=end,
    ).to_df(price_type="fixed", map_symbols=False)
    if bars.empty:
        return []
    ids = bars["instrument_id"].tolist()
    if end < start + DAY:
        mappings = resolve_intraday_definitions(client, ids, start, end)
    else:
        mappings = resolve_symbols(client, ids, day, day + DAY)
    rows = build_rows(bars, mappings, products)
    if any(row[1] != day for row in rows):
        raise ValueError(f"Unexpected bar date for {day}")
    return rows


def update_latest(client, url, roots, write):
    import pandas as pd
    import psycopg2

    now = datetime.now(timezone.utc)
    sessions = grain_sessions(OUTRIGHT_START, now.date() - DAY)
    if not sessions:
        return
    target = sessions[-1]
    with psycopg2.connect(url, connect_timeout=15) as connection:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT trade_date, root_code, count(oi)
                FROM public.daily_data
                WHERE trade_date BETWEEN %s AND %s AND root_code = ANY(%s)
                  AND roll_rule IS NULL AND source = 'Databento'
                GROUP BY trade_date, root_code
            """, (sessions[0], target, list(roots)))
            coverage = {(day, root): count for day, root, count in cursor}
            cursor.execute("""
                SELECT root_code, publication_through FROM public.databento_daily_watermark
                WHERE root_code = ANY(%s)
            """, (list(roots),))
            saved = dict(cursor.fetchall())

    gaps = list(missing_sessions(sessions, roots, coverage))
    print(f"Latest session {target}, missing product-days: {sum(len(g) for _, g in gaps)}", flush=True)
    failures = []
    recovered = set()
    if gaps:
        available = client.metadata.get_dataset_range(DATASET)
        cutoff = available.get("schema", {}).get("ohlcv-1d", {}).get("end", available["end"])
        cutoff = min(now, pd.to_datetime(cutoff, utc=True).floor("s").to_pydatetime())
    for day, products in gaps:
        try:
            rows = session_rows(client, day, products, cutoff)
            if write and rows:
                store_rows(url, rows)
            counts = Counter(row[2] for row in rows)
            print(f"{day} contract counts: {dict(counts)}", flush=True)
            for root in products:
                if counts[root]:
                    coverage[day, root] = 0
                    recovered.add((day, root))
                else:
                    print(f"::warning::{day} {root} pending, retry on next run", flush=True)
                    if day < target:
                        failures.append(f"{day} {root} missing")
        except Exception as exc:
            print(f"::error::{day} bar sync failed: {type(exc).__name__}", flush=True)
            failures.append(str(day))

    # Statistics are published after trading. Commit bars independently. For
    # rescued days behind the cursor, replay only their publication windows.
    replay = defaultdict(list)
    incremental = defaultdict(list)
    for root in roots:
        through = saved.get(root, datetime.combine(target, time(), timezone.utc))
        incremental[through].append(root)
        weekly_check = through.date().isocalendar()[:2] != now.date().isocalendar()[:2]
        for day in sessions:
            if coverage.get((day, root)) != 0 or day >= through.date():
                continue
            # Replay a delayed bar immediately. Recheck old empty sessions
            # once per week, not on every redundant scheduled run.
            if (day, root) in recovered or (weekly_check and target - day <= 28 * DAY):
                replay[day].append(root)

    for day, products in replay.items():
        # Include the next several publication dates, including weekends.
        start = datetime.combine(day, time(), timezone.utc)
        end = min(start + 5 * DAY, now)
        values, _ = fetch_open_interest(
            client, [f"{root}.FUT" for root in products], products, day, day, end,
        )
        if write and values:
            store_rows(url, [], values)
        print(f"{day}: {len(values)} historical OI records", flush=True)

    for start, products in incremental.items():
        values, through = fetch_open_interest(
            client, [f"{root}.FUT" for root in products], products,
            start.date() - 7 * DAY, target, now, publication_start=start,
        )
        if write and through:
            store_rows(url, [], values, [(root, through) for root in products])
    if failures:
        raise RuntimeError(f"Unresolved sessions (will retry): {failures}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roots", nargs="+", choices=ROOTS, default=ROOTS)
    parser.add_argument("--start", type=date.fromisoformat, help="First trading date, inclusive")
    parser.add_argument("--end", type=date.fromisoformat, help="Last trading date, inclusive")
    parser.add_argument("--write", action="store_true", help="Upsert into Supabase")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--latest", action="store_true", help="Reconcile completed CBOT sessions and new statistics publications")
    mode.add_argument("--open-interest-only", action="store_true", help="Only add open interest to existing bars")
    mode.add_argument("--with-open-interest", action="store_true", help="Load bars and their open interest")
    args = parser.parse_args()

    api_key = os.environ.get("DATABENTO_API_KEY", "").strip()
    url = os.environ.get("DATABASE_URL", "").strip()
    if args.latest:
        if args.start or args.end:
            parser.error("--latest does not take a date range")
        if not api_key or not url:
            parser.error("DATABENTO_API_KEY and DATABASE_URL are required with --latest")
        import databento as db

        update_latest(db.Historical(api_key), url, tuple(dict.fromkeys(args.roots)), args.write)
        return

    today = datetime.now(timezone.utc).date()
    end = args.end or today - timedelta(days=1)
    start = args.start or end - timedelta(days=6)
    if not start <= end < today:
        parser.error("Use a valid historical date range ending before today UTC")
    while start.weekday() >= 5:
        start += timedelta(days=1)
    while end.weekday() >= 5:
        end -= timedelta(days=1)
    if start > end:
        print("Skip: CBOT target date range contains only weekend days")
        return
    if not api_key:
        parser.error("DATABENTO_API_KEY is required")
    if args.write and not url:
        parser.error("DATABASE_URL is required with --write")

    import databento as db

    client = db.Historical(api_key)
    end_exclusive = end + timedelta(days=1)
    parents = [f"{root}.FUT" for root in dict.fromkeys(args.roots)]
    open_interest = None
    if args.open_interest_only or args.with_open_interest:
        publication_end = min(today, end + timedelta(days=5))
        open_interest, _ = fetch_open_interest(client, parents, args.roots, start, end, publication_end)
        print(f"Databento returned {len(open_interest)} outright contract-date open interest values", flush=True)
        if args.open_interest_only:
            if not open_interest:
                print("::warning::No outright open interest values published for this range; existing values preserved")
                return
            if args.write:
                store_rows(url, [], open_interest)
            return
    bars = client.timeseries.get_range(
        dataset=DATASET, symbols=parents,
        stype_in="parent", schema="ohlcv-1d", start=start.isoformat(), end=end_exclusive.isoformat(),
    ).to_df(price_type="fixed", map_symbols=False)
    mappings = resolve_symbols(client, bars["instrument_id"].tolist(), start, end_exclusive)
    rows = build_rows(bars, mappings, args.roots)
    if not rows:
        parser.exit(1, f"No outright futures bars from {start} to {end}\n")

    if args.write:
        store_rows(url, rows, open_interest)
    counts = Counter((row[1], row[2]) for row in rows)
    print(f"{'Written' if args.write else 'Preview'} {len(rows)} actual contract daily bars")
    for (trade_date, root), count in sorted(counts.items()):
        print(f"{trade_date} {root}: {count} contracts")
    if start == end:
        for code, _, root, raw_symbol, month, _, _, _, close, volume in rows:
            print(f"{root} {code} {raw_symbol} {month:%Y-%m} close={close} vol={volume}")


if __name__ == "__main__":
    main()
