# Flow Studio MCP

Lets Claude write, plan and produce short films, ads and image sets in your own Google Flow. Claude writes the
script and keeps characters consistent. Flow renders with your own credits. Files land in a FlowStudio folder on
your computer. Works on Windows, macOS and Linux.

Flow is driven through its web page, which Google does not support as an integration. Read RISKS.md before you start.

## What you need

| Need | Notes |
|---|---|
| Python 3.10 or newer | python.org on Windows, `brew install python` on macOS |
| Google Chrome | The installer checks for it |
| A Google account with Flow access | Google AI Pro or Ultra. 1080p works on Pro, 4K needs Ultra |
| An MCP client | Claude Desktop or Claude Code |
| Internet for the install | The installer pulls packages from PyPI once |

ffmpeg comes bundled through a Python package, so you do not install it yourself.

## Install

Open a terminal in this folder and run:

```
python install.py
```

On Windows use `py install.py` if `python` is not found. The installer creates a private `.venv` here, installs the
dependencies, runs a health check and prints the exact commands and config block for your system. It changes nothing
outside this folder. Add `--write-config` if you want it to merge the Claude Desktop entry for you (it asks first and
keeps a backup).

Then:

0. Put your licence key (starts with `mcp_live_`, from your MCP Marketplace purchases) in the `MCP_LICENSE_KEY` entry of the
   config block. Without a valid key the server prints why and exits. Treat the key like a password.
1. Sign in to Google once. Run the login command the installer printed (`python -m flow_mcp.login` using the
   `.venv` Python). A normal Chrome window opens. Sign in, open Flow once, come back and press Enter.
2. Add the server to your client. Claude Desktop: paste the printed block into its config file, then fully quit and
   reopen the app. Claude Code: run the `claude mcp add ...` line the installer printed.
3. Ask Claude: "Run flow_status". It should report that you are signed in.

Check your setup any time with `python -m flow_mcp.doctor` (read-only).

## Use it

Talk to Claude. For example:

> Plan a 45 second vertical ad for my coffee brand. Write the script, create the barista as a character, then make
> a reference image for her.

For every generation Claude asks for the mode, model, aspect ratio and number of outputs, shows you the credit cost
and your balance, and waits for your yes. Then it submits, collects and saves the files. It keeps characters
consistent with reference images and joins clips with ffmpeg.

If you installed this as a skill (SKILL.md), Claude already knows this workflow and the safety rules.

## Spend protection

| Setting | Default | Effect |
|---|---|---|
| `FLOW_MAX_CREDITS_PER_JOB` | 100 | Refuses any single generation above this many credits |
| `FLOW_MAX_CREDITS_PER_SESSION` | 300 | Refuses once this many credits were approved since the server started |
| `FLOW_CONFIRM` | auto | `auto` shows an Accept/Decline prompt when your client supports it. `strict` refuses to generate without one. `off` never prompts |

Set `0` to remove a cap. Set variables in the `env` block of your MCP config.

## Files

```
FlowStudio/
  projects/<name>/   script.md  shotlist.json  images/  videos/  frames/  exports/
  characters/<name>/ character.json  refs/
  selectors.json     the map of Flow's buttons, which Claude can repair
  .browser-profile/  your Google login (keep it private)
```

Every saved file has a `.json` next to it with the prompt and settings that made it.

## When Flow changes its page

Claude reads the page, finds the new button and updates `selectors.json`. No code changes needed. Big redesigns can
still break things for a while.

## Other settings

`FLOW_STUDIO_HOME`, `FLOW_CHROME_PATH`, `FLOW_CDP_PORT`, `FLOW_HEADLESS` (set to 0 to watch the Chrome window) and
`FLOW_FFMPEG`. Problems: see `references/troubleshooting.md`.

## What was tested

Real Google Flow was tested on macOS in October 2026 (images, video, Extend, 1080p and 2k downloads, headless mode).
Automated tests run on Linux against two generations of the MCP SDK, including a real Chrome launch against a mock
page. A GitHub Actions workflow runs the same tests on Windows and macOS. A full run against real Flow on Windows
has not been done yet.

Flow's English interface is the only one tested.

## Licence

Paid software, sold on MCP Marketplace. One licence key per person; see LICENSE. Version 1.0.0 was released under MIT and
keeps those terms; later versions are under this licence. Read RISKS.md before use.

Support: use the contact on the MCP Marketplace listing.
