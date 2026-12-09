"""Web-UI: Setup, Tagging-Steuerung, Suche, Slideshow, Random Play."""
from __future__ import annotations

import argparse
import json
import logging
import os
import random
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from common import (DATA_DIR, connect, db_path, decode_surrogates, init_db,
                    load_config, load_manual_tags, load_synonyms,
                    natural_key, normalize_tags, optimize_db, thumb_path)


def _safe(s: str | None) -> str:
    """Macht beliebige Strings JSON-tauglich (lone surrogates -> ?)."""
    if not s:
        return s or ""
    try:
        s.encode("utf-8")
        return s
    except UnicodeEncodeError:
        return s.encode("utf-8", errors="replace").decode("utf-8")

HERE = Path(__file__).resolve().parent
SETTINGS_PATH = HERE / "settings.json"
LOG_PATH = HERE / "mediasearch.log"

# ---------- logging ----------
logger = logging.getLogger("mediasearch")
logger.setLevel(logging.INFO)
_fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
_sh = logging.StreamHandler(sys.stderr); _sh.setFormatter(_fmt); logger.addHandler(_sh)
_fh = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3,
                          encoding="utf-8", errors="replace")
_fh.setFormatter(_fmt); logger.addHandler(_fh)
logger.propagate = False

class SafeJSONResponse(JSONResponse):
    """JSON-Response, die mit lone surrogates und sonstigen invalid-utf8-
    Zeichen in strings umgeht. Notwendig fuer Filenames mit defekter
    Encoding (cp1252-on-utf8 etc.)."""
    def render(self, content: Any) -> bytes:
        return json.dumps(
            content,
            ensure_ascii=False,
            allow_nan=False,
            indent=None,
            separators=(",", ":"),
            default=str,
        ).encode("utf-8", errors="replace")


app = FastAPI(title="mediasearch", default_response_class=SafeJSONResponse)

# ---------- settings ----------

def default_settings() -> dict[str, Any]:
    cfg = load_config()
    return {
        "root":         "",
        "endpoint":     cfg.get("llm", {}).get("endpoint", "http://localhost:8000/v1"),
        "model":        cfg.get("llm", {}).get("model", "qwen-vl"),
        "api_key":      cfg.get("llm", {}).get("api_key", ""),
        "workers":      int(cfg.get("tag", {}).get("workers", 4)),
        "limit":        cfg.get("tag", {}).get("limit"),
        "retry_errors": bool(cfg.get("tag", {}).get("retry_errors", False)),
        "retag":        False,
        "only":         "",
    }


def _exc_msg(e: BaseException) -> str:
    """Make a non-empty, useful error string from any exception."""
    msg = str(e) or repr(e)
    name = type(e).__name__
    out = f"{name}: {msg}".strip()
    # OpenAI-spezifische Felder, falls vorhanden
    for attr in ("status_code", "code", "param", "type"):
        v = getattr(e, attr, None)
        if v not in (None, ""):
            out += f" [{attr}={v}]"
    body = getattr(e, "body", None) or getattr(e, "response", None)
    if body is not None:
        try:
            txt = body.text if hasattr(body, "text") else str(body)
            if txt and txt[:200] not in out:
                out += f" | body={txt[:200]}"
        except Exception:
            pass
    return out[:600] or f"{name}: <leere Fehlermeldung>"


PREFLIGHT_MODELS_TIMEOUT = 10.0
PREFLIGHT_CHAT_TIMEOUT   = 180.0   # erster Vision-Call kann >60s dauern (cold start)


def llm_preflight(endpoint: str, model: str, api_key: str) -> dict:
    """Schnelle Pruefung: erreichbar? Model bekannt? Mini-Chat moeglich?
    Returns {"ok": bool, "error": str|None, "available_models": list,
             "sample": str|None, "timings": {...}}."""
    t_total = time.time()
    timings: dict[str, float] = {}
    logger.info("llm_preflight start: endpoint=%s model=%s key=%s",
                endpoint or "<leer>", model or "<leer>",
                "set" if api_key else "<leer>")
    if not endpoint:
        return {"ok": False, "error": "endpoint leer", "available_models": [],
                "sample": None, "timings": timings}
    if not model:
        return {"ok": False, "error": "model leer", "available_models": [],
                "sample": None, "timings": timings}
    try:
        from openai import OpenAI
    except Exception as e:
        msg = f"openai SDK Import fehlgeschlagen: {_exc_msg(e)}"
        logger.error(msg)
        return {"ok": False, "error": msg, "available_models": [],
                "sample": None, "timings": timings}
    try:
        client = OpenAI(base_url=endpoint, api_key=api_key or "EMPTY",
                        timeout=PREFLIGHT_CHAT_TIMEOUT)
    except Exception as e:
        msg = f"OpenAI-Client Konstruktion fehlgeschlagen: {_exc_msg(e)}"
        logger.error(msg)
        return {"ok": False, "error": msg, "available_models": [],
                "sample": None, "timings": timings}

    available: list[str] = []
    models_err: str | None = None
    t0 = time.time()
    logger.info("llm_preflight: GET /models (timeout=%.0fs)", PREFLIGHT_MODELS_TIMEOUT)
    try:
        ml = client.with_options(timeout=PREFLIGHT_MODELS_TIMEOUT).models.list()
        if hasattr(ml, "data"):
            available = [m.id for m in ml.data][:50]
        timings["models_s"] = round(time.time() - t0, 2)
        logger.info("llm_preflight: /models ok in %.2fs (%d eintraege: %s)",
                    timings["models_s"], len(available),
                    ", ".join(available[:5]))
    except Exception as e:
        models_err = _exc_msg(e)
        timings["models_s"] = round(time.time() - t0, 2)
        logger.warning("llm_preflight: /models fehlgeschlagen nach %.2fs: %s",
                       timings["models_s"], models_err)

    t0 = time.time()
    logger.info("llm_preflight: POST chat/completions model=%s (timeout=%.0fs) "
                "- 1. Aufruf kann durch Modell-Warmup laenger dauern",
                model, PREFLIGHT_CHAT_TIMEOUT)
    try:
        resp = client.chat.completions.create(
            model=model,
            messages=[{"role": "user", "content": "ping"}],
            max_tokens=4, temperature=0,
        )
        timings["chat_s"] = round(time.time() - t0, 2)
        timings["total_s"] = round(time.time() - t_total, 2)
        sample = (resp.choices[0].message.content or "")[:80]
        logger.info("llm_preflight: chat ok in %.2fs, sample=%r",
                    timings["chat_s"], sample)
        return {"ok": True, "error": None, "available_models": available,
                "sample": sample, "timings": timings}
    except Exception as e:
        timings["chat_s"] = round(time.time() - t0, 2)
        timings["total_s"] = round(time.time() - t_total, 2)
        msg = _exc_msg(e)
        logger.error("llm_preflight: chat fehlgeschlagen nach %.2fs: %s",
                     timings["chat_s"], msg)
        logger.debug("traceback:\n%s", traceback.format_exc())
        if available and model not in available:
            msg += f" | model '{model}' nicht in /models. Verfuegbar: {', '.join(available[:8])}"
        elif not available and models_err:
            msg += f" | /models auch nicht erreichbar: {models_err}"
        return {"ok": False, "error": msg, "available_models": available,
                "sample": None, "timings": timings}


def all_endpoints() -> list[dict]:
    """Liefert ALLE konfigurierten Endpoints (mit enabled-Flag)."""
    s = load_settings()
    cfg = load_config().get("llm", {})
    disabled = set(s.get("disabled_endpoints", []))
    multi_cfg = cfg.get("endpoints")
    if isinstance(multi_cfg, list) and multi_cfg:
        out = []
        for i, ep in enumerate(multi_cfg):
            label = ep.get("label", f"ep{i}")
            out.append({
                "endpoint": ep.get("endpoint", ""),
                "model":    ep.get("model", ""),
                "api_key":  ep.get("api_key", ""),
                "label":    label,
                "enabled":  label not in disabled,
            })
        return out
    # Fallback: einzelner Block aus settings/config
    label = "ep0"
    return [{
        "endpoint": s.get("endpoint", "") or cfg.get("endpoint", ""),
        "model":    s.get("model", "")    or cfg.get("model", ""),
        "api_key":  s.get("api_key", "")  or cfg.get("api_key", ""),
        "label":    label,
        "enabled":  label not in disabled,
    }]


def configured_endpoints() -> list[dict]:
    """Liefert nur die AKTIVEN Endpoints (filtert disabled raus)."""
    return [ep for ep in all_endpoints() if ep.get("enabled", True)]


@app.get("/api/endpoints")
def api_endpoints_list() -> dict:
    return {"endpoints": all_endpoints()}


@app.post("/api/endpoints/toggle")
def api_endpoints_toggle(payload: dict) -> dict:
    label = str(payload.get("label", "")).strip()
    enabled = bool(payload.get("enabled", True))
    if not label:
        raise HTTPException(400, "label fehlt")
    s = load_settings()
    disabled = set(s.get("disabled_endpoints", []))
    if enabled:
        disabled.discard(label)
    else:
        disabled.add(label)
    s["disabled_endpoints"] = sorted(disabled)
    save_settings(s)
    logger.info("endpoint %s -> %s", label, "enabled" if enabled else "DISABLED")
    return {"ok": True, "disabled": sorted(disabled)}


@app.post("/api/llm/check")
def api_llm_check(payload: dict | None = None) -> dict:
    """Prueft EINEN Endpoint (aus payload) oder ALLE konfigurierten."""
    payload = payload or {}
    if payload.get("endpoint"):
        # einzelner Test mit explizit uebergebenen Werten
        try:
            return llm_preflight(
                str(payload["endpoint"]).strip(),
                str(payload.get("model","")).strip(),
                str(payload.get("api_key","")).strip(),
            )
        except Exception as e:
            return {"ok": False, "error": f"interner Fehler: {_exc_msg(e)}",
                    "available_models": [], "sample": None}
    # alle konfigurierten testen
    eps = configured_endpoints()
    results = []
    for ep in eps:
        try:
            r = llm_preflight(ep["endpoint"], ep["model"], ep["api_key"])
        except Exception as e:
            r = {"ok": False, "error": f"interner Fehler: {_exc_msg(e)}",
                 "available_models": [], "sample": None}
        r["endpoint"] = ep["endpoint"]
        r["model"]    = ep["model"]
        r["label"]    = ep["label"]
        results.append(r)
    all_ok = all(r.get("ok") for r in results)
    return {"ok": all_ok, "endpoints": results}

def load_settings() -> dict[str, Any]:
    s = default_settings()
    if SETTINGS_PATH.exists():
        try:
            s.update(json.loads(SETTINGS_PATH.read_text(encoding="utf-8")))
        except Exception:
            pass
    return s

def save_settings(s: dict[str, Any]) -> None:
    SETTINGS_PATH.write_text(json.dumps(s, indent=2), encoding="utf-8")

def current_root() -> Optional[Path]:
    s = load_settings()
    r = s.get("root", "").strip()
    if not r:
        return None
    p = Path(r).expanduser().resolve()
    if not p.is_dir():
        return None
    init_db(p)  # memoized, cheap nach erstem Call
    return p

def require_root() -> Path:
    r = current_root()
    if r is None:
        raise HTTPException(400, "kein Wurzelverzeichnis gesetzt")
    init_db(r)
    return r

# ---------- tagger subprocess ----------

