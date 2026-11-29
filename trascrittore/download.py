"""Download dell'audio di una lezione da un link (YouTube, Webex, ...) con yt-dlp.

Scarica SOLO l'audio (non il video) in `work_dir/scaricato.<ext>`; la pipeline
poi lo normalizza a mono 16k e lo spezza come un qualsiasi file locale.

Per Webex serve un file cookies.txt (sessione autenticata) e talvolta una
password del video, OPPURE il link diretto al flusso (`hls.m3u8`, vedi
`e_webex_diretto`), che porta il permesso dentro di se' e va senza cookie. yt-dlp viene invocato come modulo dell'ambiente corrente
(`python -m yt_dlp`) così usa sempre la versione giusta.
"""
from __future__ import annotations

import base64
import contextlib
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from urllib.parse import urlparse

from . import audio, percorsi
from .errors import DownloadFallito, Interrotto, Messaggio
from .progress import Reporter

# App "windowed" (senza console, come nel .exe): su Windows ogni subprocess verso
# yt-dlp aprirebbe una finestra di terminale. CREATE_NO_WINDOW la sopprime.
_NO_WINDOW = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


def _ffmpeg_dir() -> str | None:
    """Cartella di ffmpeg (per passare --ffmpeg-location a yt-dlp)."""
    try:
        p = Path(audio._trova("ffmpeg"))
        if p.exists():
            return str(p.parent)
    except Exception:
        pass
    return None


_PARZIALI = (".part", ".ytdl", ".temp", ".tmp")


def _scaricati_completi(work_dir: Path) -> list[Path]:
    """File 'scaricato.*' COMPLETI (esclude i parziali di un download interrotto).

    yt-dlp scrive 'scaricato.webm.part' mentre scarica: riusarlo darebbe un
    audio troncato. Teniamo solo i file senza estensione di lavoro."""
    out = []
    for p in sorted(work_dir.glob("scaricato.*")):
        if p.suffix.lower() in _PARZIALI or any(s in p.suffixes for s in _PARZIALI):
            continue
        out.append(p)
    return out


def e_webex(url: str) -> bool:
    """True se il link e' DAVVERO di webex.com (o di un suo sottodominio). Si guarda il
    nome dell'host, non una sottostringa: 'webex.com.altrosito.io' NON e' Webex."""
    try:
        host = (urlparse(url).hostname or "").lower().rstrip(".")
    except Exception:
        return False
    return host == "webex.com" or host.endswith(".webex.com")


def e_webex_diretto(url: str) -> bool:
    """Link DIRETTO al flusso di una registrazione Webex (il `hls.m3u8` che il lettore
    scarica; si copia dal browser con F12 → Rete → "m3u8"). Il permesso e' scritto
    DENTRO il link (ticket + token), quindi NON servono i cookie; pero' SCADE (misurato
    2026-11-11: valido ancora dopo 1 ora; uno di 7 giorni prima → 403) e porta
    l'identita' di chi l'ha copiato. Funziona anche da un'altra rete (provato da Colab).
    Forma: https://<x>.webex.com/nbr/MultiThreadDownloadServlet/<base64>/hls.m3u8?..."""
    if not e_webex(url):
        return False
    try:
        path = (urlparse(url).path or "").lower()
    except Exception:
        return False
    return "/nbr/multithreaddownloadservlet/" in path or path.endswith(".m3u8")


def _parametri_webex_diretto(url: str) -> dict[str, str]:
    """I parametri codificati (base64) nel link diretto: siteid, recordid, ticket...
    {} se il link non ha quella forma o non si decodifica."""
    try:
        parti = (urlparse(url).path or "").split("/")
        i = [p.lower() for p in parti].index("multithreaddownloadservlet")
        blob = parti[i + 1]
        blob += "=" * (-len(blob) % 4)
        testo = base64.urlsafe_b64decode(blob.replace("+", "-").replace("/", "_")).decode("utf-8", "replace")
        return {k: v for k, _, v in (c.partition("=") for c in testo.split("&")) if k}
    except Exception:
        return {}


