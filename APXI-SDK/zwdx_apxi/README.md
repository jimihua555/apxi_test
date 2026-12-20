# ZWDX APXI 标准 gRPC 客户端

这是第二代标准 API 的 Python 客户端，不再计算 Ramp 或打包 FPGA 数据。
下位机需运行包含 `apxi.v1.StandardApi` 的新程序；旧协议服务不能直接使用此包。

## 使用

在 `sdk/python` 目录运行：

```bash
python -m pip install -r zwdx_apxi/requirements.txt
```

```python
from zwdx_apxi import APXI

dev = APXI("192.168.119.61", timeout=30)  # 只传 IP，端口固定为 50051
print(dev.query_dev_info())
print(dev.cards)

dev.dds0.open([0])
result = dev.dds0.config_normal(
    channel=[0], start_freq=100, end_freq=100,
    start_amp=0.5, end_amp=0.5, duration_time=0,
)
print(result)
dev.dds0.close([0])
dev.close()
```

示例见上一级 `zwdx_apxi_example.ipynb`。运行 notebook 需要自己的 Jupyter 环境。
从其他工作目录使用时，应把 `sdk/python` 加到 Python 搜索路径；包内部不修改 sys.path。

## 结构

- `device.py`：查询设备，按槽位升序建立 `dds0/dds1/awg0/hdc0/ldc0/ttl0/adc0/timer0` 对象。
- `cards/`：每种板卡一个文件，公共调试接口在 `base.py`。
- `client.py`：gRPC 调用、超时、警告和流式数据传输。
- `proto/`：自动生成的通信代码，不手工修改。

名称后缀不是 ID，例如 `dev.dds0.card_id` 可以是 4。
也可以通过 `dev.cards["dds0"]` 或 `dev.cards_by_id[4]` 访问。
Camera 保留旧版阵列提取流程，在 Python 端调用原始读写接口；未知型号仅构建公共调试对象。
Camera 的 atom_id 沿用 1/2，delay 仍为秒；DDR 文本文件每行一个 32 位十六进制数，按小端写入。
查询不会热更新已有对象；更换板卡并重启下位机后，请重新创建 APXI。

## 参数规则

- 通道、序列索引从 0 开始；通道传列表、range 或其他可迭代对象，不传单个整数。
- 时间 us，频率 MHz，相位度；DDS 幅度 0~1 比例，AWG 每频率通道 0~1 比例。
- HDC/LDC 电压单位 V，范围分别为正负 20 V、正负 10 V；ADC 量程 5/10 表示正负量程。
- 所有序列参数均使用字典列表，不带 `id`，不排序；`play_table` 引用列表下标，可重复和重排。
- AWG 的 `params_table` 和 `play_table` 使用频率通道编号作为字典键，键集合必须一致。
- 配置前先开启物理输出，关闭通道由 C 端跳过并提示。客户端不会自动开输出或自动触发。
- 同一通道先配置常规模式再配置序列模式，后者会覆盖当前模式。
- DDS 用 `freqch_trigger_enable([0, 1])` / `freqch_trigger_disable([0, 1])` 配置0~3频率通道触发使能。
- AWG 原 `freqch_open/close` 改为 `trigger_enable/disable`，仍操作 0~127 频率通道，寄存器和物理输出映射不变。
- DDS/AWG 的 `trigger()` 不传参数，只发送触发，不修改使能配置。返回消息表示触发已发送，不代表通道输出已完成。
- HDC/LDC 用 `trigger_enable([0, 1])` / `trigger_disable([0, 1])` 修改触发位图，通道范围分别为 0~7、0~31；关闭的物理输出跳过。`trigger()` 无参，仅发送整卡触发，不改变使能。
- TTL 使用无参 `trigger()`；ADC/Timer/Camera 的 `trigger_enable/disable` 保留为预留方法。
- 本次触发 RPC 和 Python 签名有变更，需同步更新上下位机。
- DDS128 共享频率表的 Clear 需要同时选择并开启全部映射输出。
- DDS 初始化写入仅应用到指定 ID；保存到公共 `/home/petalinux/app/param/dds.ini`，其他 DDS 下次启动加载。
- DDS 和 AWG 均使用 `get_initialization()` 查询缓存、`set_initialization(..., save=True)` 应用并保存；`save=False` 仅应用，无单独保存接口。AWG 仅含四路 idelay，保存至同目录的 `awgdds128.ini`。
- `dev.close()` 只断开连接，不关闭硬件输出；需要时先调用板卡 `close([...])`。
- `timeout` 单位秒，是一次完整 RPC 的截止时间，不是每个数据块的超时；客户端不自动重试写操作。

## 返回值与错误

配置、开关、触发、写入返回 protobuf `BatchReply`，可直接查看
`executed_channels`、`skipped_channels`、`warnings`、`transferred_bytes`。
警告同时通过 Python warnings 显示，不会把“全部跳过”误认为全部执行。
参数不合法且尚未执行时，只提示警告：配置返回 `parameter_error=True` 的
`BatchReply`，读取返回 `None`（不使用 0 冒充读取结果）。修正参数后可以继续调用。
通信超时、硬件故障或已经部分执行的失败仍抛出 `APXIError`，避免掩盖执行状态。
底层 gRPC 保留 `INVALID_ARGUMENT` 状态，由此 Python 客户端转换为上述提示。
DDS128 频率操作的结果编号是频率通道号，普通板卡操作是物理通道号。

```python
from zwdx_apxi import APXIError

try:
    result = dev.dds0.config_normal([0], start_freq=100, end_freq=100, start_amp=0.5, end_amp=0.5)
except APXIError as error:
    print(error.code, error.details)
    print(error.result)  # 服务端错误元数据中的部分执行结果，可能为 None
```

