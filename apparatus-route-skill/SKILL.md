---
name: apparatus-route-skill
description: 将论文方法段、装置清单、工艺描述、技术路线说明或带原始数据的图表任务转化为来源可追踪的科研图稿。触发场景包括绘制实验装置图、带编号流程图、材料/能量/信息流向图、阶段化技术路线图，或对已有 SVG/Office 图稿做保源编辑并导出 SVG/PNG/PDF。不用于数据分析与数值拟合、实验方案科学性评价、论文排版、期刊投稿格式适配，也不用于与图稿无关的文献翻译或一般 PPT 美化。
---

# Apparatus and technical-route drawing skill

本 Skill 的目标是把真实输入材料变成可打开、可修改、可复核的科研图稿，而不是只返回一段描述或一张不可编辑截图。所有科学实体、连接、步骤、流向、数据和图面约束都必须锚定到输入材料；缺失、歧义和冲突必须显式记录，不得补造。

## 运行环境与硬性要求

- 评测运行目录：`/app/work` 存放中间件，`/app/output` 存放最终交付件；输入为 `/input/case.json` 与 `/input/task.md`，资源按题目和 `environment/resources.yaml` 提供。
- 先完整读取 `/input/case.json`、`/input/task.md` 与 `environment/resources.yaml`，记录 `case_id`、任务类型、输出契约、素材清单和可渲染/解析工具；不要根据文件名或领域标签假定内容。
- PDF 用平台 PDF 文本工具解析；扫描页或图版用渲染与 OCR，OCR 结果必须标为低置信度证据。文本、数值、单位、编号、接口和页码以实际文件为准。
- 执行预算有限（64 次模型请求、900 秒、单响应 16384 token）。先在 `/app/work` 写中间表示和最小可用输出，再迭代改进；不要把时间浪费在重复读同一个文件。
- Skill 资源限制：最多 50 个 UTF-8 文本文件、单文件 500KB、总量 2MB、无符号链接。不要把大型数据或临时渲染件放进 Skill 本体。

## 核心工作流

1. **界定任务与交付契约**  
   从 `case.json` 提取 `case_id` 和 `output_contract`。若契约要求正式案例外的字段，先在 `/app/work/contract_fields.json` 逐项列出；后续 `result.json` 必须保留全部原始字段。若任务要求保源编辑，找到真正的源文件（SVG、Office 图形、可编辑图表），不要重画替代。

2. **建立结构化中间表示（IR）**  
   按 `references/ir-schema.md` 写 `/app/work/ir.json`。至少抽取：
   - 节点：部件、阶段、里程碑、数据系列等，含名称、数量、类型、参数和来源；
   - 边/顺序：上下游、管路、物料/能量/信息流、并行、循环回流、终止条件、阶段依赖；
   - 图面约束：画布、导出格式、颜色、图例、字体、尺寸、分辨率；
   - 来源：`file`、`page`/`line`/`locator`、短引用或表格坐标；推断项写 `uncertainty.status=inferred` 并说明依据。
   数值保持原文单位与精度，不做换算或拟合；材料中冲突时同时记录两个来源，不择一删除。题面指定 `figure03` 等编号图版时，用编号定位并优先读取原始生物学论文、原始图注和原始数据，不以二手转述、缩略图或领域标签补造实体与关系。图表必须使用实际源数据，不从低分辨率图片估读后冒充原始数值。

3. **生成或保源编辑图稿**
   - 新建图稿：运行 `python <skill_dir>/scripts/render_diagram.py --ir /app/work/ir.json --out /app/output --case /input/case.json`。脚本生成分层 SVG、真实 PNG/PDF、`evidence_map.csv`、`audit_report.json`、`render_report.json` 和含输出契约字段的 `result.json`。
   - 保源编辑：运行 `python <skill_dir>/scripts/svg_edit.py --svg SOURCE.svg --edits /app/work/edits.json --out /app/output/edited.svg --report /app/output/edit_report.json --case /input/case.json --previews`。只修改目标元素；不得改变无关节点、ID、图层和坐标。必要时先用 `render_diagram.py --mode audit --svg SOURCE.svg` 记录原状。`--previews` 用同一渲染链生成 PNG/PDF，`--case` 生成含原始输出契约字段的 `result.json`。Office 等二进制源文件须使用平台对应工具保源编辑并导出可检查格式；`svg_edit.py` 只处理 SVG，不得把栅格化截图称为保源编辑。
   - `<skill_dir>` 指当前已加载 Skill 的目录；不要假设脚本位于当前工作目录。

