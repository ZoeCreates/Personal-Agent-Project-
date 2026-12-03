import time
import unittest

from core.safe_math import CalculatorError, safe_eval
from core.tools import calculator


class SafeEvalTests(unittest.TestCase):
    def test_arithmetic(self):
        self.assertEqual(safe_eval("2 + 3 * 4"), 14)
        self.assertEqual(safe_eval("(2 + 3) * 4"), 20)
        self.assertEqual(safe_eval("7 // 2"), 3)
        self.assertEqual(safe_eval("7 % 3"), 1)
        self.assertEqual(safe_eval("-2 ** 2"), -4)
        self.assertAlmostEqual(safe_eval("1 / 3"), 1 / 3)

    def test_math_functions_and_constants(self):
        self.assertEqual(safe_eval("math.sqrt(16)"), 4.0)
        self.assertEqual(safe_eval("sqrt(16)"), 4.0)
        self.assertAlmostEqual(safe_eval("math.pi * 2"), safe_eval("tau"))
        self.assertEqual(safe_eval("factorial(5)"), 120)
        self.assertEqual(safe_eval("max(1, 5, 3)"), 5)
        self.assertEqual(safe_eval("round(2.567, 2)"), 2.57)

    def test_huge_results_are_refused_quickly(self):
        for expr in ("9**9**9", "10**100000", "2**5000 * 2**5000", "factorial(100000)"):
            start = time.monotonic()
            with self.assertRaises(CalculatorError, msg=expr):
                safe_eval(expr)
            self.assertLess(time.monotonic() - start, 0.5, expr)

    def test_large_but_reasonable_numbers_still_work(self):
        self.assertEqual(safe_eval("2 ** 1000"), 2 ** 1000)
        self.assertEqual(safe_eval("factorial(100)"), __import__("math").factorial(100))

    def test_python_internals_are_unreachable(self):
        for expr in (
            "().__class__.__base__.__subclasses__()",
            "math.__dict__",
            "__import__('os')",
            "open('/etc/passwd')",
            "'a' * 10",
            "[x for x in range(10)]",
            "(lambda: 1)()",
            "math.sqrt.__self__",
        ):
            with self.assertRaises(CalculatorError, msg=expr):
                safe_eval(expr)

    def test_too_long_expression(self):
        with self.assertRaises(CalculatorError):
            safe_eval("1+" * 200 + "1")


class CalculatorToolTests(unittest.TestCase):
    def test_returns_result_or_error_text(self):
        self.assertEqual(calculator("2 + 2"), "4")
        self.assertTrue(calculator("9**9**9").startswith("计算错误"))
        self.assertTrue(calculator("().__class__").startswith("计算错误"))


if __name__ == "__main__":
    unittest.main()
