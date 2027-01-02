"""Reviewed rule inputs shared by the contract editor and candidate selection."""
from datetime import timedelta
import re

from revenue.money import aud_cents, apply_basis_points, commission_gst_amounts

STUDENT_TYPES = {"local": "本地生", "international": "国际生"}
PROOFS = {"arrival": "实际抵澳", "enrolment": "学校注册", "tuition_paid": "学校已收学费",
          "full_year_paid": "全年学费已付清", "refund_checked": "退费情况已核对",
          "schedule": "校方确认的本期申领日期"}
MAX_BANDS = 24


def eligible_editor(target, terms):
    return not terms.get("payment_mode") and terms["profile"] == "standard" and target != ("authority", "ACT")


def field(form, name):
    return str(form.get(name) or "").strip()


def form_policy(form, terms, target):
    existing = terms.get("rule_policy")
    if not eligible_editor(target, terms):
        if field(form, "policy_enabled"):
            raise ValueError("该合同使用独立结算规则。")
        return existing
    if not field(form, "policy_enabled"):
        if existing:
            raise ValueError("已确认的规则须保留并重新核对。")
        return None
    reference = field(form, "policy_reference")
    if field(form, "policy_reviewed") != "1" or not 0 < len(reference) <= 600:
        raise ValueError("请填写条款位置并确认已核对签署原件。")
    waiting, trigger = field(form, "policy_wait_days"), field(form, "policy_payment_trigger")
    if not re.fullmatch(r"\d{1,3}", waiting) or int(waiting) > 365:
        raise ValueError("请明确实际开学后等待天数。")
    triggers = {"invoice_date", "valid_invoice_received"} if target[0] != "authority" else {"invoice_date"}
    if trigger not in triggers:
        raise ValueError("请明确付款期限的起算点。")
    if terms.get("payment_trigger") == "valid_invoice_received" and trigger != terms["payment_trigger"]:
        raise ValueError("本合同已确认按有效发票收件日开始计算付款期限。")
    bands = []
    for index in range(1, MAX_BANDS + 1):
        values = {key: field(form, f"band_{index}_{key}")
                  for key in ("kind", "amount", "year", "grade", "course", "student_type")}
        if not any(values.values()):
            continue
        kind, year, grade = values["kind"], values["year"], values["grade"]
        if (kind not in {"percent", "fixed"} or (year and not re.fullmatch(r"[1-9]|1[0-2]", year))
                or (grade and not re.fullmatch(r"Prep / Foundation|Year (?:[1-9]|1[0-2])", grade))
                or (values["student_type"] and values["student_type"] not in STUDENT_TYPES)
                or len(values["course"]) > 200):
            raise ValueError("请核对档位适用的学年、年级、课程和学生类型。")
        if year and terms["period"] != "each_year":
            raise ValueError("指定第几年计佣时，合同学费周期须选「每年学费」。")
        if grade and (target[0] == "provider" or terms["period"] == "whole_course"):
            raise ValueError("此学费周期或机构类型不支持按中小学年级筛选档位。")
        amount = aud_cents(values["amount"])
        if amount <= 0 or (kind == "percent" and amount > 10000):
            raise ValueError("请填写有效的固定金额或不超过 100% 的比例。")
        bands.append({"kind": kind, "amount": amount, "year": int(year) if year else None,
                      "grade": grade, "course": values["course"], "student_type": values["student_type"]})
    if not bands:
        raise ValueError("请填写至少一档已审核的佣金。")
    dimensions = ("year", "grade", "course", "student_type")
    for index, left in enumerate(bands):
        for right in bands[index + 1:]:
            if all(not left[k] or not right[k] or str(left[k]).casefold() == str(right[k]).casefold()
                   for k in dimensions):
                raise ValueError("佣金档位适用范围重叠，请拆开适用范围。")
    shares = [field(form, f"policy_share_{index}") for index in range(1, 7)]
    if terms.get("claim_instalments"):
        if any(shares):
            raise ValueError("这份合同已有确认的分期条款。")
        phases = terms["claim_instalments"]
    elif any(shares):
        if target[0] != "school" or terms["period"] != "first_year":
            raise ValueError("分期档位适用于按首年学费核对的学校合同。")
        if any(share and not shares[index - 1] for index, share in enumerate(shares) if index):
            raise ValueError("请从第 1 期开始连续填写分期比例。")
        values = [aud_cents(share) for share in shares if share]
        if len(values) < 2 or any(value <= 0 for value in values) or sum(values) != 10000:
            raise ValueError("请填写至少两期，合计须为佣金的 100%。")
        phases = [{"number": index, "share_basis_points": value}
                  for index, value in enumerate(values, 1)]
    else:
        phases = []
    if phases and any(band["kind"] == "fixed" for band in bands):
        shares = [phase.get("share_basis_points") for phase in phases]
        if any(type(share) is not int or share <= 0 for share in shares) or sum(shares) != 10000:
            raise ValueError("固定金额分期须按合同确认每期分配比例，合计须为 100%。")
    return {"reference": reference, "wait_days": int(waiting), "payment_trigger": trigger, "bands": bands,
            "phases": phases, "proof": [key for key in PROOFS if key != "schedule" and field(form, f"policy_{key}") == "1"]}


