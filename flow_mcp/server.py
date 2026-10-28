"""Flow Studio MCP server: Claude plans, Google Flow renders, files land in ~/FlowStudio."""
from __future__ import annotations

import asyncio
import functools
import json
import logging
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Annotated, Literal, Optional
from urllib.parse import urlsplit

from pydantic import BaseModel

try:  # MCP Python SDK v2
    from mcp.server.mcpserver import Context, Elicit, MCPServer as _Server, Image, Resolve
    from mcp.server.mcpserver.exceptions import ToolError
    _SDK_V2 = True
except ImportError:  # MCP Python SDK v1
    from mcp.server.fastmcp import Context, FastMCP as _Server, Image
    _SDK_V2 = False

from . import config, licensing, studio
from .browser import FlowBrowser, FlowError

log = logging.getLogger("flow_mcp")

Mode = Literal["text_to_video", "frames_to_video", "ingredients_to_video", "create_image", "image_to_image"]
IMAGE_MODES = {"create_image", "image_to_image"}
VIDEO_QUALITIES = {"original", "720p", "1080p", "4k", "gif"}
IMAGE_QUALITIES = {"original", "1k", "2k", "4k"}

INSTRUCTIONS = """
Flow Studio drives the user's own Google Flow (flow.google.com) in a Chrome window on their computer
(Windows, macOS or Linux). Claude is the writer/director; Flow renders; files are saved in the FlowStudio folder
in the user's home directory.

WORKFLOW
1. Plan: project_create -> write the script (project_save_script) -> break it into shots
   (project_save_shotlist). Claude writes all scripts, dialogue and prompts.
2. Characters first: character_create with a precise, reusable description (face, age, hair,
   build, skin, wardrobe). Generate a clean reference (create_image, plain background,
   front-facing, full body or mid shot), collect it, then character_add_reference.
3. Shots: use ingredients_to_video with the characters' reference images for consistency,
   and paste character_get(...).prompt_block verbatim into every prompt featuring them.
   For shot-to-shot continuity use video_extract_frame(last) on the previous clip and feed it
   as start_frame in frames_to_video.
4. Dialogue/audio: write dialogue in the prompt like: Mei says, "We leave at dawn." plus
   ambient sound cues. Veo generates audio natively.
5. Assemble with video_stitch.

MANDATORY: ASK EVERY TIME
Before EVERY flow_submit, ask the user to choose: mode, model, aspect ratio, and number of
outputs (plus duration and resolution when the model offers them, they change the cost). Show
the choices (call flow_generation_options for the live list). Before EVERY
flow_collect, ask which download quality they want. Never reuse earlier answers silently and
never pick defaults yourself. Only set confirmed_by_user=true after the user answered for
this specific generation.

SPEND LIMITS: the server enforces hard caps (FLOW_MAX_CREDITS_PER_JOB, FLOW_MAX_CREDITS_PER_SESSION) and, in clients
that support it, shows the user an Accept/Decline prompt before every submit. A blocked result explains which limit
was hit: tell the user, never try to get around it.

CREDITS: after the user picks settings and BEFORE flow_submit, call flow_quote with those exact
settings. Show the user the credits this generation will spend and their remaining balance,
and wait for an explicit yes. Then pass that number as approved_credits to flow_submit. If
flow_submit reports the cost changed, show the new cost and ask again. If the cost can't be
read from Flow, say so and only proceed if the user explicitly accepts an unknown cost
(approved_credits=-1).

EXTEND (add 8 seconds to an existing clip): flow_extend_quote -> flow_extend_submit -> flow_extend_collect.
Extend only runs on Veo 3.1 - Lite, inherits the clip's aspect ratio and makes 1 output. Flow shows NO
credit cost for it: the quote uses credit_estimates['extend|Veo 3.1 - Lite'] if set, otherwise the cost is
unknown and needs the user's explicit OK (approved_credits=-1). Still ask the user first: which clip
(exact name as shown in Flow), what happens in the extra seconds (prompt), and tell them the aspect ratio/
model/outputs are fixed. flow_extend_collect exports the whole scene (clip + extension) as one file; Flow's
scene export has no quality menu (observed 1280x720), so tell the user that before collecting and use
download_quality='scene_export'. The result reports credits_spent (balance before minus after): tell the
user, and offer to save it as credit_estimates['extend|Veo 3.1 - Lite'] so future quotes show a cost.

UPLOAD CONSENT: uploading a file can make Flow show a 'Rights to use this image' dialog (Cancel / I agree).
That is the USER's legal acceptance. Never click 'I agree' yourself. flow_submit then returns an error
saying so (nothing spent): ask the user, and only after an explicit yes click it and re-run. Files
collected by this server are picked from the Flow project by name, so they normally need no upload.

WHEN THE UI CHANGES
If a step fails with "Could not find ...": call browser_snapshot (and browser_screenshot if
needed), work out the right element, call selectors_update with a working candidate, retry.
Low-level browser_* tools exist for anything the high-level tools don't cover (e.g. jump-to). Never type passwords or sign in for the user: if signed out, ask them to run
the login helper. If a CAPTCHA or verification appears, stop and ask the user to handle it.
""".strip()

# =====================================================================
# Spend safety (hard caps + human confirmation)
# =====================================================================
UNKNOWN_COST_ASSUMED = 25  # credits counted toward the session cap when the user accepted an unknown cost
_spent_this_session = 0


class _SpendApproval(BaseModel):
    """Empty form: the user's Accept is the approval, Decline/Cancel/Esc refuses."""


def _client_can_elicit(ctx) -> bool:
    """True if the connected MCP client declared the elicitation capability (SDK v2 and v1)."""
    try:
        caps = getattr(ctx, "client_capabilities", None)
        if caps is None:
            caps = ctx.session.client_params.capabilities
        return getattr(caps, "elicitation", None) is not None
    except Exception:  # noqa: BLE001
        return False


def _spend_message(mode: str, model: str, aspect_ratio: str, outputs: int, approved_credits: int, prompt: str) -> str:
    cost = "an UNKNOWN number of credits" if approved_credits == -1 else f"{approved_credits} credits"
    snippet = prompt.strip().replace("\n", " ")
    snippet = snippet[:280] + ("..." if len(snippet) > 280 else "")
    return (f"Flow Studio wants to spend {cost} in your Google Flow.\n"
            f"{mode} | {model} | {aspect_ratio} | x{outputs}\nPrompt: {snippet}\n\n"
            "Accept to generate. Decline to cancel (nothing is spent).")


def _gate_decision(can_elicit: bool) -> str:
    """'ask' = show the prompt, 'skip' = no prompt needed/possible, 'refuse' = strict mode without a prompt."""
    mode = config.CONFIRM_MODE
    if mode == "off":
        return "skip"
    if can_elicit:
        return "ask"
    return "refuse" if mode == "strict" else "skip"


