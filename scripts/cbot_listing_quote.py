"""Quote Databento coverage for a CBOT contract reconciliation."""
from datetime import date, timedelta
import os

import databento as db

from backfill_cbot_contract_daily import DATASET, ROOTS, SYMBOL


def main():
    client = db.Historical(os.environ["DATABENTO_API_KEY"].strip())
    roots = os.environ["ROOTS"].split()
    if not roots or set(roots) - set(ROOTS):
        raise ValueError("Unknown CBOT root")
    start = date.fromisoformat(os.environ["START_DATE"])
    end = date.fromisoformat(os.environ["END_DATE"]) + timedelta(days=1)
    request = dict(dataset=DATASET, symbols=[f"{r}.FUT" for r in roots],
                   stype_in="parent", start=start, end=end)
    for schema in ("ohlcv-1d", "statistics", "definition"):
        print("USD", schema, client.metadata.get_cost(**request, schema=schema), flush=True)
    sample = client.timeseries.get_range(**{**request, "start": end - timedelta(days=1)},
                                         schema="definition").to_df(map_symbols=False)
    cols = ["raw_symbol", "instrument_class", "security_update_action", "activation",
            "expiration", "maturity_year", "maturity_month", "instrument_id"]
    sample = sample.loc[sample.raw_symbol.str.fullmatch(SYMBOL)]
    print("Definition sample", len(sample), sample.index.min(), sample.index.max())
    print(sample[cols].head(8).to_string())
    print("Action counts", sample.security_update_action.value_counts().to_dict())
    print("Unique contracts", sample.raw_symbol.nunique())


if __name__ == "__main__":
    main()
