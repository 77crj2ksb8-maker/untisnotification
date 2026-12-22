#!/usr/bin/env python3
"""untisbot -- meldet WebUntis-Stundenplanaenderungen per Telegram.

Alles in einer Datei. Das ist Absicht: Das Projekt ist klein genug, und
beim Einspielen ueber die GitHub-Weboberflaeche ist eine Datei ein
Bruchteil der Arbeit von acht.

Aufbau, von innen nach aussen:

    Modell      Lesson, Change      -- unveraenderliche Datensaetze
    Rein        normalise, diff,    -- Funktionen ohne Seiteneffekte,
                compare, Entry,        vollstaendig testbar ohne Netz
                render
    Randschicht Untis, telegram,    -- alles I/O, duenn gehalten
                Zustand, git
    Ablauf      check_once, watch   -- setzt die Teile zusammen

Aufrufe:

    python bot.py check              einmal pruefen
    python bot.py watch              5,5 Stunden lang im Takt pruefen
    python bot.py watch --kette      ... und den naechsten Lauf anmelden
    python bot.py watch --befehle    ... und in den Pausen Telegram-Befehle beantworten
    python bot.py selftest           Zugangsdaten einzeln durchtesten
    python bot.py testmessage        Beispielnachricht senden (ohne Wirkung)
    python bot.py alert "..."        Stoermeldung senden
    python bot.py wachhund           Kette pruefen, notfalls anwerfen (Actions)
    python bot.py show               Stundenplan anzeigen (Diagnose)
"""

from __future__ import annotations

import argparse
import base64
import dataclasses
import datetime as dt
import functools
import hashlib
import html
import json
import logging
import os
import re
import socket
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import requests

log = logging.getLogger("untisbot")


# ===========================================================================
#  Konfiguration
# ===========================================================================

BASE_DIR = Path(__file__).resolve().parent
STATE_FILE = BASE_DIR / "state.json"

VERSION = "2.15.0"

#: Aussagekraeftiger User-Agent -- manche WebUntis-Instanzen verlangen einen.
USER_AGENT = f"untisbot/{VERSION} (privates Stundenplan-Tool)"

#: Obergrenze fuer jede Netzverbindung ohne eigenes Zeitlimit -- in der
#: Praxis die WebUntis-Aufrufe. Die webuntis-Bibliothek setzt selbst keines,
#: ein Server, der die Verbindung annimmt und dann schweigt, wuerde den Lauf
#: sonst bis zum Job-Limit blockieren: seit den 5,5-Stunden-Laeufen ein
#: halber Tag Blindflug ohne eine einzige Fehlermeldung.
#: Der Telegram-Pfad hat sein eigenes, kuerzeres Limit (TIMEOUT).
NETWORK_TIMEOUT = 30

#: Format-Version des gespeicherten Zustands. Passt sie nicht, wird der
#: alte Zustand verworfen statt falsch gedeutet.
SCHEMA = 2


#: So schaltet man eine freiwillige Einstellung ab -- oder an.
AUS = frozenset({"aus", "off", "nein", "no", "0", "false"})
AN = frozenset({"an", "on", "ja", "yes", "1", "true"})


class ConfigError(RuntimeError):
    """Eine noetige Einstellung fehlt oder ist unbrauchbar."""


@dataclass(frozen=True)
class Config:
    # repr=False bei allem, was geheim ist: Ein Config-Objekt landet sonst
    # vollstaendig in jeder Ausgabe, die es darstellt -- einem Log, einer
    # Fehlermeldung, einer pytest-Assertion.
    telegram_token: str = dataclasses.field(repr=False)
    telegram_chats: tuple[str, ...]
    untis_server: str
    untis_school: str
    untis_user: str = dataclasses.field(repr=False)
    untis_password: str = dataclasses.field(repr=False)
    untis_klasse: str = ""
    lookahead_days: int = 7
    timezone: str = "Europe/Berlin"
    #: Adresse fuer das Lebenszeichen (siehe dort). Leer = aus.
    ping_url: str = dataclasses.field(default="", repr=False)
    #: Schluessel fuer state.json (siehe Zustand). Leer = unverschluesselt.
    state_key: str = dataclasses.field(default="", repr=False)
    #: Uhrzeit der Abendvorschau (siehe abendvorschau). None = aus. Der
    #: Standard aus der Umgebung ist 18:00; hier None, damit ein von Hand
    #: gebautes Config-Objekt -- etwa in einem Test -- nie von selbst sendet.
    abendvorschau: dt.time | None = None
    vorschau_nur_aenderungen: bool = False
    #: In den Ferien kaum noch fragen, siehe ferienpause().
    ferienpause: bool = True

    @staticmethod
    def from_env(telegram_only: bool = False) -> Config:
        """Liest die Konfiguration aus Umgebungsvariablen.

        Fuer Telegram und WebUntis die einzige Stelle, die os.environ
        anfasst. Die GitHub-Zugangsdaten liest GitHubZugang.from_env.

        Mit telegram_only werden die WebUntis-Werte nicht verlangt: Eine
        Stoermeldung braucht nur den Telegram-Kanal. Ohne diese Ausnahme
        koennte der Wachhund nicht melden, dass gar nichts mehr laeuft --
        ausgerechnet dann, wenn die Meldung am noetigsten ist.
        """
        _load_dotenv(BASE_DIR / ".env")

        def need(name: str) -> str:
            value = (os.environ.get(name) or "").strip()
            if not value:
                raise ConfigError(
                    f"{name} fehlt.\n"
                    "  Lokal: in die .env eintragen.\n"
                    "  Auf GitHub: Settings -> Secrets and variables -> Actions."
                )
            return value

        def maybe(name: str, default: str = "") -> str:
            return (os.environ.get(name) or default).strip()

        def untis(name: str) -> str:
            """Pflicht -- ausser die Stoermeldung braucht nur Telegram."""
            return "" if telegram_only else need(name)

        token = need("TELEGRAM_BOT_TOKEN")
        if ":" not in token:
            raise ConfigError(
                "TELEGRAM_BOT_TOKEN hat ein unerwartetes Format.\n"
                "  Erwartet: 123456789:AAH-xxxxxxxxxxxxxxxxxxxxxxxxx\n"
                f"  Bekommen: {mask(token)}"
            )

        chats = tuple(c.strip() for c in need("TELEGRAM_CHAT_ID").split(",")
                      if c.strip())
        if not chats:
            raise ConfigError("TELEGRAM_CHAT_ID enthaelt keine gueltige ID.")

        try:
            days = int(maybe("LOOKAHEAD_DAYS", "7"))
        except ValueError:
            raise ConfigError("LOOKAHEAD_DAYS muss eine ganze Zahl sein.") from None

        # Kein ConfigError: Das Lebenszeichen ist Nebensache. Ein Tippfehler
        # darin darf die Ueberwachung nicht verhindern, nur sich selbst.
        ping_url = maybe("UNTISBOT_PING_URL")
        if ping_url and not ping_url.startswith("https://"):
            log.warning("UNTISBOT_PING_URL ist keine https-Adresse -- "
                        "Lebenszeichen bleibt aus")
            ping_url = ""

        # Standardmaessig verschluesselt, mit dem Bot-Token als Schluessel:
        # Der ist lang und zufaellig, liegt ohnehin in den Secrets, und wer
        # ihn kennt, steuert den Bot sowieso. Ein Schluessel aus dem
        # WebUntis-Passwort waere bequemer zu merken -- aber dann taugte die
        # oeffentliche state.json zum Raten genau dieses Passworts.
        state_key = maybe("UNTISBOT_STATE_KEY")
        if state_key.lower() in AUS:
            state_key = ""
        elif not state_key:
            state_key = token

        # Wie beim Lebenszeichen: Ein Tippfehler schaltet nur die Vorschau
        # ab, nie die Ueberwachung.
        abendvorschau = uhrzeit_aus(maybe("UNTISBOT_ABENDVORSCHAU", "18:00"))
        nur_aenderungen = maybe("UNTISBOT_ABENDVORSCHAU_NUR_AENDERUNGEN").lower() in AN

        return Config(
            telegram_token=token,
            telegram_chats=chats,
            untis_server=untis("WEBUNTIS_SERVER").replace("https://", "").rstrip("/"),
            untis_school=untis("WEBUNTIS_SCHOOL"),
            untis_user=untis("WEBUNTIS_USERNAME"),
            untis_password=untis("WEBUNTIS_PASSWORD"),
            untis_klasse=maybe("WEBUNTIS_KLASSE"),
            lookahead_days=max(1, min(days, 30)),
            timezone=maybe("TIMEZONE", "Europe/Berlin"),
            ping_url=ping_url,
            state_key=state_key,
            abendvorschau=abendvorschau,
            vorschau_nur_aenderungen=nur_aenderungen,
            ferienpause=maybe("UNTISBOT_FERIENPAUSE", "ja").lower() not in AUS,
        )


def uhrzeit_aus(text: str) -> dt.time | None:
    """'18:00', '18.30' oder '18' -> Uhrzeit; 'aus' oder Unlesbares -> None."""
    wert = text.strip().lower()
    if not wert or wert in AUS:
        return None
    treffer = re.fullmatch(r"(\d{1,2})(?:[:.](\d{2}))?", wert)
    try:
        if treffer:
            return dt.time(int(treffer.group(1)), int(treffer.group(2) or 0))
    except ValueError:
        pass
    log.warning("UNTISBOT_ABENDVORSCHAU %r ist keine Uhrzeit wie 18:00 -- "
                "Abendvorschau bleibt aus", text)
    return None


def _load_dotenv(path: Path) -> None:
    """Minimaler .env-Leser -- spart die Abhaengigkeit python-dotenv.

    Vorhandene Umgebungsvariablen gewinnen: Auf GitHub kommen die Werte aus
    den Secrets, eine mitgelieferte .env darf sie nicht ueberschreiben.
    """
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def enforce_network_timeout(seconds: int = NETWORK_TIMEOUT) -> None:
    """Deckelt Verbindungen, die kein eigenes Zeitlimit mitbringen.

    Wirkt ueber den Standard-Socket-Timeout, weil die webuntis-Bibliothek
    keinen Weg anbietet, ihren Aufrufen eines mitzugeben. Ein ausdruecklich
    gesetztes Limit -- etwa das von requests im Telegram-Pfad -- gewinnt
    weiterhin.
    """
    socket.setdefaulttimeout(seconds)


def mask(secret: str | None) -> str:
    """Kuerzt ein Geheimnis fuer die Log-Ausgabe."""
    if not secret:
        return "<leer>"
    return f"{secret[:4]}...{secret[-4:]}" if len(secret) > 10 else "*" * len(secret)


def now_local(tz_name: str) -> dt.datetime:
    """Aktuelle Zeit in der Schulzeitzone.

    Der GitHub-Runner laeuft in UTC. Ohne Umrechnung waere "heute"/"morgen"
    in den Nachrichten zeitweise um einen Tag daneben.
    """
    zone = zone_of(tz_name)
    return dt.datetime.now(zone) if zone else dt.datetime.now()


def zone_of(tz_name: str) -> dt.tzinfo | None:
    """Die Zeitzone -- oder None, wenn sie nicht nutzbar ist."""
    try:
        return ZoneInfo(tz_name)
    except Exception as exc:
        log.warning("Zeitzone %s nicht nutzbar (%s) -- nutze Systemzeit", tz_name, exc)
        return None


# ===========================================================================
#  Modell
# ===========================================================================

CANCELLED = "cancelled"
IRREGULAR = "irregular"
REGULAR = "regular"


@dataclass(frozen=True)
class Lesson:
    """Eine Stunde, normalisiert und vergleichbar.

    Unveraenderlich und mit sortierten Listen -- damit zwei inhaltlich
    gleiche Stunden auch wirklich gleich sind. WebUntis liefert Raeume und
    Lehrer mal in dieser, mal in jener Reihenfolge; ohne Sortierung waere
    jede zweite Abfrage eine "Aenderung".
    """

    uid: int | None
    date: str                      # YYYY-MM-DD
    start: str                     # HH:MM
    end: str                       # HH:MM
    subjects: tuple[str, ...] = ()
    teachers: tuple[str, ...] = ()
    rooms: tuple[str, ...] = ()
    status: str = REGULAR
    note: str = ""                 # substText / lstext
    group: str = ""                # Kursgruppe (sg)
    lesson_no: int | None = None   # lsnumber -- stabil ueber Termine hinweg

    def __post_init__(self) -> None:
        """Erzwingt sortierte Tupel -- die Invariante dieser Klasse.

        Darauf beruht der gesamte Vergleich. Wuerde die Sortierung nur an
        der Stelle passieren, wo Lessons aus WebUntis gebaut werden, waere
        sie beim naechsten Konstruktionsweg (JSON laden, Test, Umbau)
        wieder weg -- und der Bot meldete Aenderungen, die keine sind.
        """
        for name in ("subjects", "teachers", "rooms"):
            value = getattr(self, name)
            object.__setattr__(self, name, tuple(sorted(value)))

    @property
    def title(self) -> str:
        """Anzeigename -- nie leer.

        Bei Sonderterminen (Klausuren, Exkursionen) liefert WebUntis kein
        Fach, aber einen Text wie "D-KA". Der ist aussagekraeftiger als
        ein Fragezeichen.
        """
        return "+".join(self.subjects) or self.note or self.group or "Termin"

    @property
    def key(self) -> str:
        """Fachlicher Schluessel, falls die WebUntis-id wechselt."""
        return f"{self.date}|{self.start}|{self.title}"

    @property
    def day(self) -> dt.date:
        return dt.date.fromisoformat(self.date)

    def to_json(self) -> dict:
        return dataclasses.asdict(self)

    @staticmethod
    def from_json(raw: dict) -> Lesson:
        fields = {f.name for f in dataclasses.fields(Lesson)}
        data = {k: v for k, v in raw.items() if k in fields}
        for name in ("subjects", "teachers", "rooms"):
            data[name] = tuple(data.get(name) or ())

        # Das Datum einmal probeweise parsen. Ohne diese Zeile winkt
        # from_json jeden Unsinn durch -- ein deutsches Datum, eine Zahl,
        # ein leerer String -- und er faellt erst spaeter in within() oder
        # period_index() auf die Fuesse, ausserhalb jeder Absicherung.
        # Hier dagegen faengt ihn der Aufrufer in load_state ab und
        # ueberspringt den Eintrag, so wie es der Kommentar dort verspricht.
        #
        # Bewusst OHNE str(): Die Zahl 20260914 waere als Zeichenkette ein
        # gueltiges ISO-Datum, bliebe im Feld aber eine Zahl -- und Lesson.day
        # stuerzte spaeter doch ab. fromisoformat() lehnt alles ab, was keine
        # Zeichenkette ist, mit einem TypeError, den load_state mitfaengt.
        dt.date.fromisoformat(data.get("date"))

        return Lesson(**data)


#: Aenderungsarten, nach Wichtigkeit sortiert -- bestimmt die Reihenfolge
#: in der Nachricht.
KINDS = (
    "cancelled",     # faellt aus
    "uncancelled",   # Ausfall zurueckgenommen
    "added",         # zusaetzlicher Termin
    "removed",       # aus dem Plan genommen
    "subject",       # anderes Fach
    "teacher",       # Vertretung
    "room",          # Raumwechsel
    "time",          # verschoben
    "marked",        # von WebUntis als Aenderung markiert, Felder gleich
    "unmarked",      # Markierung zurueckgenommen
    "note",          # nur Zusatztext
)

LABELS = {
    "cancelled": "entfällt",
    "uncancelled": "findet doch statt",
    "added": "neuer Termin",
    "removed": "nicht mehr im Plan",
    "subject": "Fachwechsel",
    "teacher": "Vertretung",
    "room": "Raumwechsel",
    "time": "verschoben",
    "marked": "als Änderung markiert",
    "unmarked": "wieder regulär",
    "note": "Info geändert",
}

ICONS = {
    "cancelled": "❌", "uncancelled": "✅", "added": "➕", "removed": "➖",
    "subject": "📚", "teacher": "👤", "room": "🚪", "time": "🕐",
    "marked": "⚠️", "unmarked": "✅", "note": "ℹ️",
}


@dataclass(frozen=True)
class Ferien:
    """Ein Eintrag der Ferienliste, beide Tage eingeschlossen."""

    von: dt.date
    bis: dt.date
    name: str = ""


@dataclass(frozen=True)
class Change:
    kind: str
    lesson: Lesson
    detail: str = ""

    @property
    def sort_key(self) -> tuple:
        rank = KINDS.index(self.kind) if self.kind in KINDS else len(KINDS)
        return (self.lesson.date, self.lesson.start, rank, self.lesson.title)


# ===========================================================================
#  WebUntis  (I/O)
# ===========================================================================

class UntisError(RuntimeError):
    """WebUntis ist nicht erreichbar oder antwortet nicht brauchbar."""


class AuthError(UntisError):
    """Zugangsdaten oder Schulkuerzel stimmen nicht. Wiederholen hilft nicht."""


class NothingToDo(UntisError):
    """Kein Fehler, sondern ein Zustand.

    Ferien, Wochenende, oder das Schuljahr ist noch nicht angelegt. Der Bot
    muss das ruhig aussitzen -- und auf keinen Fall "alles entfaellt" melden.
    """


def _text(value: Any) -> str:
    return str(value).strip() if value is not None else ""


def normalise(period: Any,
              resolve: Callable[[str, Iterable], tuple[str, ...]]) -> Lesson:
    """Wandelt ein WebUntis-Objekt in eine Lesson.

    'resolve' loest Fach-/Raum-/Lehrer-IDs in Namen auf. Als Funktion
    hereingereicht, damit diese Funktion selbst ohne Netz testbar bleibt.
    """
    raw = getattr(period, "_data", {}) or {}
    code = getattr(period, "code", None)

    return Lesson(
        uid=raw.get("id"),
        date=f"{period.start:%Y-%m-%d}",
        start=f"{period.start:%H:%M}",
        end=f"{period.end:%H:%M}",
        subjects=resolve("subjects", raw.get("su")),
        teachers=resolve("teachers", raw.get("te")),
        rooms=resolve("rooms", raw.get("ro")),
        status=code if code in (CANCELLED, IRREGULAR) else REGULAR,
        note=_text(raw.get("substText")) or _text(raw.get("lstext")),
        group=_text(raw.get("sg")),
        lesson_no=raw.get("lsnumber"),
    )


#: Bricht die Verbindung schon beim Anmelden ab, wird so lange neu
#: angeklopft: alle zwei Sekunden, hoechstens eine Minute.
#:
#: Seit dem 21.12. verwirft der WebUntis-Server von GitHub aus die ersten
#: Verbindungen noch beim TLS-Handschlag ("Connection reset", "SSL EOF").
#: Gemessen am 22.12. auf sechs Runnern: In 18 von 18 Faellen kam eine
#: Verbindung durch, im schlechtesten beim 13. Versuch nach 29 Sekunden,
#: und einmal offen hielt sie (90 von 90 Folgeanfragen). Adresse und
#: TLS-Version spielten keine Rolle. 2.14 versuchte es dreimal und gab
#: damit in drei von vier Faellen zu frueh auf.
#:
#: Zwei Grenzen, weil ein Abbruch sofort kommt, ein Timeout erst nach
#: NETWORK_TIMEOUT: Die Zeit deckelt den einen, die Anzahl den anderen.
VERBINDUNGSPAUSE = 2                          # Sekunden
VERBINDUNGSVERSUCHE = 30
VERBINDUNGSFRIST = 60                         # Sekunden

#: Nur diese Fehler sind ein Abbruch der Leitung, den ein zweiter Versuch
#: heilen kann. Eine abgelehnte Anmeldung oder eine Fehlerantwort des
#: Servers wird nicht wiederholt -- die waere beim zweiten Mal dieselbe.
VERBINDUNGSFEHLER = (requests.ConnectionError, requests.Timeout)

#: Prozessweiter Cache fuer Untis.ferien(), Schluessel wie beim Stundenraster.
_FERIEN_CACHE: dict[tuple[str, str], tuple[Ferien, ...]] = {}

#: Prozessweiter Cache fuer Untis.timegrid(), Schluessel (Server, Schule).
#: Siehe Docstring dort -- das Raster ist ueber ein Schuljahr praktisch
#: konstant, ein neuer GitHub-Actions-Lauf startet ohnehin frisch.
_TIMEGRID_CACHE: dict[tuple[str, str], dict[int, list[tuple[str, str, str]]]] = {}


