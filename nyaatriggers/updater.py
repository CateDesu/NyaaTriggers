"""Update source and packaged installations while preserving user data.
Windows applies staged updates after exit and rolls back failed starts."""
from __future__ import annotations

import base64
import hashlib
import json
import ntpath
import os
import re
import shutil
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import time
import threading
import urllib.parse
import urllib.request
import uuid
import zipfile
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from importlib import metadata
from pathlib import Path, PureWindowsPath

from nyaatriggers.paths import managed_directory, open_private_file, source_root
from nyaatriggers.http_fetch import (
    ReadTimeout, ResponseTooLarge, _unblock_reader, copy_response, fetch_bytes, open_response,
)

REPO            = "CateDesu/NyaaTriggers"
API_LATEST_URL  = f"https://api.github.com/repos/{REPO}/releases/latest"
RELEASES_URL    = f"https://github.com/{REPO}/releases/latest"
LINUX_ASSET     = "NyaaTriggers-linux.tar.gz"
WINDOWS_ASSET   = "NyaaTriggers-windows.zip"
_USER_AGENT     = "NyaaTriggers"
_BACKUP_SUFFIX  = ".nyaa-old"     # Next-launch cleanup marker.
_BOOT_OK_MARKER = ".nyaa-boot-ok"
_UPDATE_LOG_NAME = "nyaatriggers-update.log"
_REJECTED_NAME   = ".nyaa-update-rejected"
_STAGED_VERSION_NAME = ".nyaa-update-version"
_STAGING_PREFIX  = ".nyaa-update-"
_STAGING_OWNER = ".nyaa-update-owner"
_REPAIR_OWNER = ".nyaa-windows-repair-owner"
_UPDATE_LOCK = ".nyaa-update.lock"
_LINUX_PENDING = ".nyaa-linux-update"
_WINDOWS_PENDING = ".nyaa-windows-update"
_WINDOWS_VERIFIED = _WINDOWS_PENDING + ".verified"
_WINDOWS_BOOT_WITNESS = _WINDOWS_PENDING + ".booted"
_WINDOWS_VERIFICATION_MARKERS = (_WINDOWS_VERIFIED, _WINDOWS_VERIFIED + ".part")
_WINDOWS_REPAIR = "Recover NyaaTriggers.cmd"
_WINDOWS_REPAIR_CALLER = _WINDOWS_PENDING + ".caller"
_MAX_DOWNLOAD_BYTES = 2 * 1024**3
_MAX_RELEASE_BYTES = 4 << 20
# Socket timeouts reset per byte, so bound total read time too.
_READ_STALL_S = 60
_RELEASE_DEADLINE_S = 30
_DOWNLOAD_DEADLINE_S = 3600
_RELEASE_CACHE_NAME = "latest_release.json"


class RateLimited(Exception):
    """GitHub reported an exhausted API budget or a secondary rate limit."""


@dataclass
class Release:
    tag: str
    version: str                         # tag with a leading "v" stripped
    html_url: str
    body: str = ""
    assets: dict[str, str] = field(default_factory=dict)   # asset name to URL



def _raw_segments(s: str) -> list[str]:
    s = s.strip()
    if s[:1] in ("v", "V"):
        s = s[1:]
    return s.split(".")


def _strip_v(tag: str) -> str:
    return tag[1:] if tag[:1] in ("v", "V") else tag


def parse_version(s: str) -> tuple[int, ...]:
    out: list[int] = []
    for seg in _raw_segments(s):
        digits = ""
        for ch in seg:
            if not ch.isdigit():
                break
            digits += ch
        out.append(int(digits) if digits else 0)
    while len(out) > 1 and out[-1] == 0:
        out.pop()
    return tuple(out) or (0,)


def _has_suffix(s: str) -> bool:
    return any(not seg.isdigit() for seg in _raw_segments(s))


def is_newer(remote: str, current: str) -> bool:
    """Prefer a final release over a suffixed version with the same numbers."""
    r, c = parse_version(remote), parse_version(current)
    if r != c:
        return r > c
    return _has_suffix(current) and not _has_suffix(remote)


def is_update_for_here(remote: str, current: str, kind: str | None = None) -> bool:
    """Compare full tags. kind is ignored for compatibility."""
    return is_newer(remote, current)



def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def source_dir() -> Path:
    return source_root()


def install_kind() -> str:
    if is_frozen():
        if sys.platform.startswith("win"):
            return "frozen-windows"
        return "frozen-linux"
    if (source_dir() / ".git").exists():
        return "git"
    return "source"


def can_self_apply(kind: str | None = None) -> bool:
    return (kind or install_kind()) in ("git", "frozen-linux", "frozen-windows")


def _describe_label(base: str, out: str) -> str | None:
    """Use git describe only when it shares the current base version."""
    m = re.fullmatch(r"v?(\d+(?:\.\d+)*)(?:-(\d+)-g[0-9a-f]+)?", out.strip())
    if m and (m.group(1) == base or m.group(1).startswith(base + ".")):
        return m.group(1)
    return None


def display_version(base: str, kind: str | None = None) -> str:
    """Use a matching Git tag or source suffix for display. Fall back to base on failure."""
    kind = kind or install_kind()
    if kind == "source":
        return f"{base}-src"
    if kind == "git":
        try:
            r = subprocess.run(
                ["git", "-C", str(source_dir()), "describe", "--tags",
                 "--match", "v[0-9]*"],
                capture_output=True, text=True, timeout=5,
                encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            return base
        if r.returncode == 0:
            label = _describe_label(base, r.stdout)
            if label:
                return label
    return base


def install_dir() -> Path:
    if is_frozen():
        return Path(sys.executable).resolve().parent
    return source_dir()


def is_rejected_update(version: str, dest_dir: Path | None = None) -> bool:
    if not version:
        return False
    try:
        with ((dest_dir or install_dir()) / _REJECTED_NAME).open(encoding="utf-8") as marker:
            text = marker.read(512)
    except (OSError, ValueError):
        return False
    match = re.fullmatch(
        r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}  rejected "
        r"([A-Za-z0-9][A-Za-z0-9._+-]{0,127})\n?", text)
    return bool(match and _strip_v(match.group(1)) == _strip_v(version))


def mark_boot_ok() -> None:
    if not is_frozen():
        return
    try:
        (install_dir() / _BOOT_OK_MARKER).write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass



def _parse_release(data: dict) -> Release:
    tag = data.get("tag_name", "") or ""
    if (not isinstance(tag, str) or len(tag) > 128
            or not re.fullmatch(r"[vV]?[0-9]+(?:\.[0-9]+){0,7}(?:[-+][A-Za-z0-9.-]+)?", tag)):
        raise ValueError("Invalid release tag")
    raw_assets = data.get("assets", [])
    if not isinstance(raw_assets, list):
        raise ValueError("Invalid release assets")
    assets = {
        a.get("name", ""): a.get("browser_download_url", "")
        for a in raw_assets
        if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"]
        and isinstance(a.get("browser_download_url"), str) and a["browser_download_url"]
        and urllib.parse.urlsplit(a["browser_download_url"]).scheme.lower() in ("http", "https")
    }
    raw_html_url = data.get("html_url")
    html_url = (
        raw_html_url
        if isinstance(raw_html_url, str) and urllib.parse.urlsplit(raw_html_url).scheme.lower() in ("http", "https")
        else RELEASES_URL
    )
    return Release(
        tag=tag,
        version=_strip_v(tag),
        html_url=html_url,
        body=data.get("body") if isinstance(data.get("body"), str) else "",
        assets=assets,
    )


def fetch_latest_release(timeout: int = 8, channel: str = "stable") -> Release:
    """Cache stable releases, raising on lookup failure. channel is ignored for compatibility."""
    req = urllib.request.Request(API_LATEST_URL, headers={"User-Agent": _USER_AGENT})
    try:
        try:
            body = fetch_bytes(req, _MAX_RELEASE_BYTES, timeout=timeout,
                               stall=_READ_STALL_S, deadline=_RELEASE_DEADLINE_S)
        except ResponseTooLarge as exc:
            raise OSError(
                f"Release info exceeded the {_MAX_RELEASE_BYTES >> 20} MB safety cap") from exc
        except ReadTimeout as exc:
            raise OSError("Release info timed out after 30 seconds.") from exc
        data = json.loads(body)
    except urllib.error.HTTPError as exc:
        # Close the response and signal either kind of rate limit to the caller.
        exc.close()
        if exc.code == 429 or (exc.code == 403 and (exc.headers.get("X-RateLimit-Remaining") == "0"
                                                   or "Retry-After" in exc.headers)):
            raise RateLimited("GitHub API rate limit exhausted") from exc
        raise
    if not isinstance(data, dict) or not data.get("tag_name"):
        msg = data.get("message") if isinstance(data, dict) else None
        raise ValueError(f"GitHub API error: {msg}" if msg
                         else "unexpected API response")
    release = _parse_release(data)
    _write_release_cache(release)
    return release


def _release_cache_path() -> Path:
    return install_dir() / _RELEASE_CACHE_NAME


def _write_release_cache(release: Release) -> None:
    path = _release_cache_path()
    tmp = path.with_name(f"{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps({
            "tag":      release.tag,
            "version":  release.version,
            "html_url": release.html_url,
            "body":     release.body,
            "assets":   release.assets,
        }), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass


