from ChaosLibrary import bytes_to_fill, parse_df

DF = """Filesystem     1024-blocks    Used Available Capacity Mounted on
/dev/root         20134592 6000000  14118208      30% /host
"""


def test_parse_df_last_line():
    assert parse_df(DF) == (20134592, 6000000, 14118208)


def test_bytes_to_fill_reaches_target():
    size, used, _ = parse_df(DF)
    need = bytes_to_fill(size, used, 92)
    assert (used + need / 1024) / size * 100 >= 91.99


def test_bytes_to_fill_zero_when_already_full():
    assert bytes_to_fill(100, 95, 92) == 0
