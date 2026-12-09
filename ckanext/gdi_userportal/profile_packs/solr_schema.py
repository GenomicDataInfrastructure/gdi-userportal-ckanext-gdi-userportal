# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The Solr schema that follows the generated dataset schema: ``derive_fields`` makes a Solr field of
every dataset field that ``schema.xml`` does not declare, ``sync`` applies the difference to the
running core through the Solr Schema API (it removes the fields nothing describes any more, see
``leftovers``), and ``check`` is the drift test.
The rules, including the ``solr`` key that overrides a derived field, are in ``README.md``, section
"Solr schema".

It runs from the container start scripts and imports nothing but the standard library and PyYAML. The
fields come from every schema in ``scheming.dataset_schemas`` of the CKAN ini (the generated dataset schema
and the series schema), so that a field of one dataset type is not taken for a leftover of another::

    python3 -m ckanext.gdi_userportal.profile_packs.solr_schema sync --ckan-ini /srv/app/ckan.ini
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import configparser
import importlib.util
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

from ckanext.gdi_userportal.profile_packs.schema_fields import (
    FLUENT_PRESET_PREFIX,
    by_name,
    flatten_paths,
    flattened_solr_fields,
    is_multiple,
    solr_options,
    subfields,
)

DEFAULT_SCHEMA_XML = Path(__file__).resolve().parents[3] / "solr" / "schema.xml"
ENV_SOLR_URL = "CKAN_SOLR_URL"
CATCH_ALL = "*"

# A validator that fixes the type of the values; the Solr type it maps to.
INFERRED_TYPES = {"int_validator": "long", "boolean_validator": "boolean"}

# What a field gets when its ``solr`` key says nothing: stored (the Solr UI shows the value; it costs disk, CKAN
# itself does not need it), indexed, and for a number or a date ``docValues``, which sorting, range filters and
# range facets need.
DEFAULT_STORED = True
DOC_VALUES_TYPES = {"int", "long", "float", "double", "pint", "plong", "pfloat", "pdouble", "date", "pdate", "boolean"}

# The fields CKAN indexes itself, whatever the dataset schema says: they stay declared in ``schema.xml``.
CKAN_OWN_FIELDS = frozenset(
    {"id", "name", "title", "notes", "url", "version", "license_id", "author", "author_email", "maintainer",
     "maintainer_email", "state", "owner_org", "private", "type"}
)

# Attributes of a field that are compared, with the value Solr uses when the attribute is absent.
ATTRIBUTES = {"type": None, "multiValued": False, "indexed": True, "stored": True, "docValues": None}

# A change of one of these changes how the values are indexed. Datasets indexed before it keep the old
# index, and Lucene rejects updates to a field whose index structure differs, until the core is rebuilt.
REINDEX_ATTRIBUTES = ("type", "multiValued", "indexed", "docValues")


class SolrSchemaError(Exception):
    pass


@dataclasses.dataclass
class SolrSchema:
    """The fields, dynamic fields, copy fields and field type names of a Solr schema."""

    fields: Dict[str, dict] = dataclasses.field(default_factory=dict)
    dynamic_fields: Dict[str, dict] = dataclasses.field(default_factory=dict)
    copy_fields: List[Tuple[str, str]] = dataclasses.field(default_factory=list)
    field_types: set = dataclasses.field(default_factory=set)


def _solr_value(key: str, value: str):
    """An attribute value as the Schema API takes it: 'true' and 'false' are JSON booleans, a default stays text."""
    if key != "default" and value in ("true", "false"):
        return value == "true"
    return value


def _attributes(element) -> dict:
    """Every attribute of a schema.xml element. replace-field replaces the whole definition, so none may be dropped."""
    return {key: _solr_value(key, value) for key, value in element.attrib.items()}


def parse_schema_xml(path) -> SolrSchema:
    """Read ``schema.xml``: its fields, dynamic fields, copy fields and the names of its field types."""
    root = ET.parse(str(path)).getroot()
    schema = SolrSchema()
    for element in root.iter():
        if element.tag in ("fieldType", "fieldtype"):
            schema.field_types.add(element.get("name"))
        elif element.tag == "field":
            schema.fields[element.get("name")] = _attributes(element)
        elif element.tag == "dynamicField":
            schema.dynamic_fields[element.get("name")] = _attributes(element)
        elif element.tag == "copyField":
            schema.copy_fields.append((element.get("source"), element.get("dest")))
    return schema