def read_cached_release() -> Release | None:
    try:
        with _release_cache_path().open(encoding="utf-8") as cached:
            raw = cached.read(_MAX_RELEASE_BYTES + 1)
        if len(raw) > _MAX_RELEASE_BYTES:
            return None
        data = json.loads(raw)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("tag"), str) or not data["tag"]:
        return None
    assets = data.get("assets")
    if not isinstance(assets, dict):
        assets = {}
    try:
        return _parse_release({
            "tag_name": data["tag"], "html_url": data.get("html_url"),
            "body": data.get("body"),
            "assets": [{"name": k, "browser_download_url": v} for k, v in assets.items()],
        })
    except ValueError:
        return None


def asset_for_platform(release: Release) -> str | None:
    """Download URL of the archive for this platform, or None."""
    kind = install_kind()
    if kind == "frozen-linux":
        return release.assets.get(LINUX_ASSET)
    if kind == "frozen-windows":
        return release.assets.get(WINDOWS_ASSET)
    return None



def download(url: str, dest: Path, progress_cb: Callable[[int, int], None] | None = None,
             timeout: int = 60, max_bytes: int | None = None,
             validate_cb: Callable[[Path], None] | None = None) -> None:
    """progress_cb receives bytes and total, zero if unknown. Remove partial files on failure."""
    req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
    part = dest.with_suffix(dest.suffix + f".{os.getpid()}.{threading.get_ident()}.part")
    dest.parent.mkdir(parents=True, exist_ok=True)
    limit = _MAX_DOWNLOAD_BYTES if max_bytes is None else max_bytes
    deadline = time.monotonic() + _DOWNLOAD_DEADLINE_S
    try:
        with open_response(req, timeout, min(deadline, time.monotonic() + _READ_STALL_S)) as resp:
            try:
                total = int(resp.headers.get("Content-Length", 0) or 0)
            except ValueError:
                total = 0
            total = max(0, total)
            if total > limit:
                raise OSError(f"Download exceeds the {limit} byte safety cap")
            if total:
                free = shutil.disk_usage(dest.parent).free
                if free < total + (32 << 20):
                    raise OSError(
                        f"Not enough free space to download the update: need "
                        f"~{total >> 20} MB, have {free >> 20} MB free.")
            with part.open("wb") as f:
                try:
                    got = copy_response(resp, f, limit, stall=_READ_STALL_S,
                                        deadline=deadline, progress_cb=progress_cb, total=total)
                except ReadTimeout as exc:
                    if exc.stalled:
                        raise OSError(
                            f"Download stalled, no new bytes for {_READ_STALL_S} seconds.") from exc
                    raise OSError("Download timed out after 60 minutes.") from exc
        # A connection can close early without raising.
        if total and got < total:
            raise OSError(
                f"Download incomplete: received {got} of {total} bytes")
        if validate_cb is not None:
            validate_cb(part)
        os.replace(part, dest)
    except BaseException:
        try:
            part.unlink()
        except OSError:
            pass
        raise


def verify_release_asset(release: Release, asset_name: str, archive: Path,
                         timeout: int = 15) -> tuple[bool, str]:
    url = release.assets.get(asset_name + ".sha256")
    if not url:
        return False, "no checksum published for this release"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT})
        deadline = time.monotonic() + timeout
        with open_response(req, timeout, deadline) as resp:
            done = threading.Event()
            body, errors = [], []

            def read():
                try:
                    body.append(resp.read(4097))
                except Exception as exc:
                    errors.append(exc)
                finally:
                    done.set()

            threading.Thread(target=read, daemon=True).start()
            if not done.wait(max(0, deadline - time.monotonic())):
                _unblock_reader(resp)
                raise TimeoutError("checksum download timed out")
            if errors:
                raise errors[0]
            if len(body[0]) > 4096:
                raise ValueError("checksum response is too large")
            text = body[0].decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        return False, f"could not fetch the published checksum: {exc}"
    m = re.search(r"\b[0-9a-fA-F]{64}\b", text)
    if not m:
        return False, "the published checksum file is unreadable"
    expected = m.group(0).lower()
    h = hashlib.sha256()
    with archive.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    if h.hexdigest() != expected:
        return False, "SHA-256 checksum mismatch (corrupted or tampered download)"
    return True, "verified"



def _git_env() -> dict[str, str]:
    # Do not open a password dialog from a background update check.
    return {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "",
            "SSH_ASKPASS": "", "GCM_INTERACTIVE": "Never"}


def git_covers_upstream(repo_dir: Path | None = None, timeout: int = 10) -> bool:
    """Return False when ancestry cannot be confirmed so callers compare versions."""
    repo = str(repo_dir or source_dir())

    def _git(*args: str) -> "subprocess.CompletedProcess | None":
        try:
            r = subprocess.run(
                ["git", "-C", repo, *args],
                capture_output=True, text=True, timeout=timeout,
                encoding="utf-8", errors="replace",
                env=_git_env(),
            )
        except Exception:  # noqa: BLE001
            return None
        return r if r.returncode == 0 else None

    up = _git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if up is None:
        return False
    remote, _, branch = up.stdout.strip().partition("/")
    if not remote or not branch:
        return False
    tip = _git("ls-remote", remote, f"refs/heads/{branch}")
    if tip is None or not tip.stdout.split():
        return False
    sha = tip.stdout.split()[0]
    return _git("merge-base", "--is-ancestor", sha, "HEAD") is not None


def _externally_managed_python() -> bool:
    if sys.prefix != sys.base_prefix:
        return False
    stdlib = sysconfig.get_path("stdlib")
    return bool(stdlib and (Path(stdlib) / "EXTERNALLY-MANAGED").is_file())


def _system_requirement_issue(req: Path) -> str | None:
    try:
        from packaging.version import InvalidVersion, Version
    except ImportError:
        return "The packaging module is required to check system Python dependencies."
    for raw in req.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        match = re.fullmatch(
            r"([A-Za-z0-9][A-Za-z0-9._-]*)==([A-Za-z0-9][A-Za-z0-9.!+_-]*)", line)
        if match is None:
            return f"Could not check requirement {line!r} with the system Python."
        name, required = match.groups()
        normalized = re.sub(r"[-_.]+", "-", name).lower()
        if normalized == "pyqt6-webengine":
            continue
        try:
            if normalized == "pyqt6-qt6":
                from PyQt6.QtCore import qVersion

                installed = qVersion()
            elif normalized == "pyqt6-webengine-qt6":
                try:
                    from PyQt6.QtWebEngineCore import qWebEngineVersion
                except ImportError:
                    continue
                installed = qWebEngineVersion()
            else:
                installed = metadata.version(name)
        except (metadata.PackageNotFoundError, ImportError):
            return f"{name} {required} is not installed in the system Python."
        try:
            if Version(installed) < Version(required):
                return f"{name} {installed} is older than the required {required}."
        except InvalidVersion:
            return f"Could not compare {name} versions {installed!r} and {required!r}."
    return None


def _install_requirements(repo_dir: Path) -> tuple[bool, str] | None:
    """Retry dependency setup after prior pulls. Return success and detail, or None without requirements."""
    req = repo_dir / "requirements.txt"
    if not req.is_file():
        return None
    if _externally_managed_python():
        try:
            issue = _system_requirement_issue(req)
        except (OSError, UnicodeError) as exc:
            return False, str(exc)
        return (False, issue) if issue else (True, "")
    try:
        from install import run_setup_command, setup_lock

        with setup_lock():
            r = run_setup_command(
                [sys.executable, "-m", "pip", "install",
                 "--disable-pip-version-check", "-r", str(req)],
                timeout=600, capture_output=True,
            )
    except subprocess.CalledProcessError as exc:
        r = exc
    except Exception as exc:  # noqa: BLE001
        return False, str(exc)
    if r.returncode == 0:
        return True, ""
    return False, (r.stderr.strip() or r.stdout.strip() or "unknown error")


def _git_pull(repo_dir: Path) -> subprocess.CompletedProcess:
    """Use English output so conflict parsing is stable."""
    return subprocess.run(
        ["git", "-C", str(repo_dir), "pull", "--ff-only", "--tags"],
        capture_output=True, text=True, timeout=180,
        encoding="utf-8", errors="replace",
        env={**_git_env(), "LC_ALL": "C"},
    )


def _stale_cactbot_conflicts(detail: str) -> list[str]:
    """Find untracked cactbot downloads blocking a pull, excluding unrelated conflicts."""
    lines = detail.splitlines()
    start = next((i for i, ln in enumerate(lines)
                  if "untracked working tree files would be overwritten by merge"
                  in ln), None)
    if start is None:
        return []
    paths = []
    for ln in lines[start + 1:]:
        stripped = ln.strip()
        if re.fullmatch(r"timelines/[a-z0-9][a-z0-9_-]*\.cactbot\.txt", stripped):
            paths.append(stripped)
        elif not stripped or stripped.startswith(("Please ", "hint:", "Aborting")):
            break
        else:
            return []
    return paths


def _restore_untracked(repo_dir: Path, backup: Path, moved: list[str]) -> None:
    """Keep any file that cannot be restored in its backup directory."""
    for rel in reversed(moved):
        dst = repo_dir / rel
        try:
            # A relative symlink can be dangling while it is in the backup.
            if dst.exists() or dst.is_symlink():
                continue
            dst.parent.mkdir(parents=True, exist_ok=True)
            os.replace(backup / rel, dst)
        except OSError:
            continue
    for directory in (backup / "timelines", backup):
        try:
            directory.rmdir()
        except OSError:
            pass


