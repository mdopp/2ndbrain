#!/usr/bin/env python3
"""kalender_pruefen.py - die Kalender-Adresse Schritt fuer Schritt pruefen, mit Ursache und Ausweg.

"Der Kalender kann nicht abgerufen werden" sagt nicht, woran es liegt - und die Adresse selbst zeigt
2ndBrain nie an (sie wirkt wie ein Schluessel). Diese Pruefung sagt, was man wissen muss, ohne sie
preiszugeben:

  adresse     woher sie kommt (Schluesselbund, Datei), ihre Form: Art, Rechner, Laenge, ein Fingerabdruck
              zum Vergleichen zwischen Geraeten - und was an der Form schon verdaechtig ist
  abruf       antwortet der Rechner? Status, Dauer; bei einem Fehler die Art (abgelehnt, nicht gefunden,
              Zertifikat, Proxy, Name nicht aufloesbar, Zeitlimit) mit dem Ausweg dazu
  inhalt      ist es ein Kalender (BEGIN:VCALENDAR) oder eine Webseite (Anmeldung, der HTML-Link)?
  termine     wie viele Termine, wie viele in den naechsten 30 Tagen, ob nur "Gebucht" veroeffentlicht ist

Je Schritt {schritt, titel, ok, detail, ausweg} - dieselbe Form wie `modell --diagnose`. Wirft nie.

    2ndbrain kalender-pruefen [--json]            die eingetragene Adresse
    2ndbrain kalender-pruefen --stdin [--json]    eine Adresse von stdin pruefen, ohne sie zu speichern
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import ssl
import sys
import time
from datetime import date, timedelta
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen

sys.path.insert(0, str(Path(__file__).resolve().parent))

import vault_paths as vp

ZEITLIMIT_S = 20
AGENT = "2ndbrain-engine"
SCHRITTE = (("adresse", "Adresse"), ("abruf", "Abruf"), ("inhalt", "Inhalt"), ("termine", "Termine"))
NEU_EINTRAGEN = "Einstellungen → 2ndBrain → Kalender → „Neue Adresse“"
# Titel, die ein nur mit "Verfuegbarkeit" veroeffentlichter Kalender statt der echten liefert
_NUR_FREI_GEBUCHT = {"busy", "gebucht", "beschäftigt", "beschaeftigt", "tentative", "mit vorbehalt", "free", "frei",
                     "out of office", "abwesend", "working elsewhere", "an anderem ort tätig"}

# (art, ursache, ausweg) - die Art entscheidet der Code aus der Ausnahme, nie aus der Adresse
ARTEN = {
    "abgelehnt": ("Der Kalender-Server lehnt die Adresse ab (401/403): die Veröffentlichung wurde zurückgezogen "
                  "oder die Adresse ist nicht mehr gültig.",
                  "Den Kalender neu veröffentlichen (Outlook im Web: Einstellungen → Kalender → Freigegebene "
                  f"Kalender → Kalender veröffentlichen) und den ICS-Link eintragen: {NEU_EINTRAGEN}."),
    "weg": ("Unter dieser Adresse gibt es keinen Kalender (404/410): nach einem neuen Veröffentlichen gilt eine "
            "neue Adresse, die alte ist tot – oder beim Einfügen ging ein Stück verloren.",
            f"Den ICS-Link frisch kopieren (ganz, ohne Umbruch) und eintragen: {NEU_EINTRAGEN}."),
    "server": ("Der Kalender-Server hat selbst einen Fehler gemeldet (5xx) oder bremst (429).",
               "Nichts zu tun – der nächste Lauf versucht es wieder. Hält es Stunden an, den Kalender im Browser prüfen."),
    "zertifikat": ("Die verschlüsselte Verbindung kam nicht zustande: das Zertifikat der Gegenseite wurde auf keinem "
                   "Prüf-Weg anerkannt – auch nicht von der Prüfung des Betriebssystems, die der Browser nutzt.",
                   "Die Adresse im Browser dieses Rechners öffnen: Warnt auch er, liegt es am Server oder an der "
                   "Adresse. Lädt er den Kalender ohne Warnung, die Zeile „Versucht – …“ weitergeben; bis dahin "
                   "den Kalender als .ics-Datei eintragen, die ein anderes Programm aktuell hält."),
    "proxy": ("Ein Proxy verlangt eine Anmeldung (407) oder lässt die Verbindung nicht durch.",
              "Den Proxy für Python eintragen (Umgebungsvariable HTTPS_PROXY) oder außerhalb des Firmennetzes prüfen."),
    "name": ("Der Rechnername in der Adresse lässt sich nicht auflösen: keine Verbindung ins Netz, DNS gesperrt – "
             "oder ein Tippfehler im Namen.",
             f"Netz prüfen (unterwegs VPN?). Stimmt der Rechner oben nicht, die Adresse neu eintragen: {NEU_EINTRAGEN}."),
    "zeit": (f"Keine Antwort innerhalb von {ZEITLIMIT_S} Sekunden.",
             "Netz prüfen; ein sehr großer Kalender oder ein langsamer Server braucht manchmal länger – der nächste "
             "Lauf versucht es wieder."),
    "verbindung": ("Die Verbindung wurde abgelehnt oder abgebrochen (Firewall, Proxy, Server nicht erreichbar).",
                   "Netz prüfen (unterwegs VPN?); im Firmennetz kann ein Proxy nötig sein (HTTPS_PROXY)."),
    "datei": ("Die Kalender-Datei gibt es auf diesem Rechner nicht (oder sie ist nicht lesbar).",
              f"Den Pfad prüfen – er gilt je Gerät – und neu eintragen: {NEU_EINTRAGEN}."),
    "unbekannt": ("Der Abruf ist gescheitert.", "Die Meldung unten weitergeben."),
}


def ohne_adresse(text: str) -> str:
    """Die Adresse ist ein Zugangsschluessel - sie steht in keiner Meldung."""
    return re.sub(r"(https?|webcal)://[^\s'\"<>]+", "<Adresse>", str(text))


def einordnen(e: BaseException) -> dict:
    """Eine Ausnahme des Abrufs: {art, ursache, ausweg, meldung} - die Meldung ohne Adresse."""
    grund = getattr(e, "reason", None)
    text = f"{type(e).__name__}: {ohne_adresse(e)}"
    if isinstance(e, HTTPError):
        art = ("abgelehnt" if e.code in (401, 403) else "weg" if e.code in (404, 410) else "proxy" if e.code == 407
               else "server" if e.code >= 500 or e.code == 429 else "unbekannt")
        text = f"HTTP {e.code} {ohne_adresse(e.reason)}"
    elif isinstance(e, ssl.SSLError) or isinstance(grund, ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(e):
        art = "zertifikat"
    elif isinstance(e, socket.gaierror) or isinstance(grund, socket.gaierror) or "getaddrinfo" in str(e):
        art = "name"
    elif isinstance(e, (TimeoutError, socket.timeout)) or isinstance(grund, (TimeoutError, socket.timeout)) or "timed out" in str(e):
        art = "zeit"
    elif isinstance(e, (FileNotFoundError, PermissionError, IsADirectoryError)):
        art = "datei"
        text = type(e).__name__
    elif "proxy" in str(e).lower() or "tunnel connection failed" in str(e).lower():
        art = "proxy"
    elif isinstance(e, (URLError, ConnectionError, OSError)):
        art = "verbindung"
    else:
        art = "unbekannt"
    ursache, ausweg = ARTEN[art]
    return {"art": art, "ursache": ursache, "ausweg": ausweg, "meldung": text}


def zertifikate() -> list[tuple[str, ssl.SSLContext]]:
    """Die Pruef-Wege fuer https, der Reihe nach - der erste, der das Zertifikat anerkennt, gilt. Geprueft
    wird immer; abgeschaltet wird die Pruefung nie.

      1. die Pruefung des Betriebssystems (truststore, sonst das von pip mitgebrachte): dieselbe, die der
         Browser nutzt. Sie kennt, was die Firma auf dem Rechner eingerichtet hat - auch das Zertifikat eines
         Schutzprogramms, das Verbindungen auf dem Geraet selbst aufbricht (das wirkt mit und ohne VPN) -, und
         laedt Stammzertifikate nach, die Windows erst bei Bedarf holt.
      2. Pythons eigene Pruefung mit den Zertifikaten des Systems und der mitgelieferten Liste (certifi).
      3. wie 2, ohne die seit Python 3.13 strengere Formpruefung - an ihr scheitern manche Firmen-Zertifikate,
         obwohl die Kette stimmt.
    """
    import importlib
    wege: list[tuple[str, ssl.SSLContext]] = []
    for modul in ("truststore", "pip._vendor.truststore"):
        try:
            wege.append(("Prüfung des Betriebssystems", importlib.import_module(modul).SSLContext(ssl.PROTOCOL_TLS_CLIENT)))
            break
        except Exception:                            # noqa: BLE001 - dann ohne diesen Weg
            continue

    def eigene(streng: bool) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        for modul in ("certifi", "pip._vendor.certifi"):
            try:
                ctx.load_verify_locations(cafile=importlib.import_module(modul).where())
                break
            except Exception:                        # noqa: BLE001 - dann nur das System
                continue
        if not streng:
            ctx.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
        return ctx

    wege.append(("System + mitgelieferte Zertifikate", eigene(True)))
    if getattr(ssl, "VERIFY_X509_STRICT", 0) and wege[-1][1].verify_flags & ssl.VERIFY_X509_STRICT:
        wege.append(("ohne strenge Formprüfung", eigene(False)))
    return wege


def _zertifikat_fehler(e: BaseException) -> bool:
    return isinstance(e, ssl.SSLError) or isinstance(getattr(e, "reason", None), ssl.SSLError) or "CERTIFICATE_VERIFY_FAILED" in str(e)


def _oeffnen(anfrage: Request):
    """Der Reihe nach ueber die Pruef-Wege; nur ein Zertifikat-Fehler fuehrt zum naechsten. Scheitern alle,
    traegt die Ausnahme in `wege`, was jeder Weg gesagt hat."""
    gesagt: list[str] = []
    letzte: BaseException | None = None
    for name, ctx in zertifikate():
        try:
            r = urlopen(anfrage, timeout=ZEITLIMIT_S, context=ctx)
            r.pruefweg = name
            return r
        except Exception as e:                       # noqa: BLE001
            if not _zertifikat_fehler(e):
                raise
            grund = getattr(e, "reason", e)
            gesagt.append(f"{name}: {' '.join(ohne_adresse(getattr(grund, 'verify_message', None) or grund).split())[:220]}")
            letzte = e
    assert letzte is not None
    letzte.wege = gesagt
    raise letzte


def holen(url: str) -> tuple[str, dict]:
    """(Inhalt, {status, typ, bytes, sekunden}) - https/http, webcal (= https), file:// oder Pfad. Wirft."""
    url = url.strip()
    start = time.monotonic()
    if url.lower().startswith("webcal://"):
        url = "https://" + url[len("webcal://"):]
    if re.match(r"^https?://", url, re.I):
        with _oeffnen(Request(url, headers={"User-Agent": AGENT, "Accept": "text/calendar, */*"})) as r:
            roh = r.read()
            return roh.decode("utf-8", errors="replace"), {"status": r.status, "typ": str(r.headers.get("Content-Type") or ""),
                                                           "bytes": len(roh), "sekunden": round(time.monotonic() - start, 1),
                                                           "pruefweg": getattr(r, "pruefweg", "")}
    path = Path(url[7:] if url.lower().startswith("file://") else url).expanduser()
    if not path.is_absolute():
        path = vp.VAULT / path                                 # relativ zum Vault
    text = path.read_text(encoding="utf-8", errors="replace")
    return text, {"status": 0, "typ": "Datei", "bytes": len(text.encode("utf-8")), "sekunden": round(time.monotonic() - start, 1)}


