"""
fspn_wrapper.py
R&S FSPN Phase Noise Analyzer Python Driver Wrapper

模式说明：
- *RST 后仪器自动进入相噪测量模式（默认态）
- 基带噪声测量需显式执行 CONF:PNO:MEAS BAS + INP:SEL ABB

依赖：pyvisa
"""

import pyvisa
import time
import os
from enum import Enum


# =====================================================================
#  模式枚举
# =====================================================================

class FSPNMode(Enum):
    """测量模式枚举"""
    PHASE_NOISE = "phase_noise"        # 相噪测量（默认态）
    BASEBAND_NOISE = "baseband_noise"  # 基带噪声测量


# =====================================================================
#  基类：FSPNDriver
# =====================================================================

class FSPNDriver:
    """R&S FSPN 相噪仪驱动基类"""

    def __init__(self,
                 resource_name: str = "TCPIP0::192.168.1.19::INSTR",
                 timeout: int = 60000,
                 verbose: bool = False):
        """
        :param resource_name: VISA 资源地址
        :param timeout: 通信超时（毫秒）
        :param verbose: 是否打印错误信息
        """
        self.verbose = verbose
        self.rm = pyvisa.ResourceManager()
        self.inst = self.rm.open_resource(
            resource_name,
            pyvisa.constants.AccessModes.no_lock,
            timeout=timeout
        )
        self.inst.write_termination = "\n"
        #self.inst.read_termination = "\n"
        self._write = self.inst.write
        self._query = self.inst.query
        self.query_binary_values = self.inst.query_binary_values

    # ---------------------------------------------------------------
    #  上下文管理
    # ---------------------------------------------------------------

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False

    def close(self):
        """关闭连接（保护性关闭）"""
        try:
            if hasattr(self, "inst") and self.inst is not None:
                self.inst.close()
        except Exception:
            pass
        try:
            if hasattr(self, "rm") and self.rm is not None:
                self.rm.close()
        except Exception:
            pass

    def reconnect(self):
        """重建 VISA 会话，不复位仪器，也不重新启动测量。"""
        resource_name = self.inst.resource_name
        timeout = self.inst.timeout
        read_termination = self.inst.read_termination
        write_termination = self.inst.write_termination
        chunk_size = self.inst.chunk_size
        self.inst.close()
        self.inst = self.rm.open_resource(resource_name, timeout=timeout)
        self.inst.read_termination = read_termination
        self.inst.write_termination = write_termination
        self.inst.chunk_size = chunk_size
        # __init__ 将这些入口绑定到了会话，重连后必须一起更新。
        self._write = self.inst.write
        self._query = self.inst.query
        self.query_binary_values = self.inst.query_binary_values

    # ---------------------------------------------------------------
    #  基础工具方法
    # ---------------------------------------------------------------

    def _write(self, cmd: str):
        """写入命令并检查错误"""
        self.inst.write(cmd)
        self._check_error()

    def _query(self, cmd: str) -> str:
        """查询并检查错误"""
        result = self.inst.query(cmd)
        self._check_error()
        return result.strip()

    def _check_error(self):
        """检查系统错误队列（内部使用，读取一次 ESR）"""
        try:
            esr = int(self.inst.query("*ESR?").strip())
        except Exception:
            return
        if (esr & 0x3C) != 0:
            try:
                err = self.inst.query(":SYST:ERR?").strip()
            except Exception:
                return
            if not err.startswith("0,"):
                if self.verbose:
                    print(f"[FSPN ERROR] {err}")
                self.inst.write("*CLS")

    def _wait(self):
        """等待命令执行完成"""
        self.inst.write("*WAI")

    # ---------------------------------------------------------------
    #  通用功能（来自 Init 类，保持驼峰命名）
    # ---------------------------------------------------------------

    def Reset(self):
        """复位仪器（*RST 后进入相噪模式）"""
        self.inst.write("*RST")
        self.inst.write("*CLS")
        time.sleep(0.5)

    def preset(self):
        """Reset 的别名"""
        self.Reset()

    def GetID(self) -> str:
        """读取设备信息"""
        return self._query("*IDN?")

    def SetCenterFreq(self, centerFreq: float, unit: str = "Hz"):
        """设置中心频率"""
        self._write(f":FREQ:CENT {centerFreq}{unit}")

    def SetStartAndStopOffset(self, startFreq: float, stopFreq: float, unit: str = "Hz"):
        """设置起止频率"""
        self._write(f":FREQ:STAR {startFreq}{unit}")
        self._write(f":FREQ:STOP {stopFreq}{unit}")

    def SetContSweepState(self, state: str = "ON"):
        """设置连续扫描"""
        self._write(f":INIT:CONT {state}")

    def GetSNoise(self) -> list:
        """
        读取点噪声信息（十倍频）

        :return: ["freq1,level1", "freq2,level2", ...]
        """
        x = self._query(":CALC:SNO:DEC:X?").split(",")
        y = self._query(":CALC:SNO:DEC:Y?").split(",")
        return [f"{x[i]},{y[i]}" for i in range(len(x))]

    def GetShotScreen(self,path,name):
        """
        获取屏幕截图，以PNG格式截图，存在path目录下
        :param path: 存储路径，指定文件夹
        :param name: 图片名称
        """
        pic_format = 'PNG'
        self._write('*CLS')
        self._write('HCOP:DEV:COL ON')
        self._write('HCOP:DEV:LANG PNG')
        self._write("HCOP:DEST 'MMEM'")
        filePathInst = r'C:\temp\hcopy_dev.png'
        self._write(f'MMEM:NAME "{filePathInst}"')
        self._write('HCOP:IMM')
        
        # 读取二进制数据
        fileData = bytes(self.query_binary_values(f'MMEM:DATA? "{filePathInst}"', datatype='s'))
        
        if not os.path.exists(path):
            os.makedirs(path)
            
        # 修正：使用标准的 write 而不是 _write
        with open(f'{path}/{name}.png', 'wb') as newFile:
            newFile.write(fileData)
            
        self._write(f'MMEM:DEL "{filePathInst}"')

    # ---------------------------------------------------------------
    #  模式切换
    # ---------------------------------------------------------------

    def select_mode(self, mode: FSPNMode):
        """
        切换测量模式

        重要：相噪是默认态，基带需显式进入。
        从基带切回相噪 = 重新 Reset。

        :param mode: FSPNMode.PHASE_NOISE 或 FSPNMode.BASEBAND_NOISE
        """
        # 统一从 Reset 开始，保证状态干净
        self.inst.write("*RST")
        self.inst.write("*CLS")
        time.sleep(0.3)

        if mode == FSPNMode.BASEBAND_NOISE:
            self._write(":CONF:PNO:MEAS BAS")
            self._write(":INP:SEL ABB")
            self._wait()
            time.sleep(0.3)
        # PHASE_NOISE: Reset 后无需额外命令

    # ---------------------------------------------------------------
    #  显示更新 / 扫描控制
    # ---------------------------------------------------------------

    def set_display_update(self, enabled: bool):
        """设置远程显示更新"""
        state = "ON" if enabled else "OFF"
        self._write(f":SYST:DISP:UPD {state}")

    def set_single_sweep(self):
        """单次测量模式"""
        self._write(":INIT:CONT OFF")

    def set_continuous_sweep(self):
        """连续测量模式"""
        self._write(":INIT:CONT ON")

    # ---------------------------------------------------------------
    #  测量控制
    # ---------------------------------------------------------------

    def start_measurement(self, wait: bool = True, sync_method: str = "opc_query"):
        """
        启动单次测量并同步

        :param wait: 是否等待测量完成
        :param sync_method: "opc_query"（推荐）或 "wai"
        """
        self.inst.write(":INIT:IMM")
        if wait:
            if sync_method == "opc_query":
                self.inst.query("*OPC?")
            else:
                self.inst.write("*WAI")

    def abort_measurement(self):
        """中止当前测量"""
        self.inst.write(":ABOR")
        self._wait()

    # ---------------------------------------------------------------
    #  X/Y 轴配置
    # ---------------------------------------------------------------

    def set_x_range(self, start: float, stop: float):
        """设置 X 轴范围（Hz）"""
        self._write(f":SENS:FREQ:STAR {start}")
        self._write(f":SENS:FREQ:STOP {stop}")

    def set_y_autoscale(self, enabled: bool):
        """设置 Y 轴自动刻度"""
        state = "ON" if enabled else "OFF"
        self._write(f":DISP:WIND1:TRAC:Y:SCAL:AUTO {state}")

    def set_y_range(self, ref_level: float, scale: float, unit: str = "dB"):
        """设置 Y 轴参考电平和刻度"""
        self._write(f":DISP:TRAC:Y:RLEV {ref_level}{unit}")
        self._write(f":DISP:TRAC:Y:SCAL {scale}{unit}")

    def set_y_unit(self, unit: str, mode: FSPNMode = FSPNMode.PHASE_NOISE):
        """
        设置 Y 轴单位

        :param unit: 单位字符串
        :param mode: 相噪模式（忽略 unit，仅设 dBc/Hz 相关）
                    基带模式（用 DISP:TRAC:Y:SCAL:UNIT）
        """
        if mode == FSPNMode.BASEBAND_NOISE:
            self._write(f":DISP:WIND1:TRAC:Y:UNIT {unit}")
        else:
            # 相噪模式：单位固定，尝试设置会报错，直接跳过
            # 如果确实需要显式声明，可以用注释或日志记录
            pass

    def set_trace_format(self, trace: int = 1, fmt: str = "LOG"):
        """设置迹线显示格式"""
        self._write(f":DISP:TRAC{trace}:MODE {fmt}")

    # ---------------------------------------------------------------
    #  数据查询
    # ---------------------------------------------------------------

    def query_spot_noise(self, offset_hz: float) -> float:
        """查询指定频偏处的点噪声（dBc/Hz）"""
        self._write(":CALC:SNO:USER:STAT ON")
        self._write(f":CALC:SNO:USER:X {offset_hz}")
        time.sleep(0.1)
        return float(self._query(":CALC:SNO:USER:Y?"))

    def query_spot_noise_decades(self) -> dict:
        """查询十倍频点噪声（dict 格式）"""
        freqs = self._query(":CALC:SNO:DEC:X?")
        levels = self._query(":CALC:SNO:DEC:Y?")
        return {
            "frequencies": [float(x) for x in freqs.split(",") if x.strip()],
            "levels": [float(x) for x in levels.split(",") if x.strip()],
        }

    def query_integrated_noise(self, start_hz: float, stop_hz: float) -> float:
        """查询积分相噪（dBc）"""
        self._write(f":CALC:PN:INT:RANG {start_hz},{stop_hz}")
        time.sleep(0.2)
        return float(self._query(":CALC:PN:INT:IPN?"))
    
    def get_integrated(self,
                        window: int = 1,
                        range_num: int = 1,
                        trace: int = 1) -> dict:
            """
            获取 Integrated Measurements 全部结果（相噪/基带通用）

            :param window: 窗口号
            :param range_num: 积分范围编号（1 起）
            :param trace: 迹线号
            :return: {
                "int_noise": float,   # 积分相噪, dBc
                "pm":        float,   # 残余相位噪声, rad/urad
                "fm":        float,   # 残余 FM, Hz
                "jitter":    float,   # RMS 抖动, s
            }
            """
            prefix = f"FETC{window}:RANG{range_num}:PNO{trace}"
            return {
                "int_noise": float(self._query(f"{prefix}:IPN?")),
                "pm":        float(self._query(f"{prefix}:RPM?")),
                "fm":        float(self._query(f"{prefix}:RFM?")),
                "jitter":    float(self._query(f"{prefix}:RMS?")),
            }
    
    def query_trace_data(self, trace: int = 1) -> list:
        """查询迹线数据"""
        self._write(f":DISP:TRAC{trace}:MODE WRIT")
        time.sleep(0.2)
        raw = self._query(f":TRAC{trace}?")
        return [float(x) for x in raw.split(",") if x.strip()]


    def query_trace_xy(self, trace: int = 1, window: int = 1,
                       chunk_size: int = 1024 * 1024,
                       retry_on_io_error: bool = True):
        """
        查询迹线的 X/Y 数据对（相噪/基带通用）
        
        :param chunk_size: VISA 读取块大小（字节），可按 VISA 后端调整
        :param retry_on_io_error: 传输中断时重建会话并重读一次，不重新扫描
        :return: (x_list, y_list)
        """
        if not isinstance(chunk_size, int) or chunk_size <= 0:
            raise ValueError("chunk_size must be a positive integer")

        command = f":TRAC{window}:DATA? TRACE{trace}"
        previous_chunk_size = self.inst.chunk_size
        try:
            # 长 ASCII 迹线可能跨越默认的 20 KiB 读取块。
            self.inst.chunk_size = chunk_size
            recoverable_errors = {
                pyvisa.constants.StatusCode.error_io,
                pyvisa.constants.StatusCode.error_timeout,
                pyvisa.constants.StatusCode.error_connection_lost,
            }
            for attempt in range(2):
                try:
                    self._write(":FORM:DATA ASC")
                    raw = self._query(command)
                    break
                except pyvisa.errors.VisaIOError as exc:
                    if (attempt != 0 or not retry_on_io_error
                            or exc.error_code not in recoverable_errors):
                        raise
                    if self.verbose:
                        print(f"[FSPN] {command}: {exc}; reconnecting once")
                    # 丢弃可能含残留响应的旧会话，只重读已有测量结果。
                    self.reconnect()
        except pyvisa.errors.VisaIOError as exc:
            raise RuntimeError(
                f"FSPN trace transfer failed: resource={self.inst.resource_name}, "
                f"command={command!r}, chunk_size={chunk_size}, "
                f"timeout={self.inst.timeout} ms; VISA error: {exc}. "
                "Check the connection and instrument error display; reopen the "
                "VISA session before retrying if the response was interrupted."
            ) from exc
        finally:
            self.inst.chunk_size = previous_chunk_size

        values = [float(x) for x in raw.split(",") if x.strip()]
        if not values or len(values) % 2:
            raise ValueError(
                f"FSPN {command!r} returned {len(values)} values; "
                "expected non-empty interleaved X/Y pairs"
            )
        
        # 相噪数据是 x,y,x,y... 交替格式
        x_data = values[0::2]
        y_data = values[1::2]
        return x_data, y_data
