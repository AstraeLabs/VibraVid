from VibraVid.core.velora.downloader_live import check_hls_sequence_jump


def test_sequence_continuous_no_jump():
    last, skipped = check_hls_sequence_jump(None, 10, 3)  # 10, 11, 12
    assert (last, skipped) == (12, 0)

    last, skipped = check_hls_sequence_jump(last, 12, 3)  # 12, 13, 14 (overlap)
    assert (last, skipped) == (14, 0)

    last, skipped = check_hls_sequence_jump(last, 15, 3)  # 15, 16, 17 (exact next)
    assert (last, skipped) == (17, 0)


def test_sequence_jump_reports_exact_skipped_count():
    last, skipped = check_hls_sequence_jump(None, 10, 3)  # 10, 11, 12
    assert (last, skipped) == (12, 0)

    last, skipped = check_hls_sequence_jump(last, 16, 3)  # 16, 17, 18 -> 13, 14, 15 missed
    assert (last, skipped) == (18, 3)


def test_empty_refresh_preserves_last_seq():
    last, skipped = check_hls_sequence_jump(12, 16, 0)
    assert (last, skipped) == (12, 0)
