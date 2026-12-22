"""Befristete Diagnose: Wo bricht die Verbindung zu WebUntis ab?
Ohne Anmeldung, ohne Zugangsdaten, rund 90 Verbindungen."""
import collections, socket, ssl, subprocess, sys, time
import requests, urllib3

HOST = "ks-hausach.webuntis.com"
URL = f"https://{HOST}/WebUntis/jsonrpc.do?school=ks-hausach"
KOERPER = {"id": "1", "method": "getLatestImportTime", "params": {}, "jsonrpc": "2.0"}
print("python", sys.version.split()[0], ssl.OPENSSL_VERSION, "urllib3", urllib3.__version__)
IPS = sorted({a[4][0] for a in socket.getaddrinfo(HOST, 443, type=socket.SOCK_STREAM)})
print("IPs", IPS)
beginn = time.time()

def stufe(ip, ctx=None):
    ctx = ctx or ssl.create_default_context()
    phase = "tcp"
    try:
        with socket.create_connection((ip, 443), timeout=15) as s:
            phase = "tls"
            with ctx.wrap_socket(s, server_hostname=HOST) as t:
                phase = "http"
                t.sendall(f"GET /WebUntis/ HTTP/1.1\r\nHost: {HOST}\r\nConnection: close\r\n\r\n".encode())
                kopf = t.recv(64)
                return f"ok:{t.version()}" if kopf.startswith(b"HTTP") else "http:leer"
    except Exception as e:
        return f"{phase}:{type(e).__name__}"

def req():
    try:
        return f"ok:{requests.post(URL, json=KOERPER, timeout=20).status_code}"
    except Exception as e:
        return f"FEHL:{type(e).__name__}"

def zeige(name, ergebnisse):
    print(f"[{time.time()-beginn:5.0f}s] {name}: {' '.join(ergebnisse)}", flush=True)

for runde in (1, 2, 3):
    e = [req()]; time.sleep(5); e.append(req()); time.sleep(15); e.append(req())
    zeige(f"wie der Bot, Runde {runde} (0/5/15 s)", e); time.sleep(45)
for ip in IPS:
    e = []
    for _ in range(5): e.append(stufe(ip)); time.sleep(1)
    zeige(f"je IP {ip}", e)
c12 = ssl.create_default_context(); c12.maximum_version = ssl.TLSVersion.TLSv1_2
zeige("nur TLS1.2", [(time.sleep(1), stufe(ip, c12))[1] for ip in IPS for _ in range(3)])
e = []
for _ in range(10):
    r = subprocess.run(["curl", "-sS", "-m", "20", "-o", "/dev/null", "-w", "%{http_code}/%{remote_ip}",
                        f"https://{HOST}/WebUntis/"], capture_output=True, text=True)
    e.append(r.stdout + (f"(rc{r.returncode})" if r.returncode else "")); time.sleep(2)
zeige("curl", e)
e = []
for _ in range(20): e.append(req()); time.sleep(3)
zeige("requests alle 3 s", e)
e = []
for _ in range(6): e.append(req()); time.sleep(15)
zeige("requests alle 15 s", e)