class Untis:
    """Duenne Huelle um die webuntis-Bibliothek.

    Haelt saemtliches WebUntis-Wissen an einem Ort: Anmeldung, Aufloesung
    von IDs zu Namen, Schuljahresgrenzen, Abrufwege.
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self._session: Any = None
        self._lookup: dict[str, dict[int, str]] = {}

    # -- Lebenszyklus ------------------------------------------------------

    def __enter__(self) -> Untis:
        # Bewusst erst hier: alert und wachhund brauchen kein WebUntis.
        # Laege der Import oben, haengte die Stoermeldung an einer
        # Bibliothek, die sie gar nicht benutzt.
        import webuntis

        self._session = webuntis.Session(
            server=self.cfg.untis_server,
            school=self.cfg.untis_school,
            username=self.cfg.untis_user,
            password=self.cfg.untis_password,
            useragent=USER_AGENT,
        )
        frist = time.monotonic() + VERBINDUNGSFRIST
        for versuch in range(1, VERBINDUNGSVERSUCHE + 1):
            try:
                self._session.login()
                break
            except Exception as exc:
                name = type(exc).__name__
                if "Credential" in name or "Auth" in name:
                    raise AuthError(
                        f"Anmeldung abgelehnt ({exc}).\n"
                        "  Pruefe WEBUNTIS_USERNAME, WEBUNTIS_PASSWORD und "
                        "WEBUNTIS_SCHOOL."
                    ) from exc
                if (not isinstance(exc, VERBINDUNGSFEHLER)
                        or versuch == VERBINDUNGSVERSUCHE
                        or time.monotonic() >= frist):
                    raise UntisError(
                        f"Verbindung zu {self.cfg.untis_server} fehlgeschlagen "
                        f"({versuch}. Versuch): {exc}"
                    ) from exc
                time.sleep(VERBINDUNGSPAUSE)

        if versuch > 1:
            log.info("Verbindung zu WebUntis erst im %d. Versuch", versuch)
        log.info("Bei WebUntis angemeldet (%s / %s)",
                 self.cfg.untis_server, self.cfg.untis_school)
        return self

    def __exit__(self, *exc_info) -> None:
        if self._session is not None:
            try:
                self._session.logout(suppress_errors=True)
            except Exception:
                pass
            self._session = None

    # -- Namensaufloesung --------------------------------------------------

    def _table(self, kind: str) -> dict[int, str]:
        """ID -> Name fuer subjects/rooms/teachers, einmal pro Sitzung geholt.

        Schlaegt der Abruf fehl (viele Schueler-Accounts duerfen die
        Lehrerliste nicht lesen), bleibt die Tabelle leer -- dann greift der
        Rueckfall auf die Namen in den Rohdaten der Stunde.
        """
        if kind not in self._lookup:
            try:
                items = getattr(self._session, kind)()
                self._lookup[kind] = {
                    int(i.id): _text(i.name) for i in items if _text(i.name)
                }
                log.debug("%s: %d Eintraege aufgeloest", kind, len(self._lookup[kind]))
            except Exception as exc:
                log.debug("%s nicht abrufbar (%s) -- nutze Rohdaten", kind, exc)
                self._lookup[kind] = {}
        return self._lookup[kind]

    def _resolver(self) -> Callable[[str, Iterable], tuple[str, ...]]:
        def resolve(kind: str, entries: Iterable) -> tuple[str, ...]:
            table = self._table(kind)
            out = []
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                name = table.get(entry.get("id")) or _text(entry.get("name"))
                if name:
                    out.append(name)
            return tuple(sorted(out))
        return resolve

    # -- Schuljahre --------------------------------------------------------

    def schoolyears(self) -> list[Any]:
        try:
            return sorted(self._session.schoolyears(), key=lambda y: y.start)
        except Exception as exc:
            log.debug("Schuljahre nicht abrufbar: %s", exc)
            return []

    def timegrid(self) -> dict[int, list[tuple[str, str, str]]]:
        """Offizielles Stundenraster: Wochentag -> [(Start, Ende, Name), ...].

        Wochentag als Python-Zaehlung (Montag=0), sortiert nach Start.
        Der Name ("1", "2", ...) ist die Schulstunden-Nummer -- daraus
        werden Doppelstunden erkannt und beschriftet.

        Liefert ein leeres dict, wenn der Abruf scheitert (fehlende Rechte,
        Netzfehler, oder eine kaputte Zeile darin) -- der Aufrufer faellt
        dann auf Einzelzeilen ohne Doppelstunden-Zusammenfassung zurueck,
        statt den ganzen Lauf zu gefaehrden.

        Pro Prozess einmal geholt und dann zwischengespeichert: Das Raster
        aendert sich innerhalb eines Schuljahres praktisch nie, aber
        watch() ruft check_once() rund zwoelfmal pro Stunde auf -- ohne
        Cache waeren elf von zwoelf Abrufen reine Verschwendung. Ein neuer
        GitHub-Actions-Lauf startet ohnehin einen frischen Prozess, der
        Cache veraltet also von selbst nach spaetestens einer Stunde.
        """
        cache_key = (self.cfg.untis_server, self.cfg.untis_school)
        if cache_key in _TIMEGRID_CACHE:
            return _TIMEGRID_CACHE[cache_key]

        try:
            days = self._session.timegrid_units()
            grid: dict[int, list[tuple[str, str, str]]] = {}
            for day in days:
                weekday = (day.day - 2) % 7   # WebUntis: 1=So..7=Sa -> Python: 0=Mo
                units = sorted(
                    ((u.start.strftime("%H:%M"), u.end.strftime("%H:%M"), str(u.name))
                     for u in day.time_units),
                    key=lambda u: u[0],
                )
                grid[weekday] = units
        except Exception as exc:
            log.debug("Stundenraster nicht abrufbar: %s", exc)
            # Bewusst NICHT gecacht -- der naechste Poll darf es erneut versuchen.
            return {}

        _TIMEGRID_CACHE[cache_key] = grid
        return grid

    def ferien(self) -> tuple[Ferien, ...]:
        """Ferien und Feiertage laut WebUntis; leer, wenn nicht abrufbar.

        Einmal je Prozess, auch ein Fehlschlag: Gibt die Schule die Liste
        nicht heraus, antwortet sie beim naechsten Mal genauso.
        """
        cache_key = (self.cfg.untis_server, self.cfg.untis_school)
        if cache_key not in _FERIEN_CACHE:
            try:
                liste = tuple(sorted(
                    (Ferien(h.start.date(), h.end.date(), str(h.name))
                     for h in self._session.holidays()), key=lambda f: f.von))
            except Exception as exc:
                log.info("Ferienliste nicht abrufbar: %s", exc)
                liste = ()
            _FERIEN_CACHE[cache_key] = liste
        return _FERIEN_CACHE[cache_key]

    def clamp(self, start: dt.date, end: dt.date) -> tuple[dt.date, dt.date]:
        """Beschneidet das Fenster auf ein einzelnes Schuljahr.

        WebUntis lehnt Abfragen ab, die eine Schuljahresgrenze ueberschreiten
        oder ganz ausserhalb liegen.
        """
        years = self.schoolyears()
        if not years:
            return start, end

        covering = [y for y in years if y.start.date() <= start <= y.end.date()] or \
                   [y for y in years if y.start.date() <= end <= y.end.date()]

        if not covering:
            upcoming = [y for y in years if y.start.date() > end]
            hint = (
                f"Das naechste Schuljahr ({upcoming[0].name}) beginnt am "
                f"{upcoming[0].start:%d.%m.%Y}."
                if upcoming else
                f"Das letzte eingetragene Schuljahr ({years[-1].name}) endete am "
                f"{years[-1].end:%d.%m.%Y}; das neue ist noch nicht angelegt."
            )
            raise NothingToDo(
                f"Kein Schuljahr deckt {start:%d.%m.} bis {end:%d.%m.%Y} ab. {hint}"
            )

        year = covering[0]
        new = (max(start, year.start.date()), min(end, year.end.date()))
        if new != (start, end):
            log.info("Fenster auf Schuljahr %s beschnitten: %s bis %s",
                     year.name, *new)
        return new

    # -- Abruf -------------------------------------------------------------

    def timetable(self, start: dt.date, end: dt.date) -> list[Lesson]:
        """Holt den Stundenplan. Probiert persoenlichen Plan, dann Klassenplan."""
        start, end = self.clamp(start, end)
        resolve = self._resolver()
        problems: list[str] = []
        answered = False

        for label, getter in self._strategies(start, end):
            try:
                periods = list(getter())
            except Exception as exc:
                problems.append(f"{label}: {exc}")
                continue

            # Eine saubere Antwort beendet die Suche -- auch wenn sie leer
            # ist. Sonst liefert der Bot bei einem leeren persoenlichen Plan
            # stillschweigend den KLASSENPLAN: eine voellig andere
            # Datenmenge, die als Massen-Aenderung durchschlagen wuerde.
            answered = True
            if periods:
                lessons = self._convert(periods, resolve)
                if not lessons:
                    # WebUntis lieferte Stunden, aber KEINE liess sich lesen.
                    # Das ist ein Defekt (API-Aenderung?), kein leeres
                    # Fenster -- als "leer" durchgereicht wuerde daraus eine
                    # Massenmeldung "alles nicht mehr im Plan".
                    raise UntisError(
                        f"{len(periods)} Stunden empfangen, keine davon lesbar "
                        "-- vermutlich hat sich das WebUntis-Format geaendert."
                    )
                log.info("Abruf ueber %s: %d Stunden", label, len(lessons))
                return lessons

            problems.append(f"{label}: 0 Stunden")
            break

        if answered:
            # WebUntis hat sauber geantwortet, im Fenster steht nur nichts.
            raise NothingToDo(
                f"Keine Stunden zwischen {start:%d.%m.} und {end:%d.%m.%Y} "
                "(Wochenende, Ferien, oder der Plan ist noch nicht gefuellt)."
            )

        raise UntisError("Kein Stundenplan abrufbar:\n  - " + "\n  - ".join(problems))

    def _strategies(self, start: dt.date, end: dt.date) -> list[tuple[str, Callable]]:
        ways: list[tuple[str, Callable]] = [
            ("my_timetable", lambda: self._session.my_timetable(start=start, end=end)),
        ]
        if self.cfg.untis_klasse:
            ways.append((f"klasse:{self.cfg.untis_klasse}",
                         lambda: self._by_klasse(start, end)))
        return ways

    def _by_klasse(self, start: dt.date, end: dt.date) -> Iterable:
        wanted = self.cfg.untis_klasse.lower()
        klassen = list(self._session.klassen())
        match = next((k for k in klassen if _text(k.name).lower() == wanted), None)
        if match is None:
            available = ", ".join(sorted(_text(k.name) for k in klassen)[:30])
            raise UntisError(f"Klasse {self.cfg.untis_klasse!r} unbekannt. "
                             f"Verfuegbar: {available}")
        return self._session.timetable(klasse=match, start=start, end=end)

    @staticmethod
    def _convert(periods: Sequence, resolve: Callable) -> list[Lesson]:
        """Eine unlesbare Stunde darf nie den ganzen Lauf kippen."""
        lessons = []
        for period in periods:
            try:
                lessons.append(normalise(period, resolve))
            except Exception as exc:
                log.warning("Stunde uebersprungen (%s): %r",
                            exc, getattr(period, "_data", None))
        return sorted(lessons, key=chronological)


# ===========================================================================
#  Vergleich  (rein)
# ===========================================================================

#: Schulzeit in Ortszeit: werktags von 6 bis 19 Uhr. Ausserhalb davon
#: aendert sich ein Stundenplan praktisch nie -- eine Aenderung um 3 Uhr
#: nachts gibt es nicht, und was am Sonntagabend eingetragen wird, ist
#: montags frueh immer noch aktuell.
SCHOOL_FROM_HOUR = 6
SCHOOL_TO_HOUR = 19


def is_school_time(now: dt.datetime) -> bool:
    """Werktags zwischen 6 und 19 Uhr Ortszeit."""
    return now.weekday() < 5 and SCHOOL_FROM_HOUR <= now.hour < SCHOOL_TO_HOUR


def interval_for(now: dt.datetime, busy: int, idle: int) -> int:
    """Abfragetakt je nach Tageszeit: kurz in der Schulzeit, sonst lang.

    Der Bot laeuft rund um die Uhr, aber nachts und am Wochenende im
    Fuenfminutentakt zu fragen waere sinnlose Last -- fuer den Schulserver
    wie fuer uns. Jede Abfrage ist eine vollstaendige WebUntis-Anmeldung;
    im Dauerbetrieb waeren das knapp 300 pro Tag statt gut 100.

    Verpasst wird dabei nichts: Wird um 2 Uhr nachts etwas eingetragen,
    steht die Meldung spaetestens eine halbe Stunde spaeter im Chat --
    lange bevor sie jemanden interessiert.
    """
    return busy if is_school_time(now) else idle


#: So oft fragt der Bot WebUntis in der Ferienpause hoechstens. In der
#: Laufkette kommt das nie zum Zug: Jeder Lauf fragt an seinem Anfang
#: einmal, und er dauert kuerzer. Es deckelt nur sehr lange lokale Laeufe.
FERIEN_ABFRAGE = 6 * 3600                     # Sekunden


def ferienpause(heute: dt.date, ferien: Sequence[Ferien],
                leer: bool = False) -> str:
    """Pausiert der Bot heute? -> Grund in Worten, sonst "". Rein.

    In den Ferien ja -- ausser am letzten freien Tag: Dann wird schon der
    erste Schultag wieder normal ueberwacht, samt Abendvorschau. Ein
    einzelner Feiertag ist damit nie eine Pause. Haengt ein Wochenende an
    den Ferien, gilt es als frei.

    leer ist der Rueckfall fuer Schulen, die die Ferienliste nicht
    herausgeben: Steht eine ganze Woche nichts im Plan, sind Ferien.
    """
    def eintrag(tag: dt.date) -> Ferien | None:
        return next((f for f in ferien if f.von <= tag <= f.bis), None)

    morgen = heute + dt.timedelta(days=1)
    jetzt = eintrag(heute)
    if jetzt and (morgen.weekday() >= 5 or eintrag(morgen)):
        return f"{jetzt.name or 'Ferien'} bis {jetzt.bis:%d.%m.}"
    return "keine Stunden in den nächsten sieben Tagen" if leer else ""


def chronological(lesson: Lesson) -> tuple[str, str, str]:
    """Sortierschluessel fuer Stunden: Tag, Uhrzeit, fachlicher Schluessel.

    Der Schluessel als drittes Feld macht die Reihenfolge eindeutig -- ohne
    ihn haengt bei zwei gleichzeitigen Stunden (Parallelkurse) die
    Reihenfolge davon ab, wie WebUntis sie gerade ausliefert.
    """
    return (lesson.date, lesson.start, lesson.key)


def window_of(days: int, today: dt.date) -> tuple[dt.date, dt.date]:
    return today, today + dt.timedelta(days=days)


def overlap(
    new: tuple[dt.date, dt.date],
    old: tuple[dt.date, dt.date] | None,
) -> tuple[dt.date, dt.date] | None:
    """Der Zeitraum, in dem ein Vergleich ueberhaupt aussagekraeftig ist.

    Das Abruffenster rollt taeglich weiter. Was heute neu hineinrutscht, war
    gestern nicht im Blick -- diese Stunden sind also nicht "hinzugekommen",
    sie wurden nur noch nie betrachtet. Ohne diese Einschraenkung meldet der
    Bot jeden Tag einen kompletten Schultag als "neuer Termin".
    """
    if old is None:
        return None
    start, end = max(new[0], old[0]), min(new[1], old[1])
    return (start, end) if start <= end else None


def within(lessons: Iterable[Lesson],
           win: tuple[dt.date, dt.date] | None) -> list[Lesson]:
    if win is None:
        return list(lessons)
    start, end = win
    return [lesson for lesson in lessons if start <= lesson.day <= end]


def pair_up(
    old: Sequence[Lesson],
    new: Sequence[Lesson],
) -> tuple[list[tuple[Lesson, Lesson]], list[Lesson], list[Lesson]]:
    """Ordnet alte und neue Stunden einander zu.

    Zweistufig, weil keine Kennung allein genuegt:
      1. WebUntis-id   -- praezise, aber neu angelegte Vertretungen
                          bekommen eine neue id
      2. Datum|Zeit|Titel -- ueberlebt einen id-Wechsel

    Ohne Stufe 2 meldet der Bot "Stunde weg" plus "Stunde neu", wo in
    Wahrheit nur der Raum gewechselt hat.
    """
    pairs: list[tuple[Lesson, Lesson]] = []
    left, right = list(old), list(new)

    # Doppelte ids kaemen einem WebUntis-Fehler gleich, aber verlieren
    # duerfen wir dabei nichts: setdefault behaelt den ersten Treffer,
    # der Rest laeuft ueber die naechste Stufe.
    by_id: dict[int, Lesson] = {}
    for lesson in right:
        if lesson.uid is not None:
            by_id.setdefault(lesson.uid, lesson)

    matched_right: set[int] = set()
    rest_left: list[Lesson] = []

    for lesson in left:
        partner = by_id.get(lesson.uid) if lesson.uid is not None else None
        if partner is not None and id(partner) not in matched_right:
            pairs.append((lesson, partner))
            matched_right.add(id(partner))
        else:
            rest_left.append(lesson)

    # Stufe 2 vergibt NICHT der Reihe nach, sondern nach Guete: erst alle
    # denkbaren Paarungen bewerten, dann die besten zuerst festmachen.
    #
    # Der Unterschied ist nicht akademisch. Konkurrieren zwei alte Stunden
    # um denselben neuen Eintrag, gewaenne bei reihenfolge-basierter Vergabe
    # die zufaellig zuerst gelistete -- und der Bot meldete Aenderungen, die
    # es nicht gibt. Welche das ist, haengt allein daran, in welcher
    # Reihenfolge WebUntis den Zeitraum ausliefert.
    free = [lesson for lesson in right if id(lesson) not in matched_right]
    candidates: list[tuple[int, int, int, Lesson, Lesson]] = []
    for i, lesson in enumerate(rest_left):
        for j, other in enumerate(free):
            score = _match_score(lesson, other)
            if score > 1:
                candidates.append((-score, i, j, lesson, other))

    candidates.sort()  # bester Score zuerst, danach stabil nach Position
    taken_left: set[int] = set()
    taken_right: set[int] = set()

    for _score, i, j, lesson, other in candidates:
        if i in taken_left or j in taken_right:
            continue
        pairs.append((lesson, other))
        taken_left.add(i)
        taken_right.add(j)
        matched_right.add(id(other))

    still_left = [lesson for i, lesson in enumerate(rest_left)
                  if i not in taken_left]
    only_new = [lesson for lesson in right if id(lesson) not in matched_right]
    return pairs, still_left, only_new


def _match_score(lesson: Lesson, other: Lesson) -> int:
    """Wie sehr gleichen sich zwei Stunden? 0 = gar nicht.

    Gebraucht, wenn die WebUntis-id gewechselt hat -- das passiert, sobald
    eine Vertretung neu angelegt wird. Ohne Bewertung wuerden parallele
    Kurse (Sport A und Sport B in derselben Stunde) vertauscht und vier
    Aenderungen gemeldet, wo keine ist.

    Unterrichtsnummer und Fach wiegen am schwersten: Sie ueberdauern
    Raum- und Lehrerwechsel.
    """
    if other.date != lesson.date or other.start != lesson.start:
        return 0  # andere Zeit: keine Entsprechung

    score = 1  # gleiche Zeit ist nur die Grundvoraussetzung
    if lesson.lesson_no is not None and other.lesson_no == lesson.lesson_no:
        score += 8
    if lesson.subjects and other.subjects == lesson.subjects:
        score += 4
    if lesson.title == other.title:
        score += 2
    if lesson.rooms and other.rooms == lesson.rooms:
        score += 1

    # Ein Wert von 1 heisst: nur die Uhrzeit stimmt, sonst nichts. Dann ist
    # es eher eine andere Stunde -- lieber "entfallen" + "neu" melden.
    return score


def _join(values: Sequence[str]) -> str:
    return ", ".join(values) if values else "—"


def _field_changes(old: Lesson, new: Lesson) -> list[Change]:
    """Die Aenderungen an Fach, Lehrkraft, Raum und Zeit.

    Eigene Funktion, weil compare() sie an zwei Stellen braucht: beim
    normalen Vergleich und bei einer zurueckgenommenen Absage.
    """
    changes: list[Change] = []
    for kind, attr in (("subject", "subjects"),
                       ("teacher", "teachers"),
                       ("room", "rooms")):
        before, after = getattr(old, attr), getattr(new, attr)
        if before != after:
            changes.append(Change(kind, new, f"{_join(before)} → {_join(after)}"))

    if old.date != new.date:
        # Verlegung auf einen anderen Tag. Wurde frueher nie gemeldet:
        # bleibt die WebUntis-id gleich, greift die Zuordnung ueber sie --
        # und verglichen wurden nur die Uhrzeiten.
        changes.append(Change("time", new,
                              f"{day_header(old.date)} → {day_header(new.date)}"))
    elif (old.start, old.end) != (new.start, new.end):
        changes.append(Change("time", new,
                              f"{old.start}-{old.end} → {new.start}-{new.end}"))
    return changes


def compare(old: Lesson, new: Lesson) -> list[Change]:
    """Vergleicht eine zugeordnete Stunde Feld fuer Feld."""
    # Ausfall hat Vorrang: Wenn die Stunde entfaellt, interessiert niemanden
    # mehr, dass sich nebenbei der Raum geaendert hat.
    if old.status != CANCELLED and new.status == CANCELLED:
        return [Change("cancelled", new, new.note)]

    if new.status == CANCELLED:
        # Weiterhin abgesagt. Die Felder einer abgesagten Stunde sind
        # niemandem eine Meldung wert -- ein GEAENDERTER Zusatztext schon:
        # Ueber ihn teilt die Schule mit, was aus der Stunde stattdessen
        # wird ("findet jetzt doch in R2 statt"). Dieser Zweig gab frueher
        # pauschal [] zurueck und verschluckte damit genau diese Nachricht.
        if old.note != new.note:
            return [Change("note", new, new.note or "(entfernt)")]
        return []

    if old.status == CANCELLED:
        # Der Ausfall ist zurueckgenommen -- und damit sind Raum und
        # Vertretung wieder wichtig. Frueher stand hier nur "findet doch
        # statt"; wer das las, ging in den alten Raum zur alten Lehrkraft.
        # Die Ruecknahme bleibt die Leitaenderung (Rang in KINDS), die
        # Felder haengen sich an.
        #
        # Ein WEGGEFALLENER Hinweis wird hier bewusst nicht gemeldet: Der
        # Text einer abgesagten Stunde ist fast immer die Absagebegruendung
        # ("Lehrkraft erkrankt"), und dass die hinfaellig ist, sagt schon
        # "findet doch statt". Ein NEUER Text dagegen ist eine Nachricht.
        head = Change("uncancelled", new, "Der Ausfall wurde zurückgenommen")
        if new.note and new.note != old.note:
            head = dataclasses.replace(head, detail=f"{head.detail} · {new.note}")
        return [head, *_field_changes(old, new)]

    changes = _field_changes(old, new)

    if changes:
        # Der Vertretungstext gehoert an die wichtigste Aenderung, nicht in
        # eine eigene Zeile -- und er darf nicht verlorengehen, nur weil
        # sich nebenbei der Raum geaendert hat.
        if new.note != old.note:
            first = changes[0]
            zusatz = new.note or "Hinweis entfernt"
            detail = f"{first.detail} · {zusatz}" if first.detail else zusatz
            changes[0] = dataclasses.replace(first, detail=detail)
        return changes

    # Kein Feld hat sich geaendert. Trotzdem kann WebUntis die Stunde als
    # Aenderung markiert haben (code "irregular") -- bei Schulen, die keine
    # Lehrerdaten herausgeben, ist das oft das EINZIGE sichtbare Signal
    # einer Vertretung. Ohne diese Pruefung bliebe sie unbemerkt.
    if old.status != new.status:
        kind = "marked" if new.status == IRREGULAR else "unmarked"
        return [Change(kind, new, new.note or describe(new))]

    if old.note != new.note:
        return [Change("note", new, new.note or "(entfernt)")]

    return []


def describe(lesson: Lesson) -> str:
    parts = []
    if lesson.rooms:
        parts.append(f"Raum {_join(lesson.rooms)}")
    if lesson.teachers:
        parts.append(_join(lesson.teachers))
    if lesson.note:
        parts.append(lesson.note)
    return " · ".join(parts)


def diff(
    old: Sequence[Lesson],
    new: Sequence[Lesson],
    win: tuple[dt.date, dt.date] | None = None,
) -> list[Change]:
    """Alle Unterschiede zwischen zwei Stundenplaenen."""
    old, new = within(old, win), within(new, win)
    pairs, only_old, only_new = pair_up(old, new)

    changes: list[Change] = []
    for before, after in pairs:
        changes.extend(compare(before, after))

    for lesson in only_new:
        kind = "cancelled" if lesson.status == CANCELLED else "added"
        changes.append(Change(kind, lesson, describe(lesson)))

    for lesson in only_old:
        # Eine bereits gemeldete Absage, die aus dem Plan faellt, ist keine
        # Neuigkeit mehr.
        if lesson.status != CANCELLED:
            changes.append(Change("removed", lesson))

    changes.sort(key=lambda c: c.sort_key)
    return changes


class Implausible(RuntimeError):
    """Die neuen Daten sehen nach einer Stoerung aus, nicht nach Aenderungen."""


def check_plausible(
    old: Sequence[Lesson],
    new: Sequence[Lesson],
    win: tuple[dt.date, dt.date] | None,
    max_vanish: float = 0.7,
) -> None:
    """Bremse gegen Massen-Fehlalarme.

    Liefert WebUntis wegen Wartung oder eines Session-Problems eine leere
    oder stark reduzierte Antwort, wuerde ein naiver Vergleich "alles
    entfaellt" melden. Genau das macht solche Bots unbrauchbar.

    Das Fenster ist Pflicht: Ohne Beschneidung zaehlen Stunden als
    verschwunden, die nur aus dem rollenden Fenster gerutscht sind.
    """
    old, new = within(old, win), within(new, win)
    alive = [lesson for lesson in old if lesson.status != CANCELLED]
    if not alive:
        return

    if not new:
        raise Implausible(
            f"WebUntis lieferte 0 Stunden, gespeichert waren {len(alive)}."
        )

    _pairs, only_old, _only_new = pair_up(old, new)
    new_keys = {lesson.key for lesson in new}
    vanished = [lesson for lesson in only_old
                if lesson.status != CANCELLED and lesson.key not in new_keys]

    ratio = len(vanished) / len(alive)
    if ratio > max_vanish:
        raise Implausible(
            f"{len(vanished)} von {len(alive)} Stunden ({ratio:.0%}) auf einmal "
            "verschwunden -- sieht nach einem Datenproblem aus."
        )


# ===========================================================================
#  Nachrichten  (rein)
# ===========================================================================

WEEKDAYS = ("Montag", "Dienstag", "Mittwoch", "Donnerstag",
            "Freitag", "Samstag", "Sonntag")


def esc(text: Any) -> str:
    return html.escape(str(text), quote=False)


def day_header(date: str) -> str:
    try:
        day = dt.date.fromisoformat(date)
    except ValueError:
        return date
    return f"{WEEKDAYS[day.weekday()]}, {day:%d.%m.}"


def relative(date: str, today: dt.date) -> str:
    try:
        delta = (dt.date.fromisoformat(date) - today).days
    except ValueError:
        return ""
    return {0: "heute", 1: "morgen", 2: "übermorgen"}.get(delta, "")


#: Ab so vielen EINTRAEGEN wird zusammengefasst statt aufgelistet. Eine
#: Nachricht mit 50 Zeilen liest niemand -- die Information "der ganze Plan
#: ist neu" steckt ohnehin in der Zahl.
#:
#: Gezaehlt werden Eintraege, nicht Change-Objekte: Der haeufigste echte
#: Fall -- Vertretung MIT Raumwechsel -- erzeugt pro Stunde zwei Changes,
#: die build_entries() danach zu EINER Zeile buendelt. An Changes gemessen
#: loesten schon 20 betroffene Stunden die Kurzfassung aus, obwohl die
#: ausfuehrliche Nachricht nur 20 Zeilen gehabt haette.
BULK_THRESHOLD = 40

#: Wochentag (Python-Zaehlung, Montag=0) -> [(Start, Ende, Stundenname), ...],
#: sortiert nach Start. Kommt von Untis.timegrid(); leer, wenn nicht abrufbar.
Periods = dict[int, list[tuple[str, str, str]]]


def period_index(lesson: Lesson, periods: Periods) -> int | None:
    """Position der Stunde im Tagesraster, oder None ohne Treffer."""
    for i, (start, _end, _name) in enumerate(periods.get(lesson.day.weekday(), [])):
        if start == lesson.start:
            return i
    return None


def period_name(lesson: Lesson, periods: Periods) -> str | None:
    idx = period_index(lesson, periods)
    if idx is None:
        return None
    return periods[lesson.day.weekday()][idx][2]


def _consecutive(a: Change, b: Change, periods: Periods) -> bool:
    """True, wenn b's Stunde im Raster direkt auf a's folgt (keine
    Freistunde dazwischen)."""
    ia, ib = period_index(a.lesson, periods), period_index(b.lesson, periods)
    return ia is not None and ib is not None and ib == ia + 1


def group_doppelstunden(
    changes: Sequence[Change], periods: Periods
) -> list[list[Change]]:
    """Fasst lueckenlos aufeinanderfolgende, gleichartige Aenderungen zu
    einem Block zusammen -- eine Doppelstunde soll als EIN Eintrag
    erscheinen, nicht als zwei wortgleiche Zeilen.

    Erst nach (Tag, Art, Detail, Fach) bucketn, DANACH innerhalb jedes
    Buckets nach Perioden-Index verketten -- nicht einfach benachbarte
    Listeneintraege pruefen. Grund: Eine Vertretung MIT Raumwechsel liefert
    aus compare() zwei Change-Objekte pro Stunde (kind="teacher" und
    kind="room"), also fuer eine Doppelstunde die Reihenfolge
    [teacher@1, room@1, teacher@2, room@2] -- da liegen die beiden
    zusammengehoerigen teacher-Aenderungen nie nebeneinander. Reine
    Listen-Nachbarschaft haette die Zusammenfassung damit ausgerechnet im
    haeufigsten Fall (Vertretung) nie ausgeloest.

    "Lueckenlos" heisst: im offiziellen Stundenraster ohne freie Stunde
    dazwischen -- nicht einfach Ende==Start, denn zwischen zwei Stunden
    liegt fast immer eine Pause (z. B. Ende 1. Stunde 08:25, Beginn 2.
    Stunde 08:30). Ohne das Raster wuerde entweder gar nichts zusammen-
    gefasst (die Pause sieht wie eine Luecke aus) oder schlimmer, falsch
    zusammengefasst (zwei zufaellig gleich benannte Stunden mit einer
    echten Freistunde dazwischen). Deshalb: kein Raster verfuegbar (leeres
    dict) -> es wird nie zusammengefasst, jede Aenderung bleibt eine
    eigene Zeile -- identisch zum alten Verhalten ohne diese Funktion.
    """
    buckets: dict[tuple, list[Change]] = {}
    order: list[tuple] = []
    for change in changes:
        # Die Kursgruppe gehoert in den Schluessel, sonst landen zwei
        # Parallelkurse desselben Fachs (Sportgruppe A und B) im selben
        # Bucket. Die Verkettung sortiert dort nach Startzeit und wuerde
        # Stunde 4 der einen Gruppe an Stunde 3 der anderen haengen --
        # ein Block, den es nie gab.
        key = (change.lesson.date, change.kind, change.detail,
               change.lesson.title, change.lesson.group)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append(change)

    groups: list[list[Change]] = []
    for key in order:
        bucket = sorted(buckets[key], key=lambda c: c.lesson.start)
        chain: list[list[Change]] = []
        for change in bucket:
            if chain and _consecutive(chain[-1][-1], change, periods):
                chain[-1].append(change)
            else:
                chain.append([change])
        groups.extend(chain)

    # Bucket-Reihenfolge war nach erstem Auftreten in `changes`, nicht mehr
    # chronologisch -- fuer die Nachricht wieder nach sort_key ordnen.
    groups.sort(key=lambda g: g[0].sort_key)
    return groups


def block_label(group: Sequence[Change], periods: Periods) -> str:
    """'1. Stunde' fuer eine Einzelstunde, '1./2. Stunde' fuer einen Block.

    Die Uhrzeit bleibt der Rueckfall, wenn das Raster fehlt oder die Stunde
    nicht darin steht (Sondertermine liegen oft quer zum Raster). Frueher
    stand bei Einzelstunden IMMER die Uhrzeit -- in einer Nachricht, die
    daneben "1./2. Stunde" schreibt, las sich das wie zwei verschiedene
    Arten von Angabe. Jetzt ist es dieselbe Sprache wie im Stundenplan,
    und die Uhrzeit erscheint nur noch dort, wo es nichts Besseres gibt.
    """
    if len(group) == 1:
        name = period_name(group[0].lesson, periods)
        return f"{name}. Stunde" if name else group[0].lesson.start
    names = [period_name(c.lesson, periods) for c in group]
    if len(group) == 2:
        return f"{names[0]}./{names[1]}. Stunde"
    return f"{names[0]}.–{names[-1]}. Stunde"


@dataclass(frozen=True)
class Entry:
    """Ein Eintrag der Nachricht: eine Stunde -- oder ein Doppelstunden-
    Block -- mit allem, was sich daran geaendert hat.

    Warum das noetig ist: Eine Vertretung MIT Raumwechsel liefert aus
    compare() zwei Change-Objekte fuer dieselbe Stunde. Ohne diese
    Buendelung stuende der Block zweimal untereinander in der Nachricht,
    mit identischer Zeit und identischem Fach -- ausgerechnet der
    haeufigste echte Fall saehe damit am unuebersichtlichsten aus.
    """

    label: str                    # "1./2. Stunde" oder, ohne Raster, "07:40"
    date: str
    title: str
    changes: tuple[Change, ...]   # nach Wichtigkeit sortiert, siehe KINDS

    @property
    def lead(self) -> Change:
        """Die wichtigste Aenderung -- sie bestimmt das Symbol.

        Bei "Vertretung + Raumwechsel" soll 👤 stehen, nicht 🚪: Wer
        vertritt, ist die groessere Nachricht als wo.
        """
        return self.changes[0]

    @property
    def labels(self) -> str:
        return ", ".join(LABELS.get(c.kind, c.kind) for c in self.changes)

    @property
    def details(self) -> list[str]:
        """Die Erlaeuterungen, ohne Leere und ohne Dopplungen.

        Zwei Aenderungen desselben Blocks koennen denselben Text tragen
        (etwa ein Raumwechsel R1 -> R2 neben einem Lehrerwechsel, dessen
        Kuerzel zufaellig gleich lauten). Zweimal dieselbe Zeile
        untereinander sieht nach einem Fehler aus.
        """
        gesehen: list[str] = []
        for change in self.changes:
            if change.detail and change.detail not in gesehen:
                gesehen.append(change.detail)
        return gesehen

    @property
    def sort_key(self) -> tuple:
        return min(c.sort_key for c in self.changes)


def build_entries(changes: Sequence[Change], periods: Periods) -> list[Entry]:
    """Verdichtet die Aenderungen zu den Eintraegen der Nachricht.

    Zwei Stufen, und die Reihenfolge ist nicht vertauschbar:

      1. group_doppelstunden() fasst GLEICHARTIGE Aenderungen lueckenlos
         aufeinanderfolgender Stunden zu einem Block zusammen.
      2. Hier werden die verschiedenen ARTEN desselben Blocks gebuendelt.

    Erst nach Stufe 1 steht fest, welche Bloecke es ueberhaupt gibt --
    und die koennen je Art unterschiedlich weit reichen: Eine Vertretung
    laeuft vielleicht ueber beide Stunden, der Raumwechsel nur ueber die
    erste. Deshalb geht das Label (also der Block) in den Schluessel ein
    und nicht bloss die Stunde: Aenderungen mit unterschiedlicher
    Reichweite bleiben getrennte Eintraege, sonst wuerde die Nachricht
    behaupten, der Raum habe sich in beiden Stunden geaendert.

    Die Kursgruppe gehoert aus demselben Grund in den Schluessel wie das
    Label: Zwei Parallelkurse desselben Fachs zur selben Stunde --
    Sportgruppe A entfaellt, Sportgruppe B wechselt nur den Raum -- ergaeben
    sonst EINEN Eintrag "entfaellt, Raumwechsel". Wer in Gruppe B ist, liest
    "entfaellt" und bleibt zu Hause.
    """
    blocks: dict[tuple, list[Change]] = {}
    for block in group_doppelstunden(changes, periods):
        key = (block[0].lesson.date, block_label(block, periods),
               block[0].lesson.title, block[0].lesson.group)
        # block[0] vertritt den ganzen Block -- die uebrigen Mitglieder sind
        # nach Konstruktion wortgleich, genau das war der Sinn von Stufe 1.
        blocks.setdefault(key, []).append(block[0])

    entries = []
    for (date, label, title, _group), members in blocks.items():
        # Heute redundant -- group_doppelstunden() liefert bereits nach
        # sort_key geordnet, und alle Mitglieder eines Eintrags teilen sich
        # Tag und Blockbeginn, unterscheiden sich also nur im Rang. Die
        # Sortierung steht hier trotzdem: Von ihr haengt ab, welches Symbol
        # der Eintrag traegt und in welcher Reihenfolge die Arten stehen --
        # das soll nicht daran haengen, wie eine andere Funktion sortiert.
        # Die Invariante selbst sichert
        # test_gruppierung_liefert_gruppen_in_sortierter_reihenfolge.
        members.sort(key=lambda c: c.sort_key)
        entries.append(Entry(label, date, title, tuple(members)))
    entries.sort(key=lambda e: e.sort_key)
    return entries


def render(changes: Sequence[Change], today: dt.date,
           header: str = "Stundenplan-Änderungen", bulk_note: str = "",
           periods: Periods | None = None) -> str:
    """Baut die Telegram-Nachricht, nach Tagen gruppiert.

    Je Eintrag eine Stunde beziehungsweise ein Doppelstunden-Block, mit
    allen Aenderungsarten daran gebuendelt -- siehe build_entries().

    Mit periods (dem offiziellen Stundenraster) tragen die Eintraege
    Schulstunden-Nummern ("1./2. Stunde") und aufeinanderfolgende
    gleichartige Aenderungen werden zusammengefasst. Ohne periods (None
    oder leer) steht ueberall die Uhrzeit und es wird nichts
    zusammengefasst -- jede Stunde bleibt ein eigener Eintrag.
    """
    if not changes:
        return ""

    # Erst verdichten, dann ueber die Laenge entscheiden: Gemessen wird die
    # Nachricht, die tatsaechlich entstuende -- siehe BULK_THRESHOLD.
    entries = build_entries(changes, periods or {})
    if len(entries) >= BULK_THRESHOLD:
        return render_summary(changes, bulk_note)

    lines = [f"<b>{esc(header)}</b>"]
    if bulk_note:
        lines.append(f"<i>{esc(bulk_note)}</i>")
    current: str | None = None

    for entry in entries:
        if entry.date != current:
            current = entry.date
            rel = relative(current, today)
            suffix = f" <i>({rel})</i>" if rel else ""
            lines.append("")
            lines.append(f"<b>{esc(day_header(current))}</b>{suffix}")

        icon = ICONS.get(entry.lead.kind, "•")
        lines.append(f"{icon} <b>{esc(entry.label)}</b> · "
                     f"{esc(entry.title)} — {esc(entry.labels)}")
        for detail in entry.details:
            lines.append(f"    <i>{esc(detail)}</i>")

    return "\n".join(lines)


def render_summary(changes: Sequence[Change], bulk_note: str = "") -> str:
    """Kurzfassung bei sehr vielen Aenderungen.

    Zaehlt nach Art und nennt die betroffenen Tage, statt fuenfzig Zeilen
    aufzulisten. Wer es genau wissen will, schaut in WebUntis.
    """
    counts: dict[str, int] = {}
    for change in changes:
        counts[change.kind] = counts.get(change.kind, 0) + 1

    days = sorted({c.lesson.date for c in changes})
    lines = ["<b>Stundenplan-Änderungen</b>"]
    if bulk_note:
        lines.append(f"<i>{esc(bulk_note)}</i>")
    lines.append("")
    lines.append(f"<b>{len(changes)} "
                 f"Änderung{'en' if len(changes) != 1 else ''}</b> an "
                 f"{len(days)} Tag{'en' if len(days) != 1 else ''}:")

    for kind in KINDS:
        if kind in counts:
            lines.append(f"{ICONS.get(kind, '•')} {counts[kind]}× "
                         f"{esc(LABELS.get(kind, kind))}")

    lines.append("")
    spanne = (f"{day_header(days[0])} bis {day_header(days[-1])}"
              if len(days) > 1 else day_header(days[0]))
    lines.append(f"<i>Betroffen: {esc(spanne)}</i>")
    lines.append("<i>Einzelheiten stehen in WebUntis.</i>")
    return "\n".join(lines)


#: Symbol je Status in der Tagesuebersicht. Regulaere Stunden bekommen ein
#: unauffaelliges Zeichen: Auffallen sollen die Ausnahmen.
TAG_ICONS = {REGULAR: "▫️", CANCELLED: "❌", IRREGULAR: "⚠️"}


def _tagesbloecke(lessons: Sequence[Lesson],
                  periods: Periods) -> list[list[Lesson]]:
    """Fasst lueckenlos aufeinanderfolgende, gleiche Stunden zusammen.

    Dieselbe Regel wie bei den Aenderungsmeldungen (group_doppelstunden):
    "lueckenlos" heisst im Raster direkt hintereinander, und ohne Raster
    wird nie zusammengefasst. Gleich heisst: alles, was in der Zeile steht
    -- sonst verschwaende etwa ein Raumwechsel zur zweiten Stunde in einer
    Doppelstunde, die es so nicht gibt. Die Kursgruppe gehoert dazu, damit
    Parallelkurse getrennte Zeilen bleiben.
    """
    ketten: dict[tuple, list[list[Lesson]]] = {}
    for lesson in sorted(lessons, key=chronological):
        art = (lesson.title, lesson.group, lesson.rooms, lesson.teachers,
               lesson.status, lesson.note)
        bisher = ketten.setdefault(art, [])
        if bisher:
            ia = period_index(bisher[-1][-1], periods)
            ib = period_index(lesson, periods)
            if ia is not None and ib is not None and ib == ia + 1:
                bisher[-1].append(lesson)
                continue
        bisher.append([lesson])
    bloecke = [block for liste in ketten.values() for block in liste]
    bloecke.sort(key=lambda block: chronological(block[0]))
    return bloecke


def tagesuebersicht(lessons: Sequence[Lesson], tag: dt.date,
                    periods: Periods | None = None,
                    stand: dt.datetime | None = None) -> str:
    """Der Stundenplan eines Tages als Telegram-Nachricht (Befehl /today).

    Anders als render() zeigt sie den ganzen Tag, nicht nur Aenderungen --
    und deshalb immer die Uhrzeit, auch wo das Raster eine Nummer kennt:
    Wer morgens nachsieht, will wissen, wann er wo sein muss.
    """
    datum = tag.isoformat()
    heute = [lesson for lesson in lessons if lesson.date == datum]
    kopf = f"<b>📅 {esc(day_header(datum))}</b>"
    fuss = f"<i>Stand {stand:%H:%M} Uhr</i>" if stand else ""

    if not heute:
        return "\n".join(z for z in (kopf, "Keine Stunden im Plan.", fuss) if z)

    zeilen = [kopf, "", *_tageszeilen(heute, periods or {}), "",
              f"<i>{_tageszahlen(heute)}</i>" + (f"\n{fuss}" if fuss else "")]
    return "\n".join(zeilen)


def _tageszeilen(stunden: Sequence[Lesson], periods: Periods) -> list[str]:
    """Eine Zeile je Block (Doppelstunde zusammengefasst), Infotext darunter."""
    zeilen: list[str] = []
    for block in _tagesbloecke(stunden, periods):
        erste, letzte = block[0], block[-1]
        # Bloecke entstehen nur aus Stunden mit Rasterplatz; fehlt der
        # Name, ist es eine Einzelstunde quer zum Raster -- dann nur die
        # Uhrzeit.
        namen = [period_name(lesson, periods) for lesson in block]
        if None in namen:
            label = ""
        elif len(block) == 1:
            label = f"{namen[0]}."
        elif len(block) == 2:
            label = f"{namen[0]}./{namen[1]}."
        else:
            label = f"{namen[0]}.–{namen[-1]}."

        titel = esc(erste.title)
        titel = f"<s>{titel}</s>" if erste.status == CANCELLED else f"<b>{titel}</b>"
        teile = [titel]
        if erste.rooms:
            teile.append(esc(_join(erste.rooms)))
        if erste.teachers:
            teile.append(esc(_join(erste.teachers)))
        zusatz = {CANCELLED: " — entfällt", IRREGULAR: " — geändert"}.get(
            erste.status, "")

        vorne = f"{TAG_ICONS.get(erste.status, '▫️')} "
        if label:
            vorne += f"<b>{esc(label)}</b> "
        zeilen.append(f"{vorne}{erste.start}–{letzte.end} · "
                      f"{' · '.join(teile)}{zusatz}")
        # Ohne Fach ist der Infotext schon der Titel (Lesson.title) --
        # zweimal untereinander saehe nach einem Fehler aus.
        if erste.note and erste.note != erste.title:
            zeilen.append(f"    <i>{esc(erste.note)}</i>")
    return zeilen


def _tageszahlen(stunden: Sequence[Lesson]) -> str:
    """'6 Stunden · 1 entfällt · 2 geändert'"""
    ausfall = sum(1 for lesson in stunden if lesson.status == CANCELLED)
    geaendert = sum(1 for lesson in stunden if lesson.status == IRREGULAR)
    zahlen = [f"{len(stunden)} Stunde{'' if len(stunden) == 1 else 'n'}"]
    if ausfall:
        zahlen.append(f"{ausfall} entfällt" if ausfall == 1
                      else f"{ausfall} entfallen")
    if geaendert:
        zahlen.append(f"{geaendert} geändert")
    return " · ".join(zahlen)


#: So weit schaut /tomorrow voraus, wenn morgen nichts im Plan steht: eine
#: Woche reicht ueber Wochenende und Brueckentage. Ferien nicht -- wer in den
#: Herbstferien fragt, will nicht den Plan von in zwei Wochen.
SCHULTAG_SUCHE = 7                            # Tage


def naechster_schultag(lessons: Sequence[Lesson], ab: dt.date,
                       tage: int = SCHULTAG_SUCHE) -> dt.date:
    """Der erste Tag ab `ab` mit Stunden im Plan; ohne Treffer `ab`. Rein.

    Ausgefallene Stunden zaehlen mit: Faellt morgen alles aus, ist genau
    das die Antwort -- nicht der Plan von uebermorgen.
    """
    belegt = {lesson.date for lesson in lessons}
    for i in range(tage):
        tag = ab + dt.timedelta(days=i)
        if tag.isoformat() in belegt:
            return tag
    return ab


def morgenuebersicht(lessons: Sequence[Lesson], morgen: dt.date,
                     periods: Periods | None = None,
                     stand: dt.datetime | None = None) -> str:
    """Der Plan fuer morgen als Telegram-Nachricht (Befehl /tomorrow). Rein.

    Freitagabend ist "morgen" ein Samstag, und eine leere Antwort hilft da
    niemandem. Steht morgen nichts im Plan, kommt deshalb der naechste
    Schultag -- mit Hinweis, damit niemand den Montag fuer morgen haelt.
    """
    tag = naechster_schultag(lessons, morgen)
    text = tagesuebersicht(lessons, tag, periods, stand)
    if tag != morgen:
        text = ("<i>Morgen stehen keine Stunden im Plan. "
                f"Der nächste Schultag:</i>\n\n{text}")
    return text


#: Telegrams harte Grenze. Steht hier, obwohl der Code sie nie liest:
#: Sie ist die Begruendung fuer SPLIT_AT, und ein Test haelt den Abstand
#: fest. Ohne sie waere die 3500 eine Zahl ohne Herkunft.
MAX_LEN = 4096

#: Der Schnitt liegt bewusst deutlich darunter. Geschnitten wird an
#: Zeilengrenzen, und offene Tags werden am Ende neu geschlossen -- beides
#: macht das Stueck laenger, als der Zaehler beim Schneiden wusste.
SPLIT_AT = 3500

#: Was beim Schneiden nicht auseinandergerissen werden darf: ein Tag und
#: eine HTML-Entitaet. Mitten durchgeschnitten ergibt beides Zeichen, die
#: Telegram mit "can't parse entities" ablehnt.
_UNBREAKABLE = re.compile(r"<[^>]*>|&[#0-9A-Za-z]{1,10};")

_TAG = re.compile(r"<(/?)([a-zA-Z][a-zA-Z0-9]*)[^>]*>")


def _open_tags(text: str) -> list[str]:
    """Die am Ende von text noch offenen Tags, von aussen nach innen."""
    stack: list[str] = []
    for match in _TAG.finditer(text):
        if match.group(1):
            if stack and stack[-1] == match.group(2):
                stack.pop()
        else:
            stack.append(match.group(2))
    return stack


def _cut_point(line: str, budget: int) -> int:
    """Groesste Position <= budget, die in keinem Tag und keiner Entitaet liegt."""
    pos = budget
    for start, end in (m.span() for m in _UNBREAKABLE.finditer(line)):
        if start < pos < end:
            return start   # die Bereiche sind disjunkt: einer trifft, dann Schluss
    return pos


def _split_long_line(line: str, limit: int) -> tuple[str, str]:
    """Zerlegt eine einzelne ueberlange Zeile in (Kopf, Rest).

    Der Kopf schliesst die an der Schnittstelle offenen Tags, der Rest
    oeffnet sie wieder. Ohne das liefert ein sehr langer substText einen
    Teil, der "<i>xxx..." beginnt und ohne "</i>" endet -- Telegram lehnt
    ihn mit "can't parse entities" ab, und _send_chunk schickt AUSGERECHNET
    DIESEN Teil als Klartext hinterher. Die Nachricht kommt an, sieht aber
    in der Mitte anders aus als aussen herum.

    Notfallausweg ist ein Schnitt ohne die rettenden Tags. Er greift nur,
    wenn die schliessenden Tags selbst nicht mehr ins Limit passen -- bei
    der Verschachtelungstiefe dieser Nachrichten (nie mehr als eine) kommt
    das nicht vor. Gemessen: bei limit 500 bis 4000 in 40.000 zufaelligen
    Nachrichten kein einziges Mal, SPLIT_AT ist 3500.

    Frueher war dieser Ausweg ein harter Schnitt auf line[:limit] -- und
    der zerschnitt ausgerechnet das, wogegen diese Funktion antritt: Tags
    und Entitaeten. Das Stueck endete auf "<i" und das naechste begann mit
    "ndex>", das Telegram dann als sichtbaren Text zeigte. Jetzt wird auch
    im Notfall nur an einer unverfaenglichen Stelle geschnitten. Die
    Auszeichnung bleibt dabei unausgeglichen -- Telegram lehnt das Stueck
    ab und _send_chunk schickt es als Klartext, was sichtbar, aber heil
    ist. Ein zerrissenes Tag verdirbt dagegen zwei Stuecke.
    """
    reserve = sum(len(tag) + 3 for tag in _open_tags(line[:limit]))
    pos = _cut_point(line, max(1, limit - reserve))
    stack = _open_tags(line[:pos])
    zu = "".join(f"</{tag}>" for tag in reversed(stack))
    auf = "".join(f"<{tag}>" for tag in stack)

    # pos > len(auf) sichert den Fortschritt: Der Rest muss kuerzer werden,
    # sonst dreht sich die Schleife in split() ewig.
    if pos <= len(auf) or pos + len(zu) > limit:
        # "or limit" ist kein Schoenheitsfehler, sondern die Abbruchgarantie:
        # Beginnt die Zeile mit einem Tag, das allein schon laenger ist als
        # das Limit, liefert _cut_point 0 -- und ein Schnitt bei 0 liesse
        # die Schleife in split() ewig laufen. Dann gilt Fortschritt vor
        # Formatierung.
        hart = _cut_point(line, limit) or limit
        return line[:hart], line[hart:]
    return line[:pos] + zu, auf + line[pos:]


def split(text: str, limit: int = SPLIT_AT) -> list[str]:
    """Teilt lange Nachrichten an Zeilengrenzen.

    Telegram bricht ueber 4096 Zeichen ab. An Zeilengrenzen zu teilen haelt
    ausserdem die HTML-Auszeichnung heil -- alle Tags stehen zeilenintern.
    Passt eine EINZELNE Zeile nicht ins Limit, uebernimmt
    _split_long_line(); nur dort muss die Auszeichnung von Hand gerettet
    werden.
    """
    if len(text) <= limit:
        return [text]

    parts: list[str] = []
    buffer: list[str] = []
    size = 0

    for line in text.split("\n"):
        while len(line) > limit:
            if buffer:
                parts.append("\n".join(buffer))
                buffer, size = [], 0
            kopf, line = _split_long_line(line, limit)
            parts.append(kopf)
        if size + len(line) + 1 > limit and buffer:
            parts.append("\n".join(buffer))
            buffer, size = [], 0
        buffer.append(line)
        size += len(line) + 1

    if buffer:
        parts.append("\n".join(buffer))
    return [p for p in parts if p.strip()]


def strip_html(text: str) -> str:
    """Macht aus der HTML-Nachricht lesbaren Klartext.

    Rueckfallebene: Sollte Telegram die Auszeichnung einmal nicht annehmen,
    geht die Meldung trotzdem raus -- lieber ohne Fettschrift als gar nicht.
    """
    plain = re.sub(r"<[^>]+>", "", text)
    return html.unescape(plain)


# -- Woche, einzelne Tage, Knoepfe -----------------------------------------

WOCHENTAGE_KURZ = ("Mo", "Di", "Mi", "Do", "Fr", "Sa", "So")

#: Was nach "/day" stehen darf, ausser Wochentag und Datum.
RELATIVE_TAGE = {"heute": 0, "morgen": 1, "übermorgen": 2, "uebermorgen": 2}


def montag_von(tag: dt.date) -> dt.date:
    return tag - dt.timedelta(days=tag.weekday())


def woche_fuer(heute: dt.date) -> dt.date:
    """Der Montag der Woche, die /week zeigt. Rein.

    Die laufende -- am Wochenende aber schon die naechste: Samstags will
    niemand mehr wissen, was am Montag davor war.
    """
    return montag_von(heute) + dt.timedelta(days=7 if heute.weekday() >= 5 else 0)


def tag_aus(text: str, heute: dt.date) -> dt.date | None:
    """Liest den Tag aus "/day ...". Rein. None, wenn nichts passt.

    Wochentage gelten ab heute, heute eingeschlossen ("mo", "Montag").
    Ein Datum ohne Jahr ("14.10.") ist das naechstgelegene: Im Dezember
    meint "07.01." den kommenden Januar, im Januar "20.12." den vergangenen
    Dezember. Das ISO-Format kommt von den Knoepfen.
    """
    wort = text.strip().lower().rstrip(".")
    if not wort:
        return None
    if wort in RELATIVE_TAGE:
        return heute + dt.timedelta(days=RELATIVE_TAGE[wort])
    if len(wort) >= 2:
        for nummer, name in enumerate(WEEKDAYS):
            if name.lower().startswith(wort):
                return heute + dt.timedelta(days=(nummer - heute.weekday()) % 7)
    try:
        return dt.date.fromisoformat(wort)
    except ValueError:
        pass
    treffer = re.fullmatch(r"(\d{1,2})\.(\d{1,2})(?:\.(\d{2}|\d{4}))?", wort)
    if not treffer:
        return None
    tag, monat, jahr = treffer.groups()
    if jahr:
        try:
            return dt.date(int(jahr) + (2000 if len(jahr) == 2 else 0),
                           int(monat), int(tag))
        except ValueError:
            return None
    kandidaten = []
    for versatz in (-1, 0, 1):
        try:
            kandidaten.append(dt.date(heute.year + versatz, int(monat), int(tag)))
        except ValueError:
            pass                              # 30.02., 29.02. ausserhalb Schaltjahr
    return min(kandidaten, key=lambda k: abs(k - heute)) if kandidaten else None


def wochenuebersicht(lessons: Sequence[Lesson], montag: dt.date,
                     periods: Periods | None = None,
                     stand: dt.datetime | None = None,
                     limit: int | None = None) -> list[str]:
    """Die Woche ab montag als Telegram-Nachricht (Befehl /week). Rein.

    Jeder Tag ein zuklappbarer Block -- ausser, er weicht ab: Ausfaelle und
    Aenderungen sollen ohne Tippen zu sehen sein. Samstag und Sonntag nur,
    wenn dort etwas steht.

    Eine Liste, weil eine volle Woche ueber die Grenze einer Nachricht
    kommen kann. split() taugt dafuer nicht: Es schneidet an Zeilen, und
    ein Zitatblock geht ueber mehrere -- hier wird an Tagesgrenzen geteilt.
    """
    periods = periods or {}
    limit = limit or SPLIT_AT
    kopf = (f"<b>🗓 Woche vom {montag:%d.%m.} bis "
            f"{montag + dt.timedelta(days=4):%d.%m.}</b>")
    fuss = f"<i>Stand {stand:%H:%M} Uhr</i>" if stand else ""

    bloecke: list[str] = []
    alle: list[Lesson] = []
    for versatz in range(7):
        datum = (montag + dt.timedelta(days=versatz)).isoformat()
        stunden = [lesson for lesson in lessons if lesson.date == datum]
        name = f"<b>{esc(day_header(datum))}</b>"
        if not stunden:
            if versatz < 5:
                bloecke.append(f"{name} · keine Stunden im Plan")
            continue
        alle += stunden
        status = {lesson.status for lesson in stunden}
        zeichen = ("❌ " if CANCELLED in status else
                   "⚠️ " if IRREGULAR in status else "")
        zitat = "blockquote" if zeichen else "blockquote expandable"
        zeilen = "\n".join(_tageszeilen(stunden, periods))
        bloecke.append(f"{zeichen}{name} · {_tageszahlen(stunden)}\n"
                       f"<{zitat}>{zeilen}</blockquote>")

    if not alle:
        return ["\n".join(z for z in (kopf, "Keine Stunden im Plan.", fuss) if z)]

    summe = f"<i>Woche: {_tageszahlen(alle)}</i>"
    bloecke.append(f"{summe}\n{fuss}" if fuss else summe)
    teile = [kopf]
    for block in bloecke:
        if len(teile[-1]) + 1 + len(block) > limit:
            teile.append(block)
        else:
            teile[-1] += "\n" + block
    return teile


def _kurz(tag: dt.date) -> str:
    return f"{WOCHENTAGE_KURZ[tag.weekday()]} {tag:%d.%m.}"


def schultag_daneben(tag: dt.date, schritt: int) -> dt.date:
    """Der Werktag davor (schritt=-1) oder danach (+1). Rein."""
    tag += dt.timedelta(days=schritt)
    while tag.weekday() >= 5:
        tag += dt.timedelta(days=schritt)
    return tag


def tag_knoepfe(tag: dt.date) -> dict:
    """Knoepfe unter einer Tagesuebersicht: blaettern, zur Woche. Rein.

    callback_data ist "befehl:datum" -- dieselben Befehle wie getippt, das
    Postfach braucht so keinen zweiten Weg.
    """
    vor, nach = schultag_daneben(tag, -1), schultag_daneben(tag, 1)
    return {"inline_keyboard": [[
        {"text": f"‹ {_kurz(vor)}", "callback_data": f"day:{vor}"},
        {"text": "Woche", "callback_data": f"week:{montag_von(tag)}"},
        {"text": f"{_kurz(nach)} ›", "callback_data": f"day:{nach}"},
    ]]}


def woche_knoepfe(montag: dt.date) -> dict:
    vor, nach = montag - dt.timedelta(days=7), montag + dt.timedelta(days=7)
    return {"inline_keyboard": [[
        {"text": f"‹ ab {vor:%d.%m.}", "callback_data": f"week:{vor}"},
        {"text": "Heute", "callback_data": "today:"},
        {"text": f"ab {nach:%d.%m.} ›", "callback_data": f"week:{nach}"},
    ]]}


#: Die feste Tastatur unten im Chat. Ein Knopf schickt seinen Text als
#: Nachricht -- befehle_aus() nimmt Befehlsnamen deshalb auch ohne "/".
TASTATUR = {
    "keyboard": [[{"text": "Heute"}, {"text": "Morgen"}],
                 [{"text": "Woche"}, {"text": "Status"}]],
    "is_persistent": True,
    "resize_keyboard": True,
}


# -- Abendvorschau ---------------------------------------------------------

def vorschau_faellig(jetzt: dt.datetime, uhrzeit: dt.time | None,
                     erledigt: str) -> str:
    """Ist die Abendvorschau dran? -> "tag", "woche" oder "". Rein.

    Sonntags die ganze Woche, sonst der naechste Tag. Ob dort ueberhaupt
    Schule ist, zeigt erst der Abruf -- Freitag und Samstag gehen deshalb
    nicht leer aus, sie schicken nur nichts.
    """
    if uhrzeit is None or jetzt.time() < uhrzeit:
        return ""
    if erledigt == jetzt.date().isoformat():
        return ""
    return "woche" if jetzt.weekday() == 6 else "tag"


def vorschau_teile(art: str, lessons: Sequence[Lesson], ab: dt.date,
                   periods: Periods | None = None,
                   stand: dt.datetime | None = None,
                   nur_aenderungen: bool = False) -> list[str]:
    """Die Abendvorschau als Nachricht(en); leer, wenn es nichts zu sagen gibt. Rein.

    Nichts zu sagen heisst: kein Unterricht (Wochenende, Ferien), oder --
    mit nur_aenderungen -- alles wie immer.
    """
    if art == "woche":
        bis = (ab + dt.timedelta(days=6)).isoformat()
        stunden = [lesson for lesson in lessons if ab.isoformat() <= lesson.date <= bis]
    else:
        stunden = [lesson for lesson in lessons if lesson.date == ab.isoformat()]
    if not stunden:
        return []
    if nur_aenderungen and all(lesson.status == REGULAR for lesson in stunden):
        return []
    if art == "woche":
        return wochenuebersicht(stunden, ab, periods, stand)
    return ["<i>🌙 Vorschau auf morgen</i>\n"
            + tagesuebersicht(stunden, ab, periods, stand)]


# -- Status ----------------------------------------------------------------

@dataclass
class Laufbericht:
    """Was watch() ueber den laufenden Lauf weiss -- fuer /status.

    watch() schreibt, das Postfach liest. Beide laufen im selben Faden (das
    Postfach IST der Schlaf von watch), Sperren braucht es also nicht.
    """

    lauf: str = ""                            # GITHUB_RUN_NUMBER, sonst leer
    beginn: dt.datetime | None = None
    durchlaeufe: int = 0
    letzte: dt.datetime | None = None
    ergebnis: str = ""                        # OK, IDLE, FAILED
    meldung: str = ""
    fehlschlaege: int = 0
    naechste: dt.datetime | None = None
    nachfolger: bool | None = None            # None: ohne Laufkette
    pause: str = ""                           # Grund der Ferienpause


def dauer_text(sekunden: float) -> str:
    minuten = max(0, int(sekunden // 60))
    if minuten < 60:
        return f"{minuten} Min."
    return f"{minuten // 60} Std. {minuten % 60} Min."


def statusbericht(bericht: Laufbericht | None, cfg: Config,
                  jetzt: dt.datetime) -> str:
    """Antwort auf /status: Lebt der Bot, und wie geht es ihm? Rein."""
    if bericht is None or bericht.letzte is None:
        return "<b>🤖 untisbot</b>\nIn diesem Lauf gab es noch keine Abfrage."

    gestoert = bericht.ergebnis == FAILED
    zeilen = ["<b>⚠️ untisbot hat gerade Probleme</b>" if gestoert
              else "<b>🤖 untisbot läuft</b>", ""]
    if gestoert:
        zustand = f"fehlgeschlagen ({bericht.fehlschlaege}× in Folge)"
    else:
        zustand = "in Ordnung"
    zeilen.append(f"Letzte Abfrage: {bericht.letzte:%H:%M} Uhr · {zustand}")
    if bericht.meldung:
        zeilen.append(f"<i>{esc(bericht.meldung[:200])}</i>")
    if bericht.pause:
        zeilen.append(f"🏖 Ferienpause: {esc(bericht.pause)}. Ich sehe nur alle "
                      "paar Stunden nach; Befehle beantworte ich weiter sofort.")
    elif bericht.naechste:
        zeilen.append(f"Nächste Abfrage: gegen {bericht.naechste:%H:%M} Uhr")

    lauf = f"Lauf #{bericht.lauf}" if bericht.lauf else "Dieser Lauf"
    seit = (dauer_text((jetzt - bericht.beginn).total_seconds())
            if bericht.beginn else "?")
    # "Abfrage", nicht "Pruefung": Wer zur Schule geht, liest dabei Klausur.
    zeilen.append(f"{esc(lauf)} seit {seit} · {bericht.durchlaeufe} "
                  f"Abfrage{'' if bericht.durchlaeufe == 1 else 'n'}")
    if bericht.nachfolger is not None:
        zeilen.append("Nachfolger: angemeldet" if bericht.nachfolger else
                      "Nachfolger: noch nicht angemeldet (kommt nach "
                      f"{NACHFOLGER_MINDESTLAUFZEIT // 60} Minuten)")

    zeilen.append("")
    if cfg.abendvorschau:
        zusatz = ", nur bei Änderungen" if cfg.vorschau_nur_aenderungen else ""
        zeilen.append(f"Abendvorschau: {cfg.abendvorschau:%H:%M} Uhr{zusatz}")
    else:
        zeilen.append("Abendvorschau: aus")
    zeilen.append(f"Zustand: {zustand_art(cfg)}")
    zeilen.append(f"<i>Version {VERSION}</i>")
    return "\n".join(zeilen)


# ===========================================================================
#  Telegram  (I/O)
# ===========================================================================

API = "https://api.telegram.org"
TIMEOUT = 20
ATTEMPTS = 3

#: Bei diesen Antworten lohnt ein erneuter Versuch.
RETRY_CODES = {429, 500, 502, 503, 504}


class TelegramError(RuntimeError):
    """Telegram hat die Anfrage nicht angenommen."""


class TelegramConfigError(TelegramError):
    """Dauerhaft falsch -- Token, Chat-ID oder Berechtigung.

    Getrennt von den voruebergehenden Fehlern, weil hier Wiederholen
    sinnlos ist und ein Mensch eingreifen muss.
    """


HINTS = {
    401: "Der Token wird abgelehnt. Pruefe TELEGRAM_BOT_TOKEN -- auf GitHub "
         "unter Settings -> Secrets and variables -> Actions.",
    403: "Der Bot darf diesem Chat nicht schreiben. Blockiert oder aus der "
         "Gruppe entfernt?",
    400: "Meist eine falsche TELEGRAM_CHAT_ID ('chat not found') -- der Chat "
         "muss vom Menschen mit /start eroeffnet worden sein.",
    404: "Der Token existiert nicht (mehr).",
}


def scrub(text: str, token: str) -> str:
    """Entfernt den Bot-Token aus einem Fehlertext.

    requests nennt in Netzwerkfehlern die vollstaendige URL, und die
    enthaelt den Token:

        Max retries exceeded with url: /bot123456:AAH-geheim/sendMessage

    Ungefiltert stuende das Geheimnis damit in der Fehlermeldung -- und die
    wird bis in die Job-Ausgabe durchgereicht. GitHub maskiert registrierte
    Secrets in seinen Logs, aber lokal maskiert niemand, und eine
    weitergereichte Fehlermeldung ist schnell in einem Chat gelandet.
    """
    return text.replace(token, "<TOKEN>") if token else text


def telegram_call(token: str, method: str, payload: dict,
                  timeout: float = TIMEOUT, attempts: int = ATTEMPTS) -> dict:
    """Ruft die Telegram-API auf, mit Wiederholung bei Stoerungen.

    timeout und attempts nur fuers Postfach: Ein getUpdates haelt die
    Verbindung bewusst bis zu LANGPOLL Sekunden offen, und wiederholt wird
    dort ohnehin -- mit der naechsten Abholung.
    """
    url = f"{API}/bot{token}/{method}"
    last: Exception | None = None

    for attempt in range(1, attempts + 1):
        try:
            response = requests.post(url, json=payload, timeout=timeout)
            data = response.json()
        except requests.RequestException as exc:
            last = TelegramError(
                f"Netzwerkfehler bei {method}: {scrub(str(exc), token)}")
        except ValueError:
            last = TelegramError(f"Unlesbare Antwort bei {method} "
                                 f"(HTTP {response.status_code})")
        else:
            if data.get("ok"):
                return data.get("result", {})

            code = data.get("error_code")
            desc = data.get("description", "")
            message = f"{method} -> {code}: {desc}"
            hint = HINTS.get(code)
            if hint:
                message += f"\n  {hint}"

            if code not in RETRY_CODES:
                raise TelegramConfigError(message)

            last = TelegramError(message)
            wait = (data.get("parameters") or {}).get("retry_after")
            _backoff(attempt, method, message, wait, attempts)
            continue

        _backoff(attempt, method, str(last), attempts=attempts)

    raise last or TelegramError(f"{method} nach {attempts} Versuchen gescheitert")


def _backoff(attempt: int, method: str, why: str,
             override: float | None = None, attempts: int = ATTEMPTS) -> None:
    if attempt >= attempts:
        return
    # Telegram nennt bei Flood-Control durchaus dreistellige Sekundenwerte.
    # Ungebremst blockierte das den 5-Minuten-Takt und liefe gegen das
    # Job-Zeitlimit -- deshalb gedeckelt.
    try:
        wait = (max(0.0, min(float(override), 30.0)) if override is not None
                else 2 ** (attempt - 1))
    except (TypeError, ValueError):
        wait = 2 ** (attempt - 1)
    log.warning("%s Versuch %d/%d fehlgeschlagen (%s) -- erneut in %.0fs",
                method, attempt, attempts, why[:120], wait)
    time.sleep(wait)


def send(cfg: Config, text: str, silent: bool = False,
         knoepfe: dict | None = None) -> int:
    """Schickt eine Nachricht an alle konfigurierten Chats.

    Nimmt Telegram die HTML-Auszeichnung nicht an, geht dieselbe Nachricht
    als Klartext raus. Eine Meldung darf nie an der Formatierung scheitern.
    Knoepfe haengen am letzten Teil -- dort, wo man weiterblaettern will.
    """
    chunks = split(text)
    complete = 0
    partial: list[str] = []
    problems: list[TelegramError] = []

    for nummer, chat in enumerate(cfg.telegram_chats, 1):
        done = 0
        try:
            for index, chunk in enumerate(chunks):
                _send_chunk(cfg, chat, chunk, silent,
                            knoepfe if index == len(chunks) - 1 else None)
                done += 1
                if index:
                    time.sleep(0.4)  # Telegrams Drosselung nicht reizen
            complete += 1
        except TelegramError as exc:
            # Pro Empfaenger abfangen: Haengt ein Chat, sollen die anderen
            # ihre Nachricht trotzdem bekommen -- sonst kaeme dieselbe
            # Meldung beim naechsten Durchlauf bei allen anderen erneut an.
            # Im Log die Position statt der ID, siehe chat_im_log().
            log.warning("Versand an %s fehlgeschlagen (%d/%d Teile): %s",
                        chat_im_log(nummer), done, len(chunks), exc)
            if done:
                partial.append(chat_im_log(nummer))
            problems.append(exc)

    if partial:
        # Ein halb zugestellter Empfaenger ist der unangenehmste Fall:
        # Wiederholen erzeugt Dopplungen, Schweigen verliert den Rest.
        # Sichtbar machen ist das Mindeste.
        log.error("Nur teilweise zugestellt an: %s", ", ".join(partial))

    if complete or partial:
        return complete + len(partial)

    # Kein einziger Empfaenger erreicht -- ein echter Fehlschlag.
    if not problems:
        raise TelegramError("Kein Empfaenger konfiguriert")

    # "Dauerhaft kaputt" nur melden, wenn ALLE Fehler dauerhaft sind.
    # Sonst haenge der Job an der zufaelligen Reihenfolge der Chats: ein
    # voruebergehender 503 daneben wuerde als Konfigurationsfehler gelten
    # und den ganzen Lauf beenden.
    if all(isinstance(p, TelegramConfigError) for p in problems):
        raise problems[0]
    raise next(p for p in problems if not isinstance(p, TelegramConfigError))


def chat_im_log(nummer: int) -> str:
    """So heisst ein Chat im Log: nach seiner Position, nie nach seiner ID.

    Die Lauf-Logs eines oeffentlichen Repos liest jeder. GitHub schwaerzt
    darin nur den exakten Wert eines Secrets -- steht in TELEGRAM_CHAT_ID
    "111,222", bleibt jede einzelne ID sichtbar.
    """
    return f"Chat {nummer}"


def _send_chunk(cfg: Config, chat: str, chunk: str, silent: bool,
                knoepfe: dict | None = None) -> None:
    payload: dict[str, Any] = {
        "chat_id": chat,
        "text": chunk,
        "parse_mode": "HTML",
        "disable_notification": silent,
        "link_preview_options": {"is_disabled": True},
    }
    if knoepfe:
        payload["reply_markup"] = knoepfe
    try:
        telegram_call(cfg.telegram_token, "sendMessage", payload)
    except TelegramConfigError as exc:
        text = str(exc).lower()
        if "parse" not in text and "entit" not in text:
            raise
        log.warning("HTML abgelehnt (%s) -- sende als Klartext", exc)
        payload.pop("parse_mode")
        payload["text"] = strip_html(chunk)
        telegram_call(cfg.telegram_token, "sendMessage", payload)


# ===========================================================================
#  Zustand  (I/O)
# ===========================================================================

@dataclass(frozen=True)
class State:
    exists: bool
    lessons: tuple[Lesson, ...] = ()
    window: tuple[dt.date, dt.date] | None = None
    saved_at: str = ""
    #: Fingerabdruck einer Datenlage, die beim letzten Lauf als unplausibel
    #: abgewiesen wurde. Kommt dieselbe Lage noch einmal, ist sie echt --
    #: siehe confirm_or_hold().
    pending: str = ""
    #: Tag (ISO), an dem die Abendvorschau zuletzt rausging. Steht hier und
    #: nicht im Speicher des Laufs: Bei der Uebergabe an den Nachfolger kaeme
    #: sie sonst ein zweites Mal.
    vorschau: str = ""
    #: Beginn (ISO) einer Stoerung, die schon gemeldet ist -- leer, solange
    #: alles laeuft. Aus demselben Grund hier wie vorschau: Der Nachfolger
    #: soll sie nicht noch einmal melden, aber entwarnen koennen.
    stoerung: str = ""


#: Nach so vielen ungewoehnlichen Durchlaeufen in Folge wird die Lage auch
#: dann akzeptiert, wenn die Daten dabei schwanken.
#:
#: Gezaehlt werden Sichtungen, nicht Minuten -- wie lange das dauert, haengt
#: also am Takt: im 5-Minuten-Takt der Schulzeit eine knappe halbe Stunde,
#: im 30-Minuten-Takt der Nacht zweieinhalb Stunden. Das ist vertretbar und
#: bleibt deshalb so: Ausgesessen wird immer nur eine MELDUNG, nie eine
#: Aenderung -- und nachts gibt es die ohnehin nicht. Zeitbasiert zu zaehlen
#: hiesse, einen Zeitstempel im Zustand mitzufuehren und bei jedem
#: Uhrensprung richtig zu deuten; das waere teurer als das Problem.
PENDING_LIMIT = 6


def parse_pending(raw: str) -> tuple[str, int]:
    """Zerlegt das gespeicherte 'fingerabdruck:zaehler'."""
    mark, _, count = (raw or "").partition(":")
    try:
        return mark, int(count)
    except ValueError:
        return mark, 1 if mark else 0


def confirm_or_hold(pending: str, mark: str) -> tuple[bool, str, int]:
    """Entscheidet, ob eine ungewoehnliche Datenlage als echt gilt.

    Liefert (bestaetigt, neuer_pending_Eintrag, Sichtung).

    Der Zaehler laeuft ueber JEDE ungewoehnliche Lage weiter, auch wenn
    sich die Daten dabei aendern. Wuerde er bei jedem Wechsel zurueck-
    gesetzt, koennte der Bot bei schwankenden Teilantworten unbegrenzt
    still bleiben -- ohne dass es jemand bemerkt.

    Zwei Wege zur Bestaetigung:
      * zweimal exakt dieselbe Lage  -> eindeutig kein Aussetzer
      * oder anhaltend ungewoehnlich -> nach PENDING_LIMIT Sichtungen ist
        auch schwankender Unsinn kein Schluckauf mehr
    """
    letzter, sichtung = parse_pending(pending)
    sichtung += 1
    bestaetigt = (letzter == mark and sichtung >= 2) or sichtung >= PENDING_LIMIT
    return bestaetigt, f"{mark}:{sichtung}", sichtung


def fingerprint(lessons: Sequence[Lesson]) -> str:
    """Kurzer, stabiler Fingerabdruck einer Stundenliste."""
    material = "|".join(sorted(f"{lesson.key}#{lesson.status}#{lesson.rooms}"
                               for lesson in lessons))
    return hashlib.sha256(material.encode()).hexdigest()[:16]


# -- Verschluesselung ------------------------------------------------------
#
# state.json liegt im oeffentlichen Repo: der ganze Stundenplan fuer eine
# Woche, mit Raeumen und Kursgruppen. Mit Schluessel steht dort nur noch
# ein unlesbarer Block, dazu Schema und Zeitstempel im Klartext -- die
# braucht die Diagnose der Testnachricht, und sie verraten nichts.
#
# Fernet aus der Bibliothek cryptography (AES mit HMAC): verbreitet,
# geprueft, und ein falscher Schluessel faellt auf, statt Muell zu
# entschluesseln. Alte Commits bleiben allerdings lesbar; die Geschichte
# eines Repos schreibt der Bot nicht um.

class ZustandGesperrt(RuntimeError):
    """state.json ist verschluesselt und laesst sich nicht oeffnen."""


@functools.lru_cache(maxsize=4)
def _tresor(schluessel: str) -> Any:
    """Der Fernet-Schluessel zu einem beliebigen Text.

    Ueber scrypt, damit auch ein selbst gewaehlter, kuerzerer
    UNTISBOT_STATE_KEY nicht in Sekunden zu erraten ist. Zwischengespeichert:
    scrypt ist absichtlich langsam, und gelesen wird alle paar Minuten.
    """
    from cryptography.fernet import Fernet  # nur wer verschluesselt, braucht es

    roh = hashlib.scrypt(schluessel.encode(), salt=b"untisbot/state.json",
                         n=2 ** 14, r=8, p=1, dklen=32)
    return Fernet(base64.urlsafe_b64encode(roh))


def _zustand_lesen(path: Path, schluessel: str) -> tuple[Any, bool]:
    """Liest state.json, entschluesselt bei Bedarf. -> (Inhalt, war verschluesselt)

    Wirft OSError oder ValueError bei einer kaputten Datei und
    ZustandGesperrt, wenn sie sich nicht oeffnen laesst.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not (isinstance(raw, dict) and "verschluesselt" in raw):
        return raw, False
    if not schluessel:
        raise ZustandGesperrt("state.json ist verschluesselt, UNTISBOT_STATE_KEY "
                              "steht aber auf aus")
    from cryptography.fernet import InvalidToken

    try:
        inhalt = _tresor(schluessel).decrypt(str(raw["verschluesselt"]).encode())
    except (InvalidToken, ValueError, TypeError):
        raise ZustandGesperrt("der Schluessel passt nicht zu state.json -- "
                              "neuer Bot-Token oder UNTISBOT_STATE_KEY?") from None
    return json.loads(inhalt), True


