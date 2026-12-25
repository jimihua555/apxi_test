"""Camera 旧版阵列提取流程，直接使用原始寄存器和数据接口；delay 单位仍为秒。"""
import time
from pathlib import Path
from dataclasses import dataclass
from typing import Optional

import numpy as np

from .base import BaseCard
from .camera_image import display_16bit_grayscale, load_binary_as_matrix, swap_16bit_pairs_bytes


@dataclass
class CamCfgInstr:
    op: str                 # "write" / "read" / "write_verify" / "ro_read" / "poll"
    addr: int               # 设备寄存器地址
    val: Optional[int] = None        # 写入值（write/write_verify 用）
    expect: Optional[int] = None     # 期望回读值（默认等于 val）
    err_code: Optional[int] = None   # 失败返回码
    name: str = ""          # 打印用
    poll_done: Optional[int] = None  # poll 指令：等待回读 == poll_done
    poll_err: Optional[int] = None   # poll 指令：回读 == poll_err 视为错误

@dataclass
class DmaBurstParamType:
    FrameDualPixelNum: int = 0   # 半帧（双像素）总数
    ReadBurstTimes: int = 0      # 突发读次数
    ReadThresholdLast: int = 0   # 最后一次突发读的阈值（余数）

class CameraCard(BaseCard):
    IMAGE_FRAME_ADDRESS_INCREMENT = 0x0020_0000
    EXTRACT_RESULT_ADDRESS_OFFSET = 0x000F_0000
    ADDR_BASE_MATRIX_INF_1        = 0x8000_0000
    ADDR_BASE_MATRIX_INF_2        = 0x9000_0000
    BAUD_SELT                     = 4

    #---------------------------------------------------------------------------------------
    # (Configuration Mode)
    MB_CXP_CAM_CFG_SATTE_CTRL    = 0x0046
    MB_CXP_CAM_CFG_SATTE_LABLE   = 0x0119

    BRAM_REG_CFG_MODE            = 0x0058
    BRAM_REG_CFG_MODE_AUTO       = 0x1   # 自动配置
    BRAM_REG_CFG_MODE_MANUAL     = 0x0   # 手动配置

    # (Exit Configuration State)
    BRAM_REG_CFG_EXIT_FLAG       = 0x0059
    BRAM_REG_CFG_EXIT_FLAG_SET   = 0x1
    BRAM_REG_CFG_EXIT_FLAG_CLEAR = 0x0

    # 指令类型
    BRAM_INSTR_READ_ONLY         = 0x0
    BRAM_INSTR_READ_WRITE        = 0x1
       
    # BRAM 寄存器地址       
    BRAM_REG_EXEC_FLAG           = 0x0001
    BRAM_REG_INSTR_TYPE          = 0x0002
    BRAM_REG_CFG_ADDR            = 0x0003
    BRAM_REG_CFG_VAL             = 0x0004
    BRAM_REG_WRITE_BACK          = 0x0050

    # 执行标志
    BRAM_EXEC_START              = 0x1
    BRAM_EXEC_DONE               = 0x0

    # 配置阶段(对应 C 的 camCfgPhase)
    CAM_CFG_PHASE_PROCESS_DONE   = 1   # 具体数值按你工程定义调整

    BRAM_REG_RBACK_ADDR_RX_COUNT           = 0x0051
    BRAM_REG_RBACK_ADDR_DROP_COUNT         = 0x0052
    BRAM_REG_RBACK_ADDR_RX_FRAMES_COUNT    = 0x0053
    BRAM_REG_RBACK_ADDR_WRONGID_DROP_COUNT = 0x0054
    BRAM_REG_RBACK_ADDR_DROP_FRAMES_COUNT  = 0x0055
    BRAM_REG_RBACK_ADDR_STREAM_ID_STATUS   = 0x0056
    BRAM_REG_RBACK_ADDR_CRC_COUNT          = 0x0057

    #******************************************************************************

    # ============================================================
    # Camera (Device) GenICam Registers
    # ============================================================
    # Camera Information (RO)
    CAM_DEV_SERIAL_NUM_L_REG     = 0xE2000110
    CAM_DEV_SERIAL_NUM_H_REG     = 0xE2000114
    CAM_DEV_VENDOR_NAME0_REG     = 0xE2000070
    CAM_DEV_VENDOR_NAME1_REG     = 0xE2000074
    CAM_DEV_VENDOR_NAME2_REG     = 0xE2000078
    CAM_DEV_MODEL_NAME0_REG      = 0xE2000090
    CAM_DEV_MODEL_NAME1_REG      = 0xE2000094
    CAM_DEV_MODEL_NAME2_REG      = 0xE2000098
    CAM_DEV_VERSION_REG          = 0xE20000F0

    # Image Format Information
    CAM_PIXEL_CODING_REG         = 0xE20200DC
    CAM_PIXEL_SIZE_REG           = 0xE20200FC

    # Subarray ROI Params
    CAM_SUBARRAY_H_POS_REG       = 0xE2020094
    CAM_SUBARRAY_H_SIZE_REG      = 0xE2020098
    CAM_SUBARRAY_V_POS_REG       = 0xE202009C
    CAM_SUBARRAY_V_SIZE_REG      = 0xE20200A0
    CAM_APPLY_IMG_FORMAT_REG     = 0xE202005C

    # Camera Control
    CAM_IMG_ACQUISITION_REG      = 0xE203003C

    # Operation & Trigger
    CAM_OPERATION_MODE_REG       = 0xE207003C
    CAM_EXT_TRIGGER_MODE_REG     = 0xE207005C
    CAM_GLOBAL_RESET_MODE_REG    = 0xE22F003C
    CAM_TRIGGER_SOURCE_REG       = 0xE207007C

    # Timing Output
    CAM_TIMING_OUTPUT_SEL_REG    = 0xE20900BC
    CAM_TRIGGER_OUTPUT_FUNC_REG  = 0xE20900DC

    # Exposure
    CAM_EXP_MULT_REG             = 0xE204002C
    CAM_EXP_DIV_REG              = 0xE2040030
    CAM_EXP_MIN_REG              = 0xE2040034
    CAM_EXP_MAX_REG              = 0xE2040038
    CAM_EXP2_SET_REG             = 0xE204003C

    # ===================== Value Macros =====================
    CAM_EXP2_VALUE               = 1            # Exp2 曝光设置，范围 [1, 250000000]
          
    PIXEL_CODING_MONO            = 0
    PIXEL_SIZE_BPP16             = 16
         
    ACQ_STOP                     = 1
    ACQ_START                    = 8
        
    OP_MODE_FREE_RUNNING         = 0
    OP_MODE_EXT_TRIGGER          = 1
        
    EXT_TRIG_EDGE                = 0
    EXT_TRIG_LEVEL               = 1
    EXT_TRIG_SYNCREAD            = 127
        
    GLOBAL_RESET_OFF             = 0
    GLOBAL_RESET_ON              = 3
        
    TRIG_SRC_BNC                 = 0
          
    TIMING_OUT_TRIG_IN           = 0
    TIMING_OUT_TIMING1           = 1
    TIMING_OUT_TIMING2           = 2
    TIMING_OUT_TIMING3           = 3
    
    TRIG_OUT_GLOBAL_EXPOSURE     = 123
    
    APPLY_IMG_FORMAT_APPLY       = 1
    APPLY_IMG_FORMAT_DONE        = 0
    APPLY_IMG_FORMAT_ERR         = 16

    #***************************************************************************
    # DMA 突发参数 BRAM 寄存器地址
    BRAM_REG_DMA_FRAME_DUAL_PIXEL_NUM = 0x0035
    BRAM_REG_DMA_READ_BURST_TIMES     = 0x0036
    BRAM_REG_DMA_READ_THRESHOLD_LAST  = 0x0037
    BRAM_REG_DMA_START                = 0x0034   # 1=启动, 0=结束

    # DMA 图像尺寸/分块参数 BRAM 寄存器 DDR to Pixel Line
    BRAM_REG_DMA_IMG_HEIGHT   = 0x0039
    BRAM_REG_DMA_IMG_WIDTH    = 0x003A
    BRAM_REG_DMA_BLOCK_H      = 0x003B
    BRAM_REG_DMA_BLOCK_W      = 0x003C
    BRAM_REG_DMA_DIM_START    = 0x0038   # 1=启动, 0=结束

    # ========== 【用户可编辑的配置表，放在函数外面！】==========
    HAMAMATSU_INIT_CFG_TABLE = [
        # 类型, reg_name, value, err_code, name
        ("ro_read", "CAM_DEV_SERIAL_NUM_L_REG", None, None, "SerialNum L"),
        ("ro_read", "CAM_DEV_SERIAL_NUM_H_REG", None, None, "SerialNum H"),
        ("ro_read", "CAM_DEV_VENDOR_NAME0_REG", None, None, "Vendor Word0"),
        ("ro_read", "CAM_DEV_VENDOR_NAME1_REG", None, None, "Vendor Word1"),
        ("ro_read", "CAM_DEV_VENDOR_NAME2_REG", None, None, "Vendor Word2"),
        ("ro_read", "CAM_DEV_MODEL_NAME0_REG", None, None, "Model Word0"),
        ("ro_read", "CAM_DEV_MODEL_NAME1_REG", None, None, "Model Word1"),
        ("ro_read", "CAM_DEV_MODEL_NAME2_REG", None, None, "Model Word2"),
        ("ro_read", "CAM_DEV_VERSION_REG", None, None, "Device Version"),
        ("ro_read", "CAM_PIXEL_CODING_REG", None, None, "Pixel Coding"),
        ("ro_read", "CAM_PIXEL_SIZE_REG", None, None, "Pixel Size"),
        ("ro_read", "CAM_EXP_MULT_REG", None, None, "Exp Mult"),
        ("ro_read", "CAM_EXP_DIV_REG", None, None, "Exp Div"),
        ("ro_read", "CAM_EXP_MIN_REG", None, None, "Exp Min"),
        ("ro_read", "CAM_EXP_MAX_REG", None, None, "Exp Max"),

        ("write_verify", "CAM_IMG_ACQUISITION_REG", "ACQ_STOP", 1, "ACQ STOP"),

        ("write_verify", "CAM_SUBARRAY_H_POS_REG", 0, 10, "ROI H_POS"),
        ("write_verify", "CAM_SUBARRAY_H_SIZE_REG", 4096, 11, "ROI H_SIZE"), # 用户改这里
        ("write_verify", "CAM_SUBARRAY_V_POS_REG", 0, 12, "ROI V_POS"),
        ("write_verify", "CAM_SUBARRAY_V_SIZE_REG", 2304, 13, "ROI V_SIZE"), # 用户改这里
        ("poll", "CAM_APPLY_IMG_FORMAT_REG", {"val":"APPLY_IMG_FORMAT_APPLY", "poll_done":"APPLY_IMG_FORMAT_APPLY", "poll_err":"APPLY_IMG_FORMAT_ERR"}, 14, "APPLY ROI"),

        ("write_verify", "CAM_OPERATION_MODE_REG", "OP_MODE_EXT_TRIGGER", 2, "OP_MODE EXT_TRIG"),
        ("write_verify", "CAM_EXT_TRIGGER_MODE_REG", "EXT_TRIG_EDGE", 3, "EXT_TRIG EDGE"),
        ("write_verify", "CAM_TRIGGER_SOURCE_REG", "TRIG_SRC_BNC", 4, "TRIG SRC BNC"),

        ("write_verify", "CAM_GLOBAL_RESET_MODE_REG", "GLOBAL_RESET_ON", None, "GLOBAL RESET ON"),

        ("write_verify", "CAM_EXP2_SET_REG", "CAM_EXP2_VALUE", 6, "EXP2 SET"), # 用户曝光参数
        ("write_verify", "CAM_IMG_ACQUISITION_REG", "ACQ_START", 7, "ACQ START"),
    ]
    # ===================== 用户外部覆盖参数（重点！用户在这里修改）=====================
    # key：寄存器名字，和上面表内 reg_name 完全一致
    # value：用户要写入寄存器的值 
    hamamatsu_cam_cfg_user_override  = {
        "CAM_SUBARRAY_H_POS_REG": 0,
        "CAM_SUBARRAY_H_SIZE_REG": 4096,
        "CAM_SUBARRAY_V_POS_REG": 0,
        "CAM_SUBARRAY_V_SIZE_REG": 2304,
        "CAM_GLOBAL_RESET_MODE_REG": "GLOBAL_RESET_ON", # 也可以直接填数值
        "CAM_EXP2_SET_REG": "CAM_EXP2_VALUE",
    }
    #---------------------------------------------------------------------------------------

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

    def image_acquisition_and_storage(self, start_addr, img_width, img_height, folder_path, start_addr_result, size, chunk_size=2048, dtype=np.int8):
        """沿用旧版采集流程，保存 BIN、两份 TXT，并绘图保存 PNG
        start_addr/start_addr_result: 原图/提取结果的 DDR 字节地址
        total_size/chunk_size: 按 dtype 计的元素数，默认 int8 时就是字节数
        size: (宽, 高)；folder_path: 输出目录，同名文件会覆盖
        return: 读取保存成功为 True，数据块读取保存失败为 False
        """
        folder = Path(folder_path)
        folder.mkdir(parents=True, exist_ok=True)

        atom_width, atom_height = int(size[0]), int(size[1])
        total_size_result_atom = atom_width * atom_height // 32 * 4
        total_size_result = img_width  * img_height // 32 * 4
        row_size = img_width // 32 * 4

        # elem_bytes = np.dtype(dtype).itemsize
        # if chunk_size * elem_bytes > 4096:
        #     chunk_size = 4096 // elem_bytes

        blocks = [
            (int(start_addr), int(img_width * img_height), folder / "original_image.bin", True, "bin", None),
            (int(start_addr_result), total_size_result_atom, folder / "array_result_1.txt", False, "txt", size[1]),
            (int(start_addr_result) + 0x00002000, total_size_result_atom, folder / "array_result_2.txt", False, "txt", size[1]),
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
            rows=img_height,# int(size[1]),
            cols=img_width , # int(size[0]),
            # byte_order="little-endian",
            byte_order="big-endian",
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

                    # offset_in_page = addr % 4096*4
                    # if offset_in_page + count * elem_bytes > 4096*4:
                    #     count = max(1, (4096*4 - offset_in_page) // elem_bytes)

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

    #===============================================================================================================
    def calc_dma_frame_burst_params(self, pixel_bits: int,
                                    data_width: int,
                                    img_width: int,
                                    img_height: int) -> DmaBurstParamType:
        """
        计算 DMA 突发读参数。

        :param pixel_bits: 像素位宽（如 16）
        :param data_width: 数据总线位宽（如 32/64，单位 bit）
        :param img_width:  图像宽度（像素）
        :param img_height: 图像高度（行）
        :return: DmaBurstParamType
        """
        ret = DmaBurstParamType()

        read_threshold = 256

        bytes_per_word = data_width // 8
        pixel_bytes    = (pixel_bits + 7) // 8
        row_stride     = img_width * pixel_bytes
        words_per_line = (row_stride + bytes_per_word - 1) // bytes_per_word

        frame_width  = words_per_line
        frame_height = img_height

        half_total = (frame_width * frame_height) // 2
        ret.FrameDualPixelNum = half_total

        ret.ReadBurstTimes = (half_total + read_threshold - 1) // read_threshold

        ret.ReadThresholdLast = half_total - (ret.ReadBurstTimes - 1) * read_threshold

        return ret
    
    def start_dma_burst(self, roi_img_width: int, roi_img_height: int):
        """按当前 ROI 尺寸计算并启动一次 DMA 突发读"""
        param = self.calc_dma_frame_burst_params(16, 128, roi_img_width, roi_img_height)

        self.write_reg(self.BRAM_REG_DMA_FRAME_DUAL_PIXEL_NUM * 4, param.FrameDualPixelNum)
        self.write_reg(self.BRAM_REG_DMA_READ_BURST_TIMES     * 4, param.ReadBurstTimes)
        self.write_reg(self.BRAM_REG_DMA_READ_THRESHOLD_LAST  * 4, param.ReadThresholdLast)

        # print(f"{self.read_reg(self.BRAM_REG_DMA_FRAME_DUAL_PIXEL_NUM * 4):04x}")
        # print(f"{self.read_reg(self.BRAM_REG_DMA_READ_BURST_TIMES     * 4):04x}")
        # print(f"{self.read_reg(self.BRAM_REG_DMA_READ_THRESHOLD_LAST  * 4):04x}")

        self.write_reg(self.BRAM_REG_DMA_START * 4, 1)
        time.sleep(100e-6)
        self.write_reg(self.BRAM_REG_DMA_START * 4, 0)

        #***************************************************************************************
        #ddr to pixel line
        self.write_reg(self.BRAM_REG_DMA_IMG_HEIGHT * 4, 2304)
        self.write_reg(self.BRAM_REG_DMA_IMG_WIDTH  * 4, 4096)
        self.write_reg(self.BRAM_REG_DMA_BLOCK_H    * 4, 256)
        self.write_reg(self.BRAM_REG_DMA_BLOCK_W    * 4, 256)

        self.write_reg(self.BRAM_REG_DMA_DIM_START * 4, 1)
        time.sleep(100e-6)          # usleep(100)
        self.write_reg(self.BRAM_REG_DMA_DIM_START * 4, 0)
 
    # def build_hamamatsu_init_table(self, user_cfg_table):
    #     """根据外部用户配置表，构建CamCfgInstr指令列表T"""
    #     T = []
    #     # 寄存器名字 -> self属性映射
    #     reg_map = {
    #         "CAM_DEV_SERIAL_NUM_L_REG": self.CAM_DEV_SERIAL_NUM_L_REG,
    #         "CAM_DEV_SERIAL_NUM_H_REG": self.CAM_DEV_SERIAL_NUM_H_REG,
    #         "CAM_DEV_VENDOR_NAME0_REG": self.CAM_DEV_VENDOR_NAME0_REG,
    #         "CAM_DEV_VENDOR_NAME1_REG": self.CAM_DEV_VENDOR_NAME1_REG,
    #         "CAM_DEV_VENDOR_NAME2_REG": self.CAM_DEV_VENDOR_NAME2_REG,
    #         "CAM_DEV_MODEL_NAME0_REG": self.CAM_DEV_MODEL_NAME0_REG,
    #         "CAM_DEV_MODEL_NAME1_REG": self.CAM_DEV_MODEL_NAME1_REG,
    #         "CAM_DEV_MODEL_NAME2_REG": self.CAM_DEV_MODEL_NAME2_REG,
    #         "CAM_DEV_VERSION_REG": self.CAM_DEV_VERSION_REG,
    #         "CAM_PIXEL_CODING_REG": self.CAM_PIXEL_CODING_REG,
    #         "CAM_PIXEL_SIZE_REG": self.CAM_PIXEL_SIZE_REG,
    #         "CAM_EXP_MULT_REG": self.CAM_EXP_MULT_REG,
    #         "CAM_EXP_DIV_REG": self.CAM_EXP_DIV_REG,
    #         "CAM_EXP_MIN_REG": self.CAM_EXP_MIN_REG,
    #         "CAM_EXP_MAX_REG": self.CAM_EXP_MAX_REG,
    #         "CAM_IMG_ACQUISITION_REG": self.CAM_IMG_ACQUISITION_REG,
    #         "CAM_SUBARRAY_H_POS_REG": self.CAM_SUBARRAY_H_POS_REG,
    #         "CAM_SUBARRAY_H_SIZE_REG": self.CAM_SUBARRAY_H_SIZE_REG,
    #         "CAM_SUBARRAY_V_POS_REG": self.CAM_SUBARRAY_V_POS_REG,
    #         "CAM_SUBARRAY_V_SIZE_REG": self.CAM_SUBARRAY_V_SIZE_REG,
    #         "CAM_APPLY_IMG_FORMAT_REG": self.CAM_APPLY_IMG_FORMAT_REG,
    #         "CAM_OPERATION_MODE_REG": self.CAM_OPERATION_MODE_REG,
    #         "CAM_EXT_TRIGGER_MODE_REG": self.CAM_EXT_TRIGGER_MODE_REG,
    #         "CAM_TRIGGER_SOURCE_REG": self.CAM_TRIGGER_SOURCE_REG,
    #         "CAM_GLOBAL_RESET_MODE_REG": self.CAM_GLOBAL_RESET_MODE_REG,
    #         "CAM_EXP2_SET_REG": self.CAM_EXP2_SET_REG,
    #     }
    #     val_map = {
    #         "ACQ_STOP": self.ACQ_STOP,
    #         "ACQ_START": self.ACQ_START,
    #         "OP_MODE_EXT_TRIGGER": self.OP_MODE_EXT_TRIGGER,
    #         "EXT_TRIG_EDGE": self.EXT_TRIG_EDGE,
    #         "TRIG_SRC_BNC": self.TRIG_SRC_BNC,
    #         "GLOBAL_RESET_ON": self.GLOBAL_RESET_ON,
    #         "CAM_EXP2_VALUE": self.CAM_EXP2_VALUE,
    #         "APPLY_IMG_FORMAT_APPLY": self.APPLY_IMG_FORMAT_APPLY,
    #         "APPLY_IMG_FORMAT_ERR": self.APPLY_IMG_FORMAT_ERR,
    #     }

    #     for item in user_cfg_table:
    #         op_type, reg_name, val_info, err_code, name = item
    #         reg_addr = reg_map[reg_name]

    #         if op_type == "ro_read":
    #             T.append(CamCfgInstr(op_type, reg_addr, name=name))
    #         elif op_type == "write_verify":
    #             if isinstance(val_info, str):
    #                 real_val = val_map[val_info]
    #             else:
    #                 real_val = val_info
    #             T.append(CamCfgInstr(op_type, reg_addr, real_val, err_code=err_code, name=name))
    #         elif op_type == "poll":
    #             # poll是特殊指令
    #             poll_args = val_info
    #             real_val = val_map[poll_args["val"]]
    #             real_poll_done = val_map[poll_args["poll_done"]]
    #             real_poll_err = val_map[poll_args["poll_err"]]
    #             T.append(CamCfgInstr(op_type, reg_addr,
    #                 val=real_val,
    #                 poll_done=real_poll_done,
    #                 poll_err=real_poll_err,
    #                 err_code=err_code, name=name))
    #     return T

    def build_hamamatsu_init_table(self, cfg_table, override_dict=None):
        T = []
        if override_dict is None:
            override_dict = {}

        reg_map = {
            "CAM_DEV_SERIAL_NUM_L_REG": self.CAM_DEV_SERIAL_NUM_L_REG,
            "CAM_DEV_SERIAL_NUM_H_REG": self.CAM_DEV_SERIAL_NUM_H_REG,
            "CAM_DEV_VENDOR_NAME0_REG": self.CAM_DEV_VENDOR_NAME0_REG,
            "CAM_DEV_VENDOR_NAME1_REG": self.CAM_DEV_VENDOR_NAME1_REG,
            "CAM_DEV_VENDOR_NAME2_REG": self.CAM_DEV_VENDOR_NAME2_REG,
            "CAM_DEV_MODEL_NAME0_REG": self.CAM_DEV_MODEL_NAME0_REG,
            "CAM_DEV_MODEL_NAME1_REG": self.CAM_DEV_MODEL_NAME1_REG,
            "CAM_DEV_MODEL_NAME2_REG": self.CAM_DEV_MODEL_NAME2_REG,
            "CAM_DEV_VERSION_REG": self.CAM_DEV_VERSION_REG,
            "CAM_PIXEL_CODING_REG": self.CAM_PIXEL_CODING_REG,
            "CAM_PIXEL_SIZE_REG": self.CAM_PIXEL_SIZE_REG,
            "CAM_EXP_MULT_REG": self.CAM_EXP_MULT_REG,
            "CAM_EXP_DIV_REG": self.CAM_EXP_DIV_REG,
            "CAM_EXP_MIN_REG": self.CAM_EXP_MIN_REG,
            "CAM_EXP_MAX_REG": self.CAM_EXP_MAX_REG,
            "CAM_IMG_ACQUISITION_REG": self.CAM_IMG_ACQUISITION_REG,
            "CAM_SUBARRAY_H_POS_REG": self.CAM_SUBARRAY_H_POS_REG,
            "CAM_SUBARRAY_H_SIZE_REG": self.CAM_SUBARRAY_H_SIZE_REG,
            "CAM_SUBARRAY_V_POS_REG": self.CAM_SUBARRAY_V_POS_REG,
            "CAM_SUBARRAY_V_SIZE_REG": self.CAM_SUBARRAY_V_SIZE_REG,
            "CAM_APPLY_IMG_FORMAT_REG": self.CAM_APPLY_IMG_FORMAT_REG,
            "CAM_OPERATION_MODE_REG": self.CAM_OPERATION_MODE_REG,
            "CAM_EXT_TRIGGER_MODE_REG": self.CAM_EXT_TRIGGER_MODE_REG,
            "CAM_TRIGGER_SOURCE_REG": self.CAM_TRIGGER_SOURCE_REG,
            "CAM_GLOBAL_RESET_MODE_REG": self.CAM_GLOBAL_RESET_MODE_REG,
            "CAM_EXP2_SET_REG": self.CAM_EXP2_SET_REG,
        }
        const_map = {
            "ACQ_STOP": self.ACQ_STOP,
            "ACQ_START": self.ACQ_START,
            "OP_MODE_EXT_TRIGGER": self.OP_MODE_EXT_TRIGGER,
            "EXT_TRIG_EDGE": self.EXT_TRIG_EDGE,
            "TRIG_SRC_BNC": self.TRIG_SRC_BNC,
            "GLOBAL_RESET_ON": self.GLOBAL_RESET_ON,
            "CAM_EXP2_VALUE": self.CAM_EXP2_VALUE,
            "APPLY_IMG_FORMAT_APPLY": self.APPLY_IMG_FORMAT_APPLY,
            "APPLY_IMG_FORMAT_ERR": self.APPLY_IMG_FORMAT_ERR,
        }

        for item in cfg_table:
            op_type, reg_name, val_info, err_code, name = item
            reg_addr = reg_map[reg_name]

            # 如果用户指定了该寄存器，优先使用用户的值
            if reg_name in override_dict:
                val_info = override_dict[reg_name]

            if op_type == "ro_read":
                T.append(CamCfgInstr(op_type, reg_addr, name=name))

            elif op_type == "write_verify":
                # 判断是常量字符串还是直接数字
                if isinstance(val_info, str) and val_info in const_map:
                    real_val = const_map[val_info]
                else:
                    real_val = val_info
                T.append(CamCfgInstr(op_type, reg_addr, real_val, err_code=err_code, name=name))

            elif op_type == "poll":
                poll_cfg = val_info
                real_val = const_map[poll_cfg["val"]]
                real_poll_done = const_map[poll_cfg["poll_done"]]
                real_poll_err = const_map[poll_cfg["poll_err"]]
                T.append(CamCfgInstr(op_type, reg_addr,
                    val=real_val,
                    poll_done=real_poll_done,
                    poll_err=real_poll_err,
                    err_code=err_code, name=name))
        return T
    
    def _bram_send_instr(self, instr_type: int, addr: int, val: int = 0):
        """把一条指令写入 BRAM 寄存器组，并置 EXEC_FLAG=START"""
        self.write_reg(self.BRAM_REG_INSTR_TYPE * 4, instr_type)
        self.write_reg(self.BRAM_REG_CFG_ADDR * 4, addr)
        if instr_type == self.BRAM_INSTR_READ_WRITE:
            self.write_reg(self.BRAM_REG_CFG_VAL * 4, val)
        self.write_reg(self.BRAM_REG_EXEC_FLAG * 4, self.BRAM_EXEC_START)

    def _bram_wait_done(self, timeout_s: float = 1.0) -> bool:
        """等待 EXEC_FLAG 回到 DONE（0）"""
        t0 = time.time()
        while time.time() - t0 < timeout_s:
            if self.read_reg(self.BRAM_REG_EXEC_FLAG * 4) == self.BRAM_EXEC_DONE:
                return True
            time.sleep(1e-3)
        return False

    def _bram_read_back(self) -> int:
        """读 WRITE_BACK 得到设备回读值"""
        return self.read_reg(self.BRAM_REG_WRITE_BACK * 4)

    def cam_hamamatsu_init(self, override_dict=None) -> int:
        print("\r===== Hamamatsu Camera Init Start =====\r")
        table = self.build_hamamatsu_init_table(self.HAMAMATSU_INIT_CFG_TABLE, override_dict)

        # 只读寄存器缓存，便于打印相机信息
        ro_cache = {}

        for idx, ins in enumerate(table):
            print(f"[{idx:02d}] {ins.name} (op={ins.op}, addr=0x{ins.addr:08x})")

            if ins.op == "ro_read":
                # 只读：下发 READ_ONLY 指令，回读 WRITE_BACK
                self._bram_send_instr(self.BRAM_INSTR_READ_ONLY, ins.addr, 0)
                # self.reg_cfg_exec_one_instruction()
                if not self._bram_wait_done():
                    print(f"ERR: ro_read timeout @ {ins.name}\r")
                    return 20
                ro_cache[ins.addr] = self._bram_read_back()
                print(f"    read 0x{ins.addr:08x} = 0x{ro_cache[ins.addr]:08x}\r")

            elif ins.op == "write_verify":
                # 写：下发 READ_WRITE 指令
                expect = ins.val if ins.expect is None else ins.expect
                self._bram_send_instr(self.BRAM_INSTR_READ_WRITE, ins.addr, ins.val)
                # self.reg_cfg_exec_one_instruction()
                if not self._bram_wait_done():
                    print(f"ERR: write_verify timeout @ {ins.name}\r")
                    return ins.err_code if ins.err_code is not None else 21
                rd = self._bram_read_back()
                if rd != expect:
                    print(f"ERR[{ins.err_code}]: {ins.name} verify fail! "
                        f"wr:0x{ins.val:x} rd:0x{rd:x}\r")
                    if ins.err_code is not None:
                        return ins.err_code
                else:
                    print(f"    {ins.name} OK (0x{rd:x})\r")

            elif ins.op == "poll":
                # 写 APPLY，然后轮询直到回读 != APPLY
                self._bram_send_instr(self.BRAM_INSTR_READ_WRITE, ins.addr, ins.val)
                # self.reg_cfg_exec_one_instruction()
                if not self._bram_wait_done():
                    print(f"ERR: poll write timeout @ {ins.name}\r")
                    return 22
                while True:
                    self._bram_send_instr(self.BRAM_INSTR_READ_ONLY, ins.addr, 0)
                    # self.reg_cfg_exec_one_instruction()
                    if not self._bram_wait_done():
                        print(f"ERR: poll read timeout @ {ins.name}\r")
                        return 23
                    rd = self._bram_read_back()
                    if rd != ins.poll_done:      # 离开 APPLY 状态
                        break
                    time.sleep(1e-3)
                if rd == ins.poll_err:
                    print(f"ERR[{ins.err_code}]: {ins.name} image format error(16)\r")
                    return ins.err_code
                print(f"    {ins.name} done (0x{rd:x})\r")

            else:
                print(f"ERR: unknown op {ins.op}\r")
                return 24

        # 打印相机信息（与 C 版一致）
        if self.CAM_DEV_SERIAL_NUM_L_REG in ro_cache and self.CAM_DEV_SERIAL_NUM_H_REG in ro_cache:
            lo = ro_cache[self.CAM_DEV_SERIAL_NUM_L_REG] & 0xFFFFFFFF
            hi = ro_cache[self.CAM_DEV_SERIAL_NUM_H_REG] & 0xFFFFFFFF
            print(f"Camera Serial Number = 0x{(hi << 32) | lo:016x}\r")
        for addr, label in [
            (self.CAM_DEV_VENDOR_NAME0_REG, "Vendor Word0"),
            (self.CAM_DEV_VENDOR_NAME1_REG, "Vendor Word1"),
            (self.CAM_DEV_VENDOR_NAME2_REG, "Vendor Word2"),
            (self.CAM_DEV_MODEL_NAME0_REG,  "Model Word0"),
            (self.CAM_DEV_MODEL_NAME1_REG,  "Model Word1"),
            (self.CAM_DEV_MODEL_NAME2_REG,  "Model Word2"),
            (self.CAM_DEV_VERSION_REG,      "Device Version"),
            (self.CAM_PIXEL_CODING_REG,     "Pixel Coding"),
            (self.CAM_PIXEL_SIZE_REG,       "Pixel Size"),
            (self.CAM_EXP_MULT_REG,         "Exp Mult"),
            (self.CAM_EXP_DIV_REG,          "Exp Div"),
            (self.CAM_EXP_MIN_REG,          "Exp Min"),
            (self.CAM_EXP_MAX_REG,          "Exp Max"),
        ]:
            if addr in ro_cache:
                print(f"{label} = 0x{ro_cache[addr]:x}\r")

        print("===== Hamamatsu Camera Init SUCCESS =====\n\r")
        return 0

    #------------------------------------------------------------------------
    # END
    #------------------------------------------------------------------------
    # def cam_hamamatsu_init(self): 
    #     """
    #     浜松相机初始化：
    #     读取相机信息 -> 配置外触发边沿触发、BNC触发源、Global Reset、曝光 -> 启动采集
    #     每次写寄存器后回读校验，失败立即返回错误码
    #     返回 0 成功；非 0 为出错步骤错误码
    #     """
    #     ret = 0
    #     print("\n\r===== Hamamatsu Camera Init Start =====\n\r")

    #     # ---------- 1. 读取相机信息（只读寄存器）----------
    #     reg_rd_val = self.read_reg(self.CAM_DEV_SERIAL_NUM_L_REG)
    #     serial_num = reg_rd_val & 0xFFFFFFFF
    #     reg_rd_val = self.read_reg(self.CAM_DEV_SERIAL_NUM_H_REG)
    #     serial_num |= (reg_rd_val & 0xFFFFFFFF) << 32
    #     print(f"Camera Serial Number = 0x{serial_num:016x}\n\r")

    #     reg_rd_val = self.read_reg(self.CAM_DEV_VENDOR_NAME0_REG)
    #     print(f"Vendor Name Word0 = 0x{reg_rd_val:x}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_DEV_VENDOR_NAME1_REG)
    #     print(f"Vendor Name Word1 = 0x{reg_rd_val:x}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_DEV_VENDOR_NAME2_REG)
    #     print(f"Vendor Name Word2 = 0x{reg_rd_val:x}\n\r")

    #     reg_rd_val = self.read_reg(self.CAM_DEV_MODEL_NAME0_REG)
    #     print(f"Model Name Word0 = 0x{reg_rd_val:x}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_DEV_MODEL_NAME1_REG)
    #     print(f"Model Name Word1 = 0x{reg_rd_val:x}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_DEV_MODEL_NAME2_REG)
    #     print(f"Model Name Word2 = 0x{reg_rd_val:x}\n\r")

    #     reg_rd_val = self.read_reg(self.CAM_DEV_VERSION_REG)
    #     print(f"Camera Device Version = 0x{reg_rd_val:x}\n\r")

    #     reg_rd_val = self.read_reg(self.CAM_PIXEL_CODING_REG)
    #     print(f"Pixel Coding = 0x{reg_rd_val:x} (Mono={self.PIXEL_CODING_MONO})\n\r")

    #     reg_rd_val = self.read_reg(self.CAM_PIXEL_SIZE_REG)
    #     print(f"Pixel Size = 0x{reg_rd_val:x} (Bpp16={self.PIXEL_SIZE_BPP16})\n\r")

    #     # 曝光相关只读参数
    #     reg_rd_val = self.read_reg(self.CAM_EXP_MULT_REG)
    #     print(f"Exp Mult factor = {reg_rd_val}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_EXP_DIV_REG)
    #     print(f"Exp Div factor = {reg_rd_val}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_EXP_MIN_REG)
    #     print(f"Exp2 Min = {reg_rd_val}\n\r")
    #     reg_rd_val = self.read_reg(self.CAM_EXP_MAX_REG)
    #     print(f"Exp2 Max = {reg_rd_val}\n\r")

    #     # ---------- 2. 停止采集，准备配置 ----------
    #     reg_wr_val = self.ACQ_STOP
    #     self.write_reg(self.CAM_IMG_ACQUISITION_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_IMG_ACQUISITION_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[1]: Write CAM_IMG_ACQUISITION_REG(STOP) failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 1
    #     print(f"Stop Image Acquisition OK, ACQ_STOP(0x{reg_wr_val:x})\n\r")

    #     # ---------- ROI 配置 ----------
    #     roi_img_h_pos = 0
    #     self.write_reg(self.CAM_SUBARRAY_H_POS_REG, roi_img_h_pos)
    #     reg_rd_val = self.read_reg(self.CAM_SUBARRAY_H_POS_REG)
    #     if reg_rd_val != roi_img_h_pos:
    #         print("ERR ROI H_POS\n\r")
    #         return 10

    #     roi_img_width = 4096
    #     self.write_reg(self.CAM_SUBARRAY_H_SIZE_REG, roi_img_width)
    #     reg_rd_val = self.read_reg(self.CAM_SUBARRAY_H_SIZE_REG)
    #     if reg_rd_val != roi_img_width:
    #         print("ERR ROI H_SIZE\n\r")
    #         return 11

    #     roi_img_v_pos = 0
    #     self.write_reg(self.CAM_SUBARRAY_V_POS_REG, roi_img_v_pos)
    #     reg_rd_val = self.read_reg(self.CAM_SUBARRAY_V_POS_REG)
    #     if reg_rd_val != roi_img_v_pos:
    #         print("ERR ROI V_POS\n\r")
    #         return 12

    #     roi_img_height = 2304
    #     self.write_reg(self.CAM_SUBARRAY_V_SIZE_REG, roi_img_height)
    #     reg_rd_val = self.read_reg(self.CAM_SUBARRAY_V_SIZE_REG)
    #     if reg_rd_val != roi_img_height:
    #         print("ERR ROI V_SIZE\n\r")
    #         return 13

    #     # 提交 ROI 参数，等待相机处理完成
    #     reg_wr_val = self.APPLY_IMG_FORMAT_APPLY
    #     self.write_reg(self.CAM_APPLY_IMG_FORMAT_REG, reg_wr_val)
    #     while True:
    #         reg_rd_val = self.read_reg(self.CAM_APPLY_IMG_FORMAT_REG)
    #         if reg_rd_val != self.APPLY_IMG_FORMAT_APPLY:
    #             break

    #     if reg_rd_val == self.APPLY_IMG_FORMAT_ERR:
    #         print("ERR: ROI apply error, Image Format Error(16)\n\r")
    #         return 14
    #     elif reg_rd_val == self.APPLY_IMG_FORMAT_DONE:
    #         print("ROI apply done, success\n\r")

    #     # ---------- 3. 配置相机工作模式：外触发 ----------
    #     reg_wr_val = self.OP_MODE_EXT_TRIGGER
    #     self.write_reg(self.CAM_OPERATION_MODE_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_OPERATION_MODE_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[2]: Write CAM_OPERATION_MODE_REG failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 2
    #     print(f"Operation Mode = External Trigger (0x{reg_wr_val:x}) OK\n\r")

    #     # ---------- 4. 外触发类型：边沿触发 ----------
    #     reg_wr_val = self.EXT_TRIG_EDGE
    #     self.write_reg(self.CAM_EXT_TRIGGER_MODE_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_EXT_TRIGGER_MODE_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[3]: Write CAM_EXT_TRIGGER_MODE_REG failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 3
    #     print(f"Ext Trigger Mode = Edge Trigger (0x{reg_wr_val:x}) OK\n\r")

    #     # ---------- 5. 触发源：BNC ----------
    #     reg_wr_val = self.TRIG_SRC_BNC
    #     self.write_reg(self.CAM_TRIGGER_SOURCE_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_TRIGGER_SOURCE_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[4]: Write CAM_TRIGGER_SOURCE_REG failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 4
    #     print(f"Trigger Source = BNC Connector (0x{reg_wr_val:x}) OK\n\r")

    #     # ---------- 6. Global Reset 曝光模式使能 ----------
    #     reg_wr_val = self.GLOBAL_RESET_ON
    #     self.write_reg(self.CAM_GLOBAL_RESET_MODE_REG, reg_wr_val)
    #     time.sleep(100e-6)   # usleep(100)
    #     reg_rd_val = self.read_reg(self.CAM_GLOBAL_RESET_MODE_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[5]: Write CAM_GLOBAL_RESET_MODE_REG failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         # return 5    # 原 C 代码此处被注释，保持不返回
    #     else:
    #         print(f"Global Reset Mode = ON (0x{reg_wr_val:x}) OK\n\r")

    #     print(f"Global Reset Mode = ON (0x{reg_wr_val:x}) OK\n\r")

    #     # ---------- 7. 设置曝光 Exp2 ----------
    #     reg_wr_val = self.CAM_EXP2_VALUE
    #     self.write_reg(self.CAM_EXP2_SET_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_EXP2_SET_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[6]: Write CAM_EXP2_SET_REG failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 6
    #     print(f"Exp2 Exposure Set = 0x{reg_wr_val:x}, Exp2={reg_wr_val} OK\n\r")

    #     # ---------- 8. 启动图像采集 ----------
    #     reg_wr_val = self.ACQ_START
    #     self.write_reg(self.CAM_IMG_ACQUISITION_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_IMG_ACQUISITION_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"ERR[7]: Write CAM_IMG_ACQUISITION_REG(START) failed! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #         return 7
    #     print(f"Start Image Acquisition, ACQ_START(0x{reg_wr_val:x}) OK\n\r")
    #     print("===== Hamamatsu Camera Init SUCCESS =====\n\r")

    #     return ret

    # def cam_hamamatsu_stop_acq(self):
    #     """停止相机图像采集，写入停止寄存器并回读校验"""
    #     reg_wr_val = self.ACQ_STOP
    #     self.write_reg(self.CAM_IMG_ACQUISITION_REG, reg_wr_val)
    #     reg_rd_val = self.read_reg(self.CAM_IMG_ACQUISITION_REG)
    #     if reg_rd_val != reg_wr_val:
    #         print(f"CamStopAcq ERR: CAM_IMG_ACQUISITION_REG write fail! "
    #             f"wr:0x{reg_wr_val:x} rd:0x{reg_rd_val:x}\n\r")
    #     else:
    #         print(f"CamStopAcq OK: Image Acquisition Stopped(0x{reg_wr_val:x})\n\r")