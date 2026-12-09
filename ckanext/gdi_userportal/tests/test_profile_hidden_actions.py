# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""``package_list`` and ``package_autocomplete`` leave out the datasets of a profile that is not enabled.

CKAN answers both without ``package_search``, so the search hook does not reach them.
"""

from unittest import mock

import pytest

from ckan import authz, model
from ckan.plugins import toolkit

from ckanext.gdi_userportal import plugin
from ckanext.gdi_userportal import profile_visibility
from ckanext.gdi_userportal.logic.action import get as actions

HIDDEN = {"name-r8", "name-r8-too"}


@pytest.fixture
def hidden():
    with mock.patch.object(profile_visibility, "hidden_package_names", return_value=HIDDEN) as hidden_names, \
            mock.patch.object(toolkit, "config", {"ckanext.dcat.metadata_profiles": "gdi_current"}), \
            mock.patch.object(authz, "is_sysadmin", return_value=False), \
            mock.patch.object(model, "Session", mock.Mock()):
        yield hidden_names


def test_the_plugin_chains_both_actions():
    registered = plugin.GdiUserPortalPlugin().get_actions()

    assert registered["package_list"] is actions.package_list
    assert registered["package_autocomplete"] is actions.package_autocomplete


def test_both_actions_stay_readable_with_a_get_request():
    assert actions.package_list.side_effect_free is True
    assert actions.package_autocomplete.side_effect_free is True


def test_package_list_drops_the_hidden_names(hidden):
    original = mock.Mock(return_value=["name-gdi", "name-r8", "name-other", "name-r8-too"])

    assert actions.package_list(original, {"user": ""}, {}) == ["name-gdi", "name-other"]
    original.assert_called_once_with({"user": ""}, {})


def test_package_list_is_the_original_answer_when_nothing_is_hidden():
    names = ["a", "b"]
    original = mock.Mock(return_value=names)
    with mock.patch.object(profile_visibility, "hidden_package_names", return_value=set()), \
            mock.patch.object(toolkit, "config", {}), \
            mock.patch.object(authz, "is_sysadmin", return_value=False), \
            mock.patch.object(model, "Session", mock.Mock()):
        assert actions.package_list(original, {"user": ""}, {}) is names


def test_a_sysadmin_is_told_every_name(hidden):
    names = ["name-gdi", "name-r8"]
    with mock.patch.object(authz, "is_sysadmin", return_value=True):
        assert actions.package_list(mock.Mock(return_value=names), {"user": "admin"}, {}) == names
    hidden.assert_not_called()


def test_code_that_skips_authorisation_is_told_every_name(hidden):
    names = ["name-gdi", "name-r8"]

    assert actions.package_list(mock.Mock(return_value=names), {"ignore_auth": True}, {}) == names
    hidden.assert_not_called()


def suggestion(name):
    return {"name": name, "title": name.title(), "match_field": "name", "match_displayed": name}


def test_package_autocomplete_drops_the_hidden_suggestions_and_still_returns_the_limit(hidden):
    fetched = [suggestion(n) for n in ("name-r8", "name-a", "name-r8-too", "name-b", "name-c")]
    original = mock.Mock(return_value=fetched)

    result = actions.package_autocomplete(original, {"user": ""}, {"q": "name", "limit": 2})

    assert [s["name"] for s in result] == ["name-a", "name-b"]
    # asked for the limit plus the number of hidden datasets, so the hidden ones cannot eat the page
    assert original.call_args.args[1]["limit"] == 2 + len(HIDDEN)


def test_package_autocomplete_overfetch_is_bounded(hidden):
    many = {f"name-{i}" for i in range(actions.AUTOCOMPLETE_OVERFETCH + 500)}
    hidden.return_value = many
    original = mock.Mock(return_value=[])

    actions.package_autocomplete(original, {"user": ""}, {"q": "name", "limit": "5"})

    assert original.call_args.args[1]["limit"] == 5 + actions.AUTOCOMPLETE_OVERFETCH


def test_package_autocomplete_uses_the_default_limit_when_the_limit_is_not_a_number(hidden):
    original = mock.Mock(return_value=[])

    actions.package_autocomplete(original, {"user": ""}, {"q": "name", "limit": "many"})

    assert original.call_args.args[1]["limit"] == actions.AUTOCOMPLETE_DEFAULT_LIMIT + len(HIDDEN)


def test_package_autocomplete_does_not_change_the_call_when_nothing_is_hidden():
    original = mock.Mock(return_value=[suggestion("a")])
    data = {"q": "a", "limit": 3}
    with mock.patch.object(profile_visibility, "hidden_package_names", return_value=set()), \
            mock.patch.object(toolkit, "config", {}), \
            mock.patch.object(authz, "is_sysadmin", return_value=False), \
            mock.patch.object(model, "Session", mock.Mock()):
        assert actions.package_autocomplete(original, {"user": ""}, data) == [suggestion("a")]
    original.assert_called_once_with({"user": ""}, data)
