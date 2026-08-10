"""parse_card must survive a model that sends a string where the schema says list.

The defect this pins: `[str(x) for x in obj.get("lessons") or []]` iterates a
STRING by CHARACTER. A model answering

    "lessons": "Verify offsets on the live file"

was turned into 31 single-character lessons. Measured on the real index before
the fix: 2,738 of nvidia/nemotron-nano-9b-v2's 2,742 quality-gate drops were
exactly these fragments, and they made up 49% of the card_drops triage queue.

Nothing broke loudly, which is why it survived: the structural tripwire caught
every fragment and the repair re-prompt rebuilt the field, so the CORPUS stayed
clean (760 nemotron lessons+gotchas, zero junk). The costs were a repair
round-trip on nearly every card, a triage queue half full of noise, and a
well-behaved model reading as a 43% failure rate in the quality metrics.
"""
import json
import unittest

from fable.cards import _as_list, parse_card


def _card(**over):
    base = {"title": "T", "type": "workflow", "summary": "s"}
    base.update(over)
    return json.dumps(base)


class TestAsList(unittest.TestCase):
    def test_string_becomes_one_item_not_one_per_character(self):
        self.assertEqual(_as_list("Verify offsets"), ["Verify offsets"])

    def test_list_passes_through(self):
        self.assertEqual(_as_list(["a", "b"]), ["a", "b"])

    def test_none_and_empty_are_empty(self):
        self.assertEqual(_as_list(None), [])
        self.assertEqual(_as_list([]), [])
        self.assertEqual(_as_list(""), [])
        self.assertEqual(_as_list("   "), [])

    def test_scalar_is_one_item(self):
        self.assertEqual(_as_list(3), [3])

    def test_tuple_and_set_become_lists(self):
        self.assertEqual(_as_list(("a",)), ["a"])
        self.assertEqual(_as_list({"a"}), ["a"])


class TestParseCardTolerance(unittest.TestCase):
    def test_string_lessons_survive_as_one_lesson(self):
        c = parse_card(_card(lessons="Verify offsets on the live file"))
        self.assertEqual(c["lessons"], ["Verify offsets on the live file"])

    def test_every_list_field_tolerates_a_string(self):
        """All of them shared the defect, so all of them are pinned."""
        fields = ("topics", "decisions", "ideas", "features", "lessons",
                  "gotchas", "open_questions", "directives", "files", "cues")
        for f in fields:
            c = parse_card(_card(**{f: "one value"}))
            self.assertEqual(c[f], ["one value"], f)

    def test_salient_entities_string_is_lowercased_once(self):
        c = parse_card(_card(salient_entities="FableRecall"))
        self.assertEqual(c["salient_entities"], ["fablerecall"])

    def test_normal_list_output_is_unchanged(self):
        """The fix must not alter well-formed cards, which is the common case."""
        c = parse_card(_card(lessons=["a", "b"], gotchas=["g"],
                             files=["f.py"], topics=["t"]))
        self.assertEqual(c["lessons"], ["a", "b"])
        self.assertEqual(c["gotchas"], ["g"])
        self.assertEqual(c["files"], ["f.py"])
        self.assertEqual(c["topics"], ["t"])

    def test_no_single_character_items_from_a_string_field(self):
        """The observable symptom, asserted directly: a fragment of length 1 is
        the signature of the old character-iteration."""
        c = parse_card(_card(lessons="abcdef", gotchas="ghijkl"))
        for f in ("lessons", "gotchas"):
            self.assertFalse([x for x in c[f] if len(x) == 1],
                             "%s was shredded into characters" % f)


if __name__ == "__main__":
    unittest.main()
