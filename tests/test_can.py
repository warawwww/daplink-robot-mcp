import struct

from robot_dap.channels import can_snapshot


def test_receive_slots_are_not_reported_as_frame_rates_or_freshness():
    class Fake:
        def can_slot(self, bus, i):
            assert bus == 3
            if i == 0:
                return struct.pack("<II", 0x123 << 18, 8 << 16 | 5678) + bytes.fromhex(
                    "0102030405060708"
                )
            if i == 6:
                return struct.pack("<II", 0x456 << 18, 8 << 16) + bytes.fromhex("0807060504030201")
            return bytes(16)

    result = can_snapshot(Fake(), 3, 2)
    assert result["rx_ids"] == ["0x123"]
    assert result["slots"][0]["payload"] == "0102030405060708"
    assert result["slots"][1]["fifo"] == "TX"
    assert result["slots"][1]["id"] == "0x456"
    assert result["slots"][0]["timestamp"] == 5678
    assert len(result["slots"]) == 4
