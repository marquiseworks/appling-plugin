# Appling skill for Claude Code

Save what you make in Claude Code to [Appling](https://appling.app), a Mac launcher for your AI-built apps.
Run `/appling:appling` in a project and it shows up in Appling as a one-click app, with a link back to the session that built it.
It also saves single files, like an HTML report, and links.

**Requires the Appling app for Mac** (macOS 13+, [download](https://appling.app/download)). Free for 7 days, then $19 once.

## Try it

- `/appling:appling` to save the project you're working on.
- `/appling:appling save the report you just made`
- `/appling:appling update the description`
- `/appling:appling remove this one`

## What it touches

It only runs when you ask, and only for the current session's project. It reads that project folder and this session's
ID (for the link back), and saves the entry to Appling's data folder on your Mac. It makes no network requests.

## Install

```
/plugin marketplace add marquiseworks/appling-plugin
/plugin install appling@appling
```

## More

- Setup guide: [appling.app/docs/connect-claude-code](https://appling.app/docs/connect-claude-code)
- Privacy: [appling.app/privacy](https://appling.app/privacy)
- Support: support@appling.app

© Marquise Works LLC. See [LICENSE](LICENSE).