class Tagger:
    def __init__(self) -> None:
        self.proc: Optional[subprocess.Popen] = None
        self.log: deque[str] = deque(maxlen=2000)
        self.log_total: int = 0      # absoluter Lifetime-Counter (steigt monoton)
        self.lock = threading.Lock()
        self.started_at = 0.0
        self.cmd_str = ""

    def is_running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None

    def start(self, settings: dict[str, Any]) -> None:
        with self.lock:
            if self.is_running():
                raise HTTPException(409, "tagger laeuft bereits")
            root = settings.get("root", "").strip()
            if not root or not Path(root).expanduser().is_dir():
                raise HTTPException(400, "ungueltiges Wurzelverzeichnis")
            cmd = [sys.executable, "-u", str(HERE / "tag.py"),
                   str(Path(root).expanduser())]
            # Endpoint-Args nur senden wenn KEINE Multi-Endpoint-Konfig aktiv -
            # sonst wuerde der CLI-Override die Mehrfach-Endpoints aus
            # config.toml/settings.json verdraengen.
            multi = isinstance(load_config().get("llm", {}).get("endpoints"), list) \
                    and len(load_config().get("llm", {}).get("endpoints") or []) > 0
            if not multi:
                if settings.get("endpoint"): cmd += ["--endpoint", settings["endpoint"]]
                if settings.get("model"):    cmd += ["--model",    settings["model"]]
                if settings.get("api_key"):  cmd += ["--api-key",  settings["api_key"]]
            if settings.get("workers"):  cmd += ["--workers",  str(int(settings["workers"]))]
            lim = settings.get("limit")
            if lim not in (None, "", 0): cmd += ["--limit", str(int(lim))]
            if settings.get("retry_errors"): cmd += ["--retry-errors"]
            if settings.get("retag"):    cmd += ["--retag"]
            if settings.get("scan_only"):cmd += ["--scan-only"]
            if settings.get("only"):     cmd += ["--only",  settings["only"]]
            self._spawn_locked(cmd)

    def start_dedupe(self, settings: dict[str, Any], opts: dict[str, Any]) -> None:
        """Startet dedupe.py als Subprozess (nutzt denselben Log/Slot wie der
        Tagger - beides schreibt in die DB, deshalb darf nur eines laufen).
        opts: {'all': bool, 'only': 'image'|'video'|''}"""
        with self.lock:
            if self.is_running():
                raise HTTPException(409, "tagger/dedupe laeuft bereits")
            root = settings.get("root", "").strip()
            if not root or not Path(root).expanduser().is_dir():
                raise HTTPException(400, "ungueltiges Wurzelverzeichnis")
            cmd = [sys.executable, "-u", str(HERE / "dedupe.py"),
                   str(Path(root).expanduser())]
            if opts.get("all"):  cmd += ["--all"]
            only = opts.get("only")
            if only in ("image", "video"): cmd += ["--only", only]
            self._spawn_locked(cmd)

    def _spawn_locked(self, cmd: list[str]) -> None:
        """Caller haelt self.lock. Buffer leeren, Subprozess starten,
        Reader-Thread anwerfen."""
        self.log.clear()
        self.log_total = 0
        self._append_line(f"$ {' '.join(cmd)}")
        self.cmd_str = " ".join(cmd)
        self.proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, bufsize=1, encoding="utf-8", errors="replace",
        )
        self.started_at = time.time()
        threading.Thread(target=self._reader, args=(self.proc,), daemon=True).start()

    def _append_line(self, line: str) -> None:
        # WICHTIG: log_total ist Lifetime-Counter, deque rotiert bei maxlen.
        self.log.append(line)
        self.log_total += 1

    def _reader(self, proc: subprocess.Popen) -> None:
        assert proc.stdout
        for line in proc.stdout:
            self._append_line(line.rstrip("\n"))
        rc = proc.wait()
        self._append_line(f"-- tagger exited rc={rc} --")

    def stop(self) -> None:
        with self.lock:
            if not self.is_running():
                return
            assert self.proc
            self._append_line("-- stop requested --")
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()

    def tail(self, since: int = 0) -> tuple[list[str], int]:
        """`since` ist ABSOLUTER Lifetime-Counter (was Client zuletzt sah).
        Wir liefern alle Zeilen mit Position >= since, capped durch deque-Inhalt.
        Wenn Client weit zurueckhaengt und Zeilen schon ueberrollt sind,
        bekommt er was noch in der deque ist."""
        all_lines = list(self.log)
        n = len(all_lines)
        first_in_buffer = self.log_total - n   # absolute idx der ersten Zeile in deque
        if since < first_in_buffer:
            since = first_in_buffer            # client hat Zeilen verpasst
        start = since - first_in_buffer
        if start < 0: start = 0
        if start > n: start = n
        return all_lines[start:], self.log_total


tagger = Tagger()

# ---------- view tracking ----------

# Zaehlt bei jeder Aenderung an gesehen/Nutzungsdauer/Favorit hoch. Der
# Browser pollt /api/viewstamp und laedt die aktuelle Seite neu, sobald sich
# etwas getan hat - sonst bliebe z.B. das "NEU"-Badge stehen, obwohl mpv das
# Video laengst als gesehen gemeldet hat (der Browser bekommt davon nichts mit).
_VIEW_STAMP = 0


def _bump_view_stamp() -> None:
    global _VIEW_STAMP
    _VIEW_STAMP += 1


def _invalidate_view_caches() -> None:
    """Wirft sortierte ID-Listen weg, deren Reihenfolge/Inhalt von
    Anzeige-Daten abhaengt (seen-Filter aktiv oder Nutzungsdauer-Sortierung)."""
    _bump_view_stamp()
    for key in list(_SORTED_IDS_CACHE.keys()):
        seen, order = key[2], key[4]
        if seen or order == "watched_desc":
            _SORTED_IDS_CACHE.pop(key, None)


def _seen_filter(seen: str, min_watch: float = 0.0) -> tuple[str, list]:
    """SQL-WHERE-Fragment + params fuer den Anzeige-Status-Filter.
    seen: '' alle | 'unseen' nie gezeigt | 'seen' schon gezeigt |
          'seen_min' Nutzungsdauer > min_watch Sekunden (faktisch Videos)."""
    if seen == "unseen":
        return "f.viewed_at=0", []
    if seen == "seen":
        return "f.viewed_at>0", []
    if seen == "seen_min":
        return "f.watch_seconds>?", [float(min_watch)]
    return "", []


def mark_viewed(root: Path, ids: list[int]) -> int:
    """Vermerkt 'wurde gezeigt': viewed_at=jetzt, view_count+1."""
    if not ids:
        return 0
    now = time.time()
    conn = connect(root)
    try:
        ph = ",".join("?" * len(ids))
        cur = conn.execute(
            f"UPDATE files SET viewed_at=?, view_count=view_count+1 "
            f"WHERE id IN ({ph})", [now, *ids])
        conn.commit()
        changed = cur.rowcount
    finally:
        conn.close()
    _invalidate_view_caches()
    return changed


def add_watch_time(root: Path, file_id: int, seconds: float) -> None:
    """Addiert Nutzungsdauer (Videos: mpv-Start bis Esc) auf watch_seconds."""
    conn = connect(root)
    try:
        conn.execute(
            "UPDATE files SET watch_seconds=watch_seconds+? WHERE id=?",
            (seconds, file_id))
        conn.commit()
    finally:
        conn.close()
    _invalidate_view_caches()


class PlayerManager:
    """Verwaltet externe Player-/Viewer-Prozesse (mpv, xdg-open, ...).

    Loest zwei Leaks:
      1. STAPELN: ein neuer Vollbild-Player (mpv) beendet den vorherigen,
         statt dass sich endlos loopende Instanzen aufhaeufen und das
         System mit Video-Dekodierung auslasten.
      2. ZOMBIES/THREADS: EIN Reaper-Thread pollt alle Prozesse, reaped
         beendete (kein <defunct>, kein Thread-pro-Video) und schreibt die
         Nutzungsdauer beendeter Video-Player in die DB - auch wenn sie
         durch einen Nachfolger beendet wurden (elapsed = Anschauzeit)."""

    REAP_INTERVAL = 2.0

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.entries: list[dict] = []   # {proc, file_id, started, track, fg}
        self._reaper_on = False

    def _ensure_reaper(self) -> None:
        if self._reaper_on:
            return
        self._reaper_on = True
        threading.Thread(target=self._reap_loop, daemon=True).start()

    def _reap_loop(self) -> None:
        while True:
            time.sleep(self.REAP_INTERVAL)
            try:
                self.reap()
            except Exception as e:
                logger.error("player reaper: %s", e)

    def reap(self) -> None:
        """Beendete Prozesse einsammeln + Watch-Time buchen."""
        finished: list[dict] = []
        with self.lock:
            still = []
            for e in self.entries:
                if e["proc"].poll() is None:
                    still.append(e)
                else:
                    finished.append(e)
            self.entries = still
        if not finished:
            return
        for e in finished:
            if e.get("vs"):              # Video-Abspielmodus: Rest buchen
                _vs_finish(e["vs"])
        root = current_root()
        for e in finished:
            if not e["track"] or root is None:
                continue
            elapsed = time.time() - e["started"]
            if elapsed < 1.0:        # Fehlstart/Launcher - nicht werten
                continue
            try:
                add_watch_time(root, e["file_id"], elapsed)
                logger.info("watch-time: id=%d +%.1fs", e["file_id"], elapsed)
            except Exception as ex:
                logger.error("watch-time update failed (id=%d): %s",
                             e["file_id"], ex)

    @staticmethod
    def _terminate(proc: subprocess.Popen) -> None:
        try:
            proc.terminate()
        except Exception:
            pass

    def launch(self, cmd: list[str], *, file_id: int | None = None,
               track: bool = False, foreground: bool = False,
               vs_sid: str | None = None) -> subprocess.Popen:
        """Startet cmd. foreground=True beendet vorher laufende Vollbild-
        Player (verhindert Stapeln). track=True misst die Laufzeit als
        Nutzungsdauer fuer file_id."""
        with self.lock:
            if foreground:
                for e in self.entries:
                    if e["fg"] and e["proc"].poll() is None:
                        self._terminate(e["proc"])
            # Player-stderr in mpv.log mitschreiben, damit man sieht WARUM ein
            # Player (z.B. mpv) sofort wieder schliesst - vorher ging das nach
            # /dev/null und der Fehler war unsichtbar.
            errf = subprocess.DEVNULL
            try:
                logp = HERE / "mpv.log"
                errf = open(logp, "a", buffering=1)
                errf.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} launch: "
                           f"{' '.join(cmd)} ===\n")
                errf.flush()
            except Exception:
                errf = subprocess.DEVNULL
            proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=errf)
            # Eltern-Handle schliessen (das Kind hat eine eigene Kopie).
            if errf is not subprocess.DEVNULL:
                try: errf.close()
                except Exception: pass
            self.entries.append({"proc": proc, "file_id": file_id,
                                 "started": time.time(), "track": track,
                                 "fg": foreground, "vs": vs_sid})
        self._ensure_reaper()
        return proc

    def stop_all(self) -> int:
        """Beendet ALLE verwalteten Player. Gibt Anzahl beendeter zurueck."""
        n = 0
        stopped: list[subprocess.Popen] = []
        with self.lock:
            for e in self.entries:
                if e["proc"].poll() is None:
                    self._terminate(e["proc"])
                    stopped.append(e["proc"])
                    n += 1
        # kurz aufs Ende warten, sonst findet reap() die Prozesse noch
        # laufend vor und gebucht wird erst vom Reaper-Thread
        deadline = time.time() + 2.0
        for proc in stopped:
            try:
                proc.wait(timeout=max(0.05, deadline - time.time()))
            except Exception:
                pass
        self.reap()   # sofort buchen + aufraeumen, nicht erst in 2s
        return n


