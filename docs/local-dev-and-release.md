# 本地开发、测试与发布 / Local dev, test, and release

本文说明从源码克隆到日常测试、打 wheel 发布的完整流程。内置 Web UI 的静态资源**不在 git 中**；测试与发布前需要先构建前端。

## 环境准备 / Prerequisites

- Python 3.10+
- [uv](https://docs.astral.sh/uv/)
- Node.js 20+ 与 npm（用于 `frontend/`）

## 克隆与安装依赖 / Clone and install

```bash
git clone https://github.com/ZJCODE/xAgent.git
cd xAgent
uv sync
```

开发依赖（含 pytest）通过 `uv sync` 一并安装；锁文件为 `uv.lock`，本地也可用 `uv sync --frozen` 复现相同依赖集。

## 测试前：构建前端静态资源 / Build frontend before tests

产物写入 `xagent/interfaces/static/`（由 `frontend` 构建生成，不在 git 中，见 `.gitignore`）。

```bash
cd frontend
npm ci
npm run build
cd ..
```

未构建时，依赖嵌入 Web UI 或 `index.html` 的测试可能失败。

### pytest

**日常快速路径**（跳过 `integration` 与 `slow` 标记）：

```bash
uv run pytest -m "not integration and not slow"
```

**完整套件**（含集成与慢测）：

```bash
uv run pytest
```

标记含义见 `pyproject.toml` 的 `[tool.pytest.ini_options]`。

### 本地开发 Web UI（可选）

- 在 `frontend/` 运行 `npm run dev`，配合 `xagent web start` 使用 Vite 开发服务器；或
- 仅需嵌入式静态服务时，执行一次 `npm run build` 即可。

## 发布 wheel / Release build

```bash
cd frontend
npm ci
npm run build
cd ..
uv build --wheel
```

### 校验 wheel 内含静态 UI / Verify wheel contains static UI

```bash
python <<'PY'
import zipfile
from pathlib import Path

wheels = sorted(Path("dist").glob("*.whl"))
if not wheels:
    raise SystemExit("No wheel produced in dist/")
wheel = wheels[-1]
with zipfile.ZipFile(wheel) as archive:
    names = archive.namelist()
target = "xagent/interfaces/static/index.html"
if not any(name.endswith(target) for name in names):
    raise SystemExit(
        f"Missing {target} in {wheel.name}; "
        f"static entries: {[n for n in names if 'interfaces/static' in n][:20]}"
    )
print(f"OK: {wheel.name} includes {target}")
PY
```