_NO_PROMPT_MSG = ("FLOW_CONFIRM=strict needs an MCP client that can show a confirmation prompt, and this client "
                  "can't. Nothing was generated. Use FLOW_CONFIRM=auto (confirm in chat plus the hard credit caps) "
                  "or switch to a client with prompt support.")


def _cap_check(cost: int | None) -> dict | None:
    """Hard limits that no chat message can talk the model past. cost None = unknown."""
    per_job, per_session = config.MAX_CREDITS_PER_JOB, config.MAX_CREDITS_PER_SESSION
    c = UNKNOWN_COST_ASSUMED if cost is None else cost
    if per_job and c > per_job:
        return {"blocked": True, "reason": "over_job_cap", "cost": cost, "cap": per_job,
                "message": f"This generation ({'unknown cost' if cost is None else f'{cost} credits'}) is over the "
                           f"per-generation limit of {per_job} credits. Nothing was generated. The user can raise "
                           "FLOW_MAX_CREDITS_PER_JOB in the server's environment."}
    if per_session and _spent_this_session + c > per_session:
        return {"blocked": True, "reason": "session_cap", "cost": cost, "cap": per_session,
                "spent_this_session": _spent_this_session,
                "message": f"Session limit reached: {_spent_this_session} of {per_session} credits already approved "
                           "since the server started. Nothing was generated. The user can restart the server or raise "
                           "FLOW_MAX_CREDITS_PER_SESSION (0 = no limit)."}
    return None


def _record_spend(cost: int | None) -> None:
    global _spent_this_session
    _spent_this_session += UNKNOWN_COST_ASSUMED if cost is None else cost


async def _human_gate_v1(ctx, message: str) -> dict | None:
    """SDK v1: ask the user mid-call. Returns a blocked dict, or None to proceed."""
    can = _client_can_elicit(ctx)
    decision = _gate_decision(can)
    if decision == "skip":
        return None
    if decision == "refuse":
        return {"blocked": True, "reason": "human_confirmation_unavailable", "message": _NO_PROMPT_MSG}
    try:
        res = await ctx.elicit(message, _SpendApproval)
    except Exception as e:  # noqa: BLE001
        log.warning("confirmation prompt failed: %s", e)
        return {"blocked": True, "reason": "human_confirmation_unavailable",
                "message": "The confirmation prompt could not be shown. Nothing was generated."}
    if getattr(res, "action", None) != "accept":
        return {"blocked": True, "reason": "declined_by_user", "message": "The user declined. Nothing was generated."}
    return None


if _SDK_V2:
    def _spend_resolver(ctx: Context, mode: str, model: str, aspect_ratio: str, outputs: int,
                        approved_credits: int, prompt: str):
        """SDK v2: runs BEFORE the tool body and asks the client to show the Accept/Decline prompt."""
        decision = _gate_decision(_client_can_elicit(ctx))
        if decision == "refuse":
            raise ToolError(_NO_PROMPT_MSG)
        if decision == "skip":
            return _SpendApproval()
        return Elicit(_spend_message(mode, model, aspect_ratio, outputs, approved_credits, prompt), _SpendApproval)

    def _extend_resolver(ctx: Context, source_clip: str, prompt: str, approved_credits: int):
        decision = _gate_decision(_client_can_elicit(ctx))
        if decision == "refuse":
            raise ToolError(_NO_PROMPT_MSG)
        if decision == "skip":
            return _SpendApproval()
        return Elicit(_spend_message("extend", "Veo 3.1 - Lite", "inherited", 1, approved_credits,
                                     f"[extend '{source_clip}'] {prompt}"), _SpendApproval)


mcp = _Server("flow-studio", instructions=INSTRUCTIONS)
_browser: FlowBrowser | None = None


def _safe(fn):
    """Turn exceptions into {'error': ...} so Claude sees the real message instead of a bare
    'Error executing tool'."""
    if asyncio.iscoroutinefunction(fn):
        @functools.wraps(fn)
        async def wrapper(*a, **kw):
            try:
                return await fn(*a, **kw)
            except (FlowError, studio.StudioError) as e:
                return {"error": str(e)}
            except Exception as e:  # noqa: BLE001
                log.exception("tool %s failed", fn.__name__)
                return {"error": f"{type(e).__name__}: {e}"}
    else:
        @functools.wraps(fn)
        def wrapper(*a, **kw):
            try:
                return fn(*a, **kw)
            except studio.StudioError as e:
                return {"error": str(e)}
            except Exception as e:  # noqa: BLE001
                log.exception("tool %s failed", fn.__name__)
                return {"error": f"{type(e).__name__}: {e}"}
    return wrapper


_orig_tool = mcp.tool


def _tool(*a, **kw):
    """mcp.tool() that also wraps dict-returning tools with _safe (others keep their own types)."""
    reg = _orig_tool(*a, **kw)

    def deco(fn):
        ret = fn.__annotations__.get("return")
        return reg(_safe(fn) if ret in ("dict", dict) else fn)
    return deco


mcp.tool = _tool  # type: ignore[method-assign]


def browser() -> FlowBrowser:
    global _browser
    if _browser is None:
        _browser = FlowBrowser()
    return _browser


def _norm(src: str) -> str:
    """Compare media by URL path; signed query strings can rotate on re-render."""
    if src.startswith(("blob:", "data:")):
        return src[:200]
    u = urlsplit(src)
    return f"{u.netloc}{u.path}"


def _ext_for(ctype: str, kind: str) -> str:
    ctype = (ctype or "").lower()
    for k, e in {"mp4": ".mp4", "webm": ".webm", "gif": ".gif", "png": ".png", "jpeg": ".jpg",
                 "jpg": ".jpg", "webp": ".webp"}.items():
        if k in ctype:
            return e
    return ".mp4" if kind == "video" else ".png"


# =====================================================================
# Planning & local studio
# =====================================================================
@mcp.tool()
def project_create(name: str, logline: str = "", format_notes: str = "") -> dict:
    """Create (or reopen) a local project folder for a film, series episode or image set."""
    return studio.project_create(name, logline, format_notes)


@mcp.tool()
def project_list() -> list[dict]:
    """List local projects."""
    return studio.project_list()


@mcp.tool()
def project_get(project: str) -> dict:
    """Get a project's script, shot list, saved files and linked Flow project URL."""
    return studio.project_get(project)


@mcp.tool()
def project_save_script(project: str, script_markdown: str) -> dict:
    """Save the screenplay/plan Claude wrote (markdown). Previous version is backed up."""
    return {"saved": studio.save_script(project, script_markdown)}


@mcp.tool()
def project_save_shotlist(project: str, shots: list[dict]) -> dict:
    """Save the shot list. Each shot: id, scene, description, mode, prompt, characters (names),
    dialogue, camera, duration_s, continuity_from (previous shot id), notes."""
    return studio.save_shotlist(project, shots)