players = PlayerManager()


@app.post("/api/players/stop")
def api_players_stop() -> dict:
    """Beendet alle laufenden Player/Viewer (mpv etc.)."""
    n = players.stop_all()
    logger.info("players/stop: %d beendet", n)
    return {"ok": True, "stopped": n}


@app.on_event("shutdown")
def _shutdown_players() -> None:
    """Beim Server-Stop alle Player beenden, damit nichts verwaist."""
    try:
        players.stop_all()
    except Exception:
        pass


@app.on_event("startup")
def _startup_warmup() -> None:
    """DB-Warmup (init_db, ggf. Migration + Index-Bau) im HINTERGRUND-Thread,
    damit der Server sofort erreichbar ist. Haengt am App-Lifecycle - laeuft
    also unter 'python serve.py' UND 'uvicorn serve:app'. Der erste
    DB-Request wartet ggf. kurz auf den init_db-Lock; /api/ping und
    /api/warmup bleiben derweil antwortbereit (keine DB)."""
    def _run() -> None:
        global _WARMUP_ERROR
        try:
            r = current_root()
            if r:
                logger.info("DB-Slot: %s", db_path(r))
                old_legacy = r / ".mediasearch"
                if old_legacy.exists():
                    logger.info("Hinweis: legacy %s kann geloescht werden "
                                "(neue DB liegt unter %s)", old_legacy, DATA_DIR)
                logger.info("DB-Warmup fertig")
        except Exception as e:
            _WARMUP_ERROR = _exc_msg(e)
            logger.warning("DB-Warmup fehlgeschlagen: %s", _WARMUP_ERROR)
    threading.Thread(target=_run, daemon=True).start()


@app.post("/api/viewed")
def api_viewed(payload: dict) -> dict:
    """Vermerkt fuer die uebergebenen IDs, dass sie angezeigt wurden
    (Slideshow ruft das pro gezeigtem Bild auf). payload: {ids: [int]}"""
    ids = [int(x) for x in (payload.get("ids") or [])]
    if not ids:
        raise HTTPException(400, "ids leer")
    root = require_root()
    changed = mark_viewed(root, ids)
    return {"ok": True, "changed": changed}

# ---------- API ----------

@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    return HTMLResponse((HERE / "index.html").read_text(encoding="utf-8"))

@app.get("/api/ping")
def api_ping() -> dict:
    """Superleichter Liveness-Check (keine DB) - fuer run.sh, damit der
    Browser-Start nicht an einem langsamen /api/stats auf grosser DB haengt."""
    return {"ok": True}


# Warmup-Status: wird vom Hintergrund-Thread in main() gesetzt. Erlaubt der
# UI, ein "Migration laeuft"-Banner zu zeigen statt beim ersten Request zu
# haengen. None = laeuft noch/kein Fehler.
_WARMUP_ERROR: Optional[str] = None


@app.get("/api/warmup")
def api_warmup() -> dict:
    """Sagt, ob die DB des aktuellen Roots bereit ist - OHNE die Migration
    auszuloesen (liest Root aus settings.json direkt + db_ready-Memo)."""
    from common import db_ready
    s = load_settings()
    r = (s.get("root") or "").strip()
    if not r:
        return {"ready": True, "no_root": True}
    p = Path(r).expanduser()
    try:
        p = p.resolve()
    except Exception:
        pass
    if not p.is_dir():
        # ungueltiger/nicht gemounteter Root -> es wird nichts migriert
        return {"ready": True, "invalid_root": True, "root": str(p)}
    return {"ready": db_ready(p), "root": str(p), "error": _WARMUP_ERROR}

@app.get("/api/settings")
def api_get_settings() -> dict:
    s = load_settings()
    s["api_key_set"] = bool(s.get("api_key"))
    s.pop("api_key", None)  # don't expose key to UI
    return s

@app.post("/api/settings")
def api_set_settings(payload: dict) -> dict:
    cur = load_settings()
    old_root = (cur.get("root") or "").strip()
    allowed = {"root","endpoint","model","api_key","workers","limit",
               "retry_errors","retag","only"}
    for k in allowed:
        if k in payload:
            cur[k] = payload[k]
    # normalize
    if cur.get("limit") in ("", None): cur["limit"] = None
    else:
        try: cur["limit"] = int(cur["limit"])
        except Exception: cur["limit"] = None
    cur["workers"] = int(cur.get("workers") or 4)
    cur["retry_errors"] = bool(cur.get("retry_errors"))
    cur["retag"] = bool(cur.get("retag"))
    cur["only"] = cur.get("only") or ""
    save_settings(cur)
    # Root gewechselt? Dann die nicht-root-spezifischen Caches leeren, sonst
    # koennten gecachte ID-Listen/Stats vom alten Wurzelverzeichnis kurz
    # weiterbedient werden (-> falsche/leere Treffer fuer bis zu 60s).
    new_root = (cur.get("root") or "").strip()
    if new_root != old_root:
        _SORTED_IDS_CACHE.clear()
        _STATS_CACHE["data"] = None
        logger.info("root gewechselt (%s -> %s), caches geleert",
                    old_root or "<leer>", new_root or "<leer>")
    # init db on new root
    if cur.get("root"):
        p = Path(cur["root"]).expanduser()
        if p.is_dir():
            init_db(p.resolve())
    return {"ok": True}

@app.get("/api/listdir")
def api_listdir(path: str = "") -> dict:
    """Server-side directory browser. path empty -> $HOME."""
    p = Path(path).expanduser() if path else Path.home()
    try:
        p = p.resolve()
    except Exception:
        raise HTTPException(400, "bad path")
    if not p.is_dir():
        raise HTTPException(400, "not a directory")
    entries = []
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            if child.name.startswith("."):
                continue
            try:
                if child.is_dir():
                    entries.append({"name": child.name, "path": str(child)})
            except OSError:
                continue
    except PermissionError:
        raise HTTPException(403, "permission denied")
    return {"path": str(p), "parent": str(p.parent), "entries": entries}

def _builtin_default_prompt() -> str:
    """Eingebauter Default-Prompt (aus prompt.default.txt, im Repo)."""
    f = HERE / "prompt.default.txt"
    try:
        if f.is_file():
            t = f.read_text(encoding="utf-8")
            if t.strip():
                return t
    except OSError:
        pass
    return ""


def _global_prompt() -> str:
    """Globaler Prompt: prompt.txt neben tag.py, sonst der Default."""
    f = HERE / "prompt.txt"
    try:
        if f.is_file():
            t = f.read_text(encoding="utf-8")
            if t.strip():
                return t
    except OSError:
        pass
    return _builtin_default_prompt()


@app.get("/api/prompt")
def api_get_prompt() -> dict:
    """Liefert den fuer das aktuelle Wurzelverzeichnis wirksamen Tag-Prompt.
    is_custom=True -> dieser Root hat einen eigenen Prompt (Override)."""
    from common import prompt_path
    glob = _global_prompt()
    root = current_root()
    if root is None:
        return {"text": glob, "is_custom": False, "source": "global",
                "default_text": glob, "no_root": True}
    pp = prompt_path(root)
    root_txt = ""
    if pp.is_file():
        try:
            root_txt = pp.read_text(encoding="utf-8")
        except OSError:
            root_txt = ""
    is_custom = bool(root_txt.strip())
    return {
        "text": root_txt if is_custom else glob,
        "is_custom": is_custom,
        "source": "root" if is_custom else "global",
        "default_text": glob,
    }


@app.post("/api/prompt")
def api_set_prompt(payload: dict) -> dict:
    """Setzt/entfernt den pro-Root-Prompt-Override.
    {text: str}  -> als Override fuer das aktuelle Wurzelverzeichnis speichern.
    {reset: true} oder leerer Text -> Override entfernen (wieder global/Default).
    Greift beim naechsten Tagger-Start (kein Server-Neustart noetig)."""
    from common import prompt_path
    root = require_root()
    pp = prompt_path(root)
    text = str(payload.get("text") or "")
    if payload.get("reset") or not text.strip():
        try:
            pp.unlink(missing_ok=True)
        except OSError as e:
            raise HTTPException(500, f"konnte Override nicht entfernen: {e}")
        logger.info("prompt: root-override entfernt (%s)", root)
        return {"ok": True, "is_custom": False}
    try:
        pp.write_text(text, encoding="utf-8")
    except OSError as e:
        raise HTTPException(500, f"konnte Prompt nicht speichern: {e}")
    logger.info("prompt: root-override gespeichert (%s, %d zeichen)", root, len(text))
    return {"ok": True, "is_custom": True}


@app.get("/api/tags/manual")
def api_manual_tags() -> dict:
    """Liefert die in manual_tags.json definierten Gruppen + Tags."""
    return {"groups": load_manual_tags()}


@app.post("/api/tags/apply")
def api_tags_apply(payload: dict) -> dict:
    """Fuegt einen MANUELLEN Tag an mehrere Files an oder entfernt ihn.
    Schreibt in 'manual_tags' - LLM-Re-Tagging fasst die nicht an.
    payload: {ids: [int], tag: str, action: 'add'|'remove'}"""
    ids = [int(x) for x in (payload.get("ids") or [])]
    tag = str(payload.get("tag") or "").strip().lower()
    action = str(payload.get("action") or "add").lower()
    if not ids:
        raise HTTPException(400, "ids leer")
    if not tag:
        raise HTTPException(400, "tag leer")
    if action not in ("add", "remove"):
        raise HTTPException(400, "action muss 'add' oder 'remove' sein")
    canon, changed = _apply_manual_tag(require_root(), ids, tag, action)
    logger.info("tags/apply action=%s tag=%s ids=%d changed=%d",
                action, canon, len(ids), changed)
    return {"ok": True, "tag": canon, "action": action,
            "selected": len(ids), "changed": changed}


def _apply_manual_tag(root: Path, ids: list[int], tag: str,
                      action: str = "add") -> tuple[str, int]:
    """Haengt einen MANUELLEN Tag an (bzw. entfernt ihn). Gemeinsam genutzt
    von /api/tags/apply und der Favoriten-Taste im Video-Abspielmodus.
    Gibt (kanonischer Tag, Anzahl geaenderter Files) zurueck."""
    syn = load_synonyms()
    tag = tag.strip().lower()
    canon = syn.get(tag, tag)
    conn = connect(root)
    changed = 0
    try:
        placeholders = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, manual_tags FROM files WHERE id IN ({placeholders})",
            ids,
        ).fetchall()
        updates = []
        for r in rows:
            current = [t.strip() for t in (r["manual_tags"] or "").split(",") if t.strip()]
            if action == "add":
                if canon not in current:
                    current.append(canon)
                    updates.append((", ".join(current), r["id"]))
            else:  # remove
                if canon in current:
                    new = [t for t in current if t != canon]
                    updates.append((", ".join(new), r["id"]))
        if updates:
            conn.executemany("UPDATE files SET manual_tags=? WHERE id=?", updates)
            conn.commit()
            changed = len(updates)
    finally:
        conn.close()
    return canon, changed


