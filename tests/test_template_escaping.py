"""Stored text must never become markup or script (security fix, 2026-12-11).

VulnLLM-R-7B and the 82fa2dd push review found that week.html put
task.title into innerHTML. The same check found two more places where
stored text went into script with the wrong escaping: the admin task form
(title, notes, location) and the tag form (icon).
"""

import html
import json
import re
from pathlib import Path

from app.models import Tag
from tests.test_api import APPOINTMENT_PAYLOAD, create_task

TEMPLATES = Path(__file__).resolve().parent.parent / "app" / "templates"
NASTY = "Ross's \\ test </script><img src=x onerror=alert(1)>\nline two"


def test_week_view_does_not_put_task_text_into_innerhtml():
    week = (TEMPLATES / "week.html").read_text()
    assert "${task.title}" not in week
    assert "titleSpan.textContent = task.title" in week


def test_admin_task_form_embeds_stored_text_as_json(client, db):
    task = create_task(client, {**APPOINTMENT_PAYLOAD, "title": NASTY, "notes": NASTY,
                                "location": NASTY})
    page = client.get(f"/admin/tasks/{task['id']}/edit").text
    script = page[page.index("function taskForm()"):]
    script = script[:script.index("</script>")]
    for field in ("title", "notes", "location"):
        m = re.search(rf"^\s*{field}: (.*),$", script, re.M)
        assert m, field
        # A valid JSON string that decodes back to exactly the stored text.
        assert json.loads(m.group(1)) == NASTY
    assert "<img" not in script and "&#39;" not in script


def test_tag_form_embeds_the_icon_as_a_json_string(client, db):
    tag = Tag(name="Work", icon="x'); alert(1); ('", color="#fff")
    db.add(tag)
    db.commit()
    page = client.get(f"/admin/tags/{tag.id}/edit").text
    x_data = html.unescape(re.search(r'x-data="(.*?)"', page, re.S).group(1))
    m = re.search(r"icon: (.*),", x_data)
    assert json.loads(m.group(1)) == "x'); alert(1); ('"
    assert "innerHTML" not in page.split("renderIcon()")[1].split("}")[0]


def test_admin_task_form_passes_the_task_id_as_a_js_string(client, db):
    """The duplicate-title check got &#34;id&#34;, a script error that broke the whole form."""
    task = create_task(client, APPOINTMENT_PAYLOAD)
    page = client.get(f"/admin/tasks/{task['id']}/edit").text
    assert f'fetchTitleDuplicate(this.form.title, "{task["id"]}")' in page
    assert "&#34;" not in page[page.index("function taskForm()"):]
