# recipe 行必须同时兼容 sh 与 pwsh, 禁止在 recipe 中调用 bash / sh 脚本:
# Windows 侧由 [windows] 指定 pwsh (sh 只随 Git for Windows 提供), 其它平台仍使用 just 默认的 sh -cu.
# 需要 just >= 1.56.0 ([windows] 属性可用于 setting).
[windows]
set shell := ["pwsh", "-NoProfile", "-Command"]

# CLI (Go) 的构建入口单独一份, 与根一样同时兼容 sh 与 pwsh
import 'cli/justfile'

CHECK_DIRS := "src/amane tests scripts"

default:
    @just --list

host := env("AMANE_HOST", "127.0.0.1")
port := env("AMANE_PORT", "8000")
# 后端热重载参数; 设为空串则不重载 (跑真实库时用, 免得别处改 .venv / 源码让后端自己重启打断任务).
reload_args := env("AMANE_RELOAD_ARGS", "--reload --reload-dir src")

# Sync Python + web deps; pull test fixtures; enable Git hooks
# --replace-all 收敛 core.hooksPath 的多值残留: 普通 set 在该键已有多个取值时报错退出
setup: sync fixtures
    git config --replace-all core.hooksPath scripts/githooks

# Local: full Python (extras+dev+packaging) + web
sync: _sync-python _web-install

_sync-python:
    uv sync --all-extras --all-groups

[working-directory('web')]
_web-install:
    pnpm install

# 拉取爬虫测试 fixture (amane-testdata, 按 tests/.fixtures-rev)
# 无访问权限时打印警告并跳过, 爬虫用例会 skip 但不阻断 setup/check.
fixtures:
    uv run python scripts/fetch_fixtures.py

# CI static job: frozen Python(dev+extras) + frozen web
ci-sync: _ci-sync-python _web-install-ci

_ci-sync-python:
    uv sync --frozen --all-extras --dev

[working-directory('web')]
_web-install-ci:
    pnpm install --frozen-lockfile

lint:
    uv run ruff check {{ CHECK_DIRS }}
    uv run ruff format --check {{ CHECK_DIRS }}
    uv run python scripts/fork_lint.py --only py  # (fork) 只查 fork 加的行

fix: fix-python fix-web

# pre-commit: Python 自动修复 (ruff check --fix + format)
fix-python:
    uv run ruff check --fix {{ CHECK_DIRS }}
    uv run ruff format {{ CHECK_DIRS }}

# pre-commit: Web 自动修复 (oxfmt + oxlint --fix)
[working-directory('web')]
fix-web:
    pnpm fix

typecheck: typecheck-pyright typecheck-ty

# pre-push: pyright 类型检查 (TypeScript 实现, 慢于 ty)
typecheck-pyright:
    uv run pyright

# pre-commit: ty 类型检查 (Rust 实现)
typecheck-ty:
    uv run ty check

# web: oxlint + oxfmt + tsc + i18n + vitest
# (fork) 生成的 client 不入库 (见 .gitignore), tsc 前必须先生成
# (fork) 前端单元测试 (vitest, 不需要浏览器) 一并跑: 上游没有, ci-test 也不装 Node
[working-directory('web')]
check-web: generate
    pnpm check
    pnpm test
    uv run --project .. python ../scripts/fork_lint.py --only web

# worker 数按逻辑核计: `-n auto` 按物理核计, 在超线程机器 (含 GitHub runner, 4 vCPU / 2 物理核) 上只开一半
test: fixtures
    uv run pytest tests/ -q -n logical --dist worksteal

# (fork) 浏览器测试 (仅 Linux, 断网跑), 参数原样传给 Playwright, 如 `just e2e uat-library -g 收藏`; 用本机已有的 Chromium 时设 AMANE_E2E_CHROMIUM
e2e *args: generate _web-bundle
    uv run --no-sync python -m scripts.e2e.run {{ args }}

[working-directory('web')]
_web-playwright:
    pnpm exec playwright install --with-deps chromium

# Test with coverage (CI artifact)
test-cov: fixtures
    uv run pytest tests/ -n logical --dist worksteal --durations=20 --cov=amane --cov-report=term-missing --cov-report=html:coverage_html --cov-report=xml:coverage.xml

check: lint typecheck check-web test-cov

# Full CI gate after tool setup (uv/pnpm/node/just); GitHub Actions 中两者由两个 job 并行执行
ci: ci-static ci-test

# 前端只打包: check-web 已做完整 tsc 检查, 而 noEmit 下 `tsc -b` 没有可复用的增量结果, 再跑一次是同样的全量检查
# (fork) 生成物不入库, 无漂移可查: 改为直接生成, 生成失败即失败
# (fork) CI 里拆成 Python 与前端两个任务同时跑 (ci-static-python / ci-static-web), 本地 `just ci-static` 仍是两者合起来
ci-static: ci-static-python ci-static-web

# (fork) Python 静态检查: pyright 在 CI 上多线程查 (单线程约 4 分钟); 本地 `just typecheck` 仍单线程, 不占满处理器
ci-static-python: _ci-sync-python lint _typecheck-pyright-ci typecheck-ty

_typecheck-pyright-ci:
    uv run pyright --threads

ci-static-web: ci-sync generate check-web _web-bundle

# 测试不依赖 Node 与前端产物, CI 的 test job 因此不安装 Node / pnpm
ci-test: _ci-sync-python test-cov

