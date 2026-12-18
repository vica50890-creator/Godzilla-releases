#!/usr/bin/env python3
"""Avviso su Telegram quando una release di Godzilla diventa «latest».

Variabili d'ambiente:
  TAG                  tag della release (es. v2.2.27)
  GITHUB_REPOSITORY    owner/repo
  GITHUB_TOKEN         token per leggere le release e scrivere il registro degli invii
  DEFAULT_BRANCH       ramo su cui sta il registro (default: main)
  TELEGRAM_BOT_TOKEN   token del bot (mai stampato; non serve in prova)
  TELEGRAM_CHAT_ID     ID del gruppo
  DRY_RUN=true         prova: stampa il testo senza inviarlo
  FORCE=true           reinvia anche se l'avviso risulta già inviato

Regole:
  - invia solo se il tag non è bozza, non è pre-release ed è la «latest» (API releases/latest);
  - una sola volta per tag: dopo l'invio scrive .github/telegram-sent/<tag>.json
    (versione + message_id); se il file c'è già non invia (salvo FORCE);
  - se l'invio fallisce esce con errore e motivo, e non scrive il file.
"""
import base64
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
    # solo la riga breve di chiusura: un paragrafo con altre indicazioni (es. v2.2.56) resta
    if lines and "Aggiorna Programma" in lines[-1] and len(lines[-1]) <= 120:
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


class Stop(Exception):
    """Errore con un motivo chiaro: fa fallire il workflow."""


def _github(path, method="GET", payload=None):
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/%s" % (os.environ["GITHUB_REPOSITORY"], path),
        data=json.dumps(payload).encode() if payload is not None else None,
        method=method,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": "Bearer " + os.environ["GITHUB_TOKEN"],
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "release-notifier",
        },
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


def _branch():
    return os.environ.get("DEFAULT_BRANCH", "").strip() or "main"


def marker_path(tag):
    return ".github/telegram-sent/%s.json" % tag


def read_marker(tag):
    """Registro dell'invio per questo tag: (dati, sha) oppure (None, None) se non c'è."""
    try:
        info = _github("contents/%s?ref=%s" % (marker_path(tag), _branch()))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None, None
        raise Stop("non riesco a leggere il registro degli invii (GitHub HTTP %s)" % e.code)
    try:
        data = json.loads(base64.b64decode(info["content"]).decode("utf-8"))
    except Exception:
        data = {}
    return data, info["sha"]


