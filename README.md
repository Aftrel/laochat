# 老chat · QQ group assistant

老chat 通过 QQ 机器人网关接收群消息。每个群有自己的上下文、成员映射和表情索引。公开版采用通用指令，原始指令和个人数据只存在于 [加密快照](vault/) 中。

## 消息如何流转

1. [bridge.py](bot/bridge.py) 解析事件、去重，区分直接点名、转述和普通发言。正在准备的回复可以撤销，也可以在发送前依据新消息调整。
2. [peer_turns.py](bot/peer_turns.py) 为被点名的机器人留出回复时间。[离线示例](examples/) 展示称呼识别与两个机器人同时在场时的处理方式。
3. [history.py](bot/history.py) 用 SQLite 按群保留最近 10,000 条消息。直接回复通常读取最近 200 条，自动插话读取最近 80 条，并可使用更早的摘录。[semantic_recall.py](bot/semantic_recall.py) 支持本地语义召回。
4. 附件处理支持引用图、表情、语音转写、文件内容提取和生成。开启外部模型时，当前请求所需的群聊片段、群资料或附件可能发送给相应服务。部署前应取得参与者授权，先在隔离环境验证。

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

## 离线检查

~~~powershell
python -m unittest discover -s examples
$env:PYTHONPATH = (Resolve-Path bot).Path
& $python -m unittest discover -s tests
~~~

示例使用虚构对话，测试采用临时数据库和模拟相似度。实际网关、授权和第三方模型需要单独联调。
