"""Approved local student fees, based on the signed contract's GST treatment."""

from decimal import Decimal, InvalidOperation

from contract_domain import snapshot_payload
from revenue.client_fee_rules import MissingFeeRule, ResolvedClientFeeRule
from student_category import LOCAL_FEE_CENTS, LOCAL_FEE_POLICY


def rule(engagement_date):
    return ResolvedClientFeeRule(
        LOCAL_FEE_POLICY, LOCAL_FEE_POLICY, LOCAL_FEE_CENTS, LOCAL_FEE_POLICY,
        {"student_category": "local"}, {"kind": "fixed_local_student_fee"}, engagement_date,
    )


def contract_gst(contract):
    contract = dict(contract)
    commercial = snapshot_payload(contract.get("standalone_data_json")).get("commercial") or {}
    base = Decimal(LOCAL_FEE_CENTS) / 100
    gst_applies = contract.get("service_fee_currency") == "澳洲公户"
    if commercial:
        gst_applies = commercial.get("gst_treatment") == "EXCLUSIVE"
    gst = base * Decimal("0.10") if gst_applies else Decimal(0)
    try:
        matches = (
            Decimal(str(contract.get("consulting_and_visa_service_fee"))) == base
            and Decimal(str(contract.get("discount_amount") or "0")) == 0
            and Decimal(str(contract.get("final_fee_amount"))) == base + gst
        )
    except InvalidOperation:
        matches = False
    if not matches:
        raise MissingFeeRule("本地生签署合同的服务费应为 A$2,400，GST 按现行规则计算，请核对合同金额。")
    return int(gst * 100)
