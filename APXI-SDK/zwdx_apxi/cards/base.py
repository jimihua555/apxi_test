"""板卡公共信息和原始调试接口，业务功能由各板卡文件实现。"""
import warnings

from ..proto import standard_api_pb2 as pb


class BaseCard:
    def trigger_enable(self, channel):
        """预留通道触发使能；寄存器未定义，不访问硬件。DDS/AWG 已在子类实现。"""
        message = f"{self.name}: trigger_enable is reserved; no operation executed"
        warnings.warn(message, RuntimeWarning, stacklevel=2)
        return pb.BatchReply(message=message, warnings=[message])

    def trigger_disable(self, channel):
        """预留通道触发禁止；寄存器未定义，不访问硬件。DDS/AWG 已在子类实现。"""
        message = f"{self.name}: trigger_disable is reserved; no operation executed"
        warnings.warn(message, RuntimeWarning, stacklevel=2)
        return pb.BatchReply(message=message, warnings=[message])

    def __init__(self, client, info):
        """保存子卡信息，不操作硬件
        client：共享 GrpcClient；info：含 card_id、card_type、slot、name 的 DeviceInfo
        """
        self._client = client
        self.card_id = info.card_id
        self.card_type = info.card_type
        self.firmware_version = info.firmware_version if info.HasField("firmware_version") else None
        self.firmware_date = info.firmware_date or None
        self.slot = info.slot  # 面板上的实际槽位号，不减 1。
        self.name = info.name

    def __repr__(self):
        """返回子卡描述
        return：包含名称、ID 和槽位号的字符串
        """
        return f"{type(self).__name__}(name={self.name!r}, card_id={self.card_id}, slot={self.slot})"

    def read_reg(self, addr):
        """读取子卡一个 32 位寄存器
        addr：字节地址，整数 0~0x3FFFC，必须为 4 的倍数且支持读取
        背板ID 100例外：addr为32位寄存器索引，例如0x0109，不乘4
        return：整数 0~0xFFFFFFFF
        """
        return self._client.read_reg(self.card_id, addr)

    def write_reg(self, addr, value):
        """写入子卡一个 32 位寄存器，绕过物理开关检查
        addr：字节地址，整数 0~0x3FFFC，必须为 4 的倍数且支持写入
        背板ID 100例外：addr为32位寄存器索引，不乘4
        value：整数 0~0xFFFFFFFF
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.write_reg(self.card_id, addr, value)

    def read_data(self, addr, size):
        """读取子卡内存数据，自动分块传输
        addr：非负字节地址；size：正整数字节数；addr+size <= 2**63-1
        实际地址范围和对齐要求由硬件决定
        背板ID 100：addr为数据区字节偏移，addr+size不得超过256 MiB
        return：bytes，长度为 size
        """
        return self._client.read_data(self.card_id, addr, size)

    def write_data(self, addr, data):
        """写入子卡内存数据，自动分块传输
        addr：非负字节地址；data：非空 bytes、bytearray 或 memoryview
        addr+len(data) <= 2**63-1，实际地址范围和对齐要求由硬件决定
        背板ID 100：addr为数据区字节偏移，末端不得超过256 MiB
        return：BatchReply，transferred_bytes 为已传输字节数
        """
        return self._client.write_data(self.card_id, addr, data)
