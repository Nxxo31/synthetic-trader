"""Probe: legacy Deriv WS (websockets/v3, app_id 1089) auth + balance + candles.

Verifica si el flow legacy sigue vivo para la cuenta demo, como fallback
del OTP REST moderno (que devuelve 401 Invalid application).
Solo lectura: authorize, balance, active_symbols, ticks_history.
"""
import json
import os
import sys

import websockets.sync.client as wsc

import urllib.request
try:
    r = urllib.request.urlopen("https://api.derivws.com/trading/v1/options/accounts", timeout=10)
    print("REST reachable:", r.status)
except Exception as e:
    print("REST probe:", type(e).__name__, e)

token = os.environ.get("DERIV_API_TOKEN", "")
if not token:
    print("NO TOKEN")
    sys.exit(1)

url = None
for candidate in (
    "wss://ws.derivws.com/websockets/v3?app_id=1089",
    "wss://ws.binaryws.com/websockets/v3?app_id=1089",
):
    try:
        ws = wsc.connect(candidate, open_timeout=15)
        url = candidate
        print("WS connected:", candidate)
        break
    except Exception as e:
        print("WS fail:", candidate, type(e).__name__, e)
if url is None:
    sys.exit(3)
with ws:
    ws.send(json.dumps({"authorize": token}))
    msg = json.loads(ws.recv())
    if "error" in msg:
        print("AUTH ERROR:", msg["error"].get("code"), msg["error"].get("message"))
        sys.exit(2)
    auth = msg["authorize"]
    print("AUTH OK:", auth.get("loginid"), "virtual =", auth.get("is_virtual"),
          "balance =", auth.get("balance"), auth.get("currency"))

    ws.send(json.dumps({"ticks_history": "RB100", "count": 5, "end": "latest",
                        "style": "candles", "granularity": 60}))
    msg = json.loads(ws.recv())
    if "error" in msg:
        print("CANDLES ERROR:", msg["error"])
    else:
        candles = msg.get("candles", [])
        print(f"CANDLES RB100: {len(candles)}, last close:",
              candles[-1]["close"] if candles else None)

    ws.send(json.dumps({"ticks_history": "stpRNG", "count": 3, "end": "latest",
                        "style": "candles", "granularity": 60}))
    msg = json.loads(ws.recv())
    print("stpRNG:", "ERROR " + json.dumps(msg["error"]) if "error" in msg
          else f"ok {len(msg.get('candles', []))} candles")

    ws.send(json.dumps({"ticks_history": "BOOM1000", "count": 3, "end": "latest",
                        "style": "candles", "granularity": 60}))
    msg = json.loads(ws.recv())
    print("BOOM1000:", "ERROR " + json.dumps(msg["error"]) if "error" in msg
          else f"ok {len(msg.get('candles', []))} candles")
