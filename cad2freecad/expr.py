# SPDX-License-Identifier: LGPL-2.1-or-later
"""Parameter expressions: parse, evaluate, and translate to FreeCAD's language.

Two input dialects share one grammar: CADIR's neutral text (``40[mm] + $0``) and
the vendor's own text (``18.1 mm + ( 9.1 / 2 )``), in which a bare number takes the
document's default unit where a length or an angle is needed. FreeCAD rejects such a
mixed sum, so the translation writes the implied unit out.

`$n` is the n-th parameter the expression refers to. Canonical units: mm, radian.
"""

import math
import re

LENGTH = {"nm": 1e-6, "um": 1e-3, "mm": 1.0, "cm": 10.0, "m": 1000.0, "km": 1e6,
          "in": 25.4, "ft": 304.8, "yd": 914.4, "mi": 1609344.0}
ANGLE = {"rad": 1.0, "deg": math.pi / 180, "grad": math.pi / 200,
         "arcmin": math.pi / 10800, "arcsec": math.pi / 648000, "rev": 2 * math.pi}
FREECAD_UNIT = {"grad": "gon", "arcmin": "M", "arcsec": "AS"}
CONSTANTS = {"pi": math.pi, "e": math.e}
FUNCTIONS = {
    "sin": math.sin, "cos": math.cos, "tan": math.tan, "asin": math.asin, "acos": math.acos,
    "atan": math.atan, "atan2": math.atan2, "sqrt": math.sqrt, "abs": abs, "exp": math.exp,
    "ln": math.log, "log10": math.log10, "min": min, "max": max, "floor": math.floor,
    "ceil": math.ceil, "round": lambda v: math.floor(v + 0.5), "trunc": math.trunc,
    "mod": math.fmod, "sign": lambda v: (v > 0) - (v < 0),
}
FREECAD_FUNCTION = {"ln": "log"}
NONE = (0, 0)  # (length exponent, angle exponent)


class ExprError(ValueError):
    pass


TOKEN = re.compile(r"\s*(?:(?P<num>\d+\.?\d*(?:[eE][-+]?\d+)?|\.\d+(?:[eE][-+]?\d+)?)"
                   r"|(?P<ref>\$\d+)|(?P<name>[A-Za-z_]\w*)|(?P<op>==|!=|<=|>=|[-+*/^(),;\[\]<>]))")


def _tokens(text):
    out, i = [], 0
    text = text.rstrip()
    while i < len(text):
        m = TOKEN.match(text, i)
        if not m:
            raise ExprError("cannot read %r at %d" % (text, i))
        out.append((m.lastgroup, m.group(m.lastgroup)))
        i = m.end()
    return out


