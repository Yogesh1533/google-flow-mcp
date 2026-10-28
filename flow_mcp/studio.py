"""Local studio: projects, scripts, shot lists, characters, jobs, and ffmpeg helpers."""
from __future__ import annotations

import json
import os
import sys
import re
import shutil
import subprocess
import time
import uuid
from pathlib import Path
from typing import Any

from . import config


class StudioError(Exception):
    pass


def slugify(name: str) -> str:
    s = re.sub(r"[^a-zA-Z0-9]+", "-", name.strip().lower()).strip("-")
    return s or "untitled"


def _read(p: Path, default: Any) -> Any:
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write(p: Path, data: Any) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(p.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)


# ---------------- projects ----------------
def project_dir(project: str) -> Path:
    d = config.PROJECTS_DIR / slugify(project)
    if not d.exists():
        raise StudioError(f"Project '{project}' not found. Create it with project_create first.")
    return d


def project_create(name: str, logline: str = "", format_notes: str = "") -> dict:
    config.ensure_dirs()
    d = config.PROJECTS_DIR / slugify(name)
    for sub in ("images", "videos", "frames", "exports", "uploads"):
        (d / sub).mkdir(parents=True, exist_ok=True)
    meta_p = d / "project.json"
    meta = _read(meta_p, {})
    meta.update({"name": name, "slug": d.name, "logline": logline or meta.get("logline", ""),
                 "format_notes": format_notes or meta.get("format_notes", ""),
                 "created": meta.get("created", time.strftime("%Y-%m-%d %H:%M")),
                 "flow_url": meta.get("flow_url")})
    _write(meta_p, meta)
    return {"project": d.name, "path": str(d), **meta}


def project_meta(project: str) -> dict:
    return _read(project_dir(project) / "project.json", {})


def project_set(project: str, **kv: Any) -> None:
    p = project_dir(project) / "project.json"
    meta = _read(p, {})
    meta.update(kv)
    _write(p, meta)


def project_list() -> list[dict]:
    config.ensure_dirs()
    out = []
    for d in sorted(config.PROJECTS_DIR.iterdir()):
        if d.is_dir():
            m = _read(d / "project.json", {})
            out.append({"project": d.name, "name": m.get("name", d.name), "logline": m.get("logline", ""),
                        "has_script": (d / "script.md").exists(),
                        "shots": len(_read(d / "shotlist.json", [])),
                        "flow_url": m.get("flow_url")})
    return out


def project_get(project: str) -> dict:
    d = project_dir(project)
    files = {sub: sorted(str(p) for p in (d / sub).glob("*") if not p.name.endswith(".json"))
             for sub in ("images", "videos", "frames", "exports")}
    script = (d / "script.md").read_text(encoding="utf-8") if (d / "script.md").exists() else None
    return {"meta": project_meta(project), "script": script,
            "shotlist": _read(d / "shotlist.json", []), "files": files}


def save_script(project: str, markdown: str) -> str:
    p = project_dir(project) / "script.md"
    if p.exists():
        p.with_name(f"script.{time.strftime('%Y%m%d-%H%M%S')}.bak.md").write_text(p.read_text(encoding="utf-8"), encoding="utf-8")
    p.write_text(markdown, encoding="utf-8")
    return str(p)


SHOT_FIELDS = ("id", "scene", "description", "mode", "prompt", "characters", "dialogue",
               "camera", "duration_s", "continuity_from", "status", "outputs", "notes")


def save_shotlist(project: str, shots: list[dict]) -> dict:
    d = project_dir(project)
    clean = []
    for i, s in enumerate(shots, 1):
        s = dict(s)
        s.setdefault("id", f"S{i:02d}")
        s.setdefault("status", "planned")
        s.setdefault("outputs", [])
        clean.append(s)
    ids = [s["id"] for s in clean]
    if len(ids) != len(set(ids)):
        raise StudioError("Shot ids must be unique.")
    _write(d / "shotlist.json", clean)
    return {"saved": len(clean), "path": str(d / "shotlist.json")}


def update_shot(project: str, shot_id: str, **fields: Any) -> dict:
    p = project_dir(project) / "shotlist.json"
    shots = _read(p, [])
    for s in shots:
        if s.get("id") == shot_id:
            add = fields.pop("add_output", None)
            s.update({k: v for k, v in fields.items() if v is not None})
            if add:
                s.setdefault("outputs", []).append(add)
            _write(p, shots)
            return s
    raise StudioError(f"Shot '{shot_id}' not in shot list for '{project}'.")


