# 饰品积木式出图 Skill（jewelry-image-workflow）

可独立安装的跨 Agent 中文技能包：将饰品**产品保真底座**与**人物、穿搭、光影风格积木**解耦，覆盖白底板提取、五段提示词拼装、逐张验收留痕、对照板与店铺流拼图，以及空库引导建库。

公开包只含**通用流程骨架 + 三份完整通用 SOP + 空库模板 + 脚本**；不携带真实产品图、SKU、底座卡、风格卡或任何私有提示词。所有业务数据（白底板、成图、卡片、验收记录、变更留痕）均保存在用户指定的本地工作区，按 SKU 与批次分目录存放，不写回安装包。

## 效果演示

同一件饰品先提取 3:4 纯白底板锁死结构、珠数与真实毫米比例，再只替换人物（P）、穿搭（O）、光影（L）三块积木，稳定产出调性统一的上身图与静物图：

https://github.com/user-attachments/assets/ec054802-bfa6-451d-adee-0c0d6f3f20f4

## 目录结构

```text
jewelry-image-workflow/
├── SKILL.md
├── README.md
├── LICENSE
├── requirements.txt
├── .gitignore
├── .github/
│   └── workflows/
│       └── test.yml                 # 自动运行脚本单测与 CLI 冒烟检查
├── references/
│   ├── 01-干净白底板提取SOP.md      # 原料分流、脚本命令、GPT 提取流程、4 项白底质检
│   ├── 02-积木式出图底座SOP.md      # 五段接口、6 条铁律、5 步流程、8 类追改映射、4 项红线
│   ├── 03-上新品类与新风格操作手册.md  # 扩品类/扩风格各 4 步、5 条扩展红线、留痕表结构
│   └── intake-and-registry.md       # 断点、入库门禁与写入清单、落盘规范、同步口径、空库建库
├── templates/                       # 空库模板，首次使用复制到工作区，已有本地版本优先
│   ├── 白底提取.md
│   ├── 单点追改.md
│   ├── 上新.md
│   ├── 产品档案.md
│   ├── 品类底座-README.md
│   ├── 风格积木库.md
│   └── 变更留痕.md
├── scripts/
│   ├── extract_white_bg.py          # 白底板标准化：auto/alpha/white/black/vision
│   ├── build_review_grid.py         # manifest 驱动的对照板与圆角双列店铺流预览
│   └── macos_cutout.swift           # macOS 原生抠图辅助（仅 --mode vision 使用）
└── tests/
    └── test_review_grid.py
```

## 安装与环境

**当前目录就是安装包根目录**，`SKILL.md` 直接位于根目录，不要再套一层同名子目录。

1. **安装 Skill**：将本仓库克隆或复制到你的 Agent 可发现的 skills 目录，并保留完整目录结构。例如：
   ```bash
   git clone https://github.com/brownieexiaoo/jewelry-image-workflow.git ~/.codex/skills/jewelry-image-workflow
   ```
   （如使用其他 Agent，替换为对应项目的 `.agents/skills/jewelry-image-workflow` 等目录；宿主如需刷新或重启，按其技能加载方式操作。）
2. **安装 Python 依赖**（Python 3.10+）：
   ```bash
   cd ~/.codex/skills/jewelry-image-workflow
   python3 -m pip install -r requirements.txt
   ```
3. **可选 macOS 依赖与跨平台说明**：仅 `--mode vision` 依赖 macOS 14+ 与 Xcode Command Line Tools（`scripts/macos_cutout.swift`）；其余模式与拼板脚本跨平台可用。非 macOS 环境下，若拼板脚本提示缺少中文字体，可通过 `--font <字体文件路径>` 指定支持中文的 TTF/TTC/OTF 字体；运行 `extract_white_bg.py` 请按原图条件选择模式：透明底用 `alpha`，近白底用 `white`，纯黑绒布上的亮色饰品用 `black`，其他杂背景在非 macOS 环境先经 GPT 提取再用 `white`（默认 `--mode auto` 在原图非透明且四边非近白时会回落到仅 macOS 可用的 `vision`）。生图/图像编辑由宿主环境或外部工具提供，本仓库不包含任何 API 凭据。

