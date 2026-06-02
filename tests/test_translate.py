"""Offline tests for translate.py using a fake translation backend.

No network access or argos models are required: every test injects a
``FakeBackend`` that operates on the protected (tokenised) text.
"""

import json

import pytest

import translate


# ---------------------------------------------------------------------------
# Fake backend
# ---------------------------------------------------------------------------


class FakeBackend:
    """A deterministic stand-in for a translation engine.

    ``transform`` is applied to each *protected* string (which contains numeric
    ``{0}`` transport tokens). The default uppercases ASCII letters, which keeps
    every token and markdown marker intact while still changing the text.
    """

    def __init__(self, name="fake", transform=None, supported=None):
        self.name = name
        self._transform = transform or (lambda s: s.upper())
        self._supported = supported  # None => supports everything
        self.calls = []

    def supports(self, ha_lang):
        return self._supported is None or ha_lang in self._supported

    def translate_one(self, text, ha_lang):
        self.calls.append(text)
        return self._transform(text)

    def translate_batch(self, texts, ha_lang):
        return [self.translate_one(t, ha_lang) for t in texts]


def drop_first_token(text):
    """Simulate a translator that loses the first transport token."""
    return text.replace("{0}", "", 1)


# ---------------------------------------------------------------------------
# Structural protection: protect / restore round-trip
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "Plain text",
        "Value is {value} now",
        "Phase preview for **{profile_name}**\n\n**Current ranges:**",
        "See [the docs](https://example.com/guide) for details",
        "Use the `label_cycle` service to fix it",
        "Line one<br>line two &nbsp; end",
        "Mix of {a} and **bold** and `code` and [x](y)",
    ],
)
def test_protect_restore_roundtrip(text):
    protected, slots = translate._protect(text)
    assert translate._restore(protected, slots) == text


def test_protect_keeps_link_text_translatable():
    protected, slots = translate._protect("See [the docs](http://x) now")
    # The visible link text must remain in the protected string (so it gets
    # translated), while the URL/markup is tokenised away.
    assert "the docs" in protected
    assert "http://x" not in protected


# ---------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------


def test_validate_clean():
    assert translate.validate_structure("Hello {x}", "Hallo {x}") == []


def test_validate_missing_placeholder():
    issues = translate.validate_structure("Value {x}", "Wert")
    assert any("placeholder" in i for i in issues)


def test_validate_newline_count():
    issues = translate.validate_structure("a\n\nb", "a b")
    assert any("newline" in i for i in issues)


def test_validate_dropped_bold():
    issues = translate.validate_structure("**Bold**", "Bold")
    assert any("marker" in i for i in issues)


def test_validate_broken_link():
    issues = translate.validate_structure("[t](u)", "t u")
    assert any("link" in i for i in issues)


def test_validate_dropped_html():
    issues = translate.validate_structure("a<br>b", "a b")
    assert any("html" in i for i in issues)


def test_validate_trailing_whitespace():
    issues = translate.validate_structure("Note: ", "Note:")
    assert any("whitespace" in i for i in issues)


# ---------------------------------------------------------------------------
# Untranslated detection (value identical to English)
# ---------------------------------------------------------------------------


def test_is_untranslated_identical_prose():
    assert translate.is_untranslated("Hello world", "Hello world")


def test_is_untranslated_false_when_changed():
    assert not translate.is_untranslated("Hello", "Hallo")


def test_is_untranslated_ignores_placeholder_only():
    # Pure placeholder / markup strings legitimately stay identical.
    assert not translate.is_untranslated("{value}", "{value}")
    assert not translate.is_untranslated("**{x}**", "**{x}**")


# ---------------------------------------------------------------------------
# Structure-preserving translation
# ---------------------------------------------------------------------------


def test_translate_values_preserves_structure():
    engines = [FakeBackend()]
    src = ["Remaining: {minutes} min", "**Bold** and [link](url)"]
    out = translate.translate_values(["k1", "k2"], src, "de", engines)
    # Placeholders / markup restored, text uppercased.
    assert out[0] == "REMAINING: {minutes} MIN"
    assert out[1] == "**BOLD** AND [LINK](url)"


