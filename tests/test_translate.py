import ast
import json
import re
from pathlib import Path

import pytest

import baitd
from baitd import config
from baitd.jobqueue import JobQueue
from baitd.web import server
from baitd.web.translate import translator

from test_server import LocalClient, queue, runner  # noqa: F401  (fixtures)

SRC = Path(baitd.__file__).resolve().parent
I18N = SRC / "web" / "static" / "i18n"
_ERRORS = {"UserError", "HotkeyError", "AuthError", "NotFoundError", "ContentBlocked", "QuotaExhausted"}
_SPANISH = re.compile(r"[áéíóúñ¿¡]|\b(el|la|los|las|que|para|con|del|una)\b", re.IGNORECASE)


def _load(lang):
    return json.loads((I18N / f"{lang}.json").read_text("utf-8"))


@pytest.fixture(scope="module")
def english():
    return translator(_load("es"), _load("en"))


def _literals(node):
    """Every text a message argument can be: literals as they are, f-strings with a stand-in per value."""
    if isinstance(node, ast.JoinedStr):
        yield "".join(v.value if isinstance(v, ast.Constant) else "7" for v in node.values)
    elif isinstance(node, ast.Constant):
        if isinstance(node.value, str) and " " in node.value:
            yield node.value
    else:
        for child in ast.iter_child_nodes(node):
            yield from _literals(child)


def _source_messages():
    out = set()
    for path in SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text("utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            name = getattr(node.func, "id", getattr(node.func, "attr", ""))
            args = [*node.args, *(k.value for k in node.keywords)] if name in _ERRORS else \
                [k.value for k in node.keywords if k.arg in ("connect_fix", "not_found_fix")]
            for arg in args:
                out.update((path.name, text) for text in _literals(arg))
    return sorted(out)


def _indirect_messages():
    from baitd import jobqueue, updater
    from baitd.live import capture, session
    from baitd.stock import cache
    return [*session.TEXTS.values(), *capture._TEXTS.values(), cache.DOWNLOAD_FIX,
            updater._SAVE_FAILED.cause, updater._SAVE_FAILED.fix,
            jobqueue._UNEXPECTED.format("OSError"), server._UNEXPECTED.format("OSError"),
            *(t for row in server._LIVE_INTS.values() for t in row[2:]),
            "No se encontró lo que buscas → Recarga la página", "Acceso no permitido → Abre el vídeo desde Baitd",
            "Operación no permitida → Recarga la página", "Error 418 → Recarga la página e inténtalo de nuevo"]


def test_every_error_in_the_source_has_english(english):
    messages = _source_messages()
    assert len(messages) > 150  # the walker really found them
    left = [(f, t) for f, t in messages if english(t) == t or _SPANISH.search(english(t))]
    assert not left, left


def test_indirect_messages_have_english(english):
    left = [t for t in _indirect_messages() if english(t) == t or _SPANISH.search(english(t))]
    assert not left, left


@pytest.mark.parametrize("spanish, expected", [
    ("Falta la clave de Gemini → Añádela en Ajustes", "The Gemini key is missing → Add it in Settings"),
    ("La clave del servidor compatible no es válida → Revísala en Ajustes",
     "The key for the compatible server is not valid → Check it in Settings"),
    ("La voz 'abc' no existe en ElevenLabs → Cambia la voz en el perfil",
     "The voice 'abc' does not exist on ElevenLabs → Change the voice in the profile"),
    ("Se acabó la cuota de Gemini para el modelo 'g' (20 peticiones al día en el plan gratis) → "
     "Elige otro modelo en Ajustes, espera a que se renueve (la diaria, mañana) o revisa tu plan",
     "The Gemini quota is used up for the model 'g' (20 requests per day on the free plan) → "
     "Choose another model in Settings, wait for it to renew (the daily one, tomorrow) or check your plan"),
    ("El servidor compatible tardó demasiado en responder → Inténtalo de nuevo o prueba otro modelo",
     "The compatible server took too long to respond → Try again or try another model"),
    (r"No se puede usar la carpeta de salida C:\Mis videos → Elige otra carpeta en Ajustes",
     r"The output folder C:\Mis videos cannot be used → Choose another folder in Settings"),
])
def test_composed_messages(english, spanish, expected):
    assert english(spanish) == expected


def test_unknown_text_is_left_alone(english):
    assert english("HTTP Error 403: Forbidden") == "HTTP Error 403: Forbidden"
    assert english("") == ""


def test_placeholders_match_between_languages():
    es, en = _load("es"), _load("en")
    for key in (k for k in es if k.startswith("msg.")):
        assert sorted(re.findall(r"\{\d\}", es[key])) == sorted(re.findall(r"\{\d\}", en[key])), key


@pytest.fixture
def client(queue):
    app = server.create_app(queue)
    app.test_client_class = LocalClient
    return app.test_client()


def test_errors_follow_the_interface_language(client):
    bad = {"profile_id": "default"}
    assert client.post("/api/script", json=bad).json["error"] == "Falta el tema → Escribe un tema"
    assert client.post("/api/settings", json={"ui_lang": "en"}).status_code == 200
    assert client.post("/api/script", json=bad).json["error"] == "Missing topic → Type a topic"
    assert client.get("/nope").json["error"] == "What you are looking for was not found → Reload the page"
    r = client.post("/api/settings", data="x", content_type="text/plain")
    assert r.status_code == 415 and r.json["error"] == "The request must be JSON → Reload the page and try again"


def test_saved_job_errors_follow_the_interface_language(tmp_data):
    stored = "Falta la clave de Gemini → Añádela en Ajustes"
    path = tmp_data / "queue.json"
    path.write_text(json.dumps([{"id": "a" * 12, "topic": "Falta el tema", "status": "error",
                                 "error": stored, "profile": {}}]), "utf-8")
    app = server.create_app(JobQueue(path))
    app.test_client_class = LocalClient
    client = app.test_client()
    assert client.get("/api/jobs").json["jobs"][0]["error"] == stored
    config.save_settings({"ui_lang": "en"})
    job = client.get("/api/jobs").json["jobs"][0]
    assert job["error"] == "The Gemini key is missing → Add it in Settings"
    assert job["topic"] == "Falta el tema"  # the user's own words are never translated


def test_live_texts_follow_the_interface_language(queue, tmp_data):
    from baitd.live.session import LiveManager
    live = LiveManager(tmp_data, config.load_settings)
    app = server.create_app(queue, live=live)
    app.test_client_class = LocalClient
    client = app.test_client()
    config.save_settings({"ui_lang": "en"})
    try:
        mark = client.post("/api/live/mark", json={}).json
        assert mark["text"] == "No capture is running → Choose a channel and press Capture"
        assert client.get("/api/live/status").json["events"][-1]["text"] == mark["text"]
    finally:
        live.close()
