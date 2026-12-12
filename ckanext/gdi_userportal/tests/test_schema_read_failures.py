# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
A schema that scheming cannot give is an error, not an empty schema.

The conftest replaces ``schema_access.dataset_schema`` with the generated schema; these tests put the real function
back and make scheming fail, so every consumer meets the failure as the stack would.
"""

import logging
from unittest.mock import patch

import pytest

from ckanext.gdi_userportal import schema_access
from ckanext.gdi_userportal.logic.action import blank_values as blank_values_action
from ckanext.gdi_userportal.logic.action.translation_utils import replace_package, supported_languages
from ckanext.gdi_userportal.plugin import GdiUserPortalPlugin

# bound at import, before the conftest fixture replaces the module attribute
real_dataset_schema = schema_access.dataset_schema


@pytest.fixture
def scheming():
    """The scheming helper the schema is read through, as a mock the test sets the answer of."""
    with patch("ckanext.gdi_userportal.schema_access.toolkit") as toolkit_mock, patch(
        "ckanext.gdi_userportal.schema_access.dataset_schema", real_dataset_schema
    ):
        yield toolkit_mock.h.scheming_get_dataset_schema


@pytest.fixture
def scheming_fails(scheming):
    scheming.side_effect = RuntimeError("scheming cannot be asked")
    return scheming


def _errors(caplog):
    return [record for record in caplog.records if record.levelno == logging.ERROR]


class TestTheSchemaRead:
    def test_a_failed_read_raises_and_is_logged_at_error(self, scheming_fails, caplog):
        with caplog.at_level(logging.ERROR), pytest.raises(schema_access.DatasetSchemaUnavailable):
            real_dataset_schema("dataset")

        assert _errors(caplog)

    def test_a_type_without_a_schema_is_an_empty_schema_and_not_an_error(self, scheming, caplog):
        scheming.return_value = None

        with caplog.at_level(logging.ERROR):
            assert real_dataset_schema("no-such-type") == {}

        assert not _errors(caplog)

    def test_the_schema_of_a_type_is_returned(self, scheming):
        scheming.return_value = {"dataset_fields": [{"field_name": "colour"}]}

        assert real_dataset_schema("dataset") == {"dataset_fields": [{"field_name": "colour"}]}


class TestTheConsumersOfAFailedRead:
    def test_the_indexing_does_not_index_a_document_without_its_schema(self, scheming_fails):
        with pytest.raises(schema_access.DatasetSchemaUnavailable):
            GdiUserPortalPlugin().before_dataset_index({"id": "pkg-1", "name": "pkg-1", "type": "dataset"})

    def test_the_translation_of_a_dataset_raises_and_does_not_return_raw_values(self, scheming_fails):
        with pytest.raises(schema_access.DatasetSchemaUnavailable):
            replace_package({"id": "pkg-1", "name": "pkg-1", "type": "dataset"}, {}, lang="en")

    def test_the_languages_of_the_api_raise_and_do_not_drop_the_form_languages(self, scheming_fails):
        with pytest.raises(schema_access.DatasetSchemaUnavailable):
            supported_languages()

    def test_the_save_goes_on_unpruned_and_is_logged_at_error_with_the_dataset(self, scheming_fails, caplog):
        data = {"id": "pkg-1", "type": "dataset", "provenance": ""}

        with caplog.at_level(logging.ERROR):
            assert blank_values_action.without_blank_values(data) is data

        assert any("pkg-1" in record.getMessage() for record in _errors(caplog))
