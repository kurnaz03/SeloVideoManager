import unittest
from unittest.mock import patch
from selovideomanager import ddownload
from selovideomanager import download_transport


class DdownloadTests(unittest.TestCase):
    def test_secure_download_port(self):
        with patch.object(download_transport, "addresses") as addresses:
            download_transport.validate("https://storage.example:183/file", https_only=True)
            addresses.assert_called_once_with("storage.example", 183)
            for url in ("http://storage.example/file", "https://storage.example:22/file",
                        "https://user@storage.example/file", "https://storage.example:bad/file"):
                with self.assertRaises(ValueError):
                    download_transport.validate(url, https_only=True)

    def test_identify(self):
        self.assertEqual(ddownload.identify("https://ddownload.com/Abc123456789/file.zip"), "Abc123456789")
        self.assertEqual(ddownload.identify("https://ddl.to/Abc123456789"), "Abc123456789")
        self.assertIsNone(ddownload.identify("https://ddownload.com.evil.example/Abc123456789"))
        with self.assertRaises(ValueError):
            ddownload.identify("https://ddownload.com/api/account")

    def test_resolve(self):
        responses = [[{"file_code": "Abc123456789", "status": 200, "name": "film.zip", "size": 42}],
                     {"url": "https://cdn.example/film.zip"}]
        with patch.object(ddownload, "get_secret", return_value="test-key"), patch.object(ddownload, "call", side_effect=responses):
            self.assertEqual(ddownload.resolve("https://ddownload.com/Abc123456789"),
                             ("https://cdn.example/film.zip", "film.zip", 42))


class DdownloadSettingsTests(unittest.TestCase):
    def test_account_actions(self):
        with patch.object(ddownload, "check_key", return_value="future"), \
             patch.object(ddownload, "save_secret") as save:
            self.assertTrue(ddownload.account_action("connect", "  test-key  ")["connected"])
            save.assert_called_once_with("ddownload_api_key", "test-key")
        with self.assertRaises(ValueError):
            ddownload.account_action("unknown")

    def test_settings_tab_and_downloader(self):
        import tempfile
        from pathlib import Path
        from selovideomanager import create_app, get_db
        with tempfile.TemporaryDirectory() as directory:
            app = create_app({"TESTING": True, "WTF_CSRF_ENABLED": False,
                              "DATABASE_PATH": str(Path(directory) / "test.db"), "SECRET_KEY": "test-key"})
            with app.app_context():
                db = get_db()
                db.execute("INSERT INTO admin_user (id, username, password_hash) VALUES (1, 'admin', 'test')")
                db.commit()
            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = "1"
                session["_fresh"] = True
            with patch.object(ddownload, "check_key", return_value="future"):
                response = client.post("/settings", data={"settings_action": "ddownload_connect", "ddownload_api_key": "test-key"})
                self.assertEqual(response.status_code, 302)
                self.assertTrue(response.location.endswith("#ddownload"))
            settings = client.get("/settings").get_data(as_text=True)
            self.assertIn("settings-panel-ddownload", settings)
            self.assertNotIn('value="test-key"', settings)
            with patch("selovideomanager.downloader.ensure_worker"):
                downloader = client.get("/downloader/").get_data(as_text=True)
            self.assertNotIn('id="ddownload-key"', downloader)
            client.post("/settings", data={"settings_action": "ddownload_disconnect"})