# =====================================================================
#  相噪测量封装
# =====================================================================

class PhaseNoiseMeasurement:
    """
    相噪测量封装

    *RST 后仪器默认进入此模式，无需专门切换命令。
    """

    DEFAULT_RBW_RATIOS = [5, 3, 2, 1, 0.5, 1]
    DEFAULT_START = 10          # Hz
    DEFAULT_STOP = 100e6        # 100 MHz
    DEFAULT_XFAC = 10

    def __init__(self, driver: FSPNDriver, reset: bool = False):
        """
        :param driver: FSPNDriver 实例
        :param reset: 是否在构造时 Reset 进入相噪模式
        """
        self.drv = driver
        if reset:
            self.drv.select_mode(FSPNMode.PHASE_NOISE)

    # ---------------------------------------------------------------
    #  初始化（参数全开放）
    # ---------------------------------------------------------------

    def init(self,
             start: float = DEFAULT_START,
             stop: float = DEFAULT_STOP,
             rbw_ratios: list = None,
             xfac: int = DEFAULT_XFAC,
             display_update: bool = True,
             single_sweep: bool = True,
             y_autoscale: bool = True,
             y_unit: str = None):
        """
        相噪测量初始化（含 Reset）

        :param start: 起始频率（Hz）
        :param stop: 停止频率（Hz）
        :param rbw_ratios: RBW 比例列表，默认 [5,3,2,1,0.5,1]
        :param xfac: 交叉相关因子
        :param display_update: 显示更新开关
        :param single_sweep: 单次扫描（True）/ 连续扫描（False）
        :param y_autoscale: Y 轴自动刻度
        :param y_unit: Y 轴单位，None 表示不设置
        """
        if rbw_ratios is None:
            rbw_ratios = self.DEFAULT_RBW_RATIOS

        # 1. Reset → 默认相噪模式
        self.drv.Reset()

        # 2. 通用设置
        self.drv.set_display_update(display_update)
        if single_sweep:
            self.drv.set_single_sweep()
        else:
            self.drv.set_continuous_sweep()

        # 3. 相噪专属配置
        self.drv.set_y_autoscale(y_autoscale)
        if y_unit:
            self.drv.set_y_unit(y_unit, mode=FSPNMode.PHASE_NOISE)
        self.drv.set_x_range(start, stop)
        for r in rbw_ratios:
            self.drv._write(f":SENS:LIST:BWID:RES:RAT {r}")
        self.drv._write(f":SENS:SWE:XFAC {xfac}")
        self.drv._wait()
        return self

    # ---------------------------------------------------------------
    #  单独参数设置（用于微调）
    # ---------------------------------------------------------------

    def set_measurement_range(self, start_offset: float, stop_offset: float):
        """设置相噪测量范围（频偏范围）"""
        self.drv._write(f":SENS:PNO:RANG:STAR {start_offset}Hz")
        self.drv._write(f":SENS:PNO:RANG:STOP {stop_offset}Hz")

    def set_rbw_ratios(self, ratios: list):
        """逐段设置 RBW 比例"""
        for r in ratios:
            self.drv._write(f":SENS:LIST:BWID:RES:RAT {r}")

    def set_cross_correlation_factor(self, factor: int):
        """设置交叉相关因子"""
        self.drv._write(f":SENS:SWE:XFAC {factor}")

    def set_spot_noise_decades(self, enabled: bool = True):
        """开启/关闭十倍频点噪声计算"""
        state = "ON" if enabled else "OFF"
        self.drv._write(f":CALC:SNO:DEC:STAT {state}")


