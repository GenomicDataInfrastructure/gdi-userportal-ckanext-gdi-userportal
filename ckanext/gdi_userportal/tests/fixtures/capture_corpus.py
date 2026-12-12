# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

# Read-only capture for the characterization tests: for every dataset, what the gdi_userportal plugin
# receives and returns in before_dataset_index, plus what its two side lookups answered, and what
# package_show gives with the term translations the translation layer would use.
# Nothing is written: the Solr connection is replaced by a fake, no commit, no DB write.
#
# Run it in the CKAN container (it reads the database, it is not a test):
#
#     docker exec -i <ckan container> python3 - < capture_corpus.py > corpus.json
#
# index_and_api_corpus.json is a selection of that output without the data_dict and validated_data_dict
# blobs, passed through scrub_personal_data() before it is written.
import copy
import json
import re
import sys

from ckan import model
from ckan.cli import load_config
from ckan.config.middleware import make_app
from ckan.plugins import toolkit

ALLOWED_EMAIL_DOMAINS = ("example.org", "example.com")
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
NAME_KEY = re.compile(r"name|author|maintainer", re.IGNORECASE)
# A CKAN name (the slug of a package or an organisation), which is not a person's name.
SLUG = re.compile(r"[a-z0-9_-]+")


def _is_real(address):
    return not address.lower().endswith(tuple("@" + domain for domain in ALLOWED_EMAIL_DOMAINS))


def _decoded(text):
    """The value a string holds as JSON (CKAN stores some agent fields as JSON text), or None."""
    if text[:1] not in ("{", "["):
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _walk(value):
    """Every dict and every string of the structure, at any depth, including inside JSON-encoded strings."""
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from _walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from _walk(item)
    elif isinstance(value, str):
        decoded = _decoded(value)
        if decoded is None:
            yield value
        else:
            yield from _walk(decoded)


def _replace(value, pattern, mapping):
    if isinstance(value, dict):
        return {key: _replace(item, pattern, mapping) for key, item in value.items()}
    if isinstance(value, list):
        return [_replace(item, pattern, mapping) for item in value]
    if isinstance(value, str):
        decoded = _decoded(value)
        if decoded is not None:
            return json.dumps(_replace(decoded, pattern, mapping), ensure_ascii=False)
        return pattern.sub(lambda match: mapping[match.group(0).lower()], value)
    return value


def scrub_personal_data(data):
    """Replace every real e-mail address and the name of the agent it belongs to, anywhere in the capture.

    An e-mail is real when its domain is not example.org or example.com. The names are the values of the name,
    author or maintainer keys of the dict that holds such an address (an agent, a contact, the author of a dataset),
    and every string that repeats one of them (the agent-name lists CKAN builds) is replaced too. Replacements are
    numbered by sorted value, so a capture scrubs the same way every time. The result is checked: no real address is
    left in the text it would write.
    """
    addresses, names = set(), set()
    for node in _walk(data):
        if isinstance(node, str):
            addresses.update(a for a in EMAIL.findall(node) if _is_real(a))
            continue
        # A CKAN package has a state and a name that is its slug: only the agents and contacts are named here.
        if "state" in node:
            continue
        values = [x for v in node.values() for x in (v if isinstance(v, list) else [v]) if isinstance(x, str)]
        owned = {a for v in values for a in EMAIL.findall(v) if _is_real(a)}
        if owned:
            addresses.update(owned)
            names.update(
                v
                for k, v in node.items()
                if isinstance(v, str) and NAME_KEY.search(k) and v and "@" not in v and not SLUG.fullmatch(v)
            )
    mapping = {a.lower(): f"person{number}@example.org" for number, a in enumerate(sorted(addresses), 1)}
    mapping.update({n.lower(): f"Example person {number}" for number, n in enumerate(sorted(names), 1)})
    if not mapping:
        return data
    pattern = re.compile("|".join(re.escape(k) for k in sorted(mapping, key=len, reverse=True)), re.IGNORECASE)
    scrubbed = _replace(data, pattern, mapping)
    leftover = [a for node in _walk(scrubbed) if isinstance(node, str) for a in EMAIL.findall(node) if _is_real(a)]
    if leftover:
        raise RuntimeError("a real e-mail address survived the scrubbing")
    return scrubbed


