# untisbot

[![Tests](https://github.com/77crj2ksb8-maker/untisnotification/actions/workflows/tests.yml/badge.svg)](https://github.com/77crj2ksb8-maker/untisnotification/actions/workflows/tests.yml)

Meldet Änderungen am WebUntis-Stundenplan per Telegram — Ausfall, Vertretung,
Raumwechsel, verschobene Stunden. Läuft kostenlos auf GitHub Actions, braucht
keinen eigenen Server.

```
Stundenplan-Änderungen

Montag, 14.09. (heute)
❌ 1./2. Stunde · M — entfällt
    Lehrkraft erkrankt
👤 3./4. Stunde · D — Vertretung, Raumwechsel
    Abel → Zeh
    R201 → R105
🚪 6. Stunde · Ph — Raumwechsel
    R301 → Labor
```

## Was der Bot kann

* **Doppelstunden zusammenfassen** — „1./2. Stunde" statt zweier wortgleicher
  Zeilen. Braucht das offizielle Stundenraster von WebUntis; ist es nicht
  abrufbar, steht überall die Uhrzeit und jede Stunde bleibt eine eigene Zeile.
* **Mehrere Änderungsarten je Stunde bündeln** — eine Vertretung mit
  Raumwechsel ist *ein* Eintrag, nicht zwei.
* **Mehrere Empfänger** — `TELEGRAM_CHAT_ID` nimmt kommagetrennte IDs. Hängt
  ein Chat, bekommen die anderen ihre Nachricht trotzdem.
* **Kurzfassung bei Massenänderungen** — ab 40 **Einträgen** wird gezählt statt
  aufgelistet. Fünfzig Zeilen liest niemand — gemessen werden deshalb Zeilen,
  nicht Änderungen: Eine Vertretung mit Raumwechsel ist *eine* Zeile.
* **Bremse gegen Fehlalarme** — liefert WebUntis wegen Wartung plötzlich viel
  weniger Stunden, meldet der Bot nicht „alles entfällt", sondern wartet auf
  Bestätigung.
* **Stundenplan auf Zuruf** — `/today`, `/tomorrow`, `/week` oder `/day freitag`
  im Chat schickt den Plan frisch aus WebUntis: Doppelstunden zusammengefasst,
  Ausfälle und Änderungen markiert. Freitagabend zeigt `/tomorrow` gleich den
  Montag. Unter jeder Übersicht blättern Knöpfe zum Vortag, Folgetag oder zur
  Woche; eine feste Tastatur unten im Chat erspart das Tippen. Antwortet nur
  in den eingetragenen Chats.
* **Abendvorschau** — an jedem Abend vor einem Schultag um 18 Uhr der Plan für
  morgen, sonntags die ganze Woche. Auf Wunsch nur, wenn etwas vom Normalen
  abweicht.
* **Ferienpause** — in den Ferien fragt der Bot WebUntis nur noch alle paar
  Stunden statt alle fünf Minuten und schickt keine Abendvorschau. Am letzten
  freien Tag wacht er von selbst auf. Befehle beantwortet er durchgehend.
* **`/status`** — wann der Bot zuletzt bei WebUntis nachgesehen hat, wann als
  Nächstes, ob der Nachfolger angemeldet ist. Ob der Bot lebt, sieht man so, ohne GitHub zu
  öffnen.
* **Verschlüsselter Zustand** — `state.json` liegt im öffentlichen Repo, aber
  verschlüsselt; siehe [Datenschutz](#datenschutz-statejson-und-das-lauf-log).
* **Dauerbetrieb rund um die Uhr** — alle 5 Minuten in der Schulzeit, alle 30
  Minuten nachts und am Wochenende. Die Laufkette trägt sich selbst, und steht
  sie doch einmal, wirft der Wachhund sie bei seiner nächsten Runde wieder an.
  Wer will, lässt den Bot zusätzlich von einem Dienst außerhalb von GitHub
  überwachen (siehe [Lebenszeichen](#drittens-freiwillig-ein-aufpasser-außerhalb-von-github)).

## Einrichten

Für alle, die den Bot im **eigenen** Repo betreiben wollen. Rechne mit einer
Viertelstunde.

> **Vorher:** Der Betrieb einer eigenen Instanz braucht die Erlaubnis des
> Rechteinhabers — siehe [Nutzungsrechte](#nutzungsrechte). Frag einmal kurz
> nach, das ist formlos möglich.

Zwei Dinge vorweg, die Zeit sparen:

* **Die Dateien sind für alle identisch.** Im Code steht nichts Persönliches,
  alles kommt aus Secrets. Du musst keine Datei anpassen.
* **Wenn du denselben Stundenplan hast wie jemand, der den Bot schon
  betreibt, brauchst du gar nichts** — siehe [Der kürzere
  Weg](#der-kürzere-weg).

Du brauchst einen GitHub-Account, einen Telegram-Account und deine
WebUntis-Zugangsdaten.

### 1. Telegram-Bot anlegen

1. In Telegram `@BotFather` anschreiben, `/newbot`, den Fragen folgen.
2. Der Token sieht aus wie `123456789:AAH-xxxxxxxxxxxxxxxxxxxxx`. Aufheben.
3. **Deinen neuen Bot anschreiben und `/start` senden.** Ohne das darf er dir
   nicht schreiben, und du bekommst später „chat not found".
4. Chat-ID holen — im Browser aufrufen, `<TOKEN>` ersetzen:
   `https://api.telegram.org/bot<TOKEN>/getUpdates`
   Die Zahl unter `"chat":{"id":...}` ist deine ID. Bei Gruppen ist sie negativ.

> Nimm einen **eigenen** Bot, nicht den von jemand anderem. Wer den Token hat,
> kann in fremdem Namen an jeden Chat schreiben, den er kennt.

### 2. WebUntis-Werte heraussuchen

Melde dich einmal im Browser bei WebUntis an und sieh dir die Adresszeile an:

```
https://ajax.webuntis.com/WebUntis/?school=ks-musterstadt#/basic/login
         └──── SERVER ────┘                 └─── SCHOOL ───┘
```

* `WEBUNTIS_SERVER` = `ajax.webuntis.com` (ohne `https://`, ohne Schrägstrich)
* `WEBUNTIS_SCHOOL` = `ks-musterstadt`
* Benutzername und Passwort sind dieselben wie beim Anmelden.

### 3. Repo anlegen

Am saubersten über **„Use this template"** (die Vorlage muss dafür unter
*Settings → General → Template repository* markiert sein). Ein Fork tut es
auch, schleppt aber die fremde Historie mit.

Danach, und das ist wichtig:

1. **`state.json` im neuen Repo löschen**, falls sie mitkopiert wurde. Sonst
   vergleicht dein erster Lauf deinen Plan gegen den einer fremden Person.
   Ohne die Datei ist der erste Lauf sauber ein „Erster Lauf: N Stunden
   gemerkt, nichts gesendet".
2. **Repo auf public lassen.** Public heißt unbegrenzte Actions-Minuten. Ein
   Lauf dauert 5,5 Stunden, und die Läufe lösen einander ab — im Dauerbetrieb
   sind das über 40.000 Minuten im Monat, während im Free-Tarif für private
   Repos 2.000 enthalten sind. Privat reicht nicht.
3. Unter *Actions* einmal bestätigen, dass Workflows laufen dürfen. **Bei
   Forks sind geplante Workflows standardmäßig aus** und müssen dort
   eingeschaltet werden.

> Bevor du auf public gehst: Der Bot legt deinen Stundenplan als `state.json`
> im Repo ab — verschlüsselt, aber mit einer Lücke in der Historie, siehe
> [Datenschutz](#datenschutz-statejson-und-das-lauf-log).

### 4. Secrets setzen

*Settings → Secrets and variables → Actions → New repository secret.*
Sechs Pflichtwerte:

| Name | Beispiel |
|---|---|
| `TELEGRAM_BOT_TOKEN` | `123456789:AAH-xxxxxxxxxxxxxxxxxxxxx` |
| `TELEGRAM_CHAT_ID` | `987654321` |
| `WEBUNTIS_SERVER` | `ajax.webuntis.com` |
| `WEBUNTIS_SCHOOL` | `ks-musterstadt` |
| `WEBUNTIS_USERNAME` | `max.mustermann` |
| `WEBUNTIS_PASSWORD` | dein Passwort |

Optional sind `WEBUNTIS_KLASSE` — siehe [Einstellungen](#einstellungen) —,
`UNTISBOT_PING_URL` für das
[Lebenszeichen](#drittens-freiwillig-ein-aufpasser-außerhalb-von-github) und
`UNTISBOT_STATE_KEY`, falls `state.json` mit einem eigenen Schlüssel statt dem
Bot-Token verschlüsselt werden soll.

`LOOKAHEAD_DAYS`, `TIMEZONE`, `UNTISBOT_FERIENPAUSE` und die beiden
`UNTISBOT_ABENDVORSCHAU`-Werte gehören **nicht** hierher. Der Workflow setzt sie direkt als Umgebungsvariable, und die gewinnt immer gegen ein Secret
gleichen Namens — ein Secret dafür bliebe also wirkungslos. Wer die Werte
ändern will, ändert sie in `.github/workflows/check-timetable.yml`.

### 5. Ausprobieren

*Actions → „Stundenplan pruefen" → Run workflow*, bei **modus** `testmessage`
wählen, starten.

Nach ein bis zwei Minuten sollte eine Beispielnachricht in Telegram liegen.
Unter der Nachricht steht ein Befund, der dir die Frage beantwortet, die man
dem Bot im Betrieb sonst nicht ansieht:

```
— Befund —
Stundenraster: verfügbar (5 Tage, 11 Stunden) — echte Meldungen sehen aus wie oben.
```

Steht dort **NICHT verfügbar**, gibt deine Schule das Stundenraster nicht an
Schüler-Accounts heraus. Der Bot funktioniert trotzdem, zeigt aber Uhrzeiten
statt Stundennummern und fasst keine Doppelstunden zusammen.

> Zeigt der Dialog gar kein Feld **modus**, liest GitHub die Eingabefelder noch
> aus der Datei auf dem Standard-Branch. Dann startet der Lauf als normale
> Überwachung statt als Testnachricht — kein Schaden, nur nicht das, was du
> wolltest.

Kommt nichts an: *Run workflow* noch einmal, diesmal mit **modus** `selftest`.
Der prüft Token, jede Chat-ID und WebUntis **einzeln** und schreibt in die
Lauf-Ausgabe, welcher Zugang klemmt. Er ändert nichts — kein Zustand, kein
Commit, keine Nachricht.

Danach läuft der Bot von allein — rund um die Uhr. Der Zeitplaner stößt die
Kette an, jeder Lauf überwacht 5,5 Stunden und meldet seinen Nachfolger selbst
an.
Geprüft wird alle 5 Minuten während der Schulzeit, sonst alle 30 Minuten.

### Der kürzere Weg

Wenn jemand den Bot schon betreibt und ihr **denselben** Stundenplan habt,
braucht ihr weder Repo noch Secrets. Diese Person trägt eure Chat-IDs
kommagetrennt in ihr `TELEGRAM_CHAT_ID` ein:

```
987654321,555666777,111222333
```

Jeder muss vorher einmal `/start` an den Bot schicken. Hängt ein Chat, gehen
die Nachrichten an die anderen trotzdem raus.

**Der Haken:** Verschickt wird der *persönliche* Plan der einrichtenden
Person, inklusive ihrer Kurswahl. Wer andere Kurse belegt, bekommt Meldungen
zu Stunden, die er nicht hat — und verpasst seine eigenen. Für identische
Stundenpläne ist das der mit Abstand einfachste Weg, sonst richtet jeder
besser sein eigenes Repo ein.

## Befehle

| Befehl | Wirkung |
|---|---|
| `python bot.py check` | einmal prüfen, melden, Zustand sichern |
| `python bot.py check --dry-run` | prüfen und die Nachricht ausgeben, ohne zu senden oder zu speichern |
| `python bot.py watch --minutes 330` | 5,5 Stunden lang prüfen; `--interval` (Standard 300 s) gilt in der Schulzeit, `--night-interval` sonst. `--kette` meldet nach 20 Minuten den nächsten Lauf an — nur in GitHub Actions, der Workflow setzt das selbst. `--befehle` beantwortet in den Pausen Befehle und Knöpfe aus Telegram |
| `python bot.py selftest` | jeden Zugang einzeln durchtesten und sagen, was klemmt |
| `python bot.py testmessage` | Beispielnachricht senden — ohne jede Wirkung auf den Betrieb |
| `python bot.py alert "..."` | Störmeldung senden (`--quelle` für den Link zum Lauf) |
| `python bot.py show --days 3` | Stundenplan im Klartext anzeigen |
| `python bot.py wachhund` | nachsehen, ob die Laufkette lebt, und sie notfalls anwerfen — nur in GitHub Actions |

`--log DEBUG` und `--version` gibt es zu jedem Befehl.

### In Telegram

| Nachricht an den Bot | Antwort |
|---|---|
| `/today` oder `/heute` | der heutige Stundenplan: Zeiten, Fächer, Räume, Ausfälle und Änderungen markiert |
| `/tomorrow` oder `/morgen` | dasselbe für morgen. Steht morgen nichts im Plan (Wochenende, Brückentag), kommt der nächste Schultag der kommenden Woche — mit Hinweis |
| `/week` oder `/woche` | die Woche, jeder Tag zum Aufklappen; Tage mit Ausfall oder Änderung sind schon offen. Am Wochenende die kommende Woche, `/week 12.10.` eine bestimmte |
| `/day freitag` oder `/tag 14.10.` | ein bestimmter Tag. Wochentage (`mo`, `Freitag`) gelten ab heute, ein Datum ohne Jahr ist das nächstgelegene; auch `übermorgen` |
| `/status` | ob der Bot lebt: letzte und nächste Abfrage bei WebUntis, Laufzeit, Nachfolger, Abendvorschau, Verschlüsselung |
| jeder andere `/`-Befehl | kurze Hilfe — und die Tastatur |

Unter jeder Tages- und Wochenübersicht blättern **Knöpfe** weiter (‹ Vortag ·
Woche · Folgetag ›); sie ändern die Nachricht, statt den Chat zu füllen. Die
**Tastatur** mit *Heute · Morgen · Woche · Status* erscheint mit der Antwort
auf `/start` oder `/status` und bleibt dann stehen.

Alle Befehle stehen nach dem ersten Lauf auch im Befehlsmenü von Telegram. Der
Bot antwortet nur in den Chats aus `TELEGRAM_CHAT_ID`, Knöpfe eingeschlossen —
finden und anschreiben kann ihn jeder, deinen Stundenplan abfragen nicht. Wie
schnell die Antwort kommt, steht unter [Wie es läuft](#wie-es-läuft).

## Einstellungen

Alles kommt aus Umgebungsvariablen — im Code steht nichts Persönliches. Lokal
aus einer `.env`, auf GitHub aus den Actions-Secrets. Vorhandene
Umgebungsvariablen gewinnen, eine mitgelieferte `.env` überschreibt die
Secrets also nie.

| Variable | | Bedeutung |
|---|---|---|
| `TELEGRAM_BOT_TOKEN` | Pflicht | vom `@BotFather`, enthält immer einen Doppelpunkt |
| `TELEGRAM_CHAT_ID` | Pflicht | eine ID oder mehrere, kommagetrennt; Gruppen-IDs sind negativ |
| `WEBUNTIS_SERVER` | Pflicht | z. B. `ajax.webuntis.com`, ohne `https://` und ohne Schrägstrich |
| `WEBUNTIS_SCHOOL` | Pflicht | Schulkürzel aus der WebUntis-URL |
| `WEBUNTIS_USERNAME` | Pflicht | |
| `WEBUNTIS_PASSWORD` | Pflicht | |
| `WEBUNTIS_KLASSE` | optional | **Rückfall**, kein Umschalter — siehe unten |
| `LOOKAHEAD_DAYS` | optional | Vorausschau in Tagen, Standard 7, begrenzt auf 1–30 |
| `TIMEZONE` | optional | Standard `Europe/Berlin` |
| `LOG_LEVEL` | optional | Standard `INFO`; `DEBUG` zeigt auch, was die `webuntis`-Bibliothek treibt. `--log` auf der Kommandozeile gewinnt |
| `UNTISBOT_PING_URL` | optional | Adresse für das [Lebenszeichen](#drittens-freiwillig-ein-aufpasser-außerhalb-von-github), nur `https://`. Ein Tippfehler schaltet nur das Lebenszeichen ab, nie den Bot |
| `UNTISBOT_ABENDVORSCHAU` | optional | Uhrzeit der Abendvorschau, Standard `18:00`; `aus` schaltet sie ab. Ein Tippfehler schaltet nur die Vorschau ab |
| `UNTISBOT_ABENDVORSCHAU_NUR_AENDERUNGEN` | optional | `ja`: die Vorschau nur, wenn am nächsten Tag (sonntags: in der Woche) etwas ausfällt oder geändert ist |
| `UNTISBOT_FERIENPAUSE` | optional | `aus`: auch in den Ferien im normalen Takt fragen |
| `UNTISBOT_STATE_KEY` | optional | Schlüssel für `state.json`. Ohne Angabe der Bot-Token, `aus` speichert unverschlüsselt — siehe [Datenschutz](#datenschutz-statejson-und-das-lauf-log) |

`WEBUNTIS_KLASSE` greift **nur**, wenn der persönliche Stundenplan gar nicht
abrufbar ist. Liefert `my_timetable` Stunden, gewinnt der immer. Wer den
Klassenplan verschicken will statt des eigenen, braucht dafür eine
Code-Änderung.

## Lokal ausführen

Praktisch zum Prüfen, ohne auf einen Actions-Lauf zu warten:

```bash
git clone <dein-repo>
cd untisnotification
pip install -r requirements.txt
```

Dann eine Datei `.env` anlegen. Sie steht in `.gitignore` und landet nie im
Repo:

```dotenv
TELEGRAM_BOT_TOKEN=123456789:AAH-xxxxxxxxxxxxxxxxxxxxx
TELEGRAM_CHAT_ID=987654321
WEBUNTIS_SERVER=ajax.webuntis.com
WEBUNTIS_SCHOOL=ks-musterstadt
WEBUNTIS_USERNAME=max.mustermann
WEBUNTIS_PASSWORD=

# Optional, hier mit den Standardwerten:
#WEBUNTIS_KLASSE=
#LOOKAHEAD_DAYS=7
#TIMEZONE=Europe/Berlin
#LOG_LEVEL=INFO
#UNTISBOT_PING_URL=
#UNTISBOT_ABENDVORSCHAU=18:00
#UNTISBOT_ABENDVORSCHAU_NUR_AENDERUNGEN=nein
#UNTISBOT_FERIENPAUSE=ja
#UNTISBOT_STATE_KEY=
```

```bash
python bot.py selftest          # jeden Zugang einzeln prüfen
python bot.py show              # Stundenplan im Klartext
python bot.py check --dry-run   # prüfen, ohne zu senden oder zu speichern
```

> Nimm lokal `check --dry-run`, nicht `check`. In einem geklonten Repo findet
> der Bot ein `.git`-Verzeichnis und sichert seinen Zustand wie in der Cloud —
> er würde also `state.json` committen und pushen. `selftest`, `show` und
> `--dry-run` fassen den Zustand nicht an.

## Wie es läuft

Zwei Dinge stehen dem Dauerbetrieb im Weg:

1. **GitHubs Zeitplaner hält seinen eigenen Plan nicht ein.** Gemessen kamen an
   einem Werktag rund **10 von 48** geplanten Auslösungen tatsächlich zustande.
2. **Ein Actions-Job darf höchstens 6 Stunden laufen.** Ein echter
   Dauerprozess ist also gar nicht möglich.

Die Lösung ist eine Kette statt eines Dauerlaufs. Jeder Lauf überwacht 5,5
Stunden und **meldet nach 20 Minuten seinen Nachfolger selbst an**. Der reiht
sich über die `concurrency`-Gruppe als wartender Lauf ein und übernimmt im
selben Moment, in dem der laufende endet — egal wie: planmäßig, mit einem
Fehler oder weil GitHub den Rechner darunter verliert. Ein bereits wartender
Lauf wird dabei vom neueren ersetzt — es läuft also immer genau einer, und
höchstens einer wartet.

```
Lauf A  ├─ 20 min ─┬────────── 5,5 h ──────────┤
                   ↓ A meldet B an, B wartet
Lauf B             └┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄├─ 20 min ─┬────────── …
                                                          ↓ B meldet C an
```

Bis Version 2.8 hing die Kette allein am Zeitplaner: Er musste während der 5,5
Stunden wenigstens einmal auslösen, damit ein Nachfolger wartete. Am 05.10. tat
er das über die gesamte Laufzeit eines Laufs kein einziges Mal — der Lauf
endete, niemand wartete, die Kette stand. Seither ist der Zeitplaner nur noch
Rückfallebene: Er startet die Kette in einem frischen Repo und füllt den
Warteplatz, falls eine Anmeldung einmal scheitert.

In 2.9 kam die Anmeldung noch als letzter Schritt eines Laufs — und fiel genau
dann aus, wenn ein Lauf nie bis dorthin kam. Seit 2.10 geschieht sie mitten im
Lauf, und scheitert sie (etwa weil die GitHub-API kurz hakt), versucht es jeder
weitere Durchlauf erneut, über fünf Stunden hinweg.

Angemeldet wird erst nach **20 Minuten**. Sonst könnte ein Fehler, der jeden
Lauf sofort beendet, eine Schleife im Minutentakt erzeugen — jede Runde mit
WebUntis-Anmeldung und Störmeldung. Ein Lauf, der gerade in einer Störung
steckt, meldet seinen Nachfolger trotzdem an: Der soll weiterprobieren. Bis
2.13 wartete er stattdessen auf einen gelungenen Durchlauf — am 21.12. kam
keiner, und die Kette stand.

Den Takt innerhalb eines Laufs macht der Bot selbst — und zwar nach Tageszeit:
alle 5 Minuten werktags zwischen 6 und 19 Uhr, sonst alle 30 Minuten. Nachts im
Fünfminutentakt zu fragen wäre sinnlose Last: Jede Abfrage ist eine
vollständige WebUntis-Anmeldung. Verpasst wird dabei nichts — was um 2 Uhr
nachts eingetragen wird, steht spätestens eine halbe Stunde später im Chat.

In den Ferien setzt der Bot aus: Nur der erste Durchlauf jedes Laufs fragt
WebUntis, also etwa alle fünf Stunden. Die Ferien kennt er aus WebUntis; gibt
eine Schule die Liste nicht heraus, gilt eine Woche ganz ohne Stunden als
Ferien. Der Lauf selbst bleibt so lang wie immer, denn an ihm hängen Kette,
Lebenszeichen und Befehle.

Die Pausen zwischen zwei Prüfungen verschläft der Bot nicht: Er hält eine
Anfrage an Telegram offen (Long-Polling) und beantwortet Befehle und Knöpfe,
sobald sie eintreffen — nach Sekunden. Nur während einer laufenden Prüfung
oder einer Übergabe zwischen zwei Läufen dauert es einen Moment länger. Steht die Kette,
bleibt der Befehl liegen; nach 15 Minuten verfällt er, damit nicht am nächsten
Morgen die Antwort auf eine Frage vom Vorabend kommt.

In der Lauf-Liste tauchen regelmäßig **abgebrochene** Einträge auf. Das ist kein
Fehler, sondern genau der Mechanismus: wartende Läufe, die von einem neueren
wartenden ersetzt wurden.

Sein Gedächtnis ist `state.json` im Repo — der Bot committet sie nach jedem
Durchlauf selbst. Unveränderte Zustände werden nicht neu geschrieben, sonst
entstünden hunderte Commits pro Tag. Dort steht auch, ob die Abendvorschau
schon raus ist: Übergibt ein Lauf um 18:02 an seinen Nachfolger, schickt der
sie kein zweites Mal.

## Wenn etwas schiefgeht

Der Bot meldet sich von selbst — zweistufig, weil ein Job, der nie startet,
sich auch nicht beschweren kann.

**WebUntis ist nicht zu erreichen** → der Bot probiert weiter und meldet sich
**einmal**: nach sechs Fehlschlägen in Folge (tagsüber knapp eine Stunde,
nachts drei) kommt „Stundenplan gerade nicht abrufbar", und sobald es wieder
geht, eine Entwarnung. Auch wenn die Störung die Übergabe an den nächsten
Lauf überdauert, kommt nichts doppelt — die Notiz steht in `state.json`.
Nach jedem Fehlschlag wird der Takt verdoppelt (gedeckelt bei 15 Minuten).
Bricht die Verbindung schon beim Anmelden ab, klopft der Bot alle zwei
Sekunden neu an, höchstens eine Minute lang. Das ist kein Randfall: Seit dem
21.12.2026 verwirft der WebUntis-Server von GitHub aus meist die ersten
Verbindungen, gemessen bis zu zwölf in Folge; danach hält sie.

Bis 2.13 gab ein Lauf nach sechs Fehlschlägen auf. Am 21.12. war WebUntis von
GitHub aus zwei Stunden nicht zu erreichen — von anderswo aus schon —, der
Lauf gab auf, ohne Nachfolger, und die Kette stand, bis der Zeitplaner
einsprang.

**Ein Lauf scheitert** → der Workflow schickt eine Telegram-Meldung mit Link
zum fehlgeschlagenen Lauf. Das greift bei dem, was ein Mensch beheben muss
(abgelehnte Zugangsdaten, gesperrter Bot), bei einer übersehenen Ausnahme
außerhalb der Prüfschleife und beim Timeout.

**Es läuft gar nichts mehr** → der Wachhund (`watchdog.yml`) sieht nach, ob
gerade ein Lauf **läuft oder wartet** — geplant zweimal pro Stunde, tatsächlich
so oft, wie GitHubs Zeitplaner ihn lässt. Steht die Kette, wirft er
sie **selbst wieder an** und meldet, seit wann sie stand — du musst nichts tun.
Ist der letzte Lauf gescheitert, wartet er damit zwei Stunden: Die Störmeldung
dazu ist schon raus, und bei einem Dauerfehler (Passwort geändert) brächte jeder
sofortige Neustart nur die nächste Meldung.

Bis 2.8 fragte der Wachhund alle vier Stunden, wann der letzte **geplante** Lauf
**begonnen** hatte. Gemessen kam er im Median nur alle 6,4 Stunden dran, seine
Meldung zählte ab dem Auslösen statt ab dem Ende („482 Minuten", als die Kette
seit gut anderthalb Stunden stand), und anwerfen musste ein Mensch.

Von Hand anwerfen geht weiterhin: *Actions → „Stundenplan pruefen" → Run
workflow*, **modus** auf `watch` lassen und **minuten** nicht anfassen. Nötig ist
das nur noch, wenn auch der Neustart durch den Wachhund scheitert — dann sagt
seine Meldung genau das.

Zwei Grenzen haben Störmeldung und Wachhund:

* **Ist Telegram selbst kaputt**, kann der Bot sich nicht über Telegram
  melden. Dann bleibt GitHubs eigene Fehlermail an den Repo-Besitzer.
* **Löst GitHub gar nichts mehr aus**, schweigt auch der Wachhund — er hängt
  an derselben Cron-Mechanik. Er fängt den häufigeren Fall ab: Die Kette
  reißt, während der Rest von GitHub weiterläuft.

### Drittens, freiwillig: ein Aufpasser außerhalb von GitHub

Beide Grenzen schließt das **Lebenszeichen**. Nach jedem gelungenen Durchlauf
schickt der Bot ein Signal an eine Adresse deiner Wahl. Bleibt es aus, schlägt
der Dienst dahinter Alarm — per Mail oder Telegram, ganz unabhängig von GitHub.
Er merkt also auch, wenn dort gar nichts mehr läuft.

Einrichten mit [healthchecks.io](https://healthchecks.io) (kostenlos):

1. Konto anlegen, **Add Check**, *Period* `30 minutes`, *Grace Time* `1 hour`.
   Nachts prüft der Bot alle 30 Minuten; Alarm kommt, wenn anderthalb Stunden
   lang kein gelungener Durchlauf gemeldet wurde. Eine kurze WebUntis-Wartung
   löst so keinen aus.
2. Unter *Integrations* E-Mail oder Telegram verbinden. E-Mail ist die
   robustere Wahl: Sie meldet auch dann, wenn Telegram selbst ausfällt.
3. Die *Ping URL* (`https://hc-ping.com/…`) als Secret `UNTISBOT_PING_URL`
   eintragen.
4. *Run workflow* mit **modus** `selftest`. Der schickt ein Signal und sagt, ob
   es ankam.

Die Adresse ist ein Geheimnis — wer sie kennt, kann Signale fälschen. Darum
steht sie in keinem Log. Ohne das Secret bleibt das Lebenszeichen einfach aus,
und ein Fehler beim Senden stört die Überwachung nie.

Abgebrochene Läufe lösen **keine** Meldung aus. „Cancelled" ist kein
„failure", und die Laufkette bricht ständig wartende Läufe ab — jeder davon
würde sonst eine Meldung auslösen.

### Wenn etwas klemmt

| Meldung | Ursache |
|---|---|
| `TELEGRAM_BOT_TOKEN hat ein unerwartetes Format` | im Token fehlt der Doppelpunkt — vermutlich unvollständig kopiert |
| `chat not found` | `/start` an den Bot fehlt, oder die Chat-ID stimmt nicht |
| `Der Bot darf diesem Chat nicht schreiben` | blockiert oder aus der Gruppe entfernt |
| `Anmeldung abgelehnt` | Benutzername, Passwort oder Schulkürzel falsch |
| `Kein Schuljahr deckt … ab` | Ferien, oder das neue Schuljahr ist in WebUntis noch nicht angelegt. Kein Fehler, der Bot wartet es aus. |
| Es kommt gar nichts | Erst nach dem *ersten* Lauf kann verglichen werden — der merkt sich nur den Stand. Ansonsten: Gibt es gerade überhaupt Änderungen? |
| Läufe starten nicht | Actions im Repo aktiviert? Nach 60 Tagen ohne Commit schaltet GitHub geplante Workflows ab. |

## Datenschutz: `state.json` und das Lauf-Log

Das Repo muss public sein (siehe [Repo anlegen](#3-repo-anlegen)), und damit
ist alles darin für jeden lesbar — auch die Lauf-Logs unter *Actions*.

**`state.json` ist verschlüsselt.** Darin steht der Stundenplan einer Woche:
Fächer, Räume, Zeiten, Kursgruppen — und in den Kursgruppen auch die
Lehrerkürzel (`…_3WGI13_1_Ab`), selbst wenn das Feld `teachers` leer bleibt.
Seit 2.13.0 steht davon nichts mehr lesbar im Repo, nur ein Block mit Schema
und Zeitstempel davor:

```json
{"schema": 2, "saved_at": "2026-10-06T18:05:12+02:00",
 "verschluesselt": "gAAAAABo…"}
```

Der Schlüssel ist der Bot-Token: lang, zufällig, ohnehin geheim — wer ihn
kennt, steuert den Bot sowieso. Ein eigener geht mit dem Secret
`UNTISBOT_STATE_KEY`, `aus` schaltet die Verschlüsselung ab. Nicht aus dem
WebUntis-Passwort, mit Absicht: Dann taugte die öffentliche Datei zum Raten
genau dieses Passworts.

Zwei Dinge, die man wissen sollte:

* **Die Historie bleibt, wie sie war.** Alle Commits vor 2.13.0 enthalten den
  Plan im Klartext. Der Bot schreibt die Geschichte eines Repos nicht um;
  wer das will, braucht einen Eingriff in die Historie und ein force-push.
* **Ein neuer Bot-Token heißt ein neuer Schlüssel.** Der alte Zustand lässt
  sich dann nicht mehr öffnen. Das ist harmlos: Der nächste Lauf merkt sich
  den Plan neu, wie beim allerersten Mal, und meldet dabei nichts.

**Im Lauf-Log stehen keine Chat-IDs und keine Namen.** GitHub schwärzt dort
nur den exakten Wert eines Secrets — bei `111,222` in `TELEGRAM_CHAT_ID` also
keine der beiden IDs, den Telegram-Namen ohnehin nicht. Der Bot nennt Chats
deshalb nur nach ihrer Position („Chat 2 von 2"), auch in `selftest`.

## Aufbau

Das Repo besteht aus 12 Dateien, und jede hat genau eine Aufgabe:

```
bot.py                                 der ganze Bot
tests/test_bot.py                      Tests, ohne Netz lauffähig
requirements.txt                       Abhängigkeiten
pyproject.toml                         Einstellungen für pytest und ruff
.gitignore                             hält .env und lokale Zustände draußen
state.json                             das Gedächtnis des Bots
README.md                              diese Datei
CHANGELOG.md                           was sich wann geändert hat
.github/workflows/check-timetable.yml  die Laufkette
.github/workflows/watchdog.yml         meldet, wenn gar nichts mehr läuft
.github/workflows/tests.yml            Linter, Tests und Workflow-Prüfung
.github/dependabot.yml                 meldet neue Versionen der Actions
```

Die drei Workflows sind bewusst drei Dateien. Sie sind keine Kapitel eines
Dokuments, sondern drei Systeme mit drei Auslösern, drei Rechten und drei
Bedeutungen von „rot":

* Der **Wachhund** fragt GitHub, ob gerade ein Lauf der Kette läuft oder
  wartet. Läge er in derselben Datei, wäre er selbst stets ein laufender Lauf
  — er sähe sich als Lebenszeichen und meldete „alles in Ordnung", während die
  Kette längst tot ist. Er braucht außerdem keinen Schreibzugriff aufs Repo,
  die Kette schon.
* Stünden die **Tests** in derselben Datei, hingen sie an der workflow-weiten
  `concurrency` der Kette. Schlimmer als die Wartezeit von bis zu 5,5
  Stunden: Ein Push-Lauf in dieser Gruppe ersetzte den wartenden Kettenlauf
  — jeder Push kostete ein ganzes Glied der Laufkette.

Der Bot selbst ist dagegen **eine** Datei. Auch das ist Absicht: Das Projekt
ist klein genug, und beim Einspielen über die GitHub-Weboberfläche ist eine
Datei ein Bruchteil der Arbeit von acht.

```
Modell       Lesson, Change          unveränderliche Datensätze
Rein         normalise, diff,        Funktionen ohne Seiteneffekte,
             compare, Entry, render  vollständig testbar ohne Netz
Randschicht  Untis, telegram,        alles I/O, dünn gehalten
             state, git
Ablauf       check_once, watch       setzt die Teile zusammen
```

Die Trennung ist der Grund, warum die Testsuite ohne Netz und ohne
Zugangsdaten auskommt. Fehler in Nebenfunktionen dürfen den Hauptpfad — den
Telegram-Versand — nie zum Absturz bringen; deshalb überall `try/except` mit
Logging statt Weiterreichen.

## Entwicklung

```bash
pip install -r requirements.txt

python -m pytest             # keine Netzverbindung nötig
ruff check .                 # Linter
pip install actionlint-py && actionlint   # prüft die Workflow-Dateien
```

Alles drei läuft bei jedem Push auf `main` und in jedem Pull Request auch in GitHub Actions
(`.github/workflows/tests.yml`). Die Einstellungen stehen in
`pyproject.toml`; dort ist auch begründet, welche Linter-Regeln bewusst
abgewählt sind und warum.

Bei sicherheitskritischer Logik gilt zusätzlich ein Mutationstest:
Guard-Klausel testweise entfernen, prüfen dass ein Test rot wird,
zurücksetzen. Jeder Test, an dem so eine Zusicherung hängt, trägt im
Docstring das Wort `SICHERHEITSNETZ` und die Mutation, die ihn rot machen
muss. Diese Tabelle listet **alle** — ein Test wacht darüber, dass sie
vollständig bleibt:

| Zusicherung | Wächter |
|---|---|
| nie dieselbe Änderung zweimal melden | `test_check_meldet_dieselbe_aenderung_nie_zweimal` |
| der gemeldete Stand landet auch im Repo, nicht nur auf der Platte | `test_check_sichert_zustand_auch_nach_dem_melden` |
| eine Teilzustellung gilt als Erfolg — Wiederholen erzeugt Dopplungen | `test_send_teilzustellung_gilt_als_erfolg` |
| ein git-Fehler kippt nie einen Lauf, in dem schon gesendet wurde | `test_commit_state_wirft_nie` |
| keine Massenmeldung bei Datenproblemen | `test_unplausibel_wenn_grosser_teil_weg` |
| „findet doch statt“ nennt auch den neuen Raum und die Vertretung | `test_compare_ausfall_zurueckgenommen_nennt_raum_und_vertretung` |
| auch an einer abgesagten Stunde ändert sich noch etwas | `test_compare_bleibt_abgesagt_meldet_geaenderte_info` |
| unveränderter Zustand wird nicht neu geschrieben (Commit-Flut) | `test_save_state_schreibt_unveraenderten_zustand_nicht_neu` |
| eine Testnachricht ändert nichts am Zustand | `test_testmessage_ruehrt_den_zustand_nicht_an` |
| eine Störmeldung ändert nichts am Zustand | `test_alert_ruehrt_den_zustand_nicht_an` |
| der Telegram-Token steht in keiner Fehlermeldung | `test_telegram_call_leakt_den_token_nicht` |
| der WebUntis-Benutzername steht in keiner Diagnoseausgabe | `test_selftest_zeigt_den_benutzernamen_nicht_im_klartext` |
| ein kaputtes Datum tötet nicht jeden weiteren Lauf | `test_from_json_weist_kaputtes_datum_ab` |
| WebUntis-Aufrufe hängen nicht unbegrenzt | `test_enforce_network_timeout_setzt_grenze` |
| Parallelkurse verschmelzen nicht zu einer falschen Meldung | `test_entry_trennt_parallelkurse_desselben_fachs` |
| `split()` zerreißt die HTML-Auszeichnung nicht | `test_split_zerreisst_die_auszeichnung_nicht` |
| eine Störung beendet den Lauf nicht — er probiert bis zu seinem Ende weiter | `test_watch_gibt_bei_einer_stoerung_nicht_auf` |
| jeder `run`-Block der Workflows ist gültige Shell | `test_workflow_shell_ist_syntaktisch_gueltig` |
| eine abgerissene Laufkette wird erkannt und neu angeworfen | `test_wachhund_erkennt_den_vorfall_vom_05_10` |
| eine eben beendete Testnachricht ist kein Lebenszeichen der Kette | `test_wachhund_testnachricht_ist_kein_lebenszeichen` |
| ein Dauerfehler löst keine Meldungsflut aus | `test_wachhund_wartet_nach_fehlschlag` |
| ein zu kurzer Lauf meldet keinen Nachfolger an (keine Sturmschleife) | `test_watch_meldet_nachfolger_erst_nach_mindestlaufzeit` |
| auch ein Lauf in einer Störung meldet seinen Nachfolger an — die Kette reißt nicht ab | `test_watch_haelt_die_kette_auch_in_einer_stoerung` |
| eine Störung wird einmal gemeldet, auch über die Übergabe an den Nachfolger hinweg | `test_stoerung_wird_auch_ueber_die_uebergabe_nur_einmal_gemeldet` |
| beim Anmelden wird geduldig angeklopft, nicht nach drei Versuchen aufgegeben | `test_anmeldung_klopft_geduldig_an` |
| die Ferienpause hält Kette und Lebenszeichen am Leben | `test_watch_haelt_in_den_ferien_die_kette_am_leben` |
| am letzten Ferientag wacht der Bot von selbst auf | `test_watch_wacht_am_letzten_ferientag_von_selbst_auf` |
| eine scheiternde Störungsmeldung stört die Überwachung nie | `test_stoerungsmelder_stoert_die_ueberwachung_nie` |
| eine gescheiterte Anmeldung stört die Überwachung nicht | `test_watch_anmeldefehler_stoert_die_ueberwachung_nicht` |
| ohne GitHub-Zugang wird trotzdem überwacht, nur ohne Nachfolger | `test_main_watch_kette_ohne_github_zugang_ueberwacht_trotzdem` |
| nur die Überwachung meldet einen Nachfolger an, keine Testnachricht | `test_nur_die_ueberwachung_meldet_einen_nachfolger_an` |
| ein Lebenszeichen gibt es nur nach einem gelungenen Durchlauf | `test_watch_sendet_lebenszeichen_nur_nach_gelungenem_durchlauf` |
| ein kaputtes Lebenszeichen beendet nie die Überwachung | `test_watch_ueberlebt_ein_kaputtes_lebenszeichen` |
| die Lebenszeichen-Adresse steht in keinem Log | `test_lebenszeichen_verraet_die_adresse_nicht` |
| kein Geheimnis in der Darstellung der Konfiguration | `test_config_darstellung_verraet_keine_geheimnisse` |
| `/today` beantwortet nur die eingetragenen Chats | `test_befehle_aus_nur_aus_eingetragenen_chats` |
| das Postfach verschiebt den Prüftakt nicht | `test_postfach_haelt_die_wartezeit_ein` |
| ein klemmendes Postfach stört die Überwachung nie | `test_postfach_stoert_die_ueberwachung_nie` |
| keine Chat-ID und kein Name im öffentlichen Lauf-Log (`selftest`) | `test_selftest_verraet_keine_chats` |
| keine Chat-ID im Log, wenn ein Versand scheitert | `test_send_log_verraet_keine_chat_id` |
| verschlüsselt steht in `state.json` nichts vom Stundenplan | `test_save_state_verschluesselt_verraet_nichts` |
| verschlüsselt wird Unverändertes trotzdem nicht neu geschrieben (Commit-Flut) | `test_save_state_verschluesselt_schreibt_unveraendertes_nicht_neu` |
| ein neuer Schlüssel legt den Bot nicht lahm und meldet nichts doppelt | `test_check_mit_neuem_schluessel_meldet_nichts_und_laeuft_weiter` |
| die Abendvorschau kommt nach der Übergabe an den Nachfolger nicht doppelt | `test_abendvorschau_kommt_nach_der_uebergabe_nicht_doppelt` |
| eine scheiternde Abendvorschau stört die Überwachung nie | `test_abendvorschau_stoert_die_ueberwachung_nie` |

Der `run`-Block-Wächter ist aus Schaden entstanden: In 2.3.0 rutschte beim Einfügen des
Meldeschritts das schließende `fi` des Überwachungsschritts in den neuen
Schritt. Jeder Lauf wäre vor der ersten Zeile gescheitert — und die
Störmeldung am selben Fehler mit. Die damalige Abnahme prüfte nur, dass das
YAML parst und der Schritt existiert, nicht dass das Skript darin läuft.

Kommentare erklären das **Warum**, nicht das Was. Eine Zeile, die nur
wiederholt was ohnehin dasteht, kann weg.

## Bekannte Eigenheiten

* Manche Felder bleiben strukturell leer. Viele Schulen geben
  Schüler-Accounts keine Lehrerdaten heraus — dann ist eine Vertretung oft nur
  als „als Änderung markiert" sichtbar. Das ist kein Fehler.
* GitHub schaltet geplante Workflows ab, wenn 60 Tage lang kein Commit im Repo
  passiert. Da der Bot selbst committet, erledigt sich das im Schuljahr von
  allein — nach langen Ferien einmal „Enable workflow" klicken.
* **Anhalten** heißt: den Workflow „Stundenplan pruefen" deaktivieren
  (*Actions → Stundenplan pruefen → „…" → Disable workflow*). Das respektiert
  der Wachhund. Einen Lauf nur abzubrechen genügt nicht: Sein wartender
  Nachfolger übernimmt sofort, und sonst wirft der Wachhund die Kette wieder an.
* Befehle und Knöpfe brauchen getUpdates — das geht nicht, solange am Bot ein
  **Webhook** eingetragen ist. Wer den Bot zusätzlich anderswo nutzt, merkt das
  an einer Warnung „Postfach" im Lauf-Log; die Änderungsmeldungen laufen
  unberührt weiter.
* Die zuklappbaren Tage der Wochenübersicht zeigt nur eine halbwegs aktuelle
  Telegram-App. Ältere zeigen dieselben Zeilen eingerückt, aber offen.

## Nutzungsrechte

Copyright © 2026 77crj2ksb8-maker. Alle Rechte vorbehalten.

> Trage hier deinen bürgerlichen Namen oder Firmennamen ein, wenn du dich
> rechtlich darauf berufen willst. Ein Pseudonym genügt für eine
> Urheberrechtsbehauptung meist, macht die Durchsetzung aber schwerer.

**Einsehbar, nicht frei.** Dieses Repository ist öffentlich lesbar. Das ist
eine technische Notwendigkeit, keine Freigabe: GitHub Actions ist nur für
öffentliche Repositories unbegrenzt kostenlos, und der Bot braucht diese
Laufzeit. Öffentlich sichtbar heißt **nicht** quelloffen.

Ohne ausdrückliche schriftliche Erlaubnis des Rechteinhabers ist nicht
gestattet:

* den Quelltext zu kopieren, zu verändern oder weiterzugeben
* ihn ganz oder in Teilen in eigene Projekte zu übernehmen
* eine eigene Instanz des Bots zu betreiben
* ihn kommerziell zu verwerten

Erlaubt ist das Lesen des Quelltextes. Wer den Bot nutzen möchte, fragt den
Rechteinhaber. Eine Erlaubnis kann formlos erteilt werden und gilt dann nur
für die Person, der sie erteilt wurde.

**Fremde Bestandteile.** Die verwendeten Bibliotheken stehen unter ihren
eigenen Lizenzen und sind von dieser Einschränkung nicht berührt: `requests`
(Apache 2.0), `webuntis` (BSD 3-Clause, inoffiziell, nicht von der Untis
GmbH), `pytest` (MIT), `ruff` (MIT), `PyYAML` (MIT).

„WebUntis" und „Untis" sind Marken der Untis GmbH. Dieses Projekt steht in
keiner Verbindung zu ihr und wird von ihr weder unterstützt noch geprüft.

**Keine Gewähr.** Die Software wird bereitgestellt „wie sie ist", ohne
Gewährleistung jeder Art. Der Rechteinhaber haftet nicht für Schäden, die aus
ihrer Nutzung entstehen — insbesondere nicht dafür, dass eine
Stundenplanänderung nicht, verspätet oder falsch gemeldet wird. Verbindlich
ist immer der Stundenplan in WebUntis selbst; der Bot ist eine Bequemlichkeit,
keine Garantie.
