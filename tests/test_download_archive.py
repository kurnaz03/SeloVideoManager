import io
from pathlib import Path
import stat
import unittest
import zipfile

from selovideomanager.download_archive import member_path, episode_number, videos, video_parts


class ArchiveTests(unittest.TestCase):
    def test_paths(self):
        for name in ("../secret.mp4", "/absolute.mp4", "C:\\bad.mp4", "dir/../../bad.mp4"):
            with self.assertRaises(ValueError):
                member_path(name)
        self.assertEqual(str(member_path("season/video.mp4")), "season/video.mp4")

    def test_episode_names(self):
        self.assertEqual(episode_number(Path("Show.S02E14.mkv"), 2), 14)
        self.assertEqual(episode_number(Path("Episode 03.mp4"), 2), 3)
        self.assertIsNone(episode_number(Path("unknown.mp4"), 2))
        with self.assertRaises(ValueError):
            episode_number(Path("Show.S01E02.mkv"), 2)

    def test_video_parts(self):
        entries = [(None, Path("Film.part2.mp4"), 2), (None, Path("Film.part1.mp4"), 2)]
        self.assertEqual([x[1].name for x in video_parts(entries)], ["Film.part1.mp4", "Film.part2.mp4"])
        self.assertIsNone(video_parts(entries[:1]))

    def test_zip_selection_and_links(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("show.S01E01.mp4", b"video")
            archive.writestr("sample.mp4", b"sample")
            archive.writestr("notes.txt", b"notes")
        with zipfile.ZipFile(data) as archive:
            self.assertEqual(len(videos(archive, len(data.getvalue()))), 1)
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            link = zipfile.ZipInfo("link.mp4")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "/etc/passwd")
        with zipfile.ZipFile(data) as archive:
            with self.assertRaises(ValueError):
                videos(archive, len(data.getvalue()))