def id_registrazione_webex(url: str) -> str | None:
    """Identita' STABILE di una registrazione Webex da un link diretto ("siteid:recordid").
    Ogni copia del link ha ticket/token diversi, ma la registrazione resta quella:
    serve a riusare la cache (download, trascrizione) se l'utente ricopia il link."""
    p = _parametri_webex_diretto(url)
    rec = (p.get("recordid") or "").strip()
    if not rec.isdigit():
        return None
    return f"{(p.get('siteid') or '').strip()}:{rec}"


def nome_webex_diretto(url: str) -> str:
    """Nome della lezione per un link diretto: il link NON contiene il titolo (yt-dlp
    lo chiama solo "hls"), quindi "Webex <numero registrazione>" (unico e stabile,
    cosi' i documenti di due lezioni non si sovrascrivono)."""
    ident = id_registrazione_webex(url)
    return f"Webex {ident.split(':')[1]}" if ident else "Webex"


def _url_valido(url: str) -> bool:
    """True solo per URL http/https. Blocca:
    - l'ARGUMENT INJECTION in yt-dlp (una stringa che inizia con '-' sarebbe letta
      come OPZIONE, es. --config-locations/--exec → esecuzione comandi);
    - schemi pericolosi come file:// (lettura di file locali).
    Difesa in profondita' insieme al separatore '--' messo prima dell'URL."""
    try:
        return (urlparse(url).scheme or "").lower() in ("http", "https")
    except Exception:
        return False


# --- localizzazione di yt-dlp (binario standalone, auto-aggiornabile) -------
# Preferiamo il BINARIO `yt-dlp.exe`, non `python -m yt_dlp`, perche':
#  - nel pacchetto .exe `python -m yt_dlp` NON esiste (sys.executable e' l'app, non
#    un interprete) → l'invocazione a modulo si lancerebbe l'app addosso;
#  - il binario sa AUTO-AGGIORNARSI (`yt-dlp.exe -U`) dal GitHub di yt-dlp, e yt-dlp
#    e' la cosa che si rompe piu' spesso (YouTube/Webex cambiano) → aggiornamenti
#    "gratis" senza che noi ridistribuiamo l'app.
# Deve stare in una cartella SCRIVIBILE (percorsi.dir_dati, = %LOCALAPPDATA% nel
# pacchetto) perche' `-U` possa sovrascriverlo. In SVILUPPO, se il binario non c'e',
# si ripiega su `python -m yt_dlp` (comodo, nessun setup, comportamento invariato).
_YTDLP_EXE = "yt-dlp.exe" if os.name == "nt" else "yt-dlp"


def _ytdlp_binario() -> Path | None:
    """Percorso del binario standalone yt-dlp, o None se non disponibile."""
    # 1) override esplicito (test o posizione personalizzata)
    override = os.environ.get("TRASCRITTORE_YTDLP_DIR")
    if override and (Path(override) / _YTDLP_EXE).exists():
        return Path(override) / _YTDLP_EXE
    # 2) copia scrivibile per-utente: e' QUESTA che si auto-aggiorna con -U
    dati = percorsi.dir_dati() / _YTDLP_EXE
    if dati.exists():
        percorsi.assicura_eseguibile(dati)   # su Mac/Linux garantisce il +x
        return dati
    # 3) seme impacchettato (bundle PyInstaller): lo copiamo UNA volta nella cartella
    #    dati, cosi' da li' in poi puo' aggiornarsi da solo.
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass and (Path(meipass) / _YTDLP_EXE).exists():
        try:
            dati.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(Path(meipass) / _YTDLP_EXE, dati)
            percorsi.assicura_eseguibile(dati)   # il seme 'datas' puo' aver perso il +x
            return dati
        except OSError:
            ripiego = Path(meipass) / _YTDLP_EXE   # uso dal bundle (non si aggiorna)
            percorsi.assicura_eseguibile(ripiego)
            return ripiego
    return None


