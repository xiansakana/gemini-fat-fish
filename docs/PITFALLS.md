# 踩坑记录

这里记录开发 / 部署 / 调试过程中真实踩过的坑和犯过的错，按时间倒序排列。
目的：同样的坑不踩第二次。每次出问题并解决后，**必须**在这里追加一条。

格式：`日期 · 一句话标题` → 现象 / 根因 / 修复 / 教训。涉及服务器操作的，写清楚完整命令或参数，不要只写「改了配置」。

---

## 2026-12-12 · 群图片本地存档（撤回不删）

**需求**：群友发图又撤回，用户要能事后翻出来，和聊天记录一样永久保留。

**实现**（onebot_bridge.py）：
- `archive_images()` 在 `handle_event` 里调用，与 QQ_VISION 开关无关——就算不送模型看也存。
- 目录 `/srv/data/archive/images/YYYY-MM-DD/group_<群号>/`，元数据 `/srv/data/archive/index.jsonl`（每行 JSON：时间/群/发送者/msg_id/相对路径/大小）。
- 图片从 OneBot `get_image` 的 url 下载，只收 Content-Type 为 image/* 的，单张上限 `QQ_ARCHIVE_MAX_MB`（默认 10MB）。
- 全程静默失败，绝不影响正常聊天；开关 `QQ_IMAGE_ARCHIVE`（默认开）。
- 撤回事件没有任何按 msg_id 删除的逻辑，所以存下的图不会因撤回消失。

**部署注意**：`/srv/data` 是 root 所有，服务账号 proxyadmin 写不进去——必须先 `sudo mkdir -p /srv/data/archive/images && sudo chown -R proxyadmin:proxyadmin /srv/data/archive && sudo chmod 750 /srv/data/archive`。

**教训**：图片存档与模型视觉开关是两回事，别放在 `if vision_enabled()` 里；存档目录要放在空闲数据盘且提前授权，否则静默失败才发现写不进去。

---

## 2026-12-09 · QQ 账号风控掉线，别只盯服务状态

**现象**：用户反馈「她好久没消息」。三个 systemd 服务全 active、NapCat 容器 running、端口都在监听、无重启——看起来完全正常，但 QQ 日志停在 3 天前。

**根因**：`docker logs napcat` 里有 `[KickedOffLine] 你的账号当前登录已失效，请重新登录`——QQ 账号被风控踢下线。NapCat 之后只做每小时时间同步，收不到任何群消息，服务都在空转。

**诊断关键**：不能只看 `systemctl is-active` 和容器状态——它们只证明进程活着，不证明 QQ 在线。正确检查链：
1. `docker logs --since ... napcat | grep -v ServerTime` 看有无 KickedOffLine
2. `curl "http://127.0.0.1:8770/api/napcat?token=$TOKEN"` 看 `online` 字段和 `login_check.loginError`
3. 群日志最后修改时间

**修复**：后台日志页「NapCat 管理 → 重启并重登」触发后账号自动恢复（快速登录账号 + 密码缓存）。但该按钮原来 `fetch('/api/napcat/restart', {method:'POST'})` 没带 JSON body，服务端返回「需要 application/json」——已修为带 `Content-Type: application/json` 和 `body: '{}'`。同时给面板加了二维码展示（读 `login_check.qrcodeurl`，用 qrcodejs 渲染），风控要求扫码时可直接页面扫。

**教训**：陪伴类 bot 的「没消息」要先区分服务挂了和账号掉线——后者进程全绿，只有平台侧日志和在线状态能看出来。

---

## 2026-12-02 · 群语音：Gemini TTS 免费额度被批量试音色耗尽

**现象**：接好 Gemini TTS 后实测 `/api/tts` 返回 429，`retryDelay: 62872`（约 17.5 小时）——不是每分钟限流，是**每日额度耗尽**。

**根因**：为了给用户试 30 个音色，连续批量调用了 TTS API（每个模型每分钟 3 次，三个模型轮换 + 21 秒间隔，仍然被判总量超限），把当天免费额度全耗光。

**修复**：改用 edge-tts（微软免费、无限量、不受 Gemini 配额限制）：
- 服务端用独立 venv（`.ttsvenv`）装 edge-tts（系统 Python 受 PEP 668 保护不能直接装），`text_to_speech` 用子进程调 venv 的 python，脚本走 stdin 传文本避免注入。
- 音色 `zh-CN-liaoning-XiaobeiNeural`（用户选定），返回 mp3 直接给 OneBot record 段。
- Gemini TTS 保留为备用（`TTS_BACKEND=gemini`）。

**教训**：免费额度的 API 不要用来做「批量试音色」这种高消耗操作——先把限量模型的小样本生成好，或者一开始就选不限量的源。用户要「所有音色」时，应该先说明额度代价再动手。

---

## 2026-11-29 · 代码审查修掉的一批缺陷（锁 / 沙箱 / SSRF / 并发 / JSON）

来自一次系统性代码审查（用 Explore agent 分头审核心与桥），真实问题清单：

**高危**
1. `/api/chat` 处理全程持 `LOCK`，而 `call_gemini` 网络调用在锁内——极端情况单请求锁住 12 分钟，阻塞 `/api/state` 和后台主动发言。修复：锁内只做参数解析/记忆读写，call_gemini 前做快照、退出锁调用、再进锁写回。
2. `run_command` 黑名单只拦 `../` 没拦 `..\`，Windows 上 `type ..\.env` 能读到密钥。修复：补 `..\` + 正则挡引号/chr 拼接。

**中危**
3. `image_search` 的 URL 只查 `startswith("http")`，没过模块已有的 `_safe_url`，与「所有 URL 做 SSRF 过滤」的声明矛盾。修复：三个图源都过 `_safe_url`，桥发送前再兜底一次。
4. 「承诺发图但不发」：prompt 注入「系统会自动发图」无条件，实际发送却被 `and not query_mode` 挡掉。修复：发送条件与承诺同条件（查询模式也发图）。
5. 发送失败仍更新 `_group_last_reply` 等状态。修复：`if group and ok:` 才更新。
6. `handle_surf_share` 检查-发送-状态更新无锁。修复：`_last_share_lock` 包住整个函数。
7. 预算计数 load-check-save 非原子。修复：`_budget_lock`。
8. `/采纳` 不更新 `last_proposal_call`，进化间隔失效。修复：与 `/否决` 一样重置。
9. `build_system_instruction` 读刷内容文件无锁。修复：`load_*_locked()` 包装。
10. 观察评估 JSON 偶发截断/带尾巴（`。"5}`、`{"a": 1`）直接判沉默。修复：解析失败重试一次 + `parse_json_object` 正则兜底抠字段。

**教训**：正则兜底比「尽力修复 JSON 文本」更可靠——`_repair_json_text` 对尾部垃圾容易误伤（把 `: 7` 当悬挂键删掉），正则直接抠字段反而稳。

---

## 2026-11-29 · 新字段没加进 `empty_memory()`，被 load_memory 过滤掉

**现象**：`/api/pending` 查不到数据，但直接看 session json 文件字段明明白白在那里。

**根因**：`load_memory()` 以 `base = empty_memory()` 为底，只合并 base 里已有的 key。我新加的 `pending_delivery` / `rituals` 没加进 `empty_memory()`，所以每次读取都被丢掉。

**修复**：在 `empty_memory()` 的默认结构里加上 `"pending_delivery": {}` 和 `"rituals": {}`。

**教训**：往记忆结构里加新字段时，**必须同步改 `empty_memory()`**，否则字段写进文件但读不回来。这类 bug 很隐蔽——写入正常、文件里也有，只有读的时候消失。

---

## 2026-11-29 · `/api/pending/confirm` 又踩 session 作用域坑

**现象**：确认交付接口一调用就 `RemoteDisconnected`，err 日志 `UnboundLocalError: cannot access local variable 'session'`。

**根因**：新增的路由放在 `do_POST` 开头（读 body 之后），而 `session = str(body.get("session")...)` 要到后面才赋值。路由里用了 `session`，此时它还没定义。这是**同类问题第三次**（前两次：force_search 定义顺序、query_mode 作用域）。

**修复**：这个接口本来就该操作发出交付的那个群 session，改成遍历 `SESSIONS_DIR.glob("group_*.json")` 找到含该 delivery_id 的 session 再操作，不依赖当前请求的 session 变量。

**教训**：往 `do_POST` 前面加路由时，凡是用到 `session`/`channel`/`mem` 这些「后面才赋值」的变量，必须停下来先确认它们在哪赋值。**建议把这类全局路由统一放到 session/channel 解析之后**。

---

## 2026-11-29 · do_POST 里重复调用 `_read_json()` 导致接口超时

**现象**：新增的 `/api/rules/remove` 接口一直超时，但 `/api/rules`（GET）和 `/api/chat` 都正常。

**根因**：`do_POST` 开头已经 `body = self._read_json()` 把请求体读掉一次，我的新路由里又写了一次 `self._read_json().get(...)`。HTTP 请求体只能读一次，第二次读时流里已经没数据，阻塞在等待上 → 超时。

**修复**：新路由直接用开头已经读好的 `body` 变量，不要再读。

**教训**：
1. 给 `do_POST` 加新路由前，先看方法开头有没有已经读取/解析好的 `body`，复用它。
2. 接口超时不一定是上游慢，也可能是服务端在处理请求时把自己卡住了——先看代码里有没有重复读取流。

---

## 2026-11-29 · 要图正则漏了「扒/找/搜」，导致「扒个表情包」不触发发图

**现象**：群友说「去网上扒一个达里奥表情包」，她仍回「自己搜去」，一张图都没发。

**根因**：`STICKER_REQUEST_RE` 的动词表只有「发/来/给/整/掏/晒/看」，没有「扒/找/搜/搞/弄/要」。所以这句话 `sticker_requested()` 返回 False，整个发图分支没进。

**修复**：动词表补全，并把间隔放宽到 8 个字（允许「扒一个达里奥」这种中间夹名词的说法）：

```python
r"(?:发|来|给|整|掏|晒|看|扒|找|搜|搞|弄|要)[^，。！？]{0,8}?"
r"(?:表情包?|表情|图片?|照片|张图|几张)"
```

**教训**：
1. 写「意图识别」正则时，**把真实语料里的动词列全**，不要只凭第一反应列几个。这次就是漏了最关键的「扒」。
2. 识别逻辑改完，用**用户截图里的原话**做回归测试，而不是自己造例句——自己造的例句往往正好落在已覆盖的动词上。

---

## 2026-11-29 · git pull 失败：`.git/objects` 里有 root 属主的对象

**现象**：服务器上 `sudo -u proxyadmin git pull` 报 `fatal: failed to write object` / `fatal: unpack-objects failed`，拉不到新代码；磁盘还有 15G 可用、inode 也只用了 10%。

**根因**：**曾经用 root 身份在仓库里跑过 git 命令**，留下了一批 `root:root` 的 `.git/objects/...` 文件。之后统一用 `sudo -u proxyadmin git pull` 时，git 需要覆盖/写入这些对象，proxyadmin 没有权限，于是 unpack 失败。

**修复**：

```bash
sudo chown -R proxyadmin:proxyadmin /srv/apps/gemini-fat-fish/.git
sudo -u proxyadmin git pull --ff-only
```

**教训**：
1. 服务器上操作仓库**一律带 `sudo -u proxyadmin`**，不要图省事直接 `git ...`（这次就是混用留下的）。
2. `git pull` 报 write object / unpack 失败，先怀疑属主和权限，不要只看磁盘空间。
3. 排查命令：`find .git/objects -not -user proxyadmin -printf "%u %g %p\n" | head`。

---

## 2026-11-28 · 新增函数用了 `glob` 但没导入，运行时 NameError

**现象**：按群话题刷 B 站功能上线后，调用 `recent_group_topics()` 直接报 `NameError: name 'glob' is not defined`。

**根因**：`server.py` 原来没导入 `glob`，新函数里用了 `glob.glob(...)`。`py_compile` 只检查语法，不检查名字是否存在。

**修复**：`import glob` 加进 `server.py` 顶部。

**教训**：
1. 新写函数用了哪些模块级函数/常量，落地前先在脑子里过一遍导入。`py_compile` 通过 ≠ 能跑。
2. 改完必须**真调用一次新函数**（我这次是部署后才用 `python3 -c` 调 `recent_group_topics()` 才发现）。
3. 同类问题已出现三次（force_search 作用域、query_mode 作用域、glob 未导入），统一教训：**新增代码路径必须有至少一次真实执行验证**，不能只看编译结果。

---

## 2026-11-28 · 查询模式 `query_mode` 作用域错误，/api/chat 直接 NameError

**现象**：加了查询模式后，核心服务每次请求都崩，桥报 `RemoteDisconnected`；err 日志 `NameError: name 'query_mode' is not defined`。

**根因**：`query_mode` 定义在 `call_gemini()` 函数内部，但我把它写进了 `do_POST` 的 JSON 返回里——两个不同的作用域，`do_POST` 里根本没有这个变量。（之前踩过一次同类的坑：`force_search` 定义在 contents 组装之后，也是作用域/顺序问题。）

**修复**：在 `do_POST` 里用同样的判断重算一遍：`query_mode = channel == "group" and search_requested(message)`。

**教训**：
1. 跨函数传递状态要么放进返回值，要么在使用的地方重新算，别假设函数内的局部变量在外面可见。
2. `py_compile` 过不了这类错误——它是运行时 NameError。**改完必须真实调用一次** `/api/chat` 看返回，不能只编译。
3. 同一类错误（变量作用域/定义顺序）已经踩了两次（force_search、query_mode），以后新增「模式标志」变量时先在脑子里过一遍：它在哪定义、在哪用、中间隔了几个函数。

---

## 2026-11-28 · 重建 NapCat 容器漏掉 `host.docker.internal` 映射，群里 @ 全部没反应

**现象**：三个 systemd 服务都 active，NapCat `get_status` 返回 `online: true`，容器 up，但群里 @ 她没有任何反应，群消息日志停在几小时前。

**根因**：NapCat 的消息上报地址是 `http://host.docker.internal:8767/onebot`。昨天为了加自动登录环境变量重建容器时，只保留了端口 / 挂载 / 网络 / 环境变量，**漏了原容器的 `--add-host host.docker.internal:host-gateway`**。容器日志刷屏 `getaddrinfo ENOTFOUND host.docker.internal`——QQ 侧消息收到了，但上报全部 DNS 解析失败，桥一条都拿不到。

**修复**：重建容器时补回该参数。以后重建 NapCat **必须**完整保留下面这组参数：

```bash
docker run -d --name napcat --restart always \
  --network napcat_default \
  --add-host host.docker.internal:host-gateway \
  -v /srv/apps/napcat/ntqq:/app/.config/QQ:rw \
  -v /srv/apps/napcat/config:/app/napcat/config:rw \
  -p 127.0.0.1:3000:3000 -p 127.0.0.1:3001:3001 -p 127.0.0.1:6099:6099 \
  -e ACCOUNT=3343472272 \
  -e NAPCAT_QUICK_ACCOUNT=3343472272 \
  -e NAPCAT_QUICK_PASSWORD=<QQ密码> \
  -e NAPCAT_UID=0 -e NAPCAT_GID=0 -e TZ=Asia/Shanghai \
  mlikiowa/napcat-docker:latest
```

**教训**：
1. 「账号在线」不等于「消息链路通」。验证必须走完整链路：模拟一条群消息 POST 到 `8767/onebot`，确认 `logs/qq-YYYY-MM-DD.log` 里出现 `[入站]`。只看 `get_status` 会漏掉这种上报断链。
2. 重建容器前先 `docker inspect <container> > /tmp/xxx-inspect.json` 备份完整配置，重建时逐项对照，别凭记忆列参数。
3. 查掉线 / 没反应问题，先看 `docker logs napcat`，错误 often 直白写在那里。

---

## 2026-11-28 · 模型年份乱猜（说今天是 2024 年）的真正根因

**现象**：她查资料时自拟的搜索词带错误年份（「2024」「3月3日」），答「Switch 2 还没官宣」这类过期信息；直接问「今天几号」也能答错。

**根因**：`time_context()` 返回给 system prompt 的时间只有「上午 11:46」，**没有日期和年份**。模型只能凭训练记忆猜。之前只在「强制搜索指令」里注入日期是治标不治本——普通对话里她照样不知道今天几号。

**修复**：`time_context()` 返回改成 `2026年11月28日 上午 11:46` 这种完整格式，全局生效。

**教训**：上下文里「她应该知道」的东西，必须显式注入。不要假设模型知道当前日期 —— 它没有实时时钟，全靠 prompt 里给。

---

## 2026-11-28 · Bing RSS 中文搜索质量差，但优先级还排在 DDG 前面

**现象**：查中文资料（尤其消费电子、财经）搜回百度百科「switch 是英语单词」这类垃圾，她基于垃圾结果答错。

**根因**：`search_web` 的实现是「Bing RSS 优先、DDG 兜底」，而实测同一查询 DDG 的中文结果质量明显更好（能搜到 2026 年真实资讯）。好结果永远排在烂结果后面，只有 Bing 完全失败时才轮到 DDG。

**修复**：优先级调换为 DDG 优先、Bing 兜底；DDG 从 lite 版换成 html 版，解析摘要（`result__snippet`）并解开 `uddg=` 跳转。

**教训**：
1. 兜底顺序要按实测质量排，不是按「谁先写的」排。
2. 不同出口 IP 的搜索结果差异巨大：本地测 DDG 结果很差，GCP 服务器上正常。**以实际部署环境为准**，别在本地下结论。
3. GCP 服务器出网宽松（Google / DDG / SearXNG 都通），和某些白名单出网环境不同，别照搬别人的「DDG 被封」结论。

---

## 2026-11-28 · `force_search` 定义在 contents 之后导致 UnboundLocalError

**现象**：核心服务起不来，桥报 `RemoteDisconnected`；err 日志里 `UnboundLocalError: cannot access local variable 'force_search'`。

**根因**：改强制搜索逻辑时，把 `force_search = group and search_requested(message)` 写在了 `contents` 组装之后，但组装过程中就要用它。函数内局部变量在赋值前被引用 → 崩。

**修复**：把 `force_search` 的定义提到函数开头（在计算 `max_tokens` 之前）。

**教训**：改完代码先 `python -m py_compile server.py`，再在服务器上跑一次真实 `/api/chat`。编译能过不代表运行不崩 —— 局部变量作用域错误只有运行时才暴露。

---

## 2026-11-28 · Gemini 原生 `google_search` 免费层 429

**现象**：给 `generateContent` 加 `tools: [{"google_search": {}}]` 后，两个模型都返回 HTTP 429 RESOURCE_EXHAUSTED；不带工具则正常。

**根因**：这个 Google AI 项目是免费层，文字模型的 Search grounding 未开放（只有付费层 / 部分 Live 模型免费层支持）。不是代码问题。

**结论**：要么绑卡开付费层（每月 5000 次免费搜索），要么继续用自建的 DDG/专用源。**在免费层别指望原生 grounding**。

**教训**：`AI Studio 网页里能搜` ≠ `你的 API key 能搜`。网页界面走它自己的额度和开关，验证必须以代码直调 API 为准。

---

## 2026-11-27 · 历史回填翻页停在第一页

**现象**：进新群补历史，翻来翻去总是同一批消息。

**根因**：用 `min(message_seq)` 选最旧消息，但 NapCat 的 `message_seq` 是和时间无关的 ID，不是按时间递增的。翻页游标选错，永远定位不到更早的消息。

**修复**：改成按 `time` 字段选最旧的一条：`seq = int(min(timed, key=lambda item: float(item["time"]))["message_seq"])`。

**教训**：OneBot 的 `message_seq` 不等于时间顺序。分页必须按 `time` 定位。

---

## 2026-11-27 · 回填永不重跑

**现象**：进群时补过一次历史，之后再也不补，群里新消息一直没进上下文。

**根因**：判断逻辑是 `group_id not in _backfilled`，但 `_backfilled` 从文件恢复时已经包含了该群，于是永远判定「补过了」。

**修复**：改成时间戳判断 `now - float(_backfilled.get(group_id, 0.0)) > 6 * 3600`，超过 6 小时自动重跑。

**教训**：「是否做过」的状态判断要用时间戳 + 窗口，不要用集合成员判断——持久化恢复后集合状态会和预期不符。

---

## 2026-11-27 · 群聊查行情 503 直接抛给用户，没有熔断

**现象**：群里查 A 股报 `HTTP 503`，直接显示「调用失败」。

**根因**：备用模型固定为 `gemini-3.5-flash-lite`，而群聊主模型也是 lite。主备相同 → 代码只打一次，503 无回退；且没有失败计数，过载时反复撞同一个挂掉的模型。

**修复**：主备相同时自动取另一档；按模型记录失败次数，10 分钟窗口内失败 3 次就垫底，成功一次清零自愈（参考 youtube-digest）。

**教训**：主备模型配置相同时要自动纠错，别假设用户配的一定对。熔断窗口对 24/7 常驻服务要用分钟级，不能用批任务的「按天禁用」。

---

## 2026-11-27 · 评估 JSON 格式错误：模型在字符串里塞未转义引号

**现象**：观察式发言评估报 `Expecting ',' delimiter`，整条消息丢弃。

**根因**：模型输出的 JSON 字符串值里有未转义的英文引号 / 换行 / 尾逗号。

**修复**：`parse_json_object` + `_repair_json_text` 做状态机修复；Gemini 侧设置 `responseMimeType=application/json`。

**教训**：让模型输出 JSON 必须有容错解析器。别指望模型永远输出合法 JSON。

---

## 通用教训（跨坑）

- **调试、灌消息、真实调用验证一律在 GCP 服务器上做**，不在本地起服务。本地出口 IP、环境、配置和服务器都可能不同，本地验证通过的结论在服务器上不一定成立。
- **验证要看完整链路**：账号在线 ≠ 消息上报通；工具调用记录要看 `result` 字段（被 ONCE_TOOLS 拦下的调用也会记一条 event）；API 返回要看 `tool_events` 才知道她到底搜没搜。
- **改完必验证**：`py_compile` → 部署 → 真实 `/api/chat` 或模拟上报 → 看日志。
- **build/重建类操作先备份原配置**，逐项对照，别凭记忆。
