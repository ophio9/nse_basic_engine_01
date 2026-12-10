# NSE Research Platform
1. `pip install -r requirements.txt`
2. `cp .env.example .env` and export `ANTHROPIC_API_KEY` (AI endpoint falls back to an offline data packet without it)
3. `uvicorn app:app --reload` then open http://localhost:8000
4. Load real data: Data tab CSV import, or `python ingest.py ./data` (files `SCOM_prices.csv`, `SCOM_divs.csv`, `SCOM_acts.csv`, `SCOM_fin.csv`, `SCOM_news.csv`).
API docs: /docs. Exports: /api/report/SCOM.docx|pdf|xlsx|csv?ai=true, /api/chart/SCOM.png|svg.
No market data is bundled and none is fabricated. Verify figures against NSE / CMA filings.