def _preserve_untracked(repo_dir: Path, rel_paths: list[str]) -> Path:
    """Move conflicting downloads aside without discarding local edits."""
    backup_root = repo_dir / ".nyaa-timeline-backups"
    backup_root.mkdir(exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="update-", dir=backup_root))
    moved: list[str] = []
    try:
        for rel in rel_paths:
            saved = backup / rel
            saved.parent.mkdir(parents=True, exist_ok=True)
            os.replace(repo_dir / rel, saved)
            moved.append(rel)
    except BaseException:
        _restore_untracked(repo_dir, backup, moved)
        raise
    return backup


def apply_git(repo_dir: Path | None = None) -> tuple[bool, str]:
    repo_dir = repo_dir or source_dir()
    try:
        with _update_lock(repo_dir):
            return _apply_git(repo_dir)
    except OSError as exc:
        return False, f"Could not lock the checkout. Another update may be running: {exc}"


def _recover_git_rewrite(repo_dir: Path, detail: str) -> str | None:
    """Follow rewritten upstream history only from a clean published commit."""
    if "Not possible to fast-forward" not in detail:
        return None

    def git(*args):
        result = subprocess.run(
            ["git", "-C", str(repo_dir), *args], capture_output=True, text=True,
            timeout=30, encoding="utf-8", errors="replace",
            env={**_git_env(), "LC_ALL": "C"})
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "git command failed")
        return result.stdout.strip()

    try:
        if git("symbolic-ref", "--quiet", "HEAD") != "refs/heads/main":
            return None
        if git("status", "--porcelain", "--untracked-files=no"):
            return None
        upstream = git("rev-parse", "--symbolic-full-name", "@{upstream}")
        if not upstream.startswith("refs/remotes/") or not upstream.endswith("/main"):
            return None
        head = git("rev-parse", "HEAD")
        target = git("rev-parse", "@{upstream}")
        entries = git("reflog", "show", "-n", "50", "--format=%H", upstream).splitlines()
        published = set(entries)
        if entries:
            try:
                published.add(git("rev-parse", f"{upstream}@{{{len(entries)}}}"))
            except RuntimeError:
                pass
        if head == target or head not in published:
            return None
        backup = f"refs/nyaa-update-backups/{uuid.uuid4().hex}"
        git("update-ref", backup, head, "")
        saved_timelines = None
        cleared = 0
        moved: list[str] = []
        try:
            # Keep local files if they appeared while fetching.
            try:
                git("reset", "--keep", target)
            except RuntimeError as exc:
                err_text = str(exc)
                if "would be overwritten" not in err_text:
                    raise
                untracked = set(git("ls-files", "--others", "--exclude-standard").splitlines())
                incoming = set(git("ls-tree", "-r", "--name-only", target).splitlines())
                incoming_dirs = {
                    "/".join(parts[:i])
                    for path in incoming
                    for parts in (path.split("/"),)
                    for i in range(1, len(parts))
                }
                colliding = []
                for path in sorted(untracked):
                    parts = path.split("/")
                    ancestors = {"/".join(parts[:i]) for i in range(1, len(parts))}
                    if path in incoming or path in incoming_dirs or (ancestors & incoming):
                        colliding.append(path)
                if (not colliding or not all(
                        re.fullmatch(r"timelines/[a-z0-9][a-z0-9_-]*\.cactbot\.txt", p)
                        for p in colliding)):
                    raise
                saved_timelines = _preserve_untracked(repo_dir, colliding)
                moved = list(colliding)
                cleared = len(colliding)
                git("reset", "--keep", target)
        except Exception:
            if saved_timelines is not None and moved:
                _restore_untracked(repo_dir, saved_timelines, moved)
            try:
                git("update-ref", "-d", backup)
            except (OSError, RuntimeError, subprocess.SubprocessError):
                pass
            raise
        msg = f"Updated after upstream history changed. Previous checkout saved at {backup}."
        if cleared:
            plural = "s" if cleared != 1 else ""
            msg = (f"Saved {cleared} stale cactbot timeline download{plural} "
                   f"that blocked the pull to {saved_timelines}.\n\n" + msg)
        return msg
    except (OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _apply_git(repo_dir: Path) -> tuple[bool, str]:
    """Preserve conflicting old timeline downloads and retry once. Return success and detail."""
    try:
        r = _git_pull(repo_dir)
    except FileNotFoundError:
        return False, "git is not installed or not on PATH."
    except Exception as exc:  # noqa: BLE001
        return False, f"git pull failed: {exc}"
    cleared = 0
    backup = None
    if r.returncode != 0:
        stale = _stale_cactbot_conflicts(r.stderr.strip() or r.stdout.strip())
        if stale:
            try:
                backup = _preserve_untracked(repo_dir, stale)
                cleared = len(stale)
                r = _git_pull(repo_dir)
            except Exception as exc:
                return False, (f"Could not retry git pull: {exc}\n"
                               f"Saved timelines are in {repo_dir / '.nyaa-timeline-backups'}")
        if r.returncode != 0:
            recovered = _recover_git_rewrite(repo_dir, r.stderr.strip() or r.stdout.strip())
            if recovered:
                r = subprocess.CompletedProcess(r.args, 0, recovered, "")
    if r.returncode == 0:
        msg = r.stdout.strip() or "Updated."
        if cleared:
            plural = "s" if cleared != 1 else ""
            msg = (f"Saved {cleared} stale cactbot timeline download{plural} "
                   f"that blocked the pull to {backup}.\n\n" + msg)
        deps = _install_requirements(repo_dir)
        if deps is not None:
            deps_ok, detail = deps
            if not deps_ok:
                managed = _externally_managed_python()
                advice = (
                    "Use your distribution's package manager to satisfy the "
                    "requirements, then choose Install again, or use a virtual "
                    "environment before restarting the program."
                    if managed else
                    "Try Install again, or run `pip install -r requirements.txt` "
                    "yourself before restarting the program."
                )
                action = "checking" if managed else "installing"
                return False, (
                    msg + f"\n\nThe code was updated, but {action} the Python "
                    f"dependencies failed:\n{detail}\n"
                    + advice)
            msg += "\n\nPython dependencies are up to date."
        return True, msg
    detail = (r.stderr.strip() or r.stdout.strip() or "unknown error")
    if backup is not None:
        detail += f"\nSaved timelines are in {backup}"
    return False, (
        f"git pull failed:\n{detail}\n\n"
        "If you have local edits to tracked files, stash or revert them and try "
        "again, or update manually."
    )



def _archive_app_root(extracted_to: Path) -> Path:
    if (extracted_to / "_internal").is_dir():
        return extracted_to
    nested = extracted_to / "NyaaTriggers"
    if (nested / "_internal").is_dir():
        return nested
    for child in sorted(extracted_to.iterdir()):
        if child.is_dir() and (child / "_internal").is_dir():
            return child
    return nested


@contextmanager
def _update_lock(dest_dir: Path):
    """Keep swaps and cleanup from changing the same install at once."""
    with open(dest_dir / _UPDATE_LOCK, "a+b", opener=open_private_file) as lock:
        if not lock.tell():
            lock.write(b"0")
            lock.flush()
        lock.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _safe_extract_tar(tar_path: Path, dest: Path) -> None:
    """Reject escaping paths and links while preserving relative links within the runtime."""
    dest = dest.resolve()
    dest_s = str(dest)

    def _inside(p: Path) -> bool:
        ps = str(p)
        return ps == dest_s or ps.startswith(dest_s + os.sep)

    with tarfile.open(tar_path, "r:gz") as tf:
        for member in tf.getmembers():
            target = (dest / member.name).resolve()
            if not _inside(target):
                raise RuntimeError(f"unsafe path in archive: {member.name}")
            if member.issym():
                # Symlink targets are relative to the link directory.
                link_target = (target.parent / member.linkname).resolve()
                if not _inside(link_target):
                    raise RuntimeError(
                        f"unsafe symlink target in archive: {member.name} -> {member.linkname}")
            elif member.islnk():
                # Hardlink targets are relative to the archive root.
                link_target = (dest / member.linkname).resolve()
                if not _inside(link_target):
                    raise RuntimeError(
                        f"unsafe hardlink target in archive: {member.name} -> {member.linkname}")
        # The data filter rechecks escapes through earlier symlink members.
        tf.extractall(dest, filter="data")


def apply_frozen_linux(tar_path: Path, dest_dir: Path | None = None,
                       exe_name: str | None = None) -> tuple[bool, str]:
    dest_dir = (dest_dir or install_dir()).resolve()
    try:
        with _update_lock(dest_dir):
            if (dest_dir / _LINUX_PENDING).exists():
                return False, "An interrupted update needs recovery. Start NyaaTriggers.sh first."
            return _apply_frozen_linux(tar_path, dest_dir, exe_name)
    except OSError as exc:
        return False, f"Could not lock the install folder. Another update may be running: {exc}"


def _apply_frozen_linux(tar_path: Path, dest_dir: Path,
                        exe_name: str | None) -> tuple[bool, str]:
    """Preserve user data and leave backups for next-launch cleanup. Return success and detail."""
    dest_dir = (dest_dir or install_dir()).resolve()
    exe_name = exe_name or Path(sys.executable).resolve().name
    if Path(exe_name).name != exe_name or exe_name in ("", ".", "..", "_internal") or "\n" in exe_name:
        return False, "Invalid executable filename"
    if not os.access(dest_dir, os.W_OK):
        return False, f"No write permission for the install folder:\n{dest_dir}"

    staging = None
    try:
        staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=str(dest_dir.parent)))
        (staging / _STAGING_OWNER).write_text(str(dest_dir), encoding="utf-8")
        _safe_extract_tar(tar_path, staging)
        new_root = _archive_app_root(staging)
        new_exe = new_root / "NyaaTriggers"
        new_internal = new_root / "_internal"
        if not new_internal.is_dir() or not any(new_internal.iterdir()) or not new_exe.is_file():
            return False, "Downloaded update is missing expected files (exe / _internal)."

        new_launcher = new_root / "NyaaTriggers.sh"
        if not new_launcher.is_file():
            return False, "Downloaded update is missing the recovery launcher."
        with new_launcher.open("rb") as launcher:
            if b"# nyaa-linux-recovery: 1" not in launcher.read(256).splitlines():
                return False, "Downloaded update has an incompatible recovery launcher."

        os.chmod(new_exe, 0o755)
        launcher_dst = dest_dir / "NyaaTriggers.sh"
        tmp = dest_dir / f"NyaaTriggers.sh.{os.getpid()}.{threading.get_ident()}.part"
        try:
            shutil.copy2(new_launcher, tmp)
            os.chmod(tmp, 0o755)
            os.replace(tmp, launcher_dst)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
        internal_dst = dest_dir / "_internal"
        exe_dst = dest_dir / exe_name
        generation = uuid.uuid4().int
        internal_backup = dest_dir / f"_internal.{generation}{_BACKUP_SUFFIX}"
        exe_backup = dest_dir / f"{exe_name}.{generation}{_BACKUP_SUFFIX}"
        internal_swapped = False
        exe_swapped = False
        pending = dest_dir / _LINUX_PENDING
        pending_tmp = pending.with_name(f"{pending.name}.{generation}.tmp")
        try:
            if exe_dst.exists():
                shutil.copy2(exe_dst, exe_backup)
            with pending_tmp.open("w", encoding="utf-8") as record:
                record.write(f"{generation}\n{exe_name}\n")
                record.flush()
                os.fsync(record.fileno())
            os.replace(pending_tmp, pending)
            # Adjacent renames preserve runtime files still open in this process.
            if internal_dst.exists():
                os.replace(internal_dst, internal_backup)
                internal_swapped = True
            # Cross-filesystem copies could leave a partial runtime.
            os.replace(str(new_internal), str(internal_dst))

            # Atomic replacement keeps the executable present throughout the swap.
            os.replace(str(new_exe), str(exe_dst))
            exe_swapped = True
            pending.unlink()
        except Exception:
            if internal_swapped and internal_backup.exists():
                restore_backup, restore_target = internal_backup, "_internal"
                try:
                    _force_remove(internal_dst)
                    os.replace(internal_backup, internal_dst)
                    if exe_swapped and exe_backup.exists():
                        restore_backup, restore_target = exe_backup, exe_name
                        os.replace(exe_backup, exe_dst)
                    pending.unlink(missing_ok=True)
                except Exception as exc:
                    _log_update(dest_dir, f"Linux rollback failed: {exc}")
                    if restore_backup.exists():
                        _drop_recover_note(dest_dir, restore_backup, restore_target)
            elif not internal_swapped:
                pending.unlink(missing_ok=True)
            raise
        finally:
            try:
                pending_tmp.unlink(missing_ok=True)
            except OSError:
                pass
        return True, "Update installed."
    except Exception as exc:  # noqa: BLE001
        return False, f"Could not install the update: {exc}"
    finally:
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)


