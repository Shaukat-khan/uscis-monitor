import json
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from monitor import (
    apply_current_officials,
    find_changes,
    main,
    maybe_simulate,
    parse_questions,
    parse_governors_wikitext,
    _names_for_heading,
    _looks_like_person_name,
    STATE_NAMES,
)


PDF_SNIPPET = """
29. Name your U.S. representative.
• Answers will vary.
30. What is the name of the Speaker of the House of Representatives now? *
• Visit uscis.gov/citizenship/testupdates for the name of the Speaker of the House of Representatives.
31. Who does a U.S. senator represent?
• Citizens of their state
• People of their state
37. The President of the United States can serve only two terms. Why?
• (Because of) the 22nd Amendment
38. What is the name of the President of the United States now? *
• Visit uscis.gov/citizenship/testupdates for the name of the President of the United States.
6 of 19
uscis.gov/citizenship
39. What is the name of the Vice President of the United States now? *
• Visit uscis.gov/citizenship/testupdates for the name of the Vice President of the United States.
40. If the president can no longer serve, who becomes president?
• The Vice President (of the United States)
56. Supreme Court justices serve for life. Why?
• To be independent (of politics)
57. Who is the Chief Justice of the United States now?
• Visit uscis.gov/citizenship/testupdates for the name of the Chief Justice of the United States.
58. Name one power that is only for the federal government.
• Print paper money
"""

HTML_2025 = """
<h4>2025 Naturalization Civics Test</h4>
<p>30. What is the name of the Speaker of the House of Representatives now?*</p>
<ul>
<li>Mike Johnson</li>
<li>Johnson</li>
<li>James Michael Johnson (birth name)</li>
</ul>
<p>38. What is the name of the President of the United States now?*</p>
<ul>
<li>Donald J. Trump</li>
<li>Donald Trump</li>
<li>Trump</li>
</ul>
<p>39. What is the name of the Vice President of the United States now?</p>
<ul>
<li>JD Vance</li>
<li>Vance</li>
</ul>
<p>57. Who is the Chief Justice of the United States now?</p>
<ul>
<li>John Roberts</li>
<li>John G. Roberts, Jr.</li>
</ul>
<p>39. How many justices are on the Supreme Court?</p>
<ul><li>nine (9)</li></ul>
"""


