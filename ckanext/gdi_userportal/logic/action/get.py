#!/usr/bin/env python

# SPDX-FileCopyrightText: 2024 Stichting Health-RI
# SPDX-FileContributor: PNED G.I.E.
#
# SPDX-License-Identifier: Apache-2.0

# -*- coding: utf-8 -*-

import functools
import json

from ckan import authz, model
from ckan.plugins import toolkit
from ckanext.gdi_userportal import profile_visibility
from ckanext.gdi_userportal.profile_packs import conformance as profile_conformance
from ckanext.gdi_userportal.profile_packs import generator as profile_generator
from ckanext.gdi_userportal.logic.action.translation_utils import (
    collect_search_values_to_translate,
    collect_values_to_translate,
    get_request_language,
    get_preferred_language,
    get_translations,
    replace_package,
    replace_search_facets,
)
from ckanext.gdi_userportal.temporal_coverage import (
    TEMPORAL_COVERAGE_RANGE_FIELD,
    TEMPORAL_COVERAGE_MIN_FIELD,
    TEMPORAL_COVERAGE_MAX_FIELD,
)


STATS_PARAM = "stats"
STATS_FIELD_PARAM = "stats.field"

# term_translation_show key for this filter's label - same string CKAN uses as
# the facet.field name (and therefore as the search_facets title) for filters
# that *are* faceted, e.g. "theme" or "modified". temporal_coverage_range is
# never faceted (see _extract_requested_stats_fields), so it never gets a
# search_facets entry to carry a translated title - this looks it up directly.
TEMPORAL_COVERAGE_LABEL_TERM = "temporal_coverage"

# Solr params that only make sense for the *main* search and would otherwise
# leak into (and skew the cost of) the rows=1 sorted queries used to resolve
# stats below.
_STATS_SUBQUERY_EXCLUDED_PARAMS = (
    "fl",
    "sort",
    "rows",
    "start",
    "facet",
    "facet.field",
    "facet.limit",
    "facet.mincount",
)


@toolkit.side_effect_free
def enhanced_package_search(context, data_dict) -> dict:
    data_dict = dict(data_dict)
    stats_fields = _extract_requested_stats_fields(data_dict)

    result = toolkit.get_action("package_search")(context, data_dict)
    values_to_translate = collect_search_values_to_translate(result)
    lang = get_request_language()
    translations = get_translations(values_to_translate, lang=lang)
    result["results"] = [
        replace_package(package, translations, lang=lang)
        for package in result["results"]
    ]
    if "search_facets" in result.keys():
        result["search_facets"] = replace_search_facets(
            result["search_facets"], translations, lang=lang
        )

    if TEMPORAL_COVERAGE_RANGE_FIELD in stats_fields:
        range_stats = _compute_temporal_coverage_range_stats(context, data_dict)
        if range_stats:
            range_stats["label"] = get_translations(
                [TEMPORAL_COVERAGE_LABEL_TERM], lang=lang
            ).get(TEMPORAL_COVERAGE_LABEL_TERM, TEMPORAL_COVERAGE_LABEL_TERM)
            stats = result.get("stats") or {}
            stats_fields_dict = stats.get("stats_fields") or {}
            stats_fields_dict[TEMPORAL_COVERAGE_RANGE_FIELD] = range_stats
            stats["stats_fields"] = stats_fields_dict
            result["stats"] = stats
    return result


def _extract_requested_stats_fields(data_dict: dict) -> list:
    """Pop the optional 'stats'/'stats.field' params and return the requested fields.

    These are never forwarded to Solr: its Stats Component does not support the
    DateRangeField used for temporal_coverage_range (and no other indexed field
    currently has docValues for stats either), so recognized field names are
    instead resolved separately - see _compute_temporal_coverage_range_stats.
    """
    fields_raw = data_dict.pop(STATS_FIELD_PARAM, None)
    stats_requested = toolkit.asbool(data_dict.pop(STATS_PARAM, False))

    if not stats_requested or fields_raw is None:
        return []

    if isinstance(fields_raw, str):
        try:
            fields_raw = json.loads(fields_raw)
        except json.JSONDecodeError:
            fields_raw = [fields_raw]
    if not isinstance(fields_raw, list):
        fields_raw = [fields_raw]

    return [field for field in fields_raw if isinstance(field, str)]


