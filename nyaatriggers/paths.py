import errno
import os
import re
import stat
import sys
import sysconfig
from collections.abc import Callable
from pathlib import Path

from nyaatriggers.voice_config import voice_config_ok


def open_private_file(path, flags):
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            raise OSError(errno.EINVAL, "Expected a private regular file")
    fd = os.open(path, flags | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise OSError(errno.EINVAL, "Expected a private regular file")
    except BaseException:
        os.close(fd)
        raise
    return fd


def configured_directory(variable: str, default: Path | Callable[[], Path], *children: str) -> Path:
    """Keep managed folders under the selected user directory, even through links."""
    value = os.environ.get(variable, "")
    root = Path(value)
    if not root.is_absolute() or ".." in root.parts or re.search(r"[\x00-\x1f\x7f]", value):
        root = default() if callable(default) else default
    return managed_directory(root, *children)


def managed_directory(root: Path, *children: str) -> Path:
    # Include the separator so a sibling with a shared prefix cannot match.
    base = os.path.join(os.path.realpath(root), "")
    target = os.path.join(os.path.realpath(os.path.join(base, *children)), "")
    if not target.startswith(base):
        raise OSError(errno.EINVAL, "Directory leaves the configured root")
    return Path(target)


def engine_config_dir(*children: str) -> Path:
    if os.name == "nt":
        return configured_directory("APPDATA", Path.home(), "nyaatriggers", *children)
    return configured_directory("XDG_CONFIG_HOME", Path.home() / ".config", "nyaatriggers", *children)


def source_root() -> Path:
    return Path(__file__).resolve().parent.parent


def bundle_root() -> Path:
    return Path(getattr(sys, "_MEIPASS", source_root()))


def bundle_bases() -> list[Path]:
    bases: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bases.append(Path(meipass))
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        bases += [exe_dir, exe_dir / "_internal", exe_dir.parent,
                  exe_dir.parent / "Resources", exe_dir.parent / "Frameworks"]
    bases.append(source_root())
    seen: set = set()
    out: list[Path] = []
    for base in bases:
        try:
            key = base.resolve()
        except OSError:
            key = base
        if key not in seen:
            seen.add(key)
            out.append(base)
    return out


def data_root() -> Path:
    """Keep user files beside the executable or source entry points."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return source_root()


def resolve_voice_venv(value, default: Path | None = None) -> Path:
    if not isinstance(value, str) or not value.strip():
        return default if default is not None else Path.home() / ".venv" / "ffxiv"
    return Path(value.strip()).expanduser()


def voice_venv_version(directory: Path) -> tuple[int, int] | None:
    try:
        config = Path(directory) / "pyvenv.cfg"
        if not config.is_file():
            return None
        with config.open(encoding="utf-8") as stream:
            lines = stream.read(16384).splitlines()
        for line in lines:
            key, _, value = line.partition("=")
            if key.strip() in ("version", "version_info"):
                major, minor, *_ = value.strip().split(".")
                return int(major), int(minor)
    except (OSError, ValueError):
        pass
    return None


def voice_site_packages(directory: Path) -> list[str]:
    """Use only packages built for the running interpreter."""
    version = voice_venv_version(directory)
    if version is not None and version != sys.version_info[:2]:
        return []
    variables = {"base": str(directory), "platbase": str(directory)}
    paths = [sysconfig.get_path(kind, scheme="venv", vars=variables)
             for kind in ("purelib", "platlib")]
    return list(dict.fromkeys(path for path in paths if Path(path).is_dir()))


def default_voice_dir() -> Path:
    """Find a complete default voice or the user directory for its repair."""
    user = data_root() / "voices"
    bundled = bundle_root() / "voices"
    for directory in (user, bundled):
        if ((directory / "en_US-arctic-medium.onnx").is_file()
                and voice_config_ok(directory / "en_US-arctic-medium.onnx.json")):
            return directory
    return user
