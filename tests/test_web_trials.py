from pathlib import Path
from types import SimpleNamespace

import pytest

from benchmarks import web_trials as web


def test_receipt_requires_one_verified_response_per_request():
    assert web.parse_receipt("line\nRECEIPT 100 3000000 100 0 5 10\n") == [100, 3000000, 100, 0, 5, 10]
    for counts in ("0 0 0 0 1 2", "1 100 0 0 5 9", "1 100 1 1 3 9", "1 100 1 0 9 5"):
        with pytest.raises(ValueError):
            web.parse_receipt("RECEIPT " + counts)
    for count in (0, 2):
        with pytest.raises(ValueError):
            web.parse_receipt("RECEIPT 10 500 10 0 2 3\n" * count)


def test_aborted_work_reaps_started_clients(monkeypatch):
    events = []

    class Client:
        def __init__(self, *args, **kwargs):
            events.append("start")

        def communicate(self, timeout):
            return ("bad receipt", None)

        returncode = 0

    monkeypatch.setattr(web.subprocess, "Popen", Client)
    monkeypatch.setattr(web, "stop", lambda p: events.append("stop"))
    with pytest.raises(ValueError):
        web.load("wrk", [1234], "post", 3)
    assert events == ["start"] * 4 + ["stop"] * 4


def test_source_identity_requires_exactly_declared_change_and_separate_control(tmp_path, monkeypatch):
    config = {}
    for name in ("base", "trial", "control"):
        root = tmp_path / name
        (root / "pcc_gateway").mkdir(parents=True)
        (root / "web_frameworks_app.py").write_text("app")
        (root / "pcc_gateway/http1.py").write_text("changed" if name == "trial" else "original")
        binary = root / "server"
        binary.write_text(name)
        config[name + "_source"] = root
        config[name] = binary
    tool = Path(__file__)
    args = SimpleNamespace(**config, python=tool, compiler=tool, runtime=tool, wrk=tool,
                           aiohttp=tool, carriers=1, route="post", change="pcc_gateway/http1.py")
    with pytest.raises(ValueError, match="pinned"):
        web.identity(args)
    monkeypatch.setattr(web, "AIOHTTP_SOURCE", web.digest(tool))
    monkeypatch.setattr(web.subprocess, "check_output", lambda *a, **kw: "versions")
    assert web.identity(args)["changed_files"] == [args.change]
    args.carriers = 4
    assert web.identity(args)["native_carriers_per_process"] == 4
    assert web.server_command(args, "trial", 3456) == [str(args.trial), "3456", "4"]
    assert web.server_command(args, "reference", 3456) == [str(tool), str(tool), "3456"]
    args.change = "pcc_gateway/web/app.py"
    with pytest.raises(ValueError, match="declared"):
        web.identity(args)
    args.change = "pcc_gateway/http1.py"
    (args.control_source / "web_frameworks_app.py").write_text("different workload")
    with pytest.raises(ValueError, match="control"):
        web.identity(args)
