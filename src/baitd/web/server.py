"""Flask app: the local UI and its JSON API.

Security (ruling R22): the server holds API keys, so every request must carry the Host
`127.0.0.1:<port>` or `localhost:<port>` of the socket it arrived on (DNS-rebinding
protection), every POST/PUT/DELETE must be `application/json` (no CSRF via simple form posts),
and no CORS headers are ever sent. The one exemption: `PUT /api/uploads/<12 hex>`, one chunk of an
upload, as `application/octet-stream` with the header `X-Baitd-Upload: 1`.
"""
from __future__ import annotations

import ipaddress
import json
import logging
import math
import os
import re
import subprocess
import sys
import threading
import urllib.parse
import uuid
from pathlib import Path
from typing import Callable

from flask import Flask, abort, jsonify, render_template, request, send_file, send_from_directory
from werkzeug.exceptions import HTTPException

from .. import __version__, audio, captions, config, llm, tts, updater
from ..clip import camaras as clip_camaras
from ..clip import chat_replay as clip_chat
from ..clip import pipeline as clip_pipeline
from ..clip import sources as clip_sources
from ..clip import ytdlp_loader
from ..clip.models import FRAMINGS, ClipProfile
from ..jobqueue import JobQueue
from ..live import channels as live_channels
from ..live import hotkey as live_hotkey
from ..live import store as live_store
from ..live.session import LiveManager
from ..models import Profile, Script, UserError, first_sentence
from ..pipeline import STEPS, check_output_dir
from .translate import translator

log = logging.getLogger(__name__)

WEB_DIR = Path(__file__).resolve().parent
I18N_DIR = WEB_DIR / "static" / "i18n"
UI_LANGS = ("es", "en")
THEMES = ("dark", "light")
KEY_FIELDS = config.SECRET_KEYS
MASK = "••••"
_MUTATING = ("POST", "PUT", "PATCH", "DELETE")
_LOCAL_HOSTS = ("127.0.0.1", "localhost")
_POSITIONS = ("bottom", "middle", "top")
_MAX_OUTLINE = 20  # px; the presets use 0-6
_LLM_PROVIDERS = tuple(llm.DEFAULT_MODELS)
_MAX_LLM_MODEL = 80
_UPLOAD_PATH = "/api/uploads"
_UPLOAD_CHUNK_PATH = re.compile(r"/api/uploads/[0-9a-f]{12}")  # PUT: one chunk of a chunked upload
_UPLOAD_MAX = 40 * 1024**3  # a whole long-video upload, declared when it begins
UPLOAD_CHUNK_MAX = 256 * 1024**2  # one PUT (the browser sends 64 MiB); waitress's body cap sits just above
_CHUNK = 1024 * 1024
_ID = re.compile(r"[0-9a-f]{12}")
_UNEXPECTED = "Error inesperado: {} → Revisa el registro y vuelve a intentarlo"
_LIVE_INTS = {  # setting: (lowest, highest, cause, fix)
    "live_before_s": (10, 120, "Segundos antes no válidos", "Usa un número entero entre 10 y 120"),
    "live_after_s": (5, 60, "Segundos después no válidos", "Usa un número entero entre 5 y 60"),
    "live_ai_per_hour": (0, 30, "Peticiones de IA por hora no válidas", "Usa un número entero entre 0 y 30"),
}
_LIVE_HEIGHTS = (720, 1080)
_MAX_DELAY_S = 60


def _open_folder(path: Path) -> None:
    """Show a folder in the system file manager."""
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606 - path comes from the queue, never the client
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path)])


def mask_key(value: str) -> str:
    """A saved key shows only that it is set: no part of it leaves the server."""
    return MASK if value else ""


