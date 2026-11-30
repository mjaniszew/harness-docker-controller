# WP1 RED tests: plan §6 P2 matrix rows 6-8 (per-stream ring buffers).
#
# Binding contract pinned here (WP2 implements in dockerctl.jobs):
#   - dockerctl.jobs.RingBuffer(cap_bytes)
#       write(data) -> (offset, lost): offset = cumulative per-stream byte
#           offset of the FIRST byte of data; lost = True when this write
#           caused eviction.
#       read_from(offset) -> list[bytes]: replays the exact buffered suffix
#           from the given stream offset; raises dockerctl.jobs.BufferLost
#           when offset is below the eviction frontier.
#   - dockerctl.jobs.BufferLost (Exception)

import pytest


def test_row6_ringbuffer_offsets_and_resume():
    # Row 6: monotonic offsets; read_from(0) replays the exact buffered
    # suffix; chunk boundaries preserved (three writes replayed as three
    # chunks).
    from dockerctl.jobs import RingBuffer

    rb = RingBuffer(1024)
    off1, lost1 = rb.write(b"abc")
    assert off1 == 0 and lost1 is False
    assert rb.read_from(0) == [b"abc"]

    off2, lost2 = rb.write(b"def")
    off3, lost3 = rb.write(b"ghi")
    assert lost2 is False and lost3 is False
    # Cumulative per-stream offsets: starts of the 2nd/3rd writes.
    assert off2 == 3 and off3 == 6
    # Exact suffix with chunk boundaries preserved.
    assert rb.read_from(0) == [b"abc", b"def", b"ghi"]
    # Resuming at a later offset replays the remaining chunks only.
    assert rb.read_from(3) == [b"def", b"ghi"]


def test_row7_ringbuffer_eviction_marks_lost():
    # Row 7: small cap (8 bytes), write 16 bytes; frontier != 0;
    # read_from(0) raises BufferLost; read_from(frontier) still replays the
    # valid (last cap worth) suffix.
    from dockerctl.jobs import BufferLost, RingBuffer

    rb = RingBuffer(8)
    _, lost = rb.write(b"0123456789abcdef")
    assert lost is True

    # Frontier is non-zero: the evicted prefix length equals the cap.
    with pytest.raises(BufferLost):
        rb.read_from(0)
    with pytest.raises(BufferLost):
        rb.read_from(7)
    # From the frontier onward the exact surviving suffix replays.
    assert rb.read_from(8) == [b"89abcdef"]


def test_row8_ringbuffer_two_streams():
    # Row 8: two independent RingBuffer instances inside a job — per-stream
    # offsets independent (5 bytes to out, 2 to err); both replayable;
    # separate caps (eviction on one stream never touches the other).
    from dockerctl.jobs import BufferLost, RingBuffer

    out = RingBuffer(64)
    err = RingBuffer(16)

    off_out, lost_out = out.write(b"out-5")
    off_err, lost_err = err.write(b"er")
    assert off_out == 0 and lost_out is False
    assert off_err == 0 and lost_err is False
    assert out.read_from(0) == [b"out-5"]
    assert err.read_from(0) == [b"er"]

    # Separate caps: overflowing the err ring evicts THAT stream only.
    _, lost2 = err.write(b"Z" * 20)
    assert lost2 is True
    with pytest.raises(BufferLost):
        err.read_from(0)
    # The out ring is untouched.
    assert out.read_from(0) == [b"out-5"]
