"""Befristete Diagnose, Teil 3: Wie viele Versuche in welchem Abstand?"""
import sys, time
import requests
URL = "https://ks-hausach.webuntis.com/WebUntis/jsonrpc.do?school=ks-hausach"
KOERPER = {"id": "1", "method": "getLatestImportTime", "params": {}, "jsonrpc": "2.0"}
pause = float(sys.argv[1])
for runde in (1, 2, 3):
    t0, reihe = time.time(), ""
    s = requests.Session()
    while time.time() - t0 < 45:
        try:
            s.post(URL, json=KOERPER, timeout=20); reihe += "."; break
        except requests.RequestException:
            reihe += "x"; time.sleep(pause)
    dauer = time.time() - t0
    halt = ""
    if reihe.endswith("."):                 # haelt die offene Verbindung?
        for _ in range(5):
            try: s.post(URL, json=KOERPER, timeout=20); halt += "."
            except requests.RequestException: halt += "x"
    print(f"[ 0s] Pause {pause}s Runde {runde}: {reihe} nach {dauer:.0f}s, danach {halt}", flush=True)
    s.close(); time.sleep(30)
