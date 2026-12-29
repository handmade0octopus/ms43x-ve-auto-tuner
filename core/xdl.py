"""Decode TunerPro XDL v3 logs for the Logeditor MS43X ADX layout."""
import struct

import numpy as np


# XDL v3 stores a command directory followed by the recorded packets.
_DIRECTORY_OFFSET = 44
_COMMAND_SIZE = 51
_DATA_REPLY = struct.pack('<I', 0xDAA83ACD) + b'DATAREPLY\x00'
_FRAME_HEADER_SIZE = 12
_FRAME_SIZE = _FRAME_HEADER_SIZE + 73
_AFR_SLOPE = 2.375 * 0.01953125

# (Column name, packet offset, unsigned little-endian type, mask, scale, bias).
# The ADX conversions for the downstream sensor inputs assume wideband AFR.
_CHANNELS = (
    ('Engine Speed (RPM)',        0x04, '<u2', 8191, 1.0, 0.0),
    ('MAP (kPa)',                 0x08, '<u2', None, 0.0082921489, 0.0),
    ('Active VE Table',           0x10, '<u2', None, 0.00390625, 0.0),
    ('AFR Target',                0x42, 'u1',  None, 0.1, 0.0),
    ('Downstream Lambda Sensor Input Bank 1 (LSDOWNINPUT1, AFR)', 0x43, 'u1',  None, _AFR_SLOPE, 7.3125),
    ('Downstream Lambda Sensor Input Bank 2 (LSDOWNINPUT2, AFR)', 0x44, 'u1',  None, _AFR_SLOPE, 7.3125),
    ('STFT 1 (%)',                0x1E, 'u1',  None, 0.3906249984, -50.0),
    ('STFT 2 (%)',                0x1F, 'u1',  None, 0.3906249984, -50.0),
    ('LTFT 1 (%)',                0x20, 'u1',  None, 0.3906249984, -50.0),
    ('LTFT 2 (%)',                0x21, 'u1',  None, 0.3906249984, -50.0),
    ('Injection Time Bank 1 (ms)', 0x26, '<u2', None, 0.0053333333, 0.0),
    ('Injection Time Bank 2 (ms)', 0x28, '<u2', None, 0.0053333333, 0.0),
    ('Coolant Temperature (°C)',  0x0B, 'u1',  None, 0.747058824, -48.0),
    ('Intake Air Temperature (°C)', 0x0A, 'u1', None, 0.747058824, -48.0),
    ('Accelerator Pedal Position (%PVS)', 0x2A, 'u1', None, 0.46875008, 0.0),
    ('Throttle Body Position (%TPS)', 0x2B, 'u1', None, 0.46875008, 0.0),
    ('LTFT Additive Bank 1 (ms)', 0x22, '<u2', None, 0.004, -131.072),
    ('LTFT Additive Bank 2 (ms)', 0x24, '<u2', None, 0.004, -131.072),
)

# Status bits of the MS4X ADX: (column name, packet offset, bits that must be set).
_FLAGS = (
    ('Full Load', 0x00, 0x06),
    ('Trailing Throttle Fuel Cut', 0x00, 0x10),
    ('Engine Warm Up', 0x01, 0x04),
    ('Catalyst Heating', 0x01, 0x08),
    ('Lambda Control 1', 0x02, 0x04),
    ('Lambda Control 2', 0x02, 0x08),
    ('Engine Misfire', 0x02, 0x10),
)


def parse_xdl(raw):
    """Return a header and numeric columns in the tuner’s log representation."""
    if len(raw) < _DIRECTORY_OFFSET:
        raise ValueError('Incomplete TunerPro XDL header.')
    version, header_size = struct.unpack_from('<II', raw)
    command_count, = struct.unpack_from('<I', raw, _DIRECTORY_OFFSET - 4)
    if (version != 3 or header_size != _DIRECTORY_OFFSET + command_count * _COMMAND_SIZE
            or header_size > len(raw)):
        raise ValueError('Expected a TunerPro XDL v3 log using the Logeditor MS43X layout.')

    command = None
    for index in range(command_count):
        offset = _DIRECTORY_OFFSET + index * _COMMAND_SIZE
        if raw.startswith(_DATA_REPLY, offset):
            command = index
            break
    if command is None:
        raise ValueError('The XDL log is missing the MS43X DATAREPLY command.')

    count, remainder = divmod(len(raw) - header_size, _FRAME_SIZE)
    if not count or remainder:
        raise ValueError('this XDL was recorded with a different ADX layout (expected 73-byte '
                         'MS43X packets) - export it to CSV in TunerPro and load that instead')

    def field(offset, dtype):
        return np.ndarray(count, dtype=dtype, buffer=raw,
                          offset=header_size + offset, strides=(_FRAME_SIZE,))

    # The command index is one byte. The following three bytes vary by recording.
    if np.any(field(8, 'u1') != command):
        raise ValueError('The XDL log contains packets outside the MS43X DATAREPLY layout.')
    next_offsets = field(0, '<u4')
    expected = np.arange(header_size + _FRAME_SIZE, len(raw), _FRAME_SIZE, dtype=np.uint32)
    if np.any(next_offsets[:-1] != expected) or next_offsets[-1] not in (0, len(raw)):
        raise ValueError('The XDL log has an invalid packet offset.')

    header = ['Timestamp (ms)']
    columns = {0: field(4, '<u4').astype(np.float64)}
    for index, (name, offset, dtype, mask, scale, bias) in enumerate(_CHANNELS, 1):
        values = field(_FRAME_HEADER_SIZE + offset, dtype)
        if mask is not None:
            values = values & mask
        header.append(name)
        columns[index] = values.astype(np.float64) * scale + bias
    for name, offset, bits in _FLAGS:
        values = field(_FRAME_HEADER_SIZE + offset, 'u1')
        columns[len(header)] = ((values & bits) == bits).astype(np.float64)
        header.append(name)
    return header, columns