def matching_dynamic_field(name: str, dynamic_fields: Iterable[str]) -> Optional[str]:
    """The dynamic field (other than the catch-all) that Solr applies to a field name, if any."""
    for pattern in dynamic_fields:
        if pattern == CATCH_ALL:
            continue
        if (pattern.startswith("*") and name.endswith(pattern[1:])) or (
            pattern.endswith("*") and name.startswith(pattern[:-1])
        ):
            return pattern
    return None


def inferred_type(field: dict) -> str:
    """The Solr type for the values of a scheming field, from its validators; a string when none says more."""
    for validator in str(field.get("validators", "")).split():
        if validator in INFERRED_TYPES:
            return INFERRED_TYPES[validator]
    return "string"


def solr_settings(field: dict) -> dict:
    """The Solr field a scheming field gets: what follows from the field, overridden by its ``solr`` key."""
    override = field.get("solr") or {}
    settings = {
        "name": field["field_name"],
        "type": override.get("type", inferred_type(field)),
        "indexed": bool(override.get("index", True)),
        "stored": bool(override.get("store", DEFAULT_STORED)),
        "multiValued": bool(override.get("multiple", is_multiple(field))),
    }
    if settings["type"] in DOC_VALUES_TYPES:
        settings["docValues"] = True
    return settings


def _is_row_field(field: dict) -> bool:
    """A field that holds objects: a repeating field (rows) or a value per language (a map: any ckanext-fluent
    preset, so ``fluent_text``, ``fluent_markdown``, ``fluent_core_translated`` and ``fluent_tags``). The indexing
    writes the values of its subfields (``solr: {flatten}``) and the free text, never the objects, so it has no
    Solr field of its own."""
    return bool(subfields(field)) or str(field.get("preset", "")).startswith(FLUENT_PRESET_PREFIX)


def derive_fields(dataset_fields: Iterable[dict], base: SolrSchema) -> List[dict]:
    """The Solr fields for the dataset fields that ``schema.xml`` does not declare, in schema order.

    A field of objects gets none (see ``_is_row_field``). The fields the indexing fills from it
    (``solr: {flatten: ...}``) follow the dataset fields: a multi valued string, indexed and stored.
    """
    dataset_fields = list(dataset_fields)
    derived = []
    for field in dataset_fields:
        name = field["field_name"]
        if _is_row_field(field) or name in base.fields or matching_dynamic_field(name, base.dynamic_fields):
            continue
        derived.append(solr_settings(field))
    known = {spec["name"] for spec in derived}
    for name in flattened_solr_fields(dataset_fields):
        if name in known or name in base.fields or matching_dynamic_field(name, base.dynamic_fields):
            continue
        known.add(name)
        derived.append({"name": name, "type": "string", "indexed": True, "stored": DEFAULT_STORED, "multiValued": True})
    return derived


def wanted_schema(base: SolrSchema, dataset_fields: Iterable[dict]) -> SolrSchema:
    """``schema.xml`` plus the fields derived from the dataset schema."""
    wanted = SolrSchema(
        fields=dict(base.fields),
        dynamic_fields=dict(base.dynamic_fields),
        copy_fields=list(base.copy_fields),
        field_types=set(base.field_types),
    )
    for spec in derive_fields(dataset_fields, base):
        wanted.fields[spec["name"]] = spec
    return wanted


def _has_subfield(field: dict, path: Tuple[str, ...]) -> bool:
    """Whether ``path`` (names of subfields, each inside the one before) exists below ``field``."""
    named = by_name(subfields(field))
    return path[0] in named and (len(path) == 1 or _has_subfield(named[path[0]], path[1:]))


def _solr_field(wanted: SolrSchema, name: str) -> Optional[dict]:
    """The field Solr would index ``name`` into: the declared or derived field, else a dynamic field."""
    spec = wanted.fields.get(name)
    if spec is None:
        pattern = matching_dynamic_field(name, wanted.dynamic_fields)
        spec = wanted.dynamic_fields.get(pattern) if pattern else None
    return spec


def _flatten_problems(wanted: SolrSchema, dataset_fields: List[dict]) -> List[str]:
    problems = [
        "dataset_fields.%s flattens '%s', which the field has no subfield for" % (field["field_name"], ".".join(path))
        for field in dataset_fields
        for path in flatten_paths(field)
        if not _has_subfield(field, path)
    ]
    for name in flattened_solr_fields(dataset_fields):
        spec = _solr_field(wanted, name)
        if spec is not None and not spec.get("multiValued", False):
            problems.append("the indexing fills the Solr field %s with a list but it is single valued" % name)
    return problems


