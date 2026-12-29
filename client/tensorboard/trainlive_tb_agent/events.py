import math
import struct

from tensorboard.summary.writer.record_writer import masked_crc32c
from tensorboard.util.tensor_util import make_ndarray


def read_record(stream):
    header = stream.read(12)
    if len(header) < 12:
        return None
    length, checksum = struct.unpack("<QI", header)
    if length > 64 * 1024 * 1024 or checksum != masked_crc32c(header[:8]):
        raise ValueError("invalid TensorBoard record header")
    payload = stream.read(length)
    footer = stream.read(4)
    if len(payload) < length or len(footer) < 4:
        return None
    if struct.unpack("<I", footer)[0] != masked_crc32c(payload):
        raise ValueError("invalid TensorBoard record checksum")
    return payload


def scalar_values(event):
    for index, item in enumerate(event.summary.value):
        if not 0 < len(item.tag) <= 1024:
            continue
        if item.HasField("simple_value"):
            value = item.simple_value
        elif (
            item.HasField("tensor")
            and item.metadata.plugin_data.plugin_name in ("", "scalars")
            and not item.tensor.tensor_shape.dim
        ):
            tensor = make_ndarray(item.tensor)
            if tensor.dtype.kind not in "fiu":
                continue
            value = float(tensor.item())
        else:
            continue
        if math.isfinite(value) and math.isfinite(event.wall_time):
            yield index, item.tag, value
