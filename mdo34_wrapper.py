# -*- coding: utf-8 -*-
"""
Tektronix MDO34 示波器控制封装（完整版）
基于 MDO34 Programmer Manual (077-1498-00)
覆盖：时基、垂直、触发、采集、校准、系统等
"""

import time
import numpy as np
import pyvisa
from enum import Enum
from typing import Union, List, Optional, Tuple, Dict


# ==================== 枚举定义 ====================

class AcquisitionMode(Enum):
    SAMPLE = "SAMple"
    PEAK_DETECT = "PEAKdetect"
    HI_RES = "HIRes"
    AVERAGE = "AVERage"
    ENVELOPE = "ENVelope"


class StopAfter(Enum):
    RUN_STOP = "RUNSTop"
    SEQUENCE = "SEQuence"


class Coupling(Enum):
    AC = "AC"
    DC = "DC"
    DC_REJECT = "DCREJECT"


class TriggerSlope(Enum):
    RISE = "RISe"
    FALL = "FALL"
    EITHER = "EITHer"


class TriggerMode(Enum):
    AUTO = "AUTO"
    NORMAL = "NORMal"


class TriggerType(Enum):
    EDGE = "EDGe"
    LOGIC = "LOGIc"
    PULSE = "PULSe"
    BUS = "BUS"
    VIDEO = "VIDeo"


class PulseClass(Enum):
    RUNT = "RUNt"
    WIDTH = "WIDth"
    TRANSITION = "TRANsition"
    TIMEOUT = "TIMEOut"


class TriggerCoupling(Enum):
    AC = "AC"
    DC = "DC"
    HF_REJ = "HFRej"
    LF_REJ = "LFRej"
    NOISE_REJ = "NOISErej"


class HorizontalDelayMode(Enum):
    OFF = "OFF"
    ON = "ON"


class RecordLengthOptions:
    """3 系列支持的记录长度（手册注明）"""
    SUPPORTED = [1000, 10000, 100000, 1000000, 5000000, 10000000]


# ==================== 异常 ====================

class ScopeError(Exception):
    """示波器通信异常"""
    pass


# ==================== 主类 ====================

