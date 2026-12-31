# Repo Patrol

Repo Patrol 为多个 GitCode 仓库提供独立的 Issue 分流、PR 检视、实时看板和定期报告。每个仓库使用一个 TOML 配置，共用同一份代码。默认只读，不会自动评论、打标签、审批或合并。

当前适配 GitCode 的接口、门禁和检视机器人协议。项目可托管在 GitHub，运行无需 GitHub Actions。定时调度使用 macOS 用户级 launchd。

## v2.7.0 巡检与跟踪

新版本区分主 CI、平台门禁与本地检视质量。审查失败标签 `pr-audit-failed` 会阻止建议合入，`pr-audit-running` 表示等待。可用 TOML 的 `blocking_labels` 和 `waiting_labels` 补充项目规则。已满足审批条件的 PR 停止触发机器人，但看板继续单列平台状态。

如需跟踪扫描起点之前的开放 PR，将配置中的 `include_active_legacy_pr` 设为 true。默认回看最近 14 天，每轮最多刷新 20 个详情，按上次检查时间轮转。旧 PR 不进入常规工作队列，不做模型复核、不打标签、不评论。名单内 PR 不读取详情。详见[数据和指标说明](docs/ARCHITECTURE.md)。

升级前备份项目，保留现有 TOML。旧结论在门禁重新核验后才可再次展示为建议合入。历史轮次保留原统计口径。已暂停的分页异常可在升级后用[指定 PR 重试](docs/RECOVERY.md)恢复。

## 一键恢复

[部署与恢复手册](docs/RECOVERY.md) · [架构与数据库](docs/ARCHITECTURE.md) · [版本记录](CHANGELOG.md)

在 macOS 上准备好 Python 3.12、Git、已登录的 GitCode 和 Codex CLI，将项目配置放在 `~/.config/repo-patrol/project.toml`。双击 **Restore.command** 即可重建看板、小时巡检和 17 点报告任务。默认只读。双击 **Manage-Skips.command** 管理项目的跳过名单。

| 要做的事 | 在源码目录执行 |
| --- | --- |
| 本机原地恢复或首次部署 | `./Restore.command` |
| 换机导入备份并部署 | `./Restore.command "$HOME/Backups/patrol-01"` |
| 账号与环境自检 | `python3.12 -B ops.py doctor` |
| 保存队列、回执与逐轮记录 | `python3.12 -B ops.py backup "$HOME/Backups/patrol-01"` |
| 看哪些 PR 可以重试 | `python3.12 -B ops.py retry` |

Python 命令需先导出 PATROL_CONFIG。备份包含私有数据，请保存在仓库外，配置文件另存。仅在空目标导入可信备份。原地恢复会切换至只读，重新开放写入需按手册显式启用。

## 快速试用

准备 Python 3.12 和 Git。在仓库根目录执行离线测试，无需登录。

```sh
unset PATROL_CONFIG
python3.12 -B -m unittest discover
```

复制示例配置到仓库之外。将 repository、account、bot 和带时区的 start 替换成目标仓库、GitCode 登录名、检视机器人登录名和需要补扫的起点。

```sh
mkdir -p "$HOME/.config/repo-patrol"
cp project.example.toml "$HOME/.config/repo-patrol/project.toml"
export PATROL_CONFIG="$HOME/.config/repo-patrol/project.toml"
```

[示例配置](project.example.toml) 还可设置回复文案、允许的标签、复核关注点、CI 成功和阻塞标签、周报收件人及数据根目录。凭据由本机 CLI 管理，配置中不要填写令牌。

首次离线预览只读本地数据，无需连接 GitCode。

```sh
python3.12 -B digest.py --preview
```

远端巡检要求 gitcode CLI 已登录并与 account 一致。处理已有检视报告及正式 Issue 分流还需要能运行 codex exec 的 Codex CLI，建议在配置中指定可执行文件绝对路径。本地分析会把差异、相关评论和可选的同文件源码上下文作为输入交给 Codex，请先确认目标仓库允许使用该服务。

```sh
python3.12 -B patrol.py --audit
python3.12 -B patrol.py --read-only
```

| 命令 | 行为 |
| --- | --- |
| patrol.py --audit | 使用内存副本核对远端，写本地 audit.md，不触发机器人或深度复核 |
| patrol.py --read-only | 持久化扫描队列，复核可匹配的已有报告并生成看板，禁止远端写入 |
| patrol.py | 仅在配置明确设置 write = true 时运行。可打标签、回复 Issue 并发评论触发机器人 |
| digest.py --preview | 刷新看板并生成带 preview 后缀的日报和周报预览 |
| digest.py | 刷新看板，17 点后生成正式日报，周五另生成未发送的 EML 草稿 |

## 多仓库调度

不同项目分别复制配置并指定不同的 owner/repo。每次运行只选择一个配置。安装工具生成两个独立的任务文件，默认不会加载它们。生成前确认 PATH 中可找到 gitcode。

```sh
python3.12 -B install_local.py "$PATROL_CONFIG" --destination ./launchd
```

核对输出的两个 plist 后，分别执行 `launchctl bootstrap "gui/$(id -u)" "/绝对路径/任务.plist"`。停用时用相同的路径执行 `launchctl bootout "gui/$(id -u)" "/绝对路径/任务.plist"`。每份配置的标签名包含仓库标识与摘要，避免重名。改变写入模式、项目名称或解释器后需要重新生成并加载对应任务。请勿对同一项目并行运行两套调度器。

| 时间 | 输出 |
| --- | --- |
| 每小时整点 | index.html、latest.md 和带时间戳的逐轮日志 |
| 每天 17 点 | daily.html 及按日期归档的日报，区分当日新增、前晚补录和后续工作 |
| 每周五 17 点 | weekly-YYYY-MM-DD.eml，包含纯文本和 HTML，程序不会发信 |