def test_translate_values_preserves_blank_lines():
    out = translate.translate_values(["k"], ["A\n\nB"], "de", [FakeBackend()])
    assert out[0].count("\n") == 2
    assert out[0] == "A\n\nB".upper()


def test_translate_values_fallback_keeps_source_on_corruption():
    # A backend that always drops the first token can never preserve the
    # placeholder, so the source string must be kept verbatim.
    engines = [FakeBackend(transform=drop_first_token)]
    src = "Value is {value}"
    out = translate.translate_values(["k"], [src], "de", engines)
    assert out[0] == src


def test_translate_values_falls_back_to_second_engine_when_untranslated():
    # Primary returns the source unchanged (looks untranslated) -> the chain
    # tries the second engine, which actually translates.
    primary = FakeBackend(name="argos", transform=lambda s: s)  # echoes -> untranslated
    secondary = FakeBackend(name="google", transform=str.upper)
    out = translate.translate_values(["k"], ["Hello world"], "de", [primary, secondary])
    assert out[0] == "HELLO WORLD"
    assert secondary.calls  # the fallback engine was actually used


def test_translate_values_keeps_untranslated_when_no_engine_improves():
    # Only engine echoes the source; the value is accepted as-is (and would be
    # reported as identical-to-English by update_language_map).
    out = translate.translate_values(["k"], ["Status"], "de", [FakeBackend(transform=lambda s: s)])
    assert out[0] == "Status"


# ---------------------------------------------------------------------------
# Need-based protection (needs_translation)
# ---------------------------------------------------------------------------


def _needs(en="Hello", existing="Hallo", *, changed=(), meta=None, retranslate=False,
           locks=(), lang="de", same_as_source=False):
    return translate.needs_translation(
        "k", en, existing,
        changed_keys=set(changed), meta_entry=meta, retranslate=retranslate,
        lang_locks=list(locks), lang_code=lang, translate_if_same_as_source=same_as_source,
    )


def test_needs_missing():
    assert _needs(existing=None)


def test_needs_up_to_date_is_skipped():
    # No English change, not forced -> protected from churn.
    assert not _needs(meta={"src": translate._hash("Hello"), "val": "v", "origin": "machine"})


def test_needs_en_changed_via_git_breaks_lock():
    # English changed (git) -> retranslate even though locked / human.
    assert _needs(changed=["k"], locks=["k"],
                  meta={"src": "x", "val": "v", "origin": "human"})


def test_needs_en_changed_via_manifest_src():
    # Manifest src no longer matches the current English -> retranslate.
    assert _needs(meta={"src": translate._hash("OLD ENGLISH"), "val": "v", "origin": "human"})


def test_needs_retranslate_respects_lock():
    assert not _needs(retranslate=True, locks=["k"],
                      meta={"src": translate._hash("Hello"), "val": "v", "origin": "machine"})


def test_needs_retranslate_respects_human():
    assert not _needs(retranslate=True,
                      meta={"src": translate._hash("Hello"), "val": "v", "origin": "human"})


def test_needs_retranslate_overwrites_plain_machine():
    assert _needs(retranslate=True,
                  meta={"src": translate._hash("Hello"), "val": "v", "origin": "machine"})


def test_needs_untranslated_copy_of_source():
    assert _needs(existing="Hello", same_as_source=True)


# ---------------------------------------------------------------------------
# update_language_map
# ---------------------------------------------------------------------------


def _update(en_map, target_map, changed_keys, meta_section, **kw):
    engines = kw.pop("engines", [FakeBackend()])
    return translate.update_language_map(
        en_map=en_map,
        target_map=target_map,
        changed_keys=set(changed_keys),
        retranslate=kw.pop("retranslate", False),
        lang_code=kw.pop("lang_code", "de"),
        engines=engines,
        meta_section=meta_section,
        lang_locks=kw.pop("lang_locks", []),
        translate_if_same_as_source=kw.pop("translate_if_same_as_source", False),
    )


