# Log — residential-rotation

- 2026-12-15 start: path=Bugfix item=
- AC1/AC2/AC3: 新回归首次 4 失败（a3596a1fa940）；实现后全量 160 通过（64184e76c2c3）。
- 独立审查 REWORK：部分协议失败仍需出口属性拦截、前端不能按 client_id 判断换 IP；均修复并补红绿回归。
- AC1–AC4: 161 单元测试通过（969567df14f2）；JS 语法与 diff 检查通过；浏览器回归通过（3f940661c28e，外部 PYTHONPATH 环境被标 non-provable，单元测试为门禁证据）。
- 上游 API 契约复用 core/client.py:451–453 的已有接口；真实账号供给、机房/家宽识别准确率及线上流量待验证。未部署、未推送，未修改生产配置。
- 2026-12-16 review cb387e74: PASS (0 findings)
- 2026-12-16 shipped (evidence 969567df14f2, review cb387e74-26f2-4887-a600-2c0093fb7ffc)
