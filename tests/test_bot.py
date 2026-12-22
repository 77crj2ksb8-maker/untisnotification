"""Tests fuer untisbot.

Schwerpunkt liegt bewusst auf den reinen Funktionen: Modell, Vergleich
und Nachrichten-Rendering. Die laufen ohne Netz, ohne Zugangsdaten und
ohne Wartezeit -- deshalb koennen es viele sein.

Die duenne I/O-Schicht wird mit Attrappen geprueft, nicht gegen echte
Server. Getestet wird dort nur, was schiefgehen KANN: Wiederholungen,
Rueckfallebenen, und vor allem die Zusicherungen, auf die man sich
verlassen koennen muss -- dass nie derselbe Stand zweimal gemeldet wird
etwa, oder dass ein git-Fehler keinen Lauf kippt, in dem schon gesendet
wurde.

Jeder Test, an dem eine solche Zusicherung haengt, traegt das Wort
SICHERHEITSNETZ im Docstring und dazu die Mutation, die ihn rot machen
muss: Guard-Klausel testweise entfernen, Test laufen lassen,
zurueckbauen. Welche das sind, sagt

    grep -n SICHERHEITSNETZ tests/test_bot.py

Hier stand frueher eine Aufzaehlung mit fester Anzahl. Die wurde zweimal
falsch, weil neue Netze dazukamen und niemand den Satz nachzog -- die
Liste steht jetzt nur noch in der README, und
test_readme_nennt_jedes_sicherheitsnetz haelt sie dort aktuell.
"""

from __future__ import annotations

import collections
import dataclasses
import datetime as dt
import json
import logging
import os
import re
import subprocess
import sys
import types
from pathlib import Path

import pytest

import bot
from bot import (
    CANCELLED,
    IRREGULAR,
    REGULAR,
    Change,
    Config,
    ConfigError,
    Implausible,
    Lesson,
    State,
    TelegramConfigError,
    TelegramError,
)

# ===========================================================================
#  Hilfsmittel
# ===========================================================================

MO = "2026-09-14"   # ein Montag
DI = "2026-09-15"
MI = "2026-09-16"

#: Ein realistisches Stundenraster fuer Montag/Dienstag: Die Pausen
#: zwischen den Stunden sind Absicht -- genau daran scheitert jede
#: Doppelstunden-Erkennung, die nur "Ende == Start" prueft.
RASTER = {
    0: [("07:40", "08:25", "1"), ("08:30", "09:15", "2"), ("09:35", "10:20", "3"),
        ("10:25", "11:10", "4"), ("11:30", "12:15", "5"), ("12:20", "13:05", "6")],
    1: [("07:40", "08:25", "1"), ("08:30", "09:15", "2"), ("09:35", "10:20", "3"),
        ("10:25", "11:10", "4")],
}


def lesson(date=MO, start="07:40", end="08:25", subjects=("M",), teachers=(),
           rooms=(), status=REGULAR, note="", group="", uid=1, lesson_no=None):
    return Lesson(uid=uid, date=date, start=start, end=end, subjects=tuple(subjects),
                  teachers=tuple(teachers), rooms=tuple(rooms), status=status,
                  note=note, group=group, lesson_no=lesson_no)


class FakePeriod:
    """Sieht von aussen aus wie ein webuntis-Period-Objekt."""

    def __init__(self, data, code=None, start=None, end=None):
        self._data = data
        self.code = code
        self.start = start or dt.datetime(2026, 9, 14, 7, 40)
        self.end = end or dt.datetime(2026, 9, 14, 8, 25)


def resolve_by_name(kind, entries):
    """Aufloeser wie ihn Untis._resolver() baut, nur ohne Netz."""
    return tuple(sorted(str(e.get("name")) for e in (entries or []) if e.get("name")))


@pytest.fixture
def cfg():
    return Config(
        telegram_token="123:ABC",
        telegram_chats=("42",),
        untis_server="server.webuntis.com",
        untis_school="ks-hausach",
        untis_user="schueler",
        untis_password="geheim",
    )


@pytest.fixture(autouse=True)
def _kein_schlaf(monkeypatch):
    """Kein Test darf echte Sekunden verbrauchen."""
    monkeypatch.setattr(bot.time, "sleep", lambda _s: None)


#: Der echte Stoerungsmelder -- vor dem Austausch durch die Attrappe unten.
ECHTER_MELDER = bot.Stoerungsmelder


class MelderAttrappe:
    """Statt des Stoerungsmelders: merkt sich nur, was watch() ihm meldet."""

    def __init__(self, _cfg, state_path=None):
        self.protokoll = []

    def fehlschlag(self, meldung):
        self.protokoll.append(("fehlschlag", meldung))

    def erfolg(self):
        self.protokoll.append(("erfolg",))


@pytest.fixture(autouse=True)
def _stoerungen_nur_im_protokoll(monkeypatch):
    """watch() meldet eine Stoerung per Telegram und notiert sie in der
    echten state.json -- in einem Test weder das eine noch das andere. Wer
    den echten Melder prueft, nimmt ECHTER_MELDER mit eigenem Pfad."""
    monkeypatch.setattr(bot, "Stoerungsmelder", MelderAttrappe)


@pytest.fixture(autouse=True)
def _leerer_timegrid_cache():
    bot._TIMEGRID_CACHE.clear()
    bot._FERIEN_CACHE.clear()
    yield
    bot._TIMEGRID_CACHE.clear()
    bot._FERIEN_CACHE.clear()


# ===========================================================================
#  Workflows
# ===========================================================================

#: Das Repo-Verzeichnis. Einmal hier, statt in jedem Test neu berechnet --
#: sonst muss ein Umzug dieser Datei an vier Stellen nachgezogen werden.
WURZEL = Path(__file__).resolve().parent.parent

WORKFLOWS = sorted((WURZEL / ".github" / "workflows").glob("*.yml"))


def workflow(name):
    """Eine Workflow-Datei als dict."""
    import yaml

    return yaml.safe_load((WURZEL / ".github" / "workflows" / name)
                          .read_text(encoding="utf-8"))


def run_bloecke():
    """Jeder run-Block aller Workflows, als (Datei, Schrittname, Text)."""
    for datei in WORKFLOWS:
        beschreibung = workflow(datei.name)
        for job in beschreibung.get("jobs", {}).values():
            for schritt in job.get("steps", []):
                if "run" in schritt:
                    yield (datei.name,
                           schritt.get("name", "(ohne Namen)"),
                           schritt["run"])


def test_workflows_gefunden():
    """Wenn die Suche ins Leere greift, prueft der naechste Test nichts."""
    assert len(WORKFLOWS) >= 2


def test_ci_prueft_was_im_betrieb_laeuft():
    """Gruene Tests auf einem anderen Image oder einer anderen Python-Version
    als der Bot sagen ueber den Betrieb nichts. Und ein wanderndes Label wie
    ubuntu-latest tauscht das Betriebssystem aus, ohne dass sich im Repo
    etwas aendert -- ab 19.10.2026 auf Ubuntu 26.04.

    Mutationstests (je einzeln rot): in einem Workflow "ubuntu-latest"
    eintragen; in einem die python-version aendern.
    """
    images, pythons = set(), set()
    for datei in WORKFLOWS:
        for job in workflow(datei.name)["jobs"].values():
            images.add(job["runs-on"])
            pythons.update(schritt["with"]["python-version"]
                           for schritt in job["steps"]
                           if "setup-python" in schritt.get("uses", ""))
    assert len(images) == 1, f"verschiedene Images: {images}"
    assert "latest" not in images.pop()
    assert len(pythons) == 1, f"verschiedene Python-Versionen: {pythons}"


@pytest.mark.parametrize("datei,name,skript",
                         list(run_bloecke()),
                         ids=lambda w: str(w)[:40])
def test_workflow_shell_ist_syntaktisch_gueltig(datei, name, skript):
    """SICHERHEITSNETZ: Ein Syntaxfehler in einem run-Block faellt sonst
    erst im Betrieb auf -- und zwar doppelt, weil die Stoermeldung selbst
    ein run-Block ist und am selben Fehler stirbt. Dann bleibt gar keine
    Meldung mehr.

    Genau das ist in 2.3.0 passiert: Beim Einfuegen des Meldeschritts
    rutschte das schliessende "fi" des Ueberwachungsschritts in den neuen
    Schritt. Die damalige Abnahme hat nur geprueft, dass das YAML parst und
    der Schritt existiert -- nicht, dass das Skript darin laeuft.

    bash -n prueft nur die Syntax, nicht die Ausfuehrung; die
    ${{ ... }}-Ausdruecke von GitHub stoeren dabei nicht.
    """
    fertig = subprocess.run(["bash", "-n"], input=skript,
                            capture_output=True, text=True)
    assert fertig.returncode == 0, (
        f"{datei} / {name}:\n{fertig.stderr.strip()}\n\n{skript}")


# ===========================================================================
#  Doku
# ===========================================================================

def sicherheitsnetze() -> set[str]:
    """Die Tests, deren Docstring SICHERHEITSNETZ nennt.

    Bewusst textuell statt ueber Import und __doc__: So faellt auch ein
    Marker auf, der in einem uebersprungenen oder auskommentierten Test
    steckt.
    """
    quelle = Path(__file__).read_text(encoding="utf-8")
    treffer: set[str] = set()
    name: str | None = None
    for zeile in quelle.splitlines():
        passend = re.match(r"def (test_\w+)", zeile)
        if passend:
            name = passend.group(1)
        elif name and zeile.lstrip().startswith('"""') and "SICHERHEITSNETZ" in zeile:
            treffer.add(name)
    return treffer


#: Dateien, die der Bot zur Laufzeit selbst anlegt. Das README nennt sie,
#: aber ein frisch eingerichtetes Repo hat sie noch nicht -- und das README
#: sagt selbst: "state.json im neuen Repo loeschen". Ohne diese Ausnahme
#: waere der Test bei jedem rot, der die eigene Anleitung befolgt.
LAUFZEITDATEIEN = {"state.json"}


def readme_dateiliste() -> tuple[int, list[str]]:
    """Die Zahl aus dem Einleitungssatz und die Zeilen des Blocks darunter.

    Als Liste, nicht als Menge: Eine doppelte Zeile im Block soll auffallen,
    und in einer Menge verschwindet sie.

    Getrennt wird an ZWEI Leerzeichen, nicht an einem: Der Block ist
    spaltenbuendig gesetzt, zwischen Name und Beschreibung stehen immer
    mehrere. Ein einzelnes Leerzeichen kann Teil eines Dateinamens sein.
    """
    text = (WURZEL / "README.md").read_text(encoding="utf-8")
    kopf = re.search(r"(\d+) Dateien, und jede hat genau eine Aufgabe:"
                     r"\s*\n+```\n(.*?)\n```", text, re.DOTALL)
    assert kopf, "Der Aufbau-Block im README sieht nicht mehr aus wie erwartet"
    namen = [re.split(r"\s{2,}", zeile.strip())[0]
             for zeile in kopf.group(2).splitlines() if zeile.strip()]
    return int(kopf.group(1)), namen


def ohne_git(grund: str) -> None:
    """Ueberspringen -- ausser in GitHub Actions, dort ist es ein Fehler.

    Lokal ist ein fehlendes git kein Mangel des Projekts (ZIP-Download,
    git archive, fremder Besitzer des Verzeichnisses). In CI dagegen waere
    ein Skip ein stillschweigend abgeschalteter Waechter: "469 passed,
    1 skipped" sieht gruen aus, und der Grund steht wegen addopts = "-q"
    nicht einmal in der Ausgabe.
    """
    if os.environ.get("GITHUB_ACTIONS") == "true":
        pytest.fail(f"In CI muss git verfuegbar sein: {grund}")
    pytest.skip(grund)


def versionierte_dateien() -> set[str]:
    """Was git verfolgt -- oder ohne_git(), wenn es nichts zu vergleichen gibt.

    -z, weil git sonst Pfade mit Sonderzeichen oktal maskiert ("\\303\\244")
    und die nie zur Schreibweise im README passen. -z schaltet diese
    Maskierung ab und trennt mit Nullbytes, sodass auch Leerzeichen im
    Namen heil bleiben. UTF-8 ausdruecklich, weil text=True sonst die
    Locale nimmt -- unter Windows oder LC_ALL=C kaeme "übersicht.md" als
    Zeichensalat an oder gar nicht.
    """
    try:
        fertig = subprocess.run(["git", "ls-files", "-z"], capture_output=True,
                                encoding="utf-8", cwd=WURZEL)
    except FileNotFoundError:
        ohne_git("git ist nicht installiert")
    if fertig.returncode != 0:
        ohne_git(f"git ls-files scheiterte: {fertig.stderr.strip()}")
    dateien = {pfad for pfad in fertig.stdout.split("\0") if pfad}
    if not dateien:
        # Etwa eine ZIP, entpackt unterhalb eines fremden Repos: git findet
        # einen Arbeitsbaum, aber keine dieser Dateien ist darin versioniert.
        ohne_git("git verfolgt hier keine einzige Datei")
    return dateien


def test_readme_listet_genau_die_versionierten_dateien():
    """Die README behauptet "Das Repo besteht aus N Dateien, und jede hat
    genau eine Aufgabe" und zaehlt sie auf. Das ist -- anders als die
    SICHERHEITSNETZ-Tabelle daneben -- ohne diesen Test reine Behauptung:
    Wer eine Datei anlegt oder loescht, merkt nichts davon.

    Geprueft wird:
      * jede versionierte Datei steht im Block,
      * jede Datei im Block ist versioniert -- ausser Laufzeitdateien,
        die in einem frischen Repo noch fehlen duerfen,
      * keine Zeile steht doppelt,
      * die Zahl im Satz entspricht den Zeilen des Blocks.

    Mutationstests (je einzeln rot): eine Zeile aus dem Block entfernen,
    eine Zeile verdoppeln, die Zahl im Satz aendern. Gruen bleiben muss
    der Test dagegen, wenn state.json nicht versioniert ist.
    """
    zahl, zeilen = readme_dateiliste()
    genannt = set(zeilen)
    versioniert = versionierte_dateien()

    doppelt = [n for n, k in collections.Counter(zeilen).items() if k > 1]
    assert doppelt == [], f"doppelt im Block: {doppelt}"
    assert versioniert - genannt == set(), "versioniert, aber nicht im README genannt"
    assert genannt - versioniert <= LAUFZEITDATEIEN, (
        "im README genannt, aber nicht versioniert")
    assert zahl == len(zeilen), (
        f"Der Einleitungssatz nennt {zahl}, der Block hat {len(zeilen)} Zeilen")


def test_changelog_beginnt_mit_der_laufenden_version():
    """VERSION steht im User-Agent jeder Anfrage an WebUntis und Telegram.
    Ein Eintrag ohne Versionssprung -- oder ein Sprung ohne Eintrag -- faellt
    sonst niemandem auf."""
    text = (WURZEL / "CHANGELOG.md").read_text(encoding="utf-8")
    oberste = re.search(r"^## (\S+)", text, re.MULTILINE).group(1)
    assert oberste == bot.VERSION


def test_readme_nennt_jedes_sicherheitsnetz():
    """Die README fuehrt die Zusicherungen als Tabelle -- und behauptet, das
    seien alle. Zweimal stimmte das nicht: Erst blieb die Anzahl im Text
    stehen, waehrend die Tabelle wuchs, dann fehlten zwei Netze ganz.
    Beides faellt niemandem auf, denn eine Doku wird nicht ausgefuehrt.

    Also wird sie hier ausgefuehrt. Ein neues SICHERHEITSNETZ ohne Zeile in
    der Tabelle macht diesen Test rot, eine geloeschte oder umbenannte
    Zeile ebenso.
    """
    readme = (WURZEL / "README.md").read_text(encoding="utf-8")
    # Nur die Tabelle, nicht der uebrige Fliesstext: Zeilen der Form
    # "| Zusicherung | `test_...` |".
    genannt = set(re.findall(r"^\|.*\|\s*`(test_\w+)`\s*\|$",
                             readme, re.MULTILINE))
    netze = sicherheitsnetze()
    assert netze, "kein einziger Marker gefunden -- die Suche ist kaputt"
    assert netze - genannt == set(), "in der README nicht aufgefuehrt"
    assert genannt - netze == set(), "in der README aufgefuehrt, aber kein Netz"


# ===========================================================================
#  Konfiguration
# ===========================================================================

BASIS_ENV = {
    "TELEGRAM_BOT_TOKEN": "123456:AAH-xxxx",
    "TELEGRAM_CHAT_ID": "42",
    "WEBUNTIS_SERVER": "server.webuntis.com",
    "WEBUNTIS_SCHOOL": "ks-hausach",
    "WEBUNTIS_USERNAME": "schueler",
    "WEBUNTIS_PASSWORD": "geheim",
}


@pytest.fixture
def env(monkeypatch):
    """Saubere Umgebung: alle bekannten Variablen erst weg, dann die Basis."""
    for name in [*BASIS_ENV, "WEBUNTIS_KLASSE", "LOOKAHEAD_DAYS", "TIMEZONE",
                 "UNTISBOT_PING_URL", "UNTISBOT_STATE_KEY",
                 "UNTISBOT_ABENDVORSCHAU", "UNTISBOT_ABENDVORSCHAU_NUR_AENDERUNGEN",
                 "UNTISBOT_FERIENPAUSE"]:
        monkeypatch.delenv(name, raising=False)
    for name, value in BASIS_ENV.items():
        monkeypatch.setenv(name, value)
    # .env im Projektverzeichnis darf Tests nicht beeinflussen
    monkeypatch.setattr(bot, "_load_dotenv", lambda _p: None)
    return monkeypatch


def test_config_aus_umgebung(env):
    cfg = Config.from_env()
    assert cfg.telegram_chats == ("42",)
    assert cfg.untis_school == "ks-hausach"
    assert cfg.lookahead_days == 7
    assert cfg.timezone == "Europe/Berlin"


def test_config_lebenszeichen_ist_freiwillig(env):
    assert Config.from_env().ping_url == ""


def test_config_lebenszeichen_uebernimmt_https(env):
    env.setenv("UNTISBOT_PING_URL", " https://hc-ping.com/abc ")
    assert Config.from_env().ping_url == "https://hc-ping.com/abc"


def test_config_lebenszeichen_tippfehler_haelt_den_bot_nicht_auf(env, caplog):
    """Ein Tippfehler im freiwilligen Lebenszeichen darf die Ueberwachung
    nicht verhindern -- ein ConfigError beendete jeden Lauf vor dem ersten
    Durchlauf."""
    env.setenv("UNTISBOT_PING_URL", "hc-ping.com/abc")
    assert Config.from_env().ping_url == ""
    assert "keine https-Adresse" in caplog.text


def test_config_darstellung_verraet_keine_geheimnisse(cfg):
    """SICHERHEITSNETZ: Ein Config-Objekt landet sonst mit Passwort, Token
    und Lebenszeichen-Adresse in jeder Ausgabe, die es darstellt -- einem
    Log, einer Fehlermeldung, einer fehlgeschlagenen Assertion.

    Mutationstest: bei untis_password "repr=False" streichen -> dieser
    Test muss rot werden.
    """
    text = repr(dataclasses.replace(cfg, ping_url=PING, state_key="eigener-schluessel"))
    for geheim in (cfg.telegram_token, cfg.untis_password, cfg.untis_user, PING,
                   "eigener-schluessel"):
        assert geheim not in text
    assert "ks-hausach" in text                  # der Rest bleibt lesbar


def test_config_verschluesselt_standardmaessig_mit_dem_bot_token(env):
    """Ohne eigenes Secret: Der Token ist lang, zufaellig und ohnehin
    geheim -- anders als ein WebUntis-Passwort, das sich an einer
    oeffentlichen state.json erraten liesse."""
    cfg = Config.from_env()
    assert cfg.state_key == BASIS_ENV["TELEGRAM_BOT_TOKEN"]
    assert cfg.state_key != cfg.untis_password


@pytest.mark.parametrize("wert,erwartet", [
    ("eigener-langer-schluessel", "eigener-langer-schluessel"),
    ("aus", ""), ("AUS", ""), ("nein", ""), ("off", "")])
def test_config_eigener_oder_kein_schluessel(env, wert, erwartet):
    env.setenv("UNTISBOT_STATE_KEY", wert)
    assert Config.from_env().state_key == erwartet


def test_config_fehlendes_pflichtfeld(env):
    env.delenv("WEBUNTIS_PASSWORD")
    with pytest.raises(ConfigError, match="WEBUNTIS_PASSWORD"):
        Config.from_env()


def test_config_leeres_pflichtfeld_zaehlt_als_fehlend(env):
    env.setenv("WEBUNTIS_SCHOOL", "   ")
    with pytest.raises(ConfigError, match="WEBUNTIS_SCHOOL"):
        Config.from_env()


def test_config_token_ohne_doppelpunkt(env):
    env.setenv("TELEGRAM_BOT_TOKEN", "keintoken")
    with pytest.raises(ConfigError, match="Format"):
        Config.from_env()


def test_config_token_wird_in_fehlermeldung_maskiert(env):
    env.setenv("TELEGRAM_BOT_TOKEN", "abcdefghijklmnop")
    with pytest.raises(ConfigError) as fehler:
        Config.from_env()
    assert "abcdefghijklmnop" not in str(fehler.value)


def test_config_mehrere_chats(env):
    env.setenv("TELEGRAM_CHAT_ID", "42, 43 ,44")
    assert Config.from_env().telegram_chats == ("42", "43", "44")


def test_config_chat_liste_nur_kommas(env):
    env.setenv("TELEGRAM_CHAT_ID", " , , ")
    with pytest.raises(ConfigError):
        Config.from_env()


def test_config_server_ohne_schema_und_schraegstrich(env):
    env.setenv("WEBUNTIS_SERVER", "https://server.webuntis.com/")
    assert Config.from_env().untis_server == "server.webuntis.com"


def test_config_lookahead_keine_zahl(env):
    env.setenv("LOOKAHEAD_DAYS", "viele")
    with pytest.raises(ConfigError, match="ganze Zahl"):
        Config.from_env()


@pytest.mark.parametrize("eingabe,erwartet", [("0", 1), ("1", 1), ("14", 14),
                                              ("30", 30), ("99", 30), ("-5", 1)])
def test_config_lookahead_wird_begrenzt(env, eingabe, erwartet):
    env.setenv("LOOKAHEAD_DAYS", eingabe)
    assert Config.from_env().lookahead_days == erwartet


def test_config_ist_unveraenderlich(cfg):
    with pytest.raises(dataclasses.FrozenInstanceError):
        cfg.untis_school = "andere"


def test_dotenv_setzt_nur_fehlende_werte(tmp_path, monkeypatch):
    monkeypatch.delenv("FOO_A", raising=False)
    monkeypatch.setenv("FOO_B", "schon-da")
    datei = tmp_path / ".env"
    datei.write_text('FOO_A="aus-datei"\nFOO_B=aus-datei\n', encoding="utf-8")
    bot._load_dotenv(datei)
    assert bot.os.environ["FOO_A"] == "aus-datei"
    assert bot.os.environ["FOO_B"] == "schon-da"


def test_dotenv_ignoriert_kommentare_und_muell(tmp_path, monkeypatch):
    monkeypatch.delenv("FOO_C", raising=False)
    datei = tmp_path / ".env"
    datei.write_text("# Kommentar\n\nnur_text_ohne_gleich\nFOO_C='wert'\n",
                     encoding="utf-8")
    bot._load_dotenv(datei)
    assert bot.os.environ["FOO_C"] == "wert"


def test_dotenv_ignoriert_auskommentierte_zuweisung(tmp_path):
    """Genau die Form, die die .env-Vorlage im README liefert -- die
    optionalen Zeilen stehen dort auskommentiert, mitsamt ihrem Standardwert.
    Anders als "# Kommentar" enthaelt "#LOOKAHEAD_DAYS=7" ein "=", faellt
    also nicht in den Muell-Zweig: Nur die Kommentarpruefung haelt sie auf.
    Ohne sie legte jeder, der die Vorlage kopiert, Variablen wie
    "#LOOKAHEAD_DAYS" in seiner Umgebung an.

    Mutationstest: startswith("#") aus _load_dotenv entfernen -> dieser
    Test muss rot werden.
    """
    datei = tmp_path / ".env"
    datei.write_text("#LOOKAHEAD_DAYS=7\n# TIMEZONE=Europe/Berlin\n",
                     encoding="utf-8")
    vorher = set(bot.os.environ)
    bot._load_dotenv(datei)

    # Erst aufraeumen, dann pruefen: Sonst schleppte ein Fehlschlag seinen
    # Muell in jeden folgenden Test.
    dazu = sorted(set(bot.os.environ) - vorher)
    for name in dazu:
        del bot.os.environ[name]
    assert dazu == []


def test_dotenv_ohne_datei_ist_kein_fehler(tmp_path):
    bot._load_dotenv(tmp_path / "gibtsnicht.env")


@pytest.mark.parametrize("secret,erwartet", [
    ("", "<leer>"), (None, "<leer>"), ("kurz", "****"),
    ("123456789012", "1234...9012"),
])
def test_mask(secret, erwartet):
    assert bot.mask(secret) == erwartet


def test_enforce_network_timeout_setzt_grenze():
    """SICHERHEITSNETZ: Die webuntis-Bibliothek setzt selbst kein Zeitlimit.
    Ein Server, der annimmt und dann schweigt, wuerde den Lauf sonst bis
    zum Job-Limit blockieren -- 5,5 Stunden Blindflug ohne Fehlermeldung."""
    import socket
    vorher = socket.getdefaulttimeout()
    try:
        bot.enforce_network_timeout(17)
        assert socket.getdefaulttimeout() == 17
    finally:
        socket.setdefaulttimeout(vorher)


def test_enforce_network_timeout_standardwert():
    import socket
    vorher = socket.getdefaulttimeout()
    try:
        bot.enforce_network_timeout()
        assert socket.getdefaulttimeout() == bot.NETWORK_TIMEOUT
    finally:
        socket.setdefaulttimeout(vorher)


def test_now_local_faellt_bei_kaputter_zone_zurueck():
    assert isinstance(bot.now_local("Gibt/EsNicht"), dt.datetime)


def test_now_local_nutzt_zeitzone():
    assert bot.now_local("Europe/Berlin").tzinfo is not None


# ===========================================================================
#  Modell
# ===========================================================================

def test_lesson_sortiert_tupel_immer():
    """Die Invariante der Klasse -- ohne sie meldet jeder zweite Abruf
    Aenderungen, die keine sind."""
    stunde = Lesson(uid=1, date=MO, start="07:40", end="08:25",
                    subjects=("M", "D"), teachers=("Zeh", "Abel"),
                    rooms=("R2", "R1"))
    assert stunde.subjects == ("D", "M")
    assert stunde.teachers == ("Abel", "Zeh")
    assert stunde.rooms == ("R1", "R2")


def test_lesson_gleichheit_unabhaengig_von_reihenfolge():
    a = lesson(rooms=("R1", "R2"))
    b = lesson(rooms=("R2", "R1"))
    assert a == b


def test_lesson_aus_listen_wird_tupel():
    stunde = Lesson(uid=1, date=MO, start="07:40", end="08:25", rooms=["R2", "R1"])
    assert stunde.rooms == ("R1", "R2")


def test_lesson_ist_unveraenderlich():
    with pytest.raises(dataclasses.FrozenInstanceError):
        lesson().date = MI


def test_lesson_ist_hashbar():
    assert len({lesson(), lesson()}) == 1


def test_title_aus_faechern():
    assert lesson(subjects=("M",)).title == "M"


def test_title_mehrere_faecher_verbunden():
    assert lesson(subjects=("M", "D")).title == "D+M"


def test_title_faellt_auf_notiz_zurueck():
    assert lesson(subjects=(), note="D-KA").title == "D-KA"


def test_title_faellt_auf_gruppe_zurueck():
    assert lesson(subjects=(), note="", group="M-LK").title == "M-LK"


def test_title_ist_nie_leer():
    assert lesson(subjects=(), note="", group="").title == "Termin"


def test_key_enthaelt_datum_zeit_titel():
    assert lesson().key == f"{MO}|07:40|M"


def test_day_gibt_date():
    assert lesson(date=MO).day == dt.date(2026, 9, 14)


def test_json_hin_und_zurueck():
    original = lesson(teachers=("Abel",), rooms=("R1",), note="Info",
                      group="G", lesson_no=77, status=IRREGULAR)
    zurueck = Lesson.from_json(json.loads(json.dumps(original.to_json())))
    assert zurueck == original


def test_from_json_ignoriert_unbekannte_felder():
    roh = lesson().to_json()
    roh["voellig_neues_feld"] = "aus einer spaeteren Version"
    assert Lesson.from_json(roh) == lesson()


def test_from_json_ohne_listen():
    roh = {"uid": 1, "date": MO, "start": "07:40", "end": "08:25"}
    stunde = Lesson.from_json(roh)
    assert (stunde.subjects, stunde.teachers, stunde.rooms) == ((), (), ())


def test_from_json_mit_null_listen():
    roh = lesson().to_json()
    roh["teachers"] = None
    assert Lesson.from_json(roh).teachers == ()


@pytest.mark.parametrize("kaputtes_datum", [
    "14.09.2026",      # deutsches Format
    "",                # leer
    20260914,          # Zahl statt Zeichenkette
    "2026-13-45",      # gibt es nicht
])
def test_from_json_weist_kaputtes_datum_ab(kaputtes_datum):
    """SICHERHEITSNETZ: Ohne diese Pruefung winkt from_json den Eintrag
    durch, und er fliegt erst spaeter in within() oder period_index() um
    die Ohren -- dort faengt ihn niemand mehr ab, und jeder weitere Lauf
    scheitert identisch, weil state.json im Repo liegt."""
    roh = lesson().to_json()
    roh["date"] = kaputtes_datum
    with pytest.raises((ValueError, TypeError)):
        Lesson.from_json(roh)


def test_load_state_ueberspringt_kaputtes_datum(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(uid=1), lesson(uid=2, start="08:30")], FENSTER, pfad)
    daten = json.loads(pfad.read_text(encoding="utf-8"))
    daten["lessons"][0]["date"] = "14.09.2026"
    pfad.write_text(json.dumps(daten), encoding="utf-8")

    zustand = bot.load_state(pfad)
    assert len(zustand.lessons) == 1


def test_within_ueberlebt_geladenen_zustand(tmp_path):
    """Der eigentliche Schaden: within() stuerzte am kaputten Datum ab."""
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(uid=1), lesson(uid=2, start="08:30")], FENSTER, pfad)
    daten = json.loads(pfad.read_text(encoding="utf-8"))
    daten["lessons"][0]["date"] = ""
    pfad.write_text(json.dumps(daten), encoding="utf-8")

    zustand = bot.load_state(pfad)
    assert len(bot.within(zustand.lessons, FENSTER)) == 1


def test_from_json_sortiert_ebenfalls():
    """Auch der Weg ueber JSON muss die Invariante herstellen."""
    roh = lesson().to_json()
    roh["rooms"] = ["R9", "R1"]
    assert Lesson.from_json(roh).rooms == ("R1", "R9")


def test_change_sort_key_ordnet_nach_wichtigkeit():
    ausfall = Change("cancelled", lesson())
    raum = Change("room", lesson())
    assert ausfall.sort_key < raum.sort_key


def test_change_sort_key_ordnet_zuerst_nach_tag():
    heute = Change("room", lesson(date=MO))
    morgen = Change("cancelled", lesson(date=DI))
    assert heute.sort_key < morgen.sort_key


def test_change_sort_key_unbekannte_art_ganz_hinten():
    unbekannt = Change("voellig-neu", lesson())
    bekannt = Change("note", lesson())
    assert bekannt.sort_key < unbekannt.sort_key


def test_jede_art_hat_label_und_icon():
    for kind in bot.KINDS:
        assert kind in bot.LABELS
        assert kind in bot.ICONS


# ===========================================================================
#  normalise
# ===========================================================================

def test_normalise_baut_lesson():
    period = FakePeriod({"id": 5, "su": [{"id": 1, "name": "M"}],
                         "te": [{"id": 2, "name": "Abel"}],
                         "ro": [{"id": 3, "name": "R1"}]})
    stunde = bot.normalise(period, resolve_by_name)
    assert (stunde.uid, stunde.date, stunde.start, stunde.end) == \
           (5, MO, "07:40", "08:25")
    assert (stunde.subjects, stunde.teachers, stunde.rooms) == \
           (("M",), ("Abel",), ("R1",))
    assert stunde.status == REGULAR


def test_normalise_uebernimmt_ausfall():
    period = FakePeriod({"id": 5}, code="cancelled")
    assert bot.normalise(period, resolve_by_name).status == CANCELLED


def test_normalise_uebernimmt_irregular():
    period = FakePeriod({"id": 5}, code="irregular")
    assert bot.normalise(period, resolve_by_name).status == IRREGULAR


def test_normalise_unbekannter_code_wird_regular():
    period = FakePeriod({"id": 5}, code="was-ganz-neues")
    assert bot.normalise(period, resolve_by_name).status == REGULAR


def test_normalise_substtext_hat_vorrang_vor_lstext():
    period = FakePeriod({"id": 5, "substText": "Vertretung", "lstext": "Kurs"})
    assert bot.normalise(period, resolve_by_name).note == "Vertretung"


def test_normalise_nutzt_lstext_wenn_substtext_leer():
    period = FakePeriod({"id": 5, "substText": "  ", "lstext": "Kurs"})
    assert bot.normalise(period, resolve_by_name).note == "Kurs"


def test_normalise_ohne_id():
    """Sonderfall, den WebUntis gelegentlich liefert -- darf nicht kippen."""
    assert bot.normalise(FakePeriod({}), resolve_by_name).uid is None


def test_normalise_leere_lehrerliste_ist_kein_fehler():
    """ks-hausach gibt Schuelern keine Lehrerdaten -- strukturell leer."""
    period = FakePeriod({"id": 5, "te": []})
    assert bot.normalise(period, resolve_by_name).teachers == ()


def test_normalise_nimmt_lsnumber_und_sg():
    period = FakePeriod({"id": 5, "lsnumber": 4242, "sg": "M-LK"})
    stunde = bot.normalise(period, resolve_by_name)
    assert (stunde.lesson_no, stunde.group) == (4242, "M-LK")


def test_resolver_ueberspringt_nicht_dicts():
    assert resolve_by_name("te", ["kaputt", {"name": "Abel"}][1:]) == ("Abel",)


def test_text_hilfsfunktion():
    assert bot._text(None) == ""
    assert bot._text("  x  ") == "x"
    assert bot._text(7) == "7"


def test_chronological_ordnet_gleichzeitige_stunden_eindeutig():
    """Zwei Parallelkurse zur selben Zeit muessen in BEIDER
    Eingabereihenfolge gleich herauskommen -- genau der in 2.1.0 behobene
    Fehler: "Bei zwei gleichzeitigen Stunden hing die Reihenfolge davon ab,
    wie WebUntis gerade auslieferte."

    Beide Reihenfolgen zu pruefen ist der Kern: Bei nur einer rettet
    Pythons stabile Sortierung jede kaputte Variante des Schluessels.

    Mutationstest: in chronological() lesson.key durch "" ersetzen ->
    dieser Test muss rot werden.
    """
    d = lesson(uid=1, subjects=("D",))
    m = lesson(uid=2, subjects=("M",))
    assert [s.title for s in sorted([d, m], key=bot.chronological)] == ["D", "M"]
    assert [s.title for s in sorted([m, d], key=bot.chronological)] == ["D", "M"]


# ===========================================================================
#  Fenster und Zuordnung
# ===========================================================================

def test_window_of():
    heute = dt.date(2026, 9, 14)
    assert bot.window_of(7, heute) == (heute, dt.date(2026, 9, 21))


def test_overlap_ohne_alten_stand():
    assert bot.overlap((dt.date(2026, 9, 14), dt.date(2026, 9, 21)), None) is None


def test_overlap_schnittmenge():
    neu = (dt.date(2026, 9, 15), dt.date(2026, 9, 22))
    alt = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert bot.overlap(neu, alt) == (dt.date(2026, 9, 15), dt.date(2026, 9, 21))


def test_overlap_ohne_schnittmenge():
    neu = (dt.date(2026, 10, 1), dt.date(2026, 10, 8))
    alt = (dt.date(2026, 9, 1), dt.date(2026, 9, 8))
    assert bot.overlap(neu, alt) is None


def test_overlap_beruehrung_an_einem_tag():
    neu = (dt.date(2026, 9, 21), dt.date(2026, 9, 28))
    alt = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert bot.overlap(neu, alt) == (dt.date(2026, 9, 21), dt.date(2026, 9, 21))


def test_within_ohne_fenster_gibt_alles():
    stunden = [lesson(date=MO), lesson(date=MI)]
    assert bot.within(stunden, None) == stunden


