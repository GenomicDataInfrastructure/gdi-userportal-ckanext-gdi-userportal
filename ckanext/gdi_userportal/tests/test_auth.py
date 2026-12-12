# SPDX-FileCopyrightText: 2026 Health-RI
#
# SPDX-License-Identifier: Apache-2.0

import json
from unittest import mock

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

import ckan.model as model
import ckan.plugins.toolkit as toolkit
from ckan import authz

from ckanext.gdi_userportal import profile_visibility
from ckanext.gdi_userportal.logic.auth.get import (
    gdi_dataset_help_texts_show,
    gdi_filter_help_texts_show,
    package_show,
)
from ckanext.gdi_userportal import plugin
from ckanext.gdi_userportal.profile_packs import prune


def test_get_auth_functions_exposes_filter_help_texts_action():
    plugin_instance = plugin.GdiUserPortalPlugin()

    auth_functions = plugin_instance.get_auth_functions()

    assert auth_functions["gdi_filter_help_texts_show"] is gdi_filter_help_texts_show
    assert auth_functions["gdi_dataset_help_texts_show"] is gdi_dataset_help_texts_show


def test_filter_help_texts_auth_allows_access():
    assert gdi_filter_help_texts_show({}, {}) == {"success": True}


def test_dataset_help_texts_auth_allows_access():
    assert gdi_dataset_help_texts_show({}, {}) == {"success": True}


# --- datasets of a metadata profile that is not enabled: package_show auth ----------------

R8_SOURCE, GDI_SOURCE = "src-r8", "src-gdi"


@pytest.fixture(autouse=True)
def fresh_table_cache():
    prune.reset_table_cache()
    yield
    prune.reset_table_cache()


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE package_extra (package_id TEXT, key TEXT, value TEXT, state TEXT)"))
        connection.execute(text("CREATE TABLE harvest_source (id TEXT, title TEXT, active BOOLEAN, config TEXT)"))
        connection.execute(
            text(
                "CREATE TABLE harvest_object (package_id TEXT, harvest_source_id TEXT, current BOOLEAN, "
                "gathered TEXT, import_finished TEXT)"
            )
        )
        connection.execute(
            text("INSERT INTO harvest_source VALUES (:id, 'R8', 1, :config)"),
            {"id": R8_SOURCE, "config": json.dumps({"metadata_profile": "healthdcat_r8"})},
        )
        connection.execute(
            text("INSERT INTO harvest_source VALUES (:id, 'GDI', 1, :config)"),
            {"id": GDI_SOURCE, "config": json.dumps({"metadata_profile": "gdi_current"})},
        )
        for package_id, source_id in (("pkg-r8", R8_SOURCE), ("pkg-gdi", GDI_SOURCE)):
            connection.execute(
                text("INSERT INTO harvest_object VALUES (:p, :s, 1, '2026-02', '2026-02-01')"),
                {"p": package_id, "s": source_id},
            )
        # a dataset under the GDI source that records the R8 profile, and one under the R8 source that records GDI
        for package_id, source_id, profile in (("pkg-recorded-r8", GDI_SOURCE, "healthdcat_r8"), ("pkg-recorded-gdi", R8_SOURCE, "gdi_current")):
            connection.execute(
                text("INSERT INTO harvest_object VALUES (:p, :s, 1, '2026-02', '2026-02-01')"), {"p": package_id, "s": source_id}
            )
            connection.execute(
                text("INSERT INTO package_extra VALUES (:p, 'metadata_profile', :v, 'active')"), {"p": package_id, "v": profile}
            )
    with Session(engine) as session:
        yield session


def package(package_id):
    return mock.Mock(id=package_id)


def next_auth():
    return mock.Mock(return_value={"success": True})


@pytest.fixture
def anonymous(db):
    """An anonymous, non-sysadmin caller with the default profile enabled; nothing is deleted by the checks."""
    with mock.patch.object(authz, "is_sysadmin", return_value=False), \
            mock.patch.object(toolkit, "config", {"ckanext.dcat.metadata_profiles": "gdi_current"}), \
            mock.patch.object(model, "Session", db), \
            mock.patch.object(model, "Package") as package_class:
        package_class.get.side_effect = lambda reference: package(reference) if reference.startswith("pkg-") else None
        yield package_class
    rows = db.execute(text("SELECT COUNT(*) FROM harvest_object")).scalar()
    assert rows == 4


