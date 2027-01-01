# MCP plugin list

A short list of [MCP](https://modelcontextprotocol.io) servers, each published by the service itself. Apps can read it from one file, [`plugins.json`](plugins.json).

## The format

The file has a `version`, now `1`, and a list of `plugins`. Each plugin has:

| Field | Meaning |
|---|---|
| `slug` | A unique short name: lowercase letters and digits, joined by single `-` or `_` |
| `name`, `publisher`, `description` | Text to show. The descriptions are written for this list |
| `docs_url` | The service's own page that shows this address or package |
| `url` | The address of a hosted server, always `https` |
| `command`, `args` | For a server that runs on your computer: `npx` or `uvx`, with one exact package version. A plugin has these or `url`, never both |
| `auth_type` | `none`, or `oauth` if you have to sign in |
| `scopes` | Only for `oauth`: the permissions to ask for, read-only where the service offers that |
| `note` | Optional. One line to read before connecting |

## Check the list

You need Python 3.11 or later, and nothing else.

```bash
python3 check_plugins.py                 # the format and the rules, offline
python3 check_plugins.py --live          # also ask each service
python3 -m unittest test_check_plugins   # the checker's own tests
```

The live check never registers an app and never signs in. It marks each plugin as one of these:

- **ok**: the service and its docs page still match the entry.
- **changed**: the entry looks wrong now.
- **could not check**: the service was down, refused or too slow, so nothing is known.

It shows that an address is right, not that a plugin's tools work.

## Changes

Every change is a pull request, and it has to pass the offline check. To suggest a plugin or report a wrong entry, open an issue with a link to the service's own page.

To add an entry, edit `plugins.json`, then run both checks. If its hosts are new, also add them to the allowed hosts of the monthly task.

Once a month a Claude Code scheduled task runs the live check, following [`monthly-task.md`](monthly-task.md). It opens a pull request only when an entry needs changing, and it never merges. `.claude/settings.json` blocks the most likely mistakes, such as merging or editing the checker, in a Claude Code session opened on this repo alone. It is a second safeguard: what protects the list is the owner reading each pull request.