@mcp.tool()
def shot_update(project: str, shot_id: str, status: Optional[str] = None,
                prompt: Optional[str] = None, notes: Optional[str] = None) -> dict:
    """Update a shot (status e.g. planned/generated/approved/rejected, prompt, notes)."""
    return studio.update_shot(project, shot_id, status=status, prompt=prompt, notes=notes)


@mcp.tool()
def character_create(name: str, description: str, wardrobe: str = "", voice: str = "",
                     style_notes: str = "") -> dict:
    """Create a reusable character bible entry. description must be specific and visual
    (age, face, hair, build, skin tone, distinguishing marks). Returns a prompt_block to paste
    verbatim into every prompt featuring this character."""
    return studio.character_create(name, description, wardrobe, voice, style_notes)


@mcp.tool()
def character_add_reference(name: str, image_path: str, label: str = "") -> dict:
    """Attach a reference image (e.g. a collected Flow image) to a character for ingredients."""
    return studio.character_add_reference(name, image_path, label)


@mcp.tool()
def character_get(name: str) -> dict:
    """Get a character's description, reference image paths and prompt_block."""
    return studio.character_get(name)


@mcp.tool()
def character_list() -> list[dict]:
    """List saved characters."""
    return studio.character_list()


@mcp.tool()
async def video_extract_frame(project: str, video_path: str, which: str = "last") -> dict:
    """Extract a frame ('first', 'last', or seconds like '3.5') as PNG, for continuity
    (feed it as start_frame of the next shot)."""
    d = studio.project_dir(project) / "frames"
    video_path = str(studio.safe_media_path(video_path))
    out = d / f"{Path(video_path).stem}_{which.replace('.', '_')}.png"
    await asyncio.to_thread(studio.extract_frame, video_path, str(out), which)
    return {"frame": str(out)}


@mcp.tool()
async def video_stitch(project: str, clip_paths: list[str], output_name: str, resolution: str,
                       fps: int = 24) -> dict:
    """Join clips in order into one MP4 (audio kept, silent clips padded). resolution is
    REQUIRED, ask the user: e.g. 1920x1080, 1080x1920, 3840x2160 or 'match_first'."""
    out = studio.project_dir(project) / "exports" / f"{studio.slugify(output_name)}.mp4"
    clip_paths = [str(studio.safe_media_path(c)) for c in clip_paths]
    await asyncio.to_thread(studio.stitch, clip_paths, str(out), resolution, fps)
    return {"output": str(out)}


@mcp.tool()
def reveal_in_file_manager(path: str) -> dict:
    """Show a file or folder in the OS file manager (Explorer on Windows, Finder on macOS, default app on Linux).
    Only paths inside the FlowStudio folder are allowed."""
    p = Path(path).expanduser().resolve()
    root = config.HOME.resolve()
    if root != p and root not in p.parents:
        return {"error": f"Only files inside {root} can be revealed."}
    if not p.exists():
        return {"error": f"{p} does not exist"}
    if sys.platform == "win32":
        subprocess.run(["explorer", f"/select,{p}"] if p.is_file() else ["explorer", str(p)], check=False)
    elif sys.platform == "darwin":
        subprocess.run(["open", "-R", str(p)] if p.is_file() else ["open", str(p)], check=False)
    else:
        subprocess.run(["xdg-open", str(p.parent if p.is_file() else p)], check=False)
    return {"opened": str(p)}


# =====================================================================
# Google Flow
# =====================================================================
@mcp.tool()
async def flow_status() -> dict:
    """Open/attach the Flow browser and report sign-in state, current URL and pending jobs."""
    b = browser()
    async with b.lock:
        st = await b.status()
    st["pending_jobs"] = [{"id": j["id"], "project": j["project"], "mode": j["mode"]}
                          for j in studio.pending_jobs()]
    st["studio_folder"] = str(config.HOME)
    return st


@mcp.tool()
async def flow_open_project(project: str, flow_url: Optional[str] = None) -> dict:
    """Open the Flow project linked to a local project (creates a new Flow project the first
    time). Pass flow_url to link an existing Flow project instead."""
    meta = studio.project_meta(project)
    b = browser()
    async with b.lock:
        url = await b.open_project(flow_url or meta.get("flow_url"))
    studio.project_set(project, flow_url=url)
    return {"project": project, "flow_url": url}


@mcp.tool()
async def flow_generation_options() -> dict:
    """Read the live choices (modes, models, aspect ratios, outputs) from Flow's UI so you can
    present them to the user before a generation. Also returns download quality choices."""
    b = browser()
    async with b.lock:
        live = await b.read_options()
    known = b.sel.get("known_options", {})
    return {"live": live, "fallback_known": known,
            "download_quality": {"video": sorted(VIDEO_QUALITIES), "image": sorted(IMAGE_QUALITIES)},
            "note": "Ask the user to choose. 4K downloads need the Ultra plan; Pro supports 1080p."}


async def _prepare(b: FlowBrowser, project: str, mode: str, model: str, aspect_ratio: str, outputs: int,
                   resolution: Optional[str] = None, duration_s: Optional[int] = None) -> None:
    url = await b.open_project(studio.project_meta(project).get("flow_url"))
    studio.project_set(project, flow_url=url)
    await b.select_mode(mode)
    await b.set_setting("model", model)
    await b.set_setting("aspect_ratio", aspect_ratio)
    if resolution:
        await b.set_setting("resolution", resolution)
    if duration_s:
        await b.set_setting("duration", str(duration_s))
    await b.set_setting("outputs", str(outputs))


def _need_project(project: str) -> dict | None:
    """Flow tools take a LOCAL project (project_create), not the Flow project's title."""
    try:
        studio.project_dir(project)
    except studio.StudioError as e:
        names = [p.get("project") for p in studio.project_list()]
        return {"error": f"{e}. Flow tools need a local project slug (create one with project_create). "
                         f"Existing: {names}"}
    return None


def _estimate(mode: str, model: str, outputs: int) -> int | None:
    est = config.load_selectors().get("credit_estimates", {})
    per = est.get(f"{mode}|{model}")
    return int(per) * outputs if isinstance(per, (int, float)) else None