def _ytdlp_cmd() -> tuple[list[str], bool]:
    """Prefisso del comando yt-dlp e flag 'e' il binario standalone' (serve a sapere
    se `-U` ha senso). In sviluppo senza binario → (`python -m yt_dlp`, False)."""
    b = _ytdlp_binario()
    if b:
        return [str(b)], True
    return [sys.executable, "-m", "yt_dlp"], False


def aggiorna_ytdlp(reporter: Reporter | None = None, timeout: int = 120) -> bool:
    """Auto-aggiorna yt-dlp (`-U`). Ha senso SOLO col binario standalone (col modulo
    pip lo gestisce l'ambiente). Ritorna True se l'aggiornamento e' andato a buon fine."""
    cmd, binario = _ytdlp_cmd()
    if not binario:
        return False
    try:
        res = subprocess.run(cmd + ["-U"], capture_output=True, text=True, timeout=timeout,
                             creationflags=_NO_WINDOW)
        if reporter and (res.stdout or "").strip():
            reporter.log("yt-dlp: " + res.stdout.strip().splitlines()[-1])
        return res.returncode == 0
    except Exception:
        return False


@contextlib.contextmanager
def _copia_cookies(cookies: str | None):
    """Passa a yt-dlp una COPIA temporanea del file dei cookie, cancellata subito dopo.

    yt-dlp con `--cookies` RISCRIVE il file alla fine: senza la copia toccherebbe il
    file dell'utente. La copia sta nella cartella temporanea del sistema (su Mac/Linux
    leggibile solo dall'utente). Se la copia non riesce si usa il file originale:
    l'eventuale errore lo spiega yt-dlp."""
    if not cookies:
        yield None
        return
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(prefix="trascrittore_cookies_", suffix=".txt")
        os.close(fd)
        shutil.copyfile(cookies, tmp)
    except Exception:
        if tmp:
            Path(tmp).unlink(missing_ok=True)
        tmp = None
    try:
        yield tmp or cookies
    finally:
        if tmp:
            try:
                Path(tmp).unlink(missing_ok=True)
            except OSError:
                pass


def _base_cmd(url: str, cookies: str | None, password: str | None) -> list[str]:
    # `--no-playlist`: se l'URL contiene `&list=...` (tipico del link che Chrome copia
    # dalla barra, spesso un Mix/Radio `RD...` praticamente infinito), yt-dlp di default
    # scaricherebbe TUTTA la playlist → lentissimo e "sembra bloccato". Noi vogliamo
    # sempre e solo IL singolo video della lezione.
    cmd = _ytdlp_cmd()[0] + ["--no-warnings", "--restrict-filenames", "--no-playlist"]
    ff = _ffmpeg_dir()
    if ff:
        cmd += ["--ffmpeg-location", ff]
    if e_webex(url):
        host = urlparse(url).netloc
        cmd += ["--add-header", f"Referer: https://{host}"]
    if cookies:
        cmd += ["--cookies", str(cookies)]
    if password:
        cmd += ["--video-password", str(password)]
    return cmd


def info(url: str, cookies: str | None = None) -> dict:
    """Titolo + durata (secondi) SENZA scaricare. Campi vuoti se non recuperabili."""
    if not _url_valido(url):
        return {"titolo": "", "durata": None}
    try:
        from . import recman
        if recman.e_polimi_recman(url):
            url = recman.risolvi_link_recman(url, cookies)
        with _copia_cookies(cookies) as ck:
            cmd = _base_cmd(url, ck, None) + ["--skip-download", "--print",
                                              "%(title)s\t%(duration)s", "--", url]
            res = subprocess.run(cmd, capture_output=True, text=True, timeout=60,
                                 creationflags=_NO_WINDOW)
        if res.returncode == 0 and res.stdout.strip():
            titolo, _, dur = res.stdout.strip().partition("\t")
            dur = dur.strip()
            durata = float(dur) if re.fullmatch(r"[0-9]+(\.[0-9]+)?", dur) else None
            return {"titolo": titolo.strip(), "durata": durata}
    except Exception:
        pass
    return {"titolo": "", "durata": None}