def form(url: str) -> dict:
    """Was sich ueber die Adresse sagen laesst, ohne sie zu zeigen: Art, Rechner, Laenge, Fingerabdruck -
    und Auffaelligkeiten, die schon vor dem Abruf auf einen Fehler deuten."""
    import kalender
    roh = url
    url = url.strip()
    art = kalender.source_kind(url)
    teile = urlsplit(url) if art == "web" else None
    auffaellig = []
    if roh != url:
        auffaellig.append("Leerzeichen oder Zeilenumbruch am Rand (wird ignoriert)")
    if re.search(r"\s", url):
        auffaellig.append("Leerzeichen oder Umbruch mitten in der Adresse – beim Kopieren zerbrochen")
    if url[:1] in "\"'<" or url[-1:] in "\"'>":
        auffaellig.append("Anführungszeichen oder spitze Klammern um die Adresse")
    if teile is not None:
        pfad = teile.path.lower()
        if pfad.endswith((".html", ".htm")):
            auffaellig.append("endet auf .html – das ist der Link zum Ansehen im Browser, nicht der ICS-Link")
        elif not pfad.endswith(".ics") and "ical" not in url.lower() and "ics" not in url.lower():
            auffaellig.append("kein .ics in der Adresse – ist es der Link im iCal-Format?")
        if teile.scheme.lower() == "http":
            auffaellig.append("unverschlüsselt (http)")
    return {"art": art, "rechner": (teile.hostname or "") if teile is not None else "",
            "laenge": len(url), "fingerabdruck": hashlib.sha256(url.encode("utf-8")).hexdigest()[:8], "auffaellig": auffaellig}