class MDO34:
    """
    Tektronix MDO34 主控制类
    """

    def __init__(self, resource: str = None, timeout: int = 10000, verbose: bool = False):
        self.rm = pyvisa.ResourceManager()
        self.verbose = verbose

        if resource is None:
            resource = self._find_scope()

        try:
            self.inst = self.rm.open_resource(resource)
        except Exception as e:
            raise ScopeError(f"无法打开 VISA 资源 {resource}: {e}")

        self.inst.timeout = timeout
        self.inst.read_termination = '\n'
        self.inst.write_termination = '\n'
        self.inst.chunk_size = 20 * 1024 * 1024

        self.write("HEADer OFF")
        self.write("VERBose OFF")

        if self.verbose:
            print(f"[MDO34] 已连接: {self.idn()}")

    # ---------------- 底层 ----------------

    def _find_scope(self) -> str:
        for res in self.rm.list_resources():
            try:
                inst = self.rm.open_resource(res)
                inst.timeout = 2000
                idn = inst.query("*IDN?").strip()
                inst.close()
                if "TEKTRONIX" in idn.upper():
                    return res
            except Exception:
                continue
        raise ScopeError("未找到 Tektronix 示波器")

    def write(self, cmd: str) -> None:
        if self.verbose:
            print(f"[WRITE] {cmd}")
        self.inst.write(cmd)

    def query(self, cmd: str) -> str:
        if self.verbose:
            print(f"[QUERY] {cmd}")
        resp = self.inst.query(cmd).strip()
        if self.verbose:
            print(f"[RESP ] {resp}")
        return resp

    def query_float(self, cmd: str) -> float:
        """
        查询并转换为浮点数。
        兼容：
        - 数字：'1.234'
        - 科学计数法：'1.0E-3'、'9.91E+37'
        - 特殊情况：'NaN'、'INF'、'INFINITE' → 返回 float('nan') / float('inf')
        若无法转换，抛出 ScopeError 并附带原始响应。
        """
        resp = self.query(cmd).strip().strip('"').upper()
        if resp in ("NAN", "9.91E+37"):
            return float('nan')
        if resp in ("INF", "INFINITE"):
            return float('inf')
        try:
            return float(resp)
        except ValueError as e:
            raise ScopeError(f"无法将 '{resp}' 转换为浮点数 (命令: {cmd})") from e


    def query_int(self, cmd: str) -> int:
        """查询并转换为整数（先转 float 再取整，兼容 '1.0E+3'）"""
        resp = self.query(cmd).strip().strip('"').upper()
        try:
            return int(float(resp))
        except ValueError as e:
            raise ScopeError(f"无法将 '{resp}' 转换为整数 (命令: {cmd})") from e

    def query_bool(self, cmd: str) -> bool:
        """
        查询并转换为布尔值。
        兼容以下返回格式：
        - 数字：'0'、'1'、'0.0'、'1.0'
        - 布尔字符串：'ON'/'OFF'、'YES'/'NO'
        - 状态枚举：'RUN'/'STOP'、'RUNSTOP'/'SEQUENCE'
        - 其他非空字符串：视为 True
        """
        resp = self.query(cmd).strip().strip('"').upper()

        # 空字符串 → False
        if not resp:
            return False

        # 纯数字
        try:
            return float(resp) != 0
        except ValueError:
            pass

        # 字符串枚举
        TRUE_STRINGS = {"ON", "YES", "TRUE", "RUN", "RUNSTOP", "ARMED", "READY"}
        FALSE_STRINGS = {"OFF", "NO", "FALSE", "STOP", "STOPPED"}

        if resp in TRUE_STRINGS:
            return True
        if resp in FALSE_STRINGS:
            return False

        # 其他非空字符串默认视为 True（保底不崩）
        return True

    def close(self) -> None:
        try:
            self.inst.close()
        except Exception:
            pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    # ---------------- 基本信息 ----------------

    def idn(self) -> str:
        return self.query("*IDN?")

    def reset(self) -> None:
        """恢复出厂默认设置 (*RST)"""
        self.write("*RST")

    def factory_reset(self) -> None:
        """恢复工厂设置 (FACtory)"""
        self.write("FACtory")

    def clear_status(self) -> None:
        self.write("*CLS")

    def wait_opc(self) -> None:
        """等待操作完成"""
        self.query("*OPC?")

    def wait_wai(self) -> None:
        """等待所有挂起操作完成 (*WAI)"""
        self.write("*WAI")

    def get_options(self) -> List[str]:
        return self.query("*OPT?").split(',')

    def get_error(self) -> Tuple[int, str]:
        """读取事件队列错误"""
        resp = self.query("EVMsg?")
        parts = resp.split(',', 1)
        if len(parts) == 2:
            return int(parts[0].strip()), parts[1].strip().strip('"')
        return 0, ""

    def get_all_events(self) -> str:
        """返回所有事件"""
        return self.query("ALLEv?")

    def get_esr(self) -> int:
        """标准事件状态寄存器"""
        return self.query_int("*ESR?")

    # ---------------- 采集控制 ----------------

    def run(self) -> None:
        self.write("ACQuire:STATE RUN")

    def stop(self) -> None:
        self.write("ACQuire:STATE STOP")

    def single(self) -> None:
        self.write("ACQuire:STOPAfter SEQuence")
        self.write("ACQuire:STATE RUN")

    def is_acquiring(self) -> bool:
        return self.query_bool("ACQuire:STATE?")

    def set_acquisition_mode(self, mode: AcquisitionMode) -> None:
        self.write(f"ACQuire:MODe {mode.value}")

    def get_acquisition_mode(self) -> str:
        return self.query("ACQuire:MODe?")

    def set_average_count(self, count: int) -> None:
        if not (2 <= count <= 512):
            raise ValueError("平均次数必须在 2-512 之间")
        self.write(f"ACQuire:NUMAVg {count}")

    def get_average_count(self) -> int:
        return self.query_int("ACQuire:NUMAVg?")

    def set_envelope_count(self, count: Union[int, str]) -> None:
        """设置包络次数（1-2000 或 INFInite）"""
        self.write(f"ACQuire:NUMEnv {count}")

    def set_stop_after(self, mode: StopAfter) -> None:
        self.write(f"ACQuire:STOPAfter {mode.value}")

    def get_stop_after(self) -> str:
        return self.query("ACQuire:STOPAfter?")

    def set_fast_acquisition(self, enable: bool) -> None:
        """快速采集（需 3-SA3）"""
        self.write(f"ACQuire:FASTAcq:STATE {'ON' if enable else 'OFF'}")

    def set_magnivu(self, enable: bool) -> None:
        """MagniVu（需 3-MSO）"""
        self.write(f"ACQuire:MAGnivu {'ON' if enable else 'OFF'}")

    def get_max_sample_rate(self) -> float:
        return self.query_float("ACQuire:MAXSamplerate?")

    def wait_acquisition_done(self, poll_interval: float = 0.05,
                          timeout: float = 30.0,
                          method: str = "opc") -> None:
        """
        等待单次采集完成。

        :param method: 
            - "opc"  : 使用 *OPC? 阻塞等待（推荐，最可靠）
            - "state": 轮询 TRIGger:STATE?，等待离开 TRIGGER 状态
            - "acq"  : 轮询 ACQuire:NUMACq?，等待采集计数增加
        :param timeout: 秒
        """
        if method == "opc":
            # 手册 Table 3-3 明确列出：单次采集会触发 OPC
            old_timeout = self.inst.timeout
            try:
                self.inst.timeout = int(timeout * 1000)
                self.query("*OPC?")   # 阻塞直到所有挂起操作完成
            finally:
                self.inst.timeout = old_timeout
            return

        if method == "state":
            t0 = time.time()
            seen_trigger = False
            while time.time() - t0 < timeout:
                state = self.query("TRIGger:STATE?").strip().upper()
                
                # 1. 正常运行中看到了触发
                if state.startswith("TRIG"):
                    seen_trigger = True
                
                # 2. 已经触发过，且现在离开了 TRIG 状态（说明采集结束）
                elif seen_trigger and not state.startswith("TRIG"):
                    time.sleep(0.05)
                    return
                
                # 3. 兼容各种常见的停止/保存终态（SAVE, STOP, RDY等视具体仪器而定）
                elif state.startswith("SAVE") or state.startswith("STOP"):
                    time.sleep(0.05)
                    return
                
                # 4. 【关键补充】如果刚进循环时示波器就已经停止了（采完了），避免死等
                # （前提是你确认执行到这里时单次采集已经发出了）
                # 可以通过检查 acquisition 是否已经停止，或者增加对初始状态的兜底
                
                time.sleep(poll_interval)
            
            raise ScopeError(f"等待采集完成超时（state 轮询，最后状态: {state}）")
        if method == "acq":
            # 记录当前采集计数，等它增加
            try:
                before = self.query_int("ACQuire:NUMACq?")
            except Exception:
                before = -1
            t0 = time.time()
            while time.time() - t0 < timeout:
                try:
                    now = self.query_int("ACQuire:NUMACq?")
                    if now > before:
                        time.sleep(0.05)
                        return
                except Exception:
                    pass
                time.sleep(poll_interval)
            raise ScopeError("等待采集完成超时（acq 计数未增加）")

        raise ValueError(f"未知 method: {method}")

    def get_number_of_acquisitions(self) -> int:
        return self.query_int("ACQuire:NUMACq?")

    # ---------------- 水平（时基）----------------

    @property
    def horizontal(self) -> 'Horizontal':
        return Horizontal(self)

    # ---------------- 垂直（通道）----------------

    def channel(self, ch: int) -> 'Channel':
        if not 1 <= ch <= 4:
            raise ValueError("通道号必须为 1-4")
        return Channel(self, ch)

    # ---------------- 触发 ----------------

    @property
    def trigger(self) -> 'Trigger':
        return Trigger(self)

    # ---------------- 测量 ----------------

    @property
    def measure(self) -> 'Measure':
        return Measure(self)

    # ---------------- 光标 ----------------

    @property
    def cursor(self) -> 'Cursor':
        return Cursor(self)

    # ---------------- 数学 ----------------

    @property
    def math(self) -> 'MathWaveform':
        return MathWaveform(self)

    # ---------------- 校准 ----------------

    @property
    def calibration(self) -> 'Calibration':
        return Calibration(self)

    # ---------------- 系统 ----------------

    @property
    def system(self) -> 'SystemControl':
        return SystemControl(self)

    # ---------------- 波形传输 ----------------

    def get_waveform(self, source: str = "CH1", start: int = 1,
                     stop: Optional[int] = None,
                     encoding: str = "BINARY", width: int = 1
                     ) -> Tuple[np.ndarray, np.ndarray, dict]:
        """
        读取指定源波形的数据

        :return: (times, values, preamble_info)
        """
        self.write(f"DATa:SOUrce {source}")
        if stop is None:
            stop = self.horizontal.get_record_length()
        self.write(f"DATa:STARt {start}")
        self.write(f"DATa:STOP {stop}")
        self.write(f"DATa:WIDth {width}")

        if encoding.upper().startswith("BIN"):
            self.write("DATa:ENCdg RIBinary")
        else:
            self.write("DATa:ENCdg ASCII")

        preamble = self.get_waveform_preamble()
        raw = self.query_curve(encoding)

        ymult = preamble['y_mult']
        yoff = preamble['y_off']
        yzero = preamble['y_zero']
        xincr = preamble['x_incr']
        xzero = preamble['x_zero']
        pt_off = preamble['pt_off']
        npts = len(raw)

        if xzero is not None and xincr is not None:
            times = xzero + xincr * (np.arange(1, npts + 1) - pt_off)
        else:
            times = np.arange(npts, dtype=float)

        if ymult is not None:
            values = (raw - yoff) * ymult + yzero
        else:
            values = raw

        return times, values, preamble
    @staticmethod
    def _extract_binary_block(raw: bytes) -> bytes:
        """
        从 VISA 返回的原始数据中剥离 IEEE488.2 二进制块头。

        支持两种格式：
            - #<N><N个数字><数据>   （定长块）
            - #0<数据><结束符>      （不定长块）
        """
        if not raw or raw[0:1] != b'#':
            return raw  # 不是块数据，原样返回

        if raw[1:2] == b'0':
            # 不定长块：#0<data>\n
            return raw[2:].rstrip(b'\n\r')

        # 定长块：#<N><N位长度><data>
        n_digits = int(raw[1:2])
        length = int(raw[2:2 + n_digits])
        start = 2 + n_digits
        return raw[start:start + length]
    
    def query_curve(self, encoding: str = "BINARY") -> np.ndarray:
        if encoding.upper().startswith("BIN"):
            return self.inst.query_binary_values(
                "CURVe?", datatype='b', is_big_endian=True, container=np.ndarray
            )
        else:
            resp = self.query("CURVe?")
            if ':' in resp:
                resp = resp.split(' ', 1)[-1]
            return np.array([float(x) for x in resp.split(',')])

    def get_waveform_preamble(self) -> dict:
        resp = self.query("WFMOutpre?")
        info = {}

        def _get(key: str, conv=float):
            for token in resp.split(';'):
                token = token.strip().lstrip(':')
                if token.upper().startswith(key.upper() + ' '):
                    val = token.split(' ', 1)[1].strip().strip('"')
                    try:
                        return conv(val)
                    except Exception:
                        return val
            return None

        info['byt_nr'] = _get("WFMOUTPRE:BYT_NR", int)
        info['bit_nr'] = _get("WFMOUTPRE:BIT_NR", int)
        info['encoding'] = _get("WFMOUTPRE:ENCDG", str)
        info['bn_fmt'] = _get("WFMOUTPRE:BN_FMT", str)
        info['byt_or'] = _get("WFMOUTPRE:BYT_OR", str)
        info['wfid'] = _get("WFMOUTPRE:WFID", str)
        info['nr_pt'] = _get("WFMOUTPRE:NR_PT", int)
        info['pt_fmt'] = _get("WFMOUTPRE:PT_FMT", str)
        info['x_unit'] = _get("WFMOUTPRE:XUNIT", str)
        info['x_incr'] = _get("WFMOUTPRE:XINCR", float)
        info['x_zero'] = _get("WFMOUTPRE:XZERO", float)
        info['pt_off'] = _get("WFMOUTPRE:PT_OFF", int)
        info['y_unit'] = _get("WFMOUTPRE:YUNIT", str)
        info['y_mult'] = _get("WFMOUTPRE:YMULT", float)
        info['y_off'] = _get("WFMOUTPRE:YOFF", float)
        info['y_zero'] = _get("WFMOUTPRE:YZERO", float)
        return info

    # ---------------- 截图 ----------------

    def save_screenshot(self, fmt: str = "PNG", inksaver: bool = False) -> bytes:
        """
        读取屏幕截图数据到 PC（返回二进制字节）。

        与 get_waveform() 逻辑一致：把数据"拉"到本地，由调用方决定落盘位置。

        :param fmt: 图像格式，'PNG' / 'BMP' / 'TIFf'
        :param inksaver: True = 白底省墨模式
        :return: bytes，图像二进制内容
        """
        # 1. 配置输出格式与调色板
        self.write(f"SAVe:IMAGe:FILEFormat {fmt}")
        self.write(f"SAVe:IMAGe:INKSaver {'ON' if inksaver else 'OFF'}")

        # 2. 让示波器通过当前接口输出图像（走 HARDCOPY 块数据）
        self.write("HARDCopy:INKSaver OFF")          # 与上面 INKSaver 保持一致，避免歧义
        self.write("HARDCopy:LAYout LANdscape")
        self.write("HARDCopy START")

        # 3. 读取 IEEE488.2 二进制块数据
        raw = self.inst.read_raw()
        return self._extract_binary_block(raw)

    # ---------------- 状态 ----------------

    def busy(self) -> bool:
        return self.query_bool("BUSY?")

    def trigger_state(self) -> str:
        """返回归一化后的触发状态：ARMED/AUTO/READY/TRIGGER/SAVE"""
        resp = self.query("TRIGger:STATE?").strip().upper()
        # 归一化缩写
        if resp.startswith("TRIG"):
            return "TRIGGER"
        if resp.startswith("REA"):
            return "READY"
        if resp.startswith("ARM"):
            return "ARMED"
        if resp.startswith("SAVE"):
            return "SAVE"
        if resp.startswith("AUTO"):
            return "AUTO"
        return resp


