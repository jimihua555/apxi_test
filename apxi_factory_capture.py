"""APXI 出厂测试的仪器控制和截图，由 Notebook 传入接线和固定参数。"""

import json
import re
import sys
import warnings
from contextlib import ExitStack, contextmanager, nullcontext
from itertools import count
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4


PROJECT_DIR = Path(__file__).resolve().parent
RF_CHANNELS = tuple(range(4))
DC_CHANNELS = tuple(range(32))
AWG_FREQUENCY_CHANNELS = tuple(range(128))
AWG_DEFAULT_SEQUENCE_DURATION_US = 0.2
AWG_CLOSED_OUTPUT_WARNING = r"^freqch ([0-9]+): all mapped physical outputs closed; skipped$"


def load_local_settings():
    """读取模块旁的本机配置，首次使用时允许使用默认值。"""
    path = PROJECT_DIR / "apxi_local_settings.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def merge_settings(defaults, overrides):
    """合并本次配置，保留同组参数中本次未填写的字段。"""
    settings = defaults.copy()
    for name, value in overrides.items():
        previous = settings.get(name)
        settings[name] = {**previous, **value} if isinstance(previous, dict) and isinstance(value, dict) else value
    return settings


class MeasurementUnavailable(RuntimeError):
    """当前测点已有频谱诊断图，但缺少有效载波或 THD 读数。"""


def checked(reply, action, allow_skipped=False):
    if (reply is None or reply.parameter_error or reply.HasField("failed_channel")
            or (reply.skipped_channels and not allow_skipped)):
        raise RuntimeError(f"{action} 未完整执行：{reply}")
    return reply


def apply(operation, *args, **kwargs):
    return checked(operation(*args, **kwargs), operation.__name__)


def tone(frequency_mhz, amplitude, duration_us=0, phase_deg=0):
    ramp_time_us = 0 if duration_us else 10
    return dict(start_freq=frequency_mhz, end_freq=frequency_mhz, start_amp=amplitude,
                end_amp=amplitude, duration_time=duration_us, phase=phase_deg,
                freq_ramp_time=ramp_time_us, freq_ramp_cnt=1024,
                amp_ramp_time=ramp_time_us, amp_ramp_cnt=128)


def awg_tone(frequency_mhz, amplitude):
    params = tone(frequency_mhz, amplitude, phase_deg=90)
    params["amp_ramp_cnt"] = 2
    return params


def ldc_segment(start_v, target_v, kt, rise_us, duration_us, delay_us=0):
    return dict(start_vol=start_v, target_vol=target_v, kt_value=kt, rise_time=rise_us,
                duration_time=duration_us, delay=delay_us)


def write_png(path, data, *, print_path=False):
    from io import BytesIO
    from PIL import Image

    with Image.open(BytesIO(data)) as image:
        if image.format != "PNG":
            raise ValueError(f"仪器返回了 {image.format}，预期 PNG")
        image.verify()
    candidate = path
    for number in count(2):
        try:
            output = candidate.open("xb")
        except FileExistsError:
            candidate = path.with_name(f"{path.stem}_{number:02d}{path.suffix}")
            continue
        try:
            with output:
                output.write(data)
        except BaseException:
            candidate.unlink(missing_ok=True)
            raise
        if print_path:
            print(candidate)
        return candidate


def save_figure_png(figure, path):
    from io import BytesIO

    with BytesIO() as data:
        figure.savefig(data, format="png", dpi=150)
        return write_png(path, data.getvalue())


def check_scpi(query):
    error = query("SYST:ERR?").strip()
    if not re.match(r"^[+\-]?0\s*,", error):
        raise RuntimeError(f"仪器 SCPI 错误：{error}")


def rs_screenshot(inst, path, *, print_path=False):
    """保存已经完成的那一次测量，保留当前屏幕与 Marker。"""
    filename = rf"C:\temp\apxi_{uuid4().hex}.png"
    for command in ('HCOP:DEV:COL ON', 'HCOP:DEV:LANG PNG', "HCOP:DEST 'MMEM'",
                    f'MMEM:NAME "{filename}"', 'HCOP:IMM'):
        inst.write(command)
    try:
        if inst.query("*OPC?").strip() != "1":
            raise RuntimeError("硬拷贝未完成")
        check_scpi(inst.query)
        data = inst.query_binary_values(f'MMEM:DATA? "{filename}"', datatype="B", container=bytes)
        return write_png(path, data, print_path=print_path)
    finally:
        inst.write(f'MMEM:DEL "{filename}"')


def rising_edges(time_s, voltage_v, threshold_v):
    import numpy as np

    indices = np.flatnonzero((voltage_v[:-1] < threshold_v) & (voltage_v[1:] >= threshold_v))
    fraction = (threshold_v - voltage_v[indices]) / (voltage_v[indices + 1] - voltage_v[indices])
    return time_s[indices] + fraction * (time_s[indices + 1] - time_s[indices])


def dds_sequence(cfg, mixed):
    """按行生成参数表。所有 AWG 片段拼成一次下载，地址以实际样点为单位。"""
    import numpy as np

    if mixed:
        rows = cfg.get("mixed_sequence")
        if rows is None:  # 兼容原来的合并测试单元
            pulse = ("DDS", *cfg.get("mixed_dds_mhz_us", (100, 0.1)))
            rows = [pulse, ("GAUSS", cfg["wave_frequency_mhz"], cfg.get("wave_samples", 2560)),
                    pulse, ("ZERO", 0.2)]
    else:
        rows = [("DDS", *pair) for pair in cfg["segments_mhz_us"]]
    if not 1 <= len(rows) <= 4096:
        raise ValueError("序列请填写 1～4096 段")

    params, waves = [], []
    offset = 0
    last_mhz = 100
    for index, row in enumerate(rows, 1):
        where = f"序列第 {index} 段"
        if not isinstance(row, (tuple, list)) or not row:
            raise ValueError(f"{where} 请按示例填写波形类型和参数")
        kind = row[0]
        if kind in ("DDS", "ZERO"):
            if kind == "DDS" and len(row) == 3:
                _, last_mhz, duration = row
                if not 0 < last_mhz <= 1000:
                    raise ValueError(f"{where} DDS 频率须大于 0 且不超过 1000 MHz")
            elif kind == "ZERO" and len(row) == 2:
                duration = row[1]
            else:
                raise ValueError(f"{where} DDS 需填频率和时长，ZERO 只填时长")
            if not 0 < duration < float("inf"):
                raise ValueError(f"{where} 时长须为正数，单位 µs")
            segment = dict(tone(last_mhz, int(kind == "DDS"), duration, phase_deg=10),
                           type=0x00, amp_ramp_cnt=1024, delay=0)
            if mixed:
                segment.update(freq_ramp_time=1000, amp_ramp_time=5000)
            params.append(segment)
            continue

        if kind == "GAUSS" and len(row) == 3:
            _, carrier, samples = row
            rate = cfg["sample_rate_hz"]
            if not 0 < carrier * 1e6 < rate / 2:
                raise ValueError(f"{where} 高斯载波须大于 0 且小于采样率的一半")
        elif kind == "AWG" and len(row) == 2:
            wave = np.asarray(row[1])
            if wave.ndim != 1 or wave.dtype.kind not in "iuf":
                raise ValueError(f"{where} AWG 请提供一维实数采样数组")
            samples = len(wave)
        else:
            raise ValueError(f"{where} 请使用 DDS、GAUSS、AWG 或 ZERO，并核对参数数量")
        if type(samples) is not int or samples < 16 or samples % 16 or offset + samples > 524288:
            raise ValueError(f"{where} 样点数须为 16 的正整数倍，AWG 总计不得超过 524288 点")
        if kind == "GAUSS":
            n = np.arange(samples)
            wave = (np.exp(-0.5 * ((n - samples / 2) / (samples / 10)) ** 2)
                    * np.sin(2 * np.pi * carrier * 1e6 * n / rate))
        if not np.isfinite(wave).all() or wave.min() < -1 or wave.max() > 1:
            raise ValueError(f"{where} 采样值须为 [-1, 1] 内的有限数值")
        waves.append(wave)
        params.append(dict(type=0xFF, wave_start_point=offset, wave_end_point=offset + samples))
        offset += samples
    return params, np.concatenate(waves) if waves else None


def mixed_timing(params, sample_rate_hz):
    """返回序列总时长和每个 AWG 之后首个非零 DDS 段的预期位置，单位秒。"""
    elapsed = 0.0
    after_awg = False
    windows = []
    for index, row in enumerate(params, 1):
        if row["type"] == 0xFF:
            elapsed += (row["wave_end_point"] - row["wave_start_point"]) / sample_rate_hz
            after_awg = True
        else:
            duration = row["duration_time"] * 1e-6
            if after_awg and row["start_amp"]:
                windows.append((index, elapsed, duration, row["start_freq"]))
                after_awg = False
            elapsed += duration
    return elapsed, windows


def report_post_awg(time_s, voltage_v, windows, origin_s):
    """检查预期 DDS 段中部的载波，避免把高斯波包的边沿当成后续输出。"""
    import numpy as np

    for index, offset, duration, mhz in windows:
        start = origin_s + offset
        label = f"序列第 {index} 段（AWG 后的 DDS） · {mhz:g} MHz · 预计 {offset*1e6:.3f}～{(offset+duration)*1e6:.3f} µs"
        mask = (time_s >= start + duration * 0.2) & (time_s <= start + duration * 0.8)
        t = time_s[mask]
        if len(t) < 12 or t[-1] - t[0] < 0.5 * duration or mhz * 1e6 * (t[-1] - t[0]) < 2:
            print(f"{label} · 采样窗口或周期数不足，无法判断")
            continue
        v = voltage_v[mask]
        phase = 2 * np.pi * mhz * 1e6 * (t - t[0])
        basis = np.column_stack((np.sin(phase), np.cos(phase), np.ones_like(t)))
        fit = np.linalg.lstsq(basis, v, rcond=None)[0]
        peak = np.hypot(fit[0], fit[1])
        residual = np.std(v - basis @ fit)
        status = "检测到载波" if peak > max(0.05, 2 * residual) else "未确认载波，请核对波形和板卡时序"
        print(f"{label} · 拟合峰值 {peak:.3f} V · {status}")


def dds_pulse_edges(time_s, voltage_v, carrier_hz, trigger_v):
    """从同一次采样找首段载波的起止，用于放置示波器时间游标。"""
    import numpy as np

    period_s = 1 / carrier_hz
    sample_step_s = time_s[1] - time_s[0]
    if period_s / sample_step_s < 8:
        raise ValueError("每个载波周期的采样点不足")

    # 触发后的第 2 至第 4 周期提供载波的实测幅度、相位与直流偏置。
    fit = (time_s >= period_s) & (time_s < 4 * period_s)
    if np.count_nonzero(fit) < 20:
        raise ValueError("触发后没有足够的首段波形")
    phase = 2 * np.pi * carrier_hz * time_s
    basis = np.column_stack((np.sin(phase), np.cos(phase), np.ones_like(phase)))
    coefficients = np.linalg.lstsq(basis[fit], voltage_v[fit], rcond=None)[0]
    amplitude_v = np.hypot(*coefficients[:2])
    residual_v = voltage_v - basis @ coefficients
    if amplitude_v < abs(trigger_v) or np.std(residual_v[fit]) > 0.15 * amplitude_v:
        raise ValueError("触发后未识别到稳定的首段载波")

    # 半周期内的残差功率持续超过载波功率的一半，表示静默或已经换段。
    window = round(period_s / (2 * sample_step_s))
    residual_power = np.convolve(residual_v ** 2, np.ones(window) / window, mode="valid")
    centers_s = (time_s[:len(residual_power)] + time_s[window - 1:]) / 2
    limit = amplitude_v ** 2 / 4
    gaps = np.flatnonzero(np.diff(np.r_[False, residual_power > limit, False])).reshape(-1, 2)
    gaps = gaps[gaps[:, 1] - gaps[:, 0] >= window]
    anchor = np.searchsorted(centers_s, 2.5 * period_s)
    before = gaps[gaps[:, 1] <= anchor, 1]
    after = gaps[gaps[:, 0] > anchor, 0]
    if not len(before) or not len(after):
        raise ValueError("采样内缺少可确认的首段起点或换段边界")

    edges_s = []
    for index in (before[-1], after[0]):
        previous, current = residual_power[index - 1:index + 1]
        fraction = (limit - previous) / (current - previous)
        edges_s.append(centers_s[index - 1] + fraction * sample_step_s)
    start_s, stop_s = edges_s
    if abs(start_s) > period_s or stop_s - start_s < 3 * period_s:
        raise ValueError("触发附近没有可确认的首段载波")
    return start_s, stop_s