def test_update_creates_missing_and_records_meta():
    meta = {}
    updated, changed = _update({"a": "Hello"}, {}, [], meta)
    assert changed
    assert updated["a"] == "HELLO"
    entry = meta["de"]["a"]
    assert entry["origin"] == "machine"
    assert entry["val"] == translate._hash("HELLO")


def test_update_retranslates_changed_machine_value():
    meta = {"de": {"a": {"origin": "machine", "val": translate._hash("OLD"), "src": "x"}}}
    updated, changed = _update({"a": "Hello"}, {"a": "OLD"}, ["a"], meta)
    assert changed
    assert updated["a"] == "HELLO"


def test_update_retranslates_human_value_when_en_changed():
    # A valid translation need (English changed) breaks the human protection.
    human_val = "Custom translation"
    meta = {"de": {"a": {"origin": "human", "val": translate._hash(human_val), "src": "x"}}}
    updated, changed = _update({"a": "Hello"}, {"a": human_val}, ["a"], meta)
    assert changed
    assert updated["a"] == "HELLO"


def test_update_keeps_human_value_when_en_unchanged():
    human_val = "Custom translation"
    meta = {"de": {"a": {"origin": "human", "val": translate._hash(human_val),
                          "src": translate._hash("Hello")}}}
    updated, changed = _update({"a": "Hello"}, {"a": human_val}, [], meta)
    assert not changed
    assert updated["a"] == human_val


def test_update_retranslate_respects_lock_when_en_unchanged():
    meta = {"de": {"a": {"origin": "machine", "val": translate._hash("Mine"),
                          "src": translate._hash("Hello")}}}
    updated, changed = _update(
        {"a": "Hello"}, {"a": "Mine"}, [], meta, retranslate=True, lang_locks=["a"]
    )
    assert not changed
    assert updated["a"] == "Mine"


def test_update_removes_deleted_keys():
    meta = {"de": {"old": {"origin": "machine", "val": "h", "src": "x"}}}
    updated, changed = _update({"a": "Hello"}, {"old": "X", "a": "Y"}, [], meta)
    assert "old" not in updated
    assert "old" not in meta["de"]


# ---------------------------------------------------------------------------
# sync-meta reconciliation
# ---------------------------------------------------------------------------


def test_sync_meta_creates_machine_entry():
    section = {}
    translate.sync_meta_section(section, {"a": "Hi"}, {"a": "Hallo"}, "de", [])
    assert section["de"]["a"]["origin"] == "machine"


def test_sync_meta_locked_marked_human():
    section = {}
    translate.sync_meta_section(section, {"a": "Hi"}, {"a": "Hallo"}, "de", ["a"])
    assert section["de"]["a"]["origin"] == "human"


def test_sync_meta_value_change_flips_to_human_and_rebases_src():
    # Script wrote "MACHINE"; a PR later changed the file to "edited".
    section = {"de": {"a": {"origin": "machine", "val": translate._hash("MACHINE"), "src": "s"}}}
    changed = translate.sync_meta_section(section, {"a": "Hi"}, {"a": "edited"}, "de", [])
    assert changed
    assert section["de"]["a"]["origin"] == "human"
    assert section["de"]["a"]["val"] == translate._hash("edited")
    # The human edit is rebased onto the current English source.
    assert section["de"]["a"]["src"] == translate._hash("Hi")


def test_sync_meta_value_unchanged_keeps_src():
    # An untouched value must NOT have its src rebased, so a later English
    # change is still detected as a translation need.
    section = {"de": {"a": {"origin": "machine", "val": translate._hash("Hallo"), "src": "OLDEN"}}}
    changed = translate.sync_meta_section(section, {"a": "Hi"}, {"a": "Hallo"}, "de", [])
    assert not changed
    assert section["de"]["a"]["src"] == "OLDEN"


def test_sync_meta_prunes_removed_keys():
    section = {"de": {"gone": {"origin": "machine", "val": "h", "src": "s"}}}
    translate.sync_meta_section(section, {"a": "Hi"}, {"a": "Hallo"}, "de", [])
    assert "gone" not in section["de"]