# ==================== 水平类 ====================

class Horizontal:
    """水平（时基）控制"""

    def __init__(self, scope: MDO34):
        self.scope = scope

    # ---- 时基 ----

    @property
    def scale(self) -> float:
        """水平时基（秒/格）"""
        return self.scope.query_float("HORizontal:SCAle?")

    @scale.setter
    def scale(self, value: float):
        self.scope.write(f"HORizontal:SCAle {value}")

    # ---- 记录长度（采样深度）----

    @property
    def record_length(self) -> int:
        """记录长度（采样深度）"""
        return self.scope.query_int("HORizontal:RECOrdlength?")

    @record_length.setter
    def record_length(self, value: int):
        """
        设置记录长度。
        3 系列支持：1000、10000、100000、1M、5M、10M。
        若传入非支持值，示波器会自动强制到最近支持值。
        """
        self.scope.write(f"HORizontal:RECOrdlength {value}")

    def set_record_length(self, value: int) -> None:
        self.record_length = value

    def get_record_length(self) -> int:
        return self.record_length

    # ---- 采样率（只读）----

    @property
    def sample_rate(self) -> float:
        """当前采样率（Sa/s）"""
        return self.scope.query_float("HORizontal:SAMPLERate?")

    # ---- 水平位置（Delay Mode 关闭时生效）----

    @property
    def position(self) -> float:
        """水平位置（%）"""
        return self.scope.query_float("HORizontal:POSition?")

    @position.setter
    def position(self, value: float):
        self.scope.write(f"HORizontal:POSition {value}")

    # ---- 延迟模式 ----

    @property
    def delay_mode(self) -> str:
        """延迟模式：OFF 或 ON"""
        return self.scope.query("HORizontal:DELay:MODe?")

    @delay_mode.setter
    def delay_mode(self, value: Union[HorizontalDelayMode, str]):
        v = value.value if isinstance(value, HorizontalDelayMode) else value
        self.scope.write(f"HORizontal:DELay:MODe {v}")

    @property
    def delay_time(self) -> float:
        """延迟时间（秒），Delay Mode ON 时生效"""
        return self.scope.query_float("HORizontal:DELay:TIMe?")

    @delay_time.setter
    def delay_time(self, value: float):
        self.scope.write(f"HORizontal:DELay:TIMe {value}")

    # ---- 数字通道专用（需 3-MSO）----

    def get_digital_record_length_main(self) -> int:
        return self.scope.query_int("HORizontal:DIGital:RECOrdlength:MAIn?")

    def get_digital_record_length_magnivu(self) -> int:
        return self.scope.query_int("HORizontal:DIGital:RECOrdlength:MAGnivu?")

    def get_digital_sample_rate_main(self) -> float:
        return self.scope.query_float("HORizontal:DIGital:SAMPLERate:MAIn?")

    def get_digital_sample_rate_magnivu(self) -> float:
        return self.scope.query_float("HORizontal:DIGital:SAMPLERate:MAGnivu?")

    def __repr__(self):
        return (f"<Horizontal: scale={self.scale:.3e} s/div, "
                f"record_length={self.record_length}, "
                f"sample_rate={self.sample_rate:.3e} Sa/s, "
                f"delay_mode={self.delay_mode}>")