class _Parser:
    def __init__(self, text):
        self.t = _tokens(text)
        self.i = 0

    def peek(self):
        return self.t[self.i] if self.i < len(self.t) else (None, None)

    def take(self, *values):
        kind, v = self.peek()
        if kind is not None and (not values or v in values):
            self.i += 1
            return v
        return None

    def need(self, value):
        if self.take(value) is None:
            raise ExprError("expected %r" % value)

    def parse(self):
        node = self.compare()
        if self.i != len(self.t):
            raise ExprError("unexpected %r" % (self.peek()[1],))
        return node

    def compare(self):
        a = self.sum()
        op = self.take("==", "!=", "<", "<=", ">", ">=")
        return ("cmp", op, a, self.sum()) if op else a

    def sum(self):
        a = self.product()
        while True:
            op = self.take("+", "-")
            if not op:
                return a
            a = ("bin", op, a, self.product())

    def product(self):
        a = self.unary()
        while True:
            op = self.take("*", "/")
            if not op:
                return a
            a = ("bin", op, a, self.unary())

    def unary(self):
        if self.take("-"):
            return ("neg", self.unary())
        if self.take("+"):
            return self.unary()
        a = self.atom()
        return ("bin", "^", a, self.unary()) if self.take("^") else a

    def atom(self):
        kind, v = self.peek()
        if kind == "num":
            self.i += 1
            return ("num", float(v), self.unit())
        if kind == "ref":
            self.i += 1
            return ("ref", int(v[1:]))
        if self.take("("):
            a = self.compare()
            self.need(")")
            return a
        if kind == "name":
            self.i += 1
            if self.take("("):
                args = [self.compare()]
                while self.take(",", ";"):
                    args.append(self.compare())
                self.need(")")
                if v.lower() == "if" and len(args) == 3:
                    return ("if",) + tuple(args)
                if v.lower() not in FUNCTIONS:
                    raise ExprError("unknown function %s" % v)
                return ("call", v.lower(), args)
            if v.lower() in CONSTANTS:
                return ("const", v.lower())
            raise ExprError("unknown name %s" % v)
        raise ExprError("unexpected end" if kind is None else "unexpected %r" % v)

    def unit(self):
        if self.take("["):
            parts = []
            sign = 1
            while True:
                kind, s = self.peek()
                if kind != "name" or (s not in LENGTH and s not in ANGLE):
                    raise ExprError("unsupported unit %r" % s)
                self.i += 1
                p = 1
                if self.take("^"):
                    neg = self.take("-")
                    p = int(float(self.take())) * (-1 if neg else 1)
                parts.append((s, p * sign))
                op = self.take("*", "/")
                if not op:
                    break
                sign = 1 if op == "*" else -1
            self.need("]")
            return tuple(parts)
        kind, s = self.peek()
        if kind == "name" and (s in LENGTH or s in ANGLE):
            # A name directly followed by "(" would be a function, not a unit.
            if self.i + 1 >= len(self.t) or self.t[self.i + 1][1] != "(":
                self.i += 1
                return ((s, 1),)
        return ()


def parse(text):
    return _Parser(text).parse()


def _unit_dim(unit):
    return (sum(p for s, p in unit if s in LENGTH), sum(p for s, p in unit if s in ANGLE))


def _unit_factor(unit):
    f = 1.0
    for s, p in unit:
        f *= (LENGTH.get(s) or ANGLE.get(s)) ** p
    return f


def _default_unit(dim, length_unit, angle_unit):
    """The unit an author means by a bare number where `dim` is needed."""
    if dim == (1, 0):
        return ((length_unit, 1),)
    if dim == (0, 1):
        return ((angle_unit, 1),)
    raise ExprError("no default unit for dimension %s" % (dim,))


