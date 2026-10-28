"""Local studio logic: unicode safety, ffmpeg without a system install, media path filter."""
import os
import subprocess
import sys
from pathlib import Path

import pytest

from flow_mcp import studio


def _ffmpeg():
    try:
        return studio._need("ffmpeg")
    except studio.StudioError:
        pytest.skip("no ffmpeg available")


def _make_clip(path: Path, color="red", audio=True, secs=1):
    cmd = [_ffmpeg(), "-y", "-f", "lavfi", "-i", f"color=c={color}:s=320x240:r=10:d={secs}"]
    if audio:
        cmd += ["-f", "lavfi", "-i", f"sine=frequency=440:duration={secs}", "-c:a", "aac"]
    cmd += ["-c:v", "libx264", "-pix_fmt", "yuv420p", "-shortest", str(path)]
    subprocess.run(cmd, check=True, capture_output=True)


def test_probe_without_ffprobe(tmp_path):
    clip = tmp_path / "a.mp4"
    _make_clip(clip)
    pr = studio._probe(str(clip))
    v = next(s for s in pr["streams"] if s["codec_type"] == "video")
    assert (v["width"], v["height"]) == (320, 240)
    assert any(s["codec_type"] == "audio" for s in pr["streams"])
    assert 0.5 < float(pr["format"]["duration"]) < 2.0


def test_stitch_and_last_frame(tmp_path):
    a, b = tmp_path / "a.mp4", tmp_path / "b.mp4"
    _make_clip(a, "red")
    _make_clip(b, "blue", audio=False)  # silent clip must be padded, not crash
    out = tmp_path / "joined.mp4"
    studio.stitch([str(a), str(b)], str(out), "match_first")
    assert out.stat().st_size > 1000
    assert 1.5 < float(studio._probe(str(out))["format"]["duration"]) < 3.0
    png = studio.extract_frame(str(out), str(tmp_path / "last.png"), "last")
    assert Path(png).stat().st_size > 100


def test_media_path_filter(tmp_path):
    ok = tmp_path / "ref.png"
    ok.write_bytes(b"x")
    assert studio.safe_media_path(str(ok)) == ok
    for bad in ("id_rsa", "secrets.env", "notes.txt", "key.pem", "x.mp4.exe"):
        f = tmp_path / bad
        f.write_bytes(b"x")
        with pytest.raises(studio.StudioError):
            studio.safe_media_path(str(f))
    with pytest.raises(studio.StudioError):
        studio.safe_media_path(str(tmp_path / "missing.png"))


def test_unicode_roundtrip_under_ascii_locale(tmp_path):
    """Windows defaults text files to cp1252; with an ASCII locale this crashes unless every read/write names
    utf-8. This runs the real code in a child process with the worst-case default encoding."""
    # ASCII-only source with \u escapes: the child runs in a C locale and could not even receive raw unicode.
    code = r"""
from flow_mcp import studio
name = 'Dragon \u9f99 \U0001F525'
studio.project_create(name, 'logline \u2014 caf\u00e9')
studio.save_script(name, '# \u4f60\u597d \U0001F525')
studio.save_script(name, '# v2 \u4f60\u597d')
studio.character_create('M\u00e9i', 'tall \u2014 \u9f99', '', '', '')
print('SCRIPT_OK' if 'v2' in studio.project_get(name)['script'] else 'BAD')
"""
    env = dict(os.environ, FLOW_STUDIO_HOME=str(tmp_path / "home"), LC_ALL="C", LANG="C",
               PYTHONUTF8="0", PYTHONCOERCECLOCALE="0", PYTHONIOENCODING="utf-8",
               PYTHONPATH=str(Path(studio.__file__).parents[1]))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env, encoding="utf-8")
    assert r.returncode == 0, r.stderr[-800:]
    assert "SCRIPT_OK" in r.stdout


def test_bundled_ffmpeg_used_when_no_system_ffmpeg(monkeypatch):
    """A machine with no ffmpeg at all must still work through the imageio-ffmpeg wheel."""
    pytest.importorskip("imageio_ffmpeg")
    monkeypatch.delenv("FLOW_FFMPEG", raising=False)
    monkeypatch.delenv("IMAGEIO_FFMPEG_EXE", raising=False)
    monkeypatch.setattr(studio.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(studio, "_extra_bin_dirs", lambda: [])
    path = studio._need("ffmpeg")
    assert Path(path).exists() and "imageio_ffmpeg" in path and "binaries" in path


def test_missing_ffmpeg_message_is_actionable(monkeypatch):
    monkeypatch.delenv("FLOW_FFMPEG", raising=False)
    monkeypatch.setattr(studio.shutil, "which", lambda *_a, **_k: None)
    monkeypatch.setattr(studio, "_extra_bin_dirs", lambda: [])
    monkeypatch.setitem(sys.modules, "imageio_ffmpeg", None)  # makes `import imageio_ffmpeg` raise ImportError
    with pytest.raises(studio.StudioError, match="imageio-ffmpeg"):
        studio._need("ffmpeg")