def scarica(
    url: str,
    work_dir: Path,
    cookies: str | None,
    password: str | None,
    reporter: Reporter,
    avanzamento=lambda fr: None,
) -> Path:
    """Scarica il bestaudio in work_dir/scaricato.<ext> e ritorna il percorso.

    Se un file 'scaricato.*' esiste gia', lo riusa (ripresa). `avanzamento(fr)`
    riceve 0..1 man mano che il download procede."""
    if not _url_valido(url):
        raise DownloadFallito(Messaggio(
            "Link non valido: inserisci un indirizzo che inizia con http:// o https://.", "py.dl.badurl"))
    work_dir.mkdir(parents=True, exist_ok=True)
    esistenti = _scaricati_completi(work_dir)
    if esistenti:
        reporter.log("Audio del link gia' scaricato, lo riuso")
        return esistenti[0]

    from . import recman
    if recman.e_polimi_recman(url):
        reporter.log("Risolvo il link PoliMi RecMan verso Webex...")
        url = recman.risolvi_link_recman(url, cookies)

    with _copia_cookies(cookies) as ck:
        return _scarica_con_riprova(url, work_dir, ck, password, reporter, avanzamento)


def _scarica_con_riprova(url, work_dir, cookies, password, reporter, avanzamento) -> Path:
    try:
        return _esegui_download(url, work_dir, cookies, password, reporter, avanzamento)
    except DownloadFallito:
        # Un fallimento e' spesso yt-dlp vecchio (il sito e' cambiato): provo ad
        # AGGIORNARLO e riprovo UNA volta. Se non e' il binario (o l'update non va),
        # rilancio l'errore originale. L'annullo (Interrotto) NON entra qui.
        # Link diretto Webex: e' un HLS generico, se fallisce e' il LINK (scaduto),
        # non yt-dlp → niente aggiornamento ne' secondo tentativo, subito il messaggio.
        if e_webex_diretto(url):
            raise
        if aggiorna_ytdlp(reporter):
            reporter.log("Riprovo con yt-dlp aggiornato…")
            return _esegui_download(url, work_dir, cookies, password, reporter, avanzamento)
        raise