@mcp.tool()
async def flow_quote(project: str, mode: Mode, model: str, aspect_ratio: str, outputs: int,
                     resolution: Optional[str] = None, duration_s: Optional[int] = None) -> dict:
    """Get the credit cost of a generation BEFORE submitting. Sets these options in Flow (nothing
    is generated, no credits spent) and reads the cost and your remaining balance from the UI.
    Show both to the user and get an explicit yes, then pass the cost as approved_credits to
    flow_submit. Use the exact same settings you will submit with. resolution (e.g. 720p) and
    duration_s (e.g. 8) only apply to models that offer them (Omni); ask the user. The result's
    flow_settings_label shows what Flow actually has selected."""
    if not 1 <= outputs <= 4:
        return {"error": "outputs must be 1-4"}
    err = _need_project(project)
    if err:
        return err
    b = browser()
    async with b.lock:
        await _prepare(b, project, mode, model, aspect_ratio, outputs, resolution, duration_s)
        info = await b.read_credits()
    cost, source = info["cost"], "flow_ui"
    if cost is None:
        cost = _estimate(mode, model, outputs)
        source = "user_estimate_table" if cost is not None else "unknown"
    out = {"credits_cost": cost, "source": source, "balance": info["balance"],
           "settings": {"mode": mode, "model": model, "aspect_ratio": aspect_ratio, "outputs": outputs,
                        "resolution": resolution, "duration_s": duration_s},
           "flow_settings_label": info.get("settings_label")}
    if cost is None:
        out["message"] = ("Flow's UI didn't show a cost. Tell the user. Run browser_screenshot to check, "
                          "or fix selectors via selectors_update('credit_cost_regexes'). Only proceed if the user "
                          "explicitly accepts an unknown cost (approved_credits=-1).")
    else:
        if info["balance"] is not None and cost > info["balance"]:
            out["warning"] = f"Cost ({cost}) is more than the remaining balance ({info['balance']})."
        out["next"] = "Show cost and balance to the user, get an explicit yes, then call flow_submit."
    return out


_SUBMIT_DOC = """Submit one generation to Google Flow. Returns a job_id; then call flow_collect.

model, aspect_ratio and outputs have NO defaults: ask the user each time and set confirmed_by_user=true only
after they chose for THIS generation. approved_credits: the credit cost from flow_quote that the user explicitly
approved (-1 = user accepted an unknown cost). If the live cost differs, nothing is submitted. The server also
enforces hard credit caps and, where the client supports it, shows the user an Accept/Decline prompt.
- frames_to_video: start_frame (required), end_frame (optional) = local image paths.
- ingredients_to_video / image_to_image: reference_images and/or characters (their saved reference images are
  added automatically, first ref of each).
"""

if _SDK_V2:
    @mcp.tool(description=_SUBMIT_DOC)
    async def flow_submit(
        project: str, mode: Mode, prompt: str, model: str, aspect_ratio: str, outputs: int,
        confirmed_by_user: bool, approved_credits: int,
        gate: Annotated[_SpendApproval, Resolve(_spend_resolver)],
        start_frame: Optional[str] = None, end_frame: Optional[str] = None,
        reference_images: Optional[list[str]] = None, characters: Optional[list[str]] = None,
        shot_id: Optional[str] = None, resolution: Optional[str] = None, duration_s: Optional[int] = None,
    ) -> dict:
        return await _submit_impl(project, mode, prompt, model, aspect_ratio, outputs, confirmed_by_user,
                                  approved_credits, start_frame, end_frame, reference_images, characters,
                                  shot_id, resolution, duration_s)
else:
    @mcp.tool(description=_SUBMIT_DOC)
    async def flow_submit(
        project: str, mode: Mode, prompt: str, model: str, aspect_ratio: str, outputs: int,
        confirmed_by_user: bool, approved_credits: int, ctx: Context,
        start_frame: Optional[str] = None, end_frame: Optional[str] = None,
        reference_images: Optional[list[str]] = None, characters: Optional[list[str]] = None,
        shot_id: Optional[str] = None, resolution: Optional[str] = None, duration_s: Optional[int] = None,
    ) -> dict:
        if confirmed_by_user:  # the prompt only makes sense once the user has chosen settings
            blocked = await _human_gate_v1(
                ctx, _spend_message(mode, model, aspect_ratio, outputs, approved_credits, prompt))
            if blocked:
                return blocked
        return await _submit_impl(project, mode, prompt, model, aspect_ratio, outputs, confirmed_by_user,
                                  approved_credits, start_frame, end_frame, reference_images, characters,
                                  shot_id, resolution, duration_s)


async def _submit_impl(project, mode, prompt, model, aspect_ratio, outputs, confirmed_by_user, approved_credits,
                       start_frame=None, end_frame=None, reference_images=None, characters=None, shot_id=None,
                       resolution=None, duration_s=None) -> dict:
    if not confirmed_by_user:
        return {"blocked": True, "message": "Ask the user to choose mode, model, aspect ratio and "
                "number of outputs for this generation, then call again with confirmed_by_user=true."}
    if not 1 <= outputs <= 4:
        return {"error": "outputs must be 1-4"}
    refs = list(reference_images or [])
    for name in characters or []:
        c = studio.character_get(name)
        if c.get("references"):
            refs.append(c["references"][0]["path"])
    if mode == "frames_to_video" and not start_frame:
        return {"error": "frames_to_video needs start_frame"}
    if mode in ("ingredients_to_video", "image_to_image") and not refs:
        return {"error": f"{mode} needs reference_images or characters with saved references"}
    err = _need_project(project)
    if err:
        return err

    b = browser()
    async with b.lock:
        await _prepare(b, project, mode, model, aspect_ratio, outputs, resolution, duration_s)
        live = await b.read_credits()
        live_cost = live["cost"] if live["cost"] is not None else _estimate(mode, model, outputs)
        if live_cost is None and approved_credits != -1:
            return {"blocked": True, "reason": "cost_unreadable",
                    "message": "Couldn't read the credit cost from Flow. Tell the user; proceed only if they "
                               "accept an unknown cost (approved_credits=-1)."}
        if live_cost is not None and approved_credits != live_cost:
            return {"blocked": True, "reason": "cost_mismatch", "live_cost": live_cost,
                    "approved_credits": approved_credits, "balance": live["balance"],
                    "message": f"This generation costs {live_cost} credits, not {approved_credits}. "
                               "Nothing was generated. Show the user the new cost and ask again."}
        if live_cost is not None and live["balance"] is not None and live_cost > live["balance"]:
            return {"blocked": True, "reason": "insufficient_credits", "live_cost": live_cost,
                    "balance": live["balance"], "message": "Not enough credits. Nothing was generated."}
        capped = _cap_check(live_cost)
        if capped:
            return capped
        if mode == "frames_to_video":
            await b.upload_into("start_frame_slot", start_frame)
            if end_frame:
                await b.upload_into("end_frame_slot", end_frame)
        elif refs:
            for r in refs:
                await b.upload_into("ingredient_slot", r)
        if live_cost is not None and (refs or start_frame):
            # Re-read right before spending: adding ingredients/frames can change the price.
            again = await b.read_credits()
            if again["cost"] is not None and again["cost"] != approved_credits:
                return {"blocked": True, "reason": "cost_changed_after_uploads", "live_cost": again["cost"],
                        "approved_credits": approved_credits, "balance": again["balance"],
                        "message": f"After adding the references the cost is {again['cost']} credits, not "
                                   f"{approved_credits}. Nothing was generated. Ask the user again."}
        baseline = [_norm(s) for s in await b.media_srcs()]
        err_base = await b.error_count()
        await b.submit_prompt(prompt)
        _record_spend(live_cost)

    jid = studio.job_new(project=studio.slugify(project), mode=mode, prompt=prompt, model=model,
                         aspect_ratio=aspect_ratio, expected=outputs, shot_id=shot_id,
                         kind="image" if mode in IMAGE_MODES else "video",
                         baseline=baseline, err_base=err_base, refs=refs,
                         start_frame=start_frame, end_frame=end_frame, collected=[],
                         credits_approved=approved_credits)
    if shot_id:
        try:
            studio.update_shot(project, shot_id, status="rendering", prompt=prompt)
        except studio.StudioError:
            pass
    eta = "about 10-40s" if mode in IMAGE_MODES else "about 1-4 min"
    return {"job_id": jid, "status": "submitted", "eta": eta, "credits_approved": approved_credits,
            "next": "Ask the user which download quality they want, then call flow_collect."}


