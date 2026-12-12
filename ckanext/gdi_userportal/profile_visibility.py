# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""Datasets that belong to a metadata profile the deployment does not enable are hidden.

The profile of a dataset is the one the harvester recorded on it when it was imported: the extra
``metadata_profile`` (ckanext-dcat writes it for every dataset it harvests). A dataset that has none, because
it was harvested before the extra existed, follows the profile its harvest source names now. A dataset that
no harvest source created, and a source without ``metadata_profile`` (it uses the main profile, which is always
enabled), is never hidden: nothing says which other profile it follows.

When the profile of a dataset is not among the enabled ones (``ckanext.dcat.metadata_profiles``), the dataset is
valid for a model this deployment does not run: it stays in the database, untouched, and is left out of the
search (and so of every count), of ``package_list`` and ``package_autocomplete``, and a dataset page or
``package_show`` answers "not found". A sysadmin sees every dataset everywhere. Enable the profile again and the
datasets are back; nothing is reharvested or pruned. When a source is given another profile, its datasets follow
it as soon as they are harvested again (the extra is rewritten); until then the profile they were harvested with
decides, and a dataset without the extra follows the source at once.

The enabled profiles are read in one place, ``configured_profiles``, with the rules the profile generator
applies to ``GDI_METADATA_PROFILES``: an unset or blank option means the default profile, so a dropped
config line hides the datasets of every other profile rather than hiding nothing.
"""

from __future__ import annotations

import json
from typing import Iterable, Optional

from sqlalchemy import bindparam, text

from ckanext.gdi_userportal.profile_packs import generator
from ckanext.gdi_userportal.profile_packs.prune import (
    SOURCE_METADATA_PROFILE_KEY,
    find_sources_with_retired_profile,
    table_exists,
)

ENABLED_PROFILES_OPTION = generator.OPTION_PROFILES
SOURCE_FIELD = "harvest_source_id"
# The extra the harvester records on a dataset, and the Solr field CKAN indexes it as
PROFILE_EXTRA = "metadata_profile"
PROFILE_FIELD = PROFILE_EXTRA


def enabled_profiles(raw) -> list:
    """The enabled profiles of the config option, as the profile generator reads them.

    A string is split on commas and whitespace; a list is joined first, so both forms agree. Unset or
    blank means the default profile (``generator.DEFAULT_PROFILE``), never no profile.
    """
    if raw is not None and not isinstance(raw, str):
        raw = " ".join(str(name) for name in raw)
    if raw is None or not raw.strip():
        return [generator.DEFAULT_PROFILE]
    return generator.parse_profiles(raw)


def configured_profiles(config) -> list:
    """The enabled profiles, read from the option of a CKAN config (or any mapping). The only place it is read."""
    return enabled_profiles(config.get(ENABLED_PROFILES_OPTION))


def option_is_set(raw) -> bool:
    """Whether the config option names any profile. Used to warn when it has been dropped."""
    return raw is not None and bool(str(raw).strip())


def hidden_source_ids(session, enabled: Iterable[str]) -> list:
    """The harvest sources that name a profile outside ``enabled``. A source without a profile is never hidden."""
    return [source.source_id for source in find_sources_with_retired_profile(session, list(enabled))]


def package_source_id(session, package_id) -> Optional[str]:
    """The harvest source of the dataset's current harvest object, or None.

    The object is the one CKAN's harvest extension indexes (``before_dataset_index``): the current object
    with the latest ``import_finished``, so search and package_show agree on which source a dataset is from.
    """
    if not package_id or not table_exists(session, "harvest_object"):
        return None
    return session.execute(
        text(
            "SELECT harvest_source_id FROM harvest_object "
            "WHERE package_id = :id AND current "
            "ORDER BY import_finished DESC, gathered DESC LIMIT 1"
        ),
        {"id": package_id},
    ).scalar()


def source_profiles(session, source_ids: Iterable[str]) -> dict:
    """``{source id: the metadata_profile its config names, or None}`` for the harvest sources that exist.

    A source that names no profile, or whose config is not JSON, maps to None: it follows the main profile.
    A source that does not exist, or a deployment without ckanext-harvest, is simply absent from the answer.
    """
    ids = sorted({source_id for source_id in source_ids if source_id})
    if not ids or not table_exists(session, "harvest_source"):
        return {}
    statement = text("SELECT id, config FROM harvest_source WHERE id IN :ids").bindparams(
        bindparam("ids", expanding=True)
    )
    return {source_id: _named_profile(config) for source_id, config in session.execute(statement, {"ids": ids})}


def _named_profile(config) -> Optional[str]:
    try:
        parsed = json.loads(config) if config else {}
    except ValueError:
        return None
    profile = parsed.get(SOURCE_METADATA_PROFILE_KEY) if isinstance(parsed, dict) else None
    return profile.strip() if isinstance(profile, str) and profile.strip() else None


def recorded_profile(session, package_id) -> Optional[str]:
    """The metadata profile the harvester recorded on the dataset, or None when it has none."""
    if not package_id:
        return None
    value = session.execute(
        text(
            "SELECT value FROM package_extra "
            "WHERE package_id = :id AND key = :key AND state = 'active' LIMIT 1"
        ),
        {"id": package_id, "key": PROFILE_EXTRA},
    ).scalar()
    return value.strip() or None if isinstance(value, str) else None


def is_hidden(session, enabled: Iterable[str], package_id) -> bool:
    """Whether the dataset follows a profile that is not enabled: the recorded one, else its source's."""
    enabled = list(enabled)
    recorded = recorded_profile(session, package_id)
    if recorded:
        return recorded not in enabled
    hidden = hidden_source_ids(session, enabled)
    return bool(hidden) and package_source_id(session, package_id) in hidden


