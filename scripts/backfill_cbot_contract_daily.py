"""Load Databento CBOT outright futures OHLCV and optional open interest."""

import argparse
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from itertools import islice
import os
import re


DATASET = "GLBX.MDP3"
ROOTS = ("ZS", "ZL", "ZM", "ZC", "ZW")
MONTHS = {letter: month for month, letter in enumerate("FGHJKMNQUVXZ", 1)}
SYMBOL = re.compile(r"(ZS|ZL|ZM|ZC|ZW)([FGHJKMNQUVXZ])(\d{1,2}|\d{4})")
UPSERT = """
    INSERT INTO public.daily_data AS old (
        contract_code, trade_date, root_code, raw_symbol, delivery_month_date,
        open, high, low, close, vol
    ) VALUES %s
    ON CONFLICT (contract_code, trade_date) DO UPDATE SET
        raw_symbol = EXCLUDED.raw_symbol, open = EXCLUDED.open,
        high = EXCLUDED.high, low = EXCLUDED.low, close = EXCLUDED.close,
        vol = EXCLUDED.vol, ingest_scope = EXCLUDED.ingest_scope, updated_at = now()
    WHERE (old.raw_symbol, old.open, old.high, old.low, old.close, old.vol, old.ingest_scope)
       IS DISTINCT FROM
          (EXCLUDED.raw_symbol, EXCLUDED.open, EXCLUDED.high, EXCLUDED.low,
           EXCLUDED.close, EXCLUDED.vol, EXCLUDED.ingest_scope)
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


def fetch_open_interest(client, parents, roots, start, end, publication_end):
    import pandas as pd
    from databento import BentoClientError, StatType

    available = client.metadata.get_dataset_range(DATASET)
    statistics_end = available.get("schema", {}).get("statistics", {}).get("end", available["end"])
    query_end = min(pd.Timestamp(publication_end, tz="UTC"), pd.Timestamp(statistics_end))
    query = dict(
        dataset=DATASET, symbols=parents, stype_in="parent", schema="statistics",
        start=start.isoformat(),
    )
    try:
        result = client.timeseries.get_range(**query, end=query_end)
    except BentoClientError as exc:
        permitted = re.search(r"end time before (\d{4}-\d\d-\d\dT[\d:.]+Z)", str(exc))
        if not permitted:
            raise
        cutoff = pd.Timestamp(permitted[1]).floor("s") - pd.Timedelta(seconds=1)
        if not pd.Timestamp(start, tz="UTC") < cutoff < query_end:
            raise
        result = client.timeseries.get_range(**query, end=cutoff)
        query_end = cutoff
    print(f"Statistics publication data through {query_end.isoformat()}", flush=True)
    statistics = result.to_df(price_type="fixed", map_symbols=False)
    print(f"Statistics API fields: {statistics.index.name}, {', '.join(statistics.columns)}", flush=True)
    print(f"Statistics API types: {sorted(statistics['stat_type'].unique().tolist())}", flush=True)

    interest = statistics.loc[statistics["stat_type"] == int(StatType.OPEN_INTEREST)].copy()
    interest["trade_date"] = interest["ts_ref"].dt.date
    interest = interest.loc[
        interest["trade_date"].between(start, end) & (interest["ts_ref"].dt.weekday < 5)
    ]
    # The last publication for a reference date may correct an earlier value.
    interest = interest.sort_values([statistics.index.name, "sequence"], kind="stable")
    interest = interest.drop_duplicates(["instrument_id", "trade_date"], keep="last")
    mappings = resolve_symbols(client, interest["instrument_id"].tolist(), start, end + timedelta(days=1))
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
    return [(*key, qty) for key, qty in sorted(rows.items(), key=lambda item: (item[0][1], item[0][0]))]


def store_rows(url, rows, open_interest=None):
    import psycopg2
    from psycopg2.extras import execute_values

    with psycopg2.connect(url, connect_timeout=15) as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(hashtext('public.daily_data'))")
            if rows:
                execute_values(cursor, UPSERT, rows, page_size=1000)
            if open_interest is not None:
                cursor.execute("""
                    ALTER TABLE public.daily_data ADD COLUMN IF NOT EXISTS oi bigint CHECK (oi >= 0);
                    COMMENT ON COLUMN public.daily_data.oi IS '持仓量（手）〔API 原始〕';
                    NOTIFY pgrst, 'reload schema';
                """)
                updated = execute_values(cursor, """
                    UPDATE public.daily_data d SET oi = incoming.oi, updated_at = now()
                    FROM (VALUES %s) AS incoming(contract_code, trade_date, oi)
                    WHERE d.contract_code = incoming.contract_code AND d.trade_date = incoming.trade_date
                      AND d.ingest_scope = 'contract_feed' AND d.oi IS DISTINCT FROM incoming.oi
                    RETURNING d.contract_code
                """, open_interest, page_size=1000, fetch=True)
                print(f"Updated open interest on {len(updated)} matching daily rows", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roots", nargs="+", choices=ROOTS, default=ROOTS)
    parser.add_argument("--start", type=date.fromisoformat, help="First trading date, inclusive")
    parser.add_argument("--end", type=date.fromisoformat, help="Last trading date, inclusive")
    parser.add_argument("--write", action="store_true", help="Upsert into Supabase")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--open-interest-only", action="store_true", help="Only add open interest to existing bars")
    mode.add_argument("--with-open-interest", action="store_true", help="Load bars and their open interest")
    args = parser.parse_args()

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
    api_key = os.environ.get("DATABENTO_API_KEY", "").strip()
    if not api_key:
        parser.error("DATABENTO_API_KEY is required")
    url = os.environ.get("DATABASE_URL", "").strip()
    if args.write and not url:
        parser.error("DATABASE_URL is required with --write")

    import databento as db

    client = db.Historical(api_key)
    end_exclusive = end + timedelta(days=1)
    parents = [f"{root}.FUT" for root in dict.fromkeys(args.roots)]
    open_interest = None
    if args.open_interest_only or args.with_open_interest:
        publication_end = min(today, end + timedelta(days=5))
        open_interest = fetch_open_interest(client, parents, args.roots, start, end, publication_end)
        print(f"Databento returned {len(open_interest)} outright contract-date open interest values", flush=True)
        if args.open_interest_only:
            if not open_interest:
                parser.exit(1, "No outright open interest values were published in this range\n")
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
