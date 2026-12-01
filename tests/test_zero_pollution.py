from __future__ import annotations

import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_TERMS = (
    b"elevator", b"fiber", b"guangxian", b"jewelry", b"kingdee", b"cutting_candidates",
    b"candidate_allocation", b"interval_trends", b"rolling_forecast", b"answer_comparison",
    b"replenishment", b"catboost", b"shuaijian", b"procurement", b"purchase_order", b"shipment",
    b"t-smoke", b"t_smoke", b"g3-fiber", b"g3_fiber", b"erp", b"kpi", b"sales", b"forecast_models", b"acceptance_pm",
    b"legal", b"statute", b"contract_review", b"civil_code",
)
LATER_MODULE = re.compile(r"foundry|distill", re.I)
LATER_SYMBOLS = (b"foundry", b"distill")


def appliance_files():
    for directory in (ROOT / "src/lilies", ROOT / "docker"):
        assert directory.is_dir()
        yield from (p for p in sorted(directory.rglob("*")) if p.is_file() and "__pycache__" not in p.parts)
    yield from sorted(ROOT.glob("docker-compose.*.yml"))


def test_no_business_terms_in_core_or_docker():
    violations = []
    for path in appliance_files():
        relative = path.relative_to(ROOT).as_posix()
        haystack = relative.encode("utf-8").lower() + b"\n" + path.read_bytes().lower()
        for term in FORBIDDEN_TERMS:
            # The required schema identifier "fingerprint" contains the bytes e-r-p.
            if term in (haystack.replace(b"fingerprint", b"-") if term == b"erp" else haystack):
                violations.append(f"{relative}: {term.decode('ascii')}")
    assert not violations, "\n".join(violations)


def test_no_later_milestone_modules():
    assert (ROOT / "docker-compose.lite.yml").is_file()
    assert (ROOT / "docker-compose.ai.yml").is_file()
    violations = [path.name for path in ROOT.iterdir() if LATER_MODULE.search(path.name)]
    for path in appliance_files():
        relative = path.relative_to(ROOT).as_posix()
        if LATER_MODULE.search(relative):
            violations.append(relative)
        name = relative.encode("utf-8").lower()
        content = path.read_bytes().lower()
        for symbol in LATER_SYMBOLS:
            if symbol in name or symbol in content:
                violations.append(f"{relative}: {symbol.decode('ascii')}")
    assert not violations, "\n".join(violations)