def _duplicate_of(path: Path, pdir: Path) -> Path | None:
    """An already-saved file in this project's media folders with identical bytes, if any.
    The new-tile diff can mistake old tiles for new ones (seen 2026-10-22: an x1 job saved copies of older
    clips), so a download that matches an earlier file is never counted as this job's output."""
    import filecmp
    size = path.stat().st_size
    for folder in (pdir, pdir / "_misdownloads"):
        if not folder.is_dir():
            continue
        for other in folder.iterdir():
            if (other != path and other.is_file() and other.suffix != ".json"
                    and not other.name.startswith(path.name.rsplit("_", 2)[0] + "_")
                    and other.stat().st_size == size and filecmp.cmp(path, other, shallow=False)):
                return other
    return None


def _file_ok(f) -> bool:
    """A saved download counts only if it exists and is not empty."""
    p = Path(f)
    return p.is_file() and p.stat().st_size > 0


async def _collect_impl(job_id: str, download_quality: str, wait_seconds: int,
                        accept_partial: bool) -> dict:
    """The real collect work. Runs as a background task (see flow_collect) so a slow render or a slow
    upscale download can outlive Claude Desktop's ~60s tool-call limit."""
    job = studio.job_get(job_id)
    if job.get("mode") == "extend_video":
        return {"error": "This job is an Extend. Use flow_extend_collect(job_id, download_quality='scene_export')."}
    q = download_quality.lower().strip()
    allowed = IMAGE_QUALITIES if job["kind"] == "image" else VIDEO_QUALITIES
    if q not in allowed:
        return {"error": f"download_quality for {job['kind']} must be one of {sorted(allowed)}"}
    if job.get("status") == "done" and job.get("files") and all(_file_ok(f) for f in job["files"]):
        return {"job_id": job_id, "status": "done", "files": job["files"], "already_collected": True,
                "warnings": []}
    wait_seconds = max(5, min(wait_seconds, 240))

    b = browser()
    baseline = set(job["baseline"]) | set(job.get("rejected", []))  # rejected = tiles found to be old clips
    async with b.lock:
        await b.open_project(studio.project_meta(job["project"]).get("flow_url"))
        deadline = time.monotonic() + wait_seconds
        new: list[str] = []
        still_pending = False
        while True:
            seen: set[str] = set()
            new = []
            for s in await b.media_srcs(job["kind"]):
                n = _norm(s)
                if n not in baseline and n not in seen and n not in job["collected"]:
                    seen.add(n)
                    new.append(s)
            if len(new) + len(job["collected"]) >= job["expected"]:
                if await b.pending_tiles():
                    # Flow is still generating something (blurred tile with a % counter): downloading now
                    # gives empty files. Wait for the placeholders to go.
                    if time.monotonic() >= deadline:
                        still_pending = True
                        break
                    await asyncio.sleep(4)
                    continue
                await asyncio.sleep(6)  # let tiles settle: placeholders can appear before the render is ready
                recheck: list[str] = []
                for s in await b.media_srcs(job["kind"]):
                    n = _norm(s)
                    if n not in baseline and n not in job["collected"] and n not in {_norm(x) for x in recheck}:
                        recheck.append(s)
                if len(recheck) >= len(new):
                    new = recheck
                    break
                continue
            if await b.error_count() > job["err_base"]:
                msg = await b.latest_error_text()
                studio.job_update(job_id, status="failed", error=msg)
                return {"job_id": job_id, "status": "failed", "error": msg,
                        "hint": "Often a safety/policy block or no credits. Rephrase the prompt or check credits."}
            if time.monotonic() >= deadline:
                break
            await asyncio.sleep(4)

        if still_pending:
            return {"job_id": job_id, "status": "pending", "found": len(new), "expected": job["expected"],
                    "next": "Flow is still rendering (placeholder tile with a % counter). Call flow_collect again."}
        if len(new) + len(job["collected"]) < job["expected"] and not (accept_partial and new):
            return {"job_id": job_id, "status": "pending", "found": len(new), "expected": job["expected"],
                    "next": "Still rendering. Call flow_collect again (or accept_partial=true)."}

        pdir = studio.project_dir(job["project"]) / ("images" if job["kind"] == "image" else "videos")
        stem = studio.slugify(job.get("shot_id") or job["mode"])
        saved, warnings, saved_srcs = [], [], []
        rejected = list(job.get("rejected", []))
        want = job["expected"] - len(job["collected"])
        if len(new) > want:
            warnings.append(f"Found {len(new)} new-looking tiles for {want} expected output(s); taking the "
                            f"first {want} (newest first) and skipping any that match an earlier file.")
        for src in new:
            if len(saved) >= want:
                break
            i = len(job["collected"]) + len(saved) + 1
            base = pdir / f"{stem}_{job_id}_{i}_{q}"
            try:
                path = await b.download_via_ui(src, q, base)
            except Exception as e:
                if job["kind"] != "image":
                    warnings.append(f"Output {i}: {q} download failed ({e}). Not saved; it is still in Flow, "
                                    "so call flow_collect again.")
                    continue
                warnings.append(f"Output {i}: {q} download failed ({e}); saved the on-page preview instead "
                                "(may be low resolution).")
                data, ctype = await b.fetch_direct(src)
                path = base.with_name(base.name.replace(f"_{q}", "_original")).with_suffix(
                    _ext_for(ctype, job["kind"]))
                path.write_bytes(data)
            if not _file_ok(path):
                # A 0-byte download used to be reported as saved. Never keep or count it.
                warnings.append(f"Output {i}: the saved file was empty, so it was NOT counted ({path.name}). "
                                "Call flow_collect again.")
                for junk in (path, path.with_suffix(path.suffix + ".json")):
                    junk.unlink(missing_ok=True)
                continue
            dup = _duplicate_of(path, pdir)
            if dup is not None:
                mis = pdir / "_misdownloads"
                mis.mkdir(exist_ok=True)
                for junk in (path, path.with_suffix(path.suffix + ".json")):
                    if junk.exists():
                        os.replace(junk, mis / junk.name)
                rejected.append(_norm(src))
                studio.job_update(job_id, rejected=rejected)
                warnings.append(f"Output {i}: identical to the earlier file {dup.name}, so it was an old tile "
                                f"and NOT counted (moved to _misdownloads/).")
                continue
            vid_ext = {".mp4", ".webm", ".mov"}
            if (job["kind"] == "image") == (path.suffix.lower() in vid_ext) and path.suffix.lower() != ".gif":
                # Wrong file type for this job (e.g. a video saved for an image job): never keep it.
                bad = path.with_name("_wrong_" + path.name)
                os.replace(path, bad)
                warnings.append(f"Output {i}: downloaded a {path.suffix} for a {job['kind']} job, so it was the "
                                f"wrong tile. Moved to {bad.name} and NOT counted. Call flow_collect again.")
                continue
            path.with_suffix(path.suffix + ".json").write_text(json.dumps(
                {k: job.get(k) for k in ("mode", "prompt", "model", "aspect_ratio", "shot_id",
                                         "refs", "start_frame", "end_frame")}
                | {"quality": q, "flow_asset_name": b.last_asset_name},
                indent=2, ensure_ascii=False), encoding="utf-8")
            saved.append(str(path))
            saved_srcs.append(src)
            # Persist after every file so a killed call never loses track of what is already saved.
            studio.job_update(job_id, status="partial",
                              collected=job["collected"] + [_norm(s) for s in saved_srcs],
                              files=job.get("files", []) + saved)

    collected = job["collected"] + [_norm(s) for s in saved_srcs]
    status = "done" if len(collected) >= job["expected"] else "partial"
    studio.job_update(job_id, status=status, collected=collected,
                      files=job.get("files", []) + saved)
    if job.get("shot_id"):
        for f in saved:
            try:
                studio.update_shot(job["project"], job["shot_id"], status="generated", add_output=f)
            except studio.StudioError:
                pass
    return {"job_id": job_id, "status": status, "files": saved, "warnings": warnings}


