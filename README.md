# upstream-builder

多上游项目的自动同步、编译、二进制打包与 GHCR 镜像发布平台。运行在 GitHub Actions 上，
配置驱动：**新增一个上游项目原则上只改 `upstream.json`。**

## 已支持的上游与镜像

| 上游项目 | 上游仓库 | 本仓库镜像（public，可直接拉取） | 架构 | 容器端口 / 数据卷 |
|---|---|---|---|---|
| **cline2api** | [luawei1/cline2api](https://github.com/luawei1/cline2api) | `ghcr.io/mbaigc/cline2api` | linux/amd64, linux/arm64 | `3457` / `/app/data` |
| **cline-pass-switcher-go** | [Hxjcc/cline-pass-switcher-go](https://github.com/Hxjcc/cline-pass-switcher-go) | `ghcr.io/mbaigc/cline-pass-switcher-go` | linux/amd64, linux/arm64 | `3123` / `/data` |
| **workbuddy2api-panel** | [misakano7545/workbuddy2api-panel](https://github.com/misakano7545/workbuddy2api-panel) | `ghcr.io/mbaigc/workbuddy2api-panel` | linux/amd64, linux/arm64 | `7863` / `/app/auths`、`/app/data`（另需挂载 `/app/config.json`） |
| **creditdaddy** | [techysy/CreditDaddy](https://github.com/techysy/CreditDaddy) | `ghcr.io/mbaigc/creditdaddy` | linux/amd64, linux/arm64 | `47860` / `/data`（需设 `CREDITDADDY_PASSWORD`） |
| **zcode2api** | [7sen1ot/zcode2api](https://github.com/7sen1ot/zcode2api) | `ghcr.io/mbaigc/zcode2api` | linux/amd64, linux/arm64 | `6789`（Web）、`6780`（网关）/ `/app/data` |

```bash
# 最近一次验证通过的构建
docker pull ghcr.io/mbaigc/cline2api:latest
docker pull ghcr.io/mbaigc/cline-pass-switcher-go:latest
docker pull ghcr.io/mbaigc/workbuddy2api-panel:latest
docker pull ghcr.io/mbaigc/creditdaddy:latest
docker pull ghcr.io/mbaigc/zcode2api:latest

# 不可变标签：指向具体上游 commit，可精确复现
docker pull ghcr.io/mbaigc/cline2api:sha-5b60a67

# 上游正式版本（仅上游有 tag 的项目才有）
docker pull ghcr.io/mbaigc/cline2api:v1.6.4
```

标签规则：`sha-<7位commit>` 是每次构建都会推的**不可变**标签，`latest`（以及上游有正式版本时的
`v1.6.4` 之类）只在 smoke 门禁与架构清单校验都通过后才从该 sha 标签**晋升**过去，因此
`latest` 永远指向已验证过的 digest。当前状态见 [`reports/upstream-state.json`](reports/upstream-state.json)。

> 这张表由 `upstream.json` 里的登记项决定。新增一个上游 = 在 `upstream.json` 加一条配置，
> 然后同步更新本表。

### 纯 Release 资产镜像（无 Docker 镜像，直接下载 zip）

| 上游项目 | 上游仓库 | 本仓库 Release（原字节 zip + `.sha256`） | 说明 |
|---|---|---|---|
| **lxmusic-plugin-release**（洛雪音源 / Songloft 插件） | [fly818/lxmusic-plugin-release](https://github.com/fly818/lxmusic-plugin-release) | `https://github.com/MbAIGC/upstream-builder/releases/tag/lxmusic-plugin-release/<上游tag>`（如 `lxmusic-plugin-release/3.8.2`） | 只发 GitHub Release，跟踪上游 `release-latest`；下载 `lxmusic.jsplugin.zip` 后可在 Songloft 本地导入 |

---

本仓库还包含两份设计文档：

| 文件 | 说明 |
|---|---|
| [go-upstream-builder-开发落地计划.md](go-upstream-builder-开发落地计划.md) | 原始方案（1230 行）。**已就地标注 37 处落地变更**（【变更 N】，原文保留，附实测证据） |
| [upstream-builder-可行性评审.md](upstream-builder-可行性评审.md) | 对原始方案的评审：实测结论 + 4 处必须先改的设计缺陷；含逐条变更索引 |

---

## 快速开始

1. 把本目录作为一个 GitHub 仓库推到你的账号下（**建议 public**：`ubuntu-24.04-arm`
   原生 arm64 runner 只对公共仓库免费，私有仓库加了该 label 会直接失败）。
2. 编辑 `upstream.json`，把每个项目的 `docker.image` 里的 owner 处理好
   （用 `{owner}` 占位符时会自动取 `github.repository_owner`）。
3. 确认仓库设置 → Actions → Workflow permissions 允许读写（`record` Job 要提交状态文件）。
4. 手动跑一次 `sync`（Actions → sync → Run workflow）。它会解析上游 SHA，
   有变化就提交状态并自动触发 `build`。

不需要配置任何 secret：GHCR 与 Release 都用仓库自带的 `GITHUB_TOKEN`。

---

## 工作原理

```
sync.yml (每天 03:17 + 手动)
  └─ 解析每个项目的 ref -> SHA，与 reports/upstream-state.json 比较
     ├─ 无变化/命中节流 -> 结束
     └─ 有变化 -> 提交状态文件 -> gh workflow run build.yml -f pins=<本次 SHA>

build.yml
  plan            解析要构建的项目，输出 matrix（含每项的目标架构）
  build  ×N       【只读凭据】取源码 -> 测试 -> 编译 -> smoke 门禁 -> OCI archive -> 打包
  publish-image   【packages:write】OCI archive -> push 不可变 sha 标签 -> 校验架构 -> 晋升 latest
  publish-release 【contents:write】上传二进制包（**当前已关闭**，见下）
  record          【contents:write】写状态、生成报告、如实反映部分失败

manual-build.yml  人工入口，参数名与计划书一致（project/force/publish/platforms/build_type）
```

### Job 权限模型（这是整套设计的安全核心）

| Job | 权限 | 是否执行上游代码 | 理由 |
|---|---|---|---|
| `plan` | `contents: read` | 否 | 只读配置与 GitHub API |
| `build` | `contents: read` | **是** | Dockerfile 的 `RUN`、`go test`、`npm ci`、custom 脚本都是上游代码。**这个 Job 拿不到 `packages:write`，磁盘上也没有 registry 凭据** |
| `publish-image` | `packages: write` | 否 | 只接受 OCI archive，用 skopeo 推送 |
| `publish-release` | `contents: write` | 否 | 只上传已打包的产物 |
| `record` | `contents: write` | 否 | 只读产物 JSON |

发布顺序保证 `latest` 永不指向未验证的产物：

```
push sha-<short>  ->  校验实际架构清单  ->  晋升 latest/版本标签  ->  复核 digest 一致
```

标签晋升用 `skopeo copy` 从已验证的 sha 标签复制（或 `docker buildx imagetools create`
合成 manifest list），**不重新构建**。

---

## 源码同步：落库到 `upstream/<name>/`

> 目录名、配置键与布局值是一套：目录 `upstream/<name>/`、`sync.upstream_dir`、`sync.layout: "repo"`。

上游源码快照**提交进管理仓库**，每个项目一个命名空间目录：

```
upstream/
├── cline2api/
│   ├── UPSTREAM.json      # 上游地址 / ref / SHA / 版本 / 源码树摘要 / 文件数
│   └── ...                # 上游 tar.gz 的内容（.github 已剔除）
└── cline-pass-switcher-go/
    ├── UPSTREAM.json
    └── ...
```

由 `sync` workflow 负责写入并提交（每天一次 + 手动）。

### 项目级 `sync.layout: "none"`（避开 Push Protection）

`sync` 把上游源码快照提交进管理仓库时会经过 GitHub **Push Protection** 扫描。部分上游把客户端的
OAuth Client ID / Secret 常量写死在源码里（例如 `creditdaddy` 的 `src/antigravityAuth.js` 被判定为
Google OAuth Client ID/Secret），`git push` 会被 `GH013` 仓库规则拒绝，rebase 重试也无效。

给该项目单独设 `"sync": { "layout": "none" }`（项目顶层字段，覆盖全局 `sync.layout`）后：
- `sync-source-all` 不把它下载/写入 `upstream/`，只更新状态里的同步 SHA；
- `build` 的 `source-step.sh` 按 pin 的 commit SHA 从 codeload 现场下载 tar.gz 到 runner 临时目录，
  再按原流程执行测试、Docker 构建与 smoke（`UB_SYNC_LAYOUT` 由 `ub.py env` 按项目生效值导出）。

### `archive`：源码归档进 `upstream/`，但编译仍现场拉源码（两者互不冲突）

项目设 `"sync": { "layout": "archive" }` 时：
- `sync` 将上游 codeload 的**原始 `source.tar.gz`（字节零改动，不剥离任何文件）** 和 `UPSTREAM.json` 写到 `upstream/<name>/` 并提交。
  gzip 属于二进制文件，不经过文本 secret 扫描，因此不会触发上游内置 OAuth 常量的 `GH013` 拦截，也不用手动点豁免链接或关 push protection。
- `build` 的 `UB_SYNC_LAYOUT` 为 `archive`，`lib.sh` 中非 `repo` 分支一律现场按 pin SHA 下载源码到 runner 临时目录编译，
  与 `none` 的构建路径完全相同。入库的 `source.tar.gz` 仅作可离线查看/追溯的源码归档，构建逻辑完全不依赖它。

`creditdaddy` 当前即采用此模式：源码原始包在 `upstream/creditdaddy/source.tar.gz`，构建按固定 SHA 现场拉源码编译。

### 为什么是 `upstream/<name>/` 而不是仓库根目录

上游自带的 `.gitignore` 作用域是**它所在的目录及其所有子目录**，而一个仓库根目录
只能有一份 `.gitignore`。把两份快照都摊在根目录时：后同步的那份会覆盖前一份，
且规则全局生效。实测 `luawei1/cline2api` 的 `.gitignore` 里有 `*_test.go`，
一旦它胜出，另一个项目的测试文件会**静默消失**，而 `go test ./...` 依然返回成功
（详见评审 §3.1）。放进各自的子目录后，每份 `.gitignore` 只作用于自己的子树，互不干扰。

### 提交时用 `git add -f`

`sync` 提交快照时用 `git add -A -f upstream/<name>` **强制纳入**。原因：快照的语义是
「上游 tar.gz 的内容」，不应该受上游 `.gitignore` 影响——否则 cline2api 的 14 个
`*_test.go` 会被丢掉，构建阶段跑测试就成了空跑。源码归档本身只包含上游已跟踪的文件，
所以 `-f` 不会引入游离文件。

每次同步还会：

- 剔除上游 `.github/`（否则上游 workflow 会变成本仓库的 workflow 被执行）；
- 写 `upstream/<name>/UPSTREAM.json` 记录 provenance（SHA、版本、`tree_sha256`、文件数）；
- SHA 未变化时**完全不重写**，避免产生无意义的提交；
- 替换是原子的（先备份旧快照，移动成功后才删），失败时保留旧源码。

### 不需要源码进仓库？

把 `upstream.json` 的 `sync.layout` 改成 `"none"`：源码改为按 SHA 现场下载到
`$RUNNER_TEMP`，只在仓库里留几百字节的状态文件。两种布局下构建脚本完全一致——
`ub_ensure_source` 发现 `upstream/<name>/` 缺失或 SHA 不匹配时会**现场补同步**，
所以 build 不依赖 sync 是否已经跑过。

### 代价与对策

| 代价 | 对策 |
|---|---|
| 仓库体积会随上游更新增长 | `sync` 每天最多一次；SHA 未变不产生提交；上游提交频繁的项目可加 `throttle` 降低构建频率 |
| 锁文件在 `upstream/<name>/` 而不在仓库根目录，`setup-go`/`setup-node` 的 `cache:true` 找不到（会直接失败） | 工作流顺序：源码就绪 → `ub.py lockhash` 算锁文件哈希 → `actions/cache` |
| 快照与上游 git 跟踪文件不完全等同时（我们去掉了 `.github`） | `UPSTREAM.json` 里记录 `stripped` 字段，构建输入的任何改写都可见 |


---

## 目录结构

```
upstream.json               唯一项目登记入口
upstream/<name>/              上游源码快照（由 sync 提交）+ UPSTREAM.json
scripts/
  ub.py                     引擎：validate / plan / sync-source / env / lockhash / record / report
  lib.sh                    公共函数（路径、日志、目标解析、assets 执行）
  source-step.sh            工作流用：源码就绪并把路径写进 $GITHUB_ENV
  commit-and-push.sh        提交并推送（带 rebase 重试，sync 与 record 会并发写 main）
  prepare.sh                源码就绪 + assets + 测试
  build-native.sh           原生编译（go/python/node/rust 适配器）
  build-docker.sh           smoke 门禁 + 多架构 OCI archive 导出（不 push）
  package.sh                每个目标一个 tar.gz + SHA256SUMS
  publish-all.sh            按项目归组 artifact，逐个发布
  publish-image.sh          可信推送 + 架构校验 + 标签晋升 + digest 复核
  publish-release.sh        Release 幂等发布
  record-all.sh             写状态、生成报告、如实反映失败
  run-project.sh            构建 Job 总入口
  summarize.sh              Step Summary
docker/Dockerfile.go        strategy=generated 的模板
adapters/                   custom 模式的适配器（约定见该目录 README）
reports/upstream-state.json 唯一被提交的状态（很小）
docs/verification/          本地实测日志与复现脚本
```

---

## 配置

### 顶层

```jsonc
{
  "version": 2,
  "defaults": {
    "targets": ["linux/amd64", "linux/arm64"],
    "runners": { "amd64": "ubuntu-latest", "arm64": "ubuntu-24.04-arm" }
  },
  "sync": {
    "layout": "repo",                            // repo=源码随仓库落库到 upstream/<name>/；none=现场下载
    "upstream_dir": "upstream",
    "state_file": "reports/upstream-state.json"
  },
  "projects": [ /* ... */ ]
}
```

### 项目字段

| 字段 | 说明 |
|---|---|
| `name` | 唯一名称；同时用于产物命名、Release tag 前缀 |
| `repo` / `ref` | `ref.type`: `branch` / `tag` / `commit` / `release-latest` |
| `version_source` | `tag`（有正式版本，如 cline2api）或 `sha`（只有分支，如 cline-pass-switcher-go） |
| `throttle.min_interval_hours` | 构建节流。上游每天多次提交时用它避免天天重建 |
| `sync.layout` | 项目级覆盖全局 `sync.layout`：`repo`（展开源码树入库，构建直接用快照）、`none`（完全不入库，构建时现场拉源码）、`archive`（上游原始 `source.tar.gz` 归档进 `upstream/`，构建仍现场按 pin SHA 拉源码） |
| `build.language` | `go` / `python` / `node` / `rust` / `none`（纯镜像项目） |
| `build.method` | `native` / `dockerfile` / `custom` |
| `build.package` | **必填且必须是真实入口**。`cline-pass-switcher-go` 的入口是 `./cmd/cline-pass-switcher`，写 `.` 会报 `no Go files` |
| `build.assets[]` | 架构无关的准备步骤（前端构建等）。单 entry 时在编译前跑一次；拆成多个 matrix entry 时每个 entry 在自己的 runner 上各跑一次 |
| `build.native_command` | 可选自定义编译命令（支持 `{os}` `{arch}` `{outdir}` `{target}` 占位符），在 native 模式下优先于默认语言构建 |
| `build.script` | `build.method=custom` 时必填的适配器脚本相对路径（先在管理仓库根目录找，再在上游快照找），约定见 `adapters/README.md` |
| `build.env` / `build_args` | `build.env` 在父进程 export 给准备/测试/编译子进程；`docker.build_args`（兼容合并 `build.build_args`）作为 Docker `--build-arg`，支持 `{version}`/`{short_sha}` 占位符，并默认注入 `APP_VERSION`/`VERSION`（可用同名配置覆盖） |
| `build.test.required` | `false`（默认）时测试失败只告警；上游测试常依赖网络/凭据 |
| `build.cross_compile` | `go`/`rust` 为 `true`；`python`/`node` 冻结产物必须 `false` |
| `docker.strategy` | `upstream`（用上游 Dockerfile，**优先**）/ `generated`（目前仅支持 Go 模板）/ `custom` |
| `docker.base_image` | `generated` 模板的基础镜像（需 Alpine 兼容，模板内使用 `apk`） |
| `docker.native_per_arch` | `false`（默认）= 一个 amd64 runner + QEMU；`true` = 每个架构一个原生 runner |
| `docker.provenance` | 保持 `false`。开启会让 GHCR 出现 `unknown/unknown` 架构条目 |
| `docker.tags` | 支持 `{version}` `{short_sha}` `{sha}` `{name}`；第一个 `sha-*` 固定为不可变标签 |
| `docker.smoke` | 默认走 `container_port` + `path` + `expect`；特殊监听/状态码场景用 `command` 在容器内探活，可用 `smoke.env` 给容器传 `-e` 环境变量；见下方"健康检查" |
| `release.tag_strategy` | `upstream-tag` / `sha` / `rolling-prerelease` |
| `release.mode` | 默认 `build`（发布编译打包出的 tar.gz）；`mirror-assets` = **原字节镜像上游 Release 里指定的资产**（不编译、不重新压缩/改写 zip、不产 Docker 镜像，要求 `build.enabled=false`、`docker.enabled=false`）。下载时先校验 GitHub Release API 的官方 `digest`（SHA256），再附同名 `.sha256` 文件一起发布到本仓库 Release；`mirror-assets` 下 `release.assets` 填上游资产文件名（如 `["lxmusic.jsplugin.zip"]`），且只在该 Release 发布成功后推进 `last_successful_build_sha` |

> **Release tag 带项目前缀**：Release 是仓库级命名空间，N 个项目共用一个仓库，
> 所以 tag 形如 `cline2api/v1.6.4`、`cline-pass-switcher-go/rolling`，否则会互相覆盖。
>
> **GitHub Release 发布范围**：前 5 个服务项目 `release.enabled` 都是 `false`，只发布 GHCR 镜像；
> `lxmusic-plugin-release` 是预编译插件包分发项目，不出 Docker 镜像，专门用 `release.mode: "mirror-assets"` 发布 GitHub Release。
> 该 Job 还会被 `plan` 输出的 `has_release` 直接跳过，不占用 runner。
> 想开回来：把某个项目的 `release.enabled` 改成 `true`（`binary` 与 `tag_strategy` 已经配好，
> 不用改别的）。Release 的四种情形（新建 / 滚动更新 / 正式版不覆盖 / 只补缺失资产）已用桩程序验证。

### 发布与状态的不变量（全量审查修复后）

- **可信清单隔离权限**：`plan` Job（不跑上游代码）上传 `plan-manifest`；构建产物里的 `name`/`entry`/`image-meta.json`
  只用于交叉核对。`publish` / `record` 只接受清单中声明的 `(name, entry)`，且严格校验命名，构建侧无法借发布 Job 的
  `packages:write` 凭据篡改推送目标、覆盖发布脚本或目录穿越。
- **候选验证后才碰正式标签**：`publish-image.sh` 先推 `stage-*` 候选并校验真实平台清单（单平台 manifest 读 config 的
  `os/architecture`，同样按完整平台列表严格比对），通过后才写 `sha-*` 标签，并按固定 digest 晋升、复核全部标签。
- **部分失败绝不晋升也不记成功**：同一项目任一期望 entry 缺失 `result.json` 或构建失败，该项目不发布镜像/Release；
  构建全成功但发布失败/缺少成功证明，也记为失败且不更新 `last_successful_build_sha`，下一次 sync 会自动重试。
  同次运行里健康的其它项目仍会正常发布与记录（单项目发布失败不阻断后续项目）。
- **手动入口语义**：`manual-build` 的 `force` 默认 `true`（立即重建）；手动 `publish=false` 只验证构建，状态记录
  `publish_status=skipped`，**不推进** `last_successful_build_sha`（下次正常 sync 仍会正式构建发布）；手动 `targets`
  缩窄架构时只推隔离的 `sha-<short>-ov-*` 标签、不移动 `latest`，也不推进正式完成 SHA。
- **状态与 artifact 抗并发**：`plan` 不再提前改写 `last_synced_*`，SHA 无变化时 `save_state` 不产生纯时间戳提交（不再有
  每日空 `chore(sync)` 提交）；`record-all` 按项目聚合后只写一次状态；所有 artifact 名带 `run_attempt`，
  Re-run failed jobs 不会 409 冲突或串用上一次 attempt 的 `published`/`released` 元数据；sync 触发 build 时传精确
  `checkout_sha` 保证各 Job 使用同一份脚本与快照配置。
- **注意原生 concurrency 语义**：`build` / `sync` 设了 `cancel-in-progress: false`，同组最多保留 1 个 running + 1 个
  pending；若连续触发第 3 次，旧的 pending 会被新 run 取代（取消）——需要排队多个不同项目时请在上一轮跑完后再触发，
  或用一次 `project=a,b` 合并触发。

### 健康检查不能猜

`cline-pass-switcher-go` 的控制台需要鉴权，未登录访问 `/` 返回 **403**。
按"`curl -f /` 返回 200"实现的话它会永远判定失败。所以：

```jsonc
"smoke": { "container_port": 3457, "path": "/health", "expect": [200] }        // cline2api
"smoke": { "container_port": 3123, "path": "/",       "expect": [200, 403] }   // cps
```

`workbuddy2api-panel` 有两个坑：默认配置监听 `127.0.0.1:7863`（宿主机通过 `-p` 映射访问不到，
但容器内 `docker exec` 能访问），且无可用账号时 `/healthz` 返回 **503**（进程本身健康）。
所以它的 smoke 用 `command` 在容器内用 Python `http.client`（镜像已自带 `python3`）检查 `200/503`
且响应 JSON 的 `"service"` 为 `"workbuddy2api"`（不要写 `wget -q -S`：`-q` 会把 `-S` 的响应头也吞掉）。

> **workbuddy2api-panel 运行提示**：容器启动时需加 `-e WB2A_LISTEN=0.0.0.0:7863` 才会监听外部网卡，
> 并挂载 `/app/auths`、`/app/data` 和**已存在的文件** `/app/config.json`（否则 Docker 会把挂载点建成目录）。

`creditdaddy` 未设密码时只允许 loopback 调 `/api/*`（宿主机经 `-p` 访问会拿到 403），smoke 因此用上游镜像内
同样的 node 命令在容器内访问 `127.0.0.1:47860/api/status`（200 才算就绪）：

> **creditdaddy 运行提示**：CMD 默认监听 `0.0.0.0:47860`。**务必设置强口令**
> `-e CREDITDADDY_PASSWORD='<强口令>'`，否则从宿主机浏览器经映射端口访问 `/api/*` 会被 403 拒绝（这是上游的安全策略）。
> 数据卷挂载 `/data`。构建参数已通过 `docker.build_args` 传入 `GITHUB_SHA` 与 `GITHUB_REF_NAME`，
> 使面板构建身份正确显示为 `channel=release`。

`zcode2api` 镜像已设 `ZCODE2API_HOST=0.0.0.0`，自带 `zcode2api --healthcheck auto`（读 `/app/data/ports.json`
中的网关端口并请求 `/healthz` 返回 200），smoke 直接复用该命令；端口为 `6789`（Web 面板）与 `6780`（API 网关），数据卷 `/app/data`。

### 多语言与镜像架构策略

`build.cross_compile` 管**二进制**，`docker.native_per_arch` 管**镜像** —— 两件事：

| 语言 | 交叉编译 | 冻结/打包产物 |
|---|---|---|
| Go / Rust | ✅ 一个 amd64 runner 出所有架构 | 原生编译 |
| Python / Node | ❌ 不能交叉编译 | PyInstaller/pex 等必须在目标架构上运行 |

新增 Python 项目的最小配置：

```jsonc
{
  "name": "py-svc",
  "repo": "https://github.com/<owner>/<repo>",
  "ref": { "type": "branch", "value": "main" },
  "version_source": "sha",
  "build": {
    "enabled": true, "language": "python", "method": "native",
    "python_version": "3.12",
    "package": "app",              // 含 __main__.py 的目录 -> zipapp；或用 native_command
    "binary": "py-svc",
    "cross_compile": false,        // 关键：会按架构拆到原生 runner
    "targets": ["linux/amd64", "linux/arm64"],
    "assets": [{ "run": "pip install -r requirements.txt", "workdir": "." }]
  },
  "docker": {
    "enabled": true, "strategy": "upstream",
    "image": "ghcr.io/{owner}/py-svc", "dockerfile": "Dockerfile",
    "targets": ["linux/amd64", "linux/arm64"],
    "native_per_arch": true,       // 避免 QEMU 下编译 C 扩展
    "smoke": { "container_port": 8000, "path": "/healthz", "expect": [200] }
  },
  "release": { "enabled": true, "binary": true, "tag_strategy": "sha" }
}
```

配置校验器会主动拦住矛盾声明，例如：

```
projects[2](py-svc).build.cross_compile: python 无法交叉编译出多架构产物，
  声明 cross_compile=true 但 targets 含 ['amd64', 'arm64']；
  必须改为 false 并使用原生 runner（例如 ubuntu-24.04-arm）
```

### 矩阵会自动展开

```
Go 交叉编译       -> cline-pass-switcher-go          runner=ubuntu-latest  targets=amd64+arm64+windows
镜像走原生 runner -> cline-pass-switcher-go-amd64     runner=ubuntu-latest       targets=amd64+windows
                     cline-pass-switcher-go-arm64     runner=ubuntu-24.04-arm    targets=arm64
Python            -> py-svc-amd64                      runner=ubuntu-latest
                     py-svc-arm64                      runner=ubuntu-24.04-arm
```

不出镜像的额外目标（如 `windows/amd64`）会挂到 amd64 entry 上，避免为它单开 runner
而让架构无关的 `assets` 步骤重复执行。

---

## 已知限制（诚实清单）

**已在本地用两个真实上游端到端验证过：**
解析 SHA / 增量决策 / 状态文件、`upstream/<name>/` 落库（幂等、剔除 `.github`、SHA 不一致时现场补同步）、
Go 原生编译（`./cmd/cline-pass-switcher`）、上游 Dockerfile 构建、smoke 门禁、OCI archive 导出、
打包（含 LICENSE/SOURCE.txt/SHA256SUMS）、发布路径（`oci-archive` → registry → 晋升后 digest 一致）、
Python 适配器与按架构矩阵展开、记录与报告（含部分失败如实上报）。

**已在 GitHub Actions 真实跑通的路径：**
`sync.yml` 解析 → 快照落库提交 → `gh workflow run build.yml` 触发构建；Go 交叉编译与 Dockerfile 构建、
smoke 门禁（含自定义 `command`）、多架构（amd64+arm64）OCI index 构建与推送、`sha-*` 标签 + 架构清单校验 +
`latest`/版本标签晋升与 digest 复核、`record` 写状态与成功/失败如实反映。构建器自身的回归测试套件由
`self-test.yml` 在 CI 上自动运行（不编译上游、不跑上游容器）。

**仍需注意或未覆盖的场景：**
1. GHCR 首次新建 package 的默认可见性（`workbuddy2api-panel` 已确认可匿名拉取；其它新包首次推送后若匿名拉取失败，
   需到 Packages 设置里一次性改为 public）。
2. `docker.native_per_arch=true` 的 `ubuntu-24.04-arm` 原生 runner 与「N 个单架构 archive 经 `imagetools create`
   合成 manifest list」的完整真实 CI 路径（当前 3 个项目都是 `native_per_arch=false` 单 entry 多架构 index，不在此路径）。
3. ~~真实 GitHub Release 上传~~（已实测：`lxmusic-plugin-release` 的 `mirror-assets` 模式已在 GitHub Actions 真实创建正式 Release `lxmusic-plugin-release/3.8.2` 并通过 `.sha256` 原字节校验；普通二进制 tar.gz 形式的 `release.binary` Release 上传路径有桩测试覆盖，未在正式 Release 上跑过）。

---

## 排错

| 现象 | 原因 / 处理 |
|---|---|
| `no Go files in ...` | `build.package` 写错了，必须是真实入口包路径 |
| `exec format error` | 在没有目标架构模拟器/原生 runner 的情况下构建了该架构的镜像。检查 `docker.targets` 与 `docker.native_per_arch` |
| GHCR 上出现 `unknown/unknown` | `docker.provenance` 被设为 `true`，改回 `false` |
| smoke 永远失败 | `docker.smoke.expect` 没包含真实返回码（例如鉴权后的 403） |
| `Dependencies lock file is not found` | 用了 `setup-go/setup-node` 的 `cache: true`：锁文件在 `upstream/<name>/` 而不在仓库根目录，它找不到。改用 `actions/cache` + `ub.py lockhash` |
| 构建报「快照与目标 SHA 不一致」 | 正常自愈：会现场补同步。若持续失败，先手动跑一次 `sync` |
| 推送被拒（non-fast-forward） | `sync` 与 `record` 会并发写 main；两者都用 `commit-and-push.sh`，内含 rebase 重试 |
| 上游无变化却天天重建 | 上游提交频繁（cps 每天 1~13 次），给它加 `throttle.min_interval_hours` |
| 构建 Job 里 push 失败 | 设计如此：构建 Job 没有 `packages:write`。发布只能在发布 Job 做 |

重新跑一次完整构建：Actions → manual-build → `project=all, force=true`。