@app.post("/api/normalize")
def api_normalize() -> dict:
    """Wendet synonyms.json auf alle existierenden Tags in der DB an,
    ohne erneuten LLM-Aufruf. Schnell - reine SQL-Operation."""
    root = current_root()
    if root is None:
        raise HTTPException(400, "kein Wurzelverzeichnis gesetzt")
    syn = load_synonyms()
    if not syn:
        return {"ok": True, "scanned": 0, "changed": 0,
                "note": "synonyms.json leer oder nicht vorhanden"}
    conn = connect(root)
    changed = scanned = 0
    try:
        rows = conn.execute(
            "SELECT id, tags, manual_tags FROM files "
            "WHERE tags<>'' OR manual_tags<>''"
        ).fetchall()
        scanned = len(rows)
        updates: list[tuple[str, str, int]] = []
        for r in rows:
            old_a = [t.strip() for t in (r["tags"] or "").split(",") if t.strip()]
            old_m = [t.strip() for t in (r["manual_tags"] or "").split(",") if t.strip()]
            new_a = normalize_tags(old_a, syn)
            new_m = normalize_tags(old_m, syn)
            if new_a != old_a or new_m != old_m:
                updates.append((", ".join(new_a), ", ".join(new_m), r["id"]))
        if updates:
            conn.executemany(
                "UPDATE files SET tags=?, manual_tags=? WHERE id=?", updates)
            conn.commit()
            changed = len(updates)
    finally:
        conn.close()
    logger.info("normalize: gescannt=%d geaendert=%d (%d synonym-eintraege)",
                scanned, changed, len(syn))
    return {"ok": True, "scanned": scanned, "changed": changed,
            "synonyms": len(syn)}


@app.post("/api/tagger/start")
def api_tagger_start(payload: dict | None = None) -> dict:
    s = load_settings()
    skip_check = bool((payload or {}).get("skip_check"))
    logger.info("tagger/start angefordert (skip_check=%s, root=%s)",
                skip_check, s.get("root"))
    if not skip_check:
        eps = configured_endpoints()
        failed = []
        for ep in eps:
            chk = llm_preflight(ep["endpoint"], ep["model"], ep["api_key"])
            if not chk.get("ok"):
                failed.append({
                    "label":    ep["label"],
                    "endpoint": ep["endpoint"],
                    "model":    ep["model"],
                    "error":    _safe(chk.get("error") or "kein Detail"),
                })
        if failed:
            msg = "; ".join(f"[{f['label']} {f['endpoint']}@{f['model']}] {f['error']}"
                            for f in failed)
            logger.warning("tagger/start abgebrochen: %s", msg)
            raise HTTPException(
                status_code=422,
                detail={"stage": "preflight", "error": msg, "failed": failed},
            )
    tagger.start(s)
    logger.info("tagger gestartet")
    return {"ok": True}


@app.post("/api/retag-selected")
def api_retag_selected(payload: dict | None = None) -> dict:
    """Setzt die uebergebenen File-IDs auf status='pending' (tagged_at=0) zurueck
    und startet anschliessend den Tagger. Manuelle Tags (manual_tags) bleiben
    unangetastet - die werden beim Re-Tag mit den neuen LLM-Tags zusammengefuehrt.

    Body: {"ids": [<int>, ...], "skip_check": bool?}
    """
    ids = (payload or {}).get("ids") or []
    skip_check = bool((payload or {}).get("skip_check"))
    if not isinstance(ids, list) or not ids:
        raise HTTPException(400, "keine ids uebergeben")
    try:
        ids_int = [int(x) for x in ids]
    except (TypeError, ValueError):
        raise HTTPException(400, "ids muessen integer sein")
    root = require_root()
    conn = connect(root)
    try:
        ph = ",".join("?" * len(ids_int))
        cur = conn.execute(
            f"UPDATE files SET status='pending', tagged_at=0, started_at=0 "
            f"WHERE id IN ({ph})",
            ids_int,
        )
        conn.commit()
        changed = cur.rowcount
    finally:
        conn.close()
    logger.info("retag-selected: %d von %d ids auf pending zurueckgesetzt",
                changed, len(ids_int))

    # Tagger starten - nutzt dieselbe Pipeline wie /api/tagger/start.
    # Wichtig: weder --retag noch --limit setzen, damit nur die vorhandenen
    # pending-Files (also unsere gerade resetteten) verarbeitet werden.
    s = load_settings()
    s = {**s, "retag": False, "limit": None, "scan_only": False}
    if not skip_check:
        eps = configured_endpoints()
        failed = []
        for ep in eps:
            chk = llm_preflight(ep["endpoint"], ep["model"], ep["api_key"])
            if not chk.get("ok"):
                failed.append({
                    "label":    ep["label"],
                    "endpoint": ep["endpoint"],
                    "model":    ep["model"],
                    "error":    _safe(chk.get("error") or "kein Detail"),
                })
        if failed:
            msg = "; ".join(f"[{f['label']} {f['endpoint']}@{f['model']}] {f['error']}"
                            for f in failed)
            logger.warning("retag-selected: preflight fehlgeschlagen: %s", msg)
            raise HTTPException(
                status_code=422,
                detail={"stage": "preflight", "error": msg, "failed": failed,
                        "reset": changed},
            )
    tagger.start(s)
    return {"ok": True, "reset": changed, "requested": len(ids_int)}


@app.post("/api/dedupe/start")
def api_dedupe_start(payload: dict | None = None) -> dict:
    """Startet dedupe.py (Content-Hash + Perceptual-Hash berechnen).
    Body: {"all": bool?, "only": "image"|"video"|""}"""
    p = payload or {}
    s = load_settings()
    opts = {"all": bool(p.get("all")), "only": p.get("only") or ""}
    logger.info("dedupe/start angefordert root=%s opts=%s", s.get("root"), opts)
    tagger.start_dedupe(s, opts)
    return {"ok": True}


@app.post("/api/rescan")
def api_rescan() -> dict:
    """Nur Filesystem-Scan, kein LLM. Erkennt neue/geaenderte/umbenannte/
    geloeschte Files und gleicht die DB ab."""
    s = load_settings()
    s = {**s, "scan_only": True}
    logger.info("rescan angefordert root=%s", s.get("root"))
    tagger.start(s)
    return {"ok": True}

@app.post("/api/tagger/stop")
def api_tagger_stop() -> dict:
    tagger.stop()
    return {"ok": True}

@app.get("/api/tagger/log")
def api_tagger_log(since: int = 0) -> dict:
    lines, total = tagger.tail(since)
    return {
        "lines": lines,
        "total": total,
        "running": tagger.is_running(),
        "started_at": tagger.started_at,
        "cmd": tagger.cmd_str,
    }

_STATS_CACHE: dict = {"t": 0.0, "key": "", "data": None}
_STATS_TTL = 5.0   # s

# Cache fuer sortierte ID-Listen (path/oldest/newest...) - vermeidet
# wiederholtes Sortieren von 100k+ Eintraegen bei jedem locate-Call.
_SORTED_IDS_CACHE: dict = {}     # key=(q, type, order) -> {t, ids}
_SORTED_IDS_TTL = 60.0           # s

def _get_sorted_ids(conn, q: str, type_filter: str | None,
                    order: str, seen: str = "",
                    min_watch: float = 0.0) -> list[int]:
    """Liefert die ID-Liste in der gewaehlten Reihenfolge, gecached.
    Nur fuer deterministische Sortierungen sinnvoll (path/newest/oldest).
    seen: '' (alle) | 'unseen' | 'seen' | 'seen_min' (>min_watch s)."""
    key = (q.strip(), type_filter or "", seen or "", round(min_watch, 3), order)
    now = time.time()
    cached = _SORTED_IDS_CACHE.get(key)
    if cached and (now - cached["t"]) < _SORTED_IDS_TTL:
        return cached["ids"]
    where = ["f.status='done'"]
    params: list = []
    if type_filter:
        where.append("f.type=?"); params.append(type_filter)
    sc, sp = _seen_filter(seen, min_watch)
    if sc:
        where.append(sc); params.extend(sp)
    if order == "path":
        # sort_key ist vorberechnet + indexiert -> SQL-Order ist viel schneller
        # als Python-Sort. Falls sort_key NULL (Migration nicht durch),
        # fallback auf rel_path COLLATE NOCASE.
        if q.strip():
            match = fts_query(q)
            base = "files_fts MATCH ? AND " + " AND ".join(where)
            sql = ("SELECT f.id FROM files f "
                   "JOIN files_fts ON files_fts.rowid=f.id WHERE " + base +
                   " ORDER BY COALESCE(f.sort_key, lower(f.rel_path)) ASC")
            params = [match] + params
        else:
            sql = ("SELECT f.id FROM files f WHERE " + " AND ".join(where) +
                   " ORDER BY COALESCE(f.sort_key, lower(f.rel_path)) ASC")
        ids = [r["id"] for r in conn.execute(sql, params).fetchall()]
    else:
        order_map = {"newest": "f.mtime DESC", "oldest": "f.mtime ASC",
                     "size_desc": "f.size DESC", "size_asc": "f.size ASC",
                     "watched_desc": "f.watch_seconds DESC, f.viewed_at DESC",
                     "relevance": "f.id DESC"}
        clause = order_map.get(order, "f.id DESC")
        if q.strip():
            match = fts_query(q)
            base = "files_fts MATCH ? AND " + " AND ".join(where)
            sql = ("SELECT f.id FROM files f JOIN files_fts ON files_fts.rowid=f.id "
                   "WHERE " + base + " ORDER BY " + clause)
            params = [match] + params
        else:
            sql = "SELECT f.id FROM files f WHERE " + " AND ".join(where) + \
                  " ORDER BY " + clause
        rows = conn.execute(sql, params).fetchall()
        ids = [r["id"] for r in rows]
    _SORTED_IDS_CACHE[key] = {"t": now, "ids": ids}
    # Cache klein halten
    if len(_SORTED_IDS_CACHE) > 8:
        oldest = min(_SORTED_IDS_CACHE.items(), key=lambda kv: kv[1]["t"])
        _SORTED_IDS_CACHE.pop(oldest[0], None)
    return ids

@app.post("/api/db/optimize")
def api_db_optimize() -> dict:
    root = current_root()
    if root is None:
        raise HTTPException(400, "kein Wurzelverzeichnis")
    init_db(root)
    logger.info("db/optimize gestartet")
    t0 = time.time()
    res = optimize_db(root)
    res["elapsed_s"] = round(time.time() - t0, 2)
    logger.info("db/optimize fertig in %.2fs: %s", res["elapsed_s"], res)
    # Stats-Cache invalidieren
    _STATS_CACHE["data"] = None
    return {"ok": True, **res}


@app.get("/api/stats")
def api_stats() -> dict:
    root = current_root()
    if root is None:
        return {"total": 0, "by_type": {}, "no_root": True}
    # 5s-Cache - die UI pollt alle 5s, das war pro Call eine COUNT-Tabelle
    now = time.time()
    key = str(root)
    if (_STATS_CACHE["data"] is not None
            and _STATS_CACHE["key"] == key
            and now - _STATS_CACHE["t"] < _STATS_TTL):
        return _STATS_CACHE["data"]
    conn = connect(root)
    try:
        rows = conn.execute(
            "SELECT type, status, COUNT(*) c FROM files GROUP BY type, status"
        ).fetchall()
        out: dict[str, dict[str, int]] = {}
        for r in rows:
            out.setdefault(r["type"], {})[r["status"]] = r["c"]
        total = conn.execute("SELECT COUNT(*) c FROM files").fetchone()["c"]
        data = {"total": total, "by_type": out, "root": str(root)}
        _STATS_CACHE.update(t=now, key=key, data=data)
        return data
    finally:
        conn.close()

