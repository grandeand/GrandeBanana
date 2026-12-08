"""The library's bad spells (8 Dec 2026): after SPELL_FAILS library turns in a row ended in an error notice, a hang or a
broken call, "auto" requests go to the page at once for SPELL_REST seconds; a picture from the library ends the
spell; "api" and "chrome" requests are not affected; each caller (first word of the label) has its own.

Same fakes as test_grandebanana.py: no network beyond 127.0.0.1, no real Chrome, no account.
Run from the repo root: python3 -m unittest discover -s tests -v
"""
import os
import sys
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))
import grandebanana as gb  # noqa: E402
from test_grandebanana import HANG, NOTICE, Base  # noqa: E402

REFUSAL = {"ok": False, "refused": True, "why": "I can't make that picture.", "tries": 1}


class SpellTests(Base):
    def draw(self, via="auto", label="test"):
        return gb.draw("a red fox", out=self.path("out", "fox.jpg"), label=label, via=via)

    def spell(self, label="test"):
        return gb.spell_of(label)

    def test_starts_clean(self):
        self.assertEqual(gb.SPELLS, {})
        self.assertEqual(self.spell(), {"fails": [], "until": 0.0})

    def test_two_failed_library_turns_send_auto_requests_to_the_page_at_once(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), dict(HANG)])
        self.assertEqual(self.draw().get("via"), "chrome")
        self.assertEqual(self.draw().get("via"), "chrome")
        self.assertGreater(self.spell()["until"], time.time())
        self.assertTrue(any("spell" in row for row in self.lines("log.jsonl")))
        result = self.draw()
        self.assertEqual((result["ok"], result.get("via")), (True, "chrome"))
        self.assertEqual(len(self.api_calls("draw")), 2)  # the third request never asked the library
        self.assertEqual(len(self.page_calls()), 3)
        self.assertIn("skipped", self.lines("log.jsonl")[-1]["library"])
        self.assertNoChrome()

    def test_after_one_failure_an_auto_request_gets_one_quick_library_attempt(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), {"ok": True}])
        self.draw()
        self.draw()
        first, second = self.api_calls("draw")
        self.assertEqual((first.get("tries"), first.get("attempt_seconds")), (str(gb.TRIES), None))
        self.assertEqual((second.get("tries"), second.get("attempt_seconds")), ("1", str(gb.QUICK_SECONDS)))
        self.draw(via="api")  # "api" keeps its full tries
        self.assertEqual(self.api_calls("draw")[-1].get("tries"), str(gb.TRIES))

    def test_a_picture_from_the_library_ends_the_spell(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), dict(NOTICE), {"ok": True}])
        self.draw()
        self.draw()
        self.assertGreater(self.spell()["until"], time.time())
        self.assertTrue(self.draw(via="api")["ok"])  # "api" still asks the library during a spell, and it drew
        self.assertEqual(self.spell(), {"fails": [], "until": 0.0})
        self.assertNotIn("via", self.draw())  # the library again
        self.assertEqual(len(self.api_calls("draw")), 4)

    def test_after_the_rest_the_library_is_asked_again(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), dict(NOTICE)])
        self.draw()
        self.draw()
        self.spell()["until"] = time.time() - 1  # the rest is over
        self.assertNotIn("via", self.draw())  # the plan is used up: the library draws
        self.assertEqual(len(self.api_calls("draw")), 3)

    def test_refusals_and_cancelled_turns_do_not_count(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(REFUSAL), dict(REFUSAL), dict(NOTICE)])
        self.draw()
        self.draw()
        self.assertEqual(self.spell()["until"], 0.0)
        gb._library_turn({"ok": False, "cancelled": True, "broken": True}, "test")
        self.assertEqual(self.spell()["until"], 0.0)
        self.draw()  # one error notice after the refusals: not two in a row yet
        self.assertEqual(self.spell()["until"], 0.0)

    def test_a_long_library_turn_called_off_counts(self):
        called_off = {"ok": False, "cancelled": True, "why": gb.CANCELLED_WHY}
        long = gb.QUICK_SECONDS + 1
        gb._library_turn(dict(called_off), "bot-photo", seconds=gb.QUICK_SECONDS - 1)  # too soon to say
        gb._library_turn(dict(called_off), "bot-photo", quick=True, seconds=long)  # a quick attempt
        gb._library_turn(dict(called_off), "bot-photo", seconds=long, files=True)  # input pictures take longer
        self.assertEqual(self.spell("bot")["fails"], [])
        gb._library_turn(dict(called_off), "bot-photo", seconds=long)
        self.assertEqual(len(self.spell("bot")["fails"]), 1)
        gb._library_turn(dict(called_off), "bot-redraw", seconds=long)
        self.assertGreater(self.spell("bot")["until"], time.time())

    def test_a_request_called_off_in_a_long_library_turn_counts_from_draw(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[{"ok": True, "sleep": 30}, {"ok": True, "sleep": 30}])
        flag = {"at": time.time() + 2.5}
        with mock.patch.object(gb, "QUICK_SECONDS", 2):
            result = gb.draw("a red fox", out=self.path("out", "fox.jpg"), label="bot-photo",
                             cancel=lambda: time.time() >= flag["at"])
            self.assertTrue(result.get("cancelled"), result)
            self.assertEqual(len(self.spell("bot")["fails"]), 1)
        flag["at"] = time.time() + 1  # called off before QUICK_SECONDS (45): not counted
        gb.draw("a red fox", out=self.path("out", "fox2.jpg"), label="film-scene", cancel=lambda: time.time() >= flag["at"])
        self.assertEqual(self.spell("film")["fails"], [])
        self.assertNoChrome()

    def test_one_callers_spell_leaves_the_others_on_the_library(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), dict(NOTICE)])
        self.draw(label="bot-photo")
        self.draw(label="bot-redraw")  # the same caller
        self.assertGreater(self.spell("bot-photo")["until"], time.time())
        self.assertEqual(self.draw(label="bot-photo").get("via"), "chrome")
        self.assertEqual(len(self.api_calls("draw")), 2)
        result = self.draw(label="film-scene")  # another caller: its library is asked as usual, and draws
        self.assertNotIn("via", result)
        self.assertEqual(len(self.api_calls("draw")), 3)
        self.assertEqual(self.api_calls("draw")[-1].get("tries"), str(gb.TRIES))
        self.assertTrue(any("bot requests" in str(row.get("spell")) for row in self.lines("log.jsonl")))

    def test_a_quick_attempt_that_only_ran_out_of_time_does_not_count(self):
        self.write_jar("signed-in-0")
        quick_hang = {"ok": False, "broken": True, "why": "generate: no answer in 45 s", "tries": 1, "log": ["hang"]}
        self.plan(draw=[dict(NOTICE), quick_hang])
        self.draw()
        self.draw()  # one quick attempt, ran out of its 45 s: the page drew it
        self.assertEqual(self.spell()["until"], 0.0)
        self.assertEqual(len(self.spell()["fails"]), 1)

    def test_old_failures_do_not_make_an_attempt_quick(self):
        self.write_jar("signed-in-0")
        self.spell()["fails"] = [time.time() - gb.SPELL_WINDOW - 5]
        self.draw()
        self.assertEqual(self.api_calls("draw")[-1].get("tries"), str(gb.TRIES))
        self.assertEqual(self.spell()["fails"], [])

    def test_in_a_spell_an_unusable_page_falls_back_to_the_library(self):
        self.write_jar("signed-in-0")
        self.spell()["until"] = time.time() + 600
        self.start_chrome(headless=False)  # someone's own Chrome holds the profile: the page cannot be driven
        result = self.draw()
        self.assertEqual((result["ok"], result.get("via")), (True, None), result)
        self.assertEqual(len(self.api_calls("draw")), 1)
        self.assertEqual(self.page_calls(), [])

    def test_many_one_off_callers_are_forgotten(self):
        gb.spell_of("bot-photo")["until"] = time.time() + 600
        for n in range(500):
            gb.spell_of(f"scene{n}-x")
        self.assertLessEqual(len(gb.SPELLS), 52)  # bounded, not one entry per label ever seen
        self.assertGreater(gb.spell_of("bot")["until"], time.time())  # a caller in a spell is kept

    def test_switched_off_with_spell_fails_zero(self):
        self.write_jar("signed-in-0")
        self.plan(draw=[dict(NOTICE), dict(NOTICE), dict(NOTICE)])
        with mock.patch.object(gb, "SPELL_FAILS", 0):
            for _ in range(3):
                self.draw()
        self.assertEqual(len(self.api_calls("draw")), 3)

    def test_chrome_requests_neither_count_nor_change_it(self):
        self.write_jar("signed-in-0")
        self.page_plan({"ok": False, "transient": True, "why": "page notice"})
        self.draw(via="chrome")
        self.assertEqual(self.spell(), {"fails": [], "until": 0.0})


if __name__ == "__main__":
    unittest.main()