def policy_band(policy, *, year, grade="", course="", student_type=""):
    matching_context = [band for band in policy["bands"] if (not band["year"] or band["year"] == year)
                        and (not band["grade"] or band["grade"] == grade)
                        and (not band["course"] or band["course"].casefold() == course.strip().casefold())]
    if not student_type and any(band["student_type"] for band in matching_context):
        return None, "请先核对学生类型及对应凭证。"
    matched = [band for band in matching_context if not band["student_type"] or band["student_type"] == student_type]
    if len(matched) != 1:
        return None, "该学生没有唯一适用的已确认佣金档位。"
    return matched[0], ""


def phases_for(terms):
    return terms.get("claim_instalments") or (terms.get("rule_policy") or {}).get("phases", ())


def required_proofs(terms, instalment=None):
    proof = list((terms.get("rule_policy") or {}).get("proof", ()))
    for phase in phases_for(terms):
        if phase["number"] == instalment:
            if phase.get("minimum_interval_months") and not phase.get("interval_start"):
                proof.append("schedule")
            if phase.get("requires_arrival_in_australia"):
                proof.append("arrival")
            if phase.get("requires_full_year_tuition_paid"):
                proof.append("full_year_paid")
    return tuple(dict.fromkeys(proof))


def verified_evidence(form, terms, instalment=None):
    student_type = field(form, "student_type")
    if student_type and student_type not in STUDENT_TYPES:
        raise ValueError("请选择已核对的学生类型。")
    result = {kind: field(form, f"proof_{kind}") for kind in required_proofs(terms, instalment)}
    if any(not value or len(value) > 240 for value in result.values()):
        raise ValueError("请补齐合同要求的申领凭证。")
    return {"student_type": student_type, "claim_proof": result}


def evidence_gap(terms, fact, began, today, instalment=None, *, check_wait=True):
    missing = [PROOFS[kind] for kind in required_proofs(terms, instalment)
               if not fact.get("claim_proof", {}).get(kind)]
    if missing:
        return "待补凭证：" + "、".join(missing) + "。"
    if (policy := terms.get("rule_policy")) and check_wait:
        earliest = began + timedelta(days=policy["wait_days"])
        if earliest > today:
            return f"按合同最早可于 {earliest.isoformat()} 申领。"
    return ""


def band_amount(band, tuition_cents, gst, *, portion=10000):
    """The rate or fixed amount comes from one confirmed rule and GST is explicit."""
    base = band["amount"] if band["kind"] == "fixed" else apply_basis_points(tuition_cents, band["amount"])
    if band["kind"] == "fixed":
        base = apply_basis_points(base, portion)
    return {"commission_band": band, "commission_base_cents": base,
            "rate_basis_points": band["amount"] if band["kind"] == "percent" else 0,
            **commission_gst_amounts(base, gst)}
