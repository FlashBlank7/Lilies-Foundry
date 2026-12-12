from __future__ import annotations

import shlex
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
FORBIDDEN_TERMS = (
    b"elevator", b"fiber", b"guangxian", b"jewelry", b"kingdee", b"cutting_candidates",
    b"candidate_allocation", b"interval_trends", b"rolling_forecast", b"answer_comparison",
    b"replenishment", b"catboost", b"shuaijian", b"procurement", b"purchase_order", b"shipment",
    b"t-smoke", b"t_smoke", b"g3-fiber", b"g3_fiber", b"erp", b"kpi", b"sales", b"forecast_models", b"acceptance_pm",
    b"legal", b"statute", b"contract_review", b"civil_code", b"wafer", b"secom",
)


def appliance_files():
    for directory in (ROOT / "src/lilies", ROOT / "docker"):
        assert directory.is_dir()
        yield from (p for p in sorted(directory.rglob("*")) if p.is_file() and "__pycache__" not in p.parts)
    yield from sorted(ROOT.glob("docker-compose.*.yml"))


def test_no_business_terms_in_either_toolchain():
    violations = []
    sources = [*appliance_files(), *(ROOT / "foundry").rglob("*.py"), *(ROOT / "foundry/skills").rglob("*.md")]
    for path in sources:
        relative = path.relative_to(ROOT).as_posix()
        haystack = relative.encode("utf-8").lower() + b"\n" + path.read_bytes().lower()
        for term in FORBIDDEN_TERMS:
            # The required schema identifier "fingerprint" contains the bytes e-r-p.
            if term in (haystack.replace(b"fingerprint", b"-") if term == b"erp" else haystack):
                violations.append(f"{relative}: {term.decode('ascii')}")
    assert not violations, "\n".join(violations)


def test_appliance_excludes_internal_toolchain():
    assert (ROOT / "docker-compose.lite.yml").is_file()
    assert (ROOT / "docker-compose.ai.yml").is_file()
    violations = []
    for path in appliance_files():
        relative = path.relative_to(ROOT).as_posix()
        name = relative.encode("utf-8").lower()
        content = path.read_bytes().lower()
        for symbol in (b"foundry", b"distill"):
            if symbol in name or symbol in content:
                violations.append(f"{relative}: {symbol.decode('ascii')}")
    assert not violations, "\n".join(violations)


def test_no_benchmark_identifiers_in_toolchains():
    terms = (b"raw_student_1_5b", b"sft_lora_1_5b", b"dpo_lora_1_5b", b"teacher_blind_eval",
             b"clauses_train", b"clauses_blind_eval", b"g4_legal")
    files = (p for p in (ROOT / "foundry").rglob("*") if p.is_file() and "__pycache__" not in p.parts)
    for path in (*appliance_files(), *files):
        relative = path.relative_to(ROOT).as_posix()
        content = relative.encode().lower() + b"\n" + path.read_bytes().lower()
        if relative == "foundry/distill.py":
            assert content.count(b'"colab_metrics.json"') == 1
            content = content.replace(b'"colab_metrics.json"', b'""')
        for term in (*terms, b"colab"):
            assert term not in content, f"{relative}: {term.decode()}"


def test_appliance_image_copies_only_runtime_sources_from_checkout():
    dockerfile = (ROOT / "docker/appliance.Dockerfile").read_text(encoding="utf-8")
    for line in dockerfile.replace("\\\n", " ").splitlines():
        words = shlex.split(line, comments=True)
        if words and words[0].upper() in ("ADD", "COPY") and not any(w.startswith("--from=") for w in words):
            sources = [w for w in words[1:-1] if not w.startswith("--")]
            assert sources and all(s.rstrip("/") in ("src", "pyproject.toml") for s in sources), line
