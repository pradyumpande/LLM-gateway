import importlib.util
import json

from app.config import PROJECT_ROOT


def _load_generator():
    path = PROJECT_ROOT / "scripts" / "make_dashboard.py"
    spec = importlib.util.spec_from_file_location("make_dashboard", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # __main__ guard: nothing is written
    return module


def test_committed_dashboard_matches_generator():
    gen = _load_generator()
    committed = json.loads(gen.OUT.read_text(encoding="utf-8"))
    assert committed == gen.dashboard, "run: python scripts/make_dashboard.py"


def test_panels_are_well_formed_and_team_filtered():
    gen = _load_generator()
    ids = [p["id"] for p in gen.panels]
    assert len(ids) == len(set(ids)) == 17
    for panel in gen.panels:
        sql = panel["targets"][0]["rawSql"]
        assert panel["datasource"]["uid"] == "gateway-pg"
        assert "$__timeFilter(" in sql
        if "usage_logs" in sql:
            assert "${team:csv}" in sql, panel["title"]
