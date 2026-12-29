# 序窗

macOS 本地 AdsPower 窗口工作台。每次任务使用当前代理配置创建一个具名环境，并在窗口启动时打开配置的网址。网页与命令行使用同一条任务队列。

## 启动

1. 打开 AdsPower Global，登录有本地 API 权限的账号。
2. 双击仓库中的 `启动工作台.command`，打开 [本机工作台](http://127.0.0.1:18765/)。
3. 在「启动配置 → 编辑」中设置代理、协议、启动网址和 AdsPower 环境分组。客户端开启鉴权时，在这里填写 API Key。
4. 点击「创建并启动窗口」。在「窗口记录 → 详情」查看环境编号、环境 ID、代理地址、启动页和任务结果。

本机使用 Python 3、SQLite 和 macOS 登录钥匙串。启动脚本把运行所需文件复制到用户的 Application Support 目录，首次安装 Excel 解析组件时需要联网。服务通过当前登录会话的 launchd 运行，关闭网页后继续运行，重新登录 Mac 后可再次双击启动脚本。更新项目代码后运行 `./启动工作台.command --restart`。停止服务可执行 `launchctl remove local.ssn.desk`。

## 文档导入

在工作台点击「上传运单」或「上传资料」，也可以把 Excel 文件拖到对应卡片。支持每份不超过 32 MB 的 `.xls` 或 `.xlsx` 工作簿。每张非空的可见工作表以第一个非空行为表头，同一工作簿可含多张相同类型的工作表。识别依据是表头，列可以调换位置或增加。旧版 Excel 读取已保存的单元格值，.xlsx 中的公式需先粘贴为值。

HISSN 文件也支持截图所示的无表头八列模板。首行符合姓名、街道、城市、州、邮编、SSN、出生日期的位置和格式时，该行作为数据导入。此时使用模板的中文列名，`header_row` 记为 0，预览显示「使用模板表头」。

| 上传入口 | 业务数据表 | 数据 |
| --- | --- | --- |
| FedEx 运单 | `fedex_shipments` | 状态、包裹、收货地址、运输方式、出货时间、品名、申报价值和重量等 16 列 |
| HISSN 资料 | `hissn_records` | 名、姓、街道、城市、州、邮编、SSN、出生日期 8 列 |

`document_imports` 保存文件名、类型、导入时间、文件内容摘要及总行数。`document_sheets` 记录所属批次、工作表名、表头所在行和数据行数。`document_columns` 逐列保存原始表头、字段名和列序号。业务行通过 `sheet_id` 关联表头，通过 `source_row` 定位原行。额外列的值保存在该行的 `extra_json` 中。

同类型文件按内容摘要去重。文件改名后再次上传会复用已有批次。内容有改动的文件会整份追加为新批次，即使文件名相同也会保留旧批次。新旧文件中重叠的行分别保存在各自批次。每份工作簿作为一个事务提交，任何工作表校验失败都可修正后重试。「文档导入 → 导入记录 → 查看数据」支持切换工作表、翻页和横向查看各列。邮编、电话和 SSN 以文本保存，Excel 中明确的日期按 ISO 格式保存，两位年份的日期文本保留原写法。数据库保存完整 SSN，预览接口只返回掩码。

在侧栏的「文档数据」中，[FedEx 运单](http://127.0.0.1:18765/#data/fedex)与 [HISSN 资料](http://127.0.0.1:18765/#data/hissn)各有独立页签。每个页签汇总该类型的所有批次，最近导入的文件优先，同一文件内按工作表和原行号展示。翻页跨越工作表时分别显示来源和相应表头。默认每页 20 条，可调整每页条数或输入页码跳转。当前浏览器标签页会分别记住两类数据的页码和每页条数。

HISSN 数据和导入预览末尾增加「申请电话号码」「申请状态」「EIN」「企业名称」「EIN 确认信」，FedEx 数据和导入预览末尾增加「申请状态」。对应字段为 `hissn_records.application_phone`、`application_status`、`ein`、`business_name`、`confirmation_file` 和 `fedex_shipments.application_status`。服务升级时会为已有数据补齐字段，结果值为「成功」「失败」，待处理的结果为空。

## EIN 申请

1. 打开「文档数据 → FedEx 运单」，勾选一条或多条运单，可跨页选择，每批最多 100 条。
2. 点击「执行所选申请」，核对申请设置，再点击「开始执行」。每条运单会分配页面顺序中的第一条未使用 HISSN 资料。HISSN 数量不足或电话无效时，本批请求会返回提示。
3. 工作台按当前代理、协议、分组及 IRS 启动网址创建环境，并在 AdsPower 中依次执行法律结构、身份、地址、经营详情、核对提交及 EIN 分配流程。运单行显示关联姓名、窗口编号、当前步骤和异常信息。
4. 成功后，两类记录的申请状态同步更新。HISSN 同时保存关联电话、官网分配的 EIN、全大写企业名称及确认信链接。点击「EIN 确认信」列的「打开确认信」可查看 PDF。

经营选项按用户指定的视频设置为个人独资、开办新业务、零售、仅通过互联网销售，重型车辆、博彩、Form 720、酒烟枪支、W-2 雇员五项均选 No。开业年月默认 2026 年 12 月，可在申请设置修改。企业名称使用 HISSN 的名加空格加姓，统一转为大写，并填入经营名称。

County 优先使用申请设置中的实际县名，留空时下载并缓存公开的全国邮编与县区关系资料，在邮编对应唯一县区时填写。多县邮编或未收录邮编会显示待补充，申请设置可为重新选择的记录指定县名。县区资料来自 [美国人口普查局的 ZCTA 与 County 关系表](https://www.census.gov/programs-surveys/geography/technical-documentation/records-layout/2020-zcta-record-layout.html)。

用户已确认资料持有人委托及电话使用授权。申请人角色默认受委托第三方，设置中提供代理人姓名、地址、电话及申请人签署授权的确认入口。缺失资料会显示在对应运单行，补充设置后重新勾选可继续原关联。第三方授权要求见 [IRS Form SS-4 说明](https://www.irs.gov/instructions/iss4)。

确认信保存到 `~/Library/Application Support/SSN Desk/confirmations/<申请编号>/`，数据库记录相对路径。PDF 下载失败时，EIN 和成功状态先保留，该运单行可点击「补下载确认信」。打开链接通过本地服务读取对应申请的 PDF。

`ein_applications` 保存 HISSN 原行、FedEx 原行、关联电话、窗口任务、配置快照和申请进度。`ein_batches` 保存批次请求，重复提交相同请求会返回原申请。已关联记录以及同一 SSN 的重复导入行会被跳过，失败重试复用原资料和环境。`documents.record_application_result` 在同一个事务中写入两份数据的结果，成功须记录官网返回的 EIN。提交后断线或服务中断时显示待核对，保留原关联和窗口供核实官网结果。

## 代理与创建规则

代理支持 `主机:端口:用户名:密码` 和 `用户名:密码@主机:端口` 两种格式，例如 `proxy.example:8080:account:example-password`。输入框支持密码中带冒号。用户名按配置原样使用，不要求会话字段，也不递增会话号。

本机当前使用已实测的 VertexIP 美国动态代理 `auto.vertexip.cn:10063`，协议为 HTTP。所有新窗口复用同一入口、端口和凭据，出口 IP 由服务商在新连接时分配，无需调用刷新链接。本次[实测记录](reports/vertexip-20261229-200203/RESULTS.md)中，新连接与并发连接均得到了不同 IP；以后仍可能分配到重复 IP。同一窗口可能复用网络连接，刷新网页不保证换 IP。

每个请求在 SQLite 写事务内创建一条任务，窗口名随机生成并保持唯一。同一代理允许对应多个窗口；同一请求标识重复提交仍只创建一条任务。升级会自动移除旧数据库对代理地址的唯一约束，保留已有任务、窗口编号、凭据引用和历史会话字段。旧序列表保留，但不再读取或递增。

每个任务记录提交时的代理、协议和启动页。初次创建使用执行时配置的 AdsPower 分组。可在客户端中复制有写入权限的分组 ID，默认分组可用时填 `0`。启动页留空时使用客户端默认页。配置了网址时，服务会检查当前窗口的标签页，必要时在同一环境补开该网址。「已启动」记录窗口及标签页的启动结果。网站内容的加载还取决于代理和站点响应。

新环境明确使用 macOS 桌面 Chrome 指纹，屏幕分辨率为 1440 × 900，内核按 UA 匹配。创建接口通过 `random_ua.ua_system_version` 限定为 `Mac OS X`。既有环境重试复用原环境，桌面显示问题可按该环境实际 UA 配置修正。参数说明见 [AdsPower 指纹配置文档](https://localapi-doc-en.adspower.com/docs/Awy6Dg)。

## 脚本入口

服务运行后，可在仓库目录执行以下命令提交一个窗口任务。

```sh
python3 server.py start
```

支持 `--request-id <UUID>`。同一 UUID 重复提交只分配一个任务。已有窗口启动失败时，在该条记录的详情里重试会复用原环境。若创建请求中断且结果未知，使用「核对同名环境」匹配已有记录。

## 数据与凭据

| 位置 | 内容 |
| --- | --- |
| `~/Library/Application Support/SSN Desk/workspace.sqlite3` | 配置、任务记录、环境编号、导入的业务行及原始表头 |
| `windows.id` | 本地任务主键，可供后续采集记录关联 |
| `windows.profile_id`、`windows.profile_no` | AdsPower 环境 ID 和界面中的窗口编号 |
| `windows.host`、`port`、`username`、`protocol` | 任务提交时的代理主机、端口、原始用户名与协议 |
| `windows.session` | 旧任务的历史会话；新任务为空 |
| `windows.secret` | 该任务对应的钥匙串条目账号标识 |
| macOS 登录钥匙串服务 `local.ssn.desk` | 代理密码使用 `proxy-…` 条目，本地 API Key 使用 `adspower-…` 条目 |

页面显示脱敏代理地址。执行创建时，服务按该行保存的钥匙串标识读取对应密码。将 SQLite 数据库迁移到另一台 Mac 时，需要同时迁移对应的钥匙串条目才能继续使用历史任务凭据。

本次 VertexIP 代理的已授权密码可从登录钥匙串服务 `local.ssn.desk` 的条目 `proxy-vertexip-test-4be8fca8f48e37fd` 读取，用于该代理在本项目中的配置、连通性验证和 AdsPower 窗口创建。运行配置与任务中的实际凭据引用以数据库保存值为准，文档与源码不保存密码。

## 开发与验证

前端位于 `web/`。`server.py` 提供 HTTP 与命令行入口，`workspace.py` 管理数据和事务，`adspower.py` 负责创建、匹配与启动，`keychain.py` 调用 macOS Security.framework。`ein.py` 通过该环境的本机调试端口操作 IRS 表单、核对结果及下载确认信，`web/ein.js` 管理勾选、执行设置及行内进度。通过任务主键关联来源，通过环境 ID 定位相应的 AdsPower 窗口。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m unittest discover -s tests -v
.venv/bin/python server.py serve --port 18766 --data-dir /tmp/ssn-desk-dev
```

测试使用临时数据库与模拟的 AdsPower 和钥匙串接口。实际环境接口以 AdsPower 的[创建文档](https://localapi-doc-zh.adspower.net/docs/xin-jian-liu-lan-qi-V2)和[启动文档](https://localapi-doc-en.adspower.com/docs/Open-Browser-V2)为准。