# Windows locks the executable and DLLs until the installed process exits.

_CREATE_NO_WINDOW = 0x08000000
_DETACHED_PROCESS = 0x00000008


def _safe_extract_zip(zip_path: Path, dest: Path) -> None:
    dest = dest.resolve()
    with zipfile.ZipFile(zip_path) as zf:
        for name in zf.namelist():
            target = (dest / name).resolve()
            if not str(target).startswith(str(dest) + os.sep) and target != dest:
                raise RuntimeError(f"unsafe path in archive: {name}")
        zf.extractall(dest)


def _dir_writable(d: Path) -> bool:
    """Test access with a file because Windows os.access does not check ACLs."""
    try:
        with tempfile.NamedTemporaryFile(dir=str(d), prefix=".nyaa-wtest-"):
            pass
        return True
    except OSError:
        return False


@dataclass(frozen=True)
class _WindowsHandoff:
    process: subprocess.Popen
    staging: Path
    dest_dir: Path


_windows_handoff: _WindowsHandoff | None = None
_windows_handoff_lock = threading.Lock()


def apply_frozen_windows(zip_path: Path, dest_dir: Path | None = None,
                         exe_name: str | None = None, version: str = "") -> tuple[bool, str]:
    """Stage a Windows update. The caller must quit or cancel the helper."""
    global _windows_handoff
    if not _windows_handoff_lock.acquire(blocking=False):
        return False, "A Windows update is already in progress."
    try:
        if _windows_handoff is not None:
            if _windows_handoff.process.poll() is None:
                return False, "A Windows update helper is still waiting. Keep NyaaTriggers open and try again."
            _remove_cancelled_windows_staging(_windows_handoff)
            _windows_handoff = None
        return _stage_windows_update(zip_path, dest_dir, exe_name, version)
    finally:
        _windows_handoff_lock.release()


def _stage_windows_update(zip_path: Path, dest_dir: Path | None,
                          exe_name: str | None, version: str) -> tuple[bool, str]:
    global _windows_handoff
    dest_dir = (dest_dir or install_dir()).resolve()
    if (dest_dir / _WINDOWS_PENDING).exists():
        cleanup_old_backups(dest_dir)
    if (dest_dir / _WINDOWS_PENDING).exists():
        return False, f"Finish the pending repair with {_WINDOWS_REPAIR} before updating again."
    exe_name = exe_name or Path(sys.executable).resolve().name
    if not _valid_windows_exe_name(exe_name):
        return False, "Invalid executable filename"
    if not _dir_writable(dest_dir):
        return False, f"No write permission for the install folder:\n{dest_dir}"

    staging = None
    try:
        with zipfile.ZipFile(zip_path) as zf:
            unpacked = sum(i.file_size for i in zf.infolist())
        need = unpacked * 3 + (64 << 20)
        for volume in (dest_dir, dest_dir.parent):
            free = shutil.disk_usage(volume).free
            if free < need:
                return False, (f"Not enough free space on the install drive to update: "
                               f"need ~{need >> 20} MB, have {free >> 20} MB free.")

        staging = Path(tempfile.mkdtemp(prefix=_STAGING_PREFIX, dir=str(dest_dir.parent)))
        (staging / _STAGING_OWNER).write_text(str(dest_dir), encoding="utf-8")
        _safe_extract_zip(zip_path, staging)
        new_root = _archive_app_root(staging)
        new_exe = new_root / "NyaaTriggers.exe"
        if not (new_root / "_internal").is_dir() or not new_exe.exists():
            shutil.rmtree(staging, ignore_errors=True)
            return False, "Downloaded update is missing expected files (exe / _internal)."
        staged_version = version if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", version) else "unknown"
        (new_root / _STAGED_VERSION_NAME).write_text(staged_version, encoding="utf-8")
        if exe_name != new_exe.name:
            renamed = new_root / exe_name
            os.replace(new_exe, renamed)
            new_exe = renamed
        # DETACHED_PROCESS cannot be combined with CREATE_NO_WINDOW.
        cmd = [str(new_exe), "--apply-update",
               "--dest", str(dest_dir),
               "--staging", str(new_root),
               "--pid", str(os.getpid()),
               "--exe-name", exe_name]
        proc = subprocess.Popen(
            cmd, cwd=str(new_root), close_fds=True,
            creationflags=_DETACHED_PROCESS,
        )
        for _ in range(20):
            time.sleep(0.2)
            rc = proc.poll()
            if rc is not None:
                shutil.rmtree(staging, ignore_errors=True)
                if rc == 0:
                    # A normal updater exit means it logged why it refused handoff.
                    return False, (f"Update refused. See {_UPDATE_LOG_NAME} in the "
                                   "program folder. Download the update manually.")
                return False, ("The staged updater was blocked from starting "
                               "(antivirus may have quarantined it). Please use the "
                               "manual download.")
        _windows_handoff = _WindowsHandoff(proc, staging, dest_dir)
        return True, "__windows_handoff__"
    except Exception as exc:  # noqa: BLE001
        if staging is not None:
            shutil.rmtree(staging, ignore_errors=True)
        return False, f"Could not stage the update: {exc}"


def windows_handoff_exited() -> bool:
    """Return True if a tracked Windows update helper already exited."""
    with _windows_handoff_lock:
        return _windows_handoff is not None and _windows_handoff.process.poll() is not None


def cancel_windows_handoff() -> bool:
    """Confirm helper exit before abandoning a handoff with pending saves."""
    global _windows_handoff
    if not _windows_handoff_lock.acquire(blocking=False):
        return False
    try:
        handoff = _windows_handoff
        if handoff is None:
            return True
        proc = handoff.process
        try:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    # Windows raises PermissionError when the process exits mid call.
                    pass
            proc.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            return False
        _windows_handoff = None
        _remove_cancelled_windows_staging(handoff)
        return True
    finally:
        _windows_handoff_lock.release()


