# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""
The Solr schema follows the generated dataset schema (profile_packs/solr_schema.py).

The drift tests fail when a dataset field of an enabled profile would be indexed into a Solr
field that rejects its values, so a pack change cannot ship a schema.xml that is out of date.
"""

import io
import json
from types import SimpleNamespace

import pytest
import yaml
from conftest import PACKAGE_DIR, PACKS_DIR, load_module

SCHEMA_XML = PACKAGE_DIR.parents[1] / "solr" / "schema.xml"
PACKS = [["gdi_current"], ["healthdcat_r8"], ["gdi_current", "healthdcat_r8"], ["healthdcat_r8", "gdi_current"]]


@pytest.fixture(scope="module")
def solr():
    return load_module("profile_pack_solr_schema", PACKS_DIR / "solr_schema.py")


@pytest.fixture(scope="module")
def base(solr):
    return solr.parse_schema_xml(SCHEMA_XML)


def field(name, **attributes):
    return {"field_name": name, **attributes}


def spec(name, **attributes):
    return {"name": name, "type": "string", **attributes}


class Response:
    def __init__(self, body=b'{"responseHeader": {"status": 0}}'):
        self.body = body

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# -- drift: the generated schemas against solr/schema.xml -------------------------------------------


@pytest.mark.parametrize("packs", PACKS, ids="+".join)
def test_no_dataset_field_is_indexed_into_a_field_that_rejects_its_values(generator, solr, base, packs):
    fields = generator.build_schema(packs).schema["dataset_fields"]

    assert solr.check(base, fields) == []


@pytest.mark.parametrize("packs", PACKS, ids="+".join)
def test_every_dataset_field_has_a_solr_field_of_its_own(generator, solr, base, packs):
    fields = generator.build_schema(packs).schema["dataset_fields"]
    wanted = solr.wanted_schema(base, fields)

    for f in fields:
        name = f["field_name"]
        assert name in wanted.fields or solr.matching_dynamic_field(name, wanted.dynamic_fields), name


def test_the_flattened_fields_are_the_ones_the_plugin_flattens(solr):
    source = (PACKAGE_DIR / "plugin.py").read_text(encoding="utf-8")

    assert "_SINGLE_VALUED_SOLR_FIELDS = SINGLE_VALUED_SOLR_FIELDS" in source
    assert set(solr.SINGLE_VALUED_SOLR_FIELDS) == {"url", "dcat_type"}
    # the plugin builds its Solr fields from the constants that the check reads
    assert "_agent_subfields = AGENT_SUBFIELDS" in source
    assert "_contact_subfields = CONTACT_SUBFIELDS" in source
    for name in solr.REPEATING_FLATTENED:
        assert 'REPEATING_FLATTENED["%s"]' % name in source


def test_every_field_the_plugin_fills_while_indexing_is_declared_multi_valued_in_schema_xml(solr, base):
    names = solr.flattened_field_names()

    assert {"publisher_country", "creator_name", "contact_point_url", "qualified_relation_role", "retention_period_end"} <= set(names)
    for name in names:
        assert base.fields[name].get("multiValued") is True, name


def test_a_field_the_plugin_fills_but_schema_xml_lacks_is_reported(solr, base):
    without = solr.SolrSchema(
        fields={k: v for k, v in base.fields.items() if k != "publisher_country"}, field_types=set(base.field_types)
    )

    assert any("publisher_country" in problem for problem in solr.check(without, []))


def test_a_field_the_plugin_fills_with_a_list_but_schema_xml_declares_single_valued_is_reported(solr, base):
    single = solr.SolrSchema(
        fields={**base.fields, "publisher_country": spec("publisher_country", multiValued=False)},
        field_types=set(base.field_types),
    )

    assert any("publisher_country" in problem and "single valued" in problem for problem in solr.check(single, []))


def test_a_list_field_with_a_single_valued_solr_field_is_reported(solr, base):
    solr_base = solr.SolrSchema(fields={**base.fields, "theme": spec("theme", multiValued=False)}, field_types=base.field_types)
    problems = solr.check(solr_base, [field("theme", preset="multiple_text")])

    assert problems and "dataset_fields.theme" in problems[0]


def test_a_list_field_that_the_plugin_flattens_is_not_reported(solr, base):
    solr_base = solr.SolrSchema(fields={**base.fields, "url": spec("url")}, field_types=base.field_types)

    assert solr.check(solr_base, [field("url", preset="multiple_text")]) == []


# -- the fields that are derived ---------------------------------------------------------------------


@pytest.mark.parametrize("scheming_field, multivalued", [
    (field("a"), False),
    (field("a", preset="select"), False),
    (field("a", preset="multiple_text"), True),
    (field("a", preset="multiple_select"), True),
    (field("a", preset="dataset_series_in_series"), True),
    (field("a", validators="ignore_empty scheming_multiple_choice series_validator"), True),
    (field("a", validators="ignore_missing scheming_multiple_text"), True),
    (field("a", repeating_subfields=[field("b")]), True),
    (field("a", repeating_subfields=[field("b")], repeating_once=True), False),
])
def test_a_scheming_field_is_multi_valued_when_it_holds_a_list(solr, scheming_field, multivalued):
    assert solr.is_multivalued(scheming_field) is multivalued


def test_only_the_fields_that_schema_xml_does_not_declare_are_derived(solr):
    base = solr.SolrSchema(
        fields={"declared": spec("declared")},
        dynamic_fields={"vocab_*": spec("vocab_*"), "*": spec("*")},
        field_types={"string"},
    )
    fields = [field("declared"), field("vocab_thing"), field("own", preset="multiple_text"), field("plain")]

    assert solr.derive_fields(fields, base) == [
        {"name": "own", "type": "string", "indexed": True, "stored": False, "multiValued": True},
        {"name": "plain", "type": "string", "indexed": True, "stored": False, "multiValued": False},
    ]


@pytest.mark.parametrize("scheming_field, solr_type", [
    (field("a"), "string"),
    (field("a", preset="select", validators="ignore_missing scheming_choices"), "string"),
    (field("a", validators="ignore_missing int_validator"), "long"),
    (field("a", validators="ignore_missing boolean_validator"), "boolean"),
    (field("a", preset="datetime_flex"), "string"),  # a partial date is not a Solr date: opt in with solr: type
    (field("a", preset="fluent_markdown"), "string"),
])
def test_the_type_follows_from_the_validators(solr, scheming_field, solr_type):
    assert solr.solr_settings(scheming_field)["type"] == solr_type


def test_a_solr_key_on_the_field_overrides_what_follows_from_it(solr):
    settings = solr.solr_settings(
        field("a", preset="datetime_flex", solr={"type": "date", "index": False, "store": True, "multiple": True})
    )

    assert settings == {"name": "a", "type": "date", "indexed": False, "stored": True, "multiValued": True}


def test_a_solr_key_with_part_of_the_settings_keeps_the_rest(solr):
    settings = solr.solr_settings(field("a", validators="int_validator", solr={"store": True}))

    assert settings == {"name": "a", "type": "long", "indexed": True, "stored": True, "multiValued": False}


def test_a_solr_type_that_schema_xml_does_not_define_is_reported(solr, base):
    problems = solr.check(base, [field("zz_new", solr={"type": "no_such_type"})])

    assert problems and "no_such_type" in problems[0]


def test_a_solr_block_of_a_pack_field_reaches_the_generated_dataset_yaml_and_overrides_the_derived_field(
    generator, solr, base, tmp_path
):
    root = tmp_path / "packs"
    for kind in ("packs", "fragments"):
        (root / kind).mkdir(parents=True)
    (root / "packs" / "synthetic.yaml").write_text(
        yaml.safe_dump({"name": "synthetic", "fragments": ["frag"], "rdf_profiles": ["rdf_a"], "redefines": []})
    )
    stamp = {"field_name": "stamp", "label": "Stamp", "preset": "datetime_flex", "solr": {"type": "date", "store": True}}
    (root / "fragments" / "frag.yaml").write_text(yaml.safe_dump({"dataset_fields": [stamp]}))

    build = generator.build_schema(["synthetic"], root)
    generator.write_outputs(build, "synthetic", tmp_path / "out")
    written = yaml.safe_load((tmp_path / "out" / "dataset.yaml").read_text(encoding="utf-8"))["dataset_fields"]

    (field_in_yaml,) = [f for f in written if f["field_name"] == "stamp"]
    assert field_in_yaml["solr"] == {"type": "date", "store": True}
    assert solr.solr_settings(field_in_yaml) == {"name": "stamp", "type": "date", "indexed": True, "stored": True, "multiValued": False}
    assert solr.check(base, written) == []


def test_schema_xml_is_read_with_its_fields_dynamic_fields_and_copy_fields(solr, base):
    assert base.fields["publisher_country"]["multiValued"] is True
    assert base.fields["id"]["required"] is True
    assert base.dynamic_fields["*"]["type"] == "string"
    assert ("title", "title_ngram") in base.copy_fields
    assert {"string", "text", "date"} <= base.field_types


def test_every_attribute_of_a_schema_xml_field_is_kept_with_booleans_as_json_booleans(solr, base):
    # replace-field replaces the whole definition: indexed_ts keeps its default and omitNorms its flag
    assert base.fields["indexed_ts"]["default"] == "NOW"
    assert base.fields["indexed_ts"]["stored"] is True
    omit = [name for name, attributes in base.fields.items() if attributes.get("omitNorms") is True]
    assert omit and all(base.fields[name]["omitNorms"] is True for name in omit)
    assert all(isinstance(value, bool) for attributes in base.fields.values() for key, value in attributes.items() if key in ("multiValued", "indexed", "stored", "docValues", "required", "omitNorms"))


def solr_style(spec):
    """A field as Solr reports it: the attributes, without those that hold their default."""
    defaults = {"multiValued": False, "indexed": True, "stored": True, "docValues": False, "required": False}
    return {key: value for key, value in spec.items() if defaults.get(key, object()) != value}


@pytest.mark.parametrize("packs", PACKS, ids="+".join)
def test_a_plan_applied_to_the_core_leaves_nothing_to_plan(solr, base, generator, packs):
    fields = generator.build_schema(packs).schema["dataset_fields"]
    wanted = solr.wanted_schema(base, fields)
    # an older core that stores nothing: every field and dynamic field differs in stored only
    live = solr.SolrSchema(
        fields={name: {**solr_style(spec), "stored": False} for name, spec in base.fields.items()},
        dynamic_fields={name: {**solr_style(spec), "stored": False} for name, spec in base.dynamic_fields.items()},
        copy_fields=list(base.copy_fields),
        field_types=set(base.field_types),
    )
    commands, problems = solr.plan(wanted, live, unused=lambda name: True)
    assert problems == [] and commands

    for command, spec in commands:
        if command.endswith("copy-field"):
            live.copy_fields.append((spec["source"], spec["dest"]))
        else:
            group = live.dynamic_fields if "dynamic" in command else live.fields
            group[spec["name"]] = solr_style(spec)
    assert solr.plan(wanted, live, unused=lambda name: True) == ([], [])


def test_a_replace_sends_the_whole_definition_of_the_field(solr, base):
    wanted = solr.SolrSchema(fields={"indexed_ts": base.fields["indexed_ts"]}, field_types=set(base.field_types))
    live = solr.SolrSchema(fields={"indexed_ts": {"name": "indexed_ts", "type": "date", "stored": False}}, field_types=set(base.field_types))
    commands, _ = solr.plan(wanted, live)

    assert commands == [("replace-field", base.fields["indexed_ts"])]
    assert commands[0][1]["default"] == "NOW"


# -- the difference with a running core --------------------------------------------------------------


def live_schema(solr, **fields):
    return solr.SolrSchema(fields=fields, field_types={"string", "long"})


def test_a_missing_field_is_added(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", multiValued=True)}, field_types={"string"})
    commands, problems = solr.plan(wanted, live_schema(solr))

    assert commands == [("add-field", spec("a", multiValued=True))] and problems == []


def test_a_field_that_differs_only_in_a_stored_flag_is_replaced_at_once(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", stored=True)}, field_types={"string"})
    commands, problems = solr.plan(wanted, live_schema(solr, a={**spec("a"), "stored": False}))

    assert commands == [("replace-field", spec("a", stored=True))] and problems == []


def test_a_type_change_on_a_live_field_is_a_problem_without_the_flag(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", type="long")}, field_types={"string", "long"})
    commands, problems = solr.plan(wanted, live_schema(solr, a=spec("a")))

    assert commands == []
    assert len(problems) == 1 and "field a" in problems[0] and "type string -> long" in problems[0]
    assert "full reindex" in problems[0] and "--allow-replace" in problems[0]


def test_a_type_change_on_a_live_field_is_replaced_with_the_flag(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", type="long")}, field_types={"string", "long"})
    commands, problems = solr.plan(wanted, live_schema(solr, a=spec("a")), allow_replace=True)

    assert commands == [("replace-field", spec("a", type="long"))] and problems == []


@pytest.mark.parametrize("attribute, value", [("multiValued", True), ("indexed", False), ("docValues", True)])
def test_a_change_of_the_index_structure_needs_the_flag(solr, attribute, value):
    wanted = solr.SolrSchema(fields={"a": spec("a", **{attribute: value})}, field_types={"string"})

    assert solr.plan(wanted, live_schema(solr, a=spec("a")))[0] == []
    assert solr.plan(wanted, live_schema(solr, a=spec("a")), allow_replace=True)[0] == [
        ("replace-field", spec("a", **{attribute: value}))
    ]


def test_describe_names_the_old_and_new_value_of_each_replaced_attribute(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", type="long", stored=True)}, field_types={"string", "long"})
    live = live_schema(solr, a=spec("a", stored=False))
    commands, _ = solr.plan(wanted, live, allow_replace=True)

    text = solr.describe(commands[0], live)
    assert "type string -> long" in text and "stored false -> true" in text and "full reindex needed" in text


def test_describe_of_a_stored_only_replace_does_not_ask_for_a_reindex(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", stored=True)}, field_types={"string"})
    live = live_schema(solr, a={**spec("a"), "stored": False})
    commands, _ = solr.plan(wanted, live)

    assert solr.describe(commands[0], live) == "replace-field a (stored false -> true)"


def test_sync_without_the_flag_exits_non_zero_and_applies_nothing_for_the_type_change(solr, monkeypatch, tmp_path):
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text("dataset_fields:\n- field_name: a\n  validators: ignore_missing int_validator\n", encoding="utf-8")
    schema_xml = tmp_path / "schema.xml"
    schema_xml.write_text('<schema name="t"><fieldType name="string" class="x"/><fieldType name="long" class="x"/>'
                          '<field name="id" type="string" indexed="true" stored="true"/></schema>', encoding="utf-8")
    live = live_schema(solr, a=spec("a"), id=spec("id"))
    live.field_types = {"string", "long"}
    applied = []
    monkeypatch.setattr(solr, "wait_for_solr", lambda url, seconds: True)
    monkeypatch.setattr(solr, "read_live_schema", lambda url: live)
    monkeypatch.setattr(solr, "document_count", lambda url, query="*:*": 1)
    monkeypatch.setattr(solr, "apply_commands", lambda url, commands: applied.extend(commands))

    code = solr.main(["sync", "--dataset-schema", str(dataset), "--schema-xml", str(schema_xml), "--solr-url", "http://solr", "--wait", "0"])
    assert code == 2 and applied == []

    code = solr.main(["sync", "--dataset-schema", str(dataset), "--schema-xml", str(schema_xml), "--solr-url", "http://solr", "--wait", "0", "--allow-replace"])
    assert code == 0 and [command for command, _ in applied] == ["replace-field"]


def _run_sync(solr, monkeypatch, tmp_path, live, *extra):
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text("dataset_fields:\n- field_name: a\n  validators: ignore_missing int_validator\n", encoding="utf-8")
    schema_xml = tmp_path / "schema.xml"
    schema_xml.write_text('<schema name="t"><fieldType name="string" class="x"/><fieldType name="long" class="x"/>'
                          '<field name="id" type="string" indexed="true" stored="true"/></schema>', encoding="utf-8")
    live.field_types = {"string", "long"}
    monkeypatch.setattr(solr, "wait_for_solr", lambda url, seconds: True)
    monkeypatch.setattr(solr, "read_live_schema", lambda url: live)
    monkeypatch.setattr(solr, "document_count", lambda url, query="*:*": 1)
    monkeypatch.setattr(solr, "apply_commands", lambda url, commands: None)
    return solr.main(["sync", "--dataset-schema", str(dataset), "--schema-xml", str(schema_xml),
                      "--solr-url", "http://solr", "--wait", "0", *extra])


def test_sync_does_not_say_the_core_is_in_sync_when_a_change_was_refused(solr, monkeypatch, tmp_path, capsys):
    live = live_schema(solr, a=spec("a"), id=spec("id"))

    code = _run_sync(solr, monkeypatch, tmp_path, live)

    out = capsys.readouterr()
    assert code == 2
    assert "already has the wanted schema" not in out.out
    assert "the core is not in sync" in out.out


def test_sync_says_the_core_has_the_wanted_schema_when_there_is_nothing_to_do(solr, monkeypatch, tmp_path, capsys):
    live = live_schema(solr, a={**spec("a"), "type": "long", "indexed": True, "stored": False}, id=spec("id"))

    code = _run_sync(solr, monkeypatch, tmp_path, live)

    out = capsys.readouterr()
    assert code == 0
    assert "already has the wanted schema" in out.out
    assert "not in sync" not in out.out


def test_a_field_that_is_the_same_is_left_alone(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", multiValued=True, indexed=True)}, field_types={"string"})
    live = live_schema(solr, a={**spec("a", multiValued=True), "indexed": True, "stored": True})

    assert solr.plan(wanted, live)[0] == []


def test_the_defaults_of_solr_count_when_an_attribute_is_absent(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a")}, field_types={"string"})

    assert solr.plan(wanted, live_schema(solr, a={**spec("a"), "multiValued": False, "stored": True}))[0] == []
    assert solr.plan(wanted, live_schema(solr, a={**spec("a"), "multiValued": True}))[1] != []


def test_a_field_that_only_the_core_has_is_never_removed(solr):
    wanted = solr.SolrSchema(field_types={"string"})

    assert solr.plan(wanted, live_schema(solr, old=spec("old")))[0] == []


def test_dynamic_fields_and_copy_fields_are_synced_too(solr):
    wanted = solr.SolrSchema(
        dynamic_fields={"vocab_*": spec("vocab_*", multiValued=True)},
        copy_fields=[("title", "title_ngram"), ("name", "text")],
        field_types={"string"},
    )
    live = solr.SolrSchema(dynamic_fields={"vocab_*": spec("vocab_*")}, copy_fields=[("name", "text")], field_types={"string"})
    commands, _ = solr.plan(wanted, live, allow_replace=True)

    assert commands == [
        ("replace-dynamic-field", spec("vocab_*", multiValued=True)),
        ("add-copy-field", {"source": "title", "dest": "title_ngram"}),
    ]


def test_a_field_type_the_core_lacks_is_a_problem_not_a_command(solr):
    wanted = solr.SolrSchema(fields={"a": {"name": "a", "type": "text_ngram"}}, field_types={"text_ngram"})
    commands, problems = solr.plan(wanted, live_schema(solr))

    assert commands == [] and "text_ngram" in problems[0]


def test_a_core_made_from_schema_xml_only_lacks_the_derived_fields(solr, base, generator):
    fields = generator.build_schema(["gdi_current", "healthdcat_r8"]).schema["dataset_fields"]
    wanted = solr.wanted_schema(base, fields)
    live = solr.SolrSchema(
        fields=dict(base.fields),
        dynamic_fields=dict(base.dynamic_fields),
        copy_fields=list(base.copy_fields),
        field_types=set(base.field_types),
    )
    commands, problems = solr.plan(wanted, live, unused=lambda name: True)

    assert problems == []
    assert {command for command, _ in commands} == {"add-field"}
    assert {s["name"] for _, s in commands} == {s["name"] for s in solr.derive_fields(fields, base)}


def test_the_core_is_changed_through_the_schema_api(solr, monkeypatch):
    sent = []
    monkeypatch.setattr(solr.urllib.request, "urlopen", lambda request, timeout=None: sent.append(request) or Response())
    solr.apply_commands("http://solr:8983/solr/ckan/", [("add-field", spec("a", multiValued=True))])

    assert sent[0].full_url == "http://solr:8983/solr/ckan/schema"
    assert sent[0].data == b'{"add-field": {"name": "a", "type": "string", "multiValued": true}}'


def test_a_schema_api_error_is_raised(solr, monkeypatch):
    monkeypatch.setattr(
        solr.urllib.request, "urlopen", lambda request, timeout=None: Response(b'{"errors": [{"errorMessages": ["nope"]}]}')
    )

    with pytest.raises(solr.SolrSchemaError, match="nope"):
        solr.apply_commands("http://solr", [("add-field", spec("a"))])


# -- a failing Solr: the wait window and the Schema API ------------------------------------------------

OK = b'{"responseHeader": {"status": 0}}'


def http_error(solr, code, body=b""):
    return solr.urllib.error.HTTPError("http://solr/ckan/schema", code, "reason %d" % code, {}, io.BytesIO(body))


def scripted(solr, monkeypatch, answers):
    """A urlopen that answers each request in turn: bytes are a body, an exception is raised. Returns the requests."""
    sent = []

    def opener(request, timeout=None):
        sent.append(request)
        answer = answers[len(sent) - 1]
        if isinstance(answer, BaseException):
            raise answer
        return Response(answer)

    monkeypatch.setattr(solr.urllib.request, "urlopen", opener)
    return sent


def fake_clock(solr, monkeypatch, instants):
    """The clock of wait_for_solr: monotonic reads the given instants, sleep records the pauses."""
    slept = []
    values = iter(instants)
    monkeypatch.setattr(solr, "time", SimpleNamespace(monotonic=lambda: next(values), sleep=slept.append))
    return slept


THREE = [("add-field", spec("a")), ("add-field", spec("b")), ("add-field", spec("c"))]


def test_all_commands_go_in_one_request_in_order_with_the_repeated_key(solr, monkeypatch):
    sent = scripted(solr, monkeypatch, [OK])

    solr.apply_commands("http://solr/ckan", THREE + [("add-copy-field", {"source": "a", "dest": "text"})])

    assert len(sent) == 1 and sent[0].full_url == "http://solr/ckan/schema"
    body = sent[0].data.decode()
    assert [body.index('"name": "%s"' % name) for name in "abc"] == sorted(body.index('"name": "%s"' % name) for name in "abc")
    assert body.count('"add-field"') == 3 and body.index('"add-copy-field"') > body.index('"name": "c"')
    pairs = json.loads(body, object_pairs_hook=lambda pairs: pairs)
    assert [key for key, _ in pairs] == ["add-field", "add-field", "add-field", "add-copy-field"]


def test_a_400_is_a_conflict_that_says_none_was_applied_and_gives_the_reason_of_solr(solr, monkeypatch):
    body = b'{"responseHeader": {"status": 400}, "error": {"msg": "Field \'b\' already exists.", "code": 400}}'
    sent = scripted(solr, monkeypatch, [http_error(solr, 400, body)])

    with pytest.raises(solr.SolrConflict, match="none of the 3 commands was applied") as caught:
        solr.apply_commands("http://solr/ckan", THREE)

    assert len(sent) == 1
    assert "Field 'b' already exists." in str(caught.value) and "add-field a, add-field b, add-field c" in str(caught.value)
    assert isinstance(caught.value.__cause__.__cause__, solr.urllib.error.HTTPError)


def test_the_reason_of_solr_is_not_cut_at_300_characters(solr, monkeypatch):
    long_reason = "x" * 1500
    scripted(solr, monkeypatch, [http_error(solr, 400, json.dumps({"error": {"msg": long_reason}}).encode())])

    with pytest.raises(solr.SolrSchemaError) as caught:
        solr.apply_commands("http://solr/ckan", THREE[:1])

    assert long_reason in str(caught.value)


@pytest.mark.parametrize("answer", [500, 503])
def test_a_5xx_is_unavailable_not_a_conflict(solr, monkeypatch, answer):
    scripted(solr, monkeypatch, [http_error(solr, answer, b"reloading")])

    with pytest.raises(solr.SolrUnavailable):
        solr.apply_commands("http://solr/ckan", THREE[:1])


def test_a_connection_error_is_unavailable_and_chains_the_cause(solr, monkeypatch):
    refused = solr.urllib.error.URLError("connection refused")
    scripted(solr, monkeypatch, [refused])

    with pytest.raises(solr.SolrUnavailable, match="connection refused") as caught:
        solr.apply_commands("http://solr/ckan", THREE)

    assert caught.value.__cause__.__cause__ is refused


def test_a_non_json_200_is_a_sync_error_not_a_traceback(solr, monkeypatch):
    scripted(solr, monkeypatch, [b"<html>proxy page</html>"])

    with pytest.raises(solr.SolrSchemaError, match="not JSON") as caught:
        solr.apply_commands("http://solr/ckan", THREE[:1])

    assert "none of the 1 commands was applied" in str(caught.value)


def test_wait_for_solr_fails_fast_on_a_404_and_names_the_status(solr, monkeypatch):
    sent = scripted(solr, monkeypatch, [http_error(solr, 404)])
    slept = fake_clock(solr, monkeypatch, [0])

    with pytest.raises(solr.SolrSchemaError, match="404"):
        solr.wait_for_solr("http://solr/wrong", 60)

    assert len(sent) == 1 and slept == []


@pytest.mark.parametrize("code", [401, 403])
def test_wait_for_solr_does_not_retry_a_refused_request(solr, monkeypatch, code):
    sent = scripted(solr, monkeypatch, [http_error(solr, code)] * 3)
    fake_clock(solr, monkeypatch, [0])

    with pytest.raises(solr.SolrSchemaError, match=str(code)):
        solr.wait_for_solr("http://solr/ckan", 60)

    assert len(sent) == 1


def test_wait_for_solr_retries_a_5xx_and_connection_errors_until_the_core_answers(solr, monkeypatch):
    sent = scripted(solr, monkeypatch, [http_error(solr, 500), solr.urllib.error.URLError("refused"), OK])
    slept = fake_clock(solr, monkeypatch, [0, 1, 2])

    assert solr.wait_for_solr("http://solr/ckan", 60) is None
    assert len(sent) == 3 and len(slept) == 2


def test_wait_for_solr_reports_the_last_error_when_the_window_closes(solr, monkeypatch):
    scripted(solr, monkeypatch, [http_error(solr, 500)])
    fake_clock(solr, monkeypatch, [0, 0])

    with pytest.raises(solr.SolrSchemaError, match="does not answer.*500"):
        solr.wait_for_solr("http://solr/ckan", 0)


def test_a_takeover_is_described_with_the_dynamic_field_and_what_changes(solr):
    live = solr.SolrSchema(
        dynamic_fields={"*": {"name": "*", "type": "string", "indexed": True, "stored": False}},
        field_types={"string", "boolean"},
    )
    changing = ("add-field", {"name": "t", "type": "boolean", "indexed": True, "stored": False})
    same = ("add-field", {"name": "s", "type": "string", "indexed": True, "stored": False})

    assert solr.describe(changing, live) == (
        "add-field t (takes over from the dynamic field *: type string -> boolean; full reindex needed)"
    )
    assert solr.describe(same, live) == "add-field s (takes over from the dynamic field *)"


def test_a_field_that_the_catch_all_indexes_is_refused_when_documents_hold_it_and_added_when_none_does(solr):
    live = solr.SolrSchema(
        dynamic_fields={"*": {"name": "*", "type": "string", "indexed": True, "stored": False}},
        field_types={"string", "boolean"},
    )
    wanted = solr.SolrSchema(fields={"t": spec("t", type="boolean")}, field_types={"string", "boolean"})
    wanted.fields["t"]["type"] = "boolean"

    refused, problems = solr.plan(wanted, live, unused=lambda name: False)
    added, none = solr.plan(wanted, live, unused=lambda name: True)

    assert refused == [] and len(problems) == 1 and problems[0].severity == solr.EXIT_REFUSED
    assert [command for command, _ in added] == ["add-field"] and none == []
    assert solr.plan(wanted, live, allow_replace=True)[0] == added


def test_a_longer_dynamic_field_serves_a_name_before_the_catch_all(solr):
    patterns = {"*": spec("*"), "vocab_*": spec("vocab_*"), "*_ts": spec("*_ts")}

    assert solr.serving_dynamic_field("vocab_theme", patterns) == "vocab_*"
    assert solr.serving_dynamic_field("indexed_ts", patterns) == "*_ts"
    assert solr.serving_dynamic_field("anything", patterns) == "*"
    assert solr.serving_dynamic_field("anything", {"vocab_*": spec("vocab_*")}) is None


def test_a_single_valued_field_that_must_hold_a_list_is_a_problem_that_breaks_indexing(solr):
    wanted = solr.SolrSchema(fields={"a": spec("a", multiValued=True)}, field_types={"string"})
    live = live_schema(solr, a=spec("a"))

    problems = solr.plan(wanted, live)[1]

    assert len(problems) == 1 and problems[0].severity == solr.EXIT_BREAKS


def test_a_missing_field_type_is_a_problem_that_breaks_indexing(solr):
    wanted = solr.SolrSchema(fields={"a": {"name": "a", "type": "text_ngram"}}, field_types={"text_ngram"})

    assert solr.plan(wanted, live_schema(solr))[1][0].severity == solr.EXIT_BREAKS


def test_a_field_that_stops_being_indexed_is_added_over_the_catch_all_without_a_reindex(solr):
    """status of a harvest source: declared not indexed so that a long value stays out of the index. Solr takes that
    on a core that holds the field, without a reload."""
    live = solr.SolrSchema(
        dynamic_fields={"*": {"name": "*", "type": "string", "indexed": True, "stored": False}},
        field_types={"string"},
    )
    wanted = solr.SolrSchema(fields={"status": spec("status", indexed=False, stored=False)}, field_types={"string"})

    commands, problems = solr.plan(wanted, live, unused=lambda name: False)

    assert problems == [] and [command for command, _ in commands] == ["add-field"]
    assert not solr._reindex_needed(commands[0], live)
    assert "full reindex" not in solr.describe(commands[0], live)
