# 离线 Python 依赖包

本目录共 42 个 `.whl`，针对 **linux x86_64 + CPython 3.12** 下载，与 `Dockerfile` / `Dockerfile.offline` 使用的 `python:3.12-slim` 基础镜像完全匹配。

构建时 `Dockerfile.offline` 会执行：

```dockerfile
COPY wheels /app/wheels
RUN pip install --no-index --find-links=/app/wheels -r /app/requirements.txt
```

即整个构建过程**不访问 PyPI**，只需要能拉到基础镜像。

- 生成时间：2026-11-30，来源：PyPI 官方索引
- 核心版本：`mcp 1.10.1`、`fastapi 0.165.0`、`starlette 1.10.0`、`pydantic 2.14.4`、`uvicorn 0.55.0`、`msal 1.39.0`
- 已静态核对 mcp SDK 引用的 Starlette 符号全部存在

**更新依赖**：在能联网且有 Docker 的机器上执行 `bash scripts/fetch-wheels.sh`（用 `python:3.12-slim` 容器下载，保证平台一致），然后重新构建。

不要只删/换单个 wheel —— pip 离线安装时依赖是成套解析的，缺一个传递依赖就会整个失败。
