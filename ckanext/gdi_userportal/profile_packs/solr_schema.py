# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The Solr schema that follows the generated dataset schema: ``derive_fields`` makes a Solr field of
every dataset field that ``schema.xml`` does not declare, ``sync`` applies the difference to the
running core through the Solr Schema API (it never deletes a field), ``check`` is the drift test and ``reload`` reloads
the core after a change that needed a reindex.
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
import random
import sys
import time
import urllib.error
import urllib.parse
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


# The exit codes of ``sync``: what a container start script can decide on.
EXIT_OK = 0
EXIT_NO_SYNC = 1  # the core could not be read or changed (Solr unreachable, refused the batch after the retries)
EXIT_REFUSED = 2  # a change that needs --allow-replace and a reindex was refused; indexing works as it is
EXIT_BREAKS = 3  # indexing breaks until it is fixed: a field that has to hold a list is single valued, or a type is missing

# How often ``sync`` reads, plans and posts again after another replica changed the schema or Solr did not answer.
SYNC_ATTEMPTS = 8


class SolrSchemaError(Exception):
    pass


class SolrConflict(SolrSchemaError):
    """Solr answered 400 to a batch: it is invalid, or another replica changed the schema first."""


class SolrUnavailable(SolrSchemaError):
    """Solr did not answer, or answered 5xx (a core reload by another replica looks like this)."""


class Problem(str):
    """A change that was not applied, and the exit code class it counts for."""

    severity: int

    def __new__(cls, text: str, severity: int = EXIT_REFUSED):
        problem = super().__new__(cls, text)
        problem.severity = severity
        return problem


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


def serving_dynamic_field(name: str, dynamic_fields: Iterable[str]) -> Optional[str]:
    """The dynamic field Solr applies to a field name that has no field of its own: the longest matching pattern,
    the catch-all included."""
    matching = [
        pattern
        for pattern in dynamic_fields
        if pattern == CATCH_ALL
        or (pattern.startswith("*") and name.endswith(pattern[1:]))
        or (pattern.endswith("*") and name.startswith(pattern[:-1]))
    ]
    return max(matching, key=len) if matching else None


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


def _takeover_changes(wanted: dict, serving: dict) -> List[Tuple[str, object, object]]:
    """The differences between a field and the dynamic field that indexes it now. Dropping ``indexed`` is left out:
    Solr takes a field that is no longer indexed without a reload (``status`` over the catch-all, tested), and it is
    how a value too long to index is kept out of the index."""
    return [change for change in _changes(wanted, serving) if change != ("indexed", True, False)]


def _format_changes(changes: List[Tuple[str, object, object]]) -> str:
    return ", ".join("%s %s -> %s" % (key, _show(old), _show(new)) for key, old, new in changes)


def _show(value) -> str:
    if value is None:
        return "absent"
    if isinstance(value, bool):
        return str(value).lower()
    return str(value)


def _severity(changes: List[Tuple[str, object, object]]) -> int:
    """A field that has to hold a list but is single valued breaks indexing; any other refused change does not."""
    if any(key == "multiValued" and old is False and new is True for key, old, new in changes):
        return EXIT_BREAKS
    return EXIT_REFUSED


def _field_command(
    kind: str,
    spec: dict,
    live_spec: Optional[dict],
    allow_replace: bool,
    serving: Optional[dict] = None,
    unused=None,
) -> Tuple[Optional[Command], Optional[Problem]]:
    """
    The command for one field or dynamic field, or the problem that keeps it from being applied.

    ``serving`` is the live dynamic field that indexes a field the core has no definition of yet. Adding the field
    changes how its values are indexed when that differs, and Lucene rejects updates to a field whose index
    structure changed until the core is reloaded, so it is a change that needs a reindex like a replace.

    ``unused(name)`` says that no document holds a value of the field: nothing is indexed under the old definition,
    so the change needs no reindex (the core is reloaded after it, see ``sync``).
    """
    if live_spec is None:
        changes = _takeover_changes(spec, serving) if serving is not None else []
        if _needs_reindex(changes) and not (allow_replace or (unused is not None and unused(spec["name"]))):
            return None, Problem(
                "%s %s: the core indexes it as the dynamic field %s now and %s needs a full reindex (clear the "
                "index, reload the core, ckan search-index rebuild), so it is not added; run with --allow-replace "
                "to add it and reindex" % (kind, spec["name"], serving["name"], _format_changes(changes)),
                _severity(changes),
            )
        return ("add-" + kind, spec), None
    changes = _changes(spec, live_spec)
    if not changes:
        return None, None
    if (
        _needs_reindex(changes)
        and not (allow_replace or (kind == "field" and unused is not None and unused(spec["name"])))
    ):
        return None, Problem(
            "%s %s: %s needs a full reindex (ckan search-index rebuild), so it is not applied; "
            "run with --allow-replace to apply it and reindex" % (kind, spec["name"], _format_changes(changes)),
            _severity(changes),
        )
    return ("replace-" + kind, spec), None


