# 加拿大生产接入与调度验收

本次按已确认范围接入三个全国来源，并修复现有安省地区信息。日期为北京时间 2026 年 12 月 5 日，收据中的原始时间使用 UTC。表内覆盖范围来自生产库独立读回及保存的原件。

## 生产数据覆盖

| 地区与来源 | 已入库的完整来源范围 | 验收结果 |
| --- | --- | --- |
| 加拿大 PHAC CNDSS 年度通报 | 1924–2024 年，共 3,732 条有数值的疾病年观测，包含 654 个明确的零 | 任务 `c3cf698a-ba0a-4fbf-89df-9e4bde28d92a` 后，3,732 条逐项核对，数值差异、未匹配、无效和歧义均为 0 |
| 加拿大 PHAC RVDSS 呼吸道实验室周报 | 2023-09-02 至 2026-11-28，共 170 周、10 个病毒分类、3 种指标，5,100 条数值 | 读取当前全国 CSV 及官方目录内的全部 14 个归档快照，按较新版本保留相同周的修订。全量任务 `1571af3b-c1cc-4681-b58c-0c5a74cbd349` 和复验任务 `469a3bdc-1d31-4028-8933-c1dad57efd1d` 完成，5,100 条逐值差异为 0 |
| 加拿大 PHAC 麻疹出疹周监测 | 2026 年第 1–46 周，统计期 01-04 至 11-21，共 46 条全国周观测、1,128 例 | 任务 `09f0a24b-5975-4e64-a29c-f2b536b039c3` 与重复任务 `dacadfb9-6daa-4baa-a316-2bdf14f65c1e` 完成。全国曲线合计等于 1,047 确诊加 81 可能病例。未来 7 个占位周未入库 |

CNDSS 的“全国”采用发布方给出的全国汇总，其报告覆盖依病种和年份变化。年度观测日期用当年 1 月 1 日表示该统计年。原表空值保持未知。RVDSS 的检出数、检测数及阳性率各有自己的序列。麻疹按皮疹起病周统计，可能病例由省区自行决定是否上报；出疹日期缺失时，发布方使用其明确列出的最早可得日期。三源分别保留原来的时间依据、分类和分母。[CNDSS 读回](../../backups/ca-existing-production-20261205/phac_cndss_annual-verified.json) · [RVDSS 读回](../../backups/ca-existing-production-20261205/ca_phac_respiratory_weekly-verified.json) · [麻疹入库和重复验证](../../backups/ca-measles-production-20261205/receipt-20261205T125242Z.json)

## 重放与数据完整性

RVDSS 重复导入后仍为 5,100 条观测，修订快照总数在两次验证间均为 5,259，新增修订为 0。麻疹重复导入后仍为 46 条观测、46 条修订，病例合计仍为 1,128。上述验证使用新的数据库读事务逐项比对原件。现有安省的 486 条兼容病例记录受到保护，三个全国来源的本次更新均采用来源序列路径。[RVDSS 幂等验证](../../backups/ca-existing-production-20261205/respiratory-idempotence-receipt.json) · [麻疹独立读回](../../backups/ca-measles-production-20261205/independent-readback.json)

RVDSS 初次刷新曾把 390 条观测登记到临时待审核序列。随后已按正式源序列重放并撤回对应临时观测，读回时待审核序列观测数为 0，修订审计仍保留。最终的 5,100 条正式来源观测已重新逐值核对。[临时序列纠正回执](../../backups/ca-existing-production-20261205/respiratory-holding-withdrawal-receipt.json)

## 生产调度

四个作业均使用 `America/Toronto` 时区，每天检查原件并导入公开可取的修订。每个来源独立安排时刻，保留自动重试及原始文件。

| 作业 | 来源 | 每日多伦多时间 | 状态 |
| --- | --- | --- | --- |
| `ca-cndss-daily` | `phac_cndss_annual` | 15:50 | 已启用 |
| `ca-phac-respiratory-daily` | `ca_phac_respiratory_weekly` | 16:15 | 已启用 |
| `ca-phac-measles-daily` | `ca_phac_measles_weekly` | 16:35 | 已启用 |
| `ca-on-pho-daily` | `pho_idto_monthly` | 09:35 | 已启用，官方报表访问仍受阻 |

调度配置脚本为 `scripts/configure_ca_automation.py`。本次作业表变更保存了修改前快照，并在提交后按作业 ID 重新安排。全国默认来源仍为 RVDSS；年度来源和麻疹来源保留明确、独立的任务参数。[作业启用回执](../../backups/ca-production-20261205/jobs-receipt-20261205T132352090244Z.json) · [全国来源策略读回](../../backups/ca-production-20261205/country-policies-after-20261205T132328156945Z.json)

## 安省现有接入

`CA-ON` 的标准建档入口已将关系字段从 `location_type=country,parent_code=NULL` 修正为 `location_type=subdivision,parent_code=CA`，并独立读回验证。数据库 JSON 元数据中的父级、地区类型及 ISO 代码与关系字段一致。[地区层级修复回执](../../backups/ca-existing-production-20261205/ontario-hierarchy-receipt.json)

PHO IDTO 官方说明页可访问，嵌入报表仍返回 HTTP 403。已存覆盖为 2026 年 1–9 月，包含 504 条来源观测和 486 条兼容病例记录。每日作业继续按官方入口检查，并将访问失败写入任务回执。取得 PHO 同口径 CSV/XLSX 时，可用现有显式 `configured_file` 模式补录。[安省接入和文件重放说明](../data-sources/CA_HIGH_FREQUENCY_SURVEILLANCE_PLAN.md)

