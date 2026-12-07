"""
EasyLang — serveur du dictionnaire (Flask + larousse_api).

Installation :   pip install flask larousse-api-sunbro
Lancement    :   python app.py        →  http://127.0.0.1:5000

Routes
  GET /dict/fr?word=despotique   définitions structurées (JSON)   (aussi : ?q=mot, ou ?=mot)
  GET /health                    état du serveur
  GET /  et  /<fichier>          sert le dossier public (index.html, leçons, etc.)

Réponse de /dict/fr (200) :
  {
    "found": true, "word": "despotique", "pos": null, "etymology": null,
    "definitions": [
      {"n": 1, "text": "Qui est propre au despote, qui gouverne en despote",
       "examples": ["Gouvernement despotique.", "Souverain despotique."],
       "synonyms": ["autocratique", "dictatorial", "totalitaire", "tyrannique"],
       "antonyms": ["libéral"]}
    ]
  }
Mot introuvable  → 404 {"found": false, "word": "...", "definitions": []}
Mot manquant     → 400 {"error": "..."}
Larousse injoignable / erreur interne → 502 {"error": "..."}
"""
import os
import re
import time
from functools import lru_cache

from flask import Flask, jsonify, request, send_from_directory, abort

try:  # le module renvoie parfois [] à tort : on réessaie (voir fetch_definitions)
    from larousse_api import larousse
except Exception as exc:  # module absent : le serveur démarre quand même
    larousse = None
    _IMPORT_ERROR = exc

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# Dossier public : ./public s'il existe, sinon le dossier du projet.
PUBLIC_DIR = os.path.join(BASE_DIR, "public") if os.path.isdir(os.path.join(BASE_DIR, "public")) else BASE_DIR
BLOCKED_SUFFIXES = (".py", ".pyc", ".env", ".ini", ".cfg", ".toml", ".sqlite", ".db")

app = Flask(__name__, static_folder=None)
app.json.ensure_ascii = False  # accents lisibles dans le JSON


# ───────────────────────── CORS (accès public) ─────────────────────────
@app.after_request
def add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "Content-Type, Accept"
    resp.headers["Access-Control-Max-Age"] = "86400"
    return resp


@app.route("/dict/<path:_any>", methods=["OPTIONS"])
def preflight(_any):
    return ("", 204)


# ───────────────────────── Analyse des définitions ─────────────────────────
_LABEL = re.compile(r"^(synonymes?|contraires?|antonymes?)\s*:?\s*(.*)$", re.I)
_SENTENCE_SPLIT = re.compile(r"(?<=[.!?])\s+(?=[A-ZÀ-ÖØ-Þ«\"])")


def _split_list(line):
    return [p.strip() for p in re.split(r"\s+-\s+", line) if p.strip()]


def parse_definition(raw, fallback_n):
    """'1. Texte : Exemple. Autre.\\nSynonymes :\\na - b\\nContraire :\\nc'  →  dict structuré."""
    lines = [l.strip() for l in str(raw).split("\n") if l.strip()]
    head = lines.pop(0) if lines else ""
    m = re.match(r"^(\d+)\.\s*(.*)$", head)
    n = int(m.group(1)) if m else fallback_n
    head = m.group(2) if m else head
    text, sep, example = head.partition(" : ")
    d = {
        "n": n,
        "text": text.strip(),
        "examples": [s.strip() for s in _SENTENCE_SPLIT.split(example) if s.strip()] if sep else [],
        "synonyms": [],
        "antonyms": [],
    }
    current = None
    for line in lines:
        lm = _LABEL.match(line)
        if lm:
            current = "synonyms" if lm.group(1).lower().startswith("syn") else "antonyms"
            if lm.group(2):
                d[current].extend(_split_list(lm.group(2)))
            continue
        if current:
            d[current].extend(_split_list(line))
    return d


# ───────────────────────── Accès Larousse ─────────────────────────
class LarousseUnavailable(Exception):
    pass


@lru_cache(maxsize=512)
def _cached(word):
    """Ne met en cache que les résultats NON vides (un [] ne doit jamais être mémorisé)."""
    defs = _call_larousse(word)
    if not defs:
        raise KeyError(word)
    return tuple(defs)


def _call_larousse(word):
    if larousse is None:
        raise LarousseUnavailable(f"Module larousse_api indisponible : {_IMPORT_ERROR}")
    try:
        return list(larousse.get_definitions(word) or [])
    except Exception as exc:
        raise LarousseUnavailable(f"Larousse injoignable : {exc}") from exc


def fetch_definitions(word, attempts=3):
    """Le module renvoie parfois [] alors que le mot existe : on réessaie avant de conclure « introuvable »."""
    try:
        return list(_cached(word))
    except KeyError:
        pass
    last_error = None
    for i in range(attempts - 1):
        time.sleep(0.4 * (i + 1))
        try:
            return list(_cached(word))
        except KeyError:
            continue
        except LarousseUnavailable as exc:
            last_error = exc
    if last_error:
        raise last_error
    return []


def get_word_param():
    """?word=mot, ?q=mot ou ?=mot (premier paramètre quel que soit son nom)."""
    for key in ("word", "mot", "q"):
        v = request.args.get(key)
        if v:
            return v.strip()
    for v in request.args.values():
        if v and v.strip():
            return v.strip()
    return ""


# ───────────────────────── Routes ─────────────────────────
@app.get("/dict/fr")
def dict_fr():
    word = get_word_param()
    if not word:
        return jsonify(error="Paramètre manquant : utilisez /dict/fr?word=mot"), 400
    if len(word) > 60:
        return jsonify(error="Mot trop long."), 400
    word = word.lower()
    try:
        raw_defs = fetch_definitions(word)
    except LarousseUnavailable as exc:
        return jsonify(found=False, word=word, definitions=[], error=str(exc)), 502
    except Exception as exc:  # pragma: no cover
        return jsonify(found=False, word=word, definitions=[], error=f"Erreur interne : {exc}"), 502
    if not raw_defs:
        return jsonify(found=False, word=word, definitions=[]), 404
    definitions = [parse_definition(r, i + 1) for i, r in enumerate(raw_defs)]
    return jsonify(found=True, word=word, pos=None, etymology=None, definitions=definitions)


@app.get("/health")
def health():
    return jsonify(status="ok", larousse=larousse is not None)


@app.get("/")
def index():
    return send_from_directory(PUBLIC_DIR, "index.html")


@app.get("/<path:filename>")
def public_files(filename):
    if filename.startswith(".") or "/." in filename or filename.lower().endswith(BLOCKED_SUFFIXES):
        abort(404)
    return send_from_directory(PUBLIC_DIR, filename)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=True)
