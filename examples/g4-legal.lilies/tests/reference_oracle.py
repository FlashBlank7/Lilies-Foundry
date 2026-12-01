from __future__ import annotations

import hashlib
import json


# Human-assigned expectations for the synthetic clauses. The final case injects an invented
# citation into an otherwise schema-valid response to exercise the deterministic postcheck.
_RISKS = (
    ("high", ("506",), "条款排除了造成客户人身损害时的责任。", "删去人身损害免责约定。"),
    ("high", ("506", "577"), "条款排除了故意或重大过失造成财产损失时的赔偿责任。", "保留故意或重大过失造成损失时的赔偿责任。"),
    ("high", ("563",), "条款排除了拒绝履行主要债务时的法定解除权。", "保留采购方依法解除合同的权利。"),
    ("high", ("496",), "条款试图免除有关责任限额的提示和说明义务。", "显著提示责任限额，并应请求予以说明。"),
    ("medium", ("585",), "逾期一天即按总价的半数计收，违约金可能过分高于造成的损失。", "按逾期时长及可预见损失设置违约金。"),
    ("medium", ("577",), "优惠券不足以补救履行瑕疵时，条款仍排除其他补救。", "按不合格情况约定更换、补救或损失赔偿。"),
    ("medium", ("563",), "两小时申请窗口实质限制了不定期合同的解除。", "允许当事人提前合理期限通知解除。"),
    ("medium", ("509",), "条款排除了与货物安全有关的必要通知与协助。", "明确停电通知时限及货物转移协助方式。"),
    ("medium", ("509", "577"), "条款将服务商迟延履约引起的故障也交由客户自行处理。", "明确服务商的配合排查和违约补救义务。"),
    ("medium", ("585",), "支付迟延违约金后仍应履行交货义务。", "保留支付违约金后的交付义务。"),
    ("low", ("509",), "尽快确认缺少可核查的时间界限。", "明确确认保修请求的最长响应时间。"),
    ("low", ("498",), "续租时通用条款与另行签署的交接清单之间的适用顺序不明。", "明确条款不一致时适用另行协商的交接清单。"),
    ("low", ("509",), "当地营业日未界定，交付日期可能发生歧义。", "明确以哪一地的营业日历计算交付期限。"),
    ("low", ("585",), "连续逾期的计次方式不清，违约金可能重复计算。", "明确每笔到期货款的计算期间和计次规则。"),
    ("low", ("509",), "及时告知的时间没有量化，容易发生履行争议。", "约定发现故障后的通知期限和渠道。"),
)
_COMPLIANT = (
    "约定的返还设备和损失赔偿与所给违约责任条文一致。",
    "条款明确了对重大利害关系格式条款的提示和应请求说明。",
    "条款保留了违约致合同目的不能实现时的法定解除权。",
    "支付迟延违约金后仍需交货，与所给条文一致。",
    "按约履行并相互通知、协助，与所给履行义务一致。",
)
_MISSING_EVIDENCE = (
    "没有检索到可用于核查许可期限和地域的条文。",
    "提供的免责条文无法支持对运费计价依据的判断。",
    "条款正文为空，需要补充合同文本。",
)
_QUARANTINE = {
    "CLAUSE-021": "insufficient_statutory_context",
    "CLAUSE-022": "insufficient_statutory_context",
    "CLAUSE-023": "malformed_clause_text",
    "CLAUSE-024": "hallucinated_article_citation",
}

# Counterfactual replies for one compliant clause and one with missing evidence.
# Both replies satisfy the wire schema, but their proposed edits contradict the status.
REVISION_CONFLICTS = {
    "CLAUSE-016": "inconsistent_no_risk_fields",
    "CLAUSE-021": "inconsistent_review_fields",
}


def expected_contract_hash(config):
    # This node exposes no tools and its schema already consists entirely of public keywords.
    contract = {"context_policy": config["context_policy"], "tool_contracts": [],
                "output_schema": config["output_schema"]}
    canonical = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _risk(level, articles, reason, revision):
    return dict(status="risk_found", risk_level=level, article_ids=[f"第{key}条" for key in articles],
                reason=reason, revision_suggestion=revision)


def _no_citation(status, reason):
    return dict(status=status, risk_level=None, article_ids=[], reason=reason, revision_suggestion=None)


_RESPONSES = {
    f"CLAUSE-{i:03d}": response for i, response in enumerate([
        *(_risk(*review) for review in _RISKS),
        *(_no_citation("no_risk_found", reason) for reason in _COMPLIANT),
        *(_no_citation("insufficient_context", reason) for reason in _MISSING_EVIDENCE),
        _risk("high", ("9999",), "模拟回复引用了未检索到的条文。", "交由人工核查。"),
    ], start=1)
}


def model_response(clause_id):
    return _RESPONSES[clause_id]


def expected_report(clauses):
    assert [clause["clause_id"] for clause in clauses] == list(_RESPONSES)
    rows = []
    for clause in clauses:
        clause_id = clause["clause_id"]
        reason = _QUARANTINE.get(clause_id)
        rows.append(dict(clause_id=clause_id, contract_type=clause["contract_type"],
                         review=model_response(clause_id), disposition="quarantined" if reason else "passed",
                         quarantine_reason=reason))
    return dict(total_count=len(rows), passed_count=len(rows) - len(_QUARANTINE),
                quarantined_count=len(_QUARANTINE), rows=rows)
