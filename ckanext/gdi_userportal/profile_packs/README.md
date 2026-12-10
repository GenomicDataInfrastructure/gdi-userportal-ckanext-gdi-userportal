<!--
SPDX-FileCopyrightText: 2026 Stichting Health-RI

SPDX-License-Identifier: Apache-2.0
-->

# Metadata profile packs

One CKAN deployment can load several metadata profiles ("packs"), chosen at container start
(ADR 0001) with `GDI_METADATA_PROFILES`, `GDI_METADATA_MAIN_PROFILE` and `GDI_METADATA_FORM_LANGUAGES`;
the variables and examples are in `docs/metadata-profiles.md` of `gdi-userportal-ckan-docker`. The
generator merges the schema fragments of the enabled packs into one scheming `dataset` schema, because
ckanext-scheming cannot compose schemas at runtime. Unknown packs, duplicate names, a main profile that is not enabled, and undeclared conflicts stop
the container from starting.

## Packs

| Pack | Metadata model | RDF profile chain |
|---|---|---|
| `gdi_current` | The portal's original model | `fairdatapoint_dcat_ap euro_dcat_ap_nl` |
| `healthdcat_r8` | HealthDCAT-AP Release 8 | `euro_health_dcat_ap_r8` |

`healthdcat_r8` shares the neutral fields of `gdi_current` and adds `alternative_title`,
`related_resource`, `source`, `has_structured_data`, `variables`, `custodian` and
`hdab_coordinator`. `dataset_status` and `trusted_data_holder` stay `gdi_current` only: R8 has
no such property. `related_resource` and `source` reuse the key of the free extras that exist
today, so saved values become field values in place.

The R8 pack holds the properties of the R8 model and nothing else; what only `gdi_current` has
stays in `gdi_current`. That is the HealthDCAT-AP publisher note and type (on the dataset and on the
agents), the license of the dataset, the retention period of a distribution, the identifier and
country of an agent, and the extra subfields of the activity and of a data service. R8 types an
agent with `dct:type` (the `type` subfield) and writes the description of a publisher as
`dct:description`; that subfield keeps the key `publisher_note`, because field names are the same in
every profile, and is labelled "Description" in R8. In R8 the email and the contact page of a health
agent belong to its contact point, so the subfield `url` is labelled "Contact page".

The one shared field with more than R8 needs is the contact point of a dataset. R8's `vcard:Kind` shape caps
`vcard:hasEmail` and `vcard:hasURL` at one each, but is not closed and says nothing against a name or an identifier. A
narrower R8 field would only drop what a source sends, so the R8 pack uses the same `contact` field as `gdi_current`
(the fragment `dcat_ap_a`): name, translated name, identifier, e-mail and every contact page. A source that gives a
contact point several contact pages can therefore export a `vcard:Kind` that R8's SHACL shapes reject. The contact of a
dataset series and of a data service keep the narrow R8 shape.

### Supported modes

Both packs share **one** `dataset` type and one generated schema, so a field that both define has one shape, the one
of the pack listed first. That gives three modes that work:

| Mode | `GDI_METADATA_PROFILES` | What you get |
|---|---|---|
| gdi_current only | `gdi_current` (also when unset) | The portal's model, unchanged. |
| R8 only | `healthdcat_r8` | The R8 model for every dataset. Only for a deployment without `gdi_current` data: a stored `gdi_current` dataset does not validate against the R8 shapes. |
| gdi_current first, R8 added | `gdi_current healthdcat_r8` | Existing datasets keep their shapes. R8 contributes the 9 fields only it defines (`alternative_title`, `checksum` and `has_policy` of a distribution, `custodian`, `has_structured_data`, `hdab_coordinator`, `related_resource`, `source`, `variables`). |

In the third mode an R8 source is stored in the **`gdi_current` shape** for the 15 fields both packs define differently
(on the dataset `creator`, `publisher`, `hdab`, `in_series`, `spatial_coverage`, `qualified_attribution`,
`qualified_relation`, `was_generated_by`, `url` and `dcat_type`; on a distribution `access_services`, `access_url`,
`download_url`, `availability` and `rights`). A value that has no place in that shape is dropped on import, with a
warning where the harvester knows it. So "both" does **not** give an R8 source its full R8 model, and changing the
order of the list changes how every source is stored: after `healthdcat_r8 gdi_current` the `gdi_current` sources lose
the subfields R8 does not have, so do not reorder a deployment that holds data.

