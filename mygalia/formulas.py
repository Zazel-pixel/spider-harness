"""Bounded parser and evaluator for a static subset of OOXML formula syntax."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from decimal import Context, Decimal, DecimalException, DivisionByZero, InvalidOperation, Overflow, Underflow, localcontext
import re


MAX_FORMULA_BYTES = 4096
MAX_TOKENS = 512
MAX_DEPTH = 48
MAX_RANGE_CELLS = 4096
MAX_CELL_READS = 16_384
MAX_ARGUMENTS = 65
_MAX_ROW = 1_048_576
_MAX_COLUMN = 16_384
_MAX_EXPONENT = 308
_MAX_DIGITS = 128
_DECIMAL_CONTEXT = Context(prec=34, Emin=-_MAX_EXPONENT, Emax=_MAX_EXPONENT,
                           traps=[DivisionByZero, InvalidOperation, Overflow, Underflow])
_INVALID_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")
_CELL = r"\$?[A-Za-z]{1,3}\$?[0-9]+"
_ADDRESS = re.compile(r"\$?([A-Za-z]{1,3})\$?([1-9][0-9]{0,6})\Z")
_NUMERIC = r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?"
_NAME = r"(?:[^\W\d_]|_)[\w.]*"
_TOKEN = re.compile(r'''(?P<space>[ \t\r\n]+)|(?P<string>"(?:[^"]|"")*")|'''
                    rf"(?P<sheet>'(?:[^']|'')*')|(?P<cell>{_CELL})(?![\w.])|"
                    rf"(?P<number>{_NUMERIC})|(?P<name>{_NAME})|(?P<symbol><=|>=|<>|[+*/(),:!<=>-])")
_PRECEDENCE = {"=": 1, "<>": 1, "<": 1, "<=": 1, ">": 1, ">=": 1, "+": 2, "-": 2, "*": 3, "/": 3}


class FormulaError(ValueError):
    """The expression cannot be accepted by the bounded Excel subset."""


type Scalar = Decimal | str | bool | None
type CellValue = int | float | Scalar


@dataclass(frozen=True, slots=True)
class _Reference:
    sheet: str | None
    row: int
    column: int


@dataclass(frozen=True, slots=True)
class _Rectangle:
    sheet: str | None
    row: int
    column: int
    height: int
    width: int

    @property
    def shape(self):
        return (self.height, self.width)

    def offsets(self):
        for row in range(self.height):
            for column in range(self.width):
                yield row, column


@dataclass(frozen=True, slots=True)
class _Unary:
    operator: str
    argument: _Expression


@dataclass(frozen=True, slots=True)
class _Binary:
    operator: str
    left: _Expression
    right: _Expression


@dataclass(frozen=True, slots=True)
class _Call:
    name: str
    arguments: tuple[_Expression, ...]


type _Expression = _Reference | _Rectangle | _Unary | _Binary | _Call | Scalar


@dataclass(frozen=True, slots=True)
class Formula:
    source: str
    _body: _Expression


def _lex(source):
    position = 0
    tokens = []
    while position < len(source):
        match = _TOKEN.match(source, position)
        if match is None:
            raise FormulaError(f"Unsupported formula syntax at position {position + 1}")
        if match.lastgroup != "space":
            tokens.append((match.lastgroup, match[0]))
            if len(tokens) > MAX_TOKENS:
                raise FormulaError("Formula has too many tokens")
        position = match.end()
    return [*tokens, ("end", "")]


def _sheet_name(name):
    if (not isinstance(name, str) or not name or len(name) > 31 or _INVALID_XML.search(name)
            or re.search(r"[\[\]:*?/\\\x00-\x1f]", name)):
        raise FormulaError("Use an internal worksheet name")
    return name


def _address(row, column):
    letters = ""
    while column:
        column, digit = divmod(column - 1, 26)
        letters = chr(ord("A") + digit) + letters
    return f"{letters}{row}"


def _reference(sheet, token):
    match = _ADDRESS.fullmatch(token)
    if match is None:
        raise FormulaError("Invalid A1 cell reference")
    letters, digits = match.groups()
    row, column = int(digits), 0
    for letter in letters.upper():
        column = column * 26 + ord(letter) - ord("A") + 1
    if row > _MAX_ROW or column > _MAX_COLUMN:
        raise FormulaError("A1 reference is outside the worksheet")
    return _Reference(sheet, row, column)


def _rectangle(expression):
    if isinstance(expression, _Reference):
        return _Rectangle(expression.sheet, expression.row, expression.column, 1, 1)
    if isinstance(expression, _Rectangle):
        return expression
    raise FormulaError("SUMIFS ranges must be static A1 references or rectangles")


def _scalar(expression):
    if isinstance(expression, _Rectangle):
        raise FormulaError("Ranges are only supported as SUM and SUMIFS range arguments")
    return expression


def _call(name, arguments):
    if name == "IF":
        if len(arguments) not in {2, 3}:
            raise FormulaError("IF expects two or three arguments")
        for argument in arguments:
            _scalar(argument)
    elif name == "SUMIFS":
        if len(arguments) < 3 or len(arguments) % 2 == 0:
            raise FormulaError("SUMIFS expects a sum range followed by range and criterion pairs")
        shape = _rectangle(arguments[0]).shape
        for value_range, condition in zip(arguments[1::2], arguments[2::2], strict=True):
            if _rectangle(value_range).shape != shape:
                raise FormulaError("SUMIFS ranges must have the same rectangular shape")
            _scalar(condition)
            if isinstance(condition, str):
                _criterion(condition)
    return _Call(name, tuple(arguments))


class _Parser:
    def __init__(self, source):
        self.tokens = _lex(source)
        self.index = 0

    def accept(self, symbol):
        if self.tokens[self.index] == ("symbol", symbol):
            self.index += 1
            return True
        return False

    def expect(self, symbol):
        if not self.accept(symbol):
            raise FormulaError(f"Expected {symbol!r} in formula")

    def expression(self, precedence=0, depth=1):
        if depth > MAX_DEPTH:
            raise FormulaError("Formula is nested too deeply")
        left = self.primary(depth)
        while True:
            kind, operator = self.tokens[self.index]
            level = _PRECEDENCE.get(operator, -1) if kind == "symbol" else -1
            if level < precedence:
                return left
            self.index += 1
            right = self.expression(level + 1, depth + 1)
            left = _Binary(operator, _scalar(left), _scalar(right))

    def cell(self):
        kind, token = self.tokens[self.index]
        sheet = None
        if kind in {"sheet", "name", "cell"} and self.tokens[self.index + 1] == ("symbol", "!"):
            if kind != "sheet" and not re.fullmatch(_NAME, token):
                raise FormulaError("Invalid unquoted worksheet name")
            sheet = _sheet_name(token[1:-1].replace("''", "'") if kind == "sheet" else token)
            self.index += 2
            kind, token = self.tokens[self.index]
        if kind != "cell":
            raise FormulaError("Expected an A1 cell reference")
        self.index += 1
        return _reference(sheet, token)

    def cell_or_range(self):
        first = self.cell()
        if not self.accept(":"):
            return first
        last = self.cell()
        if last.sheet is not None and (first.sheet is None or first.sheet.casefold() != last.sheet.casefold()):
            raise FormulaError("A range cannot span worksheets")
        height, width = abs(last.row - first.row) + 1, abs(last.column - first.column) + 1
        if height * width > MAX_RANGE_CELLS:
            raise FormulaError("Formula range exceeds its cell limit")
        return _Rectangle(first.sheet, min(first.row, last.row), min(first.column, last.column), height, width)

    def primary(self, depth):
        kind, token = self.tokens[self.index]
        if kind == "symbol" and token in {"+", "-"}:
            self.index += 1
            return _Unary(token, _scalar(self.expression(4, depth + 1)))
        if self.accept("("):
            value = self.expression(depth=depth + 1)
            self.expect(")")
            return value
        if kind in {"cell", "sheet"} or (kind == "name" and self.tokens[self.index + 1] == ("symbol", "!")):
            return self.cell_or_range()
        self.index += 1
        if kind == "number":
            return _number_literal(token)
        if kind == "string":
            return token[1:-1].replace('""', '"')
        if kind == "name":
            name = token.upper()
            if name in {"TRUE", "FALSE"}:
                if self.accept("("):
                    self.expect(")")
                return name == "TRUE"
            if name in {"SUM", "SUMIFS", "IF"}:
                self.expect("(")
                arguments = [self.expression(depth=depth + 1)]
                while self.accept(","):
                    if len(arguments) >= MAX_ARGUMENTS:
                        raise FormulaError("Formula function has too many arguments")
                    arguments.append(self.expression(depth=depth + 1))
                self.expect(")")
                return _call(name, arguments)
        raise FormulaError("Unsupported formula value, function, or name")


def _check_tree_depth(expression):
    pending = [(expression, 1)]
    while pending:
        node, depth = pending.pop()
        if depth > MAX_DEPTH:
            raise FormulaError("Formula is nested too deeply")
        if isinstance(node, _Unary):
            pending.append((node.argument, depth + 1))
        elif isinstance(node, _Binary):
            pending.extend(((node.left, depth + 1), (node.right, depth + 1)))
        elif isinstance(node, _Call):
            pending.extend((argument, depth + 1) for argument in node.arguments)


def compile_formula(expression: str) -> Formula:
    """Compile an optional-leading-`=` formula while preserving its OOXML source."""
    if (not isinstance(expression, str) or len(expression) > MAX_FORMULA_BYTES or _INVALID_XML.search(expression)
            or len(expression.encode()) > MAX_FORMULA_BYTES):
        raise FormulaError("Invalid or oversized formula expression")
    source = expression.strip().removeprefix("=").strip()
    parser = _Parser(source)
    body = _scalar(parser.expression())
    if parser.tokens[parser.index][0] != "end":
        raise FormulaError("Unexpected text after formula expression")
    _check_tree_depth(body)
    return Formula(source, body)


def _bounded_number(number):
    if not number.is_finite():
        raise FormulaError("Formula numbers must be finite")
    if number.is_zero():
        return Decimal(0)
    if abs(number.adjusted()) > _MAX_EXPONENT or len(number.as_tuple().digits) > _MAX_DIGITS:
        raise FormulaError("Formula number exceeds the numeric bounds")
    return number


def _number_literal(text):
    try:
        return _bounded_number(Decimal(text))
    except DecimalException as error:
        raise FormulaError("Invalid formula number") from error


def _cell_value(value):
    if value is None or type(value) is bool:
        return value
    if type(value) is str and len(value) <= MAX_FORMULA_BYTES and not _INVALID_XML.search(value):
        if len(value.encode()) <= MAX_FORMULA_BYTES:
            return value
    if type(value) is int and value.bit_length() <= 512:
        return _bounded_number(Decimal(value))
    if type(value) is float:
        return _number_literal(str(value))
    if type(value) is Decimal:
        return _bounded_number(value)
    raise FormulaError("A referenced cell has an unsupported value")


def _number(value):
    if value is None or type(value) is bool:
        return Decimal(int(value or 0))
    if type(value) is Decimal:
        return value
    if type(value) is str and re.fullmatch(rf"[+-]?{_NUMERIC}", value.strip()):
        return _number_literal(value.strip())
    raise FormulaError("Arithmetic requires numbers")


def _compare(operator, left, right):
    if left is None:
        left = {Decimal: Decimal(0), str: "", bool: False}.get(type(right))
    if right is None:
        right = {Decimal: Decimal(0), str: "", bool: False}.get(type(left))
    if type(left) is str and type(right) is str:
        left, right = left.casefold(), right.casefold()
    if operator == "=":
        return type(left) is type(right) and left == right
    if operator == "<>":
        return type(left) is not type(right) or left != right
    if type(left) is not type(right) or left is None:
        raise FormulaError("Ordered comparisons require compatible scalar types")
    if operator == "<":
        return left < right
    if operator == "<=":
        return left <= right
    if operator == ">":
        return left > right
    return left >= right


def _criterion(value):
    if type(value) is not str:
        return value, None
    if value.startswith(("<", ">")):
        raise FormulaError("SUMIFS supports equality criteria only")
    text = value.removeprefix("=")
    result = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "~" and index + 1 < len(text) and text[index + 1] in "*?~":
            index += 1
            char = text[index]
        elif char in "*?":
            raise FormulaError("SUMIFS does not support wildcard criteria")
        result.append(char)
        index += 1
    literal = "".join(result)
    numeric = None
    if re.fullmatch(rf"[+-]?{_NUMERIC}", literal.strip()):
        try:
            numeric = _number_literal(literal.strip())
        except FormulaError:
            pass
    return literal, numeric


def _matches(value, criterion):
    literal, numeric = criterion
    return _compare("=", value, literal) or (numeric is not None and type(value) is Decimal and value == numeric)


class _Evaluator:
    def __init__(self, sheet, read_cell):
        self.sheet = _sheet_name(sheet)
        self.read_cell = read_cell
        self.reads = 0

    def read(self, area, row=0, column=0):
        if self.reads >= MAX_CELL_READS:
            raise FormulaError("Formula exceeds its cell-read limit")
        self.reads += 1
        return _cell_value(self.read_cell(area.sheet or self.sheet, _address(area.row + row, area.column + column)))

    def values(self, area) -> Iterator[Scalar]:
        for row, column in area.offsets():
            yield self.read(area, row, column)

    def evaluate(self, expression):
        if isinstance(expression, _Reference):
            return self.read(expression)
        if isinstance(expression, _Unary):
            value = _number(self.evaluate(expression.argument))
            return -value if expression.operator == "-" else value
        if isinstance(expression, _Binary):
            left, right = self.evaluate(expression.left), self.evaluate(expression.right)
            if expression.operator in {"<", "<=", "=", "<>", ">=", ">"}:
                return _compare(expression.operator, left, right)
            left, right = _number(left), _number(right)
            if expression.operator == "+":
                return left + right
            if expression.operator == "-":
                return left - right
            if expression.operator == "*":
                return left * right
            return left / right
        if isinstance(expression, _Call):
            return self.call(expression.name, expression.arguments)
        return expression

    def call(self, name, arguments):
        if name == "IF":
            condition = self.evaluate(arguments[0])
            if type(condition) is str:
                raise FormulaError("IF requires a logical or numeric condition")
            if condition:
                return self.evaluate(arguments[1])
            return self.evaluate(arguments[2]) if len(arguments) == 3 else False
        total = Decimal(0)
        if name == "SUM":
            for argument in arguments:
                if isinstance(argument, (_Reference, _Rectangle)):
                    total += sum((value for value in self.values(_rectangle(argument)) if type(value) is Decimal), Decimal(0))
                else:
                    total += _number(self.evaluate(argument))
            return total
        sum_range = _rectangle(arguments[0])
        criteria = [(_rectangle(area), _criterion(self.evaluate(condition)))
                    for area, condition in zip(arguments[1::2], arguments[2::2], strict=True)]
        for row, column in sum_range.offsets():
            if all(_matches(self.read(area, row, column), condition) for area, condition in criteria):
                value = self.read(sum_range, row, column)
                if type(value) is Decimal:
                    total += value
        return total


def evaluate_formula(formula: Formula, sheet: str, read_cell: Callable[[str, str], CellValue]) -> Scalar:
    """Evaluate a compiled formula against current workbook values."""
    if not isinstance(formula, Formula) or not callable(read_cell):
        raise FormulaError("Evaluate a compiled formula with a cell reader")
    try:
        with localcontext(_DECIMAL_CONTEXT):
            value = _Evaluator(sheet, read_cell).evaluate(formula._body)
            return _cell_value(value)
    except DecimalException as error:
        raise FormulaError("Invalid or out-of-range formula arithmetic") from error