@app.get("/api/status")
def api_status() -> dict:
    root = current_root()
    if root is None:
        return {"no_root": True, "counts": {}, "processing": [],
                "recent_done": [], "recent_err": [], "rate_per_sec": 0,
                "eta_minutes": None, "now": time.time()}
    conn = connect(root)
    try:
        counts = {r["status"]: r["c"] for r in conn.execute(
            "SELECT status, COUNT(*) c FROM files GROUP BY status").fetchall()}
        def _row(r):
            d = dict(r)
            for k in ("rel_path", "tags", "error"):
                if k in d and isinstance(d[k], str):
                    d[k] = _safe(d[k])
            return d
        processing = [_row(r) for r in conn.execute(
            "SELECT id, rel_path, type, started_at FROM files "
            "WHERE status='processing' ORDER BY started_at LIMIT 20").fetchall()]
        recent_done = [_row(r) for r in conn.execute(
            "SELECT id, rel_path, type, tags, tagged_at FROM files "
            "WHERE status='done' AND tagged_at>0 "
            "ORDER BY tagged_at DESC LIMIT 10").fetchall()]
        recent_err = [_row(r) for r in conn.execute(
            "SELECT id, rel_path, error FROM files "
            "WHERE status='error' ORDER BY id DESC LIMIT 10").fetchall()]
        now = time.time()
        rate = conn.execute(
            "SELECT COUNT(*) c FROM files WHERE status='done' AND tagged_at > ?",
            (now - 60,)).fetchone()["c"] / 60.0
        pending_n = counts.get("pending", 0) + counts.get("processing", 0)
        eta_min = (pending_n / rate / 60.0) if rate > 0 else None
        return {"counts": counts, "processing": processing,
                "recent_done": recent_done, "recent_err": recent_err,
                "rate_per_sec": rate, "eta_minutes": eta_min, "now": now,
                "root": str(root)}
    finally:
        conn.close()

# ---------- search / files ----------

def fts_query(q: str) -> str:
    q = q.strip()
    if not q: return ""
    tokens = []
    for raw in q.split():
        if raw.startswith('"') and raw.endswith('"') and len(raw) > 2:
            tokens.append(raw); continue
        if raw.upper() in {"AND","OR","NOT"}:
            tokens.append(raw.upper()); continue
        clean = raw.replace('"','')
        if clean: tokens.append(f'"{clean}"*')
    return " ".join(tokens)

@app.get("/api/search")
def api_search(q: str = "", type: Optional[str] = None,
               limit: int = 200, offset: int = 0,
               order: str = "relevance", seen: str = "",
               min_watch: float = 0.0) -> dict:
    root = current_root()
    if root is None:
        return {"results": [], "no_root": True}
    init_db(root)
    limit = max(1, min(limit, 1000))
    conn = connect(root)
    try:
        type_filter = type if type in ("image", "video") else None
        seen = seen if seen in ("unseen", "seen", "seen_min") else ""

        # Schneller Pfad fuer deterministische Sortierungen: gecachte
        # ID-Liste nutzen, slicen, dann metadata fuer 80 Files holen
        # (statt 280k mit Custom-Collation zu sortieren).
        if order in ("path", "newest", "oldest", "size_desc", "size_asc",
                     "watched_desc"):
            ids = _get_sorted_ids(conn, q, type_filter, order, seen, min_watch)
            total = len(ids)
            page_ids = ids[offset:offset + limit]
            if not page_ids:
                return {"total": total, "offset": offset, "limit": limit,
                        "results": []}
            ph = ",".join("?" * len(page_ids))
            rows_raw = conn.execute(
                "SELECT id, rel_path, type, description, tags, manual_tags, "
                "       viewed_at, view_count, watch_seconds "
                f"FROM files WHERE id IN ({ph})", page_ids).fetchall()
            by_id = {r["id"]: r for r in rows_raw}
            def _split(s): return [_safe(t.strip()) for t in (s or "").split(",") if t.strip()]
            results = []
            for fid in page_ids:
                r = by_id.get(fid)
                if r is None:
                    continue
                results.append({
                    "id": r["id"], "path": _safe(r["rel_path"]),
                    "type": r["type"],
                    "description": _safe(r["description"]),
                    "tags": _split(r["tags"]),
                    "manual_tags": _split(r["manual_tags"]),
                    "viewed_at": r["viewed_at"] or 0,
                    "view_count": r["view_count"] or 0,
                    "watch_seconds": r["watch_seconds"] or 0,
                })
            return {"total": total, "offset": offset, "limit": limit,
                    "results": results}

        params: list = []
        where = ["f.status='done'"]
        if type_filter:
            where.append("f.type=?"); params.append(type_filter)
        sc, sp = _seen_filter(seen, min_watch)
        if sc:
            where.append(sc); params.extend(sp)
        order_map = {
            "random":    "RANDOM()",
            "relevance": None,   # nur bei Suche; sonst f.id DESC
        }
        order_clause = order_map.get(order, None)

        if q.strip():
            match = fts_query(q)
            base_where = "files_fts MATCH ? AND " + " AND ".join(where)
            count_params = [match] + params
            count_sql = ("SELECT COUNT(*) c FROM files f "
                         "JOIN files_fts ON files_fts.rowid=f.id WHERE " + base_where)
            sql = ("SELECT f.id, f.rel_path, f.type, f.description, "
                   "       f.tags, f.manual_tags, "
                   "       f.viewed_at, f.view_count, f.watch_seconds, "
                   "       bm25(files_fts) AS rank "
                   "FROM files f JOIN files_fts ON files_fts.rowid=f.id "
                   "WHERE " + base_where +
                   " ORDER BY " + (order_clause or "rank") +
                   " LIMIT ? OFFSET ?")
            params = [match] + params + [limit, offset]
        else:
            base_where = " AND ".join(where)
            count_params = list(params)
            count_sql = "SELECT COUNT(*) c FROM files f WHERE " + base_where
            sql = ("SELECT f.id, f.rel_path, f.type, f.description, "
                   "       f.tags, f.manual_tags, "
                   "       f.viewed_at, f.view_count, f.watch_seconds, "
                   "       0 AS rank FROM files f WHERE " + base_where +
                   " ORDER BY " + (order_clause or "f.id DESC") +
                   " LIMIT ? OFFSET ?")
            params += [limit, offset]
        total = conn.execute(count_sql, count_params).fetchone()["c"]
        rows = conn.execute(sql, params).fetchall()
        def _split(s): return [_safe(t.strip()) for t in (s or "").split(",") if t.strip()]
        return {"total": total, "offset": offset, "limit": limit,
                "results": [
            {"id": r["id"], "path": _safe(r["rel_path"]), "type": r["type"],
             "description": _safe(r["description"]),
             "tags": _split(r["tags"]),
             "manual_tags": _split(r["manual_tags"]),
             "viewed_at": r["viewed_at"] or 0,
             "view_count": r["view_count"] or 0,
             "watch_seconds": r["watch_seconds"] or 0}
            for r in rows]}
    finally:
        conn.close()

@app.get("/api/search/locate")
def api_search_locate(file_id: int, q: str = "",
                       type: Optional[str] = None,
                       order: str = "relevance", seen: str = "",
                       min_watch: float = 0.0,
                       max_scan: int = 200000) -> dict:
    """Findet die Position (offset) einer Datei in der aktuellen
    Suchergebnis-Reihenfolge. -1 wenn nicht enthalten."""
    root = current_root()
    if root is None:
        return {"offset": -1}
    init_db(root)
    if order == "random":
        # bei random ist locate sinnlos (jede Anfrage andere Reihenfolge)
        return {"offset": -1, "note": "random order has no fixed offsets"}
    type_filter = type if type in ("image", "video") else None
    seen = seen if seen in ("unseen", "seen", "seen_min") else ""
    conn = connect(root)
    try:
        ids = _get_sorted_ids(conn, q, type_filter, order, seen, min_watch)
        # Schnelle Suche per Index-Lookup statt linearer Iteration
        for i, row_id in enumerate(ids):
            if row_id == file_id:
                return {"offset": i, "total_scanned": len(ids)}
        return {"offset": -1, "total_scanned": len(ids)}
    finally:
        conn.close()


@app.get("/api/search/ids")
def api_search_ids(q: str = "", type: Optional[str] = None,
                   order: str = "relevance", seen: str = "",
                   min_watch: float = 0.0,
                   max_results: int = 1000000) -> dict:
    """Liefert ALLE matchenden Items (leichtgewichtig: id+path+type).
    Fuer Slideshow ueber die ganze Treffermenge."""
    root = current_root()
    if root is None:
        return {"items": [], "no_root": True}
    init_db(root)
    # Hard-Cap auf 2 Mio - schuetzt vor Memory-Explosion, sonst praktisch
    # nie limitierend (280k Files = ~33MB JSON, weit unter 2M)
    max_results = max(1, min(int(max_results), 2000000))
    conn = connect(root)
    try:
        params: list = []
        where = ["f.status='done'"]
        if type in ("image","video"):
            where.append("f.type=?"); params.append(type)
        sc, sp = _seen_filter(seen if seen in ("unseen","seen","seen_min") else "",
                              min_watch)
        if sc:
            where.append(sc); params.extend(sp)
        order_map = {
            "newest":    "f.mtime DESC",
            "oldest":    "f.mtime ASC",
            "path":      "f.rel_path COLLATE NATSORT ASC",
            "size_desc": "f.size DESC",
            "size_asc":  "f.size ASC",
            "watched_desc": "f.watch_seconds DESC, f.viewed_at DESC",
            "random":    "RANDOM()",
            "relevance": None,
        }
        order_clause = order_map.get(order, None)

        # path-Sortierung via vorberechnetem sort_key + Index = schnell.
        # COALESCE als Fallback fuer Files ohne sort_key (Migration nicht durch).
        if order == "path":
            if q.strip():
                match = fts_query(q)
                base_where = "files_fts MATCH ? AND " + " AND ".join(where)
                sql = ("SELECT f.id, f.rel_path, f.type "
                       "FROM files f JOIN files_fts ON files_fts.rowid=f.id "
                       "WHERE " + base_where +
                       " ORDER BY COALESCE(f.sort_key, lower(f.rel_path)) ASC "
                       "LIMIT ?")
                params = [match] + params + [max_results]
            else:
                base_where = " AND ".join(where)
                sql = ("SELECT f.id, f.rel_path, f.type FROM files f WHERE "
                       + base_where +
                       " ORDER BY COALESCE(f.sort_key, lower(f.rel_path)) ASC "
                       "LIMIT ?")
                params += [max_results]
            rows = conn.execute(sql, params).fetchall()
        else:
            if q.strip():
                match = fts_query(q)
                base_where = "files_fts MATCH ? AND " + " AND ".join(where)
                sql = ("SELECT f.id, f.rel_path, f.type "
                       "FROM files f JOIN files_fts ON files_fts.rowid=f.id "
                       "WHERE " + base_where +
                       " ORDER BY " + (order_clause or "bm25(files_fts)") +
                       " LIMIT ?")
                params = [match] + params + [max_results]
            else:
                base_where = " AND ".join(where)
                sql = ("SELECT f.id, f.rel_path, f.type FROM files f WHERE " + base_where +
                       " ORDER BY " + (order_clause or "f.id DESC") +
                       " LIMIT ?")
                params += [max_results]
            rows = conn.execute(sql, params).fetchall()
        return {"items": [{"id": r["id"],
                           "path": _safe(r["rel_path"]),
                           "type": r["type"]} for r in rows]}
    finally:
        conn.close()


def _abs_for(file_id: int) -> tuple[Path, str]:
    root = require_root()
    conn = connect(root)
    try:
        row = conn.execute(
            "SELECT rel_path, type FROM files WHERE id=?", (file_id,)
        ).fetchone()
    finally:
        conn.close()
    if not row: raise HTTPException(404, "unknown id")
    p = (root / decode_surrogates(row["rel_path"])).resolve()
    if not str(p).startswith(str(root)):
        raise HTTPException(403, "outside root")
    if not p.exists(): raise HTTPException(404, "file missing")
    return p, row["type"]

