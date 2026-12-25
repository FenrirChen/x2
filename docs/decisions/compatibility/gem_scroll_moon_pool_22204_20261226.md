---
Document-Type: Compatibility Decision
Domain: Wish / Client UI
Status: ACTIVE
Updated: 2026-12-26
---
# Decision

本 PR 修复确认版 2.4 客户端的两处界面问题，都只需要客户端补丁，服务端
`wish.py` / `bag_items.py` 不需要改动：

1. **背包宝石进阶后列表跳回最上面**：`BagMainPage_RefreshPage`（`0x19B1958`）在
   刷新一开始就把选中下标 `[page+0x24C]` 写成 `-1`、选中节点 `[page+0x250]`
   清空。进阶宝石会触发一次物品刷新（`BagMainPage_OnItemFresh` -> `RefreshPage(0,0)`），
   于是 `RefreshItemNodes` 只能选第 0 个宝石并 `MovePanelToItemByIndex(0)`，
   界面看起来就是「跳回最上面」。
   新增 [tools/patch_gem_compose_scroll.py](../../../tools/patch_gem_compose_scroll.py)
   在 `0x19B19A0` 跳入空代码洞 `0x42B0800`：物品刷新（`w2 == 0`，函数内存到 `w19`）
   时跳过清空选中下标，保留原来的宝石下标；打开背包 / 切页签 / 改排序（`w2 == 1`）
   仍按原逻辑重置。`RefreshItemNodes` 本身会做越界保护并重新选中、滚动到该下标。

2. **月神池 22204 套用斩念源氏封面（封面诈骗）**：限定池 `22204` 的
   `limitItem / previewHero / f35` 都是 `1211024`（霍德尔，剧情里的月神），
   但官方 `DrawParam` 22204 行的三个图片字段直接抄了 `22401`（斩念源氏 / 逆位）：
   `f31=UIAltas/Draw/GuangGaoTu_Cover401`、`f32=Draw/ChouJiang_Tab401`、
   `f34=UIAltas/Draw/MainSceneAD_Cover401`。同角色已在 `22229`（天命许愿池）
   有官方立绘：`GuangGaoTu_Cover229`（暗默黑暗 / 黑暗之神）与
   `MainSceneAD_Cover229`，且容器键都在参考包里；只是 `Draw` 图集缺
   `ChouJiang_Tab229`（`22229` 因此也没有页签图）。
   新增 [tools/patch_moon_pool_22204.py](../../../tools/patch_moon_pool_22204.py)：
   - 把 `DrawParam` 22204 的 `f31/f32/f34` 由 `…401` 改成 `…229`（等长替换，
     行长度与加密框架不变，RSA 前缀不动）；
   - 向 `Draw` 图集 `83629c10…` 追加 Texture2D + Sprite `ChouJiang_Tab229`
     （220x68 RGBA32，4 顶点四边形网格；`pid` 取 `>=1000` 的前两个空闲号，
     故已带 Tab702 的离线包会用 1002/1003，参考包用 1000/1001）；
   - 向 `globalgamemanagers` 容器已有的 `uialtas/altas/draw` 组末尾追加两条
     指向新对象的记录，键保持全小写且严格有序，`m_FileID` 由同组中外部路径为
     `83629c10…` 的条目解析，不写死索引。
   顺带修复 `22229` 缺页签的问题（其 `DrawParam` 本来就指向 `ChouJiang_Tab229`）。

# Reason

- 客户端回包与推送没有「选中第几个 / 滚动到哪」字段：`C2L_JewelCompose` 只带
  `RecipeID/composeCount`，`L2C_JewelCompose` 只带 `result/rewardData/recipeID`，
  服务端还额外推 `L2C_ItemUpdate`。重置完全发生在客户端 UI 刷新代码里，
  服务端没有可配置杠杆。
- `BagMainPage` 其余刷新入口（`OnOpen`、`OnTabClick`、`JewelTabClick`、
  `SeasonTabClick`、排序按钮）都传 `w2=1`，只有 `OnItemFresh` 传 `w2=0`。
  用 `w19` 区分即可做到「只保留物品变化时的选中位置」，不影响切页签/排序时的
  正常重置。
- `L2C_CardPool` 报文字段全是整数，不能指定图片；`DrawParam` 是客户端固定表，
  所以服务端无法单独修好 22204 的封面。官方包里 `Cover229` 与
  `MainSceneAD_Cover229` 都存在，属于同一角色霍德尔，改成 229 后横幅显示
  「暗默黑暗 / 黑暗之神获取概率提升50%」，主场景广告条同步变为霍德尔，
  不再出现逆位斩念源氏。
- `Draw` 图集没有 `ChouJiang_Tab229`，工具附带一张 220x68 页签
  （`tools/assets/moon_pool_22204/tab229_220x68.png`，由官方 `Cover229`
  的 `(680,80)-(1080,200)` 裁切缩放到 220x68），与官方 Tab217/Tab401 同版式，
  同时服务 22204 和 22229。

# Scope

客户端补丁，全部只读输入 APK / `.so`，不覆盖输入：

- A. `libil2cpp.so`：只在 `0x19B19A0` 写一条 `B 0x42B0800`，并在全零代码洞
  `0x42B0800` 写入 12 条 ARM64 指令（原 `ldr x21,[x20,#0x210]`、空指针检查、
  `ldr x21,[x21,#0x30]` 原样搬入，`w19 != 0` 才执行 `mov w8,#-1; str w8,[x20,#0x24C];
  str xzr,[x20,#0x250]`，最后跳回 `0x19B19C4`）。工具按原始指令字节校验补丁点，
  不绑定整文件 SHA，参考包 `libil2cpp.so` 与带其它补丁的离线包均可应用。
