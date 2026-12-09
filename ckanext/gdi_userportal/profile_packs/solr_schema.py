# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The Solr schema that follows the generated dataset schema: ``derive_fields`` makes a Solr field of
every dataset field that ``schema.xml`` does not declare, ``sync`` applies the difference to the
running core through the Solr Schema API (it never deletes a field), and ``check`` is the drift test.
The rules, including the ``solr`` key that overrides a derived field, are in ``README.md``, section
"Solr schema".

It runs from the container start scripts and imports nothing but the standard library and PyYAML::

    python3 -m ckanext.gdi_userportal.profile_packs.solr_schema sync --dataset-schema DIR/dataset.yaml
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

import yaml

DEFAULT_SCHEMA_XML = Path(__file__).resolve().parents[3] / "solr" / "schema.xml"
ENV_SOLR_URL = "CKAN_SOLR_URL"
CATCH_ALL = "*"

# Fields the plugin flattens to one value before indexing (plugin._flatten_single_valued_solr_fields);
# their Solr field is single valued although the scheming field is a list.
SINGLE_VALUED_SOLR_FIELDS = ("url", "dcat_type")

# The fields the plugin builds itself while indexing (plugin.before_dataset_index), from the values
# of a field that holds agents, a contact point or repeated subfields. The plugin reads these
# constants, so the Solr fields they produce can be checked against schema.xml.
AGENT_FIELDS = ("publisher", "creator")
AGENT_SUBFIELDS = ("uri", "email", "url", "type", "identifier", "country")
CONTACT_SUBFIELDS = ("uri", "name", "email", "identifier", "url")
REPEATING_FLATTENED = {
    "qualified_relation": ("uri", "relation", "role"),
    "quality_annotation": ("body", "target", "motivated_by"),
    "retention_period": ("start", "end"),
}

# A validator that fixes the type of the values; the Solr type it maps to.
INFERRED_TYPES = {"int_validator": "long", "boolean_validator": "boolean"}

# dataset_series_in_series and series_validator: ckanext-dataset-series keeps in_series as a list of series ids
MULTIPLE_PRESETS = {"multiple_text", "multiple_select", "multiple_checkbox", "dataset_series_in_series"}
MULTIPLE_VALIDATORS = {"scheming_multiple_choice", "scheming_multiple_text", "series_validator"}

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


def is_multivalued(field: dict) -> bool:
    """Whether a scheming field holds a list: repeating subfields (more than one), multiple text or choice."""
    if field.get("repeating_subfields"):
        return not field.get("repeating_once")
    if field.get("preset") in MULTIPLE_PRESETS:
        return True
    return bool(MULTIPLE_VALIDATORS & set(str(field.get("validators", "")).split()))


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


def flattened_field_names() -> List[str]:
    """The Solr fields the plugin fills while indexing agents, the contact point and repeated subfields."""
    names = []
    for agent in AGENT_FIELDS:
        names += ["%s_%s" % (agent, sub) for sub in ("name",) + AGENT_SUBFIELDS]
    names += ["contact_point_%s" % sub for sub in CONTACT_SUBFIELDS]
    for field, subfields in REPEATING_FLATTENED.items():
        names += ["%s_%s" % (field, sub) for sub in subfields]
    return names


def inferred_type(field: dict) -> str:
    """The Solr type for the values of a scheming field, from its validators; a string when none says more."""
    for validator in str(field.get("validators", "")).split():
        if validator in INFERRED_TYPES:
            return INFERRED_TYPES[validator]
    return "string"


def solr_settings(field: dict) -> dict:
    """The Solr field a scheming field gets: what follows from the field, overridden by its ``solr`` key."""
    override = field.get("solr") or {}
    return {
        "name": field["field_name"],
        "type": override.get("type", inferred_type(field)),
        "indexed": bool(override.get("index", True)),
        "stored": bool(override.get("store", False)),
        "multiValued": bool(override.get("multiple", is_multivalued(field))),
    }


def derive_fields(dataset_fields: Iterable[dict], base: SolrSchema) -> List[dict]:
    """The Solr fields for the dataset fields that ``schema.xml`` does not declare, in schema order."""
    derived = []
    for field in dataset_fields:
        name = field["field_name"]
        if name in base.fields or matching_dynamic_field(name, base.dynamic_fields):
            continue
        derived.append(solr_settings(field))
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


def check(base: SolrSchema, dataset_fields: Iterable[dict]) -> List[str]:
    """The dataset fields whose Solr field is single valued while the scheming field holds a list."""
    dataset_fields = list(dataset_fields)
    wanted = wanted_schema(base, dataset_fields)
    problems = []
    for name in flattened_field_names():
        spec = wanted.fields.get(name)
        if spec is None:
            problems.append("the plugin fills the Solr field %s while indexing but solr/schema.xml does not declare it" % name)
        elif not spec.get("multiValued", False):
            problems.append("the plugin fills the Solr field %s with a list but it is single valued" % name)
    for field in dataset_fields:
        override = (field.get("solr") or {}).get("type")
        if override and override not in base.field_types:
            problems.append("dataset_fields.%s asks for the Solr type '%s', which solr/schema.xml does not define" % (field["field_name"], override))
    for field in dataset_fields:
        name = field["field_name"]
        if name in SINGLE_VALUED_SOLR_FIELDS or not is_multivalued(field):
            continue
        spec = wanted.fields.get(name)
        if spec is None:
            pattern = matching_dynamic_field(name, wanted.dynamic_fields)
            spec = wanted.dynamic_fields.get(pattern) if pattern else None
        if spec is not None and not spec.get("multiValued", False):
            problems.append(
                "dataset_fields.%s is a list in the schema but its Solr field is single valued; "
                "make it multiValued in solr/schema.xml, or flatten it before indexing" % name
            )
    return problems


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


def plan(wanted: SolrSchema, live: SolrSchema, allow_replace: bool = False) -> Tuple[List[Command], List[str]]:
    """
    The Schema API commands that bring the core to the wanted schema, and the problems that need more.

    A field whose type, multiValued, indexed or docValues differ from the live field needs a reindex, so it
    is a problem unless ``allow_replace`` says the reindex will follow. Other differences are replaced at once.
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
    if name.startswith("replace-"):
        changes = _changes(spec, _live_spec(command, live))
        reindex = "; full reindex needed" if _needs_reindex(changes) else ""
        return "%s %s (%s%s)" % (name, spec["name"], _format_changes(changes), reindex)
    flags = ", ".join("%s=%s" % (key, spec[key]) for key in ("type", "multiValued", "indexed", "stored") if key in spec)
    return "%s %s (%s)" % (name, spec["name"], flags)


# -- command line ---------------------------------------------------------------------------------


def _load_dataset_fields(path) -> List[dict]:
    with open(str(path), encoding="utf-8") as handle:
        return yaml.safe_load(handle)["dataset_fields"]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=["sync", "check"])
    parser.add_argument("--dataset-schema", required=True, help="the generated dataset.yaml")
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

    base = parse_schema_xml(args.schema_xml)
    dataset_fields = _load_dataset_fields(args.dataset_schema)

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

    commands, problems = plan(wanted_schema(base, dataset_fields), live, allow_replace=args.allow_replace)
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
