# lanchat

> [!CAUTION]
> Codes by AI  
> 代码可能没有经过完全人工审查，慎重使用

## 主要功能

1. 局域网聊天
    - 在同一局域网内畅聊，有私聊功能！
    - 右上角 Toast 提示与通知中心，左侧列表完整展示局域网用户

2. 结束极域
    - 使用 ``taskkill /F /IM xxx`` 结束极域进程

3. CS1.6支持
    - 首次启动自动从 7z 直链或蓝奏云分享（可配置，支持多分卷）下载并解压 CS1.6
    - 在后台下载，下载期间不影响使用

更多功能敬请期待！

## 使用方式

### 使用编译成果

- 下载最新版发布【[GitHub跳转](https://github.com/yjl214/lanchat/releases/latest)】【[Gitee跳转](https://gitee.com/baiyangw214/lanchat/releases/latest)】中的 `lanchat.zip`，解压后运行其中的 `lanchat.exe` 即可
    - 会自动在后台下载 CS1.6 且不影响使用
    - 开始运行时需要设置昵称
- `lanchat.zip` 中已附带 `7zr.exe`，解压后需与 `lanchat.exe` 保持在同一目录；`config.toml` 首次启动时自动生成

#### 配置文件

所有用户可配置项都在程序同目录的 `config.toml`（TOML 格式）中，用文本编辑器修改后重启程序生效。文件缺失时会自动生成默认配置；格式错误时，程序会弹窗提示并退出。

- `[network]`：局域网发现端口、心跳间隔、离线判定时间
- `[ui]`：界面字体、历史消息上限
- `[cs]`：内置 CS1.6 的 7z 直链、蓝奏云分享链接/提取码、分卷匹配正则、可选额外 Cookie（一般无需填写，蓝奏云挑战会自动求解）、下载文件名、解压目录与启动程序名
- `[processes]`：点击「关闭极域」时要结束的进程名
- `[paths]`：数据目录（聊天记录等）

> [!IMPORTANT]
> CS1.6 压缩包的 7z 直链在 `config.toml` 的 `[cs]` 段 `archive_url` 中配置；留空时调用默认内置 CS1.6 分享链接，可改为自己的分享，支持多分卷。  
> 分卷会按解析顺序重编号为 `<archive_name>.001/.002/...` 后下载，并由 7-Zip 连续解压（多分卷解压需要安装 7-Zip）。  
> 下载时优先使用多线程分段下载（服务器不支持 Range 时自动回退单线程）。  
> 下载状态与进度（含分卷数）显示在左侧工具箱；下载完成、失败、新消息等通知会以右上角 Toast 弹出，并保留在右上角「通知中心」中（可逐条清除或全部清除）。  
> 取消下载或出错时会自动删除下载残留。

#### 项目结构

- `lanchat.py`：主界面（昵称设置、聊天窗口、工具箱与下载状态展示）
- `lanchat_network.py`：P2P 网络通信与聊天记录异步读写
- `lanchat_downloader.py`：后台多分卷解析、下载与自动解压
- `lanzou_extract.py`：蓝奏云分享（含多分卷）直链解析

### 自行编译

#### 编译前

1. 确保已部署python环境
    - 3.11 及以上，读取 `config.toml` 依赖其内置的 `tomllib`
    - 若没有，[下载Python](https://www.python.org/downloads/)
2. 确保已安装依赖
    - 使用 ``pip install -r requirements.txt`` 安装依赖

#### 编译步骤

1. 使用 ``git clone`` 克隆此仓库
2. 在仓库目录下使用 ``pyinstaller lanchat.spec`` 可自动编译，成果在 ``.\dist``目录下

---

## 贡献者名单

[![Contributors](https://contrib.rocks/image?repo=yjl214/lanchat)](https://github.com/yjl214/lanchat/graphs/contributors)
