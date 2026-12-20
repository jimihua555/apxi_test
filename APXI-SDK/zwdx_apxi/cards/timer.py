"""Timer 触发单元：时间单位 us，A/B 使用面板槽位号，映射在 C 端完成。"""

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings


class TimerCard(BaseCard):
    @parameter_warnings
    def run(self, table, group="B"):
        """配置触发参数并立即启动
        group：'B'（默认）/'A'/'PIX'/'DSTARB'
        table：非空字典列表，slot 不重复，A/B 最多 16 项，PIX 最多 4 项，DSTARB 为 1 项
        slot：A/B 填面板槽位 2~18（排除 10）；PIX 填 0~3，DSTARB 填 0
        pulse_num：0~2**32-1 的脉冲数
        pulse_period：us，8 ns 计数须在 1~2**32-1
        pulse_thigh：非负时间，us，默认周期一半，量化后不超过周期
        return：BatchReply，A/B 的 executed_channels 返回原始面板槽位号
        """
        groups = {"B": pb.TIMER_B, "A": pb.TIMER_A, "PIX": pb.TIMER_PIX, "DSTARB": pb.TIMER_DSTARB}
        if group not in groups:
            raise ValueError("group must be B, A, PIX or DSTARB")
        return self._client.call("RunTimer", pb.TimerRequest(
            card_id=self.card_id, group=groups[group], table=list(table)))