失败不保证回滚；不要未经确认直接重试写入或触发。
`read_data` 返回 bytes，`get_voltage` 返回通道到电压的字典，
`query_dev_info` 按下位机顺序返回板卡信息字典列表，字段为 `slot`、`card_type`、`card_id`、`name`、`firmware_version`、`firmware_date`。固件日期格式为 `YYYY-MM-DD HH:MM`，未读取时为 `None`；板卡对象也提供 `firmware_date` 属性，例如 `dev.dds0.firmware_date`。日期来自下位机初始化缓存，升级后需重启主程序才会重新读取。
`slot` 是面板实际槽位号，不减 1；查询结果的 `card_type` 是可读类型名称（例如 `DDS`），板卡对象的 `.card_type` 仍保留数字型号代码。
`name` 使用下位机返回的小写名称（`dds0`、`dds1`、`awg0`、`timer0`），直接用于 `dev.cards[name]` 和 `getattr(dev, name)`，客户端不重新编号。
AWG RPC 统一为 `Awg...`，Python 类为 `AWGCard`（`cards/awg.py`）。旧 `Awgdds128...` RPC 已移除，需同步更新上下位机；已有 `awgdds128.ini` 文件名保持不变。

## 开发和测试

协议源唯一位置为 `src/proto/standard_api.proto`。在完整仓库下重新生成：

```bash
python -m pip install grpcio-tools==1.68.1 protobuf==5.28.3
python zwdx_apxi/generate_proto.py
python -m unittest discover -s tests -p "test_zwdx_apxi.py" -v
```

测试通过本机临时 gRPC 服务执行，不连接真实板卡。
旧 `zw_apxi` 中 HDC/LDC/TTL 已取消按 id 排序；旧包其他单位和协议保持不变。
不要把旧包的 ns/Hz 参数直接搬入新客户端，新客户端使用 us/MHz。

HDC/LDC 触发示例（上下位机需同步更新）：

```python
hdc = dev.hdc0
hdc.open([0, 1])
hdc.trigger_enable([0, 1])
hdc.trigger_disable([1])
hdc.trigger()  # 由使能位决定响应通道

ldc = dev.ldc0
ldc.open([0, 31])
ldc.trigger_enable([0, 31])
ldc.trigger()  # 无参，LDC 的触发使能 bit31 对应用户通道31
```

## AWG NCO 与触发延时（2026-10-27）

- `awg0.set_nco_freq(ch=[0, 1], freq=100)`：给选中的0~3物理通道设置同一个NCO频率，单位MHz，范围0~500。下位机按 `round(freq/1000 * ((1UL<<24)-1))` 量化，写入 `0x800 + ((ch*20+3)<<2)`。
- `awg0.freqch_trigger_delay(ch=[0, 127], delay=10)`：单位us，按 `round(delay*1000/8)` 换算为64位计数，先写低32位 `0x4000 + ((ch*0x20+14)<<2)`，再写高32位 `0x4000 + ((ch*0x20+15)<<2)`。
- ch必须是非空、无重复的通道列表或range；两项配置沿用物理输出开启检查和整次RPC互斥锁，关闭的输出跳过。参数错误不写硬件；硬件失败可能已部分写入，不自动回滚。
- 上下位机需同步更新；本次不修改示例notebook。

`freqch_trigger_delay(ch, delay)` 的 ch 是频率通道0~127；按AWG模式检查映射的物理输出，全部关闭则跳过。NCO的ch仍为物理通道0~3。

## DDS频率开关与物理开关（2026-10-28）

- `dds0.freqch_open([0, 1])` / `dds0.freqch_close([0, 1])`：原来的open/close功能，频率通道0~3，寄存器为 `0x4000 + ((ch*0x20)<<2)`，直接写1/0，不改物理开关。
- `dds0.open([0, 1])` / `dds0.close([0, 1])`：真正的物理输出开关，通道0~3，寄存器为 `0x4000 + ((ch*0x20+0x14)<<2)`。配置、触发等接口的物理开关检查也回读此处。
- `dds0.freqch_trigger_delay(ch=[0, 1], delay=10)`：频率通道0~3，delay单位us；按 `round(delay*1000/8)` 换算，低/高32位分别写偏移0x0F/0x10。物理输出关闭的通道跳过，不发送触发。
- 通道列表非空且无重复；频率开关与物理开关可分别设置，触发使能使用freqch_trigger_enable/disable，trigger()仍无参。上下位机需同步更新。

## TTL触发使能命名（2026-10-28）

TTL没有物理通道开关。原 `open/close(channel)` 已改为 `trigger_enable/disable(channel)`，通道范围0~31。
协议对应 `TtlTriggerEnable/Disable`；C写入函数为 `ttl_trigger_switch`，读取函数为 `ttl_trigger_is_enabled`。
字节地址0x08仍按通道位读改写，保留其他位；配置、清空和电压设置不受触发使能限制；触发接口保留使能筛选。
`trigger(channel)` 仍保留原参数形式；旧open/close及旧RPC名移除，上下位机需同步更新。

## 频率控制字与动态NCO（2026-10-30）

DDS常规、序列、重排使用32位频率控制字，AWG保持24位。AWG频率参数范围为 `[NCO,NCO+40] MHz`，下位机自动减去本卡记录的NCO；Python不做偏移换算。

四路物理输出约定设置相同NCO，下位机按卡记录最近成功写入的值。调用 `set_nco_freq([0,1,2,3], freq)` 前需按现有规则开启对应物理输出，关闭输出会跳过写入。初始化（含set_initialization）实际将四路NCO设为80 MHz；不持久化NCO，重新初始化后恢复80 MHz。

更改NCO后，需要重新下载常规、序列或重排参数表，已有参数不会自动重算。