def _type_problems(base: SolrSchema, dataset_fields: List[dict]) -> List[str]:
    return [
        "dataset_fields.%s asks for the Solr type '%s', which solr/schema.xml does not define"
        % (field["field_name"], solr_options(field)["type"])
        for field in dataset_fields
        if solr_options(field).get("type") and solr_options(field)["type"] not in base.field_types
    ]


def _list_problems(wanted: SolrSchema, dataset_fields: List[dict]) -> List[str]:
    problems = []
    for field in dataset_fields:
        # solr: {multiple: false}: the indexing keeps one value of the list; a field of objects is not indexed itself
        if solr_options(field).get("multiple") is False or not is_multiple(field) or _is_row_field(field):
            continue
        spec = _solr_field(wanted, field["field_name"])
        if spec is not None and not spec.get("multiValued", False):
            problems.append(
                "dataset_fields.%s is a list in the schema but its Solr field is single valued; "
                "make it multiValued in solr/schema.xml, or flatten it before indexing" % field["field_name"]
            )
    return problems


def _duplicate_problems(base: SolrSchema, dataset_fields: List[dict]) -> List[str]:
    """A dataset field (or a field made of one) that ``schema.xml`` declares as well: the declaration in
    ``schema.xml`` wins, so the ``solr`` key of the field would silently do nothing."""
    names = [field["field_name"] for field in dataset_fields] + list(flattened_solr_fields(dataset_fields))
    return [
        "%s is declared in solr/schema.xml and made from the dataset schema: remove it from schema.xml "
        "(describe it with the 'solr' key of the field when it is not a plain stored string)" % name
        for name in dict.fromkeys(names)
        if name in base.fields and name not in CKAN_OWN_FIELDS
    ]


def check(base: SolrSchema, dataset_fields: Iterable[dict]) -> List[str]:
    """The dataset fields that ``schema.xml`` declares as well as the dataset schema, and those whose Solr field
    is single valued while the scheming field holds a list.

    And the flattened fields (``solr: {flatten: ...}``): they must name subfields the field has, and the
    Solr field they are written to must be multi valued.
    """
    dataset_fields = list(dataset_fields)
    wanted = wanted_schema(base, dataset_fields)
    return (
        _duplicate_problems(base, dataset_fields)
        + _flatten_problems(wanted, dataset_fields)
        + _type_problems(base, dataset_fields)
        + _list_problems(wanted, dataset_fields)
    )


# -- compare the wanted schema with the running core ----------------------------------------------

Command = Tuple[str, dict]


def _normalised(spec: dict) -> dict:
    return {key: spec.get(key, default) for key, default in ATTRIBUTES.items()}


def _changes(wanted: dict, live: dict) -> List[Tuple[str, object, object]]:
    """The compared attributes whose value differs, as (attribute, live value, wanted value)."""
    wanted, live = _normalised(wanted), _normalised(live)
    return [(key, live[key], wanted[key]) for key in ATTRIBUTES if wanted[key] is not None and wanted[key] != live[key]]


def _needs_reindex(changes: List[Tuple[str, object, object]]) -> bool:
    return any(key in REINDEX_ATTRIBUTES for key, _, _ in changes)


def _format_changes(changes: List[Tuple[str, object, object]]) -> str:
    return ", ".join("%s %s -> %s" % (key, _show(old), _show(new)) for key, old, new in changes)


def _show(value) -> str:
    if value is None:
        return "absent"
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _field_command(kind: str, spec: dict, live_spec: Optional[dict], allow_replace: bool) -> Tuple[Optional[Command], Optional[str]]:
    """The command for one field or dynamic field, or the problem that keeps it from being applied."""
    if live_spec is None:
        return ("add-" + kind, spec), None
    changes = _changes(spec, live_spec)
    if not changes:
        return None, None
    if _needs_reindex(changes) and not allow_replace:
        return None, (
            "%s %s: %s needs a full reindex (ckan search-index rebuild), so it is not applied; "
            "run with --allow-replace to apply it and reindex" % (kind, spec["name"], _format_changes(changes))
        )
    return ("replace-" + kind, spec), None


def leftovers(wanted: SolrSchema, live: SolrSchema) -> List[str]:
    """The fields of the core that nothing describes any more: not in ``schema.xml``, not made from a dataset schema.

    A field Solr keeps for itself (``_version_``, ``_root_``, ...) is never one. Dynamic fields are not looked at:
    they are written by hand in ``schema.xml``.
    """
    return sorted(name for name in live.fields if name not in wanted.fields and not name.startswith("_"))


