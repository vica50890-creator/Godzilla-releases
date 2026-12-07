#!/usr/bin/env python3
"""Avviso su Telegram quando esce una release di Godzilla.

Variabili d'ambiente:
  TAG                  tag della release (es. v2.2.27)
  GITHUB_REPOSITORY    owner/repo
  GITHUB_TOKEN         token per leggere le release
  TELEGRAM_BOT_TOKEN   token del bot (mai stampato)
  TELEGRAM_CHAT_ID     ID del gruppo
  DRY_RUN=true         stampa il testo senza inviarlo

Invia solo se la release non è bozza, non è pre-release ed è la «latest».
"""
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

MAX_LEN = 4000
FOOTER = "Si aggiorna da solo: Menu &gt; Aggiorna Programma"


def _inline(s, bold=True):
    """Markdown in linea -> HTML di Telegram."""
    s = html.escape(s, quote=False)
    saved = []

    def keep(fragment):
        saved.append(fragment)
        return "\x00%d\x00" % (len(saved) - 1)

    s = re.sub(r"`([^`\n]+)`", lambda m: keep("<code>%s</code>" % m.group(1)), s)
    s = re.sub(r"!\[([^\]]*)\]\([^)\s]+\)", r"\1", s)  # immagini: resta il testo
    s = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        lambda m: keep('<a href="%s">' % m.group(2).replace('"', "%22")) + m.group(1) + keep("</a>"),
        s,
    )
    if bold:
        s = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", s)
        s = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", s)
    else:
        s = s.replace("**", "")
    s = re.sub(r"(?<![\*\w])\*(?=[^\s\*])([^\*\n]+?)(?<=[^\s\*])\*(?![\*\w])", r"<i>\1</i>", s)
    s = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", s)
    return re.sub(r"\x00(\d+)\x00", lambda m: saved[int(m.group(1))], s)


