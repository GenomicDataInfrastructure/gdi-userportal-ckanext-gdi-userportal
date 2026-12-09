# SPDX-FileCopyrightText: 2026 Stichting Health-RI
#
# SPDX-License-Identifier: Apache-2.0

"""The display snippet of a list of URLs makes a link of an http(s) URL and shows anything else as text."""

from pathlib import Path
from types import SimpleNamespace

import jinja2
import pytest

TEMPLATES = Path(__file__).parents[1] / "templates"


def render(values):
    environment = jinja2.Environment(loader=jinja2.FileSystemLoader(str(TEMPLATES)), autoescape=True)
    helpers = SimpleNamespace(
        link_to=lambda label, url, **attrs: jinja2.utils.markupsafe.Markup(
            '<a href="%s">%s</a>' % (jinja2.utils.markupsafe.escape(url), jinja2.utils.markupsafe.escape(label))
        )
    )
    template = environment.get_template("scheming/display_snippets/link_list.html")
    return template.render(h=helpers, field={"field_name": "access_url"}, data={"access_url": values})


@pytest.mark.parametrize("url", ["https://example.org/a", "http://example.org/a", " HTTPS://example.org/a"])
def test_an_http_url_is_a_link(url):
    assert "<a href=" in render([url])


@pytest.mark.parametrize(
    "value", ["javascript:alert(1)", "data:text/html,<b>x</b>", "ftp://example.org/a", "not a url", "JaVaScRiPt:alert(1)"]
)
def test_any_other_value_is_text_and_not_a_link(value):
    html = render([value])

    assert "<a " not in html
    assert "<li>" in html


def test_a_single_string_is_read_as_a_list_of_one():
    assert "<a href=" in render("https://example.org/a")
    assert "<a " not in render("javascript:alert(1)")


def test_the_text_is_escaped():
    assert "<b>" not in render(["data:text/html,<b>x</b>"])
