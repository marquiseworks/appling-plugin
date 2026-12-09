#!/usr/bin/env python3
"""Atomic command-line interface for the Appling local registry."""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import uuid
from urllib.parse import urlparse


VALID_KINDS = ("command", "file", "url", "folder", "none")
SESSION_PROVIDERS = ("auto", "codex", "claude", "none")
PRESERVE_SESSION = object()
SAFETY_COPIES = 10
SAFETY_COPY_INTERVAL = 10 * 60  # seconds; at most one safety copy per 10 minutes of edits
WARNINGS: list[str] = []
REACH = ("api-key", "other-files", "changes-data", "personal-data")  # must match the app's list


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


INSTALL_URL = "https://appling.app/download"
APP_BUNDLE_ID = "com.marquiseworks.appling"


def app_installed() -> bool:
    """True when the Appling Mac app is on this Mac. Skipped (True) when a registry override is set."""
    if os.environ.get("APPLING_REGISTRY") or os.environ.get("PROJECT_ATLAS_REGISTRY"):
        return True
    test_path = os.environ.get("APPLING_APP_PATH_FOR_TESTS")
    if test_path is not None:  # tests only: replaces the real lookup
        return Path(test_path).exists()
    if Path("/Applications/Appling.app").exists() or (Path.home() / "Applications" / "Appling.app").exists():
        return True
    try:
        found = subprocess.run(
            ["mdfind", f"kMDItemCFBundleIdentifier == '{APP_BUNDLE_ID}'"],
            capture_output=True, text=True, timeout=3,
        )
        return found.returncode == 0 and bool(found.stdout.strip())
    except Exception:
        return False


def registry_path() -> Path:
    override = os.environ.get("APPLING_REGISTRY") or os.environ.get("PROJECT_ATLAS_REGISTRY")
    if override:
        return Path(override).expanduser().resolve()
    support = Path.home() / "Library" / "Application Support"
    migrate_legacy_support(support / "Project Atlas", support / "Appling")
    return support / "Appling" / "projects.json"


def migrate_legacy_support(legacy: Path, current: Path) -> None:
    """Move data from the pre-rename Project Atlas folder once, rewriting paths that pointed inside it."""
    if current.exists() or not legacy.is_dir():
        return
    try:
        os.rename(legacy, current)
    except FileExistsError:
        return
    registry = current / "projects.json"
    if registry.exists():
        text = registry.read_text(encoding="utf-8")
        updated = text.replace(f"{legacy}/", f"{current}/")
        if updated != text:
            atomic_write(registry, json.loads(updated))