def _remove_cancelled_windows_staging(handoff: _WindowsHandoff) -> None:
    staging, dest_dir = handoff.staging, handoff.dest_dir
    try:
        with _update_lock(dest_dir):
            # A repair command or partial journal can outlive its helper.
            repair_files = (_WINDOWS_PENDING, _WINDOWS_PENDING + ".part", _WINDOWS_REPAIR,
                            *_WINDOWS_VERIFICATION_MARKERS, _WINDOWS_BOOT_WITNESS)
            if ((staging / _REPAIR_OWNER).exists()
                    or any((dest_dir / name).exists() for name in repair_files)):
                return
            owner_text, _mtime = _read_staging_owner(staging / _STAGING_OWNER)
            if not staging.is_symlink() and owner_text == str(dest_dir):
                shutil.rmtree(staging)
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as exc:
        _log_update(dest_dir, f"could not clean up cancelled Windows update staging: {exc}")


def _wait_for_pid_exit(pid: int, timeout: float = 90.0) -> bool:
    """Use a Windows handle or tasklist to confirm exit. Return False on timeout."""
    if pid <= 0:
        return True
    deadline = time.monotonic() + timeout
    k32 = None
    _SYNCHRONIZE = 0x00100000
    _WAIT_OBJECT_0 = 0x00000000
    # The wait handle tracks the original process even if its PID is reused.
    try:
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.WaitForSingleObject.restype = wintypes.DWORD
        k32.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
        k32.CloseHandle.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = k32.OpenProcess(_SYNCHRONIZE, False, pid)
        if handle:
            try:
                remaining = max(0, int((deadline - time.monotonic()) * 1000))
                res = k32.WaitForSingleObject(handle, remaining)
            finally:
                k32.CloseHandle(handle)
            if res == _WAIT_OBJECT_0:
                time.sleep(1.5)   # grace for handle and lock release
                return True
            return False
        if ctypes.get_last_error() == 87:  # ERROR_INVALID_PARAMETER: process already exited
            time.sleep(1.5)
            return True
        # An access error does not prove exit. Confirm through tasklist and OpenProcess retries.
    except Exception:  # noqa: BLE001
        k32 = None
    info_prefixes = tuple(p.casefold() for p in (
        "INFO:", "INFO :", "INFORMATION:", "INFORMACIÓN:", "INFORMAÇÕES:",
        "INFORMAZIONI:", "INFORMACJA:", "INFORMACE:", "INFORMÁCIE:",
        "INFORMAȚII:", "INFORMASJON:", "ИНФОРМАЦИЯ:", "ІНФОРМАЦІЯ:",
        "BILGI:", "BİLGİ:", "TIEDOT:", "TÁJÉKOZTATÁS:", "ΠΛΗΡΟΦΟΡΙΕΣ:",
        "THÔNG TIN:", "ข้อมูล:",
        "情報:", "情報：", "信息:", "信息：", "資訊:", "資訊：", "정보:", "정보：",
    ))
    tasklist_enc = "oem" if os.name == "nt" else "utf-8"
    while time.monotonic() < deadline:
        if k32 is not None:
            try:
                handle = k32.OpenProcess(_SYNCHRONIZE, False, pid)
                if handle:
                    try:
                        remaining = max(0, int((deadline - time.monotonic()) * 1000))
                        res = k32.WaitForSingleObject(handle, remaining)
                    finally:
                        k32.CloseHandle(handle)
                    if res == _WAIT_OBJECT_0:
                        time.sleep(1.5)
                        return True
                    return False
                if ctypes.get_last_error() == 87:
                    time.sleep(1.5)
                    return True
            except Exception:  # noqa: BLE001
                pass
        try:
            r = subprocess.run(
                ["tasklist", "/FI", f"PID eq {pid}", "/FO", "CSV", "/NH"],
                capture_output=True, text=True, encoding=tasklist_enc,
                errors="replace", timeout=10,
                creationflags=_CREATE_NO_WINDOW,
            )
        except Exception:  # noqa: BLE001
            time.sleep(3.0)
            continue
        out = (r.stdout or "").lstrip()
        # Localized tasklist INFO lines report no matching process.
        if r.returncode == 0 and (not out or out.casefold().startswith(info_prefixes)):
            time.sleep(1.5)
            return True
        time.sleep(0.5)
    return False


def _retry_locked(fn, attempts: int = 30, delay: float = 0.5):
    for i in range(attempts):
        try:
            return fn()
        except PermissionError:
            if i == attempts - 1:
                raise
            time.sleep(delay)


def _copy_windows_runtime(src: Path, dst: Path) -> None:
    # copytree aggregates per-file errors, so retry file locks before aggregation.
    def copy_file(source, target):
        return _retry_locked(lambda: shutil.copy2(source, target))

    _retry_locked(lambda: shutil.copytree(src, dst, dirs_exist_ok=True, copy_function=copy_file))


def _runtime_looks_intact(internal: Path) -> bool:
    try:
        return internal.is_dir() and any(internal.iterdir())
    except OSError:
        return False


def _install_looks_intact(dest_dir: Path, exe_dst: Path) -> bool:
    try:
        return exe_dst.is_file() and _runtime_looks_intact(dest_dir / "_internal")
    except OSError:
        return False


def _relaunch_installed(exe_dst: Path, dest_dir: Path):
    try:
        if exe_dst.exists():
            return subprocess.Popen([str(exe_dst)], cwd=str(dest_dir), close_fds=True,
                                    creationflags=_DETACHED_PROCESS)
    except Exception:  # noqa: BLE001
        pass
    return None


def _relaunch_and_verify(exe_dst: Path, dest_dir: Path, grace: float = 25.0,
                         *, before_launch: Callable[[], None] | None = None) -> bool:
    """Accept a matching boot marker or a process still running at the deadline.
    Never kill a process still starting."""
    marker = Path(dest_dir) / _BOOT_OK_MARKER
    try:
        _retry_locked(lambda: marker.unlink(missing_ok=True), attempts=3, delay=0.2)
    except OSError:
        return False
    if before_launch is not None:
        before_launch()
    proc = _relaunch_installed(exe_dst, dest_dir)
    if proc is None:
        return False

    def confirmed():
        try:
            with marker.open("rb") as boot:
                token = boot.read(65)
            return len(token) <= 64 and token.strip() == str(proc.pid).encode("ascii")
        except OSError:
            return False

    deadline = time.monotonic() + grace
    while True:
        if confirmed():
            return True
        if proc.poll() is not None:     # Allow time for the marker after process exit.
            time.sleep(0.3)
            return confirmed()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(0.25, remaining))
    _log_update(dest_dir, "new build is still running without a boot marker")
    return True


def _windows_recovery_note(data: dict) -> str:
    return ("The Windows update is pending. If NyaaTriggers cannot start, close it\n"
            "and run Recover NyaaTriggers.cmd in this folder. It uses the retained\n"
            "staged runtime to restore the previous executable and runtime together.\n"
            "Run it again if repair is interrupted. Keep staging and both backups:\n"
            f"    {data['exe_backup']}\n    {data['internal_backup']}\n"
            f"Previous executable:\n    {data['exe']}\n"
            "Do not delete this note or the recovery files until repair succeeds.\n")


def _write_recovery_file(path: Path, text: str) -> None:
    with path.open("w", encoding="utf-8") as output:
        output.write(text)
        output.flush()
        os.fsync(output.fileno())


def _write_windows_recovery(dest_dir: Path, staging: Path,
                            exe_dst: Path, exe_bak: Path, internal_bak: Path) -> None:
    """Publish repair instructions before moving the only installed runtime."""
    data = {"exe": exe_dst.name, "exe_backup": exe_bak.name,
            "internal_backup": internal_bak.name}
    helper = str(staging / exe_dst.name)
    arg_line = subprocess.list2cmdline(["--repair-update", "--dest", str(dest_dir)])
    script = (
        "try { $psi = New-Object System.Diagnostics.ProcessStartInfo -ErrorAction Stop; "
        f"$psi.FileName = @'\n{helper}\n'@\n"
        f"$psi.Arguments = @'\n{arg_line}\n'@\n"
        "try { "
        '$process = Get-CimInstance Win32_Process -Filter "ProcessId = $PID" -ErrorAction Stop; '
        "$parent = Get-Process -Id $process.ParentProcessId -ErrorAction Stop; "
        "if ($parent.ProcessName -eq 'cmd') { "
        "$created = $parent.StartTime.ToFileTimeUtc(); "
        '$psi.Arguments += " --caller-pid $($parent.Id) --caller-created $created" '
        "} } catch { }; "
        "$psi.UseShellExecute = $false; "
        "$p = [System.Diagnostics.Process]::Start($psi); "
        "$p.WaitForExit(); "
        "if ($p.ExitCode -lt 0) { exit 1 }; "
        "exit $p.ExitCode "
        "} catch { Write-Error $_; exit 1 }"
    )
    encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
    command = ('@echo off\n(\n'
               f'powershell.exe -NoProfile -NonInteractive -EncodedCommand {encoded}\n'
               'if errorlevel 1 (\n'
               '    echo Repair did not finish. Check RECOVER.txt and nyaatriggers-update.log.\n'
               '    pause\n'
               '    exit /b 1\n'
               ')\n'
               'echo Recovery finished.\n'
               'pause\n'
               'exit /b 0\n)\n')
    for name, text in (("RECOVER.txt.part", _windows_recovery_note(data)),
                       (_WINDOWS_PENDING + ".part", json.dumps(data)),
                       (_WINDOWS_REPAIR, command)):
        _retry_locked(lambda n=name, t=text: _write_recovery_file(dest_dir / n, t))
    if not (dest_dir / "RECOVER.txt").exists():
        _retry_locked(lambda: os.replace(dest_dir / "RECOVER.txt.part", dest_dir / "RECOVER.txt"))
    _retry_locked(lambda: os.replace(dest_dir / (_WINDOWS_PENDING + ".part"), dest_dir / _WINDOWS_PENDING))


