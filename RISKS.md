# Risks, plainly

Read this once before you use Flow Studio.

## 1. Google account risk
This tool drives Google Flow through its web page. Google does not offer that as a supported integration. I could
not find a Google rule that names this exact use, and I cannot promise Google will not object. If Google restricts
an account that automates Flow, that risk is yours. Practical steps: keep the pace human (the tool never batches
dozens of jobs), do not use an account you cannot afford to lose, and stop if Google shows verification prompts.

## 2. Credits
Generating costs Flow credits. Layers of protection, from strongest to weakest:
- Hard caps in code: `FLOW_MAX_CREDITS_PER_JOB` (default 100) and `FLOW_MAX_CREDITS_PER_SESSION` (default 300).
- The server reads the live price from Flow and refuses when it differs from the price you approved or exceeds your balance.
- An Accept/Decline prompt before each submit, in MCP clients that can show one. Set `FLOW_CONFIRM=strict` to refuse
  to generate in clients that cannot.
- Claude must quote the price and get your yes in chat first.
The tool also keeps Flow's composer in manual mode so the built-in Agent cannot spend credits on its own. A change to
Flow's page could still make a price unreadable; the tool then asks you before it proceeds.

## 3. What the software touches on your computer
- It starts Google Chrome with a separate profile in `FlowStudio/.browser-profile` and a debug port on `127.0.0.1`
  (default 9333). Your everyday Chrome profile is never used.
- **That profile contains your Google login. Treat the folder like a password:** do not sync, zip, share or commit it.
- While that Chrome runs, any program on the same computer can control it through the debug port. Avoid it on shared
  or untrusted machines.
- The server's own network calls are: `127.0.0.1` for the debug port, and one licence check at startup (your licence key and
  the listing name go to the MCP Marketplace licence service; an approval is cached in your system temp folder for
  24 hours). Chrome talks to Google. The installer downloads packages from PyPI once.
- It reads only image and video files you point it at, and writes only inside the FlowStudio folder. It reads no
  secrets and no browser data outside its own profile, apart from your own licence key in `MCP_LICENSE_KEY`.
- The files it uses are plain Python, readable in the package. `base64` is used to decode screenshots and media bytes
  returned by Chrome's debug protocol.

## 4. Prompt injection
Claude reads text from web pages and from your files. A hostile prompt hidden in that text could try to steer Claude
into spending credits. The hard caps, the price check and the confirmation prompt exist for this reason. Do not
disable them to save a click.

## 5. Fragility
Flow's page changes without notice. The tool keeps every page element in `selectors.json` and gives Claude tools to
repair it, but a big redesign can break features for days. English Flow UI only; other interface languages are untested.

## 6. What has and has not been verified
- Real Google Flow (images, video, Extend, 1080p and 2k downloads, headless mode): verified by the author on macOS, October 2026.
- Automated tests (about 50): Linux, with MCP SDK v1 and v2, including a real Chrome launch against a mock page.
- Windows: code paths are covered by tests and a CI workflow that runs on Windows. A full run against real Flow on
  Windows has not been done by the author. Tell me what you find.
