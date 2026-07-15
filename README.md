# 留页 SlideSaver

**留页 SlideSaver** 是一个 Windows 本地自动截图工具，用来保存课程、会议、讲座、培训等场景中的 PPT / 演示画面。

它可以在你选定演示窗口或屏幕区域后，自动识别翻页，等待画面稳定，再保存截图。适合没有公开 PPT、需要自己留存页面内容的线上课程和会议。

![留页 SlideSaver logo](assets/logo/slidesaver-logo-transparent.png)

## 核心功能

- 自动识别 PPT / 演示页翻页并截图
- 支持屏幕固定区域截图
- 支持应用窗口捕获，目标窗口被其他窗口遮挡或移动后仍可继续捕获
- 支持纯 PPT、PPT + 字幕/讲师小窗两种识别模式
- 支持忽略字幕区、讲师小窗、聊天区等干扰区域
- 支持暂停、手动补拍、停止任务
- 支持悬浮控制条和快捷键
- 保存成功时有闪光提示
- 内置截图整理器：多选删除、疑似重复提示、拖动排序、缩略图网格、PDF 导出
- 支持续接已有截图文件夹，自动延续编号
- 完全本地运行，不上传截图内容

## 快速使用

如果只想直接使用，请下载：

[release/留页 SlideSaver.exe](release/%E7%95%99%E9%A1%B5%20SlideSaver.exe)

双击运行即可，不需要安装 Python。

默认快捷键：

- `Ctrl + Alt + F8`：开始 / 暂停
- `Ctrl + Alt + F9`：手动截图
- `Ctrl + Alt + F10`：停止任务

更详细的使用说明见：[docs/使用说明.txt](docs/%E4%BD%BF%E7%94%A8%E8%AF%B4%E6%98%8E.txt)

## 文件结构

```text
.
├─ src/                       源代码
│  ├─ app.py                  主程序与界面
│  ├─ detector.py             翻页检测与相似度逻辑
│  ├─ capture_backend.py      窗口捕获封装
│  ├─ windows_capture.pyd     Windows Graphics Capture 原生模块
│  └─ assets/                 程序内置资源
├─ tests/                     自动化测试
├─ docs/                      使用说明
├─ assets/logo/               Logo、透明 PNG、ICO 与小尺寸预览
└─ release/                   已打包的 Windows 单文件 EXE
```

## 从源码运行

需要 Windows 10/11 x64、Python 3.11+。

```powershell
cd src
python app.py
```

依赖见 [requirements.txt](requirements.txt)。

## 运行测试

```powershell
python -m pytest tests
```

## 打包 EXE

项目使用 PyInstaller 打包为单文件 EXE。示例命令：

```powershell
python -m PyInstaller `
  --noconfirm --clean --onefile --windowed `
  --name "留页 SlideSaver" `
  --icon "src/assets/slidesaver-logo.ico" `
  --add-data "src/assets/slidesaver-logo.ico;assets" `
  --hidden-import windows_capture `
  --distpath release `
  src/app.py
```

## 当前发布文件校验

`release/留页 SlideSaver.exe`

```text
SHA256: A1E018CF067EF14C3E7C1B56E48D8A54F3EA6282FC27698CEE820A80D41F5184
```

## 边界说明

- 屏幕固定区域模式捕获的是屏幕上实际可见内容，被遮挡时会截到遮挡物。
- 应用窗口模式可以捕获被其他窗口遮挡或移动后的目标窗口，但请不要将目标窗口最小化。
- 受 DRM 保护的视频或会议内容可能无法捕获，本工具不会绕过内容保护。
- 请仅保存你有权留存的课程、会议或演示内容。

