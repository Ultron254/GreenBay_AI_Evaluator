"""The wizard's step 1 since 3 Dec 2026, on GreenBay's portals and on the
partner pages that reuse it (Mika, Vision Plus):

  - "New, never used" (still boxed or never installed) above "Like new", sent
    as grade N;
  - "Any dents, rust or stains?" as its own required Yes / No question after
    the condition, sent as ``visible_wear`` and as a defect entry; the old
    "Noticeable wear or faults" option is now "Has a fault or missing parts",
    so no two questions ask the same thing.

The engine and route side is in test_visible_wear_and_unused.py. The wizard's
own functions run under node when it is installed.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from greenbay_ai_evaluator.api.schemas import EvaluateRequest
from greenbay_ai_evaluator.partners import pages
from greenbay_ai_evaluator.tests.test_markets import _req as market_req

_FRONTEND = Path(__file__).resolve().parents[2] / "frontend"
_EM_DASH = "\u2014"
_NODE = shutil.which("node")


@pytest.mark.parametrize("slug", ["mika", "vision-plus"])
def test_the_partner_page_asks_both_questions(slug):
    html = pages.render(slug)
    assert 'data-grade="N"' in html and ">New, never used</button>" in html
    assert "Any dents, rust or stains?" in html and 'data-wear="yes"' in html and 'data-wear="no"' in html
    assert "Four quick picks" in html and "Three quick picks" not in html


# ---------------------------------------------------------------------------
# the wizard
# ---------------------------------------------------------------------------
class TestWizardMarkup:
    html = (_FRONTEND / "index.html").read_text(encoding="utf-8")
    js = (_FRONTEND / "app.js").read_text(encoding="utf-8")
    step1 = html[html.index('id="step1"'):html.index('id="step2"')]

    def test_new_never_used_is_above_like_new(self):
        new = self.step1.index('data-grade="N"')
        assert self.step1.index(">New, never used</button>") < self.step1.index(">Like new</button>")
        assert new < self.step1.index('data-value="like_new"')
        assert "still boxed, or never installed" in self.step1
        assert "New / sealed" not in self.html and "New / sealed" not in self.js

    def test_one_question_about_dents_rust_and_stains(self):
        assert self.step1.count("Any dents, rust or stains?") == 1
        # It comes after the condition question, as its own Yes / No chips.
        assert self.step1.index('id="conditionOptions"') < self.step1.index('id="wearOptions"')
        wear = self.step1[self.step1.index('id="wearOptions"'):]
        wear = wear[:wear.index("</div>")]
        assert re.findall(r'data-wear="(\w+)"', wear) == ["yes", "no"]
        assert wear.count('class="chip"') == 2 and wear.count('role="radio"') == 2
        # Nothing else asks it: no wear option, no dent or rust chips.
        assert "Noticeable wear" not in self.html and "Noticeable wear" not in self.js
        for code in ("cosmetic_dent", "rust", "cosmetic_scratch"):
            assert f'data-defect="{code}"' not in self.html, code
        assert ">Has a fault or missing parts</button>" in self.step1

    def test_the_answer_is_required_and_sent(self):
        assert "&& typeof a.visibleWear === 'boolean'" in self.js
        assert "visible_wear: a.visibleWear === true," in self.js
        assert "type: 'visible_wear', description: 'Dents, rust or stains'" in self.js

    def test_the_result_screen_explains_grade_c(self):
        # The backend grades a worn item C; the screen must not read "Grade C, used, works well".
        results = self.js[self.js.index("function showResults("):]
        assert "a.visibleWear === true && a.condition ? ', with dents, rust or stains' : ''" in results[:4000]

    def test_app_js_is_fetched_fresh(self):
        # A cached app.js would not know selectWear() and would drop visible_wear.
        assert 'src="app.js?v=20261130c"' not in self.html and 'src="app.js?v=20261203"' in self.html

    def test_targets_are_at_least_44px(self):
        css = (_FRONTEND / "styles.css").read_text(encoding="utf-8")
        chip = re.search(r"\n\.chip \{[^}]*\}", css).group(0)
        assert int(re.search(r"min-height: (\d+)px", chip).group(1)) >= 44
        for rule in re.findall(r"\.chip \{[^}]*\}", css):
            m = re.search(r"min-height: (\d+)px", rule)
            assert m is None or int(m.group(1)) >= 44

    def test_copy_is_plain(self):
        labels = self.js[self.js.index("const CONDITION_LABELS = {"):self.js.index("INITIALIZATION")]
        wizard = self.js[self.js.index("function selectWear("):self.js.index("function selectCategoryFromLanding")]
        for text in (self.step1, labels, wizard):
            assert _EM_DASH not in text and "\u2013" not in text


@pytest.mark.skipif(_NODE is None, reason="node is not installed")
class TestWizardPayloadUnderNode:
    """The wizard's own functions, run under node with a stand-in state."""

    def _run(self, answers: dict) -> dict:
        src = (_FRONTEND / "app.js").read_text(encoding="utf-8")
        labels = src[src.index("const DEFECT_LABELS = {"):]
        labels = labels[:labels.index("};") + 2]
        funcs = src[src.index("/** Grade and 0-100 score the engine receives"):src.index("function selectCategoryFromLanding")]
        script = (
            labels + "\n" + funcs
            + "\nconst state = { answers: JSON.parse(require('fs').readFileSync(0, 'utf8')) };\n"
            + "console.log(JSON.stringify({ cond: conditionForEngine(), defects: defectsForEngine(),"
            + " visible_wear: state.answers.visibleWear === true }));\n"
        )
        out = subprocess.run([_NODE, "-e", script], input=json.dumps(answers), capture_output=True,
                             text=True, timeout=30, check=True)
        return json.loads(out.stdout)

    def test_yes_is_a_boolean_and_a_defect_entry(self):
        got = self._run({"condition": "used_good", "conditionGrade": "B", "defects": [], "issues": "",
                         "visibleWear": True})
        assert got["visible_wear"] is True
        assert got["defects"] == [{"type": "visible_wear", "description": "Dents, rust or stains", "severity": "medium"}]
        assert got["cond"] == {"grade": "B", "score": 45}
        EvaluateRequest(**{**market_req("KE").model_dump(), "defects": got["defects"], "visible_wear": True})

    def test_no_sends_nothing_extra(self):
        got = self._run({"condition": "like_new", "conditionGrade": "A", "defects": [], "issues": "",
                         "visibleWear": False})
        assert got == {"cond": {"grade": "A", "score": 90}, "defects": [], "visible_wear": False}

    def test_new_never_used_sends_n(self):
        got = self._run({"condition": "new", "conditionGrade": "N", "defects": [], "issues": "", "visibleWear": False})
        assert got["cond"] == {"grade": "N", "score": 98}

    def test_fault_chips_and_note_still_go(self):
        got = self._run({"condition": "wear_faults", "conditionGrade": "C", "defects": ["noisy"],
                         "issues": "door hinge loose", "visibleWear": True})
        assert [d["type"] for d in got["defects"]] == ["noisy", "visible_wear", "user_reported"]


def test_the_age_list_reaches_the_partner_nominal_credit():
    """Partner credit is a flat KES 500 from 12 years. The oldest age choice
    used to send 10, so the form could never reach that rule."""
    import pathlib
    import re

    html = (pathlib.Path(__file__).resolve().parents[2] / "frontend" / "index.html").read_text(encoding="utf-8")
    select = re.search(r'<select[^>]*id="ageSelect".*?</select>', html, flags=re.S).group(0)
    values = [float(v) for v in re.findall(r'<option value="([0-9.]+)"', select)]
    assert values == sorted(values)
    assert max(values) >= 12
    from greenbay_ai_evaluator.partners import rules
    nominal_age = getattr(rules, "NOMINAL_AGE_YEARS", 12)
    assert max(values) >= nominal_age