def test_within_beschneidet():
    stunden = [lesson(date=MO), lesson(date=DI), lesson(date=MI)]
    treffer = bot.within(stunden, (dt.date(2026, 9, 15), dt.date(2026, 9, 15)))
    assert [stunde.date for stunde in treffer] == [DI]


def test_within_raender_sind_eingeschlossen():
    stunden = [lesson(date=MO), lesson(date=MI)]
    treffer = bot.within(stunden, (dt.date(2026, 9, 14), dt.date(2026, 9, 16)))
    assert len(treffer) == 2


def test_pair_up_ueber_id():
    alt = [lesson(uid=1, rooms=("R1",))]
    neu = [lesson(uid=1, rooms=("R2",))]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert len(paare) == 1 and not nur_alt and not nur_neu


def test_pair_up_ueber_schluessel_wenn_id_wechselt():
    """Neu angelegte Vertretungen bekommen eine neue id -- Stufe 2."""
    alt = [lesson(uid=1, rooms=("R1",), subjects=("M",))]
    neu = [lesson(uid=999, rooms=("R2",), subjects=("M",))]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert len(paare) == 1 and not nur_alt and not nur_neu


def test_pair_up_ohne_entsprechung():
    alt = [lesson(uid=1, start="07:40")]
    neu = [lesson(uid=2, start="11:30", subjects=("D",))]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert not paare and len(nur_alt) == 1 and len(nur_neu) == 1


def test_pair_up_leere_seiten():
    assert bot.pair_up([], []) == ([], [], [])


def test_pair_up_nur_neue():
    paare, nur_alt, nur_neu = bot.pair_up([], [lesson()])
    assert not paare and not nur_alt and len(nur_neu) == 1


def test_pair_up_nur_alte():
    paare, nur_alt, nur_neu = bot.pair_up([lesson()], [])
    assert not paare and len(nur_alt) == 1 and not nur_neu


def test_pair_up_doppelte_id_verliert_nichts():
    """Doppelte ids waeren ein WebUntis-Fehler -- trotzdem darf keine
    Stunde unter den Tisch fallen."""
    alt = [lesson(uid=1, subjects=("M",)),
           lesson(uid=1, subjects=("D",), start="08:30")]
    neu = [lesson(uid=1, subjects=("M",)),
           lesson(uid=1, subjects=("D",), start="08:30")]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert len(paare) + len(nur_alt) == 2
    assert len(paare) + len(nur_neu) == 2


def test_pair_up_parallelkurse_werden_nicht_vertauscht():
    """Sport A und Sport B in derselben Stunde: ohne Bewertung wuerden vier
    Aenderungen gemeldet, wo keine ist."""
    alt = [lesson(uid=1, subjects=("SpA",), lesson_no=100, rooms=("Halle",)),
           lesson(uid=2, subjects=("SpB",), lesson_no=200, rooms=("Platz",))]
    neu = [lesson(uid=11, subjects=("SpB",), lesson_no=200, rooms=("Platz",)),
           lesson(uid=12, subjects=("SpA",), lesson_no=100, rooms=("Halle",))]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert not nur_alt and not nur_neu
    for vorher, nachher in paare:
        assert vorher.subjects == nachher.subjects


def test_pair_up_beste_paarung_gewinnt_nicht_die_erste():
    """Konkurrieren zwei alte Stunden um denselben neuen Eintrag, darf nicht
    die zufaellig zuerst gelistete gewinnen.

    Der gemeinsame Raum ist der Grund, warum "schwach" ueberhaupt mitspielt:
    Er hebt den Score von 1 auf 2 und damit ueber die Schwelle in pair_up.
    Ohne ihn waere "stark" der einzige Bewerber -- und die Sortierung nach
    Guete haette gar nichts zu entscheiden.

    Mutationstest: candidates.sort() in pair_up entfernen -> dieser Test
    muss rot werden. Scores hier: schwach 2, stark 16.
    """
    schwach = lesson(uid=1, subjects=("D",), rooms=("R1",), lesson_no=None)
    stark = lesson(uid=2, subjects=("M",), rooms=("R1",), lesson_no=500)
    kandidat = lesson(uid=99, subjects=("M",), rooms=("R1",), lesson_no=500)
    assert bot._match_score(schwach, kandidat) == 2
    assert bot._match_score(stark, kandidat) == 16

    paare, _nur_alt, _nur_neu = bot.pair_up([schwach, stark], [kandidat])
    assert len(paare) == 1
    assert paare[0][0].subjects == ("M",)


def test_match_score_andere_zeit_null():
    assert bot._match_score(lesson(start="07:40"), lesson(start="08:30")) == 0


def test_match_score_anderer_tag_null():
    assert bot._match_score(lesson(date=MO), lesson(date=DI)) == 0


def test_match_score_nur_zeit_ist_eins():
    a = lesson(subjects=("M",), rooms=("R1",))
    b = lesson(subjects=("D",), rooms=("R9",))
    assert bot._match_score(a, b) == 1


def test_match_score_lsnumber_wiegt_am_schwersten():
    a = lesson(subjects=("M",), lesson_no=7)
    nur_lsnumber = lesson(subjects=("D",), lesson_no=7)
    nur_fach = lesson(subjects=("M",), lesson_no=None)
    assert bot._match_score(a, nur_lsnumber) > bot._match_score(a, nur_fach)


def test_match_score_identisch_ist_maximal():
    a = lesson(subjects=("M",), rooms=("R1",), lesson_no=7)
    assert bot._match_score(a, a) == 1 + 8 + 4 + 2 + 1


def test_match_score_paart_nicht_bei_score_eins():
    """Score 1 heisst 'nur die Uhrzeit stimmt' -- lieber entfallen + neu."""
    alt = [lesson(uid=1, subjects=("M",))]
    neu = [lesson(uid=2, subjects=("Sp",))]
    paare, nur_alt, nur_neu = bot.pair_up(alt, neu)
    assert not paare and len(nur_alt) == 1 and len(nur_neu) == 1


# ===========================================================================
#  compare / diff
# ===========================================================================

def test_compare_ohne_unterschied():
    assert bot.compare(lesson(), lesson()) == []


def test_compare_ausfall():
    aenderungen = bot.compare(lesson(), lesson(status=CANCELLED, note="krank"))
    assert [c.kind for c in aenderungen] == ["cancelled"]
    assert aenderungen[0].detail == "krank"


def test_compare_ausfall_hat_vorrang_vor_raumwechsel():
    """Wenn die Stunde entfaellt, interessiert der Raum niemanden mehr."""
    alt = lesson(rooms=("R1",))
    neu = lesson(rooms=("R2",), status=CANCELLED)
    assert [c.kind for c in bot.compare(alt, neu)] == ["cancelled"]


def test_compare_ausfall_zurueckgenommen():
    aenderungen = bot.compare(lesson(status=CANCELLED), lesson())
    assert [c.kind for c in aenderungen] == ["uncancelled"]


def test_compare_ausfall_zurueckgenommen_nennt_raum_und_vertretung():
    """SICHERHEITSNETZ: Die Stunde findet wieder statt -- dann ist wichtig,
    WO und mit WEM. Nur "findet doch statt" schickt den Leser in den alten
    Raum zur alten Lehrkraft."""
    alt = lesson(status=CANCELLED, rooms=("R1",), teachers=("Abel",))
    neu = lesson(rooms=("R9",), teachers=("Zeh",))
    aenderungen = bot.compare(alt, neu)
    assert [c.kind for c in aenderungen] == ["uncancelled", "teacher", "room"]
    assert aenderungen[2].detail == "R1 → R9"


def test_compare_ausfall_zurueckgenommen_bleibt_die_leitaenderung():
    """Das Symbol der Meldung darf nicht zum Raumwechsel kippen."""
    alt = lesson(status=CANCELLED, rooms=("R1",))
    eintrag = bot.build_entries(bot.compare(alt, lesson(rooms=("R2",))), RASTER)[0]
    assert eintrag.lead.kind == "uncancelled"
    assert eintrag.labels == "findet doch statt, Raumwechsel"


def test_compare_ausfall_zurueckgenommen_meldet_neuen_hinweis():
    alt = lesson(status=CANCELLED, note="Lehrkraft erkrankt")
    aenderungen = bot.compare(alt, lesson(note="findet in R2 statt"))
    assert aenderungen[0].detail.endswith("· findet in R2 statt")


def test_compare_ausfall_zurueckgenommen_verschweigt_weggefallenen_hinweis():
    """"Lehrkraft erkrankt" ist die Absagebegruendung -- dass sie hinfaellig
    ist, sagt schon "findet doch statt". "Hinweis entfernt" waere Laerm."""
    alt = lesson(status=CANCELLED, note="Lehrkraft erkrankt")
    aenderungen = bot.compare(alt, lesson(note=""))
    assert [c.kind for c in aenderungen] == ["uncancelled"]
    assert aenderungen[0].detail == "Der Ausfall wurde zurückgenommen"


def test_compare_bleibt_abgesagt_meldet_keine_felder():
    alt = lesson(status=CANCELLED, rooms=("R1",))
    neu = lesson(status=CANCELLED, rooms=("R2",))
    assert bot.compare(alt, neu) == []


def test_compare_bleibt_abgesagt_meldet_geaenderte_info():
    """SICHERHEITSNETZ: Ueber den Zusatztext teilt die Schule mit, was aus
    einer abgesagten Stunde stattdessen wird. Dieser Zweig gab frueher
    pauschal [] zurueck."""
    alt = lesson(status=CANCELLED, rooms=("R1",))
    neu = lesson(status=CANCELLED, rooms=("R2",), note="jetzt doch in R2")
    aenderungen = bot.compare(alt, neu)
    assert [c.kind for c in aenderungen] == ["note"]
    assert aenderungen[0].detail == "jetzt doch in R2"


def test_compare_bleibt_abgesagt_meldet_entfernte_info():
    alt = lesson(status=CANCELLED, note="Lehrkraft erkrankt")
    aenderungen = bot.compare(alt, lesson(status=CANCELLED))
    assert [c.kind for c in aenderungen] == ["note"]
    assert aenderungen[0].detail == "(entfernt)"


def test_compare_raumwechsel():
    aenderungen = bot.compare(lesson(rooms=("R1",)), lesson(rooms=("R2",)))
    assert [c.kind for c in aenderungen] == ["room"]
    assert aenderungen[0].detail == "R1 → R2"


def test_compare_vertretung():
    aenderungen = bot.compare(lesson(teachers=("Abel",)), lesson(teachers=("Zeh",)))
    assert [c.kind for c in aenderungen] == ["teacher"]


def test_compare_fachwechsel():
    aenderungen = bot.compare(lesson(subjects=("M",)), lesson(subjects=("D",)))
    assert [c.kind for c in aenderungen] == ["subject"]


def test_compare_leeres_feld_wird_als_gedankenstrich_gezeigt():
    aenderungen = bot.compare(lesson(rooms=()), lesson(rooms=("R2",)))
    assert aenderungen[0].detail == "— → R2"


def test_compare_mehrere_felder():
    alt = lesson(teachers=("Abel",), rooms=("R1",))
    neu = lesson(teachers=("Zeh",), rooms=("R2",))
    assert [c.kind for c in bot.compare(alt, neu)] == ["teacher", "room"]


def test_compare_zeitverschiebung_am_selben_tag():
    aenderungen = bot.compare(lesson(start="07:40", end="08:25"),
                              lesson(start="11:30", end="12:15"))
    assert [c.kind for c in aenderungen] == ["time"]
    assert aenderungen[0].detail == "07:40-08:25 → 11:30-12:15"


def test_compare_verlegung_auf_anderen_tag():
    aenderungen = bot.compare(lesson(date=MO), lesson(date=MI))
    assert [c.kind for c in aenderungen] == ["time"]
    assert "Montag" in aenderungen[0].detail and "Mittwoch" in aenderungen[0].detail


def test_compare_markierung_ohne_feldaenderung():
    """Bei Schulen ohne Lehrerdaten oft das EINZIGE Signal einer Vertretung."""
    aenderungen = bot.compare(lesson(), lesson(status=IRREGULAR))
    assert [c.kind for c in aenderungen] == ["marked"]


def test_compare_markierung_zurueckgenommen():
    aenderungen = bot.compare(lesson(status=IRREGULAR), lesson())
    assert [c.kind for c in aenderungen] == ["unmarked"]


def test_compare_markierung_nutzt_beschreibung_wenn_keine_notiz():
    neu = lesson(status=IRREGULAR, rooms=("R1",), teachers=("Abel",))
    assert "R1" in bot.compare(lesson(rooms=("R1",), teachers=("Abel",)), neu)[0].detail


def test_compare_nur_notiz():
    aenderungen = bot.compare(lesson(note=""), lesson(note="Bitte Buch mitbringen"))
    assert [c.kind for c in aenderungen] == ["note"]


def test_compare_notiz_entfernt():
    aenderungen = bot.compare(lesson(note="alt"), lesson(note=""))
    assert aenderungen[0].detail == "(entfernt)"


def test_compare_notiz_haengt_an_wichtigster_aenderung():
    alt = lesson(teachers=("Abel",), rooms=("R1",), note="")
    neu = lesson(teachers=("Zeh",), rooms=("R2",), note="Vertretung")
    aenderungen = bot.compare(alt, neu)
    assert "Vertretung" in aenderungen[0].detail
    assert aenderungen[0].kind == "teacher"
    assert "Vertretung" not in aenderungen[1].detail


def test_compare_notiz_geht_bei_nebenaenderung_nicht_verloren():
    alt = lesson(rooms=("R1",), note="")
    neu = lesson(rooms=("R2",), note="Raum getauscht")
    assert "Raum getauscht" in bot.compare(alt, neu)[0].detail


def test_compare_entfernte_notiz_neben_anderer_aenderung():
    alt = lesson(rooms=("R1",), note="alt")
    neu = lesson(rooms=("R2",), note="")
    assert "Hinweis entfernt" in bot.compare(alt, neu)[0].detail


def test_describe_setzt_teile_zusammen():
    text = bot.describe(lesson(rooms=("R1",), teachers=("Abel",), note="Info"))
    assert text == "Raum R1 · Abel · Info"


def test_describe_leer():
    assert bot.describe(lesson(rooms=(), teachers=(), note="")) == ""


def test_join():
    assert bot._join(("a", "b")) == "a, b"
    assert bot._join(()) == "—"


def test_diff_leer():
    assert bot.diff([], []) == []


def test_diff_neuer_termin():
    aenderungen = bot.diff([], [lesson()])
    assert [c.kind for c in aenderungen] == ["added"]


def test_diff_neuer_termin_der_schon_abgesagt_ist():
    aenderungen = bot.diff([], [lesson(status=CANCELLED)])
    assert [c.kind for c in aenderungen] == ["cancelled"]


def test_diff_aus_dem_plan_genommen():
    aenderungen = bot.diff([lesson()], [])
    assert [c.kind for c in aenderungen] == ["removed"]


def test_diff_bereits_abgesagte_stunde_verschwindet_lautlos():
    """Eine schon gemeldete Absage, die aus dem Plan faellt, ist keine
    Neuigkeit mehr."""
    assert bot.diff([lesson(status=CANCELLED)], []) == []


def test_diff_ist_sortiert():
    alt = [lesson(uid=1, date=MI, subjects=("M",)),
           lesson(uid=2, date=MO, subjects=("D",))]
    aenderungen = bot.diff(alt, [])
    assert [c.lesson.date for c in aenderungen] == [MO, MI]


def test_diff_beachtet_fenster():
    """Was ausserhalb des Vergleichsfensters liegt, wird gar nicht erst
    betrachtet -- sonst meldet der Bot jeden Tag einen kompletten Schultag
    als 'neuer Termin', nur weil das Fenster weitergerollt ist."""
    neu = [lesson(uid=1, date=MO), lesson(uid=2, date=MI, subjects=("D",))]
    fenster = (dt.date(2026, 9, 14), dt.date(2026, 9, 15))
    aenderungen = bot.diff([], neu, fenster)
    assert [c.lesson.date for c in aenderungen] == [MO]


def test_diff_ohne_ueberlappung_meldet_nichts():
    neu = [lesson(uid=1, date=MO), lesson(uid=2, date=MI, subjects=("D",))]
    fenster = (dt.date(2026, 10, 1), dt.date(2026, 10, 8))
    assert bot.diff([], neu, fenster) == []


def test_diff_kombiniert_paare_und_einzelne():
    alt = [lesson(uid=1, rooms=("R1",)), lesson(uid=2, date=MI, subjects=("D",))]
    neu = [lesson(uid=1, rooms=("R2",)), lesson(uid=3, date=DI, subjects=("Sp",))]
    arten = sorted(c.kind for c in bot.diff(alt, neu))
    assert arten == ["added", "removed", "room"]


# ===========================================================================
#  Plausibilitaet  -- SICHERHEITSNETZ gegen Massen-Fehlalarme
# ===========================================================================

def test_plausibel_bei_normalen_aenderungen():
    alt = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    neu = alt[:9]
    bot.check_plausible(alt, neu, None)


def test_unplausibel_wenn_alles_weg():
    """Das Muster ist absichtlich eng: "0 Stunden" allein steckt auch in der
    Meldung des ratio-Pfads -- "10 von 10 Stunden (100%)". Der Test wurde
    damit auch dann gruen, wenn der Guard ersatzlos verschwand, und prueft
    dann in Wahrheit einen ganz anderen Codepfad.

    Mutationstest: "if not new: raise" in check_plausible entfernen ->
    dieser Test muss rot werden.
    """
    alt = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    with pytest.raises(Implausible, match=r"lieferte 0 Stunden"):
        bot.check_plausible(alt, [], None)


def test_unplausibel_wenn_grosser_teil_weg():
    """SICHERHEITSNETZ: Der haeufigere Fall als die leere Antwort -- WebUntis
    liefert einen Teil. Ohne die Bremse meldete der Bot acht Ausfaelle auf
    einmal, und niemand koennte der Meldung noch trauen.

    Das Muster nennt die Zahlen, nicht nur das Prozentzeichen: Sonst genuegte
    irgendeine Implausible-Meldung, auch die aus dem Zweig daneben.

    Mutationstest: "if ratio > max_vanish: raise" in check_plausible
    entfernen -> dieser Test muss rot werden.
    """
    alt = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    with pytest.raises(Implausible, match=r"8 von 10 Stunden \(80%\)"):
        bot.check_plausible(alt, alt[:2], None)


def test_plausibel_wenn_alter_stand_leer():
    bot.check_plausible([], [], None)


def test_plausibel_wenn_alle_alten_schon_abgesagt():
    alt = [lesson(uid=i, status=CANCELLED, start=f"{7+i:02d}:40") for i in range(5)]
    bot.check_plausible(alt, [], None)


def test_plausibilitaet_beachtet_fenster():
    """Ohne Beschneidung zaehlen Stunden als verschwunden, die nur aus dem
    rollenden Fenster gerutscht sind."""
    alt = [lesson(uid=i, date=MO, start=f"{7+i:02d}:40") for i in range(10)]
    neu = [lesson(uid=99, date=MI, subjects=("D",))]
    fenster = (dt.date(2026, 9, 16), dt.date(2026, 9, 21))
    bot.check_plausible(alt, neu, fenster)


def test_plausibilitaet_schwelle_einstellbar():
    alt = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    bot.check_plausible(alt, alt[:2], None, max_vanish=0.95)


def test_plausibilitaet_genau_an_der_schwelle_ist_ok():
    alt = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    bot.check_plausible(alt, alt[:3], None, max_vanish=0.7)


# ===========================================================================
#  Nachrichten -- Grundlagen
# ===========================================================================

def test_esc_maskiert_spitze_klammern():
    assert bot.esc("<b>") == "&lt;b&gt;"


def test_esc_laesst_anfuehrungszeichen_stehen():
    assert bot.esc('Raum "A"') == 'Raum "A"'


def test_day_header():
    assert bot.day_header(MO) == "Montag, 14.09."


def test_day_header_bei_muell():
    assert bot.day_header("kein-datum") == "kein-datum"


@pytest.mark.parametrize("datum,erwartet", [
    (MO, "heute"), (DI, "morgen"), (MI, "übermorgen"),
    ("2026-09-17", ""), ("2026-09-13", ""),
])
def test_relative(datum, erwartet):
    assert bot.relative(datum, dt.date(2026, 9, 14)) == erwartet


def test_relative_bei_muell():
    assert bot.relative("kaputt", dt.date(2026, 9, 14)) == ""


# ===========================================================================
#  Doppelstunden
# ===========================================================================

def test_period_index_findet_stunde():
    assert bot.period_index(lesson(date=MO, start="08:30"), RASTER) == 1


def test_period_index_ohne_treffer():
    assert bot.period_index(lesson(date=MO, start="06:00"), RASTER) is None


def test_period_index_ohne_raster():
    assert bot.period_index(lesson(), {}) is None


def test_period_index_unbekannter_wochentag():
    """Samstag steht nicht im Raster -- darf nicht kippen."""
    assert bot.period_index(lesson(date="2026-09-19"), RASTER) is None


def test_period_name():
    assert bot.period_name(lesson(date=MO, start="09:35"), RASTER) == "3"


def test_period_name_ohne_treffer():
    assert bot.period_name(lesson(date=MO, start="06:00"), RASTER) is None


def test_consecutive_direkt_aufeinander():
    a = Change("room", lesson(start="07:40"))
    b = Change("room", lesson(start="08:30"))
    assert bot._consecutive(a, b, RASTER) is True


def test_consecutive_mit_freistunde_dazwischen():
    a = Change("room", lesson(start="07:40"))
    b = Change("room", lesson(start="09:35"))
    assert bot._consecutive(a, b, RASTER) is False


def test_consecutive_verkehrte_richtung():
    a = Change("room", lesson(start="08:30"))
    b = Change("room", lesson(start="07:40"))
    assert bot._consecutive(a, b, RASTER) is False


def test_consecutive_ohne_raster():
    a = Change("room", lesson(start="07:40"))
    b = Change("room", lesson(start="08:30"))
    assert bot._consecutive(a, b, {}) is False


def test_gruppierung_fasst_doppelstunde_zusammen():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40", end="08:25")),
                   Change("cancelled", lesson(uid=2, start="08:30", end="09:15"))]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    assert len(gruppen) == 1 and len(gruppen[0]) == 2


def test_gruppierung_trennt_bei_freistunde():
    """Zwischen 2. und 4. Stunde liegt die 3. -- das ist eine echte Luecke."""
    aenderungen = [Change("cancelled", lesson(uid=1, start="08:30")),
                   Change("cancelled", lesson(uid=2, start="10:25"))]
    assert len(bot.group_doppelstunden(aenderungen, RASTER)) == 2


def test_gruppierung_trennt_verschiedene_arten():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("room", lesson(uid=2, start="08:30"))]
    assert len(bot.group_doppelstunden(aenderungen, RASTER)) == 2


def test_gruppierung_trennt_verschiedene_faecher():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40", subjects=("M",))),
                   Change("cancelled", lesson(uid=2, start="08:30", subjects=("D",)))]
    assert len(bot.group_doppelstunden(aenderungen, RASTER)) == 2


def test_gruppierung_trennt_verschiedene_details():
    aenderungen = [Change("room", lesson(uid=1, start="07:40"), "R1 → R2"),
                   Change("room", lesson(uid=2, start="08:30"), "R1 → R9")]
    assert len(bot.group_doppelstunden(aenderungen, RASTER)) == 2


def test_gruppierung_trennt_verschiedene_tage():
    aenderungen = [Change("cancelled", lesson(uid=1, date=MO, start="10:25")),
                   Change("cancelled", lesson(uid=2, date=DI, start="07:40"))]
    assert len(bot.group_doppelstunden(aenderungen, RASTER)) == 2


def test_gruppierung_ohne_raster_fasst_nie_zusammen():
    """Kein Raster -> Verhalten exakt wie vor der Doppelstunden-Funktion."""
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("cancelled", lesson(uid=2, start="08:30"))]
    assert len(bot.group_doppelstunden(aenderungen, {})) == 2


def test_gruppierung_dreierblock():
    aenderungen = [Change("cancelled", lesson(uid=i, start=s))
                   for i, s in enumerate(("07:40", "08:30", "09:35"))]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    assert len(gruppen) == 1 and len(gruppen[0]) == 3


def test_gruppierung_vertretung_mit_raumwechsel():
    """Der Fall, an dem reine Listen-Nachbarschaft scheitern wuerde:
    compare() liefert je Stunde ZWEI Changes, die zusammengehoerenden
    liegen darum nie nebeneinander."""
    aenderungen = [
        Change("teacher", lesson(uid=1, start="07:40"), "Abel → Zeh"),
        Change("room", lesson(uid=1, start="07:40"), "R1 → R2"),
        Change("teacher", lesson(uid=2, start="08:30"), "Abel → Zeh"),
        Change("room", lesson(uid=2, start="08:30"), "R1 → R2"),
    ]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    assert len(gruppen) == 2
    assert all(len(g) == 2 for g in gruppen)


def test_gruppierung_behaelt_chronologische_reihenfolge():
    """Das Bucketing zerstoert die Reihenfolge -- danach wird neu sortiert."""
    aenderungen = [
        Change("room", lesson(uid=1, start="10:25"), "R1 → R2"),
        Change("cancelled", lesson(uid=2, start="07:40")),
        Change("cancelled", lesson(uid=3, start="08:30")),
    ]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    assert [g[0].lesson.start for g in gruppen] == ["07:40", "10:25"]


def test_gruppierung_verliert_keine_aenderung():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("cancelled", lesson(uid=2, start="08:30")),
                   Change("room", lesson(uid=3, start="09:35"), "R1 → R2"),
                   Change("added", lesson(uid=4, date=DI, start="07:40"))]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    assert sum(len(g) for g in gruppen) == len(aenderungen)


def test_gruppierung_leere_liste():
    assert bot.group_doppelstunden([], RASTER) == []


def test_gruppierung_liefert_gruppen_in_sortierter_reihenfolge():
    """Invariante, auf die build_entries() baut: Die Gruppen kommen nach
    sort_key geordnet -- also je Block die wichtigste Aenderung zuerst.
    Faellt die Sortierung am Ende von group_doppelstunden() weg, traegt
    ein gebuendelter Eintrag das falsche Symbol."""
    aenderungen = [Change("room", lesson(uid=1, start="10:25"), "R1 → R2"),
                   Change("cancelled", lesson(uid=2, start="07:40")),
                   Change("teacher", lesson(uid=3, start="10:25"), "Abel → Zeh")]
    gruppen = bot.group_doppelstunden(aenderungen, RASTER)
    schluessel = [g[0].sort_key for g in gruppen]
    assert schluessel == sorted(schluessel)


def test_block_label_einzelstunde_zeigt_stundennummer():
    gruppe = [Change("cancelled", lesson(start="07:40"))]
    assert bot.block_label(gruppe, RASTER) == "1. Stunde"


def test_block_label_einzelstunde_spaeter_am_tag():
    gruppe = [Change("cancelled", lesson(start="12:20"))]
    assert bot.block_label(gruppe, RASTER) == "6. Stunde"


def test_block_label_einzelstunde_quer_zum_raster_zeigt_uhrzeit():
    """Sondertermine (Klausuren, Exkursionen) liegen oft nicht auf einem
    Rasterbeginn -- dann ist die Uhrzeit die einzige ehrliche Angabe."""
    gruppe = [Change("added", lesson(start="13:30"))]
    assert bot.block_label(gruppe, RASTER) == "13:30"


def test_block_label_einzelstunde_an_tag_ohne_raster():
    gruppe = [Change("cancelled", lesson(date="2026-09-19", start="07:40"))]
    assert bot.block_label(gruppe, RASTER) == "07:40"


def test_block_label_doppelstunde():
    gruppe = [Change("cancelled", lesson(uid=1, start="07:40")),
              Change("cancelled", lesson(uid=2, start="08:30"))]
    assert bot.block_label(gruppe, RASTER) == "1./2. Stunde"


def test_block_label_dreierblock():
    gruppe = [Change("cancelled", lesson(uid=i, start=s))
              for i, s in enumerate(("07:40", "08:30", "09:35"))]
    assert bot.block_label(gruppe, RASTER) == "1.–3. Stunde"


def test_block_label_einzelstunde_ohne_raster():
    assert bot.block_label([Change("cancelled", lesson(start="11:30"))], {}) == "11:30"


# ===========================================================================
#  render
# ===========================================================================

HEUTE = dt.date(2026, 9, 14)


# ===========================================================================
#  Eintraege -- Buendelung mehrerer Aenderungsarten derselben Stunde
# ===========================================================================

def test_entry_einzelne_aenderung():
    eintraege = bot.build_entries([Change("cancelled", lesson())], RASTER)
    assert len(eintraege) == 1
    assert eintraege[0].label == "1. Stunde"
    assert eintraege[0].title == "M"


def test_entry_leere_liste():
    assert bot.build_entries([], RASTER) == []


