"""Prints whether NSE data sources are reachable from this machine (used in CI logs)."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import requests

H = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36",
     "Accept": "application/json, text/plain, */*"}

from src.data import nse_mcp
print("1.", nse_mcp.diagnose("RELIANCE"))

for label, base in (("nseindia.in ", "www.nseindia.in"), ("nseindia.com", "www.nseindia.com")):
    try:
        s = requests.Session(); s.get(f"https://{base}", headers=H, timeout=8)
        r = s.get(f"https://{base}/api/NextApi/apiClient/GetQuoteApi?functionName=getSymbolData"
                  f"&marketType=N&series=IV&symbol=CAPINVIT", headers=H, timeout=10)
        print(f"2. quote API via {label}: HTTP {r.status_code}")
    except Exception as e:
        print(f"2. quote API via {label}: {type(e).__name__}: {str(e)[:120]}")
try:
    import yfinance as yf
    h = yf.Ticker("RELIANCE.NS").history(period="5d")
    print("3. Yahoo Finance RELIANCE.NS:", "OK" if h is not None and not h.empty else "EMPTY")
except Exception as e:
    print("3. Yahoo Finance:", type(e).__name__, str(e)[:120])
