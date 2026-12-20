"""AWG：频率范围[NCO,NCO+40] MHz，每频率通道幅度0~1。"""

from collections.abc import Mapping

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings


class AWGCard(BaseCard):
    @parameter_warnings
    def set_nco_freq(self, ch, freq):
        """设置所选物理通道的 NCO 频率。
        ch：非空、无重复的通道列表，范围 0~3；freq：0~500 MHz。
        频率字按 round(freq/1000 * ((1UL<<24)-1)) 计算。
        约定四个物理通道设置相同值；写入后更新整卡NCO缓存。
        初始化四路默认80 MHz；关闭的物理输出跳过；返回 BatchReply。
        """
        return self._client.call("AwgSetNcoFreq", pb.AwgNcoFreqRequest(
            card_id=self.card_id, channels=list(ch), freq=freq))

    @parameter_warnings
    def freqch_trigger_delay(self, ch, delay):
        """设置所选频率通道的触发延时，不发送触发。
        ch：非空、无重复的频率通道列表，范围 0~127；delay：非负时间，us。
        按 8 ns 取整并拆为低/高32位；映射的物理输出全部关闭则跳过；返回 BatchReply。
        """
        return self._client.call("AwgSetTriggerDelay", pb.AwgTriggerDelayRequest(
            card_id=self.card_id, channels=list(ch), delay=delay))

    def get_initialization(self):
        """查询最近应用的初始化缓存，不回读寄存器
        return：AwgInitialization，含四路 idelay
        """
        return self._client.call("AwgGetInitialization", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def set_initialization(self, idelay, save=True):
        """应用四路 idelay，可同时保存公共初始化文件
        idelay：四个整数，范围 0~2**32-1，有效码值由 FPGA 决定
        本次初始化会将四路NCO重新设为80 MHz。
        save：默认 True，保存到 /home/petalinux/app/param/awgdds128.ini
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgSetInitialization", pb.AwgInitializationRequest(
            card_id=self.card_id,
            values=pb.AwgInitialization(idelay=list(idelay)), save=save))

    @parameter_warnings
    def open(self, channel):
        """开启物理输出
        channel：非空、无重复的通道列表或可迭代对象，范围 0~3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def close(self, channel):
        """关闭物理输出，不清空序列
        channel：非空、无重复的通道列表或可迭代对象，范围 0~3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def clear(self, channel):
        """清空物理输出所映射频率通道的序列表
        channel：非空、无重复的物理输出列表，范围 0~3
        共享同一频率表的输出必须全部选中且开启
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgClear", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger(self):
        """发送软件触发，由 trigger_enable/disable 决定响应通道
        至少一路物理输出开启；不修改触发使能状态
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgTrigger", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def mode(self, mode):
        """设置整卡模式，允许输出关闭时配置
        mode：32/64/128
        32:CH1(1-32),CH2(33-64),CH3(65-96),CH4(95-128)
        64:CH1(1-64),CH3(1-64),CH2(65-128),CH4(65-128)
        128:CH1(1-128),CH2(1-128),CH3(1-128),CH4(1-128)
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("AwgMode", pb.ModeRequest(card_id=self.card_id, mode=mode))

    @parameter_warnings
    def freqch_open(self, freqchs):
        return self._client.call("AwgFreqChOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(freqchs)))

    @parameter_warnings
    def freqch_close(self, freqchs):
        return self._client.call("AwgFreqChClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(freqchs)))

    @parameter_warnings
    def freqch_trigger_enable(self, freqchs):
        return self._client.call("AwgFreqChTriggerEnable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(freqchs)))

    @parameter_warnings
    def freqch_trigger_disable(self, freqchs):
        return self._client.call("AwgFreqChTriggerDisable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(freqchs)))

    @parameter_warnings
    def config_normal(self, params_table):
        """一次请求配置多个频率通道的常规模式
        params_table：{freqch: 参数字典}，1~128 项，freqch 为 0~127
        start_freq/end_freq：[NCO,NCO+40] MHz，不需提前减NCO；使用本卡记录的NCO
        start_amp/end_amp：0~1；phase：0~360 度
        freq_ramp_time/amp_ramp_time：非负渐变时间，us
        freq_ramp_cnt/amp_ramp_cnt：0~2**32-1，0 表示不计算对应渐变
        delay/duration_time：非负时间，us；duration_time=0 连续播放
        seq_cnt：默认 10，范围 0~2**32-1；type/offset：仅为 0
        起止频率必须填写；其余参数默认 0，时间计数不得超出硬件位宽
        对应物理输出至少一路开启，否则跳过
        return：BatchReply，包含执行结果和提示信息
        """
        if not isinstance(params_table, Mapping):
            raise TypeError("params_table must be a mapping")
        rows = [pb.FrequencyNormal(freqch=freqch, params=params)
                for freqch, params in params_table.items()]
        return self._client.call("AwgConfigNormal", pb.FrequencyNormalRequest(
            card_id=self.card_id, params_table=rows))

    @parameter_warnings
    def config_sequence(self, params_table, play_table):
        """一次请求配置多个频率通道的序列模式
        params_table：{freqch: [参数字典, ...]}，freqch 为 0~127，共 1~128 项
        每路参数 1~4096 条，单位和范围同 config_normal；type 为 0x00/0x55
        play_table：{freqch: [索引, ...]}，键与 params_table 一致
        每路索引 1~4096 个，范围 0~该路参数条数-1，可重复和重排
        对应物理输出至少一路开启，否则跳过
        return：BatchReply，包含执行结果和提示信息
        """
        if not isinstance(params_table, Mapping) or not isinstance(play_table, Mapping):
            raise TypeError("params_table and play_table must be mappings")
        if params_table.keys() != play_table.keys():
            raise ValueError("params_table and play_table must contain the same freqch keys")
        rows = [
            pb.FrequencySequence(freqch=freqch, params_table=list(params),
                                 play_table=list(play_table[freqch]))
            for freqch, params in params_table.items()
        ]
        return self._client.call("AwgConfigSequence", pb.FrequencySequenceRequest(
            card_id=self.card_id, params_table=rows))

    @parameter_warnings
    def rearrangement(self, id):
        """设置整卡重排 route_id（uint32），与 card_id/slot 无关。
        允许物理输出关闭时设置；不提交或启动搬运。
        return：BatchReply
        """
        return self._client.call("AwgRearrangement", pb.RearrangementRouteRequest(
            card_id=self.card_id, route_id=id))

    @parameter_warnings
    def config_rearrangement(self, sites, *, move_amp, pickup_time, pickup_cnt,
                             move_time_per_site, move_cnt_per_site,
                             release_time, release_cnt, wave_hold_time, delay):
        """一次配置格点、搬运 Ramp、建立/撤去幅度、保持时间和四组延时。
        sites：2~128 个 {"freq": MHz, "phase": 度}，频率等间隔递增；phase 默认 0。
        freq：[NCO,NCO+40] MHz，内部按(freq-NCO)/250 MHz及24位量化；phase：0~360；move_amp：0~1，共用于全部格点。
        所有时间单位 us；pickup/release 为建立/撤去移动光镊的时间和次数。
        move_time_per_site/move_cnt_per_site：跨一个格点间隔的时间和次数。
        Ramp 第 i 行按 i+1 倍距离和次数计算，共生成 128 行；其余 RAM 清零。
        三种次数均为正整数；move_cnt_per_site <= (2**32-1)//128。
        渐变更新周期量化为 8 ns，必须在 1~2**32-1 个周期内；非零幅度步长不能量化成 0。
        wave_hold_time/delay：非负，保持时间直接传入，不自动乘倍数。
        整卡共享配置，至少一路物理输出开启才写入；不启动搬运。
        return：BatchReply；写入失败可能已部分执行，不自动回滚。
        """
        return self._client.call("AwgConfigRearrangement", pb.RearrangementRequest(
            card_id=self.card_id, sites=list(sites), move_amp=move_amp,
            pickup_time=pickup_time, pickup_cnt=pickup_cnt,
            move_time_per_site=move_time_per_site, move_cnt_per_site=move_cnt_per_site,
            release_time=release_time, release_cnt=release_cnt,
            wave_hold_time=wave_hold_time, delay=delay))
