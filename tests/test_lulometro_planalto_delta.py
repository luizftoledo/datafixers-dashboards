import datetime as dt
import hashlib
import sqlite3
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import sync_lulometro_planalto_delta as m
import upsert_lulometro_to_d1 as d1


def record(suffix, text="alpha speech " * 30):
    url = "https://www.gov.br/planalto/pt-br/acompanhe-o-planalto/discursos-e-pronunciamentos/" + suffix
    return {
        "id": hashlib.sha1(url.encode()).hexdigest()[:20],
        "url": url, "source": "planalto", "type": "discurso",
        "president_slug": "luiz-inacio-lula-da-silva",
        "president": "Luiz Inacio Lula da Silva", "mandate": "Lula 3 (2023-)",
        "date": dt.date.today().isoformat(), "title": "Official speech",
        "location": "", "description": "", "text": text, "word_count": 60,
        "updated_at": "signature",
    }


class DeltaTest(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.row_factory = sqlite3.Row
        columns = ", ".join(
            k + (" TEXT PRIMARY KEY" if k == "id" else " INTEGER" if k == "word_count" else " TEXT")
            for k in m.FIELDS
        )
        self.conn.executescript(
            f"CREATE TABLE lulometro_records ({columns});"
            "CREATE VIRTUAL TABLE lulometro_fts USING fts5(title,description,text,"
            "content='lulometro_records',content_rowid='rowid');"
        )
        self.calls = []

    def fake_wrangler(self, arg, is_file=False):
        self.calls.append((arg, is_file))
        if is_file:
            self.conn.executescript(Path(arg).read_text())
            return [{"success": True, "results": []}]
        return [{"success": True, "results": [dict(r) for r in self.conn.execute(arg)]}]

    def hits(self, term):
        return self.conn.execute(
            "SELECT count(*) FROM lulometro_fts WHERE lulometro_fts MATCH ?", (term,)
        ).fetchone()[0]

    def test_roundtrip_and_injection(self):
        r = record("one")
        self.assertEqual(m.unpack(m.pack([r])), [r])
        with self.assertRaises(ValueError):
            m.pack([{**r, "url": "https://evil.example/"}])
        with self.assertRaises(ValueError):
            m.pack([{**r, "id": "a" * 20}])
        with self.assertRaises(ValueError):
            m.pack([{**r, "title": "Request rejected"}])

    def test_insert_update_and_idempotence(self):
        a = record("one")
        b = record("two", "unrelated speech " * 30)
        with patch.object(d1, "wrangler_exec", self.fake_wrangler):
            m.receive(m.pack([a, b]))
            self.assertEqual(self.hits("alpha"), 1)
            self.assertEqual(self.hits("unrelated"), 1)
            self.assertEqual(len(self.calls), 4)
            self.assertIn("WHERE id IN", self.calls[0][0])
            self.assertTrue(self.calls[-1][1])
            self.calls.clear()
            m.receive(m.pack([a, b]))
            self.assertEqual(len(self.calls), 1)
            self.calls.clear()
            m.receive(m.pack([{**a, "text": "changed speech " * 30, "updated_at": "new"}]))
            self.assertEqual(self.hits("alpha"), 0)
            self.assertEqual(self.hits("changed"), 1)
            self.assertEqual(self.hits("unrelated"), 1)
            self.assertEqual(self.conn.execute("select count(*) from lulometro_records").fetchone()[0], 2)
            self.assertEqual(len(self.calls), 4)

    def test_existing_fts_variant_without_description(self):
        self.conn.execute("DROP TABLE lulometro_fts")
        self.conn.execute("CREATE VIRTUAL TABLE lulometro_fts USING fts5(title,president,text,content='lulometro_records',content_rowid='rowid')")
        r = record("variant")
        with patch.object(d1, "wrangler_exec", self.fake_wrangler):
            m.receive(m.pack([r]))
            self.assertEqual(self.hits("alpha"), 1)
            m.receive(m.pack([{**r, "text": "new speech " * 30, "updated_at": "new"}]))
            self.assertEqual(self.hits("alpha"), 0)
            self.assertEqual(self.hits("new"), 1)

    def test_unexpected_schema_refuses_before_write(self):
        self.conn.execute("DROP TABLE lulometro_fts")
        self.conn.execute("CREATE VIRTUAL TABLE lulometro_fts USING fts5(title,description,text)")
        with patch.object(d1, "wrangler_exec", self.fake_wrangler):
            with self.assertRaisesRegex(RuntimeError, "Unexpected FTS"):
                m.receive(m.pack([record("one")]))
        self.assertFalse(any(is_file for _, is_file in self.calls))


if __name__ == "__main__":
    unittest.main()
