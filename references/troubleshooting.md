# Troubleshooting

- **Run the check first:** `python -m flow_mcp.doctor` (from the install folder's virtual environment). It is read-only.
- **"Couldn't sign you in" in Google:** quit every Chrome window using the Flow profile, run `python -m flow_mcp.login`
  again. Chrome is started as a normal browser with a debug port, which Google accepts.
- **"Browser context management is not supported" on attach:** another program holds the debug port. Set
  `FLOW_CDP_PORT` to a free port, or find the program: `netstat -ano | findstr 9333` (Windows),
  `lsof -nP -iTCP:9333 -sTCP:LISTEN` (macOS/Linux).
- **Chrome not found:** set `FLOW_CHROME_PATH` to the full path of chrome.exe / Google Chrome / google-chrome.
- **ffmpeg missing:** the installer adds a bundled one. Otherwise `pip install imageio-ffmpeg` in the server's
  environment or set `FLOW_FFMPEG`.
- **Tool call times out after 60 s in the client:** collect calls return `pending` after about 50 s. Call again.
- **Blocked: over_job_cap / session_cap:** deliberate limits. Raise `FLOW_MAX_CREDITS_PER_JOB` /
  `FLOW_MAX_CREDITS_PER_SESSION` in the server environment, or restart the server for a new session.
- **Blocked: cost_mismatch:** Flow's live price differs from what was approved. Re-quote, ask again.
- **Empty or duplicate downloads:** guarded automatically; files move to `_misdownloads/`. Call `flow_collect` again.
- **UI changed / "Could not find ...":** see "When Flow's UI changes" in SKILL.md. Logs: `FlowStudio/flow_mcp.log`.
- **CAPTCHA / verification:** handle it yourself in the Chrome window (`FLOW_HEADLESS=0`). Claude will not.