def _compat_url_ok(url: str) -> bool:
    """https anywhere; plain http only to this PC or the local network (the key would travel in clear)."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme == "https" and parts.hostname:
        return True
    if parts.scheme != "http" or not parts.hostname:
        return False
    host = parts.hostname
    if host == "localhost" or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_private or ip.is_link_local


def _masked_settings() -> dict:
    s = config.load_settings()
    return {**s, **{k: mask_key(s.get(k, "")) for k in KEY_FIELDS}}


def _load_i18n() -> dict[str, dict[str, str]]:
    return {lang: json.loads((I18N_DIR / f"{lang}.json").read_text(encoding="utf-8")) for lang in UI_LANGS}


def _message_fields(data, keys: tuple[str, ...]):
    """(dict, key) of every non-empty text under one of `keys`, at any depth of a JSON answer."""
    if isinstance(data, dict):
        for key, value in data.items():
            if key in keys and isinstance(value, str) and value:
                yield data, key
            else:
                yield from _message_fields(value, keys)
    elif isinstance(data, list):
        for value in data:
            yield from _message_fields(value, keys)


def _cache_gb(value) -> float:
    """The clip-cache cap in GB: a positive number (or numeric string)."""
    try:
        gb = float(value) if isinstance(value, (int, float, str)) and not isinstance(value, bool) else 0.0
    except ValueError:
        gb = 0.0
    if not 0 < gb < float("inf"):
        raise UserError("Tamaño de caché no válido", "Indica un número de GB mayor que 0")
    return gb


def _whole(value):
    """An int, or a string of digits (form fields send text); anything else is None."""
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return value if type(value) is int else None


def _live_setting(key: str, value):
    if key in _LIVE_INTS:
        lo, hi, cause, fix = _LIVE_INTS[key]
        number = _whole(value)
        if number is None or not lo <= number <= hi:
            raise UserError(cause, fix)
        return number
    if key == "live_max_height":
        number = _whole(value)
        if number not in _LIVE_HEIGHTS:
            raise UserError("Calidad del directo no válida", "Elige 720p o 1080p")
        return number
    return live_hotkey.format_hotkey(*live_hotkey.parse_hotkey(value))  # live_hotkey: stored in its canonical form


def _body() -> dict:
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise UserError("La petición no es un objeto JSON válido", "Recarga la página e inténtalo de nuevo")
    return data


def _profiles() -> list[Profile]:
    """Stored profiles; the default one is created on first use so there is always one."""
    profiles = config.list_profiles()
    if not profiles:
        config.save_profile(config.default_profile())
        profiles = config.list_profiles()
    return profiles


def _find_profile(profile_id) -> Profile:
    for p in _profiles():
        if p.id == profile_id:
            return p
    raise UserError("El perfil elegido ya no existe", "Elige otro perfil arriba")


def _music_choices() -> set[str]:
    return {"none", *audio.MOODS, *(str(t["path"]) for t in audio.list_music())}


def _parse_profile(d: dict) -> Profile:
    invalid = UserError("El perfil tiene valores no válidos", "Revisa los campos del formulario")
    if not d.get("id"):
        d = {**d, "id": uuid.uuid4().hex[:8]}
    try:
        ClipProfile.from_dict(d.get("clipping", {}))
    except ValueError:
        raise UserError("Ajustes de clipping no válidos", "Revisa número de clips y duración en el perfil") from None
    try:
        p = Profile.from_dict(d)
    except (TypeError, ValueError, KeyError, AttributeError):
        raise invalid from None
    s = p.subtitle
    ok = (
        isinstance(p.name, str) and p.name.strip() and len(p.name) <= 60
        and isinstance(p.language, str) and 0 < len(p.language.strip()) <= 20
        and p.tts_provider in tts.PROVIDERS
        and all(isinstance(v, str) for v in (p.tone, p.voice, p.music))
        and -50 <= p.rate <= 50 and 0 <= p.music_volume <= 1
        and p.music in _music_choices()
        and s.preset in captions.PRESETS and s.position in _POSITIONS
        and isinstance(s.size, int) and 24 <= s.size <= 200
        and all(isinstance(c, str) and re.fullmatch(r"#[0-9A-Fa-f]{6}", c) for c in (s.color, s.highlight))
        and isinstance(s.font, str) and s.font in captions.font_families()
        and type(s.outline) is int and 0 <= s.outline <= _MAX_OUTLINE
        and isinstance(s.box, bool)
    )
    if not ok:
        raise invalid
    p.name = p.name.strip()
    p.language = p.language.strip()
    return p


def _topics(data: dict) -> list[str]:
    topics = data.get("topics")
    if not isinstance(topics, list) or not all(isinstance(t, str) for t in topics):
        raise UserError("La lista de temas no es válida", "Escribe un tema por línea")
    topics = [t.strip() for t in topics if t.strip()]
    if not topics:
        raise UserError("No hay ningún tema", "Escribe al menos un tema")
    if any(len(t) > 300 for t in topics):
        raise UserError("Un tema es demasiado largo", "Usa como máximo 300 caracteres por tema")
    return topics


def _scripts(data: dict) -> dict[str, Script]:
    invalid = UserError("Un guion revisado no es válido", "Vuelve a escribir el guion")
    raw = data.get("scripts") or {}
    if not isinstance(raw, dict):
        raise invalid
    try:
        # the hook is not edited on its own (ruling R28): it is re-derived from scene 1 below
        scripts = {topic.strip(): Script.from_dict({**s, "hook": ""}) for topic, s in raw.items()}
    except (TypeError, ValueError, KeyError, AttributeError):
        raise invalid from None
    for s in scripts.values():
        texts_ok = all(isinstance(v, str) for v in (s.title, s.description, s.language))
        scenes_ok = s.scenes and all(
            isinstance(sc.text, str) and sc.text.strip() and sc.keywords
            and all(isinstance(k, str) and k.strip() for k in sc.keywords) for sc in s.scenes)
        if not (texts_ok and scenes_ok and all(isinstance(h, str) for h in s.hashtags)):
            raise invalid
        s.hook = first_sentence(s.scenes[0].text)  # what is spoken first is the hook
    return scripts


def _is_upload_chunk(req) -> bool:
    """The one mutating request that is not JSON: a chunk of raw bytes, which a cross-site page cannot send
    (octet-stream and the custom header both need a CORS preflight, which this server never answers)."""
    return (req.method == "PUT" and bool(_UPLOAD_CHUNK_PATH.fullmatch(req.path))
            and req.mimetype == "application/octet-stream" and req.headers.get("X-Baitd-Upload") == "1")


def _truncate(path: Path, size: int) -> None:
    with open(path, "r+b") as f:
        f.truncate(size)


def _bad_times() -> UserError:
    return UserError("Un clip tiene inicio o fin no válido", "Ajusta el inicio y el fin del clip")


def _public_source(src) -> dict:
    """Source info for the browser: never the local file path."""
    return {"id": src.id, "title": src.title, "channel": src.channel, "url": src.url,
            "duration": src.duration, "width": src.width, "height": src.height, "fps": src.fps,
            "has_video": src.has_video}


def _bad_cam() -> UserError:
    return UserError("El recuadro de la cámara no es válido", "Vuelve a marcar la cámara en la tarjeta")


def _cam_box(cam, src) -> list[int] | None:
    """The cam box a card sent ([x, y, w, h] in source pixels) or None; anything else is refused."""
    if cam is None:
        return None
    if not (isinstance(cam, list) and len(cam) == 4 and all(type(v) is int for v in cam)):
        raise _bad_cam()
    x, y, w, h = cam
    if x < 0 or y < 0 or w < 16 or h < 16 or x + w > src.width or y + h > src.height:
        raise _bad_cam()
    return list(cam)


def _export_moments(raw, analysis: dict, src) -> list[dict]:
    """The moments the user chose to export, checked against the source and the global clip limits."""
    duration = src.duration
    if not isinstance(raw, list) or not 1 <= len(raw) <= 20:
        raise UserError("Elige entre 1 y 20 clips para exportar", "Marca al menos un momento")
    out = []
    for m in raw:
        if not isinstance(m, dict):
            raise _bad_times()
        start, end = m.get("start"), m.get("end")
        for v in (start, end):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
                raise _bad_times()
        if (start < 0 or not clip_pipeline.MIN_CLIP_S <= end - start <= clip_pipeline.MAX_CLIP_S
                or end > duration + 1.0):
            raise _bad_times()
        framing, title, credit = m.get("framing", "cara"), m.get("title", ""), m.get("credit", "")
        if framing not in FRAMINGS or not isinstance(title, str) or not isinstance(credit, str):
            raise UserError("Un clip tiene valores no válidos", "Revisa el encuadre, el título y el crédito")
        # keep what the analysis knows about this moment (description, hashtags...) under the user's edits:
        # `orig` is its index in analysis["moments"] (bounds may be edited); else the exact-bounds match
        orig, known = m.get("orig"), analysis["moments"]
        if type(orig) is int and 0 <= orig < len(known):
            base = known[orig]
        else:
            base = next((k for k in known if k.get("start") == start and k.get("end") == end), {})
        out.append({**base, "start": float(start), "end": float(end), "framing": framing,
                    "title": title, "credit": credit, "badge": base.get("badge", ""),
                    "cam": _cam_box(m.get("cam"), src), "auto_cam": m.get("auto_cam") is True})
    return out


def _public_job(job: dict) -> dict:
    video = Path(job["output"]) / "video.mp4" if job["output"] else None
    return {**job, "has_video": bool(video and job["status"] == "done" and video.is_file())}


_CLIP_FILE = re.compile(r"(?:clip-\d{2}|video)\.mp4")


def _listed_clips(folder: Path) -> list[dict]:
    """The finished clips of a clip job. clips.json is read back from disk, so only names that
    match _CLIP_FILE and exist directly in the folder get through; a bad file falls back to the listing."""
    try:
        raw = json.loads((folder / "clips.json").read_text(encoding="utf-8"))
        if not isinstance(raw, list):
            raise ValueError("clips.json is not a list")
    except (OSError, ValueError, RecursionError):
        raw = None
    if raw is None:
        names = sorted(p.name for p in folder.glob("clip-*.mp4") if _CLIP_FILE.fullmatch(p.name) and p.is_file())
        return [{"file": n, "title": "", "description": "", "hashtags": []} for n in names]
    clips = []
    for entry in raw:
        name = entry.get("file") if isinstance(entry, dict) else None
        if isinstance(name, str) and _CLIP_FILE.fullmatch(name) and (folder / name).is_file():
            title, desc, tags = entry.get("title"), entry.get("description"), entry.get("hashtags")
            clips.append({"file": name, "title": title if isinstance(title, str) else "",
                          "description": desc if isinstance(desc, str) else "",
                          "hashtags": [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else []})
    return clips


def create_app(queue: JobQueue, shutdown: Callable[[], None] | None = None,
               focus: Callable[[], bool] | None = None, live: LiveManager | None = None) -> Flask:
    if live is None:  # no thread starts until a capture or the channel list is used
        live = LiveManager(config.data_dir(), config.load_settings)
    app = Flask(__name__, template_folder=str(WEB_DIR / "templates"),
                static_folder=str(WEB_DIR / "static"), static_url_path="/static")
    app.json.ensure_ascii = False
    app.json.sort_keys = False
    i18n = _load_i18n()
    english = translator(i18n["es"], i18n["en"])
    voice_cache: dict[tuple[str, str], list[dict]] = {}
    voice_lock = threading.Lock()

    def job_or_404(job_id: str) -> dict:
        job = next((j for j in queue.list() if j["id"] == job_id), None)
        if job is None:
            abort(404)
        return job

    # --- R22 guards ---

    @app.before_request
    def guard():
        port = request.environ.get("SERVER_PORT", "")
        allowed = {f"{h}:{port}" for h in _LOCAL_HOSTS}
        if request.headers.get("Host", "").lower() not in allowed:
            return jsonify(error="Dirección no permitida → Abre Baitd desde la dirección que muestra la app"), 403
        # answered before anything reads the body; the chunk PUT is the only exemption from JSON
        if request.method in _MUTATING and request.mimetype != "application/json" and not _is_upload_chunk(request):
            return jsonify(error="La petición debe ser JSON → Recarga la página e inténtalo de nuevo"), 415
        if request.method == "PUT" and _UPLOAD_CHUNK_PATH.fullmatch(request.path) and not _is_upload_chunk(request):
            return jsonify(error="La subida debe ser binaria → Recarga la página e inténtalo de nuevo"), 415
        return None

    @app.after_request
    def headers(resp):
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
            "media-src 'self'; font-src 'self'; connect-src 'self'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'")
        return resp

    @app.after_request
    def localize(resp):
        """Messages are written (and saved) in Spanish; an English interface gets them in English."""
        if not resp.is_json or resp.direct_passthrough:  # passthrough: a file, as the i18n ones
            return resp
        # "text" elsewhere is the user's own content (scripts, transcripts)
        keys = ("error", "text") if request.path.startswith("/api/live/") else ("error",)
        data = resp.get_json()
        fields = list(_message_fields(data, keys))
        if fields and config.load_settings().get("ui_lang") == "en":
            for holder, key in fields:
                holder[key] = english(holder[key])
            resp.set_data(app.json.dumps(data))
        return resp

    # --- errors: always {"error": "cause → fix"} ---

    @app.errorhandler(UserError)
    def user_error(e: UserError):
        return jsonify(error=str(e)), 400

    @app.errorhandler(HTTPException)
    def http_error(e: HTTPException):
        messages = {
            404: "No se encontró lo que buscas → Recarga la página",
            403: "Acceso no permitido → Abre el vídeo desde Baitd",
            405: "Operación no permitida → Recarga la página",
        }
        msg = messages.get(e.code, f"Error {e.code} → Recarga la página e inténtalo de nuevo")
        return jsonify(error=msg), e.code

    @app.errorhandler(Exception)
    def unexpected(e: Exception):
        log.exception("Error inesperado en %s %s", request.method, request.path)
        return jsonify(error=_UNEXPECTED.format(type(e).__name__)), 500

    # --- page and assets ---

    @app.get("/")
    def index():
        settings = config.load_settings()
        lang = settings.get("ui_lang") if settings.get("ui_lang") in UI_LANGS else "es"
        strings = i18n[lang]

        def t(key: str) -> str:
            return strings.get(key) or i18n["es"].get(key) or key

        boot = {"version": __version__, "lang": lang, "total_steps": len(STEPS), "clip_steps": len(clip_pipeline.CLIP_STEPS),
                "presets": {k: v.to_dict() for k, v in captions.PRESETS.items()},
                "upload_exts": list(clip_sources.UPLOAD_EXTS)}
        return render_template("index.html", t=t, lang=lang, boot=boot)

    @app.get("/fonts/<path:name>")
    def fonts(name: str):
        available = {p.name for p in captions.FONTS_DIR.glob("*.ttf") if p.is_file()}
        if name not in available:  # plain file names only: no "..", no sub-folders
            abort(404)
        return send_from_directory(captions.FONTS_DIR, name, mimetype="font/ttf", max_age=86400)

    # --- settings ---

    @app.get("/api/settings")
    def get_settings():
        return jsonify(_masked_settings())

    @app.post("/api/settings")
    def post_settings():
        data = _body()
        update = {}
        for key, value in data.items():
            if key not in config.SETTINGS_DEFAULTS:
                continue
            if key == "cache_max_gb":
                update[key] = _cache_gb(value)
                continue
            if key in ("keep_sources", "check_updates"):
                if not isinstance(value, bool):
                    raise UserError(f"Valor no válido para '{key}'", "Revisa los ajustes")
                update[key] = value
                continue
            if key == "yt_cookies_browser":
                if value not in ("", *clip_sources.COOKIE_BROWSERS):
                    raise UserError("Ese navegador no sirve para la sesión de YouTube", "Elige uno de la lista")
                update[key] = value
                continue
            if key == "clip_max_height":
                if isinstance(value, str) and value.strip().isdigit():
                    value = int(value.strip())
                if type(value) is not int or value not in clip_sources.QUALITIES:
                    raise UserError("Calidad de descarga no válida", "Elige una de la lista")
                update[key] = value
                continue
            if key.startswith("live_"):
                update[key] = _live_setting(key, value)
                continue
            if key == "yt_cookies_file":
                if not isinstance(value, str):
                    raise UserError("Valor no válido para el archivo de cookies", "Revisa los ajustes")
                update[key] = str(clip_sources.check_cookie_file(value)) if value.strip().strip('"').strip() else ""
                continue
            if not isinstance(value, str):
                raise UserError(f"Valor no válido para '{key}'", "Revisa los ajustes")
            value = value.strip()
            if key in KEY_FIELDS and value.startswith(MASK):
                continue  # the masked placeholder came back unchanged
            if key == "llm_provider" and value not in _LLM_PROVIDERS:
                raise UserError("Proveedor de IA no válido", "Elige Gemini, OpenAI o un servidor compatible")
            if key == "compat_base_url" and value and not _compat_url_ok(value):
                raise UserError("Dirección del servidor compatible no válida",
                                "Usa https://, o http:// solo para este equipo o tu red local")
            if key == "llm_model" and len(value) > _MAX_LLM_MODEL:
                raise UserError("El nombre del modelo es demasiado largo", f"Usa como máximo {_MAX_LLM_MODEL} caracteres")
            update[key] = value
        if "ui_lang" in update and update["ui_lang"] not in UI_LANGS:
            raise UserError("Idioma de la interfaz no válido", "Elige español o inglés")
        if "theme" in update and update["theme"] not in THEMES:
            raise UserError("Tema no válido", "Elige oscuro o claro")
        current = config.load_settings()
        if ("compat_base_url" in update and update["compat_base_url"] != current.get("compat_base_url", "")
                and "compat_key" not in update):
            update["compat_key"] = ""  # the saved key belongs to the old server: never send it to a new one
        if update.get("output_dir"):  # "" = the default folder in the data dir
            check_output_dir(Path(update["output_dir"]))
        config.save_settings(update)
        if "live_hotkey" in update:
            live.reload_hotkey()
        with voice_lock:
            voice_cache.clear()  # a new key can change which voices are available
        return jsonify(_masked_settings())

    @app.get("/api/llm/models")
    def get_llm_models():
        provider = request.args.get("provider", "")
        if provider not in _LLM_PROVIDERS:
            raise UserError("Proveedor de IA no válido", "Elige Gemini, OpenAI o un servidor compatible")
        return jsonify(models=llm.list_models(provider, config.load_settings()),
                       default=llm.DEFAULT_MODELS[provider])

    # --- profiles ---

    @app.get("/api/profiles")
    def get_profiles():
        return jsonify(profiles=[p.to_dict() for p in _profiles()])

    @app.post("/api/profiles")
    def post_profile():
        p = _parse_profile(_body())
        config.save_profile(p)
        return jsonify(p.to_dict())

    @app.delete("/api/profiles/<profile_id>")
    def delete_profile(profile_id: str):
        profiles = _profiles()
        if not any(p.id == profile_id for p in profiles):
            abort(404)
        if len(profiles) <= 1:
            raise UserError("No se puede borrar el último perfil", "Crea otro perfil antes de borrar este")
        config.delete_profile(profile_id)
        return jsonify(profiles=[p.to_dict() for p in _profiles()])

    # --- voices and music ---

    @app.get("/api/voices")
    def get_voices():
        provider = request.args.get("provider", "")
        lang = request.args.get("lang", "").strip().lower()
        if provider not in tts.PROVIDERS:
            raise UserError(f"Proveedor de voz desconocido: {provider}", "Elige otro en Voz")
        if not lang:
            raise UserError("Falta el idioma", "Elige un idioma para el vídeo")
        key = (provider, lang)
        with voice_lock:
            cached = voice_cache.get(key)
        if cached is None:
            cached = tts.list_voices(provider, lang, config.load_settings())
            with voice_lock:
                voice_cache[key] = cached
        return jsonify(voices=cached)

    @app.get("/api/music")
    def get_music():
        tracks = [{"id": t["id"], "mood": t["mood"], "title": t["title"], "value": str(t["path"]),
                   "bundled": t["bundled"]} for t in audio.list_music()]
        return jsonify(moods=list(audio.MOODS), tracks=tracks)

    # --- scripts and jobs ---

    @app.post("/api/script")
    def post_script():
        data = _body()
        topic = data.get("topic")
        if not isinstance(topic, str) or not topic.strip():
            raise UserError("Falta el tema", "Escribe un tema")
        profile = _find_profile(data.get("profile_id"))
        script = llm.generate_script(topic.strip(), profile, config.load_settings())
        return jsonify(script.to_dict())

    @app.post("/api/jobs")
    def post_jobs():
        data = _body()
        topics = _topics(data)
        scripts = _scripts(data)
        profile = _find_profile(data.get("profile_id"))
        return jsonify(ids=queue.add(topics, profile, scripts))

    @app.get("/api/jobs")
    def get_jobs():
        return jsonify(jobs=[_public_job(j) for j in queue.list()])

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id: str):
        job_or_404(job_id)
        queue.cancel(job_id)
        return jsonify(ok=True)

    @app.post("/api/jobs/<job_id>/retry")
    def retry_job(job_id: str):
        job_or_404(job_id)
        try:
            queue.retry(job_id)
        except ValueError:
            return jsonify(error=str(UserError("Este trabajo no se puede reintentar",
                                               "Solo se reintentan los que fallaron o se cancelaron"))), 409
        return jsonify({})

    @app.delete("/api/jobs/<job_id>")
    def remove_job(job_id: str):
        job_or_404(job_id)
        queue.remove(job_id)
        return jsonify(ok=True)

    @app.post("/api/jobs/clear")
    def clear_jobs():
        queue.clear_finished()
        return jsonify(ok=True)

    @app.get("/api/jobs/<job_id>/video")
    def job_video(job_id: str):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":  # no embedding from other sites
            abort(403)
        job = _public_job(job_or_404(job_id))
        if not job["has_video"]:
            abort(404)
        return send_file(Path(job["output"]) / "video.mp4", mimetype="video/mp4", conditional=True)

    def finished_folder(job_id: str) -> tuple[dict, Path]:
        job = job_or_404(job_id)
        folder = Path(job["output"]) if job["output"] else None
        if job["status"] != "done" or folder is None or not folder.is_dir():
            abort(404)
        return job, folder

    @app.get("/api/jobs/<job_id>/clips")
    def job_clips(job_id: str):
        job, folder = finished_folder(job_id)
        if job["kind"] == "short":
            clips = [{"file": "video.mp4", "title": job["topic"]}] if (folder / "video.mp4").is_file() else []
        else:
            clips = _listed_clips(folder)
        return jsonify(clips=clips, aspect=queue.aspect(job_id))

    @app.post("/api/jobs/<job_id>/clips/<file>/retitle")
    def retitle_clip(job_id: str, file: str):
        _body()
        job, folder = finished_folder(job_id)
        item = queue.item(job_id)
        if job["kind"] == "short" or item is None or not _CLIP_FILE.fullmatch(file) or not (folder / file).is_file():
            abort(404)
        new = clip_pipeline.retitle_clip(item, folder, file, config.load_settings())
        if new is None:
            abort(404)
        return jsonify(new)

    @app.get("/api/jobs/<job_id>/files/<file>")
    def job_file(job_id: str, file: str):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":  # no embedding from other sites
            abort(403)
        _, folder = finished_folder(job_id)
        if not _CLIP_FILE.fullmatch(file) or not (folder / file).is_file():
            abort(404)
        return send_file(folder / file, mimetype="video/mp4", conditional=True)

    @app.post("/api/jobs/<job_id>/open-folder")
    def open_folder(job_id: str):
        job = job_or_404(job_id)  # the folder comes from the queue, never from the request
        folder = Path(job["output"]) if job["output"] else None
        if folder is None or not folder.is_dir():
            raise UserError("Este vídeo aún no tiene carpeta", "Espera a que termine")
        try:
            _open_folder(folder)
        except OSError:
            raise UserError("No se pudo abrir la carpeta", f"Ábrela a mano: {folder}") from None
        return jsonify(ok=True)

    # --- clipping ---

    # Chunked uploads (F3): begin (JSON) -> PUT raw chunks in order -> finish (JSON), or DELETE to abort.
    # One lock per upload keeps a chunk, the finish and an abort of the same upload from interleaving.
    upload_locks: dict[str, threading.Lock] = {}
    upload_locks_guard = threading.Lock()

    def upload_lock(upload_id: str) -> threading.Lock:
        with upload_locks_guard:
            return upload_locks.setdefault(upload_id, threading.Lock())

    def forget_upload(upload_id: str) -> None:
        with upload_locks_guard:
            upload_locks.pop(upload_id, None)

    def pending_upload_or_404(upload_id: str) -> tuple[Path, int, str]:
        pending = clip_sources.pending_upload(upload_id)
        if pending is None:
            abort(404)
        return pending

    def offset_conflict(cause: str, received: int):
        return jsonify(error=str(UserError(cause, "Vuelve a subir el archivo")), offset=received), 409

    @app.post(_UPLOAD_PATH)
    def begin_upload():
        """Everything is checked here, before a byte is stored: the name, its extension, the size, the disk."""
        data = _body()
        name, size = data.get("name"), data.get("size")  # the name is only a display title and an extension
        if not isinstance(name, str) or not name.strip() or len(name) > 255:
            raise UserError("El nombre del archivo no es válido", "Cambia el nombre del archivo y vuelve a subirlo")
        clip_sources.upload_ext(name)
        if type(size) is not int or size < 0:
            raise UserError("La subida no indica su tamaño", "Vuelve a subir el archivo desde Baitd")
        if size == 0:
            raise UserError("El archivo está vacío", "Elige otro archivo")
        if size > _UPLOAD_MAX:
            raise UserError("El archivo es demasiado grande (máximo 40 GB)", "Recorta el video o usa uno más corto")
        if size * 1.1 > clip_sources.free_bytes(clip_sources.sources_dir()):
            raise UserError(f"No hay espacio suficiente para subir el archivo (~{size * 1.1 / 1e9:.1f} GB)",
                            "Libera espacio en el disco")
        return jsonify(upload_id=clip_sources.begin_upload(name, size))

    @app.put("/api/uploads/<upload_id>")
    def put_upload_chunk(upload_id: str):
        """Append one chunk; `offset` must equal the bytes received so far (else 409 with that number)."""
        pending_upload_or_404(upload_id)  # no lock is made for an id that is not an upload
        with upload_lock(upload_id):
            path, size, _name = pending_upload_or_404(upload_id)
            received = path.stat().st_size
            offset = request.args.get("offset", "")
            if not re.fullmatch(r"[0-9]{1,15}", offset):
                raise UserError("La subida no indica dónde sigue", "Vuelve a subir el archivo desde Baitd")
            if int(offset) != received:
                return offset_conflict("La subida no sigue donde se quedó", received)
            length = request.content_length
            if not length:  # missing (chunked transfer) or an empty chunk
                raise UserError("La subida no indica su tamaño", "Vuelve a subir el archivo desde Baitd")
            if length > UPLOAD_CHUNK_MAX:
                raise UserError("Un trozo de la subida es demasiado grande", "Recarga la página y vuelve a subirlo")
            if received + length > size:
                raise UserError("La subida es más grande de lo indicado", "Vuelve a subir el archivo")
            got = 0
            try:
                with open(path, "ab") as f:
                    while got < length:
                        chunk = request.stream.read(min(_CHUNK, length - got))
                        if not chunk:
                            break
                        f.write(chunk)
                        got += len(chunk)
                if got != length:
                    raise UserError("La subida se interrumpió", "Vuelve a subir el archivo")
            except BaseException as e:
                _truncate(path, received)  # a cut chunk is not kept: the next try starts at the same offset
                if isinstance(e, OSError):
                    raise UserError("No se pudo guardar la subida", "Libera espacio en el disco") from None
                raise
        return jsonify(offset=received + got)

    @app.post("/api/uploads/<upload_id>/finish")
    def finish_upload(upload_id: str):
        """All bytes are in: probe and register the source (same answer as the old one-shot upload)."""
        _body()
        pending_upload_or_404(upload_id)  # no lock is made for an id that is not an upload
        with upload_lock(upload_id):
            path, size, _name = pending_upload_or_404(upload_id)
            received = path.stat().st_size
            if received != size:
                return offset_conflict("La subida aún no está completa", received)
            src = clip_sources.complete_upload(upload_id)  # probes; removes the folder on failure
        forget_upload(upload_id)
        return jsonify(source_id=src.id, title=src.title, duration=src.duration, has_video=src.has_video)

    @app.delete("/api/uploads/<upload_id>")
    def abort_upload(upload_id: str):
        """Cancel an unfinished upload: its partial file goes. A finished one is a source (DELETE /api/sources)."""
        _body()
        pending_upload_or_404(upload_id)  # no lock is made for an id that is not an upload
        with upload_lock(upload_id):  # waits for a chunk still being written
            pending_upload_or_404(upload_id)
            clip_sources.delete_source(upload_id)
        forget_upload(upload_id)
        return jsonify(ok=True)

    @app.post("/api/clips")
    def post_clips():
        data = _body()
        profile = _find_profile(data.get("profile_id"))
        mode = data.get("mode")
        if mode not in ("auto", "review"):
            raise UserError("Modo de clipping no válido", "Elige automático o con revisión")
        url, source_id = data.get("url"), data.get("source_id")
        if (url is None) == (source_id is None):
            raise UserError("Indica un enlace o un video subido, no ambos", "Pega un enlace o sube un archivo")
        overrides = data.get("overrides", {})
        try:
            if not isinstance(overrides, dict):
                raise ValueError("overrides must be an object")
            ClipProfile.from_dict({**profile.clipping.to_dict(), **overrides})
        except ValueError:
            raise UserError("Ajustes de clipping no válidos",
                            "Revisa número de clips y duración en el perfil") from None
        if url is not None:
            if not isinstance(url, str) or not url.strip():
                raise UserError("Ese enlace no es válido", "Pega un enlace http o https de YouTube u otro sitio")
            url = clip_sources.normalize_url(url)  # "youtu.be/x", "Mira este video https://…"
            clip_sources.check_url(url)
            source = {"url": url}
        else:
            source = {"source_id": clip_sources.load_source(source_id).id}
        payload = {"source": source, "overrides": overrides}
        chat_id = data.get("chat_id")
        if chat_id is not None:
            clip_chat.load(chat_id)  # a bad or missing id fails here, not hours into the job
            payload["chat_id"] = chat_id
        job_id = queue.add_clip_job("clip_auto" if mode == "auto" else "clip_analyze", payload, profile)
        return jsonify(job_id=job_id)

    @app.post("/api/chats")
    def post_chat():
        """The chat file of a finished stream (TwitchDownloader's JSON), read once and kept small."""
        text = _body().get("text")
        if not isinstance(text, str):
            raise UserError("Falta el archivo del chat", "Elige el archivo .json del chat")
        messages = clip_chat.parse(text)
        return jsonify(chat_id=clip_chat.save(messages), messages=len(messages))

    def analysis_or_404(analysis_id: str) -> dict:
        if not _ID.fullmatch(analysis_id) or not (clip_pipeline.analyses_dir() / f"{analysis_id}.json").is_file():
            abort(404)
        return clip_pipeline.load_analysis(analysis_id)

    @app.get("/api/analyses/<analysis_id>")
    def get_analysis(analysis_id: str):
        analysis = analysis_or_404(analysis_id)
        src = clip_sources.load_source(analysis["source_id"])
        channel = clip_pipeline.cam_channel(src, analysis)
        return jsonify(source=_public_source(src), moments=analysis["moments"],
                       language=analysis["transcript"]["language"],
                       cam_channel=channel, remembered_cam=clip_camaras.load(channel))

    @app.post("/api/analyses/<analysis_id>/export")
    def export_analysis(analysis_id: str):
        data = _body()
        analysis = analysis_or_404(analysis_id)
        src = clip_sources.load_source(analysis["source_id"])
        moments = _export_moments(data.get("moments"), analysis, src)
        # "Usar este recuadro para todos los clips de ...": a box keeps it for the channel, false forgets it
        remember = data.get("remember_cam")
        box = None if remember is None or remember is False else _cam_box(remember, src)
        profile = _find_profile(data["profile_id"]) if "profile_id" in data else _profiles()[0]
        channel = clip_pipeline.cam_channel(src, analysis)
        if channel and box is not None:  # before queueing: a failure here leaves no job behind
            clip_camaras.remember(channel, box, src.width, src.height)
        elif channel and remember is False:
            clip_camaras.forget(channel)
        payload = {"analysis_id": analysis_id, "moments": moments}
        if data.get("cam_resolved") is True:  # from a review card: it decided each moment's framing
            payload["cam_resolved"] = True
        job_id = queue.add_clip_job("clip_export", payload, profile)
        return jsonify(job_id=job_id)

    @app.delete("/api/analyses/<analysis_id>")
    def delete_analysis(analysis_id: str):
        if not _ID.fullmatch(analysis_id):
            abort(404)
        file = clip_pipeline.analyses_dir() / f"{analysis_id}.json"
        if not file.is_file():
            abort(404)
        if analysis_id in queue.unfinished_refs()[1]:
            return jsonify(error=str(UserError("Este análisis tiene una exportación en la cola",
                                               "Espera a que termine o cancélala"))), 409
        try:
            src = clip_sources.load_source(json.loads(file.read_text(encoding="utf-8")).get("source_id"))
        except (OSError, ValueError, AttributeError, UserError):
            src = None  # damaged analysis or source already gone: only the analysis is removed
        if src is not None:  # the source goes too unless kept or still needed by a queued item
            clip_pipeline._release_source(src, config.load_settings(), queue.held_refs)
        clip_pipeline.delete_analysis(analysis_id)
        return jsonify(ok=True)

    @app.delete("/api/sources/<source_id>")
    def delete_source(source_id: str):
        """The "Quitar archivo" button: an upload no job has used yet, never one still needed."""
        _body()
        # No meta.json = an upload still in progress (or being probed): only DELETE /api/uploads/<id> removes it
        if not clip_sources.valid_id(source_id) or not (clip_sources.sources_dir() / source_id / "meta.json").is_file():
            abort(404)
        if clip_pipeline.source_needed(source_id, queue.held_refs):
            return jsonify(error=str(UserError("Ese video lo usa un trabajo de la cola o un análisis",
                                               "Espera a que termine o descarta el análisis"))), 409
        clip_sources.delete_source(source_id)
        return jsonify(ok=True)

    @app.get("/api/sources/<source_id>/media")
    def source_media(source_id: str):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":  # no embedding from other sites
            abort(403)
        try:
            src = clip_sources.load_source(source_id)
        except UserError:
            abort(404)
        return send_file(src.path, conditional=True)

    # --- en directo ---

    def channel_row(ch) -> dict:
        st = live.statuses.get(ch.id)
        known = st is not None
        return {**ch.to_dict(), "live": st.live if known else None, "title": st.title if known else None,
                "viewers": st.viewers if known else None, "name": st.name if known else None,
                "checked_at": st.checked_at if known else None}

    def channel_rows() -> list[dict]:
        return [channel_row(c) for c in live_channels.load_channels()]

    @app.get("/api/live/channels")
    def get_live_channels():
        live.statuses.touch()
        return jsonify(channels=channel_rows())

    @app.post("/api/live/channels/refresh")
    def refresh_live_channels():
        _body()
        live.statuses.refresh()  # in the background: the next GET shows the new statuses
        return jsonify(channels=channel_rows())

    @app.post("/api/live/channels")
    def post_live_channel():
        data = _body()
        url, mine = data.get("url"), data.get("mine", False)
        if not isinstance(url, str) or not url.strip():
            raise UserError("Falta el enlace del canal", "Pega el enlace del canal, por ejemplo kick.com/tu_canal")
        if not isinstance(mine, bool):
            raise UserError("Valor no válido para «Es mío»", "Recarga la página e inténtalo de nuevo")
        ch = live_channels.add_channel(url, mine)
        live.channels_changed()
        live.statuses.refresh()
        return jsonify(channel_row(ch))

    @app.patch("/api/live/channels/<channel_id>")
    def patch_live_channel(channel_id: str):
        data = _body()
        if "mine" in data and not isinstance(data["mine"], bool):
            raise UserError("Valor no válido para «Es mío»", "Recarga la página e inténtalo de nuevo")
        if "framing" in data and data["framing"] not in live_channels.FRAMINGS:
            raise UserError("Formato no válido", "Elige Cara o Partido")
        if "delay_s" in data:
            delay = data["delay_s"]
            if delay is not None and (isinstance(delay, bool) or not isinstance(delay, (int, float))
                                      or not math.isfinite(delay) or not 0 <= delay <= _MAX_DELAY_S):
                raise UserError("Retraso no válido", f"Usa un número de segundos entre 0 y {_MAX_DELAY_S}")
        with live_channels._LOCK:  # read-modify-write of the list, as add_channel does
            chs = live_channels.load_channels()
            ch = next((c for c in chs if c.id == channel_id), None)
            if ch is None:
                abort(404)
            if "mine" in data:
                ch.mine = data["mine"]
            if "framing" in data:
                ch.framing = data["framing"]
            if "delay_s" in data:
                ch.delay_s = None if data["delay_s"] is None else float(data["delay_s"])
            live_channels.save_channels(chs)
        live.channels_changed()
        return jsonify(channel_row(ch))

    @app.delete("/api/live/channels/<channel_id>")
    def delete_live_channel(channel_id: str):
        _body()
        with live_channels._LOCK:
            chs = live_channels.load_channels()
            if not any(c.id == channel_id for c in chs):
                abort(404)
            if live.capturing_channel_id() == channel_id:
                return jsonify(error=str(UserError("Ese canal se está capturando ahora",
                                                   "Detén la captura antes de quitarlo"))), 409
            live_channels.save_channels([c for c in chs if c.id != channel_id])
        live.statuses.forget(channel_id)
        live.channels_changed()
        return jsonify(ok=True)

    @app.post("/api/live/capture")
    def post_live_capture():
        channel_id = _body().get("channel_id")
        if not isinstance(channel_id, str):
            raise UserError("Ese canal ya no está en la lista", "Recarga la página y elige otro canal")
        live.start(channel_id)  # only starts the capture thread: it connects in the background
        return jsonify(live.status())

    @app.delete("/api/live/capture")
    def delete_live_capture():
        _body()
        live.stop(wait=False)  # the last cuts and the clean-up run on the worker thread
        return jsonify(live.status())

    @app.post("/api/live/mark")
    def post_live_mark():
        _body()
        return jsonify(live.mark("button"))

    @app.get("/api/live/status")
    def get_live_status():
        since = request.args.get("since", "0")
        return jsonify(live.status(int(since) if re.fullmatch(r"[0-9]{1,15}", since) else 0))

    @app.get("/api/live/moments")
    def get_live_moments():
        return jsonify(moments=live_store.list_moments())

    @app.get("/api/live/moments/<analysis_id>/thumb")
    def live_moment_thumb(analysis_id: str):
        if request.headers.get("Sec-Fetch-Site") == "cross-site":  # no embedding from other sites
            abort(403)
        path = live_store.thumb_path(analysis_id)
        if path is None:
            abort(404)
        return send_file(path, mimetype="image/jpeg", conditional=True)

    @app.post("/api/live/moments/<analysis_id>/ai")
    def post_live_moment_ai(analysis_id: str):
        """"Título con IA" in review: queue the job that asks the AI for a title (the span never moves)."""
        data = _body()
        if analysis_or_404(analysis_id).get("origin") != "live":
            abort(404)
        profile = _find_profile(data["profile_id"]) if "profile_id" in data else _profiles()[0]
        return jsonify(job_id=queue.add_clip_job("live_title", {"analysis_id": analysis_id}, profile))

    @app.post("/api/ytdlp/update")
    def ytdlp_update():
        _body()
        return jsonify(version=ytdlp_loader.update_ytdlp())

    @app.get("/api/update")
    def get_update():
        latest = updater.state.get("latest")
        return jsonify(current=__version__, latest=latest, can_install=updater.can_install(latest))

    @app.post("/api/update/install")
    def post_update_install():
        _body()
        latest = updater.state.get("latest")
        if not updater.can_install(latest):
            return jsonify(error="Esta instalación no se puede actualizar sola → Descarga la versión nueva desde la página de Baitd"), 409
        busy = jsonify(error=str(UserError("Ya se está descargando la actualización", "Espera a que termine")))
        if updater.installing or not updater.install_lock.acquire(blocking=False):
            return busy, 409
        try:
            if updater.installing:  # launched between the check above and taking the lock
                return busy, 409
            path = updater.download_and_verify(latest, config.data_dir() / "actualizaciones")
            updater.launch_installer(path)
            updater.installing = True  # Baitd closes in a moment; the installer must not be removed or started twice
        finally:
            updater.install_lock.release()

        def stop() -> None:
            queue.stop()  # a running job goes back to pending
            if shutdown is not None:
                shutdown()
        threading.Timer(0.3, stop).start()  # after this response has been sent
        return jsonify(ok=True)

    @app.post("/api/shutdown")
    def post_shutdown():
        """Quit the app (the macOS .app has no console to press Ctrl+C in)."""
        def stop() -> None:
            queue.stop()  # a running job goes back to pending
            if shutdown is not None:
                shutdown()
        threading.Timer(0.3, stop).start()  # after this response has been sent
        return jsonify(ok=True)

    @app.post("/api/focus")
    def post_focus():
        """Baitd was opened again: bring the window to the front. ok=False when it runs in a browser,
        so the second start opens the browser instead."""
        return jsonify(ok=bool(focus and focus()))

    return app
