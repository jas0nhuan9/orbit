# 系統架構與資料流程（ARCHITECTURE）

本文件說明 360° 角色互動檢視器的整體架構、離線預處理管線、前端模組拆解、WebGL 著色器設計與執行期資料流。

## 1. 系統設計目標與技術約束

1. **相容 `file://` 本機協議**：不使用 ES Module（`<script type="module">`）、`importmap` 或 `fetch()` 讀取本機檔案，改以傳統 `<script src="...">` 動態注入全域變數，徹底避開瀏覽器對本機檔案的 CORS 與 WebGL Tainted Canvas 限制。
2. **零外部網路依賴**：所有 CSS 樣式與 WebGL1 著色器管線完全內嵌於 `index.html`，確保在無網路或受限環境下皆可即時啟動。
3. **增量分檔載入（Lazy Bundle Loading）**：透過輕量化的 `assets-data.js` 清單與按需載入的 `assets/<id>.js` 分檔，避免多支角色影片造成啟動卡頓。
4. **固定 GPU 紋理記憶體**：前端僅建立 4 個 `WebGLTexture` 物件，旋轉影格時僅以 `gl.texImage2D` 替換影像內容，避免 80 幀同時駐留顯存。
5. **版本控制與離線素材分離**：透過 `.gitignore` 忽略僅供轉檔的 `videos/` 與 `.venv/`，並完整保留執行期所需的 `index.html`、`assets-data.js` 與 `assets/`。

## 2. 系統架構總覽

```mermaid
flowchart LR
  subgraph Offline["離線預處理管線 (videos/ + build_turntable.py)"]
    V["原始環繞影片 (videos/*.mp4 / *.webm)"] --> P["ffprobe 媒體探測"]
    P --> F["ffmpeg 均勻抽幀與縮放 (libvpx-vp9 / scale)"]
    F --> R["去背遮罩生成 (VP9 原生 Alpha / 純黑底去背 / rembg)"]
    R --> D["DA3 多視角滑動視窗深度與 Sobel 切線法線 (--with-depth)"]
    D --> B["Base64 編碼、同步反序正規化與縮圖合成"]
    B --> A["assets/<slug>.js (單角色素材包 x14)"]
    B --> M["assets-data.js (多角色清單 Manifest)"]
  end

  subgraph Runtime["前端檢視器 (index.html - file://)"]
    M --> L["右側角色側邊欄與動態腳本載入器"]
    A --> L
    L --> C["JS Image LRU 快取 (decodedLibraryCache, max=4)"]
    U["底部控制面板 (4 組打光預設) / 滑鼠與觸控 / 快捷鍵"] --> S["中央狀態機 (state)"]
    S --> Loop["requestAnimationFrame 主迴圈"]
    C --> Tex["4 組固定 WebGLTexture 單元"]
    Loop --> Tex
    Loop --> Sh["WebGL GLSL 著色器管線"]
    Tex --> Sh
    Sh --> Canvas["全螢幕透明 Canvas 輸出"]
  end
```

## 3. 核心模組拆解

### 3.1 離線素材預處理模組（`build_turntable.py`）

優先掃描 `videos/` 子目錄內的本機影片（若無 `videos/` 則退回掃描根目錄），轉換為瀏覽器可直接以 `<script>` 載入的資料包，主要函式如下：

| 函式 | 職責 |
| :--- | :--- |
| `slugify(filename)` / `friendly_name(...)` | 產生唯一 `item_id`（附 6 碼 MD5），並統一以 UUID 前 8 碼或尾端短雜湊命名為 `角色 N (xxxxxxxx)` |
| `probe_video(path)` | 呼叫 `ffprobe` 取得影片寬高、總幀數與時長 |
| `extract_frames(...)` | 呼叫 `ffmpeg` 依總幀數整除抽幀（`select='not(mod(n,step))'`）或依目標 `fps` 均勻抽幀，並將長邊縮放至上限（預設 `1080px`） |
| `detect_torch_device()` / `resolve_da3_model_id()` / `load_da3_model()` | 依序偵測 `cuda → mps → cpu`、驗證 DA3 主系列模型（拒絕 Mono/Metric 變體）並延遲載入 `DepthAnything3`（含新版 PyTorch 與選用匯出依賴的輕量相容處理） |
| `infer_multiview_depth_da3(...)` | 以環形滑動視窗（`window_size=12, overlap=4`，跨第 79 幀接第 0 幀）執行 DA3 Multi-View 推論，以重疊區前景中位數與 IQR 對齊逆深度尺度並以 raised-cosine 權重融合 |
| `postprocess_depth_and_normals(...)` | 全域前景正規化 → 乘上 Alpha 遮罩（背景強制歸 0）→ 360° 環形接縫時間平滑（`convolve1d(..., mode="wrap")`）→ 灰階 JPEG 編碼；另以 `sigma=0.85` 前景正規化高斯平滑搭配 Sobel 梯度計算切線空間法線（背景歸 `(128,128,255)`，4:4:4 JPEG 編碼） |
| `reverse_turntable_frames(arr)` | 保留第 0 幀正面起點，對第 1..N-1 幀反序，並同步套用於彩色、Alpha、深度與法線陣列 |
| `read_existing_meta(path)` / `read_existing_frames_and_alpha(path)` / `_is_cache_valid(...)` | 比對來源、幀數、去背與深度設定決定增量快取命中；啟用 `--with-depth` 且既有去背有效時直接重用彩色與遮罩，免重跑耗時的 rembg |
| `make_thumb_data_url(...)` / `write_asset_js(...)` | 合成 `160×160` 縮圖並將 `meta`、`frames`、`alphaFrames`、`depthFrames`、`normalFrames` 註冊至 `window.TURNTABLE_CACHE[id]` |

