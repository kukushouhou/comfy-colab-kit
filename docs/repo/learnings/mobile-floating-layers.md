# 移动端浮层裁切、视口钳制与画布遮罩

- **性质**: 陷阱
- **背景**: 顶栏 `.site-header` 同时声明 `position: sticky` 与 `backdrop-filter: blur(...)`。在窄屏顶栏布局中若对 `.header-left` 等弹性父容器设置 `overflow: hidden` 做文本省略，会将绝对定位的子级下拉弹窗直接裁切隐藏；若将顶栏内部下拉弹窗改为 `position: fixed`，又会受 `backdrop-filter` 创建的固定定位包含块影响而相对顶栏高度计算错位。
- **内容**: 顶栏父级弹性容器保持 `overflow: visible`，将 `overflow: hidden` 与 `text-overflow: ellipsis` 下沉到触发按钮自身。`<= 640px` 窄屏将 `.proj-dropdown` 与 `.user-dropdown` 设为 `position: static`，令绝对定位弹窗以 `left: 10px; right: 10px; width: auto; top: calc(100% + 6px)` 直接锚定 `.site-header` 底边。
- **适用范围**: `apps/gate/web/index.html` 与 `apps/gate/web/studio.css` 顶栏所有下拉菜单及窄屏触发按钮宽度预算。

- **性质**: 陷阱
- **背景**: 移动端 `window.visualViewport.height` 在软键盘弹起与双指捏合放大（`visualViewport.scale > 1.01`）时都会缩小；同时 iOS Safari 软键盘仅收缩可视视口而不收缩布局视口时，`inset: 0` 居中的模态框下半部会落入软键盘后方。
- **内容**: 同步 `--vvh`、`--vvt`、`--vvb` 及计算浮层 `liveViewportBounds()` 时，遇到 `visualViewport.scale > 1.01` 回退使用布局视口高度避免放大压扁浮层；未放大时用 `--vvt` 与 `--vvb` 限定模态框和原生 `<dialog>` 的垂直居中区间并扣减安全区。两级级联菜单在窄宽、矮屏或左右侧可用宽度不足 `300px` 时切换单列钻取，且仅在单双栏模式翻转时重建 DOM，纯滚动或地址栏缩放仅更新坐标以保留滚动位置。
- **适用范围**: `apps/gate/web/index.html` 与 `apps/gate/web/studio.js` 全部弹窗、原生对话框与两级模型级联菜单定位逻辑。

- **性质**: 约定
- **背景**: 高级视图下 `#comfy-frame` 为独立 iframe 文档，外层页面的 `document` `pointerdown` 无法捕获落在 iframe 画布内部的点击；移动端 WebKit 仅在遮罩 `pointerdown` 中调用 `preventDefault()` 并立即隐藏遮罩时，后续 `touchend` 仍可能向底层元素派发合成 `click`。
- **内容**: 任一顶栏下拉菜单、算力/换卡浮层或两级级联菜单开启时，统一通过宿主 `updateMenuBackdrop()` 显示 `#dropdown-backdrop`（层级低于顶栏与浮层、高于高级视图画布及按需下载横幅）并将 `#comfy-frame` 设为 `pointer-events: none`；遮罩同时绑定 `{ passive: false }` 的 `touchstart` `preventDefault()`、`pointerdown` 与 `click` 拦截，关闭浮层的所有分支（含热切换完成、停止实例、进入全屏或打开模态弹窗）同步刷新遮罩状态。
- **适用范围**: `apps/gate/web/index.html` 与 `apps/gate/web/studio.js` 跨宿主与工作室的浮层开关、互斥及外部点击收起链路。