工作区必须是**安装包与源码仓库之外的绝对路径**，由你在首次使用时指定。安装目录只读，不接收业务产物。

## 开始使用

向 Agent 说明：“使用 jewelry-image-workflow；工作区为【安装包和源码仓库之外的绝对路径】；从零引导我完成首套产品验证。”

Agent 会先按 `references/intake-and-registry.md` 第六节初始化空工作区（复制缺失模板、建目录、建 `待验收.md`），再按三份 SOP 分步收原图、真实毫米尺寸与目标图位：

1. `references/01-干净白底板提取SOP.md`：判断 A/B/C 类原料，本地脚本或 LLM 提取出 3:4 纯白底板，过 4 项白底质检。
2. `references/02-积木式出图底座SOP.md`：选品类底座 → 拼 P/O/L 风格积木 → 按图位生图 → 逐张过 4 项验收红线。
3. `references/03-上新品类与新风格操作手册.md`：需要扩品类或扩风格时按 4 步流程新增卡片，不改 01/02 正文。

没有可用生图工具时采用半自动：Agent 交付完整五段提示词与保存路径，你回传成图后由它验收。

已有素材可说：“接入我授权路径中的历史库，先盘点和映射，再将证据不足的卡片标为待实测。”中断后说：“读取工作区根目录 `.skill_handoff.md`，继续上次任务。”

## 工作区与记录

固定布局、空库初始化、首套基线验证见 `references/intake-and-registry.md` 第六节。要点：

- 每款产品一个目录 `产品/<SKU>_<品名>/`，含 `产品档案.md`、`原料图/`、`白底提取/<批次>/`、`已验收白底板/`、`出图记录/<批次>/`。
- 成图按批次落盘，同图位版本递增（`_v001`、`_v002`……），重做保留上一版，不覆盖历史。
- 批次 `验收记录.md` 是可重建的事实源；根目录 `待验收.md` 是跨 SKU 的待审汇总视图。
- 白底提取、单点追改与上新提示词从 `<工作区>/素材库/操作模板/` 读取；首次使用时 Agent 从安装包 `templates/` 复制缺失文件，已有本地话术优先。

## 脚本与测试

- `scripts/extract_white_bg.py`：固定 `--ratio 3:4 --padding 0.12`，模式 `auto|alpha|white|black|vision`；`--contact-sheet` 出对比图，`--no-remove-annotations` 只做应急对照、不入库；`--mode vision` 仅 macOS。每次给新输出目录，脚本拒绝已存在目录，避免覆盖历史结果。
- `scripts/build_review_grid.py`：由 manifest 定义列（支持 `accent` 强调色）、行（支持副标题）、`fit_mode`（默认 `cover` 满幅裁切，可选 `contain`）与 `feed_groups`，输出 `review_grid.png`，需要时另出圆角双列 `feed_preview.png`；缺图可显式写 `null` 或设 `allow_missing: true` 生成浅灰占位卡。拼板帮助比较，不替代逐张原图验收。
- `scripts/macos_cutout.swift`：`--mode vision` 的 macOS 原生抠图辅助，不是跨平台替代。

本地运行脚本测试：

```bash
python3 -B -m unittest discover -s tests -v
```

GitHub Actions（`.github/workflows/test.yml`）会在推送到 `main` 分支或向 `main` 发起 Pull Request 时，在 Python 3.10 与 3.12 环境自动执行上述测试及脚本 CLI 冒烟检查。

## 边界

- 本仓库不附带任何已验证卡片、真实尺寸、风格定版结论或小红书数据结论。
- 编号只增不复用，作废卡片原位标停用；`待实测` 不等于已验证。
- 生图质量由逐张四红线判定，不以脚本执行成功、缩略图或“看着不错”代替。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
