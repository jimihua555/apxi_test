# coding:utf-8
import pyvisa
import binascii
import time


class Init(object):
    def __init__(self, address="GPIB0::15::INSTR"):
        # 当前 PyVISA 1.16.2 不支持 '@ni'，使用 IVI 后端
        self.rm = pyvisa.ResourceManager('@ivi')

        self.inst = self.rm.open_resource(address, timeout=5000)
        self.inst.read_termination = '\n'
        self.inst.write_termination = '\n'

        # 防止上一次测试把表留在 TARM AUTO 连续输出状态
        self.inst.write("TARM HOLD")

        self.query = self.inst.query
        self.write = self.inst.write
        self.read_bytes = self.inst.read_bytes
        self.read_stb = self.inst.read_stb
        self.read = self.inst.read

    def close(self):
        self.inst.close()
        self.rm.close()

    def reset(self):
        self.write("RESET")
        time.sleep(1.0)

    def writeCmd(self, cmd):
        self.write(cmd)

    def setDispState(self, st='OFF'):
        """
        设置屏幕显示状态
        :param st: 状态 {ON: 显示 | OFF: 关闭}
        """
        self.write(f"DISP {st}")

    def setAutoCal(self, st='ALL'):
        """
        设置自动校准
        :param st: 校准内容 {ALL | DCV | AC | OHMS}
        """
        self.write(f"ACAL {st}")

    def setMath(self, oper):
        """
        设置实时数学操作
        """
        self.write(f"MATH {oper}")

    def setAZeroState(self, st='OFF'):
        """
        设置自动校零状态
        :param st: 状态 {ON | OFF | ONCE}
        """
        self.write(f"AZERO {st}")

    def setMode(self, mode='DCV'):
        """
        设置模式
        :param mode: {DCV | DCI | ACV | ACI | OHM | OHMF}
        """
        self.write(f"FUNC {mode}")

    def setRange(self, rang):
        """
        设置幅度范围
        """
        self.write(f"RANGE {rang}")

    def setAper(self, aper):
        """
        设置 A/D 转换器积分时间
        """
        self.write(f"APER {aper}")

    def setNplc(self, nplc):
        """
        设置积分周期
        """
        self.write(f"NPLC {nplc}")

    def getCurrentDisp(self):
        """
        读取当前万用表显示值
        """
        readValue = str(self.read_bytes(18))[2:18]
        return float(readValue)

    def contRead(self, mode, nplc, count, volRange):
        """
        设置参数并连续读取

        :param mode: PRESET 模式，例如 DIG
        :param nplc: 积分周期
        :param count: 读取数量
        :param volRange: 电压范围
        """
        cmd = f'PRESET {mode};'
        cmd += 'MFORMAT DINT;'
        cmd += 'OFORMAT ASCII;'
        cmd += 'MEM FIFO;'
        cmd += f'RANGE {volRange};'
        cmd += f'NPLC {nplc};'
        cmd += 'AZERO ON;'
        cmd += 'TRIG AUTO;'
        cmd += f'NRDGS {count},AUTO;'
        cmd += 'END ON;'
        cmd += 'TARM HOLD'

        self.write(cmd)

        readValue = None

        try:
            # 启动采集
            self.write('TARM SGL,1')

            # 等待采集完成，状态寄存器 bit7 为 1
            start = time.monotonic()
            while (self.read_stb() & 128) != 128:
                if time.monotonic() - start > 60:
                    raise TimeoutError("3458A 采集超时")
                time.sleep(0.1)

            # 从内存读取结果，不能额外加 '\n'
            self.write('RMEM 1,' + str(count))
            readValue = self.read()

        finally:
            # 关键：结束必须停在 HOLD，不能留在 TARM AUTO
            self.write("DISP ON;TARM HOLD")

        return readValue