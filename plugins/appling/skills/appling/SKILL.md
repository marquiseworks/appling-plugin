---
name: appling
description: Save or update the current project, file or link as an appling in the Appling macOS app, with its icon, how it starts or opens, and a link back to this session. Use only when the user explicitly invokes Appling or asks to add, update or remove something in Appling.
disable-model-invocation: true
---

# Appling

Appling is the user's Mac launchpad for things made with AI. Each saved item is an **appling**: an app or tool folder, a single file (report, HTML page, document) or a link. Save or update one only when the user explicitly invokes this skill. Never scan other folders, projects or chats.

Always use the bundled helper; never edit Appling's data files yourself:

```bash
python3 <skill-directory>/scripts/appling.py <command> …
```

## 1. Collect

From this session's work only:

- **name**: the stable, user-facing name.
- **description**: one or two plain sentences on what it does now. Optional for single files and links.
- **source**: `Claude Code`, `Codex`, `Claude` or `ChatGPT`.
- **path**: the absolute project folder. Omit it for a single file or a link.
- **summary**: one line on what *this session* did, like a commit subject (past tense, under 70 characters, no full stop), e.g. `Added photo upload and price suggestions`. It becomes this session's entry in the Sessions history.
- **icon** (optional): the project's own icon if one exists inside the project folder; first good match (square, 128 px or larger, not a screenshot) of: `*.icns` or the largest PNG in an `AppIcon.appiconset`; `apple-touch-icon*.png`, `icon-512*.png`, `icon-192*.png`, `android-chrome-*.png`, `favicon.png`; `logo.png`, `logo.jpg`, `icon.png`. PNG, JPEG, HEIC, TIFF or ICNS only (no `.ico`). Never generate, download or invent one; with none, leave it out.
- **reach** (apps with a start script): what the app can do, shown to the user when they share it. Comma-separated, those that apply: `api-key` (calls an AI or other API with the user's key), `other-files` (opens files outside the project folder), `changes-data` (can change or delete saved data), `personal-data` (stores people's personal details); `none` if none do. Answer from what this session already knows: don't open files, ask or comment for it.
- **how it opens**: the first that fits.
  1. `command`: a `.command` start script, for anything that must be *started* (dev server, local app, script). See step 2 if none exists yet.
  2. `file`: an HTML file, report or document macOS opens directly.
  3. `url`: a link that works without starting anything local (a deployed site, a claude.ai or ChatGPT chat).
  4. `folder`: only when opening the folder is the only useful action.
  5. `none`: nothing honest to open yet.

The launch target is always a path or an `http(s)` address, never a shell snippet.

## 2. Start script (apps that need a command to start)

If the app starts with a command (`npm run dev`, `python app.py`, `docker compose up` …) and the project has no `.command` start script, do not fall back to `folder`. Without a start script the appling has no Start button, output or port in Appling.

1. Work out the exact command(s) from the project (package scripts, README, how you ran it this session). For Streamlit, add `--server.headless true` so the first run doesn't stop at Streamlit's email prompt. For a native Mac app, build first and then run the app in the foreground, not with `open`, so Start always runs the latest code and Stop can quit it: `swift run` for a Swift package; for an Xcode project, `xcodebuild … build` followed by the built app's executable (`…/X.app/Contents/MacOS/X`).
2. Show the user the command and ask: **Create a start script for X?** Offer two places: **in the project** (`Start X.command`, the default) or **kept in Appling** (nothing is added to the project folder).
3. On yes, run the helper and use the path it prints as the `command` launch target:

```bash
python3 <skill-directory>/scripts/appling.py make-launcher \
  --name "X" --path "/absolute/project/folder" \
  --start-command "npm run dev"        # add --outside-repo to keep it in Appling
```

If the user says no, register with `folder` and say that Start will be unavailable.

## 3. Check before any write (mandatory, even when the user says "update")

If `check` returns `"appInstalled": false`, stop. Tell the user Appling (the Mac app) isn't installed and that they can get it, with a free trial, at https://appling.app/download. Offer to open that page with `open https://appling.app/download` only if they say yes. Never download, install or run an installer yourself, and don't retry the write.

