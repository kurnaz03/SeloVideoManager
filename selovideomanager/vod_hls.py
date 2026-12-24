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


def segment_timestamp_offset(schedule, filename):
    """Offset independently packaged TS timestamps onto the channel clock."""
    match = re.fullmatch(r"(segment_\d+_\d+_\d+)_seq_(\d+)\.ts", filename)
    if not match:
        return 0
    segments = schedule.get("segments", [])
    if not segments:
        return 0
    sequence = int(match.group(2))
    cycle, index = divmod(sequence, len(segments))
    if segments[index]["file"] != match.group(1) + ".ts":
        return 0
    total = sum(float(s["duration"]) for s in segments)
    start, elapsed = 0.0, 0.0
    for i, segment in enumerate(segments):
        if i > index:
            break
        if segment.get("boundary"):
            start = elapsed
        elapsed += float(segment["duration"])
    return round((cycle * total + start) * 90000) % (1 << 33)


def _shift_pts(packet, offset, ticks):
    value = ((packet[offset] & 0x0e) << 29 | packet[offset + 1] << 22 |
             (packet[offset + 2] & 0xfe) << 14 | packet[offset + 3] << 7 |
             packet[offset + 4] >> 1)
    value = (value + ticks) & ((1 << 33) - 1)
    packet[offset:offset + 5] = bytes((
        (packet[offset] & 0xf0) | ((value >> 29) & 0x0e) | 1,
        (value >> 22) & 255, ((value >> 14) & 0xfe) | 1,
        (value >> 7) & 255, ((value << 1) & 0xfe) | 1,
    ))


def _shift_pcr(packet, offset, ticks):
    base = (packet[offset] << 25 | packet[offset + 1] << 17 |
            packet[offset + 2] << 9 | packet[offset + 3] << 1 | packet[offset + 4] >> 7)
    base = (base + ticks) & ((1 << 33) - 1)
    packet[offset:offset + 5] = bytes((base >> 25, (base >> 17) & 255,
        (base >> 9) & 255, (base >> 1) & 255, ((base & 1) << 7) | (packet[offset + 4] & 0x7f)))


def shift_ts_timestamps(data, ticks):
    """Shift MPEG-TS PES PTS/DTS and PCR clocks without re-encoding."""
    if not ticks:
        return data
    result = bytearray(data)
    for start in range(0, len(result) - 187, 188):
        if result[start] != 0x47:
            raise ValueError("Geçersiz MPEG-TS paket hizası.")
        flags = (result[start + 3] >> 4) & 3
        payload = start + 4
        if flags in (2, 3):
            length = result[payload]
            if length > 183:
                raise ValueError("Geçersiz MPEG-TS uyarlama alanı.")
            if length:
                aflags = result[payload + 1]
                clock = payload + 2
                if aflags & 0x10 and clock + 6 <= payload + 1 + length:
                    _shift_pcr(result, clock, ticks)
                    clock += 6
                if aflags & 0x08 and clock + 6 <= payload + 1 + length:
                    _shift_pcr(result, clock, ticks)
            payload += 1 + length
        end = start + 188
        if flags not in (1, 3) or not (result[start + 1] & 0x40) or payload + 14 > end:
            continue
        if result[payload:payload + 3] != b"\x00\x00\x01":
            continue
        mode = (result[payload + 7] >> 6) & 3
        if mode in (2, 3):
            _shift_pts(result, payload + 9, ticks)
            if mode == 3 and payload + 19 <= end:
                _shift_pts(result, payload + 14, ticks)
    return bytes(result)


def shifted_segment(path, ticks):
    with path.open("rb") as source:
        while chunk := source.read(188 * 1024):
            yield shift_ts_timestamps(chunk, ticks)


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