def markdown_to_units(md):
    """Divide le note in righe già convertite (ogni riga ha i tag chiusi)."""
    md = re.sub(r"<!--.*?-->", "", md.replace("\r\n", "\n").replace("\r", "\n"), flags=re.S)
    units = []
    code = None
    for raw in md.split("\n"):
        line = raw.rstrip()
        if code is not None:
            if line.strip().startswith("```"):
                units.append("<pre>%s</pre>" % html.escape("\n".join(code), quote=False))
                code = None
            else:
                code.append(raw)
            continue
        if line.strip().startswith("```"):
            code = []
            continue
        if not line.strip():
            if units and units[-1] != "":
                units.append("")
            continue
        m = re.match(r"^\s{0,3}#{1,6}\s+(.*?)\s*#*$", line)
        if m:
            units.append("<b>%s</b>" % _inline(m.group(1), bold=False))
            continue
        if re.match(r"^\s{0,3}([-*_])(\s*\1){2,}\s*$", line):
            units.append("———")
            continue
        m = re.match(r"^(\s*)[-*+]\s+(.*)$", line)
        if m:
            units.append("%s• %s" % ("  " * (len(m.group(1)) // 2), _inline(m.group(2))))
            continue
        m = re.match(r"^(\s*)(\d+)[.)]\s+(.*)$", line)
        if m:
            units.append("%s%s. %s" % ("  " * (len(m.group(1)) // 2), m.group(2), _inline(m.group(3))))
            continue
        m = re.match(r"^\s*>\s?(.*)$", line)
        if m:
            line = m.group(1)
        # riga rientrata dopo un punto elenco: è il seguito della stessa frase
        if raw[:1] in (" ", "\t") and units and units[-1] and not units[-1].startswith(("<b>", "<pre>", "———")):
            units[-1] += " " + _inline(line.strip())
            continue
        units.append(_inline(line.strip()))
    if code is not None:
        units.append("<pre>%s</pre>" % html.escape("\n".join(code), quote=False))
    while units and units[-1] == "":
        units.pop()
    return units


def clean_notes(body, version):
    """Toglie dalle note il titolo e la riga finale che ripetono intestazione e chiusura."""
    lines = (body or "").replace("\r\n", "\n").strip().split("\n")
    if lines and re.match(r"^\s*#{1,6}\s", lines[0]) and version in lines[0]:
        lines = lines[1:]
    while lines and not lines[-1].strip():
        lines.pop()
    if lines and "Aggiorna Programma" in lines[-1]:
        lines.pop()
    return "\n".join(lines).strip()


def build_message(release):
    tag = release["tag_name"]
    version = tag[1:] if tag[:1] in ("v", "V") else tag
    url = release.get("html_url") or ""
    header = "<b>Godzilla v%s è disponibile</b>" % html.escape(version, quote=False)
    units = markdown_to_units(clean_notes(release.get("body"), version))
    # link diretto al setup (.exe) della release, se c'è
    setup = next((a.get("browser_download_url") for a in release.get("assets") or []
                  if a.get("name", "").lower().endswith(".exe") and a.get("browser_download_url")), None)
    tail = (["Scarica il setup: " + html.escape(setup, quote=False)] if setup else []) + [FOOTER]
    full = "\n".join([header, ""] + (units + [""] if units else []) + tail)
    if len(full) <= MAX_LEN:
        return full
    more = '… <a href="%s">Leggi tutte le note</a>' % url
    budget = MAX_LEN - len(header) - len("\n".join(tail)) - len(more) - 6
    kept, used = [], 0
    for u in units:
        if used + len(u) + 1 > budget:
            break
        kept.append(u)
        used += len(u) + 1
    while kept and kept[-1] == "":
        kept.pop()
    return "\n".join([header, ""] + kept + ["", more, ""] + tail)


def to_plain(text):
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def _github(path):
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/%s" % (os.environ["GITHUB_REPOSITORY"], path),
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "release-notifier",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _telegram(token, payload):
    """Chiama sendMessage. Non stampa mai l'indirizzo (contiene il token)."""
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token,
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:
            return {"ok": False, "error_code": e.code, "description": "errore HTTP"}
    except Exception as e:
        return {"ok": False, "description": type(e).__name__}


def send(text):
    token = os.environ["TELEGRAM_BOT_TOKEN"].strip()
    chat = os.environ["TELEGRAM_CHAT_ID"].strip()
    base = {"chat_id": chat, "link_preview_options": {"is_disabled": True}}
    r = _telegram(token, dict(base, text=text, parse_mode="HTML"))
    if not r.get("ok") and r.get("error_code") == 400 and "parse" in str(r.get("description", "")).lower():
        print("Formattazione rifiutata da Telegram: invio come testo semplice.")
        r = _telegram(token, dict(base, text=to_plain(text)[:4096]))
    if not r.get("ok"):
        print("Invio fallito: %s %s" % (r.get("error_code"), r.get("description")))
        return False
    print("Messaggio inviato (id %s)." % r["result"]["message_id"])
    return True


def main():
    tag = os.environ["TAG"].strip()
    dry = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    release = _github("releases/tags/" + tag)
    if release.get("draft"):
        print("%s è una bozza: nessun avviso." % tag)
        return 0
    if release.get("prerelease"):
        print("%s è una pre-release: nessun avviso." % tag)
        return 0
    latest = None
    for attempt in range(4):  # subito dopo la pubblicazione «latest» può arrivare con qualche secondo di ritardo
        try:
            latest = _github("releases/latest").get("tag_name")
        except urllib.error.HTTPError:
            latest = None
        if latest == tag:
            break
        time.sleep(10)
    if latest != tag:
        print("%s non è la release «latest» (latest = %s): nessun avviso." % (tag, latest))
        return 0
    text = build_message(release)
    print("Lunghezza del messaggio: %d caratteri." % len(text))
    if dry:
        print("PROVA SENZA INVIO. Testo:\n" + text)
        return 0
    return 0 if send(text) else 1


if __name__ == "__main__":
    sys.exit(main())
