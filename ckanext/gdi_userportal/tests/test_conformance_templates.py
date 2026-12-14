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


def render(name, *, visible, page=PAGE, resource=None, parent_blocks=("notes", "resource_item_title"), asked=None):
    """Render a template; ``ckan_extends`` becomes an extends of an empty parent holding the blocks."""
    source = (TEMPLATES / name).read_text(encoding="utf-8").replace("{% ckan_extends %}", '{% extends "parent" %}')
    parent = "".join("{% block " + block + " %}{% endblock %}" for block in parent_blocks)
    environment = jinja2.Environment(
        loader=jinja2.DictLoader({"parent": parent, "t": source}), autoescape=True, extensions=["jinja2.ext.i18n"]
    )
    helpers = SimpleNamespace(
        gdi_can_see_conformance=lambda: visible,
        gdi_profile_conformance=lambda record: page,
        gdi_resource_conformance=lambda dataset, res: resource,
    )
    def translate(text):
        if asked is not None:
            asked.append(text)
        return text

    # Newstyle gettext, as CKAN installs it: _() fills its placeholders from its own keyword arguments, so
    # _('... %(profile)s') % {...} raises KeyError here as it does in CKAN.
    environment.install_gettext_callables(translate, lambda singular, plural, n: singular if n == 1 else plural, newstyle=True)
    context = {"h": helpers, "pkg": {}, "package": {}, "res": {}}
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


def test_no_text_is_built_from_translated_fragments():
    """A translator gets whole sentences: the words around the profile and the fields are not strings of their own."""
    reason = {"name": "R8", "conformant": False, "missing": [], "reason": "no access layer"}
    pages = [{**PAGE, "profiles": [reason], "failing": [reason]}, PAGE]
    resource = {"error": False, "kind": "sample", "profiles": FAILING, "failing": FAILING}
    asked = []

    for page in pages:
        render("snippets/package_item.html", visible=True, page=page, asked=asked)
        render("snippets/profile_conformance.html", visible=True, page=page, asked=asked)
    render("package/snippets/resource_item.html", visible=True, resource=resource, asked=asked)
    render("snippets/resource_conformance.html", visible=True, resource=resource, asked=asked)

    assert "missing" not in asked and "Does not conform to" not in asked and "Not conformant" not in asked
    for sentence in (
        "Does not conform to %(profile)s: missing %(fields)s",
        "Does not conform to %(profile)s: %(reason)s",
        "does not conform: missing %(fields)s",
        "does not conform: %(reason)s",
    ):
        assert sentence in asked, sentence


def test_the_tooltip_of_a_badge_is_one_sentence_with_the_profile_and_the_fields():
    html = render("snippets/package_item.html", visible=True)

    assert 'title="Does not conform to HealthDCAT-AP R8: missing publisher, contact"' in html