def test_entry_buendelt_vertretung_und_raumwechsel():
    """Der haeufigste echte Fall: compare() liefert zwei Change-Objekte
    fuer dieselbe Stunde -- die gehoeren in EINEN Eintrag."""
    aenderungen = [Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2")]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert len(eintraege) == 1
    assert eintraege[0].labels == "Vertretung, Raumwechsel"


def test_entry_buendelt_auch_ueber_eine_doppelstunde():
    aenderungen = [
        Change("teacher", lesson(uid=1, start="07:40"), "Abel → Zeh"),
        Change("room", lesson(uid=1, start="07:40"), "R1 → R2"),
        Change("teacher", lesson(uid=2, start="08:30"), "Abel → Zeh"),
        Change("room", lesson(uid=2, start="08:30"), "R1 → R2"),
    ]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert len(eintraege) == 1
    assert eintraege[0].label == "1./2. Stunde"
    assert eintraege[0].labels == "Vertretung, Raumwechsel"


def test_entry_arten_nach_wichtigkeit_sortiert():
    """KINDS ist nach Wichtigkeit sortiert -- die Eingabereihenfolge darf
    keine Rolle spielen."""
    aenderungen = [Change("room", lesson(uid=1), "R1 → R2"),
                   Change("subject", lesson(uid=1), "M → D"),
                   Change("teacher", lesson(uid=1), "Abel → Zeh")]
    eintrag = bot.build_entries(aenderungen, RASTER)[0]
    assert eintrag.labels == "Fachwechsel, Vertretung, Raumwechsel"


def test_entry_lead_bestimmt_das_symbol():
    """Bei 'Vertretung + Raumwechsel' soll 👤 stehen, nicht 🚪."""
    aenderungen = [Change("room", lesson(uid=1), "R1 → R2"),
                   Change("teacher", lesson(uid=1), "Abel → Zeh")]
    assert bot.build_entries(aenderungen, RASTER)[0].lead.kind == "teacher"


def test_entry_details_in_derselben_reihenfolge():
    aenderungen = [Change("room", lesson(uid=1), "R1 → R2"),
                   Change("teacher", lesson(uid=1), "Abel → Zeh")]
    assert bot.build_entries(aenderungen, RASTER)[0].details == \
           ["Abel → Zeh", "R1 → R2"]


def test_entry_details_ueberspringt_leere():
    aenderungen = [Change("teacher", lesson(uid=1), ""),
                   Change("room", lesson(uid=1), "R1 → R2")]
    assert bot.build_entries(aenderungen, RASTER)[0].details == ["R1 → R2"]


def test_entry_details_entfernt_dopplungen():
    """Zweimal dieselbe Zeile untereinander sieht nach einem Fehler aus."""
    aenderungen = [Change("teacher", lesson(uid=1), "A → B"),
                   Change("room", lesson(uid=1), "A → B")]
    assert bot.build_entries(aenderungen, RASTER)[0].details == ["A → B"]


def test_entry_trennt_aenderungen_mit_unterschiedlicher_reichweite():
    """Vertretung ueber beide Stunden, Raumwechsel nur in der ersten: Ein
    gemeinsamer Eintrag wuerde behaupten, der Raum habe sich in beiden
    Stunden geaendert."""
    aenderungen = [
        Change("teacher", lesson(uid=1, start="07:40"), "Abel → Zeh"),
        Change("teacher", lesson(uid=2, start="08:30"), "Abel → Zeh"),
        Change("room", lesson(uid=1, start="07:40"), "R1 → R2"),
    ]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert [(e.label, e.labels) for e in eintraege] == \
           [("1./2. Stunde", "Vertretung"), ("1. Stunde", "Raumwechsel")]


def test_entry_trennt_verschiedene_faecher_zur_selben_zeit():
    """Parallelkurse -- gleiche Stunde, aber nichts miteinander zu tun."""
    aenderungen = [Change("room", lesson(uid=1, subjects=("SpA",)), "Halle → Platz"),
                   Change("room", lesson(uid=2, subjects=("SpB",)), "Platz → Halle")]
    assert len(bot.build_entries(aenderungen, RASTER)) == 2


def test_entry_trennt_parallelkurse_desselben_fachs():
    """SICHERHEITSNETZ: Zwei Sportgruppen zur selben Stunde, dasselbe
    Fachkuerzel. Gruppe A entfaellt, Gruppe B wechselt nur den Raum.

    Ohne die Kursgruppe im Schluessel wird daraus EIN Eintrag
    "Sp — entfaellt, Raumwechsel". Wer in Gruppe B ist, liest "entfaellt"
    und bleibt zu Hause, obwohl sein Kurs stattfindet."""
    aenderungen = [
        Change("cancelled", lesson(uid=1, subjects=("Sp",), group="SpA"),
               "Lehrkraft erkrankt"),
        Change("room", lesson(uid=2, subjects=("Sp",), group="SpB"),
               "Halle → Platz"),
    ]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert [e.labels for e in eintraege] == ["entfällt", "Raumwechsel"]


def test_entry_parallelkurse_bilden_keinen_gemischten_block():
    """Beide Gruppen entfallen ueber dieselbe Doppelstunde. Ohne die
    Kursgruppe im Bucket-Schluessel verkettet die Sortierung nach Startzeit
    Stunde 2 der einen Gruppe an Stunde 1 der anderen -- Bloecke, die es
    nie gab."""
    aenderungen = [
        Change("cancelled", lesson(uid=1, start="07:40", subjects=("Sp",),
                                   group="SpA"), "krank"),
        Change("cancelled", lesson(uid=2, start="07:40", subjects=("Sp",),
                                   group="SpB"), "krank"),
        Change("cancelled", lesson(uid=3, start="08:30", end="09:15",
                                   subjects=("Sp",), group="SpA"), "krank"),
        Change("cancelled", lesson(uid=4, start="08:30", end="09:15",
                                   subjects=("Sp",), group="SpB"), "krank"),
    ]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert [e.label for e in eintraege] == ["1./2. Stunde", "1./2. Stunde"]


def test_entry_ohne_kursgruppe_unveraendert():
    """Die meisten Schulen liefern kein sg-Feld. Dann darf sich nichts
    aendern -- sonst haette der Schluessel den haeufigen Fall verschlechtert,
    um den seltenen zu retten."""
    aenderungen = [Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2")]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert len(eintraege) == 1
    assert eintraege[0].labels == "Vertretung, Raumwechsel"


def test_entry_trennt_verschiedene_tage():
    aenderungen = [Change("room", lesson(uid=1, date=MO), "R1 → R2"),
                   Change("teacher", lesson(uid=2, date=DI), "Abel → Zeh")]
    assert len(bot.build_entries(aenderungen, RASTER)) == 2


def test_entry_chronologisch_sortiert():
    aenderungen = [Change("room", lesson(uid=1, date=DI, start="07:40"), "a → b"),
                   Change("cancelled", lesson(uid=2, date=MO, start="10:25")),
                   Change("cancelled", lesson(uid=3, date=MO, start="07:40"))]
    eintraege = bot.build_entries(aenderungen, RASTER)
    assert [(e.date, e.label) for e in eintraege] == \
           [(MO, "1. Stunde"), (MO, "4. Stunde"), (DI, "1. Stunde")]


def test_entry_verliert_keine_art():
    aenderungen = [Change("subject", lesson(uid=1), "M → D"),
                   Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2"),
                   Change("added", lesson(uid=2, start="08:30", subjects=("Sp",)))]
    arten = {c.kind for e in bot.build_entries(aenderungen, RASTER) for c in e.changes}
    assert arten == {"subject", "teacher", "room", "added"}


def test_entry_buendelt_auch_ohne_raster():
    """Ohne Raster dient die Uhrzeit als Blockkennung -- die Buendelung
    funktioniert trotzdem, nur eben je Einzelstunde."""
    aenderungen = [Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2")]
    eintraege = bot.build_entries(aenderungen, {})
    assert len(eintraege) == 1 and eintraege[0].label == "07:40"


def test_entry_ist_unveraenderlich():
    eintrag = bot.build_entries([Change("cancelled", lesson())], RASTER)[0]
    with pytest.raises(dataclasses.FrozenInstanceError):
        eintrag.label = "anders"


def test_entry_sort_key_nimmt_den_blockbeginn():
    aenderungen = [Change("teacher", lesson(uid=1, start="07:40"), "Abel → Zeh"),
                   Change("teacher", lesson(uid=2, start="08:30"), "Abel → Zeh")]
    assert bot.build_entries(aenderungen, RASTER)[0].sort_key[1] == "07:40"


def test_render_zeigt_gebuendelte_arten_in_einer_zeile():
    aenderungen = [Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2")]
    text = bot.render(aenderungen, HEUTE, periods=RASTER)
    assert "Vertretung, Raumwechsel" in text
    assert text.count("1. Stunde") == 1


def test_render_zeigt_alle_details_des_eintrags():
    aenderungen = [Change("teacher", lesson(uid=1), "Abel → Zeh"),
                   Change("room", lesson(uid=1), "R1 → R2")]
    text = bot.render(aenderungen, HEUTE, periods=RASTER)
    assert "<i>Abel → Zeh</i>" in text and "<i>R1 → R2</i>" in text


def test_render_nutzt_symbol_der_wichtigsten_art():
    aenderungen = [Change("room", lesson(uid=1), "R1 → R2"),
                   Change("cancelled", lesson(uid=1), "krank")]
    text = bot.render(aenderungen, HEUTE, periods=RASTER)
    assert "❌" in text and "🚪" not in text


def test_render_zeigt_stundennummer_bei_einzelaenderung():
    text = bot.render([Change("room", lesson(start="12:20"), "R1 → R2")],
                      HEUTE, periods=RASTER)
    assert "6. Stunde" in text and "12:20" not in text


def test_render_bleibt_bei_uhrzeit_ohne_raster():
    text = bot.render([Change("room", lesson(start="12:20"), "R1 → R2")], HEUTE)
    assert "<b>12:20</b>" in text
    # Nicht auf "Stunde" pruefen -- das steckt schon in der Ueberschrift.
    assert ". Stunde" not in text


def test_render_vollstaendiges_szenario_wird_kuerzer():
    """Der Praxisnutzen in einer Zahl."""
    aenderungen = [
        Change("cancelled", lesson(uid=1, start="07:40"), "krank"),
        Change("cancelled", lesson(uid=2, start="08:30"), "krank"),
        Change("teacher", lesson(uid=3, start="09:35", subjects=("D",)), "Abel → Zeh"),
        Change("room", lesson(uid=3, start="09:35", subjects=("D",)), "R1 → R2"),
        Change("teacher", lesson(uid=4, start="10:25", subjects=("D",)), "Abel → Zeh"),
        Change("room", lesson(uid=4, start="10:25", subjects=("D",)), "R1 → R2"),
    ]
    assert len(bot.build_entries(aenderungen, RASTER)) == 2
    assert len(bot.build_entries(aenderungen, {})) == 4


def test_render_ohne_aenderungen_ist_leer():
    assert bot.render([], HEUTE) == ""


def test_render_enthaelt_ueberschrift():
    text = bot.render([Change("cancelled", lesson())], HEUTE)
    assert text.startswith("<b>Stundenplan-Änderungen</b>")


def test_render_eigene_ueberschrift():
    text = bot.render([Change("cancelled", lesson())], HEUTE, header="Test")
    assert "<b>Test</b>" in text


def test_render_zeigt_tag_und_relativen_bezug():
    text = bot.render([Change("cancelled", lesson(date=MO))], HEUTE)
    assert "Montag, 14.09." in text and "(heute)" in text


def test_render_ohne_relativen_bezug_bei_fernem_tag():
    text = bot.render([Change("cancelled", lesson(date="2026-09-21"))], HEUTE)
    assert "(heute)" not in text and "(morgen)" not in text


def test_render_zeigt_icon_und_label():
    text = bot.render([Change("cancelled", lesson())], HEUTE)
    assert "❌" in text and "entfällt" in text


def test_render_zeigt_detail_kursiv():
    text = bot.render([Change("room", lesson(), "R1 → R2")], HEUTE)
    assert "<i>R1 → R2</i>" in text


def test_render_ohne_detail_keine_leerzeile():
    text = bot.render([Change("cancelled", lesson(), "")], HEUTE)
    assert "<i></i>" not in text


def test_render_gruppiert_nach_tagen():
    aenderungen = [Change("cancelled", lesson(uid=1, date=MO)),
                   Change("cancelled", lesson(uid=2, date=MI, subjects=("D",)))]
    text = bot.render(aenderungen, HEUTE)
    assert text.count("Montag") == 1 and text.count("Mittwoch") == 1


def test_render_maskiert_html_in_daten():
    """Ein Raum namens '<b>' darf die Nachricht nicht zerlegen."""
    text = bot.render([Change("room", lesson(subjects=("<b>",)), "a < b")], HEUTE)
    assert "&lt;b&gt;" in text and "a &lt; b" in text


def test_render_bulk_note():
    text = bot.render([Change("cancelled", lesson())], HEUTE,
                      bulk_note="Großflächig geändert.")
    assert "<i>Großflächig geändert.</i>" in text


def test_render_nutzt_doppelstunden_mit_raster():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("cancelled", lesson(uid=2, start="08:30"))]
    text = bot.render(aenderungen, HEUTE, periods=RASTER)
    assert "1./2. Stunde" in text
    assert text.count("entfällt") == 1


def test_render_ohne_raster_zwei_zeilen():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("cancelled", lesson(uid=2, start="08:30"))]
    text = bot.render(aenderungen, HEUTE)
    assert text.count("entfällt") == 2
    assert "07:40" in text and "08:30" in text


def test_render_periods_none_wie_ohne_raster():
    aenderungen = [Change("cancelled", lesson(uid=1, start="07:40")),
                   Change("cancelled", lesson(uid=2, start="08:30"))]
    assert bot.render(aenderungen, HEUTE, periods=None) == \
           bot.render(aenderungen, HEUTE)


def test_render_wechselt_ab_schwelle_zur_kurzfassung():
    viele = [Change("cancelled", lesson(uid=i, start=f"{i:02d}:00"))
             for i in range(bot.BULK_THRESHOLD)]
    text = bot.render(viele, HEUTE)
    assert "Einzelheiten stehen in WebUntis" in text


def test_render_knapp_unter_der_schwelle_listet_auf():
    viele = [Change("cancelled", lesson(uid=i, start=f"{i:02d}:00"))
             for i in range(bot.BULK_THRESHOLD - 1)]
    assert "Einzelheiten stehen in WebUntis" not in bot.render(viele, HEUTE)


def test_render_schwelle_zaehlt_zeilen_nicht_aenderungen():
    """Der haeufigste echte Fall -- Vertretung MIT Raumwechsel -- liefert
    zwei Changes pro Stunde, die zu EINER Zeile werden. An Changes gemessen
    loeste schon die halbe Stundenzahl die Kurzfassung aus."""
    viele = [c for i in range(bot.BULK_THRESHOLD - 1)
             for c in (Change("teacher", lesson(uid=i, start=f"{i:02d}:00"),
                              "Abel → Zeh"),
                       Change("room", lesson(uid=i, start=f"{i:02d}:00"),
                              "R1 → R2"))]
    assert len(viele) > bot.BULK_THRESHOLD
    text = bot.render(viele, HEUTE)
    assert "Einzelheiten stehen in WebUntis" not in text
    assert text.count("Vertretung, Raumwechsel") == bot.BULK_THRESHOLD - 1


def test_render_summary_zaehlt_nach_art():
    aenderungen = [*[Change("cancelled", lesson(uid=i, start=f"{i:02d}:00"))
                     for i in range(3)],
                   Change("room", lesson(uid=9, start="23:00"), "a → b")]
    text = bot.render_summary(aenderungen)
    assert "3× entfällt" in text and "1× Raumwechsel" in text


def test_render_summary_nennt_gesamtzahl():
    aenderungen = [Change("cancelled", lesson(uid=i, start=f"{i:02d}:00"))
                   for i in range(5)]
    assert "<b>5 Änderungen</b>" in bot.render_summary(aenderungen)


def test_render_summary_einzahl_bei_einem_tag():
    aenderungen = [Change("cancelled", lesson(uid=i, start=f"{i:02d}:00"))
                   for i in range(3)]
    assert "1 Tag:" in bot.render_summary(aenderungen)


def test_render_summary_mehrzahl_bei_mehreren_tagen():
    aenderungen = [Change("cancelled", lesson(uid=1, date=MO)),
                   Change("cancelled", lesson(uid=2, date=MI))]
    assert "2 Tagen:" in bot.render_summary(aenderungen)


def test_render_summary_nennt_spanne():
    aenderungen = [Change("cancelled", lesson(uid=1, date=MO)),
                   Change("cancelled", lesson(uid=2, date=MI))]
    text = bot.render_summary(aenderungen)
    assert "Montag, 14.09. bis Mittwoch, 16.09." in text


def test_render_summary_haelt_reihenfolge_der_arten_ein():
    aenderungen = [Change("room", lesson(uid=1, start="09:00"), "a → b"),
                   Change("cancelled", lesson(uid=2, start="10:00"))]
    text = bot.render_summary(aenderungen)
    assert text.index("entfällt") < text.index("Raumwechsel")


def test_render_summary_ohne_notiz_keine_fremdzeile():
    """Waechter gegen ein stilles Abrutschen von Argumenten: Ohne
    bulk_note darf zwischen Ueberschrift und Zaehlung nichts stehen."""
    aenderungen = [Change("cancelled", lesson(uid=1))]
    zeilen = bot.strip_html(bot.render_summary(aenderungen)).splitlines()
    assert zeilen[0] == "Stundenplan-Änderungen"
    assert zeilen[1] == ""


def test_render_summary_mit_notiz():
    aenderungen = [Change("cancelled", lesson(uid=1))]
    text = bot.render_summary(aenderungen, "Großflächig geändert.")
    assert "<i>Großflächig geändert.</i>" in text


# ===========================================================================
#  split / strip_html
# ===========================================================================

def test_split_kurzer_text_bleibt_ganz():
    assert bot.split("kurz") == ["kurz"]


def test_split_teilt_an_zeilengrenzen():
    text = "\n".join(f"Zeile {i}" for i in range(500))
    teile = bot.split(text, limit=200)
    assert len(teile) > 1
    assert all(len(t) <= 200 for t in teile)


def test_split_zerschneidet_keine_zeile_unnoetig():
    text = "\n".join(["a" * 50] * 10)
    for teil in bot.split(text, limit=120):
        for zeile in teil.split("\n"):
            assert zeile == "a" * 50


def test_split_bricht_ueberlange_einzelzeile_um():
    teile = bot.split("x" * 500, limit=100)
    assert len(teile) == 5


def ist_ausgeglichen(teil):
    """Prueft die Auszeichnung ohne bot-Hilfsmittel -- sonst pruefte der
    Test die Funktion mit sich selbst."""
    for tag in ("b", "i", "s"):
        auf, zu = teil.count(f"<{tag}>"), teil.count(f"</{tag}>")
        if auf != zu:
            return False
        if auf and teil.index(f"<{tag}>") > teil.index(f"</{tag}>"):
            return False
    return True


def test_split_zerreisst_die_auszeichnung_nicht():
    """SICHERHEITSNETZ: Ein sehr langer substText erzeugt eine Zeile
    jenseits des Limits. Hart geschnitten beginnt der Folgeteil mit
    "<i>xxx..." und endet ohne "</i>" -- Telegram lehnt ihn ab und
    _send_chunk schickt ausgerechnet DIESEN Teil als Klartext nach."""
    text = "<b>Kopf</b>\n    <i>" + "x" * 4000 + "</i>"
    teile = bot.split(text, limit=1000)
    assert len(teile) > 2
    assert all(ist_ausgeglichen(t) for t in teile)


def test_split_notfallschnitt_zerreisst_trotzdem_kein_tag():
    """Der Notfallzweig von _split_long_line greift, wenn die
    schliessenden Tags nicht mehr ins Limit passen -- konkret dann, wenn
    zwischen Schnittpunkt und Limit ein Tag zugeht: Die Ruecklage wird aus
    line[:limit] berechnet, der Stapel aber am Schnittpunkt, und der ist
    dann tiefer als die Ruecklage annimmt.

    Frueher schnitt dieser Zweig hart auf line[:limit] und zerriss dabei
    genau das, wogegen die Funktion antritt:

        ['<b>x<i>y</i', '>z</b>ww']

    Das zweite Stueck beginnt mit einem nackten ">", das Telegram als Text
    zeigt. Heute wird auch im Notfall nur an unverfaenglicher Stelle
    geschnitten. Dass das erste Stueck unausgeglichen bleibt, ist der
    Preis: Telegram lehnt es ab, _send_chunk schickt es als Klartext --
    sichtbar, aber heil. Ein zerrissenes Tag verdirbt zwei Stuecke.

    Mutationstest: in _split_long_line "hart = _cut_point(line, limit) or
    limit" durch "hart = limit" ersetzen -> dieser Test muss rot werden.
    """
    teile = bot.split("<b>x<i>y</i>z</b>ww", limit=11)
    assert teile == ["<b>x<i>y", "</i>z</b>ww"]
    for teil in teile:
        assert teil.count("<") == teil.count(">"), f"Tag zerrissen: {teil!r}"


def test_split_haelt_das_limit_auch_beim_harten_schnitt():
    text = "    <i>" + "x" * 4000 + "</i>"
    assert all(len(t) <= 500 for t in bot.split(text, limit=500))


def test_split_schneidet_nie_mitten_in_ein_tag():
    # Viele kurze Tags: Ein Schnitt auf gut Glueck landet fast sicher in
    # einem davon.
    text = "<i>x</i>" * 500
    for teil in bot.split(text, limit=101):
        assert "<" not in teil.replace("<i>", "").replace("</i>", "")
        assert ">" not in teil.replace("<i>", "").replace("</i>", "")


def test_split_schneidet_nie_mitten_in_eine_entitaet():
    """Eine halbierte Entitaet ("&am") ist genauso ungueltig wie ein
    halbiertes Tag. Das Limit ist so gewaehlt, dass der Schnitt ohne
    Absicherung MITTEN in einer Entitaet laege -- bei anderen Limits trifft
    er zufaellig eine Grenze und der Test bewiese nichts."""
    text = "<i>" + "&amp;" * 400 + "</i>"
    for teil in bot.split(text, limit=100):
        rest = teil.replace("&amp;", "").replace("<i>", "").replace("</i>", "")
        assert "&" not in rest and ";" not in rest


def test_split_behaelt_den_text_beim_harten_schnitt():
    """Nur Auszeichnung darf hinzukommen, kein Zeichen verlorengehen."""
    text = "    <i>" + "x" * 4000 + "</i>"
    zusammen = "".join(bot.split(text, limit=600))
    assert zusammen.count("x") == 4000


def test_split_ohne_auszeichnung_unveraendert():
    """Ohne Tags darf der harte Schnitt genau so arbeiten wie frueher."""
    assert bot.split("x" * 500, limit=100) == ["x" * 100] * 5


def test_split_verliert_nichts():
    text = "\n".join(f"Zeile {i}" for i in range(200))
    assert "".join(bot.split(text, limit=180)).replace("\n", "") == \
           text.replace("\n", "")


def test_split_wirft_leere_teile_weg():
    assert bot.split("\n\n\n\n", limit=2) == []


def test_split_standardgrenze_unter_telegram_limit():
    assert bot.SPLIT_AT < bot.MAX_LEN


def test_strip_html_entfernt_tags():
    assert bot.strip_html("<b>fett</b> normal") == "fett normal"


def test_strip_html_stellt_entities_her():
    assert bot.strip_html("a &lt; b") == "a < b"


def test_strip_html_behaelt_zeilenumbrueche():
    assert bot.strip_html("<b>a</b>\n<i>b</i>") == "a\nb"


# ===========================================================================
#  Telegram  (mit Attrappen, nie gegen den echten Dienst)
# ===========================================================================

class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status

    def json(self):
        if self._payload is _UNLESBAR:
            raise ValueError("keine JSON-Antwort")
        return self._payload


_UNLESBAR = object()


def antworten(monkeypatch, *payloads):
    """Legt eine Folge von Antworten bereit und merkt sich die Aufrufe."""
    aufrufe = []
    folge = list(payloads)

    def fake_post(url, json=None, timeout=None):
        aufrufe.append({"url": url, "payload": json})
        return FakeResponse(folge.pop(0) if folge else {"ok": True, "result": {}})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    return aufrufe


def test_scrub_entfernt_den_token():
    text = "Max retries exceeded with url: /bot123:AAH-geheim/sendMessage"
    assert "AAH-geheim" not in bot.scrub(text, "123:AAH-geheim")


def test_scrub_setzt_platzhalter():
    assert bot.scrub("a 123:AAH b", "123:AAH") == "a <TOKEN> b"


def test_scrub_ohne_token_unveraendert():
    assert bot.scrub("nichts zu holen", "") == "nichts zu holen"


def test_scrub_laesst_uebrigen_text_stehen():
    text = "Netzwerkfehler bei sendMessage: Verbindung abgelehnt"
    assert bot.scrub(text, "123:AAH") == text


def test_telegram_call_leakt_den_token_nicht(monkeypatch):
    """SICHERHEITSNETZ: requests nennt in Netzwerkfehlern die volle URL --
    samt Token. Die Fehlermeldung wandert bis in die Job-Ausgabe.
    Mutationstest: das scrub() in telegram_call entfernen -> dieser Test
    muss rot werden."""
    geheim = "123456789:AAH-streng-geheim-xyz"

    def fake_post(url, json=None, timeout=None):
        raise bot.requests.exceptions.ConnectionError(
            f"HTTPSConnectionPool(host='api.telegram.org', port=443): "
            f"Max retries exceeded with url: /bot{geheim}/sendMessage")

    monkeypatch.setattr(bot.requests, "post", fake_post)
    with pytest.raises(TelegramError) as fehler:
        bot.telegram_call(geheim, "sendMessage", {})
    assert geheim not in str(fehler.value)
    assert "<TOKEN>" in str(fehler.value)


def test_send_leakt_den_token_nicht(monkeypatch, cfg):
    """Derselbe Schutz auf dem Weg, den eine echte Meldung nimmt."""
    geheim = cfg.telegram_token

    def fake_post(url, json=None, timeout=None):
        raise bot.requests.exceptions.ConnectionError(
            f"Max retries exceeded with url: /bot{geheim}/sendMessage")

    monkeypatch.setattr(bot.requests, "post", fake_post)
    with pytest.raises(TelegramError) as fehler:
        bot.send(cfg, "Hallo")
    assert geheim not in str(fehler.value)


def test_version_ist_gesetzt():
    assert bot.VERSION in bot.USER_AGENT


def test_telegram_call_erfolg(monkeypatch):
    antworten(monkeypatch, {"ok": True, "result": {"username": "untisbot"}})
    assert bot.telegram_call("t", "getMe", {}) == {"username": "untisbot"}


def test_telegram_call_baut_url(monkeypatch):
    aufrufe = antworten(monkeypatch, {"ok": True, "result": {}})
    bot.telegram_call("123:ABC", "sendMessage", {"a": 1})
    assert aufrufe[0]["url"] == "https://api.telegram.org/bot123:ABC/sendMessage"


def test_telegram_call_dauerhafter_fehler_wird_nicht_wiederholt(monkeypatch):
    aufrufe = antworten(monkeypatch, {"ok": False, "error_code": 401,
                                      "description": "Unauthorized"})
    with pytest.raises(TelegramConfigError):
        bot.telegram_call("t", "getMe", {})
    assert len(aufrufe) == 1


def test_telegram_call_haengt_hinweis_an(monkeypatch):
    antworten(monkeypatch, {"ok": False, "error_code": 403, "description": "Forbidden"})
    with pytest.raises(TelegramConfigError, match="Gruppe entfernt"):
        bot.telegram_call("t", "sendMessage", {})


def test_telegram_call_wiederholt_bei_stoerung(monkeypatch):
    aufrufe = antworten(monkeypatch,
                        {"ok": False, "error_code": 503, "description": "busy"},
                        {"ok": True, "result": {"x": 1}})
    assert bot.telegram_call("t", "getMe", {}) == {"x": 1}
    assert len(aufrufe) == 2


def test_telegram_call_gibt_nach_allen_versuchen_auf(monkeypatch):
    aufrufe = antworten(monkeypatch, *([{"ok": False, "error_code": 500,
                                         "description": "boom"}] * 5))
    with pytest.raises(TelegramError):
        bot.telegram_call("t", "getMe", {})
    assert len(aufrufe) == bot.ATTEMPTS


def test_telegram_call_netzfehler_wird_wiederholt(monkeypatch):
    aufrufe = []

    def fake_post(url, json=None, timeout=None):
        aufrufe.append(url)
        if len(aufrufe) < 2:
            raise bot.requests.RequestException("Netz weg")
        return FakeResponse({"ok": True, "result": {}})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    bot.telegram_call("t", "getMe", {})
    assert len(aufrufe) == 2


def test_telegram_call_unlesbare_antwort(monkeypatch):
    antworten(monkeypatch, *([_UNLESBAR] * 5))
    with pytest.raises(TelegramError, match="Unlesbar"):
        bot.telegram_call("t", "getMe", {})


def test_backoff_deckelt_retry_after(monkeypatch):
    """Telegram nennt bei Flood-Control dreistellige Sekundenwerte -- die
    wuerden den 5-Minuten-Takt sprengen."""
    gewartet = []
    monkeypatch.setattr(bot.time, "sleep", lambda s: gewartet.append(s))
    bot._backoff(1, "sendMessage", "flood", override=900)
    assert gewartet == [30.0]


def test_backoff_nimmt_retry_after_wenn_klein(monkeypatch):
    gewartet = []
    monkeypatch.setattr(bot.time, "sleep", lambda s: gewartet.append(s))
    bot._backoff(1, "sendMessage", "flood", override=5)
    assert gewartet == [5.0]


def test_backoff_bei_muellwert(monkeypatch):
    gewartet = []
    monkeypatch.setattr(bot.time, "sleep", lambda s: gewartet.append(s))
    bot._backoff(2, "sendMessage", "flood", override="viel")
    assert gewartet == [2]


def test_backoff_wartet_nach_letztem_versuch_nicht(monkeypatch):
    gewartet = []
    monkeypatch.setattr(bot.time, "sleep", lambda s: gewartet.append(s))
    bot._backoff(bot.ATTEMPTS, "sendMessage", "egal")
    assert gewartet == []


def test_send_an_einen_chat(cfg, monkeypatch):
    aufrufe = antworten(monkeypatch, {"ok": True, "result": {}})
    assert bot.send(cfg, "Hallo") == 1
    assert aufrufe[0]["payload"]["chat_id"] == "42"
    assert aufrufe[0]["payload"]["parse_mode"] == "HTML"


def test_send_an_mehrere_chats(cfg, monkeypatch):
    cfg = dataclasses.replace(cfg, telegram_chats=("42", "43"))
    aufrufe = antworten(monkeypatch)
    assert bot.send(cfg, "Hallo") == 2
    assert [a["payload"]["chat_id"] for a in aufrufe] == ["42", "43"]


def test_send_teilt_lange_nachricht(cfg, monkeypatch):
    aufrufe = antworten(monkeypatch)
    bot.send(cfg, "\n".join(["x" * 100] * 100))
    assert len(aufrufe) > 1


def test_send_stiller_versand(cfg, monkeypatch):
    aufrufe = antworten(monkeypatch)
    bot.send(cfg, "Hallo", silent=True)
    assert aufrufe[0]["payload"]["disable_notification"] is True


def test_send_ein_kaputter_chat_stoppt_die_anderen_nicht(cfg, monkeypatch):
    """Sonst kaeme dieselbe Meldung beim naechsten Durchlauf bei allen
    anderen erneut an."""
    cfg = dataclasses.replace(cfg, telegram_chats=("kaputt", "43"))
    aufrufe = []

    def fake_post(url, json=None, timeout=None):
        aufrufe.append(json)
        if json["chat_id"] == "kaputt":
            return FakeResponse({"ok": False, "error_code": 400,
                                 "description": "chat not found"})
        return FakeResponse({"ok": True, "result": {}})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    assert bot.send(cfg, "Hallo") == 1
    assert "43" in [a["chat_id"] for a in aufrufe]


def test_send_teilzustellung_gilt_als_erfolg(cfg, monkeypatch):
    """SICHERHEITSNETZ: Bricht der Versand zwischen zwei Teilen ab, ist der
    Empfaenger halb bedient. Als Fehlschlag gewertet, versuchte der naechste
    Durchlauf dieselbe Meldung erneut -- und der erste Teil kaeme ein zweites
    Mal an. Hier erreicht KEIN Chat alle Teile; send() darf trotzdem nicht
    werfen.

    Mutationstest: in send() "if complete or partial" zu "if complete"
    aendern -> dieser Test muss rot werden.
    """
    aufrufe = []

    def fake_post(url, json=None, timeout=None):
        aufrufe.append(json)
        if len(aufrufe) == 1:
            return FakeResponse({"ok": True, "result": {}})
        return FakeResponse({"ok": False, "error_code": 400,
                             "description": "chat not found"})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    text = "\n".join(["x" * 100] * 100)
    assert len(bot.split(text)) > 1, "sonst prueft der Test die Teilung nicht"

    assert bot.send(cfg, text) == 1
    assert len(aufrufe) == 2   # nach dem Fehlschlag wird nicht weitergesendet


def test_send_log_verraet_keine_chat_id(cfg, monkeypatch, caplog):
    """SICHERHEITSNETZ: Das Lauf-Log eines oeffentlichen Repos liest jeder,
    und GitHub schwaerzt nur den exakten Secret-Wert -- bei mehreren Chats
    also keine einzelne ID.

    Mutationstest: in send() chat_im_log(nummer) durch chat ersetzen
    -> dieser Test muss rot werden.
    """
    cfg = dataclasses.replace(cfg, telegram_chats=("111222333", "43"))

    def fake_post(url, json=None, timeout=None):
        if json["chat_id"] == "111222333":
            return FakeResponse({"ok": False, "error_code": 403,
                                 "description": "bot was blocked by the user"})
        return FakeResponse({"ok": True, "result": {}})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    with caplog.at_level(logging.WARNING):
        assert bot.send(cfg, "Hallo") == 1
    assert "111222333" not in caplog.text
    assert "Versand an Chat 1 fehlgeschlagen" in caplog.text


def test_send_ohne_empfaenger(cfg):
    cfg = dataclasses.replace(cfg, telegram_chats=())
    with pytest.raises(TelegramError, match="Kein Empfaenger"):
        bot.send(cfg, "Hallo")


def test_send_alle_dauerhaft_kaputt_meldet_konfigurationsfehler(cfg, monkeypatch):
    antworten(monkeypatch, *([{"ok": False, "error_code": 401,
                               "description": "Unauthorized"}] * 5))
    with pytest.raises(TelegramConfigError):
        bot.send(cfg, "Hallo")


def test_send_gemischte_fehler_melden_den_voruebergehenden(cfg, monkeypatch):
    """Ein zufaelliger 503 daneben darf nicht als Konfigurationsfehler
    gelten und den ganzen Lauf beenden."""
    cfg = dataclasses.replace(cfg, telegram_chats=("a", "b"))

    def fake_post(url, json=None, timeout=None):
        if json["chat_id"] == "a":
            return FakeResponse({"ok": False, "error_code": 401, "description": "no"})
        return FakeResponse({"ok": False, "error_code": 503, "description": "busy"})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    with pytest.raises(TelegramError) as fehler:
        bot.send(cfg, "Hallo")
    assert not isinstance(fehler.value, TelegramConfigError)


def test_send_faellt_bei_parse_fehler_auf_klartext_zurueck(cfg, monkeypatch):
    """Eine Meldung darf nie an der Formatierung scheitern."""
    aufrufe = []

    def fake_post(url, json=None, timeout=None):
        aufrufe.append(json)
        if "parse_mode" in json:
            return FakeResponse({"ok": False, "error_code": 400,
                                 "description": "can't parse entities"})
        return FakeResponse({"ok": True, "result": {}})

    monkeypatch.setattr(bot.requests, "post", fake_post)
    assert bot.send(cfg, "<b>fett</b>") == 1
    assert aufrufe[-1]["text"] == "fett"
    assert "parse_mode" not in aufrufe[-1]


def test_send_faellt_bei_anderem_fehler_nicht_auf_klartext_zurueck(cfg, monkeypatch):
    aufrufe = antworten(monkeypatch, *([{"ok": False, "error_code": 403,
                                         "description": "Forbidden"}] * 5))
    with pytest.raises(TelegramConfigError):
        bot.send(cfg, "<b>fett</b>")
    assert len(aufrufe) == 1


# ===========================================================================
#  Zustand
# ===========================================================================

FENSTER = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_parse_pending_leer():
    assert bot.parse_pending("") == ("", 0)


def test_parse_pending_normal():
    assert bot.parse_pending("abc123:3") == ("abc123", 3)


def test_parse_pending_ohne_zaehler():
    assert bot.parse_pending("abc123") == ("abc123", 1)


def test_parse_pending_kaputter_zaehler():
    assert bot.parse_pending("abc:viele") == ("abc", 1)


def test_parse_pending_none():
    assert bot.parse_pending(None) == ("", 0)


def test_confirm_or_hold_erste_sichtung_wartet():
    """Eine einzelne ungewoehnliche Lage ist noch kein Beweis."""
    bestaetigt, pending, sichtung = bot.confirm_or_hold("", "abc")
    assert bestaetigt is False
    assert pending == "abc:1"
    assert sichtung == 1


def test_confirm_or_hold_zweimal_dieselbe_lage_bestaetigt():
    bestaetigt, pending, sichtung = bot.confirm_or_hold("abc:1", "abc")
    assert bestaetigt is True
    assert pending == "abc:2" and sichtung == 2


def test_confirm_or_hold_andere_lage_wartet_weiter():
    """Schwankende Daten bestaetigen sich nicht gegenseitig ..."""
    bestaetigt, pending, _ = bot.confirm_or_hold("abc:1", "xyz")
    assert bestaetigt is False
    assert pending == "xyz:2"


def test_confirm_or_hold_zaehler_laeuft_trotz_wechsel_weiter():
    """... aber der Zaehler laeuft weiter, sonst bliebe der Bot bei
    schwankenden Teilantworten unbegrenzt still."""
    _b, pending, sichtung = bot.confirm_or_hold("abc:4", "xyz")
    assert sichtung == 5 and pending == "xyz:5"


def test_confirm_or_hold_gibt_nach_pending_limit_auf():
    bestaetigt, _p, sichtung = bot.confirm_or_hold(f"abc:{bot.PENDING_LIMIT - 1}",
                                                   "voellig-andere-lage")
    assert bestaetigt is True and sichtung == bot.PENDING_LIMIT


def test_confirm_or_hold_kaputter_eintrag_kippt_nicht():
    bestaetigt, pending, _s = bot.confirm_or_hold("voellig:kaputt", "abc")
    assert bestaetigt is False and pending.startswith("abc:")


def test_fingerprint_ist_stabil():
    stunden = [lesson(uid=1), lesson(uid=2, start="08:30")]
    assert bot.fingerprint(stunden) == bot.fingerprint(list(reversed(stunden)))


def test_fingerprint_aendert_sich_bei_ausfall():
    assert bot.fingerprint([lesson()]) != bot.fingerprint([lesson(status=CANCELLED)])


def test_fingerprint_aendert_sich_bei_raumwechsel():
    assert bot.fingerprint([lesson(rooms=("R1",))]) != \
           bot.fingerprint([lesson(rooms=("R2",))])


def test_fingerprint_leer_ist_definiert():
    assert isinstance(bot.fingerprint([]), str)


def test_load_state_ohne_datei(tmp_path):
    zustand = bot.load_state(tmp_path / "gibtsnicht.json")
    assert zustand.exists is False and zustand.lessons == ()


def test_speichern_und_laden(tmp_path):
    pfad = tmp_path / "state.json"
    stunden = [lesson(uid=1, rooms=("R1",)), lesson(uid=2, start="08:30")]
    assert bot.save_state(stunden, FENSTER, pfad) is True
    zustand = bot.load_state(pfad)
    assert zustand.exists is True
    assert list(zustand.lessons) == stunden
    assert zustand.window == FENSTER


def test_save_state_schreibt_unveraenderten_zustand_nicht_neu(tmp_path):
    """SICHERHEITSNETZ: Jeder Schreibvorgang wird auf GitHub zu einem
    Commit. Im 5-Minuten-Takt waeren das hunderte pro Tag."""
    pfad = tmp_path / "state.json"
    stunden = [lesson()]
    assert bot.save_state(stunden, FENSTER, pfad) is True
    assert bot.save_state(stunden, FENSTER, pfad) is False


def test_save_state_schreibt_bei_geaendertem_fenster(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)
    anderes = (dt.date(2026, 9, 15), dt.date(2026, 9, 22))
    assert bot.save_state([lesson()], anderes, pfad) is True


def test_save_state_schreibt_bei_geaendertem_pending(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)
    assert bot.save_state([lesson()], FENSTER, pfad, pending="abc:1") is True


def test_save_state_erkennt_gleichheit_trotz_tupel_vs_liste(tmp_path):
    """asdict() liefert Tupel, aus der Datei kommen Listen -- ohne
    Normalisierung gaelte jeder Zustand als veraendert."""
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(rooms=("R1", "R2"))], FENSTER, pfad)
    assert bot.save_state([lesson(rooms=("R2", "R1"))], FENSTER, pfad) is False


def test_save_state_ist_gueltiges_json(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)
    daten = json.loads(pfad.read_text(encoding="utf-8"))
    assert daten["schema"] == bot.SCHEMA
    assert daten["window"] == {"from": "2026-09-14", "to": "2026-09-21"}


def test_save_state_laesst_keine_temporaeren_dateien_zurueck(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_load_state_verwirft_altes_schema(tmp_path):
    """Das gueltige Fenster gehoert ins Fixture: Ohne es greift der
    Fenster-Guard, und der Test wuerde auch ohne jede Schema-Pruefung gruen.

    Mutationstest: "if raw.get("schema") != SCHEMA" zu "if False" machen ->
    dieser Test muss rot werden.
    """
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": 1, "lessons": [],
                                "window": {"from": "2026-09-14",
                                           "to": "2026-09-21"}}),
                    encoding="utf-8")
    assert bot.load_state(pfad).exists is False


def test_load_state_kaputte_datei_wird_beiseitegelegt(tmp_path):
    """state.json liegt im Repo -- ein ungefangener Fehler wuerde JEDEN
    weiteren Lauf toeten."""
    pfad = tmp_path / "state.json"
    pfad.write_text("{kein json", encoding="utf-8")
    assert bot.load_state(pfad).exists is False
    assert (tmp_path / "state.broken").exists()


def test_load_state_falsche_huelle_wird_beiseitegelegt(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps(["eine", "liste"]), encoding="utf-8")
    assert bot.load_state(pfad).exists is False
    assert (tmp_path / "state.broken").exists()


def test_load_state_lessons_kein_array(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": bot.SCHEMA, "lessons": "kaputt"}),
                    encoding="utf-8")
    assert bot.load_state(pfad).exists is False


def test_load_state_ohne_fenster_wie_erstlauf(tmp_path):
    """Ohne lesbares Fenster saehe es aus wie 'Fenster komplett verschoben'
    und wuerde anstehende Aenderungen stillschweigend verwerfen."""
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": bot.SCHEMA, "lessons": []}), encoding="utf-8")
    assert bot.load_state(pfad).exists is False


def test_load_state_kaputtes_fenster_wie_erstlauf(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": bot.SCHEMA, "lessons": [],
                                "window": {"from": "gestern", "to": "morgen"}}),
                    encoding="utf-8")
    assert bot.load_state(pfad).exists is False


def test_load_state_ueberspringt_einzelne_kaputte_stunden(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(uid=1), lesson(uid=2, start="08:30")], FENSTER, pfad)
    daten = json.loads(pfad.read_text(encoding="utf-8"))
    daten["lessons"].append({"kein": "gueltiger eintrag"})
    pfad.write_text(json.dumps(daten), encoding="utf-8")
    assert len(bot.load_state(pfad).lessons) == 2


def test_load_state_keine_einzige_stunde_lesbar_wie_erstlauf(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": bot.SCHEMA,
                                "window": {"from": "2026-09-14", "to": "2026-09-21"},
                                "lessons": [{"muell": 1}, {"muell": 2}]}),
                    encoding="utf-8")
    assert bot.load_state(pfad).exists is False


