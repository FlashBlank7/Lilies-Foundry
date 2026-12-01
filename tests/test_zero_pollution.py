from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_TERMS = (
    b"elevator", b"fiber", b"guangxian", b"jewelry", b"kingdee", b"cutting_candidates",
    b"candidate_allocation", b"interval_trends", b"rolling_forecast", b"answer_comparison",
    b"replenishment", b"catboost", b"shuaijian", b"procurement", b"purchase_order", b"shipment",
    b"t-smoke", b"t_smoke", b"g3-fiber", b"g3_fiber", b"erp", b"kpi", b"sales", b"forecast_models", b"acceptance_pm",
)
LATER_MODULE = re.compile(r"frontend|foundry|copilot|model[_-]host|distill|web[_-]ui", re.I)
LATER_SYMBOLS = (b"operator_copilot", b"foundry_distill", b"model_host", b"web_ui")


def test_no_business_terms_in_core_or_docker():
    violations = []
    for directory in (ROOT / "src/lilies", ROOT / "docker"):
        assert directory.is_dir()
        for path in sorted(directory.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            relative = path.relative_to(ROOT).as_posix()
            name, content = relative.encode("utf-8").lower(), path.read_bytes().lower()
            haystack = name + b"\n" + content
            for term in FORBIDDEN_TERMS:
                # The required schema identifier "fingerprint" contains the bytes e-r-p.
                if term in (haystack.replace(b"fingerprint", b"-") if term == b"erp" else haystack):
                    violations.append(f"{relative}: {term.decode('ascii')}")
    assert not violations, "\n".join(violations)


def test_no_later_milestone_modules():
    assert not (ROOT / "docker-compose.lite.yml").exists()
    core = ROOT / "src/lilies"
    violations = [path.name for path in ROOT.iterdir() if LATER_MODULE.search(path.name)]
    for path in sorted(core.rglob("*")):
        if "__pycache__" in path.parts:
            continue
        relative = path.relative_to(core).as_posix()
        if LATER_MODULE.search(relative):
            violations.append(relative)
        name = relative.encode("utf-8").lower()
        content = path.read_bytes().lower() if path.is_file() else b""
        for symbol in LATER_SYMBOLS:
            if symbol in name or symbol in content:
                violations.append(f"{relative}: {symbol.decode('ascii')}")
    assert not violations, "\n".join(violations)