## 采集、来源许可与后续范围

CNDSS 采用已登记的 Open Government Licence – Canada。RVDSS 沿用已有的经授权公开发布策略。新增麻疹来源的生产采集已启用，数据库每条观测及来源策略均保留 `public_release_enabled=false`，其公开导出仍受独立发布策略控制。[已应用的来源策略](../../backups/ca-production-20261205/country-policies-after-20261205T132328156945Z.json)

艾伯塔、魁北克及安省历史阳性率扩展的实现、测试和配置差异已完整保存在 `backups/ca-provincial-deferred-20261205/`，本次生产调度范围为上述三个全国来源与现有 PHO IDTO。[省级扩展保留差异](../../backups/ca-provincial-deferred-20261205/tracked-changes.patch)

## 进程切换和实际调度验收

北京时间 21:46:03，新的通用采集进程、调度器和 API 已完成健康检查。重启前在途抓取及文献发布均自然结束。[进程切换回执](../../backups/ca-production-runtime-20261205/receipt-20261205T132338Z.json)

独立调度器实际派发麻疹任务 `5ef29a8e-542d-4339-bc7b-571aa3d82740`，新采集进程于 21:53:39 完成采集、整理和入库，46 行、病例合计 1,128。任务记录 `scheduled_trigger=true`，`manual_trigger=false`。本次验收任务排队时临时提高了单任务优先级，后续日常作业配置保持普通优先级。下一次执行自动回到多伦多时间 16:35。21:55:29 再次检查三个运行服务心跳和健康状态均正常。[实际调度验收](../../backups/ca-production-runtime-20261205/scheduler-acceptance-20261205T134644Z.json) · [最终服务健康](../../backups/ca-production-runtime-20261205/final-service-health.json)

后端相关回归 194 项通过，加拿大来源说明相关回归 11 项通过。v0.21.5 的中英法更新日志、版本一致性和国际化检查均通过。

## 国家页与 v0.21.5 发布

国家页使用已审核的公开来源。最终公开 CNDSS 为 68 条序列、3,610 个年度观测，RVDSS 为 15 条序列、2,550 个周度观测，覆盖 170 周至 2026-11-28。生产库仍完整保留 CNDSS 3,732 条、RVDSS 5,100 条及麻疹 46 条，公开麻疹周序列保持内部策略。安省公开数据仍覆盖 2026 年 1–9 月。

发布前发现既有失败导出改写了本地发布缓存。按当前已公开 manifest 的声明哈希核验 1,741 个本地不可变对象，并核对受原完成回执保护的 326 个国家输入和 239 个疾病文件。随后恢复 9 个本地公开逻辑副本、重建 2 个衍生缓存，保留原始投影版本及发布标识。原完成校验器和下载基线校验均通过。此项恢复没有写入远端指针或数据库事实。[缓存恢复及逐项证明](../../backups/ca-publication-baseline-recovery-20261205/receipt.json)

第一次加拿大页面计划缺少三项运行环境变量，被配置一致性校验拦住。已按标准接口取消尚未开始的旧任务，加载与运行服务一致的环境后重新生成计划。取消操作触发应用默认的 SMTP 流程，向既有配置的 1 位项目管理员发出了取消告警。后续新计划保留订阅通知抑制选项。[环境诊断与副作用记录](../../backups/ca-production-20261205/publication-retry/environment-diagnosis.json)

北京时间 22:52:07，标准定向发布任务 `616accae-f3fd-528a-bacd-2d8cfff2df49` 完成，仅选择 `CA` 和 `CA-ON`。六份公开 JSON 的字节与 SHA-256 均已从公网读回核对。该次发布中，国家文件的实际变更只涉及加拿大，其余国家文件保持已发布内容。六个指定发布标记已确认，CA/CA-ON 待发布标记为 0。[最终生产读回](../../backups/ca-production-20261205/publication-retry/final-production-readback.json) · [公开 JSON 验证](../../backups/ca-production-20261205/publication-retry/public-verification.json)

下载仓库提交为 `449ea68e3baa`，公开下载清单及三份加拿大 CSV 均通过 HTTP 和 SHA-256 验证。[下载文件验证](../../backups/ca-production-20261205/publication-retry/public-download-verification.json)

为让定向任务接入发布队列，曾短暂暂停监测自动发布续链。自动控制已于北京时间 22:43:37 恢复，四项每日采集作业始终启用。[自动发布恢复读回](../../backups/ca-production-20261205/publication-turn-restored-confirmed.json)

`v0.21.5` 的代码提交及本地标签为 `f30795ff`。公开中英法更新记录均已通过真实浏览器验证。[加拿大国家页](https://www.globalinfectiousdisease.com/zh/countries/ca/) · [公开更新记录](https://www.globalinfectiousdisease.com/zh/changelog/)

页面源版本日期由数据覆盖期和报告期确定，不作为墙钟发布时间。当前源版本日期显示 2026-12-01，呼吸道各实验室系列的统计末期为 2026-11-28。来源说明提供中文介绍，来源链接保留发布方原文名称。

真实浏览器验证了中英法更新记录以及加拿大、安省页面，RSV 的三项实验室指标各有 170 期，末期分别为阳性率 0.8%、检出数 276、检测数 34,302。浏览器控制台错误为 0。[浏览器验收回执](../../backups/ca-production-20261205/browser-acceptance.json)