What else follows the main profile, not the profile of the source: the export (`/dataset/<id>.ttl`, `catalog.ttl`,
the DCAT endpoints) and the series schema. A deployment that needs the full R8 model for some datasets and the
`gdi_current` model for others needs separate dataset types; that is not built.

**The order matters for the fields R8 defines differently.** R8 defines `spatial_coverage`, `publisher`,
`creator`, `qualified_attribution`, `was_generated_by`, `hdab`, `qualified_relation` and the resource field
`access_services` differently: a location that is an IRI with a geometry, a
bounding box and a centroid (no label), plain agents with a name and a type (the health agents of a
dataset add the `cv:ContactPoint`, whose email, contact page and telephone are lists because R8 allows
`0..n` of each, with the opening hours; the publisher a description), an activity with a label and a
type, a relationship with one or more relations and roles, and the properties of `dcat:DataService` only. It also calls `spatial_coverage` "Geographical coverage" and
`spatial_resolution_in_meters` "Spatial resolution" (the IRI keeps the unit), and has at most one
retention period. A distribution carries the names R8 gives its properties: title, compression format,
packaging format, byte size, licence and linked schemas (the labels differ from `gdi_current`, so
these resource fields are redefined too). Its checksum is an entity, as in R8 (`checksum` with an
`algorithm`, one of the SPDX members, and a lower case hexadecimal `checksum_value`, checked by the
validator `gdi_hex_binary`), where `gdi_current` has the two plain fields `hash` and `hash_algorithm`;
each pack has its own fragment for it (`r8_checksum`, `gdi_resource_checksum`). The availability is one
concept of the EU planned-availability vocabulary (a choice), where `gdi_current` takes free text. The pack declares them with `redefines`, so
with both packs enabled the pack listed first decides. With `gdi_current` first they keep their
`gdi_current` subfields, and a parsed value for a subfield that is missing is dropped (a value for a
subfield that holds one value keeps the first, with a warning), so the dataset stays valid. List
`healthdcat_r8` first to get the R8 versions. The main profile is set apart from the order, so this
does not change which mapping an export uses by default.

R8 fields that allow several values where `gdi_current` holds one and that are lists in the R8 pack:
the relations and roles of `qualified_relation`, the roles of `qualified_attribution`, the landing
page (`url`) and the type (`dcat_type`) of a dataset, and the access URL (`access_url`) and download
URL (`download_url`) of a distribution. The rights of a distribution are a list of statements, each
with an optional IRI and a label per language (`rights` with the subfields `uri` and
`label_translated`; the pack removes the `fluent_markdown` preset of `gdi_current` with a `null` in
its `overrides`). The title, description and endpoint description of a data service
(`access_services`) hold a text per language in the R8 pack (`fluent_text`; the subfield values are
language maps). Consumers that read one value of each (the Discovery Service) have to handle lists
before an R8-first deployment serves them; see "Known limits" in `docs/metadata-profiles.md` of
`gdi-userportal-ckan-docker`. Solr keeps one value in `url` and `dcat_type` (changing
`multiValued` needs a reindex): `before_dataset_index` puts the first value there, and every type in
`vocab_dcat_type`. The identifier stays single-valued: the R8 profile keeps the first value and logs a
warning when it drops others (ADR 0001, Q3).

The R8 variants of the agent snippets and of `access_services` are copies. The tests in
`test_healthdcat_r8_pack.py` check that each equals the `gdi_current` one plus what R8 adds and
minus what it leaves out.

## Layout

```
profile_packs/
  generator.py             stdlib + PyYAML only; runs before prerun.py, and on the host in tests
  packs/<name>.yaml        manifest
  fragments/<name>.yaml    partial schema
  snippets/<name>.yaml     YAML reused by several fragments
```

**Pack manifest**

