from __future__ import annotations

import json
import os

from nyaatriggers.paths import bundle_root

_BUNDLE_DIR = bundle_root()
_LANG_DIR = _BUNDLE_DIR / "lang"

DEFAULT_LOCALE = "en"
SUPPORTED_LOCALES = ("en", "ja")

_active_locale: str = DEFAULT_LOCALE

# Cache missing or invalid catalogs too so lookups do not repeatedly read disk.
_catalogs: dict[str, dict[str, str]] = {}
_qt_translators = []



def normalize_locale(loc: str | None) -> str:
    if not loc:
        return DEFAULT_LOCALE
    code = loc.strip().lower().replace("-", "_").split("_", 1)[0].split(".", 1)[0]
    return code if code in SUPPORTED_LOCALES else DEFAULT_LOCALE


def _system_locale_name() -> str:
    """Read the system locale from Qt, then the environment, or return an empty string."""
    try:
        from PyQt6.QtCore import QLocale  # Keep Qt off the module import path.
        name = QLocale.system().name()
        if name:
            return name
    except Exception:
        pass
    # GNU gettext gives LANGUAGE precedence over LANG.
    for var in ("LANGUAGE", "LC_ALL", "LC_MESSAGES", "LANG"):
        val = os.environ.get(var)
        if val:
            return val.split(":", 1)[0]   # LANGUAGE may be colon-separated
    return ""


def effective_locale(setting: str, *, system_name: str | None = None) -> str:
    """Resolve an explicit language or detect the system locale for auto."""
    s = (setting if isinstance(setting, str) else "").strip().lower()
    if s == "auto":
        name = system_name if system_name is not None else _system_locale_name()
        return normalize_locale(name)
    return normalize_locale(s)


def set_locale(loc: str) -> None:
    global _active_locale
    _active_locale = normalize_locale(loc)
    _install_qt_translation()


def _install_qt_translation() -> None:
    try:
        from PyQt6.QtCore import QCoreApplication, QLibraryInfo, QTranslator
    except ImportError:
        return
    app = QCoreApplication.instance()
    if app is None:
        return
    for translator in _qt_translators:
        app.removeTranslator(translator)
    _qt_translators.clear()
    if _active_locale == "ja":
        qt_dir = QLibraryInfo.path(QLibraryInfo.LibraryPath.TranslationsPath)
        for name in ("qtbase_ja", "qtwebsockets_ja"):
            translator = QTranslator()
            if translator.load(str(_LANG_DIR / f"{name}.qm")) or translator.load(name, qt_dir):
                app.installTranslator(translator)
                _qt_translators.append(translator)


def active_locale() -> str:
    return _active_locale



def _load_catalog(loc: str) -> dict[str, str]:
    """Cache valid string entries, returning an empty catalog on failure."""
    # Validate the locale before using it in a file path.
    if loc not in SUPPORTED_LOCALES:
        return {}
    cached = _catalogs.get(loc)
    if cached is not None:
        return cached
    catalog: dict[str, str] = {}
    if loc != DEFAULT_LOCALE:
        try:
            # Accept a BOM in hand edited catalogs.
            raw = json.loads((_LANG_DIR / f"{loc}.json").read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                catalog = {k: v for k, v in raw.items()
                           if isinstance(k, str) and isinstance(v, str)}
        except (OSError, ValueError, RecursionError):
            catalog = {}
    _catalogs[loc] = catalog
    return catalog


def reload_catalogs() -> None:
    _catalogs.clear()


def _(key: str) -> str:
    """Translate using the cached catalog, falling back to the source string."""
    if not isinstance(key, str):
        return key
    if _active_locale == DEFAULT_LOCALE:
        return key
    return _load_catalog(_active_locale).get(key) or key


def N_(text: str) -> str:
    """Mark a literal for extraction without translating until render time."""
    return text


def engine_status(text: str) -> str:
    messages = (
        N_("Off"), N_("Loading cactbot..."), N_("Reading cactbot"),
        N_("Connected to IINACT"), N_("Failed to load cactbot (check the URL / connection)"),
        N_("Cactbot renderer crashed, local callouts are back"),
        N_("Java runtime or triggevent-core.jar not found"),
        N_("Mono runtime or triggernometry-core.exe not found"),
        N_("Starting Triggevent Engine..."), N_("Starting Triggernometry engine..."),
        N_("Triggevent Engine ready"), N_("Sidecar exited"), N_("stdin closed"),
        N_("ready"), N_("stopped"),
    )
    if text in messages:
        return _(text)
    for prefix, template in (
        ("Failed to launch sidecar: ", N_("Failed to launch engine: {error}")),
        ("Could not prepare Triggevent engine: ", N_("Could not prepare Triggevent engine: {error}")),
        ("Telesto callback listener failed: ", N_("Telesto callback listener failed: {error}")),
        ("init failed: ", N_("Engine initialization failed: {error}")),
    ):
        if text.startswith(prefix):
            return _(template).format(error=text[len(prefix):])
    return text



def has_japanese(text: str) -> bool:
    for ch in text:
        o = ord(ch)
        if (0x3040 <= o <= 0x309F or 0x30A0 <= o <= 0x30FF or 0xFF65 <= o <= 0xFF9F
                or 0x31F0 <= o <= 0x31FF or 0x1B000 <= o <= 0x1B0FF
                or 0x3400 <= o <= 0x4DBF or 0x4E00 <= o <= 0x9FFF
                or 0x20000 <= o <= 0x2A6DF or 0x2A700 <= o <= 0x2CEAF
                or 0xF900 <= o <= 0xFAFF or o == 0x3005):
            return True
    return False
