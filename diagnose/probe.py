"""Befristete Diagnose, Teil 2: TLS 1.3 gegen TLS 1.2, streng im Wechsel."""
import collections, socket, ssl, time
import requests
from requests.adapters import HTTPAdapter

HOST = "ks-hausach.webuntis.com"
URL = f"https://{HOST}/WebUntis/jsonrpc.do?school=ks-hausach"
KOERPER = {"id": "1", "method": "getLatestImportTime", "params": {}, "jsonrpc": "2.0"}

class Tls12(HTTPAdapter):
    def init_poolmanager(self, *a, **k):
        c = ssl.create_default_context(); c.maximum_version = ssl.TLSVersion.TLSv1_2
        super().init_poolmanager(*a, ssl_context=c, **k)

def versuch(tls12):
    s = requests.Session()
    if tls12: s.mount("https://", Tls12())
    try:
        return "." if s.post(URL, json=KOERPER, timeout=20).status_code == 200 else "?"
    except requests.RequestException:
        return "x"
    finally:
        s.close()

reihen = collections.defaultdict(str)
for i in range(24):
    for name in (("Standard", "TLS1.2") if i % 2 else ("TLS1.2", "Standard")):
        reihen[name] += versuch(name == "TLS1.2"); time.sleep(0.8)
for name, r in reihen.items():
    print(f"[ 0s] {name:9} {r}  {r.count('.')}/{len(r)} ok", flush=True)
