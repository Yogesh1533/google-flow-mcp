import os
import sys
import tempfile
from pathlib import Path

# Isolate every test run from a real FlowStudio folder BEFORE flow_mcp is imported.
_TMP = tempfile.mkdtemp(prefix="flowstudio-test-")
os.environ["FLOW_STUDIO_HOME"] = _TMP
os.environ.setdefault("FLOW_LICENSE_CHECK", "off")  # real startup check is tested in test_licensing.py
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