def test_load_state_leerer_plan_bleibt_gueltig(tmp_path):
    """Leer ist nicht kaputt -- ein leerer Ferienplan ist ein echter Stand."""
    pfad = tmp_path / "state.json"
    bot.save_state([], FENSTER, pfad)
    assert bot.load_state(pfad).exists is True


SCHLUESSEL = "123456:AAH-test-token-zum-verschluesseln"


def test_save_state_verschluesselt_verraet_nichts(tmp_path):
    """SICHERHEITSNETZ: state.json liegt im oeffentlichen Repo. Mit
    Schluessel darf darin nichts vom Stundenplan lesbar sein -- weder Fach
    noch Raum, Infotext oder Datum.

    Mutationstest: in _zustand_schreiben "if schluessel:" durch "if False:"
    ersetzen -> dieser Test muss rot werden.
    """
    pfad = tmp_path / "state.json"
    stunden = [lesson(subjects=("Mathe",), rooms=("R101",), note="Klausur", uid=7)]
    assert bot.save_state(stunden, FENSTER, pfad, schluessel=SCHLUESSEL)
    roh = pfad.read_text(encoding="utf-8")
    for verraeterisch in ("Mathe", "R101", "Klausur", MO, "lessons"):
        assert verraeterisch not in roh
    huelle = json.loads(roh)
    assert huelle["schema"] == bot.SCHEMA and huelle["saved_at"]
    zustand = bot.load_state(pfad, SCHLUESSEL)
    assert zustand.exists and list(zustand.lessons) == stunden
    assert zustand.window == FENSTER


def test_save_state_verschluesselt_schreibt_unveraendertes_nicht_neu(tmp_path):
    """SICHERHEITSNETZ: Derselbe Inhalt ergibt verschluesselt jedes Mal
    einen anderen Block. Verglichen wird deshalb der entschluesselte
    Inhalt -- sonst entstuende alle fuenf Minuten ein Commit.

    Mutationstest: in save_state den alten Zustand ohne Schluessel lesen
    (_zustand_lesen(path, "")) -> dieser Test muss rot werden.
    """
    pfad = tmp_path / "state.json"
    assert bot.save_state([lesson()], FENSTER, pfad, schluessel=SCHLUESSEL)
    vorher = pfad.read_text(encoding="utf-8")
    assert bot.save_state([lesson()], FENSTER, pfad, schluessel=SCHLUESSEL) is False
    assert pfad.read_text(encoding="utf-8") == vorher
    assert bot.save_state([lesson(rooms=("R9",))], FENSTER, pfad,
                          schluessel=SCHLUESSEL) is True


def test_save_state_verschluesselt_einen_klartext_zustand_sofort(tmp_path):
    """Sonst bliebe der Plan offen im Repo, bis er sich zufaellig aendert."""
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(subjects=("Mathe",))], FENSTER, pfad)
    assert bot.load_state(pfad, SCHLUESSEL).exists     # Klartext bleibt lesbar
    assert bot.save_state([lesson(subjects=("Mathe",))], FENSTER, pfad,
                          schluessel=SCHLUESSEL) is True
    assert "Mathe" not in pfad.read_text(encoding="utf-8")


def test_save_state_ohne_schluessel_wieder_im_klartext(tmp_path):
    """UNTISBOT_STATE_KEY=aus nimmt die Verschluesselung zurueck."""
    pfad = tmp_path / "state.json"
    bot.save_state([lesson(subjects=("Mathe",))], FENSTER, pfad, schluessel=SCHLUESSEL)
    assert bot.save_state([lesson(subjects=("Mathe",))], FENSTER, pfad) is True
    assert "Mathe" in pfad.read_text(encoding="utf-8")


@pytest.mark.parametrize("schluessel,grund", [
    ("ein-anderer-schluessel", "passt nicht"), ("", "aus")])
def test_load_state_nicht_zu_oeffnen_ist_ein_erstlauf(tmp_path, caplog, schluessel,
                                                        grund):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad, schluessel=SCHLUESSEL)
    assert bot.load_state(pfad, schluessel).exists is False
    assert grund in caplog.text
    assert pfad.exists()                    # nicht beiseitegelegt


def test_load_state_kaputter_block_ist_ein_erstlauf(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text(json.dumps({"schema": bot.SCHEMA, "saved_at": "",
                                "verschluesselt": "kein-fernet-token"}))
    assert bot.load_state(pfad, SCHLUESSEL).exists is False


def test_check_mit_neuem_schluessel_meldet_nichts_und_laeuft_weiter(cfg, ablauf):
    """SICHERHEITSNETZ: Ein neuer Bot-Token aendert den Schluessel. Der
    alte Zustand laesst sich dann nicht mehr oeffnen -- das darf weder den
    Bot lahmlegen (eine Ausnahme hier toetete jeden weiteren Lauf) noch
    eine Meldungsflut ausloesen. Er merkt sich den Plan einfach neu.

    Mutationstest: in load_state das "except ZustandGesperrt" streichen
    -> dieser Test muss rot werden.
    """
    pfad = ablauf["pfad"]
    bot.save_state([lesson(rooms=("R1",))], FENSTER, pfad, schluessel=SCHLUESSEL)
    untis_liefert(ablauf, [lesson(rooms=("R2",))])
    neu = dataclasses.replace(cfg, state_key="neuer-token:xyz")
    ergebnis = bot.check_once(neu, state_path=pfad)
    assert ergebnis.status == bot.OK and "Erster Lauf" in ergebnis.message
    assert ablauf["gesendet"] == []
    assert bot.load_state(pfad, "neuer-token:xyz").lessons[0].rooms == ("R2",)


def test_check_reicht_den_schluessel_durch(cfg, ablauf):
    pfad = ablauf["pfad"]
    untis_liefert(ablauf, [lesson(subjects=("Mathe",))])
    mit = dataclasses.replace(cfg, state_key=SCHLUESSEL)
    bot.check_once(mit, state_path=pfad)
    assert "Mathe" not in pfad.read_text(encoding="utf-8")
    untis_liefert(ablauf, [lesson(subjects=("Mathe",), status=CANCELLED)])
    assert bot.check_once(mit, state_path=pfad).changes == 1


def test_save_state_behaelt_die_vorschau_notiz(tmp_path):
    """check_once weiss nichts von der Abendvorschau und darf ihre Notiz
    nicht loeschen -- sonst kaeme sie nach der Uebergabe doppelt."""
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad, vorschau="2026-09-14")
    assert bot.save_state([lesson()], FENSTER, pfad) is False
    assert bot.save_state([lesson(rooms=("R1",))], FENSTER, pfad) is True
    assert bot.load_state(pfad).vorschau == "2026-09-14"
    assert bot.save_state([lesson(rooms=("R1",))], FENSTER, pfad,
                          vorschau="2026-09-15") is True
    assert bot.load_state(pfad).vorschau == "2026-09-15"


def test_load_state_liest_pending(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad, pending="abc:2")
    assert bot.load_state(pfad).pending == "abc:2"


def test_state_ist_unveraenderlich():
    with pytest.raises(dataclasses.FrozenInstanceError):
        State(exists=True).exists = False


# ===========================================================================
#  Ablauf: check_once
# ===========================================================================

class FakeUntis:
    """Ersetzt die ganze WebUntis-Randschicht."""

    def __init__(self, lessons=(), periods=None, fehler=None, timegrid_fehler=False):
        self.lessons = list(lessons)
        self.periods = periods or {}
        self.fehler = fehler
        self.timegrid_fehler = timegrid_fehler
        self.abrufe = []
        self.ferienliste = ()

    def ferien(self):
        return self.ferienliste

    def __call__(self, _cfg):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def timetable(self, start, end):
        self.abrufe.append((start, end))
        if self.fehler:
            raise self.fehler
        return self.lessons

    def timegrid(self):
        # Wie das Original: faengt eigene Fehler ab und liefert {}.
        return {} if self.timegrid_fehler else self.periods


@pytest.fixture
def ablauf(monkeypatch, tmp_path):
    """Verkabelt check_once mit Attrappen und protokolliert, was passiert."""
    protokoll = {"gesendet": [], "committed": 0}

    monkeypatch.setattr(bot, "send",
                        lambda _cfg, text, **_k: protokoll["gesendet"].append(text))
    def fake_commit(*_a, **_k):
        protokoll["committed"] += 1
        return True

    monkeypatch.setattr(bot, "commit_state", fake_commit)
    # Die Uhr liegt im Protokoll statt in der Lambda, damit ein Test sie
    # weiterstellen kann. Erst dann rollt das Abruffenster wie im Betrieb --
    # ohne das gilt in jedem Test overlap(win, previous.window) == win, und
    # die ganze Fensterverdrahtung bleibt ungeprueft.
    protokoll["jetzt"] = dt.datetime(2026, 9, 14, 8, 0)
    monkeypatch.setattr(bot, "now_local", lambda _tz: protokoll["jetzt"])
    protokoll["pfad"] = tmp_path / "state.json"
    protokoll["monkeypatch"] = monkeypatch
    return protokoll


def untis_liefert(ablauf, lessons=(), periods=None, fehler=None):
    ablauf["monkeypatch"].setattr(bot, "Untis", FakeUntis(lessons, periods, fehler))


def am_tag(ablauf, jahr, monat, tag):
    """Stellt die Uhr des Ablaufs auf 8 Uhr des genannten Tages."""
    ablauf["jetzt"] = dt.datetime(jahr, monat, tag, 8, 0)


def test_check_erstlauf_sendet_nichts(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1)])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.OK
    assert ablauf["gesendet"] == []
    assert "Erster Lauf" in ergebnis.message


def test_check_erstlauf_merkt_sich_den_stand(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1)])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert bot.load_state(ablauf["pfad"]).exists is True


def test_check_ohne_aenderungen_sendet_nichts(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1)])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ablauf["gesendet"] == []
    assert "Keine Aenderungen" in ergebnis.message


def test_check_meldet_aenderung(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.changes == 1
    assert len(ablauf["gesendet"]) == 1
    assert "Raumwechsel" in ablauf["gesendet"][0]


def test_check_meldet_dieselbe_aenderung_nie_zweimal(cfg, ablauf):
    """SICHERHEITSNETZ: Nach dem Versand wird der neue Stand gespeichert.
    Mutationstest: das save_state() nach send() in check_once entfernen ->
    dieser Test muss rot werden."""
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert len(ablauf["gesendet"]) == 1


def test_check_speichert_erst_nach_erfolgreichem_versand(cfg, ablauf):
    """Geht der Versand schief, muss die Aenderung beim naechsten Durchlauf
    erneut versucht werden statt verloren zu sein."""
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])

    def versand_faellt_aus(*_a, **_k):
        raise TelegramError("Netz weg")

    ablauf["monkeypatch"].setattr(bot, "send", versand_faellt_aus)
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.FAILED

    # Zweiter Anlauf, diesmal klappt es -- die Meldung ist nicht verloren.
    ablauf["monkeypatch"].setattr(
        bot, "send", lambda _cfg, text, **_k: ablauf["gesendet"].append(text))
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.changes == 1


def test_check_dauerhafter_telegram_fehler_ist_fatal(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])

    def abgelehnt(*_a, **_k):
        raise TelegramConfigError("Token falsch")

    ablauf["monkeypatch"].setattr(bot, "send", abgelehnt)
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.FAILED and ergebnis.fatal is True


def test_check_nutzt_das_stundenraster_fuer_doppelstunden(cfg, ablauf):
    alt = [lesson(uid=1, start="07:40", end="08:25", rooms=("R1",)),
           lesson(uid=2, start="08:30", end="09:15", rooms=("R1",))]
    neu = [dataclasses.replace(stunde, rooms=("R2",)) for stunde in alt]
    untis_liefert(ablauf, alt, periods=RASTER)
    bot.check_once(cfg, state_path=ablauf["pfad"])
    untis_liefert(ablauf, neu, periods=RASTER)
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert "1./2. Stunde" in ablauf["gesendet"][0]


def test_check_ohne_raster_zwei_zeilen(cfg, ablauf):
    alt = [lesson(uid=1, start="07:40", rooms=("R1",)),
           lesson(uid=2, start="08:30", rooms=("R1",))]
    neu = [dataclasses.replace(stunde, rooms=("R2",)) for stunde in alt]
    untis_liefert(ablauf, alt)
    bot.check_once(cfg, state_path=ablauf["pfad"])
    untis_liefert(ablauf, neu)
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ablauf["gesendet"][0].count("Raumwechsel") == 2


def test_check_dry_run_sendet_und_speichert_nichts(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    ergebnis = bot.check_once(cfg, dry_run=True, state_path=ablauf["pfad"])
    assert ablauf["gesendet"] == []
    assert "Raumwechsel" in ergebnis.message
    # Der gespeicherte Stand ist unveraendert -- der naechste echte Lauf
    # meldet die Aenderung noch.
    assert bot.load_state(ablauf["pfad"]).lessons[0].rooms == ("R1",)


def test_check_ferien_ist_kein_fehler(cfg, ablauf):
    untis_liefert(ablauf, fehler=bot.NothingToDo("Ferien"))
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.IDLE and ablauf["gesendet"] == []


def test_check_authfehler_ist_fatal(cfg, ablauf):
    untis_liefert(ablauf, fehler=bot.AuthError("Passwort falsch"))
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.FAILED and ergebnis.fatal is True


def test_check_untisfehler_ist_nicht_fatal(cfg, ablauf):
    untis_liefert(ablauf, fehler=bot.UntisError("Server weg"))
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.FAILED and ergebnis.fatal is False


def test_check_unplausible_lage_wird_erst_gemerkt(cfg, ablauf):
    viele = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    untis_liefert(ablauf, viele)
    bot.check_once(cfg, state_path=ablauf["pfad"])

    untis_liefert(ablauf, viele[:1])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.status == bot.IDLE
    assert ablauf["gesendet"] == []
    assert bot.load_state(ablauf["pfad"]).pending != ""


def test_check_unplausible_lage_wird_beim_zweiten_mal_bestaetigt(cfg, ablauf):
    viele = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    untis_liefert(ablauf, viele)
    bot.check_once(cfg, state_path=ablauf["pfad"])

    untis_liefert(ablauf, viele[:1])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert len(ablauf["gesendet"]) == 1
    assert "großflächig" in ablauf["gesendet"][0]


def test_check_schwankende_lage_wird_nach_pending_limit_akzeptiert(cfg, ablauf):
    """Sonst koennte der Bot bei schwankenden Teilantworten unbegrenzt
    still bleiben, ohne dass es jemand bemerkt."""
    viele = [lesson(uid=i, start=f"{7+i:02d}:40") for i in range(10)]
    untis_liefert(ablauf, viele)
    bot.check_once(cfg, state_path=ablauf["pfad"])

    for runde in range(bot.PENDING_LIMIT):
        # Jedes Mal eine andere Teilmenge -- der Fingerabdruck wechselt.
        untis_liefert(ablauf, [*viele[:1], lesson(uid=90 + runde, start="20:00")])
        bot.check_once(cfg, state_path=ablauf["pfad"])

    assert len(ablauf["gesendet"]) == 1


def test_check_fenster_komplett_verschoben(cfg, ablauf):
    """Muss VOR der Plausibilitaetspruefung greifen, sonst zaehlt die alle
    gespeicherten Stunden als verschwunden."""
    pfad = ablauf["pfad"]
    bot.save_state([lesson(uid=1, date="2025-01-10")],
                   (dt.date(2025, 1, 6), dt.date(2025, 1, 13)), pfad)
    untis_liefert(ablauf, [lesson(uid=2, date=MO)])
    ergebnis = bot.check_once(cfg, state_path=pfad)
    assert ergebnis.status == bot.OK
    assert "neu grundiert" in ergebnis.message
    assert ablauf["gesendet"] == []


def test_check_meldet_neu_ins_fenster_gerollte_stunden_nicht(cfg, ablauf):
    """Das Abruffenster rollt taeglich weiter. Was heute neu hineinrutscht,
    war gestern nicht im Blick -- diese Stunden sind nicht "hinzugekommen",
    sie wurden nur noch nie betrachtet. Bricht die Verdrahtung, meldet der
    Bot jeden Morgen einen kompletten Schultag als "➕ neuer Termin".

    Gespeichertes Fenster 07.-14.09., heute der 14.09., neues Fenster
    14.-21.09. -- die Ueberlappung ist genau ein Tag.

    Mutationstest: in check_once diff(..., compare_win) zu diff(..., win)
    -> dieser Test muss rot werden.
    """
    am_tag(ablauf, 2026, 9, 7)
    untis_liefert(ablauf, [lesson(uid=1, date="2026-09-07"),
                           lesson(uid=2, date="2026-09-14")])
    bot.check_once(cfg, state_path=ablauf["pfad"])

    am_tag(ablauf, 2026, 9, 14)
    untis_liefert(ablauf, [lesson(uid=2, date="2026-09-14"),
                           lesson(uid=3, date="2026-09-21")])
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])

    assert ablauf["gesendet"] == []
    assert "Keine Aenderungen" in ergebnis.message


def test_check_plausibilitaet_misst_nur_die_ueberlappung(cfg, ablauf):
    """Der zweite Fehlermodus derselben Verdrahtung: Zaehlt die Bremse auch
    die aus dem Fenster gerollten Stunden als verschwunden, schlaegt sie
    jeden Tag an -- und der Bot meldet dauerhaft nichts mehr.

    Mutationstest: in check_once check_plausible(..., compare_win) zu
    check_plausible(..., None) -> dieser Test muss rot werden.
    """
    alte_woche = [lesson(uid=i + 1, date=f"2026-09-{i + 7:02d}") for i in range(8)]
    am_tag(ablauf, 2026, 9, 7)
    untis_liefert(ablauf, alte_woche)
    bot.check_once(cfg, state_path=ablauf["pfad"])

    # Der 14.09. ist der einzige Tag, den beide Fenster abdecken -- und er
    # steht unveraendert in beiden Abrufen.
    neue_woche = [alte_woche[-1],
                  *[lesson(uid=20 + i, date=f"2026-09-{i + 15:02d}")
                    for i in range(7)]]
    am_tag(ablauf, 2026, 9, 14)
    untis_liefert(ablauf, neue_woche)
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])

    assert ergebnis.status == bot.OK
    assert "Keine Aenderungen" in ergebnis.message


def test_check_sichert_zustand_nach_jedem_lauf(cfg, ablauf):
    untis_liefert(ablauf, [lesson(uid=1)])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ablauf["committed"] == 2


