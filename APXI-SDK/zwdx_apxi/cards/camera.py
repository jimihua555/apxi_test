"""Camera 旧版阵列提取流程，直接使用原始寄存器和数据接口；delay 单位仍为秒。"""
import time
from pathlib import Path

import numpy as np

from .base import BaseCard
from .camera_image import display_16bit_grayscale, load_binary_as_matrix, swap_16bit_pairs_bytes
from ..client import parameter_warnings
from ..proto import standard_api_pb2 as pb


class CameraCard(BaseCard):
    @parameter_warnings
    def submit_move(self, route_id, source_site, target_site):
        """提交一个移动任务，不启动搬运。
        route_id：目标板卡 rearrangement(id=...) 设置的编号。
        source_site/target_site：从 0 开始的格点下标，应在目标卡已配置的格点表内。
        return：最后一次写入的 BatchReply；写入失败立即停止，不回滚。
        """
        # 先构造全部请求，避免参数类型或 uint32 越界导致部分写入。
        requests = [pb.RegRequest(card_id=self.card_id, addr=addr, value=value)
                    for addr, value in (
                        (0x61 * 4, route_id),
                        (0x62 * 4, source_site),
                        (0x63 * 4, target_site),
                        (0x60 * 4, 0),
                        (0x60 * 4, 1),
                        (0x60 * 4, 0),
                    )]
        for request in requests:
            result = self.write_reg(request.addr, request.value)
            if result.parameter_error:
                return result
        return result

    def submit_moves(self, moves):
        """依次提交 (route_id, source_site, target_site)，不启动搬运。
        返回已尝试任务的 BatchReply 列表；参数错误时停止，包含该条错误结果。
        硬件/通信错误直接抛出，已提交的任务不回滚。
        """
        results = []
        for route_id, source_site, target_site in moves:
            result = self.submit_move(route_id, source_site, target_site)
            results.append(result)
            if result.parameter_error:
                break
        return results

    def start_rearrangement(self):
        """统一启动已提交的移动任务；返回最后一次写入的 BatchReply。"""
        for value in (0, 1, 0):
            result = self.write_reg(0x64 * 4, value)
            if result.parameter_error:
                return result
        return result

    IMAGE_FRAME_ADDRESS_INCREMENT = 0x0020_0000
    EXTRACT_RESULT_ADDRESS_OFFSET = 0x000F_0000
    ADDR_BASE_MATRIX_INF_1 = 0x8000_0000
    ADDR_BASE_MATRIX_INF_2 = 0x9000_0000
    BAUD_SELT = 4

    DEFAULT_PARAMS = {
        "image_rows": 600,
        "image_cols": 800,
        "work_mode": 0,
        "atom_type": 0x0000_0010,
        "matrix_rows": 32,
        "matrix_cols": 32,
        "site_size_rows": 8,
        "site_size_cols": 8,
        "site_grid_interval": 8,
        "atom_inf_start_addr_0": 0x8000_0000,
        "atom_inf_start_addr_1": 0x9000_0000,
        "frame_addr_increment": 0x0020_0000,
        "result_offset_addr": 0x000F_0000,
        "cam_baud_selt": 4,
        "enable_log": True,
    }

    def reset_device(self, delay: float = 0.1):
        self.write_reg(0x00FF * 4, 1)
        time.sleep(float(delay))
        self.write_reg(0x00FF * 4, 0)

    def initialize_image_acquisition_params(self, params=None):
        params = {**self.DEFAULT_PARAMS, **dict(params or {})}
        self.IMAGE_FRAME_ADDRESS_INCREMENT = int(params["frame_addr_increment"])
        self.EXTRACT_RESULT_ADDRESS_OFFSET = int(params["result_offset_addr"])
        self.ADDR_BASE_MATRIX_INF_1 = int(params["atom_inf_start_addr_0"])
        self.ADDR_BASE_MATRIX_INF_2 = int(params["atom_inf_start_addr_1"])
        self.BAUD_SELT = int(params["cam_baud_selt"])

        matrix_rows = int(params["matrix_rows"])
        matrix_cols = int(params["matrix_cols"])
        site_rows = int(params["site_size_rows"])
        site_cols = int(params["site_size_cols"])
        grid_interval = int(params["site_grid_interval"])

        point_weight_len = int(np.floor((site_rows * site_cols + 8 - 1) / 8))
        point_bytes_len = 1 + 1 + 1 + point_weight_len
        point_num = matrix_rows * matrix_cols * point_bytes_len
        point_num_row = int(point_num / matrix_rows)

        load_burst_times = int(np.floor((point_num_row + 256 - 1) / 256))
        load_burst_len = 255
        load_burst_len_last = int(point_num_row - (load_burst_times - 1) * 256 - 1)

        ddr_burst_times = int(np.floor((point_num + 256 - 1) / 256))
        ddr_burst_len = 255
        ddr_burst_len_last = int(point_num - (ddr_burst_times - 1) * 256 - 1)

        row_bytes_len = point_num_row
        site_init_len = int((point_bytes_len - point_weight_len + 1) * matrix_rows)
        total_weights = site_rows * site_cols

        self.write_reg(0x0050 * 4, int(params["image_rows"]))
        self.write_reg(0x000E * 4, int(params["work_mode"]))
        self.write_reg(0x000F * 4, int(params["atom_type"]))
        self.write_reg(0x002D * 4, self.BAUD_SELT)

        if int(params["work_mode"]) == 1:
            self.write_reg(0x0044 * 4, 0)

        atom1_values = [
            self.ADDR_BASE_MATRIX_INF_1,
            row_bytes_len,
            matrix_rows,
            matrix_cols,
            site_init_len,
            point_bytes_len,
            point_weight_len,
            total_weights,
            grid_interval,
            load_burst_times,
            load_burst_len_last,
            load_burst_len,
        ]
        atom2_values = [
            self.ADDR_BASE_MATRIX_INF_2,
            row_bytes_len,
            matrix_rows,
            matrix_cols,
            site_init_len,
            point_bytes_len,
            point_weight_len,
            total_weights,
            grid_interval,
            load_burst_times,
            load_burst_len_last,
            load_burst_len,
        ]

        for index, value in enumerate(atom1_values):
            self.write_reg((0x0010 + index) * 4, int(value))
        self.write_reg(0x0030 * 4, ddr_burst_times)
        self.write_reg(0x0031 * 4, ddr_burst_len)
        self.write_reg(0x0032 * 4, ddr_burst_len_last)

        for index, value in enumerate(atom2_values):
            self.write_reg((0x0020 + index) * 4, int(value))
        self.write_reg(0x0040 * 4, ddr_burst_times)
        self.write_reg(0x0041 * 4, ddr_burst_len)
        self.write_reg(0x0042 * 4, ddr_burst_len_last)

        self.write_reg(0x001C * 4, self.IMAGE_FRAME_ADDRESS_INCREMENT)
        self.write_reg(0x002C * 4, self.EXTRACT_RESULT_ADDRESS_OFFSET)
        self.write_reg(0x0045 * 4, 1)
        self.write_reg(0x0045 * 4, 0)

        if params.get("enable_log", True):
            print("Camera params initialized")
        return params

    def start_matrix_extraction_simulation(self, delay: float = 1.0):
        self.write_reg(0x0033 * 4, 1)
        self.write_reg(0x0033 * 4, 0)
        time.sleep(float(delay))
        self.write_reg(0x0043 * 4, 1)
        self.write_reg(0x0043 * 4, 0)

    def write_hex_data(self, file_path, addr_base, burst_len=1024):
        addr = int(addr_base)
        burst_len = int(burst_len)
        words = []
        with open(file_path, "r") as file:
            for line in file:
                if line.strip():
                    words.append(int(line.strip(), 16))
        for start in range(0, len(words), burst_len):
            chunk = np.ascontiguousarray(words[start : start + burst_len], dtype="<u4")
            if chunk.size:
                self.write_data(addr, chunk.tobytes())
                addr += chunk.size * 4
        return addr

    def write_atom_matrix_info(self, file_path, base_address, data_size=1024, atom_id=None, verbose=True):
        path = Path(file_path)
        if not path.exists():
            raise FileNotFoundError(str(path))
        if int(data_size) <= 0:
            raise ValueError("data_size must be positive")
        self.write_hex_data(path, int(base_address), int(data_size))
        if verbose:
            name = f"atom{atom_id}" if atom_id is not None else "atom matrix"
            print(f"{name} matrix info written to 0x{int(base_address):08X}")
        return True

    def write_multiple_atom_matrix_info(self, file_configs, data_size=1024, verbose=True):
        results = {}
        for index, config in enumerate(file_configs):
            file_path, base_address, atom_id = config
            key = atom_id if atom_id is not None else index
            results[key] = self.write_atom_matrix_info(file_path, base_address, data_size=data_size, atom_id=atom_id, verbose=verbose)
        return results

    def load_atom_para_from_ddr(self, atom_id: int, delay: float = 2.0):
        if int(atom_id) == 1:
            reg_addr = 0x001F * 4
        elif int(atom_id) == 2:
            reg_addr = 0x002F * 4
        else:
            raise ValueError("atom_id must be 1 or 2")
        self.write_reg(reg_addr, 1)
        self.write_reg(reg_addr, 0)
        time.sleep(float(delay))

    def load_all_atom_para_from_ddr(self, delay: float = 2.0):
        self.load_atom_para_from_ddr(1, delay=delay)
        self.load_atom_para_from_ddr(2, delay=delay)

    def extraction_result_read_bram(self, atom_id: int, start_addr: int = 0, length: int = 32, verbose: bool = True, return_data: bool = False):
        if int(atom_id) == 1:
            reg_ctrl_addr = 0x001D * 4
            reg_addr_addr = 0x001E * 4
            reg_data_addr = 0x0120 * 4
        elif int(atom_id) == 2:
            reg_ctrl_addr = 0x002D * 4
            reg_addr_addr = 0x002E * 4
            reg_data_addr = 0x0121 * 4
        else:
            raise ValueError("atom_id must be 1 or 2")

        result = []
        for offset in range(int(length)):
            self.write_reg(reg_ctrl_addr, 1)
            self.write_reg(reg_addr_addr, int(start_addr) + offset)
            self.write_reg(reg_ctrl_addr, 0)
            value = self.read_reg(reg_data_addr)
            result.append(value)
            # if verbose:
            #     print(f"0x{value:08X}")
        if return_data:
            return result

    def image_acquisition_and_storage(self, start_addr, total_size, folder_path, start_addr_result, size, chunk_size=2048, dtype=np.int8):
        """沿用旧版采集流程，保存 BIN、两份 TXT，并绘图保存 PNG
        start_addr/start_addr_result：原图/提取结果的 DDR 字节地址
        total_size/chunk_size：按 dtype 计的元素数，默认 int8 时就是字节数
        size：(宽, 高)；folder_path：输出目录，同名文件会覆盖
        return：读取保存成功为 True，数据块读取保存失败为 False
        """
        folder = Path(folder_path)
        folder.mkdir(parents=True, exist_ok=True)

        width, height = int(size[0]), int(size[1])
        total_size_result = width * height // 32 * 4
        row_size = width // 32 * 4

        elem_bytes = np.dtype(dtype).itemsize
        if chunk_size * elem_bytes > 4096:
            chunk_size = 4096 // elem_bytes

        blocks = [
            (int(start_addr), int(total_size), folder / "original_image.bin", True, "bin", None),
            (int(start_addr_result), total_size_result, folder / "array_result_1.txt", False, "txt", row_size),
            (int(start_addr_result) + 0x00002000, total_size_result, folder / "array_result_2.txt", False, "txt", row_size),
        ]

        for addr, total, path, need_swap, file_type, row_sz in blocks:
            ok, bytes_written = self._read_single_block(
                addr,
                total,
                path,
                chunk_size=chunk_size,
                dtype=dtype,
                need_swap=need_swap,
                file_type=file_type,
                row_size=row_sz,
            )
            if not ok:
                return False
            print(f"{path.name} saved: {bytes_written} bytes")

        self.set_high_quality_plot_style()
        image = self.load_binary_as_matrix(
            folder / "original_image.bin",
            rows=int(size[1]),
            cols=int(size[0]),
            byte_order="little-endian",
            data_type="uint16",
        )
        self.display_16bit_grayscale_improved(
            image,
            title="16-bit Grayscale Image",
            figsize=(15, 10),
            save_path=folder / "original_image.png",
            show_stats=False,
            dpi=300,
        )
        return True

    def set_high_quality_plot_style(self):
        import matplotlib.pyplot as plt

        plt.rcParams["figure.dpi"] = 300
        plt.rcParams["savefig.dpi"] = 300
        plt.rcParams["font.size"] = 10
        plt.rcParams["axes.linewidth"] = 1.5
        plt.rcParams["lines.linewidth"] = 2
        plt.rcParams["figure.facecolor"] = "white"
        plt.rcParams["savefig.facecolor"] = "white"
        plt.rcParams["savefig.bbox"] = "tight"
        plt.rcParams["savefig.pad_inches"] = 0.1
        plt.rcParams["image.interpolation"] = "none"
        plt.rcParams["image.aspect"] = "auto"
        plt.rcParams["image.cmap"] = "gray"
        plt.rcParams["path.simplify"] = False
        plt.rcParams["path.simplify_threshold"] = 0.0
        return plt.rcParams

    def load_binary_as_matrix(self, file_path, rows, cols, byte_order="little-endian", data_type="uint16"):
        return load_binary_as_matrix(file_path, rows, cols, byte_order=byte_order, data_type=data_type)

    def display_16bit_grayscale_improved(self, data, title="16-bit Grayscale Image", figsize=(12, 10), save_path=None, show_stats=True, dpi=300):
        return display_16bit_grayscale(
            data,
            title=title,
            figsize=figsize,
            save_path=save_path,
            show_stats=show_stats,
            dpi=dpi,
        )

    def _read_single_block(self, start_addr, total_size, file_path, chunk_size=2048, dtype=np.uint8, need_swap=False, file_type="bin", row_size=None):
        dtype = np.dtype(dtype)
        total_size = int(total_size)
        chunk_size = int(chunk_size)
        elem_bytes = dtype.itemsize
        file_path = Path(file_path)
        all_data = [] if file_type == "txt" else None

        bytes_written = 0
        try:
            with open(file_path, "wb" if file_type == "bin" else "w") as file:
                current = 0
                while current < total_size:
                    count = min(chunk_size, total_size - current)
                    addr = int(start_addr) + current * elem_bytes

                    offset_in_page = addr % 4096
                    if offset_in_page + count * elem_bytes > 4096:
                        count = max(1, (4096 - offset_in_page) // elem_bytes)

                    raw_data = self.read_data(addr, count * elem_bytes)
                    if raw_data is None or len(raw_data) != count * elem_bytes:
                        raise ValueError("incomplete camera data response")
                    data = np.frombuffer(raw_data, dtype=dtype)
                    current += len(data)
                    bytes_written += len(data) * elem_bytes
                    if file_type == "bin":
                        raw = data.tobytes()
                        file.write(swap_16bit_pairs_bytes(raw) if need_swap else raw)
                    else:
                        all_data.extend(data.tolist())

                if file_type == "txt" and all_data is not None:
                    row_size = int(row_size or len(all_data))
                    all_data = [value & 0xFF if value < 0 else value for value in all_data]
                    for index in range(0, len(all_data), row_size):
                        row = all_data[index : index + row_size]
                        fixed_row = []
                        for word_start in range(0, len(row), 4):
                            fixed_row.extend(row[word_start : word_start + 4][::-1])
                        row = fixed_row
                        file.write("".join(f"{int(value):02X}" for value in row) + "\n")
            return True, bytes_written
        except Exception as exc:
            print(f"read block failed at 0x{int(start_addr):08X}: {exc}")
            return False, bytes_written