# ---------------- characters ----------------
def _char_dir(name: str) -> Path:
    return config.CHARACTERS_DIR / slugify(name)


def character_create(name: str, description: str, wardrobe: str = "", voice: str = "",
                     style_notes: str = "") -> dict:
    d = _char_dir(name)
    (d / "refs").mkdir(parents=True, exist_ok=True)
    data = _read(d / "character.json", {})
    data.update({"name": name, "slug": d.name, "description": description,
                 "wardrobe": wardrobe, "voice": voice, "style_notes": style_notes})
    data.setdefault("references", [])
    _write(d / "character.json", data)
    return character_get(name)


def character_add_reference(name: str, image_path: str, label: str = "") -> dict:
    d = _char_dir(name)
    if not (d / "character.json").exists():
        raise StudioError(f"Character '{name}' does not exist. Create it first.")
    src = safe_media_path(image_path)
    data = _read(d / "character.json", {})
    n = len(data.get("references", [])) + 1
    dest = d / "refs" / f"{slugify(label) if label else 'ref'}-{n:02d}{src.suffix.lower()}"
    shutil.copy2(src, dest)
    data.setdefault("references", []).append({"path": str(dest), "label": label})
    _write(d / "character.json", data)
    return character_get(name)


def character_get(name: str) -> dict:
    d = _char_dir(name)
    data = _read(d / "character.json", None)
    if data is None:
        raise StudioError(f"Character '{name}' not found.")
    parts = [f"{data['name']}: {data['description']}"]
    if data.get("wardrobe"):
        parts.append(f"wearing {data['wardrobe']}")
    data["prompt_block"] = ", ".join(parts)
    return data


def character_list() -> list[dict]:
    config.ensure_dirs()
    out = []
    for d in sorted(config.CHARACTERS_DIR.iterdir()):
        if (d / "character.json").exists():
            c = _read(d / "character.json", {})
            out.append({"name": c.get("name"), "refs": len(c.get("references", [])),
                        "description": c.get("description", "")[:120]})
    return out


# ---------------- jobs ----------------
def job_new(**data: Any) -> str:
    jobs = _read(config.JOBS_PATH, {})
    jid = uuid.uuid4().hex[:8]
    jobs[jid] = {"id": jid, "status": "submitted", "submitted_at": time.time(), **data}
    _write(config.JOBS_PATH, jobs)
    return jid


def job_get(jid: str) -> dict:
    j = _read(config.JOBS_PATH, {}).get(jid)
    if not j:
        raise StudioError(f"Unknown job_id '{jid}'.")
    return j


def job_update(jid: str, **data: Any) -> None:
    jobs = _read(config.JOBS_PATH, {})
    jobs[jid].update(data)
    _write(config.JOBS_PATH, jobs)


def pending_jobs() -> list[dict]:
    return [j for j in _read(config.JOBS_PATH, {}).values() if j.get("status") in ("submitted", "partial")]


# ---------------- ffmpeg ----------------
def _extra_bin_dirs() -> list[str]:
    """Places ffmpeg commonly lives that a GUI app's minimal PATH may miss."""
    if sys.platform == "win32":
        home = Path.home()
        local = os.environ.get("LOCALAPPDATA", str(home / "AppData" / "Local"))
        return [str(home / "scoop" / "shims"), r"C:\ProgramData\chocolatey\bin", r"C:\ffmpeg\bin",
                str(Path(local) / "Microsoft" / "WinGet" / "Links")]
    if sys.platform == "darwin":
        return ["/opt/homebrew/bin", "/usr/local/bin", "/opt/local/bin"]
    return ["/usr/local/bin", "/usr/bin", "/snap/bin"]


def _need(tool: str = "ffmpeg") -> str:
    """Find ffmpeg on any OS: FLOW_FFMPEG, PATH, common install dirs, then the ffmpeg binary that the
    `imageio-ffmpeg` pip package ships (so a plain `pip install` is enough, no system install)."""
    env = os.environ.get("FLOW_FFMPEG")
    if env and Path(env).exists():
        return env
    p = shutil.which(tool)
    if not p:
        exe = tool + (".exe" if sys.platform == "win32" else "")
        for d in _extra_bin_dirs():
            c = Path(d) / exe
            if c.exists():
                p = str(c)
                break
    if not p and tool == "ffmpeg":
        try:
            import imageio_ffmpeg  # type: ignore
            p = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:  # noqa: BLE001
            p = None
    if not p:
        raise StudioError("ffmpeg not found. Run `pip install imageio-ffmpeg` in the Flow Studio environment "
                          "(the installer does this), or install ffmpeg and set FLOW_FFMPEG to its full path.")
    return p


