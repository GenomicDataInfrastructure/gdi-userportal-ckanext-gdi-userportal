# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The ``clean-blank-values`` command, run against SQLite with CKAN's session and search index patched.

The command reads the field names from the schema the conftest provides and from CKAN's own table definitions (not
replaced here), so the core columns that are not extras (``url``, ``version``, ``format``) are exercised as well.
Modelled on the ``profiles prune`` tests in ``profile_packs/test_action_and_cli.py``.
"""

import json
from unittest import mock

import pytest
from click.testing import CliRunner
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from ckanext.gdi_userportal import cli, schema_access


@pytest.fixture
def db():
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE package (id TEXT PRIMARY KEY, name TEXT, type TEXT, state TEXT)"))
        connection.execute(
            text("CREATE TABLE package_extra (id TEXT PRIMARY KEY, package_id TEXT, key TEXT, value TEXT, state TEXT)")
        )
        connection.execute(
            text("CREATE TABLE resource (id TEXT PRIMARY KEY, package_id TEXT, extras TEXT, state TEXT, position INTEGER)")
        )
        connection.execute(
            text("INSERT INTO package VALUES ('p1', 'ds-one', 'dataset', 'active'), ('p2', 'ds-two', 'dataset', 'active'), "
                 "('p3', 'ds-three', 'dataset', 'active')")
        )
        extras = [
            ("e1", "p1", "provenance", '{"en": "", "nl": ""}'),  # removed
            ("e2", "p1", "theme", "[]"),  # removed
            ("e3", "p1", "version_notes", '{"en": "Note", "nl": ""}'),  # rewritten
            ("e4", "p1", "url", ""),  # a column of the package, not an extra: left alone
            ("e5", "p1", "guid", ""),  # not a field of the schema: left alone
            ("e6", "p2", "identifier", ""),  # removed
            ("e7", "p3", "theme", '["x"]'),  # clean
        ]
        for row_id, package_id, key, value in extras:
            connection.execute(
                text("INSERT INTO package_extra VALUES (:id, :package_id, :key, :value, 'active')"),
                {"id": row_id, "package_id": package_id, "key": key, "value": value},
            )
        resources = [
            ("r1", "p1", '{"status": "", "access_url": "https://x"}', 0),  # status removed
            ("r3", "p2", '{"format": ""}', 0),  # format is a column of the resource, not an extra: left alone
        ]
        for row_id, package_id, extras_text, position in resources:
            connection.execute(
                text("INSERT INTO resource VALUES (:id, :package_id, :extras, 'active', :position)"),
                {"id": row_id, "package_id": package_id, "extras": extras_text, "position": position},
            )
    with Session(engine) as session:
        yield session


def add_unreadable_resource(session):
    session.execute(
        text("INSERT INTO resource VALUES ('r2', 'p3', '[not-json', 'active', 0)"),
    )


def extras_of(session):
    return dict(session.execute(text("SELECT id, value FROM package_extra")).fetchall())


def resource_extras(session, row_id):
    return json.loads(session.execute(text("SELECT extras FROM resource WHERE id = :id"), {"id": row_id}).scalar())


def clean(db, args=(), input_=None, rebuild=None):
    rebuild = rebuild or mock.MagicMock()
    with mock.patch("ckan.model.Session", db), mock.patch("ckan.lib.search.rebuild", rebuild):
        result = CliRunner().invoke(cli.gdi_userportal, ["clean-blank-values", *args], input=input_)
    return result, rebuild


@pytest.fixture
def before(db):
    return extras_of(db), resource_extras(db, "r1")


def test_the_schema_has_the_fields_the_fixture_relies_on():
    schema = schema_access.dataset_schema("dataset")

    assert {"provenance", "theme", "version_notes", "identifier"} <= {f["field_name"] for f in schema["dataset_fields"]}
    assert {"status", "format"} <= {f["field_name"] for f in schema["resource_fields"]}


def test_a_dry_run_changes_nothing_and_commits_nothing(db, before):
    with mock.patch.object(db, "commit", wraps=db.commit) as commit:
        result, rebuild = clean(db)

    assert result.exit_code == 0
    assert "Would remove 4 empty value(s) and 1 value(s) with empty parts, in 2 dataset(s):" in result.output
    assert "A dry run: nothing was changed" in result.output
    commit.assert_not_called()
    rebuild.assert_not_called()
    assert (extras_of(db), resource_extras(db, "r1")) == before


def test_apply_without_yes_asks_and_declining_leaves_the_data_intact(db, before):
    result, rebuild = clean(db, ["--apply"], input_="n\n")

    assert result.exit_code != 0
    assert "Aborted" in result.output
    rebuild.assert_not_called()
    assert (extras_of(db), resource_extras(db, "r1")) == before


def test_apply_with_yes_removes_and_rewrites_and_reindexes_only_the_changed_datasets(db):
    result, rebuild = clean(db, ["--apply", "--yes"])

    assert result.exit_code == 0
    assert "Changed 5 value(s)." in result.output
    assert extras_of(db) == {"e3": '{"en": "Note"}', "e4": "", "e5": "", "e7": '["x"]'}
    assert resource_extras(db, "r1") == {"access_url": "https://x"}
    assert resource_extras(db, "r3") == {"format": ""}
    assert rebuild.call_args_list == [mock.call(package_id="p1"), mock.call(package_id="p2")]


def test_a_failed_apply_rolls_back_and_changes_nothing(db, before):
    def apply_then_fail(session, changes):
        from ckanext.gdi_userportal import blank_values_cleanup

        blank_values_cleanup.apply_changes(session, changes)
        raise RuntimeError("disk full")

    with mock.patch.object(db, "rollback", wraps=db.rollback) as rollback, mock.patch(
        "ckanext.gdi_userportal.blank_values_cleanup.apply_changes", side_effect=apply_then_fail
    ):
        result, rebuild = clean(db, ["--apply", "--yes"])

    assert result.exit_code != 0
    assert isinstance(result.exception, RuntimeError)
    rollback.assert_called_once_with()
    rebuild.assert_not_called()
    assert (extras_of(db), resource_extras(db, "r1")) == before


def test_a_failed_reindex_names_the_dataset_prints_the_hint_and_fails(db):
    result, _ = clean(db, ["--apply", "--yes"], rebuild=mock.MagicMock(side_effect=RuntimeError("solr down")))

    assert result.exit_code == 1
    assert "could not reindex ds-one (p1): solr down" in result.output
    assert "could not reindex ds-two (p2): solr down" in result.output
    assert "ckan search-index rebuild" in result.output
    assert "2 dataset(s) could not be reindexed" in result.output
    assert extras_of(db)["e3"] == '{"en": "Note"}'  # the values stay changed: only the index is stale


def test_a_resource_whose_extras_cannot_be_read_fails_the_dry_run_and_is_named(db, before):
    add_unreadable_resource(db)

    result, rebuild = clean(db)

    assert result.exit_code == 1
    assert "ds-three: resource r2: could not parse resource extras" in result.output
    assert "No empty values are stored." not in result.output
    assert (extras_of(db), resource_extras(db, "r1")) == before
    rebuild.assert_not_called()


def test_apply_cleans_the_readable_values_and_still_fails_for_the_unreadable_one(db):
    add_unreadable_resource(db)

    result, rebuild = clean(db, ["--apply", "--yes"])

    assert result.exit_code == 1
    assert "ds-three: resource r2: could not parse resource extras" in result.output
    assert "Changed 5 value(s)." in result.output
    assert "e1" not in extras_of(db) and "e2" not in extras_of(db)
    assert rebuild.call_args_list == [mock.call(package_id="p1"), mock.call(package_id="p2")]


def test_nothing_to_clean_says_so_and_exits_zero(db):
    db.execute(text("DELETE FROM package_extra WHERE key IN ('provenance', 'theme', 'version_notes', 'identifier')"))
    db.execute(text("UPDATE resource SET extras = '{}' WHERE id = 'r1'"))
    db.execute(text("UPDATE resource SET extras = '{}' WHERE id = 'r3'"))

    result, rebuild = clean(db, ["--apply", "--yes"])

    assert result.exit_code == 0
    assert "No empty values are stored." in result.output
    rebuild.assert_not_called()


def test_a_schema_that_cannot_be_read_stops_the_command_with_a_message(db, before):
    with mock.patch(
        "ckanext.gdi_userportal.schema_access.dataset_schema",
        side_effect=schema_access.DatasetSchemaUnavailable("the dataset schema of 'dataset' could not be read"),
    ):
        result, rebuild = clean(db, ["--apply", "--yes"])

    assert result.exit_code == 1
    assert "nothing was changed" in result.output
    rebuild.assert_not_called()
    assert (extras_of(db), resource_extras(db, "r1")) == before
