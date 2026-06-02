# HA Integration Translator

Standalone translation utility for Home Assistant custom integrations.

This repository contains `translate.py`, a script that translates integration locale files from canonical `en.json` into Home Assistant-supported languages. By default it uses a **local, offline engine** ([argos-translate](https://github.com/argosopentech/argos-translate)) and falls back to **Google** (`deep-translator`) for languages argos cannot reach. It protects placeholders and markdown/formatting against corruption, and keeps contributor translations in sync without churning them.

## Features

- Translates missing keys from `en.json` into target languages
- Re-translates a key only when its English source actually changed
- Removes keys deleted from English source files
- **Local-first engine:** offline `argos-translate` (default, fast, no rate limits) with automatic fallback to Google, re-evaluated for every language and per string: if argos breaks structure or returns the text untranslated, Google is tried for just that string
- **Structural protection + validation:** preserves placeholders (`{entity}`, `{value}`), newline layout (`\n` / `\n\n`), and markdown/formatting (`**bold**`, `[links](url)`, `` `code` ``, HTML). Translations that drop or mangle any of these are retried, repaired, and (as a last resort) kept as the source string rather than committed broken
- **Untranslated detection + conservative self-heal:** when a value comes back from the engine identical to English, the next engine in the chain is tried (argos, then Google). Separately, **existing** values are self-healed only when they clearly contain an **English clause copied into a non-Latin-script translation** (Arabic, Cyrillic, Greek, CJK, Hebrew, Indic, and so on), detected as a run of consecutive English prose words. This is deliberately conservative: it never re-translates a fully-translated value, technical Latin (`min_power`, `W`, `Wh`), or Latin-script languages, so good/contributor translations are not churned. A value that stays English after the whole chain is recorded in the manifest and not retried.
- **Brand glossary (configurable):** terms like `Home Assistant`, `Android`, `iOS` are never translated (engines otherwise mangle brands, for example `WashData` becoming "Washington Data"). Add your own integration's names via `--glossary` (CLI) or the `glossary` action input. The built-in HA terms are always included.
- **Provenance manifest:** a sidecar `.translation-meta.json` records whether each value is machine-generated or human-edited, so contributor PR translations are not churned by automatic runs
- Per-language translation locks for keys you want left alone unless English changes
- Updates frontend card translation objects in JavaScript (`const TRANSLATIONS = { ... }`)
- Supports `--all` mode from Home Assistant language metadata
- **Zero-fuss local setup:** auto-creates a `.venv` and installs dependencies on first run

## Requirements

- Python 3.10+
- `argostranslate` (primary, local/offline engine)
- `deep-translator` (Google fallback engine)
- `requests`

## Setup

### Local (automatic)

Just run the script. If the required libraries are not importable, it looks for a
`.venv` in the current directory: it re-uses one if present, or creates it,
installs `requirements.txt`, and asks you to re-run (subsequent runs use the
`.venv` automatically).

```bash
python3 translate.py custom_components/ha_washdata/translations de
# -> first run creates .venv + installs deps, then re-run the same command
```

Prefer to manage your own environment? Install dependencies yourself and the
bootstrap stays out of the way:

```bash
pip install -r requirements.txt
```

The auto-bootstrap is **disabled in CI** and can be turned off anywhere with
`--no-bootstrap` or `HA_TRANSLATOR_NO_BOOTSTRAP=1` (for example if you only use
`--engine google` and want to skip the heavy `argostranslate` install).

### CI/CD

Use the bundled GitHub Action (see below). It installs `requirements.txt` and
caches argos models on the runner; no `.venv` is created.

## Usage

```bash
python3 translate.py <translations_dir> [languages...] [options]
```

Options:

- `--all` Generate for all Home Assistant supported languages
- `--retranslate` Force re-translation of existing keys (still respects locks and human edits)
- `--engine {auto,argos,google}` Translation engine (default `auto`)
- `--card-file <path>` Update card translations in JS file
- `--locks-file <path>` Optional JSON file of keys to leave alone unless English changes
- `--meta-file <path>` Provenance manifest path (default `<dir>/.translation-meta.json`)
- `--sync-meta` Reconcile the manifest with files on disk (no translation)
- `--glossary <terms>` Extra brand/proper-noun terms to never translate (comma- or newline-separated), merged with the built-in HA terms
- `--strings-file <path>` Path to `strings.json` (default `<dir>/../strings.json`)
- `--source {auto,en,strings}` Which English source to translate from when `en.json` and `strings.json` differ (default `auto`)
- `--no-bootstrap` Do not auto-create/use a `.venv` or install dependencies

## Source of Truth (`en.json` vs `strings.json`)

In a Home Assistant integration, `strings.json` is the canonical source and
`translations/en.json` is generated from it, but they can drift. Before
translating, the script compares them:

- identical (or no `strings.json`): use `en.json` silently;
- they differ, **interactive** run: it prints how many keys differ and prompts
  you to pick `strings.json` or `en.json` as the source;
- they differ, **CI / non-interactive** run: it uses the `--source` value
  (`en` or `strings`). If `--source` is left at `auto` it falls back to `en.json`
  and prints a warning telling you to set it.

Set it explicitly in CI with `--source strings` (or the `source` action input).

## Translation Engines

The `--engine` option selects how text is translated:

- `auto` (default): use the **local, offline argos** engine for every language it supports (fast, no network, no rate limits) and **fall back to Google** for languages argos cannot reach (for example `af`, `bs`, `cy`, `eu`, `gsw`, `ka`, `mk`). The fallback is also applied **per string**: if argos drops a placeholder/markup or returns the text untranslated, just that string is retried with Google.
- `argos`: force the local engine, no Google fallback. Languages without an argos model are skipped; strings argos leaves untranslated are reported.
- `google`: force the online Google engine (`deep-translator`).

Argos downloads a small `en → <lang>` model on first use and caches it locally
(`~/.local/share/argos-translate`). Argos also auto-pivots through English when
the intermediate models are installed.

## Keeping Translations Correct

The script tries hard never to commit a broken or half-English translation:

- **Structural validation.** Before accepting a translation it verifies that
  placeholders (`{name}`), newline layout, markdown markers (`**bold**`, `__`,
  `` `code` ``), links, HTML tags and leading/trailing whitespace all survive. If
  any are lost it retries the string, attempts a positional repair of corrupted
  placeholders, then falls back to the next engine in the chain, and as a last
  resort keeps the English source rather than write something broken.
- **Untranslated detection.** A value identical to its English source, or a
  non-Latin translation that still contains a run of consecutive English words
  (an English clause left in), is treated as not translated and routed to the
  next engine in the chain. Such values are reported at the end of each language.
- **Self-heal of existing files.** Existing values that still contain an English
  clause are re-translated on the next run even when the English source is
  unchanged, so a corpus of bad past translations heals itself. This is
  conservative by design: snake_case identifiers (`min_power`), units (`W`,
  `Wh`), glossary brands and Latin-script languages never trigger it, so good or
  contributor translations are not churned. A value that stays English after the
  whole engine chain is flagged in the manifest and not retried.
- **Brand glossary.** Glossary terms are tokenized before translation, so engines
  cannot alter them (see the glossary feature above).

## Protecting Contributor Translations

Protection only blocks **unnecessary** changes. The guiding rule:

> The script never overwrites a translation that is still valid for the current
> English, but a **real translation need always wins**: if the English source
> changed, the key is re-translated even if it was locked or human-edited
> (because the existing translation is now for outdated English).

So a contributor's PR translation is kept as long as its English source is
unchanged; once that English string changes, the translation is refreshed.

### 1. Provenance manifest (`.translation-meta.json`)

The script records, per `(language, key)`, whether a value is `machine` or
`human` and a hash of the English source it corresponds to. On later runs a key
is (re)translated when it is missing or when its English source changed
(detected via the manifest `src` hash, independent of git history); otherwise it
is left untouched.

The manifest is maintained from **both sides**:

- the translator writes `origin: machine` for every value it generates;
- `--sync-meta` (and the matching GitHub Action) scans the files and promotes any
  value that changed outside the script (that is, a merged contributor PR) to
  `origin: human`.

Recommended bootstrap once, then let the Action keep it current:

```bash
# Mark known hand-curated keys via locks first (see below), then baseline:
python3 translate.py ./custom_components/ha_washdata/translations --all --sync-meta \
  --card-file ./custom_components/ha_washdata/www/ha-washdata-card.js
```

### 2. Locks (`.translation-locks.json`)

Locks list keys you want left alone by the blunt `--retranslate` flag. They are
recorded as `human` during `--sync-meta`. Note that, by design, **a lock does
not block a genuine update**: if the English source for a locked key changes, it
is still re-translated (the old translation no longer matches the English).

Default lock file path:

- `<translations_dir>/.translation-locks.json`

Example:

```json
{
	"cs": [
		"options.step.manage_profiles.title",
		"options.common_text.*"
	],
	"de": [
		"entity.sensor.profile_cycle_count.name"
	]
}
```

Rules:

- Exact key lock: `a.b.c`
- Prefix lock with wildcard: `a.b.*` (locks all nested keys)
- Missing keys are still created automatically
- A lock resists `--retranslate`, but an English change still re-translates the key

## Card Translation Support

The script can also translate frontend card labels stored in a JavaScript object:

- It looks for `const TRANSLATIONS = { ... }` in the file passed to `--card-file`
- `en` is the canonical source for card keys and values
- It updates only requested target languages (or all in `--all` mode)
- It removes keys in target card languages that no longer exist in `en`
- Placeholder tokens such as `{name}` and `{value}` are preserved

### Expected Card Format

`TRANSLATIONS` must be JSON-compatible inside the object literal:

- Top-level object keyed by language code (`en`, `de`, `fr`, ...)
- Each language value is a flat key/value object
- Use double quotes for keys and string values
- Trailing commas are tolerated

Minimal example:

```js
const TRANSLATIONS = {
	"en": {
		"status": "Status",
		"remaining": "Remaining: {minutes} min"
	},
	"de": {
		"status": "Status"
	}
};
```

In this example, running the script fills missing `de.remaining` based on `en.remaining` and preserves `{minutes}`.

Examples:

```bash
python3 translate.py ./custom_components/ha_washdata/translations de fr
python3 translate.py ./custom_components/ha_washdata/translations --all --card-file ./custom_components/ha_washdata/www/ha-washdata-card.js
```

Card-only style run (for one language target set):

```bash
python3 translate.py ./custom_components/ha_washdata/translations de --card-file ./custom_components/ha_washdata/www/ha-washdata-card.js
```

## GitHub Action

There is **one** reusable composite action, and it does everything: it
reconciles the manifest (recording contributor PR edits as `human`) and then
translates any keys whose English source changed.

- `3dg1luk43/ha_integration_translator/.github/actions/translate@main`

Copy the single workflow template into your repo at
`.github/workflows/translate.yml`:

- `examples/translate-workflow-template.yml`

It runs on pushes to your default branch that touch `en.json`, `strings.json`,
translation files, or the card JS, so it covers both new English strings and
merged contributor translation PRs. Minimal usage:

```yaml
on:
  push:
    branches: [main]
    paths:
      - "custom_components/**/translations/*.json"
      - "custom_components/**/strings.json"
      - "custom_components/**/www/*.js"

permissions:
  contents: write

jobs:
  translate:
    runs-on: ubuntu-latest
    if: ${{ github.actor != 'github-actions[bot]' }}
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 2
      - uses: 3dg1luk43/ha_integration_translator/.github/actions/translate@main
        with:
          translations_dir: custom_components/ha_washdata/translations
          all_languages: "true"
          card_file: custom_components/ha_washdata/www/ha-washdata-card.js
      # ...then commit & push the changes (see the full template).
```

Action inputs:

- `translations_dir` (required): directory containing `en.json`
- `languages`: space-separated list, for example `"de fr es"`
- `all_languages`: `"true"` or `"false"`
- `retranslate`: `"true"` or `"false"`
- `engine`: `auto` (default), `argos`, or `google`
- `sync_meta`: `"true"` (default) reconciles the manifest before translating
- `card_file`: optional JS file containing `const TRANSLATIONS = { ... }`
- `glossary`: brand/proper-noun terms never to translate (e.g. your integration's name), comma- or newline-separated; merged with the built-in HA terms
- `source`: `en`, `strings`, or empty (auto): which English source to use when `en.json` and `strings.json` differ (CI can't prompt, so set this if they can diverge)
- `python_version`: optional, default `3.11`

The action installs `requirements.txt` (including `argostranslate`, unless you
set `engine: google`) and caches downloaded argos models between runs.

## Development

```bash
pip install -r requirements-dev.txt
python3 -m py_compile translate.py
pytest            # offline test suite (uses a fake translation backend)
```

## License

See [LICENSE](LICENSE).
