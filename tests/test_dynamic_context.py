import unittest

from xagent.core.context.budget import Budget, ContextOverflow, estimate, fit


class BudgetTests(unittest.TestCase):
    def test_reserved_output(self):
        self.assertEqual(Budget(100, 100, 5).available("test", 20), 73)
        self.assertEqual(estimate({"type": "image_url", "url": "x" * 500000}), 1536)

    def test_drop_complete_layers_and_history(self):
        def render(history, **parts):
            return history + list(parts.values())

        result, stats = fit(render, ["x" * 100, "now"], {"memory_context": "y" * 100}, "now", 12)
        self.assertEqual(result, ["now", ""])
        self.assertEqual(stats["dropped"], ["memory_context", "history"])
        with self.assertRaises(ContextOverflow):
            fit(render, ["now"], {}, "now", 1)