### 3.2 資料格式契約（`assets-data.js` 與 `assets/*.js`）

- **主清單 `assets-data.js`**（目前收錄 14 位角色，皆為 80 幀 `608×1080` 且含真實深度／法線）：
  ```js
  window.TURNTABLE_CACHE = window.TURNTABLE_CACHE || {};
  window.TURNTABLE_LIBRARY = [
    {
      id: "camera_orbiting_frozen_subject_ae8d9_77c5de",
      name: "角色 1 (ae8d9b10)",
      source: "Camera_orbiting_frozen_subject_ae8d9b10.mp4",
      file: "./assets/camera_orbiting_frozen_subject_ae8d9_77c5de.js",
      width: 608,
      height: 1080,
      frameCount: 80,
      hasAlpha: true,
      hasDepth: true,
      hasNormal: true,
      thumb: "data:image/jpeg;base64,..."
    }
  ];
  ```
- **單角色分檔 `assets/<id>.js`**：
  ```js
  window.TURNTABLE_CACHE = window.TURNTABLE_CACHE || {};
  window.TURNTABLE_CACHE["<id>"] = {
    meta: { /* id, source, sourceSize, width, height, frameCount, hasAlpha, hasDepth, hasNormal, depthModel, depthScale, depthQuality, depthWidth, depthHeight, reversed, ... */ },
    frames: ["data:image/jpeg;base64,...", "..."],
    alphaFrames: ["data:image/jpeg;base64,...", "..."], // 灰階 JPEG 遮罩（VP9 原生透明通道 / 純黑底去背 / rembg）
    depthFrames: ["data:image/jpeg;base64,...", "..."], // 半解析度灰階 JPEG 深度（DA3 主系列，背景為 0）
    normalFrames: ["data:image/jpeg;base64,...", "..."] // 半解析度 4:4:4 JPEG 切線空間法線（背景為 128,128,255）
  };
  ```
- **環繞方向正規化**：統一採「俯視鏡頭順時針環繞（人物逆時針自轉）」標準。針對原始拍攝／生成方向相反的影片，於打包層保留第 0 幀（`0°` 正面）並將 `frames`、`alphaFrames`、`depthFrames`、`normalFrames` 同步反序（`[arr[0]] + arr[1:][::-1]`），同時寫入 `meta.reversed = true`，確保全部 14 位角色的左右拖曳與自動環繞方向一致。
- **向下相容機制**：`index.html` 的 `initAssets()` 若未偵測到 `window.TURNTABLE_LIBRARY`，會自動降級讀取單檔格式的 `window.TURNTABLE_FRAMES` 或備援影片字串 `window.TURNTABLE_VIDEO`（以離屏 `<canvas>` 擷取 72 幀）。

### 3.3 前端檢視器模組（`index.html`）

`index.html` 採單一 IIFE 封裝，內部劃分為四個子模組：

1. **狀態管理（`state`）**
   - 集中管理旋轉角度（`angleDeg` / `targetAngleDeg`）、自動環繞與轉速（`autoOrbit` / `speed`）、顯示模式（`mode`: `0=彩色 HD`、`1=深度`、`2=法線`）、動態打光參數與 4 組打光預設（`lightingEnabled`、`lightAngleDeg`、`lightIntensity`、`exposure`、`specPower`、`lightKeyColor`、`lightRimColor`、`lightAmbient`、`lightRimStrength`、滑鼠光源偏移）、縮放與平移（`zoom` / `targetZoom`、`panX` / `panY`）與素材中繼資訊。
