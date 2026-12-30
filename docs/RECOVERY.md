# 部署与恢复手册

适用于 Repo Patrol v2.6.1。一个配置管理一个 GitCode 仓库。下列命令在解压后的源码根目录运行，默认以当前 macOS 用户安装。使用稳定目录，例如 `~/Applications/repo-patrol`，加载后不要移动源码、解释器或配置。

## 先选恢复方式

| 场景 | 执行命令 | 结果 |
| --- | --- | --- |
| 首次安装，或原数据库仍在，调度丢失或升级 | `./Restore.command` | 检查环境，初始化或复用数据库，刷新看板，安装两个只读调度任务 |
| 迁移至新机器或空目录 | `./Restore.command "$HOME/Backups/patrol-01"` | 校验并导入指定备份，刷新看板，安装只读调度 |
| 离线演练或 Linux 验证 | `python3.12 -B ops.py deploy --local --backup "$HOME/Backups/patrol-01"` | 只恢复数据和看板，保留现有调度状态 |

**已有配置、登录和数据库时，双击 Restore.command 即可重建只读调度。** 原任务即使开启过远端写入，快捷恢复也会切换为只读。恢复不会立即触发 PR 机器人。首次恢复时若丢失数据库，请明确传入备份目录，避免从配置起点建立新队列。

## 初次准备

1. 安装 Python 3.12、Git、已登录的 GitCode CLI 和支持 `exec --output-schema` 的 Codex CLI。确认目标项目允许将差异、讨论和源码片段交给 Codex。请自行在两款 CLI 中完成登录，不要在仓库、TOML 或启动脚本里写令牌。
2. 将代码放在固定位置。若解压后脚本缺少执行位，在源码目录运行 `chmod +x Restore.command Manage-Skips.command`。请用普通登录用户运行，无需 sudo。
3. 准备独立配置。已有配置请保留原件。

```sh
mkdir -p "$HOME/.config/repo-patrol"
export PATROL_CONFIG="$HOME/.config/repo-patrol/project.toml"
test -e "$PATROL_CONFIG" || cp project.example.toml "$PATROL_CONFIG"
chmod 600 "$PATROL_CONFIG"
```

在编辑器里填写仓库、登录账号、机器人、带时区的扫描起点。仓库格式为 `owner/repo`。核对 `state_dir` 和 `output_dir`，工具会在其下自动加小写的仓库名。迁移时保留原账号、机器人及起点，调整新机器上的绝对路径。保持 `write = false`。自定义 Python 解释器可在终端设置 `PATROL_PYTHON`。Finder 双击使用默认配置和系统路径，需要自定义环境变量时从终端启动。

```sh
python3.12 -B ops.py doctor --offline
python3.12 -B ops.py doctor
./Restore.command
```

在线自检使用只读请求核对 GitCode 登录和仓库，检查 Codex CLI 帮助中的结构化输出选项。不会调用模型，不能证明模型额度充足或具备评论权限。快捷脚本默认查找 `python3.12`，优先搜索 Homebrew 常用路径。普通 Python 命令均需设置 PATROL_CONFIG。

## 备份与换机

在旧机器的两轮巡检之间执行，备份路径须在源码目录外且尚不存在。一个项目一次备份。

```sh
export PATROL_CONFIG="$HOME/.config/repo-patrol/project.toml"
python3.12 -B ops.py backup "$HOME/Backups/patrol-01"
```

备份目录内有 SQLite 一致性快照、逐轮 Markdown 日志和含文件 SHA-256 的 manifest.json。包括队列、触发回执、跳过名单、问题证据、分析缓存和断点。**备份中可能有私有代码和讨论，请加密保管，仅从可信来源恢复。** 校验值用于发现损坏，无法证明来源。不要将备份上传到公开仓库。

另行安全保存项目 TOML。若需保留已编辑的 EML、HTML 历史报告、mail.json 或 source.path，请单独归档。安装目录、凭据、CLI、环境变量和调度文件均不在备份内。请在新机器重新登录，并检查本地源码库路径。看板会重建，历史邮件与日报不保证自动补全。

在新机器按初次准备完成配置与登录，目标数据库和逐轮记录必须为空。先停用旧机器调度，避免两边重复处理。

```sh
./Restore.command "$HOME/Backups/patrol-01"
```

