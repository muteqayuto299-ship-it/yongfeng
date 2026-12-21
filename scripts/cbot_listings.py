"""Reconcile CBOT daily bars with Databento's dated outright definitions."""
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg2

UTC = timezone.utc
DAY = timedelta(days=1)


def listing_rows(definitions, days, roots, pattern, month_codes):
    """Use each UTC day's replay snapshot and intraday listing changes."""
    chicago = ZoneInfo("America/Chicago")
    found = defaultdict(dict)
    frames = definitions.loc[
        definitions.raw_symbol.str.fullmatch(pattern) & (definitions.instrument_class == "F")
    ]
    sessions = set(days)
    for stamp, records in frames.groupby(frames.index.date):
        if stamp not in sessions:
            continue
        opening = datetime.combine(stamp - DAY, time(19), chicago)
        closing = datetime.combine(stamp, time(13, 20), chicago)
        for r in records.itertuples():
            match = pattern.fullmatch(r.raw_symbol)
            root, month_code, suffix = match.groups()
            if root not in roots or r.Index > closing or r.security_update_action == "D":
                continue
            if pd.isna(r.activation) or pd.isna(r.expiration):
                raise ValueError(f"Missing listing lifetime: {r.raw_symbol} on {stamp}")
            if r.activation > closing or r.expiration <= opening:
                continue
            year, month = int(r.maturity_year), int(r.maturity_month)
            if month_codes[month_code] != month or not str(year).endswith(suffix):
                raise ValueError(f"Inconsistent maturity: {r.raw_symbol} on {stamp}")
            code = f"{root}{month_code}{year}"
            found[stamp, root][code] = (
                code, stamp, root, r.raw_symbol, date(year, month, 1), None, None, None, None, 0,
            )
    return found


def coverage(url, start, end, roots):
    with psycopg2.connect(url, connect_timeout=15) as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT root_code, listing_coverage FROM public.databento_daily_watermark
            WHERE root_code = ANY(%s)
        """, (list(roots),))
        manifest = {root: history or {} for root, history in cur}
        cur.execute("""
            SELECT trade_date, root_code, array_agg(contract_code ORDER BY contract_code)
            FROM public.daily_data WHERE trade_date BETWEEN %s AND %s
              AND root_code=ANY(%s) AND roll_rule IS NULL AND source='Databento'
            GROUP BY trade_date, root_code
        """, (start, end, list(roots)))
        actual = {(day, root): codes for day, root, codes in cur}
    return manifest, actual


def reconcile(client, url, roots, sessions, write, *, statistics=False):
    from backfill_cbot_contract_daily import (
        DATASET, MONTHS, SYMBOL, build_rows, fetch_open_interest, resolve_symbols, store_rows,
    )
    if not sessions:
        return
    manifest, actual = coverage(url, sessions[0], sessions[-1], roots)
    groups = defaultdict(list)
    for day in sessions:
        pending = tuple(root for root in roots if not manifest.get(root, {}).get(day.isoformat())
                        or manifest[root][day.isoformat()] != actual.get((day, root)))
        if pending:
            groups[day.year, day.month, pending].append(day)
    if not groups:
        print("Listing coverage matches every stored contract key; no OHLCV or definition download", flush=True)
        return

    available = client.metadata.get_dataset_range(DATASET)
    cutoffs = [pd.to_datetime(available.get("schema", {}).get(schema, {}).get("end", available["end"]), utc=True)
               for schema in ("definition", "ohlcv-1d")]
    ready = min(cutoffs).date() - DAY
    for (_, _, products), days in sorted(groups.items(), reverse=True):
        ready_days = [day for day in days if day <= ready]
        if len(ready_days) != len(days):
            print(f"::warning::Daily bars or definitions pending after {ready}; will retry", flush=True)
        # A disjoint gap must not cause a download of the intervening completed sessions.
        blocks = []
        for day in ready_days:
            if not blocks or any(blocks[-1][-1] < other < day for other in sessions):
                blocks.append([])
            blocks[-1].append(day)
        for block in blocks:
            start, last = block[0], block[-1]
            end = last + DAY
            parents = [f"{root}.FUT" for root in products]
            request = dict(dataset=DATASET, symbols=parents, stype_in="parent", start=start, end=end)
            definitions = client.timeseries.get_range(**request, schema="definition").to_df(map_symbols=False)
            if definitions.empty:
                raise RuntimeError(f"No definitions for {start}..{last}")
            listed = listing_rows(definitions, block, products, SYMBOL, MONTHS)
            del definitions
            bars = client.timeseries.get_range(**request, schema="ohlcv-1d").to_df(price_type="fixed", map_symbols=False)
            if bars.empty:
                raise RuntimeError(f"No daily bars for {start}..{last}")
            mappings = resolve_symbols(client, bars.instrument_id.tolist(), start, end)
            traded = build_rows(bars, mappings, products)
            bar_keys = defaultdict(set)
            for row in traded:
                code, day, root = row[:3]
                if (day,root) not in listed:
                    raise ValueError(f"No active outright definitions for traded {root} on {day}")
                listed[day,root][code] = row
                bar_keys[day,root].add(code)
            rows = []
            expected = defaultdict(dict)
            for day in block:
                for root in products:
                    contracts = listed[day,root]
                    if not contracts or not bar_keys[day,root]:
                        raise RuntimeError(f"Missing source data for {root} on {day}")
                    rows.extend(contracts.values())
                    expected[root][day.isoformat()] = sorted(contracts)

            values = []
            print(f"Listed {start}..{last} {products}: {len(rows)} contract-days, "
                  f"{sum(r[-1] == 0 for r in rows)} without trades", flush=True)
            if statistics or any(day < sessions[-1] for day in block):
                values, _ = fetch_open_interest(client, parents, products, start, last,
                                                min(datetime.now(UTC), datetime.combine(end + 5*DAY, time(), UTC)))
            if write:
                store_rows(url, rows, values, listing_coverage=expected)
