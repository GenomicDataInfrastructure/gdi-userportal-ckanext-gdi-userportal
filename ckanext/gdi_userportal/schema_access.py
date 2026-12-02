# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The dataset schema as the running CKAN has loaded it.

The indexing (``plugin.py``) and the translation of the API (``logic/action/translation_utils.py``) both follow
what the fields of that schema say about themselves (``profile_packs/README.md``, the keys ``solr``,
``translate`` and ``agent``), so they read the schema here and nowhere else.
"""

import logging
from typing import List, Optional

from ckan.plugins import toolkit

log = logging.getLogger(__name__)

DEFAULT_DATASET_TYPE = "dataset"


class DatasetSchemaUnavailable(Exception):
    """The schema of a dataset type could not be read from scheming. A type without a schema is not this error:
    ``dataset_schema`` returns an empty schema for that, and the callers must be able to tell the two apart."""


def dataset_schema(dataset_type: Optional[str] = None) -> dict:
    """The scheming schema of a dataset type; an empty one when the type has none.

    A failed read raises ``DatasetSchemaUnavailable`` (after logging it at ERROR): the callers decide whether to
    stop, and none of them may take an empty schema for a type that has no fields.
    """
    name = dataset_type or DEFAULT_DATASET_TYPE
    try:
        schema = toolkit.h.scheming_get_dataset_schema(name)
    except Exception as error:  # noqa: BLE001 - re-raised as the one error the callers handle
        log.exception("Could not read the dataset schema of %r", name)
        raise DatasetSchemaUnavailable(f"the dataset schema of {name!r} could not be read") from error
    return schema or {}


def dataset_fields(dataset_type: Optional[str] = None) -> List[dict]:
    return dataset_schema(dataset_type).get("dataset_fields") or []


def resource_fields(dataset_type: Optional[str] = None) -> List[dict]:
    return dataset_schema(dataset_type).get("resource_fields") or []
