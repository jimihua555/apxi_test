"""开发时运行此脚本生成协议文件；普通使用不需要 grpcio-tools。"""

from pathlib import Path
import shutil
import tempfile

from grpc_tools import protoc

root = Path(__file__).resolve().parents[3]
source = root / "src" / "proto"
output = root / "sdk" / "python"

if __name__ == "__main__":
    # 部分 Windows protoc 不能直接读写 UNC 路径，在本地临时目录生成后复制结果。
    with tempfile.TemporaryDirectory() as directory:
        temporary = Path(directory)
        package = temporary / "zwdx_apxi" / "proto"
        package.mkdir(parents=True)
        shutil.copyfile(source / "standard_api.proto", package / "standard_api.proto")
        result = protoc.main([
            "grpc_tools.protoc", f"-I{temporary.as_posix()}",
            f"--python_out={temporary.as_posix()}",
            f"--grpc_python_out={temporary.as_posix()}",
            "zwdx_apxi/proto/standard_api.proto",
        ])
        if result:
            raise SystemExit(result)
        for name in ("standard_api_pb2.py", "standard_api_pb2_grpc.py"):
            shutil.copyfile(package / name, output / "zwdx_apxi" / "proto" / name)