def test_check_sichert_zustand_auch_nach_dem_melden(cfg, ablauf):
    """SICHERHEITSNETZ: Der Melde-Pfad ist der, an dem die Zusicherung "nie
    dieselbe Aenderung zweimal melden" haengt -- und der einzige, in dem
    Speichern allein nicht genuegt. Ohne Push holt der naechste
    Actions-Job einen Checkout mit der ALTEN state.json und meldet dieselbe
    Aenderung erneut. Der Test daneben deckt nur Erstlauf und "keine
    Aenderungen" ab.

    Mutationstest: das commit_state() NACH send() in check_once entfernen
    -> dieser Test muss rot werden.
    """
    untis_liefert(ablauf, [lesson(uid=1, rooms=("R1",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])
    vorher = ablauf["committed"]

    untis_liefert(ablauf, [lesson(uid=1, rooms=("R2",))])
    bot.check_once(cfg, state_path=ablauf["pfad"])

    assert len(ablauf["gesendet"]) == 1
    assert ablauf["committed"] == vorher + 1


# ===========================================================================
#  Zustand sichern (git)
# ===========================================================================

def test_commit_state_wirft_nie(monkeypatch, tmp_path):
    """SICHERHEITSNETZ: Ein git-Problem darf niemals einen Lauf beenden, in
    dem die Nachricht bereits raus ist. Mutationstest: das try/except in
    commit_state entfernen -> dieser Test muss rot werden."""
    def explodiert(_path):
        raise RuntimeError("git ist kaputt")

    monkeypatch.setattr(bot, "_commit_state", explodiert)
    assert bot.commit_state(tmp_path / "state.json") is False


def test_commit_state_ohne_git_verzeichnis(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)
    assert bot.commit_state(tmp_path / "state.json") is False


def test_commit_state_reicht_erfolg_durch(monkeypatch, tmp_path):
    monkeypatch.setattr(bot, "_commit_state", lambda _p: True)
    assert bot.commit_state(tmp_path / "state.json") is True


class FakeGit:
    """Protokolliert git-Aufrufe und antwortet nach Drehbuch."""

    def __init__(self, drehbuch=None):
        self.aufrufe = []
        self.drehbuch = drehbuch or {}

    def __call__(self, *args):
        self.aufrufe.append(args)
        rc, out = self.drehbuch.get(args[0], (0, ""))
        if callable(out):
            out = out(self.aufrufe)
        return bot.subprocess.CompletedProcess(args, rc, stdout=out, stderr="")

    def hat(self, befehl):
        return [a for a in self.aufrufe if a[0] == befehl]


@pytest.fixture
def git_repo(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(bot, "BASE_DIR", tmp_path)
    pfad = tmp_path / "state.json"
    pfad.write_text("{}", encoding="utf-8")
    return pfad


def test_commit_state_committet_und_pusht(monkeypatch, git_repo):
    fake = FakeGit({"diff": (1, ""), "log": (0, "abc Aenderung")})
    monkeypatch.setattr(bot, "git", fake)
    assert bot._commit_state(git_repo) is True
    assert fake.hat("commit") and fake.hat("push")


def test_commit_state_nutzt_add_f(monkeypatch, git_repo):
    """state.json steht bewusst nicht unter normaler Versionierung --
    in der Cloud ist das Mitcommitten aber genau der Sinn."""
    fake = FakeGit({"diff": (1, ""), "log": (0, "abc")})
    monkeypatch.setattr(bot, "git", fake)
    bot._commit_state(git_repo)
    assert fake.hat("add")[0] == ("add", "-f", str(git_repo))


def test_commit_state_committet_den_uebergebenen_pfad(monkeypatch, git_repo):
    """git laeuft mit cwd=BASE_DIR. Ein blosser Dateiname bezoege sich
    deshalb immer auf BASE_DIR/state.json -- auch wenn geprueft wurde, ob
    eine ganz andere Datei existiert."""
    anderer = git_repo.parent / "anderswo.json"
    anderer.write_text("{}", encoding="utf-8")
    fake = FakeGit({"diff": (1, ""), "log": (0, "abc")})
    monkeypatch.setattr(bot, "git", fake)
    bot._commit_state(anderer)
    assert fake.hat("add")[0] == ("add", "-f", str(anderer))


def test_commit_state_ohne_aenderung_kein_commit(monkeypatch, git_repo):
    fake = FakeGit({"diff": (0, ""), "log": (0, "")})
    monkeypatch.setattr(bot, "git", fake)
    assert bot._commit_state(git_repo) is False
    assert not fake.hat("commit")


def test_commit_state_holt_frueher_gescheiterten_push_nach(monkeypatch, git_repo):
    """Sonst kaeme eine bereits gesendete Meldung beim naechsten Job ein
    zweites Mal."""
    fake = FakeGit({"diff": (0, ""), "log": (0, "abc alter Commit")})
    monkeypatch.setattr(bot, "git", fake)
    assert bot._commit_state(git_repo) is True
    assert not fake.hat("commit") and fake.hat("push")


def test_commit_state_zieht_bei_push_fehler_nach(monkeypatch, git_repo):
    versuche = []

    def fake(*args):
        if args[0] == "push":
            versuche.append(1)
            rc = 1 if len(versuche) == 1 else 0
            return bot.subprocess.CompletedProcess(args, rc, stdout="", stderr="")
        if args[0] == "diff":
            return bot.subprocess.CompletedProcess(args, 1, stdout="", stderr="")
        if args[0] == "log":
            return bot.subprocess.CompletedProcess(args, 0, stdout="abc", stderr="")
        return bot.subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(bot, "git", fake)
    assert bot._commit_state(git_repo) is True
    assert len(versuche) == 2


def test_commit_state_bricht_steckengebliebenen_rebase_ab(monkeypatch, git_repo):
    """Sonst schlaegt jeder weitere Lauf fehl und state.json enthaelt
    Konfliktmarker."""
    fake = FakeGit({"diff": (1, ""), "log": (0, "abc"), "push": (1, ""),
                    "pull": (1, "")})
    monkeypatch.setattr(bot, "git", fake)
    assert bot._commit_state(git_repo) is False
    assert fake.hat("rebase") and fake.hat("merge")


# ===========================================================================
#  Ablauf: watch
# ===========================================================================

class Uhr:
    """Stellbare Uhr -- die Tests duerfen keine echte Zeit verbrauchen."""

    def __init__(self):
        self.jetzt = 0.0

    def __call__(self):
        return self.jetzt

    def schlafe(self, sekunden):
        self.jetzt += sekunden


def watch_mit(monkeypatch, cfg, ergebnisse, minutes=55, interval=300):
    uhr = Uhr()
    folge = list(ergebnisse)
    laeufe = []

    def fake_check(_cfg):
        laeufe.append(1)
        ergebnis = folge.pop(0) if folge else bot.Result(bot.OK)
        uhr.jetzt += 3   # ein Durchlauf dauert rund drei Sekunden
        return ergebnis

    monkeypatch.setattr(bot, "check_once", fake_check)
    code = bot.watch(cfg, minutes, interval, sleeper=uhr.schlafe, clock=uhr)
    return code, len(laeufe)


@pytest.mark.parametrize("wochentag,stunde,schulzeit", [
    (0, 6, True), (0, 12, True), (0, 18, True),      # Montag, Schulzeit
    (0, 5, False), (0, 19, False), (0, 23, False),   # Montag, Randzeiten
    (4, 8, True),                                     # Freitag
    (5, 8, False), (6, 8, False),                     # Samstag, Sonntag
])
def test_is_school_time(wochentag, stunde, schulzeit):
    # 2026-09-14 ist ein Montag, also Wochentag 0.
    tag = dt.date(2026, 9, 14) + dt.timedelta(days=wochentag)
    jetzt = dt.datetime.combine(tag, dt.time(stunde, 0))
    assert bot.is_school_time(jetzt) is schulzeit


def test_interval_for_in_der_schulzeit():
    montag_mittag = dt.datetime(2026, 9, 14, 12, 0)
    assert bot.interval_for(montag_mittag, busy=300, idle=1800) == 300


def test_interval_for_nachts():
    montag_nachts = dt.datetime(2026, 9, 15, 3, 0)
    assert bot.interval_for(montag_nachts, busy=300, idle=1800) == 1800


def test_interval_for_am_wochenende():
    samstag_mittag = dt.datetime(2026, 9, 19, 12, 0)
    assert bot.interval_for(samstag_mittag, busy=300, idle=1800) == 1800


def test_watch_ohne_night_interval_taktet_konstant(cfg, monkeypatch):
    """Rueckwaertskompatibel: ohne den Wert aendert sich nichts."""
    uhr = Uhr()
    gewartet = []
    monkeypatch.setattr(bot, "check_once", lambda _c: bot.Result(bot.OK))

    def schlafe(s):
        gewartet.append(s)
        uhr.jetzt += s

    bot.watch(cfg, 30, 300, sleeper=schlafe, clock=uhr)
    assert gewartet and all(w == 300 for w in gewartet)


def test_watch_nutzt_kurzen_takt_in_der_schulzeit(cfg, monkeypatch):
    uhr = Uhr()
    gewartet = []
    monkeypatch.setattr(bot, "check_once", lambda _c: bot.Result(bot.OK))
    monkeypatch.setattr(bot, "now_local",
                        lambda _tz: dt.datetime(2026, 9, 14, 10, 0))

    def schlafe(s):
        gewartet.append(s)
        uhr.jetzt += s

    bot.watch(cfg, 30, 300, 1800, sleeper=schlafe, clock=uhr)
    assert gewartet and all(w == 300 for w in gewartet)


def test_watch_nutzt_langen_takt_nachts(cfg, monkeypatch):
    """Nachts jede Stunde zwoelfmal anzumelden waere sinnlose Last."""
    uhr = Uhr()
    gewartet = []
    monkeypatch.setattr(bot, "check_once", lambda _c: bot.Result(bot.OK))
    monkeypatch.setattr(bot, "now_local",
                        lambda _tz: dt.datetime(2026, 9, 15, 3, 0))

    def schlafe(s):
        gewartet.append(s)
        uhr.jetzt += s

    bot.watch(cfg, 120, 300, 1800, sleeper=schlafe, clock=uhr)
    assert gewartet and all(w == 1800 for w in gewartet)


def test_watch_zaehlt_im_nachttakt_weniger_durchlaeufe(cfg, monkeypatch):
    """Derselbe Zeitraum, ein Sechstel der Anmeldungen."""
    def laeufe(jetzt):
        uhr = Uhr()
        zaehler = []
        monkeypatch.setattr(bot, "check_once",
                            lambda _c: zaehler.append(1) or bot.Result(bot.OK))
        monkeypatch.setattr(bot, "now_local", lambda _tz: jetzt)
        bot.watch(cfg, 180, 300, 1800, sleeper=uhr.schlafe, clock=uhr)
        return len(zaehler)

    # 180 Minuten = 10800 s. Geprueft wird vor dem ersten Warten, deshalb
    # jeweils ein Durchlauf mehr als 10800/Takt.
    schulzeit = laeufe(dt.datetime(2026, 9, 14, 10, 0))
    nachts = laeufe(dt.datetime(2026, 9, 15, 3, 0))
    assert (schulzeit, nachts) == (37, 7)


def test_watch_wechselt_den_takt_mitten_im_lauf(cfg, monkeypatch):
    """Ein Lauf dauert 5,5 Stunden und ueberspannt damit die Grenze
    zwischen Schul- und Nachtzeit. Der Takt muss mitwandern, nicht beim
    Wert vom Start kleben bleiben."""
    uhr = Uhr()
    gewartet = []
    # Wanduhr laeuft mit der Testuhr mit, Start 18:30 Uhr an einem Montag.
    start = dt.datetime(2026, 9, 14, 18, 30)
    monkeypatch.setattr(bot, "check_once", lambda _c: bot.Result(bot.OK))
    monkeypatch.setattr(bot, "now_local",
                        lambda _tz: start + dt.timedelta(seconds=uhr.jetzt))

    def schlafe(s):
        gewartet.append(s)
        uhr.jetzt += s

    bot.watch(cfg, 120, 300, 1800, sleeper=schlafe, clock=uhr)

    # Bis 19:00 Uhr der kurze Takt, danach der lange.
    assert gewartet[0] == 300
    assert gewartet[-1] == 1800
    assert set(gewartet) == {300, 1800}


def test_watch_taktet_selbst(cfg, monkeypatch):
    """Der Grund fuer die Schleife: GitHubs Zeitplaner haelt 5 Minuten nicht
    ein. 55 Minuten / 5 Minuten ergeben elf Durchlaeufe."""
    code, laeufe = watch_mit(monkeypatch, cfg, [])
    assert code == 0 and laeufe == 11


def test_watch_kurzer_lauf(cfg, monkeypatch):
    code, laeufe = watch_mit(monkeypatch, cfg, [], minutes=10)
    assert code == 0 and laeufe == 2


def test_watch_mindestens_ein_durchlauf(cfg, monkeypatch):
    code, laeufe = watch_mit(monkeypatch, cfg, [], minutes=0)
    assert code == 0 and laeufe == 1


def test_watch_bricht_bei_fatalem_fehler_ab(cfg, monkeypatch):
    code, laeufe = watch_mit(monkeypatch, cfg,
                             [bot.Result(bot.FAILED, message="Token weg", fatal=True)])
    assert code == 1 and laeufe == 1


def test_failure_interval_ohne_fehler_unveraendert():
    assert bot.failure_interval(300, 0) == 300


def test_failure_interval_verdoppelt_je_fehlschlag():
    assert [bot.failure_interval(300, f) for f in (1, 2)] == [600, 900]


def test_failure_interval_ist_gedeckelt():
    assert bot.failure_interval(300, 20) == bot.FAILURE_INTERVAL_MAX


def test_failure_interval_wird_nie_kuerzer_als_der_takt():
    """Sonst beschleunigte ein von Hand gesetztes langes --interval
    ausgerechnet dann, wenn es klemmt."""
    assert bot.failure_interval(1800, 3) == 1800


def test_watch_haelt_drei_fehlschlaege_aus(cfg, monkeypatch):
    """Frueher war hier Schluss. Drei Stoerungen kosteten den ganzen Platz
    in der Laufkette -- und den holt erst die naechste tatsaechliche
    Cron-Ausloesung zurueck."""
    folge = [bot.Result(bot.FAILED, message="weg")] * 3 + [bot.Result(bot.OK)]
    code, laeufe = watch_mit(monkeypatch, cfg, folge, minutes=120)
    assert code == 0 and laeufe > 3


def test_watch_gibt_bei_einer_stoerung_nicht_auf(cfg, monkeypatch):
    """SICHERHEITSNETZ: Am 21.12. war WebUntis von GitHub aus zwei Stunden
    nicht zu erreichen. Der Lauf gab nach sechs Fehlschlaegen mit Exit 1
    auf, ohne Nachfolger -- die Kette stand, bis der Zeitplaner einsprang.
    Ein Lauf in einer Stoerung probiert jetzt bis zu seinem Ende weiter;
    gemeldet wird sie vom Stoerungsmelder, nicht vom Abbruch.

    Mutationstest: in watch nach FAILURE_LIMIT Fehlschlaegen wieder mit
    return 1 aussteigen -> dieser Test muss rot werden.
    """
    fehler = [bot.Result(bot.FAILED, message="weg")] * 100
    code, laeufe = watch_mit(monkeypatch, cfg, fehler, minutes=330)
    assert code == 0 and laeufe > 2 * bot.FAILURE_LIMIT


def test_watch_meldet_dem_melder_jeden_durchlauf(cfg, monkeypatch):
    folge = [bot.Result(bot.FAILED, message="weg"), bot.Result(bot.OK),
             bot.Result(bot.IDLE)]
    monkeypatch.setattr(bot, "check_once", lambda _c: folge.pop(0))
    melder = MelderAttrappe(cfg)
    uhr = Uhr()
    bot.watch(cfg, 19, 300, sleeper=uhr.schlafe, clock=uhr, melder=melder)
    assert melder.protokoll == [("fehlschlag", "weg"), ("erfolg",), ("erfolg",)]


def test_watch_fataler_fehler_beendet_trotzdem(cfg, monkeypatch):
    """Was ein Mensch beheben muss (Passwort, Token), endet weiter mit
    Exit 1 -- daran haengt "Stoerung melden" im Workflow."""
    folge = [bot.Result(bot.OK), bot.Result(bot.FAILED, message="Passwort", fatal=True)]
    code, laeufe = watch_mit(monkeypatch, cfg, folge, minutes=330)
    assert code == 1 and laeufe == 2


def test_watch_streckt_den_takt_nach_fehlschlaegen(cfg, monkeypatch):
    uhr = Uhr()
    gewartet = []

    def fake_check(_cfg):
        uhr.jetzt += 3
        return bot.Result(bot.FAILED, message="weg")

    def schlafe(sekunden):
        gewartet.append(sekunden)
        uhr.jetzt += sekunden

    monkeypatch.setattr(bot, "check_once", fake_check)
    bot.watch(cfg, 120, 300, sleeper=schlafe, clock=uhr)
    assert [round(s) for s in gewartet[:2]] == [597, 897]


def test_watch_einzelne_fehler_sind_kein_abbruch(cfg, monkeypatch):
    folge = [bot.Result(bot.FAILED, message="weg"), bot.Result(bot.OK),
             bot.Result(bot.FAILED, message="weg"), bot.Result(bot.OK)]
    code, laeufe = watch_mit(monkeypatch, cfg, folge)
    # Weniger als die elf eines stoerungsfreien Laufs: Die beiden
    # Fehlschlaege strecken den Takt jeweils einmal.
    assert code == 0 and laeufe == 9


def test_watch_zaehler_wird_bei_erfolg_zurueckgesetzt(cfg, monkeypatch):
    folge = [bot.Result(bot.FAILED, message="weg")] * 2 + [bot.Result(bot.OK)] \
            + [bot.Result(bot.FAILED, message="weg")] * 2
    code, _laeufe = watch_mit(monkeypatch, cfg, folge)
    assert code == 0


def test_watch_idle_gilt_nicht_als_fehler(cfg, monkeypatch):
    code, laeufe = watch_mit(monkeypatch, cfg, [bot.Result(bot.IDLE)] * 11)
    assert code == 0 and laeufe == 11


def test_watch_faengt_unerwartete_ausnahme(cfg, monkeypatch):
    """Ohne dieses Netz beendete jede uebersehene Ausnahme den Job -- und
    bis zum naechsten Start vergingen bis zu 30 Minuten ohne Pruefung."""
    uhr = Uhr()
    laeufe = []

    def fake_check(_cfg):
        laeufe.append(1)
        uhr.jetzt += 3
        if len(laeufe) == 1:
            raise ZeroDivisionError("uebersehen")
        return bot.Result(bot.OK)

    monkeypatch.setattr(bot, "check_once", fake_check)
    code = bot.watch(cfg, 55, 300, sleeper=uhr.schlafe, clock=uhr)
    # Zehn statt elf Durchlaeufe: Der eine Fehlschlag streckt den Takt einmal.
    assert code == 0 and len(laeufe) == 10


def test_watch_zieht_eigene_laufzeit_vom_takt_ab(cfg, monkeypatch):
    """Sonst driftet der Takt weg."""
    uhr = Uhr()
    gewartet = []

    def fake_check(_cfg):
        uhr.jetzt += 20   # ein besonders zaeher Durchlauf
        return bot.Result(bot.OK)

    def schlafe(sekunden):
        gewartet.append(sekunden)
        uhr.jetzt += sekunden

    monkeypatch.setattr(bot, "check_once", fake_check)
    bot.watch(cfg, 10, 300, sleeper=schlafe, clock=uhr)
    assert gewartet and all(w == 280 for w in gewartet)


def test_watch_wartet_nie_negativ(cfg, monkeypatch):
    uhr = Uhr()
    gewartet = []

    def fake_check(_cfg):
        uhr.jetzt += 600   # laenger als der Takt
        return bot.Result(bot.OK)

    def schlafe(sekunden):
        gewartet.append(sekunden)
        uhr.jetzt += sekunden

    monkeypatch.setattr(bot, "check_once", fake_check)
    bot.watch(cfg, 60, 300, sleeper=schlafe, clock=uhr)
    assert all(w >= 0 for w in gewartet)


# ===========================================================================
#  Lebenszeichen
# ===========================================================================

#: Wie eine echte healthchecks.io-Adresse: Die UUID darin ist das Geheimnis.
PING = "https://hc-ping.com/0f5e7d2a-geheim-1234"


class PingAttrappe:
    """Ersetzt requests.get und merkt sich jeden Aufruf."""

    def __init__(self, antwort):
        self.antwort = antwort
        self.aufrufe = []

    def __call__(self, url, timeout=None, headers=None):
        self.aufrufe.append({"url": url, "timeout": timeout, "headers": headers})
        if isinstance(self.antwort, Exception):
            raise self.antwort
        return type("Antwort", (), {"status_code": self.antwort})()


def test_lebenszeichen_ohne_adresse_tut_nichts(monkeypatch):
    ping = PingAttrappe(200)
    monkeypatch.setattr(bot.requests, "get", ping)
    assert bot.lebenszeichen("") is False
    assert ping.aufrufe == []


def test_lebenszeichen_wird_angenommen(monkeypatch):
    ping = PingAttrappe(200)
    monkeypatch.setattr(bot.requests, "get", ping)
    assert bot.lebenszeichen(PING) is True
    (aufruf,) = ping.aufrufe
    assert aufruf["url"] == PING
    assert aufruf["timeout"] == bot.LEBENSZEICHEN_TIMEOUT
    assert aufruf["headers"]["User-Agent"] == bot.USER_AGENT


def test_lebenszeichen_abgelehnt(monkeypatch, caplog):
    monkeypatch.setattr(bot.requests, "get", PingAttrappe(404))
    assert bot.lebenszeichen(PING) is False
    assert "HTTP 404" in caplog.text


def test_lebenszeichen_verraet_die_adresse_nicht(monkeypatch, caplog):
    """SICHERHEITSNETZ: Wer die Adresse kennt, kann das Signal faelschen --
    und der Aufpasser bliebe ruhig, waehrend der Bot steht. requests nennt
    die vollstaendige URL in jeder Fehlermeldung.

    Mutationstest: in lebenszeichen exc statt type(exc).__name__ loggen
    -> dieser Test muss rot werden.
    """
    fehler = bot.requests.exceptions.ConnectionError(
        f"HTTPSConnectionPool(host='hc-ping.com', port=443): Max retries "
        f"exceeded with url: {PING}")
    monkeypatch.setattr(bot.requests, "get", PingAttrappe(fehler))
    assert bot.lebenszeichen(PING) is False
    assert "ConnectionError" in caplog.text
    assert "0f5e7d2a" not in caplog.text


def test_watch_sendet_lebenszeichen_nur_nach_gelungenem_durchlauf(cfg,
                                                                 monkeypatch):
    """SICHERHEITSNETZ: Ein Lebenszeichen nach einem Fehlschlag hielte den
    Aufpasser ruhig, waehrend der Bot seit Stunden nichts sieht. IDLE zaehlt
    dagegen als gelungen: Ferien sind kein Ausfall.

    Mutationstest: in watch die Bedingung vor lebenszeichen() streichen
    -> dieser Test muss rot werden.
    """
    pings = []
    monkeypatch.setattr(bot, "lebenszeichen", lambda url: pings.append(url) or True)
    folge = [bot.Result(bot.OK), bot.Result(bot.FAILED, message="weg"),
             bot.Result(bot.IDLE), bot.Result(bot.FAILED, message="weg")]
    code, laeufe = watch_mit(monkeypatch, dataclasses.replace(cfg, ping_url=PING),
                             folge, minutes=120)
    assert code == 0
    assert pings == [PING] * (laeufe - 2)


def test_watch_ueberlebt_ein_kaputtes_lebenszeichen(cfg, monkeypatch):
    """SICHERHEITSNETZ: watch() faengt nur Fehler aus check_once ab. Wuerfe
    das Lebenszeichen, endete die ganze Ueberwachung -- wegen einer
    Nebensache, und ausgerechnet ohne Stoermeldung ueber die Ursache.

    Mutationstest: in lebenszeichen das try/except entfernen -> dieser Test
    muss rot werden.
    """
    fehler = bot.requests.exceptions.ConnectionError("weg")
    monkeypatch.setattr(bot.requests, "get", PingAttrappe(fehler))
    code, laeufe = watch_mit(monkeypatch, dataclasses.replace(cfg, ping_url=PING), [])
    assert code == 0 and laeufe == 11


# ===========================================================================
#  Ferienpause
# ===========================================================================

WEIHNACHTEN = bot.Ferien(dt.date(2026, 12, 24), dt.date(2027, 1, 6), "Weihnachtsferien")
FEIERTAG = bot.Ferien(dt.date(2027, 5, 6), dt.date(2027, 5, 6), "Himmelfahrt")


@pytest.mark.parametrize("tag,pause", [
    ("2026-12-23", False), ("2026-12-24", True), ("2027-01-02", True),
    ("2027-01-05", True),
    ("2027-01-06", False),         # letzter freier Tag: morgen ist Schule
    ("2027-01-07", False), ("2027-05-06", False)])
def test_ferienpause(tag, pause):
    grund = bot.ferienpause(dt.date.fromisoformat(tag), [WEIHNACHTEN, FEIERTAG])
    assert grund == ("Weihnachtsferien bis 06.01." if pause else "")


def test_ferienpause_zaehlt_ein_angehaengtes_wochenende_als_frei():
    bis_freitag = bot.Ferien(dt.date(2026, 10, 26), dt.date(2026, 10, 30), "Herbst")
    assert bot.ferienpause(dt.date(2026, 10, 30), [bis_freitag])
    assert not bot.ferienpause(dt.date(2026, 11, 1), [bis_freitag])   # Sonntag


def test_ferienpause_ohne_ferienliste():
    assert bot.ferienpause(dt.date(2026, 12, 28), [], leer=True)
    assert not bot.ferienpause(dt.date(2026, 12, 28), [])


def ferienlauf(monkeypatch, cfg, tag, ergebnis, minutes=330):
    """Ein watch-Lauf an diesem Tag. -> (Abfragen, Lebenszeichen, Vorschauen,
    Nachfolger, Laufbericht, Minuten)"""
    uhr = Uhr()
    z = {"abfragen": 0, "ping": 0, "vorschau": 0, "nachfolger": 0}
    start = dt.datetime.fromisoformat(tag)

    def zaehle(name, wert):
        z[name] += 1
        return wert() if callable(wert) else wert

    monkeypatch.setattr(bot, "now_local",
                        lambda _tz: start + dt.timedelta(seconds=uhr.jetzt))
    monkeypatch.setattr(bot, "check_once", lambda _c: zaehle("abfragen", ergebnis))
    monkeypatch.setattr(bot, "lebenszeichen", lambda _u: zaehle("ping", True))
    monkeypatch.setattr(bot, "abendvorschau", lambda _c, e: zaehle("vorschau", e))
    z["bericht"] = bot.Laufbericht()
    z["code"] = bot.watch(cfg, minutes, 300, 1800, sleeper=uhr.schlafe, clock=uhr,
                          anmelden=lambda: zaehle("nachfolger", "main"),
                          bericht=z["bericht"])
    z["minuten"] = uhr.jetzt / 60
    return z


def test_watch_haelt_in_den_ferien_die_kette_am_leben(cfg, monkeypatch):
    """SICHERHEITSNETZ: Die Pause spart Abfragen, sie haelt den Bot nicht
    an. Der Lauf dauert so lange wie sonst (ein kurzer reihte Lauf an Lauf),
    meldet seinen Nachfolger an und gibt weiter Lebenszeichen -- sonst
    schluege der Aufpasser in den Ferien Alarm.

    Mutationstest: in watch statt auszusetzen den Takt auf FERIEN_ABFRAGE
    strecken -> dieser Test muss rot werden.
    """
    z = ferienlauf(monkeypatch, cfg, "2026-12-28T08:00",
                   bot.Result(bot.OK, ferien=(WEIHNACHTEN,)))
    assert z["code"] == 0 and z["abfragen"] == 1 and z["vorschau"] == 1
    assert z["minuten"] > 300 and z["nachfolger"] == 1 and z["ping"] > 30
    assert z["bericht"].pause == "Weihnachtsferien bis 06.01."
    assert z["bericht"].durchlaeufe == 1
    assert z["bericht"].letzte == dt.datetime(2026, 12, 28, 8, 0)


def test_watch_wacht_am_letzten_ferientag_von_selbst_auf(cfg, monkeypatch):
    """SICHERHEITSNETZ: Mitten im Lauf wird es Mitternacht, und der letzte
    freie Tag beginnt -- ab da wird wieder normal gefragt.

    Mutationstest: in ferienpause die Bedingung mit "morgen" streichen
    -> dieser Test muss rot werden.
    """
    z = ferienlauf(monkeypatch, cfg, "2027-01-05T22:00",
                   bot.Result(bot.OK, ferien=(WEIHNACHTEN,)))
    assert z["abfragen"] > 5 and z["bericht"].pause == ""


def test_watch_pausiert_auch_ohne_ferienliste(cfg, monkeypatch):
    z = ferienlauf(monkeypatch, cfg, "2026-12-28T08:00",
                   bot.Result(bot.IDLE, leer=True))
    assert z["abfragen"] == 1
    z = ferienlauf(monkeypatch, cfg, "2026-12-28T08:00", bot.Result(bot.IDLE))
    assert z["abfragen"] > 30


def test_watch_fragt_in_einer_sehr_langen_pause_wieder_nach(cfg, monkeypatch):
    z = ferienlauf(monkeypatch, cfg, "2026-12-28T00:00",
                   bot.Result(bot.OK, ferien=(WEIHNACHTEN,)), minutes=24 * 60)
    assert z["abfragen"] == 5                 # 0, 6, 12, 18 und 24 Uhr


def test_watch_stoerung_in_den_ferien_ist_keine_pause(cfg, monkeypatch):
    """Vor der ersten gelungenen Abfrage weiss der Lauf nichts von Ferien."""
    z = ferienlauf(monkeypatch, cfg, "2026-12-28T08:00", bot.Result(bot.FAILED))
    assert z["abfragen"] > 10 and z["ping"] == 0


def test_watch_ferienpause_abschaltbar(cfg, monkeypatch):
    ohne = dataclasses.replace(cfg, ferienpause=False)
    z = ferienlauf(monkeypatch, ohne, "2026-12-28T08:00",
                   bot.Result(bot.OK, ferien=(WEIHNACHTEN,)))
    assert z["abfragen"] > 30


def test_config_ferienpause(env):
    assert Config.from_env().ferienpause is True
    env.setenv("UNTISBOT_FERIENPAUSE", "Aus")
    assert Config.from_env().ferienpause is False


@pytest.mark.parametrize("stunden,tage,leer", [([], 7, True), ([], 3, False)])
def test_check_meldet_eine_leere_woche(cfg, ablauf, monkeypatch, stunden, tage, leer):
    """Mit kurzer Vorausschau ist schon ein Wochenende leer -- keine Ferien."""
    untis = FakeUntis(fehler=bot.NothingToDo("nichts"))
    untis.ferienliste = (WEIHNACHTEN,)
    monkeypatch.setattr(bot, "Untis", untis)
    kurz = dataclasses.replace(cfg, lookahead_days=tage)
    ergebnis = bot.check_once(kurz, state_path=ablauf["pfad"])
    assert ergebnis.leer is leer and ergebnis.ferien == (WEIHNACHTEN,)


def test_check_gibt_die_ferienliste_immer_mit(cfg, ablauf, monkeypatch):
    untis = FakeUntis([lesson()])
    untis.ferienliste = (WEIHNACHTEN,)
    monkeypatch.setattr(bot, "Untis", untis)
    for _ in ("Erstlauf", "unveraendert"):
        assert bot.check_once(cfg, state_path=ablauf["pfad"]).ferien == (WEIHNACHTEN,)
    untis.lessons = [lesson(status=CANCELLED)]
    ergebnis = bot.check_once(cfg, state_path=ablauf["pfad"])
    assert ergebnis.changes == 1 and ergebnis.ferien == (WEIHNACHTEN,)


def test_untis_ferien(cfg):
    def eintrag(von, bis, name):
        return types.SimpleNamespace(start=dt.datetime(*von), end=dt.datetime(*bis),
                                     name=name)

    abrufe = []
    sitzung = FakeSession()
    sitzung.holidays = lambda: abrufe.append(1) or [
        eintrag((2027, 5, 6), (2027, 5, 6), "Himmelfahrt"),
        eintrag((2026, 12, 24), (2027, 1, 6), "Weihnachtsferien")]
    for _ in range(3):
        assert untis_mit(cfg, sitzung).ferien() == (WEIHNACHTEN, FEIERTAG)
    assert len(abrufe) == 1


def test_untis_ferien_gesperrt_kippt_die_abfrage_nicht(cfg):
    sitzung = FakeSession()          # kennt holidays() nicht: AttributeError
    assert untis_mit(cfg, sitzung).ferien() == ()


def test_statusbericht_in_der_ferienpause(cfg):
    text = bot.statusbericht(bericht(pause="Weihnachtsferien bis 06.01."), cfg,
                             dt.datetime(2026, 12, 28, 10, 0))
    assert "Ferienpause: Weihnachtsferien bis 06.01." in text
    assert "Nächste Abfrage" not in text


# ===========================================================================
#  Stoerungen: einmal melden, danach entwarnen
# ===========================================================================

@pytest.fixture
def stoerwelt(cfg, monkeypatch, tmp_path):
    """Ein echter Stoerungsmelder mit eigenem Zustand und protokolliertem
    Versand. Die Uhr steht auf Montag, 10:54, und laesst sich stellen."""
    welt = {"gesendet": [], "commits": 0, "jetzt": dt.datetime(2026, 12, 21, 10, 54),
            "senden_kaputt": False}
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)

    def senden(_cfg, text, **_k):
        if welt["senden_kaputt"]:
            raise bot.TelegramError("sendMessage -> 502")
        welt["gesendet"].append(text)
        return 1

    def commit(_pfad):
        welt["commits"] += 1
        return True

    monkeypatch.setattr(bot, "send", senden)
    monkeypatch.setattr(bot, "commit_state", commit)
    monkeypatch.setattr(bot, "now_local", lambda _tz: welt["jetzt"])
    welt["pfad"] = pfad
    welt["melder"] = lambda: ECHTER_MELDER(cfg, pfad)
    return welt


def test_stoerung_wird_erst_ab_failure_limit_gemeldet(stoerwelt):
    melder = stoerwelt["melder"]()
    for _ in range(bot.FAILURE_LIMIT - 1):
        melder.fehlschlag("Verbindung zu x fehlgeschlagen: reset")
    assert stoerwelt["gesendet"] == []
    melder.fehlschlag("Verbindung zu x fehlgeschlagen: reset")
    (text,) = stoerwelt["gesendet"]
    assert "Stundenplan gerade nicht abrufbar" in text and "Seit 10:54 Uhr" in text
    assert "Verbindung zu x fehlgeschlagen: reset" in text
    assert bot.load_state(stoerwelt["pfad"]).stoerung == "2026-12-21T10:54"
    assert stoerwelt["commits"] == 1
    for _ in range(10):
        melder.fehlschlag("weiter weg")
    assert len(stoerwelt["gesendet"]) == 1


def test_stoerung_wird_auch_ueber_die_uebergabe_nur_einmal_gemeldet(stoerwelt):
    """SICHERHEITSNETZ: Eine lange Stoerung ueberdauert die Uebergabe an
    den Nachfolger, der nichts im Speicher hat. Die Notiz in state.json
    haelt es bei einer Meldung -- und er entwarnt trotzdem, sobald es geht.

    Mutationstest: in Stoerungsmelder.fehlschlag die Abfrage der Notiz
    ("if self._notiz()") streichen -> dieser Test muss rot werden.
    """
    vorgaenger = stoerwelt["melder"]()
    for _ in range(bot.FAILURE_LIMIT):
        vorgaenger.fehlschlag("weg")
    stoerwelt["jetzt"] = dt.datetime(2026, 12, 21, 16, 30)
    nachfolger = stoerwelt["melder"]()
    for _ in range(3 * bot.FAILURE_LIMIT):
        nachfolger.fehlschlag("immer noch weg")
    assert len(stoerwelt["gesendet"]) == 1

    stoerwelt["jetzt"] = dt.datetime(2026, 12, 21, 17, 5)
    nachfolger.erfolg()
    assert len(stoerwelt["gesendet"]) == 2
    assert stoerwelt["gesendet"][1].startswith("<b>✅ untisbot läuft wieder</b>")
    assert "von 10:54 Uhr bis 17:05 Uhr" in stoerwelt["gesendet"][1]
    assert bot.load_state(stoerwelt["pfad"]).stoerung == ""


def test_nachfolger_entwarnt_beim_ersten_gelungenen_durchlauf(stoerwelt):
    """Endet die Stoerung genau mit der Uebergabe, kennt nur die Notiz sie."""
    vorgaenger = stoerwelt["melder"]()
    for _ in range(bot.FAILURE_LIMIT):
        vorgaenger.fehlschlag("weg")
    stoerwelt["melder"]().erfolg()
    meldung, entwarnung = stoerwelt["gesendet"]
    assert "nicht abrufbar" in meldung and "läuft wieder" in entwarnung


def test_ohne_stoerung_keine_entwarnung_und_nur_ein_blick_in_den_zustand(
        stoerwelt, monkeypatch):
    gelesen = []
    echt = bot.load_state
    monkeypatch.setattr(bot, "load_state",
                        lambda *a, **k: gelesen.append(1) or echt(*a, **k))
    melder = stoerwelt["melder"]()
    for _ in range(20):
        melder.erfolg()
    melder.fehlschlag("einmal weg")
    melder.erfolg()
    assert stoerwelt["gesendet"] == []
    assert len(gelesen) == 2        # beim ersten Durchlauf und nach dem Fehlschlag


def test_kurze_stoerung_ohne_meldung_auch_ohne_entwarnung(stoerwelt):
    melder = stoerwelt["melder"]()
    for _ in range(bot.FAILURE_LIMIT - 1):
        melder.fehlschlag("weg")
    melder.erfolg()
    assert stoerwelt["gesendet"] == []


def test_stoerung_ohne_zustand_trotzdem_nur_einmal_je_lauf(stoerwelt):
    """Beim allerersten Lauf gibt es keine state.json fuer die Notiz."""
    stoerwelt["pfad"].unlink()
    melder = stoerwelt["melder"]()
    for _ in range(3 * bot.FAILURE_LIMIT):
        melder.fehlschlag("weg")
    melder.erfolg()
    assert len(stoerwelt["gesendet"]) == 2      # Meldung und Entwarnung
    assert not stoerwelt["pfad"].exists()


def test_stoerungsmelder_stoert_die_ueberwachung_nie(stoerwelt, caplog):
    """SICHERHEITSNETZ: Der Melder laeuft in der Schleife von watch(),
    deren Netz nur check_once faengt. Ist Telegram auch noch weg, darf das
    den Lauf nicht beenden; der naechste Fehlschlag versucht es erneut.

    Mutationstest: in Stoerungsmelder.fehlschlag das try/except entfernen
    -> dieser Test muss rot werden.
    """
    stoerwelt["senden_kaputt"] = True
    melder = stoerwelt["melder"]()
    for _ in range(bot.FAILURE_LIMIT + 2):
        melder.fehlschlag("weg")
    melder.erfolg()                              # Entwarnung scheitert auch
    assert "Stoerungsmeldung nicht verschickt" in caplog.text
    stoerwelt["senden_kaputt"] = False
    for _ in range(bot.FAILURE_LIMIT):
        melder.fehlschlag("wieder weg")
    assert len(stoerwelt["gesendet"]) == 1       # jetzt klappt es


def test_check_loescht_die_stoerungsnotiz_nicht(stoerwelt):
    """check_once weiss nichts von der Stoerung; sein Speichern darf die
    Notiz nicht loeschen, sonst kaeme nach der Uebergabe keine Entwarnung."""
    bot.save_state([lesson()], FENSTER, stoerwelt["pfad"], stoerung="2026-12-21T10:54")
    assert bot.save_state([lesson()], FENSTER, stoerwelt["pfad"]) is False
    assert bot.save_state([lesson(rooms=("R1",))], FENSTER, stoerwelt["pfad"]) is True
    assert bot.load_state(stoerwelt["pfad"]).stoerung == "2026-12-21T10:54"


def test_stoerungsnotiz_bleibt_verschluesselt(stoerwelt, cfg):
    stoerwelt["pfad"].unlink()
    bot.save_state([lesson(subjects=("Mathe",))], FENSTER, stoerwelt["pfad"],
                   schluessel=SCHLUESSEL)
    melder = ECHTER_MELDER(dataclasses.replace(cfg, state_key=SCHLUESSEL),
                           stoerwelt["pfad"])
    for _ in range(bot.FAILURE_LIMIT):
        melder.fehlschlag("weg")
    roh = stoerwelt["pfad"].read_text(encoding="utf-8")
    assert "Mathe" not in roh and "stoerung" not in roh
    assert bot.load_state(stoerwelt["pfad"], SCHLUESSEL).stoerung == "2026-12-21T10:54"


def test_stoerungstext():
    jetzt = dt.datetime(2026, 12, 21, 12, 0)
    text = bot.stoerungstext(dt.datetime(2026, 12, 20, 22, 10), "Fehler <x>\nZeile 2",
                             jetzt)
    assert "Seit 20.12., 22:10 Uhr klappt keine Abfrage" in text
    assert "<i>Fehler &lt;x&gt;</i>" in text and "Zeile 2" not in text
    assert bot.entwarnungstext(None, jetzt) == (
        "<b>✅ untisbot läuft wieder</b>\n\n"
        "Änderungen aus dieser Zeit sind nachgeholt.")


# ===========================================================================
#  WebUntis-Randschicht  (mit Attrappen)
# ===========================================================================

def anmeldung_mit(monkeypatch, *ausgaenge):
    """Ersetzt die webuntis-Bibliothek: login() wirft der Reihe nach die
    gegebenen Ausnahmen, None heisst Erfolg. -> (Anmeldeversuche, Pausen)"""
    versuche, pausen = [], []

    class Sitzung:
        def __init__(self, **_kw):
            pass

        def login(self):
            versuche.append(1)
            ausgang = ausgaenge[len(versuche) - 1]
            if ausgang is not None:
                raise ausgang

        def logout(self, suppress_errors=False):
            pass

    monkeypatch.setitem(sys.modules, "webuntis", types.SimpleNamespace(Session=Sitzung))
    monkeypatch.setattr(bot.time, "sleep", pausen.append)
    return versuche, pausen


def test_anmeldung_klopft_geduldig_an(cfg, monkeypatch):
    """SICHERHEITSNETZ: Seit dem 21.12. verwirft der WebUntis-Server von
    GitHub aus die ersten Verbindungen; gemessen kam die erste im
    schlechtesten Fall beim 13. Versuch durch. Wer vorher aufgibt, findet
    den Server fast nie -- 2.14 tat das nach dreien.

    Mutationstest: VERBINDUNGSVERSUCHE auf 3 setzen -> dieser Test muss
    rot werden.
    """
    reset = bot.requests.ConnectionError("Connection reset by peer")
    eof = bot.requests.exceptions.SSLError("EOF")
    versuche, pausen = anmeldung_mit(monkeypatch, *[reset, eof] * 6, None)
    with bot.Untis(cfg):
        pass
    assert len(versuche) == 13 and pausen == [bot.VERBINDUNGSPAUSE] * 12


def test_anmeldung_gibt_irgendwann_auf(cfg, monkeypatch):
    fehler = bot.requests.ConnectionError("reset")
    versuche, _ = anmeldung_mit(monkeypatch, *[fehler] * 100)
    with pytest.raises(bot.UntisError, match=r"Verbindung zu .* fehlgeschlagen"):
        bot.Untis(cfg).__enter__()
    assert len(versuche) == bot.VERBINDUNGSVERSUCHE


def test_anmeldung_haelt_die_frist_auch_bei_zeitueberschreitungen(cfg, monkeypatch):
    """Ein Timeout dauert NETWORK_TIMEOUT Sekunden. Dreissig davon waeren
    eine Viertelstunde, in der der Bot auf keinen Befehl antwortet."""
    uhr = iter(range(0, 10_000, 30))
    monkeypatch.setattr(bot.time, "monotonic", lambda: next(uhr))
    versuche, _ = anmeldung_mit(monkeypatch, *[bot.requests.Timeout("lahm")] * 100)
    with pytest.raises(bot.UntisError):
        bot.Untis(cfg).__enter__()
    assert len(versuche) == 2


def test_anmeldung_wiederholt_keine_abgelehnte_anmeldung(cfg, monkeypatch):
    """Ein falsches Passwort waere beim zweiten Versuch dasselbe -- und
    zu viele Fehlversuche koennen ein Konto sperren."""
    class BadCredentialsError(Exception):
        pass

    versuche, pausen = anmeldung_mit(monkeypatch, BadCredentialsError("nein"))
    with pytest.raises(bot.AuthError):
        bot.Untis(cfg).__enter__()
    assert len(versuche) == 1 and pausen == []


def test_anmeldung_wiederholt_keine_fehlerantwort(cfg, monkeypatch):
    versuche, pausen = anmeldung_mit(monkeypatch, RuntimeError("Server sagt nein"))
    with pytest.raises(bot.UntisError):
        bot.Untis(cfg).__enter__()
    assert len(versuche) == 1 and pausen == []


class FakeYear:
    def __init__(self, name, start, end):
        self.name = name
        self.start = dt.datetime.combine(start, dt.time())
        self.end = dt.datetime.combine(end, dt.time())


class FakeTimeUnit:
    def __init__(self, name, start, end):
        self.name = name
        self.start = dt.time.fromisoformat(start)
        self.end = dt.time.fromisoformat(end)


class FakeGridDay:
    def __init__(self, day, units):
        self.day = day
        self.time_units = units


class FakeSession:
    def __init__(self, years=(), grid=None, grid_fehler=False):
        self._years = list(years)
        self._grid = grid
        self._grid_fehler = grid_fehler

    def schoolyears(self):
        return self._years

    def timegrid_units(self):
        if self._grid_fehler:
            raise RuntimeError("keine Berechtigung")
        return self._grid or []


def untis_mit(cfg, session):
    u = bot.Untis(cfg)
    u._session = session
    return u


def test_schoolyears_sortiert(cfg):
    a = FakeYear("2025/26", dt.date(2025, 9, 1), dt.date(2026, 7, 31))
    b = FakeYear("2026/27", dt.date(2026, 9, 1), dt.date(2027, 7, 31))
    u = untis_mit(cfg, FakeSession(years=[b, a]))
    assert [y.name for y in u.schoolyears()] == ["2025/26", "2026/27"]


def test_schoolyears_fehler_gibt_leere_liste(cfg):
    class Bockig(FakeSession):
        def schoolyears(self):
            raise RuntimeError("nein")

    assert untis_mit(cfg, Bockig()).schoolyears() == []


class FakeKlasse:
    def __init__(self, name):
        self.name = name


def klassen_session(namen, geholt):
    """FakeSession, die Klassen kennt und den Abruf protokolliert."""

    class Sitzung(FakeSession):
        def klassen(self):
            return [FakeKlasse(n) for n in namen]

        def timetable(self, klasse, start, end):
            geholt.append((klasse.name, start, end))
            return ["stunde"]

        def my_timetable(self, start, end):
            raise RuntimeError("persoenlicher Plan gesperrt")

    return Sitzung()


def test_by_klasse_findet_die_klasse(cfg):
    """Der Rueckfall auf den Klassenplan greift nur, wenn der persoenliche
    Plan gar nicht abrufbar ist -- also genau dann, wenn ohnehin schon
    etwas klemmt. Ungeprueft faellt ein Fehler darin erst in dem Moment
    auf, in dem man ihn am wenigsten gebrauchen kann.
    """
    geholt = []
    cfg = dataclasses.replace(cfg, untis_klasse="3WGI13")
    u = untis_mit(cfg, klassen_session(["1A", "3WGI13", "2B"], geholt))
    spanne = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))

    assert list(u._by_klasse(*spanne)) == ["stunde"]
    assert geholt == [("3WGI13", *spanne)]


def test_by_klasse_ignoriert_gross_und_kleinschreibung(cfg):
    """WEBUNTIS_KLASSE tippt ein Mensch in ein Secret-Feld ab. "3wgi13"
    darf nicht an der Schreibweise scheitern."""
    geholt = []
    cfg = dataclasses.replace(cfg, untis_klasse="3wgi13")
    u = untis_mit(cfg, klassen_session(["3WGI13"], geholt))
    u._by_klasse(dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert [n for n, _s, _e in geholt] == ["3WGI13"]


def test_by_klasse_nennt_die_vorhandenen_klassen(cfg):
    """Ein Tippfehler im Secret ist der wahrscheinlichste Fehler hier.
    "Klasse unbekannt" allein zwingt zum Raten -- die Liste beantwortet
    die Frage sofort."""
    cfg = dataclasses.replace(cfg, untis_klasse="3WGI31")
    u = untis_mit(cfg, klassen_session(["1A", "3WGI13"], []))
    with pytest.raises(bot.UntisError, match="3WGI13"):
        u._by_klasse(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_timetable_faellt_auf_den_klassenplan_zurueck(cfg):
    """Die Verdrahtung, nicht nur der Baustein: Erst wenn my_timetable
    WIRFT, wird der Klassenplan geholt. Ein LEERER persoenlicher Plan darf
    ihn nicht ausloesen -- sonst verschickte der Bot bei einem stillen
    Ausfall den Plan der ganzen Klasse als Massen-Aenderung."""
    geholt = []
    cfg = dataclasses.replace(cfg, untis_klasse="3WGI13")
    u = untis_mit(cfg, klassen_session(["3WGI13"], geholt))
    u._convert = lambda periods, _resolve: [lesson(uid=1)]
    u._resolver = lambda: (lambda _art, _ids: ())
    assert len(u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))) == 1
    assert [n for n, _s, _e in geholt] == ["3WGI13"]


def test_timetable_leerer_persoenlicher_plan_holt_nicht_die_klasse(cfg):
    geholt = []
    cfg = dataclasses.replace(cfg, untis_klasse="3WGI13")

    sitzung = klassen_session(["3WGI13"], geholt)
    sitzung.my_timetable = lambda start, end: []
    u = untis_mit(cfg, sitzung)
    u._resolver = lambda: (lambda _art, _ids: ())
    with pytest.raises(bot.NothingToDo):
        u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert geholt == [], "der Klassenplan darf hier nicht geholt werden"


def test_clamp_ohne_schuljahre_unveraendert(cfg):
    u = untis_mit(cfg, FakeSession())
    fenster = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert u.clamp(*fenster) == fenster


def test_clamp_beschneidet_auf_schuljahresende(cfg):
    jahr = FakeYear("2025/26", dt.date(2025, 9, 1), dt.date(2026, 9, 16))
    u = untis_mit(cfg, FakeSession(years=[jahr]))
    assert u.clamp(dt.date(2026, 9, 14), dt.date(2026, 9, 21)) == \
           (dt.date(2026, 9, 14), dt.date(2026, 9, 16))