```yaml
name: gdi_current          # must equal the file name
fragments: [core, ...]     # the schema; order matters (see below)
rdf_profiles: [a, b]       # ckan.rdf.profiles entry points, in order
redefines: []              # "<section>.<field_name>" this pack defines differently from another pack
conformance: conformance/<name>.json   # optional: mandatory properties per access layer (generated)
keep_extras: []            # optional: dataset fields that stay when this pack is retired (see Pruning)
series_schema: pkg:path/to/series.yaml   # optional: the static scheming schema of the dataset series
overrides:                 # optional: keys that replace those of a field this pack defines, for this pack only
  dataset_fields.retention_period: {repeating_once: true}
field_order: fragments     # optional: fragments (the default) or alphabetical, see below
```

`overrides` is for a label or a cardinality that differs, so that a shared fragment does not need a
copy; a key set to `null` is removed from the field (a preset that the pack replaces by subfields of its
own). The overridden field still needs a `redefines` entry when another pack defines it too.

`field_order: alphabetical` orders the `dataset_fields` and the `resource_fields` of the generated
schema by label (a label per language is read in English, ignoring case), with the title and the
description first (`title_translated`, `notes_translated` and `name_translated`,
`description_translated`). It is the order of the edit form and of the display of a dataset and of a
distribution. Without it the order is that of the fragments. With several packs enabled the pack listed
first decides. Both `healthdcat_r8` and `gdi_current` are alphabetical; the static series schemas,
`dataset_series_r8.yaml` and `dataset_series_multilingual.yaml`, are kept in the same order by hand (a
test checks them). The subfields of a field keep their own order, which follows the model, except those of
a data service (`access_services`): they are in the same alphabetical order, title and description first,
kept by hand in `r8_access_services.yaml` and `health_access_services.yaml` and checked by a test.
`scheming/schemas/dataset_multilingual.yaml` keeps the original field order; the acceptance test compares
it with `gdi_current` field by field, by name.

**Dataset series.** A series is not generated from fragments: each pack that has a model for it
ships a static schema and names it with `series_schema`. With several packs enabled the one listed
first decides, as for the redefined fields (a pack without one is skipped). `gdi_current` keeps
`dataset_series_multilingual.yaml`, `healthdcat_r8` has `dataset_series_r8.yaml` with the
properties of `dcat:DatasetSeries` only: no ordering of the members (`series_order_*`, which only
drive the previous and next links of the series extension), no legacy publisher fields and one
contact page. The prune command does not look at series fields.

**Display keys.** Scheming passes keys it does not know through, and the display templates of this
extension use some on a subfield: `display_group` shows the subfields with the same value together
under that heading (the contact point of an agent: the email and URL in `gdi_current`, more in R8); `display_replaces: <subfield>` makes the
subfield take the row of that other one when it has a value, under its `display_label` (one or more
names per language replace the single name). A field with `repeating_once` is shown without a number,
and nested lists (variables, tables, columns) are indented.

**Hiding.** Datasets that follow a metadata profile that is not enabled are hidden (`profile_visibility.py`);
see "Datasets of a profile that is not enabled" in `docs/metadata-profiles.md` of `gdi-userportal-ckan-docker`.
The profile of a dataset is the one the harvester recorded on it at import, the extra `metadata_profile`
(ckanext-dcat writes it for every dataset and series it harvests, from the `metadata_profile` of the source, else the
main profile). A dataset without that extra, because it was harvested before it existed, follows the profile its
source names *now*, so giving such a source a profile moves its datasets to that profile; a dataset that records one
keeps it until the source is harvested again. A dataset no harvest source created, and one that follows the main
profile, is never hidden. The hide covers the search (and so every count), `package_list`, `package_autocomplete`,
`package_show`, `resource_show` and the resource views. It is a **display filter, not access control**: a call that
skips authorisation (code, the indexer) sees everything, and so does a **sysadmin**, in the search and on the page.
With `limit`, a page of `package_list` holds fewer names than the limit when some of its datasets are hidden.

**Empty properties.** A dataset page and a distribution page list what has a value. With the option
`ckanext.gdi_userportal.show_empty_properties = true` (the environment variable
`CKANEXT__GDI_USERPORTAL__SHOW_EMPTY_PROPERTIES=true`) they list every property the schema defines, with
a dash for those without a value, to see what the schema, the edit form and a harvest can hold. It is
off by default. The generated schema holds the fields of every enabled profile, so a dataset gets a dash
only for the fields of the profile of its harvest source (`conformance_service.empty_property_scope`, from
the fields each pack defines); a dataset no source says anything about gets all of them, and a field with a
value is always shown.

