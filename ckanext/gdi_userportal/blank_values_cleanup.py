# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The empty values that datasets already have in the database (``blank_values.py``: new saves leave them out).

Finding them is a read-only query on a SQLAlchemy session, so it works on SQLite and PostgreSQL. Removing them is
not done here in SQL: each affected dataset is saved again through CKAN's ``package_patch``, which hands it to
``package_update``, and that leaves the empty values out (``logic/action/blank_values.py``). The save is validated,
goes through the ``IPackageController`` hooks, is recorded in the activity stream, moves ``metadata_modified`` and
reindexes the dataset, as any other edit does. Only active datasets are looked at, and only the extras of fields the
dataset schema names: an extra that is empty is removed, one that holds some empty parts
(``{"en": "Title", "nl": ""}``) is rewritten without them.
"""

import dataclasses
import json
from typing import Any, Callable, Collection, List, Optional, Tuple

from sqlalchemy import text

from ckanext.gdi_userportal.blank_values import prune

EXTRA = "extra"
RESOURCE = "resource"

# a dataset type -> (the names of its dataset fields, the names of its resource fields)
FieldNames = Callable[[Optional[str]], Tuple[Collection[str], Collection[str]]]


@dataclasses.dataclass(frozen=True)
class Change:
    """One stored value that holds empty parts: ``after`` is None when the whole value is to be removed."""

    kind: str  # EXTRA (a row of package_extra) or RESOURCE (a key in the extras of a resource)
    row_id: str
    package_id: str
    package_name: str
    key: str
    before: Any  # as it is stored: a text in package_extra, a text or a list or object in the extras of a resource
    after: Any


@dataclasses.dataclass(frozen=True)
class Unreadable:
    """A resource whose extras are stored but are not a JSON object. Nothing is changed in it: it needs a look by hand,
    and it is reported as such rather than as having no empty values."""

    resource_id: str
    package_id: str
    package_name: str


def _changed(value: Any, names: Collection[str], key: str) -> Tuple[bool, Any]:
    """Whether the value of a schema field holds empty parts, and what it is without them (the same type)."""
    if key not in names:
        return False, None
    after = prune(value)
    return after != value, after


def _shown(value: Any) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _extra_changes(session, field_names: FieldNames) -> List[Change]:
    rows = session.execute(
        text(
            "SELECT e.id, e.package_id, p.name, p.type, e.key, e.value FROM package_extra e "
            "JOIN package p ON p.id = e.package_id WHERE e.state = 'active' AND p.state = 'active' ORDER BY p.name, e.key"
        )
    ).fetchall()
    changes = []
    for row_id, package_id, name, package_type, key, value in rows:
        value = "" if value is None else value
        different, after = _changed(value, field_names(package_type)[0], key)
        if different:
            changes.append(Change(EXTRA, row_id, package_id, name, key, value, after))
    return changes


def _stored_extras(raw) -> Optional[dict]:
    """The extras of a resource: a JSON text, or already an object. None when they are neither (not readable)."""
    try:
        stored = json.loads(raw) if isinstance(raw, str) else raw
    except ValueError:
        return None
    return dict(stored) if isinstance(stored, dict) else None


def _resource_rows(session):
    return session.execute(
        text(
            "SELECT r.id, r.package_id, p.name, p.type, r.extras FROM resource r "
            "JOIN package p ON p.id = r.package_id WHERE r.state = 'active' AND p.state = 'active' AND r.extras IS NOT NULL "
            "ORDER BY p.name, r.position"
        )
    ).fetchall()


def _resource_changes(session, field_names: FieldNames) -> List[Change]:
    changes = []
    for row_id, package_id, name, package_type, raw in _resource_rows(session):
        names = field_names(package_type)[1]
        for key, value in (_stored_extras(raw) or {}).items():
            different, after = _changed(value, names, key)
            if different:
                changes.append(Change(RESOURCE, row_id, package_id, name, key, value, after))
    return changes


def find_changes(session, field_names: FieldNames) -> List[Change]:
    """The values of active datasets and resources that hold empty parts."""
    return _extra_changes(session, field_names) + _resource_changes(session, field_names)


def find_unreadable(session) -> List[Unreadable]:
    """The resources whose extras cannot be read as an object (they are left as they are)."""
    return [
        Unreadable(row_id, package_id, name)
        for row_id, package_id, name, _package_type, raw in _resource_rows(session)
        if _stored_extras(raw) is None
    ]


@dataclasses.dataclass(frozen=True)
class Failure:
    """A dataset that could not be saved without its empty values (it is unchanged): its stored data may no longer validate."""

    package_id: str
    package_name: str
    error: str


@dataclasses.dataclass(frozen=True)
class Applied:
    saved: List[str]  # the names of the datasets that were saved again
    failures: List[Failure]


def apply_changes(patch_dataset: Callable[[str], Any], changes: List[Change]) -> Applied:
    """Save every dataset that has a change again, through ``patch_dataset(package_id)`` (CKAN's ``package_patch``).

    A dataset that cannot be saved is reported and does not stop the others.
    """
    names = {}
    for change in changes:
        names.setdefault(change.package_id, change.package_name)
    saved, failures = [], []
    for package_id, package_name in names.items():
        try:
            patch_dataset(package_id)
        except Exception as error:  # noqa: BLE001 - one dataset that does not validate must not stop the rest
            failures.append(Failure(package_id, package_name, str(error)))
        else:
            saved.append(package_name)
    return Applied(saved, failures)


def _change_lines(changes: List[Change], deleting: bool) -> List[str]:
    removed = sum(1 for change in changes if change.after is None)
    lines = [
        "%s %d empty value(s) and %d value(s) with empty parts, in %d dataset(s):"
        % ("Removing" if deleting else "Would remove", removed, len(changes) - removed, len({c.package_id for c in changes}))
    ]
    current = None
    for change in changes:
        if change.package_name != current:
            current = change.package_name
            lines.append(current)
        what = "remove" if change.after is None else "rewrite"
        scope = "resource " if change.kind == RESOURCE else ""
        lines.append("  %s%s: %s %s" % (scope, change.key, what, _shown(change.before)[:60]))
    return lines


def format_report(changes: List[Change], deleting: bool, unreadable: Collection[Unreadable] = ()) -> List[str]:
    """The report lines: what is removed and what is rewritten, per dataset, then the resources that could not be read."""
    if not changes and not unreadable:
        return ["No empty values are stored."]
    lines = _change_lines(changes, deleting) if changes else []
    for item in unreadable:
        lines.append(
            "%s: resource %s: could not parse resource extras (left as it is)" % (item.package_name, item.resource_id)
        )
    if changes and not deleting:
        lines.append(
            "A dry run: nothing was changed. Use --apply to save these datasets again without the empty values "
            "(each save is a new version of the dataset: activity stream, modification time)."
        )
    return lines
