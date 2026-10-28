"""A download byte-identical to an earlier file in the project is an old tile, not this job's output.
Run: python tests/test_duplicate_guard.py"""
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from flow_mcp import server  # noqa: E402


def test_duplicate_guard():
    with tempfile.TemporaryDirectory() as d:
        pdir = Path(d)
        old = pdir / "frames-to-video_aaaa1111_1_1080p.mp4"
        old.write_bytes(b"old clip bytes")
        (pdir / "_misdownloads").mkdir()
        mis = pdir / "_misdownloads" / "x_bbbb2222_1_1080p.mp4"
        mis.write_bytes(b"moved clip")
        new = pdir / "text-to-video_cccc3333_1_1080p.mp4"
        new.write_bytes(b"fresh clip bytes")
        assert server._duplicate_of(new, pdir) is None
        same_job = pdir / "text-to-video_cccc3333_2_1080p.mp4"
        same_job.write_bytes(b"fresh clip bytes")  # sibling of the same job is never a "duplicate"
        assert server._duplicate_of(new, pdir) is None
        dup = pdir / "text-to-video_cccc3333_3_1080p.mp4"
        dup.write_bytes(b"old clip bytes")
        assert server._duplicate_of(dup, pdir) == old
        dup2 = pdir / "text-to-video_cccc3333_4_1080p.mp4"
        dup2.write_bytes(b"moved clip")
        assert server._duplicate_of(dup2, pdir) == mis


if __name__ == "__main__":
    test_duplicate_guard()
    print("PASS test_duplicate_guard")