**Language fallback.** The edit form stores an empty value for a form language left blank
(`{"en": "Title", "nl": ""}`), and scheming and CKAN only fall back to another language when the key
is missing. `after_dataset_show` (`languages.py`) therefore drops the empty languages of the fluent
fields of a dataset, its resources and their nested subfields from what `package_show` returns, so a
page in Dutch shows the English title, description, keywords, population coverage and version notes
when there is no Dutch one. The stored value is unchanged, the edit form still offers every language,
and an empty core field (`title`, `notes`) takes the first language that has a value.

**Fragment**: header keys (`scheming_version`, `form_languages`, ...), `dataset_fields` and
`resource_fields`. Reuse a block with `!snippet <name>`; YAML anchors cannot span files.

## Merging

- Field order is the first occurrence along the enabled packs and their fragments, because it is the
  form order. A fragment is therefore a *contiguous* slice of the form, not a topic: a field that
  belongs to another profile and sits between two shared fields lives in a fragment of its own.
- A field defined identically by several packs is merged.
- A field defined differently needs a `redefines` entry in one of the packs defining it. The earlier
  pack in `GDI_METADATA_PROFILES` wins, and the resolution is logged and written to `provenance.json`.
- A field defined differently and not declared fails the build, naming the field, the packs and the
  keys that differ.
- `provenance.json` records which enabled packs define each field.

## Conformance

`conformance.py` (standard library only) says which enabled packs a dataset satisfies at its
access layer (`evaluate`), and which a distribution or a dataset series satisfies (`evaluate_class`, no
layer). `conformance_service.py` (one level up) wraps both for the API action
`gdi_metadata_profile_conformance`, the sysadmin report action `gdi_metadata_profile_conformance_report`
and the `profiles conformance` command, and for the page helpers `h.gdi_profile_conformance` (dataset and
series pages, `package/read.html`, and the lists, `snippets/package_item.html`) and
`h.gdi_resource_conformance` (the distribution list, `package/snippets/resource_item.html`, and the
distribution page). The harvest-log warning of ckanext-fairdatapoint calls the action. Everything is computed
on demand; nothing is stored and the Solr schema and the index are not involved. A pack with no
`conformance` file has no mandatory properties.

A record is checked against the profile it comes from: the `metadata_profile` of its harvest source, the
main profile when the source names none, every enabled profile when no source created it
(`applicable_profiles`; the source lookup is `profile_visibility.source_profiles`). A sample
(`adms:sample`) and an analytics distribution (`healthdcatap:analytics`) are stored as resources and are
distributions: they are checked like any other and labelled by `resource_kind`.

The report (`gdi_metadata_profile_conformance_report`, sysadmins only) scans the whole search in pages of
500 without facets, so it is a heavy call. The action lists at most `max_items` items per profile and
class (default 1000); a section that lost some is marked `truncated`, and so is the report, while the
counts stay the totals. `profiles conformance` lists every item and calls the same code without the cap.
A record that no selected profile applies to is counted under `skipped`, not as checked. When a
conformance cannot be computed (a broken pack or configuration, a failing lookup) the page shows
"Conformance unavailable" and every failure is logged at WARNING with the id of the record and the traceback; it
is not hidden. The tests set `conformance_service.STRICT`, which raises the failure again, so a bug fails a test.

The file of `healthdcat_r8` is **generated** from R8's cardinality rules, never edited by hand:

```
conformance/healthdcat_r8_fields.yaml     R8 property label -> the CKAN fields that carry it (hand-written),
                                          and `classes`: what the SHACL shapes make mandatory on a
                                          distribution (access URL, applicable legislation) and a dataset
                                          series (applicable legislation, description, title)
conformance/healthdcat_r8.json            generated: the properties that are Mandatory per layer, and `classes`
```

