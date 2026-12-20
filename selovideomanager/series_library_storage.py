"""Local series library listings and guarded media deletion."""
from datetime import datetime, timedelta, timezone
from pathlib import Path


def active_cutoff():
    return (datetime.now(timezone.utc) - timedelta(minutes=2)).replace(microsecond=0).isoformat()


def media_file(root, relative):
    root = Path(root).resolve()
    rel = Path(relative)
    if rel.is_absolute() or ".." in rel.parts or not rel.parts:
        raise ValueError("Güvenli olmayan medya yolu.")
    if rel.suffix.lower() not in {".mp4", ".mkv", ".avi", ".mov", ".webm", ".m4v", ".ts", ".mpeg", ".mpg", ".wmv", ".m2ts"}:
        raise ValueError("Geçersiz video uzantısı.")
    candidate = root / rel
    # Never follow symlinks when deleting or checking a library file.
    if any((root.joinpath(*rel.parts[:i])).is_symlink() for i in range(1, len(rel.parts) + 1)):
        raise ValueError("Sembolik bağlantılar işleme alınamaz.")
    resolved = candidate.resolve()
    if not resolved.is_relative_to(root):
        raise ValueError("Medya yolu kök klasörün dışında.")
    return resolved


def library_entries(db, root, query="", page=1, page_size=50):
    where = "WHERE s.name LIKE ?" if query else ""
    params = (f"%{query}%",) if query else ()
    total = db.execute(f"SELECT COUNT(*) FROM tv_series s {where}", params).fetchone()[0]
    rows = db.execute(
        f"""SELECT s.id, s.name, s.poster_path, s.created_at
            FROM tv_series s {where} ORDER BY s.id DESC LIMIT ? OFFSET ?""",
        (*params, page_size, (page - 1) * page_size),
    ).fetchall()
    result = {row["id"]: dict(row, episodes=[], clients=0, ready_count=0, duration=0) for row in rows}
    if not result:
        return [], total
    ids = tuple(result)
    marks = ",".join("?" for _ in ids)
    episodes = db.execute(
        f"""SELECT ep.*, se.season_number FROM series_episode ep
            JOIN series_season se ON se.id=ep.season_id
            WHERE ep.series_id IN ({marks}) ORDER BY se.season_number, ep.episode_number""", ids,
    ).fetchall()
    for episode in episodes:
        item = dict(episode)
        try:
            item["ready"] = media_file(root, item["relative_path"]).is_file()
        except (ValueError, OSError):
            item["ready"] = False
        series = result[item["series_id"]]
        series["episodes"].append(item)
        series["ready_count"] += int(item["ready"])
        series["duration"] += max(0, item["duration_seconds"] or 0)
    clients = db.execute(
        f"""SELECT ep.series_id, COUNT(DISTINCT ss.client_key) AS count
            FROM media_user_stream_session ss JOIN series_episode ep ON ep.id=ss.media_id
            WHERE ss.media_type='episode' AND ss.last_seen_at >= ? AND ep.series_id IN ({marks})
            GROUP BY ep.series_id""", (active_cutoff(), *ids),
    ).fetchall()
    for row in clients:
        result[row["series_id"]]["clients"] = row["count"]
    return list(result.values()), total


def delete_series_media(db, root, series_id):
    """Delete only files explicitly linked to this series. Keep records on failure."""
    root = Path(root).resolve()
    db.execute("BEGIN IMMEDIATE")
    removed = []
    try:
        if not db.execute("SELECT 1 FROM tv_series WHERE id=?", (series_id,)).fetchone():
            raise ValueError("Dizi bulunamadı.")
        episodes = db.execute(
            "SELECT id, relative_path FROM series_episode WHERE series_id=?", (series_id,)
        ).fetchall()
        if episodes and not root.is_dir():
            raise ValueError("Medya kök klasörüne erişilemiyor.")
        paths = []
        for ep in episodes:
            relative = ep["relative_path"]
            path = media_file(root, relative)
            if db.execute(
                """SELECT 1 FROM media_user_stream_session WHERE media_type='episode'
                   AND media_id=? AND last_seen_at >= ? LIMIT 1""", (ep["id"], active_cutoff()),
            ).fetchone():
                raise ValueError("Dizi şu anda izleniyor. Yayın bittikten sonra tekrar deneyin.")
            shared = db.execute(
                """SELECT 1 FROM movie m WHERE m.relative_path=? AND
                   (m.category_id IS NOT NULL OR EXISTS
                     (SELECT 1 FROM vod_channel_category_video v WHERE v.movie_id=m.id)) LIMIT 1""",
                (relative,),
            ).fetchone()
            if shared:
                raise ValueError("Bir bölüm film kategorisinde veya VOD kanalında da kullanılıyor. Dosya silinmedi.")
            busy = db.execute(
                """SELECT 1 FROM transcode_job WHERE status IN ('draft','queued','processing','paused')
                   AND (source_path=? OR output_path=?) LIMIT 1""", (relative, relative),
            ).fetchone()
            if busy:
                raise ValueError("Bir bölüm için dönüştürme işi var. Önce işi tamamlayın veya iptal edin.")
            if path.exists() and not path.is_file():
                raise ValueError("Bölüm yolu bir dosya değil.")
            paths.append((relative, path))
        for relative, path in paths:
            if path.is_file():
                path.unlink()
                removed.append(relative)
            db.execute("UPDATE movie SET present=0 WHERE relative_path=?", (relative,))
        db.execute("DELETE FROM tv_series WHERE id=?", (series_id,))
        db.commit()
        return len(removed)
    except Exception as error:
        # Files already removed cannot be restored. Keep the series and reflect those removals.
        db.rollback()
        if removed:
            db.executemany("UPDATE movie SET present=0 WHERE relative_path=?", [(p,) for p in removed])
            db.commit()
            raise ValueError(f"{len(removed)} dosya silindi, kalan işlem tamamlanamadı: {error}") from error
        raise