4. **立即保存部分结果**  
   即使渲染失败，也要写出 SVG/IR、`result.json` 和已核实的证据；`status=partial` 并说明缺失项。不要等到最后才写文件。

5. **复核与修正**
   - 读 `audit_report.json`：错误必须修复；警告（如重叠、缺字体、推断连接）要么修复，要么写入 `uncertainties` 或 `limits`。
   - 读 `render_report.json`：PNG 必须是真实栅格、PDF 必须是真实 PDF；检查尺寸、分辨率、非空和哈希。
   - 打开 PNG 检查中文是否成方框、文字是否溢出、箭头方向是否与 IR 一致、图例颜色是否一致。发现字体缺失时改用环境可用 CJK 字体并重渲，不要把方框图作为完成结果。
   - 保源编辑须比对编辑前后哈希与修改点，确认无关内容未变。
   - 结构审计和导出通过不等于科学正确。Agent 必须逐实体、逐连接、逐数值对照原始材料，核对部件数量、接口、上下游顺序、箭头方向和单位；不能用字面引用匹配或文件签名检查替代科学判断。

6. **写最终结果**
   `result.json` 必须包含：`case_id`、`status`（complete/partial/failed）、所有原始 `output_contract` 字段、交付件路径与 SHA-256、来源摘要、不确定性与冲突、变更记录、渲染检查、限制。新建图的逐项证据写入 `evidence_map.csv`；保源编辑的来源与修改写入 `edit_report.json`，原图已有证据表时须同步更新。脚本无法确定的领域字段列入 `output_contract_unresolved`，Agent 必须依据真实材料补齐或保留 partial。不要填入未产生的分数、测试成绩或日志；不要编造软件状态。

## 输入输出约定

- 输入：`/input/case.json`、`/input/task.md`、题目提供的 PDF/表格/数据/源图。
- 中间件：`/app/work/ir.json`、`/app/work/edits.json`、解析缓存。
- 最终输出：分层 SVG（可编辑源）、PNG/PDF（真实渲染预览）、`evidence_map.csv`、`result.json`、审计/渲染/编辑报告。路径与哈希必须真实存在。

## 异常处理

- 材料缺失：写 `status=partial`，列出缺失实体/数据及对图面的影响；不要用常识补部件或数值。
- 工艺歧义或接口冲突：在 IR 中保留候选项并标 `ambiguous`；图面用中性表达或注明候选，不擅自选定。
- 源图不可解析：记录文件、格式和失败原因；能编辑的部分保源输出，不能编辑的部分不冒充已完成。
- 渲染后端缺失：脚本按 CairoSVG → svglib/reportlab → rsvg-convert → Inkscape → 浏览器顺序尝试；仍失败时保留 SVG 和详细错误，`status=partial`，不要伪造 PNG/PDF。
- 字体缺失：使用系统可用 CJK 字体并重渲；无法解决时在 `limits` 中写明，不得声称中文正常。
- 画布溢出：修正布局或扩大画布；不要裁掉节点、图例或标注。

## 最小示例（合成数据，仅演示接口，不是正式案例）

`examples/minimal/ir.json` 描述“储液瓶 → 蠕动泵 → 反应器 → 收集瓶”的流程。运行：

```bash
python scripts/render_diagram.py --ir examples/minimal/ir.json --out examples/minimal/output
```

成功时输出 `diagram.svg`、`diagram.png`、`diagram.pdf`、`result.json` 等文件；示例 `status` 标记为示例输出。若运行环境缺少渲染库，脚本会写 SVG 和失败原因，此时不要把它称为 PNG/PDF 已完成。

## 方法边界

本 Skill 不判断实验方案是否合理，不负责数值分析、统计推断或论文排版；图中的科学关系只能来自输入材料或显式标注的推断。自动布局用于减少重叠，但科学连接与阶段顺序仍以 IR 和来源核验为准。
