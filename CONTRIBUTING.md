# Contributing

## Local Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
```

`requirements.txt` installs the local `argostranslate` engine (the default) plus
the `deep-translator` Google fallback. Running `translate.py` directly will also
auto-create a `.venv` and install these for you on first run.

## Validation

```bash
python3 -m py_compile translate.py
pytest
```

The test suite uses a fake translation backend, so it runs fully offline and
needs no network access or argos models.

## Pull Requests

- Keep changes focused and small
- Include a clear rationale in commit messages
- Verify script execution on at least one integration translation folder
- Add or update tests when changing the protection, validation, or manifest logic