def _compute_temporal_coverage_range_stats(context, data_dict: dict) -> dict:
    """Resolve a min/max range for temporal_coverage_range via two sorted queries.

    Solr's Stats Component can't aggregate a DateRangeField, and an open/missing
    period bound has no finite value to report, so instead this sorts on the
    finite-only shadow fields (temporal_coverage_min/_max, populated by
    GdiUserPortalPlugin.before_dataset_index) and reads the extreme value off the
    first hit - honoring whatever q/fq/ext_ filters were on the original request.
    """
    min_value = _query_temporal_coverage_extreme(
        context, data_dict, TEMPORAL_COVERAGE_MIN_FIELD, sort_direction="asc"
    )
    max_value = _query_temporal_coverage_extreme(
        context, data_dict, TEMPORAL_COVERAGE_MAX_FIELD, sort_direction="desc"
    )

    range_stats = {}
    if min_value:
        range_stats["min"] = min_value
    if max_value:
        range_stats["max"] = max_value
    return range_stats


def _query_temporal_coverage_extreme(
    context, data_dict: dict, field: str, sort_direction: str
):
    query = {
        key: value
        for key, value in data_dict.items()
        if key not in _STATS_SUBQUERY_EXCLUDED_PARAMS
    }
    query["fl"] = [field]
    query["sort"] = f"{field} {sort_direction}"
    query["rows"] = 1

    fq_list = list(query.get("fq_list") or [])
    fq_list.append(f"{field}:[* TO *]")
    query["fq_list"] = fq_list

    result = toolkit.get_action("package_search")(context, query)
    results = result.get("results") or []
    if not results:
        return None
    return results[0].get(field)


@toolkit.side_effect_free
def enhanced_package_show(context, data_dict) -> dict:
    result = toolkit.get_action("package_show")(context, data_dict)
    values_to_translate = collect_values_to_translate(result)
    lang = get_request_language()
    translations = get_translations(values_to_translate, lang=lang)
    return replace_package(result, translations, lang=lang)


@functools.lru_cache(maxsize=None)
def _conformance_rules(profile: str):
    registry = profile_generator.Registry()
    return registry.conformance(registry.pack(profile))


@toolkit.side_effect_free
def gdi_metadata_profile_conformance(context, data_dict) -> dict:
    """
    Which of the deployment's enabled metadata profiles a dataset satisfies, at its access layer.

    Computed from the dataset on every call and stored nowhere. Missing or malformed values
    make a profile "not conformant"; they never make this action fail.

    :param id: the id or name of the dataset
    """
    dataset_id = (data_dict or {}).get("id")
    if not dataset_id:
        raise toolkit.ValidationError({"id": ["Missing value"]})

    dataset = toolkit.get_action("package_show")(dict(context), {"id": dataset_id})
    if dataset.get("type", "dataset") != "dataset":
        raise toolkit.ValidationError(
            {"id": [f"Conformance is only computed for datasets, not for type '{dataset.get('type')}'"]}
        )

    enabled = profile_visibility.configured_profiles(toolkit.config)
    main = (toolkit.config.get(profile_generator.OPTION_MAIN_PROFILE) or "").strip() or enabled[0]
    result = profile_conformance.evaluate(
        dataset, enabled, {name: _conformance_rules(name) for name in enabled}
    )
    return {"id": dataset["id"], "name": dataset.get("name"), "main_profile": main, **result}


@toolkit.side_effect_free
def gdi_filter_help_texts_show(context, data_dict=None) -> dict[str, str]:
    data_dict = data_dict or {}
    dataset_type = data_dict.get("type", "dataset")
    requested_keys = _parse_requested_keys(data_dict.get("keys"))
    language = get_preferred_language(get_request_language())

    schema = toolkit.get_action("scheming_dataset_schema_show")(
        context, {"type": dataset_type}
    )

    return _collect_help_texts(
        schema,
        "facet_key",
        ("filter_help_text", "help_text"),
        requested_keys,
        language,
    )


@toolkit.side_effect_free
def gdi_dataset_help_texts_show(context, data_dict=None) -> dict[str, str]:
    data_dict = data_dict or {}
    dataset_type = data_dict.get("type", "dataset")
    requested_keys = _parse_requested_keys(data_dict.get("keys"))
    language = get_preferred_language(get_request_language())

    schema = toolkit.get_action("scheming_dataset_schema_show")(
        context, {"type": dataset_type}
    )

    return _collect_dataset_help_texts(schema, requested_keys, language)


def _collect_help_texts(
    schema: dict[str, object],
    key_property: str,
    text_properties: tuple[str, ...],
    requested_keys: set[str] | None,
    language: str,
) -> dict[str, str]:
    help_texts = {}
    for field in schema.get("dataset_fields", []):
        key = field.get(key_property)
        if not key or (requested_keys is not None and key not in requested_keys):
            continue

        help_text = _first_localized_text(field, text_properties, language)
        if help_text is not None:
            help_texts[key] = help_text

    return help_texts


