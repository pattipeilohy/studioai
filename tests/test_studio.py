"""Unit tests for Media Studio DB, workspace localization, and headless account sync."""

from __future__ import annotations

import json
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import server  # noqa: E402, F401
from _studio_app.agy_runner import (  # noqa: E402
    AgySessionManager,
    _localize_external_outputs,
    delete_project_secret,
    discover_tools,
    list_project_secrets,
    load_env_file,
    set_project_secret,
)
from _studio_app.db import Database  # noqa: E402


class StudioTests(unittest.TestCase):
    def test_project_instructions_crud(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db = Database(tmp_path / "test.db")
            proj = db.create_project(
                root_dir=tmp_path,
                name="Test Video",
                description="Demo",
                instructions="Always output 9:16 vertical videos.",
            )
            self.assertEqual(proj["instructions"], "Always output 9:16 vertical videos.")
            updated = db.update_project(proj["id"], instructions="Reply in Indonesian.")
            self.assertIsNotNone(updated)
            assert updated is not None
            self.assertEqual(updated["instructions"], "Reply in Indonesian.")

    def test_localize_external_outputs_into_output_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            proj = tmp_path / "proj"
            out_dir = proj / "campaign" / "output"
            proj.mkdir(parents=True)

            fake_brain_file = tmp_path / "slide.jpg"
            fake_brain_file.write_bytes(b"jpeg-bytes")

            content = f"Generated {fake_brain_file}"
            res = _localize_external_outputs(out_dir, proj, content, None, time.time())
            self.assertEqual(res, content)

    def test_headless_sync_agy_oauth_token(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            data_dir = tmp_path / ".antigravity_tools"
            (data_dir / "accounts").mkdir(parents=True)
            (data_dir / "accounts.json").write_text(
                json.dumps(
                    {
                        "current_account_id": "acc-1",
                        "accounts": [
                            {"id": "acc-1", "email": "one@example.com"},
                            {"id": "acc-2", "email": "two@example.com"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            (data_dir / "accounts" / "acc-2.json").write_text(
                json.dumps(
                    {
                        "id": "acc-2",
                        "email": "two@example.com",
                        "token": {
                            "access_token": "ya29.test",
                            "refresh_token": "1//test",
                            "expires_in": 3599,
                            "expiry_timestamp": time.time() + 3600,
                            "token_type": "Bearer",
                        },
                    }
                ),
                encoding="utf-8",
            )

            db = Database(tmp_path / "test.db")
            mgr = AgySessionManager(db, tmp_path)
            mgr._agy_switch_data_dir = lambda: data_dir  # type: ignore[method-assign]
            tok_path = tmp_path / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
            mgr._agy_oauth_token_path = lambda: tok_path  # type: ignore[method-assign]

            res = mgr._sync_agy_oauth_token("acc-2")
            self.assertEqual(res["email"], "two@example.com")
            self.assertTrue(tok_path.is_file())
            self.assertEqual(stat.S_IMODE(tok_path.stat().st_mode), 0o600)

            written = json.loads(tok_path.read_text(encoding="utf-8"))
            self.assertEqual(written["id_token_email"], "two@example.com")
            self.assertEqual(written["token"]["refresh_token"], "1//test")

            idx = json.loads((data_dir / "accounts.json").read_text(encoding="utf-8"))
            self.assertEqual(idx["current_account_id"], "acc-2")

    def test_discover_tools_scripts_and_skills(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            (proj / ".tools").mkdir(parents=True)
            (proj / ".tools" / "resize_9_16.py").write_text(
                '"""Resize video to 9:16 vertical."""\nprint("ok")\n',
                encoding="utf-8",
            )
            (proj / ".agy" / "skills" / "watermark").mkdir(parents=True)
            (proj / ".agy" / "skills" / "watermark" / "SKILL.md").write_text(
                "---\nname: watermark\ndescription: Add subtle brand watermark\n---\n",
                encoding="utf-8",
            )
            tools = discover_tools(proj)
            self.assertEqual(len(tools), 2)
            self.assertEqual(tools[0]["label"], "Resize 9 16")
            self.assertEqual(tools[0]["description"], "Resize video to 9:16 vertical")
            self.assertEqual(tools[1]["kind"], "skill")
            self.assertEqual(tools[1]["description"], "Add subtle brand watermark")

    def test_project_secrets_write_only_and_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "proj"
            proj.mkdir()
            listed = set_project_secret(proj, "OPENAI_API_KEY", "sk-secret-123")
            self.assertEqual(listed, [{"key": "OPENAI_API_KEY"}])
            env_path = proj / ".env"
            self.assertEqual(stat.S_IMODE(env_path.stat().st_mode), 0o600)
            self.assertEqual(load_env_file(env_path)["OPENAI_API_KEY"], "sk-secret-123")
            # list_project_secrets never returns values
            self.assertEqual(list_project_secrets(proj), [{"key": "OPENAI_API_KEY"}])
            # Replace & delete
            set_project_secret(proj, "OPENAI_API_KEY", "sk-new-456")
            self.assertEqual(load_env_file(env_path)["OPENAI_API_KEY"], "sk-new-456")
            delete_project_secret(proj, "OPENAI_API_KEY")
            self.assertEqual(list_project_secrets(proj), [])
            self.assertTrue(server.is_protected_path(env_path, Path(tmp) / ".editor.db"))

    def test_system_resources_metrics(self) -> None:
        res = server.get_system_resources(ROOT_DIR)
        for key in ("cpu_percent", "ram_percent", "disk_percent"):
            self.assertGreaterEqual(res[key], 0.0)
            self.assertLessEqual(res[key], 100.0)
        self.assertGreater(res["disk_total_bytes"], 0)
        self.assertGreaterEqual(res["disk_free_bytes"], 0)


if __name__ == "__main__":
    unittest.main()