# ==================== 通道类 ====================

class Channel:
    """示波器通道控制（1-4）"""

    def __init__(self, scope: MDO34, ch: int):
        self.scope = scope
        self.ch = ch
        self._prefix = f"CH{ch}"

    def _w(self, cmd: str):
        self.scope.write(f"{self._prefix}:{cmd}")

    def _q(self, cmd: str) -> str:
        return self.scope.query(f"{self._prefix}:{cmd}")

    def _qf(self, cmd: str) -> float:
        return self.scope.query_float(f"{self._prefix}:{cmd}")

    def _qi(self, cmd: str) -> int:
        return self.scope.query_int(f"{self._prefix}:{cmd}")

    def _qb(self, cmd: str) -> bool:
        return self.scope.query_bool(f"{self._prefix}:{cmd}")

    # ---- 显示开关 ----

    @property
    def on(self) -> bool:
        """通道是否开启"""
        return self.scope.query_bool(f"SELect:CH{self.ch}?")

    @on.setter
    def on(self, state: bool):
        self.scope.write(f"SELect:CH{self.ch} {'ON' if state else 'OFF'}")

    # ---- 垂直刻度（电压幅度）----

    @property
    def scale(self) -> float:
        """垂直刻度（V/div）"""
        return self._qf("SCAle?")

    @scale.setter
    def scale(self, value: float):
        self._w(f"SCAle {value}")

    # ---- 垂直偏移 ----

    @property
    def offset(self) -> float:
        """垂直偏移（V）"""
        return self._qf("OFFSet?")

    @offset.setter
    def offset(self, value: float):
        self._w(f"OFFSet {value}")

    # ---- 垂直位置 ----

    @property
    def position(self) -> float:
        """垂直位置（div，范围 -8 到 +8）"""
        return self._qf("POSition?")

    @position.setter
    def position(self, value: float):
        if not -8 <= value <= 8:
            raise ValueError("垂直位置必须在 -8 到 +8 之间")
        self._w(f"POSition {value}")

    # ---- 耦合方式 ----

    @property
    def coupling(self) -> str:
        """耦合方式：AC / DC / DCREJECT"""
        return self._q("COUPLing?")

    @coupling.setter
    def coupling(self, value: Union[Coupling, str]):
        v = value.value if isinstance(value, Coupling) else value
        self._w(f"COUPLing {v}")

    # ---- 带宽 ----

    @property
    def bandwidth(self) -> float:
        """带宽限制（Hz），返回 float，若为全带宽返回 inf"""
        v = self._q("BANdwidth?")
        if v.upper().startswith("FULL"):
            return float('inf')
        return float(v)

    @bandwidth.setter
    def bandwidth(self, value: Union[float, str]):
        """
        设置带宽限制。
        - 传 'FULL' 或 float('inf') 表示全带宽
        - 传具体频率（如 20e6）表示限制
        """
        if isinstance(value, str) and value.upper().startswith("FULL"):
            self._w("BANdwidth FULl")
        elif isinstance(value, float) and value == float('inf'):
            self._w("BANdwidth FULl")
        else:
            self._w(f"BANdwidth {value}")

    # ---- 输入阻抗（终端）----

    @property
    def termination(self) -> str:
        """输入阻抗：'FIFty' (50Ω) 或 'MEG' (1MΩ)"""
        v = self._q("TERmination?")
        # 可能是 50.0 或 1.0E+6
        try:
            val = float(v)
            return "FIFty" if abs(val - 50) < 1 else "MEG"
        except ValueError:
            return v.upper()

    @termination.setter
    def termination(self, value: Union[str, float]):
        """
        设置输入阻抗。
        - 'FIFty' / '50' / 50 → 50Ω
        - 'MEG' / 1e6 / 1000000 → 1MΩ
        """
        if isinstance(value, str):
            v = value.strip()
            if v.upper() in ("FIFTY", "50"):
                self._w("TERmination FIFty")
            elif v.upper() in ("MEG", "1M", "1MEG"):
                self._w("TERmination MEG")
            else:
                self._w(f"TERmination {v}")
        else:
            if abs(value - 50) < 1:
                self._w("TERmination FIFty")
            elif abs(value - 1e6) < 1:
                self._w("TERmination MEG")
            else:
                self._w(f"TERmination {value}")

    # ---- 探头衰减比 ----

    @property
    def probe_gain(self) -> float:
        """探头增益（衰减比的倒数，如 10x 探头增益为 0.1）"""
        return self._qf("PRObe:GAIN?")

    @probe_gain.setter
    def probe_gain(self, value: float):
        self._w(f"PRObe:GAIN {value}")

    def set_attenuation(self, attenuation: float) -> None:
        """
        通过衰减比设置探头增益。
        例：10x 探头 → attenuation=10 → 增益 0.1
        """
        if attenuation <= 0:
            raise ValueError("衰减比必须 > 0")
        self._w(f"PRObe:GAIN {1.0 / attenuation}")

    def get_attenuation(self) -> float:
        """获取探头衰减比"""
        return 1.0 / self.probe_gain

    # ---- 探头其他信息 ----

    def probe_type(self) -> str:
        return self._q("PRObe:ID:TYPe?").strip('"')

    def probe_serial(self) -> str:
        return self._q("PRObe:ID:SERnumber?").strip('"')

    def probe_resistance(self) -> float:
        return self._qf("PRObe:RESistance?")

    def probe_units(self) -> str:
        return self._q("PRObe:UNIts?").strip('"')

    def probe_model(self) -> str:
        return self._q("PRObe:MODel?").strip('"')

    def probe_model_set(self, model: str) -> None:
        """设置探头型号（影响可用衰减比）"""
        self._w(f'PRObe:MODel "{model}"')

    def probe_prop_delay(self) -> float:
        """探头传播延迟（秒）"""
        return self._qf("PRObe:PROPDELay?")

    def probe_prop_delay_set(self, delay: float) -> None:
        self._w(f"PRObe:PROPDELay {delay}")

    def probe_calibratable(self) -> bool:
        return self._qb("PRObe:CALibrate:CALIBRATABLe?")

    def probe_calibrate_state(self) -> str:
        return self._q("PRObe:CALibrate:STATE?")

    def probe_calibrate(self, mode: str = "EXECute") -> None:
        """校准探头（EXECute 或 INITialize）"""
        self._w(f"PRObe:CALibrate {mode}")

    def probe_autozero(self) -> None:
        self._w("PRObe:AUTOZero EXECute")

    # ---- 反相 ----

    @property
    def invert(self) -> bool:
        return self._qb("INVert?")

    @invert.setter
    def invert(self, state: bool):
        self._w(f"INVert {'ON' if state else 'OFF'}")

    # ---- 标签 ----

    @property
    def label(self) -> str:
        return self._q('LABel?').strip('"')

    @label.setter
    def label(self, text: str):
        self._w(f'LABel "{text}"')

    # ---- 垂直单位 ----

    @property
    def yunits(self) -> str:
        """垂直单位（V/A/W 等）"""
        return self._q("YUNits?").strip('"')

    @yunits.setter
    def yunits(self, value: str):
        self._w(f'YUNits "{value}"')

    # ---- 去偏斜 ----

    @property
    def deskeq(self) -> float:
        """通道去偏斜（秒）"""
        return self._qf("DESKew?")

    @deskeq.setter
    def deskeq(self, value: float):
        self._w(f"DESKew {value}")

    # ---- 电流-电压转换（AMPSVIAVOLTs）----

    @property
    def amps_via_volts(self) -> bool:
        """电流-电压转换是否开启"""
        return self._qb("AMPSVIAVOLTs:ENAble?")

    @amps_via_volts.setter
    def amps_via_volts(self, state: bool):
        self._w(f"AMPSVIAVOLTs:ENAble {'ON' if state else 'OFF'}")

    @property
    def amps_via_volts_factor(self) -> float:
        return self._qf("AMPSVIAVOLTs:FACtor?")

    @amps_via_volts_factor.setter
    def amps_via_volts_factor(self, factor: float):
        self._w(f"AMPSVIAVOLTs:FACtor {factor}")

    def __repr__(self):
        return (f"<Channel CH{self.ch}: on={self.on}, "
                f"scale={self.scale} V/div, offset={self.offset} V, "
                f"pos={self.position} div, coupling={self.coupling}, "
                f"bw={self.bandwidth}, term={self.termination}, "
                f"probe_gain={self.probe_gain}>")


