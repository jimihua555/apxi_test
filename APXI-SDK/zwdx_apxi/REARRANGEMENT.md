# 重排配置

DDS/AWG 使用相同的 Python 参数名。计算和寄存器写入在下位机 C 层完成，
Python 仅构造一次 RPC。需要同时更新上下位机协议和程序。

```python
from zwdx_apxi import APXI

dev = APXI("192.168.119.61")
dds = dev.dds0
dds.rearrangement(id=2)  # FPGA 路由编号，与 card_id、slot 无关
dds.open([0])
result = dds.config_rearrangement(
    sites=[{"freq": 10 + i * 0.3125, "phase": 0} for i in range(128)],
    move_amp=0.5,
    pickup_time=100, pickup_cnt=1024,
    move_time_per_site=10, move_cnt_per_site=1024,
    release_time=100, release_cnt=1024,
    wave_hold_time=160,
    delay=1000,
)
```

这些数值用于说明接口，不代表已验证的实验参数。所有时间为 **us**，频率为 **MHz**，
相位为度，幅度为 0~1。配置成功不表示已启动搬运。

AWG调用同样的方法，格点频率限制在 `[NCO,NCO+40] MHz`，按 `(freq-NCO)/250` 和24位频率字量化。初始化NCO默认80 MHz，以下示例按默认值填写：

```python
awg = dev.awg0
awg.rearrangement(id=3)
awg.open([0])
result = awg.config_rearrangement(
    sites=[{"freq": 80 + i * 0.3125, "phase": 0} for i in range(128)],
    move_amp=0.5,
    pickup_time=100, pickup_cnt=1024,
    move_time_per_site=10, move_cnt_per_site=1024,
    release_time=100, release_cnt=1024,
    wave_hold_time=160,
    delay=1000,
)
```

## 参数关系

- `sites`：2~128 项，频率严格递增且等间隔；DDS 0~2000 MHz（32位频率字），AWG [NCO,NCO+40] MHz（24位频率字）。
  每项包含 `freq` 和可省略的 `phase`（默认 0），幅度统一来自 `move_amp`。
- `pickup_time/cnt`：建立移动光镊的幅度渐变；步长为
  `round(move_amp * 65536 / pickup_cnt)`。
- `move_time_per_site/cnt`：跨一个格点间隔的时间和次数。
  Ramp 第 i 行对应 N=i+1，次数为 N 倍，更新周期保持不变，频差由等间隔格点计算。
  沿用演示的三次系数公式和半整数取偶数规则。移动阶段的幅度渐变次数固定为 0。
- `release_time/cnt`：撤去移动光镊的幅度渐变；步长为
  `round(-move_amp * 65536 / release_cnt)`。
- `wave_hold_time`：直接写入保持时间，不按搬运时间自动乘倍数。
- `delay`：同一个值写入四组延时寄存器。

三个次数必须大于 0；`move_cnt_per_site <= (2**32-1)//128`，其余次数为 uint32。
更新周期按 8 ns 取整后必须在 1~2**32-1 内；非零幅度的升降步长不能取整为 0。
保持时间和延时允许 0，时间总计数必须装入 uint64。比如 1 us / 1024 会把周期取整为 0，
因此会被拒绝；实际时间由取整后的更新周期和 FPGA 时序共同决定。

## 写入与执行边界

DDS 格点/Ramp RAM 为 `0xD8000000/0xDA000000`，AWG 为 `0xC4000000/0xC6000000`；其余寄存器相同。

格点 RAM 每次写满 128 项，未使用项清零；Ramp RAM 每次写满 256 项，前 128 项为
跨 1~128 个间隔的参数，后 128 项清零。超出已配置格点的外推频率仅用于计算距离参数，
不创建新的可访问格点；实际搬运索引必须小于 `len(sites)`。

配置为整卡共享，至少一路物理输出开启才写入，四路全部关闭则跳过并提示。
所有参数先校验和计算，再在整次 RPC 互斥锁内依次写入；写入失败可能留下部分配置，
返回硬件错误，不自动重试或回滚。路由编号允许在输出关闭时设置。

本接口不配置或触发 `type=0x55` 序列，也不发送 Camera 搬运命令。
仍需按实验安排准备序列，再通过 Camera 的原始寄存器提交 route_id、源位置和目标位置，
最后统一启动。暂未加入实验协调类或自动路径规划。

FPGA 如何按距离选择 Ramp 行、如何处理反向移动，以及保持时间所在阶段，仍需实机/固件确认。
这些软件接口不自行推断上述执行规则。

## Camera 提交与启动

```python
camera = dev.camera0
camera.submit_move(route_id=2, source_site=0, target_site=1)
# camera.submit_move(route_id=3, source_site=2, target_site=5)
camera.start_rearrangement()
```

`submit_move` 写入路由、源位置、目标位置，再向提交寄存器写 0/1/0；
`start_rearrangement` 向统一启动寄存器写 0/1/0。
两者在 Python 中封装原始写寄存器接口，失败立即停止，不自动重试或回滚。
每次寄存器写入仍是独立 RPC，调用期间不要由其他客户端交叉提交任务。
返回最后一次写入的 `BatchReply`；参数错误会提前返回，硬件/通信错误仍抛出。