class CompareTests(unittest.TestCase):
    def test_november_30_url_changes_are_not_officeholder_changes(self):
        # Captured from the snapshots immediately before and after the Nov. 30 report.
        senators = [
            ("LA", 3, "John Kennedy", "Republican", "https://www.kennedy.senate.gov/public", "https://www.kennedy.senate.gov"),
            ("MD", 1, "Angela D. Alsobrooks", "Democrat", "https://www.alsobrooks.senate.gov", "https://alsobrooks.senate.gov"),
            ("PA", 1, "David McCormick", "Republican", "https://www.mccormick.senate.gov", "https://mccormick.senate.gov"),
        ]
        old = {
            "senators": [
                {"state": state, "class": term, "name": name, "party": party, "url": before}
                for state, term, name, party, before, _ in senators
            ],
            "representatives": [
                {"state": "OK", "district": "1", "name": "Kevin Hern",
                 "party": "Republican", "url": "https://hern.house.gov"},
            ],
        }
        new = deepcopy(old)
        for row, (_, _, _, _, _, after) in zip(new["senators"], senators):
            row["url"] = after
        new["representatives"][0]["url"] = None

        self.assertEqual(find_changes(old, new), [])
        new["representatives"][0]["name"] = "Mark Tedford"
        self.assertEqual(find_changes(old, new), [
            "representatives: Representative OK-1 (Mark Tedford) changed from Kevin Hern to Mark Tedford",
        ])

    def test_unicode_formatting_does_not_mutate_either_snapshot(self):
        old = {
            "senators": [{"state": "MD", "class": 1, "name": "Angela D. Alsobrooks"}],
            "civics_questions": {
                "97": {"question": "What happened?", "answers": ['"Women\'s rights" - a cause']},
            },
        }
        new = deepcopy(old)
        new["senators"][0].update(state="ＭＤ", name="Ａngela\u200b\u00a0D.\t Alsobrooks \ufeff")
        new["civics_questions"]["97"] = {
            "question": "Ｗhat happened?",
            "answers": ["“Women’s rights”\u00a0—  a cause"],
        }
        original_old, original_new = deepcopy(old), deepcopy(new)

        self.assertEqual(find_changes(old, new), [])
        self.assertEqual(old, original_old)
        self.assertEqual(new, original_new)

        new["civics_questions"]["97"]["answers"] = ["A different answer"]
        self.assertEqual(find_changes(old, new), ["Question 97 answer updated"])

    def test_scheduled_formatting_only_update_saves_original_and_sends_heartbeat(self):
        old = {"executive": {"president": "Donald J. Trump"}}
        new = {"executive": {"president": "Ｄonald\u00a0J. Trump"}}
        with (
            patch.dict("os.environ", {"SEND_HEARTBEAT": "1", "SIMULATE_CHANGE": ""}),
            patch("monitor.load_json", return_value=old),
            patch("monitor.build_dataset", return_value=new),
            patch("monitor._assert_safe_publish"),
            patch("monitor.save_json") as save,
            patch("monitor.send_email") as email,
        ):
            self.assertEqual(main(), 0)
        save.assert_called_once_with("civics_data.json", {"executive": {"president": "Ｄonald\u00a0J. Trump"}})
        self.assertEqual(email.call_count, 1)
        self.assertEqual(email.call_args.args[0], "US Citizenship Ready monitor still running")

    def test_scheduled_timestamp_only_update_sends_heartbeat_without_requesting_review(self):
        old = {
            "generated_at": "2026-12-21T14:00:00Z",
            "sources": {"house_clerk_published_at": "2026-12-03"},
            "executive": {"president": "Donald J. Trump"},
        }
        new = deepcopy(old)
        new["generated_at"] = "2026-12-28T14:00:00Z"
        with TemporaryDirectory() as directory:
            output = Path(directory) / "output"
            with (
                patch.dict("os.environ", {
                    "GITHUB_OUTPUT": str(output), "SEND_HEARTBEAT": "1", "SIMULATE_CHANGE": "",
                }),
                patch("monitor.load_json", return_value=old),
                patch("monitor.build_dataset", return_value=new),
                patch("monitor._assert_safe_publish") as validate,
                patch("monitor.save_json") as save,
                patch("monitor.send_email") as email,
            ):
                self.assertEqual(main(), 0)
            self.assertFalse(output.exists())
        validate.assert_called_once_with(old, new)
        save.assert_called_once_with("civics_data.json", new)
        email.assert_called_once()
        self.assertEqual(email.call_args.args[0], "US Citizenship Ready monitor still running")

    def test_only_validated_substantive_snapshot_requests_review(self):
        old = {"executive": {"speaker_of_the_house": "Previous Speaker"},
               "governors": [{"state": "OH", "name": "Mike DeWine"}]}
        new = deepcopy(old)
        new["executive"]["speaker_of_the_house"] = "New Speaker"

        cases = (
            ("real change", "", None, True),
            ("simulation", "1", None, False),
            ("validation error", "", ValueError("stale source"), False),
        )
        for label, simulate, validation_error, review_requested in cases:
            with self.subTest(case=label), TemporaryDirectory() as directory:
                output = Path(directory) / "output"
                with (
                    patch.dict("os.environ", {"GITHUB_OUTPUT": str(output), "SIMULATE_CHANGE": simulate}),
                    patch("monitor.load_json", return_value=old),
                    patch("monitor.build_dataset", return_value=new),
                    patch("monitor._assert_safe_publish", side_effect=validation_error),
                    patch("monitor.save_json") as save,
                    patch("monitor.send_email"),
                ):
                    if validation_error:
                        with self.assertRaisesRegex(ValueError, "stale source"):
                            main()
                    else:
                        self.assertEqual(main(), 0)
                if review_requested:
                    save.assert_called_once_with("civics_data.json", new)
                    self.assertEqual(output.read_text(encoding="utf-8"), "civics_changed=true\n")
                else:
                    save.assert_not_called()
                    self.assertFalse(output.exists())

    def test_simulated_ohio_governor_is_detected(self):
        baseline = {
            "civics_questions": {
                "47": {
                    "number": 47,
                    "question": "What is the political party of the President now?",
                    "answers": ["Republican (Party)"],
                    "senior": False,
                }
            },
            "seniors_questions": [2, 7],
            "executive": {
                "president": "Donald J. Trump",
                "vice_president": "JD Vance",
                "speaker_of_the_house": "Mike Johnson",
                "chief_justice": "John Roberts",
            },
            "governors": [
                {"state": "OH", "state_name": "Ohio", "name": "Mike DeWine"},
                {"state": "NY", "state_name": "New York", "name": "Kathy Hochul"},
            ],
            "senators": [],
            "representatives": [],
        }
        simulated = maybe_simulate(baseline)
        changes = find_changes(baseline, simulated)
        self.assertTrue(any("Governor of Ohio" in c for c in changes))
        self.assertTrue(any("SIMULATED TEST GOVERNOR" in c for c in changes))

    def test_question_answer_change_message(self):
        old = {
            "civics_questions": {
                "47": {
                    "number": 47,
                    "question": "Q",
                    "answers": ["old"],
                    "senior": False,
                }
            },
            "seniors_questions": [],
            "executive": {},
            "governors": [],
            "senators": [],
            "representatives": [],
        }
        new = json.loads(json.dumps(old))
        new["civics_questions"]["47"]["answers"] = ["new"]
        changes = find_changes(old, new)
        self.assertEqual(changes, ["Question 47 answer updated"])