R8's cardinality rules cover the dataset only. The distribution and series rules are the properties with a
minimum cardinality of 1 in the class tables of the R8 specification, which two layers of SHACL shapes give
together: R8's own `:Distribution_Shape` and `:DatasetSeries_Shape` require only the applicable legislation, and
the DCAT-AP 3.0.0 shapes that R8 extends require the access URL of a distribution and the title and description of
a series. They are identical in the public, restricted and non-public shapes, so they have no layer. The build
copies them as they are. The DCAT-AP shapes also warn about a series that no dataset refers to; that is only
recommended, so it is not a rule.

```
python3 profile_packs/conformance_build.py --rules path/to/healthdcat-cardinality-rules.json [--check]
```

The build fails when a mandatory property has no fields in the mapping, a mapped property is not
mandatory in any layer, or a rule contradicts itself. `--check` exits 1 when the committed file is
out of date; the host test `test_the_committed_file_is_what_the_real_rules_produce` does the same
when `HEALTHDCAT_RULES_JSON` points at the rules file. The generated file records the SHA-256 of
the rules it came from.

## Pruning

`generator.retired_fields(enabled)` lists the fields that only packs outside `enabled` define. The
command `ckan gdi-userportal profiles prune` (a dry run unless `--delete`) uses it to find the
extras to remove; see `prune.py`. A field a pack lists under `keep_extras` is never retired: use it
for a field whose key the shared RDF code also keeps as a free extra in every profile
(`related_resource` and `source` in `healthdcat_r8`).