class FactoryTest:
    def __init__(self, settings):
        self.cfg = settings
        mode = settings.get("test_mode", 1)
        if type(mode) is not int or mode not in (0, 1):
            raise ValueError("test_mode 请填 0（仅下发板卡指令）或 1（完整测试）")
        self.commands_only = mode == 0
        project = (PROJECT_DIR / settings["sdk_folder"]).resolve()
        if not (project / "zwdx_apxi" / "device.py").is_file():
            raise ValueError(f"找不到 APXI SDK：{project}")
        # 相对路径以本模块所在目录为准，仍可通过本机配置指定外部驱动。
        driver_folders = [project, project / "src" / "instruments",
                          settings["dmm_driver_folder"], settings.get("instrument_driver_folder") or "."]
        for folder in driver_folders:
            directory = (PROJECT_DIR / folder).resolve()
            if directory.is_dir() and str(directory) not in sys.path:
                sys.path.insert(0, str(directory))
        self.root = (PROJECT_DIR / Path(settings["screenshot_folder"]).expanduser()).resolve()

    def with_settings(self, **overrides):
        """用当前单元的参数创建本次测试，供同一 Notebook 中各科目独立运行。"""
        return type(self)(merge_settings(self.cfg, overrides))

    def fpl_settings(self, rbw_hz, vbw_hz, reference_dbm, attenuation_db, *, sweep_s=None, profiles=None):
        """只更新本格的 FPL 量程。带宽 None 沿用原值，扫时 None 由仪器自动选择。"""
        from math import isfinite

        changes = dict(reference_dbm=reference_dbm, attenuation_db=attenuation_db)
        for key, value in (("rbw_hz", rbw_hz), ("vbw_hz", vbw_hz)):
            if value is not None:
                changes[key] = value
        for key, value in changes.items():
            if type(value) not in (int, float) or not isfinite(value):
                raise ValueError(f"频谱仪 {key} 请填有限数值")
        if changes.get("rbw_hz", 1) <= 0 or changes.get("vbw_hz", 1) <= 0 or attenuation_db < 0:
            raise ValueError("RBW 和 VBW 须大于 0 Hz，频谱仪输入衰减不能为负数")

        if sweep_s is not None and (type(sweep_s) not in (int, float) or not isfinite(sweep_s) or sweep_s <= 0):
            raise ValueError("fpl_sweep_s 请填 None（自动）或大于 0 的秒数")
        # None 也必须下发，避免沿用上一格或量程表中的固定扫时。
        changes["sweep_s"] = sweep_s
        updated = {}
        for name, profile in self.cfg["spectrum"]["profiles"].items():
            local = (profiles or {}).get(name, {})
            updated[name] = {**profile, **local, **changes}
        return dict(profiles=updated, reference_dbm=reference_dbm, attenuation_db=attenuation_db, sweep_s=sweep_s)

    @contextmanager
    def bench(self, *instruments):
        from zwdx_apxi import APXI

        # 仅下发模式只建立机箱连接，任何测量仪器均不打开。
        if self.commands_only:
            instruments = ()

        with ExitStack() as stack:
            stack.enter_context(warnings.catch_warnings())
            warnings.filterwarnings("ignore", message=r"^physical channel [0-9]+ is closed; skipped$",
                                    category=RuntimeWarning, module=r"^zwdx_apxi\.client$")
            warnings.filterwarnings("ignore", message=AWG_CLOSED_OUTPUT_WARNING,
                                    category=RuntimeWarning, module=r"^zwdx_apxi\.client$")
            if instruments and all(self.cfg["visa_addresses"][name].upper().startswith("TCPIP") for name in instruments):
                warnings.filterwarnings("ignore", message=r"^GPIB library not found\.",
                                        category=UserWarning, module=r"^gpib_ctypes\.gpib\.gpib$")
            apxi = stack.enter_context(APXI(self.cfg["apxi_ip"], timeout=self.cfg["apxi_timeout_s"]))
            connected = {}
            for name in instruments:
                instrument, identity = self.open_instrument(name)
                stack.callback(instrument.close)
                instrument_id = identity()
                if not any(model.upper() in instrument_id.upper() for model in self.cfg["instrument_models"][name]):
                    raise RuntimeError(f"{name} 型号与配置不符：{instrument_id}")
                connected[name] = instrument
            yield apxi, connected

    def open_instrument(self, name):
        address = self.cfg["visa_addresses"][name]
        if name == "fpl":
            from fpl1026_wrapper import FPL1026
            from pyvisa.constants import StatusCode
            from pyvisa.errors import VisaIOError

            instrument = FPL1026(address)
            if address.upper().endswith("::SOCKET"):
                instrument.inst.read_termination = instrument.inst.write_termination = "\n"
            measurement_timeout_ms = self.cfg["fpl_timeout_ms"]

            def identify():
                # 识别设备只读一行，单次扫频和截图继续使用独立的测量超时。
                instrument.inst.timeout = min(5000, measurement_timeout_ms)
                try:
                    return instrument.GetID()
                except VisaIOError as error:
                    if error.error_code != StatusCode.error_timeout:
                        raise
                    raise RuntimeError(f"FPL1026 型号查询（*IDN?）超时：{address}。"
                                       "请核对频谱仪 LAN 和 VISA 地址。") from error
                finally:
                    instrument.inst.timeout = measurement_timeout_ms

            return instrument, identify
        if name == "phase":
            from fspn_wrapper import FSPNDriver

            instrument = FSPNDriver(address, timeout=self.cfg["phase_timeout_ms"])
            return instrument, lambda: instrument.inst.query("*IDN?").strip()
        if name == "scope":
            from mdo34_wrapper import MDO34

            instrument = MDO34(address)
            return instrument, instrument.idn
        from Keysight3458A import Init

        instrument = Init(address)
        return instrument, lambda: instrument.query("ID?").strip()

    def check_cards(self):
        with self.bench() as (apxi, _):
            for info in apxi.query_dev_info():
                print(info)
            names = list(self.cfg["cards"].values())
            names.extend(name for name in self.cfg["awg_sections"].values() if name is not None)
            missing = sorted(set(names) - set(apxi.cards))
            if missing:
                print(f"固定参数中待核对的板卡名称：{', '.join(missing)}")
        print(f"截图目录：{self.root}")

    def card(self, apxi, key):
        name = self.cfg["cards"][key]
        if name not in apxi.cards:
            raise ValueError(f"找不到 {key} 板卡 {name}，请核对固定参数与板卡清单")
        return apxi.cards[name]

    def rf_cards(self, apxi, kind, *, board_names=None, single_tone_card_name=None):
        from zwdx_apxi.device import CARD_TYPES

        if kind == "DDS":
            sections = {self.cfg["dds_label"]: self.cfg["cards"]["dds"]}
        else:
            sections = self.cfg["awg_sections"]
        labels = {name: label for label, name in sections.items() if name is not None}

        selected = board_names if board_names is not None else self.cfg.get("rf_board_names", {}).get(kind)
        if selected is None:
            selected = single_tone_card_name
        if selected is None:
            selected = tuple(name for name in sections.values() if name is not None)
        if isinstance(selected, str):
            selected = (selected,)
        if (not isinstance(selected, (list, tuple)) or not selected
                or any(not isinstance(name, str) or not name for name in selected)
                or len(set(selected)) != len(selected)):
            raise ValueError(f"{kind} 板卡请填写一个 SDK 板名或不重复的板卡名列表")

        card_types = ("dds", "dds_lite") if kind == "DDS" else (kind.lower(),)
        connected = {name: card for name, card in apxi.cards.items()
                     if CARD_TYPES.get(card.card_type, ("",))[0] in card_types}
        missing = [name for name in selected if name not in connected]
        if missing:
            raise ValueError(f"找不到已连接的 {kind} 板卡 {', '.join(missing)}，请核对 Shell4 板卡清单")

        for name in selected:
            yield labels.get(name, f"{kind}_{name}"), connected[name]

    def rf_channels(self, kind, channels=None):
        if channels is None:
            channels = self.cfg["rf_channels"][kind]
        if type(channels) is int:
            channels = (channels,)
        if (not isinstance(channels, (tuple, list)) or not channels
                or any(type(channel) is not int or not 1 <= channel <= len(RF_CHANNELS) for channel in channels)
                or len(set(channels)) != len(channels)):
            raise ValueError(f"{kind} 通道请填写 1 至 4 的通道号或不重复的通道列表")
        return channels

    def module_folder(self, kind, folder):
        """按被测模块的编号选择该科目的归档位置。"""
        module_id = str(self.cfg.get("module_ids", {}).get(kind, "")).strip()
        if not module_id:
            return folder
        if Path(module_id).name != module_id or module_id in (".", ".."):
            raise ValueError(f"Shell2 的 module_{kind}_id 请填写编号或单个文件夹名")
        return Path(module_id) / folder

    def path(self, folder, name):
        directory = self.root / folder
        directory.mkdir(parents=True, exist_ok=True)
        return directory / (name + ".png")

    @staticmethod
    def record(path, **data):
        """在 Notebook 输出测点读数，批次目录只保存截图。"""
        readings = "  ".join(f"{name}={json.dumps(value, ensure_ascii=False, allow_nan=False)}"
                             for name, value in data.items() if value is not None)
        print(f"{path.stem}  {readings}")

    def ready(self, instructions):
        print(f"{instructions}\n接好线后，在输入框按 Enter 继续，输入 q 取消。", flush=True)
        if input("确认接线并继续（Enter）／取消（q）：").strip():
            raise KeyboardInterrupt("已取消本单元")

    @contextmanager
    def output(self, card, kind):
        # 清理覆盖所选板卡的全部通道，避免残留输出或触发干扰新科目。
        if kind in ("DDS", "AWG"):
            frequencies = RF_CHANNELS if kind == "DDS" else AWG_FREQUENCY_CHANNELS
            operations = [(card.freqch_trigger_disable, frequencies), (card.freqch_close, frequencies),
                          (card.close, RF_CHANNELS)]
        elif kind == "LDC":
            operations = [(card.trigger_disable, DC_CHANNELS), (card.close, DC_CHANNELS)]
        else:
            operations = [(card.trigger_disable, DC_CHANNELS), (card.clear, DC_CHANNELS)]
        def reset_outputs():
            errors = []
            for operation, channels in operations:
                try:
                    reply = operation(channels)
                    name = operation.__name__
                    allow_skipped = "trigger_disable" in name
                    if kind == "AWG" and name == "freqch_close" and reply is not None and reply.skipped_channels:
                        # 物理输出已关闭时，SDK 跳过对应频率通道的关闭操作。
                        closed_channels = set()
                        for message in reply.warnings:
                            match = re.fullmatch(AWG_CLOSED_OUTPUT_WARNING, message)
                            if match:
                                closed_channels.add(int(match[1]))
                        allow_skipped = closed_channels.issuperset(reply.skipped_channels)
                    checked(reply, name, allow_skipped=allow_skipped)
                except Exception as error:
                    errors.append(str(error))
            if errors:
                raise RuntimeError("板卡输出清理失败，请检查面板状态：" + "; ".join(errors))

        reset_outputs()
        try:
            yield
        finally:
            reset_outputs()

    def program_rf(self, card, kind, channels, params, mode=128, nco_mhz=None):
        apply(card.open, channels)
        if kind == "DDS":
            apply(card.freqch_trigger_disable, channels)
            apply(card.freqch_open, channels)
            # 当前 DDS 固件的时长校验会拒绝零时长。
            if (len(params) == 1 and params[0].get("type", 0) == 0
                    and params[0].get("duration_time", 0) == 0):
                duration_us = self.cfg.get("dds_tone_duration_s", 30) * 1e6
                if not 0.12 <= duration_us < float("inf"):
                    raise ValueError("Shell3 的 dds_tone_duration_s 须为有限秒数，至少 0.00000012 秒")
                params = [{**params[0], "duration_time": duration_us}]
            apply(card.config_sequence, channels, params_table=params, play_table=list(range(len(params))))
            apply(card.freqch_trigger_enable, channels)
            return
        if nco_mhz is None:
            freq_mhz = params[0]["start_freq"]
            nco_mhz = max(0, freq_mhz - self.cfg["awg_if_mhz"])
        apply(card.mode, mode)
        apply(card.set_nco_freq, channels, nco_mhz)
        checked(card.freqch_trigger_disable(AWG_FREQUENCY_CHANNELS), "关闭上一序列的 AWG 触发", allow_skipped=True)
        frequency_channels = range(len(params))
        apply(card.freqch_open, frequency_channels)
        apply(card.freqch_trigger_delay, ch=frequency_channels, delay=self.cfg["awg_trigger_delay_us"])
        # AWG 固件拒绝零时长，使用默认时长配置单段输出。
        params = [{**p, "duration_time": AWG_DEFAULT_SEQUENCE_DURATION_US} if p.get("duration_time", 0) == 0 else p
                  for p in params]
        apply(card.config_sequence, params_table={i: [p] for i, p in enumerate(params)},
              play_table={i: [0] for i in frequency_channels})
        apply(card.freqch_trigger_enable, frequency_channels)

    def configure_spectrum(self, analyzer, start_hz, stop_hz, rbw_hz, *, vbw_hz=None, sweep_s=None,
                           reference_dbm=None, attenuation_db=None, points=None, verify=False,
                           display_bottom_dbm=None, sweep_type=None, preamp_on=None):
        from math import isclose

        settings = self.cfg["spectrum"]
        vbw_hz = rbw_hz if vbw_hz is None else vbw_hz
        reference_dbm = settings["reference_dbm"] if reference_dbm is None else reference_dbm
        attenuation_db = settings["attenuation_db"] if attenuation_db is None else attenuation_db
        points = settings["points"] if points is None else points
        if display_bottom_dbm is None:
            display_bottom_dbm = settings.get("display_bottom_dbm", -100)
        display_range_db = reference_dbm - display_bottom_dbm
        if not 1 <= display_range_db <= 200:
            raise ValueError("频谱纵轴下限须比参考电平低 1 至 200 dB，请核对固定参数 display_bottom_dbm")
        analyzer.write("*CLS")
        analyzer.SetDisplayUpdate("ON")
        analyzer.ContSweep("OFF")
        analyzer.write("TRIG:SOUR IMM")
        analyzer.SetPowerUnit("DBM")
        analyzer.DelAllMarker()
        if preamp_on is not None:
            analyzer.write(f"INP:GAIN:STAT {'ON' if preamp_on else 'OFF'}")
        current_attenuation_db = float(analyzer.query("INP:ATT?"))
        # 参考电平上限受输入衰减影响，避免切换期间组合越界。
        if attenuation_db >= current_attenuation_db:
            analyzer.SetAtten(attenuation_db)
            analyzer.SetRefLevel(reference_dbm)
        else:
            analyzer.SetRefLevel(reference_dbm)
            analyzer.SetAtten(attenuation_db)
        analyzer.SetStartAndStopFreq(start_hz, stop_hz)
        analyzer.SetPoints(points)
        analyzer.SetRBWAndVBW(rbw_hz, vbw_hz)
        if sweep_type is not None:
            analyzer.write(f"SWE:TYPE {sweep_type}")
        analyzer.write("SWE:TIME:AUTO ON" if sweep_s is None else f"SWE:TIME {sweep_s:.9g} S")
        analyzer.write("DISP:TRAC:Y:SPAC LOG")
        analyzer.write("DISP:TRAC:Y:MODE ABS")
        # 参考线位于顶部时，纵轴下限等于参考电平减去显示跨度。
        analyzer.write("DISP:TRAC:Y:RPOS 100PCT")
        analyzer.write(f"DISP:WIND:TRAC:Y {display_range_db:g} DB")
        analyzer.write("DISP:TRAC1:MODE WRIT")
        analyzer.write("DET1:AUTO OFF")
        analyzer.write("DET1 APE")
        check_scpi(analyzer.query)
        if verify:
            expected = {"FREQ:STAR?": start_hz, "FREQ:STOP?": stop_hz, "BAND?": rbw_hz,
                        "BAND:VID?": vbw_hz, "INP:ATT?": attenuation_db, "SWE:POIN?": points,
                        "DISP:WIND:TRAC:Y:RLEV?": reference_dbm, "DISP:WIND:TRAC:Y?": display_range_db,
                        "DISP:WIND:TRAC:Y:RPOS?": 100}
            if sweep_s is not None:
                expected["SWE:TIME?"] = sweep_s
            if preamp_on is not None:
                expected["INP:GAIN:STAT?"] = int(preamp_on)
            if sweep_type is not None:
                actual_type = analyzer.query("SWE:TYPE?").strip().upper()
                if actual_type != sweep_type:
                    raise RuntimeError(f"频谱仪扫频模式期望 {sweep_type}，读回 {actual_type}")
            for command, value in expected.items():
                reading = float(analyzer.query(command))
                if not isclose(reading, value, rel_tol=1e-6, abs_tol=0.00051 if command == "SWE:TIME?" else 0.01):
                    raise RuntimeError(f"频谱仪读回与设置不符：{command} 期望 {value:g}，读回 {reading:g}")
            check_scpi(analyzer.query)

    def spectrum_trace(self, analyzer):
        import numpy as np

        analyzer.RunOnceSweep()
        y = np.asarray(analyzer.ReadTrace(), dtype=float)
        x = np.asarray(analyzer.ReadTraceX(), dtype=float)
        check_scpi(analyzer.query)
        start_hz = float(analyzer.query("FREQ:STAR?"))
        stop_hz = float(analyzer.query("FREQ:STOP?"))
        if (len(y) < 3 or x.shape != y.shape or not np.isfinite(x).all()
                or not np.isfinite(y).all() or not start_hz < stop_hz or np.any(np.diff(x) <= 0)):
            raise RuntimeError("频谱迹线的频率轴或功率数据无效")
        bin_hz = (stop_hz - start_hz) / (len(y) - 1)
        if abs(x[0] - start_hz) > bin_hz or abs(x[-1] - stop_hz) > bin_hz:
            raise RuntimeError("频谱迹线的频率轴与扫频范围不一致")
        return x, y

    @staticmethod
    def markers(analyzer, frequencies_hz):
        for index, frequency_hz in enumerate(frequencies_hz, start=1):
            analyzer.write(f"CALC:MARK{index}:STAT ON")
            analyzer.write(f"CALC:MARK{index}:X {frequency_hz:.15g} HZ")
        check_scpi(analyzer.query)

    def awg_report_board(self, card_name):
        board = self.cfg.get("awg_report_boards", {}).get(card_name)
        if board is None:
            raise ValueError(f"请在固定参数 awg_report_boards 中指定 {card_name} 对应的报告 A 或 B")
        return board

    def tone_profile_name(self, kind, channel, frequency_mhz, card_name=None):
        profiles = self.cfg["spectrum"]["tone_profiles"][kind]
        # 旧版 Notebook 的 AWG 单音量程按报告图组嵌套。
        if kind == "AWG" and any(isinstance(group, dict) for group in profiles.values()):
            profiles = profiles[self.awg_report_board(card_name)]
        channel_profiles = profiles.get(frequency_mhz)
        if channel_profiles and 1 <= channel <= len(channel_profiles):
            return channel_profiles[channel - 1]
        return None

    def configure_report_spectrum(self, analyzer, profile_name):
        profile = self.cfg["spectrum"]["profiles"][profile_name]
        start_hz = profile["start_hz"]
        self.configure_spectrum(analyzer, start_hz, start_hz + profile["span_hz"], profile["rbw_hz"],
                                vbw_hz=profile["vbw_hz"], sweep_s=profile["sweep_s"],
                                reference_dbm=profile.get("reference_dbm"),
                                attenuation_db=profile.get("attenuation_db"), points=profile.get("points"),
                                display_bottom_dbm=profile.get("display_bottom_dbm"),
                                sweep_type=profile.get("sweep_type"), preamp_on=profile.get("preamp_on"),
                                verify=True)
        return profile

    def configure_tone_spectrum(self, analyzer, kind, channel, frequency_mhz, profile_name=None):
        if profile_name is None:
            profile_name = self.tone_profile_name(kind, channel, frequency_mhz)
        if profile_name is None:
            raise MeasurementUnavailable(f"Word 未给出 {kind} CH{channel} {frequency_mhz:g} MHz 的有效频谱设置，请在固定参数中填写")
        return profile_name, self.configure_report_spectrum(analyzer, profile_name)

    def single_tone_screenshot(self, analyzer, kind, channel, frequency_mhz, path, *, profile_name=None):
        """普通扫频一次，在仪器上标记峰值，并按需保存频谱图。"""
        import numpy as np

        cfg = self.cfg["spectrum"]
        freq_hz = frequency_mhz * 1e6
        profile_name, profile = self.configure_tone_spectrum(analyzer, kind, channel, frequency_mhz, profile_name)
        reference_dbm = profile.get("reference_dbm", cfg["reference_dbm"])
        attenuation_db = profile.get("attenuation_db", cfg["attenuation_db"])
        x, y = self.spectrum_trace(analyzer)
        step_hz = float(np.median(np.diff(x)))
        guard_hz = max(2 * step_hz, 3 * profile["rbw_hz"])
        candidates = np.flatnonzero(abs(x - freq_hz) <= step_hz * 1.01)
        if not len(candidates):
            raise RuntimeError("所选载波不在扫描范围内")
        carrier = candidates[np.argmax(y[candidates])]
        floor = float(np.median(y))
        threshold_dbm = floor + cfg["peak_above_floor_db"]
        # 扫频边界的有效峰也要纳入计算，例如 250 MHz 的二次谐波落在 500 MHz。
        left = np.r_[-np.inf, y[:-1]]
        right = np.r_[y[1:], -np.inf]
        peaks = np.flatnonzero((y > left) & (y >= right))
        spur = [i for i in peaks if x[i] > guard_hz and abs(x[i] - x[carrier]) > guard_hz
                and y[i] >= threshold_dbm]
        ranked = sorted(spur, key=lambda i: y[i], reverse=True)
        found = y[carrier] >= threshold_dbm and (not ranked or y[carrier] >= y[ranked[0]])
        # 仪器标记按屏幕峰值排序。曲线计算仍使用底噪门限以上的有效峰。
        marker_bins = []
        for index in sorted(peaks, key=lambda index: y[index], reverse=True):
            if y[index] <= floor:
                break
            peak_hz = x[index]
            if peak_hz > guard_hz and all(abs(peak_hz - x[marked]) > guard_hz for marked in marker_bins):
                marker_bins.append(index)
                if len(marker_bins) == 4:
                    break
        analyzer.write("DISP:MTAB ON")
        self.markers(analyzer, [x[index] for index in marker_bins])
        if path is not None:
            if not found:
                path = path.with_name(f"{path.stem}_待复测.png")
            path = rs_screenshot(analyzer.inst, path)
        if not found:
            reason = f"{frequency_mhz:g} MHz 未确认载波"
            if ranked:
                strongest = ranked[0]
                reason += f"，带内最强峰 {x[strongest] / 1e6:g} MHz / {y[strongest]:.2f} dBm"
            if path is not None:
                reason += f"，诊断图 {path.name}"
            raise MeasurementUnavailable(reason)
        # 用设定频率计算整数倍，避免将迹线频点的分辨率误差随谐波次数放大。
        start_hz = profile["start_hz"]
        stop_hz = start_hz + profile["span_hz"]
        peak_tolerance_hz = max(1.01 * step_hz, 3 * profile["rbw_hz"])
        strongest_harmonic_dbm = strongest_non_harmonic_dbm = None
        for index in ranked:
            peak_hz = x[index]
            harmonic_order = round(peak_hz / freq_hz)
            harmonic_hz = harmonic_order * freq_hz
            if (harmonic_order >= 2 and start_hz <= harmonic_hz <= stop_hz
                    and abs(peak_hz - harmonic_hz) <= peak_tolerance_hz):
                if strongest_harmonic_dbm is None:
                    strongest_harmonic_dbm = float(y[index])
            elif strongest_non_harmonic_dbm is None:
                strongest_non_harmonic_dbm = float(y[index])

        carrier_dbm = float(y[carrier])
        return dict(
            set_hz=freq_hz, measured_hz=float(x[carrier]), carrier_dbm=carrier_dbm,
            external_attenuation_db=cfg["external_attenuation_db"],
            carrier_dbm_with_external_attenuation_correction=carrier_dbm + cfg["external_attenuation_db"],
            sfdr_db=float(carrier_dbm - y[ranked[0]]) if ranked else None,
            strongest_spur_dbm=float(y[ranked[0]]) if ranked else None,
            strongest_harmonic_dbm=strongest_harmonic_dbm,
            strongest_non_harmonic_dbm=strongest_non_harmonic_dbm,
            carrier_to_harmonic_db=None if strongest_harmonic_dbm is None else carrier_dbm - strongest_harmonic_dbm,
            carrier_to_spur_db=None if strongest_non_harmonic_dbm is None else carrier_dbm - strongest_non_harmonic_dbm,
            band_hz=[float(x[0]), float(x[-1])], report_profile=profile_name,
            rbw_hz=profile["rbw_hz"], vbw_hz=profile["vbw_hz"],
            word_sweep_s=profile.get("word_sweep_s", profile["sweep_s"]),
            sweep_s=float(analyzer.query("SWE:TIME?")), sweep_auto=profile["sweep_s"] is None,
            attenuation_db=attenuation_db, reference_dbm=reference_dbm,
            display_bottom_dbm=cfg.get("display_bottom_dbm", -100),
            trace_bin_hz=step_hz, median_trace_dbm=floor, carrier_detected=True,
        )

    def narrow_spectrum(self, analyzer, frequency_mhz, path, settings_key, **context):
        import numpy as np

        cfg = self.cfg["spectrum"]
        freq_hz = frequency_mhz * 1e6
        if settings_key in cfg.get("profiles", {}):
            self.configure_report_spectrum(analyzer, settings_key)
        else:
            profile = cfg[settings_key]
            half_hz = profile["span_hz"] / 2
            self.configure_spectrum(analyzer, freq_hz - half_hz, freq_hz + half_hz, profile["rbw_hz"],
                                    vbw_hz=profile["vbw_hz"], sweep_s=cfg.get("sweep_s", profile.get("sweep_s")),
                                    reference_dbm=profile.get("reference_dbm"), attenuation_db=profile.get("attenuation_db"), verify=True)
        x, y = self.spectrum_trace(analyzer)
        search_hz = max(cfg["narrow_search_hz"], np.median(np.diff(x)) * 1.01)
        candidates = np.flatnonzero(abs(x - freq_hz) <= search_hz)
        if not len(candidates):
            raise RuntimeError("频谱未覆盖目标频率")
        peak = candidates[np.argmax(y[candidates])]
        result = float(y[peak])
        if path is not None:
            self.markers(analyzer, [x[peak]])
            path = rs_screenshot(analyzer.inst, path)
            baseline = context.get("baseline_dbm")
            self.record(path, peak_hz=float(x[peak]), peak_dbm=result,
                        reduction_from_baseline_db=None if baseline is None else baseline - result)
        return result

    def require_spectrum_settings(self, key):
        required = ("span_hz", "rbw_hz", "vbw_hz")
        profile = self.cfg["spectrum"][key]
        if any(profile[name] is None for name in required):
            raise ValueError(f"Word 未给出全部扫频参数，请先在本测试单元填写频谱量程 spectrum.{key}")

    @staticmethod
    def manual_point(card, description):
        print(f"{card.name} · {description}，已下发。", flush=True)
        if input("手动观察后按 Enter 继续或结束，输入 q 停止并关闭输出：").strip():
            raise KeyboardInterrupt("已取消本单元")

    def rf_items(self, kind, item, folder, *, board_names=None, channels=None, single_tone=None,
                 isolation_steps=None, zero_channels=None):
        folder = self.module_folder(kind, folder)
        if item == "tone":
            # 兼容以前直接调用 tone 的 Notebook 和运行配置。
            if single_tone is None:
                single_tone = self.cfg.get("single_tone", {}).get(kind)
            if self.cfg.get("rf_plot_only", False):
                item = "tone_plots"
        if type(single_tone) in (int, float):
            single_tone = {"frequency_mhz": single_tone}
        if single_tone is not None and not isinstance(single_tone, dict):
            raise ValueError(f"{kind} 的单点频率请填写 MHz 数值或单点设置字典")
        if single_tone is not None and item == "tone_plots":
            raise ValueError("扫频绘图使用整段频率，请将 single_tone 设为 None")
        single_tone_card_name = single_tone.get("card_name") if single_tone is not None else None
        if type(isolation_steps) is int:
            isolation_steps = (isolation_steps,)
        if isolation_steps is not None and (
            item != "isolation" or not isinstance(isolation_steps, (tuple, list)) or not isolation_steps
            or any(type(step) is not int or step not in (1, 2, 3) for step in isolation_steps)
            or len(set(isolation_steps)) != len(isolation_steps)
        ):
            raise ValueError("隔离度步骤请填 1（正常幅度物理关断）、2（串扰）、3（DDS 零幅度开启）或它们的组合")
        if isolation_steps is not None and 3 in isolation_steps:
            if kind != "DDS":
                raise ValueError("零幅度开启只用于 DDS，请把 3 从 AWG 的隔离度步骤中去掉")
            if not zero_channels:
                raise ValueError("零幅度开启请在 dds_isolation_Zero 填写截图通道，或去掉步骤 3")
        if not self.commands_only and item == "isolation" and kind == "AWG" and not self.cfg["spectrum"].get("awg_isolation_profiles"):
            self.require_spectrum_settings("isolation")
        unavailable = []
        channels = self.rf_channels(kind, channels)
        with self.bench("phase" if item == "phase" else "fpl") as (apxi, instruments):
            for label, card in self.rf_cards(apxi, kind, board_names=board_names,
                                             single_tone_card_name=single_tone_card_name):
                try:
                    self._rf_card_items(kind, item, f"{folder}/{label}", label, card, instruments,
                                        channels, single_tone, isolation_steps, zero_channels)
                except MeasurementUnavailable as error:
                    unavailable.append(str(error))
        if unavailable:
            raise MeasurementUnavailable("\n".join(unavailable))

    def _rf_card_items(self, kind, item, folder, label, card, instruments, channels, single_tone, isolation_steps,
                       zero_channels=None):
        analyzer = instruments.get("fpl")
        amplitude = self.cfg["rf_amplitude"]
        frequency_mhz = self.cfg["rf_reference_mhz"]
        if item == "isolation":
            steps = (2, 1) if isolation_steps is None else isolation_steps
            for step in steps:
                if kind == "DDS":
                    self.dds_isolation(folder, label, card, analyzer, frequency_mhz, amplitude,
                                       channels=channels, step=step, zero_channels=zero_channels)
                else:
                    self.isolation(kind, folder, label, card, analyzer, frequency_mhz, amplitude,
                                   channels=channels, step=step)
            return
        if item == "imd":
            self.multitone(folder, label, card, analyzer, channels)
            return
        unavailable = []
        for channel in channels:
            receiver = "相噪仪 RF 输入" if item == "phase" else "频谱仪输入"
            if not self.commands_only:
                self.ready(f"{label}（{card.name}）CH{channel} → {receiver}，核对终端和衰减。")
            if item == "phase":
                with self.output(card, kind):
                    params = awg_tone(frequency_mhz, amplitude) if kind == "AWG" else tone(frequency_mhz, amplitude)
                    self.program_rf(card, kind, [channel - 1], [params])
                    apply(card.trigger)
                    if kind == "AWG":
                        sleep(self.cfg.get("awg_settle_s", 1))
                    if self.commands_only:
                        self.manual_point(card, f"CH{channel} · {frequency_mhz:g} MHz")
                        continue
                    for ratio, corr in self.cfg["noise_modes"]:
                        path = self.path(folder, f"CH{channel}_RBW{ratio:g}pct_CORR{corr}")
                        self.noise_screenshot(instruments["phase"], path, ratio, corr, carrier_hz=frequency_mhz * 1e6)
            else:
                unavailable.extend(self.tone_channel(
                    kind, folder, label, card, analyzer, channel, amplitude, single_tone, item=item))
        if unavailable:
            raise MeasurementUnavailable("以下测点需要复测：\n" + "\n".join(unavailable))

    def tone_channel(self, kind, folder, label, card, analyzer, channel, amplitude, single_tone, *, item):
        single_tone_profile = None
        if single_tone is None:
            report_frequencies = self.cfg["rf_frequencies_mhz"]
            sweep_frequencies = ()
            if item != "tone_screenshots":
                sweep_frequencies = self.cfg.get("rf_sweep_frequencies_mhz", self.cfg.get("dds_sweep_frequencies_mhz", ()))
        else:
            frequency_mhz = single_tone.get("frequency_mhz")
            if (isinstance(frequency_mhz, bool) or not isinstance(frequency_mhz, (int, float))
                    or not 0 < frequency_mhz < float("inf")):
                raise ValueError(f"{kind} 的单点频率请填写大于 0 的 MHz 数值")
            if not self.commands_only:
                report_profile = self.tone_profile_name(kind, channel, frequency_mhz, card_name=card.name)
                single_tone_profile = report_profile or single_tone.get("spectrum_profile")
                profiles = self.cfg["spectrum"]["profiles"]
                if not isinstance(single_tone_profile, str) or single_tone_profile not in profiles:
                    raise ValueError(f"{kind} CH{channel} {frequency_mhz:g} MHz 缺少量程，请在单点设置中填写 "
                                     "Shell3 已定义的 spectrum_profile 名称")
                profile = profiles[single_tone_profile]
                start_hz = profile["start_hz"]
                stop_hz = start_hz + profile["span_hz"]
                if not start_hz / 1e6 <= frequency_mhz <= stop_hz / 1e6:
                    raise ValueError(f"{frequency_mhz:g} MHz 超出量程 {single_tone_profile} 的频率范围")
            report_frequencies = (frequency_mhz,)
            sweep_frequencies = ()
        plot_only = item == "tone_plots"
        if plot_only:
            if not sweep_frequencies:
                raise ValueError("只绘图需要扫频点，请检查 Shell3 的 RF_SWEEP_MHZ")
            frequencies = sweep_frequencies
        else:
            frequencies = sorted(set(report_frequencies).union(sweep_frequencies)) if sweep_frequencies else report_frequencies
        unavailable = []
        measurements = {}
        # DDS 连续改频。AWG 每点重新装载序列，避免沿用上一点的输出。
        with self.output(card, kind) if kind == "DDS" else nullcontext():
            for frequency_mhz in frequencies:
                is_report_frequency = frequency_mhz in report_frequencies
                # 只绘图时，报告频点也使用该频点原有的 Word 量程。
                profile_frequency = frequency_mhz if is_report_frequency else (10 if frequency_mhz <= 40 else 50)
                take_screenshot = not self.commands_only and is_report_frequency and not plot_only
                profile_name = single_tone_profile or self.tone_profile_name(
                    kind, channel, profile_frequency, card_name=card.name)
                if not self.commands_only and profile_name is None:
                    unavailable.append(f"{label} CH{channel} {frequency_mhz:g} MHz 缺少报告频谱设置")
                    continue
                params = awg_tone(frequency_mhz, amplitude) if kind == "AWG" else tone(frequency_mhz, amplitude)
                path = self.path(folder, f"{frequency_mhz:.15g}MHz_CH{channel}") if take_screenshot else None
                try:
                    with self.output(card, kind) if kind == "AWG" else nullcontext():
                        self.program_rf(card, kind, [channel - 1], [params])
                        apply(card.trigger)
                        if self.commands_only:
                            self.manual_point(card, f"CH{channel} · {frequency_mhz:g} MHz")
                            continue
                        if kind == "AWG":
                            sleep(self.cfg.get("awg_settle_s", 1))
                        result = self.single_tone_screenshot(
                            analyzer, kind, channel, frequency_mhz, path, profile_name=profile_name)
                except MeasurementUnavailable as error:
                    unavailable.append(f"{label} CH{channel} {error}")
                    continue
                if frequency_mhz in sweep_frequencies:
                    measurements[frequency_mhz] = result
        if measurements:
            self.rf_sweep_plots(folder, channel, sweep_frequencies, measurements)
        return unavailable

    def rf_sweep_plots(self, folder, channel, sweep_frequencies, measurements):
        """每通道保存基波散点图和最大带内谐波、杂散的功率差图。"""
        from matplotlib import pyplot as plt

        frequencies = [point["measured_hz"] / 1e6 for point in measurements.values()]
        powers = [point["carrier_dbm_with_external_attenuation_correction"] for point in measurements.values()]
        frequency_limit = (max(sweep_frequencies) // 50 + 1) * 50
        font_settings = {"font.sans-serif": ["Microsoft YaHei", "Noto Sans CJK SC", "DejaVu Sans"],
                         "axes.unicode_minus": False}
        with plt.rc_context(font_settings):
            figure, axes = plt.subplots(figsize=(10, 6), layout="constrained")
            try:
                axes.scatter(frequencies, powers, color="#4472c4", s=28)
                for point_index, marker, description in (
                    (powers.index(max(powers)), "o", "最高"),
                    (powers.index(min(powers)), "s", "最低"),
                ):
                    axes.scatter(frequencies[point_index], powers[point_index], s=94, marker=marker,
                                 edgecolors="#4472c4", facecolors="none",
                                 label=f"{description} {powers[point_index]:.2f} dBm（{frequencies[point_index]:g} MHz）")
                axes.set(title=f"CH{channel} 实际输出频率与基波功率",
                         xlabel="实测基波频率 (MHz)", ylabel="功率 (dBm)",
                         xlim=(0, frequency_limit), xticks=range(0, frequency_limit + 1, 50))
                self.set_sweep_db_axis(axes, powers)
                axes.set_axisbelow(True)
                axes.grid(alpha=0.35)
                axes.legend(loc="lower center", bbox_to_anchor=(0.5, -0.22), ncols=2, frameon=False)
                save_figure_png(figure, self.path(folder, f"CH{channel}_扫频图"))
            finally:
                plt.close(figure)

            figure, axes = plt.subplots(figsize=(10, 6), layout="constrained")
            try:
                all_differences = []
                for result_key, description, color, marker in (
                    ("carrier_to_harmonic_db", "基波减最大谐波", "#4472c4", "o"),
                    ("carrier_to_spur_db", "基波减最大非谐波杂散", "#bf6333", "s"),
                ):
                    # 未覆盖或未检出的峰用空值表示，折线在这些频点断开。
                    differences = [measurements.get(frequency_mhz, {}).get(result_key)
                                   for frequency_mhz in sweep_frequencies]
                    all_differences.extend(differences)
                    axes.plot(sweep_frequencies, differences, label=description, color=color, marker=marker,
                              markersize=4, linewidth=1.2)
                axes.set(title=f"CH{channel} 基波与带内谐波、杂散的功率差",
                         xlabel="设定输出频率 (MHz)", ylabel="功率差 (dB)",
                         xlim=(0, frequency_limit), xticks=range(0, frequency_limit + 1, 50))
                self.set_sweep_db_axis(axes, all_differences)
                axes.set_axisbelow(True)
                axes.grid(alpha=0.35)
                axes.legend(loc="lower center", bbox_to_anchor=(0.5, -0.22), ncols=2, frameon=False)
                save_figure_png(figure, self.path(folder, f"CH{channel}_谐波与杂散功率差"))
            finally:
                plt.close(figure)

    @staticmethod
    def set_sweep_db_axis(axes, values):
        """纵轴每格 2 dB，并在有效数据上下至少留一格。"""
        from math import ceil, floor, isfinite

        valid_values = [value for value in values if value is not None and isfinite(value)]
        step_db = 2
        lower_db = (floor(min(valid_values, default=2) / step_db) - 1) * step_db
        upper_db = (ceil(max(valid_values, default=2) / step_db) + 1) * step_db
        axes.set(ylim=(lower_db, upper_db), yticks=range(lower_db, upper_db + 1, step_db))

    def dds_isolation(self, folder, label, card, analyzer, freq, amplitude, *, channels=None, step=None,
                      zero_channels=None):
        zero_channels = self.rf_channels("DDS", zero_channels) if zero_channels else ()
        # 换线和截图期间输出要保持，按隔离度自己的时长而不是单点截图的时长。
        duration_us = self.cfg.get("dds_isolation_duration_s", 600) * 1e6
        if not 0.12 <= duration_us < float("inf"):
            raise ValueError("隔离度的 dds_isolation_duration_s 须为有限秒数，至少 0.00000012 秒")

        def capture(name):
            analyzer.RunOnceSweep()
            self.markers(analyzer, [freq * 1e6])
            rs_screenshot(analyzer.inst, self.path(folder, name))

        if step == 2:
            for driver, probes in self.cfg["isolation_probe_channels"]["DDS"].items():
                if not self.commands_only:
                    self.ready(f"{label} CH{driver} → 频谱仪。确认接线后拍摄激励基线。")
                    self.configure_tone_spectrum(analyzer, "DDS", driver, freq)
                with self.output(card, "DDS"):
                    self.program_rf(card, "DDS", [driver - 1], [tone(freq, amplitude, duration_us)])
                    apply(card.trigger)
                    if self.commands_only:
                        self.manual_point(card, f"CH{driver} · {freq:g} MHz 串扰激励，观察通道 {probes}")
                        continue
                    capture(f"串扰_CH{driver}_基线")
                    for probe in probes:
                        self.ready(f"保持 {label} CH{driver} 输出，频谱仪移接到 CH{probe}。")
                        capture(f"串扰_CH{driver}_到_CH{probe}")
            return

        if step == 3:
            if not zero_channels:
                raise ValueError("零幅度开启请在 dds_isolation_Zero 填写截图通道")
            with self.output(card, "DDS"):
                # 物理输出保持开启，四路都下发 0 幅度，记录开启状态下的残余。
                self.program_rf(card, "DDS", RF_CHANNELS, [tone(freq, 0, duration_us)])
                apply(card.trigger)
                if self.commands_only:
                    self.manual_point(card, f"四路零幅度开启 · {freq:g} MHz，观察通道 {zero_channels}")
                    return
                for channel in zero_channels:
                    self.ready(f"{label} 四路已按 0 幅度连续输出，将频谱仪接到 CH{channel}。")
                    self.configure_tone_spectrum(analyzer, "DDS", channel, freq)
                    capture(f"dds_isolation_Zero_CH{channel}_{freq:g}MHz")
            return

        # 零幅度那一步不拍物理关断，这里才需要截图通道。
        channels = self.rf_channels("DDS", channels)
        with self.output(card, "DDS"):
            self.program_rf(card, "DDS", RF_CHANNELS, [tone(freq, amplitude, duration_us)])
            apply(card.trigger)
            # 只关物理输出，四个内部频率通道继续播放原幅度单音。
            apply(card.close, RF_CHANNELS)
            if self.commands_only:
                self.manual_point(card, f"四路正常幅度物理关断 · {freq:g} MHz，观察通道 {channels}")
                return
            for channel in channels:
                self.ready(f"{label} 正常幅度物理关断：将频谱仪接到 CH{channel}。")
                self.configure_tone_spectrum(analyzer, "DDS", channel, freq)
                capture(f"01_正常幅度_物理关断_CH{channel}_{freq:g}MHz")

    def isolation(self, kind, folder, label, card, analyzer, freq, amplitude, *, channels=None, step=None):
        channels = self.rf_channels(kind, channels)
        profile_by_board = self.cfg["spectrum"].get("awg_isolation_profiles")
        profiles = profile_by_board[self.awg_report_board(card.name)] if profile_by_board and not self.commands_only else None
        crosstalk = profiles["crosstalk"] if profiles else "isolation"
        shutdown = profiles["shutdown"] if profiles else "isolation"
        if step != 1:
            for driver, probes in self.cfg["isolation_probe_channels"][kind].items():
                with self.output(card, kind):
                    if not self.commands_only:
                        self.ready(f"{label} CH{driver} → 频谱仪。先测驱动通道基线，只有该通道开启。")
                    self.program_rf(card, kind, [driver - 1], [awg_tone(freq, amplitude)])
                    apply(card.trigger)
                    if self.commands_only:
                        self.manual_point(card, f"CH{driver} · {freq:g} MHz 串扰激励，观察通道 {probes}")
                        continue
                    baseline = self.narrow_spectrum(analyzer, freq, self.path(folder, f"串扰_CH{driver}_基线"), crosstalk)
                    for probe in probes:
                        self.ready(f"保持 {label} CH{driver} 输出，频谱仪移接到 CH{probe}。")
                        path = self.path(folder, f"串扰_CH{driver}_到_CH{probe}")
                        self.narrow_spectrum(analyzer, freq, path, crosstalk, baseline_dbm=baseline)
        if step == 2:
            return

        wide_channels = self.cfg.get("awg_shutdown_wide_channels",
                                     self.cfg.get("awg_zero_amplitude_off_channels", ()))
        for channel in channels:
            if not self.commands_only:
                self.ready(f"{label} CH{channel} → 频谱仪。读取开启状态的基准功率，然后截图记录物理关断。")
            profile = crosstalk if channel in wide_channels else shutdown
            with self.output(card, kind):
                self.program_rf(card, kind, [channel - 1], [awg_tone(freq, amplitude)])
                apply(card.trigger)
                if self.commands_only:
                    self.manual_point(card, f"CH{channel} · {freq:g} MHz 开启")
                    apply(card.close, [channel - 1])
                    self.manual_point(card, f"CH{channel} 物理关断")
                    continue
                baseline = self.narrow_spectrum(analyzer, freq, None, profile)
                apply(card.close, [channel - 1])
                self.narrow_spectrum(analyzer, freq, self.path(folder, f"CH{channel}_物理关断"), profile,
                                     baseline_dbm=baseline)

    def multitone(self, folder, label, card, analyzer, channels):
        import numpy as np

        cfg = self.cfg["multitone"]
        profile_name = cfg.get("profile")
        if profile_name is None and cfg.get("profiles"):
            profile_name = cfg["profiles"][self.awg_report_board(card.name)]
        if profile_name is None and (cfg["scan_start_hz"] is None or cfg["scan_stop_hz"] is None
                                     or cfg["vbw_hz"] is None):
            raise ValueError("请在固定参数中填写多音频谱设置")
        frequencies = np.linspace(cfg["first_mhz"], cfg["last_mhz"], 128)
        phases = np.random.default_rng(cfg["phase_seed"]).uniform(0, 180, len(frequencies))
        params = [tone(float(f), cfg["total_amplitude"] / len(frequencies), phase_deg=float(p))
                  for f, p in zip(frequencies, phases)]
        modes = cfg["modes"]
        if type(modes) is int:
            modes = (modes,)
        for mode in modes:
            mode_channels = cfg["channels_by_mode"][mode]
            if type(mode_channels) is int:
                mode_channels = self.rf_channels("AWG", mode_channels)
            capture_channels = [ch for ch in mode_channels if ch in channels]
            if not capture_channels:
                continue
            if not self.commands_only:
                self.ready(f"{label} {mode} 音模式，连接第一个待测输出 CH{capture_channels[0]} 到频谱仪。")
            with self.output(card, "AWG"):
                # 三种模式都下载 128 个频率通道，由板卡模式分配到各个物理输出。
                self.program_rf(card, "AWG", RF_CHANNELS, params, mode=mode, nco_mhz=cfg["nco_mhz"])
                apply(card.trigger)
                if self.commands_only:
                    self.manual_point(card, f"{mode} 音模式，观察通道 {capture_channels}")
                    continue
                for index, channel in enumerate(capture_channels):
                    if index:
                        self.ready(f"保持 {mode} 音输出，频谱仪移接到 {label} CH{channel}。")
                    path = self.path(folder, f"{mode}音_CH{channel}")
                    if profile_name is not None:
                        self.configure_report_spectrum(analyzer, profile_name)
                    else:
                        self.configure_spectrum(analyzer, cfg["scan_start_hz"], cfg["scan_stop_hz"], cfg["rbw_hz"],
                                                vbw_hz=cfg["vbw_hz"], sweep_s=self.cfg["spectrum"].get("sweep_s"), verify=True)
                    x, y = self.spectrum_trace(analyzer)
                    outside = (x < (frequencies[0] * 1e6 - cfg["guard_hz"])) | (x > (frequencies[-1] * 1e6 + cfg["guard_hz"]))
                    markers = [x[np.argmax(y)]]
                    if np.any(outside):
                        markers.append(x[outside][np.argmax(y[outside])])
                    self.markers(analyzer, markers)
                    path = rs_screenshot(analyzer.inst, path)
                    self.record(path, out_of_tone_band_peak_dbm=float(y[outside].max()) if np.any(outside) else None,
                                median_floor_dbm=float(np.median(y[outside])) if np.any(outside) else None,
                                floor_target_dbm=cfg["floor_target_dbm"])

    def dds_attenuation(self, folder):
        folder = self.module_folder("DDS", folder)
        channels = self.rf_channels("DDS", self.cfg["dds_atten_channel"])
        freq = self.cfg["rf_reference_mhz"]
        profiles = {}
        for channel in channels:
            profile_name = self.tone_profile_name("DDS", channel, freq)
            if profile_name is None and not self.commands_only:
                raise ValueError(f"04 DDS CH{channel} 的 {freq:g} MHz 缺少单音量程，请选择 01 DDS 单音的报告频点")
            profiles[channel] = profile_name
        with self.bench("fpl") as (apxi, instruments):
            for label, card in self.rf_cards(apxi, "DDS"):
                card_folder = folder if card.name == self.cfg["cards"]["dds"] else f"{folder}/{label}"
                analyzer = instruments.get("fpl")
                for channel, profile_name in profiles.items():
                    if not self.commands_only:
                        self.ready(f"{label}（{card.name}）CH{channel} → 频谱仪。")
                    saved = card.get_initialization()
                    if saved is None or len(saved.idelay) != 4 or len(saved.atten) != 4:
                        raise RuntimeError("无法读取 DDS 原衰减和延时")
                    with self.output(card, "DDS"):
                        self.program_rf(card, "DDS", [channel - 1], [tone(freq, self.cfg["rf_amplitude"])])
                        apply(card.trigger)
                        baseline = None
                        try:
                            for attenuation in self.cfg["dds_attenuation_db"]:
                                values = list(saved.atten)
                                values[channel - 1] = attenuation
                                apply(card.set_initialization, saved.idelay, values, save=False)
                                if self.commands_only:
                                    self.manual_point(card, f"CH{channel} · {freq:g} MHz · 衰减 {attenuation:g} dB")
                                    continue
                                path = self.path(card_folder, f"CH{channel}_{attenuation:g}dB")
                                power = self.narrow_spectrum(analyzer, freq, path, profile_name,
                                                             output_attenuation_db=attenuation, baseline_dbm=baseline)
                                if attenuation == 0:
                                    baseline = power
                        finally:
                            apply(card.set_initialization, saved.idelay, saved.atten, save=False)

    def noise_screenshot(self, analyzer, path, rbw_pct, corr, carrier_hz=None):
        cfg = self.cfg["noise"]
        inst = analyzer.inst
        is_fswp = carrier_hz is not None and "FSWP" in inst.query("*IDN?").upper()
        start_hz = cfg["start_hz"]
        stop_hz = cfg["baseband_stop_hz"] if carrier_hz is None else cfg["phase_stop_hz"]
        if is_fswp:
            inst.write("*CLS")
            if inst.query(":INST:SEL?").strip().upper() != "PNO":
                inst.write(":INST:SEL PNO")
            inst.write(":ABOR")
            if inst.query(":CONF:PNO:MEAS?").strip().upper() != "PNO":
                inst.write(":CONF:PNO:MEAS PNO")
        else:
            analyzer.Reset()
            inst.write(":CONF:PNO:MEAS BAS" if carrier_hz is None else ":CONF:PNO:MEAS PNO")
        inst.write(":INIT:CONT OFF")
        if carrier_hz is None:
            inst.write(":INP:SEL ABB")
            inst.write(":DISP:WIND1:TRAC:Y:UNIT V_SQRT_HZ")
        else:
            if is_fswp:
                if inst.query(":INP:SEL?").strip().upper() != "RF":
                    inst.write(":INP:SEL RF")
            else:
                inst.write(f":SENS:FREQ:CARR {carrier_hz}Hz")
                inst.write(":SENS:FREQ:CARR:TRAC:STAT OFF")
            inst.write(":INP:ATT:AUTO OFF")
            inst.write(f":INP:ATT {cfg['phase_attenuation_db']:g}DB")
            inst.write(":CALC:SNO:DEC:STAT ON")
        for command in (":SYST:DISP:UPD ON", ":DISP:WIND:TRAC:Y:SCAL:AUTO ON",
                        f":FREQ:STAR {start_hz}Hz", f":FREQ:STOP {stop_hz}Hz",
                        f":SENS:LIST:BWID:RES:RAT {rbw_pct}", f":SENS:SWE:XFAC {corr}"):
            inst.write(command)
        if is_fswp:
            # 采集前可能读到上一次的载波。单次采集完成后再核对本次读回。
            inst.write(":SENS:ADJ:CONF:FREQ:AUT:STAT OFF")
            inst.write(f":SENS:FREQ:CENT {carrier_hz:.15g} HZ")
        check_scpi(inst.query)
        analyzer.start_measurement(wait=True)
        check_scpi(inst.query)
        if carrier_hz is None:
            actual_unit = inst.query(":DISP:WIND1:TRAC:Y:UNIT?").strip()
            if actual_unit.upper() != "V_SQRT_HZ":
                raise MeasurementUnavailable(f"基带噪声单位读回 {actual_unit}，预期 V/√Hz")
        if is_fswp:
            measured_hz = float(inst.query(":SENS:FREQ:CENT?"))
            tolerance_hz = max(1e3, carrier_hz * 1e-4)
            if not abs(measured_hz - carrier_hz) <= tolerance_hz:
                raise MeasurementUnavailable(
                    f"FSWP 未确认 {carrier_hz / 1e6:g} MHz 载波，"
                    f"测量后读回 {measured_hz / 1e6:g} MHz，请核对 RF 输入信号"
                )
            check_scpi(inst.query)
        rs_screenshot(inst, path)

    def configure_scope(self, scope, connections, scale_s, scale_v, termination=1e6, *,
                        positions_div=None, input_terminations=None):
        from mdo34_wrapper import AcquisitionMode, Coupling, StopAfter

        cfg = self.cfg["scope"]
        positions_div = positions_div or {}
        input_terminations = input_terminations or {}
        scope.stop()
        scope.clear_status()
        scope.cursor.set_function("OFF")
        scope.set_acquisition_mode(AcquisitionMode.SAMPLE)
        scope.set_stop_after(StopAfter.RUN_STOP)
        scope.horizontal.delay_mode = "OFF"
        scope.horizontal.scale = scale_s
        scope.horizontal.position = cfg["trigger_position_pct"]
        for index in RF_CHANNELS:
            channel = scope.channel(index + 1)
            is_connected = index + 1 in connections
            channel.on = is_connected
            if is_connected:
                channel.coupling = Coupling.DC
                channel.termination = input_terminations.get(index + 1, termination)
                channel.set_attenuation(cfg["probe_attenuation"][index + 1])
                channel.bandwidth = cfg["bandwidth"]
                channel.scale = scale_v
                channel.position = positions_div.get(index + 1, 0)
                channel.offset = 0
                channel.label = connections[index + 1]
        for slot in range(1, 9):
            scope.write(f"MEASUrement:MEAS{slot}:STATE OFF")
        self.check_scope(scope)

    @staticmethod
    def check_scope(scope):
        event_code, event_message = scope.get_error()
        if event_code:
            raise RuntimeError(f"示波器事件 {event_code}：{event_message}")

    def scope_screenshot(self, scope, path):
        self.check_scope(scope)
        return write_png(path, scope.save_screenshot())

    def scope_single(self, scope, source, threshold_v, fire):
        from mdo34_wrapper import TriggerMode

        scope.trigger.set_mode(TriggerMode.NORMAL)
        scope.trigger.set_edge(source=source, level=threshold_v)
        self.check_scope(scope)
        scope.single()
        try:
            deadline = monotonic() + self.cfg["scope"]["capture_timeout_s"]
            while scope.trigger_state() not in ("READY", "ARMED", "ARM"):
                if monotonic() >= deadline:
                    raise TimeoutError("示波器未进入待触发状态")
                sleep(0.05)
            fire()
            while scope.is_acquiring():
                if monotonic() >= deadline:
                    raise TimeoutError("示波器未采到本次触发")
                sleep(0.05)
        finally:
            scope.stop()
        self.check_scope(scope)

    @staticmethod
    def scope_waveform(scope, source):
        import numpy as np

        scope.write(f"DATA:SOURCE {source}")
        scope.write("DATA:START 1")
        scope.write(f"DATA:STOP {scope.horizontal.record_length}")
        scope.write("DATA:WIDTH 1")
        scope.write("DATA:ENCDG RIBINARY")
        step = scope.query_float("WFMOUTPRE:XINCR?")
        origin = scope.query_float("WFMOUTPRE:XZERO?")
        offset = scope.query_float("WFMOUTPRE:PT_OFF?")
        scale = scope.query_float("WFMOUTPRE:YMULT?")
        vertical_offset = scope.query_float("WFMOUTPRE:YOFF?")
        vertical_origin = scope.query_float("WFMOUTPRE:YZERO?")
        counts = scope.inst.query_binary_values("CURVE?", datatype="b", container=np.array)
        if len(counts) < 2 or not (np.isfinite([step, origin, offset, scale, vertical_offset, vertical_origin]).all()
                                   and step > 0 and scale > 0):
            raise RuntimeError(f"示波器波形无效：{source}")
        return (origin + (np.arange(len(counts)) - offset) * step,
                vertical_origin + (counts - vertical_offset) * scale)

    def scope_continuous(self, scope):
        from mdo34_wrapper import StopAfter, TriggerMode

        scope.set_stop_after(StopAfter.RUN_STOP)
        scope.trigger.set_mode(TriggerMode.AUTO)
        scope.run()
        try:
            sleep(self.cfg["scope"]["settle_s"])
        finally:
            scope.stop()

    @contextmanager
    def timer_monitor_route(self, timer, monitor_slot):
        if monitor_slot is None:
            yield
            return
        address = 0x00EF * 4
        previous = timer.read_reg(address)
        if previous is None:
            raise RuntimeError("未读到 Timer 监视寄存器")
        # 寄存器使用跳过槽 10 的内部索引，Timer.run 使用面板槽号。
        slot_index = monitor_slot - (1 if monitor_slot < 10 else 2)
        value = 0x100 + slot_index
        try:
            apply(timer.write_reg, address, value)
            if timer.read_reg(address) != value:
                raise RuntimeError(f"Timer 监视寄存器读回不符，请核对面板槽 {monitor_slot}")
            sleep(0.1)
            yield
        finally:
            apply(timer.write_reg, address, previous)

    def fire_timer(self, timer, target, monitor_slot=None):
        cfg = self.cfg["timer_trigger"]
        slots = [target.slot] if monitor_slot is None else [monitor_slot, target.slot]
        table = [dict(slot=slot, pulse_num=1, pulse_period=cfg["period_us"], pulse_thigh=cfg["high_us"])
                 for slot in slots]
        reply = apply(timer.run, table, group=cfg["group"])
        missing = [str(slot) for slot in slots if slot not in reply.executed_channels]
        if missing:
            raise RuntimeError(f"Timer 未触发面板槽 {', '.join(missing)}：{reply}")

    def dds_pulse_cursor_delta(self, scope, source, sample_step_s, start_s, stop_s, scope_s_div):
        """在刚停住的波形上标出起止，读回 MDO34 的 Δt（秒）。"""
        cursor = scope.cursor
        cursor.set_function("WAVEform")
        cursor.set_mode("INDependent")
        cursor.set_source(source)
        cursor.set_vbar_position(1, start_s)
        cursor.set_vbar_position(2, stop_s)
        scope.wait_opc()
        self.check_scope(scope)

        actual_start_s = cursor.get_vbar_position(1)
        actual_stop_s = cursor.get_vbar_position(2)
        delta_s = abs(cursor.get_vbar_delta())
        self.check_scope(scope)
        tolerance_s = max(sample_step_s, scope_s_div / 100)
        if not (abs(actual_start_s - start_s) <= tolerance_s
                and abs(actual_stop_s - stop_s) <= tolerance_s
                and delta_s > 0
                and abs(delta_s - abs(actual_stop_s - actual_start_s)) <= 2 * tolerance_s):
            raise RuntimeError("示波器游标读回与测量边界不一致，请核对时基和缩放")
        return delta_s

    def dds_function(self, folder, mixed):
        from zwdx_apxi.device import CARD_TYPES

        folder = self.module_folder("DDS", folder)
        with self.bench("scope") as (apxi, instruments):
            scope = instruments.get("scope")
            for label, card in self.rf_cards(apxi, "DDS"):
                card_folder = folder if card.name == self.cfg["cards"]["dds"] else f"{folder}/{label}"
                cfg = self.cfg["dds_pulses"]
                board_type = CARD_TYPES[card.card_type][0]
                if mixed:
                    # 第 142 格的 DDS-Lite 序列按真实样点寻址，下载和播放均不手动除以 8。
                    cfg = cfg.copy()
                    if board_type == "dds_lite":
                        cfg["sample_rate_hz"] = 1e9
                    if cfg.get("mixed_sequence") is not None:
                        cfg["mixed_sequence"] = [
                            row[board_type] if isinstance(row, dict) else row for row in cfg["mixed_sequence"]
                        ]
                params, wave = dds_sequence(cfg, mixed)
                windows = []
                if mixed:
                    total_s, windows = mixed_timing(params, cfg["sample_rate_hz"])
                    print(f"{card.name} · {cfg['sample_rate_hz']/1e9:g} GS/s · "
                          f"AWG {len(wave) if wave is not None else 0} 点 · 序列总长 {total_s*1e6:.3f} µs")
                channel = self.cfg["dds_pulse_channel"]
                source = self.cfg["scope"]["inputs"][0]
                output_channels = self.rf_channels("DDS", cfg.get("output_channels", (channel,)))
                if not self.commands_only and channel not in output_channels:
                    raise ValueError("接示波器的 DDS 通道须包含在序列输出通道中")
                selected = [ch - 1 for ch in output_channels]
                if not self.commands_only:
                    self.ready(f"{label}（{card.name}）CH{channel} → 示波器 CH{source}，50 Ω 终端。")
                    scope_s_div = cfg.get("mixed_scope_s_div", 200e-9) if mixed else cfg["scope_s_div"]
                    if mixed and board_type == "dds_lite":
                        available_div = 10 * (1 - self.cfg["scope"]["trigger_position_pct"] / 100)
                        if available_div <= 0 or scope_s_div <= 0:
                            raise ValueError("请检查时基和触发位置")
                        required = total_s * 1.05 / available_div
                        if required > scope_s_div:
                            from math import floor, log10
                            unit = 10 ** floor(log10(required))
                            scope_s_div = next(x * unit for x in (1, 2, 5, 10) if x * unit >= required)
                        print(f"示波器时基 {scope_s_div * 1e9:g} ns/格")
                    self.configure_scope(scope, {source: f"DDS CH{channel}"}, scope_s_div, cfg["scope_v_div"], 50)
                with self.output(card, "DDS"):
                    if mixed:
                        timer = self.card(apxi, "timer")
                    apply(card.open, selected)
                    if wave is None:
                        apply(card.freqch_close, selected)
                    apply(card.freqch_open, selected)
                    if wave is not None:
                        if board_type == "dds_lite" and len(wave) < 524288:
                            import numpy as np
                            # 台架对照：只补零覆盖下载区末尾，避免残留包络。播放表仍使用有效点地址。
                            wave = np.pad(wave, (0, min(len(wave), 524288 - len(wave))))
                        apply(card.config_awg, selected, wave, wave_start_point=0, wave_end_point=len(wave),
                              delay_time=0, play_contine=False)
                    apply(card.freqch_trigger_enable, selected)
                    apply(card.config_sequence, selected, params_table=params, play_table=list(range(len(params))))
                    fire = (lambda: self.fire_timer(timer, card)) if mixed else (lambda: apply(card.trigger))
                    if self.commands_only:
                        fire()
                        self.manual_point(card, f"{'DDS 内置 AWG 序列' if mixed else 'DDS 序列'} · {len(params)} 段 · CH {output_channels}")
                        continue
                    scope_source = f"CH{source}"
                    self.scope_single(scope, scope_source, cfg["trigger_v"], fire)
                    if params[0].get("start_amp"):
                        time_s, voltage_v = self.scope_waveform(scope, scope_source)
                    if mixed:
                        types = ["AWG" if row["type"] == 0xFF else "DDS" if row["start_amp"] else "ZERO"
                                 for row in params]
                        name = ("DDS1_AWG1_DDS2" if types == ["DDS", "AWG", "DDS", "ZERO"]
                                else "_".join(types))
                    else:
                        name = "_".join(f"{row['start_freq']:g}MHz_{row['duration_time'] * 1000:g}ns"
                                        for row in params)
                    if len(name) > 100:
                        name = f"序列_{len(params)}段"
                    path = self.path(card_folder, f"CH{channel}_{name}")
                    if not params[0].get("start_amp"):
                        self.scope_screenshot(scope, path)
                        print(f"{folder} CH{channel} · 首段为 AWG 或静默，跳过 DDS 时长测量")
                        continue
                    first_mhz = params[0]["start_freq"]
                    first_us = params[0]["duration_time"]
                    origin_s = 0.0  # 首段边界未识别时以示波器触发点估算
                    try:
                        start_s, stop_s = dds_pulse_edges(time_s, voltage_v, first_mhz * 1e6, cfg["trigger_v"])
                    except ValueError as error:
                        result = f"未测出时长（{error}）"
                    else:
                        origin_s = start_s
                        sample_step_s = time_s[1] - time_s[0]
                        delta_s = self.dds_pulse_cursor_delta(scope, scope_source, sample_step_s, start_s, stop_s, scope_s_div)
                        measured_ns = delta_s * 1e9
                        target_ns = first_us * 1e3
                        result = f"设定 {target_ns:g} ns，实测 Δt ≈ {measured_ns:.1f} ns（差值 {measured_ns - target_ns:+.1f} ns）"
                    self.scope_screenshot(scope, path)
                    print(f"{folder} CH{channel} · {first_mhz:g} MHz · {result}")
                    if windows:
                        report_post_awg(time_s, voltage_v, windows, origin_s)

    @staticmethod
    def program_ldc(card, channels, segments):
        selected = [ch - 1 for ch in channels]
        apply(card.open, selected)
        apply(card.trigger_disable, selected)
        apply(card.config_sequence, selected, params_table=segments, play_table=list(range(len(segments))))
        apply(card.trigger_enable, selected)

    def ldc_dc(self, card, channels, voltage):
        self.program_ldc(card, channels, [ldc_segment(voltage, voltage, 0.1, 1000, 0)])
        apply(card.trigger)
        sleep(self.cfg["dc_settle_s"])

    def ldc_range(self, folder):
        import numpy as np

        folder = self.module_folder("LDC", folder)
        with self.bench("scope") as (apxi, instruments):
            card, scope = self.card(apxi, "ldc"), instruments.get("scope")
            cfg = self.cfg["scope"]
            source = cfg["inputs"][0]
            for channel in self.cfg["ldc_channels"]:
                if not self.commands_only:
                    self.ready(f"LDC CH{channel} → 示波器 CH{source}，高阻。")
                    self.configure_scope(scope, {source: f"LDC CH{channel}"}, cfg["dc_s_div"], cfg["dc_v_div"])
                    scope.measure.configure(1, "MEAN", f"CH{source}")
                with self.output(card, "LDC"):
                    for voltage in self.cfg["ldc_test_voltages"]:
                        self.ldc_dc(card, [channel], voltage)
                        if self.commands_only:
                            self.manual_point(card, f"CH{channel} · {voltage:+g} V")
                            continue
                        self.scope_continuous(scope)
                        _, values = self.scope_waveform(scope, f"CH{source}")
                        path = self.path(folder, f"CH{channel}_{voltage:+g}V")
                        path = self.scope_screenshot(scope, path)
                        self.record(path, set_v=voltage, measured_v=float(np.mean(values)))

    def scope_connections(self, name, channels):
        inputs = self.cfg["scope"]["inputs"][:len(channels)]
        if len(inputs) != len(channels) or len(set(inputs)) != len(inputs):
            raise ValueError("示波器通道映射不足或重复，请核对本测试单元中填写的通道")
        links = dict(zip(inputs, (f"{name} CH{ch}" for ch in channels)))
        return links, ", ".join(f"{dut} → 示波器 CH{sc}" for sc, dut in links.items())

    def ldc_ramp(self, folder):
        folder = self.module_folder("LDC", folder)
        with self.bench("scope") as (apxi, instruments):
            card, scope = self.card(apxi, "ldc"), instruments.get("scope")
            cfg = self.cfg["ldc_ramp"]
            if not self.commands_only:
                inputs, description = self.scope_connections("LDC", cfg["channels"])
                self.ready(description + "。各路高阻输入。")
                scope_v_div = self.cfg["scope"]["dc_v_div"]
                spacing_div = cfg.get("scope_spacing_v", 0) / scope_v_div
                center_index = (len(inputs) - 1) / 2
                positions_div = {scope_input: (center_index - index) * spacing_div
                                 for index, scope_input in enumerate(inputs)}
                self.configure_scope(scope, inputs, cfg["scope_s_div"], scope_v_div,
                                     positions_div=positions_div)
            with self.output(card, "LDC"):
                self.program_ldc(card, cfg["channels"], [ldc_segment(*segment) for segment in cfg["segments"]])
                if self.commands_only:
                    apply(card.trigger)
                    self.manual_point(card, f"Ramp · CH {cfg['channels']}")
                    return
                self.scope_single(scope, f"CH{next(iter(inputs))}", cfg["trigger_v"], lambda: apply(card.trigger))
                self.scope_screenshot(scope, self.path(folder, "线性和指数Ramp_" + "_".join(f"CH{ch}" for ch in cfg["channels"])))

    def ldc_noise(self, folder, baseband):
        import numpy as np

        folder = self.module_folder("LDC", folder)
        with self.bench("phase" if baseband else "dmm") as (apxi, instruments):
            card = self.card(apxi, "ldc")
            cfg = self.cfg["ldc_noise"]
            if baseband:
                for channel in cfg["baseband_channels"]:
                    if not self.commands_only:
                        self.ready(f"LDC CH{channel} → 相噪仪基带 ABB 输入，确认零伏量程和终端。")
                    with self.output(card, "LDC"):
                        self.ldc_dc(card, [channel], 0)
                        if self.commands_only:
                            self.manual_point(card, f"CH{channel} · 0 V")
                            continue
                        for rbw, corr in self.cfg["noise_modes"]:
                            path = self.path(folder, f"CH{channel}_0V_RBW{rbw:g}pct_CORR{corr}")
                            self.noise_screenshot(instruments["phase"], path, rbw, corr)
                return
            channel = cfg["time_channel"]
            if not self.commands_only:
                self.ready(f"LDC CH{channel} → 3458A DCV 输入，确认有效校准和量程。")
            with self.output(card, "LDC"):
                self.ldc_dc(card, [channel], cfg["time_voltage_v"])
                if self.commands_only:
                    self.manual_point(card, f"CH{channel} · {cfg['time_voltage_v']:+g} V")
                    return
                raw = instruments["dmm"].contRead("DIG", cfg["nplc"], cfg["samples"], cfg["dmm_range_v"])
            data = [float(value) for value in re.split(r"[,\s]+", raw.strip()) if value]
            if len(data) != cfg["samples"] or not np.isfinite(data).all() or max(map(abs, data)) > cfg["dmm_range_v"] * 1.2:
                raise RuntimeError("3458A 样本数量不符、溢出或读数无效")
            path = self.path(folder, f"CH{channel}_{cfg['nplc']:g}PLC_{cfg['samples']}点")
            mean_v, vpp_v = np.mean(data), float(np.ptp(data))
            from matplotlib import pyplot as plt
            fig, ax = plt.subplots(figsize=(9, 4), layout="constrained")
            try:
                ax.plot(range(1, len(data) + 1), (data - mean_v) * 1e6)
                ax.set(title=f"LDC CH{channel} / 3458A / {cfg['nplc']:g} PLC / Vpp {vpp_v * 1e6:.3f} uV",
                       xlabel="Reading number", ylabel="Voltage relative to mean (uV)")
                ax.grid(alpha=0.3)
                path = save_figure_png(fig, path)
            finally:
                plt.close(fig)
            self.record(path, vpp_v=vpp_v)

    @staticmethod
    def sync_positions_div(links, monitor_input, cfg, scale_v):
        """按电压基线换算三路示波器位置，Timer 监视线仍按格值定位。"""
        if "scope_base_v" not in cfg:
            positions_div = dict(zip(links, cfg.get("scope_positions_div", ())))
        else:
            base_v = cfg["scope_base_v"]
            spacing_v = cfg["scope_spacing_v"]
            positions_div = {channel: (base_v - spacing_v * index) / scale_v
                             for index, channel in enumerate(links)}
            if max(abs(position) for position in positions_div.values()) > 8:
                raise ValueError(f"第一路基线 {base_v:g} V、间距 {spacing_v:g} V 超出示波器 ±8 格，"
                                 "请加大 Shell15 的 ldc_sync_scope_v_div")
        if monitor_input is not None:
            positions_div[monitor_input] = cfg.get("monitor_position_div", 0)
        return positions_div

    def synchronized_outputs(self, folder, kind):
        folder = self.module_folder(kind, folder)
        cfg = self.cfg["ldc_sync" if kind == "LDC" else "ttl_sync"]
        channels = cfg["channels"]
        with self.bench("scope") as (apxi, instruments):
            card, timer, scope = self.card(apxi, kind.lower()), self.card(apxi, "timer"), instruments.get("scope")
            monitor_slot = cfg.get("monitor_slot") if kind == "LDC" else None
            monitor_input = cfg.get("monitor_scope_input") if kind == "LDC" else None
            if monitor_slot is not None and (type(monitor_slot) is not int or monitor_slot not in range(2, 19)
                                             or monitor_slot in (10, card.slot)):
                raise ValueError(f"Timer 监视槽须填 2–18，跳过槽 10 和 LDC 实际槽 {card.slot}")
            if not self.commands_only:
                links, description = self.scope_connections(kind, channels)
                display_links = links.copy()
                input_terminations = {}
                trigger_input = next(iter(links))
                if monitor_input is not None:
                    if (monitor_slot is None or type(monitor_input) is not int or monitor_input not in range(1, 5)
                            or monitor_input in links):
                        raise ValueError("Timer 监视线须有监视槽，并接到独立的示波器 CH1–CH4")
                    display_links[monitor_input] = "Timer Trigger"
                    input_terminations[monitor_input] = cfg.get("monitor_termination_ohm", 1e6)
                    description += (f"，Timer 监视输出 → 示波器 CH{monitor_input}"
                                    f"（{input_terminations[monitor_input]:g} Ω）")
                    trigger_input = monitor_input
            loads = (cfg["voltage_and_termination"] if kind == "TTL"
                     else [(None, cfg.get("termination_ohm", 1e6))])
            for voltage, termination in loads:
                voltage_label = f"{voltage:g}V_" if voltage is not None else ""
                slots_text = str(card.slot) if monitor_slot is None else f"{monitor_slot}、{card.slot}"
                if not self.commands_only:
                    self.ready(f"{description}。{voltage_label.replace('_', ' ')}终端 {termination:g} Ω，Timer 触发面板槽 {slots_text}。")
                    scale_v = cfg["scope_v_div_by_load"][termination] if "scope_v_div_by_load" in cfg else cfg["scope_v_div"]
                    edge_v = cfg["trigger_v_by_load"][termination] if "trigger_v_by_load" in cfg else cfg["trigger_v"]
                    scope_trigger_v = cfg["monitor_trigger_v"] if monitor_input is not None else edge_v
                    positions_div = self.sync_positions_div(display_links, monitor_input, cfg, scale_v)
                    self.configure_scope(scope, display_links, cfg["scope_s_div"], scale_v, termination,
                                         positions_div=positions_div, input_terminations=input_terminations)
                with self.timer_monitor_route(timer, monitor_slot), self.output(card, kind):
                    if kind == "LDC":
                        segments = [ldc_segment(*segment) for segment in cfg["segments"]]
                        self.program_ldc(card, channels, segments)
                    else:
                        self.program_ttl(card, channels, voltage, cfg["width_ns"], cfg["pulses"])
                    for attempt in range(1, cfg["shots"] + 1):
                        if self.commands_only:
                            self.fire_timer(timer, card, monitor_slot)
                            self.manual_point(card, f"{voltage_label}CH {channels} · 同步触发槽 {slots_text} · 第 {attempt} 次")
                            continue
                        self.scope_single(scope, f"CH{trigger_input}", scope_trigger_v,
                                          lambda: self.fire_timer(timer, card, monitor_slot))
                        path = self.path(folder, f"{voltage_label}{termination:g}ohm_第{attempt:02d}次")
                        path = self.scope_screenshot(scope, path)
                        edges = {}
                        for index, label in links.items():
                            time_s, voltage_v = self.scope_waveform(scope, f"CH{index}")
                            transitions = rising_edges(time_s, voltage_v, edge_v)
                            if not len(transitions):
                                raise RuntimeError(f"{label} 没有采到上升沿")
                            edges[label] = float(transitions[0])
                        self.record(path, skew_s=max(edges.values()) - min(edges.values()))

    @staticmethod
    def program_ttl(card, channels, voltage, width_ns, pulses):
        selected = [ch - 1 for ch in channels]
        width_us = width_ns / 1000
        apply(card.set_output_voltage, voltage)
        params = [dict(repeat_num=pulses, low_width=width_us, high_width=width_us,
                       duration_time=2 * width_us * pulses, delay=0)]
        apply(card.config_sequence, selected, params_table=params, play_table=[0])
        apply(card.trigger_enable, selected)

    def ttl_isolation(self, folder):
        if self.commands_only:
            print("TTL 隔离地仅使用万用表测量，无板卡指令，已跳过。")
            return
        from matplotlib import pyplot as plt

        # 隔离电阻须在 DUT 断电时测量，这一科目单独连接万用表。
        folder = self.module_folder("TTL", folder)
        cfg = self.cfg["ttl_isolation"]
        self.ready(f"APXI 断电并解除外部接地回路。按图纸确认测试点：{cfg['test_points']}。接好 3458A Ω 输入。")
        instrument, identity = self.open_instrument("dmm")
        with ExitStack() as stack:
            stack.callback(instrument.close)
            instrument_id = identity()
            if "3458A" not in instrument_id.upper():
                raise RuntimeError(f"万用表型号不符：{instrument_id}")
            instrument.write(f"FUNC OHM;RANGE {cfg['range_ohm']};NPLC {cfg['nplc']};NRDGS 1,AUTO;"
                             "TRIG AUTO;OFORMAT ASCII;MEM OFF;END ON;TARM HOLD")
            try:
                instrument.write("TARM SGL,1")
                reading = float(instrument.read().strip())
            finally:
                instrument.write("TARM HOLD")
        import numpy as np

        if not np.isfinite(reading) or reading < 0:
            raise RuntimeError(f"隔离电阻读数无效：{reading}")
        indication = f"> {cfg['range_ohm']:g} ohm (overrange)" if reading >= 1e30 else f"{reading:.6g} ohm"
        path = self.path(folder, "隔离地_电阻读数")
        fig = plt.figure(figsize=(9, 2.8))
        try:
            fig.text(0.06, 0.72, "TTL isolation ground resistance", fontsize=18)
            fig.text(0.06, 0.45, f"3458A reading: {indication}", fontsize=14)
            fig.text(0.06, 0.18, cfg["test_points"], fontsize=11, fontfamily=cfg["plot_font"])
            path = save_figure_png(fig, path)
        finally:
            plt.close(fig)
        self.record(path, indication=indication)

    def ttl_waveforms(self, folder, test):
        import numpy as np

        folder = self.module_folder("TTL", folder)
        with self.bench("scope") as (apxi, instruments):
            card, scope = self.card(apxi, "ttl"), instruments.get("scope")
            cfg = self.cfg[f"ttl_{test}"]
            source = self.cfg["scope"]["inputs"][0]
            for channel in cfg["channels"]:
                if not self.commands_only:
                    self.ready(f"TTL CH{channel} → 示波器 CH{source}，终端 {cfg['termination_ohm']:g} Ω。")
                for voltage in cfg["voltages_v"]:
                    for width_ns in cfg["widths_ns"]:
                        if not self.commands_only:
                            if test == "pulse" and "scope_s_div_by_width" in cfg:
                                scope_div = cfg["scope_s_div_by_width"][width_ns]
                            elif "scope_s_div" in cfg:
                                scope_div = cfg["scope_s_div"]
                            else:
                                scope_div = 2 * width_ns * 1e-9 * cfg["display_cycles"] / 10
                            threshold_v = cfg.get("trigger_v", voltage / 2)
                            self.configure_scope(scope, {source: f"TTL CH{channel}"}, scope_div, cfg["scope_v_div"], cfg["termination_ohm"])
                            if test == "jitter":
                                scope.measure.configure(1, "PERIOD", f"CH{source}")
                                scope.measure.set_statistics_mode("ALL")
                                scope.measure.clear_statistics()
                            else:
                                scope.measure.configure(1, "HIGH", f"CH{source}")
                                scope.measure.configure(2, "LOW", f"CH{source}")
                        with self.output(card, "TTL"):
                            self.program_ttl(card, [channel], voltage, width_ns, cfg["pulses"])
                            if self.commands_only:
                                apply(card.trigger)
                                self.manual_point(card, f"CH{channel} · {voltage:g} V · {width_ns:g} ns · {cfg['pulses']} 周期")
                                continue
                            def fire():
                                apply(card.trigger)

                            if test == "level":
                                self.scope_single(scope, f"CH{source}", threshold_v, fire)
                                _, values = self.scope_waveform(scope, f"CH{source}")
                                path = self.path(folder, f"CH{channel}_{voltage:g}V")
                                path = self.scope_screenshot(scope, path)
                                self.record(path, high_v=float(np.percentile(values, 95)))
                                if voltage == cfg["voltages_v"][-1] and "low_scope_s_div" in cfg:
                                    scope.horizontal.scale = cfg["low_scope_s_div"]
                                    self.scope_single(scope, f"CH{source}", cfg.get("low_trigger_v", threshold_v), fire)
                                    _, values = self.scope_waveform(scope, f"CH{source}")
                                    path = self.path(folder, f"CH{channel}_0V低电平")
                                    path = self.scope_screenshot(scope, path)
                                    self.record(path, low_v=float(np.percentile(values, 5)), max_low_v=cfg["max_low_v"])
                                continue

                            periods = []
                            for _ in range(cfg.get("captures", 1)):
                                self.scope_single(scope, f"CH{source}", threshold_v, fire)
                                time_s, values = self.scope_waveform(scope, f"CH{source}")
                                edges = rising_edges(time_s, values, threshold_v)
                                periods.extend(np.diff(edges))
                            if not periods or (test == "jitter" and len(periods) < 2):
                                raise RuntimeError("未采到完整 TTL 周期")
                            name = f"CH{channel}_{voltage:g}V_{width_ns:g}ns"
                            path = self.scope_screenshot(scope, self.path(folder, name))
                            if test == "pulse":
                                self.record(path, pulses=len(edges), period_mean_ns=float(np.mean(periods) * 1e9))
                                if len(edges) != cfg["pulses"]:
                                    raise RuntimeError(f"截图已保存，期望 {cfg['pulses']} 个脉冲，实际 {len(edges)} 个。核对时基、输出及触发电平。")
                                detail_s_div = cfg.get("detail_s_div_by_width", {}).get(width_ns)
                                if detail_s_div is not None:
                                    scope.horizontal.scale = detail_s_div
                                    self.scope_single(scope, f"CH{source}", threshold_v, fire)
                                    detail_path = self.path(folder, f"{name}_脉冲局部")
                                    self.scope_screenshot(scope, detail_path)
                            else:
                                self.record(path, period_jitter_rms_ps=float(np.std(periods, ddof=1) * 1e12),
                                            target_ps=cfg["target_ps"], scope_sample_interval_ps=float((time_s[1] - time_s[0]) * 1e12))

    def adc_range(self, folder):
        import numpy as np
        from matplotlib import pyplot as plt

        folder = self.module_folder("ADC", folder)
        cfg = self.cfg["adc"]
        mapping = cfg["adc_to_ldc"]
        with self.bench() as (apxi, _):
            adc, ldc = self.card(apxi, "adc"), self.card(apxi, "ldc")
            channels = list(mapping)
            self.ready("按本测试单元的 adc_to_ldc 完成 LDC → ADC 一一接线并连接共地。")
            for range_v, input_v in cfg["range_and_input_v"]:
                with self.output(ldc, "LDC"):
                    apply(adc.set_input_range, range_v)
                    self.ldc_dc(ldc, list(mapping.values()), input_v)
                    if self.commands_only:
                        self.manual_point(adc, f"量程 ±{range_v:g} V · LDC {input_v:+g} V")
                        continue
                    measured = adc.get_voltage([ch - 1 for ch in channels])
                if not measured or set(measured) != {ch - 1 for ch in channels} or not np.isfinite(list(measured.values())).all():
                    raise RuntimeError("ADC 通道回读不完整或无效")
                path = self.path(folder, f"量程±{range_v:g}V_输入{input_v:+g}V")
                readings = [measured[ch - 1] for ch in channels]
                fig, (ax, table) = plt.subplots(2, 1, figsize=(12, 6), height_ratios=[2, 1], layout="constrained")
                try:
                    ax.plot(channels, (np.array(readings) - input_v) * 1e3, "o-")
                    ax.axhline(0, color="0.5", linestyle="--")
                    ax.set(title=f"ADC +/-{range_v:g} V, applied {input_v:+g} V", ylabel="Reading minus set point (mV)", xticks=channels)
                    table.axis("off")
                    rows = [[f"CH{ch}: {voltage:.6f} V" for ch, voltage in zip(channels[i:i+8], readings[i:i+8])]
                            for i in range(0, len(channels), 8)]
                    table.table(cellText=[row + [""] * (8 - len(row)) for row in rows], loc="center")
                    path = save_figure_png(fig, path)
                finally:
                    plt.close(fig)
                error_mv = (np.asarray(readings) - input_v) * 1e3
                worst = int(np.argmax(abs(error_mv)))
                self.record(path, channel=channels[worst], max_abs_error_mv=float(abs(error_mv[worst])))

    @staticmethod
    def wait_value(read, predicate, timeout_s, description):
        deadline = monotonic() + timeout_s
        while True:
            value = read()
            if value is None:
                raise RuntimeError(f"{description}：寄存器读取失败")
            if predicate(value):
                return value
            if monotonic() >= deadline:
                raise TimeoutError(f"{description}：超时，最后读数 {value}")
            sleep(0.1)

    def camera_capture(self, folder):
        folder = self.module_folder("Camera", folder)
        cfg = self.cfg["camera"]
        with self.bench() as (apxi, _):
            camera = self.card(apxi, "camera")
            if camera.card_type != 0x0B or (cfg["width"], cfg["height"]) != (4096, 2304):
                raise ValueError("当前相机流程适用标准 Notebook 的 CXP V3R1 4096×2304 配置")
            self.ready(f"确认 {camera.name} 为 CXP V3R1，滨松相机已连接并完成照明。"
                       + ("本步会复位相机卡并初始化。" if cfg["initialize"] else "相机和 DMA 已初始化，使用现有配置。"))

            def read(word):
                return camera.read_reg(word * 4)

            def write(word, value):
                apply(camera.write_reg, word * 4, value)

            original_trigger_mode = None
            try:
                if cfg["initialize"]:
                    write(0x00FF, 1)
                    sleep(0.1)
                    write(0x00FF, 0)
                    write(0x001C, cfg["frame_stride_bytes"])
                    write(0x002C, cfg["result_offset_bytes"])
                    write(0x0045, 1)
                    write(0x0045, 0)
                    write(0x0008, 0x1F)
                    write(camera.BRAM_REG_CFG_MODE, camera.BRAM_REG_CFG_MODE_MANUAL)
                    write(camera.BRAM_REG_CFG_EXIT_FLAG, camera.BRAM_REG_CFG_EXIT_FLAG_CLEAR)
                    write(camera.MB_CXP_CAM_CFG_SATTE_CTRL, 2)
                    # 使用标准 Notebook 中的 SDK 例程配置 DMA 和滨松寄存器。
                    camera.start_dma_burst(cfg["width"], cfg["height"])
                    status = camera.cam_hamamatsu_init({
                        "CAM_SUBARRAY_H_POS_REG": 0, "CAM_SUBARRAY_H_SIZE_REG": cfg["width"],
                        "CAM_SUBARRAY_V_POS_REG": 0, "CAM_SUBARRAY_V_SIZE_REG": cfg["height"],
                        "CAM_GLOBAL_RESET_MODE_REG": camera.GLOBAL_RESET_ON,
                        "CAM_EXP2_SET_REG": cfg["exposure_steps"],
                    })
                    if status != 0:
                        raise RuntimeError(f"相机初始化返回 {status}")
                    write(camera.BRAM_REG_CFG_EXIT_FLAG, camera.BRAM_REG_CFG_EXIT_FLAG_SET)
                    self.wait_value(lambda: read(camera.MB_CXP_CAM_CFG_SATTE_LABLE), lambda value: value == 2,
                                    cfg["timeout_s"], "相机参数配置")
                    write(camera.MB_CXP_CAM_CFG_SATTE_CTRL, 3)
                stride = read(0x001C)
                if stride != cfg["frame_stride_bytes"] or stride < cfg["width"] * cfg["height"] * 2:
                    raise RuntimeError(f"相机帧地址步长与固定参数不符：{stride}")
                baseline = read(0x0124)
                original_trigger_mode = read(0x00FD)
                if baseline is None or original_trigger_mode is None:
                    raise RuntimeError("读不到相机帧计数或触发模式")
                write(0x00FD, 1)
                write(0x00FE, 1)
                write(0x00FE, 0)
                if self.commands_only:
                    print(f"{camera.name} 已发送软触发，跳过图像读取和保存。")
                    return
                frame = self.wait_value(lambda: read(0x0124), lambda value: value > baseline,
                                        cfg["timeout_s"], "软触发后等待新图像")
                if frame != baseline + 1:
                    raise RuntimeError(f"一次软触发取得 {frame - baseline} 帧，请检查外部触发和相机状态")
                size = cfg["width"] * cfg["height"] * 2
                raw = camera.read_data((frame - 1) * stride, size)
                if raw is None or len(raw) != size:
                    raise RuntimeError("相机图像数据不完整")
            finally:
                if original_trigger_mode is not None:
                    write(0x00FE, 0)
                    write(0x00FD, original_trigger_mode)
            import numpy as np
            from matplotlib import pyplot as plt
            from zwdx_apxi.cards.camera_image import swap_16bit_pairs_bytes

            image = np.frombuffer(swap_16bit_pairs_bytes(raw), dtype=">u2").astype(np.uint16)
            image = image.reshape(cfg["height"], cfg["width"])
            path = self.path(folder, f"{camera.name}_实际采集_{cfg['width']}x{cfg['height']}_报告图")
            fig, ax = plt.subplots(figsize=(11, 6), layout="constrained")
            try:
                frame_display = ax.imshow(image, cmap="gray", interpolation="nearest")
                ax.set_title("16-bit Grayscale Image")
                ax.set_axis_off()
                fig.colorbar(frame_display, ax=ax, label="Pixel value")
                path = save_figure_png(fig, path)
            finally:
                plt.close(fig)
            self.record(path, acquired_frame=frame, minimum=int(image.min()), maximum=int(image.max()))

    def timer_clock(self, folder):
        if self.commands_only:
            print("Timer 外时钟为上电输出，标称频率只用于测量。本格没有板卡指令，已跳过仪器连接。")
            return
        import numpy as np

        folder = self.module_folder("Timer", folder)
        cfg = self.cfg["timer_clock"]
        nominal_hz = cfg["nominal_hz"]
        first, second = self.cfg["scope"]["inputs"][:2]
        with self.bench("scope", "fpl") as (apxi, instruments):
            self.card(apxi, "timer")
            scope, analyzer = instruments["scope"], instruments["fpl"]
            self.configure_scope(scope, {first: f"Timer CH{cfg['level_in']} input", second: f"Timer CH{cfg['sync_out']} sync"},
                                 cfg["sync_scope_s_div"], cfg["scope_v_div"], cfg["scope_termination_ohm"])
            self.ready(f"示波器 CH{first} 观察 Timer CH{cfg['level_in']} 输入，CH{second} 观察 CH{cfg['sync_out']}。"
                       "用分路观察输入和同步输出，保持重复同步信号供示波器采集。")
            scope.trigger.set_edge(source=f"CH{second}", level=cfg["edge_v"])
            self.scope_continuous(scope)
            self.scope_screenshot(scope, self.path(folder, f"Timer_CH{cfg['level_in']}输入_CH{cfg['sync_out']}同步"))
            self.ready(f"Timer CH{cfg['clock_out']} → 频谱仪，确认 50 Ω 输入。")
            if "spectrum_profile" in cfg:
                self.configure_report_spectrum(analyzer, cfg["spectrum_profile"])
            else:
                half_span = cfg["spectrum_span_hz"] / 2
                self.configure_spectrum(analyzer, nominal_hz - half_span, nominal_hz + half_span, cfg["spectrum_rbw_hz"],
                                        sweep_s=self.cfg["spectrum"].get("sweep_s"))
            x, y = self.spectrum_trace(analyzer)
            search_hz = float(np.median(np.diff(x))) * 1.01
            candidates = np.flatnonzero(abs(x - nominal_hz) <= search_hz)
            threshold = np.median(y) + self.cfg["spectrum"]["peak_above_floor_db"]
            if not len(candidates) or np.max(y[candidates]) < threshold:
                raise RuntimeError("Timer 输出在标称频率附近未检出有效基波")
            peak = candidates[np.argmax(y[candidates])]
            peaks = np.flatnonzero((y[1:-1] > y[:-2]) & (y[1:-1] >= y[2:])) + 1
            others = [index for index in peaks if abs(x[index] - x[peak]) > search_hz and y[index] >= threshold]
            strongest = sorted(others, key=lambda index: y[index], reverse=True)[:6]
            self.markers(analyzer, [x[index] for index in [peak, *strongest]])
            analyzer.write("CALC:MARK1:COUN ON")
            try:
                analyzer.RunOnceSweep()
                measured_hz = float(analyzer.query("CALC:MARK1:COUN:FREQ?"))
                check_scpi(analyzer.query)
                if not abs(measured_hz - nominal_hz) <= search_hz:
                    raise RuntimeError(f"Timer 计数器读数越界：{measured_hz}")
                path = self.path(folder, f"Timer_CH{cfg['clock_out']}_输出频率")
                path = rs_screenshot(analyzer.inst, path)
                reference_hz = cfg["measured_reference_hz"]
                self.record(path, measured_hz=measured_hz, nominal_hz=nominal_hz, measured_reference_hz=reference_hz,
                            error_to_nominal_ppm=(measured_hz / nominal_hz - 1) * 1e6,
                            error_to_measured_reference_ppm=None if reference_hz is None else (measured_hz / reference_hz - 1) * 1e6)
            finally:
                analyzer.write("CALC:MARK1:COUN OFF")
        self.ready(f"断电后把外部时钟接入 Timer CH{cfg['reference_in']}。上电并确认锁定。"
                   f"Timer CH{cfg['clock_out']} → 示波器 CH{first}，参考分路 → 示波器 CH{second}。"
                   "核对两路电平和端接。")
        with self.bench("scope") as (apxi, instruments):
            self.card(apxi, "timer")
            scope = instruments["scope"]
            self.configure_scope(scope, {first: f"Timer CH{cfg['clock_out']}", second: "External reference"},
                                 cfg["clock_scope_s_div"], cfg["scope_v_div"], cfg["scope_termination_ohm"])
            scope.trigger.set_edge(source=f"CH{second}", level=cfg["reference_edge_v"])
            for shot in range(1, cfg["shots"] + 1):
                path = self.path(folder, f"Timer_CH{cfg['clock_out']}_与外参考_第{shot:02d}次")
                if "validation_scope_s_div" in cfg:
                    scope.horizontal.scale = cfg["clock_scope_s_div"]
                    self.scope_continuous(scope)
                    path = self.scope_screenshot(scope, path)
                    scope.horizontal.scale = cfg["validation_scope_s_div"]
                self.scope_continuous(scope)
                signals = [self.scope_waveform(scope, f"CH{ch}") for ch in (first, second)]
                output_edges, reference_edges = [rising_edges(t, v, level) for (t, v), level in
                                                 zip(signals, (cfg.get("clock_edge_v", cfg["edge_v"]), cfg["reference_edge_v"]))]
                period = 1 / nominal_hz
                if min(len(output_edges), len(reference_edges)) < cfg["minimum_edges"]:
                    raise RuntimeError("Timer 或参考边沿不足，无法检查周期滑步")
                start = max(output_edges[0], reference_edges[0]) + period
                stop = min(output_edges[-1], reference_edges[-1]) - period
                output_edges = output_edges[(output_edges >= start) & (output_edges <= stop)]
                reference_edges = reference_edges[(reference_edges >= start - period) & (reference_edges <= stop + period)]
                matches = np.clip(np.searchsorted(reference_edges, output_edges), 1, len(reference_edges) - 1)
                left = matches - 1
                nearest = np.where(abs(output_edges - reference_edges[matches]) < abs(output_edges - reference_edges[left]), matches, left)
                phase_s = output_edges - reference_edges[nearest]
                slips = int(np.count_nonzero(np.diff(nearest) != 1))
                ref_anomalies = int(np.count_nonzero(abs(np.diff(reference_edges) - period) > period / 2))
                out_anomalies = int(np.count_nonzero(abs(np.diff(output_edges) - period) > period / 2))
                if "validation_scope_s_div" not in cfg:
                    path = self.scope_screenshot(scope, path)
                self.record(path, matched_output_edges=len(output_edges), capture_window_s=float(stop - start),
                            phase_peak_to_peak_s=float(np.ptp(phase_s)), candidate_cycle_slips=slips,
                            reference_period_anomalies=ref_anomalies, output_period_anomalies=out_anomalies)