@app.get("/api/meta/{file_id}")
def api_meta(file_id: int) -> dict:
    """Liefert Beschreibung + Tags fuer eine einzelne Datei."""
    root = current_root()
    if root is None:
        raise HTTPException(400, "kein Wurzelverzeichnis")
    init_db(root)
    conn = connect(root)
    try:
        r = conn.execute(
            "SELECT id, rel_path, type, description, tags, manual_tags, "
            "       viewed_at, view_count, watch_seconds "
            "FROM files WHERE id=?", (file_id,)
        ).fetchone()
    finally:
        conn.close()
    if not r:
        raise HTTPException(404, "unknown id")
    def _split(s): return [_safe(t.strip()) for t in (s or "").split(",") if t.strip()]
    return {
        "id": r["id"],
        "path": _safe(r["rel_path"]),
        "type": r["type"],
        "description": _safe(r["description"]),
        "tags": _split(r["tags"]),
        "manual_tags": _split(r["manual_tags"]),
        "viewed_at": r["viewed_at"] or 0,
        "view_count": r["view_count"] or 0,
        "watch_seconds": r["watch_seconds"] or 0,
    }


@app.get("/thumb/{file_id}")
def serve_thumb(file_id: int):
    root = require_root()
    tp = thumb_path(root, file_id)
    if tp.exists():
        return FileResponse(tp, media_type="image/jpeg")
    raise HTTPException(404, "no thumb")

@app.get("/file/{file_id}")
def serve_file(file_id: int):
    p, _ = _abs_for(file_id)
    return FileResponse(p)

def _mpv_extra_args() -> list[str]:
    """Gemeinsame mpv-Zusatzargs: unser Lua-Script (Rotation + WB-Hotkeys),
    der Pfad zu den WB-GPU-Shadern und der WB-Default (Taste w schaltet um).

    config.toml:
        [media]
        video_wb        = "mittel"   # aus | mittel | stark
        mpv_vo          = "gpu"      # Video-Ausgang (leer = mpv entscheidet)
        mpv_gpu_context = "x11egl"   # GPU-Kontext; x11egl vermeidet den
                                     # 'swapchain'-Fehler vieler Treiber
    """
    args: list[str] = []
    mpv_dir = (HERE / "mpv").resolve()
    rotate_script = mpv_dir / "rotate.lua"
    media_cfg = (load_config().get("media", {}) or {})
    if rotate_script.is_file():
        wb = str(media_cfg.get("video_wb", "mittel")).strip().lower()
        if wb not in ("aus", "mittel", "stark"):
            wb = "mittel"
        args.append(f"--script={rotate_script}")
        # script-opts als EIN Argument, kommasepariert
        args.append(f"--script-opts=wbdir={mpv_dir},wbdefault={wb}")
    # Default: --vo=gpu --gpu-context=x11egl. Ohne x11egl scheitert auf
    # etlichen Linux/Treiber-Kombis die Swapchain-Erstellung, sobald ein
    # glsl-shader (unser Weissabgleich) aktiv wird -> mpv beendet sich sofort.
    # Beides per config.toml ueberschreibbar; leerer Wert = Option weglassen.
    vo = str(media_cfg.get("mpv_vo", "gpu")).strip()
    ctx = str(media_cfg.get("mpv_gpu_context", "x11egl")).strip()
    if vo:
        args.append(f"--vo={vo}")
    if ctx:
        args.append(f"--gpu-context={ctx}")
    return args


@app.post("/api/open")
def api_open(payload: dict) -> dict:
    fid = int(payload.get("id", 0))
    p, ftype = _abs_for(fid)
    viewers = load_config().get("viewers", {}) or {}
    cmd_str = (viewers.get(ftype) or "").strip()
    if cmd_str:
        import shlex
        cmd = shlex.split(cmd_str)
        # Wenn der Viewer mpv ist (oder mit mpv anfaengt) und unser
        # Rotation-Script existiert: mit reinhaengen, damit b/n/w auch
        # bei einzelnem Video-Klick funktionieren.
        if cmd and cmd[0].endswith("mpv") and not any(
                a.startswith("--script=") for a in cmd):
            cmd += _mpv_extra_args()
        cmd.append(str(p))
    elif ftype == "video":
        # Video ohne expliziten Viewer: nimm mpv mit Fullscreen + Rotate-Script
        cmd = ["mpv", "--fs", *_mpv_extra_args()]
        cmd.append(str(p))
    else:
        cmd = ["xdg-open", str(p)]
    # Videos laufen im (Vollbild-)Player -> als foreground fuehren, damit ein
    # neues Video das vorige ersetzt (kein Stapeln) und die Laufzeit als
    # Nutzungsdauer gemessen wird. Bilder (xdg-open/externer Viewer) duerfen
    # mehrfach offen sein - nur registrieren, damit sie gereaped werden.
    is_video = (ftype == "video")
    try:
        players.launch(cmd, file_id=fid, track=is_video, foreground=is_video)
    except FileNotFoundError as e:
        raise HTTPException(500, f"viewer nicht gefunden: {cmd[0]} ({e})")
    except Exception as e:
        raise HTTPException(500, f"open failed: {e}")
    mark_viewed(require_root(), [fid])
    return {"ok": True}

@app.get("/api/duplicates")
def api_duplicates(mode: str = "exact", threshold: int = 6,
                   limit_groups: int = 200,
                   type: Optional[str] = None) -> dict:
    """Findet Doubletten.
    mode='exact'   - identische Files (gleicher content_hash)
    mode='near'    - aehnliche Bilder/Videos (Hamming-Distance phash <= threshold)
    type='image'|'video'|None  - filtert auf Medientyp
    Liefert Liste von Gruppen, jede mit den Mitgliedern (id, path, type, size)."""
    root = current_root()
    if root is None:
        raise HTTPException(400, "kein Wurzelverzeichnis")
    init_db(root)
    threshold = max(0, min(int(threshold), 32))
    type_filter = type if type in ("image", "video") else None

    conn = connect(root)

    try:
        if mode == "exact":
            type_clause = " AND type=?" if type_filter else ""
            params: list = [limit_groups]
            if type_filter:
                params = [type_filter, limit_groups]
            # Gruppen sortiert nach groesster Datei in der Gruppe (DESC)
            rows = conn.execute(f"""
                SELECT content_hash, COUNT(*) c, MAX(size) max_size FROM files
                WHERE content_hash IS NOT NULL AND content_hash <> ''
                {type_clause}
                GROUP BY content_hash HAVING c > 1
                ORDER BY max_size DESC LIMIT ?
            """, params).fetchall()
            groups = []
            for hr in rows:
                ch = hr["content_hash"]
                m_params: list = [ch]
                m_clause = ""
                if type_filter:
                    m_clause = " AND type=?"
                    m_params.append(type_filter)
                # Innerhalb der Gruppe: groesste Datei zuoberst
                members = conn.execute(
                    "SELECT id, rel_path, type, size FROM files "
                    f"WHERE content_hash=?{m_clause} ORDER BY size DESC, mtime ASC",
                    m_params).fetchall()
                groups.append({
                    "key":     ch[:12],
                    "count":   hr["c"],
                    "members": [{"id": m["id"], "path": _safe(m["rel_path"]),
                                 "type": m["type"], "size": m["size"]}
                                for m in members],
                })
            return {"mode": "exact", "groups": groups}

        # mode='near': perceptual hash hamming distance.
        # Bilder werden direkt gehasht, Videos ueber den mittleren Frame.
        # Wir gruppieren ueber alle Files mit phash gemeinsam, da ein Video
        # und ein extrahiertes Standbild oft denselben pHash haben (legitim).
        sql = ("SELECT id, rel_path, type, size, phash_int FROM files "
               "WHERE phash_int IS NOT NULL")
        params = []
        if type_filter:
            sql += " AND type=?"
            params.append(type_filter)
        rows = conn.execute(sql, params).fetchall()
        if not rows:
            return {"mode": "near", "groups": [],
                    "note": "keine perceptual-hashes - bitte zuerst dedupe.py laufen lassen"}
        # numpy-Vektorisierung: 64-bit popcount via XOR
        try:
            import numpy as np
        except ImportError:
            return {"mode": "near", "groups": [], "note": "numpy fehlt"}
        ids   = np.array([r["id"] for r in rows], dtype=np.int64)
        paths = [_safe(r["rel_path"]) for r in rows]
        sizes = [r["size"] for r in rows]
        types = [r["type"] for r in rows]
        # phash_int kann negativ (signed) sein - in unsigned konvertieren
        ph = np.array([r["phash_int"] & 0xFFFFFFFFFFFFFFFF for r in rows],
                      dtype=np.uint64)
        # Cluster aufbauen: jedes file zur Gruppe seines ersten Match-Vorgaengers
        # Performance: O(N^2) mit numpy-XOR/popcount, OK bis ~100k
        n = len(ph)
        cluster = np.full(n, -1, dtype=np.int32)
        cur_id = 0
        for i in range(n):
            if cluster[i] >= 0: continue
            cluster[i] = cur_id
            # Hamming distances of i vs i+1..n
            xor = ph[i+1:] ^ ph[i]
            # popcount per element via bytes
            xb  = xor.view(np.uint8).reshape(-1, 8)
            popc = np.unpackbits(xb, axis=1).sum(axis=1)
            mask = popc <= threshold
            for j_offset, m in enumerate(mask):
                if not m: continue
                j = i + 1 + j_offset
                if cluster[j] < 0:
                    cluster[j] = cur_id
            cur_id += 1
        # Gruppen sammeln
        groups: dict[int, list[int]] = {}
        for idx, gid in enumerate(cluster):
            groups.setdefault(int(gid), []).append(idx)
        out = []
        for gid, members in groups.items():
            if len(members) < 2: continue
            # Mitglieder nach Groesse absteigend sortieren
            members_sorted = sorted(members, key=lambda m: -sizes[m])
            out.append({
                "key":     f"phash-{gid}",
                "count":   len(members_sorted),
                "max_size": max(sizes[m] for m in members_sorted),
                "members": [{"id": int(ids[m]), "path": paths[m],
                             "type": types[m], "size": sizes[m]}
                            for m in members_sorted],
            })
        # Gruppen nach groesster Datei absteigend
        out.sort(key=lambda g: -g["max_size"])
        return {"mode": "near", "groups": out[:limit_groups]}
    finally:
        conn.close()


@app.post("/api/duplicates/delete")
def api_duplicates_delete(payload: dict) -> dict:
    """Loescht angegebene Files (von Disk + DB) - DESTRUKTIV.
    payload: {ids: [int]}"""
    ids = [int(x) for x in (payload.get("ids") or [])]
    if not ids:
        raise HTTPException(400, "keine ids")
    root = require_root()
    deleted = errors = 0
    conn = connect(root)
    try:
        ph = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, rel_path FROM files WHERE id IN ({ph})", ids
        ).fetchall()
        for r in rows:
            p = (root / decode_surrogates(r["rel_path"])).resolve()
            if not str(p).startswith(str(root)):
                continue   # safety
            try:
                if p.exists():
                    p.unlink()
                # Thumb auch raus
                try: thumb_path(root, r["id"]).unlink(missing_ok=True)
                except Exception: pass
                conn.execute("DELETE FROM files WHERE id=?", (r["id"],))
                deleted += 1
            except Exception as e:
                logger.error("delete %s failed: %s", p, e)
                errors += 1
        conn.commit()
    finally:
        conn.close()
    logger.info("duplicates/delete: %d deleted, %d errors", deleted, errors)
    return {"ok": True, "deleted": deleted, "errors": errors}