_collect_tasks: dict[str, tuple[str, asyncio.Task]] = {}
CALL_BUDGET_S = 50  # Claude Desktop cuts a tool call at 60s


@mcp.tool()
async def flow_collect(job_id: str, download_quality: str, wait_seconds: int = 90,
                       accept_partial: bool = False) -> dict:
    """Wait for a submitted job's results and save them to the project folder.

    download_quality has NO default, ask the user: video = original | 720p | 1080p | 4k | gif,
    image = original | 1k | 2k | 4k. 'original' grabs what Flow shows; others use Flow's own
    Download menu (upscales can take a minute). The work runs in the background and each call
    waits at most ~50s (Claude Desktop cuts calls at 60s): if it returns status 'pending', just call
    again with the same arguments, it picks the same run up. A finished job returns its saved files."""
    q = download_quality.lower().strip()
    entry = _collect_tasks.get(job_id)
    if entry and entry[1].done():
        _collect_tasks.pop(job_id, None)
        return entry[1].result()  # finished between calls: hand back its result
    if entry and entry[0] != q:
        return {"error": f"A collect for this job is still running with quality '{entry[0]}'. Call again with "
                         f"that quality, or wait for it to finish."}
    if not entry:
        task = asyncio.ensure_future(_collect_impl(job_id, download_quality, wait_seconds, accept_partial))
        _collect_tasks[job_id] = (q, task)
    else:
        task = entry[1]
    done, _ = await asyncio.wait({task}, timeout=CALL_BUDGET_S)
    if task in done:
        _collect_tasks.pop(job_id, None)
        return task.result()
    return {"job_id": job_id, "status": "pending", "working": True,
            "next": "Still working in the background (rendering or downloading). Call flow_collect again "
                    "with the same arguments."}


EXTEND_MODEL = "Veo 3.1 - Lite"  # the only model Flow offers for Extend (observed 2026-10-21)


def _extend_flow_url(project: str) -> str | dict:
    url = studio.project_meta(project).get("flow_url")
    if not url:
        return {"error": "This local project has no linked Flow project yet. Run flow_open_project first."}
    return url


@mcp.tool()
async def flow_extend_quote(project: str) -> dict:
    """Credit estimate + remaining balance for ONE Extend (adds ~8s to a clip) BEFORE submitting.
    Flow does not show a cost for Extend, so credits_cost comes from credit_estimates['extend|Veo 3.1 - Lite']
    if the user has one, else it is unknown (None). Show cost (or 'unknown') and balance to the user and
    get an explicit yes; pass the cost as approved_credits to flow_extend_submit (-1 = accept unknown)."""
    err = _need_project(project)
    if err:
        return err
    url = _extend_flow_url(project)
    if isinstance(url, dict):
        return url
    b = browser()
    async with b.lock:
        await b.open_project(url)
        info = await b.read_credits()
    cost = _estimate("extend", EXTEND_MODEL, 1)
    out = {"credits_cost": cost, "source": "user_estimate_table" if cost is not None else "unknown",
           "balance": info["balance"], "model": EXTEND_MODEL, "adds_seconds": 8,
           "fixed_settings": "model Veo 3.1 - Lite only, aspect ratio inherited from the clip, 1 output"}
    if cost is None:
        out["message"] = ("Flow shows no cost for Extend and none is saved. Tell the user; proceed only if they "
                          "explicitly accept an unknown cost (approved_credits=-1). Past Extend: roughly 10 credits "
                          "was assumed, not verified.")
    elif info["balance"] is not None and cost > info["balance"]:
        out["warning"] = f"Cost ({cost}) is more than the remaining balance ({info['balance']})."
    return out


_EXTEND_DOC = """Extend an existing clip in the Flow project (Veo 3.1 - Lite, adds ~8s, 1 output, aspect ratio
inherited). source_clip = the tile's exact name in Flow (a title like 'Villain raises crackling gauntlet', or a
scene name); source_index picks among tiles with the same name (0 = first on the page). prompt = what happens NEXT
in the extra seconds (continue the action; include audio cues). Ask the user for the clip, the prompt and approval
of flow_extend_quote's cost; confirmed_by_user=true only after that. Returns a job_id; then ask the user about
download quality and call flow_extend_collect."""

if _SDK_V2:
    @mcp.tool(description=_EXTEND_DOC)
    async def flow_extend_submit(
        project: str, source_clip: str, prompt: str, confirmed_by_user: bool, approved_credits: int,
        gate: Annotated[_SpendApproval, Resolve(_extend_resolver)],
        source_index: int = 0, shot_id: Optional[str] = None,
    ) -> dict:
        return await _extend_submit_impl(project, source_clip, prompt, confirmed_by_user, approved_credits,
                                         source_index, shot_id)
