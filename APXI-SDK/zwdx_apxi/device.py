"""连接时查询 ID 和型号，直接按下位机返回顺序构建板卡对象。"""

from ipaddress import ip_address

from .client import GrpcClient
from .cards import ADCCard, AWGCard, BaseCard, CameraCard, DDSCard, DDSLiteCard, HDCCard, LDCCard, MCUCard, TimerCard, TTLCard
from .proto import standard_api_pb2 as pb

# 型号代码与下位机 slot_map.h 一致；名称后缀只是同类序号，不是 card_id。
CARD_TYPES = {
    0x00: ("backplane", BaseCard),
    0x01: ("mcu", MCUCard),
    0x02: ("timer", TimerCard),
    0x03: ("dds", DDSCard),
    0x04: ("dds_lite", DDSLiteCard),
    0x05: ("awg", AWGCard),
    0x06: ("hdc", HDCCard),
    0x07: ("ldc", LDCCard),
    0x08: ("ttl", TTLCard),
    0x09: ("adc", ADCCard),
    0x0A: ("camera", CameraCard),
    0x0B: ("camera", CameraCard),
}

CARD_TYPE_NAMES = {
    0x00: "Backplane",
    0x01: "MCU", 0x02: "Timer", 0x03: "DDS", 0x04: "DDS-Lite",
    0x05: "AWG", 0x06: "HDC", 0x07: "LDC", 0x08: "TTL",
    0x09: "ADC", 0x0A: "Camera-CL", 0x0B: "Camera-CXP",
}


class APXI:
    """连接即查询，不打开输出；更换板卡后需重新创建此对象。"""

    def __init__(self, ip, timeout=10.0):
        """ip：设备 IP，不含端口；固定端口 50051，timeout 单位秒。"""
        host = ip_address(ip)
        address = f"[{host}]:50051" if host.version == 6 else f"{host}:50051"
        self._client = GrpcClient(address, timeout)
        self.cards = {}
        self.cards_by_id = {}
        try:
            reply = self._client.call("QueryDevInfo", pb.Empty())
            for info in reply.cards:
                if info.card_id in self.cards_by_id:
                    raise ValueError(f"duplicate card_id in device response: {info.card_id}")
                _, card_class = CARD_TYPES.get(info.card_type, ("unknown", BaseCard))
                name = info.name
                if not name.isidentifier() or name != name.lower() or hasattr(self, name):
                    raise ValueError(f"invalid or duplicate card name in device response: {name!r}")
                card = card_class(self._client, info)
                self.cards[name] = card
                self.cards_by_id[info.card_id] = card
                setattr(self, name, card)
        except Exception:
            self._client.close()
            raise

    def query_dev_info(self):
        """重新查询当前信息；不热更新已经创建的板卡对象。"""
        reply = self._client.call("QueryDevInfo", pb.Empty())
        return [
            dict(slot=card.slot, card_type=CARD_TYPE_NAMES.get(card.card_type, "Unknown"),
                 card_id=card.card_id, name=card.name,
                 firmware_version=card.firmware_version if card.HasField("firmware_version") else None,
                 firmware_date=card.firmware_date or None)
            for card in reply.cards
        ]

    def read_reg(self, card_id, addr):
        return self._client.read_reg(card_id, addr)

    def write_reg(self, card_id, addr, value):
        return self._client.write_reg(card_id, addr, value)

    def read_data(self, card_id, addr, size):
        return self._client.read_data(card_id, addr, size)

    def write_data(self, card_id, addr, data):
        return self._client.write_data(card_id, addr, data)

    def close(self):
        """断开 gRPC 连接；不会关闭板卡输出，请先按需要调用板卡 close。"""
        self._client.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.close()


ZWDX_APXI10000C = APXI