@app.post("/api/lora-export")
def api_lora_export(payload: dict) -> dict:
    """Exportiert ausgewaehlte Bilder + Tag-Sidecars fuer LoRA-Training.
    payload: {
      ids: [int],
      dest_name: str,            # Ordnername unter <scripts>/lora_exports/
      trigger_word: str,         # optional, wird vor die Tags gesetzt
      rename_seq: bool,          # 0001.jpg, 0002.jpg statt Originalname
      include_description: bool, # Beschreibung als 1. Zeile, dann Tags
      include_auto_tags: bool,   # auto-Tags mit aufnehmen (default true)
      max_tags: int,             # Limit pro Sidecar (0 = unlimitiert)
    }
    """
    import shutil, time as _t, re as _re
    ids = [int(x) for x in (payload.get("ids") or [])]
    if not ids:
        raise HTTPException(400, "ids leer")
    dest_name = str(payload.get("dest_name") or "").strip()
    if not dest_name:
        dest_name = "lora-export-" + _t.strftime("%Y%m%d-%H%M%S")
    dest_name = _re.sub(r"[^A-Za-z0-9._-]", "_", dest_name)[:80] or "lora-export"
    trigger_word        = str(payload.get("trigger_word") or "").strip().lower()
    rename_seq          = bool(payload.get("rename_seq", True))
    include_description = bool(payload.get("include_description", False))
    include_auto_tags   = bool(payload.get("include_auto_tags", True))
    max_tags            = int(payload.get("max_tags") or 0)

    root = require_root()
    dest_root = HERE / "lora_exports" / dest_name
    dest_root.mkdir(parents=True, exist_ok=True)

    conn = connect(root)
    try:
        ph = ",".join("?" * len(ids))
        rows = conn.execute(
            f"SELECT id, rel_path, type, description, tags, manual_tags "
            f"FROM files WHERE id IN ({ph}) ORDER BY id", ids
        ).fetchall()
    finally:
        conn.close()

    exported = skipped = 0
    skipped_paths: list[str] = []
    seq = 0
    for r in rows:
        if r["type"] != "image":
            skipped += 1
            skipped_paths.append(_safe(r["rel_path"]))
            continue
        seq += 1
        from common import decode_surrogates as _dec
        src = (root / _dec(r["rel_path"])).resolve()
        if not src.exists():
            skipped += 1
            continue
        ext = src.suffix.lower() or ".jpg"
        if rename_seq:
            new_stem = f"{seq:04d}"
        else:
            # bei Originalnamen: invalid-utf8-zeichen rauswerfen
            new_stem = _re.sub(r"[^A-Za-z0-9._-]", "_",
                               _safe(src.stem))[:120] or f"{seq:04d}"
        dst_image = dest_root / f"{new_stem}{ext}"
        dst_text  = dest_root / f"{new_stem}.txt"
        try:
            shutil.copy2(src, dst_image)
        except Exception as e:
            logger.error("lora-export copy failed: %s -> %s: %s", src, dst_image, e)
            skipped += 1
            continue
        # Tags zusammenstellen: trigger_word, manuelle (priorisiert), dann auto
        manual = [t.strip() for t in (r["manual_tags"] or "").split(",") if t.strip()]
        auto   = [t.strip() for t in (r["tags"] or "").split(",") if t.strip()]
        tag_list: list[str] = []
        if trigger_word:
            tag_list.append(trigger_word)
        tag_list.extend(manual)
        if include_auto_tags:
            tag_list.extend(auto)
        # dedupliziere unter Erhalt der Reihenfolge
        seen: set[str] = set()
        uniq = [t for t in tag_list if t and not (t in seen or seen.add(t))]
        if max_tags > 0:
            uniq = uniq[:max_tags]
        body = ", ".join(uniq)
        if include_description and r["description"]:
            body = _safe(r["description"]).replace("\n", " ") + "\n\n" + body
        dst_text.write_text(body + "\n", encoding="utf-8")
        exported += 1

    logger.info("lora-export: %d files -> %s (skipped=%d)",
                exported, dest_root, skipped)
    return {"ok": True, "exported": exported, "skipped": skipped,
            "dest": str(dest_root),
            "skipped_paths": skipped_paths[:20]}


@app.post("/api/play")
def api_play(payload: dict) -> dict:
    ids = payload.get("ids") or []
    if not ids: raise HTTPException(400, "no ids")
    paths: list[str] = []
    resolved_ids: list[int] = []
    for fid in ids:
        try:
            p, _ = _abs_for(int(fid))
            paths.append(str(p))
            resolved_ids.append(int(fid))
        except HTTPException:
            continue
    if not paths: raise HTTPException(404, "none of the ids resolved")
    # Eines = endlos loopen bis Esc; mehrere = playlist mit shuffle+loop
    # --fs = fullscreen
    # --script = Lua-Script mit unseren Hotkeys (b/n/B fuer Video-Rotation)
    mpv_extra: list[str] = ["--fs", *_mpv_extra_args()]
    single = len(paths) == 1
    if single:
        cmd = ["mpv", *mpv_extra, "--loop-file=inf", paths[0]]
    else:
        random.shuffle(paths)
        cmd = ["mpv", *mpv_extra, "--shuffle", "--loop-playlist=inf", *paths]
    # Immer foreground -> ein neuer Random-Video-Start beendet den vorherigen
    # mpv, damit sich keine endlos loopenden Player stapeln. Nutzungsdauer
    # (mpv-Start bis Esc) nur bei genau EINEM Video zuordenbar.
    try:
        players.launch(cmd, file_id=(resolved_ids[0] if single else None),
                       track=single, foreground=True)
    except FileNotFoundError:
        raise HTTPException(500, "mpv not installed")
    mark_viewed(require_root(), resolved_ids)
    return {"ok": True, "count": len(paths)}


# ---------- Video-Abspielmodus (V): Slideshow fuer Videos in EINEM mpv ----------
#
# Ablauf: Browser -> POST /api/vslideshow (Suche/Selektion + Startvideo).
# Server schreibt eine m3u, startet EIN mpv mit Playlist ab dem Startvideo und
# gibt dem Lua-Script (mpv/rotate.lua) eine Session-ID + Event-URL mit. Das
# Script meldet jeden Videowechsel (POST /api/vs/event ev=start pos=N) und die
# Favoriten-Taste (ev=fav). Der Server bucht daraus "gesehen" (sofort beim
# Start) und die Nutzungsdauer PRO Video; den Rest beim mpv-Ende bucht der
# Player-Reaper - auch wenn mpv per q/Esc/Kill endet.

_VS_LOCK = threading.Lock()
_VS_SESSIONS: dict[str, dict] = {}   # sid -> {ids, cur, t, root}

_KEY_RE = re.compile(r"^[A-Za-z0-9_+\-]{1,24}$")   # mpv-Tastenname, ohne Komma/=


def _player_cfg() -> dict:
    """[player] aus config.toml: Tasten des Video-Abspielmodus + Favoriten-Tag.
    Defaults c = weiter, f = Favorit an/aus, z = zurueck, F (Shift+f) =
    Favorit entfernen, k = in copy_dir kopieren. ACHTUNG: f und z sind in mpv vorbelegt (f=Vollbild,
    z=Untertitel-Verzoegerung) und werden NUR im Abspielmodus ueberschrieben;
    Vollbild geht dort weiter per Doppelklick."""
    cfg = (load_config().get("player", {}) or {})
    out = {}
    for k, dflt in (("key_next", "c"), ("key_fav", "f"), ("key_prev", "z"),
                    ("key_unfav", "F"), ("key_copy", "k")):
        v = str(cfg.get(k, dflt)).strip()
        if not _KEY_RE.match(v):
            logger.warning("config [player] %s=%r ungueltig -> %s", k, v, dflt)
            v = dflt
        out[k] = v
    out["favorite_tag"] = (str(cfg.get("favorite_tag", "favorit")).strip().lower()
                           or "favorit")
    out["copy_dir"] = str(cfg.get("copy_dir", "") or "").strip()
    return out


def _vs_book(sess: dict, now: float) -> None:
    """Bucht die Laufzeit des aktuellen Videos einer Session (ab sess['t'])."""
    elapsed = now - sess["t"]
    if sess["cur"] is not None and elapsed >= 1.0:
        try:
            add_watch_time(sess["root"], sess["cur"], elapsed)
            logger.info("watch-time (V-Modus): id=%d +%.1fs", sess["cur"], elapsed)
        except Exception as ex:
            logger.error("watch-time (V-Modus) id=%s: %s", sess["cur"], ex)
    sess["t"] = now


def _vs_finish(sid: str) -> None:
    """mpv der Session ist beendet -> Rest buchen, Session wegwerfen."""
    with _VS_LOCK:
        sess = _VS_SESSIONS.pop(sid, None)
    if sess:
        _vs_book(sess, time.time())


@app.get("/api/viewstamp")
def api_viewstamp() -> dict:
    """Aenderungszaehler fuer gesehen/Dauer/Favorit (Browser pollt das)."""
    return {"stamp": _VIEW_STAMP}


