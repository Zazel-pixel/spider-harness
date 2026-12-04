import json
import os
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mygalia import cocoon
from mygalia.harness import Harness, Verification
from mygalia.models import Frontier, Usage
from mygalia.sandbox import CommandResult
from mygalia.workers import OllamaBridge, WorkerReport
from mygalia.workspace import Workspace


class WorkspaceTableCocoonTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.parent = Path(temporary.name)
        self.root = self.parent / "workspace"
        self.root.mkdir()
        self.workspace = Workspace(self.root)
        self.redactor = cocoon.CocoonRedactor()

    def table(self, name, contents):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(contents.encode())
        return path

    def test_numbered_text_inspection_masks_labels_and_restores_an_edit(self):
        original = "Dossier fictif\r\nClient: Arielle Exemplaire\r\nAdresse: 17 rue des Lanternes\r\n"
        expected = original.replace("Client:", "Client vérifié:").encode()
        case = self

        class Frontier:
            input_bytes = 8000

            def __init__(self):
                self.usage = Usage()

            def call(self, _system, prompt, **_kwargs):
                self.usage.calls += 1
                if self.usage.calls == 1:
                    case.assertNotIn("Arielle Exemplaire", prompt)
                    return json.dumps({"action": "inspect", "items": [{"kind": "read", "path": "contacts.txt", "start": 2}]})
                if self.usage.calls == 2:
                    observation = json.loads(prompt)["observation"]
                    case.assertIn("contacts.txt: Lines 2-3 of 3.", observation)
                    case.assertNotIn("Arielle Exemplaire", observation)
                    case.assertNotIn("17 rue des Lanternes", observation)
                    aliases = re.search(r"(?m)^2: Client: (__COCOON_\w+__)\n3: Adresse: (__COCOON_\w+__)$", observation)
                    case.assertIsNotNone(aliases)
                    case.assertNotEqual(*aliases.groups())
                    name = aliases[1]
                    return json.dumps({"action": "change", "items": [{"path": "contacts.txt", "old": "Client: " + name,
                                                                      "new": "Client vérifié: " + name}]})
                return '{"action":"finish"}'

        workers = SimpleNamespace(run=lambda kind, *_args, **_kwargs: WorkerReport(kind, 0, {"files": []}, Usage()))
        for mode in ("partial", "full"):
            with self.subTest(mode=mode):
                path = self.table("contacts.txt", original)
                sandbox = SimpleNamespace(run=lambda *_args, **_kwargs: CommandResult(int(path.read_bytes() != expected), "check"))
                report = Harness(sandbox, Frontier(), workers, max_calls=4, profile="enterprise", cocoon=mode,
                                 worker_policy="none").run(self.root, "Ajoute une marque de vérification au dossier.",
                                                           Verification(("check",)))
                self.assertEqual(report.status, "verified")
                self.assertEqual(path.read_bytes(), expected)

    def test_learns_explicit_columns_and_keeps_names_after_header_rename(self):
        table = self.table("tables/equipe.CSV", '\ufeff"Prénom";"Nom";"Rôle"\r\nÉloïse;D’Aulne;Pilote\r\n')
        self.table("contacts.tsv", 'Full Name\tAccount\n"Joël Le Goff"\tFortin\n')
        paths = ["tables/equipe.CSV", "contacts.tsv"]
        self.assertEqual(self.redactor.learn_workspace_tables(self.workspace, paths), 3)
        self.assertEqual(self.redactor.learn_workspace_tables(self.workspace, paths), 0)

        self.assertEqual(self.redactor.redacted_count, 3)
        revised = 'Responsable;Référent logistique;Rôle\r\nÉloïse;D’Aulne;Pilote\r\n'
        table.write_bytes(revised.encode())
        original = {"extrait": revised, "note": "Consulter Éloïse, D’Aulne et Joël Le Goff (Fortin)."}
        masked = self.redactor.mask(original)
        self.assertTrue(masked["extrait"].startswith("Responsable;Référent logistique;Rôle\r\n"))
        self.assertIn(";Pilote\r\n", masked["extrait"])
        self.assertIn("Fortin", masked["note"])
        for value in ("Éloïse", "D’Aulne", "Joël Le Goff"):
            self.assertNotIn(value, str(masked))
        self.assertEqual(self.redactor.restore(masked), original)

    def test_learned_names_keep_table_labels_but_mask_cells_and_plain_mentions(self):
        header = "Prénom;Statut;Notes"
        content = header + "\nStatut;validé;contact@example.test\n"
        self.table("contacts.csv", content)
        self.redactor.learn_workspace_tables(self.workspace, ["contacts.csv"])

        original = {
            "complet": "contacts.csv\n" + content,
            "extrait": "Lines 1-2 of 2.\n1: " + header + "\n2: Statut;validé;contact@example.test",
            "record": {"Prénom": "Statut", "Statut": "validé", "Notes": "contact@example.test"},
            "nom": "Statut",
        }
        masked = self.redactor.mask(original)
        self.assertIn(header, masked["complet"])
        self.assertIn("1: " + header, masked["extrait"])
        self.assertEqual(masked["record"].keys(), original["record"].keys())
        self.assertEqual(masked["record"]["Prénom"], masked["nom"])
        self.assertNotIn("\nStatut;", masked["complet"])
        self.assertNotIn("2: Statut;", masked["extrait"])
        self.assertNotIn("contact@example.test", str(masked))
        self.assertEqual(self.redactor.restore(masked), original)

    def test_does_not_learn_from_ambiguous_names_or_lookalike_columns(self):
        self.table("catalogue.csv", "Nom,Name,Nom produit,Prénom du produit\nNacre,Corail,Éclat,Dune\n")
        self.table("factures.tsv", "Nom du compte\tCustomer Name\nMarée\tAurore Conseil\n")
        self.redactor.learn_workspace_tables(self.workspace, ["catalogue.csv", "factures.tsv"])
        original = "Nacre Corail Éclat Dune Marée Aurore Conseil"
        self.assertEqual(self.redactor.redacted_count, 0)
        self.assertEqual(self.redactor.mask_text(original), original)

    def test_plain_single_column_value_is_not_mistaken_for_a_header(self):
        self.table("contact.csv", "Prénom\nPrénom\n")
        self.redactor.learn_workspace_tables(self.workspace, ["contact.csv"])
        original = "contact.csv\nPrénom\nPrénom\n"
        masked = self.redactor.mask_text(original)
        self.assertTrue(masked.startswith("contact.csv\nPrénom\n"))
        self.assertEqual(masked.count("Prénom"), 1)
        self.assertNotIn("Prénom", self.redactor.mask_text("Prénom\n"))
        self.assertEqual(self.redactor.restore_text(masked), original)

    def test_respects_path_rules_and_regular_single_link_files(self):
        outside = self.parent / "other.csv"
        outside.write_text("First name\nÉmilien\n", encoding="utf-8")
        (self.root / "linked.csv").symlink_to(outside)
        os.link(outside, self.root / "hardlinked.csv")
        os.mkfifo(self.root / "unavailable.csv")
        self.table("credentials.csv", "Nom de famille\nForlane\n")
        self.table("nested/valid.csv", "Nom de famille\nAlbrune\n")
        self.redactor.learn_workspace_tables(self.workspace, [
            str(outside), "../other.csv", "linked.csv", "hardlinked.csv", "unavailable.csv", "credentials.csv",
            "nested/valid.csv",
        ])
        self.assertEqual(self.redactor.redacted_count, 1)
        self.assertEqual(self.redactor.mask_text("Émilien, Forlane"), "Émilien, Forlane")
        self.assertNotEqual(self.redactor.mask_text("Albrune"), "Albrune")

    def test_enforces_size_file_and_line_caps(self):
        self.table("huge.csv", "First name\nFantine\n" + "x" * (cocoon.MAX_TABLE_FILE_BYTES + 1))
        self.table("kept.csv", 'First name,Notes\nAgnès,normal\nBastien,"ligne longue\nsuite"\n')
        self.table("remaining.csv", "First name\nCélestin\n")
        with patch.object(cocoon, "MAX_TABLE_FILES", 2), patch.object(cocoon, "MAX_TABLE_ROWS", 2):
            self.redactor.learn_workspace_tables(self.workspace, ["huge.csv", "kept.csv", "remaining.csv"])
        self.assertEqual(self.redactor.redacted_count, 1)
        self.assertNotEqual(self.redactor.mask_text("Agnès"), "Agnès")
        unchanged = "Fantine, Bastien et Célestin"
        self.assertEqual(self.redactor.mask_text(unchanged), unchanged)

    def test_value_capacity_error_is_generic_and_learns_no_partial_table(self):
        self.table("table.csv", "First name\nAgnès\nBastien\n")
        with patch.object(cocoon, "MAX_PII_VALUES", 1):
            with self.assertRaisesRegex(cocoon.CocoonLimitError, "distinct-value limit") as raised:
                self.redactor.learn_workspace_tables(self.workspace, ["table.csv"])
        self.assertNotIn("table.csv", str(raised.exception))
        self.assertNotIn("Agnès", str(raised.exception))
        self.assertEqual(self.redactor.redacted_count, 0)

    def test_json_table_preserves_schema_and_original_escaped_text(self):
        raw = '[{"nom_complet": "M\\u00C9lina Augerol", "Statut": "REVUE", "montant": 451},\n'
        raw += ' {"nom_complet": "Statut", "Statut": "CALCULE", "montant": 720}]\n'
        self.table("assures.json", raw)
        self.redactor.learn_workspace_tables(self.workspace, ["assures.json"])
        original = {"evidence": "assures.json\n" + raw, "rows": json.loads(raw),
                    "note": "Consulter MÉlina Augerol, puis Statut."}
        masked = self.redactor.mask(original)
        self.assertNotIn("M\\u00C9lina Augerol", masked["evidence"])
        self.assertNotIn("MÉlina Augerol", masked["note"])
        self.assertEqual(masked["evidence"].count('"Statut":'), 2)
        self.assertNotIn('"nom_complet": "Statut"', masked["evidence"])
        self.assertEqual([row.keys() for row in masked["rows"]], [row.keys() for row in original["rows"]])
        self.assertEqual([row["montant"] for row in masked["rows"]], [451, 720])
        self.assertEqual(self.redactor.restore(masked), original)

    def test_json_escape_masking_preserves_surrounding_source_spelling(self):
        plain_email = "contact@example.invalid"
        raw_email = r"contact\u0040example.invalid"
        raw_phone = r"\u0028202\u0029 555-0146"
        raw = (r'{"note":"Pièce \uD83D\uDCE6\u0020' + raw_email + r'\tpuis fin",'
               r'"copie":"Annexe\u0020' + plain_email + '",'
               r'"telephone":"Tél. : ' + raw_phone + r'\nFin"}')
        masked = self.redactor.mask_text(raw)
        converted = json.loads(masked)
        note = re.fullmatch(r"Pièce 📦 (__COCOON_\w+__)\tpuis fin", converted["note"])
        copy = re.fullmatch(r"Annexe (__COCOON_\w+__)", converted["copie"])
        phone = re.fullmatch(r"Tél\. : (__COCOON_\w+__)\nFin", converted["telephone"])
        self.assertIsNotNone(note)
        self.assertIsNotNone(copy)
        self.assertIsNotNone(phone)
        self.assertEqual(masked, raw.replace(raw_email, note[1]).replace(plain_email, copy[1])
                         .replace(raw_phone, phone[1]))
        self.assertEqual(self.redactor.restore_text(masked), raw)

    def test_json_escape_masking_requires_valid_quotes_and_does_not_decode_twice(self):
        for raw in (r'uncited contact\u0040example.invalid',
                    r'{"contact":"contact\u0040example.invalid \q"}',
                    r'{"contact":"contact\\u0040example.invalid"}'):
            with self.subTest(raw=raw):
                self.assertEqual(self.redactor.mask_text(raw), raw)
        self.assertEqual(self.redactor.redacted_count, 0)
        self.assertNotIn("ordinary@example.invalid", self.redactor.mask_text("ordinary@example.invalid"))

        encoded = r'contact\u0040example.invalid'
        escaped = json.dumps({"contact": "contact@example.invalid"}).replace("@", r"\u0040")
        pair = [escaped, encoded]
        masked = self.redactor.mask(pair)
        self.assertNotIn(encoded, masked[0])
        self.assertEqual(masked[1], encoded)
        self.assertEqual(self.redactor.mask_text(encoded), encoded)
        self.assertEqual(self.redactor.restore(masked), pair)

    def test_json_escape_masking_uses_the_existing_atomic_alias_budget(self):
        raw = r'["first\u0040example.invalid","second\u0040example.invalid"]'
        with patch.object(cocoon, "MAX_PII_VALUES", 1):
            with self.assertRaisesRegex(cocoon.CocoonLimitError, "distinct-value limit"):
                self.redactor.mask_text(raw)
        self.assertEqual(self.redactor.redacted_count, 0)

    def test_learned_short_names_do_not_corrupt_unrelated_json_escapes(self):
        self.table("short.json", '[{"prenom":"n"},{"prenom":"t"}]')
        self.redactor.learn_workspace_tables(self.workspace, ["short.json"])
        raw = r'{"note":"Pièce\njointe\treçue", "prenom":"n", "courriel":"contact\u0040example.invalid"}'
        masked = self.redactor.mask_text(raw)
        row = json.loads(masked)
        self.assertEqual(row["note"], "Pièce\njointe\treçue")
        self.assertNotEqual(row["prenom"], "n")
        self.assertNotEqual(row["courriel"], "contact@example.invalid")
        self.assertEqual(self.redactor.restore_text(masked), raw)

    def test_json_learns_only_explicit_text_name_fields_in_top_level_records(self):
        self.table("assures.json", json.dumps([
            {"Nom de l’assuré": "Li", "nom produit": "Nacre", "notes": {"nom_complet": "Diane Odel"}},
            {"first_name": "Bo", "name": "Mirna"},
            {"nom_complet": ["Aline Mora"], "prenom_assure": 24},
            {"nom_complet": {"name": "Zoé Valois"}, "Name": "Amarante"},
        ], ensure_ascii=False))
        self.table("catalogue.json", '[{"name": "Corail", "nom_produit": "Éclat"}]')
        self.table("configuration.json", '{"clients":[{"nom_complet": "Gaëlle Ondine"}]}')
        self.assertEqual(self.redactor.learn_workspace_tables(self.workspace, [
            "assures.json", "catalogue.json", "configuration.json",
        ]), 3)
        for value in ("Li", "Bo", "Mirna"):
            self.assertNotEqual(self.redactor.mask_text(value), value)
        for value in ("Nacre", "Diane Odel", "Aline Mora", "Zoé Valois", "Amarante", "Corail", "Éclat", "Gaëlle Ondine"):
            self.assertEqual(self.redactor.mask_text(value), value)
        self.assertEqual(self.redactor.mask_text("Signal"), "Signal")

    def test_json_malformed_or_ambiguous_documents_do_not_learn_names(self):
        invalid = {
            "truncated.json": '[{"nom_complet": "Agnès Salica"}',
            "duplicates.json": '[{"nom_complet": "Agnès Salica", "nom_complet": "Nora Alvine"}]',
            "same_column.json": '[{"nom_complet": "Agnès Salica", "Nom complet": "Nora Alvine"}]',
            "generic.json": '[{"nom_complet": "Agnès Salica"}, 2]',
            "deep.json": "[" * 1024 + "0" + "]" * 1024,
        }
        for path, content in invalid.items():
            self.table(path, content)
        self.assertEqual(self.redactor.learn_workspace_tables(self.workspace, invalid), 0)
        literal = "Agnès Salica, Nora Alvine"
        self.assertEqual(self.redactor.mask_text(literal), literal)
        self.assertNotIn("alias@example.invalid", self.redactor.mask_text("alias@example.invalid"))

    def test_json_table_shares_the_file_budget_and_respects_row_and_column_bounds(self):
        self.table("large.json", '[{"full_name":"Nora Alvine","metadata":"' + 'x' * cocoon.MAX_TABLE_FILE_BYTES + '"}]')
        self.table("staff.json", '[{"full_name":"Adèle Milla"},{"full_name":"Mélia Chardon"}]')
        self.table("staff.csv", 'Full Name\nÉloïse Brune\n')
        self.table("wide.json", '[{"full_name":"Amélie Forst","a":0,"b":0}]')
        self.table("skip.json", '[{"full_name":"Diane Aurive"}]')
        with patch.object(cocoon, "MAX_TABLE_FILES", 4), patch.object(cocoon, "MAX_TABLE_ROWS", 1), \
             patch.object(cocoon, "MAX_TABLE_COLUMNS", 2):
            self.redactor.learn_workspace_tables(self.workspace, ("large.json", "staff.json", "wide.json", "skip.json",
                                                                 "staff.csv"))
        for name in ("Adèle Milla", "Éloïse Brune"):
            self.assertNotEqual(self.redactor.mask_text(name), name)
        for name in ("Nora Alvine", "Mélia Chardon", "Amélie Forst", "Diane Aurive"):
            self.assertEqual(self.redactor.mask_text(name), name)

    def test_json_names_reach_supervisor_and_worker_only_under_the_configured_transport_policy(self):
        name, email = "Liora Avelin", "liora@example.invalid"
        phone = "(202) 555-0146"
        raw = json.dumps([{"claimant_full_name": name, "email": email, "phone": phone, "ref": "D-123", "balance": 451}])
        raw = raw.replace("@", r"\u0040").replace("(202)", r"\u0028202\u0029") + "\n"
        contact = self.table("claims.json", raw)
        output = self.table("summary.txt", "Starter\n")
        check = SimpleNamespace(run=lambda *_args, **_kwargs: CommandResult(int(output.read_text() != raw), "check"))

        class FixtureWorkers:
            def run(worker_self, kind, _root, _instruction, **options):
                if kind == "tarantula":
                    with patch("socketserver.UnixStreamServer.__init__", return_value=None):
                        bridge = OllamaBridge(self.parent / "unused.sock", model="fixture", calls=1, context=8192,
                                              output=640, timeout=1, masker=options.get("masker"))
                    reply = bridge.dispatch({"messages": [{"role": "user", "content": raw}]})
                    output.write_text(reply["message"]["content"], encoding="utf-8")
                return WorkerReport(kind, 0, {"files": ["claims.json"]}, Usage())

        for mode, supervisor_masked, worker_masked in (("auto", True, False), ("partial", True, False),
                                                        ("full", True, True), ("false", False, False)):
            with self.subTest(mode=mode):
                output.write_text("Starter\n", encoding="utf-8")
                local_payloads, frontier_payloads = [], []

                def local_reply(_url, payload, **_kwargs):
                    local_payloads.append(payload)
                    return {"prompt_eval_count": 20, "eval_count": 15, "message": payload["messages"][0]}

                def supervisor_reply(_url, payload, **_kwargs):
                    frontier_payloads.append(payload)
                    return {"prompt_eval_count": 50, "eval_count": 3, "message": {"content": '{"action":"finish"}'}}

                with patch("mygalia.workers.http_json", side_effect=local_reply), \
                     patch("mygalia.models.http_json", side_effect=supervisor_reply):
                    frontier = Frontier("ollama", "fixture", input_bytes=8000)
                    report = Harness(check, frontier, FixtureWorkers(), max_calls=2, profile="enterprise",
                                     cocoon=mode).run(self.root, f"Vérifie le dossier de {name} via {email}.",
                                                      Verification(("verify",)))
                self.assertEqual(report.status, "verified")
                self.assertEqual(output.read_text(), raw)
                self.assertEqual(contact.read_text(), raw)
                self.assertEqual(len(local_payloads), 1)
                self.assertEqual(len(frontier_payloads), 1)
                for payloads, masked in ((frontier_payloads, supervisor_masked), (local_payloads, worker_masked)):
                    message = payloads[0]["messages"][-1]["content"]
                    if payloads is frontier_payloads:
                        patch_text = json.loads(message)["patch"]
                        record = re.search(r'(?m)^\+(\[\{[^\n]+\}\])$', patch_text)
                        self.assertIsNotNone(record)
                        message = record[1]
                    table_row, = json.loads(message)
                    for column, literal in (("claimant_full_name", name), ("email", email), ("phone", phone)):
                        self.assertEqual(table_row[column] != literal, masked)
                    self.assertEqual(table_row["ref"], "D-123")
                    self.assertEqual(table_row["balance"], 451)
                self.assertIn("D-123", json.dumps(local_payloads))
