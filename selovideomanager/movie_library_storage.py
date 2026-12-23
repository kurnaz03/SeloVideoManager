"""Guarded deletion of files listed in the movie library."""
from .series_library_storage import active_cutoff, media_file


def delete_movie_media(db, root, movie_id):
    """Delete one explicitly selected movie and its file under the media root."""
    from pathlib import Path

    root = Path(root).resolve()
    db.execute("BEGIN IMMEDIATE")
    removed = False
    try:
        movie = db.execute("SELECT id, relative_path FROM movie WHERE id=?", (movie_id,)).fetchone()
        if not movie:
            raise ValueError("Film kaydı bulunamadı.")
        if not root.is_dir():
            raise ValueError("Medya kök klasörüne erişilemiyor.")
        relative = movie["relative_path"]
        path = media_file(root, relative)
        if path.exists() and not path.is_file():
            raise ValueError("Film yolu bir dosya değil.")
        if db.execute("SELECT 1 FROM series_episode WHERE relative_path=? LIMIT 1", (relative,)).fetchone():
            raise ValueError("Bu dosya bir dizi bölümüne de bağlı. Dosya silinmedi.")
        if db.execute("SELECT 1 FROM vod_channel_category_video WHERE movie_id=? LIMIT 1", (movie_id,)).fetchone():
            raise ValueError("Film bir VOD kanalına bağlı. Önce kanal listesinden kaldırın.")
        if db.execute(
            """SELECT 1 FROM media_user_stream_session WHERE media_type='movie'
               AND media_id=? AND last_seen_at>=? LIMIT 1""", (movie_id, active_cutoff()),
        ).fetchone():
            raise ValueError("Film şu anda izleniyor. Yayın bittikten sonra tekrar deneyin.")
        if db.execute(
            """SELECT 1 FROM transcode_job WHERE status IN ('draft','queued','processing','paused')
               AND (source_path=? OR output_path=?) LIMIT 1""", (relative, relative),
        ).fetchone():
            raise ValueError("Film için dönüştürme işi var. Önce işi tamamlayın veya iptal edin.")
        db.execute("DELETE FROM movie WHERE id=?", (movie_id,))
        if path.is_file():
            path.unlink()
            removed = True
        db.commit()
        return removed
    except Exception as error:
        db.rollback()
        if removed:
            db.execute("UPDATE movie SET present=0 WHERE id=?", (movie_id,))
            db.commit()
            raise ValueError("Dosya silindi ancak kayıt güncellenemedi. Listeyi eşitleyin.") from error
        raise
