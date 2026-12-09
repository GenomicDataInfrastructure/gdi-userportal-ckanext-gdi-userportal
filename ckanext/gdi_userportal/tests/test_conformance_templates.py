# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""The conformance badges are for sysadmins and editors: a visitor sees nothing about conformance, except the label
of a sample or analytics distribution."""

from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest

TEMPLATES = Path(__file__).parents[1] / "templates"

FAILING = [{"name": "HealthDCAT-AP R8", "conformant": False, "missing": ["publisher", "contact"]}]
PAGE = {"error": False, "basis": "source", "access_layer": None, "profiles": FAILING, "failing": FAILING}


def render(name, *, visible, page=PAGE, resource=None, parent_blocks=("notes", "resource_item_title")):
    """Render a template; ``ckan_extends`` becomes an extends of an empty parent holding the blocks."""
    source = (TEMPLATES / name).read_text(encoding="utf-8").replace("{% ckan_extends %}", '{% extends "parent" %}')
    parent = "".join("{% block " + block + " %}{% endblock %}" for block in parent_blocks)
    environment = jinja2.Environment(loader=jinja2.DictLoader({"parent": parent, "t": source}), autoescape=True)
    helpers = SimpleNamespace(
        gdi_can_see_conformance=lambda: visible,
        gdi_profile_conformance=lambda record: page,
        gdi_resource_conformance=lambda dataset, res: resource,
    )
    context = {"h": helpers, "_": lambda text: text, "pkg": {}, "package": {}, "res": {}}
    return environment.get_template("t").render(**context)


def test_an_editor_sees_the_not_conformant_badge_in_the_search_result_as_one_string():
    html = render("snippets/package_item.html", visible=True)

    assert "Not conformant: HealthDCAT-AP R8 (2 missing)" in html


def test_a_visitor_sees_no_badge_in_the_search_result():
    html = render("snippets/package_item.html", visible=False)

    assert "Not conformant" not in html and "HealthDCAT-AP R8" not in html


def test_an_editor_sees_the_conformance_of_the_dataset_page_and_a_visitor_does_not():
    assert "does not conform" in render("snippets/profile_conformance.html", visible=True)
    assert render("snippets/profile_conformance.html", visible=False).strip() == ""


def test_a_failure_to_compute_is_for_editors_too():
    page = {"error": True}

    assert "Conformance unavailable" in render("snippets/profile_conformance.html", visible=True, page=page)
    assert "Conformance unavailable" not in render("snippets/profile_conformance.html", visible=False, page=page)


@pytest.mark.parametrize("kind, label", [("sample", "Sample"), ("analytics", "Analytics")])
def test_a_sample_or_analytics_distribution_is_labelled_for_everyone(kind, label):
    resource = {"error": False, "kind": kind, "profiles": FAILING, "failing": FAILING}
    visitor = render("package/snippets/resource_item.html", visible=False, resource=resource)

    assert label in visitor
    assert "Not conformant" not in visitor


def test_a_plain_distribution_gets_no_label_and_a_visitor_no_badge():
    resource = {"error": False, "kind": "distribution", "profiles": FAILING, "failing": FAILING}
    visitor = render("package/snippets/resource_item.html", visible=False, resource=resource)
    editor = render("package/snippets/resource_item.html", visible=True, resource=resource)

    assert "badge" not in visitor
    assert "Distribution" not in editor and "Not conformant: HealthDCAT-AP R8 (2 missing)" in editor


def test_the_distribution_page_has_no_grey_distribution_badge():
    resource = {"error": False, "kind": "distribution", "profiles": FAILING, "failing": FAILING}

    html = render("snippets/resource_conformance.html", visible=True, resource=resource)

    assert "bg-secondary" not in html and "does not conform" in html
    assert render("snippets/resource_conformance.html", visible=False, resource=resource).strip() == ""
