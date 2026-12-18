# 密钥轮换与清史 Runbook（安全事件处置）

> 触发原因：`tools/secret_scan.py --history` 实测——`config.yaml` 在 **3 个历史提交**中出现过
> （`5428503` / `aebed87` / `44f9f9d`），且当前工作区 `config.yaml` 含 6 处明文
> （tushare token / hithink api_key / deepseek api_key / 企微 webhook ×2）。远端 origin 为
> `https://github.com/kaifuqu/Xiao-Jie-Stock-Selection-System.git`。
>
> 结论：**这不是"建议"，是已发生的泄露**。明文一旦进过 git 历史并被 push，就必须当作泄露处理。
> 本 runbook 只读产出步骤，密钥值请你自己在供应商后台轮换，**不要在聊天/文档里贴明文**。

## 0. 先明确：删分支/删文件 ≠ 治本
`git rm config.yaml` 只是从**当前树**删除；历史 blob 仍在 `.git`，`git log -p` 仍可翻出。
真正治本 = **① 全部轮换（旧的作废）+ ②（可选较强）改写历史**。二者缺一，泄露都在。

## 1. 立即轮换（最高优先级，先做这个再说别的）
按供应商后台逐个作废旧凭证、签发新凭证：
- Tushare：`tushare.token`
- HiThink（fuyao）：`hithink.api_key`
- DeepSeek：`deepseek_analysis.api_key`
- 企微机器人：`notification.wechat_webhook_url`、`wechat_webhook_url_secondary`、`notify.wechat_webhook`（**全部换新 webhook 或重建机器人**，旧 webhook 直接删）
- 若历史里还出现过其它服务的 key（SSH、云厂商等），一并轮换。

> 判据：旧密钥在后台显示"已删除/已禁用"，用旧 key 调接口返回鉴权失败。

## 2. 改存放位置（不复进仓库）
- 现在 `config.yaml` 已被 `.gitignore`（第 19 行）+ `config.yaml.bak*`、`.env`、`.env.*` 忽略。
- 推荐迁移到环境变量 / `.env`（`.env` 已被忽略）：
  - 约定变量名（示例）：`XJ_TUSHARE_TOKEN`、`XJ_HITHINK_API_KEY`、`XJ_DEEPSEEK_API_KEY`、`XJ_WECHAT_WEBHOOK`、`XJ_WECHAT_WEBHOOK_SECONDARY`。
  - 由 `core/config_manager.py` 读取 env 覆盖 config 中的对应项（**这是代码改动，属于下一步，需单独评审**；在改之前，至少保证 `config.yaml` 绝不被提交）。
- 提交前自查：`python tools\secret_scan.py`（跟踪文件命中即阻止提交，可挂 CI / pre-commit）。

## 3.（较强，可选）改写 git 历史，把历史里的 config.yaml 抹掉
⚠️ 改写历史会改变所有提交哈希，需 `git push --force`，协作者需重新 clone。**确认只有你在用这个仓库再执行。**

推荐 `git filter-repo`（比 filter-branch 安全、快）：
```bash
# 0) 备份（务必先做）
git clone --mirror https://github.com/kaifuqu/Xiao-Jie-Stock-Selection-System.git xj_backup.git

# 1) 从所有历史中彻底移除 config.yaml（及其备份副本）
git filter-repo --path config.yaml --path config.yaml.bak --invert-paths

# 2) 校验历史里已无 config.yaml
git log --all --oneline -- config.yaml   # 期望：无输出

# 3) 强制推送（危险操作，确认后再执行）
git push --force --all
```
- 若不想改写历史（例如担心破坏 CI/协作者），则**必须完成第 1 步全部轮换**——旧密钥作废后，历史里的明文就是废字符串，风险大幅下降（但仍建议后续用 BFG/filter-repo 清理）。

## 4. 复查（收尾）
1. `python tools\secret_scan.py --history` → 跟踪文件 0 命中；历史条目应为空（若已清史）。
2. 工作区 `config.yaml` 仍应存在但**被忽略**；`git status` 里不应出现它。
3. 用新密钥跑一次只读冒烟（取数、企微连通），确认新凭证生效、旧凭证失效。

## 5. 长期防复发（已落地）
- `tools/secret_scan.py`：只读、掩码输出、发现跟踪文件明文返回码 1（可挂 pre-commit / CI）。
- `.gitignore` 已忽略 `config.yaml`、`config.yaml.bak*`、`.env`、`.env.*`。
- 纪律：**任何凭证一律不进版本库**；新增敏感配置走 env；提交前跑一次 secret_scan。