# ==================== 触发类 ====================

class Trigger:
    """触发控制（A 和 B）"""

    def __init__(self, scope: MDO34):
        self.scope = scope

    # ---- A 触发类型 ----

    def set_type(self, ttype: Union[TriggerType, str]):
        v = ttype.value if isinstance(ttype, TriggerType) else ttype
        self.scope.write(f"TRIGger:A:TYPe {v}")

    def get_type(self) -> str:
        return self.scope.query("TRIGger:A:TYPe?")

    # ---- A 触发模式 ----

    def set_mode(self, mode: Union[TriggerMode, str]):
        """AUTO 或 NORMal"""
        v = mode.value if isinstance(mode, TriggerMode) else mode
        self.scope.write(f"TRIGger:A:MODe {v}")

    def get_mode(self) -> str:
        return self.scope.query("TRIGger:A:MODe?")

    # ---- 边沿触发 ----

    def set_edge(self, source: str = "CH1",
                 slope: Union[TriggerSlope, str] = TriggerSlope.RISE,
                 coupling: Union[TriggerCoupling, str] = TriggerCoupling.DC,
                 level: Optional[float] = None):
        """
        设置边沿触发

        :param source: 'CH1'-'CH4'、'AUX'、'LINE'
        :param slope: RISe / FALL / EITHer
        :param coupling: AC / DC / HFRej / LFRej / NOISErej
        :param level: 触发电平（V），None 则使用 50%
        """
        self.set_type(TriggerType.EDGE)
        s = slope.value if isinstance(slope, TriggerSlope) else slope
        c = coupling.value if isinstance(coupling, TriggerCoupling) else coupling
        self.scope.write(f"TRIGger:A:EDGE:SOUrce {source}")
        self.scope.write(f"TRIGger:A:EDGE:SLOpe {s}")
        self.scope.write(f"TRIGger:A:EDGE:COUPling {c}")
        if level is None:
            self.scope.write("TRIGger:A SETLevel")
        else:
            self.set_level(source, level)

    # ---- 触发电平 ----

    def set_level(self, source: str, level: float) -> None:
        src = source.upper()
        if src.startswith("CH"):
            self.scope.write(f"TRIGger:A:LEVel:{src} {level}")
        elif src in ("AUX", "EXT"):
            self.scope.write(f"TRIGger:A:LEVel:AUXin {level}")
        elif src.startswith("D"):
            self.scope.write(f"TRIGger:A:LEVel:{src} {level}")
        else:
            raise ValueError(f"不支持的触发源: {source}")

    def get_level(self, source: str = "CH1") -> float:
        src = source.upper()
        if src.startswith("CH"):
            return self.scope.query_float(f"TRIGger:A:LEVel:{src}?")
        elif src in ("AUX", "EXT"):
            return self.scope.query_float("TRIGger:A:LEVel:AUXin?")
        raise ValueError(f"不支持的触发源: {source}")

    def set_50_percent(self) -> None:
        """将 A 触发自动设为 50%"""
        self.scope.write("TRIGger:A SETLevel")

    # ---- 触发释抑 ----

    def set_holdoff(self, time_s: float) -> None:
        """设置触发释抑（秒），范围 20ns ~ 8s"""
        self.scope.write(f"TRIGger:A:HOLDoff:TIMe {time_s}")

    def get_holdoff(self) -> float:
        return self.scope.query_float("TRIGger:A:HOLDoff:TIMe?")

    # ---- 强制触发 ----

    def force(self) -> None:
        self.scope.write("TRIGger FORCe")

    # ---- 脉宽触发 ----

    def set_pulse_width(self, source: str = "CH1",
                        polarity: str = "POSitive",
                        when: str = "LESSthan",
                        width: float = 1e-6,
                        level: Optional[float] = None):
        """
        设置脉宽触发

        :param polarity: POSitive / NEGative
        :param when: LESSthan / MOREthan / EQual / UNEQual / WIThin / OUTside
        :param width: 脉宽（秒）
        """
        self.set_type(TriggerType.PULSE)
        self.scope.write(f"TRIGger:A:PULse:CLAss WIDth")
        self.scope.write(f"TRIGger:A:PULSEWidth:SOUrce {source}")
        self.scope.write(f"TRIGger:A:PULSEWidth:POLarity {polarity}")
        self.scope.write(f"TRIGger:A:PULSEWidth:WHEn {when}")
        self.scope.write(f"TRIGger:A:PULSEWidth:WIDth {width}")
        if level is not None:
            self.set_level(source, level)

    # ---- 欠幅脉冲触发 ----

    def set_runt(self, source: str = "CH1",
                 polarity: str = "POSitive",
                 when: str = "OCCURS",
                 width: float = 1e-6):
        self.set_type(TriggerType.PULSE)
        self.scope.write("TRIGger:A:PULse:CLAss RUNt")
        self.scope.write(f"TRIGger:A:RUNT:SOUrce {source}")
        self.scope.write(f"TRIGger:A:RUNT:POLarity {polarity}")
        self.scope.write(f"TRIGger:A:RUNT:WHEn {when}")
        self.scope.write(f"TRIGger:A:RUNT:WIDth {width}")

    # ---- 转换速率（上升/下降时间）触发 ----

    def set_transition(self, source: str = "CH1",
                       polarity: str = "POSitive",
                       when: str = "SLOWer",
                       delta_time: float = 1e-6):
        self.set_type(TriggerType.PULSE)
        self.scope.write("TRIGger:A:PULse:CLAss TRANsition")
        self.scope.write(f"TRIGger:A:TRANsition:SOUrce {source}")
        self.scope.write(f"TRIGger:A:TRANsition:POLarity {polarity}")
        self.scope.write(f"TRIGger:A:TRANsition:WHEn {when}")
        self.scope.write(f"TRIGger:A:TRANsition:DELTatime {delta_time}")

    # ---- 超时触发 ----

    def set_timeout(self, source: str = "CH1",
                    polarity: str = "STAYSHigh",
                    timeout: float = 1e-6):
        self.set_type(TriggerType.PULSE)
        self.scope.write("TRIGger:A:PULse:CLAss TIMEOut")
        self.scope.write(f"TRIGger:A:TIMEOut:SOUrce {source}")
        self.scope.write(f"TRIGger:A:TIMEOut:POLarity {polarity}")
        self.scope.write(f"TRIGger:A:TIMEOut:TIMe {timeout}")

    # ---- 视频触发 ----

    def set_video(self, source: str = "CH1",
                  standard: str = "NTSC",
                  polarity: str = "POSitive"):
        self.set_type(TriggerType.VIDEO)
        self.scope.write(f"TRIGger:A:VIDeo:STANdard {standard}")
        self.scope.write(f"TRIGger:A:VIDeo:POLarity {polarity}")
        self.scope.write(f"TRIGger:A:VIDeo:SOUrce {source}")

    # ---- 逻辑触发 ----

    def set_logic(self, function: str = "AND",
                  clock_source: str = "NONE",
                  clock_edge: str = "RISe",
                  pattern_when: str = "TRUe"):
        """
        设置逻辑触发
        :param function: AND / OR / NAND / NOR
        :param clock_source: 'CH1'-'CH4'、'D0'-'D15'、'NONE'（无时钟=模式触发）
        :param clock_edge: RISe / FALL
        :param pattern_when: TRUe / FALSe / LESSthan / MOREthan / EQual / UNEQual
        """
        self.set_type(TriggerType.LOGIC)
        self.scope.write("TRIGger:A:LOGIc:CLAss LOGIC")
        self.scope.write(f"TRIGger:A:LOGIc:FUNCtion {function}")
        self.scope.write(f"TRIGger:A:LOGIc:INPut:CLOCk:SOUrce {clock_source}")
        self.scope.write(f"TRIGger:A:LOGIc:INPut:CLOCk:EDGE {clock_edge}")
        if clock_source.upper() == "NONE":
            self.scope.write(f"TRIGger:A:LOGIc:PATtern:WHEn {pattern_when}")

    def set_logic_input(self, source: str, state: str) -> None:
        """
        设置逻辑输入状态
        :param source: 'CH1'-'CH4'、'D0'-'D15'、'MATH'、'REF1'-'REF4'
        :param state: HIGH / LOW / X (don't care)
        """
        src = source.upper()
        if src.startswith("CH") or src.startswith("D") or src.startswith("MATH") or src.startswith("REF"):
            self.scope.write(f"TRIGger:A:LOGIc:INPut:{src} {state}")
        else:
            raise ValueError(f"不支持的逻辑输入源: {source}")

    # ---- 总线触发 ----

    def set_bus(self, bus_source: str = "B1", bus_type: Optional[str] = None):
        """
        设置总线触发
        :param bus_source: 'B1'、'B2'
        :param bus_type: 若指定，同时设置总线类型（如 'I2C'、'SPI'、'CAN' 等）
        """
        self.set_type(TriggerType.BUS)
        self.scope.write(f"TRIGger:A:BUS:SOUrce {bus_source}")
        if bus_type is not None:
            self.scope.write(f"TRIGger:A:BUS {bus_type}")

    # ---- B 触发（序列触发）----

    def set_b_trigger(self, enable: bool = True) -> None:
        self.scope.write(f"TRIGger:B:STATE {'ON' if enable else 'OFF'}")

    def set_b_edge(self, source: str = "CH1",
                   slope: Union[TriggerSlope, str] = TriggerSlope.RISE,
                   level: Optional[float] = None):
        """设置 B 触发边沿"""
        s = slope.value if isinstance(slope, TriggerSlope) else slope
        self.scope.write("TRIGger:B:TYPe EDGE")
        self.scope.write(f"TRIGger:B:EDGE:SOUrce {source}")
        self.scope.write(f"TRIGger:B:EDGE:SLOpe {s}")
        if level is not None:
            self.scope.write(f"TRIGger:B:LEVel {level}")

    def set_b_by_events(self, count: int) -> None:
        """A 后经过 N 次事件再 B 触发"""
        self.scope.write("TRIGger:B:BY EVENTS")
        self.scope.write(f"TRIGger:B:EVENTS:COUNt {count}")

    def set_b_by_time(self, time_s: float) -> None:
        """A 后经过指定时间再 B 触发"""
        self.scope.write("TRIGger:B:BY TIMe")
        self.scope.write(f"TRIGger:B:TIMe {time_s}")