_DUR = re.compile(r"Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)")
_VID = re.compile(r"Stream #\S+.*?Video:.*?(\d{2,5})x(\d{2,5})")


def _probe(path: str) -> dict:
    """Probe a media file with `ffmpeg -i` (no ffprobe needed, so the bundled ffmpeg is enough). Returns the
    same shape the rest of the code used from ffprobe: streams[] with codec_type/width/height, format.duration."""
    r = subprocess.run([_need("ffmpeg"), "-hide_banner", "-i", path], capture_output=True, text=True,
                       encoding="utf-8", errors="replace")
    err = r.stderr or ""
    if "Duration:" not in err:
        raise StudioError(f"Could not read media info for {path}: {err[-300:]}")
    streams = []
    m = _VID.search(err)
    if m:
        streams.append({"codec_type": "video", "width": int(m.group(1)), "height": int(m.group(2))})
    if re.search(r"Stream #\S+.*?Audio:", err):
        streams.append({"codec_type": "audio"})
    d = _DUR.search(err)
    dur = int(d.group(1)) * 3600 + int(d.group(2)) * 60 + float(d.group(3)) if d else 0.0
    return {"streams": streams, "format": {"duration": f"{dur:.3f}"}}


# ---------------- media path safety ----------------
MEDIA_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".mp4", ".mov", ".webm", ".m4v"}


def safe_media_path(path: str) -> Path:
    """Resolve a user/model-supplied path and allow only image/video files. A prompt-injected model must not be
    able to push arbitrary files (keys, documents) into Flow or into the studio folder."""
    p = Path(path).expanduser()
    if p.suffix.lower() not in MEDIA_EXTS:
        raise StudioError(f"Only image/video files are allowed ({', '.join(sorted(MEDIA_EXTS))}), got '{p.name}'.")
    if not p.is_file():
        raise StudioError(f"File not found: {p}")
    return p


def extract_frame(video: str, out_png: str, which: str = "last") -> str:
    ffmpeg = _need("ffmpeg")
    if which == "first":
        pre = ["-ss", "0"]
    elif which == "last":
        pre = ["-sseof", "-0.1"]
    else:
        pre = ["-ss", str(float(which))]
    cmd = [ffmpeg, "-y", *pre, "-i", video, "-frames:v", "1", "-update", "1", out_png]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0 or not Path(out_png).exists():
        raise StudioError(f"ffmpeg frame extract failed: {r.stderr[-500:]}")
    return out_png


def stitch(clips: list[str], out: str, resolution: str, fps: int = 24) -> str:
    ffmpeg = _need("ffmpeg")
    if not clips:
        raise StudioError("No clips given.")
    for c in clips:
        if not Path(c).exists():
            raise StudioError(f"Clip not found: {c}")
    probes = [_probe(c) for c in clips]
    if resolution == "match_first":
        v = next(s for s in probes[0]["streams"] if s["codec_type"] == "video")
        w, h = int(v["width"]), int(v["height"])
    else:
        m = re.fullmatch(r"(\d+)x(\d+)", resolution)
        if not m:
            raise StudioError("resolution must be like 1920x1080, 1080x1920, or 'match_first'")
        w, h = int(m.group(1)), int(m.group(2))
    inputs, filters, pairs = [], [], []
    for i, (c, pr) in enumerate(zip(clips, probes)):
        inputs += ["-i", c]
        filters.append(f"[{i}:v]scale={w}:{h}:force_original_aspect_ratio=decrease,"
                       f"pad={w}:{h}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p[v{i}]")
        if any(s["codec_type"] == "audio" for s in pr["streams"]):
            filters.append(f"[{i}:a]aresample=48000,aformat=channel_layouts=stereo[a{i}]")
        else:
            dur = float(pr["format"].get("duration", 8))
            filters.append(f"anullsrc=r=48000:cl=stereo,atrim=duration={dur:.3f}[a{i}]")
        pairs.append(f"[v{i}][a{i}]")
    filters.append("".join(pairs) + f"concat=n={len(clips)}:v=1:a=1[v][a]")
    cmd = [ffmpeg, "-y", *inputs, "-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]",
           "-c:v", "libx264", "-crf", "18", "-preset", "medium", "-c:a", "aac", "-b:a", "192k",
           "-movflags", "+faststart", out]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise StudioError(f"ffmpeg stitch failed: {r.stderr[-800:]}")
    return out