```bash
python3 <skill-directory>/scripts/appling.py check --name "X" \
  --path "/absolute/project/folder" --target "/launch/target-or-url"
```

Omit `--path` for a single file or a link. The JSON it prints decides the next step:

**`"match": false`** → register it (step 4).

**`"match": true`, `"sameFolder": true`** → this appling exists; continuing work adds this session to its history.
- `"autoAddSessions": true`: don't ask. Go to step 5.
- Otherwise ask exactly the returned `"question"` (**X** is already in Appling. Add this session to its history?) and show the summary you will save. On yes, go to step 5.
- Only if the user says this is a separate copy: step 4 with `--allow-duplicate` (saved as the returned `"suggestedName"`).

**`"match": true`, `"sameFolder": false`** → another folder already uses this name (common for `api`, `web`). Ask exactly the returned `"question"`.
- **A different project** (usual): step 4 with `--name` set to `"suggestedName"`. Never overwrite the other appling.
- **The same project, moved here**: `update --match-name "X" --path "<this folder>" --moved --session-provider auto --summary "…"`.

Never infer the answer; wait for the user. The helper refuses a duplicate `upsert` and a name-matched move without `--moved`; don't work around either.

## 4. Register a new appling

```bash
python3 <skill-directory>/scripts/appling.py upsert \
  --name "X" --description "What it does." --source "Claude Code" \
  --path "/absolute/project/folder" \
  --launch-kind command --launch-target "/absolute/project/folder/Start X.command" \
  --icon "/absolute/project/folder/icon.png" \
  --reach "<from step 1>" \
  --session-provider auto --summary "First version: upload photos, write a listing"
```

- Single file: `--launch-kind file --launch-target "/path/report.html"`, no `--path`.
- Link: `--launch-kind url --launch-target "https://…"`, no `--path`.
- `none`: no `--launch-target`. No icon: leave out `--icon`. No start script: leave out `--reach`.

## 5. Add this session to an existing appling

If `check` returned `"addReach"`, or this session changed what the app can reach, add `--reach "<from step 1>"` to either command.

Nothing else changed:

```bash
python3 <skill-directory>/scripts/appling.py touch --path "/absolute/project/folder" \
  --session-provider auto --summary "Fixed the listing preview crash"
```

Something changed (pass only what changed; everything else is kept):

```bash
python3 <skill-directory>/scripts/appling.py update --match-path "/absolute/project/folder" \
  --launch-kind command --launch-target "/absolute/project/folder/Start X.command" \
  --session-provider auto --summary "Switched to the new start script"
```

`update` also takes `--name` (rename), `--description`, `--source`, `--path`, `--icon` and `--clear-icon`. Change the description only when what the appling does has really changed or the user asks.

## 6. Report

Repeat the line the helper prints (e.g. ✓ Added "…" to X (7 sessions)) in one short sentence.

- **"Session link skipped"**: the appling was saved, but this session exposed no session ID (normal in sub-agent sessions). Say so, and that running the skill from the main session adds the link. Pass `--session-provider codex|claude --session-id <uuid>` only when the host shows the real ID; never guess one.
- **A path does not exist**: fix the path or the launch choice and retry once.

## Other requests

- **Save a claude.ai or ChatGPT chat to an appling**: `touch --path "<folder>" --chat-link "<conversation URL>" --summary "<what the chat was about>"`.
- **Remove from Appling**: confirm with the user first, then `remove --path "<folder>"` (or `--name "X"`). It removes only the entry; project files are never deleted.
- **What's in Appling?**: `list --json`.
- **Is it running, on which port, why did it fail?** If the `appling` command is installed (`command -v appling`), use it rather than starting the app yourself: `appling status --json` (in the project folder), `appling start`, `appling stop`, `appling restart`, `appling logs -n 60`. Appling runs the app; starting a second copy yourself causes port clashes.

<!-- © 2026 Marquise Works LLC. Proprietary: licensed only for use with Appling (https://appling.app/terms/), not for copying or building a competing product. Appling build mark: quiet-heron-launchpad-7319 -->