# (fork) CI 分片: 只跑 N 份里的第 I 份 (shard 写成 I/N, 分法见 tests/pytest_shard.py); 覆盖率数据留给 ci-coverage 合并后再查门槛
ci-test-shard shard: _ci-sync-python fixtures
    uv run pytest tests/ -n logical --dist worksteal --shard={{ shard }} --durations=20 -rs --junitxml=junit.xml --cov=amane --cov-report= --cov-fail-under=0

# (fork) 合并各分片的覆盖率 (数据文件在 coverage-data/), 出报告, 最后按 pyproject 的 fail_under 查门槛
ci-coverage: _ci-sync-python
    uv run coverage combine coverage-data
    uv run coverage html -d coverage_html --fail-under=0
    uv run coverage xml -o coverage.xml --fail-under=0
    uv run coverage report

# (fork) 用某一轮 CI 的 junit 结果重算分片权重 (tests/shard_weights.json), 需要 gh; run 是 Actions 运行号, 仓库默认取 git 的 origin (可加 --repo owner/name)
shard-weights run *args:
    uv run python -m tests.pytest_shard update --run {{ run }} {{ args }}

# (fork) 推送前本机先跑跟改动相关的测试 (按 git diff 挑, 规则见 scripts/changed_tests.py); 整套仍交给 GitHub CI. 照常走全机排队
# 例: `just test-changed`、`just test-changed --list` (只列不跑)、`just test-changed --base HEAD~3 -x` (其它参数交给 pytest)
test-changed *args:
    uv run python scripts/changed_tests.py {{ args }}

# (fork) CI: 浏览器测试, 见 docs/dev/testing.md「浏览器测试」
ci-ui: ci-sync _web-playwright e2e

# Windows CI: 仅 Python 测试. generate / 前端 / lint / typecheck / coverage
# 与 OS 无关, 由 Ubuntu `just ci` 覆盖. (fork) 爬虫夹具与 Linux 一样取.
ci-windows:
    uv sync --frozen --all-extras --dev
    uv run python scripts/fetch_fixtures.py
    uv run pytest tests/ -n logical --dist worksteal --durations=20

# (fork) Windows CI 分片, shard 写成 I/N
ci-windows-shard shard:
    uv sync --frozen --all-extras --dev
    uv run python scripts/fetch_fixtures.py
    uv run pytest tests/ -n logical --dist worksteal --shard={{ shard }} --durations=20 -rs --junitxml=junit.xml

deps: _deps-python _web-deps

_deps-python:
    uv tree -d 1 --outdated --all-groups

[working-directory('web')]
_web-deps:
    pnpm deps

# Export OpenAPI + generate frontend client
generate: _openapi _web-gen-client

_openapi:
    uv run python scripts/export_openapi.py

[working-directory('web')]
_web-gen-client:
    pnpm gen-client

alias api := generate

dev: generate _dev-servers

[parallel]
_dev-servers: _dev-uvicorn _dev-web

_dev-uvicorn:
    uv run uvicorn amane.api.app:create_app --factory {{ reload_args }} --host {{ host }} --port {{ port }}

# 代理目标由 vite.config.ts 从 AMANE_PORT 读出, 因此端口可任意改; 前端代码不读 API 地址.
[env('AMANE_PORT', port)]
[working-directory('web')]
_dev-web:
    pnpm dev

build: generate _web-build

[working-directory('web')]
_web-build:
    pnpm build

[working-directory('web')]
_web-bundle:
    pnpm exec vite build

[env('AMANE_HOST', host)]
[env('AMANE_PORT', port)]
start: build
    uv run python -m amane.server

# Preview docs site (http://127.0.0.1:8001)
docs:
    uv run --group docs mkdocs serve --dev-addr {{ host }}:{{ port }}

# Rasterize assets/logo.svg → favicon + app.ico + app.icns
icons:
    uv run python scripts/generate_icons.py

# 同步 MediaWiki 简繁词表; 默认只报告差异, 写入加 --write
sync-zhcdict:
    uv run python scripts/sync_zhcdict.py

# macOS-only: sync → web → frontend build → PyInstaller .app
macos-app: sync build
    bash scripts/build_macos_app.sh

# Windows-only: sync → web → frontend build → PyInstaller onedir + Native AOT shell
windows-app: sync build
    pwsh -NoProfile -File scripts/build_windows_app.ps1

# SPA 由服务端提供, 不依赖 web/dist; 无 androidapp/keystore.properties 时退回 debug 包
# 构建 Android 壳的 APK (需 JDK 17+ 与 Android SDK)
android-app:
    uv run python scripts/build_android_app.py

# 编译 Android 壳并运行单元测试 (CI 门禁; 需 JDK 17+ 与 Android SDK)
android-check:
    ./androidapp/gradlew -p androidapp --console=plain :app:assembleDebug :app:testDebugUnitTest

# Full local gate: generate → fix → check → build
all: generate fix check build

# Bump version, generate client, commit, tag vX.Y.Z (does not push)
bump kind:
    uv run python scripts/bump_version.py precheck {{ kind }}
    uv version --bump {{ kind }}
    just generate
    uv run python scripts/bump_version.py commit

# Preview next version / commit / tag (no writes)
bump-dry kind:
    uv run python scripts/bump_version.py precheck {{ kind }} --dry-run

# Strip magic trailing commas (imports + ≤3-arg defs/calls), then ruff format
strip-commas *args:
    uv run python scripts/strip_magic_commas.py {{ args }}

# Replay a scrape task from a task record (dir or zip)
repro path *args:
    uv run python -m amane.observability {{ path }} {{ args }}
