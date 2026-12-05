# 加拿大监测数据接入

核验日期为 2026 年 12 月 5 日。全国历史病例、近期病种监测和省级产品各有自己的统计定义。查询时先确定地区、病种、指标和统计期，再选择能回答该问题的来源。

## 全国来源

| 查询用途 | 发布方和项目 | 此次官方下载及核对结果 |
| --- | --- | --- |
| 按病种查询全国年度报告病例 | PHAC CNDSS，`phac_cndss_annual` | 1924–2024 年，74 个疾病分类中 73 个有数值，共 3,732 条疾病年观测。保留明确报告的零和原表空值的区别，各省参与情况随年份及病种变化。[年度提取页面](https://diseases.canada.ca/notifiable/extract-dataset) |
| 按周查询全国实验室呼吸道检测 | PHAC RVDSS，`ca_phac_respiratory_weekly` | 滚动文件已从官方 14 份归档和当前文件入库 5,100 条数值，覆盖 2023-09-02 至 2026-11-28 的 170 周、10 个病毒分类、3 个指标。检测数、检出数与阳性率各有独立序列。流感总数与亚型存在重叠。[官方实验室监测](https://health-infobase.canada.ca/respiratory-virus-surveillance/) |
| 按出疹周查询全国麻疹病例 | PHAC 麻疹与风疹监测周报，新增 `ca_phac_measles_weekly` | 2026 年第 1–46 周共 1,128 例，包括 1,047 例确诊和 81 例可能病例。第 46 周（11-15 至 11-21）为 1 例。该接入只提取麻疹的全国曲线。[官方周报](https://health-infobase.canada.ca/measles-rubella/) |

麻疹的可能病例由各省区自行决定是否上报。出疹日期缺失时，发布方使用最早可得的发病、采样、调查或通报日期。采用曲线中明确标示的加拿大全国列，并以官方报告周末日确定截止期。图表中后续 7 周是展示占位。统计“本周新通报”或查询省内病例时，须另选该报告对应的表与口径。[曲线 CSV](https://health-infobase.canada.ca/src/data/measles-rubella/figure2A-EpiCurvePT.csv) · [报告元数据 CSV](https://health-infobase.canada.ca/src/data/measles-rubella/global_variables.csv)

联邦开放数据目录还提供 CNDSS 的 1924–2016 年静态版本。用完全相同的英文疾病名、年份和双方均有的整数计数对照现行提取，共有 3,118 对可比数据，2,973 对相同，145 对数值不同。2016 年麻疹在两版中均为 13 例。这份快照适合追查版本差异，病例汇总应选择符合目标年份的一个版本。[历史目录](https://open.canada.ca/data/en/dataset/f2a711f9-be80-4b98-a205-8ac9e5e0d126) · [官方历史 CSV](https://health.canada.ca/apps/open-data/cndss/extract-1924-2016-en.csv)

## 省级来源和当前部署

生产库已验收全国年度 CNDSS 的 3,732 条、RVDSS 的 5,100 条和麻疹的 46 条观测。麻疹重复导入仍为 46 周，合计 1,128 例。RVDSS 实际新增 4,800 条，原有记录中 159 条按官方修订更新。三源已分别配置每日生产作业；麻疹保留内部采集策略。通报网站列有加拿大政府通用使用条款，公开再分发配置单独保留。[加拿大政府使用条款](https://www.canada.ca/en/transparency/terms.html)

安省 PHO IDTO 的已存记录覆盖 2026 年 1–9 月，包含 504 条来源序列观测。官网说明页可打开，嵌入报表返回 HTTP 403。如果收到 PHO 同口径导出，现有 `configured_file` 模式可以重放 CSV/XLSX 并保留原件哈希。安省代码为 `CA-ON`，生产数据库的 JSON 地区元数据已标明其父级为 `CA`，此前关系字段为 `country` 和空父级。本次已将关系字段修复为 subdivision、父级 CA，并独立读回核对。[安省接入说明](CA_HIGH_FREQUENCY_SURVEILLANCE_PLAN.md)

对额外官方产品的文件实测包括艾伯塔全省三种呼吸道病毒的监测季累计、魁北克历史每日在院人数、安省分年龄检测阳性率，以及不列病例数的卑诗省呼吸道活动等级。艾伯塔本季截至 11-28 的流感病例为 7,636 例。魁北克最后一期为 09-01，当日在院 160 人。各自归入本省来源，并保留原来的监测季、日或年龄组。覆盖范围限于本次核验的四省。[省级原件、许可与复验命令](CA_PROVINCIAL_SOURCE_TESTS.md)

## 从来源发现到验收

1. **登记定义。** 记录发布机构、地区、病种、分子与分母、时间依据、统计期、发布期和修订方式。全国年度通报、省内月报、出疹周、阳性率和在院人数分别设键。备用文件需能匹配原指标、地区和时段。
2. **保存发布原件。** 从官方说明页追踪实际数据链接，保存 URL、取数时间、字节数与 SHA-256。麻疹网页静态模板含示例数字，实际数值由页面脚本绑定 CSV。采集前后两次获取报告元数据，遇到发布切换则放弃这批混合文件。[官方绑定脚本](https://health-infobase.canada.ca/src/js/measles-rubella/data-loader.js)
3. **按发布者口径校验。** 麻疹周从周日到周六，用元数据的首尾日期校准周号。全国曲线每个已发布周恰有一行；周数值之和必须同时等于曲线总计和确诊加可能病例总数。保留明确的零，缺失、重复、未来占位和不同版本文件均有独立测试。
4. **重放和读回。** 本次全国麻疹实源采集和无网络重放产生字节相同的标准化 CSV。隔离 PostgreSQL 15 读回 46 条全国观测、合计 1,128。第二次写入仍为 46 条、46 个修订快照。将第 1 周从 45 改为 46 的模拟测试只产生一个额外修订，再次重放计数稳定。安省及旧病例表均无新增行。
5. **上线后按来源监测。** 每个来源分别记录“官网发布到哪期”“采集到哪期”“入库到哪期”和“公开数据到哪期”。按最新期、观测条数和修订记录检查覆盖；由任务状态单独推断完整性会漏掉 RVDSS 这样的更新缺口。

## 复验命令

在仓库根目录运行。每次输出包含原件清单、标准化 CSV 和 `collection_receipt.json`，命令本身不写生产库。

```bash
venv/bin/python scripts/collect_frequency_expansion_sources.py --source ca-annual --countries CA
venv/bin/python scripts/collect_frequency_expansion_sources.py --source ca --countries CA
venv/bin/python scripts/collect_frequency_expansion_sources.py --source ca-measles --countries CA
```

无网络时将清单路径换成任一次本地完整采集的 `artifacts_manifest.json`。下面的回执和命令使用同一批原件。

```bash
venv/bin/python scripts/collect_frequency_expansion_sources.py --source ca-measles --countries CA \
  --replay-manifest data/raw/frequency-expansion/20261205T073122245954Z-ca-measles/ca/ca_phac_measles_weekly/artifacts_manifest.json
```

[年度采集回执](../../data/current/frequency-expansion/20261205T072819Z-ca-annual/collection_receipt.json) · [呼吸道采集回执](../../data/current/frequency-expansion/20261205T072156Z-ca/collection_receipt.json) · [麻疹采集回执](../../data/current/frequency-expansion/20261205T073122245954Z-ca-measles/collection_receipt.json) · [麻疹离线重放回执](../../data/current/frequency-expansion/20261205T073204405345Z-ca-measles/collection_receipt.json)


## 生产调度和历史覆盖

加拿大三项全国作业分别在多伦多时间每天 15:50（年度 CNDSS）、16:15（呼吸道）、16:35（麻疹）检查官方更新及修订。安省现有 IDTO 作业保留多伦多时间 09:35。调度配置和原有配置快照均已保存。[生产验收、任务与读回收据](../operations/CA_PRODUCTION_INGESTION_20261205.md)

RVDSS 的已登记序列已加入日常爬虫加载的本体。每次抓取会保存官方归档目录、报告、脚本和绑定的 CSV，以原发布日期排除归档中的未来周，再按发布时间选择同一观测的较新版本。旧 2018–2023 HTML 周报使用不同列和缺值符号，本次完整 CSV 接入覆盖从 2023 年开始。省级扩展按本次确认的范围留作后续接入。