def test_a_sysadmin_sees_a_dataset_of_a_hidden_profile(db):
    check = next_auth()
    with mock.patch.object(authz, "is_sysadmin", return_value=True), \
            mock.patch.object(toolkit, "config", {"ckanext.dcat.metadata_profiles": "gdi_current"}), \
            mock.patch.object(model, "Session", db):
        result = package_show(check, {"user": "admin", "package": package("pkg-r8")}, {"id": "pkg-r8"})

    assert result == {"success": True}
    check.assert_called_once()


def test_the_recorded_profile_of_a_dataset_decides_and_not_its_source(anonymous):
    with pytest.raises(toolkit.ObjectNotFound):
        package_show(next_auth(), {"user": ""}, {"id": "pkg-recorded-r8"})

    check = next_auth()
    assert package_show(check, {"user": ""}, {"id": "pkg-recorded-gdi"}) == {"success": True}
    check.assert_called_once()


def test_an_anonymous_caller_does_not_find_a_hidden_dataset_through_the_context(anonymous):
    check = next_auth()

    with pytest.raises(toolkit.ObjectNotFound):
        package_show(check, {"user": "", "package": package("pkg-r8")}, {"id": "pkg-r8"})
    check.assert_not_called()


def test_an_anonymous_caller_does_not_find_a_hidden_dataset_through_the_id_alone(anonymous):
    check = next_auth()

    with pytest.raises(toolkit.ObjectNotFound):
        package_show(check, {"user": ""}, {"id": "pkg-r8"})

    anonymous.get.assert_called_once_with("pkg-r8")
    check.assert_not_called()


def test_a_dataset_named_by_its_name_is_resolved_before_it_is_checked(anonymous):
    check = next_auth()
    anonymous.get.side_effect = lambda reference: package("pkg-r8") if reference == "ds-r8" else None

    with pytest.raises(toolkit.ObjectNotFound):
        package_show(check, {"user": ""}, {"id": "ds-r8"})
    anonymous.get.assert_called_once_with("ds-r8")
    check.assert_not_called()


def test_a_visible_dataset_passes_to_the_next_check(anonymous):
    check = next_auth()

    assert package_show(check, {"user": ""}, {"id": "pkg-gdi"}) == {"success": True}
    check.assert_called_once()


def test_an_unset_option_hides_the_default_profile_and_only_the_others(db):
    check = next_auth()
    with mock.patch.object(authz, "is_sysadmin", return_value=False), \
            mock.patch.object(toolkit, "config", {}), \
            mock.patch.object(model, "Session", db), \
            mock.patch.object(model, "Package") as package_class:
        package_class.get.side_effect = lambda reference: package(reference)

        assert package_show(check, {"user": ""}, {"id": "pkg-gdi"}) == {"success": True}
        with pytest.raises(toolkit.ObjectNotFound):
            package_show(check, {"user": ""}, {"id": "pkg-r8"})


def test_a_call_that_names_no_dataset_is_left_to_ckan(anonymous):
    check = next_auth()

    assert package_show(check, {"user": ""}, {}) == {"success": True}
    assert package_show(check, {"user": ""}, None) == {"success": True}
    anonymous.get.assert_not_called()
    assert check.call_count == 2


def test_an_unknown_dataset_is_not_found(anonymous):
    check = next_auth()
    anonymous.get.side_effect = lambda reference: None

    with pytest.raises(toolkit.ObjectNotFound):
        package_show(check, {"user": ""}, {"id": "pkg-missing"})
    check.assert_not_called()


# --- the enabled profiles, read once ----------------------------------------------------


@pytest.mark.parametrize("config", [{}, {"ckanext.dcat.metadata_profiles": ""}, {"ckanext.dcat.metadata_profiles": " "}])
def test_an_unset_or_blank_option_means_the_default_profile(config):
    assert profile_visibility.configured_profiles(config) == ["gdi_current"]


def test_the_configured_profiles_are_read_from_the_option():
    config = {"ckanext.dcat.metadata_profiles": "healthdcat_r8 gdi_current"}

    assert profile_visibility.configured_profiles(config) == ["healthdcat_r8", "gdi_current"]
