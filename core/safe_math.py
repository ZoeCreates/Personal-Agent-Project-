"""Safe arithmetic for the calculator tool.

The expression is parsed into an AST and only numbers, arithmetic operators
and a fixed list of math functions are evaluated. Nothing else (attributes,
strings, comprehensions, lambdas, ...) is allowed, so the model cannot reach
Python internals the way it could with eval().

Sizes are checked before each expensive step, so an expression like 9**9**9
is refused right away instead of keeping a CPU busy.
"""

from __future__ import annotations

import ast
import math
import operator

MAX_EXPRESSION_LENGTH = 300
MAX_INT_BITS = 4096        # about 1,200 decimal digits
MAX_FACTORIAL = 1000


class CalculatorError(ValueError):
    pass


_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}


def _factorial(n):
    if not isinstance(n, int) or n < 0:
        raise CalculatorError("factorial 只接受非负整数")
    if n > MAX_FACTORIAL:
        raise CalculatorError(f"factorial 参数不能超过 {MAX_FACTORIAL}")
    return math.factorial(n)


_FUNCTIONS = {
    name: getattr(math, name)
    for name in (
        "sqrt", "exp", "log", "log10", "log2",
        "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
        "sinh", "cosh", "tanh",
        "floor", "ceil", "fabs", "hypot", "degrees", "radians",
        "pow",  # math.pow works on floats, so it overflows instead of hanging
    )
}
_FUNCTIONS.update({
    "factorial": _factorial,
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
})

_CONSTANTS = {"pi": math.pi, "e": math.e, "tau": math.tau}


def _check_int(value):
    if isinstance(value, int) and value.bit_length() > MAX_INT_BITS:
        raise CalculatorError("结果太大")
    return value


def _power(base, exponent):
    if isinstance(base, int) and isinstance(exponent, int) and exponent > 0:
        # Estimate the result size before computing it.
        if abs(base) > 1 and (abs(base).bit_length() - 1) * exponent > MAX_INT_BITS:
            raise CalculatorError("结果太大")
    return operator.pow(base, exponent)


def _eval(node):
    if isinstance(node, ast.Expression):
        return _eval(node.body)

    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise CalculatorError("只支持数字")
        return _check_int(node.value)

    if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
        left = _eval(node.left)
        right = _eval(node.right)
        if isinstance(node.op, ast.Pow):
            return _check_int(_power(left, right))
        return _check_int(_BIN_OPS[type(node.op)](left, right))

    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
        return _UNARY_OPS[type(node.op)](_eval(node.operand))

    if isinstance(node, ast.Name) and node.id in _CONSTANTS:
        return _CONSTANTS[node.id]

    # math.pi, math.e, math.tau (the old tool accepted the math. prefix)
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id == "math"
        and node.attr in _CONSTANTS
    ):
        return _CONSTANTS[node.attr]

    if isinstance(node, ast.Call) and not node.keywords:
        name = _function_name(node.func)
        if name in _FUNCTIONS:
            args = [_eval(arg) for arg in node.args]
            return _check_int(_FUNCTIONS[name](*args))
        raise CalculatorError(f"不支持的函数: {name or ast.unparse(node.func)}")

    raise CalculatorError(f"不支持的表达式: {ast.unparse(node)}")


def _function_name(func) -> str | None:
    if isinstance(func, ast.Name):
        return func.id
    if (
        isinstance(func, ast.Attribute)
        and isinstance(func.value, ast.Name)
        and func.value.id == "math"
    ):
        return func.attr
    return None


def safe_eval(expression: str):
    if len(expression) > MAX_EXPRESSION_LENGTH:
        raise CalculatorError(f"表达式太长（最多 {MAX_EXPRESSION_LENGTH} 个字符）")
    try:
        tree = ast.parse(expression.strip(), mode="eval")
    except SyntaxError as exc:
        raise CalculatorError(f"语法错误: {exc.msg}") from None
    return _eval(tree)
