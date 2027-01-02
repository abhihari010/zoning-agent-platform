from __future__ import annotations

import re

from app.models import IntakeResult
from app.orchestrator.pipeline_context import PipelineContext
from app.tools.address_tool import AddressTool
from app.tools.jurisdiction_tool import JurisdictionTool, _is_servable
from app.tools.parcel_tool import ParcelTool


class IntakeTool:
    """Deterministic intake extraction for the local/free default path."""

    def __init__(
        self,
        *,
        address_tool: AddressTool | None = None,
        jurisdiction_tool: JurisdictionTool | None = None,
        parcel_tool: ParcelTool | None = None,
    ) -> None:
        self.address_tool = address_tool or AddressTool()
        self.jurisdiction_tool = jurisdiction_tool or JurisdictionTool()
        self.parcel_tool = parcel_tool or ParcelTool()

    def extract(self, context: PipelineContext) -> IntakeResult:
        from app import services as service_helpers

        if context.location_already_resolved:
            jurisdiction_result = self.jurisdiction_tool.resolve(
                context.normalized_address,
                None,
                None,
                context.jurisdiction_id,
            )
            context.jurisdiction_supported = (
                _is_servable(jurisdiction_result.coverage_status)
                if jurisdiction_result.jurisdiction_id and jurisdiction_result.confidence > 0
                else None
            )
            context.warnings = list(jurisdiction_result.warnings)
            context.address_confidence = 0.8 if context.normalized_address else 0.0
            context.jurisdiction_confidence = jurisdiction_result.confidence
            context.jurisdiction_method = jurisdiction_result.method
            if context.district == "unknown":
                context.district_confidence = 0.0
                context.district_method = "persisted_unknown"
            elif context.district_method == "unknown":
                context.district_confidence = 0.0
                context.district_method = "persisted_unverified"
            return _intent_result(context, service_helpers)

        address_input = context.normalized_address or context.raw_address or ""
        address_result = self.address_tool.normalize(address_input) if address_input else None
        jurisdiction_result = self.jurisdiction_tool.resolve(
            address_result.normalized_address if address_result else context.normalized_address,
            address_result.lat if address_result else None,
            address_result.lng if address_result else None,
            context.jurisdiction_id,
            address_result.address_components if address_result else None,
        )
        parcel_result = self.parcel_tool.lookup(
            address_result.normalized_address if address_result else (context.normalized_address or ""),
            address_result.lat if address_result else None,
            address_result.lng if address_result else None,
            jurisdiction_result.jurisdiction_id or context.jurisdiction_id or "",
        )
        jurisdiction_result, parcel_result = service_helpers.follow_outside_fallback(
            address_result, jurisdiction_result, parcel_result, self.jurisdiction_tool, self.parcel_tool
        )
        context.address_confidence = address_result.confidence if address_result else 0.0
        if address_result is not None:
            context.normalized_address = address_result.normalized_address
        if jurisdiction_result.jurisdiction_id:
            context.jurisdiction_id = jurisdiction_result.jurisdiction_id
        if jurisdiction_result.jurisdiction_name:
            context.jurisdiction_name = jurisdiction_result.jurisdiction_name
        context.jurisdiction_confidence = jurisdiction_result.confidence
        context.jurisdiction_supported = (
            _is_servable(jurisdiction_result.coverage_status)
            if jurisdiction_result.jurisdiction_id and jurisdiction_result.confidence > 0
            else None
        )
        context.warnings = list(jurisdiction_result.warnings)
        context.jurisdiction_method = jurisdiction_result.method
        context.district_confidence = parcel_result.confidence
        context.district_method = parcel_result.method
        context.parcel_id = parcel_result.parcel_id
        context.zoning_code = parcel_result.zoning_code
        if parcel_result.zoning_district:
            context.district = parcel_result.zoning_district

        return _intent_result(context, service_helpers)


def _intent_result(context: PipelineContext, service_helpers) -> IntakeResult:
    legacy_intent = service_helpers.extract_intent(context.combined_description)
    lower = context.combined_description.lower()
    inferred_use = _inferred_use(service_helpers.without_other_uses(lower), legacy_intent.inferred_use)
    possible_triggers = _possible_triggers(lower)
    missing_details = list(legacy_intent.missing_fields)
    confidence = "low" if len(missing_details) >= 3 else ("medium" if missing_details else "high")

    return IntakeResult(
        use_type=_use_type(inferred_use),
        project_scope=_project_scope(lower),
        construction_scope=_construction_scope(lower),
        business_activity=_business_activity(lower, inferred_use),
        possible_triggers=possible_triggers,
        missing_details=missing_details,
        clarification_required=bool(missing_details),
        clarification_questions=[f"Please provide {field}." for field in missing_details],
        confidence=confidence,
        inferred_use=inferred_use,
        user_intent=legacy_intent.user_intent,
        project_category=legacy_intent.project_category,
        address_confidence=context.address_confidence,
        jurisdiction_confidence=context.jurisdiction_confidence,
        jurisdiction_method=context.jurisdiction_method,
        district_confidence=context.district_confidence,
        district_method=context.district_method,
        parcel_id=context.parcel_id,
    )


