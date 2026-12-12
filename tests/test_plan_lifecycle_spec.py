import re
from pathlib import Path

from jev_file_organizer.plans import APPLY_REFUSALS

ROOT = Path(__file__).resolve().parents[1]


def declared(spec: str, name: str) -> set[str]:
    return set(re.findall(r'"(\w+)"', re.search(rf"^{name} == \{{(.*)\}}", spec, re.M)[1]))


def test_spec_models_every_plan_status() -> None:
    code = (ROOT / "src/jev_file_organizer/plans.py").read_text(encoding="utf-8")
    spec = (ROOT / "specs/PlanLifecycle.tla").read_text(encoding="utf-8")
    written = set(re.findall(r'_transition\(plan_id, document, "(\w+)"\)', code))
    written |= set(re.findall(r'"status": "(\w+)"', code))

    assert written == declared(spec, "Statuses")
    assert set(APPLY_REFUSALS) == declared(spec, "Refused")
