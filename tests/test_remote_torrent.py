import importlib.util
import contextlib
import shutil
import uuid
import types
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("balance_agent_test", ROOT / "selovideomanager" / "balance_agent.py")
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)

@contextlib.contextmanager
def temporary_directory():
    path = ROOT / (".test-torrent-" + uuid.uuid4().hex)
    path.mkdir()
    try:
        yield path
    finally:
        shutil.rmtree(path)


class RemoteTorrentTests(unittest.TestCase):
    def run_bundle(self, directory, uploaded=0, known=False):
        state = types.SimpleNamespace(paused=False, removed=False)
        params = types.SimpleNamespace(ti=None, trackers=[], flags=0)
        status = types.SimpleNamespace(
            errc=types.SimpleNamespace(value=lambda: 0), total_payload_upload=uploaded,
            has_metadata=True, is_finished=True, total_wanted=4, progress=1,
            download_rate=0, num_peers=0, num_seeds=1,
        )
        class Files:
            def num_files(self): return 2
            def file_path(self, i): return ["Show.S01E01.mkv", "Show.S01E02.mkv"][i]
            def file_size(self, i): return 2
        class Handle:
            def status(self): return status
            def torrent_file(self): return types.SimpleNamespace(files=lambda: Files())
            def prioritize_files(self, priorities): state.priorities = priorities
            def set_upload_mode(self, enabled): state.upload_mode = enabled
        class Session:
            def __init__(self, settings):
                state.settings = settings
            def set_ip_filter(self, filt): pass
            def pop_alerts(self): return []
            def add_torrent(self, p):
                state.file_priorities = getattr(p, "file_priorities", [])
                folder = Path(p.save_path)
                for name in ("Show.S01E01.mkv", "Show.S01E02.mkv"):
                    (folder / name).write_bytes(b"ok")
                return Handle()
            def pause(self): state.paused = True
            def remove_torrent(self, handle): state.removed = True
        class Filter:
            def add_rule(self, *args): pass
        if known:
            params.ti = types.SimpleNamespace(files=lambda: Files(), trackers=lambda: [])
        lt = types.SimpleNamespace(
            torrent_info=lambda info: info,
            alert=types.SimpleNamespace(category_t=types.SimpleNamespace(tracker_notification=1)),
            tracker_reply_alert=type("Reply", (), {}), tracker_error_alert=type("Error", (), {}),
            add_torrent_params=lambda: params,
            parse_magnet_uri=lambda url: params, session=Session, ip_filter=Filter,
            torrent_flags=types.SimpleNamespace(auto_managed=1, paused=2, upload_mode=4, default_dont_download=8),
        )
        with patch.dict("sys.modules", {"libtorrent": lt}), patch.object(agent, "api_request", return_value={"active": True}):
            try:
                result = agent._download_torrent_bundle(
                    {"id": 1, "url": "magnet:?xt=urn:btih:example", "target_type": "series"}, Path(directory)
                )
                return result, state
            finally:
                self.assertTrue(state.paused)
                self.assertTrue(state.removed)

    def test_multiple_videos_and_no_seeding(self):
        with temporary_directory() as directory:
            result, state = self.run_bundle(directory)
            self.assertEqual(state.settings["unchoke_slots_limit"], 0)
            self.assertEqual(state.settings["choking_algorithm"], 0)
            with zipfile.ZipFile(result) as bundle:
                self.assertEqual(len(bundle.namelist()), 2)

    def test_known_metadata_prioritized_before_add(self):
        with temporary_directory() as directory:
            result, state = self.run_bundle(directory, known=True)
            self.assertTrue(result.is_file())
            self.assertEqual(len(state.file_priorities), 2)

    def test_upload_aborts(self):
        with temporary_directory() as directory:
            with self.assertRaisesRegex(RuntimeError, "paylaşımı"):
                self.run_bundle(directory, uploaded=1)


if __name__ == "__main__":
    unittest.main()
