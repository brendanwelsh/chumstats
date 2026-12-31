from chumstats.controller_log import BUTTONS, Log, parse_report, unpack_chunk


def test_usb_and_bluetooth_reports_agree():
    body = bytes([10, 20, 30, 40, 50, 60, 0, 0x28, 0x01, 0]) + bytes(50)
    usb, bt = parse_report(b"\x01" + body), parse_report(b"\x31\x00" + body + bytes(16))
    assert usb == bt and usb[:6] == (10, 20, 30, 40, 50, 60)
    assert usb[6] & BUTTONS["cross"] and usb[6] & BUTTONS["l1"] and not usb[6] & BUTTONS["circle"]


def test_log_round_trip_drops_noise_and_splits_chunks(tmp_path):
    log = Log(tmp_path / "c.db")
    s = (128, 128, 128, 128, 0, 0, 8)
    log.add(100.0, s)
    log.add(100.1, (129, 128, 128, 128, 0, 0, 8))        # stick noise
    log.add(100.2, (129, 128, 128, 128, 0, 255, 8))      # trigger
    log.add(111.0, s)                                    # next chunk
    log.flush(111.5)
    rows = log.con.execute("SELECT t0, data FROM chunks ORDER BY t0").fetchall()
    got = [r for t0, d in rows for r in unpack_chunk(t0, d)]
    assert len(rows) == 2 and [round(r[0], 1) for r in got] == [100.0, 100.2, 111.0]
    assert got[1][6] == 255
