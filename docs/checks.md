# 可复现离线检查

要求 Python3.12+、SQLiteFTS5。`requirements-dev.lock` 固定本轮 Linux/Python3.12
实际验证的完整依赖与构建工具版本；不包含索引凭据和直接下载URL，不承诺其他平台均兼容。

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.lock
.venv/bin/python -m pip install --no-deps --no-build-isolation -e .
.venv/bin/python scripts/check_local.py --work-dir /ABS/new-check-directory
```

统一入口会验证解释器和FTS5、运行pytest测试、四个独立L0检查，再使用SDK启动
full/readonly/agent三种真实stdio服务。记录逐阶段退出码、日志和JSON结果；首次失败立即停止。
所有写入使用新目录，拒绝复用已存在路径，不读取默认真实库，不执行模型请求。
stdio通过不等于pi/OpenCode实际运行，也不代表远端平台、OSS或真实语义认可。
若受限沙箱阻止本地进程通信，超时仍记录失败，需要在允许本地通信的环境重跑。

```bash
.venv/bin/python -m pip wheel --no-deps --no-build-isolation . -w /ABS/new-wheels
.venv/bin/python scripts/check_wheel.py /ABS/new-wheels/puppis-0.0.1-py3-none-any.whl
```

打包检查要求schema、原文模块、两种连接器的JSON及ICS样例齐全，并排除私人数据目录。
模块fixture资源通过包内路径读取，不依赖源码checkout中的同名文件。

已核对origin为GitHub，新增 `.github/workflows/check.yml` 对应同样入口与打包门禁。
只有工作流文件在本地存在，不代表远端CI已执行；本任务未自动push或部署。

可选CPU模型环境、公开文件固定清单和离线语义MCP检查见[运行说明](local-semantic-search.md)。
默认门禁会移除继承的语义/影子/事件环境设置，避免写入用户日志或隐式加载模型。