- B. `DrawParam` 表 `794cf065…` 的 22204 行：仅 `f31/f32/f34` 三处字符串
  `…401` -> `…229`，逐字段校验值、行长度、只改目标行；工具断言处理后的行内
  不再出现 `401`。
- C. `Draw` 图集 `83629c10…`：追加 `ChouJiang_Tab229`（Texture2D+Sprite），
  原有对象全部保留；像素逐字节回读、Sprite 绑定、四边形网格、缓冲区长度自检。
- D. `globalgamemanagers`：`ResourceManager.m_Container` 的
  `uialtas/altas/draw` 组末尾追加 2 条；全表保持小写、有序、总数 +2；
  校验 `uialtas/draw/guanggaotu_cover229` 与 `uialtas/draw/mainscenead_cover229`
  已存在，避免指向不存在的 229 资源。

参考包 `X2-Revival.apk` 上产出的摘要：

| 条目 | 输入 SHA-256 | 输出 SHA-256 |
| --- | --- | --- |
| `lib/arm64-v8a/libil2cpp.so` | `37f092f117c11d7e0cdae1e9ac9f7123487c97b6d91c4e7ab699d380646a1dca` | `f27fd4427ce498b62ef1dcda404c7707231c17e13f856711cfdb91a3a8912065` |
| `83629c106e3c12644a26a22b89a7f24d` | `d65ccadf1184f256d648b31e97dd50e41c17a984f75f1136a9c9d7d2334d6a02` | `6a766ad626586772a73e4048ed4062947ac76754d0fae5147005d94a2681df29` |
| `globalgamemanagers` | `3fa92efa91d5a1f3b5b73a1421168f048e9ba0b69d1a671c773f60bdeb589591` | `bbdc610b5818828183c27cec7c936ff65c132668b05506e5b0559bd9fcce3cdf` |
| `794cf065a19ef3543aa8ec8dda10e252` | `b9e9f8399a0d042dbb7e4dfc8027ae263835d3e5bb7b14f5129db9230cc72bd7` | `cb0136b0f148e1e7b8c1d5d887c331535d5367e4b33cd610fbaefde36681ecf5` |

# Official

PARTIAL —— `Cover229` / `MainSceneAD_Cover229` 与 `ChouJiang_Tab229` 的键名是
官方表既有值；`DrawParam` 22204 指向 401 是官方表自带的错配。参考包图集缺
`ChouJiang_Tab229`，随 PR 附带的 220x68 页签由官方 `Cover229` 裁切派生，
属于兼容素材。

# User-authorized

YES（USER_DECISION，2026-12-26：用户确认两处均按客户端补丁处理）

# Usage
```powershell
python tools\patch_gem_compose_scroll.py <libil2cpp.so> <patched.so>
python tools\patch_moon_pool_22204.py --apk <reference.apk> --output <dir>
python tools\patch_moon_pool_22204.py --apk <reference.apk> --art-dir <目录> --output <dir>
```

- `patch_gem_compose_scroll.py` 输入/输出必须是不同文件；成功后删除旧
  `libil2cpp.so`、放入新 `.so` 并重签 APK。
- `patch_moon_pool_22204.py` 输出目录里是 3 个可替换同名 zip 条目的 `.bin`
  （文件名 = 原条目名 + `.bin`）、`patches.json` 与 `audit.json`。
- 离线自建客户端已带 Tab702（图集 `pid 1000/1001`）等前序补丁时，必须对
  「当前基包」重跑 `patch_moon_pool_22204.py`，不要拿参考包产物整文件覆盖。

# Notes

- 工具只改客户端，不改服务端轮换：上游 `wish.py` 继续按 3 天一轮下发 22204
  限定池，打完客户端补丁后该池会显示霍德尔（月神）的封面、页签与广告条。
- 参考包验证：`patch_moon_pool_22204.py` 在 `client/X2-Revival.apk` 上产出
  3 个资产（上表输出摘要），容器 10049 -> 10051 条；在带前序补丁的离线包上
  运行得到 `pid 1002/1003`、容器 10062 -> 10064 条，Tab702/Tab229 并存。
  `patch_gem_compose_scroll.py` 在参考 `.so` 上只改 `0x19B19A0`（4 B）与
  `0x42B0800..0x42B082F`（48 B），其余字节逐字节不变。
- 页签素材 `tools/assets/moon_pool_22204/tab229_220x68.png`：220x68 RGBA，
  30,544 B，SHA-256
  `ba23a5f0b481beebeef98d2ff1e7655880406d0e461efedae384eae26e1d9382`。
- 单元测试：`python -m pytest tests\unit\test_patch_gem_compose_scroll.py
  tests\unit\test_patch_moon_pool_22204.py tests\unit\test_patch_jewel_pool_702.py -q`
  （4 + 10 + 16 项通过）。
- 不提交 APK 与签名材料；`.gitignore` 忽略 `*.apk`，工具本身也不签名、不安装。
- 已知边界：本补丁保留「刷新前同一格下标」的选中位置；若进阶把该宝石整叠
  消耗掉、该格消失，`RefreshItemNodes` 会按越界保护回落到有效下标，不会崩溃。
- 22204 横幅沿用 229 官方素材上的「黑暗之神获取概率提升50%」文案；22204 在
  客户端表里是「限定抽奖」池（80 抽保底、Gift 权重以官方 22204 行为准），
  本次只修正图片指向，不改池子文案、TIPS 或权重。