def plan(
    wanted: SolrSchema, live: SolrSchema, allow_replace: bool = False, remove_leftovers: bool = False
) -> Tuple[List[Command], List[str]]:
    """
    The Schema API commands that bring the core to the wanted schema, and the problems that need more.

    A field whose type, multiValued, indexed or docValues differ from the live field needs a reindex, so it
    is a problem unless ``allow_replace`` says the reindex will follow. Other differences are replaced at once.

    With ``remove_leftovers`` the fields in ``leftovers`` are deleted too, after the copy fields that name them
    (Solr refuses to delete a field a copy field uses); a copy field the wanted schema still has is added again.
    Only a caller that knows every schema of the stack asks for it: with a part of them, the fields of the
    others would be removed.
    """
    commands: List[Command] = []
    problems: List[str] = []

    missing_types = sorted(
        {spec["type"] for spec in [*wanted.fields.values(), *wanted.dynamic_fields.values()]} - live.field_types
    )
    for field_type in missing_types:
        problems.append(
            "the running core has no field type '%s': recreate the core from the Solr image" % field_type
        )

    for kind, wanted_group, live_group in (
        ("field", wanted.fields, live.fields),
        ("dynamic-field", wanted.dynamic_fields, live.dynamic_fields),
    ):
        for name, spec in wanted_group.items():
            if spec["type"] in missing_types:
                continue
            command, problem = _field_command(kind, spec, live_group.get(name), allow_replace)
            if command:
                commands.append(command)
            if problem:
                problems.append(problem)

    live_copies = set(live.copy_fields)
    for source, dest in wanted.copy_fields:
        if (source, dest) not in live_copies:
            commands.append(("add-copy-field", {"source": source, "dest": dest}))

    if remove_leftovers:
        gone = leftovers(wanted, live)
        touching = [(source, dest) for source, dest in live.copy_fields if source in gone or dest in gone]
        commands.extend(("delete-copy-field", {"source": source, "dest": dest}) for source, dest in touching)
        commands.extend(("delete-field", {"name": name}) for name in gone)
        # A copy field that ``schema.xml`` still declares is added again after the deletions above: a field it
        # names may have been removed only because a dynamic field of ``schema.xml`` covers it.
        wanted_copies = set(wanted.copy_fields)
        commands.extend(
            ("add-copy-field", {"source": source, "dest": dest})
            for source, dest in touching
            if (source, dest) in wanted_copies and dest not in gone
        )

    return commands, problems


# -- the running core -----------------------------------------------------------------------------


def _get(url: str) -> dict:
    with urllib.request.urlopen(url, timeout=30) as response:
        return json.load(response)


def read_live_schema(solr_url: str) -> SolrSchema:
    base = solr_url.rstrip("/") + "/schema"
    live = SolrSchema()
    for spec in _get(base + "/fields")["fields"]:
        live.fields[spec["name"]] = spec
    for spec in _get(base + "/dynamicfields")["dynamicFields"]:
        live.dynamic_fields[spec["name"]] = spec
    for spec in _get(base + "/copyfields")["copyFields"]:
        live.copy_fields.append((spec["source"], spec["dest"]))
    live.field_types = {spec["name"] for spec in _get(base + "/fieldtypes")["fieldTypes"]}
    return live


def _text(raw: bytes) -> str:
    return raw[:300].decode("utf-8", "replace")


def _reason(error: BaseException) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return "HTTP %s %s" % (error.code, error.reason)
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error)