# ==================== 测量类 ====================

class MeasurementType(Enum):
    AMPLITUDE = "AMPLitude"
    AREA = "AREa"
    BURST = "BURst"
    CYCLE_AREA = "CARea"
    CYCLE_MEAN = "CMEan"
    CYCLE_RMS = "CRMs"
    DELAY = "DELay"
    FALL = "FALL"
    FREQUENCY = "FREQuency"
    HIGH = "HIGH"
    LOW = "LOW"
    MAXIMUM = "MAXimum"
    MEAN = "MEAN"
    MINIMUM = "MINImum"
    NEG_DUTY = "NDUty"
    NEG_OVERSHOOT = "NOVershoot"
    NEG_WIDTH = "NWIdth"
    PERIOD = "PERIod"
    PHASE = "PHASE"
    PK2PK = "PK2Pk"
    POS_OVERSHOOT = "POVershoot"
    POS_WIDTH = "PWIdth"
    RISE = "RISe"
    RMS = "RMS"
    STDDEV = "STDdev"


class Measure:
    """自动测量"""

    def __init__(self, scope: MDO34):
        self.scope = scope

    def configure(self, slot: int, mtype: Union[MeasurementType, str],
                  source1: str, source2: Optional[str] = None,
                  enable: bool = True):
        if not 1 <= slot <= 8:
            raise ValueError("测量槽位必须为 1-8")
        v = mtype.value if isinstance(mtype, MeasurementType) else mtype
        self.scope.write(f"MEASUrement:MEAS{slot}:SOUrce1 {source1}")
        if source2 is not None:
            self.scope.write(f"MEASUrement:MEAS{slot}:SOUrce2 {source2}")
        self.scope.write(f"MEASUrement:MEAS{slot}:TYPe {v}")
        self.scope.write(f"MEASUrement:MEAS{slot}:STATE {'ON' if enable else 'OFF'}")

    def read(self, slot: int) -> float:
        return self.scope.query_float(f"MEASUrement:MEAS{slot}:VALue?")

    def read_units(self, slot: int) -> str:
        return self.scope.query(f"MEASUrement:MEAS{slot}:UNIts?").strip('"')

    def read_statistics(self, slot: int) -> dict:
        return {
            'count': self.scope.query_int(f"MEASUrement:MEAS{slot}:COUNt?"),
            'mean': self.scope.query_float(f"MEASUrement:MEAS{slot}:MEAN?"),
            'max': self.scope.query_float(f"MEASUrement:MEAS{slot}:MAXimum?"),
            'min': self.scope.query_float(f"MEASUrement:MEAS{slot}:MINImum?"),
            'stddev': self.scope.query_float(f"MEASUrement:MEAS{slot}:STDdev?"),
        }

    def immediate(self, mtype: Union[MeasurementType, str],
                  source1: str, source2: Optional[str] = None) -> float:
        v = mtype.value if isinstance(mtype, MeasurementType) else mtype
        self.scope.write(f"MEASUrement:IMMed:SOUrce1 {source1}")
        if source2 is not None:
            self.scope.write(f"MEASUrement:IMMed:SOUrce2 {source2}")
        self.scope.write(f"MEASUrement:IMMed:TYPe {v}")
        return self.scope.query_float("MEASUrement:IMMed:VALue?")

    def set_gating(self, mode: str):
        """OFF / SCREen / CURSor"""
        self.scope.write(f"MEASUrement:GATing {mode}")

    def clear_statistics(self):
        self.scope.write("MEASUrement:STATIstics RESET")

    def set_statistics_mode(self, mode: str):
        """OFF / ALL"""
        self.scope.write(f"MEASUrement:STATIstics:MODe {mode}")