`--delete` leaves two things alone. A dataset that follows a retired profile (the one recorded on it, else its
source's) is **hidden, not retired** (see "Hiding"): enabling the profile again brings it back, so its extras are only
reported ("Kept, not pruned"), whatever `GDI_METADATA_PROFILES` says at that moment. And what it deletes it records: `metadata_modified` of
the dataset is set, because the extras are part of the API output and a consumer that syncs on the modification time
must notice. The search index is rebuilt for those datasets. What the command covers that a reharvest does not: a
reharvest under an enabled profile also drops these extras (`package_update` replaces the whole set), but only for a
dataset it updates (ckanext-harvest skips one whose `metadata_modified` is not newer), and not for a dataset made by
hand, a deleted dataset or one of a source that no longer exists.

## Solr schema

`solr/schema.xml` is written by hand: field types, CKAN's own fields and the fields the plugin builds
while indexing (agents, contact point, `vocab_*`). The dataset fields of the enabled profiles are not
in it. Solr gives a field it does not know the catch-all `*` (not stored, **single valued**), so a
profile field with several values fails the import ("multiple values encountered for non
multiValued field"). `solr_schema.py` closes that:

- `derive_fields` makes a Solr field of every dataset field that `schema.xml` does not declare (and no
  dynamic field other than `*` covers). Its type follows from the validators of the scheming field
  (`int_validator` is a `long`, `boolean_validator` a `boolean`, anything else a `string`: a partial
  date such as `2020` is not a Solr date, and a language map is stored as JSON text). It is multi valued
  when the scheming field is a list (repeating subfields, `multiple_text`/`multiple_select`/
  `multiple_checkbox`, `scheming_multiple_choice`/`scheming_multiple_text`, `dataset_series_in_series`,
  `series_validator`), indexed and not stored. A `solr` key on the field overrides each of these:

  ```yaml
  - field_name: issued
    solr: {type: date, index: true, store: false, multiple: false}   # every key is optional
  ```

  *Indexed* means Solr can search, filter, facet and sort on the field. *Stored* means Solr can return
  the original value in a query; CKAN does not need that, it serves a dataset from the JSON in
  `validated_data_dict`. `type` must be a field type of `schema.xml`; `check` reports one that is not.
- `check` (the drift test, `tests/profile_packs/test_solr_schema.py`, for every pack and pack pair)
  fails when a list field would land in a single valued Solr field, and when a Solr field the plugin
  fills while indexing (`flattened_field_names`: the agents, the contact point, `qualified_relation`,
  `quality_annotation`, `retention_period`; the plugin reads the same constants) is not declared
  `multiValued` in `schema.xml`. `url` and `dcat_type` are exempt:
  the plugin flattens them to one value before indexing (`SINGLE_VALUED_SOLR_FIELDS`). Fix a failure by
  making the field `multiValued` in `schema.xml`, or by flattening it in `before_dataset_index`.
- `sync` runs from the start scripts after the generator: it compares `schema.xml` plus the derived
  fields with the running core and applies the difference through the Solr Schema API (`add-field`,
  `replace-field`, dynamic and copy fields). It never deletes a field and never stops CKAN when Solr
  does not answer. A core is created once from the Solr image and lives in a volume, so a changed
  `schema.xml` or a new profile would never reach an existing core without it.

```
python3 -m ckanext.gdi_userportal.profile_packs.solr_schema sync --dataset-schema /srv/app/generated/dataset.yaml [--dry-run]
```

**One request, and again when another replica got in first.** `sync` reads the core, plans, and sends every
command in one Schema API request. Solr applies a request all or none and reloads the core once, so a failure
leaves the core as it was. Solr answers 400 when another replica added the same field first, and does not answer
(or answers 5xx) while it reloads: `sync` then reads and plans again, up to 8 times, with a short random pause.
A request that Solr refuses with nothing changed in between is not tried again. Replicas that start together, one
after another (a rolling update) or restart therefore converge on the same schema without deleting anything, and a
run on a core that is already right sends nothing. `--dry-run` shows the plan of one read and sends nothing.

**What needs a reindex.** A change of `type`, `multiValued`, `indexed` or `docValues` on a field changes how its
values are indexed, and Lucene rejects updates to the field until the index is cleared and the core reloaded. That
also holds for a field the core has no definition of yet but indexes through a dynamic field now, mostly the
catch-all `*` (a boolean `trusted_data_holder` over the string `*`; a field that only stops being indexed, as `status`, is no such change). `sync` applies such a change only when no
document in the core holds a value of the field (a core without documents, a field that was never indexed); it
asks Solr once per such field, and reloads the core after the request. Otherwise it does not apply it: it prints the
old and new value, names the field as a problem and exits 2, and applies the other changes. `--allow-replace`
applies it and prints the sequence to run; other changes (`stored`, a default, `omitNorms`) are replaced at once.
Every replace sends the whole definition of the field from `schema.xml`, so nothing is reset.

```
ckan search-index clear                      # search is empty from here until the rebuild ends
python3 -m ckanext.gdi_userportal.profile_packs.solr_schema reload --solr-url "$CKAN_SOLR_URL"
ckan search-index rebuild
```

`reload` is the CoreAdmin `RELOAD` of the core the URL names, so no hand-written `curl` is needed. The clear is only
needed for a change that needed a reindex; the rebuild alone brings datasets indexed before a change that did not.

**Exit codes of `sync`**, for a start script:

| Code | Meaning | A start script should |
|---|---|---|
| 0 | The core has the wanted schema | go on |
| 1 | The core could not be read or changed: Solr does not answer, refuses the request after the retries, a URL with a user name or password | warn and go on |
| 2 | A change that needs `--allow-replace` and a reindex was refused; indexing works as it is | warn and go on |
| 3 | Indexing breaks until it is fixed: a field that has to hold a list is single valued in the core, or the core lacks a field type | stop |

The last line of a run is `solr-schema: summary: added=N replaced=N refused=N exit=N`, to find in the container logs.
A field type that the core lacks is reported, not added: recreate the core from the Solr image. Fields the plugin
builds itself while indexing stay hand-declared in `schema.xml`, and the check above keeps them in line with the plugin.

**Replicas.** What is safe at every start: `sync` without flags (additive, one request, retried). What an operator
runs once: a replace (`--allow-replace`, then the sequence above). A change of the profile set is a recreate of the
deployment, not a rolling update: replicas on different profile sets add each other's fields but never remove them.

## Running it

```
python3 -m ckanext.gdi_userportal.profile_packs.generator --output-dir /srv/app/generated
```

It writes `dataset.yaml` and `provenance.json` there and prints the CKAN config options to apply.
The start scripts feed those to `ckan config-tool`.

Tests need only PyYAML, SQLAlchemy and pytest, and run on the host:

```
uv run --no-project --with pyyaml --with sqlalchemy --with pytest python -I -m pytest ckanext/gdi_userportal/tests/profile_packs
```
