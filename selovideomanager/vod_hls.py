"""Prepared HLS segments and a wall-clock VOD channel playlist."""
import bisect
import json
import math
import re
import shutil
import time
from functools import lru_cache


def ready_dir(output, revision):
    return output / ("ready_" + str(int(revision)))


def load_schedule(output, revision):
    try:
        data = json.loads((ready_dir(output, revision) / "schedule.json").read_text(encoding="utf-8"))
        if data.get("revision") == int(revision) and data.get("segments"):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return None


def read_part(stage, revision, position):
    playlist = stage / ("part_" + str(position) + ".m3u8")
    records, duration = [], None
    pattern = r"segment_" + str(int(revision)) + "_" + str(int(position)) + r"_\d+\.ts"
    for line in playlist.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith("#EXTINF:"):
            duration = float(line.split(":", 1)[1].split(",", 1)[0])
        elif duration is not None and re.fullmatch(pattern, line):
            if duration <= 0 or not (stage / line).is_file():
                raise ValueError("HLS segmenti eksik veya süresi geçersiz.")
            records.append({"file": line, "duration": duration, "boundary": not records})
            duration = None
    if not records:
        raise ValueError("Hazırlanan videoda HLS segmenti bulunamadı.")
    return records


def write_schedule(stage, output, revision, segments, now=None):
    if not segments:
        raise ValueError("Yayın için segment bulunamadı.")
    now = time.time() if now is None else now
    lead = sum(s["duration"] for s in segments[:min(3, len(segments))]) - 0.001
    marker = stage / ".playback-start"
    start_at = marker.stat().st_mtime - max(0, lead) if marker.exists() else now - max(0, lead)
    data = {"revision": int(revision), "start_at": start_at, "segments": segments}
    if marker.exists():
        data["target_duration"] = 12
    (stage / "schedule.json").write_text(json.dumps(data), encoding="utf-8")
    destination = ready_dir(output, revision)
    if destination.exists():
        shutil.rmtree(destination)
    stage.rename(destination)


def playback_position(schedule, now=None):
    """Return the video position and elapsed seconds from the HLS schedule."""
    groups = []
    for segment in schedule.get("segments", []):
        duration = float(segment["duration"])
        if duration <= 0 or not math.isfinite(duration):
            raise ValueError("Yayın takvimi geçersiz.")
        if not groups or segment.get("boundary"):
            groups.append(0.0)
        groups[-1] += duration
    total = sum(groups)
    if not groups or total <= 0:
        raise ValueError("Yayın takvimi geçersiz.")
    now = time.time() if now is None else now
    elapsed = max(0.0, now - float(schedule["start_at"])) % total
    for position, duration in enumerate(groups):
        if elapsed < duration or position == len(groups) - 1:
            return {"position": position, "elapsed": elapsed, "duration": duration}
        elapsed -= duration


def live_playlist(schedule, now=None, window=10):
    now = time.time() if now is None else now
    segments = schedule["segments"]
    ends, total = [], 0.0
    for segment in segments:
        total += float(segment["duration"])
        ends.append(total)
    if not ends or total <= 0:
        raise ValueError("Yayın takvimi geçersiz.")
    elapsed = max(0.0, now - float(schedule["start_at"]))
    cycle = int(elapsed // total)
    index = min(len(segments) - 1, bisect.bisect_right(ends, elapsed % total))
    current = cycle * len(segments) + index
    first = max(0, current - max(1, window) + 1)
    first_cycle, first_index = divmod(first, len(segments))
    boundaries = [i for i, s in enumerate(segments) if s.get("boundary") or i == 0]
    discontinuities = max(0, first_cycle * len(boundaries) + sum(b < first_index for b in boundaries) - 1)
    target = max(int(schedule.get("target_duration", 1)), math.ceil(max(float(s["duration"]) for s in segments)))
    lines = ["#EXTM3U", "#EXT-X-VERSION:3", "#EXT-X-TARGETDURATION:" + str(target),
             "#EXT-X-MEDIA-SEQUENCE:" + str(first),
             "#EXT-X-DISCONTINUITY-SEQUENCE:" + str(discontinuities)]
    for sequence in range(first, current + 1):
        segment_index = sequence % len(segments)
        segment = segments[segment_index]
        if sequence > 0 and segment_index in boundaries:
            lines.append("#EXT-X-DISCONTINUITY")
        lines.extend(["#EXTINF:" + format(float(segment["duration"]), ".6f") + ",", segment["file"][:-3] + "_seq_" + str(sequence) + ".ts"])
    return "\n".join(lines) + "\n", segments[index]["file"]


def segment_file(filename):
    match = re.fullmatch(r"(segment_\d+_\d+_\d+)(?:_seq_\d+)?\.ts", filename)
    return match.group(1) + ".ts" if match else None


def segment_directory(output, filename):
    filename = segment_file(filename)
    match = re.fullmatch(r"segment_(\d+)_\d+_\d+\.ts", filename or "")
    return ready_dir(output, int(match.group(1))) if match else None

def schedule_needs_normalization(output, revision, schedule):
    directory = ready_dir(output, revision)
    for segment in schedule["segments"]:
        try:
            if float(segment["duration"]) > 12 or (directory / segment["file"]).stat().st_size > 64 * 1024 * 1024:
                return True
        except (OSError, KeyError, ValueError, TypeError):
            return True
    return False

@lru_cache(maxsize=64)
def _cached_part(stage, revision, position, modified_ns, size):
    return read_part(stage, revision, position)


def available_schedule(output, revision):
    ready = load_schedule(output, revision)
    if ready:
        return ready
    stage = output / (".build_" + str(int(revision)))
    segments = []
    position = 0
    try:
        while True:
            playlist = stage / ("part_" + str(position) + ".m3u8")
            if not playlist.is_file():
                break
            stat = playlist.stat()
            segments.extend(_cached_part(stage, int(revision), position, stat.st_mtime_ns, stat.st_size))
            position += 1
        if len(segments) < 3:
            return load_schedule(output, revision)
        marker = stage / ".playback-start"
        try:
            marker.touch(exist_ok=False)
        except FileExistsError:
            pass
        lead = sum(s["duration"] for s in segments[:3]) - 0.001
        return {"revision": int(revision), "start_at": marker.stat().st_mtime - max(0, lead),
                "segments": segments, "building": True, "target_duration": 12}
    except (OSError, ValueError, TypeError):
        return load_schedule(output, revision)


def playlist_for_schedule(schedule, now=None):
    now = time.time() if now is None else now
    if schedule.get("building"):
        end = float(schedule["start_at"]) + sum(float(s["duration"]) for s in schedule["segments"])
        now = min(now, end - 0.001)
    return live_playlist(schedule, now=now)


def available_segment_directory(output, filename, revision):
    directory = segment_directory(output, filename)
    name = segment_file(filename)
    if directory is None or name is None:
        return None
    if (directory / name).is_file():
        return directory
    match = re.fullmatch(r"segment_(\d+)_\d+_\d+\.ts", name)
    if match and int(match.group(1)) == int(revision):
        stage = output / (".build_" + str(int(revision)))
        if (stage / name).is_file():
            return stage
    return None
