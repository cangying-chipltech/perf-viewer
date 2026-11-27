# perf-viewer-import 最小离线包

只包含导入能力（`perf-viewer-import` CLI + `import_kit.py`），不含 Web 服务，不需要 pip install、不依赖仓库。

## 要求

- Linux / macOS
- Python >= 3.10（`python3 -V` 确认）
- 只有一个外部库 PyYAML，已内置在 `vendor/`，无需联网安装

## 安装为命令

```bash
mkdir -p ~/.local/opt && tar -xzf perf-viewer-import-offline.tar.gz -C ~/.local/opt
~/.local/opt/perf-viewer-import-offline/install.sh      # 默认软链到 ~/.local/bin/perf-viewer-import
```

系统级安装：把上面命令换成 `sudo tar -xzf ... -C /opt`，然后 `PREFIX=/usr/local /opt/perf-viewer-import-offline/install.sh`。不想安装时直接 `./bin/perf-viewer-import` 也能用。

## 使用

```bash
unzip perf-viewer-import-offline.zip
cd perf-viewer-import-offline

export PERF_VIEWER_URL=http://172.31.8.205:8600
export PERF_VIEWER_TOKEN='<目标环境 token>'

./bin/perf-viewer-import --config /path/to/scenario.yaml --dry-run
./bin/perf-viewer-import --config /path/to/scenario.yaml --apply
```

也可以把凭证写进包根目录的 `.env`（`KEY=VALUE`，启动时自动读取，已存在的环境变量优先）：

```bash
chmod 600 .env
cat > .env <<'EOF'
PERF_VIEWER_TOKEN=***
EOF
```

配置里的相对路径按**当前工作目录**解析，建议先 `cd` 到 YAML 所在目录再执行，或全部写成绝对路径。若用 `python -m zipfile` 之类解压导致 `bin/perf-viewer-import` 没有执行权限，补一条 `chmod +x bin/perf-viewer-import`。

## 配置最小示例

```yaml
viewer:
  url: http://172.31.8.205:8600
  token_env: PERF_VIEWER_TOKEN
model:
  name: cltech/glm53
scenario:
  name: 单机最佳交付场景
suite:
  key: evalscope-64k-sample
client:
  tool: evalscope
  result_dir: ./result
  groups:
    - case_key: long-64k-cache90-256
    - case_key: long-64k-cache90-c2-256
server:
  node: 192.168.80.10
  config_name: glm53-tp8-stage
  deploy_dir: ./deploy-logs
archive:
  output: ./import/evalscope-64k
import:
  dry_run: true
```

`--dry-run` 仍会向 viewer 的 `/api/import` 发送 `dry_run=1`，因此需要 token 且网络可达；`--apply` 才会真正入库。

## 目录说明

```
bin/perf-viewer-import      启动脚本（设置 PYTHONPATH 与 import_kit 路径）
app/                        CLI 源码（import_config / cli / config）
skill/import_kit.py         各工具的产物转换脚本（vllm-bench / evalscope / benchmark-suite）
vendor/yaml/                内置 PyYAML（纯 Python）
```

`import_kit.py` 默认取 `skill/import_kit.py`，可用 `PERF_VIEWER_IMPORT_KIT=/path/to/import_kit.py` 覆盖（例如换成 viewer 上更新的技能包 `/api/skill/package?name=perf-viewer-import`）。