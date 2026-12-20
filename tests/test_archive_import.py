import shutil
import stat
import subprocess
import tempfile
from types import SimpleNamespace
import zipfile
from pathlib import Path
import unittest
from unittest.mock import patch
import pyzipper

from selovideomanager import create_app
from selovideomanager import ddownload, download_archive


class ArchiveImportTest(unittest.TestCase):
    def test_archive_member_types(self):
        import rarfile
        windows = SimpleNamespace(host_os=0, mode=0x4000, file_redir=None)
        download_archive.check_member_type(windows)
        windows.file_redir = (1, 0, "target")
        with self.assertRaises(ValueError):
            download_archive.check_member_type(windows)
        unix = SimpleNamespace(host_os=rarfile.RAR_OS_UNIX, mode=stat.S_IFIFO | 0o644, file_redir=None)
        with self.assertRaises(ValueError):
            download_archive.check_member_type(unix)
        for kind in (stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK, stat.S_IFIFO):
            entry = zipfile.ZipInfo("entry")
            entry.create_system = 3
            entry.external_attr = (kind | 0o644) << 16
            if kind in (stat.S_IFLNK, stat.S_IFIFO):
                with self.assertRaises(ValueError):
                    download_archive.check_member_type(entry)
            else:
                download_archive.check_member_type(entry)

    def test_encrypted_zip_and_password_storage(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            app = create_app({"TESTING": True, "DATABASE_PATH": str(root / "test.db"), "SECRET_KEY": "test-key"})
            source = root / "test.zip"
            with pyzipper.AESZipFile(source, "w", encryption=pyzipper.WZ_AES) as archive:
                archive.setpassword(b"secret")
                archive.writestr("film.mp4", b"video-data")
            target = root / "media"
            target.mkdir()
            row = {"id": 1, "target_type": "movie", "movie_title": "Test"}
            with app.app_context(), patch("selovideomanager.downloader._wait_job_control"):
                ddownload.save_secret("archive_password_1", "secret")
                self.assertEqual(ddownload.get_secret("archive_password_1"), "secret")
                result = download_archive.import_archive(app, row, source, target)
                self.assertEqual(result[0][0].read_bytes(), b"video-data")
                download_archive.cleanup(1)
                self.assertEqual(ddownload.get_secret("archive_password_1"), "")

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is not installed")
    def test_join_video_parts(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            files = [root / "video0000.mp4", root / "video0001.mp4"]
            for path in files:
                subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x90:r=25",
                                "-t", "1", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(path)], check=True)
            with patch("selovideomanager.downloader._wait_job_control"):
                result = download_archive.join_parts(None, 1, files, root)
                self.assertGreater(result.stat().st_size, 0)
