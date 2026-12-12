"""Small, runnable starting points for internal workflow packages."""
from __future__ import annotations

import json
import re
import tempfile
from pathlib import Path, PureWindowsPath
from typing import Optional

from .compiler import _package_name, _write, compile_or_validate_package


TEMPLATES = {
    "tabular_batch": ("表格批处理", ["表头映射", "数值守恒", "异常复核"]),
    "http_sync": ("接口同步", ["接口拉取", "幂等回写", "异常复核"]),
    "llm_review_gate": ("模型审核", ["表头映射", "模型分类", "异常复核"]),
}


def recommend_templates(capabilities=()):
    wanted = set(capabilities)
    result = [dict(template_id=key, name=name, capabilities=tags,
                   matched=sorted(wanted.intersection(tags)), missing=sorted(wanted.difference(tags)))
              for key, (name, tags) in TEMPLATES.items()]
    return sorted(result, key=lambda item: -len(item["matched"]))


def _text(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _generate(root, template, package_id, name):
    nodes = []
    manifest = dict(package_id=package_id, name=name, version="1.0.0", nodes=nodes)

    def step(key, kind, title, **config):
        nodes.append(dict(id=key, type=kind, title=title, config=config,
                          depends_on=[nodes[-1]["id"]] if nodes else []))

    rules = [dict(kind="row_count")]
    if template == "http_sync":
        field = "value"
        manifest["connector_slots"] = [dict(slot="external_api", required_methods=["GET", "POST"],
                                           required_paths=["/records", "/results", "/status"])]
        step("intake", "input_form", "设置阈值",
             parameters=[dict(name="minimum", label="最低值", param_type="float", default=0)])
        step("pull_records", "http_step", "拉取记录", connector_slot="external_api", method="GET", path="/records")
        (root / "mocks").mkdir()
        _write(root / "mocks/http_fixture.json", {"responses": {"GET /records": {
            "items": [dict(id="A", value=12), dict(id="B", value=-1)]}}})
        step("transform_records", "python_step", "检查数值", script="steps/transform_records.py", output_keys=["records"])
        _text(root, "steps/transform_records.py", '''def main(ctx):
    rows = ctx["upstream_outputs"]["pull_records"]["items"]
    for index, row in enumerate(rows):
        row["source_row_index"] = index
        try:
            valid = float(row["value"]) >= ctx["params"]["minimum"]
        except (KeyError, TypeError, ValueError):
            valid = False
        row["quarantined"] = not valid
        row["quarantine_reason"] = "" if valid else "数值无效或低于阈值"
    return {"records": rows}
''')
    else:
        review = template == "llm_review_gate"
        field = "text" if review else "amount"
        columns = [dict(canonical_name="id", label="编号", dtype="string"),
                   dict(canonical_name=field, label="内容" if review else "金额", dtype="string" if review else "float")]
        step("intake", "input_form", "导入表格", inputs=[dict(key="table", kind="csv", description="数据记录")],
             column_mappings=[dict(table_key="table", columns=columns)])
        if review:
            schema = dict(type="object", additionalProperties=False, required=["quarantined", "quarantine_reason"],
                          properties=dict(quarantined=dict(type="boolean"), quarantine_reason=dict(type="string")))
            step("classify_record", "llm_step", "逐行分类", source_step="intake", records_key="table",
                 model_slot="review_model", prompt_template="prompts/classify.txt", output_schema=schema)
            _text(root, "prompts/classify.txt", "判断内容是否明确。含义不明时标记为待复核，说明原因。只返回规定的 JSON 对象。\n")
            _text(root, "samples/sample_input.csv", "id,text\nA,已确认\nB,待定\n")
            (root / "mocks").mkdir()
            _write(root / "mocks/llm_responses.json", {
                json.dumps({"row": dict(id=key, text=text), "params": {}}, ensure_ascii=False, allow_nan=False):
                dict(quarantined=bool(reason), quarantine_reason=reason)
                for key, text, reason in [("A", "已确认", ""), ("B", "待定", "内容不明确"), ("B", "已确认", "")]})
        else:
            rules.append(dict(kind="numeric_sum", field=field))
            _text(root, "samples/sample_input.csv", "id,amount\nA,12\nB,-1\n")
            step("compute_metrics", "python_step", "计算合计", script="steps/compute_metrics.py", output_keys=["records"])
            _text(root, "steps/compute_metrics.py", '''def main(ctx):
    rows = ctx["inputs"]["table"]
    for row in rows:
        row["quarantined"] = type(row["amount"]) not in (int, float) or row["amount"] < 0
        row["quarantine_reason"] = "金额无效或为负" if row["quarantined"] else ""
    total = sum(row["amount"] for row in rows if not row["quarantined"])
    return {"records": rows, "summary": {"total": total}}
''')
    step("quality_gate", "gate_step", "审核门禁", source_step=nodes[-1]["id"], editable_columns=[field],
         conservation_rules=rules)
    if template == "http_sync":
        step("push_records", "http_step", "回写通过记录", connector_slot="external_api", method="POST", path="/results",
             source_step="quality_gate", records_key="passed_rows", operation_key_fields=["id"],
             body_template=dict(id="{row.id}", value="{row.value}"), outcome_query=dict(path="/status"))
    _write(root / "manifest.json", manifest)
    _text(root, "tests/test_package.py", '''from pathlib import Path
from foundry.compiler import compile_or_validate_package


def test_package():
    assert compile_or_validate_package(Path(__file__).resolve().parents[1])["nodes"]
''')


def scaffold_package(target_dir: Path, template_id: str, package_id: Optional[str] = None,
                     name: Optional[str] = None) -> dict:
    target = Path(target_dir)
    if not target.name or target.name == ".." or template_id not in TEMPLATES:
        raise ValueError("请指定有效目录和模板")
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    if not target.name.endswith(".lilies"):
        target = target.with_name(target.name + ".lilies")
    _package_name(target.name)
    if package_id is None:
        package_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", target.stem).strip("-_") or template_id
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", package_id) or PureWindowsPath(package_id).is_reserved():
        raise ValueError("包标识须以字母或数字开头，仅允许字母、数字、下划线和短横线")
    if target.exists() or target.is_symlink():
        raise FileExistsError(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".staging-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        staged.mkdir()
        _generate(staged, template_id, package_id, (name or "").strip() or TEMPLATES[template_id][0])
        result = compile_or_validate_package(staged)
        staged.rename(target)
    return dict(project=str(target.resolve()), **result)