# =====================================================================
#  基带噪声测量封装
# =====================================================================

class BasebandNoiseMeasurement:
    """
    基带噪声测量封装

    需显式切换到 BAS 子模式。
    """

    DEFAULT_RBW_RATIOS = [1]
    DEFAULT_START = 10          # Hz
    DEFAULT_STOP = 10e6         # 10 MHz
    DEFAULT_XFAC = 10

    def __init__(self, driver: FSPNDriver, reset: bool = False):
        """
        :param driver: FSPNDriver 实例
        :param reset: 是否在构造时 Reset 并切到基带模式
        """
        self.drv = driver
        if reset:
            self.drv.select_mode(FSPNMode.BASEBAND_NOISE)

    # ---------------------------------------------------------------
    #  初始化（参数全开放）
    # ---------------------------------------------------------------

    def init(self,
             start: float = DEFAULT_START,
             stop: float = DEFAULT_STOP,
             rbw_ratios: list = None,
             xfac: int = DEFAULT_XFAC,
             display_update: bool = True,
             single_sweep: bool = True,
             y_autoscale: bool = False,
             y_unit: str = None):
        """
        基带噪声测量初始化（含 Reset + 模式切换）

        :param start: 起始频率（Hz）
        :param stop: 停止频率（Hz）
        :param rbw_ratios: RBW 比例列表，默认 [1]
        :param xfac: 交叉相关因子
        :param display_update: 显示更新开关
        :param single_sweep: 单次扫描（True）/ 连续扫描（False）
        :param y_autoscale: Y 轴自动刻度，基带通常关闭
        :param y_unit: Y 轴单位，None 表示不设置
        """
        if rbw_ratios is None:
            rbw_ratios = self.DEFAULT_RBW_RATIOS

        # 1. Reset → 默认相噪模式
        self.drv.Reset()

        # 2. 通用设置
        self.drv.set_display_update(display_update)
        if single_sweep:
            self.drv.set_single_sweep()
        else:
            self.drv.set_continuous_sweep()

        # 3. 切换到基带子模式
        self.drv._write(":CONF:PNO:MEAS BAS")
        self.drv._write(":INP:SEL ABB")

        # 4. 基带专属配置
        self.drv.set_y_autoscale(y_autoscale)
        if y_unit:
            self.drv.set_y_unit(y_unit, mode=FSPNMode.BASEBAND_NOISE)
        self.drv.set_x_range(start, stop)
        for r in rbw_ratios:
            self.drv._write(f":SENS:LIST:BWID:RES:RAT {r}")
        self.drv._write(f":SENS:SWE:XFAC {xfac}")
        self.drv._wait()
        return self

    # ---------------------------------------------------------------
    #  单独参数设置
    # ---------------------------------------------------------------

    def set_frequency_range(self, start: float, stop: float):
        """设置频率范围"""
        self.drv.set_x_range(start, stop)

    def set_rbw_ratios(self, ratios: list):
        """逐段设置 RBW 比例"""
        for r in ratios:
            self.drv._write(f":SENS:LIST:BWID:RES:RAT {r}")

    def set_cross_correlation_factor(self, factor: int):
        """设置交叉相关因子"""
        self.drv._write(f":SENS:SWE:XFAC {factor}")

    def disable_y_autoscale(self):
        """关闭 Y 轴自动刻度"""
        self.drv.set_y_autoscale(False)


# =====================================================================
#  使用示例
# =====================================================================

if __name__ == "__main__":
    with FSPNDriver("TCPIP0::192.168.1.220::inst0::INSTR", verbose=True) as fspn:
        print(fspn.GetID())

        # ---- 相噪测量 ----
        pn = PhaseNoiseMeasurement(fspn, reset=True).init(
            start=10,
            stop=100e6,
            rbw_ratios=[5, 3, 2, 1, 0.5, 1],
            xfac=10,
            display_update=True,
            single_sweep=True,
            y_autoscale=True,
        )
        fspn.start_measurement(wait=True)
        print(fspn.GetSNoise())
        fspn.GetShotScreen("./screenshots", "phase_noise")

        # ---- 切换到基带噪声测量 ----
        bb = BasebandNoiseMeasurement(fspn, reset=True).init(
            start=10,
            stop=10e6,
            rbw_ratios=[1],
            xfac=10,
            display_update=True,
            single_sweep=True,
            y_autoscale=False,
        )
        fspn.start_measurement(wait=True)
        trace = fspn.query_trace_data(1)
        print(f"Baseband trace points: {len(trace)}")