def plan(
    wanted: SolrSchema, live: SolrSchema, allow_replace: bool = False, unused=None
) -> Tuple[List[Command], List[Problem]]:
    """
    The Schema API commands that bring the core to the wanted schema, and the problems that need more.

    A field whose type, multiValued, indexed or docValues differ from the live field needs a reindex, so it
    is a problem unless ``allow_replace`` says the reindex will follow, or ``unused(name)`` says that no document
    holds a value of the field. Other differences are replaced at once.
    """
    commands: List[Command] = []
    problems: List[Problem] = []

    missing_types = sorted(
        {spec["type"] for spec in [*wanted.fields.values(), *wanted.dynamic_fields.values()]} - live.field_types
    )
    for field_type in missing_types:
        problems.append(
            Problem(
                "the running core has no field type '%s': recreate the core from the Solr image" % field_type,
                EXIT_BREAKS,
            )
        )

    for kind, wanted_group, live_group in (
        ("field", wanted.fields, live.fields),
        ("dynamic-field", wanted.dynamic_fields, live.dynamic_fields),
    ):
        for name, spec in wanted_group.items():
            if spec["type"] in missing_types:
                continue
            serving = None
            if kind == "field" and name not in live_group:
                pattern = serving_dynamic_field(name, live.dynamic_fields)
                serving = live.dynamic_fields[pattern] if pattern else None
            command, problem = _field_command(kind, spec, live_group.get(name), allow_replace, serving, unused)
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
    """What Solr said, for an error message: the ``msg`` of its JSON error, else the start of the body."""
    text = raw.decode("utf-8", "replace")
    try:
        body = json.loads(text)
    except ValueError:
        return text[:2000]
    if isinstance(body, dict):
        messages = []
        if isinstance(body.get("error"), dict) and body["error"].get("msg"):
            messages.append(str(body["error"]["msg"]))
        for entry in body.get("errors") or []:
            messages += [str(message) for message in (entry.get("errorMessages") or []) if isinstance(entry, dict)]
        if messages:
            return "; ".join(messages)[:2000]
    return text[:2000]


def _reason(error: BaseException) -> str:
    if isinstance(error, urllib.error.HTTPError):
        return "HTTP %s %s" % (error.code, error.reason)
    if isinstance(error, urllib.error.URLError):
        return str(error.reason)
    return str(error)


def batch_body(commands: Iterable[Command]) -> bytes:
    """
    The body of one Schema API request that holds every command, in order.

    The body repeats a key (``"add-field"`` once per field), which a Python dict cannot hold, so it is written by
    hand. Solr applies the commands in order and all or none, and reloads the core once.
    """
    members = ["%s: %s" % (json.dumps(command), json.dumps(spec)) for command, spec in commands]
    return ("{" + ", ".join(members) + "}").encode("utf-8")


def _post(url: str, body: bytes) -> None:
    """Send one Schema API request. Every failure is a SolrSchemaError that chains the original error."""
    request = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            raw = response.read()
    except urllib.error.HTTPError as error:
        text = "HTTP %s %s: %s" % (error.code, error.reason, _text(error.read()))
        if error.code >= 500:
            raise SolrUnavailable(text) from error
        if error.code == 400:
            raise SolrConflict(text) from error
        raise SolrSchemaError(text) from error
    except OSError as error:
        raise SolrUnavailable("no answer: %s" % _reason(error)) from error
    try:
        body = json.loads(raw)
    except ValueError as error:
        raise SolrSchemaError("the answer is not JSON: %s" % _text(raw)) from error
    if not isinstance(body, dict):
        raise SolrSchemaError("the answer is not a JSON object: %s" % _text(raw))
    if body.get("errors") or body.get("error"):
        raise SolrConflict("Solr reports errors: %s" % _text(raw))


