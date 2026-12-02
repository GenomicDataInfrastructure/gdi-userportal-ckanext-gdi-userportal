# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
Acceptance test for ADR 0001: with only ``gdi_current`` enabled, the generated
dataset schema is the schema the stack loaded before the generator existed.

``scheming/schemas/dataset_multilingual.yaml`` is that baseline. It stays in the
tree unchanged, and this test fails when it and the ``gdi_current`` pack drift apart.
"""

import yaml
from conftest import STATIC_DATASET_SCHEMA


def _baseline():
    return yaml.safe_load(STATIC_DATASET_SCHEMA.read_text(encoding="utf-8"))


def _names(fields):
    return [field["field_name"] for field in fields]


def test_dataset_fields_keep_the_form_order(generator):
    generated = generator.build_schema(["gdi_current"]).schema

    assert _names(generated["dataset_fields"]) == _names(_baseline()["dataset_fields"])


def test_resource_fields_keep_the_form_order(generator):
    generated = generator.build_schema(["gdi_current"]).schema

    assert _names(generated["resource_fields"]) == _names(_baseline()["resource_fields"])


def test_every_field_is_identical(generator):
    generated = generator.build_schema(["gdi_current"]).schema
    baseline = _baseline()

    for section in ("dataset_fields", "resource_fields"):
        for got, want in zip(generated[section], baseline[section]):
            assert got == want, f"{section}.{want['field_name']} differs"


def test_generated_schema_equals_the_static_schema(generator):
    generated = generator.build_schema(["gdi_current"]).schema

    assert generated == _baseline()


def test_the_rendered_yaml_loads_back_to_the_static_schema(generator):
    rendered = generator.render_schema(generator.build_schema(["gdi_current"]).schema)

    assert yaml.safe_load(rendered) == _baseline()


def test_rendered_yaml_has_no_anchors(generator):
    """Scheming reads the file with a plain loader; aliases would be fragile."""
    rendered = generator.render_schema(generator.build_schema(["gdi_current"]).schema)

    assert " &id" not in rendered and " *id" not in rendered


# --- with healthdcat_r8 enabled after gdi_current ---------------------------------------
#
# The first pack listed wins a field both packs define differently, so with gdi_current first every field
# gdi_current defines keeps its static definition. What R8 changes is checked here: which fields it adds,
# and that its redefines entries name exactly the fields that differ. A wrong redefines entry, or one that
# is missing, fails. An overrides entry of R8 only changes R8's own copy, so it is checked by the R8 tests.

R8_ADDED_DATASET_FIELDS = {"alternative_title", "custodian", "has_structured_data", "hdab_coordinator", "related_resource", "source", "variables"}
R8_ADDED_RESOURCE_FIELDS = {"checksum", "has_policy"}


def _gdi_first(generator):
    return generator.build_schema(["gdi_current", "healthdcat_r8"])


def test_with_r8_after_gdi_every_gdi_field_keeps_its_static_definition(generator):
    merged = _gdi_first(generator).schema
    baseline = _baseline()

    for section in ("dataset_fields", "resource_fields"):
        by_name = {field["field_name"]: field for field in merged[section]}
        for want in baseline[section]:
            assert by_name[want["field_name"]] == want, f"{section}.{want['field_name']} differs"


def test_with_r8_after_gdi_r8_adds_exactly_its_own_fields(generator):
    merged = _gdi_first(generator).schema
    baseline = _baseline()

    added = {
        "dataset_fields": set(_names(merged["dataset_fields"])) - set(_names(baseline["dataset_fields"])),
        "resource_fields": set(_names(merged["resource_fields"])) - set(_names(baseline["resource_fields"])),
    }
    assert added == {"dataset_fields": R8_ADDED_DATASET_FIELDS, "resource_fields": R8_ADDED_RESOURCE_FIELDS}


def test_the_redefines_of_r8_are_exactly_the_fields_the_two_packs_define_differently(generator):
    conflicted = {conflict["field"] for conflict in _gdi_first(generator).conflicts}
    redefined = set(generator.Registry().pack("healthdcat_r8").redefines)

    assert conflicted - redefined == set(), "defined differently without a redefines entry"
    assert redefined - conflicted == set(), "redefines entries that no longer differ"
