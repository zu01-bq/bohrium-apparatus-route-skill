# IR schema and evidence rules

`ir.json` 是 Agent 与渲染脚本之间的唯一图面契约。它必须可由他人核验：每个关键元素有来源，每条边有方向，每条图例有映射，所有数值不发生精度或单位漂移。

## Top-level fields

| 字段 | 必需 | 说明 |
|---|---|---|
| `schema` | 是 | 固定 `sci-diagram-ir/1`。 |
| `case_id` | 是 | 原样复制 `/input/case.json` 的 `case_id`；缺失时用任务声明的输入标识并记录来源。 |
| `title` | 是 | 图题；不得包含材料中不存在的结论。 |
| `language` | 是 | `zh`、`en` 或其他 ISO 语言码。 |
| `diagram_type` | 是 | `apparatus`、`process`、`route`、`chart`、`mixed`。 |
| `canvas` | 否 | `width`、`height`、`margin`、`background`、`safe_margin`。未给时脚本自动布局并扩展画布。 |
| `metadata` | 是 | `source_documents`、`font_family`、`export`。 |
| `legend` | 是 | 每种主要线型/颜色/形状的映射；无特殊图例时至少写物料、能量、信息或节点类型。 |
| `nodes` | 除 `chart` 外必需 | 科学实体、阶段或里程碑。 |
| `edges` | 除 `chart` 外必需 | 连接、顺序或流向；循环回流也要显式成边。 |
| `stages` | `route` 建议必需 | 阶段、目标、方法、输入输出和依赖；`node_ids` 必须有效。 |
| `groups` | 否 | 装置分区、并行支路或里程碑框；`member_ids` 必须有效。 |
| `chart` | `chart`/`mixed` 按需 | 轴、单位和真实数据系列；不要用视觉估读替代源数据。 |
| `notes` | 否 | 图注或限制；每条仍应有来源或推断依据。 |
| `changes` | 否 | 生成/编辑过程的真实变更记录。 |

## Node

```json
{
  "id": "pump-01",
  "label": "蠕动泵",
  "shape": "pump",
  "x": 240, "y": 180, "w": 170, "h": 84,
  "layer": "apparatus",
  "group": "feed-unit",
  "annotations": [
    {"key": "流量", "value": "0.50", "unit": "mL/min", "source": {"file": "methods.pdf", "page": 4, "locator": "Methods, line 18", "quote": "0.50 mL/min"}}
  ],
  "source": {"file": "methods.pdf", "page": 4, "locator": "Methods, line 18", "quote": "a peristaltic pump delivered the feed at 0.50 mL/min"},
  "uncertainty": {"status": "confirmed", "note": ""}
}
```

- `id` 必须全图唯一，建议语义化短横线命名。
- `shape` 支持 `process`、`vessel`、`tank`、`reactor`、`pump`、`valve`、`sensor`、`instrument`、`heat_exchanger`、`filter`、`separator`、`column`、`decision`、`note`、`group_label`、`default`。
- 未给坐标时脚本按阶段/拓扑自动布图；给了坐标时脚本保留部件位置并核验越界与重叠。通道超出原视口时扩展 `canvas.view_x/view_y`，不平移显式坐标。`source_port`/`target_port` 支持 `left/right/top/bottom`，`points` 可指定中间折点；显式路径若穿过其他节点会进入审计警告。
- 关键参数写进 `annotations`，值与单位分开，保留原始小数位；不要把“约”改成精确数。
- `uncertainty.status` 使用 `confirmed`、`inferred`、`ambiguous`、`missing`；`inferred/ambiguous/missing` 必须写 `note`。

## Edge

```json
{
  "id": "feed-flow",
  "from": "bottle-01",
  "to": "pump-01",
  "kind": "material",
  "style": "solid",
  "arrow": "end",
  "route": "orthogonal",
  "source_port": "right",
  "target_port": "left",
  "label": "料液",
  "source": {"file": "methods.pdf", "page": 4, "locator": "Methods, lines 17-19", "quote": "feed was transferred from the reservoir to the pump"},
  "uncertainty": {"status": "confirmed"}
}
```

- `kind`：`material`、`energy`、`information`、`sequence`、`dependency`、`control` 或材料中明确命名的其他流；与图例一致。
- `arrow`：`end`、`start`、`both`、`none`。物料/能量/信息流不允许省略方向；`none` 需说明为什么无方向。
- `route`：`orthogonal`、`straight` 或 `points`。回流、分流和合流用独立边表达，不要合并成一条含糊箭头。
- 循环回流必须从实际出口回到实际入口；如材料只说“回流”而未指明端点，标记 `ambiguous`。

## Stages and route diagrams

`stages[].node_ids` 定义阶段内实体；阶段间依赖仍要用 `edges[].kind=dependency` 表达。阶段顺序、里程碑和输入输出必须与正文条目一一对应；编号从 1 开始，不重排。若正文是并行支路，用不同 `groups` 表达，不要伪造串行顺序。

## Chart

```json
{
  "chart": {
    "x": {"label": "时间", "unit": "min", "categories": ["0", "5", "10"]},
    "y": {"label": "转化率", "unit": "%", "min": 0, "max": 100},
    "series": [
      {"id": "s1", "label": "实验组", "type": "line", "points": [{"x": 0, "y": 0.0, "source": {"file": "table1.csv", "line": 2}}, {"x": 5, "y": 42.1, "source": {"file": "table1.csv", "line": 3}}]}
    ],
    "source": {"file": "table1.csv", "locator": "columns time/conversion"}
  }
}
```

- 支持数值轴与类别轴；`line`、`scatter`、`bar` 系列。
- 点值来自源数据，不得由模型拟合、插值或从低分辨率图估读；如必须估读，`uncertainty.status=inferred` 并在 `note` 写估读误差来源。
- 轴名、单位、图例、颜色与数据系列一一对应。

## Evidence and uncertainty

- 来源可写成对象（推荐）或短字符串。对象字段：`file`、`page`、`line`、`locator`、`quote`、`table`、`cell`、`sheet`、`url`。引用只截取能证明该项的最短短语。
- `evidence_map.csv` 由脚本自动生成；缺少来源的关键元素会进入 `missing_source`，必须在 Agent 复核时补齐或改为 partial。
- 不要用“论文/表格/原文”这类无定位的泛称代替页码、行号或单元格坐标。
- 冲突字段放在元素级 `conflicts: [{"value":"...","source":{...}}]`；脚本汇总到 `result.json`，不得直接选其一。
- 修改记录 `changes[]` 至少含 `element_id`、`action`、`reason`、`source` 和 `recorded_at`；自动脚本会补充时间和哈希，但原因必须来自任务或材料。