def test_clamp_innerhalb_bleibt_unveraendert(cfg):
    jahr = FakeYear("2026/27", dt.date(2026, 9, 1), dt.date(2027, 7, 31))
    u = untis_mit(cfg, FakeSession(years=[jahr]))
    fenster = (dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert u.clamp(*fenster) == fenster


def test_clamp_ausserhalb_meldet_nothingtodo(cfg):
    jahr = FakeYear("2024/25", dt.date(2024, 9, 1), dt.date(2025, 7, 31))
    u = untis_mit(cfg, FakeSession(years=[jahr]))
    with pytest.raises(bot.NothingToDo, match="noch nicht angelegt"):
        u.clamp(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_clamp_nennt_kommendes_schuljahr(cfg):
    jahr = FakeYear("2027/28", dt.date(2027, 9, 1), dt.date(2028, 7, 31))
    u = untis_mit(cfg, FakeSession(years=[jahr]))
    with pytest.raises(bot.NothingToDo, match="2027/28"):
        u.clamp(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_timegrid_uebersetzt_wochentage(cfg):
    """WebUntis zaehlt 1=Sonntag..7=Samstag, Python 0=Montag."""
    grid = [FakeGridDay(2, [FakeTimeUnit("1", "07:40", "08:25")]),   # Montag
            FakeGridDay(6, [FakeTimeUnit("1", "07:40", "08:25")]),   # Freitag
            FakeGridDay(1, [FakeTimeUnit("1", "09:00", "09:45")])]   # Sonntag
    raster = untis_mit(cfg, FakeSession(grid=grid)).timegrid()
    assert set(raster) == {0, 4, 6}


def test_timegrid_sortiert_nach_startzeit(cfg):
    grid = [FakeGridDay(2, [FakeTimeUnit("2", "08:30", "09:15"),
                            FakeTimeUnit("1", "07:40", "08:25")])]
    raster = untis_mit(cfg, FakeSession(grid=grid)).timegrid()
    assert [u[0] for u in raster[0]] == ["07:40", "08:30"]


def test_timegrid_formatiert_zeiten(cfg):
    grid = [FakeGridDay(2, [FakeTimeUnit("1", "07:40", "08:25")])]
    raster = untis_mit(cfg, FakeSession(grid=grid)).timegrid()
    assert raster[0] == [("07:40", "08:25", "1")]


def test_timegrid_fehler_gibt_leeres_raster(cfg):
    """Der Aufrufer faellt dann auf Einzelzeilen zurueck, statt den ganzen
    Lauf zu gefaehrden."""
    assert untis_mit(cfg, FakeSession(grid_fehler=True)).timegrid() == {}


def test_timegrid_kaputte_zeile_gibt_leeres_raster(cfg):
    class KaputteEinheit:
        name = "1"
        start = "keine Zeit"
        end = "auch nicht"

    grid = [FakeGridDay(2, [KaputteEinheit()])]
    assert untis_mit(cfg, FakeSession(grid=grid)).timegrid() == {}


def test_timegrid_wird_zwischengespeichert(cfg):
    """watch() ruft check_once() rund zwoelfmal pro Stunde auf -- ohne
    Cache waeren elf von zwoelf Abrufen reine Verschwendung."""
    abrufe = []

    class ZaehlendeSession(FakeSession):
        def timegrid_units(self):
            abrufe.append(1)
            return [FakeGridDay(2, [FakeTimeUnit("1", "07:40", "08:25")])]

    u = untis_mit(cfg, ZaehlendeSession())
    u.timegrid()
    u.timegrid()
    untis_mit(cfg, ZaehlendeSession()).timegrid()
    assert len(abrufe) == 1


def test_timegrid_fehler_wird_nicht_zwischengespeichert(cfg):
    """Der naechste Poll darf es erneut versuchen."""
    abrufe = []

    class ZaehlendeSession(FakeSession):
        def timegrid_units(self):
            abrufe.append(1)
            raise RuntimeError("nein")

    u = untis_mit(cfg, ZaehlendeSession())
    u.timegrid()
    u.timegrid()
    assert len(abrufe) == 2


def test_timegrid_cache_trennt_schulen(cfg):
    grid = [FakeGridDay(2, [FakeTimeUnit("1", "07:40", "08:25")])]
    untis_mit(cfg, FakeSession(grid=grid)).timegrid()
    andere = dataclasses.replace(cfg, untis_school="andere-schule")
    abrufe = []

    class ZaehlendeSession(FakeSession):
        def timegrid_units(self):
            abrufe.append(1)
            return grid

    untis_mit(andere, ZaehlendeSession()).timegrid()
    assert len(abrufe) == 1


def test_convert_ueberspringt_unlesbare_stunde(cfg):
    """Eine unlesbare Stunde darf nie den ganzen Lauf kippen."""
    class KaputtesPeriod:
        _data = {"id": 1}
        code = None

        @property
        def start(self):
            raise ValueError("kaputt")

    stunden = bot.Untis._convert([KaputtesPeriod(), FakePeriod({"id": 2})],
                                 resolve_by_name)
    assert len(stunden) == 1


def test_convert_sortiert(cfg):
    spaet = FakePeriod({"id": 1}, start=dt.datetime(2026, 9, 14, 11, 30),
                       end=dt.datetime(2026, 9, 14, 12, 15))
    frueh = FakePeriod({"id": 2}, start=dt.datetime(2026, 9, 14, 7, 40),
                       end=dt.datetime(2026, 9, 14, 8, 25))
    stunden = bot.Untis._convert([spaet, frueh], resolve_by_name)
    assert [stunde.start for stunde in stunden] == ["07:40", "11:30"]


def test_strategies_ohne_klasse(cfg):
    wege = bot.Untis(cfg)._strategies(dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert [name for name, _ in wege] == ["my_timetable"]


def test_strategies_mit_klasse(cfg):
    cfg = dataclasses.replace(cfg, untis_klasse="K1")
    wege = bot.Untis(cfg)._strategies(dt.date(2026, 9, 14), dt.date(2026, 9, 21))
    assert [name for name, _ in wege] == ["my_timetable", "klasse:K1"]


def test_timetable_leere_saubere_antwort_ist_nothingtodo(cfg, monkeypatch):
    """Eine saubere leere Antwort beendet die Suche -- sonst liefert der Bot
    stillschweigend den KLASSENPLAN, eine voellig andere Datenmenge."""
    u = untis_mit(dataclasses.replace(cfg, untis_klasse="K1"), FakeSession())
    monkeypatch.setattr(u, "_strategies",
                        lambda s, e: [("my_timetable", lambda: []),
                                      ("klasse:K1", lambda: [FakePeriod({"id": 1})])])
    with pytest.raises(bot.NothingToDo):
        u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_timetable_faellt_bei_fehler_auf_klassenplan_zurueck(cfg, monkeypatch):
    u = untis_mit(dataclasses.replace(cfg, untis_klasse="K1"), FakeSession())

    def erster():
        raise RuntimeError("keine Berechtigung")

    monkeypatch.setattr(u, "_strategies",
                        lambda s, e: [("my_timetable", erster),
                                      ("klasse:K1", lambda: [FakePeriod({"id": 1})])])
    assert len(u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))) == 1


def test_timetable_unlesbare_antwort_ist_ein_defekt(cfg, monkeypatch):
    """Als 'leer' durchgereicht wuerde daraus eine Massenmeldung
    'alles nicht mehr im Plan'."""
    class VoelligKaputt:
        _data = {"id": 1}
        code = None

        @property
        def start(self):
            raise ValueError("Format geaendert")

    u = untis_mit(cfg, FakeSession())
    monkeypatch.setattr(u, "_strategies",
                        lambda s, e: [("my_timetable", lambda: [VoelligKaputt()])])
    with pytest.raises(bot.UntisError, match="keine davon lesbar"):
        u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


def test_timetable_alle_wege_kaputt(cfg, monkeypatch):
    u = untis_mit(cfg, FakeSession())

    def kaputt():
        raise RuntimeError("Server weg")

    monkeypatch.setattr(u, "_strategies", lambda s, e: [("my_timetable", kaputt)])
    with pytest.raises(bot.UntisError, match="Kein Stundenplan abrufbar"):
        u.timetable(dt.date(2026, 9, 14), dt.date(2026, 9, 21))


# ===========================================================================
#  Einstieg (CLI)
# ===========================================================================

@pytest.fixture
def cli(cfg, monkeypatch):
    """main() ohne .env und mit festem Config.

    Merkt sich unter "nur_telegram", ob der Befehl die WebUntis-Werte
    erlassen hat -- daran haengt, ob die Stoermeldung auch ohne sie geht.
    """
    verlangt = {}
    monkeypatch.setattr(bot, "_load_dotenv", lambda _p: None)

    def from_env(telegram_only=False):
        verlangt["nur_telegram"] = telegram_only
        return cfg

    monkeypatch.setattr(Config, "from_env", staticmethod(from_env))
    return verlangt


def test_main_konfigurationsfehler_gibt_1(monkeypatch, capsys):
    monkeypatch.setattr(bot, "_load_dotenv", lambda _p: None)
    def kaputt(**_k):
        raise ConfigError("fehlt")

    monkeypatch.setattr(Config, "from_env", staticmethod(kaputt))
    assert bot.main(["check"]) == 1
    assert "KONFIGURATIONSFEHLER" in capsys.readouterr().err


def test_main_ohne_unterbefehl_ist_check(cli, monkeypatch, capsys):
    monkeypatch.setattr(bot, "check_once",
                        lambda c, dry_run=False: bot.Result(bot.OK, message="fertig"))
    assert bot.main([]) == 0
    assert "fertig" in capsys.readouterr().out


def test_main_check_dry_run(cli, monkeypatch):
    gesehen = {}

    def fake_check(_cfg, dry_run=False):
        gesehen["dry"] = dry_run
        return bot.Result(bot.OK)

    monkeypatch.setattr(bot, "check_once", fake_check)
    bot.main(["check", "--dry-run"])
    assert gesehen["dry"] is True


def test_main_check_ohne_dry_run(cli, monkeypatch):
    gesehen = {}

    def fake_check(_cfg, dry_run=False):
        gesehen["dry"] = dry_run
        return bot.Result(bot.OK)

    monkeypatch.setattr(bot, "check_once", fake_check)
    bot.main(["check"])
    assert gesehen["dry"] is False


def test_main_fehlgeschlagener_check_gibt_1(cli, monkeypatch):
    monkeypatch.setattr(bot, "check_once",
                        lambda c, dry_run=False: bot.Result(bot.FAILED, message="weg"))
    assert bot.main(["check"]) == 1


class Gesehen(dict):
    """Die Parameter, mit denen main() watch aufruft -- und daneben, was es
    verdrahtet (Laufbericht, Postfach), das nicht in den Vergleich gehoert."""

    verdrahtung: dict


def watch_attrappe(monkeypatch):
    """Ersetzt watch und merkt sich, womit main() es aufruft."""
    gesehen = Gesehen()

    def fake_watch(_cfg, m, i, n, sleeper=None, anmelden=None, bericht=None):
        postfach = getattr(sleeper, "__self__", None)
        gesehen.update(minutes=m, interval=i, night=n, anmelden=anmelden,
                       befehle=isinstance(postfach, bot.Postfach))
        gesehen.verdrahtung = {"bericht": bericht, "postfach": postfach}
        return 0

    monkeypatch.setattr(bot, "watch", fake_watch)
    return gesehen


def test_main_watch_reicht_parameter_durch(cli, monkeypatch):
    gesehen = watch_attrappe(monkeypatch)
    bot.main(["watch", "--minutes", "12", "--interval", "60",
              "--night-interval", "900"])
    assert gesehen == {"minutes": 12, "interval": 60, "night": 900,
                       "anmelden": None, "befehle": False}


def test_main_watch_standardwerte(cli, monkeypatch):
    gesehen = watch_attrappe(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    bot.main(["watch"])
    # 330 = 5,5 Stunden, dieselbe Laufzeit wie im Workflow. Und ohne
    # --kette keine Anmeldung, selbst wenn ein GitHub-Zugang da ist: Ein
    # lokaler Lauf soll nie in die echte Kette eingreifen.
    assert gesehen == {"minutes": 330, "interval": 300, "night": None,
                       "anmelden": None, "befehle": False}


def test_main_watch_befehle_lauscht_in_den_pausen(cli, monkeypatch):
    gesehen = watch_attrappe(monkeypatch)
    assert bot.main(["watch", "--befehle"]) == 0
    assert gesehen["befehle"] is True


def test_main_watch_kette_meldet_ueber_github_an(cli, monkeypatch):
    gesehen = watch_attrappe(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    zugaenge = []
    monkeypatch.setattr(bot, "kette_anmelden",
                        lambda z: zugaenge.append(z.repo) or "main")
    assert bot.main(["watch", "--kette"]) == 0
    assert gesehen["anmelden"]() == "main"
    assert zugaenge == ["a/b"]


def test_main_watch_kette_ohne_github_zugang_ueberwacht_trotzdem(cli, monkeypatch,
                                                                 caplog):
    """SICHERHEITSNETZ: Die Kette ist Nebensache, die Ueberwachung die
    Hauptsache. Fehlt der GitHub-Zugang, wird ohne Nachfolger ueberwacht --
    statt gar nicht.

    Mutationstest: in kette_aus_umgebung den ConfigError nicht abfangen
    -> dieser Test muss rot werden.
    """
    gesehen = watch_attrappe(monkeypatch)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    assert bot.main(["watch", "--kette"]) == 0
    assert gesehen["minutes"] == 330 and gesehen["anmelden"] is None
    assert "ohne Nachfolger" in caplog.text


def test_main_selftest(cli, monkeypatch):
    monkeypatch.setattr(bot, "selftest", lambda c: 0)
    assert bot.main(["selftest"]) == 0


def test_main_show(cli, monkeypatch):
    monkeypatch.setattr(bot, "show", lambda c, d: 0 if d == 3 else 1)
    assert bot.main(["show", "--days", "3"]) == 0


def test_selftest_meldet_kaputten_token(cfg, monkeypatch, capsys):
    monkeypatch.setattr(bot, "telegram_call",
                        lambda *a, **k: (_ for _ in ()).throw(TelegramError("nein")))
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson()]))
    assert bot.selftest(cfg) == 1
    assert "[NEIN]" in capsys.readouterr().out


def test_selftest_zeigt_den_benutzernamen_nicht_im_klartext(cfg, monkeypatch,
                                                           capsys):
    """SICHERHEITSNETZ: In Actions maskiert GitHub registrierte Secrets,
    lokal maskiert niemand -- und das README schickt Leute bei Problemen
    genau dorthin, um eine Diagnoseausgabe zu erzeugen, die man dann
    weiterreicht."""
    geheim = dataclasses.replace(cfg, untis_user="max.mustermann.2026")
    monkeypatch.setattr(bot, "telegram_call", lambda *a, **k: {"username": "bot"})
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson()]))
    bot.selftest(geheim)
    ausgabe = capsys.readouterr().out
    assert "max.mustermann.2026" not in ausgabe
    # Diagnostisch weiterhin brauchbar: das richtige Konto bleibt erkennbar.
    assert bot.mask("max.mustermann.2026") in ausgabe


def test_selftest_verraet_keine_chats(cfg, monkeypatch, capsys):
    """SICHERHEITSNETZ: selftest laeuft auch in Actions, und dessen Log ist
    oeffentlich. GitHub schwaerzt nur den exakten Secret-Wert: Bei
    "111,222" blieben beide IDs lesbar, der Vorname sowieso.

    Mutationstest: in selftest wieder "Chat {chat}" und den Vornamen
    ausgeben -> dieser Test muss rot werden.
    """
    mehrere = dataclasses.replace(cfg, telegram_chats=("111222333", "-1009876543210"))
    monkeypatch.setattr(bot, "telegram_call", lambda *a, **k: {
        "username": "bot", "first_name": "Maximilian", "type": "private"})
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson()]))
    bot.selftest(mehrere)
    ausgabe = capsys.readouterr().out
    for verraeterisch in ("111222333", "9876543210", "Maximilian"):
        assert verraeterisch not in ausgabe
    assert "Chat 1 von 2" in ausgabe and "Chat 2 von 2" in ausgabe
    assert "erreichbar (privat)" in ausgabe


@pytest.mark.parametrize("schluessel_beim_speichern,erwartet", [
    (None, "noch keine state.json"),
    ("", "noch im Klartext"),
    (SCHLUESSEL, "laesst sich oeffnen"),
    ("anderer", "passt nicht")])
def test_selftest_prueft_den_zustand(cfg, monkeypatch, capsys, tmp_path,
                                     schluessel_beim_speichern, erwartet):
    zugaenge_ok(monkeypatch)
    pfad = tmp_path / "state.json"
    if schluessel_beim_speichern is not None:
        bot.save_state([lesson()], FENSTER, pfad, schluessel=schluessel_beim_speichern)
    vorher = pfad.read_bytes() if pfad.exists() else None
    assert bot.selftest(dataclasses.replace(cfg, state_key=SCHLUESSEL), pfad) == 0
    assert erwartet in capsys.readouterr().out
    assert (pfad.read_bytes() if pfad.exists() else None) == vorher   # nur gelesen


def test_zustand_art(cfg):
    assert "aus dem Bot-Token" in bot.zustand_art(
        dataclasses.replace(cfg, state_key=cfg.telegram_token))
    assert "UNTISBOT_STATE_KEY)" in bot.zustand_art(
        dataclasses.replace(cfg, state_key="x"))
    assert bot.zustand_art(cfg).startswith("unverschlüsselt")


def zugaenge_ok(monkeypatch):
    """Telegram und WebUntis antworten, wie sie sollen."""
    untis = FakeUntis([lesson()])
    untis.schoolyears = lambda: []
    monkeypatch.setattr(bot, "telegram_call", lambda *a, **k: {"username": "bot"})
    monkeypatch.setattr(bot, "Untis", untis)


def test_selftest_prueft_ein_eingerichtetes_lebenszeichen(cfg, monkeypatch,
                                                         capsys):
    """Eingerichtet, aber kaputt waere ein stiller Ausfall genau des
    Signals, das Ausfaelle melden soll."""
    zugaenge_ok(monkeypatch)
    mit_ping = dataclasses.replace(cfg, ping_url=PING)

    monkeypatch.setattr(bot, "lebenszeichen", lambda url: False)
    assert bot.selftest(mit_ping) == 1
    assert "UNTISBOT_PING_URL pruefen" in capsys.readouterr().out

    monkeypatch.setattr(bot, "lebenszeichen", lambda url: True)
    assert bot.selftest(mit_ping) == 0
    assert "vom Aufpasser angenommen" in capsys.readouterr().out


def test_selftest_ohne_lebenszeichen_ist_in_ordnung(cfg, monkeypatch, capsys):
    zugaenge_ok(monkeypatch)
    monkeypatch.setattr(bot, "lebenszeichen",
                        lambda url: pytest.fail("ohne Adresse kein Signal"))
    assert bot.selftest(cfg) == 0
    assert "nicht eingerichtet" in capsys.readouterr().out


def test_show_gibt_plan_aus(cfg, monkeypatch, capsys):
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson(rooms=("R1",), note="Info")]))
    assert bot.show(cfg, 3) == 0
    ausgabe = capsys.readouterr().out
    assert "Montag" in ausgabe and "R1" in ausgabe and "Info" in ausgabe


def test_show_markiert_ausfall(cfg, monkeypatch, capsys):
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson(status=CANCELLED)]))
    bot.show(cfg, 3)
    assert "ENTFAELLT" in capsys.readouterr().out


def test_show_bei_ferien(cfg, monkeypatch, capsys):
    monkeypatch.setattr(bot, "Untis", FakeUntis(fehler=bot.NothingToDo("Ferien")))
    assert bot.show(cfg, 3) == 0
    assert "Ferien" in capsys.readouterr().out


def test_show_bei_fehler_gibt_1(cfg, monkeypatch, capsys):
    monkeypatch.setattr(bot, "Untis", FakeUntis(fehler=bot.UntisError("Server weg")))
    assert bot.show(cfg, 3) == 1


def test_setup_logging_daempft_webuntis():
    bot.setup_logging("INFO")
    assert bot.logging.getLogger("webuntis").level == bot.logging.CRITICAL


def test_setup_logging_debug_laesst_webuntis_reden():
    bot.logging.getLogger("webuntis").setLevel(bot.logging.NOTSET)
    bot.setup_logging("DEBUG")
    assert bot.logging.getLogger("webuntis").level != bot.logging.CRITICAL
    bot.setup_logging("INFO")   # aufraeumen


def test_setup_logging_unbekannte_stufe_kippt_nicht():
    """LOG_LEVEL kommt aus der Umgebung -- ein Tippfehler darf den Start
    nicht verhindern."""
    bot.setup_logging("gibtsnicht")
    bot.setup_logging("INFO")   # aufraeumen


# ===========================================================================
#  Testnachricht
# ===========================================================================

def test_demo_changes_trifft_viele_arten():
    arten = {c.kind for c in bot.demo_changes(HEUTE)}
    assert {"cancelled", "teacher", "room", "marked"} <= arten


def test_demo_changes_liegt_im_demo_raster():
    """Sonst stuenden in der Testnachricht Uhrzeiten statt Stundennummern
    und sie zeigte nicht das, was sie zeigen soll."""
    for change in bot.demo_changes(HEUTE):
        assert bot.period_name(change.lesson, bot.DEMO_RASTER) is not None


def test_demo_raster_deckt_jeden_wochentag():
    """Die Testnachricht muss an jedem Tag funktionieren, an dem sie
    ausgeloest wird -- auch sonntags."""
    assert set(bot.DEMO_RASTER) == set(range(7))


def test_demo_changes_zeigt_buendelung_und_doppelstunde():
    eintraege = bot.build_entries(bot.demo_changes(HEUTE), bot.DEMO_RASTER)
    labels = [(e.label, e.labels) for e in eintraege]
    assert ("1./2. Stunde", "entfällt") in labels
    assert ("3./4. Stunde", "Vertretung, Raumwechsel") in labels
    assert ("6. Stunde", "Raumwechsel") in labels


def test_testmessage_sendet_genau_einmal(cfg, monkeypatch):
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis(periods=RASTER))
    assert bot.testmessage(cfg) == 0
    assert len(gesendet) == 1


def test_testmessage_ist_als_test_erkennbar(cfg, monkeypatch):
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis(periods=RASTER))
    bot.testmessage(cfg)
    assert "TESTNACHRICHT" in gesendet[0]


def test_testmessage_ruehrt_den_zustand_nicht_an(cfg, monkeypatch):
    """SICHERHEITSNETZ: Eine Testnachricht darf den Betrieb nicht
    veraendern -- sonst faelscht sie den Vergleich des naechsten Laufs."""
    def verboten(*_a, **_k):
        raise AssertionError("testmessage darf das nicht anfassen")

    monkeypatch.setattr(bot, "save_state", verboten)
    monkeypatch.setattr(bot, "load_state", verboten)
    monkeypatch.setattr(bot, "commit_state", verboten)
    monkeypatch.setattr(bot, "send", lambda *_a, **_k: 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis(periods=RASTER))
    assert bot.testmessage(cfg) == 0


def test_testmessage_meldet_verfuegbares_raster(cfg, monkeypatch):
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis(periods=RASTER))
    bot.testmessage(cfg)
    assert "Stundenraster: verfügbar" in gesendet[0]


def test_testmessage_meldet_fehlendes_raster(cfg, monkeypatch):
    """Die Frage, die man dem Bot im Betrieb sonst nicht ansieht."""
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis(timegrid_fehler=True))
    bot.testmessage(cfg)
    assert "NICHT verfügbar" in gesendet[0]


def test_read_saved_at_liest_den_zeitstempel(tmp_path):
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], (dt.date(2026, 9, 14), dt.date(2026, 9, 21)), pfad)
    assert bot.read_saved_at(pfad) != ""


def test_read_saved_at_ohne_datei(tmp_path):
    assert bot.read_saved_at(tmp_path / "gibtsnicht.json") == ""


def test_read_saved_at_kaputte_datei_legt_nichts_beiseite(tmp_path):
    """Anders als load_state: Eine Diagnose darf den Zustand nicht anfassen,
    auch nicht im Fehlerfall."""
    pfad = tmp_path / "state.json"
    pfad.write_text("{kein json", encoding="utf-8")
    assert bot.read_saved_at(pfad) == ""
    assert pfad.exists() and not (tmp_path / "state.broken").exists()


def test_read_saved_at_falsche_huelle(tmp_path):
    pfad = tmp_path / "state.json"
    pfad.write_text("[1, 2, 3]", encoding="utf-8")
    assert bot.read_saved_at(pfad) == ""


JETZT = dt.datetime(2026, 9, 21, 12, 0)


@pytest.mark.parametrize("gesichert,erwartet", [
    ("2026-09-21T11:45:00", "vor 15 Minuten gesichert"),
    ("2026-09-21T09:00:00", "vor 3 Stunden gesichert"),
    ("2026-09-18T12:00:00", "vor 3 Tagen gesichert"),
])
def test_describe_age(gesichert, erwartet):
    assert bot.describe_age(gesichert, JETZT) == erwartet


def test_describe_age_ohne_zustand():
    assert bot.describe_age("", JETZT) == "keiner vorhanden"


def test_describe_age_kaputter_zeitstempel():
    assert bot.describe_age("neulich", JETZT) == "Zeitstempel unlesbar"


def test_describe_age_mit_zeitzone_kippt_nicht():
    """Der Bot schreibt mit Zone, JETZT kommt ohne -- der Vergleich darf
    daran nicht scheitern."""
    assert "gesichert" in bot.describe_age("2026-09-21T09:00:00+02:00", JETZT)


def test_describe_age_zukunft():
    assert bot.describe_age("2026-09-22T12:00:00", JETZT) == "in der Zukunft datiert"


def test_testmessage_nennt_die_abrufbare_stundenzahl(cfg, monkeypatch, tmp_path):
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson(), lesson(uid=2)],
                                                periods=RASTER))
    bot.testmessage(cfg, tmp_path / "state.json")
    assert "Abrufbare Stunden: 2" in gesendet[0]


def test_testmessage_macht_den_stillen_ausfall_sichtbar(cfg, monkeypatch, tmp_path):
    """Antwortet WebUntis sauber mit 0 Stunden, bleibt der Lauf gruen und
    der Bot schweigt unbegrenzt -- von aussen wie Ferien. Der Befund ist
    die einzige Stelle, an der das ueberhaupt sichtbar wird."""
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis([], periods=RASTER))
    bot.testmessage(cfg, tmp_path / "state.json")
    assert "Abrufbare Stunden: 0" in gesendet[0]
    assert "Gespeicherter Zustand: keiner vorhanden" in gesendet[0]


def test_testmessage_nennt_das_alter_des_zustands(cfg, monkeypatch, tmp_path):
    gesendet = []
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], (dt.date(2026, 9, 14), dt.date(2026, 9, 21)), pfad)
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", FakeUntis([lesson()], periods=RASTER))
    bot.testmessage(cfg, pfad)
    assert "Gespeicherter Zustand: vor 0 Minuten gesichert" in gesendet[0]


def test_testmessage_ueberlebt_kaputten_stundenabruf(cfg, monkeypatch, tmp_path):
    """Ein Fehler im Befund darf die Testnachricht nie verhindern."""
    gesendet = []

    class OhneStunden(FakeUntis):
        def timetable(self, _start, _end):
            raise bot.UntisError("Abruf kaputt")

    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", OhneStunden(periods=RASTER))
    assert bot.testmessage(cfg, tmp_path / "state.json") == 0
    assert "Abrufbare Stunden: Abruf fehlgeschlagen" in gesendet[0]
    # Das Raster kam vorher an und darf nicht mit verlorengehen.
    assert "Stundenraster: verfügbar" in gesendet[0]


def test_testmessage_ueberlebt_kaputtes_webuntis(cfg, monkeypatch):
    """Das Format soll auch dann vorfuehrbar sein, wenn WebUntis klemmt."""
    gesendet = []

    class KaputtesUntis(FakeUntis):
        def __enter__(self):
            raise bot.UntisError("Server weg")

    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    monkeypatch.setattr(bot, "Untis", KaputtesUntis())
    assert bot.testmessage(cfg) == 0
    assert "TESTNACHRICHT" in gesendet[0] and "NICHT verfügbar" in gesendet[0]


def test_testmessage_gibt_1_bei_versandfehler(cfg, monkeypatch, capsys):
    def abgelehnt(*_a, **_k):
        raise TelegramConfigError("Token falsch")

    monkeypatch.setattr(bot, "send", abgelehnt)
    monkeypatch.setattr(bot, "Untis", FakeUntis(periods=RASTER))
    assert bot.testmessage(cfg) == 1
    assert "nicht zugestellt" in capsys.readouterr().err


def test_render_alert_ist_als_stoerung_erkennbar():
    text = bot.render_alert("WebUntis antwortet nicht")
    assert "Störung" in text
    assert "WebUntis antwortet nicht" in text


def test_render_alert_mit_quelle():
    text = bot.render_alert("kaputt", "Lauf 42 · https://example.invalid/x")
    assert "<i>Lauf 42 · https://example.invalid/x</i>" in text


def test_render_alert_ohne_quelle_keine_leere_zeile():
    assert "<i></i>" not in bot.render_alert("kaputt")


def test_render_alert_maskiert_html():
    """Fehlertexte kommen aus Ausnahmen und koennen alles enthalten."""
    assert "&lt;b&gt;" in bot.render_alert("kaputt: <b>")


def test_alert_sendet(cfg, monkeypatch):
    gesendet = []
    monkeypatch.setattr(bot, "send", lambda _c, text, **_k: gesendet.append(text) or 1)
    assert bot.alert(cfg, "WebUntis antwortet nicht") == 0
    assert len(gesendet) == 1 and "Störung" in gesendet[0]


def test_alert_ruehrt_den_zustand_nicht_an(cfg, monkeypatch):
    """SICHERHEITSNETZ: Eine Stoermeldung darf den Vergleich des naechsten
    Laufs nicht verfaelschen."""
    def verboten(*_a, **_k):
        raise AssertionError("alert darf das nicht anfassen")

    monkeypatch.setattr(bot, "save_state", verboten)
    monkeypatch.setattr(bot, "load_state", verboten)
    monkeypatch.setattr(bot, "commit_state", verboten)
    monkeypatch.setattr(bot, "send", lambda *_a, **_k: 1)
    assert bot.alert(cfg, "kaputt") == 0


def test_alert_gibt_1_wenn_telegram_nicht_erreichbar(cfg, monkeypatch, capsys):
    def abgelehnt(*_a, **_k):
        raise TelegramConfigError("Token falsch")

    monkeypatch.setattr(bot, "send", abgelehnt)
    assert bot.alert(cfg, "kaputt") == 1
    assert "nicht zustellbar" in capsys.readouterr().err


def test_config_alert_braucht_kein_webuntis(env):
    """Der Wachhund meldet, dass nichts mehr laeuft -- er darf nicht selbst
    an fehlenden WebUntis-Werten scheitern."""
    for name in ("WEBUNTIS_SERVER", "WEBUNTIS_SCHOOL",
                 "WEBUNTIS_USERNAME", "WEBUNTIS_PASSWORD"):
        env.delenv(name)
    cfg = Config.from_env(telegram_only=True)
    assert cfg.telegram_chats == ("42",)
    assert cfg.untis_server == ""


def test_config_verlangt_webuntis_sonst_weiterhin(env):
    env.delenv("WEBUNTIS_PASSWORD")
    with pytest.raises(ConfigError, match="WEBUNTIS_PASSWORD"):
        Config.from_env()


def test_main_alert(cli, monkeypatch):
    gesehen = {}
    monkeypatch.setattr(bot, "alert",
                        lambda c, text, quelle: gesehen.update(text=text,
                                                               quelle=quelle) or 0)
    assert bot.main(["alert", "Lauf fehlgeschlagen", "--quelle", "Lauf 7"]) == 0
    assert gesehen == {"text": "Lauf fehlgeschlagen", "quelle": "Lauf 7"}


def test_main_alert_fordert_nur_telegram_an(cli, monkeypatch):
    """Der Unterbefehl muss VOR dem Lesen der Konfiguration feststehen."""
    monkeypatch.setattr(bot, "alert", lambda *_a, **_k: 0)
    bot.main(["alert", "kaputt"])
    assert cli["nur_telegram"] is True


def test_main_check_fordert_alles_an(cli, monkeypatch):
    monkeypatch.setattr(bot, "check_once",
                        lambda _c, dry_run=False: bot.Result(bot.OK))
    bot.main(["check"])
    assert cli["nur_telegram"] is False


def test_main_testmessage(cli, monkeypatch):
    monkeypatch.setattr(bot, "testmessage", lambda c: 0)
    assert bot.main(["testmessage"]) == 0


# ===========================================================================
#  Laufkette  (GitHub-API, nur mit Attrappen)
# ===========================================================================

#: Der Moment, in dem der Wachhund am 05.10. Alarm schlug.
VORFALL = dt.datetime(2026, 10, 5, 17, 22, 22, tzinfo=dt.UTC)
BERLIN = bot.zone_of("Europe/Berlin")
ZUGANG = bot.GitHubZugang("ghs_geheim123", "besitzer/untisnotification")


def gh_lauf(nummer, status="completed", fazit="success",
            ende="2026-10-05T15:37:59Z", modus="watch", event="workflow_dispatch"):
    """Ein Eintrag aus workflow_runs, wie die GitHub-API ihn liefert."""
    return {"run_number": nummer, "status": status,
            "conclusion": fazit if status == "completed" else None,
            "updated_at": ende, "event": event,
            "display_title": f"Stundenplan pruefen · {modus}"}


@pytest.mark.parametrize("status", ["in_progress", "queued", "pending",
                                    "waiting", "requested"])
def test_wachhund_laufender_oder_wartender_lauf_heisst_ruhig(status):
    """Laeuft oder wartet ein Lauf, lebt die Kette -- egal, wann der letzte
    endete. Ein Neustart hier waere harmlos, die Meldung dazu aber falsch."""
    laeufe = [gh_lauf(98, status=status), gh_lauf(96, ende="2026-10-05T01:00:00Z")]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "ruhig" and not befund.melden


def test_wachhund_erkennt_den_vorfall_vom_05_10():
    """SICHERHEITSNETZ: Genau die Lage vom 05.10. -- Lauf 96 endete um
    15:37:59 UTC erfolgreich, kein Nachfolger wartete. Der Wachhund muss
    die Kette neu anwerfen und das melden.

    Die Meldung nennt jetzt, seit wann die Kette stand (17:37 Berliner
    Zeit, 104 Minuten). Die alte sprach von "482 Minuten" -- gemessen ab
    dem AUSLOESEN von Lauf 96 um 09:20, nicht ab seinem Ende.

    Mutationstest: in wachhund_befund die letzte Rueckgabe von "neustart"
    auf "ruhig" aendern -> dieser Test muss rot werden.
    """
    laeufe = [gh_lauf(96), gh_lauf(95, ende="2026-10-05T10:12:40Z"),
              gh_lauf(94, fazit="cancelled", ende="2026-10-05T02:27:09Z")]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "neustart"
    assert befund.melden
    assert "17:37 Uhr" in befund.lage and "104 Minuten" in befund.lage


def test_wachhund_testnachricht_ist_kein_lebenszeichen():
    """SICHERHEITSNETZ: Der Fehler, den 2.7.0 behob, darf nicht
    zurueckkommen. Die Kette steht seit Stunden; eben endete eine
    Testnachricht. Zaehlte die als Lebenszeichen, schwiege der Wachhund
    genau an dem Tag, an dem jemand nach einem Aussetzer eine Testnachricht
    schickt.

    Mutationstest: in wachhund_befund "ist_kettenlauf(lauf) and" aus dem
    Filter fuer beendete Laeufe entfernen -> dieser Test muss rot werden.
    """
    laeufe = [gh_lauf(99, modus="testmessage", ende="2026-10-05T17:21:00Z"),
              gh_lauf(96)]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "neustart" and befund.melden


def test_wachhund_laufende_testnachricht_verdeckt_nur_ihre_minute():
    """Bewusst so: Fuer "laeuft gerade" zaehlt jeder Lauf. Eine laufende
    Testnachricht verschiebt den Neustart um eine Wachhund-Runde -- mehr
    nicht, denn eine Minute spaeter ist sie beendet und zaehlt nicht mehr."""
    laeufe = [gh_lauf(99, status="in_progress", modus="testmessage"), gh_lauf(96)]
    assert bot.wachhund_befund(laeufe, VORFALL, BERLIN).aktion == "ruhig"


def test_wachhund_wartet_nach_fehlschlag():
    """SICHERHEITSNETZ: Ein Dauerfehler (Passwort geaendert) soll keine
    Meldungsflut ausloesen. Der gescheiterte Lauf hat seine Stoermeldung
    schon geschickt; ein sofortiger Neustart braechte bei jeder
    Wachhund-Runde -- alle halbe Stunde -- die naechste.

    Mutationstest: in wachhund_befund die Pruefung gegen
    WACHHUND_FEHLERPAUSE entfernen -> dieser Test muss rot werden.
    """
    laeufe = [gh_lauf(98, fazit="failure", ende="2026-10-05T16:52:22Z")]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "warten" and not befund.melden


def test_wachhund_versucht_es_nach_der_pause_still_erneut():
    """Nach der Pause ein neuer Versuch -- aber ohne eigene Meldung:
    Scheitert der neue Lauf wieder, meldet er sich selbst."""
    laeufe = [gh_lauf(98, fazit="failure", ende="2026-10-05T14:00:00Z")]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "neustart" and not befund.melden


def test_wachhund_zeitlimit_zaehlt_als_fehlschlag():
    laeufe = [gh_lauf(98, fazit="timed_out", ende="2026-10-05T16:52:22Z")]
    assert bot.wachhund_befund(laeufe, VORFALL, BERLIN).aktion == "warten"


def test_wachhund_abgebrochener_lauf_ist_kein_fehlschlag():
    """So enden auch die wartenden Laeufe, die ein neuerer ersetzt -- und
    ein von Hand abgebrochener Lauf. Beides ist kein Fehlschlag mit
    Stoermeldung; steht die Kette danach, wird neu angeworfen und gemeldet."""
    laeufe = [gh_lauf(98, fazit="cancelled", ende="2026-10-05T15:00:00Z")]
    befund = bot.wachhund_befund(laeufe, VORFALL, BERLIN)
    assert befund.aktion == "neustart" and befund.melden


def test_wachhund_kulanz_direkt_nach_dem_ende():
    """Der Nachfolger eines eben beendeten Laufs kann in der API einen
    Moment spaeter erscheinen. Ohne Kulanz wuerfe der Wachhund dann eine
    zweite Kette an."""
    laeufe = [gh_lauf(98, ende="2026-10-05T17:18:00Z")]
    assert bot.wachhund_befund(laeufe, VORFALL, BERLIN).aktion == "ruhig"


def test_wachhund_ohne_laeufe_wirft_still_an():
    befund = bot.wachhund_befund([], VORFALL, BERLIN)
    assert befund.aktion == "neustart" and not befund.melden


def test_wachhund_nimmt_den_zuletzt_beendeten_nicht_den_ersten():
    """Die API sortiert nach Erstellung, nicht nach Ende. Ein frueh
    angelegter, aber spaet beendeter Lauf ist der juengste Stand."""
    laeufe = [gh_lauf(99, ende="2026-10-05T12:00:00Z"),
              gh_lauf(98, ende="2026-10-05T17:15:00Z")]
    assert bot.wachhund_befund(laeufe, VORFALL, BERLIN).aktion == "ruhig"


def test_wachhund_ohne_zeitzone_nennt_utc():
    befund = bot.wachhund_befund([gh_lauf(96)], VORFALL, None)
    assert "15:37 UTC" in befund.lage


@pytest.mark.parametrize("lauf,erwartet", [
    (gh_lauf(1, modus="watch"), True),
    (gh_lauf(1, modus="testmessage"), False),
    (gh_lauf(1, modus="selftest"), False),
    # Vor 2.9.0 stand der Modus nicht im Titel; geplant hiess Ueberwachung.
    ({"display_title": "Stundenplan pruefen", "event": "schedule"}, True),
    ({"display_title": "Stundenplan pruefen", "event": "workflow_dispatch"}, False),
])
def test_ist_kettenlauf(lauf, erwartet):
    assert bot.ist_kettenlauf(lauf) is erwartet


def test_run_name_passt_zur_erkennung_im_wachhund():
    """Der Lauftitel entsteht im Workflow, erkannt wird er in bot.py.
    Aendert jemand eine Seite, saehe der Wachhund keine Ueberwachung mehr."""
    vorlage = workflow(bot.KETTEN_WORKFLOW)["run-name"]
    ausdruck = re.search(r"\$\{\{.*?\}\}", vorlage).group(0)
    assert vorlage.replace(ausdruck, "watch").endswith(bot.KETTEN_TITEL)
    assert not vorlage.replace(ausdruck, "testmessage").endswith(bot.KETTEN_TITEL)


