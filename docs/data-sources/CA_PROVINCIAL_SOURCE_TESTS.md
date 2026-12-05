# 加拿大省级监测来源实测

2026-12-05 使用公开报表入口、目录元数据和发布者原件进行只读验证。每条数据保留省份、指标、统计期和发布版本。全省数据用 `CA-ON`、`CA-AB` 或 `CA-QC`。以下数值是当日源文件中的样例。

## 安大略省

Public Health Ontario（PHO）的 Infectious Disease Trends in Ontario（IDTO）官方说明页返回 HTTP 200。页面提供的嵌入报表返回 HTTP 403，页面没有提供可直接下载的 CSV/XLSX 链接。在 Ontario Data Catalogue 按完整产品名检索得到零个数据集。PHO 的 Open Data 清单和公开目录中，此次未找到相同“当前报告年 × 疾病 × 月份 × Ontario 全省初步病例数”的官方文件。原 IDTO 作业仍需要可访问的官方报表或由 PHO 导出的同口径文件。[PHO 入口](https://www.publichealthontario.ca/en/data-and-analysis/infectious-disease/reportable-disease-trends-annually) · [嵌入报表](https://ws-rpt1.publichealthontario.ca/Home/EmbedReport/14b5691a-c95d-46b2-84f1-9119080e083b) · [目录检索](https://data.ontario.ca/api/3/action/package_search?q=%22infectious%20disease%20trends%22) · [PHO 开放数据](https://www.publichealthontario.ca/en/Data-and-Analysis/Using-Data/Open-Data)

Ontario Ministry of Health 的历史检测阳性率 CSV 可以直接下载。共 8,080 行，键为 `DATE, age_category`，键重复数为 0。5 个年龄组均覆盖 2020-05-01 至 2024-10-02。字段 `percent_positive_7d_avg` 保存 7 日平均阳性比例，所有行均有数值。例如 2024-10-02 全省 65 岁及以上组为 0.1924，即 19.24%。目录注明 2024-11-14 起停止更新并转向 PHO 呼吸道工具。适用 Open Government Licence – Ontario，需注明发布者。该表可用于省级历史检测趋势，度量和覆盖期均与 IDTO 不同。下载文件 SHA-256 为 `cf06c9971a090a5ade13479330362e2dcb850ea02b7a4ea509e9005b787d94ec`。[目录元数据](https://data.ontario.ca/api/3/action/package_show?id=ontario-covid-19-testing-percent-positive-by-age-group) · [原始 CSV](https://data.ontario.ca/dataset/ab5f4a2b-7219-4dc7-9e4d-aa4036c5bf36/resource/05214a0d-d8d9-4ea4-8d2a-f6e3833ba471/download/percent_positive_by_agegrp.csv) · [许可证](https://www.ontario.ca/page/open-government-licence-ontario)

## 艾伯塔省

Government of Alberta 的 Respiratory Virus Dashboard 在 Historical Data 页面直接提供 3 张 HTML 表，分别记录全省实验室确诊流感、RSV 和 COVID-19。各表按监测季列出病例、住院、ICU 入院和死亡，流感表另列 A 型、B 型病例。此次取得 2022–2023 至 2026–2027 共 5 季、15 个唯一的“病原体、监测季”组合。报告数据截至 2026-11-28，页面于 12-03 更新。发布者通常于周二发布初步数据，周四补充。当前季继续修订，应将快照日期另存。不得把季累计的刷新差值当作当周发病数。[官方历史表](https://www.alberta.ca/stats/dashboard/respiratory-virus-dashboard.htm?data=historical-data) · [数据说明](https://www.alberta.ca/stats/dashboard/respiratory-virus-dashboard.htm?data=data-notes)

| 2026–2027 季截至 11 月 28 日 | 确诊病例 | 住院 | ICU 入院 | 死亡 |
| --- | ---: | ---: | ---: | ---: |
| 流感 | 7,636 | 1,787 | 137 | 77 |
| RSV | 162 | 45 | 3 | 1 |
| COVID-19 | 2,154 | 401 | 22 | 24 |

同季流感 A 型 7,597 例，B 型 39 例，与总数核对一致。RSV 的 2022–2023、2023–2024 两季，住院、ICU 入院和死亡共 6 个单元格明示 `No Data`，应保留缺失。表中的 `Hospitalizations`、`ICU admissions` 与 `Deaths` 分别保存。此次原始 HTML 的 SHA-256 为 `b622988b1f005844cc7c5312c4641d516d068b7395ffd8fc5bee8d31fa7c1a29`。页面未声明专属开放许可证，Alberta.ca 的默认版权条款允许按条件非商业复制和分发，商业复制或分发需书面许可。[省政府版权说明](https://www.alberta.ca/disclaimer)

## 魁北克省

Données Québec 的卫生部数据集提供分地区的 COVID-19 每日在院人数和变量说明，目录将发布者列为 Ministère de la Santé, de la Prévention et des Aînés。范围是主要提供急性护理的医院，包含阳性住院者及在急诊被诊断并转入住院者。字段 `ACT_Total_RSS99` 在数据字典中标注为 Ensemble du Québec，即全省。地区字段为 RSS01 至 RSS18，全省统计直接取 RSS99。每日在院人数是存量。[目录与许可证](https://www.donneesquebec.ca/recherche/api/3/action/package_show?id=covid-19-portrait-quotidien-des-hospitalisations) · [变量说明](https://www.donneesquebec.ca/recherche/dataset/99517f1f-9e4d-4853-98da-47f7cafb4d77/resource/2227d1b2-8449-4a3d-9c3b-682226dfe687/download/listevariables_notesmetho_hospit_20231205.pdf)

原件有 2,374 个唯一日期，从 2020-03-03 至 2026-09-01。RSS99 有 9 个空白，保留为空。2026-09-01 全省为 160 人。发布者注明 2026-09-03 停更，此数据集适合历史补录。该版 CSV 的 SHA-256 为 `c73b4f5974c8399f16617202ec198db180ddf323e8715fd3b00d2a3c032762af`。目录授予 CC BY 4.0，复用时保留归属和变更说明。[原始 CSV](https://www.donneesquebec.ca/recherche/dataset/99517f1f-9e4d-4853-98da-47f7cafb4d77/resource/2d8bd4f8-4715-4f33-8cb4-eefcec60a4c9/download/covid19_qc_histohospit_20260903.csv) · [许可说明](https://www.donneesquebec.ca/licence/#cc-by)

## 不列颠哥伦比亚省

BCCDC 的 Respiratory Virus Data 目录公开列出 2026 年第 47 周的 PDF。原文明确标注统计期 11-22 至 11-28，发布日期 12-03。两页文本给出流感中等、COVID-19 中等、RSV 低等分类，未给出可作为该周全省病例数的数值。可用于覆盖期和活动等级校验。此次 PDF 的 SHA-256 为 `c09188cb3e47cfdf8ee01c3c5cf50f04b36f96b53ebc25ce79ed78118ac06406`。此次未核实适用于该报告的开放再发布许可。[官方目录](https://www.bccdc.ca/health-professionals/data-reports/respiratory-virus-data) · [第 47 周原报](https://www.bccdc.ca/Health-Info-Site/Documents/Respiratory_data/respiratory_surveillance_2026-12-03.pdf)

## 复验指令

在仓库根目录运行以下命令。脚本读取省政府原件并打印版本哈希、报告期和全省记录。艾伯塔表随发布修订，每季行数和数值可能改变；魁北克使用已经停更的固定版本。

```bash
venv/bin/python - <<'PY'
import csv
import hashlib
import io
import re
from datetime import date, datetime

import requests
from bs4 import BeautifulSoup


def read_file(url):
    response = requests.get(url, timeout=30)
    response.raise_for_status()
    print(response.url, hashlib.sha256(response.content).hexdigest())
    return response.content


alberta = "https://www.alberta.ca/stats/dashboard/respiratory-virus-dashboard.htm?data=historical-data"
page = BeautifulSoup(read_file(alberta), "html.parser")
as_of = re.search(r"up-to-date as of ([A-Za-z]+ \d{1,2}, \d{4})", page.get_text(" ", strip=True))
print("CA-AB data through", datetime.strptime(as_of[1], "%B %d, %Y").date())
found = set()
for table in page.find_all("table"):
    label = table.find_previous("strong").get_text(" ", strip=True)
    match = re.fullmatch(r"Summary of laboratory-confirmed (seasonal influenza|RSV|COVID-19) cases in Alberta, .*", label)
    if not match:
        continue
    pathogen = match[1]
    assert pathogen not in found
    found.add(pathogen)
    rows = [[cell.get_text(" ", strip=True) for cell in tr.select("th,td")] for tr in table.select("tr")]
    columns = rows[0]
    assert columns[0:2] == ["Season", "Cases (n)"]
    assert columns[-3:] == ["Hospitalizations (n)", "ICU admissions (n)", "Deaths (n)"]
    assert len({row[0] for row in rows[1:]}) == len(rows) - 1
    for row in rows[1:]:
        assert len(row) == len(columns) and re.fullmatch(r"\d{4}-\d{4}", row[0])
        assert all(v == "No Data" or re.fullmatch(r"\d{1,3}(,\d{3})*|\d+", v) for v in row[1:])
    season = max(rows[1:], key=lambda row: row[0])
    print("CA-AB", pathogen, dict(zip(columns, season)))
assert found == {"seasonal influenza", "RSV", "COVID-19"}

quebec = ("https://www.donneesquebec.ca/recherche/dataset/99517f1f-9e4d-4853-98da-47f7cafb4d77"
          "/resource/2d8bd4f8-4715-4f33-8cb4-eefcec60a4c9/download/covid19_qc_histohospit_20260903.csv")
reader = csv.DictReader(io.StringIO(read_file(quebec).decode("utf-8-sig")))
assert reader.fieldnames == ["Date"] + [f"ACT_Total_RSS{i:02}" for i in (*range(1, 19), 99)]
daily = {}
for row in reader:
    day = date.fromisoformat(row["Date"])
    assert day not in daily
    value = row["ACT_Total_RSS99"]
    assert value == "" or value.isdecimal()
    daily[day] = int(value) if value else None
assert (len(daily), min(daily), max(daily)) == (2374, date(2020, 3, 3), date(2026, 9, 1))
assert sum(value is None for value in daily.values()) == 9
print("CA-QC active hospitalizations", max(daily), daily[max(daily)])
PY
```
