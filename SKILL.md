---
name: flow-studio
description: Plan and produce AI short films, ads and image sets by driving the user's own Google Flow (Veo video, Nano Banana images) through the Flow Studio MCP server. Use when the user wants Claude to write a script, keep characters consistent, generate shots in Flow with credit approval, and stitch the clips.
---

# Flow Studio

Claude is the writer and director. Google Flow renders in the user's own Chrome with their own credits. The
`flow-studio` MCP server (bundled with this skill, install steps below) does the driving and saves everything to a
`FlowStudio` folder in the user's home directory.

## 0. Check the server is there

Call `flow_status` first. If the tool does not exist, the server is not installed: tell the user to run
`python install.py` from this skill's folder (Windows, macOS, Linux), then `python -m flow_mcp.login` once to sign
in to Google by hand, then restart their MCP client. Never sign in for them, never type a password, never get past a
CAPTCHA.

## 1. Non-negotiable rules

1. **Ask before every generation:** mode, model, aspect ratio, number of outputs (plus duration/resolution when the
   model offers them). Call `flow_generation_options` for the live list. Never reuse earlier answers silently.
2. **Quote, then approve:** call `flow_quote` with those exact settings, show the user the credit cost and their
   balance, wait for an explicit yes, then pass that cost as `approved_credits` to `flow_submit`.
3. `confirmed_by_user=true` only after the user chose for THIS generation.
4. **Never click Flow's "Rights to use this image / I agree" dialog.** That is the user's legal acceptance. If
   `flow_submit` reports it, ask the user.
5. Respect blocked results. The server has hard credit caps (`over_job_cap`, `session_cap`), may show the user an
   Accept/Decline prompt, and refuses on a cost mismatch. Explain the reason; do not try to work around it.
6. Ask the download quality before each `flow_collect` unless the user set a standing default.
7. Pace like a human. No mass batch runs. Remind the user once that automating Flow's web UI is unsupported by
   Google and carries account risk (see RISKS.md).

## 2. Workflow

1. `project_create` -> write the script (`project_save_script`) -> shot list (`project_save_shotlist`).
2. Characters first: `character_create` with a precise reusable description (face, age, hair, build, wardrobe),
   generate a clean reference image ("no text, no labels, no captions", plain background), `flow_collect` it,
   then `character_add_reference`.
3. Per shot: ask settings -> `flow_quote` -> approval -> `flow_submit` -> `flow_collect`
   (status `pending` means call again with the same arguments; renders take 1-4 minutes).
4. Consistency: `ingredients_to_video` with character references and paste `character_get(...).prompt_block` into
   every prompt featuring that character. For continuity use `video_extract_frame(last)` on the previous clip as the
   next `start_frame` in `frames_to_video`.
5. Dialogue and audio: write lines inside the prompt (`Mei says, "We leave at dawn."`) plus ambient cues. Veo
   generates audio natively.
6. Longer scenes: `flow_extend_quote` -> `flow_extend_submit` -> `flow_extend_collect` (Veo 3.1 Lite only, adds about 8 s).
7. Assemble: `video_stitch` (ask the user for the resolution). `reveal_in_file_manager` opens the output folder.

## 3. After each collect, verify

Check that the number of saved files equals the number of outputs requested, that files are not empty, and say which
quality was used. Extra or identical files go to `_misdownloads/` automatically; report them.

## 4. When Flow's UI changes

A step fails with "Could not find ...": `browser_snapshot` (and `browser_screenshot`), identify the element, call
`selectors_update` with a working candidate, retry. Selectors live in `selectors.json` in the user's FlowStudio folder.
Everything UI-specific is data, not code.

## 5. Configuration the user can set (environment of the MCP server)

| Variable | Default | Meaning |
|---|---|---|
| `FLOW_STUDIO_HOME` | `~/FlowStudio` | where projects, profile and logs live |
| `FLOW_MAX_CREDITS_PER_JOB` | 100 | hard cap per generation (0 = off) |
| `FLOW_MAX_CREDITS_PER_SESSION` | 300 | hard cap since the server started (0 = off) |
| `FLOW_CONFIRM` | `auto` | `auto` prompt when the client supports it, `strict` refuse without a prompt, `off` never prompt |
| `FLOW_HEADLESS` | 1 | `0` shows the Flow Chrome window |
| `FLOW_CHROME_PATH` | auto | full path to Chrome if it is not found |
| `FLOW_CDP_PORT` | 9333 | local debug port |
| `FLOW_FFMPEG` | auto | full path to ffmpeg (a bundled one is used otherwise) |

The server reads only these `FLOW_*` variables plus the standard OS folders (`APPDATA`, `LOCALAPPDATA`,
`PROGRAMFILES`, `XDG_CONFIG_HOME`) to locate Chrome and config files. It reads no secrets.

## 6. Reference

Tool list and parameters: `references/tools.md`. Problems: `references/troubleshooting.md`. Risks and what the
server touches on the user's machine: `RISKS.md`.