2. **動態載入與 LRU 記憶體快取（`switchCharacter` / `decodedLibraryCache`）**
   - 首次切換角色時透過 `loadScriptFile(item.file)` 動態插入 `<script>` 載入分檔，再以 `loadImageArray` 非同步解碼 `frames`、`alphaFrames`、`depthFrames`、`normalFrames` 為 `HTMLImageElement` 陣列並存入 `decodedLibraryCache[id]`。
   - 透過 `decodedCacheOrder`、`touchCachedCharacter`、`setCachedCharacter` 實作 LRU 快取上限（`MAX_CACHED_CHARACTERS = 4`）：超過上限時移除最久未使用角色的參考以釋放記憶體，切回被逐出角色時自動重新解碼載入。
3. **原生 WebGL1 著色器渲染引擎**
   - **幾何與排版**：繪製單一全畫面比例維持四邊形（`TRIANGLE_STRIP` 4 頂點），由 `updateLayout()` 依視窗比例與底部控制列高度計算 `baseScaleX`、`baseScaleY` 與 `baseOffsetY`，確保角色置中且不被控制列遮擋。
   - **紋理單元配置**：
     - `TEXTURE0` (`uColorMap`)：當前角度彩色影格
     - `TEXTURE1` (`uDepthMap`)：專屬深度幀（DA3 輸出）
     - `TEXTURE2` (`uNormalMap`)：專屬法線幀（DA3 深度計算）
     - `TEXTURE3` (`uAlphaMap`)：灰階去背遮罩
   - **透明混合**：啟用 `gl.enable(gl.BLEND)` 搭配預乘混合 `gl.blendFunc(gl.ONE, gl.ONE_MINUS_SRC_ALPHA)`，並於 Fragment Shader 執行邊緣去白邊衰減，使去背角色自然融入工作室漸層背景。
   - **GLSL Fragment Shader 打光與降級管線**：
     - 透過 `uLightKeyColor`、`uLightRimColor`、`uLightAmbient`、`uLightRimStrength` 四個 uniform 驅動 4 組棚拍打光預設（柔光棚拍／戲劇側光／冷暖雙色／逆光剪影），並搭配真實 `uNormalMap` 計算漫反射、輪廓邊光與鏡面高光。
     - 當素材未提供 `depthFrames` 或 `normalFrames` 時，自動降級為 `computeEstimatedDepth(uv)`、`computeSobelNormal(uv)` 與 `computeSmoothLightNormal(uv)` 即時估算。
4. **互動控制與介面同步**
   - **右側直向角色切換側邊欄（`.char-switcher`）**：固定於畫面右側（`width: 172px`，`max-height: calc(100vh - 168px)`，支援細捲軸垂直捲動），顯示所有角色的 `30×30` 去背縮圖與名稱；螢幕寬度 `< 720px` 時自動收合為 `48px` 純縮圖直排。
   - **拖曳旋轉**：監聽 `mousedown` / `mousemove` / `touchmove`，水平位移換算為 `targetAngleDeg` 並自動關閉 `autoOrbit`。
   - **縮放與平移**：監聽 `wheel` 與雙指捏合調整 `targetZoom`（`1.0x`～`4.0x`）；放大後支援右鍵或 `Shift` + 左鍵拖曳平移，並由 `clampPan()` 限制平移邊界，縮回 `1.0x` 時自動歸中。
   - **滑鼠光源微調**：滑鼠在視窗移動時平滑插值更新 `uLightMouseOffset`，即時微調棚燈主光位置。

## 4. 執行期資料流程

1. **啟動階段**：瀏覽器載入 `index.html` → 同步執行 `<script src="./assets-data.js">` 取得 `window.TURNTABLE_LIBRARY`（共 14 位角色）→ 初始化 WebGL Context、編譯 GLSL 著色器並建立 4 個重複利用的紋理單元 → 呼叫 `renderCharacterSwitcher()` 建立右側直向角色側邊欄 → 呼叫 `switchCharacter(0)` 載入預設角色。
2. **角色切換階段**：點擊右側角色按鈕 → 檢查 `decodedLibraryCache[id]` → 若未快取則動態注入 `./assets/<id>.js` → 平行解碼 `frames` 與 `alphaFrames` 為 `Image` 陣列 → 存入快取並呼叫 `applyDecodedBundle()` 更新尺寸、縮圖、HUD 資訊與強制重繪當前角度影格。
3. **每幀渲染迴圈（`animate`）**：
   - 依 `dt` 推進自動環繞角度（`36° × speed × dt`）並以最短弧度平滑插值 `angleDeg`。
   - `applyFrameForAngle(angleDeg)` 將 `0°–359°` 映射為影格索引 `idx`；僅當 `idx` 改變時呼叫 `uploadTexture()` 更新 GPU 紋理，同步更新底部角度滑桿與方位標籤（`正` / `右` / `背` / `左`）。
   - 平滑插值 `zoom`、`panX`、`panY` 與 `mouseLightOffset`，更新全部 Shader Uniforms 後執行 `gl.drawArrays(gl.TRIANGLE_STRIP, 0, 4)` 完成單幀輸出。