# ==================== 光标类 ====================

class CursorFunction(Enum):
    OFF = "OFF"
    SCREEN = "SCREEN"
    WAVEFORM = "WAVEform"


class CursorMode(Enum):
    TRACK = "TRACk"
    INDEPENDENT = "INDependent"


class Cursor:
    def __init__(self, scope: MDO34):
        self.scope = scope

    def set_function(self, func: Union[CursorFunction, str]):
        v = func.value if isinstance(func, CursorFunction) else func
        self.scope.write(f"CURSor:FUNCtion {v}")

    def set_mode(self, mode: Union[CursorMode, str]):
        v = mode.value if isinstance(mode, CursorMode) else mode
        self.scope.write(f"CURSor:MODe {v}")

    def set_source(self, source: str):
        self.scope.write(f"CURSor:SOUrce {source}")

    def set_vbar_position(self, cursor: int, position: float):
        self.scope.write(f"CURSor:VBArs:POSITION{cursor} {position}")

    def get_vbar_position(self, cursor: int) -> float:
        return self.scope.query_float(f"CURSor:VBArs:POSITION{cursor}?")

    def get_vbar_delta(self) -> float:
        return self.scope.query_float("CURSor:VBArs:DELTa?")

    def set_hbar_position(self, cursor: int, position: float):
        self.scope.write(f"CURSor:HBArs:POSITION{cursor} {position}")

    def get_hbar_delta(self) -> float:
        return self.scope.query_float("CURSor:HBArs:DELTa?")

    def get_ddt(self) -> float:
        return self.scope.query_float("CURSor:DDT?")


# ==================== 数学类 ====================

class MathWaveform:
    def __init__(self, scope: MDO34):
        self.scope = scope

    def set_dual(self, expression: str):
        self.scope.write("MATH:TYPE DUAL")
        self.scope.write(f'MATH:DEFINE "{expression}"')

    def set_fft(self, source: str = "CH1", window: str = "HANning"):
        self.scope.write("MATH:TYPE FFT")
        self.scope.write(f"MATH:SPECTRAL:WINDOW {window}")
        self.scope.write(f'MATH:DEFINE "FFT({source})"')

    def set_advanced(self, expression: str):
        self.scope.write("MATH:TYPE ADVanced")
        self.scope.write(f'MATH:DEFINE "{expression}"')

    def set_spectrum(self, expression: str):
        self.scope.write("MATH:TYPE SPECTRUM")
        self.scope.write(f'MATH:DEFINE "{expression}"')

    def on(self, state: bool = True):
        self.scope.write(f"SELECT:MATH {'ON' if state else 'OFF'}")

    def set_scale(self, scale: float):
        self.scope.write(f"MATH:VERTICAL:SCALE {scale}")

    def set_position(self, position: float):
        self.scope.write(f"MATH:VERTICAL:POSITION {position}")

    def set_horizontal_scale(self, scale: float):
        self.scope.write(f"MATH:HORIZONTAL:SCALE {scale}")

    def set_horizontal_position(self, position: float):
        self.scope.write(f"MATH:HORIZONTAL:POSITION {position}")

    def define_var(self, index: int, value: float):
        if index not in (1, 2):
            raise ValueError("变量索引必须为 1 或 2")
        self.scope.write(f"MATHVAR:VAR{index} {value}")