@app.post("/api/vslideshow")
def api_vslideshow(payload: dict) -> dict:
    """Startet den Video-Abspielmodus.
    payload: {ids?: [int] (Selektion, wird zufaellig gemischt),
              q, order, seen, min_watch (aktuelle Suche, wenn keine ids),
              shuffle?: bool (auch die Suchtreffer zufaellig mischen; V-Taste),
              start_id?: int (dieses Video zuerst; sonst das erste)}"""
    root = require_root()
    start_id = int(payload.get("start_id") or 0)
    sel = [int(x) for x in (payload.get("ids") or [])]
    if sel:
        conn = connect(root)
        try:
            ph = ",".join("?" * len(sel))
            vids = {r["id"] for r in conn.execute(
                f"SELECT id FROM files WHERE type='video' AND id IN ({ph})", sel)}
        finally:
            conn.close()
        # Selektion immer zufaellig - unabhaengig von der Sortierung im Grid
        # (geklicktes Startvideo kommt unten trotzdem an Position 0)
        ids = list(dict.fromkeys(i for i in sel if i in vids))
        random.shuffle(ids)
        if start_id in ids:
            ids.remove(start_id)
            ids.insert(0, start_id)
    else:
        res = api_search_ids(q=str(payload.get("q") or ""), type="video",
                             order=str(payload.get("order") or "path"),
                             seen=str(payload.get("seen") or ""),
                             min_watch=float(payload.get("min_watch") or 0),
                             max_results=200000)
        ids = [it["id"] for it in res.get("items", [])]
        if payload.get("shuffle"):
            # V-Taste: Suchtreffer zufaellig, unabhaengig von der Sortierung
            random.shuffle(ids)
            if start_id in ids:
                ids.remove(start_id)
                ids.insert(0, start_id)
    if start_id and start_id not in ids:
        ids.insert(0, start_id)          # geklicktes Video immer dabei
    if not ids:
        raise HTTPException(404, "keine Videos in der aktuellen Auswahl/Suche")

    # Pfade in EINER Abfrage holen (frueher: pro Video eigene DB-Verbindung +
    # resolve() + exists() -> bei Zehntausenden Videos viele Sekunden bis
    # Minuten). Existenz wird nicht vorab geprueft - mpv ueberspringt
    # fehlende Dateien selbst; nur das Startvideo wird geprueft.
    rel_by_id: dict[int, str] = {}
    conn = connect(root)
    try:
        for i in range(0, len(ids), 900):     # SQLite-Variablenlimit
            chunk = ids[i:i + 900]
            ph = ",".join("?" * len(chunk))
            for r in conn.execute(
                    f"SELECT id, rel_path FROM files WHERE id IN ({ph})", chunk):
                rel_by_id[r["id"]] = r["rel_path"]
    finally:
        conn.close()
    root_b = os.fsencode(str(root))
    paths: list[bytes] = []
    good: list[int] = []
    for fid in ids:
        rel = rel_by_id.get(fid)
        if not rel:
            continue
        rel_d = decode_surrogates(rel)
        if rel_d.startswith("/") or ".." in Path(rel_d).parts:
            continue                      # nie ausserhalb des Roots
        b = root_b + b"/" + os.fsencode(rel_d)
        if b"\n" in b or b"\r" in b:     # in m3u nicht darstellbar
            continue
        paths.append(b)
        good.append(fid)
    if start_id in good and not os.path.exists(paths[good.index(start_id)]):
        raise HTTPException(404, "Startvideo nicht gefunden (Datei fehlt)")
    if not good:
        raise HTTPException(404, "keine der Video-Dateien gefunden")
    start_pos = good.index(start_id) if start_id in good else 0

    slot = db_path(root).parent
    m3u = slot / "vslideshow.m3u"
    tmp = m3u.with_suffix(".m3u.tmp")
    tmp.write_bytes(b"#EXTM3U\n" + b"\n".join(paths) + b"\n")
    tmp.replace(m3u)

    pc = _player_cfg()
    sid = secrets.token_hex(8)
    port = int((load_config().get("serve", {}) or {}).get("port", 8765))
    port = int(os.environ.get("MEDIASEARCH_PORT", port))
    host = os.environ.get("MEDIASEARCH_HOST", "127.0.0.1")
    if host in ("", "0.0.0.0", "::", "localhost"):
        host = "127.0.0.1"
    if ":" in host:
        host = f"[{host}]"
    url = f"http://{host}:{port}/api/vs/event"
    cmd = ["mpv", "--fs", *_mpv_extra_args(),
           # an _mpv_extra_args' --script-opts ANHAENGEN (nicht ersetzen)
           "--script-opts-append=vs_sid=" + sid,
           "--script-opts-append=vs_url=" + url,
           "--script-opts-append=vs_py=" + sys.executable,
           "--script-opts-append=vs_next=" + pc["key_next"],
           "--script-opts-append=vs_fav=" + pc["key_fav"],
           "--script-opts-append=vs_prev=" + pc["key_prev"],
           "--script-opts-append=vs_unfav=" + pc["key_unfav"],
           "--script-opts-append=vs_copy=" + pc["key_copy"],
           "--script-opts-append=vs_favtag=" + pc["favorite_tag"],
           "--loop-file=inf",
           f"--playlist-start={start_pos}",
           f"--playlist={m3u}"]
    first = good[start_pos]
    with _VS_LOCK:
        _VS_SESSIONS[sid] = {"ids": good, "cur": first, "t": time.time(),
                             "root": root}
    try:
        players.launch(cmd, foreground=True, vs_sid=sid)
    except FileNotFoundError:
        with _VS_LOCK:
            _VS_SESSIONS.pop(sid, None)
        raise HTTPException(500, "mpv nicht installiert")
    # SOFORT als gesehen markieren - nicht erst beim Schliessen
    mark_viewed(root, [first])
    logger.info("V-Modus: %d Videos, Start pos=%d id=%d, Tasten next=%s fav=%s "
                "prev=%s unfav=%s", len(good), start_pos, first, pc["key_next"],
                pc["key_fav"], pc["key_prev"], pc["key_unfav"])
    return {"ok": True, "count": len(good), "start_pos": start_pos,
            "start_id": first, "keys": pc}


@app.post("/api/vs/event")
def api_vs_event(payload: dict) -> dict:
    """Meldungen des Lua-Scripts. payload: {sid, ev, pos, tag?}
    ev: start (Video geladen) | toggle (Favorit an/aus, Taste f) |
        fav (setzen) | unfav (entfernen, Taste F) |
        copy (Datei nach [player] copy_dir kopieren, Taste k).
    Antwort enthaelt immer 'fav' (ist das Video jetzt Favorit?) - damit
    zeigt mpv beim Laden '★ Favorit' an."""
    sid = str(payload.get("sid") or "")
    ev = str(payload.get("ev") or "")
    try:
        pos = int(payload.get("pos"))
    except (TypeError, ValueError):
        raise HTTPException(400, "pos fehlt")
    if ev not in ("start", "fav", "unfav", "toggle", "copy"):
        raise HTTPException(400, f"unbekanntes Event {ev!r}")
    tag = str(payload.get("tag") or _player_cfg()["favorite_tag"])
    noop = False
    with _VS_LOCK:
        sess = _VS_SESSIONS.get(sid)
        if sess is None:
            raise HTTPException(404, "unbekannte Session")
        if not 0 <= pos < len(sess["ids"]):
            raise HTTPException(400, "pos ausserhalb der Playlist")
        fid = sess["ids"][pos]
        root = sess["root"]
        if ev == "start":
            if fid == sess["cur"]:
                noop = True              # Startvideo: schon beim Start vermerkt
            else:
                _vs_book(sess, time.time())   # vorheriges Video buchen
                sess["cur"] = fid
    if ev == "copy":
        return _vs_copy(root, fid)
    if ev == "start":
        if not noop:
            mark_viewed(root, [fid])
        res = {"ok": True, "id": fid, "fav": _has_manual_tag(root, fid, tag)}
        if noop:
            res["noop"] = True
        return res
    if ev == "toggle":
        ev = "unfav" if _has_manual_tag(root, fid, tag) else "fav"
    canon, changed = _apply_manual_tag(root, [fid], tag,
                                       "add" if ev == "fav" else "remove")
    _bump_view_stamp()
    logger.info("V-Modus: %s id=%d tag=%s changed=%d",
                "Favorit" if ev == "fav" else "Favorit entfernt", fid, canon, changed)
    return {"ok": True, "id": fid, "tag": canon, "changed": changed,
            "fav": ev == "fav"}


_VS_COPYING: set[int] = set()        # laufende Kopien (Doppeldruck abfangen)


def _vs_copy(root: Path, fid: int) -> dict:
    """Kopiert (NICHT verschieben) das Video nach [player] copy_dir.
    Gleichnamige Datei gleicher Groesse = schon kopiert -> nichts tun;
    andere Datei gleichen Namens -> 'name (2).mp4'. Geschrieben wird erst
    in '.name.part' und dann umbenannt - nie halbe Dateien im Zielordner."""
    dest_s = _player_cfg()["copy_dir"]
    if not dest_s:
        raise HTTPException(400, "copy_dir nicht gesetzt (config.toml [player])")
    dest_dir = Path(dest_s).expanduser()
    if not dest_dir.is_dir():
        # bewusst NICHT anlegen: bei Tippfehler oder nicht gemountetem
        # Laufwerk wuerde sonst still auf die Systemplatte kopiert
        raise HTTPException(400, f"Zielordner existiert nicht: {dest_dir}")
    conn = connect(root)
    try:
        r = conn.execute("SELECT rel_path FROM files WHERE id=?", (fid,)).fetchone()
    finally:
        conn.close()
    if not r:
        raise HTTPException(404, "Video nicht in der DB")
    src = root / decode_surrogates(r["rel_path"])
    if not src.is_file():
        raise HTTPException(404, f"Datei fehlt: {_safe(src.name)}")
    size = src.stat().st_size
    with _VS_LOCK:
        if fid in _VS_COPYING:
            return {"ok": True, "busy": True, "name": _safe(src.name)}
        _VS_COPYING.add(fid)
    tmp = None
    try:
        stem, suf = src.stem, src.suffix
        dest = dest_dir / src.name
        n = 2
        while dest.exists():
            if dest.is_file() and dest.stat().st_size == size:
                return {"ok": True, "skipped": True, "name": _safe(dest.name),
                        "dest": _safe(str(dest))}
            dest = dest_dir / f"{stem} ({n}){suf}"
            n += 1
        free = shutil.disk_usage(dest_dir).free
        if free < size + 512 * 1024 * 1024:
            raise HTTPException(507, f"zu wenig Platz im Zielordner "
                                     f"({free / 1e9:.1f} GB frei, Video {size / 1e9:.1f} GB)")
        tmp = dest_dir / f".{dest.name}.part"
        t0 = time.time()
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
        tmp = None
        logger.info("V-Modus: kopiert id=%d -> %s (%.1f MB, %.1fs)", fid,
                    _safe(str(dest)), size / 1e6, time.time() - t0)
        return {"ok": True, "name": _safe(dest.name), "dest": _safe(str(dest))}
    except HTTPException:
        raise
    except Exception as e:
        logger.error("V-Modus: Kopieren id=%d fehlgeschlagen: %s", fid, e)
        raise HTTPException(500, f"Kopieren fehlgeschlagen: {e}")
    finally:
        if tmp is not None:
            try: tmp.unlink(missing_ok=True)
            except Exception: pass
        with _VS_LOCK:
            _VS_COPYING.discard(fid)


def _has_manual_tag(root: Path, fid: int, tag: str) -> bool:
    tag = tag.strip().lower()
    canon = load_synonyms().get(tag, tag)
    conn = connect(root)
    try:
        r = conn.execute("SELECT manual_tags FROM files WHERE id=?", (fid,)).fetchone()
    finally:
        conn.close()
    return bool(r) and canon in [t.strip() for t in (r["manual_tags"] or "").split(",")]


@app.post("/api/watch/reset")
def api_watch_reset(payload: dict | None = None) -> dict:
    """Setzt die Nutzungsdauer ALLER Videos auf 0 (vorher DB-Backup).
    payload: {also_seen: bool} - zusaetzlich 'gesehen' zuruecksetzen."""
    from common import backup_db, reset_watch_stats
    also_seen = bool((payload or {}).get("also_seen"))
    root = require_root()
    bk = backup_db(root, daily_dedup=False)
    if bk is None:
        raise HTTPException(500, "Backup fehlgeschlagen (DB fehlt oder defekt) "
                                 "- nichts zurueckgesetzt. './run.sh db-check'")
    res = reset_watch_stats(root, also_seen=also_seen)
    _invalidate_view_caches()
    _STATS_CACHE["t"] = 0.0
    logger.info("watch/reset: %s (Backup %s)", res, bk)
    return {"ok": True, **res, "backup": str(bk)}

# ---------- main ----------

def main() -> None:
    cfg = load_config().get("serve", {})
    ap = argparse.ArgumentParser(description="mediasearch web UI")
    ap.add_argument("root", nargs="?", default=None,
                    help="(optional) Wurzelverzeichnis. Sonst im UI auswaehlen.")
    ap.add_argument("--host", default=None)
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args()
    host = args.host or cfg.get("host", "127.0.0.1")
    port = args.port if args.port is not None else int(cfg.get("port", 8765))
    if args.root:
        s = load_settings(); s["root"] = str(Path(args.root).expanduser().resolve())
        save_settings(s)
    # DB-Warmup laeuft jetzt im FastAPI-startup-Event (_startup_warmup),
    # damit er unter jedem Launcher (python serve.py ODER uvicorn serve:app)
    # ausgefuehrt wird. Hier nur noch den Server hochfahren.
    # Fuer den Video-Abspielmodus: das mpv-Lua-Script meldet Videowechsel per
    # HTTP an genau diesen Server zurueck (auch wenn --port/--host per CLI).
    os.environ["MEDIASEARCH_PORT"] = str(port)
    os.environ["MEDIASEARCH_HOST"] = host
    print(f"open http://{host}:{port}")
    import uvicorn
    uvicorn.run(app, host=host, port=port)

if __name__ == "__main__":
    main()