def _zustand_schreiben(path: Path, payload: dict, schluessel: str) -> None:
    """Schreibt state.json atomar, mit Schluessel verschluesselt."""
    if schluessel:
        inhalt = json.dumps(payload, ensure_ascii=False).encode()
        payload = {"schema": payload["schema"], "saved_at": payload["saved_at"],
                   "verschluesselt": _tresor(schluessel).encrypt(inhalt).decode()}

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(
        "w", encoding="utf-8", dir=path.parent,
        prefix=path.name + ".", suffix=".tmp", delete=False,
    )
    try:
        with tmp:
            json.dump(payload, tmp, ensure_ascii=False, indent=1)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp.name, path)
    except BaseException:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
        raise


def load_state(path: Path = STATE_FILE, schluessel: str = "") -> State:
    if not path.exists():
        log.info("Kein gespeicherter Zustand -- das ist der erste Lauf")
        return State(exists=False)

    try:
        raw, _ = _zustand_lesen(path, schluessel)
    except ZustandGesperrt as exc:
        # Wie ein Erstlauf: neu merken, nichts melden. Die Datei bleibt
        # liegen -- der naechste Speichervorgang ersetzt sie ohnehin, und
        # ihr Inhalt steht weiter in der Geschichte des Repos.
        log.warning("Zustand nicht lesbar (%s) -- wie Erstlauf", exc)
        return State(exists=False)
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        # Kaputte Datei beiseitelegen statt loeschen: sie ist die einzige
        # Spur, falls spaeter etwas nachvollzogen werden muss.
        log.warning("Zustandsdatei unlesbar (%s) -- wird ersetzt", exc)
        try:
            path.replace(path.with_suffix(".broken"))
        except OSError:
            pass
        return State(exists=False)

    # Die Huelle pruefen, nicht nur die Eintraege: Eine Datei mit einer
    # Liste statt eines Objekts wuerde sonst bis in check_once durchschlagen
    # -- und weil sie im Repo liegt, JEDEN weiteren Lauf toeten.
    if not isinstance(raw, dict) or not isinstance(raw.get("lessons", []), list):
        log.warning("Zustandsdatei hat ein unerwartetes Format -- wird ersetzt")
        try:
            path.replace(path.with_suffix(".broken"))
        except OSError:
            pass
        return State(exists=False)

    if raw.get("schema") != SCHEMA:
        log.warning("Zustand hat Schema %s, erwartet %s -- wird verworfen",
                    raw.get("schema"), SCHEMA)
        return State(exists=False)

    # Ohne lesbares Fenster liesse sich der Vergleichszeitraum nicht
    # bestimmen -- das saehe aus wie "Fenster komplett verschoben" und
    # wuerde anstehende Aenderungen stillschweigend verwerfen. Lieber
    # sauber als Erstlauf behandeln.
    try:
        win = raw.get("window") or {}
        window = (dt.date.fromisoformat(win["from"]), dt.date.fromisoformat(win["to"]))
    except (KeyError, TypeError, ValueError) as exc:
        log.warning("Gespeichertes Zeitfenster unlesbar (%s) -- wie Erstlauf", exc)
        return State(exists=False)

    # Einzelne kaputte Eintraege ueberspringen statt den Lauf zu kippen.
    # state.json liegt im Repo -- ein ungefangener Fehler hier wuerde JEDEN
    # weiteren Lauf toeten, bis ein Mensch eingreift.
    lessons: list[Lesson] = []
    for item in raw.get("lessons", []):
        try:
            lessons.append(Lesson.from_json(item))
        except (TypeError, AttributeError, ValueError) as exc:
            log.warning("Gespeicherte Stunde unlesbar, uebersprungen (%s): %r",
                        exc, item)

    if raw.get("lessons") and not lessons:
        log.warning("Keine einzige gespeicherte Stunde lesbar -- wie Erstlauf")
        return State(exists=False)

    log.info("Zustand geladen: %d Stunden (%s)", len(lessons), raw.get("saved_at", "?"))
    return State(True, tuple(lessons), window, raw.get("saved_at", ""),
                 str(raw.get("pending") or ""), str(raw.get("vorschau") or ""),
                 str(raw.get("stoerung") or ""))