def compile_expr(text, refs, want, length_unit="mm", angle_unit="deg"):
    """Compile `text`. `refs` is [(value, dimension, freecad text)]; `want` the wanted
    dimension. Returns (value in canonical units, FreeCAD expression text)."""

    def coerce(node, dim):
        """Give a bare number the document's default unit where a sum needs one."""
        v, d, s = node
        if d == dim:
            return node
        if d == NONE:
            u = _default_unit(dim, length_unit, angle_unit)
            return (v * _unit_factor(u), dim, "(%s) * 1 %s" % (s, _unit_text(u)))
        raise ExprError("units do not match")

    def same(a, b):
        if a[1] == NONE:
            return coerce(a, b[1]), b
        return a, coerce(b, a[1])

    def go(n):
        k = n[0]
        if k == "num":
            return (n[1] * _unit_factor(n[2]), _unit_dim(n[2]), _number(n[1]) + (" " + _unit_text(n[2]) if n[2] else ""))
        if k == "const":
            return (CONSTANTS[n[1]], NONE, n[1])
        if k == "ref":
            if n[1] >= len(refs):
                raise ExprError("reference out of range")
            return refs[n[1]]
        if k == "neg":
            v, d, s = go(n[1])
            return (-v, d, "-(%s)" % s)
        if k == "bin":
            a, b = go(n[2]), go(n[3])
            op = n[1]
            if op in "+-":
                a, b = same(a, b)
                return (a[0] + b[0] if op == "+" else a[0] - b[0], a[1], "(%s %s %s)" % (a[2], op, b[2]))
            if op == "*":
                return (a[0] * b[0], (a[1][0] + b[1][0], a[1][1] + b[1][1]), "(%s * %s)" % (a[2], b[2]))
            if op == "/":
                if b[0] == 0:
                    raise ExprError("division by zero")
                return (a[0] / b[0], (a[1][0] - b[1][0], a[1][1] - b[1][1]), "(%s / (%s))" % (a[2], b[2]))
            if b[1] != NONE:
                raise ExprError("an exponent has a unit")
            return (a[0] ** b[0], (a[1][0] * b[0], a[1][1] * b[0]), "((%s) ^ (%s))" % (a[2], b[2]))
        if k == "cmp":
            a, b = same(go(n[2]), go(n[3]))
            v = {"==": a[0] == b[0], "!=": a[0] != b[0], "<": a[0] < b[0], "<=": a[0] <= b[0],
                 ">": a[0] > b[0], ">=": a[0] >= b[0]}[n[1]]
            return (float(v), NONE, "%s %s %s" % (a[2], n[1], b[2]))
        if k == "if":
            c = go(n[1])
            a, b = same(go(n[2]), go(n[3]))
            return (a[0] if c[0] else b[0], a[1], "((%s) ? (%s) : (%s))" % (c[2], a[2], b[2]))
        if k == "call":
            return call(n[1], [go(a) for a in n[2]])
        raise ExprError("unsupported node %s" % k)

    def call(name, args):
        fc = FREECAD_FUNCTION.get(name, name)
        if name in ("sin", "cos", "tan"):
            args = [coerce(args[0], (0, 1))]
            dim = NONE
        elif name in ("asin", "acos", "atan", "atan2"):
            dim = (0, 1)
            if name != "atan2" and args[0][1] != NONE:
                raise ExprError("%s needs a plain number" % name)
        elif name == "sqrt":
            dim = (args[0][1][0] / 2, args[0][1][1] / 2)
        elif name in ("min", "max", "mod"):
            for i in range(1, len(args)):
                args[0], args[i] = same(args[0], args[i])
            dim = args[0][1]
        elif name in ("abs",):
            dim = args[0][1]
        elif name == "sign":
            v = args[0]
            zero = "0" + (" mm" if v[1] == (1, 0) else " deg" if v[1] == (0, 1) else "")
            return (float(FUNCTIONS[name](v[0])), NONE,
                    "((%s) > %s ? 1 : ((%s) < %s ? -1 : 0))" % (v[2], zero, v[2], zero))
        elif name in ("floor", "ceil", "round", "trunc"):
            # The source rounds in its own unit, which is not recorded: only plain numbers are safe.
            if args[0][1] != NONE:
                raise ExprError("rounding a value that has a unit")
            dim = NONE
        else:
            if any(a[1] != NONE for a in args):
                raise ExprError("%s needs a plain number" % name)
            dim = NONE
        return (float(FUNCTIONS[name](*[a[0] for a in args])), dim, "%s(%s)" % (fc, "; ".join(a[2] for a in args)))

    try:
        v, d, s = coerce(go(parse(text)), want) if want is not None else go(parse(text))
    except (OverflowError, TypeError, ValueError) as e:
        raise ExprError(str(e))
    return v, _strip(s)


def _strip(s):
    """Drop one redundant outer pair of brackets."""
    if s.startswith("(") and s.endswith(")"):
        depth = 0
        for i, c in enumerate(s):
            depth += (c == "(") - (c == ")")
            if depth == 0 and i < len(s) - 1:
                return s
        return s[1:-1]
    return s


def _number(v):
    return repr(int(v)) if v == int(v) and abs(v) < 1e15 else repr(v)


def _unit_text(unit):
    return "*".join(FREECAD_UNIT.get(s, s) + ("^%d" % p if p != 1 else "") for s, p in unit)


def is_plain(text):
    """True where the text is one number with a unit: editing the property is enough."""
    try:
        n = parse(text)
    except ExprError:
        return False
    while n[0] == "neg":
        n = n[1]
    return n[0] == "num"
