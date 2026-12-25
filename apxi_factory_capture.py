"""APXI 出厂测试的仪器控制和截图，由 Notebook 传入接线和固定参数。"""

import csv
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


def single_tone_amplitude(amplitude, *, dbfs=None, dbm=None, full_scale_dbm=None):
    """单音输出按满幅相对功率或实测满幅功率换算，未设置时沿用原幅度。"""
    from math import isfinite

    def valid(x):
        return type(x) in (int, float) and isfinite(x)

    if dbm is not None:
        if dbfs is not None or not valid(dbm) or not valid(full_scale_dbm):
            raise ValueError("按 dBm 设置时，请填写目标和实测满幅功率，并将 power_dbfs 设为 None")
        dbfs = dbm - full_scale_dbm
    if dbfs is None:
        if not valid(amplitude) or not 0 <= amplitude <= 1:
            raise ValueError("rf_amplitude 须为 0～1 的有限数值")
        return amplitude
    if not valid(dbfs) or dbfs > 0:
        raise ValueError("单音功率不能超过满幅，请填写有限的非正 dBFS 或不超过满幅的 dBm")
    value = 10 ** (dbfs / 20)
    if value == 0:
        raise ValueError("单音功率过低，换算后的幅度已下溢")
    return value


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
            amp = cfg.get("amplitude", 1) if kind == "DDS" else 0
            phase = cfg.get("phase_deg", 10)
            if not 0 <= amp <= 1 or not 0 <= phase <= 360:
                raise ValueError(f"{where} 幅度须在 0–1，初相须在 0–360°")
            segment = dict(tone(last_mhz, amp, duration, phase_deg=phase),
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
            gain = cfg.get("gauss_amplitude", 1)
            if not 0 <= gain <= 1:
                raise ValueError("高斯包络幅度须在 0–1")
            wave = (gain * np.exp(-0.5 * ((n - samples / 2) / (samples / 10)) ** 2)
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


def camera_factory(factory):
    """沿用当前测试参数。旧内核只刷新 CXP 用到的驱动和板卡映射。"""
    from importlib import reload
    from zwdx_apxi import device
    from zwdx_apxi.cards import camera, camera_image

    kind, driver = device.CARD_TYPES[0x0B]
    required = ("BRAM_REG_CFG_MODE", "MB_CXP_CAM_CFG_SATTE_CTRL", "start_dma_burst", "cam_hamamatsu_init")
    if not all(hasattr(driver, key) for key in required):
        reload(camera_image)
        driver = reload(camera).CameraCard
        if not all(hasattr(driver, key) for key in required):
            raise RuntimeError(f"当前驱动缺少 CXP 初始化接口，请检查 2.1.6.3 驱动路径 {camera.__file__}")
        # APXI 新建连接时从 CARD_TYPES 取类，单独重载 camera 模块不会更新这里。
        device.CARD_TYPES[0x0B] = (kind, driver)
        print(f"已刷新 CXP 相机驱动 {camera.__file__}")
    return FactoryTest(factory.cfg)


class FactoryTest:
    def __init__(self, settings):
        self.cfg = settings
        mode = settings.get("test_mode", 1)
        if type(mode) is not int or mode not in (0, 1):
            raise ValueError("test_mode 请填 0（仅下发板卡指令）或 1（完整测试）")
        self.commands_only = mode == 0
        self._previous_output = None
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
            try:
                yield apxi, connected
            finally:
                # 只在本轮连接内逐组等待，下次运行首组直接下发。
                self._previous_output = None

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
        if key == "hdc" and apxi.cards[name].card_type != 0x06:
            raise ValueError(f"{name} 不是 HDC 板卡，请核对板卡名称")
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
        """在 Notebook 输出测点读数。"""
        readings = "  ".join(f"{name}={json.dumps(value, ensure_ascii=False, allow_nan=False)}"
                             for name, value in data.items() if value is not None)
        print(f"{path.stem}  {readings}")

    def ready(self, instructions):
        print(f"{instructions}\n接好线后，在输入框按 Enter 继续，输入 q 取消。", flush=True)
        if input("确认接线并继续（Enter）／取消（q）：").strip():
            raise KeyboardInterrupt("已取消本单元")

    @staticmethod
    def _reset_outputs(card, kind):
        # 清理覆盖所选板卡的全部通道，避免残留输出或触发干扰新科目。
        if kind in ("DDS", "AWG"):
            frequencies = RF_CHANNELS if kind == "DDS" else AWG_FREQUENCY_CHANNELS
            operations = [(card.freqch_trigger_disable, frequencies), (card.freqch_close, frequencies),
                          (card.close, RF_CHANNELS)]
        elif kind == "HDC":
            operations = [(card.trigger_disable, range(8)), (card.close, range(8))]
        elif kind == "LDC":
            operations = [(card.trigger_disable, DC_CHANNELS), (card.close, DC_CHANNELS)]
        else:
            operations = [(card.trigger_disable, DC_CHANNELS), (card.clear, DC_CHANNELS)]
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

    @contextmanager
    def output(self, card, kind, description=""):
        # 切换前保留上一组输出，确认之后再清理和配置下一组。
        if self.commands_only and self._previous_output is not None:
            previous, previous_kind = self._previous_output
            self._previous_output = None
            try:
                self._wait_for_output_step(previous, f"下一组 {card.name} {description}".rstrip())
            except BaseException:
                self._reset_outputs(previous, previous_kind)
                raise
        self._reset_outputs(card, kind)
        completed = False
        try:
            yield
            completed = True
        finally:
            # 仅下发模式正常返回时保留板卡状态，异常与中断仍清理。
            if not self.commands_only or not completed:
                self._reset_outputs(card, kind)
            else:
                self._previous_output = (card, kind)

    def stop_output(self, board_name):
        """手动关闭指定输出板的全部通道。"""
        with self.bench() as (apxi, _):
            from zwdx_apxi.device import CARD_TYPES

            card = apxi.cards[board_name]
            kind = CARD_TYPES[card.card_type][0].upper()
            if kind == "DDS_LITE":
                kind = "DDS"
            if kind not in ("DDS", "AWG", "LDC", "HDC", "TTL"):
                raise ValueError(f"{board_name} 不支持此关断操作")
            self._reset_outputs(card, kind)
            print(f"{board_name} 已清理全部通道输出。")

    @staticmethod
    def _wait_for_output_step(card, description):
        prompt = f"{description}，按回车继续，输入 q 关闭 {card.name} 输出并退出："
        while True:
            answer = input(prompt).strip().lower()
            if not answer:
                return
            if answer == "q":
                raise KeyboardInterrupt("已取消切换")

    def _tone_row(self, kind, frequency_mhz, amplitude, card, channel):
        """按当前测点生成独立的 SDK 参数，避免扫频时沿用上一点的终点。"""
        from math import isfinite

        overrides = self.cfg.get("tone_params")
        if overrides is None:
            return awg_tone(frequency_mhz, amplitude) if kind == "AWG" else tone(frequency_mhz, amplitude)
        row = dict(overrides, start_freq=frequency_mhz)
        if row["end_freq"] is None:
            row["end_freq"] = frequency_mhz
        for key, value in row.items():
            if type(value) not in (int, float) or not isfinite(value) or value < 0:
                raise ValueError(f"{key} 须为非负有限数值")
        for key in ("freq_ramp_cnt", "amp_ramp_cnt"):
            if type(row[key]) is not int or row[key] > 0xFFFFFFFF:
                raise ValueError(f"{key} 须为 0～4294967295 的整数")
        if max(row["start_amp"], row["end_amp"]) > 1 or row["phase"] > 360:
            raise ValueError("起止幅度应在 0～1，初相应在 0～360°")
        if kind == "AWG":
            mode = self.cfg.get("awg_mode", 128)
            if type(mode) is not int or mode not in (32, 64, 128):
                raise ValueError("AWG 模式须为 32、64 或 128")
            bank = ((channel - 1) % (128 // mode)) * mode
            key = self.cfg.get("awg_freqch")
            if key is not None and (type(key) is not int or not bank <= key < bank + mode):
                raise ValueError(f"AWG CH{channel} 的 awg_freqch 请填 {bank}～{bank+mode-1} 或 None")
            nco = self.cfg.get("awg_nco_mhz")
            if nco is None:
                nco = max(0, frequency_mhz - self.cfg["awg_if_mhz"])
            if not 0 <= nco <= 500 or not all(nco <= row[k] <= nco + 40 for k in ("start_freq", "end_freq")):
                raise ValueError(f"AWG 起止频率均须在 NCO 至 NCO + 40 MHz 内，当前 NCO 为 {nco} MHz")
        else:
            limit = 1000 if card.card_type == 0x04 else 2000
            if max(row["start_freq"], row["end_freq"]) > limit:
                raise ValueError(f"{card.name} 起止频率须在 0～{limit} MHz")
            if 0 < row["duration_time"] < 0.12:
                raise ValueError("DDS 非零时长至少为 0.12 µs")
        return row

    def program_rf(self, card, kind, channels, params, mode=128, nco_mhz=None, *, explicit_tone=False):
        if not explicit_tone and len(params) == 1 and "rf_phase_deg" in self.cfg:
            params = [dict(params[0], phase=self.cfg["rf_phase_deg"])]
        if any(not 0 <= row["start_amp"] <= 1 or not 0 <= row["phase"] <= 360 for row in params):
            raise ValueError("归一化幅度应在 0–1，初相应在 0–360°")
        if kind == "DDS":
            apply(card.open, channels)
            apply(card.freqch_trigger_disable, channels)
            apply(card.freqch_open, channels)
            # 旧调用保留正时长兼容处理，单音格按用户指定值下发。
            if (not explicit_tone and len(params) == 1 and params[0].get("type", 0) == 0
                    and params[0].get("duration_time", 0) == 0):
                duration_us = self.cfg.get("dds_tone_duration_s", 30) * 1e6
                if not 0.12 <= duration_us < float("inf"):
                    raise ValueError("Shell3 的 dds_tone_duration_s 须为有限秒数，至少 0.00000012 秒")
                params = [{**params[0], "duration_time": duration_us}]
            apply(card.config_sequence, channels, params_table=params, play_table=list(range(len(params))))
            apply(card.freqch_trigger_enable, channels)
            return
        if len(params) == 1:
            mode = self.cfg.get("awg_mode", mode)
            nco_mhz = self.cfg.get("awg_nco_mhz", nco_mhz)
        if type(mode) is not int or mode not in (32, 64, 128):
            raise ValueError("AWG 模式须为 32、64 或 128")
        if nco_mhz is None:
            freq_mhz = params[0]["start_freq"]
            nco_mhz = max(0, freq_mhz - self.cfg["awg_if_mhz"])
        if not 0 <= nco_mhz <= 500 or any(not nco_mhz <= row["start_freq"] <= nco_mhz + 40 for row in params):
            raise ValueError("NCO 须为 0–500 MHz，所有输出频率须在 NCO 至 NCO + 40 MHz 之间")
        duration = self.cfg.get("awg_duration_us", AWG_DEFAULT_SEQUENCE_DURATION_US)
        if not explicit_tone and not 0 < duration < float("inf"):
            raise ValueError("AWG 时长须为正数，单位 µs")
        apply(card.open, channels)
        apply(card.mode, mode)
        apply(card.set_nco_freq, channels, nco_mhz)
        checked(card.freqch_trigger_disable(AWG_FREQUENCY_CHANNELS), "关闭上一序列的 AWG 触发", allow_skipped=True)
        # 32 模式各路独立，64 模式 CH1/3、CH2/4 分别共用一组，128 模式共用一组。
        banks = sorted({(ch % (128 // mode)) * mode for ch in channels})
        if len(params) == 1:
            freqch = self.cfg.get("awg_freqch") if explicit_tone else None
            table = {start if freqch is None else freqch: [params[0]] for start in banks}
        else:
            table = {i: [params[i]] for start in banks for i in range(start, start + mode)}
        frequency_channels = list(table)
        apply(card.freqch_open, frequency_channels)
        apply(card.freqch_trigger_delay, ch=frequency_channels, delay=self.cfg["awg_trigger_delay_us"])
        # 仅旧调用沿用固件兼容时长，单音格显式填写的 0 保持不变。
        for i, rows in table.items():
            if not explicit_tone and not rows[0].get("duration_time"):
                table[i] = [dict(rows[0], duration_time=duration)]
        apply(card.config_sequence, params_table=table,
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
        if self.cfg.get("rf_auto_profile") and 0 < frequency_mhz <= 500:
            return "50MHz_200Hz" if frequency_mhz <= 40 else "500MHz_200Hz"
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
        harmonics = {}
        for index in ranked:
            peak_hz = x[index]
            harmonic_order = round(peak_hz / freq_hz)
            harmonic_hz = harmonic_order * freq_hz
            if (harmonic_order >= 2 and start_hz <= harmonic_hz <= stop_hz
                    and abs(peak_hz - harmonic_hz) <= peak_tolerance_hz):
                # ranked 已按功率降序排列，同阶只计最强峰，避免重复计入旁瓣。
                if kind in ("AWG", "DDS") and x[0] <= harmonic_hz <= x[-1]:
                    harmonics.setdefault(harmonic_order, float(y[index]))
                if strongest_harmonic_dbm is None:
                    strongest_harmonic_dbm = float(y[index])
            elif strongest_non_harmonic_dbm is None:
                strongest_non_harmonic_dbm = float(y[index])

        carrier_dbm = float(y[carrier])
        result = dict(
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

        if kind in ("AWG", "DDS"):
            from math import floor as floor_order, fsum, log10, sqrt

            max_order = floor_order(float(x[-1]) / freq_hz)
            # 同一迹线、同一阻抗，dBm 差转功率比后相加。未测得的量留空。
            ratio = fsum(10 ** ((power - carrier_dbm) / 10) for power in harmonics.values())
            if max_order < 2:
                status = "二次谐波超出扫描范围"
            elif freq_hz <= max(guard_hz, 2 * peak_tolerance_hz):
                status = "频率分辨率不足"
                ratio = 0
            elif not ratio:
                status = "未检出带内谐波"
            else:
                status = "带内检出值"
            result.update(thd_db=10 * log10(ratio) if ratio else None,
                          thd_pct=100 * sqrt(ratio) if ratio else None, thd_status=status,
                          max_order=max_order, harmonics=harmonics,
                          spur_hz=float(x[ranked[0]]) if ranked else None, threshold_dbm=threshold_dbm)
        return result

    def narrow_spectrum(self, analyzer, frequency_mhz, path, settings_key, **context):
        import numpy as np

        cfg = self.cfg["spectrum"]
        freq_hz = frequency_mhz * 1e6
        if settings_key in cfg.get("profiles", {}):
            profile = cfg["profiles"][settings_key]
            if self.cfg.get("rf_auto_profile") and not profile["start_hz"] <= freq_hz <= profile["start_hz"] + profile["span_hz"]:
                if not 0 < freq_hz <= 500e6:
                    raise ValueError("请核对激励频率和频谱量程")
                settings_key = "500MHz_200Hz"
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
        summary = [] if kind in ("AWG", "DDS") and not self.commands_only and item != "phase" else None
        for channel in channels:
            receiver = "相噪仪 RF 输入" if item == "phase" else "频谱仪输入"
            if not self.commands_only:
                self.ready(f"{label}（{card.name}）CH{channel} → {receiver}，核对终端和衰减。")
            if item == "phase":
                with self.output(card, kind, f"CH{channel} · {frequency_mhz:g} MHz"):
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
                    kind, folder, label, card, analyzer, channel, amplitude, single_tone, item=item, summary=summary))
        if summary:
            self.save_rf_summary(folder, card.name, summary, kind=kind)
        if unavailable:
            raise MeasurementUnavailable("以下测点需要复测：\n" + "\n".join(unavailable))

    def save_rf_summary(self, folder, board, rows, *, kind="AWG"):
        """每板每轮一份 CSV 和一张汇总图，按通道和设定频率列出有效点与待复测点。"""
        directory = self.root / folder
        directory.mkdir(parents=True, exist_ok=True)
        for number in count(1):
            suffix = "" if number == 1 else f"_{number:02d}"
            path = directory / f"{board}_SFDR_THD汇总{suffix}.csv"
            if path.with_suffix(".png").exists():
                continue
            try:
                stream = path.open("x", encoding="utf-8-sig", newline="")
                break
            except FileExistsError:
                continue
        with stream:
            writer = csv.writer(stream)
            header = ["板卡", "通道", "设定频率(MHz)", "实测频率(MHz)", "基波(dBm)", "SFDR(dBc)",
                      "最强杂散频率(MHz)", "最强杂散(dBm)", "带内THD(dB)", "带内THD(%)",
                      "带内最高阶", "检出谐波(dBm)", "扫频起点(MHz)", "扫频终点(MHz)", "RBW(Hz)",
                      "检出门限(dBm)", "SFDR状态", "THD状态"]
            writer.writerow(header)
            for ch, mhz, result, error in rows:
                prefix = [board, f"CH{ch}", mhz]
                if result is None:
                    writer.writerow(prefix + [None] * (len(header) - 5) + [f"待复测：{error}", "待复测"])
                    continue
                harmonics = " / ".join(f"H{n}={power:.4f}" for n, power in sorted(result["harmonics"].items()))
                writer.writerow(prefix + [
                    result["measured_hz"] / 1e6, result["carrier_dbm"], result["sfdr_db"],
                    result["spur_hz"] / 1e6 if result["spur_hz"] is not None else None,
                    result["strongest_spur_dbm"], result["thd_db"], result["thd_pct"],
                    result["max_order"] if result["max_order"] >= 2 else None, harmonics,
                    *(hz / 1e6 for hz in result["band_hz"]), result["rbw_hz"], result["threshold_dbm"],
                    "已检出" if result["sfdr_db"] is not None else "未检出杂散", result["thd_status"]])
        print(f"{kind} 单音汇总已保存到 {path}")
        table = []
        for ch in dict.fromkeys(row[0] for row in rows):
            points = [(mhz, res) for channel, mhz, res, _ in rows if channel == ch]
            sfdr = [(res["sfdr_db"], mhz) for mhz, res in points if res and res["sfdr_db"] is not None]
            thd = [(res["thd_pct"], mhz) for mhz, res in points if res and res["thd_pct"] is not None]
            text = f"{board} CH{ch} 共 {len(points)} 点"
            sfdr_value = sfdr_freq = thd_pct = thd_db = thd_freq = "—"
            if sfdr:
                value, freq = min(sfdr)
                sfdr_value, sfdr_freq = f"{value:.2f}", f"{freq:g}"
                text += f"，最低 SFDR {value:.2f} dBc @ {freq:g} MHz"
            if thd:
                value, freq = max(thd)
                from math import log10
                thd_pct, thd_db, thd_freq = f"{value:.6g}", f"{20 * log10(value / 100):.2f}", f"{freq:g}"
                text += f"，最大带内 THD {value:.6g}% @ {freq:g} MHz"
            print(f"{text}（SFDR 有效 {len(sfdr)} 点，THD 有效 {len(thd)} 点）")
            table.append((f"CH{ch}", sfdr_value, sfdr_freq, f"{len(sfdr)}/{len(points)}",
                          thd_pct, thd_db, thd_freq, f"{len(thd)}/{len(points)}"))
        self._save_rf_table(path.with_suffix(".png"), board, table, kind=kind)

    @staticmethod
    def _save_rf_table(path, board, table, *, kind="AWG", simulated=False):
        """将本轮各通道的极值和对应设定频率保存成 PNG。"""
        from io import BytesIO
        from PIL import Image, ImageDraw, ImageFont

        def font(size, bold=False):
            for name in (("msyhbd.ttc" if bold else "msyh.ttc"), "simhei.ttf",
                         "NotoSansCJK-Regular.ttc", "PingFang.ttc"):
                try:
                    return ImageFont.truetype(name, size)
                except OSError:
                    continue
            raise OSError("汇总图需要微软雅黑、黑体或其他受支持的中文字体")

        widths = (150, 206, 200, 160, 224, 158, 200, 160)
        width = sum(widths) + 96
        bottom = 245 + len(table) * 85
        image = Image.new("RGB", (width, bottom + 100), "white")
        draw = ImageDraw.Draw(image)
        navy, blue, teal = "#142E48", "#125B9B", "#006E67"
        def label(x, y, value, face, color, anchor="mm"):
            draw.text((x, y), value, font=face, fill=color, anchor=anchor)

        draw.rectangle((0, 0, width, 104), fill=navy)
        label(48, 50, f"{kind} 单音测试   /   {board}", font(38, True), "white", "lm")
        label(width - 48, 50, "模拟数据 · 仅供示例" if simulated else "通道汇总",
              font(28, True), "#FFDA86" if simulated else "white", "rm")
        split = 48 + sum(widths[:4])
        for left, right, title, color in [(48, 198, "通道", navy),
                (198, split, "最低 SFDR", blue), (split, width - 48, "最大带内 THD", teal)]:
            draw.rectangle((left, 136, right - 1, 190), fill=color)
            label((left + right) // 2, 162, title, font(26, True), "white")
        headers = ("编号", "SFDR (dBc)", "频率 (MHz)", "有效点", "THD (%)", "THD (dB)", "频率 (MHz)", "有效点")
        head, normal, strong = font(23), font(28), font(29, True)
        draw.rectangle((48, 191, width - 49, 244), fill="#E9EFF5")
        for idx, row in enumerate(table):
            top = 245 + idx * 85
            if idx % 2:
                draw.rectangle((48, top, width - 49, top + 84), fill="#F4F8FB")
            draw.line((48, top + 84, width - 49, top + 84), fill="#D5DFE8")
        x = 48
        for col, span in enumerate(widths):
            center = x + span // 2
            label(center, 217, headers[col], head, navy)
            for idx, row in enumerate(table):
                label(center, 287 + idx * 85, row[col], strong if col in (0, 1, 4) else normal,
                      {1: blue, 4: teal, 5: teal}.get(col, navy))
            x += span
        draw.line((split, 191, split, bottom), fill="#C7D5E0", width=2)
        label(48, bottom + 47, "频率为各指标对应的基波设定频率。有效点显示有效数 / 总数，— 表示无有效结果。带内 THD 只计入扫描范围内检出的谐波。",
              font(21), "#435D73", "lm")
        with BytesIO() as buf:
            image.save(buf, format="PNG")
            return write_png(path, buf.getvalue(), print_path=True)

    def tone_channel(self, kind, folder, label, card, analyzer, channel, amplitude, single_tone, *, item, summary=None):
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
        explicit_tone = self.cfg.get("tone_params") is not None
        rows = [self._tone_row(kind, f, amplitude, card, channel) for f in frequencies]
        # DDS 连续改频。AWG 每点重新装载序列，避免沿用上一点的输出。
        with self.output(card, kind, f"CH{channel}") if kind == "DDS" else nullcontext():
            for index, frequency_mhz in enumerate(frequencies):
                if self.commands_only and kind == "DDS" and index:
                    self._wait_for_output_step(card, f"下一组 CH{channel} · {frequency_mhz:g} MHz")
                is_report_frequency = frequency_mhz in report_frequencies
                # 只绘图时，报告频点也使用该频点原有的 Word 量程。
                profile_frequency = frequency_mhz if is_report_frequency else (10 if frequency_mhz <= 40 else 50)
                take_screenshot = not self.commands_only and is_report_frequency and not plot_only
                profile_name = single_tone_profile or self.tone_profile_name(
                    kind, channel, profile_frequency, card_name=card.name)
                if not self.commands_only and profile_name is None:
                    if summary is not None:
                        summary.append((channel, frequency_mhz, None, "缺少报告频谱设置"))
                    unavailable.append(f"{label} CH{channel} {frequency_mhz:g} MHz 缺少报告频谱设置")
                    continue
                params = rows[index]
                path = self.path(folder, f"{frequency_mhz:.15g}MHz_CH{channel}") if take_screenshot else None
                try:
                    with self.output(card, kind, f"CH{channel} · {frequency_mhz:g} MHz") if kind == "AWG" else nullcontext():
                        self.program_rf(card, kind, [channel - 1], [params], explicit_tone=explicit_tone)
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
                    if summary is not None:
                        summary.append((channel, frequency_mhz, None, str(error)))
                    continue
                if summary is not None:
                    summary.append((channel, frequency_mhz, result, None))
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
            probe_map = self.cfg["isolation_probe_channels"]["DDS"]
            for driver, probes in probe_map.items():
                if not self.commands_only:
                    self.ready(f"{label} CH{driver} → 频谱仪。确认接线后拍摄激励基线。")
                    self.configure_tone_spectrum(analyzer, "DDS", driver, freq)
                with self.output(card, "DDS", f"CH{driver} 串扰激励"):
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
            with self.output(card, "DDS", "选定通道零幅度开启"):
                # 物理输出保持开启，选定通道下发 0 幅度，记录开启状态下的残余。
                self.program_rf(card, "DDS", [ch - 1 for ch in zero_channels], [tone(freq, 0, duration_us)])
                apply(card.trigger)
                if self.commands_only:
                    self.manual_point(card, f"选定通道零幅度开启 · {freq:g} MHz，观察通道 {zero_channels}")
                    return
                for channel in zero_channels:
                    self.ready(f"{label} 选定通道已按 0 幅度连续输出，将频谱仪接到 CH{channel}。")
                    self.configure_tone_spectrum(analyzer, "DDS", channel, freq)
                    capture(f"dds_isolation_Zero_CH{channel}_{freq:g}MHz")
            return

        # 零幅度那一步不拍物理关断，这里才需要截图通道。
        channels = self.rf_channels("DDS", channels)
        with self.output(card, "DDS", "选定通道物理关断"):
            self.program_rf(card, "DDS", [ch - 1 for ch in channels], [tone(freq, amplitude, duration_us)])
            apply(card.trigger)
            # 只关物理输出，对应内部频率通道继续播放原幅度单音。
            apply(card.close, [ch - 1 for ch in channels])
            if self.commands_only:
                self.manual_point(card, f"选定通道正常幅度物理关断 · {freq:g} MHz，观察通道 {channels}")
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
            probe_map = self.cfg["isolation_probe_channels"][kind]
            for driver, probes in probe_map.items():
                with self.output(card, kind, f"CH{driver} 串扰激励"):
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
            with self.output(card, kind, f"CH{channel} 开启"):
                self.program_rf(card, kind, [channel - 1], [awg_tone(freq, amplitude)])
                apply(card.trigger)
                if self.commands_only:
                    self.manual_point(card, f"CH{channel} · {freq:g} MHz 开启")
                    self._wait_for_output_step(card, f"下一组 CH{channel} 物理关断")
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
            mode_channels = self.rf_channels("AWG", cfg["channels_by_mode"].get(mode, channels))
            capture_channels = [ch for ch in mode_channels if ch in channels]
            if not capture_channels:
                raise ValueError(f"{mode} 音模式没有选中通道，请核对通道及分模式设置")
            if not self.commands_only:
                self.ready(f"{label} {mode} 音模式，连接第一个待测输出 CH{capture_channels[0]} 到频谱仪。")
            with self.output(card, "AWG", f"{mode} 音模式"):
                # 按板卡模式选择实际输出通道所用的频率组。
                self.program_rf(card, "AWG", [ch - 1 for ch in capture_channels], params, mode=mode, nco_mhz=cfg["nco_mhz"])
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
                    with self.output(card, "DDS", f"CH{channel} 衰减测试"):
                        self.program_rf(card, "DDS", [channel - 1], [tone(freq, self.cfg["rf_amplitude"])])
                        apply(card.trigger)
                        baseline = None
                        try:
                            for index, attenuation in enumerate(self.cfg["dds_attenuation_db"]):
                                if self.commands_only and index:
                                    self._wait_for_output_step(card, f"下一组 CH{channel} · 衰减 {attenuation:g} dB")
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

    def scope_single(self, scope, source, threshold_v, fire, *, slope="RISE"):
        from mdo34_wrapper import TriggerMode

        scope.trigger.set_mode(TriggerMode.NORMAL)
        scope.trigger.set_edge(source=source, level=threshold_v, slope=slope)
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
            yield value
        finally:
            apply(timer.write_reg, address, previous)

    def fire_timer(self, timer, target, monitor_slot=None):
        slots = [target.slot] if monitor_slot is None else [monitor_slot, target.slot]
        self._fire_timer_slots(timer, slots)

    def _fire_timer_slots(self, timer, slots):
        cfg = self.cfg["timer_trigger"]
        if cfg["group"] not in ("A", "B") or not 0 < cfg["high_us"] <= cfg["period_us"]:
            raise ValueError("面板槽触发组须为 A 或 B，高电平时间须大于 0 且不超过周期")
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

    @staticmethod
    def dds_phase_pairs(waves, hz, min_peak_v):
        """拟合同一采集的稳态区。正值表示后一通道滞后，按最短相位差折算。"""
        from itertools import combinations
        import numpy as np

        phases = []
        for ch, (t, v) in enumerate(waves, 1):
            if len(t) != len(v) or len(t) < 16 or not np.isfinite([t, v]).all():
                raise MeasurementUnavailable(f"CH{ch} 波形无效")
            # 跳过触发和启动瞬态，至少保留三个周期。
            keep = t >= max(0., t[0] + 0.3 * (t[-1] - t[0]))
            t, v = t[keep], v[keep]
            if (len(t) < 13 or (t[-1] - t[0]) * hz < 3 or np.min(np.diff(t)) <= 0
                    or np.max(np.diff(t)) * hz > 0.250001):
                raise MeasurementUnavailable(f"CH{ch} 稳态周期或采样点不足，请检查时基")
            angle = 2 * np.pi * hz * t
            basis = np.column_stack((np.sin(angle), np.cos(angle), np.ones_like(t)))
            coef = np.linalg.lstsq(basis, v, rcond=None)[0]
            peak = np.hypot(*coef[:2])
            if peak < min_peak_v or np.sqrt(np.mean((v - basis @ coef)**2)) > 0.15 * peak:
                raise MeasurementUnavailable(f"CH{ch} 单音过弱或拟合残差过大，请检查接线、频率和量程")
            phases.append(np.degrees(np.arctan2(coef[1], coef[0])))
        if len(phases) != 4:
            raise MeasurementUnavailable("须同时采到四路 DDS 信号")
        pairs = []
        for i, j in combinations(range(4), 2):
            deg = (phases[i] - phases[j] + 180) % 360 - 180
            pairs.append((i + 1, j + 1, deg, deg * 1e12 / (360 * hz)))
        return pairs

    def dds_sync(self, folder, *, board_names, inputs, mhz, limit_ps, scale_s, scale_v, trigger_v):
        from math import isfinite

        channels = self.rf_channels("DDS", self.cfg.get("dds_sync_channels", (1, 2, 3, 4)))
        if len(channels) != 4:
            raise ValueError("四路同步须填写全部四个 DDS 通道，可调整接线顺序")
        inputs = tuple(src for _, src in sorted(zip(channels, inputs))) if len(inputs) == 4 else inputs
        if (len(inputs) != 4 or any(type(x) is not int for x in inputs)
                or sorted(inputs) != [1, 2, 3, 4]):
            raise ValueError("示波器输入须为 CH1 至 CH4 的不重复排列")
        if not all(isfinite(x) and x > 0 for x in (mhz, limit_ps, scale_s, scale_v)) or not isfinite(trigger_v):
            raise ValueError("检查频率、容差、时基、量程及触发电平")
        folder = self.module_folder("DDS", folder)
        connections = {src: f"DDS CH{ch}" for ch, src in enumerate(inputs, 1)}
        wiring = "，".join(f"{name} → 示波器 CH{src}" for src, name in connections.items())
        with self.bench("scope") as (apxi, instruments):
            scope = instruments.get("scope")
            for label, card in self.rf_cards(apxi, "DDS", board_names=board_names):
                desc = f"CH1–4 同步 {mhz:g} MHz"
                if not self.commands_only:
                    self.ready(f"{card.name} 四路使用等长线缆，校准通道时延，50 Ω 终端。{wiring}")
                    self.configure_scope(scope, connections, scale_s, scale_v, 50)
                with self.output(card, "DDS", desc):
                    self.program_rf(card, "DDS", [ch - 1 for ch in channels], [tone(mhz, self.cfg["rf_amplitude"])])
                    if self.commands_only:
                        apply(card.trigger)
                        self.manual_point(card, desc)
                        continue
                    self.scope_single(scope, f"CH{inputs[0]}", trigger_v, lambda: apply(card.trigger))
                    shot = self.scope_screenshot(scope, self.path(f"{folder}/{label}", f"{card.name}_{mhz:g}MHz_同步"))
                    print(f"同步性截图 {shot}")
                    waves = [self.scope_waveform(scope, f"CH{src}") for src in inputs]
                    self.check_scope(scope)
                pairs = self.dds_phase_pairs(waves, mhz * 1e6, scale_v * 0.2)
                a, b, _, worst = max(pairs, key=lambda row: abs(row[3]))
                path = shot.with_suffix(".csv")
                with path.open("x", encoding="utf-8-sig", newline="") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["板卡", "频率(MHz)", "参考DDS", "比较DDS", "参考示波器", "比较示波器",
                                     "滞后角(°)", "滞后时间(ps)", "限值(ps)", "本对判定"])
                    for i, j, deg, ps in pairs:
                        status = "通过" if abs(ps) <= limit_ps + 1e-9 else "不通过"
                        writer.writerow([card.name, mhz, i, j, inputs[i-1], inputs[j-1], deg, ps, limit_ps, status])
                        print(f"CH{j} 相对 CH{i} 滞后 {deg:+.3f}°，{ps:+.3f} ps  {status}")
                verdict = "通过" if abs(worst) <= limit_ps + 1e-9 else "不通过"
                print(f"{card.name} 最大绝对时差 {abs(worst):.3f} ps（CH{a}/CH{b}），"
                      f"限值 {limit_ps:g} ps，{verdict}。明细 {path}")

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
    def program_dc(card, channels, segments):
        selected = [ch - 1 for ch in channels]
        apply(card.open, selected)
        apply(card.trigger_disable, selected)
        apply(card.config_sequence, selected, params_table=segments, play_table=list(range(len(segments))))
        apply(card.trigger_enable, selected)

    program_ldc = program_dc  # 兼容旧版 Notebook

    def ldc_dc(self, card, channels, voltage):
        self._set_dc(card, channels, voltage, is_hdc=False)

    def hdc_dc(self, card, channels, voltage):
        """手动输出固定电压，返回时保留输出。整卡触发前排除未选通道。"""
        self.check_hdc_channels(channels)
        if not -20 <= voltage <= 20:
            raise ValueError("HDC 固定电压须在 ±20 V 内")
        others = [i for i in range(8) if i + 1 not in channels]
        if others:
            checked(card.trigger_disable(others), "禁用未选 HDC 通道触发", allow_skipped=True)
        self._set_dc(card, channels, voltage, is_hdc=True)

    def _set_dc(self, card, channels, voltage, *, is_hdc, start_v=None):
        cfg = self.cfg
        segment = ldc_segment(voltage if start_v is None else start_v, voltage, cfg.get("dc_kt", 0 if is_hdc else 0.1),
                              cfg.get("dc_rise_us", 100 if is_hdc else 1000),
                              cfg.get("dc_duration_us", 0), cfg.get("dc_delay_us", 0))
        self.program_dc(card, channels, [segment])
        apply(card.trigger)
        if not (is_hdc and self.commands_only):
            sleep(cfg["dc_settle_s"])

    def ldc_range(self, folder):
        self._dc_range(folder, "LDC", self.cfg["ldc_channels"], self.cfg["ldc_test_voltages"])

    def hdc_range(self, folder):
        channels = self.cfg["hdc_channels"]
        voltages = self.cfg["hdc_test_voltages"]
        start_v = self.cfg.get("hdc_range_start_v", 0)
        self.check_hdc_channels(channels)
        if not voltages or not all(-20 <= v <= 20 for v in (start_v, *voltages)):
            raise ValueError("HDC 请指定至少一个电压，起始和目标电压均须在 ±20 V 内")
        if not self.commands_only and self.cfg["scope"]["inputs"][0] not in range(1, 5):
            raise ValueError("示波器输入请选择 CH1–4")
        if type(self.cfg.get("hdc_range_all_on", False)) is not bool:
            raise ValueError("hdc_range_all_on 须填 True 或 False")
        if not 0 <= self.cfg.get("hdc_range_open_wait_s", 0.1) < float("inf"):
            raise ValueError("打开通道后的等待秒数须为非负有限数值")
        self._dc_range(folder, "HDC", channels, voltages, start_v=start_v)

    def _hdc_range_point(self, card, selected, start_v, voltage):
        """按标准版 148、150、152 格配置 HDC 单段电压。selected 为 SDK 通道号。"""
        cfg = self.cfg
        apply(card.open, selected)
        if voltage == 20:
            sleep(cfg.get("hdc_range_open_wait_s", 0.1))
        segment = ldc_segment(start_v, voltage, cfg.get("dc_kt", 0.1), cfg.get("dc_rise_us", 100),
                              cfg.get("dc_duration_us", 0), cfg.get("dc_delay_us", 0))
        apply(card.config_sequence, selected, params_table=[segment], play_table=[0])
        apply(card.trigger_enable, selected)
        apply(card.trigger)
        if not self.commands_only:
            sleep(cfg["dc_settle_s"])

    def _dc_range(self, folder, kind, channels, voltages, *, start_v=None):
        import numpy as np

        folder = self.module_folder(kind, folder)
        with self.bench("scope") as (apxi, instruments):
            card, scope = self.card(apxi, kind.lower()), instruments.get("scope")
            cfg = self.cfg["scope"]
            source = cfg["inputs"][0]
            all_on = kind == "HDC" and self.cfg.get("hdc_range_all_on", False)
            # 八路同时输出时，模式 0 无需按示波器接线重复下发相同电压。
            for channel in (channels[:1] if all_on and self.commands_only else channels):
                label = "CH1–8 同时输出" if all_on else f"CH{channel}"
                if not self.commands_only:
                    notice = "本轮 CH1–8 全部带电，请确认全部接线。" if all_on else ""
                    self.ready(f"{notice}{kind} CH{channel} → 示波器 CH{source}，高阻。")
                    self.configure_scope(scope, {source: f"{kind} CH{channel}"}, cfg["dc_s_div"], cfg["dc_v_div"])
                    scope.measure.configure(1, "MEAN", f"CH{source}")
                with self.output(card, kind, label):
                    for index, voltage in enumerate(voltages):
                        if self.commands_only and index:
                            self._wait_for_output_step(card, f"下一组 {label} · {voltage:+g} V")
                        if kind == "HDC":
                            selected = list(range(8)) if all_on else [channel - 1]
                            self._hdc_range_point(card, selected, start_v, voltage)
                        else:
                            self.ldc_dc(card, [channel], voltage)
                        if self.commands_only:
                            self.manual_point(card, f"{label} · {voltage:+g} V")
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

    @staticmethod
    def check_hdc_channels(channels, inputs=None):
        if (not channels or any(type(ch) is not int or not 1 <= ch <= 8 for ch in channels)
                or len(set(channels)) != len(channels)):
            raise ValueError("HDC 通道请填写不重复的面板编号 1–8")
        if inputs is not None and (len(inputs) != len(channels) or len(set(inputs)) != len(inputs)
                                   or any(type(i) is not int or not 1 <= i <= 4 for i in inputs)):
            raise ValueError("每组 HDC 通道须与示波器 CH1–4 一一对应")

    def hdc_ramp(self, folder, groups, segments, scale_s, scale_v, trigger_v):
        folder = self.module_folder("HDC", folder)
        if not groups:
            raise ValueError("请填写 HDC Ramp 通道组")
        for group in groups:
            self.check_hdc_channels(group, self.cfg["scope"]["inputs"][:len(group)])
        sequence = [ldc_segment(*row) for row in segments]
        if not sequence or not all(-20 <= row[k] <= 20 for row in sequence for k in ("start_vol", "target_vol")):
            raise ValueError("HDC 序列不能为空，电压范围为 ±20 V")
        with self.bench("scope") as (apxi, instruments):
            card, scope = self.card(apxi, "hdc"), instruments.get("scope")
            for group in groups:
                label = "_".join(f"CH{ch}" for ch in group)
                if not self.commands_only:
                    links, wiring = self.scope_connections("HDC", group)
                    self.ready(f"{card.name} {wiring}。确认隔离地接线和高阻输入。")
                    spacing = self.cfg["scope"].get("hdc_spacing_div", 1)
                    positions = {src: ((len(links)-1)/2 - i) * spacing for i, src in enumerate(links)}
                    self.configure_scope(scope, links, scale_s, scale_v, 1e6, positions_div=positions)
                with self.output(card, "HDC", label):
                    self.program_dc(card, group, sequence)
                    if self.commands_only:
                        apply(card.trigger)
                        self.manual_point(card, label)
                        continue
                    self.scope_single(scope, f"CH{next(iter(links))}", trigger_v, lambda: apply(card.trigger))
                    self.scope_screenshot(scope, self.path(folder, f"{card.name}_Ramp_{label}"))

    def _hdc_noise_point(self, card, channel, voltage):
        """标准版第 155 格，单路固定偏置，面板通道从 1 开始。"""
        cfg = self.cfg
        selected = [channel - 1]
        segment = ldc_segment(voltage, voltage, cfg.get("dc_kt", 0), cfg.get("dc_rise_us", 2),
                              cfg.get("dc_duration_us", 0), cfg.get("dc_delay_us", 0))
        apply(card.open, selected)
        apply(card.config_sequence, selected, params_table=[segment], play_table=[0])
        apply(card.trigger_enable, selected)
        apply(card.trigger)
        if not self.commands_only:
            sleep(cfg["dc_settle_s"])

    def hdc_noise(self, folder, channel):
        self.check_hdc_channels((channel,))
        self._baseband_noise(folder, "HDC", (channel,))

    def _baseband_noise(self, folder, kind, channels):
        bias = self.cfg.get("baseband_voltage_v", 0)
        is_hdc = kind == "HDC"
        limit = 20 if is_hdc else 10
        if not -limit <= bias <= limit:
            raise ValueError(f"{kind} 偏置超出 ±{limit} V")
        folder = self.module_folder(kind, folder)
        with self.bench("phase") as (apxi, instruments):
            card = self.card(apxi, kind.lower())
            prefix = f"{card.name}_" if is_hdc else ""
            for channel in channels:
                point = f"CH{channel} · {bias:g} V"
                if not self.commands_only:
                    self.ready(f"{card.name} {point} → 相噪仪 ABB 基带输入，请确认接地、终端和允许的直流偏置。")
                with self.output(card, kind, point):
                    if is_hdc:
                        self._hdc_noise_point(card, channel, bias)
                    else:
                        self._set_dc(card, [channel], bias, is_hdc=False)
                    if self.commands_only:
                        self.manual_point(card, point)
                        continue
                    for rbw, corr in self.cfg["noise_modes"]:
                        path = self.path(folder, f"{prefix}CH{channel}_{bias:g}V_RBW{rbw:g}pct_CORR{corr}")
                        self.noise_screenshot(instruments["phase"], path, rbw, corr)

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
                self.program_dc(card, cfg["channels"], [ldc_segment(*segment) for segment in cfg["segments"]])
                if self.commands_only:
                    apply(card.trigger)
                    self.manual_point(card, f"Ramp · CH {cfg['channels']}")
                    return
                self.scope_single(scope, f"CH{next(iter(inputs))}", cfg["trigger_v"], lambda: apply(card.trigger))
                self.scope_screenshot(scope, self.path(folder, "线性和指数Ramp_" + "_".join(f"CH{ch}" for ch in cfg["channels"])))

    def ldc_noise(self, folder, baseband):
        cfg = self.cfg["ldc_noise"]
        if baseband:
            return self._baseband_noise(folder, "LDC", cfg["baseband_channels"])

        return self._time_noise(folder, "LDC", cfg)

    def hdc_time_noise(self, folder):
        cfg = self.cfg["hdc_time"]
        self.check_hdc_channels((cfg["time_channel"],))
        start, target = cfg["start_v"], cfg["time_voltage_v"]
        if not (-20 <= start <= 20 and -20 <= target <= 20):
            raise ValueError("HDC 起始和目标电压须在 ±20 V 以内")
        if not self.commands_only:
            if not cfg["dmm_range_v"] >= max(abs(start), abs(target)) or cfg["dmm_range_v"] <= 0:
                raise ValueError("3458A 量程须覆盖起始和目标电压")
            if type(cfg["samples"]) is not int or cfg["samples"] < 2 or not cfg["nplc"] > 0:
                raise ValueError("计算 Vpp 至少需要两点，积分周期须大于零")
        return self._time_noise(folder, "HDC", cfg)

    def _time_noise(self, folder, kind, cfg):
        import numpy as np

        folder = self.module_folder(kind, folder)
        with self.bench("dmm") as (apxi, instruments):
            card = self.card(apxi, kind.lower())
            channel = cfg["time_channel"]
            if not self.commands_only:
                self.ready(f"{card.name} CH{channel} → 3458A DCV 输入，输出 {cfg['time_voltage_v']:+g} V，"
                           f"确认接地、校准和 {cfg['dmm_range_v']:g} V 量程。")
            with self.output(card, kind):
                self._set_dc(card, [channel], cfg["time_voltage_v"], is_hdc=kind == "HDC",
                             start_v=cfg.get("start_v"))
                if self.commands_only:
                    self.manual_point(card, f"CH{channel} · {cfg['time_voltage_v']:+g} V")
                    return
                raw = instruments["dmm"].contRead("DIG", cfg["nplc"], cfg["samples"], cfg["dmm_range_v"])
            data = [float(value) for value in re.split(r"[,\s]+", raw.strip()) if value]
            print(f"读数点数: {len(data)}")
            if not data or len(data) != cfg["samples"]:
                raise RuntimeError(f"3458A 期望 {cfg['samples']} 个点，实际读取到 {len(data)} 个点")
            if not np.isfinite(data).all() or max(map(abs, data)) > cfg["dmm_range_v"] * 1.2:
                raise RuntimeError("3458A 溢出或读数无效")
            path = self.path(folder, f"CH{channel}_{cfg['nplc']:g}PLC_{cfg['samples']}点")
            csv_suffix = f"_{cfg['time_voltage_v']:g}V_低频噪声.csv"
            # 图或表单独移走后，重测仍要避开另一份文件的编号。
            stem = path.stem
            for number in count(2):
                if not path.exists() and not path.with_name(path.stem + csv_suffix).exists():
                    break
                path = path.with_name(f"{stem}_{number:02d}.png")
            mean_v, vpp_v = np.mean(data), float(np.ptp(data))
            vpp_uv = vpp_v * 1e6
            print(f"峰峰值: {vpp_uv:.9f} μV")
            from matplotlib import pyplot as plt
            fig, ax = plt.subplots(figsize=(9, 4), layout="constrained")
            try:
                ax.plot(range(1, len(data) + 1), (data - mean_v) * 1e6)
                ax.set(title=f"{kind} CH{channel} / 3458A / {cfg['nplc']:g} PLC / Vpp {vpp_uv:.3f} uV",
                       xlabel="Reading number", ylabel="Voltage relative to mean (uV)")
                ax.grid(alpha=0.3)
                path = save_figure_png(fig, path)
            finally:
                plt.close(fig)
            self.record(path, vpp_v=vpp_v)
            csv_path = path.with_name(path.stem + csv_suffix)
            with csv_path.open("x", newline="", encoding="utf-8-sig") as file:
                writer = csv.writer(file)
                writer.writerow(["峰峰值(uV)", f"{vpp_uv:.4f}"])
                writer.writerow([])
                writer.writerow(["采样点序号", "采样值(V)"])
                writer.writerows((i, f"{value:.9f}") for i, value in enumerate(data, 1))
            print(f"数据已保存到: {csv_path}")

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

    @staticmethod
    def _sync_groups(names, timer_name, inputs, source):
        """按首组接线解析触发源，换组时固定该板及其示波器输入。"""
        if (len(inputs) != 4 or any(type(i) is not int for i in inputs)
                or sorted(inputs) != [1, 2, 3, 4]):
            raise ValueError("sync_scope_inputs 须为示波器 1～4 的排列")
        if timer_name:
            first = dict(zip(inputs[:3], names))
            first[inputs[3]] = timer_name
        else:
            first = dict(zip(inputs, names))
        if type(source) is int:
            source = f"CH{source}"
        if not isinstance(source, str):
            raise ValueError("sync_trigger_source 请填板名或 CH1～CH4")
        source = source.strip().lower()
        if source in ("ch1", "ch2", "ch3", "ch4"):
            source = first.get(int(source[-1]))
        if source is None or source not in names and source != timer_name:
            raise ValueError("示波器触发源未接入首组，请检查板名、监视槽或示波器通道")
        ref = next((i for i, name in first.items() if name == source), inputs[3])
        others = [name for name in names if name != source]
        if timer_name and timer_name != source:
            others.insert(2, timer_name)
        if not others:
            raise ValueError("同步测量还需至少一路信号，请增加输出板或开启 Timer 监视")
        free = [i for i in inputs if i != ref]
        groups = [{ref: source, **dict(zip(free, others[k:k+3]))} for k in range(0, len(others), 3)]
        # 首组未满时仍将 Timer 监视线保留在预定的第四个接口。
        if timer_name and source in first.values() and len(first) < 4:
            groups[0] = first
        return ref, groups

    @staticmethod
    def _scope_wiring(wiring, timer_board, monitor_slot, source, commands_only):
        """返回每板实际通道、示波器输入到信号的对应关系及触发参考。"""
        if not isinstance(wiring, (list, tuple)) or len(wiring) != 4:
            raise ValueError("请依次填写示波器 CH1～CH4 接线")
        selected, connected = {}, {}
        for i, pair in enumerate(wiring, 1):
            if pair is None:
                continue
            if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                    or not isinstance(pair[0], str) or not pair[0]):
                raise ValueError(f"示波器 CH{i} 请填 (板名, 面板通道) 或 None")
            name, ch = pair
            if name == timer_board:
                if ch != "monitor" or monitor_slot is None:
                    raise ValueError(f"CH{i} 的 Timer 通道请填 'monitor' 并指定空闲监视槽")
            elif type(ch) is not int or ch < 1:
                raise ValueError(f"CH{i} 的面板通道须为从 1 开始的整数")
            if (name, ch) in connected.values():
                raise ValueError(f"示波器 CH{i} 重复接入了 {name} 的 {ch} 通道")
            connected[i] = (name, ch)
            if name != timer_board:
                selected.setdefault(name, []).append(ch)
        if not selected:
            raise ValueError("至少需要一个输出板通道")
        ref = None
        if not commands_only:
            if len(connected) < 2:
                raise ValueError("游标同步测量至少需要参考和待测两路")
            key = f"ch{source}" if type(source) is int else str(source).strip().lower()
            matches = [i for i, (name, _) in connected.items() if key in (name.lower(), f"ch{i}")]
            if len(matches) != 1:
                raise ValueError("触发源未接入或板名对应多路，请将 sync_trigger_source 设为已接入的 CH1～CH4")
            ref = matches[0]
        return selected, connected, ref

    def mixed_timer_sync(self, *, boards, channels, shots, timer_board, monitor_slot,
                         ttl, hdc_segments, ldc_segments, dds, awg, inputs, scale_s, positions,
                         scope_profiles, trigger_source, trigger_level, trigger_slope, scope_wiring=None):
        """每次对全部选中板卡发一个公共 Timer 触发，四输入示波器分组采集。"""
        from math import isfinite

        def finite(*values):
            return all(type(v) in (int, float) and isfinite(v) for v in values)

        kinds = {8: "TTL", 6: "HDC", 3: "DDS", 4: "DDS_LITE", 5: "AWG", 7: "LDC"}
        limits = {8: 32, 6: 8, 3: 4, 4: 4, 5: 4, 7: 32}
        cfg = self.cfg["timer_trigger"]
        if type(shots) is not int or shots < 1:
            raise ValueError("sync_shots 须为正整数")
        if (cfg["group"] not in ("A", "B") or not finite(cfg["period_us"], cfg["high_us"])
                or not 0.008 <= cfg["high_us"] <= cfg["period_us"] <= (2**32-1)*0.008):
            raise ValueError("Timer 组须为 A 或 B，脉宽至少 8 ns 且不超过周期")
        manual = boards == "mapped"
        if manual:
            selected, connected, ref = self._scope_wiring(
                scope_wiring, timer_board, monitor_slot, trigger_source, self.commands_only)
            boards = list(selected)
            if (timer_board, "monitor") not in connected.values():
                monitor_slot = None
        with self.bench("scope") as (apxi, instruments):
            timer = apxi.cards.get(timer_board)
            if timer is None or timer.card_type != 2:
                raise ValueError(f"找不到 Timer 板 {timer_board}")
            available = sorted((c for c in apxi.cards.values() if c.card_type in kinds),
                               key=lambda c: (list(kinds).index(c.card_type), c.name))
            names = [c.name for c in available] if boards == "all" else (
                [boards] if isinstance(boards, str) else list(boards))
            if not names or len(names) != len(set(names)) or not set(names) <= {c.name for c in available}:
                raise ValueError(f"请选择不重复的输出板，当前可用 {[c.name for c in available]}")
            if not isinstance(channels, dict):
                raise ValueError("sync_channels 请用 {板名: 面板通道} 填写")
            cards = [apxi.cards[name] for name in names]
            slots = [c.slot for c in cards]
            if monitor_slot is not None:
                if any(c.slot == monitor_slot for c in apxi.cards.values()):
                    raise ValueError(f"监视槽 {monitor_slot} 已占用，请改为空闲槽或设为 None")
                slots.append(monitor_slot)
            if (len(slots) > 16 or any(type(s) is not int or s not in range(2, 19) or s == 10 for s in slots)
                    or len(set(slots)) != len(slots)):
                raise ValueError(f"面板槽 {slots} 必须互异且在 2～18 内，排除 10")
            plan, labels, carriers = [], {}, {}
            for card in cards:
                name, code = card.name, card.card_type
                kind = kinds[code]
                output_channels = selected[name] if manual else [channels.get(name, 1)]
                if any(type(ch) is not int or not 1 <= ch <= limits[code] for ch in output_channels):
                    raise ValueError(f"{name} 的面板通道须为 1～{limits[code]}")
                labels[name] = f"{name} CH" + "/".join(map(str, output_channels))
                if kind == "TTL":
                    if (not finite(*ttl.values()) or ttl["voltage"] not in (3.3, 5)
                            or type(ttl["pulses"]) is not int or ttl["pulses"] < 1 or ttl["delay_ns"] < 0
                            or min(ttl["width_ns"], ttl["low_ns"]) < 4):
                        raise ValueError("请检查 TTL 电压、脉冲数、高低宽度和延迟")
                    params = ttl
                elif kind in ("HDC", "LDC"):
                    rows, limit = (hdc_segments, 20) if kind == "HDC" else (ldc_segments, 10)
                    if not 1 <= len(rows) <= 2048:
                        raise ValueError(f"{name} 请填写 1～2048 段")
                    for row in rows:
                        if (len(row) != 6 or not finite(*row) or max(abs(row[0]), abs(row[1])) > limit
                                or abs(row[2]) > 700 or not 1 <= round(row[3]/2) < 2**32 or min(row[4:]) < 0):
                            raise ValueError(f"{name} 段参数无效 {row}")
                    params = [ldc_segment(*row) for row in rows]
                else:
                    rf = awg if kind == "AWG" else dds
                    if (not finite(*rf.values()) or not 0 < rf["amplitude"] <= 1
                            or not 0 <= rf["phase_deg"] <= 360 or rf["duration_us"] < 0.12
                            or not 0 < rf["frequency_mhz"] <= {3: 2000, 4: 1000, 5: 500}[code]):
                        raise ValueError(f"请检查 {name} 的频率、幅度、初相和时长")
                    carriers[name] = rf["frequency_mhz"]
                    params = tone(**rf)
                    if kind == "AWG":
                        delay = self.cfg["awg_trigger_delay_us"]
                        if self.cfg["awg_mode"] not in (32, 64, 128) or not finite(delay) or delay < 0:
                            raise ValueError("AWG 模式为 32、64、128，触发延迟须非负")
                        params.update(freq_ramp_time=10, amp_ramp_time=10, amp_ramp_cnt=2)
                    else:
                        kind = "DDS"
                plan.append((card, kind, output_channels, params))
            print("每次同步触发全部选中板卡，配置前将清理这些板的全部通道。")
            print("，".join(f"{labels[c.name]}（槽 {c.slot}）" for c in cards))
            groups = [None]
            if not self.commands_only:
                scope = instruments["scope"]
                monitor = timer_board if monitor_slot is not None else None
                if monitor:
                    labels[monitor] = f"{monitor} Monitor"
                if not manual:
                    ref, groups = self._sync_groups(names, monitor, inputs, trigger_source)
                if (not finite(scale_s, *positions) or scale_s <= 0 or len(positions) != 4
                        or trigger_slope not in ("RISE", "FALL")
                        or trigger_level is not None and not finite(trigger_level)):
                    raise ValueError("请核对时基、四路位置、触发电平及边沿 RISE/FALL")
                profiles = {}
                for name in labels:
                    typ = "TIMER" if name == monitor else kinds[apxi.cards[name].card_type]
                    profile = scope_profiles.get(name, scope_profiles.get(typ))
                    if (not profile or len(profile) != 3 or not finite(*profile)
                            or profile[0] <= 0 or profile[2] not in (50, 1e6)
                            or typ in ("HDC", "LDC", "TIMER") and profile[2] != 1e6):
                        raise ValueError(f"{name} 请检查量程、门限和端接，直流板和 Timer 要用 1 MΩ")
                    profiles[name] = profile
                if manual:
                    # 用唯一信号名区分同板多路，保留板级量程、端接与载波采样检查。
                    group = {i: name if name == monitor else f"{name}_CH{ch}"
                             for i, (name, ch) in connected.items()}
                    labels = {group[i]: (labels[name] if name == monitor else f"{name} CH{ch}")
                              for i, (name, ch) in connected.items()}
                    profiles = {group[i]: profiles[name] for i, (name, _) in connected.items()}
                    carriers = {group[i]: carriers[name] for i, (name, _) in connected.items() if name in carriers}
                    groups = [group]
                ref_name = groups[0][ref]
                level = profiles[ref_name][1] if trigger_level is None else trigger_level
                folder = self.module_folder("Timer", "26_跨板同步")
                run_id = uuid4().hex[:8]
                print(f"触发及 Δt 参考 {labels[ref_name]} → CH{ref}，{trigger_slope}，{level:g} V，共 {len(groups)} 组")

            def fire():
                self._fire_timer_slots(timer, slots)

            for group_id, group in enumerate(groups, 1):
                if group is not None:
                    display = {i: labels[name] for i, name in sorted(group.items())}
                    loads = {i: profiles[name][2] for i, name in group.items()}
                    self.ready(f"第 {group_id}/{len(groups)} 组，" + "，".join(
                        f"{label} → 示波器 CH{i}（{loads[i]:g} Ω）" for i, label in display.items()))
                    self.configure_scope(scope, display, scale_s, profiles[ref_name][0],
                                         positions_div=dict(enumerate(positions, 1)), input_terminations=loads)
                    for i, name in group.items():
                        scope.channel(i).scale = profiles[name][0]
                    self.check_scope(scope)
                with ExitStack() as stack:
                    stack.enter_context(self.timer_monitor_route(timer, monitor_slot))
                    for card, kind, _, _ in plan:
                        stack.enter_context(self.output(card, kind))
                    for card, kind, output_channels, params in plan:
                        if kind == "TTL":
                            self.program_ttl(card, output_channels, **params)
                        elif kind in ("HDC", "LDC"):
                            self.program_dc(card, output_channels, params)
                        else:
                            self.program_rf(card, kind, [ch-1 for ch in output_channels], [params], explicit_tone=True)
                    for shot in range(1, shots+1):
                        if self.commands_only:
                            if shot > 1:
                                self._wait_for_output_step(timer, f"跨板同步第 {shot} 次")
                            fire()
                            print(f"第 {shot} 次 Timer 已触发面板槽 {slots}")
                            continue
                        scope.cursor.set_function("OFF")
                        self.scope_single(scope, f"CH{ref}", level, fire, slope=trigger_slope)
                        path = self.path(folder, f"{run_id}_组{group_id:02d}_{ref_name}_{trigger_slope}_第{shot:02d}次")
                        print(f"总览 {self.scope_screenshot(scope, path)}")
                        edges, links = {}, {}
                        for i, name in group.items():
                            if i == ref:
                                continue
                            t, v = self.scope_waveform(scope, f"CH{i}")
                            self._check_sync_sampling(t, carriers.get(name))
                            transitions = rising_edges(t, v, profiles[name][1])
                            if not len(transitions):
                                raise RuntimeError(f"{labels[name]} 未找到上升沿，请检查总览、接线和门限")
                            links[i] = labels[name]
                            edges[labels[name]] = float(transitions[0])
                        self._timer_cursor_screenshots(scope, path, ref, level, edges, links, scale_s,
                                                       reference_label=labels[ref_name], slope=trigger_slope,
                                                       carrier_mhz=carriers.get(ref_name))

    @staticmethod
    def _check_sync_sampling(t, carrier_mhz):
        if carrier_mhz and (t[1]-t[0])*carrier_mhz*1e6 > 0.25:
            raise ValueError("载波每周期采样不足 4 点，请缩短时基或增加记录长度")

    def _timer_cursor_screenshots(self, scope, path, monitor_input, threshold_v, edges, links, scale_s,
                                  *, reference_label="Timer", slope="RISE", carrier_mhz=None):
        """同一帧内标出触发参考沿与各路首个上升沿。"""
        time_s, voltage_v = self.scope_waveform(scope, f"CH{monitor_input}")
        self._check_sync_sampling(time_s, carrier_mhz)
        sign = 1 if slope == "RISE" else -1
        reference = rising_edges(time_s, sign * voltage_v, sign * threshold_v)
        if not len(reference):
            raise RuntimeError(f"{reference_label} 示波器 CH{monitor_input} 没有采到 {slope} 触发沿，请检查监视线和触发门限")
        ref_s = float(min(reference, key=abs))
        cursor = scope.cursor
        cursor.set_function("WAVEform")
        cursor.set_mode("INDependent")
        scope.write("CURSor:VBArs:UNIts SEConds")
        tolerance_s = max(float(time_s[1] - time_s[0]), scale_s / 100)
        for index, label in links.items():
            edge_s = edges[label]
            cursor.set_source(f"CH{index}")
            cursor.set_vbar_position(1, ref_s)
            cursor.set_vbar_position(2, edge_s)
            scope.wait_opc()
            actual_ref_s = cursor.get_vbar_position(1)
            actual_edge_s = cursor.get_vbar_position(2)
            delta_s = abs(cursor.get_vbar_delta())
            self.check_scope(scope)
            if not (abs(actual_ref_s - ref_s) <= tolerance_s
                    and abs(actual_edge_s - edge_s) <= tolerance_s):
                raise RuntimeError(f"{reference_label} → {label} 的示波器光标位置与上升沿不一致，请核对时基和缩放")
            if not abs(delta_s - abs(actual_edge_s - actual_ref_s)) <= 2 * tolerance_s:
                raise RuntimeError(f"{reference_label} → {label} 的 Cursors Δt 与两条游标位置不一致")
            signed_ns = (-delta_s if actual_edge_s < actual_ref_s else delta_s) * 1e9
            print(f"{reference_label} CH{monitor_input} → 示波器 CH{index}（{label}）  Cursors Δt = {signed_ns:.3f} ns")
            name = f"{path.stem}_{reference_label.replace(' ', '_')}CH{monitor_input}_至_{label.replace(' ', '_')}_示波器CH{index}"
            screenshot = self.scope_screenshot(scope, path.with_name(f"{name}.png"))
            print(f"截图 {screenshot}")

    def synchronized_outputs(self, folder, kind):
        folder = self.module_folder(kind, folder)
        cfg = self.cfg[f"{kind.lower()}_sync"]
        channels = cfg["channels"]
        if kind == "HDC":
            self.check_hdc_channels(channels, self.cfg["scope"]["inputs"])
            if len(channels) != 3:
                raise ValueError("HDC 同步须指定三路，触发次数须为正整数")
            delays = []
        if type(cfg["shots"]) is not int or cfg["shots"] < 1:
            raise ValueError("同步触发次数须为正整数")
        with self.bench("scope") as (apxi, instruments):
            card, timer, scope = self.card(apxi, kind.lower()), self.card(apxi, "timer"), instruments.get("scope")
            monitor_input = cfg.get("monitor_scope_input") if kind in ("LDC", "TTL") else None
            measure_ttl = kind == "TTL" and monitor_input is not None
            monitor_slot = cfg.get("monitor_slot") if kind == "LDC" or measure_ttl else None
            if monitor_slot is not None and (type(monitor_slot) is not int or monitor_slot not in range(2, 19)
                                             or monitor_slot in (10, card.slot)):
                raise ValueError(f"Timer 监视槽须填 2–18，跳过槽 10 和 {kind} 实际槽 {card.slot}")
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
                    if measure_ttl:
                        scope.channel(monitor_input).scale = cfg["monitor_v_div"]
                        self.check_scope(scope)
                with self.timer_monitor_route(timer, monitor_slot), self.output(card, kind, f"{voltage_label}CH {channels} · 第 1 次"):
                    if kind in ("LDC", "HDC"):
                        segments = [ldc_segment(*segment) for segment in cfg["segments"]]
                        self.program_dc(card, channels, segments)
                    else:
                        self.program_ttl(card, channels, voltage, cfg["width_ns"], cfg["pulses"],
                                         low_ns=cfg.get("low_ns"), delay_ns=cfg.get("delay_ns", 0))
                    for attempt in range(1, cfg["shots"] + 1):
                        if self.commands_only:
                            if attempt > 1:
                                self._wait_for_output_step(card, f"下一组 {voltage_label}CH {channels} · 第 {attempt} 次")
                            self.fire_timer(timer, card, monitor_slot)
                            self.manual_point(card, f"{voltage_label}CH {channels} · 同步触发槽 {slots_text} · 第 {attempt} 次")
                            continue
                        self.scope_single(scope, f"CH{trigger_input}", scope_trigger_v,
                                          lambda: self.fire_timer(timer, card, monitor_slot))
                        prefix = voltage_label
                        if kind == "HDC":
                            prefix = card.name + "_" + "_".join(f"CH{ch}" for ch in channels) + "_"
                        path = self.path(folder, f"{prefix}{termination:g}ohm_第{attempt:02d}次")
                        if not measure_ttl:
                            path = self.scope_screenshot(scope, path)
                        edges = {}
                        for index, label in links.items():
                            time_s, voltage_v = self.scope_waveform(scope, f"CH{index}")
                            transitions = rising_edges(time_s, voltage_v, edge_v)
                            if not len(transitions):
                                raise RuntimeError(f"{label} 没有采到上升沿")
                            edges[label] = float(transitions[0])
                        if measure_ttl:
                            print(f"{termination:g} Ω · 第 {attempt} 次（Δt = TTL 上升沿 − Timer 上升沿）")
                            self._timer_cursor_screenshots(scope, path, monitor_input, scope_trigger_v,
                                                           edges, links, cfg["scope_s_div"])
                            continue
                        skew = max(edges.values()) - min(edges.values())
                        self.record(path, skew_s=skew)
                        if kind == "HDC":
                            a, b, c = edges.values()
                            delays.append(((b-a)*1e6, (c-a)*1e6, (c-b)*1e6, skew*1e6))
                            print(f"第 {attempt} 次，三路最大时差 {skew*1e6:.6g} µs")
            if kind == "HDC" and delays:
                labels = list(edges)
                pairs = [f"{labels[j]} − {labels[i]} (µs)" for i, j in ((0, 1), (0, 2), (1, 2))]
                report = path.with_name(f"{path.stem}_同步汇总.csv")
                with report.open("x", newline="", encoding="utf-8-sig") as stream:
                    writer = csv.writer(stream)
                    writer.writerow(["次数", *pairs, "三路最大时差 (µs)"])
                    for shot, row in enumerate(delays, 1):
                        writer.writerow([shot, *row])
                    if len(delays) > 1:
                        spans = [max(col)-min(col) for col in zip(*delays)]
                        writer.writerow(["跨次极差", *spans])
                        print(f"各通道对跨次时差极差的最大值 {max(spans[:3]):.6g} µs")
                print(f"本轮最大时差 {max(row[-1] for row in delays):.6g} µs，明细 {report}")

    @staticmethod
    def program_ttl(card, channels, voltage, width_ns, pulses, *, low_ns=None, delay_ns=0):
        selected = [ch - 1 for ch in channels]
        low_ns = width_ns if low_ns is None else low_ns
        if (type(pulses) is not int or pulses <= 0 or min(width_ns, low_ns) < 4 or delay_ns < 0):
            raise ValueError("TTL 周期数须为正整数，高低宽度至少 4 ns，延迟非负")
        high_us, low_us = (round(ns / 4) * 0.004 for ns in (width_ns, low_ns))
        apply(card.set_output_voltage, voltage)
        params = [dict(repeat_num=pulses, low_width=low_us, high_width=high_us,
                       duration_time=(high_us + low_us) * pulses, delay=delay_ns / 1000)]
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

    def _ttl_period_results(self, scope, source):
        """停采后等 MEAS1 刷新。统计总体由示波器给出，与波形边沿数分开。"""
        deadline = monotonic() + self.cfg["scope"]["capture_timeout_s"]
        sleep(self.cfg["scope"]["settle_s"])
        while True:
            stats = scope.measure.read_statistics(1)
            value = scope.measure.read(1)
            self.check_scope(scope)
            count = stats["count"]
            if (0 < count < 1e30 and 0 < value < 1e30
                    and 0 < stats["min"] <= stats["max"] < 1e30 and 0 < stats["mean"] < 1e30
                    and (count == 1 or 0 <= stats["stddev"] < 1e30)):
                return value, stats
            if monotonic() >= deadline:
                raise TimeoutError(f"示波器 CH{source} 周期统计无效，未截图。当前值 {value} s，统计 {stats}")
            sleep(0.1)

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
                        low = cfg.get("low_ns")
                        if isinstance(low, dict):
                            low = low.get(width_ns)
                        low = width_ns if low is None else low
                        period_ns = width_ns + low
                        if not self.commands_only:
                            if test == "pulse" and "scope_s_div_by_width" in cfg:
                                scope_div = cfg["scope_s_div_by_width"].get(width_ns, 0)
                                scope_div = max(scope_div, period_ns * cfg["pulses"] * 1e-9 / 8)
                            elif "scope_s_div" in cfg:
                                scope_div = cfg["scope_s_div"]
                            else:
                                scope_div = period_ns * 1e-9 * cfg["display_cycles"] / 10
                            if test == "jitter":
                                scope_div = max(scope_div, period_ns * 1e-9 / 2)
                            threshold_v = cfg.get("trigger_v", voltage / 2)
                            self.configure_scope(scope, {source: f"TTL CH{channel}"}, scope_div, cfg["scope_v_div"], cfg["termination_ohm"])
                            if test == "jitter":
                                scope.measure.set_gating("OFF")
                                scope.measure.configure(1, "PERIOD", f"CH{source}")
                                scope.measure.set_statistics_mode("ALL")
                                scope.measure.clear_statistics()
                            else:
                                scope.measure.configure(1, "HIGH", f"CH{source}")
                                scope.measure.configure(2, "LOW", f"CH{source}")
                        with self.output(card, "TTL", f"CH{channel} · {voltage:g} V · {width_ns:g} ns"):
                            self.program_ttl(card, [channel], voltage, width_ns, cfg["pulses"],
                                             low_ns=low, delay_ns=cfg.get("delay_ns", 0))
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
                            captures = cfg.get("captures", 1)
                            if type(captures) is not int or captures < 1:
                                raise ValueError("示波器采集次数须为正整数")

                            def capture_periods():
                                self.scope_single(scope, f"CH{source}", threshold_v, fire)
                                time_s, values = self.scope_waveform(scope, f"CH{source}")
                                edges = rising_edges(time_s, values, threshold_v)
                                periods.extend(np.diff(edges))
                                return time_s, edges

                            for _ in range(captures):
                                time_s, edges = capture_periods()
                            if test == "jitter":
                                value, stats = self._ttl_period_results(scope, source)
                                if stats["count"] == 1:
                                    if input(f"周期统计只有 1 个样本。输入 1 确认 TTL CH{channel} 再输出 "
                                             f"{cfg['pulses']} 个周期补采一次，其他输入取消：").strip() != "1":
                                        raise KeyboardInterrupt("已取消补采，未截图")
                                    time_s, edges = capture_periods()
                                    value, stats = self._ttl_period_results(scope, source)
                                    if stats["count"] < 2:
                                        raise RuntimeError("补采后周期统计仍只有 1 个样本，未截图。请检查示波器统计设置。")
                                if len(periods) < 2:
                                    raise RuntimeError("未采到完整 TTL 周期")
                                print(f"测量 1  周期  CH{source}  当前 {value * 1e9:.4f} ns  "
                                      f"最小 {stats['min'] * 1e9:.4f} ns  最大 {stats['max'] * 1e9:.4f} ns  "
                                      f"平均 {stats['mean'] * 1e9:.4f} ns  标准差 {stats['stddev'] * 1e12:.2f} ps  "
                                      f"总体 {stats['count']}", flush=True)
                                if input("请在示波器打开「结果表 → 测量」，确认周期统计和波形同屏后按 Enter 截图，"
                                         "输入 q 取消：").strip():
                                    raise KeyboardInterrupt("已取消截图")
                                sleep(self.cfg["scope"]["settle_s"])
                            name = f"CH{channel}_{voltage:g}V_{width_ns:g}ns"
                            if low != width_ns:
                                name += f"_低{low:g}ns"
                            path = self.scope_screenshot(scope, self.path(folder, name))
                            if test == "pulse":
                                self.record(path, pulses=len(edges), period_mean_ns=float(np.mean(periods) * 1e9) if periods else None)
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
                with self.output(ldc, "LDC", f"量程 ±{range_v:g} V · LDC {input_v:+g} V"):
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

    def _camera_link_scan(self, camera, timeout_s):
        """使能 CXP 后先发现链路。LABEL=1 才能从扫描切到手动配置。"""
        ctrl = camera.MB_CXP_CAM_CFG_SATTE_CTRL
        label = camera.MB_CXP_CAM_CFG_SATTE_LABLE
        # reset_device 不保证清空 MB。上次在手动配置中断时，LABEL 仍可能为 1。
        if camera.read_reg(ctrl * 4) == 2:
            apply(camera.write_reg, camera.BRAM_REG_CFG_EXIT_FLAG * 4, camera.BRAM_REG_CFG_EXIT_FLAG_SET)
            apply(camera.write_reg, ctrl * 4, 3)
            self.wait_value(lambda: camera.read_reg(label * 4), lambda value: value == 3,
                            timeout_s, "CXP 退出上次手动配置")
        apply(camera.write_reg, ctrl * 4, 0)
        self.wait_value(lambda: camera.read_reg(label * 4), lambda value: value == 0,
                        timeout_s, "CXP 等待 MB 回到空闲")
        print("CXP 已空闲，MB LABEL = 0")
        apply(camera.write_reg, camera.BRAM_REG_CFG_EXIT_FLAG * 4, camera.BRAM_REG_CFG_EXIT_FLAG_CLEAR)
        apply(camera.write_reg, ctrl * 4, 1)
        print("CXP 链路扫描，等待 MB LABEL = 1")
        try:
            self.wait_value(lambda: camera.read_reg(label * 4), lambda value: value == 1,
                            timeout_s, "CXP 链路扫描")
        except TimeoutError as exc:
            raise TimeoutError(f"{exc}，CTRL={camera.read_reg(ctrl * 4)}。"
                               "未进入相机配置，请检查相机供电和 CXP 连接。") from exc
        print("CXP 链路扫描完成，MB LABEL = 1")

    def _camera_wait_ready(self, camera, timeout_s):
        """手动配置期间以滨松厂商寄存器的有效应答为准，避免把旧 LABEL 当成就绪。"""
        def vendor_word():
            camera._bram_send_instr(camera.BRAM_INSTR_READ_ONLY, camera.CAM_DEV_VENDOR_NAME0_REG)
            if not camera._bram_wait_done():
                raise TimeoutError("CXP 读取厂商信息时 BRAM 指令未完成，未下发相机配置")
            return camera._bram_read_back()

        try:
            vendor = self.wait_value(vendor_word, lambda value: value not in (0, 0xFFFFFFFF),
                                     timeout_s, "CXP 等待滨松厂商信息")
        except TimeoutError as exc:
            ctrl = camera.read_reg(camera.MB_CXP_CAM_CFG_SATTE_CTRL * 4)
            label = camera.read_reg(camera.MB_CXP_CAM_CFG_SATTE_LABLE * 4)
            raise TimeoutError(f"{exc}，MB CTRL={ctrl}，LABEL={label}。"
                               "相机未有效应答，已停止初始化，未触发。") from exc
        print(f"CXP 相机已应答，Vendor Word0 = 0x{vendor:08x}")

    @staticmethod
    def _save_camera_fixed_scale_report(camera, image, path):
        """按参考帧的灰阶范围绘制报告。SDK 原图、BIN 和统计仍保留实测值。"""
        from io import BytesIO
        from matplotlib import pyplot as plt

        with plt.rc_context():
            camera.set_high_quality_plot_style()
            fig, ax = plt.subplots(figsize=(15, 10), dpi=300)
            try:
                pixels = ax.imshow(image, cmap="gray", interpolation="none", vmin=41, vmax=313)
                ax.set_title("16-bit Grayscale Image")
                ax.axis("off")
                fig.colorbar(pixels, ax=ax, fraction=0.046, pad=0.04, ticks=range(50, 301, 50))
                with BytesIO() as output:
                    fig.savefig(output, format="png", dpi=300, bbox_inches="tight", pad_inches=0.1)
                    return write_png(path, output.getvalue())
            finally:
                plt.close(fig)

    @staticmethod
    def _camera_timeout_detail(before, after, tick_before, tick_after):
        if after["RX_FRAMES_COUNT"] != before["RX_FRAMES_COUNT"]:
            return "CXP 接收帧数变化但可读图片数未增加，请核对丢帧、CRC 和 DMA 写入。"
        if after["RX_COUNT"] != before["RX_COUNT"]:
            return "CXP 收到了新包但未收到完整新帧，请核对流 ID、丢包和 CRC。"
        if tick_after != tick_before:
            return "触发时间戳变化但 CXP 未收到新包，请核对相机 BNC 触发输入、采集状态和 CXP 链路。"
        return "触发时间戳和 CXP 收包数均未变化，请核对 Timer 触发路径及相机 BNC 触发连接。"

    def camera_capture(self, folder):
        """保留只需报告归档的调用入口。"""
        import numpy as np

        with self.camera_frame(folder) as capture:
            if capture is None:
                return
            camera, base_addr, folder_path = capture
            success = camera.image_acquisition_and_storage(
                start_addr=base_addr, img_width=self.cfg["camera"]["width"], img_height=self.cfg["camera"]["height"],
                folder_path=folder_path, start_addr_result=base_addr,
                size=[32, 32], chunk_size=4096 * 8, dtype=np.int16,
            )
            if not success:
                raise RuntimeError(f"相机图像采集或保存失败，请检查 {folder_path}")
        return success

    @contextmanager
    def camera_frame(self, folder, *, picture_folder=None):
        """保持当前设备连接，交给调用方保存一次新帧，随后归档同一帧并绘制报告。"""
        folder = self.module_folder("Camera", folder)
        cfg = self.cfg["camera"]
        width, height = cfg["width"], cfg["height"]
        with self.bench() as (apxi, _):
            camera = self.card(apxi, "camera")
            timer = self.card(apxi, "timer")
            if camera.card_type != 0x0B or (width, height) != (4096, 2304):
                raise ValueError("当前相机流程适用 CXP 4096×2304 配置")
            if timer.card_type != 0x02 or not 2 <= camera.slot <= 18 or camera.slot == 10:
                raise ValueError("请核对 Timer 板卡和 Camera 面板槽位")
            if not all(callable(getattr(camera, name, None)) for name in
                       ("reset_device", "start_dma_burst", "cam_hamamatsu_init", "image_acquisition_and_storage")):
                raise RuntimeError("请使用 2.1.6.3 Camera 驱动，重启内核并重新运行前四个配置单元")
            if cfg["initialize"] and (type(cfg["exposure_steps"]) is not int
                                      or not 1 <= cfg["exposure_steps"] <= 250000000):
                raise ValueError("曝光档位须为 1 到 250000000 之间的整数")
            slot = cfg.get("timer_slot")
            target = camera
            if slot is not None:
                if type(slot) is not int or not 2 <= slot <= 18 or slot == 10:
                    raise ValueError("camera_timer_slot 应为 None 或面板槽号 2–18，跳过槽 10")
                target = next((card for card in apxi.cards.values() if card.slot == slot), None)
                if target is None:
                    raise ValueError(f"面板槽 {slot} 无可识别板卡，请核对 Shell 5 的板卡清单")
            self.ready(f"确认 {camera.name} 为 CXP，滨松相机已照明。接线：Timer 监视输出 → 相机 BNC 外触发输入。"
                       f"{timer.name} 仅触发面板槽 {target.slot}（{target.name}）。"
                       + ("该槽板卡也会收到脉冲，请先确认其输出状态。" if target is not camera else "")
                       + ("本步会复位相机卡并初始化。" if cfg["initialize"] else "沿用相机和 DMA 现有配置。"))

            def read(word):
                value = camera.read_reg(word * 4)
                if value is None:
                    raise RuntimeError(f"{camera.name} 寄存器 0x{word:04X} 读取失败")
                return value

            def write(word, value):
                apply(camera.write_reg, word * 4, value)

            def stream_stats():
                counts = {}
                for name in ("RX_COUNT", "DROP_COUNT", "RX_FRAMES_COUNT", "WRONGID_DROP_COUNT",
                             "DROP_FRAMES_COUNT", "STREAM_ID_STATUS", "CRC_COUNT"):
                    counts[name] = read(getattr(camera, "BRAM_REG_RBACK_ADDR_" + name))
                    print(f"STREAM_{name} = {counts[name]}")
                return counts

            for word in (0x0000, 0x0109, 0x010A):
                print(f"版本寄存器 0x{word:04X} = {read(word):04x}")
            if cfg["initialize"]:
                camera.reset_device()
                sleep(1)
                print(f"复位后 CTRL={read(0x46)} LABEL={read(0x119)}")
                write(0x001C, cfg["frame_stride_bytes"])
                write(0x002C, cfg["result_offset_bytes"])
                write(0x0045, 1)
                write(0x0045, 0)
                write(0x0008, 0x1F)
                print(f"CXP 使能 = {read(0x0008):04x}")
                # CXP 使能后留出收发器恢复时间，再启动扫描。
                sleep(3)
                self._camera_link_scan(camera, cfg.get("link_timeout_s", 60))
                ctrl = camera.MB_CXP_CAM_CFG_SATTE_CTRL
                write(ctrl, 2)
                sleep(1.5)
                print(f"MB CTRL = {read(ctrl):04x}, LABEL = {read(camera.MB_CXP_CAM_CFG_SATTE_LABLE):04x}")
                write(camera.BRAM_REG_CFG_EXIT_FLAG, camera.BRAM_REG_CFG_EXIT_FLAG_CLEAR)
                write(camera.BRAM_REG_CFG_MODE, camera.BRAM_REG_CFG_MODE_MANUAL)
                sleep(1.5)
                self._camera_wait_ready(camera, cfg["timeout_s"])
                camera.hamamatsu_cam_cfg_user_override = {
                    "CAM_SUBARRAY_H_POS_REG": 0, "CAM_SUBARRAY_H_SIZE_REG": width,
                    "CAM_SUBARRAY_V_POS_REG": 0, "CAM_SUBARRAY_V_SIZE_REG": height,
                    "CAM_GLOBAL_RESET_MODE_REG": camera.GLOBAL_RESET_ON,
                    "CAM_EXP2_SET_REG": cfg["exposure_steps"],
                }
                camera.start_dma_burst(width, height)
                status = camera.cam_hamamatsu_init(camera.hamamatsu_cam_cfg_user_override)
                if status != 0:
                    raise RuntimeError(f"相机初始化返回 {status}")
                write(camera.BRAM_REG_CFG_EXIT_FLAG, camera.BRAM_REG_CFG_EXIT_FLAG_SET)
                write(ctrl, 3)
                self.wait_value(lambda: read(camera.MB_CXP_CAM_CFG_SATTE_LABLE), lambda value: value == 3,
                                cfg["timeout_s"], "CXP 等待正常轮询")
                print(f"MB CTRL = {read(ctrl):04x}")

            stride = read(0x001C)
            if stride != cfg["frame_stride_bytes"] or stride < width * height * 2:
                raise RuntimeError(f"相机帧地址步长与固定参数不符：{stride}")
            before = stream_stats()
            baseline = read(0x0124)
            tick_before = read(0x0115)
            print(f"触发前 Pic Num={baseline}，W_TIMER_TICK_TRIG=0x{tick_before:08X}")
            write(0x00FD, 0)
            if read(0x00FD) != 0:
                raise RuntimeError("Camera 触发模式 0x00FD 未读回 0，未发送触发")
            try:
                write(0x00FE, 1)
            finally:
                write(0x00FE, 0)
            # 监视输出跟随同一个目标槽，触发表只有一项。指定槽 5 时对应 0x104。
            with self.timer_monitor_route(timer, target.slot) as monitor_value:
                print(f"Timer 监视输出 0x00EF = 0x{monitor_value:03X}，目标槽 {target.slot}（{target.name}）")
                self.fire_timer(timer, target)
                print(f"Timer {self.cfg['timer_trigger']['group']} 组已执行槽 {target.slot} 的单脉冲指令")
                if self.commands_only:
                    print(f"已向 {target.name} 发送触发指令，跳过图像读取和保存。")
                    yield None
                    return
                try:
                    frame = self.wait_value(lambda: read(0x0124), lambda value: value > baseline,
                                            cfg["timeout_s"], "Timer 触发后等待新图像")
                except TimeoutError as exc:
                    tick_after = read(0x0115)
                    after = stream_stats()
                    reason = self._camera_timeout_detail(before, after, tick_before, tick_after)
                    raise TimeoutError(
                        f"{exc}。Timer 目标槽 {target.slot}，Camera 槽 {camera.slot}，W_TIMER_TICK_TRIG 0x{tick_before:08X} → 0x{tick_after:08X}，"
                        f"RX_COUNT {before['RX_COUNT']} → {after['RX_COUNT']}，"
                        f"RX_FRAMES {before['RX_FRAMES_COUNT']} → {after['RX_FRAMES_COUNT']}。{reason}"
                    ) from None
            print(f"Pic Num = {frame:08x}")
            for word, name in ((0x0125, "Current Result1 Valid Num"), (0x0126, "Current Result2 Valid Num"),
                               (0x0115, "W_TIMER_TICK_TRIG"), (0x0127, "Next Pic Addr"),
                               (0x0128, "Next Atom1 EAddr"), (0x0129, "Next Atom2 EAddr")):
                print(f"{name} = {read(word):08x}")
            stream_stats()
            if frame != baseline + 1:
                raise RuntimeError(f"单次触发取得 {frame - baseline} 帧，请检查外部触发和相机状态")

            from matplotlib import pyplot as plt
            from shutil import copyfile

            base_addr = (frame - 1) * stride
            path = self.path(folder, f"{camera.name}_实际采集_{width}x{height}_报告图")
            raw_dir = path.parent / f"{camera.name}_frame_{frame}_{uuid4().hex[:8]}"
            files = ("original_image.bin", "original_image.png", "array_result_1.txt", "array_result_2.txt")
            save_dir = raw_dir if picture_folder is None else (PROJECT_DIR / picture_folder).resolve()
            # SDK 使用固定文件名，复测时单独保存，防止混入历史数据。
            if any((save_dir / name).exists() for name in files):
                save_dir = save_dir / raw_dir.name
            save_dir.mkdir(parents=True, exist_ok=True)
            print(f"SDK 保存目录 {save_dir}")
            figures = set(plt.get_fignums())
            try:
                with plt.rc_context():
                    yield camera, base_addr, str(save_dir)
            finally:
                for number in set(plt.get_fignums()) - figures:
                    plt.close(number)
            binary = save_dir / "original_image.bin"
            if (not all((save_dir / name).is_file() and (save_dir / name).stat().st_size for name in files)
                    or binary.stat().st_size != width * height * 2):
                raise RuntimeError(f"相机图像采集或保存不完整，请检查 {save_dir}")
            if save_dir != raw_dir:
                raw_dir.mkdir()
                for name in files:
                    copyfile(save_dir / name, raw_dir / name)
            print(f"采集目录 {raw_dir}")
            # BIN 中相邻像素已经交换，报告和灰度统计共用这帧 16 位数据。
            image = camera.load_binary_as_matrix(binary, rows=height, cols=width,
                                                 byte_order="big-endian", data_type="uint16")
            path = self._save_camera_fixed_scale_report(camera, image, path)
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
