"""
FPL1026 频谱仪 Python 驱动
支持：基本测量、谐波失真测量、曲线/结果/截图上传
控制接口：以太网（PyVISA）
"""
import pyvisa
import os
import time
import numpy as np
import matplotlib.pyplot as plt
import matplotlib
matplotlib.rcParams['font.sans-serif'] = ['SimHei', 'Microsoft YaHei']
matplotlib.rcParams['axes.unicode_minus'] = False

class FPL1026(object):
    """FPL1026 频谱仪驱动类"""

    def __init__(self, address='TCPIP::192.168.1.100::hislip0::INSTR'):
        """
        初始化连接
        :param address: VISA 资源地址，默认 HiSLIP 协议
        """
        self.rm = pyvisa.ResourceManager()
        self.inst = self.rm.open_resource(
            address,
            access_mode=pyvisa.constants.AccessModes.no_lock,
            timeout=120000
        )
        self.query = self.inst.query
        self.write = self.inst.write
        self.query_binary_values = self.inst.query_binary_values

    def close(self):
        """关闭 VISA 资源，释放句柄"""
        if hasattr(self, 'inst') and self.inst:
            self.inst.close()
            self.inst = None

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass

    # ==================== 基础通用 ====================

    def Reset(self):
        """复位仪器到已知状态"""
        self.write('*RST')

    def GetID(self):
        """读取设备标识"""
        return self.query('*IDN?').strip()

    def SyncOpc(self):
        """阻塞等待前序操作完成（*OPC? 同步）"""
        return self.query('*OPC?').strip()

    def CheckError(self):
        """查询并返回错误队列，无错误返回 None"""
        err = self.query('SYST:ERR?').strip()
        if err and not err.startswith(('0,', '+0,')):
            return err
        return None

    def ClearStatus(self):
        """清除状态"""
        self.write('*CLS')

    # ==================== 基本测量 ====================

    def SetCenterFreq(self, centerFreq, unit='Hz'):
        """设置中心频率"""
        self.write(':FREQ:CENT:STEP:AUTO ON')
        self.write(':FREQ:OFFS 0 Hz')
        self.write(f':FREQ:CENT {centerFreq} {unit}')

    def SetStartAndStopFreq(self, startFreq, stopFreq, unit='Hz'):
        """设置起止频率"""
        self.write(':FREQ:OFFS 0 Hz')
        self.write(f':FREQ:STAR {startFreq} {unit}')
        self.write(f':FREQ:STOP {stopFreq} {unit}')

    def SetSpan(self, span, unit='Hz'):
        """设置 Span"""
        self.write(':FREQ:OFFS 0 Hz')
        self.write(f':FREQ:SPAN {span} {unit}')

    def SetRBWAndVBW(self, rbw, vbw, unit='Hz'):
        """设置 RBW 和 VBW（关闭自动）"""
        self.write(':BAND:AUTO OFF')
        self.write(f':BAND {rbw} {unit}')
        self.write(':BAND:VID:AUTO OFF')
        self.write(f':BAND:VID {vbw} {unit}')

    def SetPowerUnit(self, unit='DBM'):
        """设置功率单位：DBM | DBUV | DBV | W | V"""
        self.write(f':UNIT:POW {unit}')

    def SetRefLevel(self, ref, unit='dBm'):
        """设置参考电平"""
        self.write(':DISP:WIND:TRAC:Y:RLEV:OFFS 0')
        self.write(f':DISP:WIND:TRAC:Y:RLEV {ref} {unit}')

    def AutoAdjustLevel(self):
        """
        自动调整参考电平（执行一次电平测量，设置理想参考电平和衰减）[citation:17]
        """
        self.write(':SENS:ADJ:LEV')
        self.SyncOpc()

    def SetPoints(self, points):
        """设置扫描点数"""
        self.write(f':SWE:POIN {points}')

    def SetAtten(self, atten):
        """设置输入衰减"""
        self.write(f':INP:ATT {atten}')

    def SetDispState(self, state='ON'):
        """设置显示开关"""
        self.write(f':DISP:STAT {state}')

    def ContSweep(self, state):
        """设置连续扫描：ON | OFF"""
        self.write(f':INIT:CONT {state}')

    def RunOnceSweep(self):
        """执行一次扫描并阻塞等待完成"""
        self.write('INIT:CONT OFF')
        self.write('INIT')
        self.SyncOpc()

    # ==================== Marker 与 Peak ====================

    def DelAllMarker(self):
        """删除所有 Marker"""
        self.write(':CALC:MARK:AOFF')

    def GetOneMarker(self):
        """读取一个 Marker 的幅度（先执行一次扫描）"""
        self.RunOnceSweep()
        self.write(':CALC:MARK1:MAX')
        return self.query(':CALC:MARK1:Y?').strip()

    def GetMarkerList(self, num):
        """
        读取 Peak 列表（最多返回 num 个真实 Peak，不足则用 None 占位）
        :param num: 期望 Peak 数量
        :return: ["freq,level", ...] 长度固定为 num，不足处为 None
        """
        self.write('INIT:CONT OFF')
        self.write('CALC:MARK:TRAC 1')
        self.write('CALC:MARK:FUNC:FPE:SORT Y')
        self.write(f'CALC:MARK:FUNC:FPE {num}')
        self.write('INIT')
        self.SyncOpc()

        actual_count = int(self.query('CALC:MARK:FUNC:FPE:COUN?').strip())
        peak_list = []

        if actual_count > 0:
            levels = self.query('CALC:MARK:FUNC:FPE:Y?').strip().split(',')
            freqs = self.query('CALC:MARK:FUNC:FPE:X?').strip().split(',')
            count = min(actual_count, num)
            for i in range(count):
                peak_list.append(f"{freqs[i]},{levels[i]}")

        # 不足 num 时用 None 填充，保持接口长度一致
        while len(peak_list) < num:
            peak_list.append(None)

        return peak_list

    # ==================== 曲线数据上传 ====================

    def SetDataFormat(self, fmt='REAL,32'):
        """
        设置数据输出格式
        :param fmt: 'REAL,32'（二进制，推荐）或 'ASCII'
        """
        self.write(f':FORM {fmt}')

    def ReadTrace(self, trace_num=1):
        """
        读取完整轨迹 Y 数据（幅度）
        :param trace_num: 轨迹号 1~6
        :return: list[float]
        """
        self.SetDataFormat('REAL,32')
        raw = self.query_binary_values(
            f':TRAC{trace_num}:DATA? TRACE{trace_num}',
            datatype='f',
            is_big_endian=False,
            container=list
        )
        return raw

    def ReadTraceX(self, trace_num=1):
        """
        读取轨迹 X 数据（频率/时间轴）
        :param trace_num: 轨迹号 1~6
        :return: list[float]
        """
        self.SetDataFormat('ASCII')  # X 数据量小，ASCII 即可
        raw = self.query(f':TRAC{trace_num}:X? TRACE{trace_num}')
        return [float(v) for v in raw.strip().split(',')]

    def ReadTraceSegment(self, trace_num, offset, count):
        """
        读取轨迹的部分数据（更快）[citation:7][citation:13]
        :param trace_num: 轨迹号
        :param offset: 起始扫描点
        :param count: 读取点数
        :return: list[float]
        """
        self.SetDataFormat('REAL,32')
        raw = self.query_binary_values(
            f':TRAC{trace_num}:DATA:MEM? TRACE{trace_num},{offset},{count}',
            datatype='f',
            is_big_endian=False,
            container=list
        )
        return raw

    # ==================== 谐波失真测量 ====================

    def HarmonicDistortion(self, n_harmonics=3, auto_config=True):
        """
        执行谐波失真测量，返回总谐波失真和各次谐波信息
        :param n_harmonics: 谐波次数（需测量的谐波数）
        :param auto_config: 是否自动确定理想配置（带宽等）
        :return: dict {
            "thd": list[float],         # HARM:DIST? TOT 的原始多值，通常 [THD%, ...]
            "thd_ratio": float,         # 第一个值，THD 百分比或 dB
            "harmonics": list[float],   # HARM:LIST? 基波绝对功率 + 各次谐波相对 dB
            "raw": dict                 # 原始字符串，便于调试
        }
        """
        self.write('INIT:CONT OFF')
        self.write('CALC:MARK:FUNC:HARM ON')
        self.write(f'CALC:MARK:FUNC:HARM:NHAR {n_harmonics}')

        if auto_config:
            self.write('CALC:MARK:FUNC:HARM:PRES')  # 自动确定理想配置

        # 执行测量并同步
        self.write('INIT')
        self.SyncOpc()

        result = {}

        # 总谐波失真：返回逗号分隔的多值
        thd_raw = self.query('CALC:MARK:FUNC:HARM:DIST? TOT').strip()
        thd_values = []
        if thd_raw:
            try:
                thd_values = [float(v) for v in thd_raw.split(',') if v.strip()]
            except ValueError:
                thd_values = []
        result['thd'] = thd_values
        result['thd_ratio'] = thd_values[0] if thd_values else None

        # 各次谐波列表：第一个为基波绝对功率，后续为相对 dB 值
        harm_raw = self.query('CALC:MARK:FUNC:HARM:LIST?').strip()
        harm_values = []
        if harm_raw:
            try:
                harm_values = [float(v) for v in harm_raw.split(',') if v.strip()]
            except ValueError:
                harm_values = []
        result['harmonics'] = harm_values

        # 保留原始字符串便于调试/日志
        result['raw'] = {
            'dist': thd_raw,
            'list': harm_raw,
        }

        return result

    def GetHarmonicDistortion(self):
        """仅查询总谐波失真（需先执行 HarmonicDistortion 配置并完成扫描）"""
        return float(self.query('CALC:MARK:FUNC:HARM:DIST? TOT').strip())

    def find_spurious_peaks(self, n_peaks=10, threshold_dbm=None):
        """
        在频谱上找杂散峰（峰值搜索）
        :param threshold_dbm: 只返回超过此阈值的峰，None 则返回前 n_peaks 个
        :return: [(freq_hz, level_dbm), ...]
        """
        self.write('CALC:MARK:TRAC 1')
        self.write('CALC:MARK:FUNC:FPE:SORT Y')
        self.write(f'CALC:MARK:FUNC:FPE {n_peaks}')
        self.RunOnceSweep()  # 或 sa.SyncOpc()，取决于是否已扫描

        count = int(self.query('CALC:MARK:FUNC:FPE:COUN?').strip())
        levels = [float(v) for v in self.query('CALC:MARK:FUNC:FPE:Y?').strip().split(',')]
        freqs = [float(v) for v in self.query('CALC:MARK:FUNC:FPE:X?').strip().split(',')]

        peaks = list(zip(freqs[:count], levels[:count]))
        if threshold_dbm is not None:
            peaks = [(f, l) for f, l in peaks if l > threshold_dbm]
        return peaks

    def get_sfdr(self):
        """
        计算 SFDR（无杂散动态范围）。
        返回: (freq_hz, power_dbm, sfdr_db)，若无效则返回 (None, None, None)
        """
        peaks = self.find_spurious_peaks(5)
        if len(peaks) < 2:
            return None, None, None

        f1, p1 = peaks[0]  # 第一行：主信号频率和功率
        for f, p in peaks[1:5]:
            if abs(f - f1) > 5e6:
                return f1, p1, p1 - p   # 频率、功率、SFDR

        return f1, p1, None   # 频率功率有效，但 SFDR 无效

    # ==================== 截图 ====================

    def Screenshot(self, path, name):
        """
        截图并保存为 PNG
        :param path: 本地保存目录
        :param name: 文件名（不含扩展名）
        """
        self.ClearStatus()
        self.write('INIT:CONT OFF')
        self.write('INIT')
        self.SyncOpc()

        self.write('HCOP:DEV:COL ON')
        self.write('HCOP:DEV:LANG PNG')
        self.write("HCOP:DEST 'MMEM'")

        # 使用带时间戳的临时文件，避免多实例冲突
        inst_path = f'C:\\temp\\hcopy_{int(time.time() * 1000)}.png'
        self.write(f'MMEM:NAME "{inst_path}"')
        self.write('HCOP:IMM')
        self.SyncOpc()

        file_data = self.query_binary_values(
            f'MMEM:DATA? "{inst_path}"',
            datatype='B',
            container=bytes
        )

        if not os.path.exists(path):
            os.makedirs(path)
        local_file = os.path.join(path, f'{name}.png')
        with open(local_file, 'wb') as f:
            f.write(file_data)

        # 清理仪器端临时文件
        self.write(f'MMEM:DEL "{inst_path}"')

  # ==================== 面板显示开关 ====================
    def SetDisplayUpdate(self, state):
        """
        设置远程控制时的显示更新开关
        :param state: 'ON' | 'OFF' (或 1 | 0)
        """
        self.write(f'SYST:DISP:UPD {state}')

