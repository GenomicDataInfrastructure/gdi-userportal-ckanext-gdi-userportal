# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The extras a retired metadata profile leaves behind.

Retiring a profile means removing it from ``GDI_METADATA_PROFILES`` and regenerating. The
datasets keep the values they had saved for that profile's fields, as extras that no schema
describes any more. They are harmless, and this finds them and, on request, removes them. The command is a dry run unless asked to
delete. Only fields that no enabled profile defines are retired, so a value an enabled profile shares is never removed.

Nothing here decides which extras are orphaned: ``generator.retired_fields`` does, and its
answer is passed in. These functions take a SQLAlchemy session and use plain SQL, so they work on
SQLite and PostgreSQL. They never commit: the caller owns the transaction.

A dataset of a harvest source that names a retired profile is hidden, not retired: re-enabling the profile
brings it back (see ``profile_visibility``), so its extras are left alone and only counted. Deleting them would
bring the dataset back without those values until a reharvest. The delete also bumps ``metadata_modified``, because
the extras are part of what the API serves and consumers that sync on the modification time must notice.

Only whole dataset extras are removed. A subfield a retired profile added to a shared field
(for example the opening hours of a contact point) stays inside that field's value.
"""

from __future__ import annotations

import dataclasses
import datetime
import json
import time

from sqlalchemy import bindparam, inspect, text

# The harvest source config key that names a metadata profile (ckanext.dcat.metadata_profiles).
SOURCE_METADATA_PROFILE_KEY = "metadata_profile"

# table -> True when it exists, else the monotonic time it was found missing
_TABLE_EXISTS: dict = {}
MISSING_TABLE_RECHECK = 60


def table_exists(session, name, now=time.monotonic):
    """Whether the table exists, asked of the database at most once per process and table, or per minute when it is missing.

    The search and every authorised package_show ask this. A table that exists does not go away while CKAN
    runs, so a "yes" is kept. A table that is missing can still be created (the harvest plugin's
    ``ckan db upgrade`` on a running process), so a "no" is kept for ``MISSING_TABLE_RECHECK`` seconds only: a
    permanent "no" would keep every harvested dataset visible until a restart.
    ``reset_table_cache`` forgets the answers, for tests that use a different database.
    """
    if _TABLE_EXISTS.get(name) is True:
        return True
    checked = _TABLE_EXISTS.get(name)
    if checked is not None and now() - checked < MISSING_TABLE_RECHECK:
        return False
    exists = inspect(session.get_bind()).has_table(name)
    _TABLE_EXISTS[name] = True if exists else now()
    return exists


def reset_table_cache():
    _TABLE_EXISTS.clear()


@dataclasses.dataclass(frozen=True)
class Orphan:
    """A dataset and the extras on it that belong to retired profiles."""

    package_id: str
    name: str
    state: str
    private: bool
    keys: tuple


@dataclasses.dataclass(frozen=True)
class RetiredSource:
    """A harvest source whose ``metadata_profile`` is not enabled; its jobs fail until it is edited."""

    source_id: str
    title: str
    active: bool
    profile: str


def find_orphaned_extras(session, keys, package_type="dataset"):
    """The datasets of ``package_type`` that carry any of the extras ``keys``, by name.

    Deleted datasets are included: their extras are as orphaned, and a restored dataset would
    bring them back.
    """
    if not keys:
        return []
    statement = text(
        "SELECT p.id, p.name, p.state, p.private, e.key "
        "FROM package_extra e JOIN package p ON p.id = e.package_id "
        "WHERE p.type = :package_type AND e.key IN :keys "
        "ORDER BY p.name, e.key"
    ).bindparams(bindparam("keys", expanding=True))
    grouped = {}
    for package_id, name, state, private, key in session.execute(
        statement, {"package_type": package_type, "keys": sorted(keys)}
    ):
        grouped.setdefault((package_id, name, state, bool(private)), []).append(key)
    return [Orphan(*identity, tuple(found)) for identity, found in grouped.items()]


def recorded_profiles(session, package_ids):
    """``{package id: profile}`` of the datasets among ``package_ids`` that carry the extra the harvester records."""
    ids = sorted(set(package_ids))
    statement = text(
        "SELECT package_id, value FROM package_extra "
        "WHERE key = :key AND state = 'active' AND package_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    recorded = {}
    for start in range(0, len(ids), 500):
        for package_id, value in session.execute(statement, {"key": SOURCE_METADATA_PROFILE_KEY, "ids": ids[start : start + 500]}):
            if isinstance(value, str) and value.strip():
                recorded[package_id] = value.strip()
    return recorded


def hidden_package_ids(session, package_ids, sources, enabled=None):
    """The ids among ``package_ids`` the portal hides: the datasets that follow a profile that is not enabled.

    A dataset follows the profile the harvester recorded on it (the extra ``metadata_profile``); when ``enabled``
    is given, a recorded profile outside it hides the dataset and one inside it does not, whatever the source says.
    A dataset without a record follows its source: it is hidden when its current harvest source is one of
    ``sources`` (retired sources). The source is the one of its current harvest object with the latest
    ``import_finished``, as ``profile_visibility.package_source_id`` reads it, so the hide and this agree.
    A dataset no harvest source created and that records no profile is never in the answer.
    """
    ids = sorted(set(package_ids))
    if not ids:
        return set()
    recorded = recorded_profiles(session, ids) if enabled is not None else {}
    hidden = {package_id for package_id, profile in recorded.items() if profile not in enabled}
    retired = {source.source_id for source in sources}
    unrecorded = [package_id for package_id in ids if package_id not in recorded]
    if not retired or not unrecorded or not table_exists(session, "harvest_object"):
        return hidden
    statement = text(
        "SELECT package_id, harvest_source_id FROM harvest_object "
        "WHERE current AND package_id IN :ids ORDER BY import_finished DESC, gathered DESC"
    ).bindparams(bindparam("ids", expanding=True))
    latest = {}
    for start in range(0, len(unrecorded), 500):
        for package_id, source_id in session.execute(statement, {"ids": unrecorded[start : start + 500]}):
            latest.setdefault(package_id, source_id)  # the first row of a dataset is its latest object
    return hidden | {package_id for package_id, source_id in latest.items() if source_id in retired}


def split_hidden(orphans, hidden_ids):
    """``(to prune, hidden)``: the orphans whose dataset is hidden are kept apart and never deleted."""
    hidden_ids = set(hidden_ids)
    return (
        [orphan for orphan in orphans if orphan.package_id not in hidden_ids],
        [orphan for orphan in orphans if orphan.package_id in hidden_ids],
    )


def delete_orphaned_extras(session, orphans, now=None):
    """Delete the listed extras, set ``metadata_modified`` of those datasets, and return how many extras went.

    Does not commit. ``now`` is the new modification time (UTC); default the current time.
    """
    now = now or datetime.datetime.utcnow()
    statement = text("DELETE FROM package_extra WHERE package_id = :package_id AND key IN :keys").bindparams(
        bindparam("keys", expanding=True)
    )
    touch = text("UPDATE package SET metadata_modified = :now WHERE id = :package_id")
    deleted = 0
    for orphan in orphans:
        result = session.execute(statement, {"package_id": orphan.package_id, "keys": list(orphan.keys)})
        deleted += result.rowcount
        if result.rowcount:
            session.execute(touch, {"now": now, "package_id": orphan.package_id})
    return deleted


def find_sources_with_retired_profile(session, enabled):
    """The harvest sources that name a ``metadata_profile`` outside ``enabled``.

    A deployment without ckanext-harvest has none. A source whose config is not JSON is skipped:
    it cannot name a profile.
    """
    if not table_exists(session, "harvest_source"):
        return []
    sources = []
    # The LIKE only narrows the rows to those whose config mentions the key; the JSON check below decides.
    for source_id, title, active, config in session.execute(
        text(
            "SELECT id, title, active, config FROM harvest_source "
            "WHERE config LIKE :mentions ORDER BY title, id"
        ),
        {"mentions": f"%{SOURCE_METADATA_PROFILE_KEY}%"},
    ):
        try:
            parsed = json.loads(config) if config else {}
        except ValueError:
            continue
        profile = parsed.get(SOURCE_METADATA_PROFILE_KEY) if isinstance(parsed, dict) else None
        if isinstance(profile, str) and profile.strip() and profile.strip() not in enabled:
            sources.append(RetiredSource(source_id, title or "", bool(active), profile.strip()))
    return sources


def format_report(enabled, retired, orphans, sources, deleting, hidden=()):
    """The report the prune command prints, as lines. Keys only: values are never shown.

    ``orphans`` are the datasets ``--delete`` acts on, ``hidden`` the orphans of hidden datasets, which it keeps."""
    lines = [f"Enabled metadata profiles: {', '.join(enabled)}"]

    dataset_fields = retired.get("dataset_fields", {})
    if dataset_fields:
        lines.append("Dataset fields that only retired profiles define:")
        lines += [f"  {field} ({', '.join(packs)})" for field, packs in sorted(dataset_fields.items())]
    else:
        lines.append("No retired profile defines a dataset field: nothing can be orphaned.")
    if retired.get("resource_fields"):
        lines.append(
            "Resource fields of retired profiles are not pruned by this command: "
            + ", ".join(sorted(retired["resource_fields"]))
        )

    extras = sum(len(orphan.keys) for orphan in orphans)
    lines.append(f"Orphaned extras: {extras} on {len(orphans)} dataset(s)")
    for orphan in orphans:
        flags = ", ".join(flag for flag in (orphan.state, "private" if orphan.private else "") if flag)
        lines.append(f"  {orphan.name} ({orphan.package_id}) [{flags}]: {', '.join(orphan.keys)}")

    if hidden:
        hidden_extras = sum(len(orphan.keys) for orphan in hidden)
        lines.append(
            f"Kept, not pruned: {hidden_extras} extra(s) on {len(hidden)} hidden dataset(s). Their harvest source "
            "names a profile that is not enabled, so the datasets are hidden, not retired: enable the profile "
            "again and they are back with these values."
        )
        for orphan in hidden:
            lines.append(f"  {orphan.name} ({orphan.package_id}): {', '.join(orphan.keys)}")

    if sources:
        lines.append(
            f"Harvest sources naming a profile that is not enabled: {len(sources)} "
            "(their jobs fail until the source is edited; this command does not change them)"
        )
        lines += [
            f"  {source.title or source.source_id} ({source.source_id}) "
            f"[{'active' if source.active else 'inactive'}]: {source.profile}"
            for source in sources
        ]

    if not deleting:
        lines.append(
            "Dry run: nothing was changed." + (" Rerun with --delete to remove these extras." if orphans else "")
        )
    return lines
