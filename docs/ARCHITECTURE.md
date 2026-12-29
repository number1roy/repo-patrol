# 开发与数据结构

## 执行链路

1. settings.py 从 PATROL_CONFIG 加载单个项目。进程启动时固定配置，按小写 owner/repo 隔离数据库、报告与锁。测试时不设置配置，使用离线样例。
2. install_local.py 生成两个 macOS LaunchAgent。ops.py 负责自检、备份、恢复和技术重试。部署仅替换同标签且配置路径匹配的任务，安装失败按相反顺序撤销。
3. hourly.py 提供 GitCode 分页、账号校验和写入接口。patrol.py 先读取已保存的扫描位置和名单，检查远端版本、触发回执及机器人报告，再按配额分批复核。
4. evidence.py 核对差异，review_context.py 读取提交固定的补充片段。review_engine.py 校验模型契约并合并证据。review_parser.py 解析报告，decision.py 保守判定，retry_policy.py 处理技术失败。
5. digest.py 汇总历史与当前状态，report_views.py 渲染看板、日报，health.py 区分系统告警、预算与业务积压。周报为未发送的 MIME 草稿。

## SQLite 结构

每个项目的 work.sqlite3 使用以下表。具体建表入口见 hourly.connect、patrol.init 与 evidence.collect。

| 表 | 主键或列 | 用途 |
| --- | --- | --- |
| work | (kind, num)，created，data | Issue 与 PR 分开。data 为 JSON，PR 含当前 sha、状态、原因及按提交保存的 versions |
| patrol_meta | k，v | 扫描位置、excluded_pulls、名单历史、批次进度、告警状态及日报台账 |
| changes | t，num，sha，status，reason | 状态变化历史 |
| analysis_cache | k，v | 以输入及版本区分的批次结果、续检索引及源码上下文 |
| pending_pages | (num, sig, page)，body | 按需创建的文件分页缓存 |

PR 的 versions 保留 attempts 触发回执、coverage 进度、materials 证据、fixes 整改及 failures 技术失败次数。重试只改变当前失败版本的尝试额度和排队状态。不要直接删回执、清空队列或用已完成批次数推断质量通过。跳过名单按项目生效，使用 skip_pr.py 维护。

并发维护按 lock、digest.lock 顺序获取文件锁。备份使用 SQLite backup API，并记录符合时间戳格式的逐轮日志。备份格式 1 绑定仓库、登录账号与机器人。恢复拒绝覆盖已有数据库，校验后通过目标目录内的临时文件导入。锁只协调遵守相同协议的本机进程。

## 本地验证

```sh
unset PATROL_CONFIG
python3.12 -B -W error::ResourceWarning -m unittest discover
python3.12 -B -m unittest test_ops
```

Actions 在 Linux 和 macOS 上运行离线测试。恢复测试使用临时项目、模拟 API 和 launchctl，覆盖备份往返、校验失败清理、任务冲突、回滚及名单隔离。真实账号、Codex 额度与 macOS 登录会话需按[恢复手册](RECOVERY.md)验收。

## v2.7 的核验与统计

- 文件分页优先核对声明文件总数。未提供总数时，正常短页仍按分页协议结束。超过每页请求数量或整页重复时，额外请求 `compare/{base}...{head}`，仅接受未截断、文件路径集合及数量一致的对比。部分重叠、路径无效和总数冲突一律停止。即使文件清单通过，仍需逐文件检查补丁以及回读 PR 版本。
- 复核结果在 versions 下持久化 evidence_items、incomplete_reasons 和 evidence_stats。条目含原始报告、本机复核或历史整改来源及提交，适用时带批次与自动补读状态。可选材料不能抵消必要缺口。报告解析仅放过明确的无缺口表达和受限的可选材料表达，混合风险仍按阻塞处理。
- 看板按新版本完成次数统计原始报告缺口、本地新增缺口、必要证据无缺口及报告放行但本地不通过的次数。新增阻塞项按每次复核内规范化文本差集计数，不推测语义相同。补读成功率以重试中拿到上下文的文件次数除以重试的文件次数。补读不等于问题已解决。旧结论复用不会回填来源或增加分母。
- 单项技术失败含故障阶段、原因、时间和次数，分页异常附页码与缓存状态。看板和告警状态保留当前版本尚未恢复的故障。整体巡检成功不清除此类告警。恢复成功或材料变化后重新判断。
- 审批跟踪和起点前跟踪均为只读。历史记录独立存放在 patrol_meta 的历史跟踪键中，动态滚动 1 至 90 天，默认 14 天。跟踪状态不等同于代码质量或合入建议。
- 当正常回读结束且整轮至少剩余 540 秒时，已完成至少一个批次的待续检 PR 可以再获一次机会。每轮最多三个，每项最多追加 240 秒分析时间，按上次追加时间轮转，预留收尾时间。追加不会发起评论或重复累计同轮延后次数。已发出的网络请求仍可能跨越预算边界。