def _post(url: str, command: str, spec: dict) -> None:
    """Send one Schema API command. Every failure is a SolrSchemaError that chains the original error."""
    request = urllib.request.Request(
        url, data=json.dumps({command: spec}).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        raise SolrSchemaError("HTTP %s %s: %s" % (error.code, error.reason, _text(error.read()))) from error
    except OSError as error:
        raise SolrSchemaError("no answer: %s" % _reason(error)) from error
    try:
        body = json.loads(raw)
    except ValueError as error:
        raise SolrSchemaError("the answer is not JSON: %s" % _text(raw)) from error
    if not isinstance(body, dict):
        raise SolrSchemaError("the answer is not a JSON object: %s" % _text(raw))
    if body.get("errors"):
        raise SolrSchemaError("Solr reports errors: %s" % body["errors"])


def apply_commands(solr_url: str, commands: Iterable[Command]) -> None:
    """
    Send the commands in order and stop at the first failure.

    The error says how many commands were applied before it, and which one failed; the ones
    before it stay applied, so a rerun of sync plans only the rest.
    """
    url = solr_url.rstrip("/") + "/schema"
    commands = list(commands)
    for index, (command, spec) in enumerate(commands):
        try:
            _post(url, command, spec)
        except SolrSchemaError as error:
            raise SolrSchemaError(
                "applied %d of %d commands; failed on %s: %s"
                % (index, len(commands), json.dumps({command: spec}), error)
            ) from error


def wait_for_solr(solr_url: str, seconds: int) -> None:
    """
    Return once Solr answers the fieldtypes request; raise SolrSchemaError with the last error otherwise.

    Connection errors and 5xx answers are retried until the window closes. A 4xx answer is not: a wrong
    core name or a refused login does not change while waiting, so it fails at once.
    """
    deadline = time.monotonic() + seconds
    while True:
        try:
            _get(solr_url.rstrip("/") + "/schema/fieldtypes")
            return
        except urllib.error.HTTPError as error:
            if 400 <= error.code < 500:
                raise SolrSchemaError(
                    "Solr answers %s with %s; check the URL and the core name" % (solr_url, _reason(error))
                ) from error
            last = error
        except (OSError, ValueError) as error:
            last = error
        if time.monotonic() >= deadline:
            raise SolrSchemaError("Solr does not answer at %s: %s" % (solr_url, _reason(last))) from last
        time.sleep(3)


def _live_spec(command: Command, live: Optional[SolrSchema]) -> dict:
    """The live definition that a replace or add command is about; empty when the core has none."""
    name, spec = command
    if live is None:
        return {}
    group = live.dynamic_fields if "dynamic" in name else live.fields
    return group.get(spec["name"], {})


def _reindex_needed(command: Command, live: Optional[SolrSchema]) -> bool:
    return command[0].startswith("replace-") and _needs_reindex(_changes(command[1], _live_spec(command, live)))


def describe(command: Command, live: Optional[SolrSchema] = None) -> str:
    """One line for a command; a replace names the old and the new value of every attribute that changes."""
    name, spec = command
    if name.endswith("copy-field"):
        return "%s %s -> %s" % (name, spec["source"], spec["dest"])
    if name == "delete-field":
        return "%s %s" % (name, spec["name"])
    if name.startswith("replace-"):
        changes = _changes(spec, _live_spec(command, live))
        reindex = "; full reindex needed" if _needs_reindex(changes) else ""
        return "%s %s (%s%s)" % (name, spec["name"], _format_changes(changes), reindex)
    flags = ", ".join("%s=%s" % (key, spec[key]) for key in ("type", "multiValued", "indexed", "stored") if key in spec)
    return "%s %s (%s)" % (name, spec["name"], flags)


# -- command line ---------------------------------------------------------------------------------


def _load_dataset_fields(path) -> List[dict]:
    with open(str(path), encoding="utf-8") as handle:
        return (yaml.safe_load(handle) or {}).get("dataset_fields") or []


def merge_fields(field_lists: Iterable[List[dict]]) -> List[dict]:
    """The fields of every dataset type in one list; the first definition of a name wins (the dataset type comes first)."""
    merged: Dict[str, dict] = {}
    for fields in field_lists:
        for field in fields:
            if isinstance(field, dict) and field.get("field_name"):
                merged.setdefault(field["field_name"], field)
    return list(merged.values())


def _schema_path(reference: str) -> Path:
    """The file a ``scheming.dataset_schemas`` entry names: a ``file://`` URI or ``module:path/inside/it.yaml``."""
    if reference.startswith("file://"):
        return Path(urllib.request.url2pathname(urllib.parse.urlparse(reference).path))
    module, _, relative = reference.partition(":")
    spec = importlib.util.find_spec(module) if module and relative else None
    if spec is None or not spec.submodule_search_locations:
        raise SolrSchemaError("cannot find the dataset schema '%s'" % reference)
    return Path(next(iter(spec.submodule_search_locations))) / relative


def schema_files_from_ini(ini_path) -> List[Path]:
    """The schema files of ``scheming.dataset_schemas`` in the CKAN ini; an error when one cannot be found."""
    parser = configparser.RawConfigParser(strict=False)
    parser.read(str(ini_path), encoding="utf-8")
    value = parser.get("app:main", "scheming.dataset_schemas", fallback="")
    references = value.split()
    if not references:
        raise SolrSchemaError("%s has no scheming.dataset_schemas" % ini_path)
    paths = [_schema_path(reference) for reference in references]
    missing = [str(path) for path in paths if not path.is_file()]
    if missing:
        raise SolrSchemaError("dataset schema file not found: %s" % ", ".join(missing))
    return paths


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=["sync", "check"])
    parser.add_argument(
        "--dataset-schema", action="append", default=[], help="a dataset schema file (repeatable), e.g. the generated dataset.yaml"
    )
    parser.add_argument(
        "--ckan-ini",
        help="the CKAN ini: every schema of scheming.dataset_schemas is read, and with them all known, leftover fields are removed",
    )
    parser.add_argument(
        "--keep-leftovers", action="store_true", help="sync: do not remove the fields that nothing describes any more"
    )
    parser.add_argument("--schema-xml", default=str(DEFAULT_SCHEMA_XML))
    parser.add_argument("--solr-url", default=os.environ.get(ENV_SOLR_URL))
    parser.add_argument("--dry-run", action="store_true", help="sync: print the changes, apply nothing")
    parser.add_argument("--wait", type=int, default=60, help="sync: seconds to wait for Solr to answer")
    parser.add_argument(
        "--allow-replace",
        action="store_true",
        help="sync: also apply a change of type, multiValued, indexed or docValues to a field that exists; "
        "it needs 'ckan search-index rebuild' afterwards",
    )
    args = parser.parse_args(argv)

    try:
        files = [Path(path) for path in args.dataset_schema]
        if args.ckan_ini:
            files += [path for path in schema_files_from_ini(args.ckan_ini) if path not in files]
        if not files:
            raise SolrSchemaError("no dataset schema: pass --ckan-ini or --dataset-schema")
        dataset_fields = merge_fields(_load_dataset_fields(path) for path in files)
    except (SolrSchemaError, OSError, yaml.YAMLError) as error:
        print("solr-schema: %s" % error, file=sys.stderr)
        return 1
    base = parse_schema_xml(args.schema_xml)
    # Only with every schema of the stack is a field that none describes really a leftover
    remove_leftovers = bool(args.ckan_ini) and not args.keep_leftovers

    if args.action == "check":
        problems = check(base, dataset_fields)
        for problem in problems:
            print("solr-schema: " + problem, file=sys.stderr)
        return 1 if problems else 0

    if not args.solr_url:
        print("solr-schema: no Solr URL (%s or --solr-url)" % ENV_SOLR_URL, file=sys.stderr)
        return 1
    try:
        wait_for_solr(args.solr_url, args.wait)
    except SolrSchemaError as error:
        print("solr-schema: " + str(error), file=sys.stderr)
        return 1
    try:
        live = read_live_schema(args.solr_url)
    except (OSError, ValueError) as error:
        print("solr-schema: cannot read the schema of the core: %s" % _reason(error), file=sys.stderr)
        return 1

    if not args.keep_leftovers and not args.ckan_ini:
        print("solr-schema: leftover fields are kept: pass --ckan-ini so that every dataset schema is known")
    commands, problems = plan(
        wanted_schema(base, dataset_fields),
        live,
        allow_replace=args.allow_replace,
        remove_leftovers=remove_leftovers,
    )
    for problem in problems:
        print("solr-schema: " + problem, file=sys.stderr)
    for command in commands:
        print("solr-schema: " + describe(command, live))
    if not commands:
        if problems:
            print(
                "solr-schema: the core is not in sync: %d change(s) were refused above "
                "(a changed type, multiValued, indexed or docValues needs --allow-replace and a reindex)"
                % len(problems)
            )
        else:
            print("solr-schema: the core already has the wanted schema")
    elif args.dry_run:
        print("solr-schema: dry run, nothing applied")
    else:
        try:
            apply_commands(args.solr_url, commands)
        except SolrSchemaError as error:
            print("solr-schema: " + str(error), file=sys.stderr)
            return 1
        print(
            "solr-schema: applied %d change(s); datasets indexed before this change keep their old "
            "index until they are reindexed: run 'ckan search-index rebuild'" % len(commands)
        )
        if any(_reindex_needed(command, live) for command in commands):
            print(
                "solr-schema: a field changed type, multiValued, indexed or docValues: run "
                "'ckan search-index rebuild' now, Lucene rejects index updates to it until then",
                file=sys.stderr,
            )
    if problems and commands:
        print("solr-schema: the core is not in sync: %d change(s) were refused above" % len(problems))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