def _discard_inactive_windows_recovery(dest_dir: Path, data: dict | None = None) -> None:
    if (dest_dir / _WINDOWS_PENDING).exists():
        return
    if data is None and any((dest_dir / name).exists() for name in _WINDOWS_VERIFICATION_MARKERS):
        return
    journal_part = dest_dir / (_WINDOWS_PENDING + ".part")
    witness = None
    witness_active = False
    if data is None:
        data = _read_windows_recovery_marker(dest_dir, journal_part.name)
        if data is not None and not _install_looks_intact(dest_dir, dest_dir / data["exe"]):
            return
        witness = _read_windows_recovery_marker(dest_dir, _WINDOWS_BOOT_WITNESS)
        if (dest_dir / _WINDOWS_BOOT_WITNESS).exists():
            if witness is None or not _install_looks_intact(dest_dir, dest_dir / witness["exe"]):
                return
            witness_active = True
    notes = [record for record in (data, witness) if record is not None]
    if notes:
        note = dest_dir / "RECOVER.txt"
        expected_notes = [_windows_recovery_note(record) for record in notes]
        max_len = max(len(text) for text in expected_notes)
        try:
            with note.open(encoding="utf-8", errors="replace") as stream:
                authored = stream.read(max_len + 1) in expected_notes
        except FileNotFoundError:
            authored = False
        if authored:
            note.unlink(missing_ok=True)
    caller_path = dest_dir / _WINDOWS_REPAIR_CALLER
    caller = _read_windows_recovery_marker(dest_dir, caller_path.name)
    artifacts = ["RECOVER.txt.part", journal_part.name]
    if witness_active:
        artifacts.append(_WINDOWS_BOOT_WITNESS)
    if caller is None or not _windows_caller_alive(caller.get("caller_pid"), caller.get("caller_created")):
        artifacts[:0] = [_WINDOWS_REPAIR, caller_path.name]
    for name in artifacts:
        path = dest_dir / name
        if path.exists():
            path.unlink(missing_ok=True)


def _windows_recovery_data(dest_dir: Path, name: str = _WINDOWS_PENDING) -> dict:
    data = json.loads((dest_dir / name).read_text(encoding="utf-8"))
    if not _valid_windows_exe_name(data["exe"]):
        raise ValueError("Invalid recovery executable")
    for key, prefix in (("exe_backup", data["exe"] + "."),
                        ("internal_backup", "_internal.")):
        name = data[key]
        if (not isinstance(name, str) or Path(name).name != name
                or PureWindowsPath(name).name != name or not name.startswith(prefix)
                or not name.endswith(_BACKUP_SUFFIX)):
            raise ValueError("Invalid recovery backup")
    return data


def _read_windows_recovery_marker(dest_dir: Path, name: str) -> dict | None:
    try:
        return _windows_recovery_data(dest_dir, name)
    except (FileNotFoundError, ValueError, KeyError, TypeError):
        return None


def _windows_caller_alive(pid: int | None, created: int | None) -> bool:
    if (os.name != "nt" or type(pid) is not int or type(created) is not int
            or not 0 < pid <= 0xffffffff or not 0 < created <= 0xffffffffffffffff):
        return False

    import ctypes
    from ctypes import wintypes

    api = ctypes.WinDLL("kernel32", use_last_error=True)
    api.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    api.OpenProcess.restype = wintypes.HANDLE
    api.GetProcessTimes.argtypes = (wintypes.HANDLE, *((ctypes.POINTER(wintypes.FILETIME),) * 4))
    api.GetProcessTimes.restype = wintypes.BOOL
    api.WaitForSingleObject.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    api.WaitForSingleObject.restype = wintypes.DWORD
    api.CloseHandle.argtypes = (wintypes.HANDLE,)
    api.CloseHandle.restype = wintypes.BOOL
    query_limited_information = 0x1000
    synchronize = 0x100000
    handle = api.OpenProcess(query_limited_information | synchronize, False, pid)
    if not handle:
        # Access errors cannot confirm that the interpreter has exited.
        return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER
    try:
        start, end, kernel, user = (wintypes.FILETIME() for _ in range(4))
        if api.GetProcessTimes(handle, ctypes.byref(start), ctypes.byref(end),
                               ctypes.byref(kernel), ctypes.byref(user)):
            filetime = (start.dwHighDateTime << 32) | start.dwLowDateTime
            if filetime != created:
                return False
        return api.WaitForSingleObject(handle, 0) != 0  # WAIT_OBJECT_0
    finally:
        api.CloseHandle(handle)


def _release_windows_staging(dest_dir: Path, staging_root: Path) -> None:
    staging = _update_staging_dir(dest_dir, staging_root)
    if staging is not None and (staging / _REPAIR_OWNER).exists():
        try:
            _retry_locked(lambda: os.replace(staging / _REPAIR_OWNER, staging / _STAGING_OWNER))
        except OSError:
            pass  # Current builds can sweep either owner file.


def _retire_verified_windows_recovery(dest_dir: Path) -> bool:
    pending = dest_dir / _WINDOWS_PENDING
    journal = _windows_recovery_data(dest_dir) if pending.exists() else None
    for marker in _WINDOWS_VERIFICATION_MARKERS:
        data = _read_windows_recovery_marker(dest_dir, marker)
        if data is not None and (journal is None or journal == data):
            break
    else:
        marker = _WINDOWS_BOOT_WITNESS
        data = _read_windows_recovery_marker(dest_dir, marker)
        if journal is None or journal != data:
            return False
    if not _install_looks_intact(dest_dir, dest_dir / data["exe"]):
        return False
    if marker == _WINDOWS_BOOT_WITNESS:
        # Keep a recovery record if retirement is interrupted again.
        _retry_locked(lambda: os.replace(pending, dest_dir / _WINDOWS_VERIFIED))
    elif journal is not None:
        pending_part = dest_dir / (_WINDOWS_PENDING + ".part")
        try:
            _retry_locked(lambda: os.replace(pending, pending_part))
        except OSError:
            _retry_locked(lambda: pending.unlink(missing_ok=True))
    if not _install_looks_intact(dest_dir, dest_dir / data["exe"]):
        return False
    _discard_inactive_windows_recovery(dest_dir, data)
    if (dest_dir / _LINUX_PENDING).exists():
        return True
    backups = (data["exe_backup"], data["internal_backup"])
    try:
        note = (dest_dir / "RECOVER.txt").read_text(encoding="utf-8", errors="replace").casefold()
    except FileNotFoundError:
        note = ""
    if not any(name.casefold() in note for name in backups):
        for name in backups:
            _force_remove(dest_dir / name)
        if any((dest_dir / name).exists() for name in backups):
            return True
    for name in (_WINDOWS_BOOT_WITNESS, *reversed(_WINDOWS_VERIFICATION_MARKERS)):
        (dest_dir / name).unlink(missing_ok=True)
    return True


def _clear_windows_recovery(dest_dir: Path, staging_root: Path) -> None:
    # Persist the verified generation before touching the live journal.
    verified = dest_dir / _WINDOWS_VERIFIED
    part = dest_dir / (_WINDOWS_VERIFIED + ".part")
    data = _windows_recovery_data(dest_dir)
    serialized = json.dumps(data)
    try:
        _retry_locked(lambda: _write_recovery_file(dest_dir / _WINDOWS_BOOT_WITNESS, serialized))
    except OSError as exc:
        _log_update(dest_dir, f"could not record Windows boot witness: {exc}")
    if not _install_looks_intact(dest_dir, dest_dir / data["exe"]):
        return
    try:
        _retry_locked(lambda: _write_recovery_file(part, serialized))
    except OSError:
        # The live journal already contains the complete generation record.
        _retry_locked(lambda: os.replace(dest_dir / _WINDOWS_PENDING, verified))
    else:
        try:
            _retry_locked(lambda: os.replace(part, verified))
        except OSError:
            # A complete matching part also proves this generation booted.
            pass
    try:
        _retire_verified_windows_recovery(dest_dir)
    except OSError as exc:
        if (dest_dir / _WINDOWS_PENDING).exists():
            raise
        _log_update(dest_dir, f"verified startup; recovery cleanup will retry: {exc}")
    finally:
        if (not (dest_dir / _WINDOWS_PENDING).exists()
                and _install_looks_intact(dest_dir, dest_dir / data["exe"])):
            _release_windows_staging(dest_dir, staging_root)


