from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.orchestrator.pipeline_context import PipelineContext
from app.tools.intake_tool import _FORM_CHOICES, NEW_BUILDING_QUESTION, IntakeTool, _construction_scope


def test_intake_tool_preserves_existing_intent_fields() -> None:
    context = PipelineContext(
        project_description="Convert my garage to a bakery with employees and renovation plans.",
        combined_description="Convert my garage to a bakery with employees and renovation plans.",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        district="unknown",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
    )

    result = IntakeTool().extract(context)

    assert result.inferred_use == "home-based-food-business"
    assert result.use_type == "food_service"
    assert "parking" in result.possible_triggers


def test_intake_tool_populates_location_confidence_fields() -> None:
    context = PipelineContext(
        project_description="Open a small bakery with employees and renovation plans.",
        combined_description="Open a small bakery with employees and renovation plans.",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        district="unknown",
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
    )

    result = IntakeTool().extract(context)

    assert result.address_confidence >= 0.9
    assert result.jurisdiction_confidence == 1.0
    assert result.jurisdiction_method == "explicit"
    assert result.district_confidence >= 0.9
    assert result.district_method == "gis_verified"
    assert result.parcel_id == "150029"
    assert context.district == "mixed-use-core"


def test_intake_tool_does_not_mutate_persisted_location() -> None:
    context = PipelineContext(
        project_description="Open a small bakery with employees and renovation plans.",
        combined_description="Open a small bakery with employees and renovation plans.",
        normalized_address="250 S Main St, Blacksburg, VA 24060",
        district="unknown",
        location_already_resolved=True,
        jurisdiction_id="blacksburg-va",
        jurisdiction_name="Blacksburg, VA",
    )

    result = IntakeTool().extract(context)

    assert result.district_method == "persisted_unknown"
    assert result.district_confidence == 0.0
    assert context.district == "unknown"


@pytest.mark.parametrize(
    ("description", "scope"),
    [
        ("Build an apartment building with 24 units; new construction, no employees.", "new_construction"),
        ("Tear down the existing house and build a new house.", "new_construction"),
        ("Build a garage for two cars.", "new_construction"),
        ("Open a restaurant in a new building.", "new_construction"),
        ("Interior renovation of the shop plus a rear addition.", "new_construction"),
        ("Enlarge the existing house by 400 square feet.", "new_construction"),
        ("Add a second story to the house; minor renovation.", "new_construction"),
        ("New construction, no renovation.", "new_construction"),
        # The web form's own options, which decide it whatever the description says.
        ("Open a shop.\n\nStructured zoning facts:\n- Construction scope: New structure\n- Operating hours: 9-5", "new_construction"),
        ("Open a shop.\n\nStructured zoning facts:\n- Construction scope: Addition", "new_construction"),
        ("Build out a shop, new building.\n\nStructured zoning facts:\n- Construction scope: Interior renovation", "interior_work"),
        ("Move into a new building.\n\nStructured zoning facts:\n- Construction scope: No construction", "no_construction"),
        ("Build a house.\n\nStructured zoning facts:\n- Construction scope: not decided", "new_construction"),
        ("Open a shop.\n\nStructured zoning facts:\n- Construction scope: Enlarging the rear", "new_construction"),
        (f"Open a shop.\n\nClarifications:\n- {NEW_BUILDING_QUESTION}: Yes", "new_construction"),
        (f"Open a shop.\n\nClarifications:\n- {NEW_BUILDING_QUESTION}: No, just moving in\n- Hours?: 9-5", "no_construction"),
        (f"Open a shop.\n\nClarifications:\n- {NEW_BUILDING_QUESTION}: Not sure yet", "unsure"),
        (f"Open a shop.\n\nClarifications:\n- {NEW_BUILDING_QUESTION}: A rear addition", "new_construction"),
        ("Open a shop.\n\nClarifications:\n- Please provide construction scope.: New construction", "new_construction"),
        ("Open a shop.\n\nClarifications:\n- Is any new construction planned?: Yes, at the back", "new_construction"),
        # "building" was read as "build", so a use in an existing building looked like a new one.
        ("Open a restaurant with 60 seats in an existing building.", None),
        ("Open a child care center, interior renovation of an existing building.", "interior_work"),
        ("Interior renovation only: build a new counter and two walls.", "interior_work"),
        ("Interior renovation, no additions or new construction.", "interior_work"),
        ("Open a cafe. In addition, sell books. The build-out is minor.", None),
        ("Open a shop.\n\nClarifications:\n- Is any new construction planned?: No", None),
        ("Open a shop.\n\nClarifications:\n- How many sq. ft. is the new building?: 900", None),
        ("Convert the garage into a bakery; minor renovation.", "garage_conversion"),
    ],
)
def test_construction_scope_tells_a_new_building_from_an_existing_one(description: str, scope: str | None) -> None:
    assert _construction_scope(description.lower()) == scope


def test_the_web_forms_construction_options_are_all_understood() -> None:
    """"New structure" was a button in the form that the backend read as nothing said (#479)."""
    panel = Path(__file__).parents[3] / "apps/web/src/features/assistant/ProjectIntakePanel.tsx"
    options = re.search(r"SCOPE_OPTIONS = \[(.*?)\]", panel.read_text(encoding="utf-8"), re.DOTALL)[1]
    assert {option.lower() for option in re.findall(r'"([^"]+)"', options)} == set(_FORM_CHOICES)
