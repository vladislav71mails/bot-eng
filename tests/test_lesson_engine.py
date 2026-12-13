import random
import unittest

from lesson_engine import estimate_skill_level, item_prompt, make_choices, select_items, skill_for_item


class LessonEngineTests(unittest.TestCase):
    def setUp(self):
        self.items = [
            {"id": 1, "item_type": "word", "title": "figure out", "translation": "понять", "level": "A1", "status": "published"},
            {"id": 2, "item_type": "phrase", "title": "How are you?", "translation": "Как дела?", "level": "A1", "status": "published"},
            {"id": 3, "item_type": "listening", "title": "At the station", "body": "Listen to the announcement", "level": "A1", "status": "published"},
            {"id": 4, "item_type": "dialogue", "title": "Ordering coffee", "body": "A: Hello", "level": "A1", "status": "published"},
            {"id": 5, "item_type": "grammar", "title": "Present simple", "body": "Choose the correct verb", "level": "A1", "status": "published"},
            {"id": 6, "item_type": "word", "title": "draft word", "translation": "черновик", "level": "A1", "status": "draft"},
        ]

    def test_mixed_selection_is_balanced(self):
        chosen = select_items(self.items, limit=5, rng=random.Random(3))
        self.assertEqual({row["id"] for row in chosen}, {1, 2, 3, 4, 5})
        self.assertEqual(len({row["_skill"] for row in chosen}), 5)

    def test_exam_includes_published_items_above_adaptive_level(self):
        items = self.items + [
            {"id": 7, "item_type": "grammar", "title": "Advanced", "body": "Advanced", "level": "C1", "status": "published"}
        ]
        levels = [{"skill": "grammar", "cefr_level": "A1"}]
        chosen = select_items(items, skill_levels=levels, limit=20, session_type="exam", rng=random.Random(1))
        self.assertIn(7, {row["id"] for row in chosen})
        self.assertNotIn(6, {row["id"] for row in chosen})

    def test_draft_is_never_selected(self):
        chosen = select_items(self.items, limit=10, rng=random.Random(1))
        self.assertNotIn(6, {row["id"] for row in chosen})

    def test_level_filter_uses_adaptive_skill_level(self):
        levels = [{"skill": "vocabulary", "cefr_level": "B2"}]
        chosen = select_items(self.items, skill_levels=levels, limit=10, rng=random.Random(1))
        self.assertNotIn(1, {row["id"] for row in chosen})

    def test_new_learner_uses_lowest_level_available_for_each_skill(self):
        catalogue = [
            {"id": 20, "item_type": "word", "title": "B1 word", "translation": "слово", "level": "B1", "status": "published"},
            {"id": 21, "item_type": "phrase", "title": "B2 phrase", "translation": "фраза", "level": "B2", "status": "published"},
            {"id": 22, "item_type": "grammar", "title": "C1 grammar", "body": "Choose", "level": "C1", "status": "published"},
        ]
        chosen = select_items(catalogue, skill_levels=[], limit=10, rng=random.Random(4))
        self.assertEqual({row["id"] for row in chosen}, {20, 21, 22})

    def test_choices_are_unique_and_include_answer(self):
        choices = make_choices(self.items[0], self.items, rng=random.Random(2))
        self.assertIn("понять", choices)
        self.assertEqual(len(choices), len({value.casefold() for value in choices}))

    def test_due_queue_keeps_only_arrived_reviews(self):
        items = [
            {"id": 10, "item_type": "word", "title": "future", "translation": "будущее", "level": "A1", "status": "published"},
            {"id": 11, "item_type": "word", "title": "due", "translation": "срок", "level": "C2", "status": "published"},
            {"id": 12, "item_type": "phrase", "title": "soon", "translation": "скоро", "level": "A1", "status": "published"},
            {"id": 13, "item_type": "word", "title": "draft", "translation": "черновик", "level": "A1", "status": "draft"},
        ]
        progress = [
            {"item_id": 10, "next_review": "2999-01-01T00:00:00+00:00"},
            {"item_id": 11, "next_review": "2000-01-01T00:00:00+00:00"},
            {"item_id": 12, "in_mistakes_pool": True, "next_review": "2999-01-01T00:00:00+00:00"},
            {"item_id": 13, "next_review": "2000-01-01T00:00:00+00:00"},
        ]
        levels = [{"skill": "vocabulary", "cefr_level": "A1"}]
        chosen = select_items(
            items, skill_levels=levels, progress=progress, limit=10,
            session_type="due", rng=random.Random(1),
        )
        self.assertEqual([row["id"] for row in chosen], [11])

    def test_mistakes_queue_keeps_only_mistake_pool(self):
        items = [
            {"id": 10, "item_type": "word", "title": "clean", "translation": "чисто", "level": "A1", "status": "published"},
            {"id": 11, "item_type": "grammar", "title": "error", "body": "Choose", "level": "B2", "status": "published"},
            {"id": 12, "item_type": "word", "title": "due only", "translation": "срок", "level": "A1", "status": "published"},
        ]
        progress = [
            {"item_id": 10, "in_mistakes_pool": False, "next_review": "2000-01-01T00:00:00+00:00"},
            {"item_id": 11, "in_mistakes_pool": 1, "next_review": "2999-01-01T00:00:00+00:00"},
            {"item_id": 12, "in_mistakes_pool": "yes"},
        ]
        chosen = select_items(items, progress=progress, limit=10, session_type="mistakes", rng=random.Random(1))
        self.assertEqual({row["id"] for row in chosen}, {11, 12})

    def test_review_queues_are_empty_without_matching_progress(self):
        items = [
            {"id": 10, "item_type": "word", "title": "new", "translation": "новый", "level": "A1", "status": "published"},
        ]
        self.assertEqual(select_items(items, progress=[], session_type="due"), [])
        self.assertEqual(select_items(items, progress=[], session_type="mistakes"), [])

    def test_due_and_mistake_items_are_prioritized(self):
        items = [
            {"id": 10, "item_type": "word", "title": "future", "translation": "будущее", "level": "A1", "status": "published"},
            {"id": 11, "item_type": "word", "title": "due", "translation": "срок", "level": "A1", "status": "published"},
        ]
        progress = [
            {"item_id": 10, "mastery_score": 80, "total_attempts": 5, "next_review": "2999-01-01T00:00:00+00:00"},
            {"item_id": 11, "mastery_score": 10, "total_attempts": 2, "in_mistakes_pool": True, "next_review": "2000-01-01T00:00:00+00:00"},
        ]
        chosen = select_items(items, progress=progress, limit=1, rng=random.Random(5))
        self.assertEqual(chosen[0]["id"], 11)

    def test_adaptive_level_requires_enough_evidence(self):
        level, confidence, count = estimate_skill_level("A1", [True] * 5)
        self.assertEqual(level, "A1")
        self.assertEqual(confidence, 0.0)
        self.assertEqual(count, 5)

    def test_adaptive_level_promotes_after_strong_results(self):
        level, confidence, count = estimate_skill_level("B1", [True] * 9 + [False])
        self.assertEqual(level, "B2")
        self.assertEqual(confidence, 50.0)
        self.assertEqual(count, 10)

    def test_adaptive_level_demotes_after_weak_results(self):
        level, _, _ = estimate_skill_level("B1", [True] * 4 + [False] * 6)
        self.assertEqual(level, "A2")

    def test_item_skill_and_prompt(self):
        self.assertEqual(skill_for_item(self.items[2]), "listening")
        self.assertEqual(item_prompt(self.items[2]), "Listen to the announcement")


if __name__ == "__main__":
    unittest.main()