def _restore_windows_pair(dest_dir: Path, data: dict | None = None) -> bool:
    if data is None:
        data = _windows_recovery_data(dest_dir)
    attempt = uuid.uuid4().hex
    prepared = []
    moved = []
    try:
        for target, backup in ((data["exe"], data["exe_backup"]),
                               ("_internal", data["internal_backup"])):
            dst, bak = dest_dir / target, dest_dir / backup
            copy = dest_dir / f"{backup}.{attempt}.restore{_BACKUP_SUFFIX}"
            displaced = dest_dir / f"{backup}.{attempt}.displaced{_BACKUP_SUFFIX}"
            if target == "_internal":
                # Publication can precede the first runtime move.
                if not bak.exists() and _runtime_looks_intact(dst):
                    continue
                valid = _runtime_looks_intact(bak)
            else:
                valid = bak.is_file()
            if not valid:
                raise OSError(f"Missing or incomplete recovery backup: {backup}")
            prepared.append((dst, copy, displaced))
            if target == "_internal":
                _copy_windows_runtime(bak, copy)
            else:
                _retry_locked(partial(shutil.copy2, bak, copy))

        for dst, copy, displaced in prepared:
            if dst.exists():
                _retry_locked(partial(os.replace, dst, displaced))
            else:
                displaced = None
            moved.append((dst, copy, displaced))
            _retry_locked(partial(os.replace, copy, dst))
    except OSError as exc:
        _log_update(dest_dir, f"rollback failed to restore the install: {exc}; see RECOVER.txt")
        for dst, copy, displaced in reversed(moved):
            try:
                if dst.exists():
                    _retry_locked(partial(os.replace, dst, copy))
                if displaced is not None:
                    _retry_locked(partial(os.replace, displaced, dst))
            except OSError as restore_exc:
                _log_update(dest_dir, f"could not reinstate {dst.name}: {restore_exc}; see RECOVER.txt")
        return False
    else:
        for _, _, displaced in moved:
            if displaced is not None:
                _force_remove(displaced)
        return True
    finally:
        for _, copy, _ in prepared:
            _force_remove(copy)


def _windows_binary_occupied(exe_path: Path) -> bool:
    if os.name != "nt":
        return False

    def probe() -> None:
        with exe_path.open("r+b"):
            pass
    try:
        _retry_locked(probe, attempts=6, delay=0.25)
    except FileNotFoundError:
        pass  # An interrupted restore may have moved the executable aside.
    except OSError:
        return True
    return False


def repair_windows_update(dest_dir: Path, *, caller_pid: int | None = None,
                          caller_created: int | None = None) -> bool:
    """Run from the retained staged helper, independent of installed _internal."""
    from nyaatriggers.instance_lock import InstanceLock

    dest_dir = dest_dir.resolve()
    try:
        with _update_lock(dest_dir):
            pending = dest_dir / _WINDOWS_PENDING
            markers = (*_WINDOWS_VERIFICATION_MARKERS, _WINDOWS_BOOT_WITNESS)
            source = _WINDOWS_PENDING if pending.exists() else None
            data = _windows_recovery_data(dest_dir) if source else None
            if source is None:
                for name in markers:
                    record = _read_windows_recovery_marker(dest_dir, name)
                    if record is not None:
                        source, data = name, record
                        break
            if _windows_caller_alive(caller_pid, caller_created):
                caller_data = data or _read_windows_recovery_marker(dest_dir, _WINDOWS_REPAIR_CALLER)
                if caller_data is not None:
                    caller_data = dict(caller_data, caller_pid=caller_pid, caller_created=caller_created)
                    _write_recovery_file(dest_dir / _WINDOWS_REPAIR_CALLER, json.dumps(caller_data))
            if _retire_verified_windows_recovery(dest_dir):
                _release_windows_staging(dest_dir, install_dir())
                return True
            if data is None and any((dest_dir / name).exists() for name in markers):
                return False
            if data is None or (source == _WINDOWS_BOOT_WITNESS
                                and _install_looks_intact(dest_dir, dest_dir / data["exe"])):
                _discard_inactive_windows_recovery(dest_dir)
                _release_windows_staging(dest_dir, install_dir())
                return True
            exe_dst = dest_dir / data["exe"]
            instance = InstanceLock(dest_dir)
            try:
                if not instance.acquire(timeout=0.2) or _windows_binary_occupied(exe_dst):
                    _log_update(dest_dir, "repair refused because the install could not be confirmed idle")
                    return False
                verified_before = source != _WINDOWS_PENDING or any(
                    _read_windows_recovery_marker(dest_dir, name) == data for name in markers)
                if verified_before and not (
                        (dest_dir / data["exe_backup"]).is_file()
                        and _runtime_looks_intact(dest_dir / data["internal_backup"])):
                    _log_update(dest_dir, "verified recovery has incomplete backups")
                    return False
                if not pending.exists():
                    pending_part = dest_dir / (_WINDOWS_PENDING + ".part")
                    _retry_locked(lambda: _write_recovery_file(pending_part, json.dumps(data)))
                    _retry_locked(lambda: os.replace(pending_part, pending))
                # Previous boot evidence cannot verify the restored pair.
                for name in markers:
                    (dest_dir / name).unlink(missing_ok=True)
                if not _restore_windows_pair(dest_dir):
                    return False
                if not _relaunch_and_verify(exe_dst, dest_dir, before_launch=instance.close):
                    _log_update(dest_dir, "restored build did not confirm startup; recovery retained")
                    return False
            finally:
                instance.close()
            _clear_windows_recovery(dest_dir, install_dir())
            _log_update(dest_dir, "repaired the previous Windows build")
            return True
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _log_update(dest_dir, f"repair did not finish: {exc}; recovery retained")
        return False


def _rollback_windows_update(dest_dir: Path, internal_new: Path, exe_new: Path) -> bool:
    restored = _restore_windows_pair(dest_dir)
    _force_remove(internal_new)
    _force_remove(exe_new)
    return restored


def _log_update(dest_dir: Path, msg: str) -> None:
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        with open(Path(dest_dir) / _UPDATE_LOG_NAME, "a", encoding="utf-8",
                  opener=open_private_file) as f:
            f.write(f"{stamp}  {msg}\n")
    except Exception:  # noqa: BLE001
        pass


