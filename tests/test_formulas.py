from decimal import Decimal
import unittest
from unittest.mock import patch

from mygalia import formulas
from mygalia.formulas import FormulaError, compile_formula, evaluate_formula


def calculate(expression, cells=None, *, sheet="Current"):
    values = {} if cells is None else cells
    return evaluate_formula(compile_formula(expression), sheet, lambda name, cell: values.get((name, cell)))


class FormulaTests(unittest.TestCase):
    def test_source_has_no_leading_equals_and_arithmetic_obeys_precedence(self):
        formula = compile_formula("  = -($a$1 + .5) * 2E+1 / 4  ")
        self.assertEqual(formula.source, "-($a$1 + .5) * 2E+1 / 4")
        self.assertEqual(evaluate_formula(formula, "Current", lambda *_: 1.5), Decimal(-10))
        self.assertEqual(calculate('2*-3 + (+"2.5")'), Decimal("-3.5"))

    def test_cells_resolve_sheet_names_and_absolute_or_relative_addresses(self):
        requests = []

        def read(sheet, address):
            requests.append((sheet, address))
            return 1

        formula = compile_formula("=current!$b3+'Team O''Brien'!c$4+$d$5+S1!XfD1048576")
        self.assertEqual(evaluate_formula(formula, "Scope", read), Decimal(4))
        self.assertEqual(requests, [("current", "B3"), ("Team O'Brien", "C4"), ("Scope", "D5"), ("S1", "XFD1048576")])

    def test_sum_normalizes_rectangles_and_ignores_nonnumeric_cell_data(self):
        values = {("Source", "A1"): 10, ("Source", "B1"): "9", ("Source", "A2"): False,
                  ("Source", "B2"): Decimal("2.5"), ("Current", "A1"): True}
        result = calculate('SuM(Source!B2:A1, A1, TRUE(), "2.5", A2)', values)
        self.assertEqual(result, Decimal(16))
        self.assertEqual(calculate("SUM(Source!A1:source!B2)", values), Decimal("12.5"))

    def test_sumifs_compares_casefolded_equality_and_has_aligned_rectangles(self):
        values = {
            ("Ledger", "A1"): "ÉTAT", ("Ledger", "A2"): "etat", ("Ledger", "A3"): "état", ("Ledger", "A4"): "État",
            ("Review", "B1"): True, ("Review", "B2"): True, ("Review", "B3"): False, ("Review", "B4"): True,
            ("Ledger", "C1"): Decimal("2.5"), ("Ledger", "C2"): 100, ("Ledger", "C3"): 300, ("Ledger", "C4"): "8",
            ("Current", "D1"): "=État", ("Current", "E1"): "A*B", ("Current", "F1"): 50,
        }
        self.assertEqual(calculate("SUMIFS(Ledger!C1:C4,Ledger!A1:A4,D1,'Review'!B1:B4,TRUE)", values), Decimal("2.5"))
        self.assertEqual(calculate('SUMIFS(F1,E1,"A~*B")', values), Decimal(50))
        self.assertEqual(calculate('SUMIFS(F1,Ledger!C1,"=2.5")', values), Decimal(50))

    def test_if_is_lazy_even_when_an_unchosen_branch_has_reads_or_arithmetic_errors(self):
        def never_read(*_args):
            self.fail("IF evaluated an unchosen branch")

        self.assertEqual(evaluate_formula(compile_formula('IF(1>=0,"a""b",A1/0)'), "Sheet", never_read), 'a"b')
        self.assertEqual(evaluate_formula(compile_formula("IF(0,SUM(A1:B2),2.75)"), "Sheet", never_read), Decimal("2.75"))
        self.assertIs(evaluate_formula(compile_formula("IF(FALSE,A1)"), "Sheet", never_read), False)

    def test_blank_and_logical_values_have_explicit_scalar_semantics(self):
        self.assertIsNone(calculate("$A1"))
        self.assertEqual(calculate("A1+TRUE"), Decimal(1))
        self.assertIs(calculate('A1=""'), True)
        self.assertIs(calculate("A1=0"), True)
        self.assertIs(calculate('"Finance"="FINANCE"'), True)
        self.assertIs(calculate('"1"<>1'), True)
        self.assertIs(calculate("2+1>=2-10"), True)

    def test_rejects_external_dynamic_nonscalar_and_invalid_excel_input(self):
        rejected = (
            "", "=", "=A0", "A0002", "XFE1", "XFD1048577", "SUM(A:A)", "1 +", "SUM(,1)", "SUM()", "1 2",
            "A1:A2", "1 + SUM(A1:A5):B2", "IF(TRUE,A1:A2,0)", "SUM(A1:Another!B2)", "SUM(First!A1:Second!B2)",
            "'[private.xlsx]Sheet1'!A1", "[elsewhere]Sheet1!A1", "'file:///home/data.xlsx'!A1", "SUM(Sheet1:Sheet3!A1)",
            'HYPERLINK("https://example.test","x")', 'WEBSERVICE("https://example.test")', 'INDIRECT("A1")',
            "=cmd|'external'!A1", "foo(1)", "_xlfn.SUM(1)", "@A1", "A1#", "{1,2}", "R1C1", "1^2", "1&2", "SUM(1;2)",
        )
        for expression in rejected:
            with self.subTest(expression=expression), self.assertRaises(FormulaError):
                compile_formula(expression)

    def test_rejects_invalid_sumifs_shapes_and_unsupported_criteria(self):
        for expression in (
            'SUMIFS(A1:B2,C1:C4,"ok")', 'SUMIFS(A1:A2,2,"ok")', 'SUMIFS(4,B1,"ok")',
            'SUMIFS(A1:A2,B1:B2,C1:C2)', 'SUMIFS(A1,B1)', 'SUMIFS(A1,B1,"ok",C1)',
            'SUMIFS(A1,B1,"<2")', 'SUMIFS(A1,B1,"<>x")', 'SUMIFS(A1,B1,"A?B")', 'SUMIFS(A1,B1,"A*")',
        ):
            with self.subTest(expression=expression), self.assertRaises(FormulaError):
                compile_formula(expression)
        with self.assertRaisesRegex(FormulaError, "wildcard"):
            calculate("SUMIFS(A1,B1,C1)", {("Current", "C1"): "x*"})

    def test_rejects_invalid_value_types_nonfinite_numbers_or_arithmetic(self):
        for value in (object(), [], {"k": 1}, complex(2), float("inf"), Decimal("NaN"), Decimal("1e309"), 2 ** 1000):
            with self.subTest(value=value), self.assertRaises(FormulaError):
                calculate("A1", {("Current", "A1"): value})
        for expression in ('"word"+1', 'IF("FALSE",1,2)', '"word">1', "1/0", "1E308*10"):
            with self.subTest(expression=expression), self.assertRaises(FormulaError):
                calculate(expression)

    def test_enforces_limits_on_text_tokens_depth_range_and_callback_reads(self):
        with self.assertRaisesRegex(FormulaError, "oversized"):
            compile_formula('"' + 'é' * (formulas.MAX_FORMULA_BYTES // 2) + '"')
        with self.assertRaisesRegex(FormulaError, "too many tokens"):
            compile_formula("+".join(["1"] * (formulas.MAX_TOKENS // 2 + 2)))
        for expression in ("(" * formulas.MAX_DEPTH + "1" + ")" * formulas.MAX_DEPTH,
                           "+".join(["1"] * (formulas.MAX_DEPTH + 1))):
            with self.subTest(expression=expression), self.assertRaisesRegex(FormulaError, "nested"):
                compile_formula(expression)
        with self.assertRaisesRegex(FormulaError, "range exceeds"):
            compile_formula(f"SUM(A1:B{formulas.MAX_RANGE_CELLS})")
        requests = []

        def read(sheet, cell):
            requests.append((sheet, cell))
            return 11

        with patch.object(formulas, "MAX_CELL_READS", 3), self.assertRaisesRegex(FormulaError, "cell-read"):
            evaluate_formula(compile_formula("SUM(A1:A4)"), "Scope", read)
        self.assertEqual(requests, [("Scope", "A1"), ("Scope", "A2"), ("Scope", "A3")])
