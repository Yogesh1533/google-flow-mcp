"""Playwright driver for Google Flow (flow.google.com).

Design notes
- One persistent Chrome profile, so you log in to Google once by hand.
- Every UI element is looked up through selectors.json candidates (role/name first,
  CSS last). When Google changes the UI, Claude can inspect the page with
  browser_snapshot and patch selectors with selectors_update. No code changes needed.
- New results are detected by diffing media URLs on the page before/after a submit.
- The composer must be in MANUAL mode (the "Agent" toggle off). Agent mode can spend credits on
  its own, so ensure_manual_composer() switches it off before any generation.

UI model (observed 2026-10-20, Pro plan; re-verify when things break)
- Composer: prompt textbox, "Add ingredients to the prompt box", "Agent" toggle,
  "Settings trigger" button (label = current settings), "Start generation".
- Settings popover = radio groups: Image/Video, Frames/Ingredients (video), aspect ratio,
  resolution and duration (Omni), outputs x1-x4, plus a "Select model family" menu and the line
  "Generating will use N credits" (total for all outputs).
- Ingredient/frame picker: asset list + "Upload media" + "Add to prompt".
- Results: tile thumbnails in the project grid; click one to open the editor, which has
  "Download media" (menu: GIF / 720p original / 1080p upscaled / 4K upscaled) and a Back button.
- Credit balance: "Account details" dialog ("940 Google Flow credits").
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any

from playwright.async_api import (
    BrowserContext,
    Locator,
    Page,
    async_playwright,
)

from . import config

log = logging.getLogger("flow_mcp.browser")

Candidate = dict[str, Any]

FLOW_HOSTS = ("flow.google.com", "labs.google")
_BLANK_URLS = ("about:blank", "chrome://newtab/", "chrome://new-tab-page/")


def is_flow_url(url: str) -> bool:
    return any(h in url for h in FLOW_HOSTS)


class FlowError(Exception):
    """A UI step failed. Message tells Claude how to recover."""


class RightsConsentNeeded(FlowError):
    """Flow is asking the USER to accept its 'Rights to use this image' terms. Never auto-accept."""


_RIGHTS_MSG = (
    "Flow is showing its 'Rights to use this image' consent dialog (Cancel / I agree). STOP. Do not "
    "click 'I agree' on your own: it is the user's legal acceptance. Tell the user what it says (they "
    "must have the rights to anything they upload and follow Google's Prohibited Use Policy) and ask "
    "if they agree. Only after an explicit yes: browser_click role=button name='^I agree$', close the "
    "picker (button 'Close'), then call flow_submit again with the same approved settings. If they "
    "say no: browser_click name='^Cancel$' and close the picker. No credits were spent."
)


def _hint(key: str) -> str:
    return (
        f"Could not find '{key}' in Flow's UI. Flow may have changed. "
        f"Call browser_snapshot to see the current page, then selectors_update('{key}', [...]) "
        f"with a working candidate, and retry."
    )


def _build(root: Page | Locator, c: Candidate) -> Locator:
    if "css" in c:
        return root.locator(c["css"])
    if "role" in c:
        kw: dict[str, Any] = {}
        if "name" in c:
            kw["name"] = c["name"]
            kw["exact"] = c.get("exact", False)
        elif "name_regex" in c:
            kw["name"] = re.compile(c["name_regex"], re.I)
        return root.get_by_role(c["role"], **kw)
    if "text" in c:
        return root.get_by_text(c["text"], exact=c.get("exact", False))
    if "regex" in c:
        return root.get_by_text(re.compile(c["regex"], re.I))
    raise FlowError(f"Bad selector candidate {c!r}: needs css, role, text or regex")


def _label_rx(label: str) -> str:
    """Regex matching an accessible name that STARTS with label (e.g. '360p 360p generates...')."""
    return rf"^\s*{re.escape(label)}(\s|$)"


def _clean(s: str) -> str:
    return " ".join((s or "").split())


_ICON_LEAD = re.compile(r"^(?:[a-z0-9]+(?:_[a-z0-9]+)+|image|videocam)\s+(?=\S)")
_ICON_TRAIL = re.compile(r"\s+(?:[a-z0-9]+(?:_[a-z0-9]+)+|info)$")


def _strip_icons(s: str) -> str:
    """Flow renders Material icons as ligature text ('volume_up Omni 1.1 Flash', 'crop_16_9 16:9',
    '360p info', 'Nano Banana 2.1 arrow_drop_down'). inner_text includes it, the accessible name
    does not, so drop it before showing or matching labels."""
    s = _clean(s)
    prev = None
    while prev != s:
        prev = s
        s = _ICON_LEAD.sub("", s)
        s = _ICON_TRAIL.sub("", s)
    return s


_CROP_NAMES = {"landscape": "4:3", "square": "1:1", "portrait": "3:4"}


def _pretty_label(s: str) -> str:
    """Readable version of the settings button text (icon names -> aspect ratios)."""
    s = re.sub(r"\bcrop_(\d+)_(\d+)\b", r"\1:\2", _clean(s))
    s = re.sub(r"\bcrop_(landscape|square|portrait)\b", lambda m: _CROP_NAMES[m.group(1)], s)
    return _strip_icons(s)


class FlowBrowser:
    def __init__(self) -> None:
        self._pw = None
        self.ctx: BrowserContext | None = None
        self.page: Page | None = None
        self.lock = asyncio.Lock()
        self.sel = config.load_selectors()
        self.last_asset_name: str | None = None  # Flow's title of the tile last downloaded

    # ---------- lifecycle ----------
    async def ensure(self) -> Page:
        if self.page and not self.page.is_closed() and self.ctx:
            return self.page
        config.ensure_dirs()
        if self._pw is None:
            self._pw = await async_playwright().start()
        if self.ctx is None:
            if not config.cdp_alive():
                if "FLOW_CDP_URL" in os.environ:
                    raise FlowError(f"Nothing is listening at {config.CDP_URL}. Start Chrome with "
                                    f"--remote-debugging-port or unset FLOW_CDP_URL.")
                try:
                    cmd = config.chrome_command([self.sel["flow_home_url"]])
                except RuntimeError as e:
                    raise FlowError(str(e))
                config.spawn_detached(cmd)
                for _ in range(60):
                    if config.cdp_alive():
                        break
                    await asyncio.sleep(0.5)
                else:
                    raise FlowError("Chrome didn't start in time. If a Chrome window is already open on the "
                                    "Flow Studio profile, close it and retry.")
            browser = await self._pw.chromium.connect_over_cdp(config.CDP_URL)
            self.ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            browser.on("disconnected", lambda *_: self._reset())
        pages = [p for p in self.ctx.pages if not p.is_closed()]
        # Reuse an existing Flow (or Google sign-in) tab if there is one. Otherwise open a NEW TAB in the
        # window that is already open. Never navigate a tab the user is using, never open a new window.
        wanted = [p for p in pages if is_flow_url(p.url)] or [p for p in pages if "accounts.google.com" in p.url]
        if wanted:
            self.page = wanted[0]
        else:
            blank = [p for p in pages if p.url in _BLANK_URLS]
            if blank:  # an empty new-tab page is safe to reuse
                self.page = blank[0]
                await self.page.goto(self.sel["flow_home_url"], wait_until="domcontentloaded")
            else:
                self.page = await self._open_tab(self.sel["flow_home_url"])
        return self.page

    async def _open_tab(self, url: str) -> Page:
        """Open `url` as a new tab in the browser's existing window via Chrome's /json/new endpoint
        (Playwright's ctx.new_page() can pop a separate window). Falls back to ctx.new_page()."""
        import urllib.request
        before = list(self.ctx.pages)

        def _put() -> None:
            req = urllib.request.Request(f"{config.CDP_URL}/json/new?{url}", method="PUT")
            urllib.request.urlopen(req, timeout=5).read()

        try:
            await asyncio.to_thread(_put)
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                new = [p for p in self.ctx.pages if p not in before and not p.is_closed()]
                if new:
                    return new[-1]
                await asyncio.sleep(0.3)
            log.warning("/json/new gave no new page within 10s; falling back to ctx.new_page()")
        except Exception as e:  # noqa: BLE001
            log.warning("/json/new failed (%s: %s); falling back to ctx.new_page()", type(e).__name__, e)
        page = await self.ctx.new_page()
        await page.goto(url, wait_until="domcontentloaded")
        return page

    def _reset(self) -> None:
        self.ctx = None
        self.page = None

    async def reconnect(self) -> Page:
        """Drop the CDP connection and attach again. Playwright points Chrome's download folder at a temp
        dir when it connects, and deletes that dir when it disconnects. Any other client that attaches in
        between (a helper script, a second tool) re-points the folder to its own dir and deletes it on
        exit, so downloads made through this long-lived connection come out as 0-byte files (diagnosed
        2026-10-22). Reconnecting right before a download makes our own folder the active one again."""
        old = self.ctx
        self._reset()
        if old is not None and old.browser is not None:
            try:
                await old.browser.close()  # only drops our connection, Chrome and its tabs stay open
            except Exception as e:  # noqa: BLE001
                log.warning("reconnect: closing the old CDP connection failed (%s)", e)
        return await self.ensure()

    def reload_selectors(self) -> None:
        self.sel = config.load_selectors()

    # ---------- element finding ----------
    def candidates(self, key_or_list: str | list[Candidate]) -> tuple[str, list[Candidate]]:
        if isinstance(key_or_list, str):
            val = self.sel.get(key_or_list)
            if not isinstance(val, list):
                raise FlowError(f"Selector key '{key_or_list}' missing or not a list in selectors.json")
            return key_or_list, val
        return "custom", key_or_list

    async def find(self, key_or_list, root: Page | Locator | None = None,
                   timeout: float = 8.0, required: bool = True) -> Locator | None:
        page = await self.ensure()
        root = root or page
        key, cands = self.candidates(key_or_list)
        deadline = time.monotonic() + timeout
        while True:
            for c in cands:
                try:
                    loc = _build(root, c)
                    n = await loc.count()
                except FlowError:
                    raise
                except Exception:
                    continue
                for i in range(min(n, 20)):
                    item = loc.nth(i)
                    try:
                        if await item.is_visible():
                            return item
                    except Exception:
                        pass
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(0.4)
        if required:
            raise FlowError(_hint(key))
        return None

    async def click(self, key_or_list, timeout: float = 8.0) -> None:
        el = await self.find(key_or_list, timeout=timeout)
        await el.click()

    async def _visible_texts(self, role: str, limit: int = 40) -> list[str]:
        page = await self.ensure()
        out: list[str] = []
        loc = page.get_by_role(role)
        for i in range(min(await loc.count(), limit)):
            item = loc.nth(i)
            try:
                if await item.is_visible():
                    t = _strip_icons(await item.inner_text()) or _strip_icons(
                        await item.get_attribute("aria-label") or "")
                    if t and t not in out:
                        out.append(t)
            except Exception:
                continue
        return out

    # ---------- status / navigation ----------
    async def status(self) -> dict:
        page = await self.ensure()
        signed_out = "accounts.google.com" in page.url or bool(
            await self.find("signed_out_markers", timeout=2, required=False))
        return {
            "browser": "open",
            "url": page.url,
            "title": await page.title(),
            "logged_in": not signed_out,
            "in_project": self.sel["project_url_fragment"] in page.url,
        }

    async def ensure_manual_composer(self) -> None:
        """Agent mode can generate (and spend credits) on its own, so always work in manual mode."""
        tog = await self.find("agent_toggle", timeout=4, required=False)
        if tog is not None:
            try:
                pressed = await tog.get_attribute("aria-pressed")
            except Exception:
                pressed = None
            if pressed == "true":
                await tog.click()
                await asyncio.sleep(0.8)
        await self.find("settings_button", timeout=10)

    async def open_project(self, flow_url: str | None) -> str:
        page = await self.ensure()
        if flow_url:
            if page.url.split("?")[0] != flow_url.split("?")[0]:
                await page.goto(flow_url, wait_until="domcontentloaded")
            await self.find("prompt_box", timeout=30)
            await self.ensure_manual_composer()
            return page.url
        await page.goto(self.sel["flow_home_url"], wait_until="domcontentloaded")
        st = await self.status()
        if not st["logged_in"]:
            raise FlowError("Not signed in to Google Flow. Ask the user to run the one-time login "
                            "(see README: `flow-mcp-login`), then retry.")
        await self.click("new_project_button", timeout=20)
        await page.wait_for_url(re.compile(re.escape(self.sel["project_url_fragment"])), timeout=30000)
        await self.find("prompt_box", timeout=30)
        await self.ensure_manual_composer()
        return page.url

    # ---------- settings popover ----------
    async def _popover_open(self) -> bool:
        page = await self.ensure()
        kinds = self.sel["kind_labels"]
        rx = re.compile("^(" + "|".join(re.escape(v) for v in kinds.values()) + ")$", re.I)
        loc = page.get_by_role("radio", name=rx)
        for i in range(min(await loc.count(), 6)):
            try:
                if await loc.nth(i).is_visible():
                    return True
            except Exception:
                pass
        return False

    async def _open_settings(self) -> None:
        if await self._popover_open():
            return
        await self.click("settings_button", timeout=8)
        for _ in range(10):
            if await self._popover_open():
                return
            await asyncio.sleep(0.3)
        raise FlowError("Settings popover did not open. " + _hint("settings_button"))

    async def _close_settings(self) -> None:
        page = await self.ensure()
        if not await self._popover_open():
            return
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.4)
        if await self._popover_open():
            # Escape only closed a sub-menu; press again, then toggle via the trigger.
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.4)
        if await self._popover_open():
            await self.click("settings_button", timeout=4)
            await asyncio.sleep(0.4)

    async def _radio(self, label: str) -> Locator | None:
        return await self.find([{"role": "radio", "name_regex": _label_rx(label)}], timeout=3, required=False)

    async def _radio_names(self) -> list[str]:
        return await self._visible_texts("radio")

    async def _click_radio(self, label: str) -> None:
        r = await self._radio(label)
        if r is None:
            live = await self._radio_names()
            raise FlowError(f"Option '{label}' not available in Flow's settings. Live radio options: {live}")
        try:
            if await r.is_checked():
                return
        except Exception:
            pass
        await r.click()
        await asyncio.sleep(0.4)

    async def _current_model(self) -> str:
        btn = await self.find("model_menu_button", timeout=5)
        return _strip_icons(await btn.inner_text())

    async def _model_menu_items(self) -> list[str]:
        btn = await self.find("model_menu_button", timeout=5)
        await btn.click()
        await asyncio.sleep(0.4)
        items = await self._visible_texts("menuitem")
        page = await self.ensure()
        await page.keyboard.press("Escape")
        await asyncio.sleep(0.3)
        await self._open_settings()  # in case Escape closed the whole popover
        return items

    async def _select_model(self, model: str) -> None:
        # Accept names with or without icon text / emoji ('volume_up Veo 3.1 - Fast', '🍌 Nano Banana 2.1').
        core = re.sub(r"^[^\w]+", "", _strip_icons(model))
        cur = await self._current_model()
        if core.lower() in cur.lower():
            return
        btn = await self.find("model_menu_button", timeout=5)
        await btn.click()
        await asyncio.sleep(0.4)
        m = re.escape(core)
        opt = await self.find([{"role": "menuitem", "name_regex": rf"^\W*{m}\s*$"},
                               {"role": "menuitem", "name_regex": m}], timeout=4, required=False)
        if opt is None:
            items = await self._visible_texts("menuitem")
            page = await self.ensure()
            await page.keyboard.press("Escape")
            raise FlowError(f"Model '{model}' not in Flow's model menu. Live models: {items}")
        await opt.click()
        await asyncio.sleep(0.6)
        await self._open_settings()

    async def select_mode(self, mode: str) -> None:
        """mode -> Image or Video kind (+ Frames/Ingredients tab for video), via selectors mode_map."""
        m = self.sel["mode_map"].get(mode)
        if not m:
            raise FlowError(f"Unknown mode '{mode}'. Known: {list(self.sel['mode_map'])}")
        await self._open_settings()
        await self._click_radio(self.sel["kind_labels"][m["kind"]])
        if m.get("tab"):
            await self._click_radio(self.sel["tab_labels"][m["tab"]])

    async def set_setting(self, key: str, value: str) -> None:
        """key: model | aspect_ratio | outputs | resolution | duration."""
        await self._open_settings()
        v = str(value).strip()
        if key == "model":
            await self._select_model(v)
        elif key == "aspect_ratio":
            await self._click_radio(v)
        elif key == "outputs":
            await self._click_radio(v if v.lower().startswith("x") else f"x{v}")
        elif key == "resolution":
            await self._click_radio(v)
        elif key == "duration":
            await self._click_radio(v if v.lower().endswith("s") else f"{v}s")
        else:
            raise FlowError(f"Unknown setting '{key}'")

    async def settings_label(self) -> str:
        btn = await self.find("settings_button", timeout=5)
        return _pretty_label(await btn.inner_text())

    async def _read_groups(self) -> list[dict]:
        """Every visible radiogroup in the popover as {options:[...], selected:...}."""
        page = await self.ensure()
        groups = []
        grp = page.get_by_role("radiogroup")
        for i in range(min(await grp.count(), 12)):
            g = grp.nth(i)
            try:
                if not await g.is_visible():
                    continue
                radios = g.get_by_role("radio")
                names, selected = [], None
                for j in range(await radios.count()):
                    r = radios.nth(j)
                    t = _strip_icons(await r.inner_text()) or _strip_icons(
                        await r.get_attribute("aria-label") or "")
                    if t:
                        names.append(t)
                        try:
                            if await r.is_checked():
                                selected = t
                        except Exception:
                            pass
                if names:
                    groups.append({"options": names, "selected": selected})
            except Exception:
                continue
        return groups

    async def read_options(self) -> dict:
        """Read the live option lists from Flow's settings popover for Image and Video (every
        video model). Restores the original kind/tab/model afterwards. Nothing is generated."""
        out: dict[str, Any] = {}
        try:
            await self._open_settings()
            start_groups = await self._read_groups()
            start_label = await self.settings_label()
            start_model = await self._current_model()
            out["current_settings"] = start_label
            kinds = self.sel["kind_labels"]
            for kind, label in kinds.items():
                await self._click_radio(label)
                entry: dict[str, Any] = {"model": await self._current_model(),
                                         "models": await self._model_menu_items(),
                                         "groups": await self._read_groups()}
                if kind.lower() == "video":
                    per_model = {}
                    for mdl in entry["models"]:
                        try:
                            await self._select_model(mdl)
                            per_model[mdl] = await self._read_groups()
                        except Exception as e:
                            per_model[mdl] = {"error": str(e)}
                    entry["groups_by_model"] = per_model
                out[kind] = entry
            # restore: kind, tab, model
            sel_kind = None
            for g in start_groups:
                if g["selected"] and g["selected"].lower() in {v.lower() for v in kinds.values()}:
                    sel_kind = g["selected"]
            if sel_kind:
                await self._click_radio(sel_kind)
            for g in start_groups:
                if g["selected"] and g["selected"].lower() in {v.lower() for v in self.sel["tab_labels"].values()}:
                    await self._click_radio(g["selected"])
            if start_model:
                await self._select_model(start_model)
        except Exception as e:
            out["error"] = str(e)
        finally:
            try:
                await self._close_settings()
            except Exception:
                pass
        return out

    # ---------- credits ----------
    @staticmethod
    def _num(x: str) -> int:
        return int(x.replace(",", ""))

    async def read_credits(self) -> dict:
        """Cost Flow shows for the CURRENT settings (popover line 'Generating will use N credits'),
        plus the account balance (Account details dialog). Opens and closes both; nothing is generated."""
        page = await self.ensure()
        label = await self.settings_label()
        cost, raw = None, None
        await self._open_settings()
        await asyncio.sleep(0.4)
        try:
            body = _clean(await page.locator("body").inner_text(timeout=4000))
        except Exception:
            body = ""
        for rx in self.sel["credit_cost_regexes"]:
            m = re.search(rx, body, re.I)
            if m:
                cost = self._num(m.group(1))
                raw = body[max(0, m.start() - 10): m.end() + 10]
                break
        await self._close_settings()

        balance = None
        acct = await self.find("account_button", timeout=4, required=False)
        if acct is not None:
            try:
                await acct.click()
                # The dialog opens first and the credit link fills in a moment later: poll for it.
                deadline = time.monotonic() + 10
                text = ""
                while balance is None and time.monotonic() < deadline:
                    await asyncio.sleep(0.7)
                    dlg = await self.find([{"role": "dialog"}], timeout=1, required=False)
                    scope = dlg if dlg is not None else page.locator("body")
                    text = _clean(await scope.inner_text(timeout=3000))
                    for rx in self.sel["credit_balance_regexes"]:
                        m = re.search(rx, text, re.I)
                        if m:
                            balance = self._num(m.group(1))
                            break
                if balance is None:
                    log.warning("balance not found in account dialog text: %r", text[:300])
            except Exception as e:
                log.warning("balance read failed: %s", e)
            finally:
                close = await self.find("account_close", timeout=2, required=False)
                if close is not None:
                    await close.click()
                else:
                    await page.keyboard.press("Escape")
                await asyncio.sleep(0.3)
        return {"cost": cost, "balance": balance, "raw": raw, "settings_label": label}

    # ---------- uploads / ingredients ----------
    async def _asset_names(self) -> list[str]:
        page = await self.ensure()
        lb = page.get_by_role("listbox", name=re.compile("asset", re.I))
        scope = lb if await lb.count() else page
        out = []
        opts = scope.get_by_role("option")
        for i in range(min(await opts.count(), 60)):
            try:
                out.append(_clean(await opts.nth(i).inner_text()) or _clean(
                    await opts.nth(i).get_attribute("aria-label") or ""))
            except Exception:
                out.append("")
        return out

    async def _picker_open(self) -> bool:
        return bool(await self.find("upload_option", timeout=0.5, required=False))

    @staticmethod
    def _norm_name(s: str) -> str:
        """Lowercase, collapse spaces, drop the '...' truncation marks Flow adds to long titles."""
        return re.sub(r"\s+", " ", (s or "").replace("…", " ").replace("...", " ")).strip().lower()

    @staticmethod
    def _sidecar_asset_name(path: Path) -> str | None:
        """Flow's own title for a file this server downloaded (flow_collect writes it to <file>.json)."""
        side = path.with_suffix(path.suffix + ".json")
        try:
            return json.loads(side.read_text(encoding="utf-8")).get("flow_asset_name") or None
        except Exception:
            return None

    async def _rights_dialog_visible(self) -> bool:
        page = await self.ensure()
        loc = page.get_by_role("dialog", name=re.compile(r"rights to use", re.I))
        try:
            for i in range(min(await loc.count(), 3)):
                if await loc.nth(i).is_visible():
                    return True
        except Exception:
            pass
        return False

    async def _raise_if_rights_dialog(self) -> None:
        """Leave the dialog open on purpose so the user's yes/no can be applied to it."""
        if await self._rights_dialog_visible():
            raise RightsConsentNeeded(_RIGHTS_MSG)

    async def _pick_existing(self, name: str) -> bool:
        """In the open picker, select an asset already in the Flow project by its Flow title and press
        'Add to prompt'. Returns False (nothing changed) when no asset matches, so the caller uploads."""
        page = await self.ensure()
        want = self._norm_name(name)
        if len(want) < 8:
            return False
        for tab in (None, "Images", "Videos"):  # None = whichever tab the picker opened on
            if tab:
                t = await self.find([{"role": "tab", "name_regex": rf"^{tab}$"}], timeout=1.5, required=False)
                if t is None:
                    continue
                await t.click()
                await asyncio.sleep(0.8)
            lb = page.get_by_role("listbox", name=re.compile("asset", re.I))
            scope = lb if await lb.count() else page
            opts = scope.get_by_role("option")
            for i in range(min(await opts.count(), 80)):
                opt = opts.nth(i)
                try:
                    raw = await opt.inner_text() or await opt.get_attribute("aria-label") or ""
                except Exception:
                    continue
                txt = self._norm_name(_strip_icons(raw))
                if len(txt) >= 8 and (txt.startswith(want) or want.startswith(txt)):
                    await opt.click()
                    await asyncio.sleep(1.0)
                    add = await self.find("picker_add_button", timeout=8)
                    await add.click()
                    await asyncio.sleep(1.2)
                    await self._raise_if_rights_dialog()
                    if await self._picker_open():
                        await page.keyboard.press("Escape")
                        await asyncio.sleep(0.4)
                    return True
        return False

    async def upload_into(self, slot_key, file_path: str) -> None:
        """Click a slot (ingredient / start / end frame), upload the file in the asset picker, select
        the new asset and press 'Add to prompt'. Files this server downloaded from Flow are picked from the
        project by name instead of re-uploaded. A real upload raises RightsConsentNeeded if Flow shows
        its rights dialog (observed 2026-10-20); the user must answer it, never Claude."""
        page = await self.ensure()
        from .studio import StudioError, safe_media_path
        try:
            path = safe_media_path(file_path)  # images/videos only, never arbitrary local files
        except StudioError as e:
            raise FlowError(str(e))
        slot = await self.find(slot_key, timeout=8)
        await slot.click()
        up = await self.find("upload_option", timeout=8)
        asset_name = self._sidecar_asset_name(path)
        if asset_name and await self._pick_existing(asset_name):
            return
        before = await self._asset_names()
        try:
            async with page.expect_file_chooser(timeout=12000) as fc_info:
                await up.click()
            chooser = await fc_info.value
            await chooser.set_files(str(path))
        except Exception:
            inputs = page.locator("input[type=file]")
            if await inputs.count() == 0:
                raise FlowError("No file picker opened from 'Upload media'. " + _hint("upload_option"))
            await inputs.last.set_input_files(str(path))
        # wait for the new asset to appear in the list (Recent sort puts it first)
        idx = None
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            await asyncio.sleep(1.5)
            await self._raise_if_rights_dialog()
            names = await self._asset_names()
            new = [i for i, n in enumerate(names) if n not in before]
            if new:
                idx = new[0]
                break
            if len(names) > len(before):
                idx = 0
                break
        if idx is None:
            raise FlowError("Uploaded file did not show up in Flow's asset list after 60s. "
                            "Take a browser_snapshot to see the picker state.")
        page = await self.ensure()
        lb = page.get_by_role("listbox", name=re.compile("asset", re.I))
        scope = lb if await lb.count() else page
        await scope.get_by_role("option").nth(idx).click()
        await asyncio.sleep(1.0)
        add = await self.find("picker_add_button", timeout=8)
        await add.click()
        await asyncio.sleep(1.2)
        await self._raise_if_rights_dialog()
        if await self._picker_open():
            await page.keyboard.press("Escape")
            await asyncio.sleep(0.4)

    # ---------- generation ----------
    async def media_srcs(self, kind: str | None = None) -> list[str]:
        """URLs of result media on the page. kind='image' keeps only image tiles, kind='video' only video
        tiles (observed 2026-10-22: video thumbnails are <img alt='Generated video thumbnail'> and scenes
        are <video>; image tiles are <img alt=\"Tile displaying a user's image\">). Without the filter an
        image job could pick up a video tile whose thumbnail URL rotated after the baseline."""
        page = await self.ensure()
        rows = await page.eval_on_selector_all(
            self.sel["result_media"],
            """els => els.map(e => ({src: e.currentSrc || e.src || '', tag: e.tagName.toLowerCase(),
                                     alt: e.alt || ''})).filter(r => r.src)""",
        )
        video_rx = re.compile(self.sel.get("media_video_alt_regex", r"video"), re.I)
        out = []
        for r in rows:
            is_video = r["tag"] in ("video", "source") or bool(video_rx.search(r["alt"]))
            if kind == "image" and is_video:
                continue
            if kind == "video" and not is_video:
                continue
            out.append(r["src"])
        return out

    async def pending_tiles(self) -> int:
        """How many tiles Flow is still generating (blurred placeholder with a loading percentage)."""
        page = await self.ensure()
        try:
            return await page.locator(self.sel.get("pending_tile_css", "flow-pending-tile")).count()
        except Exception:  # noqa: BLE001
            return 0

    async def error_count(self) -> int:
        page = await self.ensure()
        try:
            text = await page.locator("body").inner_text(timeout=5000)
        except Exception:
            return 0
        return len(re.findall(self.sel["error_regex"], text, re.I))

    async def latest_error_text(self) -> str | None:
        page = await self.ensure()
        loc = page.get_by_text(re.compile(self.sel["error_regex"], re.I))
        n = await loc.count()
        for i in range(n - 1, -1, -1):
            item = loc.nth(i)
            if await item.is_visible():
                return _clean(await item.inner_text())[:300]
        return None

    async def submit_prompt(self, prompt: str) -> None:
        await self._close_settings()
        box = await self.find("prompt_box", timeout=10)
        await box.click()
        await box.fill(prompt)
        btn = await self.find("submit_button", timeout=8)
        for _ in range(25):
            if await btn.is_enabled():
                break
            await asyncio.sleep(0.4)
        else:
            raise FlowError("Start generation button stayed disabled. A required input (frame/ingredient/"
                            "prompt) may be missing, or you may be out of credits. Take a browser_snapshot.")
        await btn.click()

    # ---------- scenes / Extend (observed 2026-10-21, Pro plan; re-verify when things break) ----------
    # Flow flow: project grid -> click a clip tile -> scene editor (timeline, 'Add clip' (+) button) ->
    # menu 'Add clip' / 'Extend (Veo 3.1 - Lite)' -> prompt box 'What happens next?' -> 'Start generation'.
    # Flow shows NO credit cost for Extend and creates/uses a scene ('Untitled Scene MM-DD HH:MM:SS').
    # 'Download scene' exports the whole scene as one file (no quality menu, observed 1280x720).
    async def _visible_all(self, key: str, timeout: float = 8.0) -> list[Locator]:
        """All visible matches for the first candidate of `key` that has any."""
        page = await self.ensure()
        _, cands = self.candidates(key)
        deadline = time.monotonic() + timeout
        while True:
            for c in cands:
                try:
                    loc = _build(page, c)
                    n = await loc.count()
                except FlowError:
                    raise
                except Exception:
                    continue
                vis: list[Locator] = []
                for i in range(min(n, 30)):
                    try:
                        if await loc.nth(i).is_visible():
                            vis.append(loc.nth(i))
                    except Exception:
                        pass
                if vis:
                    return vis
            if time.monotonic() >= deadline:
                raise FlowError(_hint(key))
            await asyncio.sleep(0.4)

    async def open_clip(self, title: str, index: int = 0) -> None:
        """From the project grid, open the editor of the clip/scene tile named `title` (exact name;
        `index` picks among tiles that share a name, 0 = first on the page)."""
        page = await self.ensure()
        _, base = self.candidates("clip_tile_group")
        found: Locator | None = None
        for c in base:
            loc = _build(page, {**c, "name": title, "exact": True})
            if await loc.count() > index:
                found = loc.nth(index)
                break
        if found is None:
            names = await self._visible_texts("group")
            raise FlowError(f"No clip or scene tile named {title!r} (index {index}) on the project page. "
                            f"Visible tiles: {names}. Names must match exactly.")
        await found.scroll_into_view_if_needed()
        try:
            opener = await self.find("clip_tile_open", root=found, timeout=5)
            await opener.click(timeout=4000)
        except Exception as e:  # noqa: BLE001
            # Scene tiles have a 'Scrub scene timeline' slider laid over the thumbnails, which swallows
            # clicks on them. Click the tile's top-left corner instead.
            log.info("clip thumbnail click failed (%s); clicking the tile corner", type(e).__name__)
            pos = self.sel.get("clip_tile_fallback_click") or {"x": 60, "y": 40}
            await found.click(position=pos, timeout=8000)
        await self.find("scene_done_button", timeout=20)

    async def scene_title(self) -> str:
        el = await self.find("scene_title", timeout=5, required=False)
        return _clean(await el.inner_text()) if el is not None else ""

    async def extend_clip(self, prompt: str, dry_run: bool = False) -> str:
        """In the open clip/scene editor: Add clip -> Extend -> type the prompt -> Start generation.
        Returns the scene title afterwards (Flow turns a lone clip into a new scene). dry_run stops
        before Start generation (nothing is generated) and closes extend mode."""
        page = await self.ensure()
        err_before = await self.error_count()
        btns = await self._visible_all("extend_add_clip_button", timeout=15)
        await btns[-1].click()  # a multi-clip scene has several '+'; extend the LAST clip
        item = await self.find("extend_menuitem", timeout=6)
        await item.click()
        box = await self.find("extend_prompt_box", timeout=10)
        await box.click()
        await box.fill(prompt)
        btn = await self.find("submit_button", timeout=8)
        for _ in range(25):
            if await btn.is_enabled():
                break
            await asyncio.sleep(0.4)
        else:
            raise FlowError("Start generation stayed disabled in extend mode. Take a browser_snapshot; "
                            "you may be out of credits or the clip may not support Extend.")
        if dry_run:
            ex = await self.find("extend_exit_button", timeout=3, required=False)
            if ex is not None:
                await ex.click()
            return await self.scene_title()
        await btn.click()
        # 'Creating scene...' overlay, then the scene editor.
        creating = page.get_by_text(re.compile(self.sel["scene_creating_regex"], re.I))
        await asyncio.sleep(2)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            try:
                if not await creating.first.is_visible():
                    break
            except Exception:
                break
            await asyncio.sleep(1.5)
        if await self.error_count() > err_before:
            raise FlowError("Flow reported an error after starting the extension: "
                            f"{await self.latest_error_text()}. Check browser_screenshot; credits may not have been spent.")
        return await self.scene_title()

    async def export_scene(self, dest: Path, timeout: float = 170.0) -> Path:
        """Click 'Download scene' and save the exported file to `dest`. Chrome attached over CDP puts
        downloads in a temp dir that is deleted unless something is waiting, hence expect_download."""
        page = await self.ensure()
        btn = await self.find("scene_download_button", timeout=10)
        if not await btn.is_enabled():
            raise FlowError("'Download scene' is disabled (Flow is still exporting or rendering). Try again shortly.")
        async with page.expect_download(timeout=int(timeout * 1000)) as di:
            await btn.click()
        dl = await di.value
        dest.parent.mkdir(parents=True, exist_ok=True)
        await dl.save_as(str(dest))
        return dest

    # ---------- downloads ----------
    async def _element_for_src(self, src: str) -> Locator | None:
        page = await self.ensure()
        loc = page.locator(self.sel["result_media"])
        for i in range(await loc.count()):
            el = loc.nth(i)
            try:
                if await el.evaluate("e => e.currentSrc || e.src") == src:
                    tag = await el.evaluate("e => e.tagName.toLowerCase()")
                    return el.locator("xpath=..") if tag == "source" else el
            except Exception:
                continue
        return None

    async def fetch_direct(self, src: str) -> tuple[bytes, str]:
        """Grab the media bytes the page is showing. For videos this is only a thumbnail, so it is
        used as a last resort for images."""
        page = await self.ensure()
        if src.startswith("http"):
            resp = await self.ctx.request.get(src)
            if not resp.ok:
                raise FlowError(f"Direct fetch failed: HTTP {resp.status}")
            return await resp.body(), resp.headers.get("content-type", "")
        b64, ctype = await page.evaluate(
            """async (u) => { const r = await fetch(u); const b = await r.blob();
                 const buf = await b.arrayBuffer(); let s = ''; const a = new Uint8Array(buf);
                 for (let i = 0; i < a.length; i += 0x8000) s += String.fromCharCode.apply(null, a.subarray(i, i + 0x8000));
                 return [btoa(s), b.type]; }""", src)
        return base64.b64decode(b64), ctype

    async def _wait_media_ready(self, page: Page, settle_s: float) -> None:
        """Give the editor time to load its media before the Download menu is used. The editor often has
        no <video> element we can see, so a fixed minimum wait is the real guard; if a visible <video>
        reports readyState >= 3 sooner, stop early. Never raises: the empty-file retry is the safety net."""
        deadline = time.monotonic() + settle_s
        await asyncio.sleep(3)
        while time.monotonic() < deadline:
            try:
                ready = await page.evaluate(
                    "() => [...document.querySelectorAll('video')]"
                    ".some(x => x.offsetParent !== null && x.readyState >= 3)")
            except Exception:  # noqa: BLE001
                return
            if ready:
                await asyncio.sleep(2)
                return
            await asyncio.sleep(1)

    async def download_via_ui(self, src: str, quality: str, dest_no_ext: Path) -> Path:
        """Open the result tile's editor and use Flow's own 'Download media' menu."""
        page = await self.reconnect()
        el = await self._element_for_src(src)
        if el is None:
            raise FlowError("Result tile not found on page any more (scrolled away or project changed).")
        await el.scroll_into_view_if_needed()
        self.last_asset_name = None
        try:  # the tile's group is named with Flow's title; the asset picker lists the same title
            grp = el.locator("xpath=ancestor::*[@role='group'][1]")
            if await grp.count():
                self.last_asset_name = _clean(await grp.first.get_attribute("aria-label") or "") or None
        except Exception:
            pass
        await el.click()
        try:
            label = self.sel["download_options"].get(quality.lower(), quality)
            waits = (6, 30, 60, 90)  # an empty file also happens when Flow is still finishing the clip
            for attempt, settle in enumerate(waits):
                # Let the editor finish loading the media first: clicking the menu too early produced
                # 0-byte downloads (observed 2026-10-22; ~3s was not enough for some clips, 12s was).
                await self._wait_media_ready(page, settle)
                btn = await self.find("download_button", timeout=20)
                async with page.expect_download(timeout=300_000) as dl_info:
                    await btn.click()
                    opt = await self.find([
                        {"role": "menuitem", "name_regex": re.escape(label)},
                        {"role": "option", "name_regex": re.escape(label)},
                        {"role": "button", "name_regex": re.escape(label)},
                    ], timeout=8, required=False)
                    if opt is None:
                        items = await self._visible_texts("menuitem")
                        await page.keyboard.press("Escape")
                        raise FlowError(f"Download option '{label}' not in Flow's menu. Live options: {items}")
                    if await opt.is_disabled():
                        await page.keyboard.press("Escape")
                        raise FlowError(f"Download option '{label}' is disabled (4K needs the Ultra plan).")
                    await opt.click()
                dl = await dl_info.value
                suffix = Path(dl.suggested_filename).suffix or ".mp4"
                out = dest_no_ext.with_suffix(suffix)
                await dl.save_as(str(out))
                if out.exists() and out.stat().st_size > 0:
                    return out
                log.warning("download of %s came back empty (attempt %d), retrying", quality, attempt + 1)
                out.unlink(missing_ok=True)
            raise FlowError(f"Flow's {quality} download came back empty {len(waits)} times. The clip is still "
                            "in Flow; call flow_collect again later.")
        finally:
            back = await self.find("back_button", timeout=4, required=False)
            if back is not None:
                try:
                    await back.click()
                    await self.find("prompt_box", timeout=15, required=False)
                except Exception:
                    pass

    # ---------- low-level fallback ----------
    async def snapshot(self, max_chars: int = 15000) -> str:
        page = await self.ensure()
        snap = await page.locator("body").aria_snapshot()
        return snap[:max_chars] + ("\n...[truncated]" if len(snap) > max_chars else "")

    async def screenshot(self) -> bytes:
        """JPEG bytes of the page. Playwright's page.screenshot can stall waiting for web fonts (Flow loads
        icon fonts) or fail over a CDP attach, so on any failure fall back to raw CDP
        Page.captureScreenshot, which does not wait for fonts."""
        page = await self.ensure()
        errors: list[str] = []
        # Don't steal the user's focus unless needed. A hung capture (observed 2026-10-20: fonts load, then
        # the capture itself times out) means Chrome isn't painting the tab (window hidden / behind /
        # another Space). Only then raise the tab and retry once.
        for attempt in (1, 2):
            if attempt == 2:
                try:
                    await asyncio.wait_for(page.bring_to_front(), 5)
                    await asyncio.sleep(0.5)
                except Exception as e:  # noqa: BLE001
                    log.warning("bring_to_front failed: %s: %s", type(e).__name__, e)
            try:
                # scale='css' = 1x instead of Retina 2x, JPEG q70: keeps it far below the tool-result size
                # cap (a 2x PNG was 3.5 MB and got rejected as too large).
                return await page.screenshot(type="jpeg", quality=70, scale="css", timeout=6000,
                                             animations="disabled")
            except Exception as e:  # noqa: BLE001
                errors.append(f"page.screenshot #{attempt}: {type(e).__name__}: {str(e).splitlines()[0]}")
                log.warning("page.screenshot failed (%s)", errors[-1])
        # raw CDP: first normal capture, then capture straight from the view (works when not painting)
        for from_surface in (True, False):
            cdp = None
            try:
                cdp = await self.ctx.new_cdp_session(page)
                res = await asyncio.wait_for(
                    cdp.send("Page.captureScreenshot", {"format": "jpeg", "quality": 70,
                                                        "fromSurface": from_surface}), 12)
                log.info("CDP captureScreenshot ok (fromSurface=%s)", from_surface)
                return base64.b64decode(res["data"])
            except Exception as e:  # noqa: BLE001
                errors.append(f"CDP fromSurface={from_surface}: {type(e).__name__}: {e}")
                log.warning("CDP capture failed (%s)", errors[-1])
            finally:
                if cdp is not None:
                    try:
                        await asyncio.wait_for(cdp.detach(), 3)
                    except Exception:  # noqa: BLE001
                        pass
        raise FlowError("Screenshot failed. " + " | ".join(errors) +
                        " Is the Flow Chrome window minimised or on another Space? Bring it to the front.")
