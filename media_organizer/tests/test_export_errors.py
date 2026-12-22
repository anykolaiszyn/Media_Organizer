from media_organizer.app.batch_results_db import BatchResultsDB


def test_export_rows_can_be_limited_to_problems(tmp_path):
    db = BatchResultsDB(str(tmp_path / 'results.sqlite3'))
    try:
        db.insert_result('fine.jpg', 'copy', 'wrote', {})
        db.insert_result('failed.jpg', 'copy', 'error', {}, error='Disk full')
        # Filed under unreadable/: placed, but the reason must still be exported.
        db.insert_result('zeros.jpg', 'move', 'wrote', {}, error='binary zeros')

        assert len(db.export_rows()) == 3
        assert db.export_rows(problems_only=True) == [
            ('failed.jpg', 'copy', 'error', 'Disk full'),
            ('zeros.jpg', 'move', 'wrote', 'binary zeros'),
        ]
    finally:
        db.close()
