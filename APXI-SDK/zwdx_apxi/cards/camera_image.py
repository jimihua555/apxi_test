"""沿用旧版 Camera 图像加载、绘图和字节序处理。"""
from pathlib import Path

import numpy as np


def load_binary_as_matrix(file_path, rows, cols, byte_order="little-endian", data_type="uint16") -> np.ndarray:
    rows = int(rows)
    cols = int(cols)
    if rows <= 0 or cols <= 0:
        raise ValueError("rows and cols must be positive")

    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(str(path))

    expected = rows * cols
    raw = path.read_bytes()[: expected * 2]
    if len(raw) % 2:
        raw = raw[:-1]

    byte_array = np.frombuffer(raw, dtype=np.uint8)
    byte_order = str(byte_order or "little-endian").lower()
    if byte_order == "big-endian":
        data_uint16 = byte_array[0::2].astype(np.uint16) * 256 + byte_array[1::2].astype(np.uint16)
    else:
        data_uint16 = byte_array[1::2].astype(np.uint16) * 256 + byte_array[0::2].astype(np.uint16)

    data = data_uint16.astype(np.int16) if str(data_type).lower() == "int16" else data_uint16
    if data.size < expected:
        rows = data.size // cols
    data = data[: rows * cols]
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
