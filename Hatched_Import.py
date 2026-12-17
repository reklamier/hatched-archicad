#!/usr/bin/env python3
"""
Hatched Import: legt die Schraffur, die auf hatched.tech mit „In Archicad importieren“ kopiert wurde, als
Füllung in Archicad an. Gedacht für die Tapir-Palette in Archicad (Knopf statt Terminal); Tapir
übergibt den Port mit --port. Liegt kein Link in der Zwischenablage, fragt ein kleines Fenster.
"""

import argparse
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import json

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "tools"))
from hatched_archicad import (  # noqa: E402
    check_tapir, create_fill, fill_data, find_archicad, read_dxf, tapir, tile_size,
)

LINK = re.compile(r"https://[^/\s]+/api/archicad/[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+")
# Die DXF von Hatched ist in mm, Archicad rechnet in Meter. Doppelt so gross wie die DXF, weil die
# Schraffuren in Archicad sonst zu klein wirken (Wunsch des Betreibers 2026-11-29).
UNIT = 0.002


# ---------------------------------------------------------------- Meldungen

def tk_root():
    """Unsichtbares Hauptfenster für Dialoge, oder None ohne tkinter."""
    try:
        import tkinter
        root = tkinter.Tk()
        root.withdraw()
        root.attributes("-topmost", True)
        return root
    except Exception:
        return None


def tell(text, error=False):
    """Meldung als kleines Fenster und in der Ausgabe der Tapir-Palette."""
    print(text)
    root = tk_root()
    if root is None:
        return
    from tkinter import messagebox
    (messagebox.showerror if error else messagebox.showinfo)("Hatched", text, parent=root)
    root.destroy()


# ---------------------------------------------------------------- Link finden

def clipboard():
    """Text aus der Zwischenablage; leer, wenn es nicht geht."""
    if sys.platform == "darwin":
        result = subprocess.run(["pbpaste"], capture_output=True, text=True)
        return result.stdout
    root = tk_root()
    if root is None:
        return ""
    try:
        return root.clipboard_get()
    except Exception:
        return ""
    finally:
        root.destroy()


def ask_link():
    """Fenster zum Einfügen des Links; leer bei Abbrechen."""
    root = tk_root()
    if root is None:
        return ""
    from tkinter import simpledialog
    text = simpledialog.askstring(
        "Hatched Import",
        "Auf hatched.tech bei einer Schraffur „In Archicad importieren“ wählen\n"
        "und den Link hier einfügen:", parent=root)
    root.destroy()
    return text or ""


def find_link():
    """Der Link aus der Zwischenablage, sonst aus dem Fenster; None, wenn keiner da ist."""
    for text in (clipboard(), ask_link()):
        match = LINK.search(text or "")
        if match:
            return match.group(0)
    return None


# ---------------------------------------------------------------- Schraffur holen

def file_name(disposition):
    """Name der Schraffur aus dem Kopf der Antwort, ohne „.dxf“."""
    utf8 = re.search(r"filename\*=UTF-8''([^;]+)", disposition or "")
    plain = re.search(r'filename="([^"]+)"', disposition or "")
    name = urllib.parse.unquote(utf8.group(1)) if utf8 else plain.group(1) if plain else "Schraffur"
    return re.sub(r"\.dxf$", "", name, flags=re.I)


def server_message(error):
    """Meldung des Servers aus einer abgelehnten Anfrage."""
    try:
        return json.loads(error.read()).get("message") or f"Fehler {error.code}"
    except Exception:
        return f"Fehler {error.code}"


def fetch_with_curl(link):
    """Ersatz, wenn Python die Zertifikate nicht findet (z. B. Python ohne Zertifikate auf dem Mac)."""
    result = subprocess.run(["curl", "-sS", "-D", "-", link], capture_output=True)
    if result.returncode != 0:
        raise RuntimeError(f"hatched.tech ist nicht erreichbar ({result.stderr.decode().strip()}).")
    head, _, data = result.stdout.partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if status != 200:
        try:
            raise RuntimeError(json.loads(data).get("message") or f"Fehler {status}")
        except ValueError:
            raise RuntimeError(f"Fehler {status}")
    disposition = re.search(rb"(?im)^content-disposition:(.*)$", head)
    return file_name(disposition.group(1).decode() if disposition else ""), data


def fetch(link):
    """Name und Inhalt der DXF über den Link; wirft mit der Meldung des Servers."""
    try:
        with urllib.request.urlopen(link, timeout=60) as response:
            return file_name(response.headers.get("Content-Disposition")), response.read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(server_message(error))
    except urllib.error.URLError as error:
        if "CERTIFICATE" in str(error.reason).upper():
            return fetch_with_curl(link)
        raise RuntimeError(f"hatched.tech ist nicht erreichbar ({error.reason}).")


def download(link):
    """DXF über den Link holen; gibt (Name, Pfad der Datei) zurück oder wirft mit Meldung."""
    name, data = fetch(link)
    handle, path = tempfile.mkstemp(suffix=".dxf")
    with os.fdopen(handle, "wb") as f:
        f.write(data)
    return name, path


