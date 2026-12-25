"""标准 gRPC 客户端：时间 us、频率 MHz、电压 V、DDS/AWG 幅度 0~1 比例、相位度。"""

from .client import APXIError
from .device import APXI, ZWDX_APXI10000C

# Python SDK 版本标记，不自动校验设备版本。
__version__ = "2.1.6.5"

__all__ = ["APXI", "ZWDX_APXI10000C", "APXIError", "__version__"]
