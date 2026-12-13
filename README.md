# lanchat

> Codes by Deepseek

## 主要功能

1. 局域网聊天
    - 在同一局域网内畅聊，有私聊功能！

2. 结束极域
    - 使用 ``taskkill /F /IM xxx`` 结束极域进程

3. CS1.6支持
    - 首次启动自动从 7z 直链下载并解压 CS1.6，下载过程中可取消 [^1]

更多功能敬请期待！

## 使用方式

### 使用编译成果

- 下载 release 中的 `lanchat.zip`，解压后运行其中的 `lanchat.exe` 即可
    1. 初次运行需要下载并解压CS，时间取决于网速
    2. 开始运行时需要设置昵称
- `lanchat.zip` 中已附带 `config.toml`，解压后需与 `lanchat.exe` 保持在同一目录

#### 配置文件

所有用户可配置项都在程序同目录的 `config.toml`（TOML 格式）中，用文本编辑器修改后重启程序生效。文件缺失或格式错误时，程序会弹窗提示并退出。

- `[network]`：局域网发现端口、心跳间隔、离线判定时间
- `[ui]`：界面字体、历史消息上限、左下提示最大行数
- `[cs]`：内置 CS1.6 的 7z 直链、下载文件名、解压目录与启动程序名
- `[processes]`：点击「关闭极域」时要结束的进程名
- `[paths]`：数据目录（聊天记录等）

> [!IMPORTANT]
> CS1.6 压缩包的 7z 直链在 `config.toml` 的 `[cs]` 段 `archive_url` 中配置，也可以用环境变量 `LANCHAT_CS_URL` 覆盖。取消下载或出错时会自动删除下载残留。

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