# ---------------------------------------------------------------- Teamwork

# So heissen die Füllungen als reservierbare Gruppe in Teamwork (Archicad-Schnittstelle).
FILLS = "FillTypes"
SEND_HINT = ("Damit das Team sie sieht, in der Teamwork-Palette auf „Senden“ klicken. Danach die "
             "Füllungen freigeben, sonst kann niemand sonst im Team Füllungen anlegen oder ändern.")
TAPIR_RELEASES = "https://github.com/ENZYME-APD/tapir-archicad-automation/releases"


def is_teamwork(port):
    """True oder False je nach Projekt; None, wenn Tapir das nicht sagen kann (vor 1.7.3)."""
    try:
        return bool(tapir(port, "GetTeamworkStatus")["isShared"])
    except (RuntimeError, KeyError, TypeError):
        return None


def user_names(answer):
    """Namen der Nutzer, die die Füllungen reserviert haben, aus einer Antwort von Tapir."""
    names = [user.get("userName") for user in answer.get("conflicts", []) if user.get("userName")]
    return ", ".join(names) or "jemand anderem"


def fills_status(port):
    """Teamwork-Stand der Füllungen und wer sie hält; Stand None, wenn Tapir das nicht kann (vor 1.7.1)."""
    try:
        answer = tapir(port, "GetLockableObjectSetStatus", {"objectSetName": FILLS})
    except (RuntimeError, KeyError):
        return None, ""
    return answer.get("status"), user_names(answer)


def reserve_fills(port):
    """Reserviert die Füllungen; wirft mit verständlicher Meldung, wenn es nicht geht."""
    answer = tapir(port, "ReserveLockableObjectSet", {"objectSetName": FILLS})
    if answer.get("executionResult", {}).get("success"):
        return
    if answer.get("conflicts"):
        raise RuntimeError(f"Die Füllungen sind in Teamwork von {user_names(answer)} reserviert. "
                           "Bitte um Freigabe fragen und dann noch einmal importieren.")
    raise RuntimeError("Die Füllungen liessen sich in Teamwork nicht reservieren. Vielleicht fehlt "
                       "im Projekt das Recht, Füllungen anzulegen oder zu ändern.")


def prepare_teamwork(port):
    """True im Teamwork-Projekt (Füllungen dann reserviert), False ohne Teamwork, None wenn unbekannt."""
    if is_teamwork(port) is False:
        return False
    status, names = fills_status(port)
    if status is None:
        return None
    if status == "NotExist":
        return False
    if status == "Locked":
        raise RuntimeError(f"Die Füllungen sind in Teamwork von {names} reserviert. "
                           "Bitte um Freigabe fragen und dann noch einmal importieren.")
    if status == "NotAvailable":
        raise RuntimeError("Der Teamwork-Server ist nicht erreichbar. Bitte wieder verbinden "
                           "und dann noch einmal importieren.")
    if status == "Free":
        reserve_fills(port)
    return True


def teamwork_hint(teamwork):
    """Zusatz zur Fehlermeldung von CreateFills, je nachdem, was über Teamwork bekannt ist."""
    if teamwork:
        return ("\n\nIm Teamwork-Projekt fehlt vielleicht das Recht, Füllungen anzulegen "
                "oder gleichnamige zu überschreiben.")
    if teamwork is None:
        return ("\n\nFalls das ein Teamwork-Projekt ist: in der Teamwork-Palette die Füllungen "
                "reservieren und dann noch einmal importieren. Oder Tapir aktualisieren, dann "
                f"reserviert Hatched die Füllungen selbst: {TAPIR_RELEASES}")
    return ""


# ---------------------------------------------------------------- Anlegen

def bring_to_archicad(port, link):
    """Holt die Schraffur und legt sie als „Hatched <Name>“ an; gibt (Name, Teamwork ja/nein) zurück."""
    name, path = download(link)
    try:
        segments, circles, frame = read_dxf(path)
    finally:
        os.remove(path)
    if not segments and not circles:
        raise RuntimeError("Die Schraffur enthält keine Linien.")
    size = tile_size(segments, frame, None)
    fill = f"Hatched {name}"
    teamwork = prepare_teamwork(port)
    try:
        create_fill(port, fill_data(fill, segments, circles, size, UNIT))
    except RuntimeError as error:
        raise RuntimeError(str(error) + teamwork_hint(teamwork))
    return fill, bool(teamwork)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int)
    args, _unknown = parser.parse_known_args()
    port = args.port or find_archicad()
    check_tapir(port)
    link = find_link()
    if not link:
        tell("Kein Link von hatched.tech gefunden. Bitte dort „In Archicad importieren“ wählen.", error=True)
        return
    try:
        fill, teamwork = bring_to_archicad(port, link)
    except RuntimeError as error:
        tell(str(error), error=True)
        return
    extra = f"\n\n{SEND_HINT}" if teamwork else ""
    tell(f"✓ Erfolgreich importiert\n\n„{fill}“ ist jetzt unter den Füllungen in Archicad.{extra}")


if __name__ == "__main__":
    main()
