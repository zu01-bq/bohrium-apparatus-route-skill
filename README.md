# Bohrium Apparatus Route Skill

面向实验装置图、编号流程图、材料/能量/信息流向图、阶段化技术路线图和源数据图表的可复用 Skill。核心产物是带稳定元素 ID、分层结构和证据属性的 SVG，以及由真实渲染后端生成的 PNG/PDF、元素级证据表和运行审计记录。

本仓库不包含正式比赛案例、预制答案、白板、Token 或评测成绩。`apparatus-route-skill/examples/minimal/ir.json` 是明确标注的合成接口示例。

## 方法

1. Agent 从原始论文、方法段、装置清单、工艺描述、图注和表格建立 `sci-diagram-ir/1` 中间表示。
2. 节点、边、阶段、图例和图表数据分别保留来源定位、不确定性与冲突。
3. 渲染器执行分层布局、拓扑排序、循环识别、碰撞感知正交路由和画布检查，输出可编辑 SVG。
4. CairoSVG、svglib/reportlab、rsvg-convert、Inkscape 或 Chromium 系列浏览器生成真实 PNG/PDF；所有后端失败时保留 SVG 与失败记录，不伪造预览。
5. `svg_edit.py` 对已有 SVG 做 ID 定向的文本、属性、移动和删除编辑，保留原文件并阻止原地覆盖及容器文本破坏性替换。

自动审计只检查结构、证据和导出，不替代科学判断。实体数量、接口、上下游顺序、箭头方向、数值与单位仍须由 Agent 对照原始材料复核。

## 快速调用

```bash
cd apparatus-route-skill
python scripts/render_diagram.py \
  --ir examples/minimal/ir.json \
  --out examples/minimal/output
```

正式运行时将 `/app/work/ir.json` 作为输入，并增加 `--case /input/case.json`，最终产物写入 `/app/output`。保源编辑、依赖、失败处理和字段说明见 [使用方法](apparatus-route-skill/docs/USAGE.md) 与 [IR 规范](apparatus-route-skill/references/ir-schema.md)。

## 自测

```bash
cd apparatus-route-skill
python scripts/selftest.py
```

自测覆盖真实 PNG/PDF、稳定编辑 ID、缺失来源、悬空边、畸形 JSON、保源编辑、原文件不变性、破坏性编辑拒绝和原地覆盖拒绝。开发验证记录见 [VALIDATION.md](VALIDATION.md)。这些结果不构成正式案例得分。

## 仓库结构

- `apparatus-route-skill/SKILL.md`：触发条件、工作流、运行契约与异常处理。
- `apparatus-route-skill/references/ir-schema.md`：结构化中间表示和证据规则。
- `apparatus-route-skill/scripts/`：渲染、保源编辑和合成自测脚本。
- `apparatus-route-skill/docs/USAGE.md`：依赖、调用、输出和维护说明。
- `apparatus-route-skill/examples/minimal/ir.json`：合成最小输入。
