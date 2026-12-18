# 老chat · QQ group assistant

老chat 通过 QQ 机器人网关接收群消息。每个群有自己的上下文、成员映射和表情索引。公开版采用通用指令，群资料和个人指令单独加密保存。

**[资料库快照 · 2026-12-16](vault/)** 于香港时间 15:47:46 创建。快照内的程序也停留在该日期，最新公开代码请使用 [bot 目录](bot/)。

## 消息如何流转

1. [bridge.py](bot/bridge.py) 解析事件、去重，区分直接点名、转述和普通发言。正在准备的回复可以撤销，也可以在发送前依据新消息调整。
2. [peer_turns.py](bot/peer_turns.py) 为被点名的机器人留出回复时间。[离线示例](examples/) 展示称呼识别与两个机器人同时在场时的处理方式。
3. [history.py](bot/history.py) 用 SQLite 按群保留最近 10,000 条消息。直接回复通常读取最近 200 条，自动插话读取最近 80 条，并可使用更早的摘录。[semantic_recall.py](bot/semantic_recall.py) 支持本地语义召回。
4. 附件处理支持引用图、表情、语音转写、文件内容提取和生成。开启外部模型时，当前请求所需的群聊片段、群资料或附件可能发送给相应服务。部署前应取得参与者授权，先在隔离环境验证。

## 聊天服务与看图

在本机管理页切换聊天服务。程序先验证所选服务，成功后保存选择。切换对所有群生效。

- **ChatGPT** 默认处理聊天。可为已配对的群开启 [Neon](bot/neon_gate.py)，在生成回复前判断是否参与讨论。判断超时或不可用时，主模型自行判断。Neon 也可[生成图片笔记](bot/neon_vision.py)，失败时不会自动再向另一服务请求图片笔记。
- **[DeepSeek Flash](bot/deepseek_chat.py)** 在一次请求中决定是否插话并生成答复，图片笔记也由它处理。此模式跳过 Neon，失败时不会自动切回 ChatGPT。启用前请确认允许将相关消息、历史片段和附件发送给所选服务。即使最终没有发言，模型请求也可能计费。

## Windows 环境

参考运行环境为 Windows x64 和 Python 3.12。需要可用的 QQ 机器人、相应模型的账号权限和网络连接。检查 [模型配置](bot/bridge.py) 中的 CHAT_MODEL 是否适用于你的账号。图像生成和原生听音使用单独配置的 API 密钥，可能产生费用。

在 PowerShell 中从仓库根目录运行。新部署请使用独立的 Windows 用户，避免与已有实例共用数据目录。

~~~powershell
$runtime = "$env:LOCALAPPDATA\QQGroupChatBot\runtime"
py -3.12 -m venv $runtime
$python = "$runtime\Scripts\python.exe"
& $python -m pip install -r requirements.txt
& $python bot/start.py
~~~

打开 http://127.0.0.1:18471/ 完成绑定。账号凭证使用 Windows DPAPI 保护。不要提交本机数据目录。语音和媒体处理还需要 FFmpeg 及相应的 Windows 语音组件。可选的本地音频分类和语义检索模型分别通过以下脚本安装。

~~~powershell
& $python bot/install_audio.py
& $python bot/install_recall.py
~~~

### 可选服务配置

**Neon** 默认关闭。安装并登录 Antigravity CLI，确保能从 PATH 找到 agy.exe。在 %LOCALAPPDATA% 下的 QQGeminiBot/peer-rooms.json 配对两端的群 ID，并在 QQGroupChatBot/group-members.json 对应群对象的顶层设置 "neon_enabled": true，然后重启。仅设置群名不会启用。开启后，Neon 会按需收到上下文、匹配的词义及图片帧。

**DeepSeek** 使用当前 Windows 用户的 DPAPI 密钥文件。已有密钥可直接在管理页验证。首次配置可执行以下 PowerShell 命令，输入内容不会显示在命令行。

~~~powershell
$dir = Join-Path $env:LOCALAPPDATA 'Codex-DeepSeek-Flash-Local'
New-Item -ItemType Directory -Force -Path $dir | Out-Null
$keyFile = Join-Path $dir 'token.dpapi'
if (Test-Path -LiteralPath $keyFile) { throw '密钥文件已存在' }
Read-Host 'DeepSeek API key' -AsSecureString | ConvertFrom-SecureString |
    Set-Content -LiteralPath $keyFile -Encoding utf8
~~~

## 离线检查

~~~powershell
python -m unittest discover -s examples
$env:PYTHONPATH = (Resolve-Path bot).Path
& $python -m unittest discover -s tests
~~~

示例使用虚构对话，测试采用临时数据库和模拟相似度。实际网关、授权和第三方模型需要单独联调。
