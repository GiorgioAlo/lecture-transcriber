"""Supporto per importazione massiva da PoliMi RecMan (pagina HTML registrazioni).

Permette all'utente di incollare l'intero HTML della pagina "Registrazioni del corso"
(onlineservices.polimi.it/recman_frontend/...) per:
  1. estrarre tutte le registrazioni (titolo, data, durata, corso, link);
  2. ordinarle per data di rilascio (le piu' vecchie hanno priorita');
  3. stimare quante delle prime N registrazioni rientrano nella quota giornaliera;
  4. rilevare eventuali trascrizioni gia' presenti nella cartella di destinazione;
  5. risolvere i link RecMan -> URL Webex reali usando i cookie di sessione PoliMi.
"""
from __future__ import annotations

import html
import http.cookiejar
import math
import os
import re
import tempfile
import urllib.error
import urllib.request
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import parse_qs, urljoin, urlparse

from . import config, documents
from .errors import DownloadFallito, Messaggio
from .pipeline import nome_pulito

DEFAULT_BASE_URL = "https://onlineservices.polimi.it"

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_RE_PAGINATOR = re.compile(r"pag\.\s*(\d+)\s*/\s*(\d+)\s*\(\s*(?:totale|total)\s*:\s*(\d+)\s*\)", re.I)
_RE_DUR_HM = re.compile(r"(?:(\d+)\s*h\w*)?\s*(\d+)\s*min", re.I)
_RE_DUR_HMS = re.compile(r"^(\d+):(\d{1,2})(?::(\d{1,2}))?$")
_RE_DUR_H = re.compile(r"^(\d+)\s*h", re.I)
_RE_WEBEX_URL = re.compile(r"https?://[a-z0-9.-]*webex\.com[^\s\"'<>]+", re.I)
_RE_LANG_SUFFIX = re.compile(r"_[a-z]{2,3}$", re.I)


def e_polimi_recman(url: str) -> bool:
    """True se l'URL punta al portale RecMan del Politecnico di Milano."""
    try:
        p = urlparse((url or "").strip())
        host = (p.hostname or "").lower().rstrip(".")
        path = (p.path or "").lower()
    except Exception:
        return False
    return (host == "polimi.it" or host.endswith(".polimi.it")) and "recman_frontend" in path


def id_registrazione_recman(url: str) -> str | None:
    """Identita' stabile (transfer_id) di una registrazione RecMan.
    jaf_currentWFID e __pj1 cambiano a ogni sessione, ma transfer_id resta uguale."""
    if not e_polimi_recman(url):
        return None
    try:
        qs = parse_qs(urlparse(url).query)
        tid = (qs.get("transfer_id") or [""])[0].strip()
        return tid if tid.isdigit() else None
    except Exception:
        return None


def e_pagina_recman(url: str) -> bool:
    """True se l'URL punta alla pagina elenco registrazioni di PoliMi RecMan
    (non al link diretto di una singola registrazione con transfer_id / evn_preview_link)."""
    if not e_polimi_recman(url):
        return False
    if id_registrazione_recman(url):
        return False
    return "evn_preview_link" not in (urlparse(url).query or "").lower()


def e_html_recman(testo: str) -> bool:
    """True se il testo incollato sembra l'HTML della pagina RecMan PoliMi."""
    if not testo or len(testo) < 40:
        return False
    low = testo.lower()
    if "<table" not in low and "<tr" not in low:
        return False
    return (
        "evn_preview_link" in low
        or "recman_frontend" in low
        or "id='transfers'" in low
        or 'id="transfers"' in low
    )