def test_kettenworkflow_gibt_es():
    """bot.py meldet Laeufe unter diesem Dateinamen an. Nach einer
    Umbenennung liefe jede Anmeldung ins Leere."""
    assert (WURZEL / ".github" / "workflows" / bot.KETTEN_WORKFLOW).is_file()


@pytest.mark.parametrize("sekunden,faellig", [
    (0, False), (19 * 60 + 59, False), (20 * 60, True), (330 * 60, True)])
def test_nachfolger_faellig(sekunden, faellig):
    assert bot.nachfolger_faellig(float(sekunden)) is faellig


class GitHubAttrappe:
    """Ersetzt requests.request und merkt sich jeden Aufruf."""

    def __init__(self, *antworten):
        self.antworten = list(antworten)
        self.aufrufe = []

    def __call__(self, method, url, json=None, params=None, timeout=None,
                 headers=None):
        self.aufrufe.append({"method": method, "url": url, "json": json,
                             "params": params, "headers": headers})
        antwort = self.antworten.pop(0)
        if isinstance(antwort, Exception):
            raise antwort
        return antwort


class GitHubAntwort:
    def __init__(self, payload=None, status=200):
        self._payload = payload
        self.status_code = status
        self.content = b"" if payload is None else b"{}"
        self.text = "" if payload is None else str(payload)

    def json(self):
        return self._payload


def kette_mit(monkeypatch, cfg, ergebnisse, minutes, anmelden):
    """watch_mit, aber mit Anmeldung. Gibt (Exit-Code, Durchlaeufe)."""
    uhr = Uhr()
    folge = list(ergebnisse)
    laeufe = []

    def fake_check(_cfg):
        laeufe.append(1)
        uhr.jetzt += 3
        return folge.pop(0) if folge else bot.Result(bot.OK)

    monkeypatch.setattr(bot, "check_once", fake_check)
    code = bot.watch(cfg, minutes, 300, sleeper=uhr.schlafe, clock=uhr,
                     anmelden=lambda: anmelden(len(laeufe), uhr.jetzt))
    return code, len(laeufe)


def test_watch_meldet_nachfolger_erst_nach_mindestlaufzeit(cfg, monkeypatch):
    """SICHERHEITSNETZ: Sturmschutz. Ein Lauf, der vor Minute 20 endet,
    meldet keinen Nachfolger an -- sonst wuerde aus einem Fehler, der jeden
    Lauf sofort beendet, eine Schleife im Minutentakt, jede Runde mit
    WebUntis-Anmeldung. Und ein langer Lauf meldet genau einmal an, beim
    ersten Durchlauf ab Minute 20.

    Mutationstest: in nachfolger_faellig die Laufzeit-Bedingung streichen
    -> dieser Test muss rot werden.
    """
    angemeldet = []
    kette_mit(monkeypatch, cfg, [], 15,
              lambda n, t: angemeldet.append((n, t)) or "main")
    assert angemeldet == []

    kette_mit(monkeypatch, cfg, [], 330,
              lambda n, t: angemeldet.append((n, t)) or "main")
    ((durchlauf, zeitpunkt),) = angemeldet
    assert durchlauf == 5                       # Minute 0, 5, 10, 15, 20
    assert zeitpunkt >= bot.NACHFOLGER_MINDESTLAUFZEIT


def test_watch_haelt_die_kette_auch_in_einer_stoerung(cfg, monkeypatch):
    """SICHERHEITSNETZ: Ein Lauf, der von Anfang an nur scheitert, meldet ab
    Minute 20 trotzdem seinen Nachfolger an. Bis 2.13 wartete er auf einen
    gelungenen Durchlauf -- am 21.12. kam keiner, und die Kette riss ab.
    Der Nachfolger soll genau das: weiterprobieren. Der Sturmschutz bleibt
    die Mindestlaufzeit.

    Mutationstest: in watch die Anmeldung an "result.status != FAILED"
    knuepfen -> dieser Test muss rot werden.
    """
    folge = [bot.Result(bot.FAILED, message="weg")] * 100
    angemeldet = []
    code, _ = kette_mit(monkeypatch, cfg, folge, 330,
                        lambda n, t: angemeldet.append(t) or "main")
    assert code == 0
    (zeitpunkt,) = angemeldet
    assert zeitpunkt >= bot.NACHFOLGER_MINDESTLAUFZEIT


def test_watch_anmeldefehler_stoert_die_ueberwachung_nicht(cfg, monkeypatch,
                                                           caplog):
    """SICHERHEITSNETZ: Scheitert die Anmeldung, laeuft die Ueberwachung
    weiter, und der naechste Durchlauf versucht es erneut. Die Kette ist
    Nebensache; ein API-Fehler darf nie den laufenden Lauf beenden.

    Mutationstest: in nachfolger_anmelden das try/except entfernen
    -> dieser Test muss rot werden.
    """
    versuche = []

    def wackelig(n, _t):
        versuche.append(n)
        if len(versuche) == 1:
            raise bot.GitHubError("POST dispatches -> HTTP 502: Bad Gateway")
        if len(versuche) == 2:
            raise KeyError("default_branch")     # auch Unerwartetes
        return "main"

    code, laeufe = kette_mit(monkeypatch, cfg, [], 120, wackelig)
    assert code == 0 and laeufe == 24
    assert versuche == [5, 6, 7]
    assert "HTTP 502" in caplog.text


def test_kette_anmelden_auf_dem_standardzweig(monkeypatch):
    """Immer auf dem Standard-Zweig, mit modus=watch und minuten als
    Zeichenkette -- workflow_dispatch lehnt Zahlen ab."""
    api = GitHubAttrappe(GitHubAntwort({"default_branch": "main"}),
                         GitHubAntwort(None, status=204))
    monkeypatch.setattr(bot.requests, "request", api)
    assert bot.kette_anmelden(ZUGANG) == "main"

    lesen, anmelden = api.aufrufe
    assert lesen["method"] == "GET"
    assert lesen["url"] == "https://api.github.com/repos/besitzer/untisnotification"
    assert anmelden["method"] == "POST"
    assert anmelden["url"].endswith("/actions/workflows/check-timetable.yml/dispatches")
    assert anmelden["json"] == {"ref": "main",
                                "inputs": {"modus": "watch", "minuten": "330"}}
    assert anmelden["headers"]["Authorization"] == "Bearer ghs_geheim123"


def test_nachfolger_anmelden_meldet_den_zweig(capsys):
    assert bot.nachfolger_anmelden(lambda: "main", 1234.0) is True
    assert "Nachfolger auf main angemeldet, nach 20 Minuten" in capsys.readouterr().out


def test_github_call_leakt_den_token_nicht(monkeypatch):
    """Der Token steht im Header, nicht in der URL. Trotzdem: Was in eine
    Stoermeldung wandern kann, wird nie ungefiltert gebaut."""
    api = GitHubAttrappe(bot.requests.exceptions.ConnectionError(
        f"Verbindung abgelehnt, Token {ZUGANG.token}"))
    monkeypatch.setattr(bot.requests, "request", api)
    with pytest.raises(bot.GitHubError) as fehler:
        bot.github_call(ZUGANG, "GET")
    assert ZUGANG.token not in str(fehler.value)


def test_github_call_unlesbare_fehlerantwort(monkeypatch):
    class Kaputt(GitHubAntwort):
        def json(self):
            raise ValueError("kein JSON")

    monkeypatch.setattr(bot.requests, "request",
                        GitHubAttrappe(Kaputt("<html>502</html>", status=502)))
    with pytest.raises(bot.GitHubError, match="HTTP 502"):
        bot.github_call(ZUGANG, "GET")