原数据库受损时，先停用旧任务并保留完整旧目录，在 TOML 中改用新的空状态与报告根目录。不要把备份直接复制到正在运行的 SQLite 文件上。若通过旧版 install_local.py 从其他目录注册了同名任务，先按 [原调度说明](../README.md#多仓库调度) 停用它。

## 验收与恢复写入

- 命令输出两个“已加载”标签和看板路径。用 `launchctl print "gui/$(id -u)/任务标签"` 分别核对项目、解释器路径和小时任务的 `--read-only`。定时任务在两轮之间显示未运行是正常的。
- 打开输出的 index.html，核对目标仓库。运行 `python3.12 -B skip_pr.py list` 核对跳过名单。双击 `Manage-Skips.command` 可维护名单。
- 需要即时验收时运行 `python3.12 -B patrol.py --read-only`。这会读远端、更新本地队列并可能调用模型。核对 latest.md 的扫描完整性、结束时间和异常项。只读模式不向 GitCode 写入。
- launchd 在本机整点巡检、17 点执行报告任务。周五生成带收件人的 EML 草稿，不发信。使用北京时间请将主机设为对应时区并保持登录和唤醒。
- 确认没有其他写入实例，复核备份时间之后的远端回执、起点和积压任务。确需自动打标签、回复 Issue 或触发机器人时，将 TOML 设为 `write = true`，再执行 `python3.12 -B ops.py deploy --write`。禁止在导入备份的同一次操作中开启写入。

## 异常恢复与回滚

| 现象 | 处理 |
| --- | --- |
| 找不到 CLI 或账号不符 | 检查 PATH、codex 配置和当前 GitCode 登录，重跑 doctor |
| Busy | 巡检、名单维护或报告正在运行。等结束再执行，勿删除锁文件 |
| 备份校验失败、身份不符 | 核对仓库、账号、机器人及备份副本，勿手改清单或跳过校验 |
| 目标有数据库或运行日志 | 原地重建不带备份参数。迁移使用新的空目录 |
| 任务标签冲突 | 核对原配置路径和已加载 plist。先停用旧任务再切换 |
| 分析连续技术失败 | 排除服务、网络或 CLI 问题后执行下方指定 PR 的重试 |
| 缺少测试证据、门禁不通过 | 补充材料或整改代码，技术重试不会解除业务阻塞 |

```sh
python3.12 -B ops.py retry
python3.12 -B ops.py retry 42 53
python3.12 -B ops.py retry 42 53 --apply
```

前两条仅预览。最后一条只将指定的技术失败安排到下一轮，每项额外允许一次尝试，保留版本、回执、批次和整改证据。若有编号无效、在跳过名单中或不是技术失败，整批取消。操作本身不评论、不执行模型。

部署中第二个任务加载失败时，工具会尝试撤销本次调度变化并重载原任务，同时撤销本次新导入的数据库和日志，恢复旧看板。断电、强制终止和 launchd 本身故障可能中断回滚。请用 launchctl print 核对两个标签。需要手动停用时，对每个具体标签执行 `launchctl bootout "gui/$(id -u)/任务标签"`，将对应 plist 移出 ~/Library/LaunchAgents 以免下次登录重启。保留原数据和程序副本，切换回上一个验证过的版本及其匹配的数据库快照，再启动只读验收。

## 分页故障恢复

发现 PAGE_REPEATED、PAGE_OVERLAP、COUNT_MISMATCH 或 COUNT_UNVERIFIED 时，核对同一组提交的文件总数和路径。compare 截断、版本不匹配或文件集合不一致时，请保留人工确认状态。不要靠截断列表或忽略重复路径放行。升级后如旧条目仍处于两次失败暂停状态，先备份并执行 `python3.12 -B ops.py retry 42` 预览，再执行 `python3.12 -B ops.py retry 42 --apply`。差异核对失败的手工重试会同时清除该 PR 当前材料的分页缓存，保留其他项目、已完成分析及回执。

## Compare 文件清单被截断

当文件接口没有总数且分页异常时，先核对同一 base 和 head 的 Compare 清单。若 Compare 明确返回截断，巡检会在项目状态目录的 `proof.git` 和已有源码仓库中查找固定提交。完整仓库必须能唯一确定合并基点，浅仓库还须具备本次 Compare 声明的合并基点对象。巡检按 Git 禁用重命名检测后的路径集合核验，并对重命名同时核对原路径删除、新路径新增。不切换分支，不隐式拉取对象。

出现 `COMPARE_TRUNCATED` 时，请核对项目及提交，将所需 Git 对象同步到本机专用裸仓库，或将已有本机 Git 仓库的绝对路径写入项目状态目录下的 `source.path`。对象可用后，队列会为当前版本尝试一次恢复。也可用维护工具预览并安排重试。清单不符、对象不足或正文不完整时仍不得依据文件数量直接放行。裸仓库包含项目数据，不要提交到通用代码仓库。
