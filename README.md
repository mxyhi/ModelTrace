# ModelTrace

ModelTrace 是一个本地运行的主动模型归因工具。它通过三条独立的长整数生成挑战提取多视角输出指纹，在统一候选库中自动判断模型家族和具体版本，并对未收录的库外模型自动拒绝归因。

## 运行

### Python 后端版

```powershell
python -m pip install -r requirements.txt
python start.py
```

页面地址为 `http://127.0.0.1:7860/`。

### 纯静态浏览器本地版（GitHub Pages）

`static/index.html` 是不依赖后端的手动测试版本，特征提取、归因计算和指纹库读取都在浏览器本地完成：

```powershell
python -m http.server 8080 -d static
```

## 使用

- **手动测试**：复制三条挑战，分别发送给同一个待测模型，再粘贴每次完整输出。
- **API 自动测试**：填写 Base URL、API Key、模型名及并发数（默认 `3`）。程序会自动尝试 OpenAI Chat Completions 与 Anthropic Messages 格式，以三份有效回答为目标并发完成归因。
- **指纹库管理**：可以新建指纹库，或通过 API 为现有指纹库添加模型指纹。
- **API 监测**（侧栏第三项）：保存多组接口配置（名称、Base URL、API Key、一个或多个模型、温度、流式开关、定时间隔）。模型可以手动填写（回车、逗号或换行分隔），也可以点「获取模型」从接口的 `/v1/models` 读取后勾选。列表卡片按模型显示定时状态、最近结果与最近成功结果；进入配置详情页可测试全部模型或单独测试某个模型，用开关开启或停止定时（每轮逐个测试全部模型），并分页查看该配置的测试记录与完整归因结果。页面地址随视图变化（如 `#/api/<配置 ID>`），刷新或前进后退会停留在当前页面。编辑配置时密钥留空会保留原值。
  - **流式输出**：默认开启，可逐段查看当前挑战的回答；接口不支持流式时可在配置中关闭。仅正常结束的完整回答参与归因，断流、截断或拒绝不会作为有效样本。
  - **定时测试**：开启后立即运行首轮，每轮结束后等待配置的间隔（1–1440 分钟），不重叠执行；关闭页面后本地服务仍继续测试。关闭定时开关后不再发起后续挑战，等待当前上游请求结束。
  - **立即测试 / 单独测试**：同样在本地服务后台运行，刷新或关闭页面不会中断，重新打开配置详情页可继续查看进度；进度面板中的「停止测试」按停止定时的方式结束。
  - **测试记录**：立即测试与定时测试都记录在所属配置下，保留不含密钥的配置快照；删除配置会同时删除它的测试记录。

「API 自动测试」的 API Key 只用于当前页面发起请求，不写入磁盘。「API 监测」的配置、API Key 和测试记录通过 Python 标准库 `sqlite3` 保存到 `data/local/testing.sqlite3`（可用环境变量 `MODELTRACE_TESTING_DB` 指向其他文件），沿用系统默认文件权限。API Key 以明文保存在本机数据库中，接口不回传密钥；`data/local/` 已排除版本控制。服务重启后配置与记录仍保留，未完成的记录会标为中断，定时任务需手动重新开启。

一个本地服务同时运行一项定时任务，使用开启时的配置快照；编辑配置后需停止并重新开启任务才生效。定时调度适用于 `python start.py` 的单进程本地运行方式，不支持多个 WSGI worker 共享任务。
自动采集会在对应的 `*_reference.jsonl` 中保存实际 user prompt、base prompt、system prompt 和 user prefix；拟合后的 `*_bank.json` 与 `unified_bank.json` 只保存统计指纹和校准参数。

## 指纹库覆盖范围（2 大家族 · 22 个模型）

```text
gpt-5.4
gpt-5.5
gpt-5.6-sol
gpt-5.6-terra
gpt-5.6-luna
gpt-6-astra
gpt-6-sol
gpt-6-luna
gpt-6.1-sol
gpt-6.1-terra
gpt-6.2-astra
gpt-6.2-sol
claude-haiku-4-5-20251001
claude-haiku-5-5
claude-sonnet-4-6
claude-sonnet-5
claude-sonnet-5-5
claude-opus-4-6
claude-opus-4-7
claude-opus-4-8
claude-opus-5
claude-opus-5-5
```

GPT 采集自官方订阅 Codex，Claude 采集自 [OAIPro](https://api.oaipro.com/)。

## 项目结构

```text
app.py                  Web 接口
v6_portable.py          双精度多视角特征提取与开集归因推理引擎
v6_builder.py           指纹库训练、校准与紧凑量化构建器
fingerprint.py          指纹归因入口与挑战生成
bank_builder.py         单库构建入口
challenge_suite.py      自动建库挑战套件
enrollment.py           API 调用与指纹采集
rebuild_unified_bank.py 重建统一全局库
data/                   参考数据与指纹库
static/                 纯静态页面与浏览器本地推理核心 (fingerprint-core.js)
templates/              页面模板
```

## 声明

测试结果仅供参考，并非判断模型的决定性证据。

若待测模型不在指纹库中或置信度不足，系统将拒绝归因。`gpt-6.1-sol` 与 `gpt-6-astra` 的输出分布非常接近，两者之间的分辨结果可能不准确（在高推理强度下尤为明显），请谨慎参考。Claude Code 的系统提示词会影响模型偏好，测试结果存在较大偏差，建议不要在 Claude Code 中测试。

## 致谢

感谢 [hanlinwenyuan/hlwy-ai-checker](https://github.com/hanlinwenyuan/hlwy-ai-checker)。该项目较早将语言模型的随机数字生成偏差用于第三方 API 渠道一致性检查，为 ModelTrace 提供了重要参考。

[LINUX DO](https://linux.do/)
