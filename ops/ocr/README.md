# CloudHouse 组织级 OpenCodeReview

组织仓库里的轻量触发工作流调用本仓库的可复用工作流；审查任务只调度到组织 runner group `cloudhouse-review`，由 `dyw-003-review` 执行。触发事件为 PR `opened`、`synchronize`、`reopened`，也可用 `workflow_dispatch` 指定一个开放 PR。

## 成员资格与信任边界

- 只接受目标仓库属于 `cloudhouse-org`、仍开放且基础分支属于该仓库的 PR。
- GitHub 托管的 authorize job 只做粗筛：PR 作者必须对目标仓库有访问权（`author_association` 为 `MEMBER`、`OWNER` 或 `COLLABORATOR`）。没有仓库访问权的外部作者不会分配自托管 runner。
- 真正的成员判定在 dyw-003 的可信代码里实时完成：`ops/ocr/membership.py` 用本机专用凭据读取组织成员名单，只有 `/orgs/{org}/members/{author}` 返回 204 才放行。外部协作者不是组织成员，因此被拒绝。
- 判定失败关闭：凭据缺失、权限不足、API 不可达或返回意外状态时，membership job 直接失败，不启动审查；确认非成员时跳过审查并写入步骤摘要。
- 发布每条意见前再次读取 PR 状态、head SHA、目标仓库，并重新核验作者成员资格；PR 关闭、更新或作者失去成员资格时丢弃结果。
- 支持组织成员从 fork 提交的 PR。其他仓库的外部成员身份或协作者关系不会放行。
- 审查工作树检出目标仓库的可信 base SHA，只抓取 PR Git 对象用于 diff；不 checkout、不执行、不加载 PR 分支中的规则或脚本。
- `cloudhouse-review` runner group 必须限制为本可复用 workflow 的完整路径和固定 SHA。不要把标签当作权限边界，也不要将此 runner 加入 CI 或 production runner group。
- 检查是建议性的，不自动批准或请求变更；不要将 OCR 状态设为合并必需检查。

## 配置与本机凭据

在 `cloudhouse-org` 的所有**未归档仓库**（私有和公共）安装调用 workflow。可复用 workflow 会再次检查仓库归属、PR 仍开放、base 属于当前仓库，并且 PR 作者对目标仓库有访问权；没有仓库访问权的外部作者不会分配自托管 runner。`cloudhouse-review` runner group 允许公共仓库，但只允许调用固定 SHA 的本可复用 workflow。

每个私有仓库单独配置以下 Actions variables（变量不是凭据）：

| 名称 | 要求 |
| --- | --- |
| `OCR_REVIEW_ENABLED` | 严格设为 `true` 才启用 |
| `OCR_LLM_MODEL` | 模型标识 |
| `OCR_USE_ANTHROPIC` | `true` 或 `false` |

API 地址固定为 `https://coding.dashscope.aliyuncs.com/v1`，不读取仓库可修改的 URL 变量，避免把 dyw-003 本机 token 转发到其他地址。每个私有仓库配置 `OCR_REVIEW_ENABLED` 启用开关、`OCR_LLM_MODEL` 模型标识和 `OCR_USE_ANTHROPIC` 协议变量。公共仓库由 GitHub 托管的 authorize job 先验证成员资格；只有通过的组织成员 PR 才会被派到 dyw-003。审查工作流只检出可信 base、读取 diff，不检出或执行 PR 代码。GitHub 对公共仓库自托管 runner 有额外安全提示，因此 runner group 必须持续限制为固定共享工作流 SHA。

GitHub Actions secret 不用于这条链路。模型 token 只保存在 dyw-003 的 `/etc/cloudhouse-review/ocr-token`，所有者为 `root:cloudhouse-review`、权限为 `0640`；父目录为 `root:cloudhouse-review`、权限为 `0750`。只有专用 `cloudhouse-review` runner 账户所属组可以读取。审查步骤仅在运行时读取，并将 token 限定在该步骤的进程环境中，不写入 workflow 输出或 GitHub 日志。

在 dyw-003 上以 root 交互运行 `ops/ocr/setup-runner-token.sh`，在隐藏提示中输入专用模型 token。脚本不会回显或覆盖已有 token 文件。不要把 token 写进命令参数、仓库、Issue、PR 或聊天；轮换时按运维流程先移除旧文件再重新安装。若本机凭据文件或权限不符合要求，审查任务会失败关闭。

## 组织成员核验凭据

工作流的 `GITHUB_TOKEN` 读不到组织成员名单：它只能看到直接协作者，`/orgs/{org}/members/{author}` 对真实成员返回 404，团队与 GraphQL 成员接口不可访问。因此成员判定必须使用可读取组织成员名单的专用只读凭据。

凭据只保存在 dyw-003 的 `/etc/cloudhouse-review/membership-credential`，所有者 `root:cloudhouse-review`、权限 `0640`；父目录 `root:cloudhouse-review`、`0750`。`ops/ocr/membership.py` 会校验路径类型、属主、属组与权限，不符合即失败关闭。凭据不会写入 workflow 输出、步骤摘要或日志。

在 dyw-003 上以 root 运行 `ops/ocr/setup-membership-credential.sh` 安装，两种形式二选一：

- 隐藏提示输入令牌：`bash ops/ocr/setup-membership-credential.sh`
- GitHub App 私钥：`bash ops/ocr/setup-membership-credential.sh --app-id <数字> --key-file <私钥文件>`。App 只需组织 `Members: read-only` 权限；核验时按 `members: read` 申请最小权限的安装令牌。

不要使用个人广权限令牌；仓库里遗留的 `OCR_ORG_MEMBERSHIP_TOKEN` Actions secret 不参与本链路。

## 仓库规则与审查成本

若目标仓库可信 base 分支有普通文件 `ops/ocr/rules.json` 或 `ops/ocr/background.md`，审查使用这些文件；否则回退到本仓库内的通用规则。规则只从 base SHA 读取，PR 分支不能覆盖。

OpenCodeReview Linux x64 二进制固定为 v1.12.11，并按 SHA-256 校验。每次最多 500,000 tokens、2 路并发、单次分析 10 分钟、job 45 分钟、模型请求超时 120 秒。模型服务商会收到审查所需的 PR diff 和可信背景；必须确保该数据处理符合组织的代码与隐私策略，并在服务商侧设置账户限额。

不为公共仓库开启 `cloudhouse-review` runner group。即使当前 workflow 不执行 PR 代码，公共仓库和外部贡献场景也不属于此本机凭据审查的信任范围。
