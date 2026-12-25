"""TTL：时间 us；序列编号由参数列表位置决定。"""

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings


class TTLCard(BaseCard):
    @parameter_warnings
    def trigger_enable(self, channel):
        """使能通道响应触发，不发送触发
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlTriggerEnable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger_disable(self, channel):
        """禁止通道响应触发，不清空序列
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlTriggerDisable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def open(self, channel):
        """恢复通道 0～31 的缓存序列，无缓存时保持空序列。"""
        return self._client.call("TtlOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def close(self, channel):
        """清空所选通道的硬件序列，保留缓存和触发使能。"""
        return self._client.call("TtlClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def clear(self, channel):
        """清空所选通道的硬件序列和缓存，不受触发使能限制
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlClear", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger(self):
        """发送整卡软件触发，各通道是否响应由 trigger_enable/disable 控制
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlTrigger", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def set_output_voltage(self, voltage=3.3):
        """设置整卡输出电压标准，不受触发使能限制
        voltage：3.3 或 5 V，默认 3.3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlSetOutputVoltage", pb.VoltageRequest(
            card_id=self.card_id, voltage=voltage))

    @parameter_warnings
    def config_normal(self, channel, high_time=250000, low_time=250000, num=100):
        """配置所选通道的脉冲参数，不受触发使能限制
        channel：非空、无重复的通道列表，范围 0~31
        high_time/low_time：非负时间，us，默认各 250000，按 4 ns 计数
        num：脉冲数，0~2**64-1，默认 100；0 的含义由 FPGA 定义
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlConfigNormal", pb.TtlNormalRequest(
            card_id=self.card_id, channels=list(channel),
            high_time=high_time, low_time=low_time, num=num))

    @parameter_warnings
    def config_sequence(self, channel, params_table, play_table):
        """配置所选通道的TTL序列，不受触发使能限制
        channel：非空、无重复的通道列表，范围 0~31
        params_table：1~2048 个字典，不填 id
        repeat_num：0~2**32-1；过大时按持续时间自动缩减并提示
        low_width/high_width：非负时间，us，4 ns 计数需小于 2**48
        duration_time/delay：非负时间，us，4 ns 计数需小于 2**64
        延时由 C 端补偿 0.032 us，无需重复添加
        play_table：1~2048 个索引，范围 0~参数条数-1，可重复和重排
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("TtlConfigSequence", pb.TtlSequenceRequest(
            card_id=self.card_id, channels=list(channel),
            params_table=list(params_table), play_table=list(play_table)))
