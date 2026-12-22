"""Befristet, Teil 4: der echte Anmeldecode aus bot.py am echten Server.
login() ist durch eine Anfrage ohne Anmeldung ersetzt."""
import logging, pathlib, sys, time
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
import requests, webuntis
import bot

def login(self):
    s = self.config.setdefault("_http_session", requests.session()) if False else requests.session()
    s.post("https://ks-hausach.webuntis.com/WebUntis/jsonrpc.do?school=ks-hausach",
           json={"id": "1", "method": "getLatestImportTime", "params": {}, "jsonrpc": "2.0"})
webuntis.Session.login = login
webuntis.Session.logout = lambda self, suppress_errors=False: None
bot.enforce_network_timeout()
cfg = bot.Config("1:x", ("1",), "ks-hausach.webuntis.com", "ks-hausach", "u", "p")
versuche = []
echt = time.sleep
bot.time.sleep = lambda s: (versuche.append(s), echt(s))
for runde in (1, 2, 3):
    versuche.clear(); t0 = time.time()
    try:
        with bot.Untis(cfg): erg = "OK"
    except bot.UntisError as e: erg = f"FEHL {e}"
    print(f"[ 0s] Runde {runde}: {erg} im {len(versuche)+1}. Versuch nach {time.time()-t0:.0f}s", flush=True)
    echt(20)