def apply_commands(solr_url: str, commands: Iterable[Command]) -> None:
    """
    Send the commands in one request, in order.

    Solr applies them all or none, so a failure leaves the core as it was; the error names the commands.
    """
    commands = list(commands)
    try:
        _post(solr_url.rstrip("/") + "/schema", batch_body(commands))
    except SolrSchemaError as error:
        raise type(error)(
            "none of the %d commands was applied: %s (commands: %s)"
            % (len(commands), error, ", ".join(command + " " + str(spec.get("name", spec.get("source", ""))) for command, spec in commands))
        ) from error


def reload_url(solr_url: str) -> str:
    """The CoreAdmin request that reloads the core ``solr_url`` points at (the last segment of its path)."""
    parts = urllib.parse.urlsplit(solr_url.rstrip("/"))
    path, _, core = parts.path.rpartition("/")
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, path + "/admin/cores", urllib.parse.urlencode({"action": "RELOAD", "core": core}), "")
    )


def reload_core(solr_url: str) -> None:
    """Reload the core, so Lucene forgets the index structure of the fields that changed."""
    try:
        body = _get(reload_url(solr_url))
    except (OSError, ValueError) as error:
        raise SolrSchemaError("cannot reload the core with %s: %s" % (reload_url(solr_url), _reason(error))) from error
    if body.get("responseHeader", {}).get("status", 0) != 0:
        raise SolrSchemaError("Solr did not reload the core: %s" % _text(json.dumps(body).encode("utf-8")))


