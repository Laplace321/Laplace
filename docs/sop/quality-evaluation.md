# 回答质量评测操作手册

## 日常开发

在项目虚拟环境运行。在只配置代码的机器上，指定确定性快测用例；本机已有国服、日服事实库和共享包时可运行全量固定检查。

```sh
python -m server.gamedata eval --case QA-14 --case INTENT-BOND
python -m server.gamedata eval --report artifacts/quality/fixed.json
python -m server.gamedata eval --profile live --case QA-16 --report artifacts/quality/qa16.json
```

GitHub Actions 在 develop/main 的提交和 PR 上自动跑固定快测并上传报告。仍执行全量 pytest。真实模型回放从当前工作区环境读取模型配置，走实际 SSE 路由，使用临时会话、临时追踪和独立 BI 文件，关闭回答缓存及外部告警。使用测试配置时先对照生产供应商顺序和模型版本。

用例入口是 `tests/fixtures/quality_cases.json`。稳定编号关联同一反馈，`tests` 复用已有确定性回归，`turns` 记录真实问答及预期。选项以当前澄清的可辨识文字为准。新增玩家题前脱敏，先给出标准期望，再收进可公开题集。盲测题单独审核，指定 `--fixtures` 在本地运行。

## 发布

在上一可用且包含评测入口的干净提交上，使用候选要用的同一题集、数据和模型配置生成基线。题集可通过绝对路径共享。首次可从已验证的集成提交建立基线，此后保留报告对应的提交和数据指纹。

```sh
python -m server.gamedata eval --profile live --fixtures /path/to/cases.json --report /path/to/baseline.json
```

进入候选提交后，按原流程确认发布授权。用以下入口包住已授权的部署命令。它会先跑固定评测及真实回放，再执行部署，最后自动跑公网冒烟。部署命令从 `LAPLACE_RELEASE_REVISION` 取得待发布的提交，并按现有容器发布流程核对实际镜像版本、健康检查和回滚点。

```sh
bash deploy/evaluated-release.sh /path/to/baseline.json /path/to/release-report https://laplace-fgo.wuji321.com -- <已授权的部署命令> <参数>
```

发布入口使用仓库内的默认题集，基线须使用相同版本。评测后提交改变、工作区存在已跟踪改动、基线或数据不匹配、用例失败，都会在切换前拦下。部署后冒烟失败时保留报告和 trace，依现有 SOP 研判是否回滚。公网冒烟报告中的版本来自部署流程，评测入口本身不读取容器内的版本文件。

## 报告阅读

JSON 用于对照和发布判断，同名 Markdown 可直接查看。区分断言失败与执行无效；真实请求记录轮次、trace、规划及模型调用、首段与总耗时和可获取的 Token。比较必须固定题集、事实库与共享包、模型配置，以及复跑次数。重跑每次保留，不能用一次成功覆盖失败。

初版包含 15 个真实对话场景。后续每次修复可追加原问法，题集变更时用同一版题集重跑对照基线。定期真实模型回放和 10:00 巡检自动生成反馈草稿安排在下一批。当前人工把已定位、已脱敏的反馈补入用例，同一个编号继续贯穿开发、评测报告和项目看板。
