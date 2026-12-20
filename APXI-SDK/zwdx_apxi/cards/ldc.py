"""LDC：电压正负 10 V，时间 us。"""

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings


class LDCCard(BaseCard):
    @parameter_warnings
    def open(self, channel):
        """开启物理输出
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("LdcOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def close(self, channel):
        """关闭物理输出，不清空序列
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("LdcClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def clear(self, channel):
        """清空已开启通道的序列参数和播放表
        channel：非空、无重复的通道列表或可迭代对象，范围 0~31
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("LdcClear", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger_enable(self, channel):
        """使能所选通道响应触发；channel 为非空无重复列表，范围 0~31。
        关闭的物理输出跳过；读改写位图，保留其他通道。返回 BatchReply。
        """
        return self._client.call("LdcTriggerEnable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger_disable(self, channel):
        """禁止所选通道响应触发；channel 范围 0~31。
        关闭的物理输出跳过；保留其他通道使能及物理输出状态。返回 BatchReply。
        """
        return self._client.call("LdcTriggerDisable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger(self):
        """发送整卡软件触发；响应通道由 trigger_enable/disable 设置。
        至少一路物理输出开启才发送，不修改触发使能。返回 BatchReply。
        """
        return self._client.call("LdcTrigger", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def config_normal(self, channel, vol):
        """配置已开启通道的固定电压
        channel：非空、无重复的通道列表，范围 0~31
        vol：-10~10 V
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("LdcConfigNormal", pb.DcNormalRequest(
            card_id=self.card_id, channels=list(channel), vol=vol))

    @parameter_warnings
    def config_sequence(self, channel, params_table, play_table):
        """配置已开启通道的直流 Ramp 序列
        channel：非空、无重复的通道列表，范围 0~31
        params_table：1~2048 个字典，按列表位置编号，不填 id
        start_vol/target_vol：-10~10 V
        kt_value：-700~700，绝对值 <0.1 为线性，否则为指数 Ramp
        rise_time：us，round(rise_time/2) 必须在 1~2**32-1
        duration_time/delay：非负时间，us，8 ns 计数需在 uint64 范围内
        play_table：1~2048 个索引，范围 0~参数条数-1，可重复和重排
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("LdcConfigSequence", pb.DcSequenceRequest(
            card_id=self.card_id, channels=list(channel),
            params_table=list(params_table), play_table=list(play_table)))