def _collect_dataset_help_texts(
    schema: dict[str, object],
    requested_keys: set[str] | None,
    language: str,
) -> dict[str, str]:
    help_texts = {}
    help_texts.update(
        _collect_field_help_texts(
            schema.get("dataset_fields", []),
            "",
            requested_keys,
            language,
        )
    )
    help_texts.update(
        _collect_field_help_texts(
            schema.get("resource_fields", []),
            "resource_fields",
            requested_keys,
            language,
        )
    )
    return help_texts


def _collect_field_help_texts(
    fields: object,
    prefix: str,
    requested_keys: set[str] | None,
    language: str,
) -> dict[str, str]:
    if not isinstance(fields, list):
        return {}

    help_texts = {}
    for field in fields:
        if not isinstance(field, dict):
            continue

        field_name = field.get("field_name")
        if not isinstance(field_name, str) or not field_name:
            continue

        key = f"{prefix}.{field_name}" if prefix else field_name
        help_text = _first_localized_text(field, ("help_text",), language)
        if help_text is not None and _should_include_key(key, requested_keys):
            help_texts[key] = help_text

        help_texts.update(
            _collect_field_help_texts(
                field.get("repeating_subfields"),
                key,
                requested_keys,
                language,
            )
        )

    return help_texts


def _should_include_key(key: str, requested_keys: set[str] | None) -> bool:
    return requested_keys is None or key in requested_keys


def _first_localized_text(
    field: dict[str, object], text_properties: tuple[str, ...], language: str
) -> str | None:
    for text_property in text_properties:
        help_text = _localized_text(field.get(text_property), language)
        if help_text:
            return help_text
    return None


def _parse_requested_keys(keys: object) -> set[str] | None:
    if keys is None or keys == "":
        return None

    if isinstance(keys, str):
        try:
            keys = json.loads(keys)
        except ValueError:
            keys = [key.strip() for key in keys.split(",")]

    if not isinstance(keys, (list, tuple, set)):
        raise toolkit.ValidationError({"keys": ["Must be a list of strings"]})

    parsed_keys = {key.strip() for key in keys if isinstance(key, str) and key.strip()}
    return parsed_keys


def _localized_text(value: object, language: str) -> str:
    if isinstance(value, dict):
        localized_value = value.get(language)
        if isinstance(localized_value, str):
            return _normalize_help_text(localized_value)

        fallback_value = value.get("en")
        if isinstance(fallback_value, str):
            return _normalize_help_text(fallback_value)

        return ""

    if isinstance(value, str):
        return _normalize_help_text(value)

    return ""


def _normalize_help_text(value: str | None) -> str:
    if value is None:
        return ""

    return " ".join(value.split())


# package_autocomplete asks for this many more names than the caller wants, at most, to make up for the hidden ones
AUTOCOMPLETE_OVERFETCH = 1000
AUTOCOMPLETE_DEFAULT_LIMIT = 10


def _names_hidden_from(context) -> set:
    """The datasets this caller must not be told about: none for a sysadmin, nor for code that skips authorisation."""
    if context.get("ignore_auth") or authz.is_sysadmin(context.get("user")):
        return set()
    return profile_visibility.hidden_package_names(
        model.Session, profile_visibility.configured_profiles(toolkit.config)
    )


@toolkit.chained_action
@toolkit.side_effect_free
def package_list(original_action, context, data_dict):
    """``package_list`` without the datasets of a metadata profile that is not enabled (see profile_visibility).

    CKAN builds this list with a SQL query and no search, so the search hook does not apply. With ``limit`` a page
    can hold fewer names than the limit when some of its datasets are hidden.
    """
    names = original_action(context, data_dict)
    hidden = _names_hidden_from(context)
    if not hidden:
        return names
    return [name for name in names if name not in hidden]


@toolkit.chained_action
@toolkit.side_effect_free
def package_autocomplete(original_action, context, data_dict):
    """``package_autocomplete`` without the datasets of a metadata profile that is not enabled.

    CKAN runs this query without ``package_search``, so the search hook does not apply: the names and titles of
    hidden datasets would be suggested. It asks for more than the caller wants and drops the hidden ones, so the
    caller still gets up to ``limit`` suggestions.
    """
    hidden = _names_hidden_from(context)
    if not hidden:
        return original_action(context, data_dict)
    try:
        limit = int(data_dict.get("limit", AUTOCOMPLETE_DEFAULT_LIMIT))
    except (TypeError, ValueError):
        limit = AUTOCOMPLETE_DEFAULT_LIMIT
    fetched = original_action(
        context, {**data_dict, "limit": limit + min(len(hidden), AUTOCOMPLETE_OVERFETCH)}
    )
    return [suggestion for suggestion in fetched if suggestion.get("name") not in hidden][:limit]