def read_saved_at(path: Path = STATE_FILE) -> str:
    """Liest NUR den Zeitstempel des gespeicherten Zustands.

    Bewusst nicht ueber load_state(): Das legt eine unlesbare Datei als
    .broken beiseite, ist also nicht nebenwirkungsfrei. Die Diagnose der
    Testnachricht darf am Zustand aber wirklich nichts aendern -- auch nicht
    im Fehlerfall. Hier wird gelesen, sonst nichts.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, ValueError):
        return ""
    return str(raw.get("saved_at") or "") if isinstance(raw, dict) else ""


def describe_age(saved_at: str, now: dt.datetime) -> str:
    """Alter eines Zeitstempels in Worten. Rein, damit es testbar ist."""
    if not saved_at:
        return "keiner vorhanden"
    try:
        gesichert = dt.datetime.fromisoformat(saved_at)
    except (TypeError, ValueError):
        return "Zeitstempel unlesbar"

    # Zeitstempel ohne Zone gibt es aus aelteren Dateien und von Systemen
    # ohne Zoneninfo. Lieber zonenlos weiterrechnen als am Vergleich
    # scheitern -- auf eine Altersangabe kommt es auf die Stunde nicht an.
    if gesichert.tzinfo is None:
        now = now.replace(tzinfo=None)
    elif now.tzinfo is None:
        gesichert = gesichert.replace(tzinfo=None)

    minuten = int((now - gesichert).total_seconds() // 60)
    if minuten < 0:
        return "in der Zukunft datiert"
    if minuten < 60:
        return f"vor {minuten} Minuten gesichert"
    if minuten < 60 * 48:
        return f"vor {minuten // 60} Stunden gesichert"
    return f"vor {minuten // (60 * 24)} Tagen gesichert"


def save_state(lessons: Sequence[Lesson], win: tuple[dt.date, dt.date],
               path: Path = STATE_FILE, pending: str = "",
               vorschau: str | None = None, schluessel: str = "",
               stoerung: str | None = None) -> bool:
    """Speichert den Zustand atomar. Gibt True zurueck, wenn geschrieben wurde.

    Unveraenderte Zustaende werden NICHT neu geschrieben. Das ist im
    Dauerbetrieb entscheidend: Der Bot prueft alle fuenf Minuten, und jeder
    Schreibvorgang wird auf GitHub zu einem Commit. Ohne diese Sparsamkeit
    waeren das hunderte Commits pro Tag, nur um festzuhalten, dass sich
    nichts geaendert hat. Verschluesselt erst recht: Derselbe Inhalt ergibt
    jedes Mal einen anderen Block, ein Vergleich der Dateien griffe nie.

    vorschau=None und stoerung=None behalten den gespeicherten Wert --
    check_once weiss nichts von Abendvorschau und Stoerungsmeldung und soll
    ihre Notizen nicht loeschen.
    """
    window = {"from": f"{win[0]:%Y-%m-%d}", "to": f"{win[1]:%Y-%m-%d}"}

    # Ueber JSON normalisieren, bevor verglichen wird: asdict() liefert
    # Tupel, aus der Datei kommen Listen zurueck. Ohne diesen Schritt gaelte
    # jeder Zustand als veraendert -- und im 5-Minuten-Takt entstuende genau
    # die Commit-Flut, die dieser Vergleich verhindern soll.
    payload_lessons = json.loads(json.dumps([lesson.to_json() for lesson in lessons]))

    old: Any = None
    verschluesselt = False
    if path.exists():
        try:
            old, verschluesselt = _zustand_lesen(path, schluessel)
        except (ZustandGesperrt, OSError, ValueError):
            pass
    if not isinstance(old, dict):
        old = {}
    if vorschau is None:
        vorschau = str(old.get("vorschau") or "")
    if stoerung is None:
        stoerung = str(old.get("stoerung") or "")

    # Der Inhalt allein reicht nicht: Liegt die Datei noch im Klartext und
    # gibt es jetzt einen Schluessel, muss sie neu geschrieben werden --
    # sonst bliebe der Plan offen, bis er sich zufaellig aendert.
    if (verschluesselt == bool(schluessel)
            and old.get("schema") == SCHEMA
            and old.get("window") == window
            and old.get("lessons") == payload_lessons
            and str(old.get("pending") or "") == pending
            and str(old.get("vorschau") or "") == vorschau
            and str(old.get("stoerung") or "") == stoerung):
        log.debug("Zustand unveraendert -- nicht neu geschrieben")
        return False

    payload = {
        "schema": SCHEMA,
        "saved_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "window": window,
        "pending": pending,
        "vorschau": vorschau,
        "stoerung": stoerung,
        "lessons": payload_lessons,
    }
    _zustand_schreiben(path, payload, schluessel)

    log.info("Zustand gespeichert: %d Stunden (%s bis %s)%s",
             len(lessons), *win, ", verschluesselt" if schluessel else "")
    return True


# ===========================================================================
#  Zustand sichern (git)  -- nur auf GitHub relevant
# ===========================================================================

def git(*args: str) -> subprocess.CompletedProcess:
    # check=False ausdruecklich: Der Rueckgabewert wird ueberall selbst
    # ausgewertet, ein Fehlschlag ist hier nie eine Ausnahme wert.
    return subprocess.run(["git", *args], cwd=BASE_DIR, check=False,
                          capture_output=True, text=True, timeout=60)


def commit_state(path: Path = STATE_FILE) -> bool:
    """Sichert state.json ins Repo -- die einzige Erinnerung des Bots.

    Wird nach JEDEM Durchlauf aufgerufen, auch wenn nichts zu speichern
    war: Ein frueher gescheiterter Push muss nachgeholt werden koennen.
    Sonst kaeme eine bereits gesendete Meldung beim naechsten Job ein
    zweites Mal.

    Wirft nie. Ein Problem mit git darf niemals einen Lauf beenden, in dem
    die Nachricht bereits raus ist.
    """
    try:
        return _commit_state(path)
    except Exception as exc:
        log.warning("Zustand konnte nicht gesichert werden (%s) -- "
                    "naechster Durchlauf versucht es erneut", exc)
        return False


def _commit_state(path: Path) -> bool:
    if not (BASE_DIR / ".git").exists():
        return False

    # -f, weil state.json bewusst in .gitignore steht: lokal soll sie nicht
    # versehentlich mitcommittet werden, in der Cloud ist genau das der Sinn.
    #
    # Der ganze Pfad, nicht nur der Dateiname: git laeuft mit cwd=BASE_DIR,
    # ein blosses "state.json" bezoege sich also immer auf die Datei dort --
    # geprueft wurde aber der uebergebene Pfad. Im Produktivpfad sind beide
    # dieselbe Datei, in jedem anderen Aufruf nicht.
    if path.exists():
        git("add", "-f", str(path))

    if git("diff", "--staged", "--quiet").returncode != 0:
        commit = git("commit", "-q", "-m", "state: Stundenplan-Zustand [skip ci]")
        if commit.returncode != 0:
            log.warning("git commit fehlgeschlagen")
            return False

    # Getrennt pruefen, ob ueberhaupt etwas ungepusht ist. So wird auch ein
    # frueher gescheiterter Push nachgeholt, nicht nur der von eben.
    if not git("log", "@{u}..HEAD", "--oneline").stdout.strip():
        return False

    if git("push", "-q").returncode == 0:
        log.info("Zustand ins Repo gesichert")
        return True

    # Ein fremder Commit dazwischen? Einmal nachziehen und erneut versuchen.
    if git("pull", "--rebase", "--autostash", "-q").returncode != 0:
        # Rebase steckengeblieben -- das Repo darf nicht in diesem Zustand
        # zurueckbleiben, sonst schlaegt jeder weitere Lauf fehl und
        # state.json enthaelt Konfliktmarker.
        log.warning("Rebase fehlgeschlagen -- wird zurueckgenommen")
        git("rebase", "--abort")
        git("merge", "--abort")
        return False

    if git("push", "-q").returncode == 0:
        log.info("Zustand ins Repo gesichert (nach Rebase)")
        return True

    log.warning("Push fehlgeschlagen -- naechster Durchlauf holt es nach")
    return False


# ===========================================================================
#  Laufkette  -- nur auf GitHub relevant
# ===========================================================================
#
# Zwei Bausteine halten die Kette am Leben, beide ueber die GitHub-API:
#
#   nachfolger  Jeder Ueberwachungslauf meldet nach 20 Minuten seinen
#               Nachfolger an; der wartet, bis der laufende endet -- egal
#               wie. Bis 2.8 hing die Kette allein am Zeitplaner, und der
#               loeste am 05.10. waehrend der gesamten Laufzeit von Lauf 96
#               kein einziges Mal aus. Ohne wartenden Nachfolger riss sie ab.
#   wachhund    Sieht von aussen nach, ob gerade ein Lauf laeuft oder wartet,
#               und wirft die Kette bei Stillstand selbst wieder an.
#
# Der Zeitplaner bleibt die dritte Ebene: Er startet die Kette in einem
# frischen Repo und faengt auf, was beide Bausteine verfehlen.

#: Workflow-Datei der Laufkette. Ein Test haelt den Namen ehrlich.
KETTEN_WORKFLOW = "check-timetable.yml"

#: Laufzeit eines angemeldeten Laufs -- dieselbe wie der Workflow-Standard.
KETTEN_MINUTEN = 330

#: Endung des Lauftitels einer Ueberwachung, gesetzt ueber run-name in
#: check-timetable.yml. Testnachricht und selftest enden anders.
KETTEN_TITEL = "· watch"

#: Vorher meldet ein Lauf keinen Nachfolger an. Sturmschutz: Ein Fehler,
#: der jeden Lauf nach Sekunden beendet, wuerde sonst einen Nachfolger
#: anmelden, der ebenso sofort endete und den naechsten anmeldete -- eine
#: Schleife im Minutentakt, jede Runde mit WebUntis-Anmeldung und
#: Stoermeldung. Wer 20 Minuten durchhaelt, steckt nicht in so einem Fehler.
NACHFOLGER_MINDESTLAUFZEIT = 20 * 60          # Sekunden

#: So lange wartet der Wachhund nach einem gescheiterten Lauf mit dem
#: Neustart. Die Stoermeldung zu diesem Lauf ist dann schon raus; bei einem
#: Dauerfehler (Passwort geaendert) braechte jeder sofortige Neustart nur
#: die naechste Meldung -- alle halbe Stunde, die ganze Nacht.
WACHHUND_FEHLERPAUSE = 120                    # Minuten

#: Ein gerade beendeter Lauf gilt noch kurz als lebendig. Sein Nachfolger
#: taucht in der API womoeglich erst einen Moment spaeter als laufend auf --
#: ohne diese Spanne wuerfe der Wachhund genau dann eine zweite Kette an.
WACHHUND_KULANZ = 10                          # Minuten

#: Diese Abschluesse heissen: Der Lauf ist gescheitert, die Stoermeldung
#: ist raus. "cancelled" gehoert nicht dazu -- so enden auch die wartenden
#: Laeufe, die ein neuerer ersetzt hat.
FEHLSCHLAEGE = {"failure", "timed_out", "startup_failure"}


class GitHubError(RuntimeError):
    """Die GitHub-API hat die Anfrage nicht angenommen."""


@dataclass(frozen=True)
class GitHubZugang:
    """Was die GitHub-API braucht. In Actions setzt der Workflow alles."""

    token: str
    repo: str                                 # "besitzer/name"
    api: str = "https://api.github.com"

    @staticmethod
    def from_env() -> GitHubZugang:
        token = (os.environ.get("GITHUB_TOKEN") or "").strip()
        repo = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
        if not token or not repo:
            raise ConfigError(
                "GITHUB_TOKEN oder GITHUB_REPOSITORY fehlt.\n"
                "  In GitHub Actions setzt der Workflow beides selbst;"
                " lokal braucht es diesen Befehl nicht."
            )
        api = os.environ.get("GITHUB_API_URL") or "https://api.github.com"
        return GitHubZugang(token, repo, api.rstrip("/"))


def github_call(zugang: GitHubZugang, method: str, pfad: str = "",
                payload: dict | None = None,
                params: dict | None = None) -> Any:
    """Ein Aufruf gegen repos/<repo>/<pfad>. Antwort als JSON, oder None."""
    url = f"{zugang.api}/repos/{zugang.repo}" + (f"/{pfad}" if pfad else "")
    ziel = f"{method} {pfad or zugang.repo}"
    try:
        response = requests.request(
            method, url, json=payload, params=params, timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {zugang.token}",
                     "Accept": "application/vnd.github+json",
                     "X-GitHub-Api-Version": "2022-11-28"})
    except requests.RequestException as exc:
        # Der Token steht im Header, nicht in der URL -- trotzdem scrub():
        # Was in eine Stoermeldung wandern kann, wird nie ungefiltert gebaut.
        raise GitHubError(f"Netzwerkfehler bei {ziel}: "
                          f"{scrub(str(exc), zugang.token)}") from None

    if response.status_code >= 400:
        try:
            grund = response.json().get("message", "")
        except (ValueError, AttributeError):
            grund = response.text[:200]
        raise GitHubError(f"{ziel} -> HTTP {response.status_code}: "
                          f"{scrub(str(grund), zugang.token)}")
    if response.status_code == 204 or not response.content:
        return None
    try:
        return response.json()
    except ValueError:
        raise GitHubError(f"{ziel}: unlesbare Antwort "
                          f"(HTTP {response.status_code})") from None


def kette_anmelden(zugang: GitHubZugang) -> str:
    """Meldet einen Ueberwachungslauf an (workflow_dispatch). Gibt den Zweig.

    Immer auf dem Standard-Zweig, nicht auf dem des eigenen Laufs: Ein von
    Hand auf einem anderen Zweig gestarteter Lauf soll an die echte Kette
    uebergeben, statt eine zweite zu begruenden. Beide teilten sich sonst
    die concurrency-Gruppe und verdraengten einander im Wechsel.

    Kein Doppelstart: Laeuft schon ein Lauf, reiht sich der angemeldete in
    der concurrency-Gruppe als wartender ein -- es bleibt bei einem
    laufenden und hoechstens einem wartenden.
    """
    # Jede unerwartete Antwort muss als GitHubError enden: Nur den faengt
    # der Wachhund ab, und nur dann schickt er die Anleitung zum Handstart.
    # Ein KeyError liesse ihn stumm abstuerzen -- genau dann, wenn die
    # Kette steht und nichts sie wieder anwirft.
    repo = github_call(zugang, "GET")
    zweig = repo.get("default_branch") if isinstance(repo, dict) else None
    if not zweig:
        raise GitHubError("Standard-Zweig des Repos nicht ermittelbar")
    github_call(zugang, "POST", f"actions/workflows/{KETTEN_WORKFLOW}/dispatches",
                {"ref": zweig,
                 # workflow_dispatch nimmt fuer Eingaben nur Zeichenketten.
                 "inputs": {"modus": "watch", "minuten": str(KETTEN_MINUTEN)}})
    return zweig


def nachfolger_faellig(laufzeit: float) -> bool:
    """Darf die Ueberwachung nach diesem Durchlauf ihren Nachfolger anmelden?

    Erst nach NACHFOLGER_MINDESTLAUFZEIT (Sturmschutz, siehe dort). Die
    Anmeldung faellt damit auf den ersten Durchlauf ab Minute 20.

    Auch mitten in einer Stoerung. Bis 2.13 wartete der Lauf dann auf den
    naechsten gelungenen Durchlauf -- damals brach er nach sechs
    Fehlschlaegen ab, und ein Nachfolger haette nur dieselbe Stoerung samt
    Meldung geerbt. Am 21.12. kam der gelungene Durchlauf nicht mehr: Der
    Lauf gab auf, kein Nachfolger wartete, die Kette stand. Seit 2.14 gibt
    ein Lauf bei einer Stoerung nicht mehr auf (siehe Stoerungsmelder), und
    der Nachfolger soll genau das: weiterprobieren.
    """
    return laufzeit >= NACHFOLGER_MINDESTLAUFZEIT


def nachfolger_anmelden(anmelden: Callable[[], str], laufzeit: float) -> bool:
    """Meldet den Nachfolger an. True, wenn es geklappt hat.

    Warum mitten im Lauf und nicht an seinem Ende: Ein wartender Nachfolger
    uebernimmt, sobald der laufende endet -- auch wenn der nie bis zu einem
    letzten Schritt kommt, weil GitHub den Runner verliert, der Job ins
    Zeitlimit laeuft oder jemand ihn abbricht. Bis 2.9 kam die Anmeldung
    erst danach und fiel in genau diesen Faellen aus.

    Ein Fehlschlag hier stoert die Ueberwachung nie: Er wird geloggt, und
    der naechste Durchlauf versucht es erneut -- ueber fuenf Stunden
    hinweg statt einmal am Ende. Klappt es nie, tragen Zeitplaner und
    Wachhund die Kette.
    """
    try:
        zweig = anmelden()
    except Exception as exc:
        log.warning("Nachfolger nicht angemeldet (%s) -- der naechste "
                    "Durchlauf versucht es erneut", exc)
        return False
    print(f"Nachfolger auf {zweig} angemeldet, nach "
          f"{int(laufzeit // 60)} Minuten Laufzeit.", flush=True)
    return True


def kette_aus_umgebung() -> Callable[[], str] | None:
    """Die Anmeldung fuer watch --kette, oder None ohne GitHub-Zugang.

    Ein fehlender Zugang haelt die Ueberwachung nicht auf: Sie ist die
    Hauptsache, die Kette nur ihr Fortbestand. Ohne Anmeldung tragen
    Zeitplaner und Wachhund die Kette weiter.
    """
    try:
        zugang = GitHubZugang.from_env()
    except ConfigError as exc:
        log.warning("Laufkette ohne Nachfolger: %s", str(exc).splitlines()[0])
        return None
    return functools.partial(kette_anmelden, zugang)


@dataclass(frozen=True)
class Befund:
    """Was der Wachhund sieht, und was er daraufhin tut."""

    aktion: str        # "ruhig" | "warten" | "neustart"
    melden: bool       # nach gelungenem Neustart per Telegram berichten
    lage: str


def ist_kettenlauf(lauf: dict) -> bool:
    """Eine Ueberwachung, keine Testnachricht und kein selftest?

    Laeufe vor 2.9.0 tragen den Modus noch nicht im Titel. Geplant hiess
    dort immer Ueberwachung. Von Hand gestartet konnte beides sein -- etwa
    der Neustart am 05.10. Den erkennt man an der Dauer: Eine Testnachricht
    laeuft eine Minute, eine Ueberwachung Stunden. Ohne diese Regel naehme
    der Wachhund beim ersten Abriss nach dem Umstieg den letzten GEPLANTEN
    Lauf als Ende der Kette und nennte eine Uhrzeit, die Stunden daneben
    liegt.
    """
    titel = lauf.get("display_title") or ""
    if titel.endswith(KETTEN_TITEL):
        return True
    if "·" in titel:
        return False                      # neuer Titel, anderer Modus
    if lauf.get("event") == "schedule":
        return True
    try:
        dauer = (_zeitpunkt(lauf["updated_at"])
                 - _zeitpunkt(lauf["run_started_at"])).total_seconds()
    except (KeyError, TypeError, ValueError):
        return False
    return dauer >= NACHFOLGER_MINDESTLAUFZEIT


def _zeitpunkt(text: str) -> dt.datetime:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00"))


def wachhund_befund(laeufe: Sequence[dict], jetzt: dt.datetime,
                    zone: dt.tzinfo | None = None) -> Befund:
    """Lebt die Laufkette? Rein -- die Lauf-Historie kommt von aussen.

    Lebendig heisst: Ein Lauf laeuft oder wartet. Bis 2.8 fragte der
    Wachhund stattdessen, wann der letzte GEPLANTE Lauf BEGANN. Beides war
    falsch. Gemessen ab dem Ausloesen statt ab dem Ende: Lauf 96 wurde um
    09:20 UTC ausgeloest und lief bis 15:38; die Meldung sprach von 482
    Minuten ohne Lauf, als die Kette seit gut anderthalb Stunden stand.
    Und nur geplante Laeufe: Seit sich die Kette selbst fortsetzt, sind die
    meisten Laeufe angemeldet statt geplant -- die alte Frage gaebe bei
    jeder Zeitplaner-Duerre Fehlalarm, waehrend die Kette lebt.

    Fuer "laeuft gerade" zaehlt jeder Lauf, auch eine Testnachricht -- die
    verdeckt einen Stillstand aber nur die eine Minute, die sie laeuft.
    Fuer "wann endete die Kette" zaehlen nur Ueberwachungen: Eine
    Testnachricht, die eben endete, ist kein Lebenszeichen. Das war der
    Fehler, den 2.7.0 behob, und er darf nicht wiederkommen.
    """
    aktiv = [lauf for lauf in laeufe if lauf.get("status") != "completed"]
    if aktiv:
        lauf = aktiv[0]
        return Befund("ruhig", False, f"Lauf {lauf.get('run_number')} ist "
                                      f"{lauf.get('status')} — die Kette lebt.")

    beendet = [lauf for lauf in laeufe
               if ist_kettenlauf(lauf) and lauf.get("updated_at")]
    if not beendet:
        return Befund("neustart", False, "Es gibt noch keinen Überwachungslauf.")

    letzter = max(beendet, key=lambda lauf: _zeitpunkt(lauf["updated_at"]))
    ende = _zeitpunkt(letzter["updated_at"])
    seit = int((jetzt - ende).total_seconds() // 60)
    nummer = letzter.get("run_number")

    if seit < WACHHUND_KULANZ:
        return Befund("ruhig", False, f"Lauf {nummer} endete vor {seit} Minuten "
                                      "— die nächste Runde sieht erneut nach.")

    if letzter.get("conclusion") in FEHLSCHLAEGE:
        if seit < WACHHUND_FEHLERPAUSE:
            return Befund("warten", False,
                          f"Lauf {nummer} scheiterte vor {seit} Minuten; die "
                          "Störmeldung dazu ist raus. Neuer Versuch frühestens "
                          f"{WACHHUND_FEHLERPAUSE} Minuten nach dem Fehlschlag.")
        return Befund("neustart", False,
                      f"Lauf {nummer} scheiterte vor {seit} Minuten.")

    uhr = (f"{ende.astimezone(zone):%H:%M} Uhr" if zone
           else f"{ende:%H:%M} UTC")
    return Befund("neustart", True,
                  f"Die Laufkette stand seit {uhr} still — {seit} Minuten "
                  "ohne Überwachung.")


def wachhund(cfg: Config, zugang: GitHubZugang, quelle: str = "") -> int:
    """Nachsehen, ob die Laufkette lebt -- und sie notfalls anwerfen."""
    try:
        antwort = github_call(zugang, "GET",
                              f"actions/workflows/{KETTEN_WORKFLOW}/runs",
                              params={"per_page": 100})
    except GitHubError as exc:
        # Ohne Historie keine Aussage. Rot im Actions-Tab, aber keine
        # Telegram-Meldung: Eine gestoerte GitHub-API ist meist nach Minuten
        # wieder da, und die naechste Wachhund-Runde fragt neu.
        print(f"FEHLER: Lauf-Historie nicht lesbar: {exc}", file=sys.stderr)
        return 1

    laeufe = antwort.get("workflow_runs") if isinstance(antwort, dict) else None
    befund = wachhund_befund(laeufe or [],
                             dt.datetime.now(dt.UTC),
                             zone_of(cfg.timezone))
    print(befund.lage)
    if befund.aktion != "neustart":
        return 0

    # Wer den Bot anhalten will, deaktiviert den Workflow. Ohne diese
    # Pruefung versuchte der Wachhund dann jede Runde einen Neustart,
    # scheiterte daran und schlueg Alarm -- die ganze Nacht.
    try:
        zustand = github_call(zugang, "GET",
                              f"actions/workflows/{KETTEN_WORKFLOW}").get("state")
    except (GitHubError, AttributeError):
        zustand = None                    # unklar: lieber den Neustart versuchen
    if zustand not in (None, "active"):
        print(f"Workflow ist {zustand} -- kein Neustart.")
        if zustand == "disabled_manually":
            return 0                      # bewusst angehalten
        return alert(cfg, f"{befund.lage} GitHub hat den Workflow abgeschaltet "
                          f"({zustand}). Wieder einschalten: Actions → "
                          "„Stundenplan pruefen\" → Enable workflow.", quelle)

    try:
        kette_anmelden(zugang)
    except GitHubError as exc:
        print(f"FEHLER: Neustart gescheitert: {exc}", file=sys.stderr)
        alert(cfg, f"{befund.lage} Der automatische Neustart ist gescheitert "
                   f"({exc}).\n\nWieder anwerfen: Actions → „Stundenplan "
                   "pruefen\" → Run workflow, modus auf watch lassen und "
                   "minuten nicht anfassen.", quelle)
        return 1

    print("Kette neu angeworfen.")
    if not befund.melden:
        # Nach einem Fehlschlag meldet sich der neue Lauf selbst, falls er
        # wieder scheitert. Eine zweite Meldung dazu waere nur Laerm.
        return 0
    return alert(cfg, f"{befund.lage} Der Wachhund hat sie neu angeworfen — "
                      "du musst nichts tun.", quelle)


# ===========================================================================
#  Lebenszeichen  -- optional, fuer einen Aufpasser ausserhalb von GitHub
# ===========================================================================
#
# Wachhund und Laufkette laufen beide auf GitHub. Faellt dort etwas aus,
# das beide trifft -- der Zeitplaner schlaeft, wie vom 24.09. bis 05.10.
# gemessen, oder Actions selbst steht --, meldet niemand etwas. Dagegen
# hilft nur ein Aufpasser woanders: Der Bot schickt ihm nach jedem
# gelungenen Durchlauf ein Signal, bleibt es aus, schlaegt ER Alarm.
# Einrichtung: README.md, Abschnitt "Wenn etwas schiefgeht".

#: Kurz: Ein haengender Aufpasser darf die Ueberwachung nicht aufhalten.
LEBENSZEICHEN_TIMEOUT = 10


def lebenszeichen(url: str) -> bool:
    """Meldet dem Aufpasser: Die Ueberwachung lebt. True, wenn angenommen.

    Wirft nie -- es ist Nebensache, und watch() faengt nur die Fehler von
    check_once ab. Die Adresse steht nie im Log: Wer sie kennt, kann das
    Signal faelschen. Darum nur der Typ des Fehlers, denn requests nennt
    in seinen Meldungen die vollstaendige URL.
    """
    if not url:
        return False
    try:
        antwort = requests.get(url, timeout=LEBENSZEICHEN_TIMEOUT,
                               headers={"User-Agent": USER_AGENT})
    except Exception as exc:
        log.warning("Lebenszeichen nicht gesendet (%s)", type(exc).__name__)
        return False
    if not 200 <= antwort.status_code < 300:
        log.warning("Lebenszeichen abgelehnt (HTTP %s)", antwort.status_code)
        return False
    return True


# ===========================================================================
#  Befehle aus Telegram  -- /today, /tomorrow, /week, /day, /status
# ===========================================================================
#
# Bis 2.10 sprach der Bot nur, er hoerte nie zu. Jetzt lauscht er in der
# Wartezeit zwischen zwei Pruefungen auf Befehle: per Long-Polling
# (getUpdates mit timeout). Eine Antwort kommt so nach Sekunden statt erst
# beim naechsten 5- oder 30-Minuten-Takt -- und ohne eigenen Server, den
# ein Webhook braeuchte. Knoepfe kommen auf demselben Weg an, als
# callback_query statt als Nachricht.

#: So lange haelt Telegram eine getUpdates-Anfrage offen, wenn nichts kommt.
LANGPOLL = 50

#: Aelter darf ein Befehl nicht sein, um noch beantwortet zu werden. Stand
#: die Kette eine Weile, holt der naechste Lauf alles Liegengebliebene ab --
#: eine Tagesuebersicht auf ein "/today" von gestern Abend verwirrte nur.
BEFEHL_MAX_ALTER = 15 * 60                    # Sekunden

#: Nach so vielen Fehlschlaegen in Folge schweigt das Postfach fuer den
#: Rest des Laufs. Dann ist etwas dauerhaft falsch (Webhook gesetzt, Token
#: ungueltig), und jede weitere Anfrage schriebe nur dieselbe Warnung.
POSTFACH_FEHLERGRENZE = 5

#: Das Befehlsmenue in Telegram (setMyCommands): Befehl -> Beschreibung.
BEFEHLE = {"today": "Stundenplan von heute",
           "tomorrow": "Stundenplan von morgen",
           "week": "Die ganze Woche",
           "day": "Ein bestimmter Tag, z. B. /day freitag",
           "status": "Läuft der Bot?"}

#: Weitere Schreibweisen fuer denselben Befehl -- darunter die Aufschriften
#: der TASTATUR, die ohne "/" ankommen.
BEFEHL_ALIAS = {"heute": "today", "morgen": "tomorrow", "woche": "week",
                "tag": "day"}

#: Nur diese Befehle tragen Knoepfe (tag_knoepfe, woche_knoepfe). Ein
#: anderer Knopfdruck waere veraltet oder gebastelt -- er wird quittiert,
#: sonst nichts.
KNOPF_BEFEHLE = frozenset({"today", "day", "week"})

HILFE = ("Ich melde Änderungen am Stundenplan von selbst. Auf Zuruf:\n"
         + "\n".join(f"/{befehl} – {text}" for befehl, text in BEFEHLE.items())
         + "\n\nDie Knöpfe unten machen dasselbe ohne Tippen.")

TAG_HILFE = ("Welcher Tag? Zum Beispiel /day freitag, /day 14.10. "
             "oder /day übermorgen.")

WEBUNTIS_WEG = ("WebUntis antwortet gerade nicht — versuch es in ein paar "
                "Minuten noch einmal.")


@dataclass(frozen=True)
class Auftrag:
    """Ein Befehl aus Telegram -- getippt oder per Knopf."""

    chat: str
    befehl: str
    argument: str = ""                        # "/day freitag" -> "freitag"
    nachricht: int | None = None              # Knopf: seine Nachricht
    rueckruf: str = ""                        # Knopf: zum Quittieren


@dataclass(frozen=True)
class Abholung:
    """Was eine getUpdates-Antwort fuer den Bot bedeutet."""

    auftraege: tuple[Auftrag, ...]
    offset: int | None                        # fuer die naechste Abholung
    fremde: tuple[str, ...] = ()              # Chats, die nicht eingetragen sind

    @property
    def befehle(self) -> tuple[tuple[str, str], ...]:
        """(Chat, Befehl) je Auftrag -- die Kurzform."""
        return tuple((auftrag.chat, auftrag.befehl) for auftrag in self.auftraege)


def befehl_aus_text(text: str) -> tuple[str, str] | None:
    """'/day@MeinBot freitag' -> ('day', 'freitag'). Rein.

    Ohne "/" zaehlt nur eine Nachricht, die genau ein Befehl ist ("Woche"):
    So kommen die Knoepfe der TASTATUR an. Alles andere ist Plaudern -> None.
    """
    if text.startswith("/"):
        worte = text[1:].split(maxsplit=1)
        befehl = worte[0].split("@")[0].lower() if worte else ""
        argument = worte[1].strip() if len(worte) > 1 else ""
        return BEFEHL_ALIAS.get(befehl, befehl), argument
    wort = text.strip().lower()
    befehl = BEFEHL_ALIAS.get(wort, wort)
    return (befehl, "") if befehl in BEFEHLE else None


def befehle_aus(updates: Sequence[Any], chats: Iterable[str],
                jetzt: float) -> Abholung:
    """Liest die Befehle aus einer getUpdates-Antwort. Rein.

    Der offset rueckt ueber JEDES Update hinweg, auch ueber ignorierte --
    sonst kaeme ein ignoriertes bei jeder Abholung wieder.

    Beantwortet wird nur, was aus einem der eingetragenen Chats kommt: Den
    Bot kann jeder Telegram-Nutzer finden und anschreiben, den Stundenplan
    soll er trotzdem nicht abfragen koennen. Das gilt auch fuer Knoepfe.
    Getippte Befehle nur frisch, siehe BEFEHL_MAX_ALTER, und je Chat jeder
    hoechstens einmal pro Abholung: Zweimal getippt heisst nicht zweimal
    gewollt.
    """
    erlaubt = {str(chat) for chat in chats}
    auftraege: list[Auftrag] = []
    fremde: list[str] = []
    offset: int | None = None
    for update in updates:
        try:
            offset = max(offset or 0, int(update["update_id"]) + 1)
        except (KeyError, TypeError, ValueError):
            continue
        rueckruf = update.get("callback_query")
        if isinstance(rueckruf, dict):
            # "day:2026-10-14" liest sich wie "/day 2026-10-14".
            nachricht = rueckruf.get("message")
            text = "/" + str(rueckruf.get("data") or "").replace(":", " ", 1)
        else:
            rueckruf = None
            nachricht = update.get("message")
            text = nachricht.get("text") if isinstance(nachricht, dict) else None
        if not isinstance(nachricht, dict) or not isinstance(text, str):
            continue                          # bearbeitet, Kanal, Beitritt ...
        gelesen = befehl_aus_text(text)
        if gelesen is None:
            continue                          # Plaudern ist kein Befehl
        chat = str((nachricht.get("chat") or {}).get("id", ""))
        if chat not in erlaubt:
            fremde.append(chat)
            continue
        befehl, argument = gelesen
        if rueckruf is not None:
            # Ohne Altersgrenze: Gedrueckt ist gedrueckt. Das Datum der
            # Nachricht sagt nur, wann der Knopf entstand.
            auftraege.append(Auftrag(chat, befehl, argument,
                                     nachricht.get("message_id"),
                                     str(rueckruf.get("id") or "")))
            continue
        try:
            alter = jetzt - float(nachricht.get("date"))
        except (TypeError, ValueError):
            continue
        if alter > BEFEHL_MAX_ALTER:
            continue
        auftrag = Auftrag(chat, befehl, argument)
        if auftrag not in auftraege:
            auftraege.append(auftrag)
    return Abholung(tuple(auftraege), offset, tuple(fremde))


def plan_holen(cfg: Config, von: dt.date,
               bis: dt.date) -> tuple[list[Lesson], Periods]:
    """Der Plan, frisch aus WebUntis -- nicht aus state.json. Wirft UntisError.

    Der gespeicherte Zustand ist bis zu einen Takt alt und bleibt bei einer
    gemerkten Ausnahmelage absichtlich stehen. Auf eine Frage gehoert der
    Plan, wie er jetzt ist.
    """
    with Untis(cfg) as untis:
        try:
            lessons = untis.timetable(von, bis)
        except NothingToDo:
            lessons = []                  # Wochenende, Ferien
        periods = untis.timegrid()
    return lessons, periods


def tagesantwort(cfg: Config, tag: dt.date, jetzt: dt.datetime,
                 morgen: bool = False) -> tuple[list[str], dict | None]:
    """Die Tagesuebersicht samt Knoepfen -- oder der Hinweis, dass WebUntis fehlt.

    Fuer morgen gleich eine ganze Woche: Ist morgen frei, steht der naechste
    Schultag schon in derselben Antwort -- ein Abruf statt bis zu sieben.
    """
    bis = tag + dt.timedelta(days=SCHULTAG_SUCHE - 1 if morgen else 0)
    try:
        lessons, periods = plan_holen(cfg, tag, bis)
    except UntisError as exc:
        log.warning("Tagesuebersicht nicht abrufbar: %s", exc)
        return [WEBUNTIS_WEG], None
    if morgen:
        gezeigt = naechster_schultag(lessons, tag)
        return [morgenuebersicht(lessons, tag, periods, jetzt)], tag_knoepfe(gezeigt)
    return [tagesuebersicht(lessons, tag, periods, jetzt)], tag_knoepfe(tag)


def wochenantwort(cfg: Config, montag: dt.date,
                  jetzt: dt.datetime) -> tuple[list[str], dict | None]:
    try:
        lessons, periods = plan_holen(cfg, montag, montag + dt.timedelta(days=6))
    except UntisError as exc:
        log.warning("Wochenuebersicht nicht abrufbar: %s", exc)
        return [WEBUNTIS_WEG], None
    return wochenuebersicht(lessons, montag, periods, jetzt), woche_knoepfe(montag)


class Postfach:
    """Lauscht in der Wartezeit von watch() auf Befehle und beantwortet sie.

    warten() ersetzt time.sleep als sleeper von watch(): Es kehrt nach der
    verlangten Zeit zurueck und haelt waehrenddessen getUpdates offen. Den
    Takt der Ueberwachung aendert das nicht.

    Wirft nie. watch() faengt nur die Fehler von check_once ab, und das
    Postfach ist Nebensache neben der Ueberwachung: Klemmt es, wird
    geschlafen wie bisher.
    """

    def __init__(self, cfg: Config,
                 uhr: Callable[[], float] = time.monotonic,
                 wanduhr: Callable[[], float] = time.time,
                 schlaf: Callable[[float], None] = time.sleep,
                 bericht: Laufbericht | None = None) -> None:
        self.cfg = cfg
        self.uhr, self.wanduhr, self.schlaf = uhr, wanduhr, schlaf
        self.bericht = bericht
        self.offset: int | None = None
        self.fehler = 0
        self.aktiv = True
        self.menue = False

    def warten(self, sekunden: float) -> None:
        ende = self.uhr() + sekunden
        while (rest := ende - self.uhr()) > 0:
            # Unter einer Sekunde lohnt keine Anfrage -- und timeout=0
            # kehrte sofort zurueck: eine Schleife aus Leeranfragen.
            if not self.aktiv or rest < 1:
                self.schlaf(rest)
                return
            try:
                self._abholen(rest)
            except Exception as exc:
                self.fehler += 1
                log.warning("Postfach: %s", str(exc).splitlines()[0])
                if self.fehler >= POSTFACH_FEHLERGRENZE:
                    log.warning("Postfach: %d Fehlschlaege in Folge -- bis "
                                "zum Ende des Laufs keine Befehle mehr",
                                self.fehler)
                    self.aktiv = False
                    continue
                # Nicht sofort erneut: Ein Fehler kehrt meist ohne Wartezeit
                # zurueck, die Schleife drehte sich sonst im Kreis.
                self.schlaf(min(rest, 30.0))
            else:
                self.fehler = 0

    def _abholen(self, rest: float) -> None:
        if not self.menue:
            self._menue_setzen()
        warte = min(int(rest), LANGPOLL)
        payload: dict[str, Any] = {"timeout": warte,
                                   "allowed_updates": ["message", "callback_query"]}
        if self.offset is not None:
            payload["offset"] = self.offset
        updates = telegram_call(self.cfg.telegram_token, "getUpdates", payload,
                                timeout=warte + 15, attempts=1)
        abholung = befehle_aus(updates if isinstance(updates, list) else [],
                               self.cfg.telegram_chats, self.wanduhr())
        if abholung.offset is not None:
            self.offset = abholung.offset
        # Ohne die Chat-ID: Die Lauf-Logs eines oeffentlichen Repos liest
        # jeder, und die ID eines Fremden gehoert da nicht hinein.
        if abholung.fremde:
            log.info("%d Befehl(e) aus nicht eingetragenen Chats ignoriert",
                     len(abholung.fremde))
        for auftrag in abholung.auftraege:
            self._antworten(auftrag)
        if abholung.auftraege:
            # Sofort quittieren: Endet der Lauf vor der naechsten Abholung,
            # bekaeme der Nachfolger dieselben Befehle noch einmal.
            telegram_call(self.cfg.telegram_token, "getUpdates",
                          {"offset": self.offset, "timeout": 0}, attempts=1)

    def _antworten(self, auftrag: Auftrag) -> None:
        befehl = auftrag.befehl[:20]
        try:
            if auftrag.rueckruf:
                self._knopf_quittieren(auftrag.rueckruf)
                if auftrag.befehl not in KNOPF_BEFEHLE:
                    return
            teile, knoepfe = self._antwort(auftrag)
            self._zeigen(auftrag, teile, knoepfe)
        except Exception as exc:
            log.warning("Antwort auf /%s fehlgeschlagen: %s", befehl,
                        str(exc).splitlines()[0])
            return
        log.info("Befehl /%s beantwortet", befehl)

    def _antwort(self, auftrag: Auftrag) -> tuple[list[str], dict | None]:
        jetzt = now_local(self.cfg.timezone)
        heute = jetzt.date()
        befehl = auftrag.befehl
        if befehl == "today":
            return tagesantwort(self.cfg, heute, jetzt)
        if befehl == "tomorrow":
            return tagesantwort(self.cfg, heute + dt.timedelta(days=1), jetzt,
                                morgen=True)
        if befehl == "day":
            tag = tag_aus(auftrag.argument, heute)
            return tagesantwort(self.cfg, tag, jetzt) if tag else ([TAG_HILFE], None)
        if befehl == "week":
            tag = tag_aus(auftrag.argument, heute)
            montag = montag_von(tag) if tag else woche_fuer(heute)
            return wochenantwort(self.cfg, montag, jetzt)
        if befehl == "status":
            return [statusbericht(self.bericht, self.cfg, jetzt)], TASTATUR
        return [HILFE], TASTATUR

    def _zeigen(self, auftrag: Auftrag, teile: Sequence[str],
                knoepfe: dict | None) -> None:
        """Ein Knopf bearbeitet seine Nachricht, statt eine neue zu schicken:
        Beim Blaettern liefe der Chat sonst voll."""
        if (auftrag.nachricht is not None and len(teile) == 1
                and self._bearbeiten(auftrag, teile[0], knoepfe)):
            return
        stuecke = [stueck for teil in teile for stueck in split(teil)]
        for nummer, stueck in enumerate(stuecke, 1):
            _send_chunk(self.cfg, auftrag.chat, stueck, silent=False,
                        knoepfe=knoepfe if nummer == len(stuecke) else None)

    def _bearbeiten(self, auftrag: Auftrag, text: str, knoepfe: dict | None) -> bool:
        payload: dict[str, Any] = {
            "chat_id": auftrag.chat, "message_id": auftrag.nachricht,
            "text": text, "parse_mode": "HTML",
            "link_preview_options": {"is_disabled": True},
        }
        if knoepfe:
            payload["reply_markup"] = knoepfe
        try:
            telegram_call(self.cfg.telegram_token, "editMessageText", payload,
                          attempts=1)
        except TelegramError as exc:
            # Zweimal derselbe Knopf: Es steht schon da, was kommen soll.
            if "not modified" in str(exc):
                return True
            log.info("Nachricht nicht bearbeitbar (%s) -- schicke sie neu",
                     str(exc).splitlines()[0])
            return False
        return True

    def _knopf_quittieren(self, rueckruf: str) -> None:
        """Stoppt die Sanduhr am Knopf. Scheitert das, dreht sie ein paar
        Sekunden weiter -- kein Grund, die Antwort ausfallen zu lassen."""
        try:
            telegram_call(self.cfg.telegram_token, "answerCallbackQuery",
                          {"callback_query_id": rueckruf}, attempts=1)
        except TelegramError as exc:
            log.info("Knopf nicht quittiert: %s", str(exc).splitlines()[0])

    def _menue_setzen(self) -> None:
        """Traegt die Befehle ins Telegram-Menue ein -- einmal je Lauf."""
        self.menue = True
        try:
            telegram_call(self.cfg.telegram_token, "setMyCommands",
                          {"commands": [{"command": k, "description": v}
                                        for k, v in BEFEHLE.items()]},
                          attempts=1)
        except TelegramError as exc:
            log.info("Befehlsmenue nicht gesetzt: %s", str(exc).splitlines()[0])


# ===========================================================================
#  Ablauf
# ===========================================================================

OK, FAILED, IDLE = "ok", "failed", "idle"

#: Ab so vielen Fehlschlaegen in Folge ist es eine Stoerung, und die wird
#: gemeldet -- einmal, siehe Stoerungsmelder. Im Takt der Schulzeit ist
#: das nach knapp einer Stunde, nachts nach drei.
#:
#: Bis 2.13 beendete diese Zahl den Lauf mit Exit 1, damit der Schritt
#: "Stoerung melden" im Workflow ausloest. Am 21.12. kostete das die ganze
#: Kette: WebUntis war von GitHub aus zwei Stunden nicht zu erreichen, der
#: Lauf gab auf, ohne Nachfolger, und bis der Zeitplaner einsprang, lief
#: nichts mehr. Jetzt meldet der Bot die Stoerung selbst und probiert
#: weiter; Exit 1 gibt es nur noch, wenn ein Mensch eingreifen muss (fatal).
FAILURE_LIMIT = 6

#: Obergrenze fuer den nach Fehlschlaegen gestreckten Takt. Einen Server,
#: der ohnehin nicht antwortet, alle fuenf Minuten erneut zu fragen bringt
#: nichts -- laenger als eine Viertelstunde blind zu bleiben aber auch nicht.
FAILURE_INTERVAL_MAX = 900


def failure_interval(takt: int, failures: int,
                     cap: int = FAILURE_INTERVAL_MAX) -> int:
    """Streckt den Abfragetakt nach Fehlschlaegen in Folge.

    Verdoppelt je Fehlschlag bis zur Deckelung. Nie kuerzer als der normale
    Takt: Ein von Hand gesetztes langes --interval darf durch eine Stoerung
    nicht ploetzlich beschleunigt werden.
    """
    if failures <= 0:
        return takt
    # Der Exponent wird gedeckelt, sonst rechnet Python bei einem langen
    # Ausfall mit sinnlos grossen Zahlen, bevor min() sie wieder wegwirft.
    return max(takt, min(takt * 2 ** min(failures, 8), cap))


def _zeit_text(zeit: dt.datetime, jetzt: dt.datetime) -> str:
    """'10:54 Uhr', an einem anderen Tag '20.12., 22:10 Uhr'."""
    if zeit.date() == jetzt.date():
        return f"{zeit:%H:%M} Uhr"
    return f"{zeit:%d.%m., %H:%M} Uhr"


def stoerungstext(seit: dt.datetime, meldung: str, jetzt: dt.datetime) -> str:
    """Die Meldung, wenn eine Stoerung anhaelt. Rein."""
    zeilen = ["<b>⚠️ untisbot: Stundenplan gerade nicht abrufbar</b>", "",
              f"Seit {_zeit_text(seit, jetzt)} klappt keine Abfrage. Ich "
              "versuche es weiter und melde mich, sobald es wieder geht. Bis "
              "dahin kommen keine Änderungsmeldungen."]
    if meldung:
        zeilen += ["", f"<i>{esc(meldung.splitlines()[0][:300])}</i>"]
    return "\n".join(zeilen)


def entwarnungstext(seit: dt.datetime | None, jetzt: dt.datetime) -> str:
    """Die Meldung, wenn es nach einer gemeldeten Stoerung wieder geht. Rein."""
    zeilen = ["<b>✅ untisbot läuft wieder</b>", ""]
    if seit:
        zeilen.append(f"Die Störung dauerte von {_zeit_text(seit, jetzt)} bis "
                      f"{jetzt:%H:%M} Uhr.")
    zeilen.append("Änderungen aus dieser Zeit sind nachgeholt.")
    return "\n".join(zeilen)


class Stoerungsmelder:
    """Meldet eine anhaltende Stoerung genau einmal -- und entwarnt danach.

    "Einmal" gilt ueber die Uebergabe hinweg: Die Notiz steht in state.json
    (State.stoerung), ein Nachfolger in derselben Stoerung schweigt also,
    entwarnt aber, sobald es bei ihm wieder geht. Ohne Notiz -- etwa beim
    allerersten Lauf, wenn es noch keinen Zustand gibt -- haelt der Speicher
    des Laufs die Meldung wenigstens bei einer je Lauf.

    Wirft nie: Die Meldung ist Nebensache neben der Ueberwachung. Klappt
    sie nicht, versucht es der naechste Fehlschlag erneut.
    """

    def __init__(self, cfg: Config, state_path: Path = STATE_FILE) -> None:
        self.cfg = cfg
        self.state_path = state_path
        self.fehlschlaege = 0
        self.seit: dt.datetime | None = None   # erster Fehlschlag der Serie
        self.gemeldet = False
        self.notiz_gelesen = False

    def fehlschlag(self, meldung: str) -> None:
        jetzt = now_local(self.cfg.timezone)
        self.fehlschlaege += 1
        self.seit = self.seit or jetzt
        if self.gemeldet or self.fehlschlaege < FAILURE_LIMIT:
            return
        try:
            if self._notiz():
                self.gemeldet = True           # der Vorgaenger hat gemeldet
                return
            send(self.cfg, stoerungstext(self.seit, meldung, jetzt))
            self.gemeldet = True
            log.warning("Stoerung gemeldet (%d Fehlschlaege in Folge)",
                        self.fehlschlaege)
            self._notieren(self.seit.isoformat(timespec="minutes"))
        except Exception as exc:
            log.warning("Stoerungsmeldung nicht verschickt (%s) -- der "
                        "naechste Fehlschlag versucht es erneut",
                        str(exc).splitlines()[0])

    def erfolg(self) -> None:
        # Gelesen wird nur, wo eine Notiz stehen kann: nach einer
        # Fehlerserie und beim ersten Durchlauf -- dann vom Vorgaenger.
        nachsehen = self.fehlschlaege > 0 or not self.notiz_gelesen
        seit, gemeldet = self.seit, self.gemeldet
        self.fehlschlaege, self.seit, self.gemeldet = 0, None, False
        if not nachsehen:
            return
        self.notiz_gelesen = True
        try:
            notiz = self._notiz()
            if not (notiz or gemeldet):
                return
            if notiz:
                try:
                    seit = dt.datetime.fromisoformat(notiz)
                except ValueError:
                    pass
            send(self.cfg, entwarnungstext(seit, now_local(self.cfg.timezone)))
            log.info("Entwarnung verschickt")
            if notiz:
                self._notieren("")
        except Exception as exc:
            log.warning("Entwarnung nicht verschickt (%s)",
                        str(exc).splitlines()[0])

    def _notiz(self) -> str:
        return load_state(self.state_path, self.cfg.state_key).stoerung

    def _notieren(self, wert: str) -> None:
        zustand = load_state(self.state_path, self.cfg.state_key)
        if zustand.exists and zustand.window and save_state(
                zustand.lessons, zustand.window, self.state_path,
                zustand.pending, schluessel=self.cfg.state_key, stoerung=wert):
            commit_state(self.state_path)


@dataclass
class Result:
    status: str
    changes: int = 0
    message: str = ""
    fatal: bool = False   # menschliches Eingreifen noetig -> Schleife beenden
    ferien: tuple[Ferien, ...] = ()
    leer: bool = False    # eine ganze Woche ohne Stunden, siehe ferienpause()


def check_once(cfg: Config, dry_run: bool = False,
               state_path: Path = STATE_FILE) -> Result:
    """Ein vollstaendiger Durchlauf: abrufen, vergleichen, melden, sichern."""
    now = now_local(cfg.timezone)
    today = now.date()
    win = window_of(cfg.lookahead_days, today)

    # -- abrufen. Das Stundenraster kommt aus derselben Sitzung wie der
    #    Stundenplan -- eine zweite Anmeldung nur fuers Raster waere teurer
    #    als die eine zusaetzliche Abfrage in der ohnehin offenen Sitzung,
    #    und das bei JEDEM Lauf statt nur den seltenen mit Aenderungen.
    #    Untis.timegrid() faengt eigene Fehler bereits ab (liefert {}),
    #    ein kaputtes Raster darf den Abruf der Stunden nie verhindern.
    ferien: tuple[Ferien, ...] = ()
    try:
        with Untis(cfg) as untis:
            ferien = untis.ferien()
            lessons = untis.timetable(*win)
            periods = untis.timegrid()
    except NothingToDo as exc:
        return Result(IDLE, message=str(exc), ferien=ferien,
                      leer=cfg.lookahead_days >= 7)
    except AuthError as exc:
        return Result(FAILED, message=str(exc), fatal=True)
    except UntisError as exc:
        return Result(FAILED, message=str(exc))

    ergebnis = functools.partial(Result, ferien=ferien)
    schluessel = cfg.state_key
    previous = load_state(state_path, schluessel)
    compare_win = overlap(win, previous.window)

    # -- Sonderfall: keine Ueberlappung (sehr lange Pause)
    # Muss VOR der Plausibilitaetspruefung kommen, sonst zaehlt die alle
    # gespeicherten Stunden als verschwunden.
    if previous.exists and compare_win is None:
        if not dry_run:
            save_state(lessons, win, state_path, schluessel=schluessel)
            commit_state(state_path)
        return ergebnis(OK, message="Fenster komplett verschoben -- neu grundiert")

    # -- Plausibilitaet
    bulk_note = ""
    try:
        check_plausible(previous.lessons, lessons, compare_win)
    except Implausible as exc:
        bestaetigt, pending_neu, sichtung = confirm_or_hold(
            previous.pending, fingerprint(lessons))

        if not bestaetigt:
            if not dry_run:
                save_state(previous.lessons, previous.window or win,
                           state_path, pending=pending_neu, schluessel=schluessel)
                commit_state(state_path)
            return ergebnis(IDLE, message=f"Ungewoehnliche Lage gemerkt "
                                        f"({sichtung}), warte auf "
                                        f"Bestaetigung: {exc}")

        # Die neue Wahrheit (Halbjahreswechsel, Projektwoche, neuer
        # Kursplan). Ohne diesen Ausweg bliebe der Bot fuer immer stehen
        # und die wichtigste Planaenderung des Jahres kaeme nie an.
        log.warning("Grossflaechige Aenderung bestaetigt (%d. Sichtung): %s",
                    sichtung, exc)
        bulk_note = "Der Stundenplan hat sich großflächig geändert."

    # -- Erstlauf: nur merken, nicht fluten
    if not previous.exists:
        if not dry_run:
            save_state(lessons, win, state_path, schluessel=schluessel)
            commit_state(state_path)
        return ergebnis(OK, message=f"Erster Lauf: {len(lessons)} Stunden gemerkt, "
                                  "nichts gesendet")

    # -- vergleichen
    changes = diff(previous.lessons, lessons, compare_win)
    if not changes:
        if not dry_run:
            save_state(lessons, win, state_path, schluessel=schluessel)
            commit_state(state_path)
        return ergebnis(OK, message=f"Keine Aenderungen ({len(lessons)} Stunden)")

    text = render(changes, today, bulk_note=bulk_note, periods=periods)
    if dry_run:
        return ergebnis(OK, changes=len(changes), message=text)

    # -- melden. Erst danach speichern: Geht der Versand schief, wird die
    #    Aenderung beim naechsten Durchlauf erneut versucht statt verloren.
    try:
        send(cfg, text)
    except TelegramConfigError as exc:
        return ergebnis(FAILED, message=f"Telegram lehnt dauerhaft ab:\n{exc}",
                      fatal=True)
    except TelegramError as exc:
        return ergebnis(FAILED, message=f"Versand fehlgeschlagen: {exc}")

    save_state(lessons, win, state_path, schluessel=schluessel)
    commit_state(state_path)
    return ergebnis(OK, changes=len(changes),
                  message=f"{len(changes)} Aenderung(en) gemeldet")


def abendvorschau(cfg: Config, erledigt: str = "",
                  state_path: Path = STATE_FILE) -> str:
    """Schickt abends den Plan fuer morgen, sonntags den fuer die Woche.

    Gibt den Tag zurueck, fuer den die Vorschau erledigt ist. watch()
    merkt ihn sich zusaetzlich zur Notiz in state.json: Liesse sich die
    nicht speichern, kaeme die Vorschau sonst alle fuenf Minuten. Die Notiz
    selbst verhindert sie doppelt nach der Uebergabe an den Nachfolger.

    Erledigt ist sie auch, wenn es nichts zu sagen gab (Wochenende, Ferien,
    oder nur_aenderungen und alles wie immer) -- sonst fragte der Bot den
    ganzen Abend WebUntis, nur um wieder nichts zu schicken.

    Wirft nie: Eine Vorschau ist Nebensache neben der Ueberwachung. Klappt
    es nicht, versucht es der naechste Durchlauf.
    """
    if cfg.abendvorschau is None:
        return erledigt
    try:
        jetzt = now_local(cfg.timezone)
        art = vorschau_faellig(jetzt, cfg.abendvorschau, erledigt)
        if not art:
            return erledigt
        heute = jetzt.date().isoformat()
        if load_state(state_path, cfg.state_key).vorschau == heute:
            return heute                     # der Vorgaenger war schneller

        morgen = jetzt.date() + dt.timedelta(days=1)
        bis = morgen + dt.timedelta(days=6 if art == "woche" else 0)
        lessons, periods = plan_holen(cfg, morgen, bis)
        teile = vorschau_teile(art, lessons, morgen, periods, jetzt,
                               cfg.vorschau_nur_aenderungen)
        knoepfe = woche_knoepfe(morgen) if art == "woche" else tag_knoepfe(morgen)
        for nummer, teil in enumerate(teile, 1):
            send(cfg, teil, knoepfe=knoepfe if nummer == len(teile) else None)
        if teile:
            log.info("Abendvorschau verschickt (%s)", art)

        zustand = load_state(state_path, cfg.state_key)
        if zustand.exists and zustand.window and save_state(
                zustand.lessons, zustand.window, state_path, zustand.pending,
                vorschau=heute, schluessel=cfg.state_key):
            commit_state(state_path)
        return heute
    except Exception as exc:
        log.warning("Abendvorschau nicht verschickt (%s) -- der naechste "
                    "Durchlauf versucht es erneut", str(exc).splitlines()[0])
        return erledigt


def watch(cfg: Config, minutes: int, interval: int,
          night_interval: int | None = None,
          sleeper: Callable[[float], None] = time.sleep,
          clock: Callable[[], float] = time.monotonic,
          anmelden: Callable[[], str] | None = None,
          bericht: Laufbericht | None = None,
          melder: Stoerungsmelder | None = None) -> int:
    """Prueft ueber einen laengeren Zeitraum in festem Takt.

    Der Grund fuer diese Schleife: GitHubs Zeitplaner haelt kurze
    Intervalle nicht ein -- ein "alle 5 Minuten" wird verzoegert, gebuendelt
    oder ganz verworfen. Statt auf 288 puenktliche Starts pro Tag zu hoffen,
    braucht es nur noch wenige Starts pro Tag; den Takt macht diese
    Schleife selbst.

    Mit night_interval wird ausserhalb der Schulzeit langsamer gefragt --
    siehe interval_for(). Ohne den Wert bleibt der Takt konstant, genau
    wie zuvor.

    Fehlschlaege strecken den Takt zusaetzlich (failure_interval). Beendet
    wird der Lauf von ihnen nicht: Haelt eine Stoerung an, meldet der
    Stoerungsmelder sie einmal und entwarnt danach, und der Lauf probiert
    bis zu seinem Ende weiter. Nur ein fataler Fehler -- einer, den ein
    Mensch beheben muss -- beendet ihn mit Exit 1.

    In den Ferien (ferienpause) fragt nur der erste Durchlauf eines Laufs
    WebUntis, die uebrigen setzen aus. Der Takt laeuft dabei weiter: Kette,
    Lebenszeichen und Befehle haengen an ihm. Den Takt selbst zu strecken
    ginge schief -- laenger als der Lauf, und der endete nach Sekunden.

    Mit anmelden meldet der Lauf unterwegs einmal seinen Nachfolger an
    (nachfolger_faellig, nachfolger_anmelden). Nach jedem gelungenen
    Durchlauf geht ein Lebenszeichen raus, falls eingerichtet, und abends
    die Abendvorschau. In bericht steht fuer /status, wie es dem Lauf geht.

    Rueckgabewert ist der Exit-Code: 0 = in Ordnung, 1 = Eingriff noetig.
    """
    beginn = clock()
    deadline = beginn + minutes * 60
    run = 0
    consecutive_failures = 0
    angemeldet = anmelden is None        # ohne Kette nichts anzumelden
    vorschau_erledigt = ""
    abfragen = 0
    letzte_abfrage = beginn
    ferien: tuple[Ferien, ...] = ()
    leer = False                         # beides aus der letzten gelungenen Abfrage
    melder = melder or Stoerungsmelder(cfg)
    if bericht is not None:
        bericht.beginn = now_local(cfg.timezone)

    while True:
        run += 1
        started = clock()

        pause = (ferienpause(now_local(cfg.timezone).date(), ferien, leer)
                 if cfg.ferienpause and consecutive_failures == 0
                 and started - letzte_abfrage < FERIEN_ABFRAGE else "")
        try:
            result = (Result(IDLE, message=f"Ferienpause: {pause}") if pause
                      else check_once(cfg))
        except Exception as exc:
            # Ein unerwarteter Fehler darf nicht den Rest der Stunde kosten.
            # Ohne dieses Netz beendete jede uebersehene Ausnahme den Job --
            # und bis zum naechsten Start vergingen bis zu 30 Minuten ohne
            # jede Pruefung.
            log.exception("Unerwarteter Fehler im Durchlauf %d", run)
            result = Result(FAILED, message=f"Unerwarteter Fehler: {exc}")

        marker = {OK: "ok  ", IDLE: "idle", FAILED: "FEHL"}[result.status]
        first_line = result.message.splitlines()[0] if result.message else ""
        print(f"[{run:02d}] {marker} {first_line}", flush=True)

        # IDLE zaehlt mit: Ferien oder eine gemerkte Ausnahmelage sind
        # Arbeit ohne Meldung, kein Ausfall.
        if result.status != FAILED:
            lebenszeichen(cfg.ping_url)
        if not pause:
            abfragen += 1
            letzte_abfrage = started
        if result.status != FAILED and not pause:
            ferien, leer = result.ferien, result.leer
            # Nach einem Fehlschlag nicht: Dann klemmt WebUntis, und die
            # Vorschau scheiterte am selben Abruf.
            vorschau_erledigt = abendvorschau(cfg, vorschau_erledigt)

        if result.fatal:
            print(f"\nAbbruch -- das muss ein Mensch beheben:\n{result.message}",
                  file=sys.stderr)
            return 1

        if result.status == FAILED:
            consecutive_failures += 1
            log.warning("Durchlauf %d fehlgeschlagen (%d in Folge): %s",
                        run, consecutive_failures, result.message)
            melder.fehlschlag(result.message)
        elif not pause:
            consecutive_failures = 0
            melder.erfolg()

        laufzeit = clock() - beginn
        if not angemeldet and nachfolger_faellig(laufzeit):
            angemeldet = nachfolger_anmelden(anmelden, laufzeit)

        takt = (interval if night_interval is None else
                interval_for(now_local(cfg.timezone), interval, night_interval))
        # Nach einem Fehlschlag langsamer fragen: Haelt die Ueberwachung
        # ueber eine Stoerung hinweg am Leben, ohne einen ohnehin kaputten
        # Server zu bombardieren.
        takt = failure_interval(takt, consecutive_failures)

        remaining = deadline - clock()
        if remaining < takt:
            break
        # Die eigene Laufzeit abziehen, damit der Takt nicht wegdriftet.
        wartezeit = max(0.0, takt - (clock() - started))
        if bericht is not None:
            jetzt = now_local(cfg.timezone)
            if not pause:
                bericht.durchlaeufe = abfragen
                bericht.letzte = jetzt
                bericht.ergebnis = result.status
                bericht.meldung = first_line
            bericht.pause = pause
            bericht.fehlschlaege = consecutive_failures
            bericht.nachfolger = None if anmelden is None else angemeldet
            bericht.naechste = jetzt + dt.timedelta(seconds=wartezeit)
        sleeper(wartezeit)

    print(f"Fertig: {run} Durchlaeufe.")
    return 0


# ===========================================================================
#  Diagnose
# ===========================================================================

def zustand_art(cfg: Config) -> str:
    """Wie state.json gespeichert wird, in Worten -- fuer selftest und /status."""
    if not cfg.state_key:
        return "unverschlüsselt (UNTISBOT_STATE_KEY=aus)"
    if cfg.state_key == cfg.telegram_token:
        return "verschlüsselt (Schlüssel aus dem Bot-Token)"
    return "verschlüsselt (Schlüssel aus UNTISBOT_STATE_KEY)"


def selftest(cfg: Config, state_path: Path = STATE_FILE) -> int:
    """Prueft jeden Zugang einzeln und sagt genau, was klemmt."""
    ok = True
    print("=" * 58)

    print(f"Telegram-Token   {mask(cfg.telegram_token)}")
    try:
        me = telegram_call(cfg.telegram_token, "getMe", {})
        print(f"  [ja  ] Bot erkannt: @{me.get('username')}")
    except Exception as exc:
        print(f"  [NEIN] {exc}")
        ok = False

    # Weder ID noch Name, siehe chat_im_log(): Den Vornamen schwaerzt GitHub
    # nie. Zum Zuordnen reichen Position und Art des Chats.
    for nummer, chat in enumerate(cfg.telegram_chats, 1):
        print(f"{chat_im_log(nummer)} von {len(cfg.telegram_chats)}")
        try:
            info = telegram_call(cfg.telegram_token, "getChat", {"chat_id": chat})
            art = {"private": "privat", "group": "Gruppe", "supergroup": "Gruppe",
                   "channel": "Kanal"}.get(info.get("type"), "?")
            print(f"  [ja  ] erreichbar ({art})")
        except Exception as exc:
            print(f"  [NEIN] {str(exc).splitlines()[0]}")
            ok = False

    # Der Benutzername maskiert: In Actions maskiert GitHub nur registrierte
    # Secrets, lokal maskiert niemand -- und das README schickt Leute bei
    # Problemen genau dorthin, um eine Diagnoseausgabe zu erzeugen, die man
    # dann gern weiterreicht.
    # Zum Erkennen des richtigen Kontos reichen Anfang und Ende.
    print(f"WebUntis         {cfg.untis_server} / {cfg.untis_school} "
          f"/ {mask(cfg.untis_user)}")
    try:
        with Untis(cfg) as untis:
            print("  [ja  ] Anmeldung erfolgreich")
            years = untis.schoolyears()
            if years:
                today = dt.date.today()
                current = next((y for y in years
                                if y.start.date() <= today <= y.end.date()), None)
                print(f"  [info] Schuljahr heute: "
                      f"{current.name if current else 'keines (Ferien)'}")
            ferien = [f for f in untis.ferien() if f.bis >= dt.date.today()]
            print("  [info] Naechste Ferien: "
                  + (f"{ferien[0].name} {ferien[0].von:%d.%m.}-{ferien[0].bis:%d.%m.}"
                     if ferien else "Ferienliste nicht abrufbar -- der Bot pausiert, "
                                    "wenn eine Woche nichts im Plan steht"))
            start, end = window_of(cfg.lookahead_days, dt.date.today())
            try:
                lessons = untis.timetable(start, end)
                print(f"  [ja  ] {len(lessons)} Stunden im Fenster")
            except NothingToDo as exc:
                print(f"  [info] {exc}")
    except Exception as exc:
        print(f"  [NEIN] {str(exc).splitlines()[0]}")
        ok = False

    # Nur lesen: selftest schreibt nichts (siehe Workflow). Ein Schluessel,
    # der nicht passt, ist kein Fehler -- der naechste Lauf merkt sich den
    # Plan einfach neu, wie beim allerersten Mal und ohne Meldungen.
    print(f"Zustand          {zustand_art(cfg)}")
    if not state_path.exists():
        print("  [info] noch keine state.json -- entsteht beim ersten Lauf")
    else:
        try:
            _, verschluesselt = _zustand_lesen(state_path, cfg.state_key)
        except ZustandGesperrt as exc:
            print(f"  [info] {exc}\n         Der naechste Lauf merkt sich den "
                  "Plan neu, ohne Meldungen.")
        except (OSError, ValueError):
            print("  [info] state.json unlesbar -- der naechste Lauf ersetzt sie")
        else:
            if cfg.state_key and not verschluesselt:
                print("  [info] state.json liegt noch im Klartext -- wird beim "
                      "naechsten Speichern verschluesselt")
            else:
                print("  [ja  ] state.json laesst sich oeffnen")

    # Nur pruefen, wenn eingerichtet: Es ist freiwillig, sein Fehlen kein
    # Fehler. Eingerichtet aber kaputt waere dagegen ein stiller Ausfall
    # genau des Signals, das Ausfaelle melden soll.
    if cfg.ping_url:
        print("Lebenszeichen    eingerichtet")
        if lebenszeichen(cfg.ping_url):
            print("  [ja  ] vom Aufpasser angenommen")
        else:
            print("  [NEIN] nicht angenommen -- UNTISBOT_PING_URL pruefen")
            ok = False
    else:
        print("Lebenszeichen    nicht eingerichtet (freiwillig, siehe README)")

    print("=" * 58)
    print("Alles in Ordnung." if ok else "Mindestens ein Zugang ist kaputt.")
    return 0 if ok else 1


#: Beispielraster fuer die Testnachricht -- fuer JEDEN Wochentag gleich,
#: damit die Nachricht unabhaengig davon funktioniert, auf welchen Tag sie
#: faellt. Es ist bewusst nicht das echte Raster der Schule: Die
#: Testnachricht soll zeigen, wie das Format AUSSIEHT, und das muss auch
#: dann gehen, wenn WebUntis gerade nicht erreichbar ist.
DEMO_RASTER: Periods = {
    tag: [("07:40", "08:25", "1"), ("08:30", "09:15", "2"),
          ("09:35", "10:20", "3"), ("10:25", "11:10", "4"),
          ("11:30", "12:15", "5"), ("12:20", "13:05", "6")]
    for tag in range(7)
}


def demo_changes(today: dt.date) -> list[Change]:
    """Ein Beispielszenario, das moeglichst viele Aenderungsarten trifft.

    Rein, damit der Inhalt der Testnachricht selbst testbar ist -- ohne
    diese Trennung koennte man nur pruefen, DASS gesendet wurde, nicht WAS.
    """
    morgen = today + dt.timedelta(days=1)

    def stunde(uid, tag, start, ende, fach, **rest):
        return Lesson(uid=uid, date=f"{tag:%Y-%m-%d}", start=start, end=ende,
                      subjects=(fach,) if fach else (), **rest)

    return [
        # Doppelstunde faellt aus -- wird zu einem Eintrag zusammengefasst
        Change("cancelled", stunde(1, today, "07:40", "08:25", "M"),
               "Lehrkraft erkrankt"),
        Change("cancelled", stunde(2, today, "08:30", "09:15", "M"),
               "Lehrkraft erkrankt"),
        # Vertretung MIT Raumwechsel ueber eine Doppelstunde -- ein Eintrag,
        # zwei Arten. Genau der Fall, fuer den die Buendelung gebaut wurde.
        Change("teacher", stunde(3, today, "09:35", "10:20", "D"), "Abel → Zeh"),
        Change("room", stunde(3, today, "09:35", "10:20", "D"), "R201 → R105"),
        Change("teacher", stunde(4, today, "10:25", "11:10", "D"), "Abel → Zeh"),
        Change("room", stunde(4, today, "10:25", "11:10", "D"), "R201 → R105"),
        # Einzelstunde -- zeigt die Stundennummer statt der Uhrzeit
        Change("room", stunde(5, today, "12:20", "13:05", "Ph"), "R301 → Labor"),
        # Der ks-hausach-Normalfall: keine Lehrerdaten, nur die Markierung
        Change("marked", stunde(6, morgen, "08:30", "09:15", "E",
                                rooms=("R112",), status=IRREGULAR), "Raum R112"),
    ]


def diagnose_lines(cfg: Config, state_path: Path = STATE_FILE) -> list[str]:
    """Kurzer Befund fuer den Fuss der Testnachricht.

    Der eigentliche Zweck der Testnachricht ist das Format -- aber solange
    sie ohnehin laeuft, beantwortet sie die Fragen gleich mit, die man dem
    Bot im Betrieb NICHT ansieht:

      * Gibt die Schule das Stundenraster heraus? Tut sie es nicht, faellt
        das lautlos aus -- es bleibt bei Uhrzeiten, und niemand merkt es.
      * Kommen ueberhaupt noch Stunden an? Antwortet WebUntis sauber mit 0
        Stunden -- etwa weil die Schule my_timetable fuer dieses Konto
        abgedreht hat -- endet der Lauf als NothingToDo: gruen, ohne
        Fehlermail, ohne Meldung, ohne neu geschriebenen Zustand. Von aussen
        ist das von Ferien nicht zu unterscheiden. Jeder andere Ausfall
        loest eine Stoerungsmeldung aus, dieser eine nicht.
      * Wie alt ist der gespeicherte Zustand? Erst zusammen mit der
        Stundenzahl wird der Unterschied sichtbar: 0 Stunden waehrend der
        Ferien ist normal, 0 Stunden neben einem tagealten Zustand mitten
        im Schuljahr ist der stille Ausfall.

    Wirft nie -- ein Befund darf die Testnachricht nicht verhindern.
    """
    zeilen = ["", "<i>— Befund —</i>"]
    jetzt = now_local(cfg.timezone)
    periods: Periods = {}
    abrufbar: int | None = None

    try:
        with Untis(cfg) as untis:
            periods = untis.timegrid()
            try:
                abrufbar = len(untis.timetable(
                    *window_of(cfg.lookahead_days, jetzt.date())))
            except NothingToDo:
                abrufbar = 0
            except Exception as exc:
                log.warning("Stundenabruf fuer die Testnachricht "
                            "fehlgeschlagen: %s", exc)
    except Exception as exc:
        log.warning("Raster-Abruf fuer die Testnachricht fehlgeschlagen: %s", exc)

    if periods:
        einheiten = sum(len(u) for u in periods.values())
        zeilen.append(f"<i>Stundenraster: verfügbar ({len(periods)} Tage, "
                      f"{einheiten} Stunden) — echte Meldungen sehen aus wie oben.</i>")
    else:
        zeilen.append("<i>Stundenraster: NICHT verfügbar — echte Meldungen zeigen "
                      "Uhrzeiten statt Stundennummern und fassen keine "
                      "Doppelstunden zusammen.</i>")

    if abrufbar is None:
        zeilen.append("<i>Abrufbare Stunden: Abruf fehlgeschlagen — "
                      "„bot.py selftest“ sagt, woran es liegt.</i>")
    elif abrufbar:
        zeilen.append(f"<i>Abrufbare Stunden: {abrufbar} in den nächsten "
                      f"{cfg.lookahead_days} Tagen.</i>")
    else:
        zeilen.append("<i>Abrufbare Stunden: 0 — Ferien, oder WebUntis gibt "
                      "diesem Konto keinen Plan mehr heraus. Für den Bot sieht "
                      "beides gleich aus: Er meldet nichts, schreibt keinen "
                      "Zustand, und der Lauf bleibt grün.</i>")

    zeilen.append("<i>Gespeicherter Zustand: "
                  f"{esc(describe_age(read_saved_at(state_path), jetzt))}.</i>")
    return zeilen


def testmessage(cfg: Config, state_path: Path = STATE_FILE) -> int:
    """Schickt eine Beispielnachricht im aktuellen Format an alle Chats.

    Bewusst folgenlos fuer den Betrieb: Es wird nichts gespeichert, nichts
    committet, kein Kalender angefasst. Ein Produktionslauf ("check") taugt
    dafuer nicht -- der sendet nur, wenn es zufaellig echte Aenderungen
    gibt, und veraendert dabei state.json.

    Der Befund am Fuss LIEST den Zustand (nur den Zeitstempel, und ohne
    load_state, das eine kaputte Datei beiseitelegen wuerde) -- geschrieben
    wird er auch dort nicht.
    """
    today = now_local(cfg.timezone).date()
    text = render(demo_changes(today), today,
                  header="TESTNACHRICHT — so sehen Änderungen künftig aus",
                  periods=DEMO_RASTER)
    text = "\n".join([text, *diagnose_lines(cfg, state_path)])

    try:
        erreicht = send(cfg, text)
    except TelegramError as exc:
        print(f"FEHLER: Testnachricht nicht zugestellt:\n{exc}", file=sys.stderr)
        return 1

    print(f"Testnachricht an {erreicht} von {len(cfg.telegram_chats)} "
          "Chat(s) gesendet.")
    return 0


def render_alert(text: str, quelle: str = "") -> str:
    """Baut die Stoermeldung. Rein, damit ihr Text testbar ist."""
    zeilen = ["<b>⚠️ untisbot: Störung</b>", "", esc(text)]
    if quelle:
        zeilen += ["", f"<i>{esc(quelle)}</i>"]
    return "\n".join(zeilen)


def alert(cfg: Config, text: str, quelle: str = "") -> int:
    """Schickt eine Stoermeldung an alle Chats.

    Gedacht fuer den Workflow: Schlaegt ein Lauf fehl, meldet sich der Bot
    von selbst, statt darauf zu hoffen, dass jemand in den Actions-Tab
    schaut.

    Die Grenze ist bauartbedingt: Der Bot kann sich nur ueber den Kanal
    melden, den er hat. Ist Telegram selbst kaputt, bleibt nur GitHubs
    eigene Fehlermail -- dagegen hilft kein Code.

    Fasst weder Zustand noch Stundenplan an. Eine Stoermeldung darf den
    Vergleich des naechsten Laufs nicht verfaelschen.
    """
    try:
        erreicht = send(cfg, render_alert(text, quelle))
    except TelegramError as exc:
        print(f"FEHLER: Stoermeldung nicht zustellbar:\n{exc}", file=sys.stderr)
        return 1

    print(f"Stoermeldung an {erreicht} von {len(cfg.telegram_chats)} "
          "Chat(s) gesendet.")
    return 0


def show(cfg: Config, days: int | None) -> int:
    """Zeigt den Stundenplan im Klartext."""
    today = now_local(cfg.timezone).date()
    win = window_of(days or cfg.lookahead_days, today)
    try:
        with Untis(cfg) as untis:
            lessons = untis.timetable(*win)
    except NothingToDo as exc:
        print(f"Nichts abrufbar: {exc}")
        return 0
    except UntisError as exc:
        print(f"FEHLER: {exc}", file=sys.stderr)
        return 1

    current = None
    for lesson in lessons:
        if lesson.date != current:
            current = lesson.date
            print(f"\n{day_header(current)}")
            print("  " + "-" * 52)
        mark = {CANCELLED: "<< ENTFAELLT",
                IRREGULAR: "<< AENDERUNG"}.get(lesson.status, "")
        print(f"  {lesson.start}-{lesson.end}  {lesson.title[:14]:14} "
              f"{_join(lesson.rooms)[:12]:12} {mark}")
        if lesson.note:
            print(f"       Info: {lesson.note}")

    changed = sum(1 for lesson in lessons if lesson.status != REGULAR)
    print(f"\n{len(lessons)} Stunden, davon {changed} mit Aenderungsmarkierung.")
    return 0


# ===========================================================================
#  Einstieg
# ===========================================================================

def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    # Die webuntis-Bibliothek loggt jede API-Fehlerantwort selbst als ERROR --
    # auch die, die wir bewusst abfangen. Das Rauschen unterdruecken.
    if level.upper() != "DEBUG":
        logging.getLogger("webuntis").setLevel(logging.CRITICAL)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bot.py",
        description="Meldet WebUntis-Stundenplanaenderungen per Telegram.",
    )
    parser.add_argument("--version", action="version",
                        version=f"untisbot {VERSION}")
    parser.add_argument("--log", default=None,
                        help="DEBUG, INFO, WARNING, ERROR")
    parser.set_defaults(dry_run=False)   # gilt auch ohne Unterbefehl
    sub = parser.add_subparsers(dest="command")

    p_check = sub.add_parser("check", help="einmal pruefen")
    p_check.add_argument("--dry-run", action="store_true",
                         help="nichts senden, nichts speichern")

    p_watch = sub.add_parser("watch", help="laenger pruefen, in festem Takt")
    # 330 Minuten = 5,5 Stunden: die Laufzeit, auf die die Laufkette
    # ausgelegt ist (siehe README.md, Abschnitt „Wie es läuft"). Ein
    # kuerzerer Lauf endet, ohne einen wartenden zu hinterlassen.
    p_watch.add_argument("--minutes", type=int, default=330)
    p_watch.add_argument("--interval", type=int, default=300,
                         help="Sekunden zwischen zwei Pruefungen (Schulzeit)")
    p_watch.add_argument("--night-interval", type=int, default=None,
                         help="Sekunden zwischen zwei Pruefungen ausserhalb "
                              "der Schulzeit; ohne Angabe gilt --interval")
    p_watch.add_argument("--kette", action="store_true",
                         help="nach 20 Minuten den naechsten Lauf anmelden "
                              "(nur in GitHub Actions)")
    p_watch.add_argument("--befehle", action="store_true",
                         help="in den Pausen Telegram-Befehle wie /today "
                              "beantworten")

    sub.add_parser("selftest", help="Zugangsdaten einzeln pruefen")
    sub.add_parser("testmessage", help="Beispielnachricht im aktuellen Format senden")

    p_alert = sub.add_parser("alert", help="Stoermeldung senden")
    p_alert.add_argument("text", help="Was ist passiert")
    p_alert.add_argument("--quelle", default="",
                         help="Woher die Meldung kommt, etwa der Link zum Lauf")

    p_show = sub.add_parser("show", help="Stundenplan anzeigen")
    p_show.add_argument("--days", type=int, default=None)

    # Laeuft nur in GitHub Actions, wo der Workflow GITHUB_TOKEN und
    # GITHUB_REPOSITORY mitgibt -- wie watch --kette.
    p_wach = sub.add_parser("wachhund",
                            help="pruefen, ob die Laufkette lebt; notfalls anwerfen")
    p_wach.add_argument("--quelle", default="",
                        help="Woher die Meldung kommt, etwa der Link zum Lauf")

    args = parser.parse_args(argv)

    # Erst die .env einlesen, dann das Log-Niveau bestimmen -- sonst wirkt
    # ein LOG_LEVEL-Eintrag aus der Datei nicht.
    _load_dotenv(BASE_DIR / ".env")
    setup_logging(args.log or os.environ.get("LOG_LEVEL", "INFO"))
    enforce_network_timeout()

    command = args.command or "check"

    # Jeder Befehl verlangt nur, was er braucht: alert und wachhund kein
    # WebUntis -- sonst schwiege die Stoermeldung genau dann, wenn sie
    # noetig ist.
    try:
        zugang = GitHubZugang.from_env() if command == "wachhund" else None
        cfg = Config.from_env(telegram_only=command in ("alert", "wachhund"))
    except ConfigError as exc:
        print(f"KONFIGURATIONSFEHLER: {exc}", file=sys.stderr)
        return 1

    if command == "alert":
        return alert(cfg, args.text, args.quelle)
    if command == "wachhund":
        return wachhund(cfg, zugang, args.quelle)
    if command == "selftest":
        return selftest(cfg)
    if command == "testmessage":
        return testmessage(cfg)
    if command == "show":
        return show(cfg, args.days)
    if command == "watch":
        # Postfach nur auf Wunsch: Zwei gleichzeitige getUpdates-Abholungen
        # verdraengen einander (HTTP 409). Ein lokaler watch neben der
        # laufenden Kette soll ihr die Befehle nicht wegschnappen.
        # Die Laufnummer nur fuer /status: "Lauf #102" findet man im
        # Actions-Tab wieder.
        bericht = Laufbericht(lauf=os.environ.get("GITHUB_RUN_NUMBER", ""))
        postfach = Postfach(cfg, bericht=bericht) if args.befehle else None
        return watch(cfg, args.minutes, args.interval, args.night_interval,
                     sleeper=postfach.warten if postfach else time.sleep,
                     anmelden=kette_aus_umgebung() if args.kette else None,
                     bericht=bericht)

    result = check_once(cfg, dry_run=args.dry_run)
    print(result.message or result.status)
    if result.status == FAILED:
        return 1
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
