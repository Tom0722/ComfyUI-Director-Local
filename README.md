# 云导台 MiniMax H3 本地整合包

本仓库管理 Windows 便携包的云导台前后端、启动脚本、ComfyUI 代码、自定义节点和内置的 MiniMax H3 工作流。项目版本见 `VERSION.txt`，改动见 `CHANGELOG.md`。

## 目录和运行依赖

| 路径 | 用途 |
| --- | --- |
| `cloud_director/` | 云导台前后端代码 |
| `ComfyUI/` | 随包 ComfyUI、节点和内置工作流 |
| `ComfyUI/models/` | 本地模型，从原便携包沿用原有子目录 |
| `python_embeded/` | 本地嵌入式 Python、PyTorch 和其他依赖 |
| `tools/ffmpeg/` | 本地 FFmpeg 和 FFprobe |

Git 跟踪内置工作流 `MiniMax_H3_终极篇-导演台整合版.json`。自己的工作流请另存为其他文件。导演包、生成结果、日志和用户数据库保存在本地。

## 更新已有整合包

先关闭云导台。在已经关联本仓库的整合包根目录运行以下命令，更新完成后双击 `启动云导台.bat`。

```powershell
git pull --ff-only
```

以后每次拉取只更新 Git 跟踪的项目文件，继续从原路径加载本地模型、Python 和 FFmpeg。

如果手头是从完整 ZIP 解压的旧目录，可以在 GitHub 点 **Code → Download ZIP**。解压后把外层目录**里面的文件和子目录**复制到旧整合包根目录，选择合并目录并覆盖同名项目文件。直接覆盖适用于现有文件的增改，后续版本如有删除或改名，以 Git 拉取为准。

## 新成员首次运行

1. 克隆本仓库。

   ```powershell
   git clone https://github.com/Tom0722/ComfyUI-Director-Local.git
   cd ComfyUI-Director-Local
   ```

2. 从兼容的完整 Windows 便携包复制 `ComfyUI/models/`、`python_embeded/` 和 `tools/ffmpeg/` 到克隆目录下的对应位置。首次拆分以 `1.0.1` 的运行环境为基准。
3. 双击 `启动云导台.bat`，在打开的云导台中导入导演包并配置参数。

## 协作和发布

从 `main` 创建功能分支，提交修改并通过 Pull Request 合并。合作者有仓库写权限时可直接推送功能分支，也可以从自己的 Fork 提交 Pull Request。后续更新若需要新增模型或升级依赖，请在对应版本的更新记录里注明。

随包组件沿用各自目录中的许可文件，包括 ComfyUI、ComfyUI MiniMax H3 Director、KJNodes 和 VideoHelperSuite。