@contextlib.contextmanager
def locked_registry(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_suffix(".lock")
    with lock_path.open("a+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def load(path: Path) -> dict:
    if not path.exists():
        return {"version": 1, "projects": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Could not read registry {path}: {exc}") from exc
    if data.get("version") != 1 or not isinstance(data.get("projects"), list):
        raise ValueError(f"Unsupported or malformed Appling registry: {path}")
    return data


def safety_copy(path: Path) -> None:
    """Keep a copy of Appling's own list before it changes (never project files). Same folder and naming as the app."""
    if not path.exists():
        return
    folder = path.parent / "Safety Copies"
    folder.mkdir(parents=True, exist_ok=True)
    copies = sorted(folder.glob("projects-*.json"))
    if copies and dt.datetime.now().timestamp() - copies[-1].stat().st_mtime < SAFETY_COPY_INTERVAL:
        return
    now = dt.datetime.now()
    destination = folder / f"projects-{now.strftime('%Y%m%d-%H%M%S')}-{now.microsecond // 1000:03d}.json"
    if destination.exists():
        return
    shutil.copyfile(path, destination)  # copyfile, not copy2: the copy's date is when it was made
    for old in sorted(folder.glob("projects-*.json"))[:-SAFETY_COPIES]:
        old.unlink()


def atomic_write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    safety_copy(path)
    handle, temporary = tempfile.mkstemp(prefix="projects-", suffix=".json", dir=path.parent)
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, ensure_ascii=False, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def canonical_path(value: str) -> str:
    return str(Path(value).expanduser().resolve())


def validate_launch(kind: str, target: str | None) -> str:
    if kind == "none":
        if target:
            raise ValueError("launch kind 'none' cannot have a launch target")
        return ""
    if not target:
        raise ValueError(f"launch kind '{kind}' requires --launch-target")
    if kind == "url":
        parsed = urlparse(target)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("URL launch targets must be complete http:// or https:// addresses")
        return target
    resolved = Path(target).expanduser().resolve()
    if not resolved.exists():
        raise ValueError(f"launch target does not exist: {resolved}")
    if kind == "command" and resolved.suffix.lower() != ".command":
        raise ValueError("command launch targets must be .command files")
    if kind == "folder" and not resolved.is_dir():
        raise ValueError("folder launch target must be a directory")
    if kind in ("command", "file") and not resolved.is_file():
        raise ValueError(f"{kind} launch target must be a file")
    return str(resolved)


def import_icon(value: str | None, project_id: str, registry: Path) -> str | None:
    if not value:
        return None
    source = Path(value).expanduser().resolve()
    if not source.is_file() or source.suffix.lower() not in (".png", ".jpg", ".jpeg", ".heic", ".tiff", ".icns"):
        raise ValueError("--icon must be an existing PNG, JPEG, HEIC, TIFF, or ICNS image")
    destination_dir = registry.parent / "Project Icons"
    destination_dir.mkdir(parents=True, exist_ok=True)
    destination = destination_dir / f"{project_id}{source.suffix.lower()}"
    shutil.copy2(source, destination)
    return str(destination)


def session_id_for(provider: str, explicit: str | None) -> str:
    if explicit:
        value = explicit
    elif provider == "codex":
        value = os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_SESSION_ID") or ""
    else:
        value = (
            os.environ.get("CLAUDE_CODE_SESSION_ID")
            or os.environ.get("CLAUDE_SESSION_ID")
            or os.environ.get("CLAUDE_CODE_REMOTE_SESSION_ID")
            or ""
        )
    try:
        return str(uuid.UUID(value))
    except (ValueError, AttributeError):
        raise ValueError(
            f"could not determine a valid {provider} session ID; invoke this from the session or pass --session-id"
        ) from None


SESSION_VARIABLES = {
    "codex": ("CODEX_THREAD_ID", "CODEX_SESSION_ID"),
    "claude": ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID", "CLAUDE_CODE_REMOTE_SESSION_ID"),
}


def exposed_providers() -> list[str]:
    """The tools whose session variables are set in this environment, Codex first."""
    return [name for name, keys in SESSION_VARIABLES.items() if any(os.environ.get(key) for key in keys)]


def valid_session_id(provider: str) -> bool:
    try:
        session_id_for(provider, None)
        return True
    except ValueError:
        return False


def nearest_parent_tool() -> str | None:
    """Walk up this process's parents and return the first that is Claude Code or Codex. Reads process names only."""
    pid = os.getppid()
    for _ in range(12):
        if pid <= 1:
            return None
        try:
            done = subprocess.run(["/bin/ps", "-o", "ppid=,command=", "-p", str(pid)],
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        parts = done.stdout.strip().split(None, 1)
        if done.returncode != 0 or len(parts) < 2 or not parts[0].isdigit():
            return None
        # Only the program itself (and its script, for `node …/claude`), so a path argument can't decide it.
        programs = [os.path.basename(word).lower() for word in parts[1].split()[:2]]
        for name in ("claude", "codex"):
            if any(program.startswith(name) for program in programs):
                return name
        pid = int(parts[0])
    return None


# What the last build_session call detected, so a history entry can be added even when no ID was exposed.
LAST_DETECTED: dict = {}
SESSION_CAP = 200


def host_app() -> str | None:
    """The bundle ID of the app this session runs in (Terminal, iTerm, cmux, an editor), which macOS puts in the
    environment of everything an app starts. Lets Appling reopen the session in the same place. Nothing else is read."""
    value = os.environ.get("__CFBundleIdentifier", "")
    return value if re.fullmatch(r"[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+", value) and len(value) <= 120 else None


def git_state(folder: str) -> dict:
    """Branch, short commit and whether there are uncommitted changes. Empty when the folder isn't a git repo."""
    def git(*args: str) -> str | None:
        try:
            done = subprocess.run(["git", "-C", folder, *args], capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None

    commit = git("rev-parse", "HEAD")
    if not commit:
        return {}
    state = {"commit": commit, "dirty": bool(git("status", "--porcelain"))}
    branch = git("rev-parse", "--abbrev-ref", "HEAD")
    if branch and branch != "HEAD":
        state["branch"] = branch
    return state


def chat_provider(link: str) -> str:
    host = (urlparse(link).hostname or "").lower()
    if host.endswith("claude.ai"):
        return "claude.ai"
    if host.endswith("chatgpt.com") or host.endswith("openai.com"):
        return "chatgpt"
    raise ValueError("--chat-link must be a claude.ai or chatgpt.com conversation link")


def record_session(project: dict, *, summary: str, provider: str | None, session_id: str | None,
                   cwd: str | None, link: str | None = None) -> dict:
    """Add (or refresh) an entry in the appling's Sessions history. Only text and hashes are stored, never files."""
    timestamp = now()
    sessions = project.setdefault("sessions", [])
    if not sessions and project.get("session"):
        # First history entry for an appling that only had the single session link: keep that one too.
        old = project["session"]
        sessions.append({
            "id": old.get("sessionID") or str(uuid.uuid4()),
            "provider": old.get("provider", "claude"),
            "sessionID": old.get("sessionID"),
            "cwd": project.get("projectPath"),
            "addedAt": project.get("updatedAt", timestamp),
            "updatedAt": project.get("updatedAt", timestamp),
            "summary": "",
        })
    entry = next(
        (
            item for item in sessions
            if (session_id and item.get("sessionID") == session_id and item.get("provider") == provider)
            or (link and item.get("link") == link)
        ),
        None,
    )
    if entry is None:
        entry = {"id": session_id or str(uuid.uuid4()), "provider": provider or "unknown", "addedAt": timestamp}
        sessions.append(entry)
    if session_id:
        entry["sessionID"] = session_id
    if link:
        entry["link"] = link
    if cwd:
        entry["cwd"] = cwd
    if summary:
        entry["summary"] = summary.strip()
    entry.setdefault("summary", "")
    entry["updatedAt"] = timestamp
    if session_id and not link and host_app():
        entry["app"] = host_app()
    for key in ("branch", "commit", "dirty"):
        entry.pop(key, None)
    if cwd and not link:
        entry.update(git_state(cwd))
    sessions.sort(key=lambda item: item.get("updatedAt", ""), reverse=True)
    if len(sessions) > SESSION_CAP:
        # Drop the oldest entries first, but never ones the user wrote a note on.
        keep, extra = sessions[:SESSION_CAP], sessions[SESSION_CAP:]
        sessions[:] = keep + [item for item in extra if item.get("note")]
    project.setdefault("autoAddSessions", True)
    return entry


def session_folder(project_path: Path) -> str:
    """Where the session runs: the current folder when it is the project, inside it, or a worktree of the same repo."""
    here = Path.cwd().resolve()
    root = project_path.resolve()
    if here == root or root in here.parents:
        return str(here)
    def common(folder: Path) -> str | None:
        try:
            done = subprocess.run(["git", "-C", str(folder), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                                  capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            return None
        return done.stdout.strip() if done.returncode == 0 else None
    shared = common(root)
    return str(here) if shared and shared == common(here) else str(root)


def apply_history(project: dict, args: argparse.Namespace, project_path: Path) -> dict | None:
    """Add this session (or chat link) to the appling's history when the skill passed a summary or a chat link."""
    link = getattr(args, "chat_link", None)
    if link:
        return record_session(project, summary=getattr(args, "summary", None) or "", provider=chat_provider(link),
                              session_id=None, cwd=None, link=link)
    if getattr(args, "summary", None) is None:
        return None
    return record_session(project, summary=args.summary, provider=LAST_DETECTED.get("provider"),
                          session_id=LAST_DETECTED.get("sessionID"), cwd=session_folder(project_path))


def apply_reach(project: dict, args: argparse.Namespace) -> None:
    """Notes what people it's shared with can reach. Only ever adds, and never after the user changed it in Appling.
    "none" is kept as an empty list, so `check` doesn't ask again."""
    new = [item for item in (args.reach or "").replace(" ", "").split(",") if item in REACH]
    if args.reach and (new or args.reach.strip() == "none") and not project.get("reachEdited"):
        project["reach"] = list(dict.fromkeys((project.get("reach") or []) + new))


def add_reach(command: argparse.ArgumentParser) -> None:
    command.add_argument("--reach", help=f"What the app can do, shown when it is shared. Comma-separated: {', '.join(REACH)}; or none.")


def history_message(project: dict, entry: dict | None) -> str:
    if entry is None:
        return ""
    count = len(project.get("sessions", []))
    label = f'"{entry["summary"]}"' if entry.get("summary") else "this session"
    return f"Added {label} to {project.get('name')} ({count} session{'s' if count != 1 else ''})"


def build_session(
    provider_arg: str | None,
    explicit_id: str | None,
    project: dict,
    project_path: Path,
    registry: Path,
) -> dict | None | object:
    LAST_DETECTED.clear()
    if provider_arg is None:
        return PRESERVE_SESSION
    if provider_arg == "none":
        return None
    provider = provider_arg
    if provider == "auto":
        exposed = exposed_providers()
        if not exposed:
            # Sub-agent and some hosted sessions don't expose an ID. Save the project anyway; never guess an ID.
            LAST_DETECTED.update(provider=None, sessionID=None)
            WARNINGS.append("Session link skipped: this session didn't expose a session ID. The project was saved without one.")
            return PRESERVE_SESSION
        # One tool can inherit the other's variables (Claude Code started from a Codex shell, or the reverse):
        # use the one with a valid ID, and when both are valid, the tool nearest to this process.
        valid = [name for name in exposed if valid_session_id(name)]
        if len(valid) > 1:
            nearest = nearest_parent_tool()
            provider = nearest if nearest in valid else valid[0]
        else:
            provider = (valid or exposed)[0]
    try:
        session_id = session_id_for(provider, explicit_id)
    except ValueError:
        if provider_arg != "auto":
            raise
        LAST_DETECTED.update(provider=provider, sessionID=None)
        WARNINGS.append("Session link skipped: the session ID this host exposes isn't a valid UUID. The project was saved without one.")
        return PRESERVE_SESSION
    LAST_DETECTED.update(provider=provider, sessionID=session_id)
    if provider == "codex":
        return {
            "provider": "codex",
            "sessionID": session_id,
            "kind": "url",
            "target": f"codex://threads/{session_id}",
        }

    launcher_dir = registry.parent / "Session Launchers"
    launcher_dir.mkdir(parents=True, exist_ok=True)
    launcher = launcher_dir / f"{project['id']}.command"
    contents = (
        "#!/bin/zsh\n"
        f"cd -- {shlex.quote(str(project_path))}\n"
        f"exec /usr/bin/env claude --resume {shlex.quote(session_id)}\n"
    )
    launcher.write_text(contents, encoding="utf-8")
    launcher.chmod(0o755)
    return {
        "provider": "claude",
        "sessionID": session_id,
        "kind": "command",
        "target": str(launcher),
    }


def find_project(projects: list[dict], *, path: str | None = None, name: str | None = None) -> dict | None:
    if path:
        expected = canonical_path(path)
        for project in projects:
            # Link applings have no folder; an empty path would otherwise resolve to the current directory.
            if project.get("projectPath") and canonical_path(project["projectPath"]) == expected:
                return project
    if name:
        expected_name = name.strip().casefold()
        for project in projects:
            if project.get("name", "").strip().casefold() == expected_name:
                return project
    return None


def same_target(left: str, right: str) -> bool:
    if not left or not right:
        return False
    return (left if "://" in left else canonical_path(left)) == (right if "://" in right else canonical_path(right))


def find_by_target(projects: list[dict], target: str) -> dict | None:
    return next((item for item in projects if same_target(item.get("launch", {}).get("target", ""), target)), None)


def required_name(value: str) -> str:
    name = value.strip()
    if not name:
        raise ValueError("--name cannot be empty")
    return name


def ensure_unique_name(projects: list[dict], name: str, *, except_id: str | None = None) -> None:
    wanted = name.strip().casefold()
    for project in projects:
        if project.get("id") != except_id and project.get("name", "").strip().casefold() == wanted:
            raise ValueError(f"another project is already named '{project.get('name')}'; choose a different --name")


def relocated_launch(launch: dict, old_root: str, new_root: Path) -> dict:
    """When a project folder moves, carry a launch target that lived inside it to the same place in the new folder."""
    target = launch.get("target", "")
    if launch.get("kind") not in ("command", "file", "folder") or not target:
        return launch
    old = Path(old_root)
    try:
        relative = Path(target).relative_to(old)
    except ValueError:
        return launch
    moved = new_root / relative
    if not moved.exists():
        raise ValueError(
            f"the launch target {target} is not at {moved} in the new folder; pass --launch-kind and --launch-target"
        )
    return {"kind": launch["kind"], "target": str(moved)}


def available_copy_name(projects: list[dict], name: str) -> str:
    existing = {item.get("name", "").strip().casefold() for item in projects}
    if name.strip().casefold() not in existing:
        return name.strip()
    number = 2
    while f"{name.strip()} - {number}".casefold() in existing:
        number += 1
    return f"{name.strip()} - {number}"


def disambiguated_name(projects: list[dict], name: str, path: str) -> str:
    """`api` from ~/code/billing/api becomes `api (billing)`; numbered only if that is taken too."""
    parent = Path(canonical_path(path)).parent.name
    candidate = f"{name.strip()} ({parent})" if parent else name.strip()
    return available_copy_name(projects, candidate)


def upsert(args: argparse.Namespace) -> int:
    path = registry_path()
    name = required_name(args.name)
    launch_target = validate_launch(args.launch_kind, args.launch_target)
    # A link needs no folder, and a single file lives wherever it was saved (often Downloads, next to other files).
    standalone = args.path is None
    if standalone and args.launch_kind not in ("url", "file"):
        raise ValueError("--path is required unless the appling is a single file or a link")
    if standalone:
        project_path = Path(launch_target).parent if args.launch_kind == "file" else None
    else:
        project_path = Path(args.path).expanduser().resolve()
        if not project_path.is_dir():
            raise ValueError(f"project path is not an existing directory: {project_path}")
    timestamp = now()
    with locked_registry(path):
        registry = load(path)
        if standalone:
            # Identity is the file or link itself, never the folder it happens to sit in.
            match = find_by_target(registry["projects"], launch_target) or find_project(registry["projects"], name=args.name)
        else:
            match = find_project(registry["projects"], path=str(project_path), name=args.name)
        if match is not None and not args.allow_duplicate:
            raise ValueError(
                f"'{match.get('name', args.name)}' already exists in Appling; use update after confirmation or --allow-duplicate"
            )
        project = {"id": str(uuid.uuid4()), "createdAt": timestamp}
        registry["projects"].append(project)
        session = build_session(args.session_provider, args.session_id, project, project_path or Path.cwd(), path)
        project.update(
            {
                "name": available_copy_name(registry["projects"][:-1], name) if args.allow_duplicate else name,
                "summary": (args.description or "").strip(),
                "source": args.source.strip(),
                "projectPath": str(project_path) if project_path else "",
                "launch": {"kind": args.launch_kind, "target": launch_target},
                "updatedAt": timestamp,
            }
        )
        if args.clear_icon:
            project.pop("iconPath", None)
        elif args.icon:
            project["iconPath"] = import_icon(args.icon, project["id"], path)
        if session is not PRESERVE_SESSION:
            if session is None:
                project.pop("session", None)
            else:
                project["session"] = session
        apply_reach(project, args)
        entry = apply_history(project, args, project_path or Path.cwd())
        atomic_write(path, registry)
    print(f"Registered '{project['name']}' in Appling")
    if entry is not None:
        print(history_message(project, entry))
    return 0


def update_project(args: argparse.Namespace) -> int:
    path = registry_path()
    with locked_registry(path):
        registry = load(path)
        project = find_project(registry["projects"], path=args.match_path, name=args.match_name)
        if project is None:
            raise ValueError("project not found; use upsert to register it")
        if (
            args.path is not None
            and args.match_path is None
            and project.get("projectPath")
            and canonical_path(project["projectPath"]) != canonical_path(args.path)
            and not args.moved
        ):
            # A name match must never silently repoint another repo's appling at this folder.
            raise ValueError(
                f"'{project.get('name')}' points to {project['projectPath']}, not {canonical_path(args.path)}. "
                f"If the user confirmed it is the same project moved here, pass --moved; otherwise register a new "
                f"appling with upsert and the suggestedName from check"
            )
        project_path = Path(args.path or project["projectPath"]).expanduser().resolve()
        if not project_path.is_dir():
            raise ValueError(f"project path is not an existing directory: {project_path}")
        if args.launch_target and not args.launch_kind:
            raise ValueError("--launch-target requires --launch-kind")
        old_root = project.get("projectPath", "")
        path_moved = args.path is not None and canonical_path(old_root) != str(project_path)
        if args.launch_kind:
            project["launch"] = {
                "kind": args.launch_kind,
                "target": validate_launch(args.launch_kind, args.launch_target),
            }
        elif path_moved:
            project["launch"] = relocated_launch(project.get("launch", {}), canonical_path(old_root), project_path)
        if args.name is not None:
            name = required_name(args.name)
            ensure_unique_name(registry["projects"], name, except_id=project.get("id"))
            project["name"] = name
        if args.description is not None:
            project["summary"] = args.description.strip()
        if args.source is not None:
            project["source"] = args.source.strip()
        if args.path is not None:
            project["projectPath"] = str(project_path)
        if args.clear_icon:
            project.pop("iconPath", None)
        elif args.icon:
            project["iconPath"] = import_icon(args.icon, project["id"], path)
        provider = args.session_provider
        session_id = args.session_id
        existing = project.get("session")
        if provider is None and path_moved and existing and existing.get("provider") == "claude":
            # Rebuild the resume launcher so it changes into the new folder.
            provider, session_id = "claude", existing.get("sessionID")
        session = build_session(provider, session_id, project, project_path, path)
        if session is not PRESERVE_SESSION:
            if session is None:
                project.pop("session", None)
            else:
                project["session"] = session
        apply_reach(project, args)
        entry = apply_history(project, args, project_path)
        project["updatedAt"] = now()
        atomic_write(path, registry)
    print(f"Updated '{project['name']}' in Appling")
    if entry is not None:
        print(history_message(project, entry))
    return 0


def touch(args: argparse.Namespace) -> int:
    path = registry_path()
    with locked_registry(path):
        registry = load(path)
        project = find_project(registry["projects"], path=args.path, name=args.name)
        if project is None:
            raise ValueError("project not found; use upsert to register it first")
        project_path = Path(project.get("projectPath") or ".")
        session = build_session(args.session_provider, args.session_id, project, project_path, path)
        if session is not PRESERVE_SESSION:
            if session is None:
                project.pop("session", None)
            else:
                project["session"] = session
        apply_reach(project, args)
        entry = apply_history(project, args, project_path)
        project["updatedAt"] = now()
        atomic_write(path, registry)
    print(history_message(project, entry) or f"Updated '{project['name']}' timestamp in Appling")
    return 0


def check(args: argparse.Namespace) -> int:
    """One call for the skill's duplicate decision: is this name, folder or launch target already in Appling?"""
    if not app_installed():
        print(json.dumps({"appInstalled": False, "installUrl": INSTALL_URL, "match": False}, indent=2))
        return 0
    path = registry_path()
    with locked_registry(path):
        projects = load(path)["projects"]
    match, matched_by = None, None
    if args.path:
        match = find_project(projects, path=args.path)
        matched_by = "path" if match else None
    if match is None and args.target:
        match = find_by_target(projects, args.target)
        matched_by = "target" if match else None
    if match is None:
        match = find_project(projects, name=args.name)
        matched_by = "name" if match else None
    result: dict = {"appInstalled": True, "match": match is not None, "matchedBy": matched_by}
    if match is not None:
        name = match.get("name", args.name)
        result["project"] = {
            "id": match.get("id"),
            "name": name,
            "projectPath": match.get("projectPath", ""),
            "launch": match.get("launch", {}),
            "sessionProvider": (match.get("session") or {}).get("provider"),
        }
        result["autoAddSessions"] = bool(match.get("autoAddSessions"))
        launch = match.get("launch") or {}
        if launch.get("kind") == "command" and match.get("reach") is None and not match.get("reachEdited"):
            result["addReach"] = "Not noted yet: add --reach to the next command (see reach in step 1)"
        result["sessionCount"] = len(match.get("sessions") or ([match["session"]] if match.get("session") else []))
        other_folder = (
            matched_by == "name"
            and args.path
            and match.get("projectPath")
            and canonical_path(match["projectPath"]) != canonical_path(args.path)
        )
        if other_folder:
            # Same name, different folder: never offer to overwrite. Every company has several repos named `api`.
            suggested = disambiguated_name(projects, name, args.path)
            result["sameFolder"] = False
            result["suggestedName"] = suggested
            result["question"] = (
                f"You already have **{name}** in Appling, but it points to a different folder "
                f"({match['projectPath']}). Is this **the same project, moved here**, or **a different project** "
                f"(saved as \"{suggested}\")?"
            )
        else:
            result["sameFolder"] = True
            result["suggestedName"] = available_copy_name(projects, name)
            # One appling per project (D12): continuing work adds this session to its history.
            result["question"] = f"**{name}** is already in Appling. Add this session to its history?"
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 0


def owned_by_appling(target: str | None, folder: Path) -> bool:
    """True only for a file inside one of Appling's own folders; project files are never touched."""
    if not target:
        return False
    try:
        Path(target).resolve().relative_to(folder.resolve())
        return True
    except ValueError:
        return False


def remove_dock_launchers(project_id: str) -> None:
    """The Dock launcher only works through its appling, so it goes with it (same rule as the app)."""
    wanted = {prefix + project_id.lower() for prefix in ("local.appling.shortcut.", "local.projectatlas.shortcut.")}
    applications = Path.home() / "Applications"
    if not applications.is_dir():
        return
    for bundle in applications.glob("*.app"):
        try:
            with (bundle / "Contents" / "Info.plist").open("rb") as stream:
                identifier = plistlib.load(stream).get("CFBundleIdentifier", "")
        except (OSError, plistlib.InvalidFileException, ValueError):
            continue
        if isinstance(identifier, str) and identifier.lower() in wanted:
            shutil.rmtree(bundle, ignore_errors=True)


def remove_project(args: argparse.Namespace) -> int:
    """Remove an appling from the list. Project files stay exactly where they are."""
    path = registry_path()
    with locked_registry(path):
        registry = load(path)
        project = find_project(registry["projects"], path=args.path, name=args.name)
        if project is None:
            raise ValueError("appling not found; nothing was removed")
        registry["projects"] = [item for item in registry["projects"] if item is not project]
        atomic_write(path, registry)
    support = path.parent
    owned = [
        (project.get("iconPath"), support / "Project Icons"),
        ((project.get("session") or {}).get("target"), support / "Session Launchers"),
        (project.get("launch", {}).get("target"), support / "Start Scripts"),
    ]
    for target, folder in owned:
        if owned_by_appling(target, folder):
            with contextlib.suppress(OSError):
                Path(target).unlink()
    if not (os.environ.get("APPLING_REGISTRY") or os.environ.get("PROJECT_ATLAS_REGISTRY")):
        remove_dock_launchers(str(project.get("id", "")))
    print(f"Removed '{project.get('name')}' from Appling. Its files were not touched.")
    if project.get("launch", {}).get("kind") == "command":
        print("If it is running, stop it in Appling (or quit Appling) to end its process.")
    return 0


def make_launcher(args: argparse.Namespace) -> int:
    """Write the start script the user confirmed, in the same form the Appling app writes. Prints its path."""
    name = required_name(args.name)
    folder = Path(args.path).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError(f"project path is not an existing directory: {folder}")
    command = args.start_command.strip()
    if not command:
        raise ValueError("--start-command cannot be empty")
    safe = name.replace("/", "-").replace(":", "-")
    if args.outside_repo:
        scripts = registry_path().parent / "Start Scripts"
        scripts.mkdir(parents=True, exist_ok=True)
        script = scripts / f"{safe} ({uuid.uuid4().hex[:8].upper()}).command"
        header = "# Created by Appling and kept in Appling, so your project folder stays clean. Edit freely."
        change = f"cd {shlex.quote(str(folder))}"
    else:
        script = folder / f"Start {safe}.command"
        if script.exists():
            raise ValueError(f"{script} already exists; use it as the launch target or choose another --name")
        header = "# Created by Appling. Edit freely; Appling runs this file to start the project."
        change = 'cd "$(dirname "$0")"'
    script.write_text(f"#!/bin/zsh\n{header}\n{change}\n{command}\n", encoding="utf-8")
    script.chmod(0o755)
    print(script)
    return 0


def list_projects(args: argparse.Namespace) -> int:
    path = registry_path()
    with locked_registry(path):
        projects = load(path)["projects"]
    projects = sorted(projects, key=lambda item: item.get("updatedAt", ""), reverse=True)
    if args.json:
        print(json.dumps(projects, indent=2, ensure_ascii=False, sort_keys=True))
    elif not projects:
        print("No projects registered.")
    else:
        for project in projects:
            print(f"{project.get('name', 'Untitled')}\t{project.get('source', '')}\t{project.get('projectPath', '')}")
    return 0


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description="Register and update projects in the Appling dashboard.")
    commands = root.add_subparsers(dest="command", required=True)

    upsert_parser = commands.add_parser("upsert", help="Register a new appling. Refuses one that already exists.")
    upsert_parser.add_argument("--name", required=True)
    upsert_parser.add_argument("--description", help="What it does. Optional for single files and links.")
    upsert_parser.add_argument("--source", required=True)
    upsert_parser.add_argument("--path", help="Project folder. Omit for a single file or a link.")
    upsert_parser.add_argument("--launch-kind", choices=VALID_KINDS, required=True)
    upsert_parser.add_argument("--launch-target")
    upsert_parser.add_argument("--allow-duplicate", action="store_true", help="Create a numbered copy after user confirmation.")
    icon_group = upsert_parser.add_mutually_exclusive_group()
    icon_group.add_argument("--icon", help="Copy a project icon into Appling-managed storage.")
    icon_group.add_argument("--clear-icon", action="store_true", help="Remove the project's saved icon.")
    upsert_parser.add_argument(
        "--session-provider",
        choices=SESSION_PROVIDERS,
        help="Link the invoking Codex/Claude session, remove it with 'none', or omit to preserve the existing link.",
    )
    upsert_parser.add_argument("--session-id", help="Override automatic session-ID detection with a UUID.")
    upsert_parser.add_argument("--summary", help="One line on what this session did; starts the Sessions history.")
    add_reach(upsert_parser)
    upsert_parser.set_defaults(run=upsert)

    update_parser = commands.add_parser("update", help="Partially update a confirmed existing project.")
    update_identity = update_parser.add_mutually_exclusive_group(required=True)
    update_identity.add_argument("--match-path")
    update_identity.add_argument("--match-name")
    update_parser.add_argument("--name")
    update_parser.add_argument("--description")
    update_parser.add_argument("--source")
    update_parser.add_argument("--path")
    update_parser.add_argument(
        "--moved", action="store_true", help="confirm a name-matched appling really moved to --path"
    )
    update_parser.add_argument("--launch-kind", choices=VALID_KINDS)
    update_parser.add_argument("--launch-target")
    update_icon = update_parser.add_mutually_exclusive_group()
    update_icon.add_argument("--icon")
    update_icon.add_argument("--clear-icon", action="store_true")
    update_parser.add_argument("--session-provider", choices=SESSION_PROVIDERS)
    update_parser.add_argument("--session-id")
    update_parser.add_argument("--summary", help="One line on what this session did; adds it to the Sessions history.")
    add_reach(update_parser)
    update_parser.set_defaults(run=update_project)

    touch_parser = commands.add_parser("touch", help="Refresh a registered project's last-edited time.")
    identity = touch_parser.add_mutually_exclusive_group(required=True)
    identity.add_argument("--path")
    identity.add_argument("--name")
    touch_parser.add_argument("--session-provider", choices=SESSION_PROVIDERS)
    touch_parser.add_argument("--session-id")
    touch_parser.add_argument("--summary", help="One line on what this session did; adds it to the Sessions history.")
    touch_parser.add_argument("--chat-link", help="A claude.ai or ChatGPT conversation link to add to the history.")
    add_reach(touch_parser)
    touch_parser.set_defaults(run=touch)

    check_parser = commands.add_parser("check", help="Before writing: is this project already in Appling? Prints JSON.")
    check_parser.add_argument("--name", required=True)
    check_parser.add_argument("--path", help="Project folder.")
    check_parser.add_argument("--target", help="Launch target file or URL.")
    check_parser.set_defaults(run=check)

    remove_parser = commands.add_parser("remove", help="Remove an appling from the list. Never deletes project files.")
    remove_identity = remove_parser.add_mutually_exclusive_group(required=True)
    remove_identity.add_argument("--path")
    remove_identity.add_argument("--name")
    remove_parser.set_defaults(run=remove_project)

    launcher_parser = commands.add_parser(
        "make-launcher", help="Write a start script the user confirmed; prints its path for --launch-target."
    )
    launcher_parser.add_argument("--name", required=True)
    launcher_parser.add_argument("--path", required=True, help="Project folder the command runs in.")
    launcher_parser.add_argument("--start-command", required=True, help="The command(s) that start the app.")
    launcher_parser.add_argument(
        "--outside-repo", action="store_true", help="Keep the script in Appling's own folder instead of the project."
    )
    launcher_parser.set_defaults(run=make_launcher)

    list_parser = commands.add_parser("list", help="List registered projects.")
    list_parser.add_argument("--json", action="store_true")
    list_parser.set_defaults(run=list_projects)
    return root


def main() -> int:
    try:
        args = parser().parse_args()
        if args.command != "check" and not app_installed():
            print(json.dumps({"error": "appling-not-installed", "installUrl": INSTALL_URL}))
            return 3
        status = args.run(args)
        for warning in WARNINGS:
            print(f"appling: {warning}", file=sys.stderr)
        return status
    except ValueError as exc:
        print(f"appling: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
