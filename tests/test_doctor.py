from flow_mcp import doctor


def test_doctor_runs_and_reports_every_check():
    res = doctor.run()
    names = {r["check"] for r in res}
    assert {"python>=3.10", "mcp sdk", "playwright", "google chrome", "ffmpeg", "studio folder writable",
            "debug port", "flow login saved", "spend limits"} <= names
    assert all({"check", "ok", "detail", "fix", "required"} <= set(r) for r in res)


def test_doctor_never_starts_chrome(monkeypatch):
    import flow_mcp.config as config
    called = []
    monkeypatch.setattr(config, "spawn_detached", lambda *a, **k: called.append(1))
    doctor.run()
    assert not called
