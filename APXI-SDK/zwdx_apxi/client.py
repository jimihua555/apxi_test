"""仅负责 gRPC 通信；不包含 FPGA 参数计算、寄存器映射或隐式重试。"""

import warnings
from functools import wraps

import grpc
from google.protobuf.message import DecodeError

from .proto import standard_api_pb2 as pb
from .proto import standard_api_pb2_grpc as rpc


def parameter_warning(message):
    """参数被拒绝时返回明确结果，不把它当作通信异常。"""
    message = f"参数无效，本次操作未执行：{message}"
    warnings.warn(message, RuntimeWarning, stacklevel=3)
    return pb.BatchReply(parameter_error=True, message=message, warnings=[message])


def parameter_warnings(function):
    """将配置请求构造时的参数错误转为提示；不捕获 APXIError。"""
    @wraps(function)
    def wrapped(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except (TypeError, ValueError, OverflowError) as error:
            return parameter_warning(str(error))
    return wrapped


class APXIError(RuntimeError):
    """RPC 失败；code 为 gRPC 状态，result 为服务端附带的部分执行结果。"""

    def __init__(self, error):
        self.code = error.code()
        self.details = error.details()
        self.result = None
        for key, value in error.trailing_metadata() or ():
            if key == "apxi-result-bin":
                try:
                    self.result = pb.BatchReply.FromString(value)
                except DecodeError:
                    pass  # 错误附加信息损坏时仍保留原始 RPC 错误。
        super().__init__(f"{self.code.name}: {self.details}")


class GrpcClient:
    """timeout 是整次 RPC 的秒数，包括一次流式传输的全部数据块。"""

    CHUNK_SIZE = 1024 * 1024

    def __init__(self, address, timeout=30.0):
        if not timeout > 0:
            raise ValueError("timeout must be a positive number")
        self.timeout = timeout
        self.channel = grpc.insecure_channel(
            address,
            options=[
                ("grpc.max_send_message_length", 128 * 1024 * 1024),
                ("grpc.max_receive_message_length", 128 * 1024 * 1024),
            ],
        )
        self.stub = rpc.StandardApiStub(self.channel)

    def close(self):
        """释放连接，不关闭设备物理输出。"""
        self.channel.close()

    def call(self, method, request):
        """执行一次 RPC；返回原始 protobuf 结果，保留跳过、警告和失败信息。"""
        try:
            result = getattr(self.stub, method)(request, timeout=self.timeout)
        except ValueError as error:
            # 连接已关闭等客户端状态错误，不属于用户配置参数错误。
            raise RuntimeError(str(error)) from error
        except grpc.RpcError as error:
            failure = APXIError(error)
            result = failure.result
            partial = result is not None and (
                result.executed_channels or result.transferred_bytes or result.HasField("failed_channel"))
            if (error.code() != grpc.StatusCode.INVALID_ARGUMENT or partial
                    or (method == "WriteData" and result is None)):
                raise failure from error
            result = parameter_warning(error.details())
            # 读取接口不能返回默认数值冒充成功；配置接口返回明确的失败结果。
            method_info = pb.DESCRIPTOR.services_by_name["StandardApi"].methods_by_name[method]
            if method_info.output_type.full_name != pb.BatchReply.DESCRIPTOR.full_name:
                return None
            return result
        if isinstance(result, pb.BatchReply):
            for message in result.warnings:
                warnings.warn(message, RuntimeWarning, stacklevel=3)
        return result

    def read_reg(self, card_id, addr):
        try:
            request = pb.RegRequest(card_id=card_id, addr=addr)
        except (TypeError, ValueError, OverflowError) as error:
            parameter_warning(str(error))
            return None
        result = self.call("ReadReg", request)
        return None if result is None else result.value

    @parameter_warnings
    def write_reg(self, card_id, addr, value):
        return self.call("WriteReg", pb.RegRequest(card_id=card_id, addr=addr, value=value))

    def read_data(self, card_id, addr, size):
        """一次 API 读取完整字节串；流的拆分和拼接不需要用户干预。"""
        try:
            if size <= 0 or addr < 0 or addr + size > (1 << 64) - 1:
                raise ValueError("invalid data range")
            request = pb.ReadDataRequest(card_id=card_id, addr=addr, size=size)
        except (TypeError, ValueError, OverflowError) as error:
            parameter_warning(str(error))
            return None
        stream = self.stub.ReadData(request, timeout=self.timeout)
        data = bytearray()
        try:
            for index, chunk in enumerate(stream):
                if (chunk.card_id != card_id or chunk.index != index
                        or chunk.addr != addr + len(data) or chunk.total_bytes != size
                        or not chunk.data or len(chunk.data) > self.CHUNK_SIZE
                        or len(data) + len(chunk.data) > size):
                    raise ValueError("inconsistent ReadData response")
                data.extend(chunk.data)
            if len(data) != size:
                raise ValueError(f"short ReadData response: {len(data)} / {size} bytes")
            return bytes(data)
        except grpc.RpcError as error:
            failure = APXIError(error)
            partial = failure.result is not None and failure.result.transferred_bytes
            if error.code() == grpc.StatusCode.INVALID_ARGUMENT and not data and not partial:
                parameter_warning(error.details())
                return None
            raise failure from error
        finally:
            stream.cancel()

    def write_data(self, card_id, addr, data):
        """按 1 MiB 分块，用一次流式 RPC 写入；失败不自动重试或回滚。"""
        try:
            if not isinstance(data, (bytes, bytearray, memoryview)):
                raise TypeError("data must be bytes, bytearray or memoryview")
            data = bytes(data)
            if not data or addr < 0 or addr + len(data) > (1 << 64) - 1:
                raise ValueError("invalid data range")
            pb.DataChunk(card_id=card_id, addr=addr, total_bytes=len(data))
        except (TypeError, ValueError, OverflowError) as error:
            return parameter_warning(str(error))

        def chunks():
            for index, offset in enumerate(range(0, len(data), self.CHUNK_SIZE)):
                yield pb.DataChunk(
                    card_id=card_id, addr=addr + offset, total_bytes=len(data),
                    index=index, data=data[offset:offset + self.CHUNK_SIZE],
                )

        result = self.call("WriteData", chunks())
        if result.parameter_error:
            return result
        if result.transferred_bytes != len(data):
            raise ValueError(f"short WriteData response: {result.transferred_bytes} / {len(data)} bytes")
        return result
