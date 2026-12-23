from media_organizer.app.batch_results_db import BatchResultsDB


def test_results_list_problems_first(tmp_path):
    db = BatchResultsDB(str(tmp_path / 'results.sqlite3'))
    try:
        db.insert_result('fine.jpg', 'copy', 'wrote', 'lib/fine.jpg')
        db.insert_result('failed.jpg', 'copy', 'error', None, error='Disk full')
        # Filed under unreadable/: placed, but the reason must still be exported.
        db.insert_result('zeros.jpg', 'move', 'wrote', 'lib/zeros.jpg', error='binary zeros')

        assert db.export_rows() == db.fetch_results() == [
            ('failed.jpg', 'copy', 'error', None, 'Disk full'),
            ('zeros.jpg', 'move', 'wrote', 'lib/zeros.jpg', 'binary zeros'),
            ('fine.jpg', 'copy', 'wrote', 'lib/fine.jpg', None),
        ]
    finally:
        db.close()