def _parse_durata_min(testo: str) -> int | None:
    """Converte '86 min', '1 h 26 min', '01:26:00' -> minuti interi (o None)."""
    s = " ".join((testo or "").split())
    if not s:
        return None
    m = _RE_DUR_HM.search(s)
    if m:
        ore = int(m.group(1) or 0)
        minuti = int(m.group(2))
        return ore * 60 + minuti
    m = _RE_DUR_HMS.match(s)
    if m:
        a, b, c = int(m.group(1)), int(m.group(2)), m.group(3)
        if c is not None:
            return a * 60 + b + (1 if int(c) >= 30 else 0)
        return a + (1 if b >= 30 else 0)
    m = _RE_DUR_H.match(s)
    if m:
        return int(m.group(1)) * 60
    if s.isdigit():
        return int(s)
    return None


def _parse_data(testo: str) -> datetime | None:
    """Converte '26/11/2026 13:35' (o varianti) in datetime."""
    s = " ".join((testo or "").split())
    for fmt in ("%d/%m/%Y %H:%M", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


class _RecManParser(HTMLParser):
    """Parser leggero stdlib per la tabella 'transfers' di PoliMi RecMan."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._in_transfers = False
        self._table_depth = 0
        self._in_tbody = False
        self._in_tr = False
        self._in_td = False
        self._cur_cells: list[str] = []
        self._cur_buf: list[str] = []
        self._cur_href: str = ""
        self.rows: list[tuple[str, list[str]]] = []

        # Banner corso (BoxInfoCard -> <b>...</b>)
        self._in_box_card = False
        self._in_bold = False
        self._bold_buf: list[str] = []
        self.corso_banner: str = ""

        # Paginator header
        self._in_paginator = False
        self._pag_buf: list[str] = []
        self.paginator_text: str = ""

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr = {k.lower(): (v or "") for k, v in attrs}
        cls = attr.get("class", "").lower()

        if t == "div" and "paginator_header" in cls and not self.paginator_text:
            self._in_paginator = True
            self._pag_buf = []

        if t == "table":
            if not self._in_transfers and (attr.get("id", "").lower() == "transfers"):
                self._in_transfers = True
                self._table_depth = 1
            elif self._in_transfers:
                self._table_depth += 1
            elif "boxinfocard" in cls and not self.corso_banner:
                self._in_box_card = True

        if self._in_box_card and t == "b" and not self.corso_banner:
            self._in_bold = True
            self._bold_buf = []

        if not self._in_transfers or self._table_depth != 1:
            return

        if t == "tbody":
            self._in_tbody = True
        elif t == "tr" and self._in_tbody:
            self._in_tr = True
            self._cur_cells = []
            self._cur_href = ""
        elif t == "td" and self._in_tr:
            self._in_td = True
            self._cur_buf = []
        elif t == "a" and self._in_td:
            href = attr.get("href", "").strip()
            if href and (not self._cur_href or "evn_preview_link" in href or "webex.com" in href.lower()):
                self._cur_href = href

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()

        if t == "div" and self._in_paginator:
            self._in_paginator = False
            self.paginator_text = " ".join("".join(self._pag_buf).split())

        if t == "b" and self._in_bold:
            self._in_bold = False
            txt = " ".join("".join(self._bold_buf).split())
            if txt and not self.corso_banner:
                self.corso_banner = txt

        if t == "table":
            if self._in_transfers:
                self._table_depth -= 1
                if self._table_depth <= 0:
                    self._in_transfers = False
                    self._in_tbody = False
                    self._in_tr = False
                    self._in_td = False
            elif self._in_box_card:
                self._in_box_card = False

        if not self._in_transfers or self._table_depth != 1:
            return

        if t == "td" and self._in_td:
            self._in_td = False
            self._cur_cells.append(" ".join("".join(self._cur_buf).split()))
        elif t == "tr" and self._in_tr:
            self._in_tr = False
            if self._cur_href and self._cur_cells:
                self.rows.append((self._cur_href, self._cur_cells))
        elif t == "tbody":
            self._in_tbody = False

    def handle_data(self, data: str) -> None:
        if self._in_paginator:
            self._pag_buf.append(data)
        if self._in_bold:
            self._bold_buf.append(data)
        if self._in_td:
            self._cur_buf.append(data)


def estrai_registrazioni(html_text: str, base_url: str = DEFAULT_BASE_URL) -> dict:
    """Estrae tutte le registrazioni da una pagina HTML di PoliMi RecMan.

    Le registrazioni vengono ordinate per data di rilascio CRESCENTE (le piu'
    vecchie prima, cosi' hanno priorita' in coda) e deduplicate per transfer_id.
    """
    parser = _RecManParser()
    parser.feed(html_text or "")
    parser.close()

    pagina = pagine = totale_pagina = None
    if parser.paginator_text:
        m = _RE_PAGINATOR.search(parser.paginator_text)
        if m:
            pagina, pagine, totale_pagina = int(m.group(1)), int(m.group(2)), int(m.group(3))

    visti: set[str] = set()
    estratte: list[tuple[tuple[int, datetime, int], dict]] = []
    corso_comune = parser.corso_banner

    for idx, (href, cells) in enumerate(parser.rows):
        full_url = urljoin(base_url.rstrip("/") + "/", html.unescape(href))
        tid = id_registrazione_recman(full_url)
        dedup_key = f"tid:{tid}" if tid else full_url
        if dedup_key in visti:
            continue
        visti.add(dedup_key)

        # Colonne standard tabella transfers:
        # 0: Riproduci (link), 1: Data, 2: Corso, 3: Forma didattica,
        # 4: Argomento, 5: Ospiti, 6: Durata, 7: Dimensione
        data_str = cells[1] if len(cells) > 1 else ""
        corso_riga = cells[2] if len(cells) > 2 else ""
        tipo_riga = cells[3] if len(cells) > 3 else ""
        argomento = cells[4] if len(cells) > 4 else ""
        durata_str = cells[6] if len(cells) > 6 else ""
        dim_str = cells[7] if len(cells) > 7 else ""

        if not corso_comune and corso_riga:
            corso_comune = corso_riga

        dt = _parse_data(data_str)
        durata_min = _parse_durata_min(durata_str)
        titolo = argomento or (f"{tipo_riga} {data_str}".strip()) or (f"Registrazione {tid}" if tid else "Registrazione")

        voce = {
            "url": full_url,
            "transfer_id": tid or "",
            "titolo": titolo,
            "data": data_str,
            "data_iso": dt.isoformat(timespec="minutes") if dt else "",
            "corso": corso_riga or corso_comune,
            "tipo": tipo_riga,
            "durata_min": durata_min,
            "dimensione": dim_str,
        }
        # Chiave di ordinamento: le date valide prima (dalla piu' vecchia),
        # quelle senza data in fondo mantenendo l'ordine originale.
        sort_key = (0, dt, idx) if dt is not None else (1, datetime.max, idx)
        estratte.append((sort_key, voce))

    estratte.sort(key=lambda item: item[0])
    registrazioni = [voce for _, voce in estratte]

    return {
        "corso": corso_comune,
        "registrazioni": registrazioni,
        "pagina": pagina,
        "pagine": pagine,
        "totale_pagina": totale_pagina,
    }


def stima_quota(
    registrazioni: list[dict],
    richieste_rimaste: int,
    max_blocco_min: int = config.MAX_BLOCCO_MIN,
) -> dict:
    """Calcola quante delle prime N registrazioni (in ordine cronologico)
    rientrano nella quota giornaliera rimasta."""
    rimaste = max(0, int(richieste_rimaste))
    blocco = max(1, int(max_blocco_min))

    req_per_voce: list[int] = []
    min_tot = 0
    min_inclusi = 0
    req_tot = 0
    req_usate = 0
    quante = 0
    ancora_spazio = True

    for r in registrazioni:
        d = r.get("durata_min")
        if isinstance(d, (int, float)) and d > 0:
            req = max(1, int(math.ceil(d / blocco)))
            min_tot += int(round(d))
        else:
            req = config.RICHIESTE_PER_LEZIONE_STIMA
            d = 0
        req_per_voce.append(req)
        req_tot += req
        if ancora_spazio and (req_usate + req <= rimaste):
            req_usate += req
            min_inclusi += int(round(d))
            quante += 1
        else:
            ancora_spazio = False

    return {
        "totale": len(registrazioni),
        "quante_ci_stanno": quante,
        "escluse": len(registrazioni) - quante,
        "richieste_totali": req_tot,
        "richieste_rimaste": rimaste,
        "minuti_totali": min_tot,
        "minuti_inclusi": min_inclusi,
        "minuti_rimasti": rimaste * blocco,
        "richieste_per_voce": req_per_voce,
    }


def _carica_cookiejar(cookies_path: str) -> http.cookiejar.MozillaCookieJar:
    """Carica un cookies.txt Netscape includendo anche le righe #HttpOnly_."""
    testo = Path(cookies_path).read_text(encoding="utf-8", errors="replace")
    righe = []
    for riga in testo.splitlines():
        if riga.startswith("#HttpOnly_"):
            righe.append(riga[len("#HttpOnly_"):])
        else:
            righe.append(riga)

    fd, tmp = tempfile.mkstemp(prefix="trascrittore_recman_ck_", suffix=".txt")
    try:
        os.close(fd)
        Path(tmp).write_text("\n".join(righe) + "\n", encoding="utf-8")
        jar = http.cookiejar.MozillaCookieJar()
        jar.load(tmp, ignore_discard=True, ignore_expires=True)
        return jar
    finally:
        Path(tmp).unlink(missing_ok=True)


def _ha_cookie_polimi(jar: http.cookiejar.CookieJar) -> bool:
    """True se nel jar c'e' almeno un cookie per polimi.it."""
    for c in jar:
        dom = (getattr(c, "domain", "") or "").lower().lstrip(".")
        if dom == "polimi.it" or dom.endswith(".polimi.it"):
            return True
    return False


def scarica_html_recman(url: str, cookies_path: str | None, timeout: int = 30) -> str:
    """Scarica l'HTML della pagina elenco PoliMi RecMan usando i cookie di sessione."""
    if not e_polimi_recman(url):
        raise DownloadFallito(Messaggio(
            "Questo link non punta a PoliMi RecMan.",
            "py.dl.recman",
        ))
    if not cookies_path or not Path(cookies_path).exists():
        raise DownloadFallito(Messaggio(
            "Per leggere la pagina PoliMi RecMan carica prima cookies.txt (usa 'Export All Cookies').",
            "py.dl.nocookies",
        ))
    try:
        jar = _carica_cookiejar(cookies_path)
    except Exception as e:
        raise DownloadFallito(Messaggio(
            f"Non riesco a leggere il file dei cookie per PoliMi RecMan: {e}",
            "py.cookie.unreadable",
        )) from e

    if not _ha_cookie_polimi(jar):
        raise DownloadFallito(Messaggio(
            "Nel file cookies.txt mancano i cookie di onlineservices.polimi.it "
            "(usa 'Export All Cookies' nell'estensione).",
            "py.dl.recman.nopolimi",
        ))

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            body = resp.read(4_000_000).decode("utf-8", errors="replace")
    except Exception as e:
        raise DownloadFallito(Messaggio(
            f"Non riesco ad aprire la pagina PoliMi RecMan: {e}",
            "py.dl.recman",
        )) from e

    if not e_html_recman(body):
        raise DownloadFallito(Messaggio(
            "PoliMi RecMan non ha restituito la lista delle registrazioni: "
            "la sessione PoliMi potrebbe essere scaduta (riesporta con 'Export All Cookies').",
            "py.dl.recman",
        ))
    return body


def risolvi_link_recman(url: str, cookies_path: str | None, timeout: int = 30) -> str:
    """Risolve un link PoliMi RecMan nel corrispondente URL Webex usando i cookie.

    Se `url` non e' un link RecMan lo ritorna invariato. Se la sessione PoliMi
    e' scaduta o mancano i cookie di polimi.it, solleva DownloadFallito.
    """
    if not e_polimi_recman(url):
        return url
    if not cookies_path or not Path(cookies_path).exists():
        raise DownloadFallito(Messaggio(
            "Per i link di PoliMi RecMan serve il file cookies.txt esportato dal browser "
            "mentre sei autenticato su PoliMi / Webex.",
            "py.dl.nocookies",
        ))
    try:
        jar = _carica_cookiejar(cookies_path)
    except Exception as e:
        raise DownloadFallito(Messaggio(
            f"Non riesco a leggere il file dei cookie per PoliMi RecMan: {e}",
            "py.cookie.unreadable",
        )) from e

    if not _ha_cookie_polimi(jar):
        raise DownloadFallito(Messaggio(
            "Nel file cookies.txt mancano i cookie di onlineservices.polimi.it "
            "(usa 'Export All Cookies' nell'estensione).",
            "py.dl.recman.nopolimi",
        ))

    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl() or ""
            if "webex.com" in (urlparse(final_url).hostname or "").lower():
                return final_url
            body = resp.read(256_000).decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        loc = e.headers.get("Location", "") if e.headers else ""
        if loc and "webex.com" in (urlparse(loc).hostname or "").lower():
            return loc
        raise DownloadFallito(Messaggio(
            "Non riesco ad aprire il link PoliMi RecMan: la sessione PoliMi potrebbe "
            "essere scaduta (riesporta cookies.txt da onlineservices.polimi.it).",
            "py.dl.recman",
        )) from e
    except Exception as e:
        raise DownloadFallito(Messaggio(
            f"Errore nel risolvere il link PoliMi RecMan: {e}",
            "py.dl.recman",
        )) from e

    # Alcune pagine di passaggio fanno redirect via meta-refresh o JS
    m = _RE_WEBEX_URL.search(html.unescape(body))
    if m:
        return m.group(0).rstrip("'\");,")

    raise DownloadFallito(Messaggio(
        "PoliMi RecMan non ha rimandato a Webex: verifica che i cookie includano "
        "onlineservices.polimi.it e che la sessione non sia scaduta.",
        "py.dl.recman",
    ))


def trova_duplicati_cartella(cartella: str | Path, lezioni: list[dict]) -> list[dict]:
    """Trova quali lezioni in coda hanno gia' una trascrizione nella cartella scelta.

    Confronta il nome pulito di ciascuna lezione con i file .docx/.txt/.md gia'
    presenti in `cartella` (tenendo conto dei suffissi lingua _IT, _EN, ...).
    """
    folder = Path(cartella)
    if not folder.is_dir():
        return []

    estensioni_doc = {f".{f}" for f in documents.FORMATI}
    indice: dict[str, list[str]] = {}
    try:
        for p in folder.iterdir():
            if not p.is_file() or p.suffix.lower() not in estensioni_doc:
                continue
            stem = p.stem
            chiavi = {nome_pulito(stem).lower()}
            senza_lang = _RE_LANG_SUFFIX.sub("", stem)
            if senza_lang and senza_lang != stem:
                chiavi.add(nome_pulito(senza_lang).lower())
            for k in chiavi:
                indice.setdefault(k, []).append(p.name)
    except OSError:
        return []

    duplicati: list[dict] = []
    for l in lezioni:
        nome = (l.get("nome") or "").strip()
        if not nome:
            continue
        chiave = nome_pulito(nome).lower()
        candidati = [chiave]
        if chiave in ("testo", "pulito"):
            candidati.append(f"{chiave}_lezione")
        trovati: list[str] = []
        for c in candidati:
            for fn in indice.get(c, []):
                if fn not in trovati:
                    trovati.append(fn)
        if trovati:
            duplicati.append({
                "path": l.get("path", ""),
                "nome": nome,
                "files": sorted(trovati),
            })
    return duplicati