else:
    @mcp.tool(description=_EXTEND_DOC)
    async def flow_extend_submit(
        project: str, source_clip: str, prompt: str, confirmed_by_user: bool, approved_credits: int,
        ctx: Context, source_index: int = 0, shot_id: Optional[str] = None,
    ) -> dict:
        if confirmed_by_user:
            blocked = await _human_gate_v1(ctx, _spend_message(
                "extend", EXTEND_MODEL, "inherited", 1, approved_credits, f"[extend '{source_clip}'] {prompt}"))
            if blocked:
                return blocked
        return await _extend_submit_impl(project, source_clip, prompt, confirmed_by_user, approved_credits,
                                         source_index, shot_id)


async def _extend_submit_impl(project, source_clip, prompt, confirmed_by_user, approved_credits,
                              source_index=0, shot_id=None) -> dict:
    if not confirmed_by_user:
        return {"blocked": True, "message": "Ask the user which clip to extend, what should happen next, and "
                "approve the cost (flow_extend_quote), then call again with confirmed_by_user=true."}
    err = _need_project(project)
    if err:
        return err
    url = _extend_flow_url(project)
    if isinstance(url, dict):
        return url
    est = _estimate("extend", EXTEND_MODEL, 1)
    if est is None and approved_credits != -1:
        return {"blocked": True, "reason": "cost_unreadable",
                "message": "Flow shows no cost for Extend and none is saved. Tell the user; proceed only if they "
                           "accept an unknown cost (approved_credits=-1)."}
    if est is not None and approved_credits != est:
        return {"blocked": True, "reason": "cost_mismatch", "live_cost": est, "approved_credits": approved_credits,
                "message": f"Extend is estimated at {est} credits, not {approved_credits}. Nothing was generated. "
                           "Show the user the new number and ask again."}
    b = browser()
    async with b.lock:
        await b.open_project(url)
        info = await b.read_credits()
        if est is not None and info["balance"] is not None and est > info["balance"]:
            return {"blocked": True, "reason": "insufficient_credits", "live_cost": est, "balance": info["balance"],
                    "message": "Not enough credits. Nothing was generated."}
        capped = _cap_check(est)
        if capped:
            return capped
        await b.open_clip(source_clip, source_index)
        err_base = await b.error_count()
        scene = await b.extend_clip(prompt)
        _record_spend(est)
    jid = studio.job_new(project=studio.slugify(project), mode="extend_video", prompt=prompt, model=EXTEND_MODEL,
                         aspect_ratio="inherited", expected=1, shot_id=shot_id, kind="video", baseline=[],
                         err_base=err_base, refs=[], start_frame=None, end_frame=None, collected=[],
                         credits_approved=approved_credits, source_clip=source_clip, source_index=source_index,
                         scene_title=scene, balance_before=info["balance"], submitted_at=time.time())
    if shot_id:
        try:
            studio.update_shot(project, shot_id, status="rendering", prompt=prompt)
        except studio.StudioError:
            pass
    return {"job_id": jid, "status": "submitted", "scene": scene, "eta": "about 2-4 min",
            "credits_approved": approved_credits, "balance_before": info["balance"],
            "next": "Tell the user Flow's scene export has one option (no quality menu, observed 720p), then call "
                    "flow_extend_collect(job_id, download_quality='scene_export')."}


@mcp.tool()
async def flow_extend_collect(job_id: str, download_quality: str, wait_seconds: int = 45,
                              min_duration_s: float = 12.0) -> dict:
    """Wait for an Extend to finish, export the whole scene (original clip + extension) and save it to the
    project's videos/ folder. download_quality must be 'scene_export' (Flow has no quality menu for scenes;
    observed 1280x720). A scene export is only accepted when its duration is at least min_duration_s (12 for
    an 8s clip + 8s extension); shorter means the extension isn't ready, so it keeps waiting. Returns
    status 'pending' if still rendering: call again (each call waits at most ~50s because Claude Desktop cuts calls at 60s;
    a finished job just returns its saved result). Reports credits_spent (balance before minus after)."""
    job = studio.job_get(job_id)
    if job.get("mode") != "extend_video":
        return {"error": "Not an Extend job. Use flow_collect for normal generations."}
    if download_quality.lower().strip() != "scene_export":
        return {"error": "Scene export has a single option. Pass download_quality='scene_export'."}
    if job.get("status") == "done" and job.get("files") and Path(job["files"][0]).exists():
        return {"job_id": job_id, "status": "done", "files": job["files"], "already_collected": True,
                "balance_before": job.get("balance_before"), "balance_after": job.get("balance_after"),
                "credits_spent": job.get("credits_spent")}
    # Claude Desktop drops a tool call after ~60s, so one call never runs longer than ~50s. 'pending' means
    # call again; the job keeps its state, and a finished job is returned as-is.
    wait_seconds = max(10, min(wait_seconds, 50))
    err = _need_project(job["project"])
    if err:
        return err
    url = studio.project_meta(job["project"]).get("flow_url")
    pdir = studio.project_dir(job["project"]) / "videos"
    dest = pdir / f"extend_{job_id}_scene.mp4"
    b = browser()
    started = time.monotonic()
    info_after = None
    async with b.lock:
        await b.open_project(url)
        await b.open_clip(job["scene_title"])
        # Don't export an unfinished scene: the render takes 1-3 min after submit (observed ~1.5 min).
        age = time.time() - float(job.get("submitted_at") or 0)
        attempt_at = started + max(0.0, 75 - age)
        saved = None
        probe: dict = {}
        while True:
            if await b.error_count() > job["err_base"]:
                msg = await b.latest_error_text()
                studio.job_update(job_id, status="failed", error=msg)
                return {"job_id": job_id, "status": "failed", "error": msg,
                        "hint": "Often a safety/policy block or no credits. Rephrase the prompt or check credits."}
            if time.monotonic() >= attempt_at:
                try:
                    await b.export_scene(dest)
                    probe = studio._probe(str(dest))
                    dur = float(probe.get("format", {}).get("duration", 0) or 0)
                    if dur >= min_duration_s:
                        saved = dest
                        break
                    log.info("scene export only %.1fs (< %.1fs), extension not ready; waiting", dur, min_duration_s)
                except Exception as e:  # noqa: BLE001
                    log.info("scene export attempt failed: %s: %s", type(e).__name__, e)
                attempt_at = time.monotonic() + 40
            if time.monotonic() - started >= wait_seconds:
                break
            await asyncio.sleep(5)
        if saved is None:
            return {"job_id": job_id, "status": "pending",
                    "next": "Extension still rendering (or the export came out too short). Call flow_extend_collect again."}
        # Balance after, from the project page (read_credits needs the composer).
        try:
            await b.open_project(url)
            info_after = await b.read_credits()
        except Exception as e:  # noqa: BLE001
            log.warning("balance-after read failed: %s", e)

    streams = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
    res = f'{streams[0].get("width")}x{streams[0].get("height")}' if streams else None
    dur = round(float(probe.get("format", {}).get("duration", 0) or 0), 2)
    before = job.get("balance_before")
    after = info_after["balance"] if info_after else None
    spent = (before - after) if isinstance(before, int) and isinstance(after, int) else None
    Path(str(saved) + ".json").write_text(json.dumps(
        {k: job.get(k) for k in ("mode", "prompt", "model", "aspect_ratio", "shot_id", "source_clip",
                                 "source_index", "scene_title", "credits_approved")}
        | {"quality": "scene_export", "resolution": res, "duration_s": dur,
           "balance_before": before, "balance_after": after, "credits_spent": spent},
        indent=2, ensure_ascii=False))
    studio.job_update(job_id, status="done", collected=["scene"], files=[str(saved)],
                      balance_after=after, credits_spent=spent)
    if job.get("shot_id"):
        try:
            studio.update_shot(job["project"], job["shot_id"], status="generated", add_output=str(saved))
        except studio.StudioError:
            pass
    out = {"job_id": job_id, "status": "done", "files": [str(saved)], "resolution": res, "duration_s": dur,
           "balance_before": before, "balance_after": after, "credits_spent": spent}
    if spent is not None and _estimate("extend", EXTEND_MODEL, 1) is None:
        out["next"] = (f"Extend cost {spent} credits (balance difference; includes anything else spent in between). "
                       "Offer to save it with selectors_update('credit_estimates', ...) as 'extend|Veo 3.1 - Lite'.")
    return out


