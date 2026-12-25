"""沿用旧版 Camera 图像加载、绘图和字节序处理。"""
from pathlib import Path

import numpy as np


# def load_binary_as_matrix(file_path, rows, cols, byte_order="little-endian", data_type="uint16") -> np.ndarray:
#     rows = int(rows)
#     cols = int(cols)
#     if rows <= 0 or cols <= 0:
#         raise ValueError("rows and cols must be positive")

#     path = Path(file_path)
#     if not path.exists():
#         raise FileNotFoundError(str(path))

#     expected = rows * cols
#     raw = path.read_bytes()[: expected * 2]
#     if len(raw) % 2:
#         raw = raw[:-1]

#     byte_array = np.frombuffer(raw, dtype=np.uint8)
#     byte_order = str(byte_order or "little-endian").lower()
#     if byte_order == "big-endian":
#         data_uint16 = byte_array[0::2].astype(np.uint16) * 256 + byte_array[1::2].astype(np.uint16)
#     else:
#         data_uint16 = byte_array[1::2].astype(np.uint16) * 256 + byte_array[0::2].astype(np.uint16)

#     data = data_uint16.astype(np.int16) if str(data_type).lower() == "int16" else data_uint16
#     if data.size < expected:
#         rows = data.size // cols
#     data = data[: rows * cols]
#     return data.reshape(rows, cols)

# ---------------------------------------------------------------
# 8-bit 位反转查找表（等价于 MATLAB 的 persistent lut）
# ---------------------------------------------------------------
def _build_bitrev8_lut() -> np.ndarray:
    lut = np.zeros(256, dtype=np.uint8)
    for k in range(256):
        v = k
        r = 0
        for _ in range(8):
            r = (r << 1) | (v & 1)
            v >>= 1
        lut[k] = r
    return lut

_BITREV8_LUT = _build_bitrev8_lut()


def _bitrev16(arr: np.ndarray) -> np.ndarray:
    """对每个 uint16 的两个字节分别做位反转：0x1234 -> (rev(0x12)<<8)|rev(0x34)"""
    arr = arr.astype(np.uint16, copy=False)
    lo = (arr & np.uint16(0xFF)).astype(np.uint8)
    hi = ((arr >> np.uint16(8)) & np.uint16(0xFF)).astype(np.uint8)
    lo_rev = _BITREV8_LUT[lo].astype(np.uint16)
    hi_rev = _BITREV8_LUT[hi].astype(np.uint16)
    return (hi_rev << np.uint16(8)) | lo_rev


# ---------------------------------------------------------------
def load_binary_as_matrix(
    file_path,
    rows,
    cols,
    byte_order="little-endian",
    data_type="uint16",
    bit_order="lsb",          # ★ 新增可选参数，默认与 MATLAB 一致
) -> np.ndarray:
    # ---- 参数默认值 & 校验 ----
    rows = int(rows)
    cols = int(cols)
    if rows <= 0 or cols <= 0:
        raise ValueError("rows and cols must be positive")

    byte_order = str(byte_order or "little-endian").lower()
    if byte_order not in ("little-endian", "big-endian"):
        raise ValueError("byte_order must be 'little-endian' or 'big-endian'")

    bit_order = str(bit_order or "lsb").lower()
    if bit_order not in ("lsb", "msb"):
        raise ValueError("bit_order must be 'lsb' or 'msb'")

    dt_str = str(data_type).lower()
    if dt_str not in ("uint16", "int16"):
        raise ValueError("data_type must be 'uint16' or 'int16'")

    # ---- 计算期望文件大小 ----
    bytes_per_pixel = 2
    total_pixels = rows * cols
    expected_bytes = total_pixels * bytes_per_pixel

    # ---- 检查文件 ----
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(str(path))

    actual_bytes = path.stat().st_size
    if actual_bytes < expected_bytes:
        raise ValueError(
            f"文件大小不足: 期望 {expected_bytes} 字节, 实际 {actual_bytes} 字节"
        )
    elif actual_bytes > expected_bytes:
        import warnings
        warnings.warn(
            f"文件大小 ({actual_bytes} 字节) 大于期望 ({expected_bytes} 字节)，"
            f"将只读取前 {expected_bytes} 字节。",
            RuntimeWarning,
        )

    # ---- 读取原始数据（等价 onCleanup：with 保证句柄释放）----
    with open(path, "rb") as f:
        raw = f.read(expected_bytes)

    if len(raw) != expected_bytes:
        raise ValueError(
            f"读取数据量不足: 期望 {total_pixels} 个像素, 实际 {len(raw) // bytes_per_pixel} 个"
        )

    # ---- 字节序处理（等价 fread 的 byteOrder）----
    if byte_order == "big-endian":
        data_uint16 = (
            np.frombuffer(raw, dtype=np.uint8)[0::2].astype(np.uint16) * 256
            + np.frombuffer(raw, dtype=np.uint8)[1::2].astype(np.uint16)
        )
    else:
        data_uint16 = (
            np.frombuffer(raw, dtype=np.uint8)[1::2].astype(np.uint16) * 256
            + np.frombuffer(raw, dtype=np.uint8)[0::2].astype(np.uint16)
        )

    if data_uint16.size != total_pixels:
        raise ValueError(
            f"读取数据量不足: 期望 {total_pixels} 个像素, 实际 {data_uint16.size} 个"
        )

    # ---- 位序处理（等价 bitrevbyte）----
    if bit_order == "msb":
        data_uint16 = _bitrev16(data_uint16)

    # ---- 类型转换 ----
    data = data_uint16.astype(np.int16) if dt_str == "int16" else data_uint16

    # ---- 重塑为矩阵（C order 对应 MATLAB 的行优先结果）----
    # MATLAB: reshape(raw,[numCols,numRows]).'  —— 先列优先填充再转置
    # numpy:  raw 是按行存储的像素流，直接 reshape(rows, cols) 即可得到与 MATLAB 一致的结果
    return data.reshape(rows, cols)

def display_16bit_grayscale(data, title="16-bit Grayscale Image", figsize=(12, 10), save_path=None, show_stats=True, dpi=300):
    import matplotlib.pyplot as plt

    data = np.asarray(data)
    if data.ndim != 2:
        raise ValueError("data must be a 2-D matrix")

    plt.rcParams["figure.dpi"] = dpi
    fig, ax = plt.subplots(figsize=figsize)
    image = ax.imshow(data, cmap="gray", interpolation="none")
    ax.set_title(title)
    ax.axis("off")
    plt.colorbar(image, ax=ax, fraction=0.046, pad=0.04)

    if show_stats:
        text = f"min={data.min()}  max={data.max()}  mean={data.mean():.2f}"
        ax.text(0.01, 0.01, text, transform=ax.transAxes, color="white", fontsize=9)

    if save_path is not None:
        fig.savefig(save_path, dpi=dpi, bbox_inches="tight", pad_inches=0.1)
    return fig, ax


def swap_16bit_pairs_bytes(byte_data):
    data = bytearray(byte_data)
    for index in range(0, len(data) - len(data) % 4, 4):
        data[index], data[index + 1], data[index + 2], data[index + 3] = (
            data[index + 2],
            data[index + 3],
            data[index],
            data[index + 1],
        )
    return bytes(data)