# ---------------------------------------------------------------------------
# Engine resolution
# ---------------------------------------------------------------------------


def test_resolver_auto_prefers_argos(monkeypatch):
    argos = FakeBackend(name="argos", supported={"de"})
    google = FakeBackend(name="google", supported={"de", "gsw"})
    monkeypatch.setattr(translate, "ArgosBackend", lambda: argos)
    monkeypatch.setattr(translate, "GoogleBackend", lambda: google)

    resolver = translate.EngineResolver(translate.ENGINE_AUTO)
    assert resolver.for_lang("de") is argos          # argos supports -> argos
    assert resolver.for_lang("gsw") is google         # argos can't -> google
    assert resolver.for_lang("zz") is None            # neither supports


def test_resolver_auto_chain_is_argos_then_google(monkeypatch):
    argos = FakeBackend(name="argos", supported={"de"})
    google = FakeBackend(name="google", supported={"de", "gsw"})
    monkeypatch.setattr(translate, "ArgosBackend", lambda: argos)
    monkeypatch.setattr(translate, "GoogleBackend", lambda: google)

    resolver = translate.EngineResolver(translate.ENGINE_AUTO)
    assert resolver.chain_for_lang("de") == [argos, google]  # argos primary, google fallback
    assert resolver.chain_for_lang("gsw") == [google]         # argos can't -> google only
    assert resolver.chain_for_lang("zz") == []


def test_resolver_google_mode(monkeypatch):
    google = FakeBackend(name="google", supported={"de"})
    monkeypatch.setattr(translate, "GoogleBackend", lambda: google)
    resolver = translate.EngineResolver(translate.ENGINE_GOOGLE)
    assert resolver.for_lang("de") is google
    assert resolver.for_lang("zz") is None


def test_resolver_argos_unavailable_falls_back(monkeypatch):
    google = FakeBackend(name="google", supported={"de"})

    def boom():
        raise RuntimeError("argostranslate not installed")

    monkeypatch.setattr(translate, "ArgosBackend", boom)
    monkeypatch.setattr(translate, "GoogleBackend", lambda: google)
    resolver = translate.EngineResolver(translate.ENGINE_AUTO)
    assert resolver.for_lang("de") is google


# ---------------------------------------------------------------------------
# Locks loading
# ---------------------------------------------------------------------------


def test_load_translation_locks_wrapper(tmp_path):
    p = tmp_path / "locks.json"
    p.write_text(json.dumps({"languages": {"cs": ["a.b", "c.*"]}}), encoding="utf-8")
    locks = translate.load_translation_locks(p)
    assert locks == {"cs": ["a.b", "c.*"]}


def test_is_key_locked_wildcard():
    assert translate.is_key_locked("a.b.c", ["a.b.*"])
    assert translate.is_key_locked("a.b", ["a.b.*"])
    assert not translate.is_key_locked("a.bc", ["a.b.*"])


# ---------------------------------------------------------------------------
# Local environment bootstrap
# ---------------------------------------------------------------------------


def _boom(*a, **k):
    raise AssertionError("bootstrap should not have run")


def test_ensure_local_env_noop_when_deps_available(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(translate, "_deps_available", lambda: True)
    monkeypatch.setattr(translate.subprocess, "run", _boom)
    translate.ensure_local_env()  # must return without touching subprocess


def test_ensure_local_env_skips_in_ci(monkeypatch):
    monkeypatch.setenv("CI", "true")
    monkeypatch.setattr(translate, "_deps_available", lambda: False)
    monkeypatch.setattr(translate.subprocess, "run", _boom)
    translate.ensure_local_env()  # CI short-circuit, no venv work


def test_ensure_local_env_skips_with_flag(monkeypatch):
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setenv("HA_TRANSLATOR_NO_BOOTSTRAP", "1")
    monkeypatch.setattr(translate, "_deps_available", lambda: False)
    monkeypatch.setattr(translate.subprocess, "run", _boom)
    translate.ensure_local_env()