def test_github_zugang_aus_der_umgebung(monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    monkeypatch.setenv("GITHUB_API_URL", "https://ghe.example/api/v3/")
    zugang = bot.GitHubZugang.from_env()
    assert zugang == bot.GitHubZugang("t", "a/b", "https://ghe.example/api/v3")


def test_github_zugang_ohne_token(monkeypatch):
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    with pytest.raises(ConfigError, match="GITHUB_TOKEN"):
        bot.GitHubZugang.from_env()


@pytest.fixture
def wachhund_welt(monkeypatch):
    """Lauf-Historie, Anmeldung und Stoermeldung -- alles mitgeschrieben."""
    welt = {"laeufe": [], "anmelden_fehler": None, "angemeldet": 0,
            "meldungen": [], "zustand": "active"}

    def fake_call(_zugang, method, pfad="", payload=None, params=None):
        if pfad.endswith("/runs"):
            return {"workflow_runs": welt["laeufe"]}
        if pfad == f"actions/workflows/{bot.KETTEN_WORKFLOW}":
            return {"state": welt["zustand"]}
        raise AssertionError(f"unerwarteter Aufruf {method} {pfad}")

    def fake_anmelden(_zugang):
        if welt["anmelden_fehler"]:
            raise welt["anmelden_fehler"]
        welt["angemeldet"] += 1
        return "main"

    monkeypatch.setattr(bot, "github_call", fake_call)
    monkeypatch.setattr(bot, "kette_anmelden", fake_anmelden)
    monkeypatch.setattr(bot, "alert",
                        lambda _c, text, quelle="": welt["meldungen"].append(text) or 0)
    return welt


def test_wachhund_wirft_abgerissene_kette_an_und_meldet(cfg, wachhund_welt):
    wachhund_welt["laeufe"] = [gh_lauf(96, ende="2020-01-01T00:00:00Z")]
    assert bot.wachhund(cfg, ZUGANG) == 0
    assert wachhund_welt["angemeldet"] == 1
    (meldung,) = wachhund_welt["meldungen"]
    assert "neu angeworfen" in meldung and "nichts tun" in meldung


def test_wachhund_wirft_an_wenn_der_workflow_zustand_unklar_ist(cfg,
                                                               wachhund_welt,
                                                               monkeypatch):
    """Ist der Zustand des Workflows nicht abfragbar, versucht der Wachhund
    den Neustart trotzdem. Eine wacklige API darf die Kette nicht stehen
    lassen -- angehalten gilt sie nur, wenn GitHub das ausdruecklich sagt.

    Mutationstest: "zustand not in (None, ...)" zu "zustand != ..." machen
    -> dieser Test muss rot werden.
    """
    wachhund_welt["laeufe"] = [gh_lauf(96, ende="2020-01-01T00:00:00Z")]
    welt_call = bot.github_call

    def wackelig(zugang, method, pfad="", payload=None, params=None):
        if pfad == f"actions/workflows/{bot.KETTEN_WORKFLOW}":
            raise bot.GitHubError("GET -> HTTP 502: Bad Gateway")
        return welt_call(zugang, method, pfad, payload, params)

    monkeypatch.setattr(bot, "github_call", wackelig)
    assert bot.wachhund(cfg, ZUGANG) == 0
    assert wachhund_welt["angemeldet"] == 1


def test_wachhund_ruhig_tut_nichts(cfg, wachhund_welt):
    wachhund_welt["laeufe"] = [gh_lauf(97, status="in_progress")]
    assert bot.wachhund(cfg, ZUGANG) == 0
    assert wachhund_welt["angemeldet"] == 0 and wachhund_welt["meldungen"] == []


def test_wachhund_neustart_nach_fehlschlag_ohne_eigene_meldung(cfg, wachhund_welt):
    wachhund_welt["laeufe"] = [gh_lauf(98, fazit="failure",
                                       ende="2020-01-01T00:00:00Z")]
    assert bot.wachhund(cfg, ZUGANG) == 0
    assert wachhund_welt["angemeldet"] == 1 and wachhund_welt["meldungen"] == []


def test_wachhund_gescheiterter_neustart_ruft_nach_dem_menschen(cfg, wachhund_welt):
    """Kann der Wachhund die Kette nicht selbst anwerfen, bleibt nur der
    Handstart -- und die Anleitung dazu gehoert in die Meldung, denn wer
    sie auf dem Handy liest, hat das README nicht zur Hand."""
    wachhund_welt["laeufe"] = [gh_lauf(98, fazit="failure",
                                       ende="2020-01-01T00:00:00Z")]
    wachhund_welt["anmelden_fehler"] = bot.GitHubError("HTTP 403: verboten")
    assert bot.wachhund(cfg, ZUGANG) == 1
    (meldung,) = wachhund_welt["meldungen"]
    assert "gescheitert" in meldung and "Run workflow" in meldung


def test_wachhund_ohne_historie_ist_exit_1_ohne_meldung(cfg, monkeypatch):
    def kaputt(*_a, **_k):
        raise bot.GitHubError("HTTP 500")

    gemeldet = []
    monkeypatch.setattr(bot, "github_call", kaputt)
    monkeypatch.setattr(bot, "alert", lambda *a, **k: gemeldet.append(a) or 0)
    assert bot.wachhund(cfg, ZUGANG) == 1
    assert gemeldet == []


def test_main_wachhund_braucht_nur_telegram(cli, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_REPOSITORY", "a/b")
    monkeypatch.setattr(bot, "wachhund", lambda c, z, q: 0)
    assert bot.main(["wachhund"]) == 0
    assert cli["nur_telegram"] is True


def ketten_schritte():
    kette = workflow(bot.KETTEN_WORKFLOW)
    (job,) = kette["jobs"].values()
    return kette, {s.get("name"): (i, s) for i, s in enumerate(job["steps"])}


def test_nur_die_ueberwachung_meldet_einen_nachfolger_an():
    """SICHERHEITSNETZ: --kette gehoert genau an den watch-Aufruf. Bekaeme
    ihn auch selftest oder testmessage, setzte eine Testnachricht eine
    zweite Kette in Gang; fehlte er bei watch, hinge die Kette wieder
    allein am Zeitplaner -- wie vor dem 05.10.

    Mutationstest: im Workflow "--kette" vom watch-Aufruf streichen -> dieser
    Test muss rot werden.
    """
    kette, schritte = ketten_schritte()
    _, ueberwachen = schritte["Ueberwachen"]
    # Nur Befehlszeilen -- der Kommentar daneben darf "--kette" erklaeren.
    skript = "\n".join(z for z in ueberwachen["run"].splitlines()
                       if not z.strip().startswith("#"))

    watch_aufruf = skript[skript.index("python bot.py watch"):]
    watch_aufruf = watch_aufruf[:watch_aufruf.index(";;")]
    assert "--kette" in watch_aufruf
    assert skript.count("--kette") == 1
    assert ueberwachen["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert kette["permissions"]["actions"] == "write"
    # Der fruehere Schritt am Lauf-Ende ist weg -- zwei Anmeldungen je Lauf
    # ersetzten einander nur gegenseitig.
    assert not any("bot.py nachfolger" in s.get("run", "")
                   for _, s in schritte.values())


def test_dependabot_nur_fuer_die_actions():
    """Die Tests pruefen WebUntis nur mit Attrappen. Ein automatischer Pull
    Request auf eine neue webuntis-Version waere gruen und koennte trotzdem
    den Betrieb brechen -- die Obergrenze in requirements.txt hebt ein
    Mensch, nach einem echten selftest."""
    import yaml

    konfig = yaml.safe_load((WURZEL / ".github" / "dependabot.yml")
                            .read_text(encoding="utf-8"))
    assert [u["package-ecosystem"] for u in konfig["updates"]] == ["github-actions"]


def test_nur_die_ueberwachung_beantwortet_befehle():
    """Zwei gleichzeitige getUpdates-Abholer verdraengen einander (HTTP 409).
    --befehle gehoert deshalb genau an den watch-Aufruf der Kette."""
    _, schritte = ketten_schritte()
    befehle = [z for z in schritte["Ueberwachen"][1]["run"].splitlines()
               if not z.strip().startswith("#") and "--befehle" in z]
    assert len(befehle) == 1 and "python bot.py watch" in befehle[0]


def test_wachhund_workflow_darf_neu_anwerfen():
    wachhund = workflow("watchdog.yml")
    assert wachhund["permissions"]["actions"] == "write"
    (job,) = wachhund["jobs"].values()
    assert any("bot.py wachhund" in s.get("run", "") for s in job["steps"])


def test_wachhund_laesst_bewusst_angehaltenen_workflow_in_ruhe(cfg, wachhund_welt):
    """Wer den Bot anhalten will, deaktiviert den Workflow. Der Wachhund
    darf dann weder anwerfen noch jede halbe Stunde Alarm schlagen."""
    wachhund_welt["laeufe"] = [gh_lauf(96, ende="2020-01-01T00:00:00Z")]
    wachhund_welt["zustand"] = "disabled_manually"
    assert bot.wachhund(cfg, ZUGANG) == 0
    assert wachhund_welt["angemeldet"] == 0 and wachhund_welt["meldungen"] == []


def test_wachhund_meldet_von_github_abgeschalteten_workflow(cfg, wachhund_welt):
    wachhund_welt["laeufe"] = [gh_lauf(96, ende="2020-01-01T00:00:00Z")]
    wachhund_welt["zustand"] = "disabled_inactivity"
    bot.wachhund(cfg, ZUGANG)
    assert wachhund_welt["angemeldet"] == 0
    (meldung,) = wachhund_welt["meldungen"]
    assert "Enable workflow" in meldung


def test_wachhund_alter_handstart_zaehlt_als_ueberwachung():
    """Der Uebergang: Lauf 97 wurde am 05.10. von Hand neu gestartet, noch
    ohne Modus im Titel. Endet er ohne Nachfolger, muss der Wachhund SEIN
    Ende nennen -- nicht das von Lauf 96, fuenf Stunden frueher."""
    alter_handstart = {"run_number": 97, "status": "completed",
                       "conclusion": "success", "event": "workflow_dispatch",
                       "display_title": "Stundenplan pruefen",
                       "run_started_at": "2026-10-05T17:23:44Z",
                       "updated_at": "2026-10-05T22:50:00Z"}
    laeufe = [alter_handstart, gh_lauf(96, event="schedule")]
    befund = bot.wachhund_befund(laeufe, dt.datetime(2026, 10, 6, 0, 0, tzinfo=dt.UTC),
                                 BERLIN)
    assert "00:50 Uhr" in befund.lage


def test_wachhund_alte_testnachricht_ist_keine_ueberwachung():
    alte_testnachricht = {"display_title": "Stundenplan pruefen",
                          "event": "workflow_dispatch",
                          "run_started_at": "2026-10-05T12:00:00Z",
                          "updated_at": "2026-10-05T12:01:10Z"}
    assert bot.ist_kettenlauf(alte_testnachricht) is False


@pytest.mark.parametrize("antwort", [
    GitHubAntwort({}),                         # kein default_branch
    GitHubAntwort(["kein", "objekt"]),         # Liste statt Objekt
])
def test_kette_anmelden_unerwartete_antwort_ist_github_error(monkeypatch, antwort):
    """Nur GitHubError faengt der Wachhund ab und schickt dann die Anleitung
    zum Handstart. Ein KeyError liesse ihn stumm abstuerzen -- genau dann,
    wenn die Kette steht."""
    monkeypatch.setattr(bot.requests, "request", GitHubAttrappe(antwort))
    with pytest.raises(bot.GitHubError):
        bot.kette_anmelden(ZUGANG)


def test_github_call_kaputtes_json_ist_github_error(monkeypatch):
    class KaputtesJson(GitHubAntwort):
        def json(self):
            raise ValueError("kein JSON")

    monkeypatch.setattr(bot.requests, "request",
                        GitHubAttrappe(KaputtesJson({"x": 1}, status=200)))
    with pytest.raises(bot.GitHubError, match="unlesbare Antwort"):
        bot.github_call(ZUGANG, "GET")


# ===========================================================================
#  Befehle aus Telegram: /today, /tomorrow
# ===========================================================================

def test_tagesuebersicht_fasst_doppelstunden_zusammen():
    stunden = [lesson(start="07:40", end="08:25", rooms=("R101",), uid=1),
               lesson(start="08:30", end="09:15", rooms=("R101",), uid=2),
               lesson(start="09:35", end="10:20", subjects=("D",), uid=3)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "<b>📅 Montag, 14.09.</b>" in text
    assert "<b>1./2.</b> 07:40–09:15 · <b>M</b> · R101" in text
    assert "<b>3.</b> 09:35–10:20 · <b>D</b>" in text
    assert "3 Stunden" in text


def test_tagesuebersicht_drei_stunden_am_stueck():
    stunden = [lesson(start=a, end=e, uid=i) for i, (a, e, _n)
               in enumerate(RASTER[0][:3])]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "<b>1.–3.</b> 07:40–10:20" in text


def test_tagesuebersicht_freistunde_trennt():
    """Mathe in der 1. und 3. Stunde ist keine Doppelstunde -- dazwischen
    liegt eine Freistunde, die sonst aus der Uebersicht verschwaende."""
    stunden = [lesson(start="07:40", end="08:25", uid=1),
               lesson(start="09:35", end="10:20", uid=3)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "<b>1.</b> 07:40–08:25" in text and "<b>3.</b> 09:35–10:20" in text
    assert "1./3." not in text and "07:40–10:20" not in text


def test_tagesuebersicht_ohne_raster_nur_uhrzeiten():
    """Ohne Raster ist "lueckenlos" nicht erkennbar -- also wird nie
    zusammengefasst, und es gibt keine Stundennummern."""
    stunden = [lesson(start="07:40", end="08:25", uid=1),
               lesson(start="08:30", end="09:15", uid=2)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14))
    assert "▫️ 07:40–08:25 · <b>M</b>" in text
    assert "▫️ 08:30–09:15 · <b>M</b>" in text
    assert "1./2." not in text


def test_tagesuebersicht_raumwechsel_trennt_die_doppelstunde():
    """Sonst stuende nur der erste Raum da -- und man saesse in der zweiten
    Stunde im falschen."""
    stunden = [lesson(start="07:40", end="08:25", rooms=("R1",), uid=1),
               lesson(start="08:30", end="09:15", rooms=("R2",), uid=2)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "<b>1.</b> 07:40–08:25 · <b>M</b> · R1" in text
    assert "<b>2.</b> 08:30–09:15 · <b>M</b> · R2" in text


def test_tagesuebersicht_trennt_parallelkurse():
    stunden = [lesson(start="07:40", end="08:25", subjects=("Sp",), group="A", uid=1),
               lesson(start="08:30", end="09:15", subjects=("Sp",), group="B", uid=2)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert text.count("<b>Sp</b>") == 2


def test_tagesuebersicht_markiert_ausfall_und_aenderung():
    stunden = [lesson(start="07:40", end="08:25", status=CANCELLED,
                      note="Lehrkraft erkrankt", uid=1),
               lesson(start="08:30", end="09:15", subjects=("E",),
                      status=bot.IRREGULAR, uid=2)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "❌ <b>1.</b> 07:40–08:25 · <s>M</s> — entfällt" in text
    assert "    <i>Lehrkraft erkrankt</i>" in text
    assert "⚠️ <b>2.</b> 08:30–09:15 · <b>E</b> — geändert" in text
    assert "2 Stunden · 1 entfällt · 1 geändert" in text


def test_tagesuebersicht_escaped_html():
    stunden = [lesson(subjects=(), note="Exkursion <Museum> & mehr", uid=1)]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert "Exkursion &lt;Museum&gt; &amp; mehr" in text
    assert "<Museum>" not in text
    # Ohne Fach ist der Infotext der Titel -- nicht noch einmal darunter.
    assert text.count("Exkursion") == 1


def test_tagesuebersicht_leerer_tag_und_fremde_tage():
    morgen = [lesson(date=DI, uid=1)]
    text = bot.tagesuebersicht(morgen, dt.date(2026, 9, 14), RASTER,
                               dt.datetime(2026, 9, 14, 7, 5))
    assert text == ("<b>📅 Montag, 14.09.</b>\nKeine Stunden im Plan.\n"
                    "<i>Stand 07:05 Uhr</i>")


def test_tagesuebersicht_einzahl_und_stand():
    text = bot.tagesuebersicht([lesson()], dt.date(2026, 9, 14), RASTER,
                               dt.datetime(2026, 9, 14, 7, 5))
    assert text.endswith("<i>1 Stunde</i>\n<i>Stand 07:05 Uhr</i>")


def test_tagesuebersicht_passt_durch_split():
    stunden = [lesson(start=a, end=e, subjects=(f"F{i}",), note="x" * 200, uid=i)
               for i, (a, e, _n) in enumerate(RASTER[0])]
    text = bot.tagesuebersicht(stunden, dt.date(2026, 9, 14), RASTER)
    assert bot.split(text) == [text]


FR, SA, SO = dt.date(2026, 9, 18), dt.date(2026, 9, 19), dt.date(2026, 9, 20)
NAECHSTER_MO = "2026-09-21"


def test_naechster_schultag_morgen_ist_schule():
    stunden = [lesson(date=DI, uid=1), lesson(date=MI, uid=2)]
    assert bot.naechster_schultag(stunden, dt.date(2026, 9, 15)) == dt.date(2026, 9, 15)


def test_naechster_schultag_springt_uebers_wochenende():
    stunden = [lesson(date=NAECHSTER_MO, uid=1)]
    assert bot.naechster_schultag(stunden, SA) == dt.date(2026, 9, 21)


def test_naechster_schultag_ausfall_zaehlt_als_schultag():
    """Faellt morgen alles aus, ist genau das die Antwort -- nicht der Plan
    von uebermorgen, sonst ginge der Ausfall unter."""
    stunden = [lesson(date=DI, status=CANCELLED, uid=1), lesson(date=MI, uid=2)]
    assert bot.naechster_schultag(stunden, dt.date(2026, 9, 15)) == dt.date(2026, 9, 15)


def test_naechster_schultag_schaut_nur_eine_woche_voraus():
    """In den Ferien kein Plan von in zwei Wochen: dann bleibt es bei morgen."""
    weit = SA + dt.timedelta(days=bot.SCHULTAG_SUCHE)
    knapp = SA + dt.timedelta(days=bot.SCHULTAG_SUCHE - 1)
    assert bot.naechster_schultag([lesson(date=weit.isoformat())], SA) == SA
    assert bot.naechster_schultag([lesson(date=knapp.isoformat())], SA) == knapp
    assert bot.naechster_schultag([], SA) == SA


def test_morgenuebersicht_zeigt_morgen():
    stunden = [lesson(date=DI, uid=1), lesson(date=MI, subjects=("E",), uid=2)]
    text = bot.morgenuebersicht(stunden, dt.date(2026, 9, 15), RASTER,
                                dt.datetime(2026, 9, 14, 20, 15))
    assert text.startswith("<b>📅 Dienstag, 15.09.</b>")
    assert "<b>M</b>" in text and "<b>E</b>" not in text
    assert "nächste Schultag" not in text
    assert "Stand 20:15 Uhr" in text


def test_morgenuebersicht_freitagabend_zeigt_montag_mit_hinweis():
    stunden = [lesson(date=NAECHSTER_MO, uid=1)]
    text = bot.morgenuebersicht(stunden, SA, RASTER)
    assert text.startswith("<i>Morgen stehen keine Stunden im Plan. "
                           "Der nächste Schultag:</i>\n\n<b>📅 Montag, 21.09.</b>")
    assert "<b>1.</b> 07:40–08:25 · <b>M</b>" in text


def test_morgenuebersicht_ferien_ohne_hinweis():
    text = bot.morgenuebersicht([], SA, RASTER)
    assert text == "<b>📅 Samstag, 19.09.</b>\nKeine Stunden im Plan."


UNIX_JETZT = 1_800_000_000.0


def update(nummer, text, chat=42, alter=5, art="message"):
    return {"update_id": nummer,
            art: {"message_id": nummer, "date": UNIX_JETZT - alter,
                  "chat": {"id": chat, "type": "private"}, "text": text}}


def test_befehle_aus_liest_today():
    abholung = bot.befehle_aus([update(10, "/today")], ("42",), UNIX_JETZT)
    assert abholung.befehle == (("42", "today"),)
    assert abholung.offset == 11


def test_befehle_aus_nur_aus_eingetragenen_chats():
    """SICHERHEITSNETZ: Den Bot kann jeder Telegram-Nutzer finden und
    anschreiben. Den Stundenplan abfragen duerfen trotzdem nur die Chats aus
    TELEGRAM_CHAT_ID -- sonst laege er fuer jeden Fremden offen.

    Mutationstest: in befehle_aus die Pruefung "chat not in erlaubt"
    streichen -> dieser Test muss rot werden.
    """
    abholung = bot.befehle_aus([update(10, "/today", chat=999),
                                update(11, "/today", chat=-100123)],
                               ("42", "-100123"), UNIX_JETZT)
    assert abholung.befehle == (("-100123", "today"),)
    assert abholung.fremde == ("999",)
    assert abholung.offset == 12            # auch ueber das ignorierte hinweg


def test_befehle_aus_ignoriert_alte_befehle():
    """Ein "/today" von gestern Abend, abgeholt nach einem Kettenabriss,
    bekaeme sonst heute die falsche Antwort. Quittiert wird es trotzdem."""
    abholung = bot.befehle_aus(
        [update(10, "/today", alter=bot.BEFEHL_MAX_ALTER + 1)], ("42",), UNIX_JETZT)
    assert abholung.befehle == () and abholung.offset == 11

    abholung = bot.befehle_aus(
        [update(11, "/today", alter=bot.BEFEHL_MAX_ALTER - 1)], ("42",), UNIX_JETZT)
    assert abholung.befehle == (("42", "today"),)


@pytest.mark.parametrize("text,befehl", [
    ("/today", "today"), ("/TODAY", "today"), ("/today@MeinUntisBot", "today"),
    ("/today bitte", "today"), ("/heute", "today"), ("/start", "start"),
    ("/tomorrow", "tomorrow"), ("/Tomorrow@MeinUntisBot", "tomorrow"),
    ("/morgen", "tomorrow"), ("/", "")])
def test_befehle_aus_schreibweisen(text, befehl):
    abholung = bot.befehle_aus([update(1, text)], ("42",), UNIX_JETZT)
    assert abholung.befehle == (("42", befehl),)


def test_befehle_aus_ignoriert_nicht_befehle():
    updates = [update(1, "hallo"), update(2, "/today", art="edited_message"),
               {"update_id": 3, "message": {"chat": {"id": 42}, "date": UNIX_JETZT}},
               {"kein": "update"}, update(4, "/today")]
    abholung = bot.befehle_aus(updates, ("42",), UNIX_JETZT)
    assert abholung.befehle == (("42", "today"),)
    assert abholung.offset == 5


def test_befehle_aus_doppelt_getippt_einmal_beantwortet():
    abholung = bot.befehle_aus([update(1, "/today"), update(2, "/heute")],
                               ("42",), UNIX_JETZT)
    assert abholung.befehle == (("42", "today"),)


class TelegramWelt:
    """Ersetzt telegram_call fuers Postfach, mit stellbarer Uhr."""

    def __init__(self, *abholungen, fehler=None):
        self.abholungen = list(abholungen)
        self.fehler = fehler
        self.uhr = Uhr()
        self.aufrufe = []
        self.gesendet = []
        self.knoepfe = []                     # reply_markup je gesendeter Nachricht
        self.bearbeitet = []
        self.geschlafen = []

    def __call__(self, _token, method, payload, timeout=None, attempts=None):
        self.aufrufe.append((method, dict(payload)))
        if method == "sendMessage":
            if self.fehler and payload["chat_id"] in self.fehler:
                raise bot.TelegramError("sendMessage -> 502")
            self.gesendet.append((payload["chat_id"], payload["text"]))
            self.knoepfe.append(payload.get("reply_markup"))
            return {}
        if method == "editMessageText":
            if self.fehler == "bearbeiten":
                raise bot.TelegramConfigError(
                    "editMessageText -> 400: Bad Request: message can't be edited")
            if self.fehler == "unveraendert":
                raise bot.TelegramConfigError(
                    "editMessageText -> 400: Bad Request: message is not modified")
            self.bearbeitet.append((payload["chat_id"], payload["message_id"],
                                    payload["text"], payload.get("reply_markup")))
            return {}
        if method in ("setMyCommands", "answerCallbackQuery"):
            return True
        if method == "getUpdates":
            if self.fehler == "getUpdates":
                raise bot.TelegramError("getUpdates -> 409: Conflict")
            if payload.get("timeout"):
                self.uhr.jetzt += 1           # eine Abholung dauert
                if not self.abholungen:
                    self.uhr.jetzt += payload["timeout"] - 1
            return self.abholungen.pop(0) if self.abholungen else []
        raise AssertionError(method)

    def schlafe(self, sekunden):
        self.geschlafen.append(sekunden)
        self.uhr.jetzt += sekunden

    def postfach(self, cfg):
        return bot.Postfach(cfg, uhr=self.uhr, wanduhr=lambda: UNIX_JETZT,
                            schlaf=self.schlafe)


@pytest.fixture
def telegram_welt(monkeypatch):
    def bauen(*abholungen, fehler=None):
        welt = TelegramWelt(*abholungen, fehler=fehler)
        monkeypatch.setattr(bot, "telegram_call", welt)
        monkeypatch.setattr(
            bot, "tagesantwort", lambda _cfg, tag, _jetzt, morgen=False: (
                ["<b>📅 Dienstag</b>" if morgen else "<b>📅 Montag</b>"],
                bot.tag_knoepfe(tag)))
        monkeypatch.setattr(
            bot, "wochenantwort", lambda _cfg, montag, _jetzt: (
                [f"<b>🗓 Woche {montag}</b>"], bot.woche_knoepfe(montag)))
        return welt
    return bauen


def test_postfach_beantwortet_today_im_richtigen_chat(cfg, telegram_welt):
    welt = telegram_welt([update(7, "/today")])
    mehrere = dataclasses.replace(cfg, telegram_chats=("42", "77"))
    welt.postfach(mehrere).warten(300)
    assert welt.gesendet == [("42", "<b>📅 Montag</b>")]
    # Sofort quittiert, damit ein Nachfolger nicht noch einmal antwortet.
    assert ("getUpdates", {"offset": 8, "timeout": 0}) in welt.aufrufe


def test_postfach_beantwortet_tomorrow_mit_morgen(cfg, telegram_welt):
    welt = telegram_welt([update(7, "/tomorrow"), update(8, "/today")])
    welt.postfach(cfg).warten(120)
    assert welt.gesendet == [("42", "<b>📅 Dienstag</b>"), ("42", "<b>📅 Montag</b>")]


def test_postfach_beantwortet_unbekanntes_mit_hilfe(cfg, telegram_welt):
    welt = telegram_welt([update(7, "/start")])
    welt.postfach(cfg).warten(120)
    ((chat, text),) = welt.gesendet
    assert chat == "42" and "/today" in text


def test_hilfe_nennt_jeden_befehl():
    """Wer /start schreibt, soll jeden Befehl aus dem Menue auch in der
    Hilfe finden -- ein neuer Befehl darf dort nicht fehlen."""
    for befehl, beschreibung in bot.BEFEHLE.items():
        assert f"/{befehl} – {beschreibung}" in bot.HILFE
    assert set(bot.BEFEHL_ALIAS.values()) <= set(bot.BEFEHLE)


def test_postfach_haelt_die_wartezeit_ein(cfg, telegram_welt):
    """SICHERHEITSNETZ: Das Postfach ersetzt den Schlaf zwischen zwei
    Pruefungen -- es darf den Takt nicht verschieben. Kehrte es zu frueh
    zurueck, fragte der Bot WebUntis oefter als gewollt; zu spaet, und eine
    Aenderung kaeme spaeter an.

    Mutationstest: in Postfach.warten nach dem ersten _abholen() mit return
    aussteigen -> dieser Test muss rot werden.
    """
    welt = telegram_welt([update(7, "/today")], [], [])
    welt.postfach(cfg).warten(1800)
    assert welt.uhr.jetzt == pytest.approx(1800)
    # Lange Abholungen statt vieler kurzer: hoechstens eine je LANGPOLL.
    abholungen = [a for a in welt.aufrufe
                  if a[0] == "getUpdates" and a[1].get("timeout")]
    assert len(abholungen) <= 1800 / bot.LANGPOLL + 3
    assert all(a[1]["timeout"] <= bot.LANGPOLL for a in abholungen)


def test_postfach_unter_einer_sekunde_keine_anfrage(cfg, telegram_welt):
    welt = telegram_welt()
    welt.postfach(cfg).warten(0.5)
    assert welt.aufrufe == [] and welt.geschlafen == [0.5]


def test_postfach_stoert_die_ueberwachung_nie(cfg, telegram_welt):
    """SICHERHEITSNETZ: Klemmt das Postfach (Webhook gesetzt, zweiter Abholer,
    Netz weg), wird geschlafen wie frueher -- ohne Ausnahme, ohne Schleife
    aus Fehlanfragen, und nach POSTFACH_FEHLERGRENZE Fehlern gar nicht mehr
    gefragt.

    Mutationstest: in Postfach.warten das try/except um _abholen()
    entfernen -> dieser Test muss rot werden.
    """
    welt = telegram_welt(fehler="getUpdates")
    postfach = welt.postfach(cfg)
    postfach.warten(1800)
    postfach.warten(1800)
    assert welt.uhr.jetzt == pytest.approx(3600)
    fehlversuche = [a for a in welt.aufrufe if a[0] == "getUpdates"]
    assert len(fehlversuche) == bot.POSTFACH_FEHLERGRENZE
    assert postfach.aktiv is False
    # Zwischen den Fehlversuchen Pausen: Eine kurze Stoerung (zweiter
    # Abholer waehrend der Uebergabe, Netz-Wackler) soll das Postfach nicht
    # in Sekunden fuer den ganzen Lauf abschalten.
    assert welt.geschlafen[:bot.POSTFACH_FEHLERGRENZE - 1] == [30.0] * (
        bot.POSTFACH_FEHLERGRENZE - 1)


def test_watch_mit_kaputtem_postfach_ueberwacht_weiter(cfg, monkeypatch,
                                                      telegram_welt):
    welt = telegram_welt(fehler="getUpdates")
    laeufe = []

    def fake_check(_cfg):
        laeufe.append(1)
        welt.uhr.jetzt += 3
        return bot.Result(bot.OK)

    monkeypatch.setattr(bot, "check_once", fake_check)
    code = bot.watch(cfg, 55, 300, sleeper=welt.postfach(cfg).warten,
                     clock=welt.uhr)
    assert code == 0 and len(laeufe) == 11


def test_postfach_ein_fehlgeschlagener_versand_kostet_nicht_den_naechsten(
        cfg, telegram_welt):
    welt = telegram_welt([update(7, "/today", chat=42),
                          update(8, "/today", chat=77)], fehler={"42"})
    welt.postfach(dataclasses.replace(cfg, telegram_chats=("42", "77"))).warten(60)
    assert welt.gesendet == [("77", "<b>📅 Montag</b>")]


def test_postfach_setzt_das_befehlsmenue_einmal(cfg, telegram_welt):
    welt = telegram_welt()
    postfach = welt.postfach(cfg)
    postfach.warten(120)
    postfach.warten(120)
    menues = [a for a in welt.aufrufe if a[0] == "setMyCommands"]
    assert menues == [("setMyCommands", {"commands": [
        {"command": k, "description": v} for k, v in bot.BEFEHLE.items()]})]
    assert list(bot.BEFEHLE) == ["today", "tomorrow", "week", "day", "status"]
    # Telegrams Regeln fuer das Menue: klein, kurz, ohne Sonderzeichen.
    for befehl, beschreibung in bot.BEFEHLE.items():
        assert re.fullmatch(r"[a-z0-9_]{1,32}", befehl) and len(beschreibung) <= 256


def test_tagesantwort_frisch_aus_webuntis(cfg, monkeypatch):
    monkeypatch.setattr(bot, "Untis", FakeUntis(
        [lesson(rooms=("R1",)), lesson(date=DI, uid=2)], periods=RASTER))
    (text,), knoepfe = bot.tagesantwort(cfg, dt.date(2026, 9, 14),
                                         dt.datetime(2026, 9, 14, 6, 50))
    assert "<b>1.</b> 07:40–08:25 · <b>M</b> · R1" in text
    assert "1 Stunde" in text and "Stand 06:50 Uhr" in text
    assert knoepfe == bot.tag_knoepfe(dt.date(2026, 9, 14))


def test_tagesantwort_ferien(cfg, monkeypatch):
    monkeypatch.setattr(bot, "Untis",
                        FakeUntis(fehler=bot.NothingToDo("Wochenende")))
    (text,), _ = bot.tagesantwort(cfg, SA, dt.datetime(2026, 9, 19, 9, 0))
    assert "Keine Stunden im Plan." in text


def test_tagesantwort_webuntis_weg(cfg, monkeypatch):
    monkeypatch.setattr(bot, "Untis",
                        FakeUntis(fehler=bot.UntisError("Server weg")))
    jetzt = dt.datetime(2026, 9, 14, 6, 50)
    for antwort in (bot.tagesantwort(cfg, SA, jetzt),
                    bot.tagesantwort(cfg, SA, jetzt, morgen=True),
                    bot.wochenantwort(cfg, dt.date(2026, 9, 14), jetzt)):
        assert antwort == ([bot.WEBUNTIS_WEG], None)


def test_tagesantwort_heute_nur_einen_tag(cfg, monkeypatch):
    untis = FakeUntis([lesson()], periods=RASTER)
    monkeypatch.setattr(bot, "Untis", untis)
    bot.tagesantwort(cfg, dt.date(2026, 9, 14), dt.datetime(2026, 9, 14, 6, 50))
    assert untis.abrufe == [(dt.date(2026, 9, 14), dt.date(2026, 9, 14))]


def test_tagesantwort_morgen_holt_eine_woche(cfg, monkeypatch):
    """Ein Abruf fuer morgen und die Tage danach: Ist morgen frei, steht der
    naechste Schultag schon in derselben Antwort -- und die Knoepfe
    blaettern von dem Tag aus, der zu sehen ist."""
    untis = FakeUntis([lesson(date=NAECHSTER_MO, rooms=("R1",))], periods=RASTER)
    monkeypatch.setattr(bot, "Untis", untis)
    (text,), knoepfe = bot.tagesantwort(cfg, SA, dt.datetime(2026, 9, 18, 21, 30),
                                         morgen=True)
    assert untis.abrufe == [(SA, SA + dt.timedelta(days=bot.SCHULTAG_SUCHE - 1))]
    assert "Der nächste Schultag" in text and "Montag, 21.09." in text
    assert "<b>1.</b> 07:40–08:25 · <b>M</b> · R1" in text
    assert "Stand 21:30 Uhr" in text
    assert knoepfe == bot.tag_knoepfe(dt.date(2026, 9, 21))


def test_tagesantwort_morgen_in_den_ferien(cfg, monkeypatch):
    monkeypatch.setattr(bot, "Untis",
                        FakeUntis(fehler=bot.NothingToDo("Ferien")))
    (text,), _ = bot.tagesantwort(cfg, SA, dt.datetime(2026, 9, 18, 21, 30),
                                  morgen=True)
    assert text.startswith("<b>📅 Samstag, 19.09.</b>\nKeine Stunden im Plan.")


def test_wochenantwort_holt_die_ganze_woche(cfg, monkeypatch):
    untis = FakeUntis([lesson(), lesson(date=DI, uid=2)], periods=RASTER)
    monkeypatch.setattr(bot, "Untis", untis)
    montag = dt.date(2026, 9, 14)
    teile, knoepfe = bot.wochenantwort(cfg, montag, dt.datetime(2026, 9, 13, 18, 0))
    assert untis.abrufe == [(montag, montag + dt.timedelta(days=6))]
    assert "Woche vom 14.09. bis 18.09." in teile[0]
    assert knoepfe == bot.woche_knoepfe(montag)


# ===========================================================================
#  Woche, einzelne Tage, Knoepfe
# ===========================================================================

@pytest.mark.parametrize("text,erwartet", [
    ("/day freitag", ("day", "freitag")), ("/tag@MeinBot 14.10.", ("day", "14.10.")),
    ("/woche", ("week", "")), ("/WEEK  21.09. ", ("week", "21.09.")),
    ("Woche", ("week", "")), ("heute", ("today", "")), (" Status ", ("status", "")),
    ("Morgen", ("tomorrow", "")), ("hallo", None), ("Heute ist Sport", None),
    ("/", ("", ""))])
def test_befehl_aus_text(text, erwartet):
    assert bot.befehl_aus_text(text) == erwartet


def test_befehle_aus_nimmt_die_tastatur_ohne_schraegstrich():
    abholung = bot.befehle_aus([update(1, "Woche"), update(2, "na?")], ("42",),
                               UNIX_JETZT)
    assert abholung.befehle == (("42", "week"),) and abholung.offset == 3


def knopfdruck(nummer, daten, chat=42, nachricht=77, alter=5):
    return {"update_id": nummer, "callback_query": {
        "id": f"cb{nummer}", "data": daten,
        "message": {"message_id": nachricht, "date": UNIX_JETZT - alter,
                    "chat": {"id": chat, "type": "private"}}}}


def test_befehle_aus_liest_knoepfe():
    """Ein Knopf traegt seine Nachricht mit, damit sie bearbeitet statt neu
    geschickt wird -- und gilt ohne Altersgrenze: Das Datum gehoert zur
    Nachricht, nicht zum Druck."""
    abholung = bot.befehle_aus(
        [knopfdruck(5, "day:2026-10-14", alter=3 * 24 * 3600)], ("42",), UNIX_JETZT)
    assert abholung.auftraege == (
        bot.Auftrag("42", "day", "2026-10-14", nachricht=77, rueckruf="cb5"),)
    assert abholung.offset == 6


def test_befehle_aus_knoepfe_nur_aus_eingetragenen_chats():
    abholung = bot.befehle_aus([knopfdruck(5, "day:2026-10-14", chat=999)],
                               ("42",), UNIX_JETZT)
    assert abholung.auftraege == () and abholung.fremde == ("999",)


@pytest.mark.parametrize("text,erwartet", [
    ("montag", "2026-09-21"), ("Mo", "2026-09-21"), ("mi", "2026-09-16"),
    ("Mittwoch", "2026-09-16"), ("do.", "2026-09-17"), ("so", "2026-09-20"),
    ("morgen", "2026-09-17"), ("Übermorgen", "2026-09-18"), ("heute", "2026-09-16"),
    ("14.10.", "2026-10-14"), ("1.9", "2026-09-01"), ("14.10.27", "2027-10-14"),
    ("14.10.2027", "2027-10-14"), ("2026-10-14", "2026-10-14"),
    ("30.02.", None), ("31.4.2026", None), ("quatsch", None), ("", None),
    ("m", None), ("1", None)])
def test_tag_aus(text, erwartet):
    heute = dt.date(2026, 9, 16)                        # ein Mittwoch
    tag = bot.tag_aus(text, heute)
    assert (tag.isoformat() if tag else None) == erwartet


def test_tag_aus_datum_ohne_jahr_ueber_den_jahreswechsel():
    assert bot.tag_aus("07.01.", dt.date(2026, 12, 20)) == dt.date(2027, 1, 7)
    assert bot.tag_aus("20.12.", dt.date(2027, 1, 7)) == dt.date(2026, 12, 20)
    assert bot.tag_aus("29.02.", dt.date(2027, 6, 1)) == dt.date(2028, 2, 29)


@pytest.mark.parametrize("heute,montag", [
    ("2026-09-14", "2026-09-14"), ("2026-09-18", "2026-09-14"),
    ("2026-09-19", "2026-09-21"), ("2026-09-20", "2026-09-21")])
def test_woche_fuer(heute, montag):
    assert bot.woche_fuer(dt.date.fromisoformat(heute)) == dt.date.fromisoformat(montag)


def woche():
    return [lesson(start="07:40", end="08:25", uid=1),
            lesson(start="08:30", end="09:15", uid=2),
            lesson(date=DI, subjects=("D",), status=CANCELLED, uid=3),
            lesson(date="2026-09-17", subjects=("E",), status=bot.IRREGULAR, uid=4),
            lesson(date="2026-09-25", subjects=("X",), uid=5)]   # naechste Woche


def test_wochenuebersicht_klappt_nur_normale_tage_zu():
    """Ausfaelle und Aenderungen sollen ohne Tippen zu sehen sein."""
    (text,) = bot.wochenuebersicht(woche(), dt.date(2026, 9, 14), RASTER,
                                   dt.datetime(2026, 9, 13, 18, 0))
    assert text.startswith("<b>🗓 Woche vom 14.09. bis 18.09.</b>")
    assert ("<b>Montag, 14.09.</b> · 2 Stunden\n<blockquote expandable>"
            "▫️ <b>1./2.</b> 07:40–09:15 · <b>M</b></blockquote>") in text
    assert "❌ <b>Dienstag, 15.09.</b> · 1 Stunde · 1 entfällt\n<blockquote>" in text
    assert "⚠️ <b>Donnerstag, 17.09.</b> · 1 Stunde · 1 geändert\n<blockquote>" in text
    assert "<b>Mittwoch, 16.09.</b> · keine Stunden im Plan" in text
    assert "Samstag" not in text and "<b>X</b>" not in text
    assert text.endswith("<i>Woche: 4 Stunden · 1 entfällt · 1 geändert</i>\n"
                         "<i>Stand 18:00 Uhr</i>")


def test_wochenuebersicht_zeigt_samstag_nur_mit_unterricht():
    (text,) = bot.wochenuebersicht([lesson(date="2026-09-19")], dt.date(2026, 9, 14))
    assert "Samstag, 19.09." in text and "Sonntag" not in text


def test_wochenuebersicht_ohne_unterricht():
    assert bot.wochenuebersicht([], dt.date(2026, 9, 14)) == [
        "<b>🗓 Woche vom 14.09. bis 18.09.</b>\nKeine Stunden im Plan."]


def test_wochenuebersicht_teilt_an_tagesgrenzen():
    """split() schneidet an Zeilen und kennt keine Zitatbloecke ueber
    mehrere -- eine lange Woche wird deshalb an Tagesgrenzen geteilt, und
    jeder Teil ist fuer sich gueltiges HTML."""
    stunden = [lesson(date=(dt.date(2026, 9, 14) + dt.timedelta(days=t)).isoformat(),
                      start=a, end=e, subjects=(f"F{t}{i}",), note="x" * 60,
                      uid=10 * t + i)
               for t in range(5) for i, (a, e, _n) in enumerate(RASTER[0])]
    teile = bot.wochenuebersicht(stunden, dt.date(2026, 9, 14), RASTER, limit=1200)
    assert len(teile) > 1
    for teil in teile:
        assert len(teil) <= 1200
        assert teil.count("<blockquote") == teil.count("</blockquote>")
    ganz = "\n".join(teile)
    for name in ("Montag", "Dienstag", "Mittwoch", "Donnerstag", "Freitag", "Woche: "):
        assert ganz.count(name) == 1


def test_tag_knoepfe_blaettern_ueber_das_wochenende():
    (reihe,) = bot.tag_knoepfe(dt.date(2026, 9, 18))["inline_keyboard"]   # Freitag
    assert [k["text"] for k in reihe] == ["‹ Do 17.09.", "Woche", "Mo 21.09. ›"]
    assert [k["callback_data"] for k in reihe] == [
        "day:2026-09-17", "week:2026-09-14", "day:2026-09-21"]
    (reihe,) = bot.tag_knoepfe(dt.date(2026, 9, 14))["inline_keyboard"]   # Montag
    assert reihe[0]["callback_data"] == "day:2026-09-11"


def test_woche_knoepfe():
    (reihe,) = bot.woche_knoepfe(dt.date(2026, 9, 14))["inline_keyboard"]
    assert [k["callback_data"] for k in reihe] == [
        "week:2026-09-07", "today:", "week:2026-09-21"]


def test_knoepfe_passen_in_telegrams_grenze():
    """callback_data darf hoechstens 64 Bytes lang sein -- sonst lehnt
    Telegram die ganze Nachricht ab."""
    for markup in (bot.tag_knoepfe(dt.date(2026, 12, 31)),
                   bot.woche_knoepfe(dt.date(2026, 12, 28))):
        for knopf in markup["inline_keyboard"][0]:
            assert len(knopf["callback_data"].encode()) <= 64
            befehl, _ = bot.befehl_aus_text(
                "/" + knopf["callback_data"].replace(":", " ", 1))
            assert befehl in bot.KNOPF_BEFEHLE


def test_tastatur_versteht_sich_selbst():
    """Jede Aufschrift der Tastatur muss als Befehl ankommen."""
    for reihe in bot.TASTATUR["keyboard"]:
        for knopf in reihe:
            befehl, _ = bot.befehl_aus_text(knopf["text"])
            assert befehl in bot.BEFEHLE


def test_postfach_knopf_bearbeitet_seine_nachricht(cfg, telegram_welt):
    welt = telegram_welt([knopfdruck(7, "day:2026-09-15")])
    welt.postfach(cfg).warten(60)
    assert ("answerCallbackQuery", {"callback_query_id": "cb7"}) in welt.aufrufe
    assert welt.bearbeitet == [("42", 77, "<b>📅 Montag</b>",
                                bot.tag_knoepfe(dt.date(2026, 9, 15)))]
    assert welt.gesendet == []


def test_postfach_knopf_schickt_neu_wenn_bearbeiten_scheitert(cfg, telegram_welt):
    welt = telegram_welt([knopfdruck(7, "week:2026-09-14")], fehler="bearbeiten")
    welt.postfach(cfg).warten(60)
    assert welt.gesendet == [("42", "<b>🗓 Woche 2026-09-14</b>")]
    assert welt.knoepfe == [bot.woche_knoepfe(dt.date(2026, 9, 14))]


def test_postfach_knopf_zweimal_gedrueckt_schickt_nichts_neu(cfg, telegram_welt):
    welt = telegram_welt([knopfdruck(7, "day:2026-09-15")], fehler="unveraendert")
    welt.postfach(cfg).warten(60)
    assert welt.gesendet == []


def test_postfach_fremder_knopf_wird_nur_quittiert(cfg, telegram_welt):
    """Knoepfe gibt es nur fuer Tag und Woche. Ein anderer waere veraltet
    oder gebastelt -- quittieren, sonst nichts."""
    welt = telegram_welt([knopfdruck(7, "status:"), knopfdruck(8, "quatsch")])
    welt.postfach(cfg).warten(60)
    quittiert = [a for a in welt.aufrufe if a[0] == "answerCallbackQuery"]
    assert len(quittiert) == 2
    assert welt.gesendet == [] and welt.bearbeitet == []


def test_postfach_lange_woche_per_knopf_kommt_als_neue_nachrichten(cfg, telegram_welt,
                                                                  monkeypatch):
    welt = telegram_welt([knopfdruck(7, "week:2026-09-14")])
    monkeypatch.setattr(bot, "wochenantwort", lambda *_a: (
        ["Teil 1", "Teil 2"], bot.woche_knoepfe(dt.date(2026, 9, 14))))
    welt.postfach(cfg).warten(60)
    assert welt.bearbeitet == []
    assert [t for _c, t in welt.gesendet] == ["Teil 1", "Teil 2"]
    assert welt.knoepfe == [None, bot.woche_knoepfe(dt.date(2026, 9, 14))]


def test_postfach_holt_auch_knoepfe_ab(cfg, telegram_welt):
    welt = telegram_welt()
    welt.postfach(cfg).warten(60)
    abholungen = [a for a in welt.aufrufe if a[0] == "getUpdates"]
    assert abholungen[0][1]["allowed_updates"] == ["message", "callback_query"]


def test_postfach_day_und_week(cfg, telegram_welt, monkeypatch):
    monkeypatch.setattr(bot, "now_local", lambda _tz: dt.datetime(2026, 9, 16, 7, 0))
    welt = telegram_welt([update(1, "/day freitag"), update(2, "/tag"),
                          update(3, "/week"), update(4, "/woche 1.10.")])
    welt.postfach(cfg).warten(60)
    assert [t for _c, t in welt.gesendet] == [
        "<b>📅 Montag</b>", bot.TAG_HILFE,
        "<b>🗓 Woche 2026-09-14</b>", "<b>🗓 Woche 2026-09-28</b>"]
    assert welt.knoepfe[0] == bot.tag_knoepfe(dt.date(2026, 9, 18))


def test_postfach_status_und_hilfe_bringen_die_tastatur(cfg, telegram_welt):
    welt = telegram_welt([update(1, "/status"), update(2, "/start")])
    welt.postfach(cfg).warten(60)
    status, hilfe = (t for _c, t in welt.gesendet)
    assert "noch keine Abfrage" in status and "/week" in hilfe
    assert welt.knoepfe == [bot.TASTATUR, bot.TASTATUR]


def test_send_haengt_knoepfe_an_den_letzten_teil(cfg, monkeypatch):
    aufrufe = antworten(monkeypatch)
    knoepfe = bot.tag_knoepfe(dt.date(2026, 9, 14))
    bot.send(cfg, "\n".join(["x" * 100] * 100), knoepfe=knoepfe)
    markups = [a["payload"].get("reply_markup") for a in aufrufe]
    assert len(markups) > 1 and markups[-1] == knoepfe
    assert all(m is None for m in markups[:-1])


# ===========================================================================
#  Abendvorschau
# ===========================================================================

ACHTZEHN = dt.time(18, 0)


@pytest.mark.parametrize("jetzt,erledigt,erwartet", [
    (dt.datetime(2026, 9, 14, 17, 59), "", ""),
    (dt.datetime(2026, 9, 14, 18, 0), "", "tag"),
    (dt.datetime(2026, 9, 14, 23, 50), "", "tag"),
    (dt.datetime(2026, 9, 14, 18, 5), "2026-09-14", ""),
    (dt.datetime(2026, 9, 14, 18, 5), "2026-09-13", "tag"),
    (dt.datetime(2026, 9, 18, 18, 5), "", "tag"),          # Freitag: Abruf entscheidet
    (dt.datetime(2026, 9, 20, 18, 5), "", "woche")])        # Sonntag
def test_vorschau_faellig(jetzt, erledigt, erwartet):
    assert bot.vorschau_faellig(jetzt, ACHTZEHN, erledigt) == erwartet


def test_vorschau_faellig_ausgeschaltet():
    assert bot.vorschau_faellig(dt.datetime(2026, 9, 14, 20, 0), None, "") == ""


def test_vorschau_teile_tag():
    (text,) = bot.vorschau_teile("tag", [lesson(date=DI), lesson(date=MI, uid=2)],
                                 dt.date(2026, 9, 15), RASTER)
    assert text.startswith("<i>🌙 Vorschau auf morgen</i>\n<b>📅 Dienstag, 15.09.</b>")
    assert "1 Stunde" in text


def test_vorschau_teile_schweigt_ohne_unterricht():
    assert bot.vorschau_teile("tag", [lesson(date=MI)], dt.date(2026, 9, 15)) == []
    assert bot.vorschau_teile("woche", [lesson(date="2026-09-28")],
                              dt.date(2026, 9, 21)) == []


def test_vorschau_teile_nur_aenderungen():
    normal = [lesson(date=DI)]
    assert bot.vorschau_teile("tag", normal, dt.date(2026, 9, 15),
                              nur_aenderungen=True) == []
    ausfall = [lesson(date=DI), lesson(date=DI, start="08:30", status=CANCELLED, uid=2)]
    assert bot.vorschau_teile("tag", ausfall, dt.date(2026, 9, 15),
                              nur_aenderungen=True)


def test_vorschau_teile_woche():
    teile = bot.vorschau_teile("woche", [lesson()], dt.date(2026, 9, 14))
    assert teile == bot.wochenuebersicht([lesson()], dt.date(2026, 9, 14))


@pytest.fixture
def abend(cfg, monkeypatch, tmp_path):
    """Montagabend 18:05, ein gespeicherter Zustand, WebUntis mit Dienstag."""
    welt = {"gesendet": [], "commits": 0, "jetzt": dt.datetime(2026, 9, 14, 18, 5)}
    pfad = tmp_path / "state.json"
    bot.save_state([lesson()], FENSTER, pfad)
    untis = FakeUntis([lesson(date=DI, rooms=("R1",))], periods=RASTER)
    monkeypatch.setattr(bot, "Untis", untis)
    monkeypatch.setattr(bot, "now_local", lambda _tz: welt["jetzt"])
    monkeypatch.setattr(bot, "send", lambda _c, text, knoepfe=None, **_k:
                        welt["gesendet"].append((text, knoepfe)) or 1)

    def commit(_pfad):
        welt["commits"] += 1
        return True

    monkeypatch.setattr(bot, "commit_state", commit)
    welt.update(pfad=pfad, untis=untis,
                cfg=dataclasses.replace(cfg, abendvorschau=ACHTZEHN))
    return welt


def test_abendvorschau_schickt_morgen_mit_knoepfen(abend):
    erledigt = bot.abendvorschau(abend["cfg"], "", abend["pfad"])
    assert erledigt == "2026-09-14"
    ((text, knoepfe),) = abend["gesendet"]
    assert "Dienstag, 15.09." in text and "R1" in text
    assert knoepfe == bot.tag_knoepfe(dt.date(2026, 9, 15))
    assert abend["untis"].abrufe == [(dt.date(2026, 9, 15), dt.date(2026, 9, 15))]
    assert bot.load_state(abend["pfad"]).vorschau == "2026-09-14"
    assert abend["commits"] == 1


def test_abendvorschau_kommt_nach_der_uebergabe_nicht_doppelt(abend):
    """SICHERHEITSNETZ: Die Laufkette uebergibt mehrmals am Tag an einen
    neuen Lauf, der nichts im Speicher hat. Die Notiz in state.json haelt
    die Vorschau dann bei einer am Abend.

    Mutationstest: in abendvorschau die Abfrage "load_state(...).vorschau
    == heute" streichen -> dieser Test muss rot werden.
    """
    bot.abendvorschau(abend["cfg"], "", abend["pfad"])
    abend["jetzt"] = dt.datetime(2026, 9, 14, 21, 0)
    assert bot.abendvorschau(abend["cfg"], "", abend["pfad"]) == "2026-09-14"
    assert len(abend["gesendet"]) == 1


def test_abendvorschau_ohne_speicherbaren_zustand_trotzdem_nur_einmal(abend):
    """Laesst sich die Notiz nicht speichern, haelt der Rueckgabewert die
    Vorschau im laufenden Lauf bei einer -- sonst kaeme sie alle fuenf
    Minuten."""
    abend["pfad"].unlink()
    erledigt = bot.abendvorschau(abend["cfg"], "", abend["pfad"])
    assert bot.abendvorschau(abend["cfg"], erledigt, abend["pfad"]) == erledigt
    assert len(abend["gesendet"]) == 1


def test_abendvorschau_ohne_unterricht_schweigt_und_fragt_nicht_wieder(abend):
    abend["untis"].lessons = []
    erledigt = bot.abendvorschau(abend["cfg"], "", abend["pfad"])
    assert erledigt == "2026-09-14" and abend["gesendet"] == []
    bot.abendvorschau(abend["cfg"], erledigt, abend["pfad"])
    assert len(abend["untis"].abrufe) == 1


def test_abendvorschau_sonntags_die_woche(abend):
    abend["jetzt"] = dt.datetime(2026, 9, 20, 18, 5)
    abend["untis"].lessons = [lesson(date=NAECHSTER_MO)]
    bot.abendvorschau(abend["cfg"], "", abend["pfad"])
    ((text, knoepfe),) = abend["gesendet"]
    assert "Woche vom 21.09. bis 25.09." in text
    assert knoepfe == bot.woche_knoepfe(dt.date(2026, 9, 21))
    assert abend["untis"].abrufe == [(dt.date(2026, 9, 21), dt.date(2026, 9, 27))]


def test_abendvorschau_vor_der_zeit_und_ausgeschaltet_tut_nichts(abend):
    abend["jetzt"] = dt.datetime(2026, 9, 14, 17, 0)
    assert bot.abendvorschau(abend["cfg"], "", abend["pfad"]) == ""
    aus = dataclasses.replace(abend["cfg"], abendvorschau=None)
    abend["jetzt"] = dt.datetime(2026, 9, 14, 19, 0)
    assert bot.abendvorschau(aus, "", abend["pfad"]) == ""
    assert abend["untis"].abrufe == [] and abend["gesendet"] == []


def test_abendvorschau_stoert_die_ueberwachung_nie(abend, caplog):
    """SICHERHEITSNETZ: Die Vorschau laeuft in der Schleife von watch(),
    deren Netz nur check_once faengt. Ein Fehler hier -- WebUntis weg,
    Telegram weg -- darf den Lauf nicht beenden; der naechste Durchlauf
    versucht es erneut.

    Mutationstest: in abendvorschau das try/except entfernen -> dieser Test
    muss rot werden.
    """
    abend["untis"].fehler = bot.UntisError("Server weg")
    assert bot.abendvorschau(abend["cfg"], "", abend["pfad"]) == ""
    assert "Abendvorschau nicht verschickt" in caplog.text
    abend["untis"].fehler = None
    assert bot.abendvorschau(abend["cfg"], "", abend["pfad"]) == "2026-09-14"
    assert len(abend["gesendet"]) == 1


def test_abendvorschau_verschluesselt_bleibt_verschluesselt(abend):
    abend["pfad"].unlink()
    mit = dataclasses.replace(abend["cfg"], state_key=SCHLUESSEL)
    bot.save_state([lesson(subjects=("Mathe",))], FENSTER, abend["pfad"],
                   schluessel=SCHLUESSEL)
    bot.abendvorschau(mit, "", abend["pfad"])
    assert "Mathe" not in abend["pfad"].read_text(encoding="utf-8")
    assert bot.load_state(abend["pfad"], SCHLUESSEL).vorschau == "2026-09-14"


def test_watch_ruft_die_abendvorschau_nur_nach_gelungenen_durchlaeufen(cfg,
                                                                      monkeypatch):
    ergebnisse = iter([bot.Result(bot.OK), bot.Result(bot.FAILED),
                       bot.Result(bot.IDLE)])
    monkeypatch.setattr(bot, "check_once", lambda _c: next(ergebnisse))
    aufrufe = []

    def vorschau(_cfg, erledigt):
        aufrufe.append(erledigt)
        return f"tag{len(aufrufe)}"

    monkeypatch.setattr(bot, "abendvorschau", vorschau)
    uhr = Uhr()
    bot.watch(cfg, 15, 300, sleeper=lambda s: setattr(uhr, "jetzt", uhr.jetzt + s),
              clock=uhr)
    assert aufrufe == ["", "tag1"]             # nicht nach dem Fehlschlag


@pytest.mark.parametrize("wert,erwartet", [
    ("18:00", dt.time(18, 0)), ("19.30", dt.time(19, 30)), ("7", dt.time(7, 0)),
    ("aus", None), ("", None), ("25:00", None), ("abends", None)])
def test_uhrzeit_aus(wert, erwartet):
    assert bot.uhrzeit_aus(wert) == erwartet


def test_config_abendvorschau(env, caplog):
    cfg = Config.from_env()
    assert cfg.abendvorschau == dt.time(18, 0) and cfg.vorschau_nur_aenderungen is False
    env.setenv("UNTISBOT_ABENDVORSCHAU", "19:15")
    env.setenv("UNTISBOT_ABENDVORSCHAU_NUR_AENDERUNGEN", "Ja")
    cfg = Config.from_env()
    assert cfg.abendvorschau == dt.time(19, 15) and cfg.vorschau_nur_aenderungen
    env.setenv("UNTISBOT_ABENDVORSCHAU", "aus")
    assert Config.from_env().abendvorschau is None
    env.setenv("UNTISBOT_ABENDVORSCHAU", "abends")
    assert Config.from_env().abendvorschau is None
    assert "keine Uhrzeit" in caplog.text


def test_config_von_hand_sendet_keine_vorschau(cfg):
    """Ein in Tests gebautes Config-Objekt darf nie von selbst WebUntis
    fragen und Telegram anschreiben."""
    assert cfg.abendvorschau is None


# ===========================================================================
#  /status
# ===========================================================================

def bericht(**felder):
    werte = dict(lauf="102", beginn=dt.datetime(2026, 9, 14, 8, 0),
                 durchlaeufe=26, letzte=dt.datetime(2026, 9, 14, 10, 5),
                 ergebnis=bot.OK, meldung="Keine Aenderungen (45 Stunden)",
                 naechste=dt.datetime(2026, 9, 14, 10, 10), nachfolger=True)
    werte.update(felder)
    return bot.Laufbericht(**werte)


def test_statusbericht(cfg):
    mit = dataclasses.replace(cfg, abendvorschau=ACHTZEHN, state_key=cfg.telegram_token)
    text = bot.statusbericht(bericht(), mit, dt.datetime(2026, 9, 14, 10, 7))
    assert text.startswith("<b>🤖 untisbot läuft</b>")
    for zeile in ("Letzte Abfrage: 10:05 Uhr · in Ordnung",
                  "<i>Keine Aenderungen (45 Stunden)</i>",
                  "Nächste Abfrage: gegen 10:10 Uhr",
                  "Lauf #102 seit 2 Std. 7 Min. · 26 Abfragen",
                  "Nachfolger: angemeldet", "Abendvorschau: 18:00 Uhr",
                  "Zustand: verschlüsselt (Schlüssel aus dem Bot-Token)",
                  f"<i>Version {bot.VERSION}</i>"):
        assert zeile in text


def test_statusbericht_bei_stoerung(cfg):
    text = bot.statusbericht(
        bericht(ergebnis=bot.FAILED, fehlschlaege=2, meldung="Server <weg>",
                nachfolger=False),
        dataclasses.replace(cfg, abendvorschau=ACHTZEHN, vorschau_nur_aenderungen=True),
        dt.datetime(2026, 9, 14, 8, 3))
    assert text.startswith("<b>⚠️ untisbot hat gerade Probleme</b>")
    assert "fehlgeschlagen (2× in Folge)" in text and "Server &lt;weg&gt;" in text
    assert "noch nicht angemeldet (kommt nach 20 Minuten)" in text
    assert "seit 3 Min." in text and "18:00 Uhr, nur bei Änderungen" in text


def test_statusbericht_ohne_kette_und_ohne_pruefung(cfg):
    text = bot.statusbericht(bericht(nachfolger=None, lauf=""), cfg,
                             dt.datetime(2026, 9, 14, 10, 7))
    assert "Nachfolger" not in text and "Dieser Lauf seit" in text
    assert "Abendvorschau: aus" in text and "unverschlüsselt" in text
    assert "noch keine Abfrage" in bot.statusbericht(None, cfg,
                                                     dt.datetime(2026, 9, 14))


@pytest.mark.parametrize("sekunden,text", [
    (0, "0 Min."), (59 * 60, "59 Min."), (60 * 60, "1 Std. 0 Min."),
    (5 * 3600 + 29 * 60 + 59, "5 Std. 29 Min.")])
def test_dauer_text(sekunden, text):
    assert bot.dauer_text(sekunden) == text


def test_watch_fuehrt_den_laufbericht(cfg, monkeypatch):
    zeiten = iter(dt.datetime(2026, 9, 14, 8, m) for m in range(0, 60))
    monkeypatch.setattr(bot, "now_local", lambda _tz: next(zeiten))
    monkeypatch.setattr(bot, "check_once", lambda _c: bot.Result(bot.OK, message="gut"))
    uhr = Uhr()
    gesehen = []

    def schlafen(sekunden):
        gesehen.append(dataclasses.replace(lauf))
        uhr.jetzt += sekunden

    lauf = bot.Laufbericht(lauf="7")
    bot.watch(cfg, 11, 300, sleeper=schlafen, clock=uhr,
              anmelden=lambda: "main", bericht=lauf)
    erster = gesehen[0]
    assert erster.beginn == dt.datetime(2026, 9, 14, 8, 0)
    assert erster.durchlaeufe == 1 and erster.ergebnis == bot.OK
    assert erster.meldung == "gut" and erster.nachfolger is False
    assert erster.naechste == erster.letzte + dt.timedelta(seconds=300)
    assert gesehen[1].durchlaeufe == 2

    ohne_kette, uhr = bot.Laufbericht(), Uhr()
    bot.watch(cfg, 6, 300, sleeper=lambda s: setattr(uhr, "jetzt", uhr.jetzt + s),
              clock=uhr, bericht=ohne_kette)
    assert ohne_kette.nachfolger is None and ohne_kette.durchlaeufe == 1


def test_main_watch_status_sieht_den_lauf(cli, monkeypatch):
    """/status liest, was watch schreibt -- das muss derselbe Bericht sein."""
    gesehen = watch_attrappe(monkeypatch)
    monkeypatch.setenv("GITHUB_RUN_NUMBER", "102")
    bot.main(["watch", "--befehle"])
    bericht_ = gesehen.verdrahtung["bericht"]
    assert bericht_.lauf == "102"
    assert gesehen.verdrahtung["postfach"].bericht is bericht_


def test_telegram_call_ein_versuch_wartet_nicht(monkeypatch):
    """Das Postfach fragt mit attempts=1: kein Backoff-Schlaf, eine Anfrage."""
    anfragen, geschlafen = [], []

    def fake_post(url, json=None, timeout=None):
        anfragen.append(timeout)
        raise bot.requests.exceptions.ConnectionError("weg")

    monkeypatch.setattr(bot.requests, "post", fake_post)
    monkeypatch.setattr(bot.time, "sleep", geschlafen.append)
    with pytest.raises(bot.TelegramError):
        bot.telegram_call("1:A", "getUpdates", {}, timeout=65, attempts=1)
    assert anfragen == [65] and geschlafen == []