def _inferred_use(text: str, fallback: str) -> str:
    if any(term in text for term in ["coffee", "cafe", "restaurant"]):
        return "food-service"
    if "bakery" in text and "garage" in text:
        return "home-based-food-business"
    if "bakery" in text:
        return "food-business"
    return fallback


def _use_type(inferred_use: str) -> str:
    if inferred_use in {"home-based-food-business", "food-business", "food-service"}:
        return "food_service"
    return inferred_use.replace("-", "_")


def _project_scope(text: str) -> str:
    if "change of use" in text or "convert" in text or "conversion" in text:
        return "change_of_use"
    if "addition" in text or "build" in text or "construction" in text:
        return "new_or_expanded_construction"
    return "general_review"


# "- <question>: <answer>", as clarification answers are merged into the description.
_FORM_SCOPE = re.compile(r"^- construction scope: (.+)$", re.MULTILINE)
_FORM_CHOICES = {  # the web form's options, in ProjectIntakePanel.tsx
    "no construction": "no_construction",
    "interior renovation": "interior_work",
    "addition": "new_construction",
    "new structure": "new_construction",
}
# Says "construction" so that its answer also settles the missing "construction scope".
NEW_BUILDING_QUESTION = "Does this project involve new construction, meaning a new building or an addition to an existing one?"
_ANSWERED = re.compile(r"^- (?:.*[?.]|[^:\n]*): (?!yes\b)", re.MULTILINE)
_NEGATED = re.compile(r"\b(?:no|not|without|never)\b(?:(?!\b(?:but|and)\b)[^.;,\n])*")
_NEW_BUILDING = re.compile(
    r"\bnew construction\b|\bnew (?:[\w-]+ ){0,3}(?:building|structure)\b|\bground[- ]up\b|(?<!in )\badditions?\b(?! to (?:the )?(?:menu|staff))"
    r"|\badd(?:ing)? (?:an?|another) (?:[\w-]+ ){0,2}(?:story|storey|floor|wing)\b"
    r"|\benlarg(?:e|es|ing|ement)\b|\b(?:expand|expanding|extend|extending) (?:the|an|our|my) (?:[\w-]+ ){0,2}(?:building|house|home|structure)\b"
)
_BUILD = re.compile(r"\b(?:build|construct|constructing|erect|erecting)\b(?![- ]?outs?\b)|\bbuilding (?:an?|one|two|three|four|\d+)\b")


def _construction_scope(text: str) -> str | None:
    """``new_construction`` means a new building or an enlargement: a decision can rest on it (#479).

    ``None`` means the text does not say, "unsure" that the user was asked and does not know.
    ``text`` is lower case. "building" alone is no sign of one: most uses open in an existing building.
    """
    if (at := text.rfind(f"- {NEW_BUILDING_QUESTION.lower()}: ")) >= 0:
        answer = text[at:].split("?: ", 1)[1].split("\n- ")[0].strip()
        if re.match(r"(?:yes|yeah|yep|y|both)\b", answer):
            return "new_construction"
        if re.match(r"(?:no|nope|none|neither|n)\b", answer):
            return "no_construction"
        return _scope_from_words(answer) or "unsure"
    if chosen := _FORM_SCOPE.search(text):
        words = chosen[1].strip().rstrip(".")
        if scope := _FORM_CHOICES.get(words) or _scope_from_words(words):
            return scope
    return _scope_from_words(text)


def _scope_from_words(text: str) -> str | None:
    text = _NEGATED.sub("", _ANSWERED.sub("", text))
    interior = "interior" in text or "renovation" in text
    # "Build" beside interior work is as likely a counter or a wall, so it needs a clearer word there.
    if _NEW_BUILDING.search(text) or (not interior and _BUILD.search(text)):
        return "new_construction"
    if "garage" in text and ("convert" in text or "conversion" in text):
        return "garage_conversion"
    return "interior_work" if interior else None


def _business_activity(text: str, inferred_use: str) -> str | None:
    if "coffee" in text or "cafe" in text:
        return "coffee_shop"
    if "bakery" in text:
        return "bakery"
    if "restaurant" in text:
        return "restaurant"
    if inferred_use != "general":
        return inferred_use.replace("-", "_")
    return None


def _possible_triggers(text: str) -> list[str]:
    triggers: list[str] = []
    if "convert" in text or "change of use" in text or "business" in text:
        triggers.append("change_of_use")
    if (
        "parking" in text
        or "customer" in text
        or "employees" in text
        or any(term in text for term in ["bakery", "coffee", "restaurant", "cafe"])
    ):
        triggers.append("parking")
    if any(term in text for term in ["food", "bakery", "coffee", "restaurant", "cafe"]):
        triggers.append("health_department")
    if any(term in text for term in ["construction", "renovation", "build", "interior"]):
        triggers.append("building_permit")
    if "sign" in text or "signage" in text:
        triggers.append("signage")
    return list(dict.fromkeys(triggers))