def write_marker(tag, data, sha=None):
    """Scrive il registro sul ramo attuale. Se il ramo è cambiato nel frattempo (409/422)
    rilegge lo stato attuale e riprova: al massimo 3 volte dopo il primo tentativo."""
    content = base64.b64encode((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")).decode()
    last = None
    for attempt in range(4):
        if attempt:
            time.sleep(5)
            try:
                sha = read_marker(tag)[1]  # stato attuale del ramo, non quello di prima
            except Stop as e:
                last = str(e)
                continue
        body = {"message": "Avviso Telegram inviato: %s" % tag, "content": content, "branch": _branch()}
        if sha:
            body["sha"] = sha
        try:
            _github("contents/" + marker_path(tag), method="PUT", payload=body)
            return
        except urllib.error.HTTPError as e:
            last = "GitHub HTTP %s" % e.code
            if e.code not in (409, 422, 500, 502, 503):
                break
        except Exception as e:
            last = type(e).__name__
    raise Stop(last or "errore sconosciuto")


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
        return {"ok": False, "description": "rete: " + type(e).__name__}


def send(text):
    """Invia al gruppo e restituisce il message_id. Se fallisce: Stop con il motivo."""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        raise Stop("manca il segreto %s" % ("TELEGRAM_BOT_TOKEN" if not token else "TELEGRAM_CHAT_ID"))
    base = {"chat_id": chat, "link_preview_options": {"is_disabled": True}}
    r = _telegram(token, dict(base, text=text, parse_mode="HTML"))
    if not r.get("ok") and r.get("error_code") == 400 and "parse" in str(r.get("description", "")).lower():
        print("Formattazione rifiutata da Telegram: invio come testo semplice.")
        r = _telegram(token, dict(base, text=to_plain(text)[:4096]))
    if not r.get("ok"):
        raise Stop("Telegram ha rifiutato l'invio: %s %s" % (r.get("error_code") or "", r.get("description")))
    return r["result"]["message_id"]


def why_not(release, tag, patient):
    """Motivo per cui il tag NON va annunciato, oppure None se è la «latest»."""
    if release.get("draft"):
        return "%s è una bozza" % tag
    if release.get("prerelease"):
        return "%s è una pre-release" % tag
    latest = None
    for attempt in range(4 if patient else 1):
        if attempt:
            time.sleep(10)  # subito dopo la pubblicazione «latest» può arrivare con qualche secondo di ritardo
        try:
            latest = _github("releases/latest").get("tag_name")
        except urllib.error.HTTPError as e:
            if e.code != 404:
                raise Stop("non riesco a leggere la release «latest» (GitHub HTTP %s)" % e.code)
            latest = None
        if latest == tag:
            return None
    return "%s non è la release «latest» (latest = %s)" % (tag, latest)


def run():
    tag = os.environ["TAG"].strip()
    dry = os.environ.get("DRY_RUN", "").strip().lower() == "true"
    force = os.environ.get("FORCE", "").strip().lower() == "true"
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", tag):
        raise Stop("tag non valido: %r" % tag)
    try:
        release = _github("releases/tags/" + tag)
    except urllib.error.HTTPError as e:
        raise Stop("release %s non trovata (GitHub HTTP %s)" % (tag, e.code))
    skip = why_not(release, tag, patient=not dry)
    sent, sha = read_marker(tag)
    text = build_message(release)

    if dry:
        print("PROVA SENZA INVIO per %s." % tag)
        if skip:
            print("Esito di un invio vero: NESSUN INVIO, %s." % skip)
        elif sent is not None and not force:
            print("Esito di un invio vero: NESSUN INVIO, avviso già inviato (message_id %s)." % sent.get("message_id"))
        elif sent is not None:
            print("Esito di un invio vero: REINVIO forzato (già inviato, message_id %s)." % sent.get("message_id"))
        else:
            print("Esito di un invio vero: INVIO al gruppo.")
        print("Testo (%d caratteri):\n%s" % (len(text), text))
        return

    if skip:
        print("%s: nessun avviso." % skip)
        return
    # Registro riletto dal ramo ATTUALE subito prima di inviare: se un'altra esecuzione
    # (stesso tag, evento arrivato insieme) ha già inviato, qui lo si vede.
    sent, sha = read_marker(tag)
    if sent is not None and not force:
        print("Avviso di %s già inviato (message_id %s): nessun invio." % (tag, sent.get("message_id")))
        return

    message_id = send(text)
    print("Messaggio inviato (message_id %s, %d caratteri)." % (message_id, len(text)))
    record = {
        "tag": tag,
        "version": tag[1:] if tag[:1] in ("v", "V") else tag,
        "message_id": message_id,
        "sent_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    }
    if sent is not None:
        record["previous_message_ids"] = (sent.get("previous_message_ids") or []) + [sent.get("message_id")]
    try:
        write_marker(tag, record, sha)
    except Stop as e:
        raise Stop(
            "avviso INVIATO (message_id %s) ma NON registrato in %s (%s). "
            "Non rilanciare: aggiungi il file a mano, altrimenti il prossimo avvio lo reinvia."
            % (message_id, marker_path(tag), e)
        )
    print("Registrato in %s." % marker_path(tag))


def main():
    try:
        run()
    except Stop as e:
        print("::error title=Avviso Telegram NON riuscito::%s" % e)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
