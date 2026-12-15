# Draw 系统

## 1. 先决条件

1. 配置对话模型的视觉能力（「模型管理 → 对话模型」开启「视觉」开关，模型需支持 vision，如 glm-5.3-flash）
2. 部署 drawio 并配置

```bash
podman run -d \
  --name drawio \
  --restart unless-stopped \
  -p 8080:8080 \
  jgraph/drawio
```

1. drawio 实例地址由后端运行参数 `DRAWIO_EMBED_URL` 提供（`sys.sys_config` 白名单参数，种子见 `database/sql/base_seed.sql`，可在前端模型配置页「运行参数」中修改；如 `http://localhost:8080`，同时作为 postMessage origin 校验基准）
2. 新数据库按 [RAG 初始化说明](RAG.md#51-初始化数据库) 设置 `AUTO_CREATE_TABLES=true` 启动一次，由 `entity/` 元数据创建绘图及系统表；已有数据库需单独规划结构迁移
3. 系统菜单已内置 AI 绘图菜单（`database/sql/base_seed.sql` 种子，component 键 `draw`）；需为对应角色授权可见

## 2. 设计要点


正在开发中....

- 对话模型（开启视觉）仅输出 Mermaid：前端 mermaid.js 实时预览；点击「在 drawio 中编辑」经 embed 模式（`descriptor:{format:'mermaid',wrap:true}`）载入编辑器
- 图表版本链 append-only：AI 生成与 drawio 编辑保存均产生新版本（`parent_id` 指向基线），不覆盖旧版本
- export-server 为二期能力：一期预览由前端编辑器 `export xmlpng` 产出（内嵌 XML 的 PNG，单文件既是预览又可重载编辑）