def _drop_recover_note(dest_dir: Path, backup: Path, target: str) -> None:
    """Name the backup requiring manual recovery without raising."""
    kind = "folder" if target == "_internal" else "file"
    try:
        (Path(dest_dir) / "RECOVER.txt").write_text(
            "The update and rollback failed. NyaaTriggers cannot start because\n"
            f"the {target} {kind} is missing or incomplete.\n"
            "\n"
            "In this folder, rename\n"
            f"    {backup.name}\n"
            "to\n"
            f"    {target}\n"
            f"and restart NyaaTriggers. If the backup {kind} is gone, reinstall from\n"
            f"{RELEASES_URL}\n"
            "\n"
            "After a successful start, delete this RECOVER.txt to allow old\n"
            "backups to be cleaned up.\n",
            encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _mark_rejected(dest_dir: Path, staging_root: Path) -> str:
    version = "unknown"
    for candidate_path in (Path(staging_root) / "_internal" / "nyaatriggers.version",
                           Path(staging_root) / _STAGED_VERSION_NAME):
        try:
            with candidate_path.open(encoding="utf-8") as staged:
                candidate = staged.read(129).strip()
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", candidate):
                version = candidate
                break
        except Exception:
            pass
    if version == "unknown":
        for relative in ("nyaatriggers/app_common.py", "app_common.py"):
            try:
                m = re.search(r'^_VERSION\s*=\s*"([^"]+)"',
                              (Path(staging_root) / relative).read_text(encoding="utf-8"), re.M)
                if m:
                    version = m.group(1)
                    break
            except Exception:
                pass
    try:
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        (Path(dest_dir) / _REJECTED_NAME).write_text(
            f"{stamp}  rejected {version}\n", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    return version


def _update_staging_dir(dest_dir: Path, staging_root: Path) -> Path | None:
    """Find the staging sibling around the extracted program root."""
    if dest_dir == dest_dir.parent:
        return None
    for p in (staging_root, *staging_root.parents):
        if p.parent == dest_dir.parent:
            return p if p.name.startswith(_STAGING_PREFIX) else None
    return None


def _read_staging_owner(owner: Path) -> tuple[str, float]:
    with open(owner, "rb", opener=open_private_file) as stream:
        raw = stream.read(16385)
        mtime = os.fstat(stream.fileno()).st_mtime
    if len(raw) > 16384:
        raise ValueError("Windows update owner file is too large")
    return raw.decode("utf-8"), mtime


def _valid_windows_exe_name(name: str) -> bool:
    return (isinstance(name, str) and len(name) > 4 and bool(name[:-4].strip())
            and name.lower().endswith(".exe")
            and not re.search(r'[<>:"|?*\x00-\x1f\x7f]', name)
            and PureWindowsPath(name).name == name
            and not (ntpath.isreserved(name) if hasattr(ntpath, "isreserved")
                     else PureWindowsPath(name).is_reserved()))


def windows_helper_destination(requested: str, *, repair: bool) -> Path:
    """Only the staged executable can update the sibling named by its owner file."""
    if install_kind() != "frozen-windows" or not isinstance(requested, str) or not requested:
        raise ValueError("Invalid Windows update helper")
    if re.search(r"[\x00-\x1f\x7f]", requested):
        raise ValueError("Invalid Windows update destination")
    try:
        root = install_dir().resolve(strict=True)
    except OSError as exc:
        raise ValueError("Missing Windows update staging folder") from exc
    staging = root if root.name.startswith(_STAGING_PREFIX) else root.parent
    if not staging.name.startswith(_STAGING_PREFIX):
        raise ValueError("Missing Windows update staging folder")
    owner = staging / (_REPAIR_OWNER if repair else _STAGING_OWNER)
    try:
        recorded, _mtime = _read_staging_owner(owner)
    except (OSError, ValueError) as exc:
        raise ValueError("Missing Windows update owner") from exc
    if not recorded or re.search(r"[\x00-\x1f\x7f]", recorded):
        raise ValueError("Invalid Windows update destination")
    # The launcher writes and passes a resolved sibling path. Never open argv paths.
    name = os.path.basename(recorded)
    if not name or name in (".", "..") or ":" in name:
        raise ValueError("Invalid Windows update destination")
    try:
        dest = managed_directory(staging.parent, name)
        if (dest == staging or dest != Path(recorded) or dest != Path(requested)
                or dest.parent != staging.parent or dest.name != name or not dest.is_dir()):
            raise ValueError("Invalid Windows update destination")
    except OSError as exc:
        raise ValueError("Invalid Windows update destination") from exc
    return dest


def finish_windows_update(dest_dir: Path, staging_root: Path, old_pid: int,
                          exe_name: str) -> None:
    entered = False
    try:
        with _update_lock(Path(dest_dir).resolve()):
            entered = True
            _finish_windows_update(dest_dir, staging_root, old_pid, exe_name)
    except OSError as exc:
        if not entered:
            _log_update(dest_dir, f"could not lock the install folder; swap skipped: {exc}")
        else:
            _log_update(dest_dir, f"unexpected error finishing Windows update: {exc}")


def _finish_windows_update(dest_dir: Path, staging_root: Path, old_pid: int,
                           exe_name: str) -> None:
    """Validate the handoff, wait for exit, then swap and verify startup.
    Attempt rollback if the swap or startup verification fails."""
    dest_dir = Path(dest_dir).resolve()
    staging_root = Path(staging_root).resolve()
    staging = _update_staging_dir(dest_dir, staging_root)
    if (old_pid <= 0 or not _valid_windows_exe_name(exe_name)
            or staging is None):
        _log_update(dest_dir, f"refused --apply-update: pid={old_pid}, staging "
                              f"{staging_root} is not a {_STAGING_PREFIX}* "
                              f"sibling of {dest_dir}")
        return
    new_internal = staging_root / "_internal"
    new_exe = staging_root / exe_name
    internal_dst = dest_dir / "_internal"
    exe_dst = dest_dir / exe_name
    generation = f"{os.getpid()}.{uuid.uuid4().hex}"
    internal_bak = dest_dir / f"_internal.{generation}{_BACKUP_SUFFIX}"
    internal_new = dest_dir / f"_internal.{generation}.new{_BACKUP_SUFFIX}"
    exe_bak = dest_dir / f"{exe_name}.{generation}{_BACKUP_SUFFIX}"
    exe_new = dest_dir / f"{exe_name}.{generation}.new{_BACKUP_SUFFIX}"

    pending = dest_dir / _WINDOWS_PENDING
    if pending.exists():
        _log_update(dest_dir, "pending repair must finish before another update")
        return
    if not _wait_for_pid_exit(old_pid):
        _log_update(dest_dir, f"old process {old_pid} did not exit in time; "
                              "swap skipped, install untouched")
        return

    from nyaatriggers.instance_lock import InstanceLock

    instance = InstanceLock(dest_dir)
    try:
        if not instance.acquire(timeout=0.2) or _windows_binary_occupied(exe_dst):
            _log_update(dest_dir, "install could not be confirmed idle; swap skipped")
            return
        retired = _retire_verified_windows_recovery(dest_dir)
        if any((dest_dir / name).exists() for name in _WINDOWS_VERIFICATION_MARKERS):
            _log_update(dest_dir, "verified recovery must finish before another update")
            return
        if not retired:
            _discard_inactive_windows_recovery(dest_dir)
        if (dest_dir / _WINDOWS_BOOT_WITNESS).exists():
            _log_update(dest_dir, "boot witness retained; swap skipped")
            return

        published = False
        try:
            _force_remove(internal_new)
            _copy_windows_runtime(new_internal, internal_new)
            _force_remove(exe_new)
            _retry_locked(lambda: shutil.copy2(new_exe, exe_new))

            if not _install_looks_intact(dest_dir, exe_dst):
                raise OSError("Installed executable or runtime is missing")
            _retry_locked(lambda: shutil.copy2(exe_dst, exe_bak))
            # Older builds sweep aged staging even while RECOVER.txt exists.
            owner = staging / _STAGING_OWNER
            if owner.exists():
                _retry_locked(lambda: os.replace(owner, staging / _REPAIR_OWNER))
            _write_windows_recovery(dest_dir, staging_root, exe_dst, exe_bak, internal_bak)
            published = True
            _retry_locked(lambda: os.replace(internal_dst, internal_bak))
            _retry_locked(lambda: os.replace(internal_new, internal_dst))
            _retry_locked(lambda: os.replace(exe_new, exe_dst))
        except Exception as exc:  # noqa: BLE001
            if not published:
                _log_update(dest_dir, f"could not prepare the Windows update: {exc}")
                for scratch in (internal_new, exe_new, exe_bak):
                    _force_remove(scratch)
                try:
                    _discard_inactive_windows_recovery(dest_dir)
                except OSError as cleanup_exc:
                    _log_update(dest_dir, f"recovery cleanup will retry: {cleanup_exc}")
                _release_windows_staging(dest_dir, staging_root)
                if _install_looks_intact(dest_dir, exe_dst):
                    instance.close()
                    _relaunch_installed(exe_dst, dest_dir)
                return
            _log_update(dest_dir, f"swap failed ({exc}); attempting rollback")
        else:
            try:
                booted = _relaunch_and_verify(exe_dst, dest_dir, before_launch=instance.close)
            except Exception:  # noqa: BLE001
                booted = False
            if booted:
                try:
                    _clear_windows_recovery(dest_dir, staging_root)
                except OSError as exc:
                    _log_update(dest_dir, f"update applied, but recovery cleanup failed: {exc}")
                _force_remove(dest_dir / _REJECTED_NAME)
                _log_update(dest_dir, "update applied, keeping the new build")
                return
            if not instance.acquire(timeout=0.2) or _windows_binary_occupied(exe_dst):
                _log_update(dest_dir, "install could not be confirmed idle; rollback skipped, recovery retained")
                return
            rejected = _mark_rejected(dest_dir, staging_root)
            _log_update(dest_dir, f"the new build failed to boot; attempting rollback (rejected {rejected})")

        restored = _rollback_windows_update(dest_dir, internal_new, exe_new)
        if restored and _install_looks_intact(dest_dir, exe_dst):
            try:
                verified = _relaunch_and_verify(exe_dst, dest_dir, before_launch=instance.close)
            except Exception:  # noqa: BLE001
                verified = False
            if verified:
                try:
                    _clear_windows_recovery(dest_dir, staging_root)
                except OSError as exc:
                    _log_update(dest_dir, f"rolled-back build booted; recovery cleanup failed: {exc}")
            else:
                _log_update(dest_dir, "rolled-back build did not confirm startup; recovery retained")
    finally:
        instance.close()
    # Leave staging for the next launch because this process still holds its DLLs open.


def _force_remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except OSError:
            pass


def _looks_like_update_staging(d: Path) -> bool:
    try:
        root = _archive_app_root(d)
        return (root / "_internal").is_dir() or any(root.glob("*.exe"))
    except OSError:
        return False


def cleanup_old_backups(dest_dir: Path | None = None) -> None:
    """Sweep completed updates while no swap is using their recovery files."""
    try:
        dest_dir = (dest_dir or install_dir()).resolve()
        with _update_lock(dest_dir):
            _cleanup_old_backups(dest_dir)
    except OSError:
        pass


def _cleanup_old_backups(dest_dir: Path) -> None:
    try:
        dest_dir = (dest_dir or install_dir()).resolve()
        try:
            if not _retire_verified_windows_recovery(dest_dir):
                _discard_inactive_windows_recovery(dest_dir)
        except OSError:
            pass
        recovery_files = ("RECOVER.txt", _LINUX_PENDING, _WINDOWS_PENDING, _WINDOWS_PENDING + ".part",
                          *_WINDOWS_VERIFICATION_MARKERS, _WINDOWS_BOOT_WITNESS)
        if (any((dest_dir / name).exists() for name in recovery_files)
                or not _runtime_looks_intact(dest_dir / "_internal")):
            return
        for entry in dest_dir.glob(f"*{_BACKUP_SUFFIX}"):
            _force_remove(entry)
        cutoff = time.time() - 3600.0
        for part in dest_dir.glob("NyaaTriggers.sh.*.part"):
            try:
                if part.stat().st_mtime < cutoff:
                    part.unlink()
            except OSError:
                pass
        for entry in dest_dir.parent.glob(f"{_STAGING_PREFIX}*"):
            if entry.is_dir() and not entry.is_symlink() and _looks_like_update_staging(entry):
                try:
                    for candidate in (entry / _STAGING_OWNER, entry / _REPAIR_OWNER):
                        try:
                            owner_text, mtime = _read_staging_owner(candidate)
                            break
                        except FileNotFoundError:
                            continue
                    else:
                        continue
                    if owner_text == str(dest_dir) and mtime < time.time() - 86400:
                        _force_remove(entry)
                except (OSError, ValueError):
                    pass
    except Exception:  # noqa: BLE001
        pass



def relaunch_args() -> tuple[str, list[str]]:
    if is_frozen():
        return sys.executable, [sys.executable, *sys.argv[1:]]
    return sys.executable, [sys.executable, *sys.argv]


def relaunch() -> None:
    """Never returns on success."""
    exe, args = relaunch_args()
    # Windowed builds may have no stdout or stderr.
    if sys.stdout is not None:
        sys.stdout.flush()
    if sys.stderr is not None:
        sys.stderr.flush()
    if os.name == "nt":
        # Windows exec does not quote arguments containing spaces.
        subprocess.Popen(args, executable=exe, close_fds=True,
                         creationflags=_DETACHED_PROCESS)
        os._exit(0)
    os.execv(exe, args)