def document_count(solr_url: str, query: str = "*:*") -> Optional[int]:
    """The number of documents that match ``query`` in the core, None when Solr cannot tell."""
    url = solr_url.rstrip("/") + "/select?" + urllib.parse.urlencode({"q": query, "rows": 0, "wt": "json"})
    try:
        return int(_get(url)["response"]["numFound"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


def unused_field_check(solr_url: str):
    """A function that says whether no document in the core holds a value of a field. One query per field, and
    one for the whole core first: in a core without documents every field is unused. Unknown counts as used."""
    empty = document_count(solr_url) == 0
    answers: Dict[str, bool] = {}

    def unused(name: str) -> bool:
        if empty:
            return True
        if name not in answers:
            answers[name] = document_count(solr_url, "%s:[* TO *]" % name) == 0
        return answers[name]

    return unused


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
    """The live definition a command is about: the field of that name, or for a field the core has no definition of
    the dynamic field that indexes it now. Empty when there is none."""
    name, spec = command
    if live is None:
        return {}
    if "dynamic" in name:
        return live.dynamic_fields.get(spec["name"], {})
    if spec["name"] in live.fields:
        return live.fields[spec["name"]]
    pattern = serving_dynamic_field(spec["name"], live.dynamic_fields)
    return live.dynamic_fields[pattern] if pattern else {}


def _command_changes(command: Command, live: Optional[SolrSchema]) -> List[Tuple[str, object, object]]:
    """What a command changes compared with what the core has now (for an add of a field the dynamic field that
    indexes it)."""
    current = _live_spec(command, live)
    if not current:
        return []
    if command[0] == "add-field":
        return _takeover_changes(command[1], current)
    return _changes(command[1], current)


def _reindex_needed(command: Command, live: Optional[SolrSchema]) -> bool:
    if command[0].endswith("copy-field"):
        return False
    return _needs_reindex(_command_changes(command, live))


def describe(command: Command, live: Optional[SolrSchema] = None) -> str:
    """One line for a command; a replace names the old and the new value of every attribute that changes."""
    name, spec = command
    if name.endswith("copy-field"):
        return "%s %s -> %s" % (name, spec["source"], spec["dest"])
    current = _live_spec(command, live)
    if name.startswith("replace-") or (name == "add-field" and current):
        changes = _changes(spec, current)
        if name == "add-field":
            reindex = "; full reindex needed" if _needs_reindex(_command_changes(command, live)) else ""
        else:
            reindex = "; full reindex needed" if _needs_reindex(changes) else ""
        if name == "add-field":
            detail = ": %s%s" % (_format_changes(changes), reindex) if changes else ""
            return "add-field %s (takes over from the dynamic field %s%s)" % (spec["name"], current.get("name"), detail)
        return "%s %s (%s%s)" % (name, spec["name"], _format_changes(changes), reindex)
    flags = ", ".join("%s=%s" % (key, spec[key]) for key in ("type", "multiValued", "indexed", "stored") if key in spec)
    return "%s %s (%s)" % (name, spec["name"], flags)


@dataclasses.dataclass
class SyncResult:
    """What ``sync`` did: the commands it applied (planned against ``live``), what it refused, and how."""

    applied: List[Command] = dataclasses.field(default_factory=list)
    problems: List[Problem] = dataclasses.field(default_factory=list)
    live: Optional[SolrSchema] = None
    attempts: int = 1
    reloaded: bool = False

    @property
    def reindex_needed(self) -> bool:
        return any(_reindex_needed(command, self.live) for command in self.applied)


def _pause() -> None:
    """Between two attempts: another replica is changing the schema, so wait a random moment, not in step with it."""
    time.sleep(random.uniform(0.05, 0.4))


def sync(
    solr_url: str,
    wanted: SolrSchema,
    allow_replace: bool = False,
    attempts: int = SYNC_ATTEMPTS,
    pause=_pause,
) -> SyncResult:
    """
    Bring the core to the wanted schema with one request, and again when another replica got in first.

    Reads the live schema, plans, and sends the commands as one batch. Solr answers 400 when the batch no longer
    fits (another replica added the same field), and does not answer (or answers 5xx) while it reloads: both read,
    plan and send again, up to ``attempts`` times. A batch that fails twice with nothing else changed is not a
    race and fails at once. A change that needs a reindex of a field no document holds (a core without documents, a
    field that was never indexed) is applied without ``allow_replace`` and the core is reloaded after it.
    """
    last_error: Optional[SolrSchemaError] = None
    failed_batch = None
    for attempt in range(1, attempts + 1):
        try:
            live = read_live_schema(solr_url)
        except (OSError, ValueError) as error:
            last_error, failed_batch = SolrUnavailable("cannot read the schema of the core: %s" % _reason(error)), None
        else:
            commands, problems = plan(wanted, live, allow_replace, unused_field_check(solr_url))
            if not commands:
                return SyncResult([], problems, live, attempt)
            if commands == failed_batch:
                # the same batch again, and nobody changed the core in between: Solr refuses it, it is not a race
                raise SolrSchemaError(str(last_error)) from last_error
            try:
                apply_commands(solr_url, commands)
            except SolrConflict as error:
                last_error, failed_batch = error, commands
            except SolrUnavailable as error:
                last_error, failed_batch = error, None
            else:
                result = SyncResult(commands, problems, live, attempt)
                if result.reindex_needed and not allow_replace:
                    try:
                        reload_core(solr_url)
                    except SolrSchemaError as error:
                        raise SolrSchemaError("the changes were applied, but %s" % error) from error
                    result.reloaded = True
                return result
        if attempt < attempts:
            pause()
    raise SolrSchemaError("gave up after %d attempts: %s" % (attempts, last_error)) from last_error


# -- command line ---------------------------------------------------------------------------------


def _load_dataset_fields(path) -> List[dict]:
    with open(str(path), encoding="utf-8") as handle:
        return yaml.safe_load(handle)["dataset_fields"]


def _warn(text: str) -> None:
    print("solr-schema: " + text, file=sys.stderr)


def _say(text: str) -> None:
    print("solr-schema: " + text)


def _exit_code(problems: Iterable[Problem]) -> int:
    """The highest class among the problems; 0 without any."""
    return max((getattr(problem, "severity", EXIT_REFUSED) for problem in problems), default=EXIT_OK)


def _userinfo_problem(solr_url: str) -> Optional[str]:
    parts = urllib.parse.urlsplit(solr_url)
    if parts.username or parts.password:
        return (
            "the Solr URL holds a user name or password, which this tool does not send; "
            "use a URL without them (%s)" % urllib.parse.urlunsplit((parts.scheme, parts.hostname or "", parts.path, "", ""))
        )
    return None


def _rebuild_hint(solr_url: str) -> str:
    return (
        "a field changed type, multiValued, indexed or docValues: Lucene rejects updates to it until the index is "
        "cleared and the core reloaded, and search is empty from the clear until the rebuild ends:\n"
        "  1. ckan search-index clear\n"
        "  2. python3 -m ckanext.gdi_userportal.profile_packs.solr_schema reload --solr-url %s\n"
        "     (the same as: curl '%s')\n"
        "  3. ckan search-index rebuild" % (solr_url, reload_url(solr_url))
    )


def _report(result: SyncResult, solr_url: str) -> int:
    for problem in result.problems:
        _warn(problem)
    for command in result.applied:
        _say(describe(command, result.live))
    if result.attempts > 1:
        _say("another replica changed the core meanwhile; converged after %d attempts" % result.attempts)
    if not result.applied:
        if result.problems:
            _say(
                "the core is not in sync: %d change(s) were refused above "
                "(a changed type, multiValued, indexed or docValues needs --allow-replace and a reindex)"
                % len(result.problems)
            )
        else:
            _say("the core already has the wanted schema")
    else:
        _say("applied %d change(s) in one request" % len(result.applied))
        if result.reloaded:
            _say("no document holds the fields that changed their index structure, so there is nothing to reindex: the core was reloaded")
        elif result.reindex_needed:
            _warn(_rebuild_hint(solr_url))
        else:
            _say(
                "datasets indexed before this change keep their old index until they are reindexed: "
                "run 'ckan search-index rebuild'"
            )
        if result.problems:
            _say("the core is not in sync: %d change(s) were refused above" % len(result.problems))
    code = _exit_code(result.problems)
    _say(
        "summary: added=%d replaced=%d refused=%d exit=%d"
        % (
            sum(command.startswith("add-") for command, _ in result.applied),
            sum(command.startswith("replace-") for command, _ in result.applied),
            len(result.problems),
            code,
        )
    )
    return code


def main(argv=None) -> int:
    """
    Exit codes of ``sync``: 0 the core has the wanted schema; 1 it could not be read or changed; 2 a change that
    needs --allow-replace and a reindex was refused (indexing works as it is); 3 indexing breaks until it is fixed.
    ``check`` and ``reload`` exit 0 or 1.
    """
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("action", choices=["sync", "check", "reload"])
    parser.add_argument("--dataset-schema", help="sync, check: the generated dataset.yaml")
    parser.add_argument("--schema-xml", default=str(DEFAULT_SCHEMA_XML))
    parser.add_argument("--solr-url", default=os.environ.get(ENV_SOLR_URL))
    parser.add_argument("--dry-run", action="store_true", help="sync: print the changes, apply nothing")
    parser.add_argument("--wait", type=int, default=60, help="sync, reload: seconds to wait for Solr to answer")
    parser.add_argument(
        "--allow-replace",
        action="store_true",
        help="sync: also apply a change of type, multiValued, indexed or docValues to a field that exists; "
        "it needs the sequence 'ckan search-index clear', 'reload', 'ckan search-index rebuild' afterwards",
    )
    args = parser.parse_args(argv)
    if args.action != "reload" and not args.dataset_schema:
        parser.error("--dataset-schema is required for %s" % args.action)

    if args.action == "check":
        problems = check(parse_schema_xml(args.schema_xml), _load_dataset_fields(args.dataset_schema))
        for problem in problems:
            _warn(problem)
        return 1 if problems else 0

    if not args.solr_url:
        _warn("no Solr URL (%s or --solr-url)" % ENV_SOLR_URL)
        return EXIT_NO_SYNC
    if _userinfo_problem(args.solr_url):
        _warn(_userinfo_problem(args.solr_url))
        return EXIT_NO_SYNC
    try:
        wait_for_solr(args.solr_url, args.wait)
    except SolrSchemaError as error:
        _warn(str(error))
        return EXIT_NO_SYNC

    if args.action == "reload":
        try:
            reload_core(args.solr_url)
        except SolrSchemaError as error:
            _warn(str(error))
            return EXIT_NO_SYNC
        _say("reloaded the core; run 'ckan search-index rebuild' next if you cleared the index")
        return EXIT_OK

    wanted = wanted_schema(parse_schema_xml(args.schema_xml), _load_dataset_fields(args.dataset_schema))
    if args.dry_run:
        try:
            live = read_live_schema(args.solr_url)
        except (OSError, ValueError) as error:
            _warn("cannot read the schema of the core: %s" % _reason(error))
            return EXIT_NO_SYNC
        commands, problems = plan(wanted, live, args.allow_replace, unused_field_check(args.solr_url))
        for problem in problems:
            _warn(problem)
        for command in commands:
            _say(describe(command, live))
        _say("dry run, nothing applied" if commands else "dry run, nothing to apply")
        return _exit_code(problems)

    try:
        result = sync(args.solr_url, wanted, allow_replace=args.allow_replace)
    except SolrSchemaError as error:
        _warn(str(error))
        return EXIT_NO_SYNC
    return _report(result, args.solr_url)


if __name__ == "__main__":
    sys.exit(main())