class ParseTests(unittest.TestCase):
    def test_pdf_omits_footers_and_keeps_official_source_hints_until_overlay(self):
        parsed = parse_questions(PDF_SNIPPET)
        for number in ("30", "38", "39", "57"):
            with self.subTest(question=number):
                self.assertEqual(len(parsed[number]["answers"]), 1)
                self.assertTrue(parsed[number]["answers"][0].startswith(
                    "Visit uscis.gov/citizenship/testupdates for the name of "))
                self.assertNotIn("6 of 19", parsed[number]["answers"][0])
        self.assertEqual(
            parsed["40"]["answers"],
            ["The Vice President (of the United States)"],
        )
        self.assertEqual(parsed["58"]["answers"], ["Print paper money"])

    def test_executive_headings_are_not_cross_contaminated(self):
        president = _names_for_heading(
            HTML_2025, r"What is the name of the President of the United States now"
        )
        vp = _names_for_heading(
            HTML_2025,
            r"What is the name of the Vice President of the United States now",
        )
        speaker = _names_for_heading(
            HTML_2025,
            r"What is the name of the Speaker of the House of Representatives now",
        )
        cj = _names_for_heading(
            HTML_2025, r"Who is the Chief Justice of the United States now"
        )
        self.assertEqual(president, "Donald J. Trump")
        self.assertEqual(vp, "JD Vance")
        self.assertEqual(speaker, "Mike Johnson")
        self.assertEqual(cj, "John G. Roberts, Jr.")
        self.assertNotIn("Vance", president)
        self.assertNotIn("Trump", vp)

    def test_overlay_fills_current_official_questions(self):
        parsed = parse_questions(PDF_SNIPPET)
        executive = {
            "president": "Donald J. Trump",
            "vice_president": "JD Vance",
            "speaker_of_the_house": "Mike Johnson",
            "chief_justice": "John G. Roberts, Jr.",
        }
        apply_current_officials(parsed, executive)
        self.assertEqual(parsed["30"]["answers"], ["Mike Johnson"])
        self.assertEqual(parsed["38"]["answers"], ["Donald J. Trump"])
        self.assertEqual(parsed["39"]["answers"], ["JD Vance"])
        self.assertEqual(parsed["57"]["answers"], ["John G. Roberts, Jr."])


GOVERNORS_WIKITEXT = r"""
==State governors==
{| class="wikitable"
|-
! State
! Image
! Governor
|-
|[[Governor of Alabama|Alabama]] ([[List of governors of Alabama|list]])
|[[File:Kay Ivey (2026).jpg|alt=Photographic portrait of Kay Ivey]]
! scope="row" | {{sortname|Kay|Ivey|Kay Ivey}}
|[[Alabama Republican Party|Republican]]
|-
|[[Governor of Indiana|Indiana]] ([[List of governors of Indiana|list]])
|[[File:Governor Mike Braun DHS.jpg]]
! scope="row" | {{sortname|Mike|Braun}}
|[[Indiana Republican Party|Republican]]
|-
|[[Governor of Louisiana|Louisiana]] ([[List of governors of Louisiana|list]])
|[[File:Jeff Landry in 2025.jpg]]
! scope="row" | [[Jeff Landry]]
|[[Republican Party of Louisiana|Republican]]
|-
|[[Governor of New Hampshire|New Hampshire]] ([[List of governors of New Hampshire|list]])
|[[File:Kelly Ayotte.jpg]]
! scope="row" | {{sortname|Kelly|Ayotte}}
|[[New Hampshire Republican State Committee|Republican]]
|-
|[[Governor of New Mexico|New Mexico]] ([[List of governors of New Mexico|list]])
! scope="row" | {{sortname|Michelle|Lujan Grisham}}
|}
==Territory governors==
{|
|[[Governor of Guam|Guam]]
! scope="row" | {{sortname|Lou Leon|Guerrero}}
|}
"""


class GovernorParseTests(unittest.TestCase):
    def test_wikitext_uses_person_names_not_page_titles(self):
        rows = {r["state"]: r["name"] for r in parse_governors_wikitext(GOVERNORS_WIKITEXT)}
        self.assertEqual(rows["AL"], "Kay Ivey")
        self.assertEqual(rows["IN"], "Mike Braun")
        self.assertEqual(rows["LA"], "Jeff Landry")
        self.assertEqual(rows["NH"], "Kelly Ayotte")
        self.assertEqual(rows["NM"], "Michelle Lujan Grisham")
        self.assertNotIn("GU", rows)
        for name in rows.values():
            self.assertTrue(_looks_like_person_name(name))
            self.assertFalse(name.lower().startswith("governor of"))
            self.assertFalse(name.lower().startswith("list of"))

    def test_office_title_is_not_treated_as_a_person(self):
        self.assertFalse(_looks_like_person_name("Governor of Alabama"))
        self.assertFalse(_looks_like_person_name("List of governors of Alabama"))
        self.assertEqual(len(STATE_NAMES), 50)


if __name__ == "__main__":
    unittest.main()
