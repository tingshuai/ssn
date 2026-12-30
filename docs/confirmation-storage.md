# 确认信服务器接口

执行端已实现下载校验、上传队列、回执校验及文件读取。服务器尚未指定，本项目未部署远程服务。接入时在工作区设置中填写接口根地址，例如 `https://server.example/api/confirmations`。远程连接要求 HTTPS，本机隔离测试可用回环 HTTP。

访问令牌使用 `Authorization: Bearer <token>`，保存在执行机器的 macOS 登录钥匙串，服务标识 `local.ssn.desk`，条目以 `confirmation-storage-` 开头。数据库只保存条目引用。上传和读取不跟随重定向。请求头和文件内容不写入应用日志。

## 上传

```http
PUT /api/confirmations/<application-request-id>-<sha256>
Content-Type: application/pdf
Idempotency-Key: <application-request-id>-<sha256>
X-Application-ID: <application-request-id>
X-Content-SHA256: <sha256>
Authorization: Bearer <token>
```

请求体为原始 PDF，最大 16 MB。请求 ID 使用已保存的申请 UUID，与 SSN、姓名或电话无关。对象标识由该 UUID 与文件 SHA-256 组成，上传响应丢失后仍使用相同标识。服务器必须对相同对象标识去重，相同内容重复上传返回同一个文件 ID，内容不符时拒绝覆盖。

服务器完成持久保存后返回 HTTP 200 或 201 及以下 JSON。`size` 为整数，`durable` 必须为布尔值 true。文件 ID 为 1 至 128 个英文字母、数字、下划线或连字符。

```json
{
  "file_id": "example-server-file-id",
  "sha256": "<64 位十六进制文件摘要>",
  "size": 12345,
  "durable": true
}
```

摘要或大小不符、未确认持久保存、回执格式异常及网络错误均记录为上传失败，不写入服务器文件 ID。自动重试等待时间从 60 秒开始递增，最长 3600 秒。也可手动点击「重试上传确认信」。已签发的 EIN 与申请成功状态保持不变。

服务端须在完整接收、校验摘要、持久保存文件及其检索记录后返回成功。服务端应验证访问令牌、限制文件大小，并按照实际部署环境配置文件访问和备份。

## 读取

```http
GET /api/confirmations/<file_id>
Authorization: Bearer <token>
```

返回 HTTP 200 和原始 PDF，建议 `Content-Type: application/pdf`。执行端核对 PDF 内姓名、EIN、文件摘要和大小后返回给浏览器。服务器异常或文件校验不符时报告错误。

HISSN 的「EIN 确认信」保存 `server:<file_id>`。页面链接保持使用 `/api/applications/<id>/confirmation`，由本机服务代为鉴权读取，访问令牌不暴露给页面链接。服务器未配置或尚未完成上传时，页面明确显示本地文件及待上传状态。

## 执行端接口

| 接口 | 用途 |
| --- | --- |
| `GET /api/confirmation-storage` | 读取接口地址及令牌是否已保存，返回值不含令牌 |
| `POST /api/confirmation-storage` | 保存 `endpoint`、可选 `token` 和 `clear_token`，激活等待配置及失败的上传 |
| `POST /api/applications/<id>/upload` | 原申请上传任务幂等重试，不新建申请或浏览器环境 |
| `POST /api/applications/<id>/download` | 文件不可用时在原环境补下载，保留已确认 EIN |
| `GET /api/applications/<id>/confirmation` | 优先读取已保存的服务器文件，否则读取已校验本地文件 |

修改配置会影响尚未开始或等待重试的上传。已上传及正在上传的文件保留当时的服务器地址及钥匙串引用，避免将旧文件链接指向另一台服务器。服务端接口和存储需要在服务器选定后按上述约定接入并进行实际持久化验证。

下载事件使用 [Chrome DevTools Browser 协议](https://chromedevtools.github.io/devtools-protocol/tot/Browser/)，PDF 文本解析使用 [pypdf](https://pypdf.readthedocs.io/en/stable/user/extract-text.html)。无法从 PDF 文本确认归属时报告问题，供人工核对。