# ==================== 校准类 ====================

class Calibration:
    """校准与诊断"""

    def __init__(self, scope: MDO34):
        self.scope = scope

    def self_cal(self) -> int:
        """执行自校准 (*CAL?)，返回状态（0=成功）"""
        return self.scope.query_int("*CAL?")

    def start_spc(self) -> None:
        """启动内部信号路径校准（SPC）"""
        self.scope.write("CALibrate:INTERNal:STARt")

    def get_spc_status(self) -> str:
        """返回 SPC 状态：INIT/PASS/FAIL/RUNNING"""
        return self.scope.query("CALibrate:INTERNal:STATus?")

    def get_spc_results(self) -> str:
        return self.scope.query("CALibrate:RESults:SPC?")

    def get_factory_status(self) -> str:
        return self.scope.query("CALibrate:FACtory:STATus?")

    def get_factory_status_scope(self) -> str:
        return self.scope.query("CALibrate:FACtory:STATus:SCOPE?")

    def get_factory_status_rf(self) -> str:
        """RF 部分工厂校准状态（需 RF 选件）"""
        return self.scope.query("CALibrate:FACtory:STATus:RF?")

    def get_factory_status_afg(self) -> str:
        """AFG 部分工厂校准状态（需 3-AFG）"""
        return self.scope.query("CALibrate:FACtory:STATus:AFG?")

    def get_all_results(self) -> str:
        return self.scope.query("CALibrate:RESults?")


# ==================== 系统控制类 ====================

class SystemControl:
    """系统级控制"""

    def __init__(self, scope: MDO34):
        self.scope = scope

    def autoset(self) -> None:
        self.scope.write("AUTOSet EXECute")
        self.scope.wait_opc()

    def set_date(self, date_str: str) -> None:
        """设置日期 'yyyy-mm-dd'"""
        self.scope.write(f'DATE "{date_str}"')

    def get_date(self) -> str:
        return self.scope.query("DATE?").strip('"')

    def set_time(self, time_str: str) -> None:
        """设置时间 'hh:mm:ss'"""
        self.scope.write(f'TIMe "{time_str}"')

    def get_time(self) -> str:
        return self.scope.query("TIMe?").strip('"')

    def set_language(self, lang: str) -> None:
        """设置显示语言（ENGLish/FRENch/...）"""
        self.scope.write(f"LANGuage {lang}")

    def get_language(self) -> str:
        return self.scope.query("LANGuage?")

    def lock_all(self) -> None:
        """锁定前面板、鼠标、触摸屏"""
        self.scope.write("LOCk:ALL")

    def lock_none(self) -> None:
        """解锁"""
        self.scope.write("LOCk:NONe")

    def lock_front_panel(self, locked: bool) -> None:
        self.scope.write(f"LOCk:FPanel {'LOCKed' if locked else 'UNLOCKed'}")

    def lock_mouse(self, locked: bool) -> None:
        self.scope.write(f"LOCk:MOUse {'LOCKed' if locked else 'UNLOCKed'}")

    def lock_touchscreen(self, locked: bool) -> None:
        self.scope.write(f"LOCk:TOUCHscreen {'LOCKed' if locked else 'UNLOCKed'}")

    def press_button(self, button: str) -> None:
        """模拟按键（如 'AUTOSET'、'RUNSTOP'）"""
        self.scope.write(f"FPAnel:PRESS {button}")

    def turn_knob(self, knob: str, amount: int) -> None:
        """模拟旋钮（如 'TRIGLevel', 10）"""
        self.scope.write(f"FPAnel:TURN {knob},{amount}")

    def get_uptime(self) -> float:
        """返回示波器累计开机时长（小时）"""
        return self.scope.query_float("TOTaluptime?")

    def reboot(self) -> None:
        self.scope.write("REBOOT")

    def get_usbtmc_info(self) -> str:
        return self.scope.query("USBTMC?")


# ==================== 使用示例 ====================

if __name__ == "__main__":
    with MDO34(verbose=False) as scope:
        print("仪器:", scope.idn())

        # ====== 1. 时基设置 ======
        scope.horizontal.scale = 1e-3         # 1 ms/div
        scope.horizontal.record_length = 10000
        scope.horizontal.delay_mode = HorizontalDelayMode.OFF
        scope.horizontal.position = 50        # 50%
        print(f"采样率: {scope.horizontal.sample_rate:.3e} Sa/s")

        # ====== 2. 通道设置 ======
        ch1 = scope.channel(1)
        ch1.on = True
        ch1.scale = 1.0                       # 1 V/div
        ch1.offset = 0.0                      # 0 V offset
        ch1.position = 0.0                    # 中心
        ch1.coupling = Coupling.DC            # DC 耦合
        ch1.termination = 1e6                 # 1 MΩ
        ch1.bandwidth = 20e6                  # 20 MHz 带宽限制
        ch1.set_attenuation(10)               # 10x 探头
        ch1.label = "VIN"
        print(ch1)

        # ====== 3. 触发设置 ======
        scope.trigger.set_mode(TriggerMode.NORMAL)
        scope.trigger.set_edge(
            source="CH1",
            slope=TriggerSlope.RISE,
            coupling=TriggerCoupling.DC,
            level=0.5
        )
        scope.trigger.set_holdoff(100e-9)

        # ====== 4. 采集 ======
        scope.set_acquisition_mode(AcquisitionMode.AVERAGE)
        scope.set_average_count(16)
        scope.single()
        scope.wait_acquisition_done()

        # ====== 5. 读波形 ======
        t, v, pre = scope.get_waveform("CH1", width=1)
        print(f"点数={len(t)}, Vpp={v.max()-v.min():.3f} V")

        # ====== 6. 立即测量 ======
        freq = scope.measure.immediate(MeasurementType.FREQUENCY, "CH1")
        print(f"频率: {freq:.3f} Hz")

        # ====== 7. 校准 ======
        print("SPC 状态:", scope.calibration.get_spc_status())

        # ====== 8. 系统控制 ======
        print("累计开机:", scope.system.get_uptime(), "小时")

        scope.stop()