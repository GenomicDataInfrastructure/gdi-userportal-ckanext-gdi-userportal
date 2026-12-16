# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
Every supported mode, through CKAN itself: the generated schema is loaded by ckanext-scheming, and a dataset is
created, read back and updated with the real actions.

The other tests of the packs check the generated schema as data. A wrong preset or validator name in a pack only
shows when scheming loads the schema and a dataset is validated against it, which is what this module does. It
needs the CKAN test setup (PostgreSQL, Solr, Redis and the plugins of ``test.ini``):

    pytest --ckan-ini=test.ini ckanext/gdi_userportal/tests/profile_packs/test_ckan_package_create.py

The three modes are the ones the README of the packs ("Supported modes") lists.
"""

import pytest

pytest.importorskip("ckan")

from bs4 import BeautifulSoup  # noqa: E402
from ckan.tests import factories, helpers  # noqa: E402

from ckanext.gdi_userportal.profile_packs import generator  # noqa: E402

MODES = {
    "gdi_current": ["gdi_current"],
    "healthdcat_r8": ["healthdcat_r8"],
    "gdi_current_then_r8": ["gdi_current", "healthdcat_r8"],
}

HEAL = "http://publications.europa.eu/resource/authority/data-theme/HEAL"
LEGISLATION = "http://data.europa.eu/eli/reg/2025/327/oj"
CONTACT_PAGES = ["https://example.org/contact", "https://example.org/support"]


@pytest.fixture(params=list(MODES), ids=list(MODES))
def mode(request, tmp_path, ckan_config, monkeypatch):
    """Generates the schema of one mode, points scheming at it and only then loads the plugins."""
    if not request.config.pluginmanager.hasplugin("ckan"):
        pytest.skip("needs the CKAN pytest plugin and its database (run with --ckan-ini, not with -p no:ckan)")
    options = generator.generate(" ".join(MODES[request.param]), MODES[request.param][0], tmp_path)
    for option in options:
        key, _, value = option.partition(" = ")
        if key.startswith("scheming."):
            monkeypatch.setitem(ckan_config, key, value)
    request.getfixturevalue("clean_db")
    request.getfixturevalue("with_plugins")
    request.getfixturevalue("migrate_db_for")("harvest")  # the harvest plugin of test.ini has tables of its own
    request.getfixturevalue("clean_index")
    return request.param


def dataset(mode, organization):
    """What a harvest or a user sends in every mode, plus the properties of the pack that adds them."""
    data = {
        "name": f"dataset-{mode.replace('_', '-')}",
        "owner_org": organization["id"],
        "title_translated": {"en": "A dataset"},
        "notes_translated": {"en": "A description"},
        "identifier": "ds-1",
        "theme": [HEAL],
        "applicable_legislation": [LEGISLATION],
        # R8 allows one e-mail and one page on a vcard:Kind, but a source that sends more must not lose them
        "contact": [{"name": "Support", "email": "support@example.org", "url": CONTACT_PAGES}],
        "resources": [{"name": "A file", "url": "https://example.org/file.csv"}],
    }
    if mode != "gdi_current":
        data["alternative_title"] = ["Another title"]  # a property only R8 has
    return data


def create(data):
    user = factories.Sysadmin()
    return helpers.call_action("package_create", {"user": user["name"]}, **data), user


def test_a_dataset_is_created_and_read_back(mode):
    organization = factories.Organization()

    created, _ = create(dataset(mode, organization))

    shown = helpers.call_action("package_show", {}, id=created["id"])
    assert shown["title_translated"]["en"] == "A dataset"
    assert shown["identifier"] == "ds-1"
    assert shown["theme"] == [HEAL]
    if mode != "gdi_current":
        assert shown["alternative_title"] == ["Another title"]


def test_the_contact_point_keeps_its_name_and_every_contact_page(mode):
    organization = factories.Organization()

    created, _ = create(dataset(mode, organization))

    (contact,) = helpers.call_action("package_show", {}, id=created["id"])["contact"]
    assert contact["name"] == "Support"
    assert contact["email"] == "support@example.org"
    assert contact["url"] == CONTACT_PAGES


def test_a_stored_dataset_can_be_updated(mode):
    organization = factories.Organization()
    created, user = create(dataset(mode, organization))
    shown = helpers.call_action("package_show", {}, id=created["id"])

    shown["title_translated"] = {"en": "A new title"}
    updated = helpers.call_action("package_update", {"user": user["name"]}, **shown)

    assert updated["title_translated"]["en"] == "A new title"
    assert updated["contact"] == shown["contact"]


VARIABLES = [
    {
        "title_translated": {"en": "A group", "nl": "Een groep"},
        "tables": [
            {
                "title_translated": {"en": "A table"},
                "columns": [
                    {
                        "name": "age",
                        "title_translated": {"en": "The patient's age"},
                        "description_translated": {"en": "Age in years"},
                    }
                ],
            }
        ],
    }
]


def form_values(html):
    """What a browser sends when the edit form is saved without a change."""
    form = BeautifulSoup(html, "html.parser").find("form", id="dataset-edit")
    values = {}
    for element in form.find_all(["input", "select", "textarea"]):
        name = element.get("name")
        # The script of the form takes the template of a new row out of the page
        if not name or "REPEATING-INDEX" in name:
            continue
        if element.name == "select":
            chosen = [option.get("value", "") for option in element.find_all("option", selected=True)]
            if chosen:
                values[name] = chosen if element.has_attr("multiple") else chosen[0]
        elif element.name == "textarea":
            values[name] = element.text
        elif element.get("type") not in ("checkbox", "radio") or element.has_attr("checked"):
            values[name] = element.get("value", "")
    return values


def test_saving_the_edit_form_keeps_the_variable_texts_per_language(mode, app):
    if mode == "gdi_current":
        pytest.skip("only R8 has variables")
    data = dataset(mode, factories.Organization())
    data["variables"] = VARIABLES
    created, _ = create(data)
    headers = {"Authorization": factories.SysadminWithToken()["token"]}
    url = f"/dataset/edit/{created['name']}"

    page = app.get(url, headers=headers)
    saved = app.post(url, data={**form_values(page.body), "save": ""}, headers=headers, follow_redirects=False)

    assert saved.status_code == 302, saved.body
    (group,) = helpers.call_action("package_show", {}, id=created["id"])["variables"]
    (table,) = group["tables"]
    (column,) = table["columns"]
    assert group["title_translated"] == {"en": "A group", "nl": "Een groep"}
    assert table["title_translated"]["en"] == "A table"
    assert column["title_translated"]["en"] == "The patient's age"
    assert column["description_translated"]["en"] == "Age in years"