def _quelle(url_von_aussen: bool) -> str:
    import kalender
    if url_von_aussen:
        return "zur Probe eingegeben (nicht gespeichert)"
    if os.environ.get(kalender.ENV_URL, "").strip():
        return "aus dem Obsidian-Schlüsselbund"
    return f"aus {kalender.CONFIG_PATH.name}" if kalender.CONFIG_PATH.is_file() else ""


def _eingetragen() -> str:
    import kalender
    env = os.environ.get(kalender.ENV_URL, "").strip()
    if env:
        return env
    try:
        return str(json.loads(kalender.CONFIG_PATH.read_text(encoding="utf-8")).get("ical_url") or "")
    except (OSError, ValueError):
        return ""


def diagnose(url: str | None = None, *, heute: date | None = None, _holen=holen) -> list[dict]:
    """Die Pruefung. `url`: eine Adresse zur Probe - sonst die eingetragene."""
    heute = heute or date.today()
    out: list[dict] = []
    offen = True

    def schritt(name: str, ok: bool | None, detail: str = "", ausweg: str = "") -> None:
        nonlocal offen
        out.append({"schritt": name, "titel": dict(SCHRITTE)[name], "ok": ok if offen else None,
                    "detail": ohne_adresse(detail) if offen else "", "ausweg": ausweg if (offen and ok is not True) else ""})
        if ok is False:
            offen = False

    def rest() -> list[dict]:
        for name, _ in SCHRITTE[len(out):]:
            schritt(name, None)
        return out

    probe = url is not None
    adresse = url if probe else _eingetragen()
    if not adresse.strip():
        schritt("adresse", False, "Auf diesem Gerät ist keine Kalender-Adresse eingetragen (sie gilt je Gerät).",
                "Einstellungen → 2ndBrain → Kalender → „Adresse eintragen“. Outlook: veröffentlichter ICS-Link, "
                "Google: geheime Adresse im iCal-Format, iCloud: webcal://…")
        return rest()
    f = form(adresse)
    kopf = (f"{_quelle(probe)} · " + ("Web-Adresse" if f["art"] == "web" else "Datei" if f["art"] == "datei" else "unbekannte Form")
            + (f" auf {f['rechner']}" if f["rechner"] else "") + f" · {f['laenge']} Zeichen · Fingerabdruck {f['fingerabdruck']}")
    if not f["art"]:
        schritt("adresse", False, kopf + " – das ist weder eine Web-Adresse (https, webcal) noch der Pfad einer .ics-Datei.",
                f"Die Adresse neu eintragen: {NEU_EINTRAGEN}.")
        return rest()
    schlimm = [a for a in f["auffaellig"] if "zerbrochen" in a or ".html" in a]
    schritt("adresse", False if schlimm else True, kopf + ("" if not f["auffaellig"] else " – auffällig: " + "; ".join(f["auffaellig"])),
            f"Den ICS-Link frisch kopieren und neu eintragen: {NEU_EINTRAGEN}." if schlimm else "")
    if schlimm:
        return rest()

    try:
        text, info = _holen(adresse)
    except Exception as e:                           # noqa: BLE001 - jede Art von Scheitern wird eingeordnet
        r = einordnen(e)
        wege = getattr(e, "wege", None)
        schritt("abruf", False, f"{r['ursache']} " + ("Versucht – " + " | ".join(wege) if wege else f"({r['meldung']})"), r["ausweg"])
        return rest()
    schritt("abruf", True, (f"HTTP {info['status']} · " if info["status"] else "") + f"{info['typ'] or 'ohne Typangabe'} · "
            f"{info['bytes'] / 1024:.0f} KB in {info['sekunden']} s"
            + (f" · Zertifikat anerkannt über: {info['pruefweg']}" if info.get("pruefweg") else ""))

    anfang = text.lstrip("﻿ \r\n\t")[:400]
    if not anfang.upper().startswith("BEGIN:VCALENDAR"):
        html = "<html" in anfang.lower() or "<!doctype" in anfang.lower()
        schritt("inhalt", False,
                ("Die Antwort ist eine Webseite, kein Kalender – eine Anmeldeseite (der Kalender ist nicht öffentlich "
                 "veröffentlicht) oder der Link zum Ansehen statt des ICS-Links." if html else
                 "Die Antwort ist kein Kalender (sie beginnt nicht mit BEGIN:VCALENDAR)."),
                f"Beim Veröffentlichen gibt es zwei Links (HTML und ICS): den ICS-Link eintragen – {NEU_EINTRAGEN}.")
        return rest()
    schritt("inhalt", True, "ein Kalender im iCal-Format")

    gesamt = len(re.findall(r"^BEGIN:VEVENT", text, re.M))
    if not gesamt:
        schritt("termine", False, "Der Kalender enthält keinen einzigen Termin.",
                "Stimmt der Kalender? Beim Veröffentlichen den richtigen Kalender und einen Zeitraum wählen, der die "
                "nächsten Wochen einschließt.")
        return out
    try:
        import contextlib
        import io

        import kalender
        with contextlib.redirect_stderr(io.StringIO()):
            kommend = kalender.parse_events(text, heute.isoformat(), (heute + timedelta(days=30)).isoformat(), own_emails=[])
    except Exception as e:                           # noqa: BLE001 - die Zaehlung haelt die Pruefung nicht auf
        schritt("termine", False, f"{gesamt} Termine, aber sie lassen sich nicht lesen ({type(e).__name__}: {e}).",
                "Die Meldung weitergeben – das ist ein Fehler in 2ndBrain, nicht in der Adresse.")
        return out
    titel = [t.strip().casefold() for t in re.findall(r"^SUMMARY[^:\r\n]*:(.*)$", text, re.M)]
    nur_frei = bool(titel) and sum(1 for t in titel if t in _NUR_FREI_GEBUCHT) / len(titel) >= 0.8
    detail = f"{gesamt} Termine, davon {len(kommend)} in den nächsten 30 Tagen"
    if nur_frei or not titel:
        schritt("termine", False, detail + " – aber ohne Titel: veröffentlicht ist nur „Gebucht/Frei“.",
                "Beim Veröffentlichen die Berechtigung „Kann alle Details anzeigen“ wählen (Outlook im Web: Einstellungen → "
                "Kalender → Freigegebene Kalender), dann den neuen ICS-Link eintragen.")
    elif not kommend:
        schritt("termine", False, detail + ".",
                "Der veröffentlichte Zeitraum endet vor heute, oder es ist der falsche Kalender – neu veröffentlichen.")
    else:
        schritt("termine", True, detail + ".")
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Die Kalender-Adresse prüfen – ohne sie anzuzeigen")
    ap.add_argument("--stdin", action="store_true", help="eine Adresse von stdin prüfen, ohne sie zu speichern")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    schritte = diagnose(sys.stdin.read().strip("\r\n") if args.stdin else None)
    gut = all(s["ok"] for s in schritte)
    if args.json:
        print(json.dumps({"ok": gut, "schritte": schritte}, ensure_ascii=False))
    else:
        for s in schritte:
            marke = "OK  " if s["ok"] else "–   " if s["ok"] is None else "NEIN"
            print(f"{marke} {s['titel']}" + (f": {s['detail']}" if s["detail"] else ""))
            if s["ausweg"]:
                print(f"     Ausweg: {s['ausweg']}")
    return 0 if gut else 1


if __name__ == "__main__":
    sys.exit(main())
