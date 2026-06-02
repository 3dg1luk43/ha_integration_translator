"""Standalone translation utility for Home Assistant custom integrations.

Translates a canonical ``en.json`` into Home Assistant supported languages and,
optionally, a frontend card ``const TRANSLATIONS = { ... }`` object.

Highlights
----------
* Pluggable translation engines: a local, offline `argos-translate` backend
  (default, fast) with automatic same-run fallback to `deep-translator` (Google)
  for languages argos cannot reach -- re-evaluated per language.
* Structural protection: placeholders ``{name}`` *and* markdown / formatting
  (``**bold**``, ``[links](url)``, ``code``, HTML, newlines) are preserved and
  validated. Malformed translations are retried, repaired, or fall back to the
  source string -- never committed broken.
* Untranslated detection: a value that comes back identical to its English
  source (i.e. not actually translated) triggers the next engine in the chain
  and is reported.
* A sidecar manifest (``.translation-meta.json``) records whether each value was
  produced by the script (``machine``) or edited by a human (``human``). A real
  translation need (missing key or changed English) always re-translates;
  protection only blocks unnecessary churn so contributor PRs are not clobbered.
* Smooth local setup: if dependencies are missing the script creates/uses a
  ``.venv`` in the current directory and installs them.
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

# Third-party imports (requests, deep-translator, argostranslate) are loaded
# lazily so the localhost bootstrap can install them before they are needed.

# List of supported languages by Home Assistant
LANGUAGES_URL = "https://raw.githubusercontent.com/home-assistant/frontend/dev/src/translations/translationMetadata.json"

# HA language code -> Google (deep-translator) API code.
LANG_API_MAP = {
    "en-GB": None,  # British English
    "es-419": "es",  # Latin American Spanish
    "gsw": "de",  # Swiss German
    "he": "iw",  # Hebrew
    # "kw": None,  # Cornish, not supported by Google Translate
    "nb": "no",  # Norwegian Bokmål
    "nn": None,  # Norwegian Nynorsk
    "pt-BR": "pt",  # Brazilian Portuguese
    "sr": None,  # Serbian in Cyrillic, not supported by Google Translate
    "sr-Latn": "sr",  # Serbian in Latin
    # "zh-HK": "zh-CN",  # Hong Kong Chinese
    "zh-Hans": "zh-CN",  # Simplified Chinese
    "zh-Hant": "zh-TW",  # Traditional Chinese
}

# HA language code -> argos-translate code (only where it differs from the
# leading subtag). For everything else we fall back to the leading subtag,
# e.g. "es-419" -> "es", "pt-BR" -> "pt".
ARGOS_LANG_MAP = {
    "en-GB": None,
    "zh-Hans": "zh",
    "zh-Hant": "zt",  # argos uses "zt" for Traditional Chinese
    "nb": "nb",
    "nn": None,
}

TRANSLATIONS_MARKER = "const TRANSLATIONS ="
DEFAULT_LOCKS_FILENAME = ".translation-locks.json"
DEFAULT_META_FILENAME = ".translation-meta.json"
META_VERSION = 1

# Engine identifiers.
ENGINE_AUTO = "auto"
ENGINE_ARGOS = "argos"
ENGINE_GOOGLE = "google"

# ---------------------------------------------------------------------------
# Structural protection (placeholders + markdown + formatting)
# ---------------------------------------------------------------------------

# Named HA/Jinja placeholders: {key}, {key:format}. NOT numeric tokens {0}, {1}
# (those are reserved as our transport tokens).
_PH_RE = re.compile(r"\{[^{}\d][^{}]*\}")
# Any full {…} token in finished text (used for validation).
_ANY_PH_RE = re.compile(r"\{[^{}]+\}")
# Numeric transport tokens, optionally with translator-inserted whitespace.
_NUM_TOKEN_RE = re.compile(r"\{(\d+)\}")
_NUM_TOKEN_WS_RE = re.compile(r"\{\s*(\d+)\s*\}")

# Opaque sequences whose entire match must survive verbatim.
_CODE_SPAN_RE = re.compile(r"`[^`]*`")
_HTML_TAG_RE = re.compile(r"</?[a-zA-Z][^>]*>")
_HTML_ENTITY_RE = re.compile(r"&[a-zA-Z#][a-zA-Z0-9]*;")
_LINK_RE = re.compile(r"(!?)\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"\*\*|__")

# Brand / proper-noun glossary: terms that must never be translated (engines
# otherwise mangle them, e.g. "WashData" -> "Washington Data"). Matched as whole
# words and kept verbatim; they also don't count as untranslated English.
# This base set is universal to HA integrations; integration-specific brands are
# added at runtime via --glossary (see set_glossary / the GitHub Action input).
DEFAULT_GLOSSARY = ("Home Assistant", "Android", "iOS", "HACS", "MQTT")


def _build_glossary_re(terms):
    cleaned = sorted({t.strip() for t in terms if t and t.strip()}, key=len, reverse=True)
    if not cleaned:
        return None
    return re.compile(r"\b(?:" + "|".join(re.escape(t) for t in cleaned) + r")\b")


_GLOSSARY_RE = _build_glossary_re(DEFAULT_GLOSSARY)


def set_glossary(terms):
    """Set the active glossary of terms that must never be translated."""
    global _GLOSSARY_RE
    _GLOSSARY_RE = _build_glossary_re(terms)

# Markers compared during validation (each independently triggers fallback).
# Only multi-char bold/code markers are checked: bare "*" and "_" are avoided
# because they collide with snake_case identifiers (min_power), bullet lists,
# and multiplication that legitimately appear in HA prose.
_VALIDATION_MARKERS = ("**", "__", "`")


def _protect(text):
    """Replace structural/formatting sequences with numeric transport tokens.

    Returns ``(protected_text, slots)``. Slots store the literal markup to be
    restored after translation. Translators reliably preserve numeric ``{0}``
    tokens, whereas they routinely drop or mangle ``{named}`` placeholders and
    markdown markers. Link *text* is intentionally left translatable; only the
    surrounding ``[`` and ``](url)`` markup is protected.
    """
    slots = []

    def reg(literal):
        slots.append(literal)
        return f"{{{len(slots) - 1}}}"

    # 1. Inline code spans (contents must not be translated).
    text = _CODE_SPAN_RE.sub(lambda m: reg(m.group(0)), text)

    # 1b. Glossary brand terms (kept verbatim, never translated).
    if _GLOSSARY_RE is not None:
        text = _GLOSSARY_RE.sub(lambda m: reg(m.group(0)), text)

    # 2. Links / images: keep "[" and "](url)" as markup, translate the text.
    def _link(m):
        prefix = m.group(1)  # "!" for images
        return reg(prefix + "[") + m.group(2) + reg("](" + m.group(3) + ")")

    text = _LINK_RE.sub(_link, text)

    # 3. HTML tags and entities.
    text = _HTML_TAG_RE.sub(lambda m: reg(m.group(0)), text)
    text = _HTML_ENTITY_RE.sub(lambda m: reg(m.group(0)), text)

    # 4. Named placeholders.
    text = _PH_RE.sub(lambda m: reg(m.group(0)), text)

    # 5. Bold / strong emphasis delimiters.
    text = _BOLD_RE.sub(lambda m: reg(m.group(0)), text)

    return text, slots


def _restore(text, slots):
    """Restore literal markup from numeric transport tokens."""
    # Normalise whitespace a translator may insert inside a token: "{ 0 }".
    text = _NUM_TOKEN_WS_RE.sub(r"{\1}", text)

    def _sub(m):
        try:
            idx = int(m.group(1))
            return slots[idx] if idx < len(slots) else m.group(0)
        except (ValueError, IndexError):
            return m.group(0)

    return _NUM_TOKEN_RE.sub(_sub, text)


def _leading_ws(text):
    return text[: len(text) - len(text.lstrip())]


def _trailing_ws(text):
    return text[len(text.rstrip()):]


def validate_structure(source, translated):
    """Return a list of structural issues found in ``translated`` vs ``source``.

    An empty list means the translation preserved every protected element.
    Each kind of issue is reported independently so callers can log precisely.
    """
    issues = []

    # Placeholders: every full {…} token in the source must be present.
    for ph in _ANY_PH_RE.findall(source):
        if ph not in translated:
            issues.append(f"missing placeholder {ph}")

    # Newline structure (count of line breaks and blank lines).
    src_nl = source.count("\n")
    trans_nl = translated.count("\n")
    if src_nl != trans_nl:
        issues.append(f"newline count {src_nl} -> {trans_nl}")

    # Markdown / formatting markers.
    for marker in _VALIDATION_MARKERS:
        if source.count(marker) != translated.count(marker):
            issues.append(f"marker {marker!r} count")

    # Markdown links: "](" is a distinctive, prose-safe signature.
    if source.count("](") != translated.count("]("):
        issues.append("link structure")

    # HTML tags: compare as a multiset.
    src_tags = sorted(_HTML_TAG_RE.findall(source))
    trans_tags = sorted(_HTML_TAG_RE.findall(translated))
    if src_tags != trans_tags:
        issues.append("html tags")

    # Leading / trailing whitespace must be preserved (HA renders it).
    if _leading_ws(source) != _leading_ws(translated):
        issues.append("leading whitespace")
    if _trailing_ws(source) != _trailing_ws(translated):
        issues.append("trailing whitespace")

    return issues


def apply_placeholder_fixes(source_text, translated_text):
    """Best-effort positional repair of corrupted ``{placeholder}`` tokens.

    Handles cases where a placeholder *name* got translated (e.g. ``{avg}`` ->
    ``{prům}``) by replacing whatever ``{…}`` tokens exist in the translation
    with the corresponding source placeholders, by position. Markup that cannot
    be repaired this way is left for the caller's source-fallback path.
    """
    source_phs = _ANY_PH_RE.findall(source_text)
    if not source_phs:
        return translated_text
    if all(ph in translated_text for ph in source_phs):
        return translated_text

    translated_phs = _ANY_PH_RE.findall(translated_text)
    result = translated_text
    for idx, trans_ph in enumerate(translated_phs):
        if idx < len(source_phs) and trans_ph != source_phs[idx]:
            result = result.replace(trans_ph, source_phs[idx], 1)
    return result


def _strip_protected(text):
    """Remove protected tokens (placeholders/markup/code/urls) -> prose only."""
    stripped, _ = _protect(text)
    return _NUM_TOKEN_RE.sub(" ", stripped)


def _has_translatable_text(source):
    """True if ``source`` has letters outside placeholders/markup."""
    return any(ch.isalpha() for ch in _strip_protected(source))


def is_untranslated(source, translated):
    """True if a translation came back identical to its English source.

    Pure-placeholder / symbol-only strings (e.g. ``{value}``) legitimately stay
    the same and are not flagged.
    """
    if source != translated:
        return False
    return _has_translatable_text(source)


# Languages whose script is NOT Latin. Used to detect leftover English text
# (partial translations). Matched by full code or leading subtag; any "*-Latn"
# code (e.g. sr-Latn) is treated as Latin.
NON_LATIN_LANGS = {
    "ar", "fa", "ur", "ps", "sd", "ckb",                          # Arabic script
    "ru", "uk", "bg", "sr", "mk", "be", "kk", "ky", "mn", "tt",   # Cyrillic
    "ba", "cv", "tg", "ce",
    "el",                                                          # Greek
    "he", "yi",                                                   # Hebrew
    "hy", "ka",                                                   # Armenian, Georgian
    "zh", "ja", "ko",                                             # CJK
    "th", "lo", "km", "my",                                       # SE Asian
    "hi", "bn", "ta", "te", "ml", "kn", "mr", "gu", "pa", "or",   # Indic
    "as", "ne", "si", "am", "dv",
}

_PROSE_WORD_RE = re.compile(r"^[A-Za-z]{3,}$")
_WORD_STRIP_CHARS = ".,;:!?()[]{}\"'`/\\-–—…«»"


def _is_non_latin_lang(lang_code):
    lc = lang_code.lower()
    if "latn" in lc:
        return False  # explicitly Latin script (e.g. sr-Latn)
    return lc in NON_LATIN_LANGS or lc.split("-")[0] in NON_LATIN_LANGS


def _has_untranslated_english(text, lang_code, *, min_run=4):
    """True if a non-Latin translation contains a run of >= ``min_run``
    consecutive English prose words -- i.e. an English sentence/clause was left
    untranslated inside it.

    Deliberately conservative to avoid touching good translations: it only fires
    on a run of *prose* words, so identifiers (``min_power``), acronyms/units
    (all-caps or 1-2 chars like ``W``/``Wh``), placeholders, markup and glossary
    brands -- all legitimate Latin content -- never trigger it.
    """
    if not _is_non_latin_lang(lang_code):
        return False
    prose = _strip_protected(text)
    run = 0
    for token in prose.split():
        core = token.strip(_WORD_STRIP_CHARS)
        if _PROSE_WORD_RE.match(core) and not core.isupper():
            run += 1
            if run >= min_run:
                return True
        else:
            run = 0
    return False


def looks_untranslated(source, translated, lang_code=None):
    """Combined check: identical to English, or an English clause left inside a
    non-Latin translation."""
    if is_untranslated(source, translated):
        return True
    if lang_code is not None and _has_untranslated_english(translated, lang_code):
        return True
    return False


# ---------------------------------------------------------------------------
# Translation engines
# ---------------------------------------------------------------------------


class GoogleBackend:
    """deep-translator (Google) backend. Online, broad language coverage."""

    name = ENGINE_GOOGLE
    _BATCH_LIMIT = 20  # deep-translator is happiest with small batches

    def __init__(self):
        from deep_translator import GoogleTranslator  # lazy import

        self._GoogleTranslator = GoogleTranslator
        self._cache = {}

    def _code(self, ha_lang):
        return LANG_API_MAP.get(ha_lang, ha_lang)

    def supports(self, ha_lang):
        return bool(self._code(ha_lang))

    def _translator(self, code):
        if code not in self._cache:
            self._cache[code] = self._GoogleTranslator(source="en", target=code)
        return self._cache[code]

    def translate_batch(self, texts, ha_lang):
        """Translate ``texts``; returns a list aligned 1:1 or ``None`` on failure."""
        code = self._code(ha_lang)
        if not code or not texts:
            return None
        translator = self._translator(code)
        out = []
        for i in range(0, len(texts), self._BATCH_LIMIT):
            chunk = texts[i: i + self._BATCH_LIMIT]
            try:
                part = translator.translate_batch(chunk)
            except Exception as exc:
                print(f"      Google batch failed for {ha_lang}: {exc}")
                return None
            if not part or len(part) != len(chunk):
                print(f"      Google batch size mismatch for {ha_lang}")
                return None
            out.extend(part)
            time.sleep(1.0)  # be gentle with the free endpoint
        return out

    def translate_one(self, text, ha_lang):
        code = self._code(ha_lang)
        if not code:
            return text
        try:
            result = self._translator(code).translate(text)
            return result if result is not None else text
        except Exception as exc:
            print(f"      Google item failed for {ha_lang}: {exc}")
            return text


class ArgosBackend:
    """argos-translate backend. Local, offline, no rate limits.

    Argos auto-pivots through English for indirect pairs when the intermediate
    packages are installed; since our source is always English, ``en -> X``
    packages are installed on demand.
    """

    name = ENGINE_ARGOS

    def __init__(self):
        import argostranslate.package as package  # lazy import
        import argostranslate.translate as translate

        self._package = package
        self._translate = translate
        self._index_updated = False
        self._available_to_codes = set()
        self._installed = set()
        self._failed_installs = set()
        self._refresh_index()

    def _refresh_index(self):
        try:
            self._package.update_package_index()
            self._index_updated = True
        except Exception as exc:
            print(f"  Argos: could not update package index: {exc}")
        try:
            for pkg in self._package.get_available_packages():
                if pkg.from_code == "en":
                    self._available_to_codes.add(pkg.to_code)
        except Exception as exc:
            print(f"  Argos: could not list available packages: {exc}")
        try:
            for lang in self._translate.get_installed_languages():
                self._installed.add(lang.code)
        except Exception:
            pass

    def _code(self, ha_lang):
        if ha_lang in ARGOS_LANG_MAP:
            return ARGOS_LANG_MAP[ha_lang]
        return ha_lang.split("-")[0].lower()

    def supports(self, ha_lang):
        code = self._code(ha_lang)
        if not code or code == "en":
            return False
        return code in self._available_to_codes or code in self._installed

    def _ensure_installed(self, code):
        if code in self._installed:
            return True
        if code in self._failed_installs:
            return False  # don't re-attempt a known-bad download this run
        try:
            pkg = next(
                p
                for p in self._package.get_available_packages()
                if p.from_code == "en" and p.to_code == code
            )
        except StopIteration:
            self._failed_installs.add(code)
            return False
        try:
            print(f"  Argos: downloading en -> {code} model...")
            self._package.install_from_path(pkg.download())
            self._installed.add(code)
            return True
        except Exception as exc:
            print(f"  Argos: failed to install en -> {code}: {exc}")
            self._failed_installs.add(code)
            return False

    def translate_one(self, text, ha_lang):
        code = self._code(ha_lang)
        if not self._ensure_installed(code):
            return text
        try:
            result = self._translate.translate(text, "en", code)
            return result if result else text
        except Exception as exc:
            print(f"      Argos item failed for {ha_lang}: {exc}")
            return text

    def translate_batch(self, texts, ha_lang):
        code = self._code(ha_lang)
        if not self._ensure_installed(code) or not texts:
            return None
        return [self.translate_one(t, ha_lang) for t in texts]


class EngineResolver:
    """Selects a backend chain per language according to the chosen engine mode."""

    def __init__(self, mode):
        self.mode = mode
        self._google = None
        self._argos = None
        self._argos_failed = False

    def _get_google(self):
        if self._google is None:
            self._google = GoogleBackend()
        return self._google

    def _get_argos(self):
        if self._argos is None and not self._argos_failed:
            try:
                self._argos = ArgosBackend()
            except Exception as exc:
                self._argos_failed = True
                print(f"Argos engine unavailable ({exc}); using Google.")
        return self._argos

    def chain_for_lang(self, ha_lang):
        """Ordered backends to try for ``ha_lang`` (primary first).

        In ``auto`` mode this is argos first with Google as a same-run fallback,
        re-evaluated independently for every language. The translation pipeline
        falls through the chain when the primary engine returns a structurally
        broken result *or* a value identical to English (i.e. not translated).
        """
        if self.mode == ENGINE_GOOGLE:
            g = self._get_google()
            return [g] if g.supports(ha_lang) else []
        if self.mode == ENGINE_ARGOS:
            a = self._get_argos()
            return [a] if (a and a.supports(ha_lang)) else []
        # auto: argos primary, Google fallback (each only if it supports the lang).
        chain = []
        a = self._get_argos()
        if a and a.supports(ha_lang):
            chain.append(a)
        g = self._get_google()
        if g.supports(ha_lang):
            chain.append(g)
        return chain

    def for_lang(self, ha_lang):
        """Return the primary backend for ``ha_lang`` or ``None``."""
        chain = self.chain_for_lang(ha_lang)
        return chain[0] if chain else None


# ---------------------------------------------------------------------------
# Structure-preserving translation (with engine-chain fallback)
# ---------------------------------------------------------------------------


def _protect_batch(lines):
    protected = []
    slots = []
    for ln in lines:
        p, s = _protect(ln)
        protected.append(p)
        slots.append(s)
    return protected, slots


def _engine_candidates(lines, lang_code, engine):
    """Translate ``lines`` via one engine (batch, with a single per-line retry)."""
    if not lines:
        return []
    protected, slots = _protect_batch(lines)
    out = engine.translate_batch(protected, lang_code)
    results = []
    for i, ln in enumerate(lines):
        if out is not None and i < len(out) and out[i] is not None:
            restored = _restore(out[i], slots[i])
        else:
            p, s = _protect(ln)
            restored = _restore(engine.translate_one(p, lang_code), s)
        # A single retry can fix a structurally broken batch item.
        if validate_structure(ln, restored):
            p, s = _protect(ln)
            retry = _restore(engine.translate_one(p, lang_code), s)
            if not validate_structure(ln, retry):
                restored = retry
        results.append(restored)
    return results


def _finalize_candidate(source, translated, lang_code):
    """Classify a candidate. Returns (status, text): ok | untranslated | invalid."""
    if validate_structure(source, translated):
        repaired = apply_placeholder_fixes(source, translated)
        if validate_structure(source, repaired):
            return "invalid", None
        translated = repaired
    if looks_untranslated(source, translated, lang_code):
        return "untranslated", translated
    return "ok", translated


def translate_values(keys, sources, lang_code, engines):
    """Translate ``sources`` to ``lang_code`` preserving newline + markup structure.

    Uses an ordered engine chain (primary first). For each line the next engine
    is tried when the current one returns a structurally broken result or a value
    identical to the English source (i.e. not actually translated). Strings are
    split on newlines and reassembled with the original separators, so blank-line
    layout is preserved by construction. Returns a list aligned with ``sources``.
    """
    parts_per_source = [s.split("\n") for s in sources]

    # Flatten translatable (non-blank) lines with back-references.
    refs = []  # (source_index, part_index)
    lines = []
    for si, parts in enumerate(parts_per_source):
        for pi, line in enumerate(parts):
            if line.strip():
                refs.append((si, pi))
                lines.append(line)

    n = len(lines)
    final = [None] * n      # accepted translation per line
    fallback = [None] * n   # best 'untranslated' (valid but == source) candidate
    pending = list(range(n))

    for engine in engines:
        if not pending:
            break
        cand = _engine_candidates([lines[i] for i in pending], lang_code, engine)
        still = []
        for k, idx in enumerate(pending):
            status, text = _finalize_candidate(lines[idx], cand[k], lang_code)
            if status == "ok":
                final[idx] = text
            elif status == "untranslated":
                if fallback[idx] is None:
                    fallback[idx] = text
                still.append(idx)  # try the next engine to actually translate it
            else:  # invalid
                still.append(idx)
        pending = still

    structure_failures = []  # keys with at least one un-preservable line
    for idx in range(n):
        if final[idx] is not None:
            continue
        if fallback[idx] is not None:
            final[idx] = fallback[idx]  # genuinely identical / no engine improved it
        else:
            final[idx] = lines[idx]  # structure could not be preserved -> keep source
            si = refs[idx][0]
            key = keys[si] if si < len(keys) else "?"
            if key not in structure_failures:
                structure_failures.append(key)

    if structure_failures:
        sample = ", ".join(structure_failures[:10])
        more = "" if len(structure_failures) <= 10 else f" (+{len(structure_failures) - 10} more)"
        print(
            f"      ⚠ {len(structure_failures)} key(s) kept as source "
            f"(structure could not be preserved): {sample}{more}"
        )

    for idx, (si, pi) in enumerate(refs):
        parts_per_source[si][pi] = final[idx]

    results = []
    for si, source in enumerate(sources):
        rebuilt = "\n".join(parts_per_source[si])
        if validate_structure(source, rebuilt):
            rebuilt = source  # final whole-string guard
        results.append(rebuilt)
    return results


# ---------------------------------------------------------------------------
# Generic JSON / file helpers
# ---------------------------------------------------------------------------


def is_ci_environment():
    return os.getenv("CI", "").strip().lower() in {"1", "true", "yes"}


def load_json(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
        f.write("\n")


def flatten_dict(d, parent_key="", sep="."):
    items = []
    for k, v in d.items():
        new_key = f"{parent_key}{sep}{k}" if parent_key else k
        if isinstance(v, dict):
            items.extend(flatten_dict(v, new_key, sep=sep).items())
        else:
            items.append((new_key, v))
    return dict(items)


def unflatten_dict(d, sep="."):
    result = {}
    for k, v in d.items():
        parts = k.split(sep)
        target = result
        for part in parts[:-1]:
            target = target.setdefault(part, {})
        target[parts[-1]] = v
    return result


# ---------------------------------------------------------------------------
# Translation locks (manual protection rules)
# ---------------------------------------------------------------------------


def load_translation_locks(path):
    """Load optional per-language lock rules.

    File format::

        {"cs": ["options.step.manage_profiles.title", "options.common_text.*"]}

    A ``{"languages": {...}}`` wrapper is also accepted.
    """
    lock_path = Path(path)
    if not lock_path.exists():
        return {}
    try:
        raw = load_json(lock_path)
    except Exception as exc:
        print(f"Warning: Could not parse locks file {lock_path}: {exc}")
        return {}
    if not isinstance(raw, dict):
        print(f"Warning: Locks file {lock_path} must be a JSON object. Ignoring.")
        return {}
    if "languages" in raw and isinstance(raw["languages"], dict):
        raw = raw["languages"]
    locks = {}
    for lang_code, rules in raw.items():
        if not isinstance(rules, list):
            continue
        cleaned = [r.strip() for r in rules if isinstance(r, str) and r.strip()]
        if cleaned:
            locks[lang_code] = cleaned
    return locks


def is_key_locked(key, lock_rules):
    """Return True when ``key`` matches an exact lock or a prefix wildcard."""
    for rule in lock_rules:
        if rule.endswith(".*"):
            prefix = rule[:-2]
            if key == prefix or key.startswith(prefix + "."):
                return True
        elif key == rule:
            return True
    return False


# ---------------------------------------------------------------------------
# Sidecar manifest (machine vs human provenance)
# ---------------------------------------------------------------------------


def _hash(text):
    if not isinstance(text, str):
        text = json.dumps(text, ensure_ascii=False, sort_keys=True)
    return hashlib.sha1(text.encode("utf-8")).hexdigest()[:16]


def load_meta(path):
    """Load the sidecar manifest, returning a normalised structure."""
    meta = {"version": META_VERSION, "entries": {}, "card": {}}
    p = Path(path)
    if not p.exists():
        return meta
    try:
        raw = load_json(p)
    except Exception as exc:
        print(f"Warning: Could not parse meta file {p}: {exc}; starting fresh.")
        return meta
    if isinstance(raw, dict):
        if isinstance(raw.get("entries"), dict):
            meta["entries"] = raw["entries"]
        if isinstance(raw.get("card"), dict):
            meta["card"] = raw["card"]
    return meta


def save_meta(path, meta):
    save_json(path, meta)


def _meta_get(section, lang, key):
    return section.get(lang, {}).get(key)


def _meta_set(section, lang, key, *, src, val, origin, untranslated=False):
    entry = {"src": src, "val": val, "origin": origin}
    if untranslated:
        # We produced this value but it still looks untranslated; record it so
        # we don't re-attempt the same engine chain on every run.
        entry["untranslated"] = True
    section.setdefault(lang, {})[key] = entry


def needs_translation(
    key,
    en_text,
    existing,
    *,
    changed_keys,
    meta_entry,
    retranslate,
    lang_locks,
    lang_code,
    translate_if_same_as_source=False,
):
    """Return True when a key genuinely needs (re)translation.

    Protection only blocks *unnecessary* changes: an existing value is left
    untouched while its English source is unchanged, so machine output is not
    churned and contributor PR translations survive. A **real translation
    need** always wins and overrides locks and human-edited values:

    * the key is missing, or
    * its English source changed since the value was produced (detected via the
      manifest ``src`` hash, or the git diff of ``en.json``).

    ``--retranslate`` additionally forces re-translation, but it *respects*
    locks and human-edited values (it is a blunt convenience, not a real need).
    """
    if existing is None or not isinstance(existing, str):
        return True  # missing -> must create
    if lang_code == "en":
        return False

    src_changed = key in changed_keys
    if meta_entry is not None and meta_entry.get("src") != _hash(en_text):
        src_changed = True
    if src_changed:
        return True  # English changed -> definitely retranslate (breaks locks)

    if translate_if_same_as_source and existing == en_text:
        return True  # value is still an untranslated copy of English

    # Self-heal (conservative): re-translate only an existing value that still
    # has an English clause copied into a non-Latin translation. This does NOT
    # fire on fully-translated values, technical Latin terms, or Latin-script
    # languages, so good translations are never churned. Bounded by the manifest
    # so a value that stays English after the whole chain is not retried.
    if _has_untranslated_english(existing, lang_code):
        already_accepted = (
            meta_entry is not None
            and meta_entry.get("untranslated")
            and meta_entry.get("val") == _hash(existing)
        )
        if not already_accepted:
            return True

    if retranslate:
        protected = is_key_locked(key, lang_locks) or (
            meta_entry is not None and meta_entry.get("origin") == "human"
        )
        return not protected

    return False  # up to date -> no change needed


# ---------------------------------------------------------------------------
# Git baseline diffing
# ---------------------------------------------------------------------------


def get_git_relative_path(file_path):
    try:
        root_result = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True, text=True, check=True,
        )
        git_root = Path(root_result.stdout.strip())
        return str(Path(file_path).resolve().relative_to(git_root))
    except Exception:
        return file_path


def try_git_show(refspec):
    try:
        result = subprocess.run(
            ["git", "show", refspec], capture_output=True, text=True, check=True
        )
        return result.stdout
    except subprocess.CalledProcessError:
        return None


def get_git_baseline_content(git_file_path):
    if is_ci_environment():
        return try_git_show(f"HEAD:{git_file_path}")
    head_content = try_git_show(f"HEAD:{git_file_path}")
    if head_content is not None:
        return head_content
    return try_git_show(f":{git_file_path}")


def get_git_diff_keys(file_path):
    """Return (changed_keys, current_flat_map) comparing the file to its baseline."""
    try:
        git_file_path = get_git_relative_path(file_path)
        prev_content_text = get_git_baseline_content(git_file_path)
        if prev_content_text is None:
            print("Note: No git baseline; relying on the manifest to detect changes.")
            return set(), flatten_dict(load_json(file_path))

        prev_flat = flatten_dict(json.loads(prev_content_text))
        curr_flat = flatten_dict(load_json(file_path))

        changed_keys = set()
        for k, v in curr_flat.items():
            if k not in prev_flat or prev_flat[k] != v:
                changed_keys.add(k)
        return changed_keys, curr_flat
    except subprocess.CalledProcessError:
        print("Warning: Could not get git diff. Assuming all keys might need check if missing.")
        return set(), flatten_dict(load_json(file_path))
    except Exception as e:
        print(f"Error checking git diff: {e}")
        return set(), flatten_dict(load_json(file_path))


# ---------------------------------------------------------------------------
# Card (JS const TRANSLATIONS) parsing
# ---------------------------------------------------------------------------


def extract_js_object(content, marker):
    """Extract the object literal that starts after ``marker``."""
    marker_pos = content.find(marker)
    if marker_pos == -1:
        raise ValueError(f"Marker not found: {marker}")
    start = content.find("{", marker_pos)
    if start == -1:
        raise ValueError(f"Object start not found after marker: {marker}")

    depth = 0
    in_string = False
    string_char = ""
    escaped = False
    for idx in range(start, len(content)):
        char = content[idx]
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == string_char:
                in_string = False
            continue
        if char in ('"', "'"):
            in_string = True
            string_char = char
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return start, idx, content[start: idx + 1]
    raise ValueError("Could not find end of JS object literal")


def parse_card_translations_from_content(content):
    start, end, object_text = extract_js_object(content, TRANSLATIONS_MARKER)
    json_like_text = re.sub(r",(\s*[}\]])", r"\1", object_text)
    return content, start, end, json.loads(json_like_text)


def parse_card_translations(file_path):
    content = Path(file_path).read_text(encoding="utf-8")
    return parse_card_translations_from_content(content)


def get_card_en_diff_keys(file_path):
    """Return (changed_en_keys, parsed_card_translations)."""
    _, _, _, curr_translations = parse_card_translations(file_path)
    curr_en = curr_translations.get("en", {})
    try:
        git_file_path = get_git_relative_path(file_path)
        prev_content_text = get_git_baseline_content(git_file_path)
        if prev_content_text is None:
            print("Note: No git baseline for card; relying on the manifest to detect changes.")
            return set(), curr_translations
        _, _, _, prev_translations = parse_card_translations_from_content(prev_content_text)
        prev_en = prev_translations.get("en", {})
        changed_keys = {
            k for k, v in curr_en.items() if k not in prev_en or prev_en[k] != v
        }
        return changed_keys, curr_translations
    except subprocess.CalledProcessError:
        print("Warning: Could not get git diff for card translations.")
        return set(), curr_translations
    except Exception as exc:
        print(f"Error checking card translation git diff: {exc}")
        return set(), curr_translations


def write_card_translations(card_file_path, translations):
    content, start, end, _ = parse_card_translations(str(card_file_path))
    new_object_text = json.dumps(translations, indent=2, ensure_ascii=False)
    new_content = content[:start] + new_object_text + content[end + 1:]
    Path(card_file_path).write_text(new_content, encoding="utf-8")


# ---------------------------------------------------------------------------
# Core language update (shared by JSON locale files and the card object)
# ---------------------------------------------------------------------------


def update_language_map(
    en_map,
    target_map,
    changed_keys,
    *,
    retranslate,
    lang_code,
    engines,
    meta_section,
    lang_locks,
    translate_if_same_as_source=False,
):
    """Update one language's flat key/value map. Returns (updated_map, did_change).

    ``engines`` is the ordered backend chain (primary first). Respects the
    manifest and lock rules: only keys with a genuine translation need are
    touched. Reports values that came back identical to English.
    """
    updated_map = dict(target_map)
    did_change = False

    # Drop keys no longer in the source.
    keys_to_remove = [k for k in updated_map if k not in en_map]
    if keys_to_remove:
        print(f"  Removing {len(keys_to_remove)} deleted keys.")
        for key in keys_to_remove:
            del updated_map[key]
            meta_section.get(lang_code, {}).pop(key, None)
        did_change = True

    # Decide which keys need (re)translation.
    keys_to_translate = []
    texts_to_translate = []
    kept = 0
    for key, en_text in en_map.items():
        if not isinstance(en_text, str):
            continue
        existing = updated_map.get(key)
        meta_entry = _meta_get(meta_section, lang_code, key)
        if needs_translation(
            key,
            en_text,
            existing,
            changed_keys=changed_keys,
            meta_entry=meta_entry,
            retranslate=retranslate,
            lang_locks=lang_locks,
            lang_code=lang_code,
            translate_if_same_as_source=translate_if_same_as_source,
        ):
            keys_to_translate.append(key)
            texts_to_translate.append(en_text)
        elif isinstance(existing, str):
            kept += 1

    if kept:
        print(f"  Kept {kept} up-to-date keys (no change needed).")

    if not keys_to_translate:
        return updated_map, did_change

    engine_names = " + ".join(e.name for e in engines)
    print(f"  Translating {len(keys_to_translate)} keys to {lang_code} via {engine_names}...")

    untranslated = []
    batch_size = 20
    for i in range(0, len(keys_to_translate), batch_size):
        batch_keys = keys_to_translate[i: i + batch_size]
        batch_texts = texts_to_translate[i: i + batch_size]
        print(f"    Batch {i // batch_size + 1}: translating {len(batch_keys)} items...")
        translated_texts = translate_values(batch_keys, batch_texts, lang_code, engines)
        for key, en_text, translated in zip(batch_keys, batch_texts, translated_texts):
            updated_map[key] = translated
            # Flag (to bound self-heal retries) on the same condition self-heal
            # triggers on: an English clause still copied into a non-Latin value.
            still_eng = _has_untranslated_english(translated, lang_code)
            _meta_set(
                meta_section, lang_code, key,
                src=_hash(en_text), val=_hash(translated), origin="machine",
                untranslated=still_eng,
            )
            did_change = True
            if looks_untranslated(en_text, translated, lang_code):
                untranslated.append(key)

    if untranslated:
        sample = ", ".join(untranslated[:10])
        more = "" if len(untranslated) <= 10 else f" (+{len(untranslated) - 10} more)"
        print(
            f"  ⚠ {len(untranslated)} value(s) still look untranslated "
            f"(English text remains): {sample}{more}"
        )

    return updated_map, did_change


# ---------------------------------------------------------------------------
# --sync-meta reconciliation (the "other side" of manifest maintenance)
# ---------------------------------------------------------------------------


def sync_meta_section(meta_section, en_map, target_map, lang_code, lang_locks):
    """Reconcile one language's manifest entries with the file on disk.

    * New entries: ``human`` if locked, else ``machine``.
    * A stored entry whose value hash no longer matches the file was edited
      outside the script (a contributor PR) -> promote to ``human`` and rebase
      ``src`` onto the current English source.
    * When the value is unchanged ``src`` is left alone, so a later English
      change is still detected as a translation need.
    * Locked keys are promoted to ``human``.
    * Entries for keys absent from the file or the source are pruned.
    """
    lang_entries = meta_section.setdefault(lang_code, {})
    changed = False

    for key, value in target_map.items():
        if not isinstance(value, str) or key not in en_map:
            continue
        vhash = _hash(value)
        locked = is_key_locked(key, lang_locks)
        entry = lang_entries.get(key)
        if entry is None:
            lang_entries[key] = {
                "src": _hash(en_map.get(key, "")),
                "val": vhash,
                "origin": "human" if locked else "machine",
            }
            changed = True
            continue

        new_entry = dict(entry)
        if entry.get("val") != vhash:
            # The value changed outside the script -> a human / PR edit. Rebase
            # it onto the current English source so it counts as up to date.
            new_entry["val"] = vhash
            new_entry["origin"] = "human"
            new_entry["src"] = _hash(en_map.get(key, ""))
        if locked:
            new_entry["origin"] = "human"
        if new_entry != entry:
            lang_entries[key] = new_entry
            changed = True

    # Prune stale entries.
    for key in list(lang_entries.keys()):
        if key not in target_map or key not in en_map:
            del lang_entries[key]
            changed = True

    return changed


def run_sync_meta(translations_dir, languages, locks_by_lang, meta, card_file, source_file):
    """Reconcile the manifest against all locale files and the card object."""
    en_flat = flatten_dict(load_json(source_file)) if source_file.exists() else {}

    changed = False
    for lang_code in languages:
        file = translations_dir / f"{lang_code}.json"
        if not file.exists():
            meta["entries"].pop(lang_code, None)
            continue
        try:
            target_flat = flatten_dict(load_json(file))
        except Exception as exc:
            print(f"  Skipping {lang_code}: {exc}")
            continue
        lang_locks = locks_by_lang.get(lang_code, [])
        if sync_meta_section(meta["entries"], en_flat, target_flat, lang_code, lang_locks):
            changed = True
            print(f"  Synced manifest for {lang_code}")

    # Card section.
    if card_file and card_file.exists():
        try:
            _, _, _, card_translations = parse_card_translations(str(card_file))
            card_en = card_translations.get("en", {})
            for lang_code in languages:
                target = card_translations.get(lang_code)
                if not isinstance(target, dict):
                    meta["card"].pop(lang_code, None)
                    continue
                lang_locks = locks_by_lang.get(lang_code, [])
                if sync_meta_section(meta["card"], card_en, target, lang_code, lang_locks):
                    changed = True
                    print(f"  Synced card manifest for {lang_code}")
        except Exception as exc:
            print(f"  Could not sync card manifest: {exc}")

    return changed


# ---------------------------------------------------------------------------
# Card translation processing
# ---------------------------------------------------------------------------


def process_card_translations(card_file_path, languages, retranslate, engine, meta, locks_by_lang):
    if not card_file_path.exists():
        print(f"Card file not found, skipping card translations: {card_file_path}")
        return False

    print(f"Processing card translations in {card_file_path}")
    changed_keys_in_en, card_translations = get_card_en_diff_keys(str(card_file_path))
    en_map = card_translations.get("en", {})
    if not isinstance(en_map, dict) or not en_map:
        print("Card translations missing canonical 'en' map, skipping.")
        return False

    print(f"Found {len(changed_keys_in_en)} changed/added keys in card en translations")

    updated_any = False
    for lang_code in languages:
        engines = engine.chain_for_lang(lang_code)
        if not engines:
            print(f"{lang_code} not supported by any engine, skipping card.")
            continue

        current_target_map = card_translations.get(lang_code, {})
        if not isinstance(current_target_map, dict):
            current_target_map = {}

        updated_map, did_change = update_language_map(
            en_map=en_map,
            target_map=current_target_map,
            changed_keys=changed_keys_in_en,
            retranslate=retranslate,
            lang_code=lang_code,
            engines=engines,
            meta_section=meta["card"],
            lang_locks=locks_by_lang.get(lang_code, []),
            translate_if_same_as_source=True,
        )

        if did_change or lang_code not in card_translations:
            card_translations[lang_code] = updated_map
            updated_any = True
            print(f"  Updated card language: {lang_code}")
        else:
            print(f"  No changes needed for card {lang_code}.")

    if not updated_any:
        print("No card translation changes needed.")
        return False

    write_card_translations(card_file_path, card_translations)
    print(f"Updated card translations in {card_file_path}")
    return True


# ---------------------------------------------------------------------------
# Pruning unsupported languages (--all mode)
# ---------------------------------------------------------------------------


def remove_unsupported_translation_files(translations_dir, supported_languages):
    removed_count = 0
    for file in translations_dir.glob("*.json"):
        if file.name.startswith("."):
            continue
        if file.stem not in supported_languages:
            file.unlink()
            removed_count += 1
            print(f"Removed unsupported language file: {file}")
    if removed_count == 0:
        print("No unsupported translation files to remove.")


def prune_unsupported_card_languages(card_file_path, supported_languages):
    if not card_file_path.exists():
        return
    try:
        content, start, end, translations = parse_card_translations(str(card_file_path))
    except Exception as exc:
        print(f"Warning: Could not parse card file for pruning: {exc}")
        return
    original_keys = set(translations.keys())
    allowed = set(supported_languages)
    allowed.add("en")
    for key in list(translations.keys()):
        if key not in allowed:
            del translations[key]
    if set(translations.keys()) == original_keys:
        print("No unsupported card languages to remove.")
        return
    write_card_translations(card_file_path, translations)
    print(f"Removed unsupported card languages in {card_file_path}")


# ---------------------------------------------------------------------------
# Environment bootstrap (smooth localhost setup) + network helpers
# ---------------------------------------------------------------------------

# Modules the script needs at runtime. argostranslate is the primary (local)
# engine and is installed by default; deep-translator powers the Google
# fallback; requests fetches the HA language list.
REQUIRED_IMPORTS = ("requests", "deep_translator", "argostranslate")


def _deps_available():
    import importlib.util

    return all(importlib.util.find_spec(m) is not None for m in REQUIRED_IMPORTS)


def _venv_python(venv_dir):
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _requirements_path():
    return Path(__file__).resolve().parent / "requirements.txt"


def ensure_local_env():
    """Make local setup painless.

    If the required libraries are already importable, do nothing. Otherwise look
    for a ``.venv`` in the current directory: re-exec into it when it exists, or
    create it, install dependencies, and ask the user to re-run. Skipped in CI
    and when ``--no-bootstrap`` / ``HA_TRANSLATOR_NO_BOOTSTRAP`` is set (the CI
    action installs dependencies into the runner itself).
    """
    if (
        is_ci_environment()
        or os.getenv("HA_TRANSLATOR_NO_BOOTSTRAP")
        or "--no-bootstrap" in sys.argv
    ):
        return
    if _deps_available():
        return

    venv_dir = (Path.cwd() / ".venv").resolve()
    venv_py = _venv_python(venv_dir)
    in_venv = Path(sys.prefix).resolve() == venv_dir

    # An existing .venv is assumed to hold the deps: re-exec into it once.
    if (
        venv_dir.exists()
        and venv_py.exists()
        and not in_venv
        and not os.getenv("HA_TRANSLATOR_REEXEC")
    ):
        os.environ["HA_TRANSLATOR_REEXEC"] = "1"
        print(f"Using dependencies from {venv_dir} ...")
        os.execv(str(venv_py), [str(venv_py), *sys.argv])

    if not venv_dir.exists():
        print("No .venv found in the current directory; creating one...")
        subprocess.run([sys.executable, "-m", "venv", str(venv_dir)], check=True)

    target_py = str(venv_py) if venv_py.exists() else sys.executable
    req = _requirements_path()
    print("Installing required libraries (this may take a while for argostranslate)...")
    subprocess.run([target_py, "-m", "pip", "install", "--upgrade", "pip"], check=True)
    if req.exists():
        subprocess.run([target_py, "-m", "pip", "install", "-r", str(req)], check=True)
    else:
        subprocess.run([target_py, "-m", "pip", "install", *REQUIRED_IMPORTS], check=True)

    script = Path(sys.argv[0]).name
    print("\nDependencies are ready in .venv.")
    print("Please re-run the script — it will use .venv automatically:")
    print(f"  python3 {script} " + " ".join(sys.argv[1:]))
    sys.exit(0)


def fetch_ha_languages():
    """Return the set of Home Assistant supported language codes."""
    import requests

    response = requests.get(LANGUAGES_URL)
    return set(json.loads(response.content).keys())


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _count_diff(a, b):
    """Number of keys whose value differs between two flat maps (added/removed/changed)."""
    return sum(1 for k in set(a) | set(b) if a.get(k) != b.get(k))


def decide_source(source_arg, en_flat, strings_flat, *, interactive=False, prompt=None, warn=None):
    """Pure decision: return 'en', 'strings', or None (no usable source).

    ``en_flat``/``strings_flat`` are flat maps or ``None`` when the file is
    missing. ``--source en|strings`` forces the choice; ``auto`` uses en.json
    when the files match (or strings.json is absent), and on a mismatch either
    asks via ``prompt`` (interactive) or falls back to en.json after ``warn``
    (CI / non-interactive).
    """
    en_present = en_flat is not None
    strings_present = strings_flat is not None

    if source_arg == "strings":
        return "strings" if strings_present else None
    if source_arg == "en":
        return "en" if en_present else ("strings" if strings_present else None)

    # auto
    if not strings_present:
        return "en" if en_present else None
    if not en_present:
        return "strings"
    if en_flat == strings_flat:
        return "en"

    # The files differ.
    if interactive and prompt is not None:
        return prompt()
    if warn is not None:
        warn()
    return "en"


def _prompt_source(diff_count, strings_file):
    print(f"\nen.json and {strings_file.name} differ in {diff_count} key(s).")
    print("  strings.json is Home Assistant's source of truth; en.json is the shipped English translation.")
    while True:
        ans = input("Use [s]trings.json or [e]n.json as the translation source? [s/e]: ").strip().lower()
        if ans in ("s", "strings"):
            return "strings"
        if ans in ("e", "en"):
            return "en"
        print("  Please enter 's' or 'e'.")


def resolve_source(translations_dir, args):
    """Resolve the English source. Returns (label, file, flat_map) or None."""
    en_file = translations_dir / "en.json"
    strings_file = (
        Path(args.strings_file) if args.strings_file
        else translations_dir.parent / "strings.json"
    )

    def _safe_flat(path):
        try:
            return flatten_dict(load_json(path)) if path.exists() else None
        except Exception as exc:
            print(f"Warning: could not parse {path}: {exc}")
            return None

    en_flat = _safe_flat(en_file)
    strings_flat = _safe_flat(strings_file)
    diff = _count_diff(en_flat, strings_flat) if en_flat is not None and strings_flat is not None else 0
    interactive = sys.stdin.isatty() and not is_ci_environment()

    def _warn():
        print(
            f"Warning: en.json and {strings_file.name} differ ({diff} key(s)) but --source "
            "was not set; using en.json. Set --source en|strings (or the action 'source' "
            "input) to choose explicitly."
        )

    choice = decide_source(
        args.source, en_flat, strings_flat,
        interactive=interactive,
        prompt=lambda: _prompt_source(diff, strings_file),
        warn=_warn,
    )
    if choice is None:
        print("Error: no translation source found (need en.json or strings.json).")
        return None
    if choice == "strings":
        return "strings.json", strings_file, strings_flat
    return "en.json", en_file, en_flat


def resolve_languages(args, translations_dir, ha_languages):
    if args.all_languages:
        languages = set(ha_languages)
    elif args.languages:
        lc = {l.lower() for l in args.languages}
        languages = [lang for lang in ha_languages if lang.lower() in lc]
    else:
        languages = [
            f.stem for f in translations_dir.glob("*.json") if not f.name.startswith(".")
        ]
    languages = sorted(set(languages))
    if "en" in languages:
        languages.remove("en")
    return languages


def build_arg_parser():
    p = argparse.ArgumentParser(description="Translate HA integration locale files.")
    p.add_argument("translations_dir", help="Directory containing the translation files.")
    p.add_argument("languages", nargs="*", help="Languages to translate to.")
    p.add_argument("--all", dest="all_languages", action="store_true",
                   help="Generate translations for all HA-supported languages.")
    p.add_argument("--retranslate", dest="retranslate", action="store_true",
                   help="Retranslate already translated (non-protected) keys.")
    p.add_argument("--engine", choices=[ENGINE_AUTO, ENGINE_ARGOS, ENGINE_GOOGLE],
                   default=ENGINE_AUTO,
                   help="Translation engine. 'auto' (default) uses local argos where "
                        "available and falls back to Google per language.")
    p.add_argument("--card-file", dest="card_file",
                   help="Optional card JS file containing const TRANSLATIONS; defaults "
                        "to <translations_dir>/../www/ha-washdata-card.js")
    p.add_argument("--locks-file", dest="locks_file",
                   help=f"Per-language lock rules; defaults to "
                        f"<translations_dir>/{DEFAULT_LOCKS_FILENAME}")
    p.add_argument("--meta-file", dest="meta_file",
                   help=f"Sidecar provenance manifest; defaults to "
                        f"<translations_dir>/{DEFAULT_META_FILENAME}")
    p.add_argument("--strings-file", dest="strings_file",
                   help="Path to the integration's strings.json; defaults to "
                        "<translations_dir>/../strings.json")
    p.add_argument("--source", dest="source", choices=["auto", "en", "strings"],
                   default="auto",
                   help="Which English source to translate from when en.json and "
                        "strings.json differ. 'auto' (default) asks interactively, or "
                        "uses en.json non-interactively; set 'en'/'strings' in CI.")
    p.add_argument("--sync-meta", dest="sync_meta", action="store_true",
                   help="Reconcile the manifest with files on disk (no translation). "
                        "Run this from a GitHub Action after a translation PR is merged.")
    p.add_argument("--card-only", dest="card_only", action="store_true",
                   help="Process only card translations, skip locale JSON.")
    p.add_argument("--glossary", dest="glossary", default="",
                   help="Extra terms never to translate (brand / proper nouns), "
                        "separated by commas or newlines. Merged with the built-in "
                        f"terms ({', '.join(DEFAULT_GLOSSARY)}).")
    p.add_argument("--no-bootstrap", dest="no_bootstrap", action="store_true",
                   help="Do not auto-create/use a local .venv or install dependencies.")
    return p


def main():
    # Make sure runtime dependencies are available before importing them.
    ensure_local_env()

    args = build_arg_parser().parse_args()

    # Merge integration-specific glossary terms with the built-in base set.
    extra_terms = re.split(r"[,\n]", args.glossary) if args.glossary else []
    set_glossary(list(DEFAULT_GLOSSARY) + extra_terms)

    translations_dir = Path(args.translations_dir)
    locks_file = Path(args.locks_file) if args.locks_file else translations_dir / DEFAULT_LOCKS_FILENAME
    meta_file = Path(args.meta_file) if args.meta_file else translations_dir / DEFAULT_META_FILENAME

    # Choose the English source (en.json vs strings.json) -- interactive prompt
    # on a mismatch, or the --source parameter in CI.
    source = resolve_source(translations_dir, args)
    if source is None:
        return 1
    source_label, source_file, _ = source
    print(f"Using {source_label} as the translation source ({source_file}).")

    ha_languages = fetch_ha_languages()

    languages = resolve_languages(args, translations_dir, ha_languages)
    if not languages:
        return 2

    print(f"Processing translations for {', '.join(languages)} in {translations_dir}")

    locked_keys_by_lang = load_translation_locks(locks_file)
    if locked_keys_by_lang:
        total = sum(len(v) for v in locked_keys_by_lang.values())
        print(f"Loaded {total} translation lock rules from {locks_file}")

    meta = load_meta(meta_file)

    card_file = (
        Path(args.card_file)
        if args.card_file
        else translations_dir.parent / "www" / "ha-washdata-card.js"
    )

    # --- Manifest reconciliation mode (no translation) ---------------------
    if args.sync_meta:
        print("Running manifest reconciliation (--sync-meta)...")
        run_sync_meta(translations_dir, languages, locked_keys_by_lang, meta, card_file, source_file)
        save_meta(meta_file, meta)
        print(f"Manifest written to {meta_file}")
        return 0

    engine = EngineResolver(args.engine)

    if not args.card_only:
        changed_keys_in_en, en_flat = get_git_diff_keys(str(source_file))
        print(f"Found {len(changed_keys_in_en)} changed/added keys in {source_label}")

        for lang_code in languages:
            engines = engine.chain_for_lang(lang_code)
            if not engines:
                print(f"{lang_code} not supported by any engine, skipping.")
                continue

            file = translations_dir / f"{lang_code}.json"
            try:
                target_flat = flatten_dict(load_json(file))
                new_file = False
            except FileNotFoundError:
                target_flat = {}
                new_file = True
            except Exception:
                print(f"Error decoding {file}, starting fresh.")
                target_flat = {}
                new_file = True

            lang_locks = locked_keys_by_lang.get(lang_code, [])
            if lang_locks:
                print(f"  Applying {len(lang_locks)} lock rules for {lang_code}")

            updated_map, did_change = update_language_map(
                en_map=en_flat,
                target_map=target_flat,
                changed_keys=changed_keys_in_en,
                retranslate=args.retranslate,
                lang_code=lang_code,
                engines=engines,
                meta_section=meta["entries"],
                lang_locks=lang_locks,
            )

            if not did_change:
                print(f"  No changes needed for {lang_code}.")
                continue

            save_json(file, unflatten_dict(updated_map))
            print(f"  {'Created' if new_file else 'Updated'} {file}")

        if args.all_languages:
            supported_with_en = set(ha_languages)
            supported_with_en.add("en")
            remove_unsupported_translation_files(translations_dir, supported_with_en)

    if args.all_languages:
        supported_with_en = set(ha_languages)
        supported_with_en.add("en")
        prune_unsupported_card_languages(card_file, supported_with_en)

    process_card_translations(
        card_file, languages, args.retranslate, engine, meta, locked_keys_by_lang
    )

    save_meta(meta_file, meta)
    print(f"Manifest written to {meta_file}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
