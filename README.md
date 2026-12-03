# myconvert · 音乐格式转换

一款面向 Windows 的本地音乐格式转换工具：批量把无损 / 有损音频转成 FLAC、MP3 或 AAC(m4a)，自动识别 CUE 分轨、保留元数据与专辑封面，内置 FFmpeg，双击即用。

> 全程本地处理，不上传云端，无广告、无会员。

<p align="center">
  <img src="assets/readme/cover.png" alt="myconvert 音乐格式转换 · 封面" width="420">
</p>

## 界面预览

| 浅色模式 | 深色模式 |
| --- | --- |
| <img src="assets/readme/ui-light.png" alt="myconvert 浅色模式界面"> | <img src="assets/readme/ui-dark.png" alt="myconvert 深色模式界面"> |

## 功能亮点

| 格式与码率自选 | CUE 整轨自动分轨 | 批量转换与深色模式 |
| --- | --- | --- |
| <img src="assets/readme/feature-format.png" alt="FLAC 无损、MP3 128-320kbps、AAC m4a 任选"> | <img src="assets/readme/feature-cue.png" alt="整轨 + CUE 自动切分并命名"> | <img src="assets/readme/feature-batch.png" alt="批量队列、打包下载、深色模式"> |

## 功能特性

- **常用格式全覆盖**：WAV、DSF/DFF、FLAC、OGG/OPUS、WMA、MP3、M4A/AAC、APE、WV、AIFF 等之间互转
- **输出 FLAC / MP3 / AAC(m4a)**：无损输出，或 MP3/AAC 自定义码率（128–320 kbps）
- **CUE 自动识别分轨**：整轨镜像 + CUE 一起拖入，按曲目自动切分并命名
- **保留元数据与封面**：曲名、歌手、专辑、年份、流派、专辑封面
- **内置 FFmpeg**：安装包自带，无需命令行、无需另装
- **浅色 / 深色双主题**：窗口右上角一键切换
- **纯本地服务**：仅监听 `127.0.0.1`，关窗即停止

## 支持格式

| 类型 | 格式 |
| --- | --- |
| 输入 | WAV、DSF、DFF、FLAC、OGG、OPUS、WMA、MP3、M4A、AAC、APE、WV、MID、AIFF |
| 输出 | FLAC（无损）、MP3、AAC / m4a |

## 下载安装

前往 [Releases](https://github.com/Mightyhei/myconvert/releases/latest) 下载 `myconvert-setup-1.1.0.exe`，双击按提示安装即可。

- 系统要求：Windows 10 / 11（64 位）
- 依赖：WebView2 运行时（Windows 10/11 一般已自带）

## 本地开发运行

```bat
pip install pywebview
```

1. 下载 FFmpeg，将 `ffmpeg.exe` 放到 `ffmpeg\bin\ffmpeg.exe`（安装包已内置）
2. 双击 `启动myconvert.bat`，或执行：

```bat
python app.py
```

程序会在本地启动服务（`http://127.0.0.1:8765`）并打开原生窗口。也可以单独运行 `python server.py`，直接用浏览器访问。

停止服务：双击 `停止myconvert.bat`。

## 打包发布

```bat
pyinstaller py打包命令.spec
```

产物在 `dist\myconvert\`，需保证同目录有 `index.html` 与 `ffmpeg\bin\`。使用 Inno Setup 6.7+ 编译 `创建安装包命令.iss` 生成安装程序（输出到 `dist\`）。

## 目录结构

```
app.py              原生窗口入口（pywebview）
server.py           本地 HTTP 服务与转码核心（纯标准库 + FFmpeg）
index.html          应用界面
assets/readme/      README 展示用图片
py打包命令.spec     PyInstaller 配置
创建安装包命令.iss  Inno Setup 安装脚本
启动myconvert.bat   开发模式启动
停止myconvert.bat   停止本地服务
version_info.txt    exe 版本信息
```

## 说明

- 运行时产生的 `data/`、`uploads/`、日志与 `pid/port` 文件不会入库
- `ffmpeg/`、`dist/`、`build/`、`site/` 等大体积或非源码目录已通过 `.gitignore` 忽略

## 联系

反馈邮箱：zhigang_alex@qq.com
