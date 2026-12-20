"""DDS-Lite：频率 MHz，幅度 0~1 比例，时间 us，相位度。"""

from .base import BaseCard
from ..proto import standard_api_pb2 as pb
from ..client import parameter_warnings


class DDSLiteCard(BaseCard):
    @parameter_warnings
    def freqch_open(self, channel):
        """开启频率通道0~3；channel为非空无重复列表，沿用原open写入行为。"""
        return self._client.call("DdsLiteFreqChOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def freqch_close(self, channel):
        """关闭频率通道0~3，不关闭物理输出；沿用原close写入行为。"""
        return self._client.call("DdsLiteFreqChClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def freqch_trigger_delay(self, ch, delay):
        """设置频率通道触发延时，不发送触发。
        ch：非空无重复的0~3通道列表；delay：非负时间，us。
        取整为8 ns计数后写低/高32位；关闭的物理输出跳过。返回BatchReply。
        """
        return self._client.call("DdsLiteFreqChTriggerDelay", pb.DdsTriggerDelayRequest(
            card_id=self.card_id, channels=list(ch), delay=delay))

    @parameter_warnings
    def freqch_trigger_enable(self, channel):
        """使能指定 DDS 频率通道响应触发，不发送触发
        channel：非空、无重复的通道列表或 range，范围 0~3；关闭的物理输出跳过
        return：BatchReply
        """
        return self._client.call("DdsLiteFreqChTriggerEnable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def freqch_trigger_disable(self, channel):
        """禁止指定 DDS 频率通道响应触发，不关闭物理输出
        channel：非空、无重复的通道列表或 range，范围 0~3；关闭的物理输出跳过
        return：BatchReply
        """
        return self._client.call("DdsLiteFreqChTriggerDisable", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def open(self, channel):
        """开启物理输出
        channel：非空、无重复的通道列表或可迭代对象，范围 0~3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteOpen", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def close(self, channel):
        """关闭物理输出，不清空序列
        channel：非空、无重复的通道列表或可迭代对象，范围 0~3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteClose", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def clear(self, channel):
        """清空已开启通道的序列参数和播放表
        channel：非空、无重复的通道列表或可迭代对象，范围 0~3
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteClear", pb.ChannelsRequest(
            card_id=self.card_id, channels=list(channel)))

    @parameter_warnings
    def trigger(self):
        """发送软件触发，由 freqch_trigger_enable/disable 决定响应通道
        至少一路物理输出开启；不修改触发使能状态
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteTrigger", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def config_normal(self, channel, **params):
        """配置已开启通道的常规模式
        channel：非空、无重复的通道列表，范围 0~3
        start_freq/end_freq：0~1000 MHz，频率控制字32位；硬件实际带宽另定
        start_amp/end_amp：0~1 幅度比例；phase：0~360 度
        freq_ramp_time/amp_ramp_time：非负渐变时间，us
        freq_ramp_cnt/amp_ramp_cnt：0~2**32-1，0 表示不计算对应渐变
        duration_time/delay：非负时间，us；duration_time=0 连续播放
        seq_cnt：0~2**32-1，默认 10；offset：0~2**32-1，默认 0
        type：仅为 0；其余参数默认 0，时间计数不得超出硬件位宽
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteConfigNormal", pb.DdsNormalRequest(
            card_id=self.card_id, channels=list(channel), params=pb.DdsParam(**params)))

    @parameter_warnings
    def config_sequence(self, channel, params_table, play_table):
        """配置已开启通道的序列模式
        channel：非空、无重复的通道列表，范围 0~3
        params_table：1~4096 个字典，参数单位和范围同 config_normal，不填 id
        type：0x00/0x55/0xFF；0xFF 使用 wave_start_point/wave_end_point
        wave_start_point/wave_end_point：8 的倍数，0 <= start < end <= 524288
        play_table：1~4096 个索引，范围 0~参数条数-1，允许重复和重排
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteConfigSequence", pb.DdsSequenceRequest(
            card_id=self.card_id, channels=list(channel),
            params_table=list(params_table), play_table=list(play_table)))

    @parameter_warnings
    def config_awg(self, channel, wave, wave_start_point=0, wave_end_point=None,
                   delay_time=0, play_contine=False):
        """下载波形并配置已开启通道的 AWG 模式
        channel：非空、无重复的通道列表，范围 0~3
        wave：一维 [-1,1] 采样点，长度 8~524288，且为 8 的倍数
        wave_start_point：起始点，8 的倍数，默认 0
        wave_end_point：结束点（不含），必须等于起始点加长度，最大 524288，默认自动计算
        起止位置填写实际样点数；下位机写起点、终点和长度寄存器时除以8
        delay_time：非负延时，us，默认 0
        play_contine：是否连续播放，默认 False
        return：BatchReply，包含执行结果和提示信息
        """
        request = pb.WaveRequest(
            card_id=self.card_id, channels=list(channel), wave=list(wave),
            wave_start_point=wave_start_point, delay_time=delay_time, play_contine=play_contine)
        if wave_end_point is not None:
            request.wave_end_point = wave_end_point
        return self._client.call("DdsLiteConfigAwg", request)

    def get_initialization(self):
        """查询初始化参数缓存，不回读寄存器
        return：DdsInitialization，含四路 idelay、atten；sync_pending 为预留字段
        """
        return self._client.call("DdsLiteGetInitialization", pb.CardRequest(card_id=self.card_id))

    @parameter_warnings
    def set_initialization(self, idelay, atten, save=True):
        """应用四路初始化参数，可同时保存公共配置文件
        idelay：四个整数，协议范围 0~2**32-1，有效码值由 FPGA 决定
        atten：四个硬件衰减值，范围 0~32，步长 0.5
        save：默认 True，保存到 /home/petalinux/app/param/dds_lite.ini，所有 DDS-Lite 共用
        return：BatchReply，包含执行结果和提示信息
        """
        return self._client.call("DdsLiteSetInitialization", pb.DdsInitializationRequest(
            card_id=self.card_id,
            values=pb.DdsInitialization(idelay=list(idelay), atten=list(atten)), save=save))

    @parameter_warnings
    def rearrangement(self, id):
        """设置整卡重排 route_id（uint32），与 card_id/slot 无关。
        允许物理输出关闭时设置；不提交或启动搬运。
        return：BatchReply
        """
        return self._client.call("DdsLiteRearrangement", pb.RearrangementRouteRequest(
            card_id=self.card_id, route_id=id))

    @parameter_warnings
    def config_rearrangement(self, sites, *, move_amp, pickup_time, pickup_cnt,
                             move_time_per_site, move_cnt_per_site,
                             release_time, release_cnt, wave_hold_time, delay):
        """一次配置格点、搬运 Ramp、建立/撤去幅度、保持时间和四组延时。
        sites：2~128 个 {"freq": MHz, "phase": 度}，频率等间隔递增；phase 默认 0。
        freq：0~2000 MHz；phase：0~360；move_amp：0~1，共用于全部格点。
        所有时间单位 us；pickup/release 为建立/撤去移动光镊的时间和次数。
        move_time_per_site/move_cnt_per_site：跨一个格点间隔的时间和次数。
        Ramp 第 i 行按 i+1 倍距离和次数计算，共生成 128 行；其余 RAM 清零。
        三种次数均为正整数；move_cnt_per_site <= (2**32-1)//128。
        渐变更新周期量化为 8 ns，必须在 1~2**32-1 个周期内；非零幅度步长不能量化成 0。
        wave_hold_time/delay：非负，保持时间直接传入，不自动乘倍数。
        整卡共享配置，至少一路物理输出开启才写入；不启动搬运。
        return：BatchReply；写入失败可能已部分执行，不自动回滚。
        """
        return self._client.call("DdsLiteConfigRearrangement", pb.RearrangementRequest(
            card_id=self.card_id, sites=list(sites), move_amp=move_amp,
            pickup_time=pickup_time, pickup_cnt=pickup_cnt,
            move_time_per_site=move_time_per_site, move_cnt_per_site=move_cnt_per_site,
            release_time=release_time, release_cnt=release_cnt,
            wave_hold_time=wave_hold_time, delay=delay))