def _esegui_download(
    url: str,
    work_dir: Path,
    cookies: str | None,
    password: str | None,
    reporter: Reporter,
    avanzamento=lambda fr: None,
) -> Path:
    """Un singolo tentativo di download (usato da `scarica`, anche per la riprova)."""
    # Ripuliamo eventuali parziali di un tentativo interrotto, cosi yt-dlp
    # riparte pulito invece di accodarsi a un .part sbagliato.
    for p in work_dir.glob("scaricato.*"):
        p.unlink(missing_ok=True)

    cmd = _base_cmd(url, cookies, password) + [
        "-f", "bestaudio/best", "-o", str(work_dir / "scaricato.%(ext)s"),
        "--newline", "--", url,
    ]
    reporter.log("Scarico l'audio dal link...")
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, bufsize=1, creationflags=_NO_WINDOW)
    # L'output di yt-dlp lo legge un THREAD a parte che lo mette in coda. Il ciclo
    # principale la controlla ogni ~0,5s e a ogni giro verifica l'annullo: cosi'
    # l'Annulla resta REATTIVO anche quando yt-dlp e' muto a lungo (YouTube lento/
    # throttling). Prima il ciclo si bloccava in `for line in proc.stdout` in attesa di
    # una riga, e l'annullo (e la barra) restavano fermi finche' non ne arrivava una.
    righe: "queue.Queue" = queue.Queue()

    def _leggi_output():
        try:
            for line in proc.stdout:  # type: ignore[union-attr]
                righe.put(line)
        finally:
            righe.put(None)   # sentinella: output finito

    threading.Thread(target=_leggi_output, daemon=True).start()
    coda_errori: list[str] = []
    ultimo_decile = -1    # progresso loggato solo ogni ~10% (la barra resta fluida)
    try:
        while True:
            if reporter.interrotto():
                proc.terminate()
                raise Interrotto()
            try:
                line = righe.get(timeout=0.5)
            except queue.Empty:
                continue      # yt-dlp muto: ricontrollo l'annullo e riaspetto
            if line is None:
                break         # output finito
            line = line.rstrip()
            if line:
                coda_errori.append(line)
                if len(coda_errori) > 15:
                    coda_errori.pop(0)
            m = re.search(r"\[download\]\s+([0-9.]+)%", line)
            if m:
                try:
                    pct = float(m.group(1))
                except ValueError:
                    continue
                avanzamento(min(1.0, pct / 100.0))     # barra: ogni aggiornamento
                decile = int(pct // 10) * 10            # log: solo al cambio di decina
                if decile > ultimo_decile:
                    ultimo_decile = decile
                    reporter.log(f"Scarico l'audio… {decile}%")
    finally:
        proc.wait()

    files = _scaricati_completi(work_dir)
    if proc.returncode != 0 or not files:
        testo = "\n".join(coda_errori).lower()
        if e_webex_diretto(url):
            # Il link diretto porta il permesso dentro: se non va e' quasi sempre scaduto
            # (misurato: un link di una settimana prima → 403 "Invalid request").
            msg = Messaggio("Il link diretto di Webex è scaduto o non è valido: ricopialo dal browser "
                            "(F12 → Rete → m3u8) e aggiungi di nuovo la lezione.", "py.dl.webexdirect")
        elif e_webex(url):
            msg = Messaggio("Non riesco a scaricare da Webex. I cookie potrebbero essere scaduti "
                            "(riesportali) o il video è protetto da password.", "py.dl.webex")
        elif "sign in" in testo or "login" in testo or "private" in testo:
            msg = Messaggio("Il video è privato o richiede l'accesso: non posso scaricarlo.", "py.dl.private")
        elif "unsupported url" in testo or "no video" in testo:
            msg = Messaggio("Questo link non è supportato per il download.", "py.dl.unsupported")
        else:
            msg = Messaggio("Non sono riuscito a scaricare l'audio dal link (controlla il link e la "
                            "connessione).", "py.dl.generic")
        raise DownloadFallito(msg)

    avanzamento(1.0)
    return files[0]


def valida_cookies(path: str) -> tuple[bool, str]:
    """Controllo di forma del file cookies.txt (livelli 1-2; il 3 e' il download).

    1) e' un file di cookie in formato Netscape? 2) contiene voci di webex.com?
    Il "funziona davvero" si scopre solo al download (cookie scaduti ecc.)."""
    try:
        testo = Path(path).read_text(encoding="utf-8", errors="replace")
    except Exception:
        return False, Messaggio("Non riesco a leggere il file.", "py.cookie.unreadable")
    # Righe-cookie vere = quelle con >=7 campi separati da TAB (incluse le
    # '#HttpOnly_...', che hanno i tab; i commenti normali non hanno tab).
    righe_cookie = [r.split("\t") for r in testo.splitlines()
                    if "\t" in r and len(r.split("\t")) >= 7]
    formato_ok = ("# Netscape HTTP Cookie File" in testo) or bool(righe_cookie)
    if not formato_ok:
        return False, Messaggio("Questo non è un file di cookie valido (serve il formato Netscape, "
                                "non un .txt qualsiasi).", "py.cookie.format")
    # 'webex.com' o 'polimi.it' (RecMan) deve stare nel CAMPO DOMINIO (il primo)
    # di una riga-cookie, non comparire da qualche parte nel testo.
    ha_webex_o_polimi = any(
        ("webex.com" in cols[0].lower()) or ("polimi.it" in cols[0].lower())
        for cols in righe_cookie
    )
    if not ha_webex_o_polimi:
        return False, Messaggio("Nel file non ci sono cookie di Webex: esportali mentre sei dentro "
                                "Webex (sulla pagina della registrazione).", "py.cookie.nowebex")
    return True, ""