def hidden_package_names(session, enabled: Iterable[str]) -> set:
    """The names of the datasets that follow a profile that is not enabled.

    For ``package_list`` and ``package_autocomplete``, which CKAN answers without the search hook. Empty when
    nothing is hidden, which is the usual case and costs the two queries below.
    """
    enabled = list(enabled)
    names = set()
    # Recorded: the extra names a profile that is not enabled
    for name, value in session.execute(
        text(
            "SELECT p.name, e.value FROM package p JOIN package_extra e ON e.package_id = p.id "
            "WHERE e.key = :key AND e.state = 'active'"
        ),
        {"key": PROFILE_EXTRA},
    ):
        if isinstance(value, str) and value.strip() and value.strip() not in enabled:
            names.add(name)
    # Not recorded: the dataset's source names a profile that is not enabled
    hidden_sources = set(hidden_source_ids(session, enabled))
    if hidden_sources and table_exists(session, "harvest_object"):
        candidates = session.execute(
            text(
                "SELECT DISTINCT p.id, p.name FROM package p JOIN harvest_object o ON o.package_id = p.id "
                "WHERE o.current AND NOT EXISTS ("
                "SELECT 1 FROM package_extra e WHERE e.package_id = p.id AND e.key = :key "
                "AND e.state = 'active' AND TRIM(e.value) <> '')"
            ),
            {"key": PROFILE_EXTRA},
        ).all()
        names.update(
            name for package_id, name in candidates if package_source_id(session, package_id) in hidden_sources
        )
    return names


def _quoted(values: Iterable[str]) -> str:
    return " OR ".join('"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"' for value in values)


def search_exclusions(enabled: Iterable[str], source_ids: Iterable[str]) -> list:
    """The Solr filter queries that leave out the datasets that follow a profile that is not enabled.

    One leaves out the datasets that record a profile outside ``enabled``; one leaves out the datasets that
    record none and come from a source whose profile is not enabled (only when there is such a source).
    """
    exclusions = [f"-(+{PROFILE_FIELD}:[* TO *] -{PROFILE_FIELD}:({_quoted(enabled)}))"]
    sources = _quoted(source_ids)
    if sources:
        exclusions.append(f"-(+{SOURCE_FIELD}:({sources}) -{PROFILE_FIELD}:[* TO *])")
    return exclusions


def hide_from_search(search_params: dict, session, enabled: Iterable[str]) -> dict:
    """``search_params`` with the datasets of a profile that is not enabled filtered out."""
    enabled = list(enabled)
    exclusions = search_exclusions(enabled, hidden_source_ids(session, enabled))
    search_params["fq_list"] = [*(search_params.get("fq_list") or []), *exclusions]
    return search_params
