"""Bulk loader: python ingest.py ./data   (files named TICKER_kind.csv, kind = prices|divs|acts|fin|news)
Data sources are yours to supply: NSE daily market statistics, company results/dividend announcements filed with
CMA/NSE, or a vendor export. Add a fetcher that writes these CSVs; nothing here invents data."""
import sys, pathlib
from app import import_rows, KINDS
for f in sorted(pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "data").glob("*_*.csv")):
    t, kind = f.stem.rsplit("_", 1)
    if kind in KINDS: print(f.name, import_rows(kind, t.upper(), f.read_text(encoding="utf-8-sig")), "rows")
