import sqlite3
import tempfile
import unittest
from pathlib import Path

from portfolio_system.v2_audit import audit_project, render_markdown


class V2AuditTests(unittest.TestCase):
    def test_inventory_is_read_only_and_detects_empty_unified_tables(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            package = root / "portfolio_system"
            package.mkdir()
            (package / "sample.py").write_text(
                "from .other import value\n",
                encoding="utf-8",
            )
            (package / "other.py").write_text("value = 1\n", encoding="utf-8")
            (package / "server.py").write_text(
                'ROUTES = ["/api/health", "/api/v4/universe"]\n',
                encoding="utf-8",
            )
            db = root / "audit.db"
            conn = sqlite3.connect(db)
            conn.execute(
                "CREATE TABLE schema_version(version INTEGER, description TEXT)"
            )
            conn.execute("INSERT INTO schema_version VALUES(12,'test')")
            conn.execute("CREATE TABLE instrument_catalog(global_id TEXT)")
            conn.commit()
            conn.close()
            result = audit_project(root, db)
            self.assertEqual(len(result["modules"]), 3)
            self.assertIn("/api/v4/universe", result["api_routes"])
            self.assertEqual(result["database"]["schema_version"], 12)
            codes = {item["code"] for item in result["risks"]}
            self.assertIn("EMPTY_INSTRUMENT_CATALOG", codes)
            markdown = render_markdown(result)
            self.assertIn("V2.0 Phase 0", markdown)
            self.assertIn("instrument_catalog", markdown)


if __name__ == "__main__":
    unittest.main()