@mcp.tool()
async def flow_calibrate() -> dict:
    """Check which UI selectors currently match on the open Flow page. Run this inside a Flow
    project after setup or when things break; fix misses with selectors_update."""
    b = browser()
    keys = ["prompt_box", "submit_button", "agent_toggle", "settings_button", "ingredient_slot",
            "account_button", "signed_out_markers"]
    report = {}
    async with b.lock:
        page = await b.ensure()
        report["url"] = page.url
        for k in keys:
            el = await b.find(k, timeout=1.5, required=False)
            report[k] = "found" if el else "MISSING"
        report["result_media_on_page"] = len(await b.media_srcs())
    report["note"] = ("signed_out_markers should be MISSING when logged in. Mode/frame/ingredient slots "
                      "are checked during real generations.")
    return report


# =====================================================================
# Low-level fallback (self-healing)
# =====================================================================
def _target(role: Optional[str], name: Optional[str], text: Optional[str], css: Optional[str]) -> list[dict]:
    if css:
        return [{"css": css}]
    if role:
        return [{"role": role, "name_regex": name}] if name else [{"role": role}]
    if text:
        return [{"text": text}]
    raise FlowError("Give css, role (+name), or text.")


@mcp.tool()
async def browser_snapshot() -> str:
    """Accessibility snapshot of the current Flow page (roles + names). Use it to work out
    selectors when a step fails."""
    b = browser()
    async with b.lock:
        return await b.snapshot()


@mcp.tool()
async def browser_screenshot():
    """Screenshot of the Flow window. Returns the image, or {'error': ...} with the real reason."""
    b = browser()
    try:
        async with b.lock:
            data = await b.screenshot()
        return Image(data=data, format="jpeg")
    except Exception as e:  # noqa: BLE001
        log.exception("browser_screenshot failed")
        return {"error": f"{type(e).__name__}: {e}"}


@mcp.tool()
async def browser_click(role: Optional[str] = None, name: Optional[str] = None,
                        text: Optional[str] = None, css: Optional[str] = None) -> dict:
    """Click an element by role+name (name is a case-insensitive regex), visible text, or CSS."""
    b = browser()
    async with b.lock:
        el = await b.find(_target(role, name, text, css), timeout=6)
        await el.click()
    return {"clicked": True}


@mcp.tool()
async def browser_type(value: str, role: Optional[str] = None, name: Optional[str] = None,
                       css: Optional[str] = None, press_enter: bool = False) -> dict:
    """Fill a text field (defaults to Flow's prompt box)."""
    b = browser()
    async with b.lock:
        el = await (b.find(_target(role, name, None, css), timeout=6) if (role or css)
                    else b.find("prompt_box", timeout=6))
        await el.fill(value)
        if press_enter:
            await el.press("Enter")
    return {"typed": True}


@mcp.tool()
async def browser_press(key: str) -> dict:
    """Press a key on the Flow page (e.g. Escape, Enter)."""
    b = browser()
    async with b.lock:
        page = await b.ensure()
        await page.keyboard.press(key)
    return {"pressed": key}


@mcp.tool()
async def browser_upload(file_path: str, role: Optional[str] = None, name: Optional[str] = None,
                         text: Optional[str] = None, css: Optional[str] = None) -> dict:
    """Upload a local file through the element that opens Flow's file picker."""
    b = browser()
    async with b.lock:
        await b.upload_into(_target(role, name, text, css), file_path)  # type: ignore[arg-type]
    return {"uploaded": file_path}


@mcp.tool()
async def browser_goto(url: str) -> dict:
    """Navigate within Google Flow (flow.google.com or labs.google only)."""
    if urlsplit(url).netloc not in ("flow.google.com", "labs.google"):
        return {"error": "Only flow.google.com and labs.google URLs are allowed."}
    b = browser()
    async with b.lock:
        page = await b.ensure()
        await page.goto(url, wait_until="domcontentloaded")
        return {"url": page.url}


@mcp.tool()
def selectors_get(key: Optional[str] = None) -> dict:
    """Show the current selector config (or one key)."""
    sel = config.load_selectors()
    return {key: sel.get(key)} if key else sel


@mcp.tool()
def selectors_update(key: str, value_json: str) -> dict:
    """Replace one selector key with new JSON (a candidate list, string, or mapping).
    Example: key='submit_button', value_json='[{"role":"button","name_regex":"^create$"}]'."""
    sel = config.load_selectors()
    try:
        value = json.loads(value_json)
    except json.JSONDecodeError as e:
        return {"error": f"Invalid JSON: {e}"}
    sel[key] = value
    config.save_selectors(sel)
    if _browser:
        _browser.reload_selectors()
    return {"updated": key, "value": value}


def main() -> None:
    config.ensure_dirs()
    # force=True: the MCP SDK may already have configured the root logger, which would make a plain
    # basicConfig a silent no-op (no log file was ever created).
    logging.basicConfig(filename=str(config.LOG_PATH), level=logging.INFO, force=True,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log.info("Flow Studio MCP starting (python %s)", sys.version.split()[0])
    licensing.apply(mcp)
    mcp.run()


if __name__ == "__main__":
    main()