app = make_app(load_config("/srv/app/ckan.ini"))

flask_app = getattr(app, "_wsgi_app", app)
while not hasattr(flask_app, "test_request_context"):
    flask_app = flask_app.app

with flask_app.test_request_context():
    import ckan.lib.search.index as search_index
    from ckanext.gdi_userportal import plugin as gdi_plugin
    from ckanext.gdi_userportal.logic.action import translation_utils as tu

    sent = []

    class FakeConnection:
        def add(self, docs=None, commit=False):
            sent.append(copy.deepcopy(docs))

        def commit(self, *args, **kwargs):
            pass

    search_index.make_connection = lambda *a, **k: FakeConnection()

    series_lookups = {}
    real_get_action = toolkit.get_action

    class RecordingToolkit:
        """The toolkit as the plugin sees it, recording what its package_show lookups (series) answer."""

        def __getattr__(self, attr):
            return getattr(toolkit, attr)

        def get_action(self, name):
            action = real_get_action(name)
            if name != "package_show":
                return action

            def wrapper(context, data_dict):
                result = action(context, data_dict)
                series_lookups[data_dict["id"]] = {"name": result.get("name"), "title": result.get("title")}
                return result

            return wrapper

    gdi_plugin.toolkit = RecordingToolkit()

    translations = {}
    real_all = gdi_plugin.get_all_translations

    def recording_all(terms):
        result = real_all(terms)
        translations.update(result)
        return result

    gdi_plugin.get_all_translations = recording_all

    captured = []
    real_hook = gdi_plugin.GdiUserPortalPlugin.before_dataset_index

    def hook(self, data_dict):
        entry = {"input": copy.deepcopy(data_dict)}
        out = real_hook(self, data_dict)
        entry["output"] = copy.deepcopy(out)
        captured.append(entry)
        return out

    gdi_plugin.GdiUserPortalPlugin.before_dataset_index = hook

    rows = (
        model.Session.query(model.Package.id, model.Package.name, model.Package.type)
        .filter(model.Package.state == "active")
        .filter(model.Package.type.in_(["dataset", "dataset_series"]))
        .order_by(model.Package.name)
        .all()
    )
    corpus = []
    index = search_index.PackageSearchIndex()
    for pkg_id, name, pkg_type in rows:
        captured.clear()
        sent.clear()
        context = {"model": model, "session": model.Session, "ignore_auth": True, "validate": False, "use_cache": False}
        pkg_dict = real_get_action("package_show")(context, {"id": pkg_id})
        index.index_package(copy.deepcopy(pkg_dict), defer_commit=True)
        if not captured:
            continue
        api = real_get_action("package_show")({"ignore_auth": True}, {"id": pkg_id})
        terms = tu.collect_values_to_translate(copy.deepcopy(api))
        term_table = {lang: tu.get_translations(terms, lang=lang) for lang in ("en", "nl")}
        shown = {lang: tu.replace_package(copy.deepcopy(api), term_table[lang], lang=lang) for lang in ("en", "nl")}
        corpus.append(
            {
                "name": name,
                "type": pkg_type,
                "index_input": captured[-1]["input"],
                "index_output": captured[-1]["output"],
                "solr_doc": sent[-1][0] if sent else None,
                "api_package": api,
                "terms": sorted(map(str, terms)),
                "term_translations": term_table,
                "api_output": shown,
            }
        )

    json.dump(
        {"series": series_lookups, "term_translations_for_index": translations, "datasets": corpus},
        sys.stdout,
        indent=1,
        sort_keys=True,
        default=str,
    )
