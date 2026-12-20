"""ADC：量程和通道电压均使用 V，18 位补码转换由 C 端完成。"""

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings
from ..client import parameter_warning


class ADCCard(BaseCard):
    @parameter_warnings
    def set_input_range(self, input_range=5):
        """设置整卡 ADC 输入量程
        input_range：5 或 10 V，分别代表正负 5 V、正负 10 V，默认 5
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AdcSetInputRange", pb.VoltageRequest(
            card_id=self.card_id, voltage=input_range))

    def get_voltage(self, channel):
        """读取指定 ADC 通道的电压
        channel：非空、无重复的通道列表或 range，范围 0~31
        return：{通道号: 电压} 字典，单位 V，按当前量程和 18 位补码换算
        """
        try:
            request = pb.ChannelsRequest(card_id=self.card_id, channels=list(channel))
        except (TypeError, ValueError, OverflowError) as error:
            parameter_warning(str(error))
            return None
        reply = self._client.call("AdcGetVoltage", request)
        if reply is None:
            return None
        return {value.channel: value.voltage for value in reply.values}
