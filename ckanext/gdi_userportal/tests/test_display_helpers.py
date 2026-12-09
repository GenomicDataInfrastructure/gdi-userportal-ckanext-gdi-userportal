# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The helpers the display templates use to leave out what has nothing to show.

They are plain functions, so this runs on the host with only pytest, without CKAN (the import
of the toolkit is stubbed):

    uv run --no-project --with pytest python -I -m pytest \
        ckanext/gdi_userportal/tests/test_display_helpers.py
"""

import importlib.util
import sys
import types
from pathlib import Path

import pytest

HELPERS = Path(__file__).resolve().parents[1] / "helpers.py"


@pytest.fixture(scope="module")
def helpers():
    stubs = {}
    for name in ("ckan", "ckan.plugins", "ckan.plugins.toolkit"):
        stubs[name] = types.ModuleType(name)
    stubs["ckan"].plugins = stubs["ckan.plugins"]
    stubs["ckan.plugins"].toolkit = stubs["ckan.plugins.toolkit"]
    stubs["ckan.plugins.toolkit"].config = {}
    stubs["ckan.plugins.toolkit"].asbool = lambda value: str(value).lower() in ("true", "1", "yes", "on")
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        spec = importlib.util.spec_from_file_location("gdi_display_helpers", HELPERS)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        yield module
    finally:
        for name, original in saved.items():
            if original is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = original


@pytest.mark.parametrize(
    "value",
    [None, "", "  ", [], {}, [""], [{}], {"en": "", "nl": ""}, [{"start": "", "end": None}], {"en": [], "nl": ""}],
)
def test_a_value_without_text_is_blank(helpers, value):
    assert helpers.get_helpers()["gdi_is_blank_value"](value) is True


@pytest.mark.parametrize(
    "value",
    ["text", 0, False, ["a"], {"en": "", "nl": "tekst"}, [{"uri": "http://example.org"}], [{"start": "", "end": "2024"}]],
)
def test_a_value_with_something_in_it_is_not_blank(helpers, value):
    assert helpers.get_helpers()["gdi_is_blank_value"](value) is False


def test_a_translation_equal_to_the_plain_value_is_redundant(helpers):
    entry = {"name": "Registry", "name_translated": {"en": "Registry", "nl": ""}}

    assert helpers.is_redundant_translation("name_translated", entry) is True


def test_a_translation_with_another_text_is_not_redundant(helpers):
    entry = {"name": "Registry", "name_translated": {"en": "Registry", "nl": "Register"}}

    assert helpers.is_redundant_translation("name_translated", entry) is False


@pytest.mark.parametrize(
    "field_name, entry",
    [
        ("name", {"name": "Registry"}),
        ("name_translated", {"name_translated": {"en": "Registry"}}),
        ("name_translated", {"name": "", "name_translated": {"en": "Registry"}}),
        ("name_translated", {"name": "Registry", "name_translated": "Registry"}),
        ("name_translated", None),
    ],
    ids=["not a translation", "no plain value", "blank plain value", "not a language map", "no entry"],
)
def test_without_a_plain_value_to_repeat_nothing_is_redundant(helpers, field_name, entry):
    assert helpers.is_redundant_translation(field_name, entry) is False


def test_the_empty_property_scope_is_offered_to_the_templates(helpers):
    assert helpers.get_helpers()["gdi_empty_property_scope"] is helpers.empty_property_scope
    assert helpers.empty_property_scope(None, "dataset_fields") is None


@pytest.mark.parametrize("setting, expected", [(None, False), ("false", False), ("true", True), ("True", True)])
def test_empty_properties_are_shown_only_when_the_option_is_on(helpers, setting, expected):
    config = helpers.tk.config
    config.clear()
    if setting is not None:
        config["ckanext.gdi_userportal.show_empty_properties"] = setting
    try:
        assert helpers.get_helpers()["gdi_show_empty_properties"]() is expected
    finally:
        config.clear()


def _user(**attrs):
    return types.SimpleNamespace(is_anonymous=False, sysadmin=False, name="alice", **attrs)


@pytest.mark.parametrize(
    "user, organizations, expected",
    [
        (None, [], False),
        (types.SimpleNamespace(is_anonymous=True, sysadmin=False, name="anon"), [{"name": "o"}], False),
        (_user(), [], False),
        (_user(), [{"name": "o"}], True),
        (types.SimpleNamespace(is_anonymous=False, sysadmin=True, name="root"), [], True),
    ],
)
def test_conformance_is_shown_to_sysadmins_and_editors_only(helpers, user, organizations, expected):
    tk = helpers.tk
    tk.current_user = user
    tk.get_action = lambda name: (lambda context, data_dict: organizations)
    try:
        assert helpers.can_see_conformance() is expected
        assert helpers.get_helpers()["gdi_can_see_conformance"] is helpers.can_see_conformance
    finally:
        del tk.current_user, tk.get_action


def test_a_failing_organization_lookup_means_no_conformance(helpers):
    def broken(name):
        raise RuntimeError("db down")

    tk = helpers.tk
    tk.current_user = _user()
    tk.get_action = broken
    try:
        assert helpers.can_see_conformance() is False
    finally:
        del tk.current_user, tk.get_action