统计使用北京时间，launchd 按 Mac 系统时区触发。需要准点运行时请将系统时区设为北京时间并保持用户已登录、设备唤醒。

## 队列与恢复

- 默认状态目录为 `~/.local/share/repo-patrol/<owner>/<repo>/`，报告在 `~/Repo-Patrol/<owner>/<repo>/`。仓库目录名统一转小写。不要在配置间混用 SQLite 数据库。迁移已有项目时先停旧任务并备份数据库、回执和源配置，避免重复评论。
- 机器人结果需带匹配的触发编号和提交版本，或符合 review-twin 标记协议。自定义机器人可在 patrol.py 的 reports 和 hourly.py 的 twin_revision 中扩展。缺少必要门禁或证据时不会给出合入建议。
- 优先读取 PR 差异。出现截断时，按完整 base/head SHA 尝试内容接口，或从状态目录下 source.path 指定的本地 Git 对象库只读补取。无法核对行数的文件保留为未覆盖。大变更可分批续检。
- 同一材料的技术失败最多尝试两次，首次失败后至少间隔 30 分钟。缺少验证资料时等待新材料。系统故障、复核完成率和业务状态分别统计。告警有变化时会更新 alerts.txt。
- 退出码 0 表示系统执行正常，仍可能存在业务待办。1 为局部执行错误，2 为认证、扫描或数据库故障，3 为本机文件或报告生成故障。
- 可对旧版数据库副本执行 `python3.12 -B replay.py /路径/副本.sqlite3` 离线检查存储文本的分流结果，不更改线上队列。

## v2.6.0 更新与升级

从 v2.4.0 升级时保留原 TOML、项目状态目录和调度设置。先停止对应项目的巡检与报告进程并备份数据库，更新整套代码，确认 Codex CLI 支持 `exec --output-schema`。在同一配置下运行 `digest.py --preview` 和 `patrol.py --read-only` 验证后再恢复调度。启动时清理旧版自动补充的上下文缓存，历史报告保留原统计口径。

- **复核与证据**。Issue 和 PR 使用 JSON Schema 校验输出，预算允许时对格式错误立即重试一次。诊断记录字段和错误类别。默认重点检查精度及溢出、跨流生命周期、显存、测试有效性和流水线，可通过项目的 `focus` 配置覆盖。复核按项目的 `focus` 配置执行，分列必要证据、上下文缺失和建议材料，保留命令参数与路径中的空格。建议材料不单独阻止合入。历史意见冲突须再核实。
- **源码范围**。仅对允许类型的源码按当前提交和批次定位变更行。每次复核最多尝试读取 12 次本地 Git 对象、2 次远端内容，每批额外上下文上限 9000 字符。自动补充会跳过匹配敏感路径或凭据规则的文件。启发式检查无法识别所有秘密，原始差异和评论也未经过此过滤。只对获准向 Codex 提交这些内容的项目启用复核。
- **重试与续检**。暂时读取失败或配额不足且模型明确报告上下文缺失时，至少间隔 60 分钟重试，最多补读两次。只对输入变化的批次重新请求分析。独立的差异文件补读策略见下文。
- **时间分配**。整轮目标 50 分钟，预留 3 分钟收尾。普通 PR 每轮 5 分钟，连续延后两轮后可增至 8 分钟。超大 PR 共享 5 分钟。单次分析最多 240 秒，剩余时间不超过 70 秒时不启动新调用。已发请求和收尾可能跨越预算边界。
- **看板**。分别展示执行完成率、代码覆盖率、证据充分率和合入建议。缩短超时导致的预算中断单列，连续两轮触发预算提醒。完整超时仍计入技术失败。纯格式错误单独告警。

## V2.4.0 更新与升级

升级前暂停旧调度并备份对应项目的数据库。沿用原 TOML 配置和状态目录。首次运行时，旧版合入建议会暂列人工确认，待最新触发、版本、报告及门禁重新核对。仅最新一次有效触发的报告可用于放行。重新分析和更换提交时保留历史阻塞意见，整改证据须匹配目标提交与问题内容。

本地分析依据与机器人报告分开保存。若从旧版试用代码升级且曾发生依据被覆盖，可用 restore_reviews.py 的 recover(db, previous) 比对同一项目升级前的只读快照。调用方负责备份和事务，常规升级无需运行此函数。

大变更按批次复用相同输入的分析结果。文件补读失败后最早两小时重试，同一材料每个文件每天最多尝试三次。看板和报告分开统计实际复核、结论复用、批次复用、续检和失败。缓存结论不计入实际复核完成率。

### 按仓库管理 PR 跳过名单

设置 PATROL_CONFIG 并运行一次预览或巡检后，可使用以下命令。名单只影响选定项目的 PR，保留原触发回执，同号 Issue 不受影响。

```sh
python3.12 -B skip_pr.py menu
python3.12 -B skip_pr.py add 42 53 --reason "等待上游"
python3.12 -B skip_pr.py add 65 --until "2030-01-02 09:00"
python3.12 -B skip_pr.py list
python3.12 -B skip_pr.py history
python3.12 -B skip_pr.py remove 42
python3.12 -B skip_pr.py export "$HOME/patrol-skips.json"
python3.12 -B skip_pr.py import "$HOME/patrol-skips.json"
```

未指定恢复时间时永久跳过。时间按北京时间解析，到期后由下一轮巡检恢复。跳过期间仅登记列表基本信息与新增量。恢复时重新计算等待时间。导入只添加同仓库尚未列出的编号，导出不会覆盖已有文件。导出文件可能含内部原因，请保存在代码库外。
