# 360° 角色互動檢視器（Turntable Viewer）

一個專為本機離線瀏覽設計的 **360° 角色環繞互動檢視器**。不需啟動 `localhost` 伺服器、不依賴任何外部 CDN，只要在檔案總管中**雙擊 `index.html`**，即可透過 `file://` 協議直接載入去背角色並以 WebGL 即時渲染互動。

## 核心功能

### 1. 零伺服器、100% 離線自包含
- **避開 `file://` CORS 限制**：透過將影片抽幀與去背遮罩預先編碼為一般 `<script>` 可載入的 JavaScript 資料檔（`assets-data.js` 與 `assets/*.js`），徹底避免 WebGL 的 Tainted Canvas 與跨域報錯。
- **無外部 CDN 依賴**：全部樣式（毛玻璃工作室介面）與 WebGL GLSL 渲染管線皆直接內嵌於 `index.html`，離線環境也能秒開。
- **低 GPU 記憶體設計**：預載的影格存放於 JS `Image` 陣列中，旋轉角度時僅透過 `texImage2D` 替換 4 個固定紋理單元（Color / Depth / Normal / Alpha），不為每一幀額外配置 GPU 紋理。

### 2. 三種即時 GLSL 著色器顯示模式與 4 組打光預設
- **彩色 HD（預設）**：顯示高畫質去背角色，支援即時「動態打光」開關與 4 顆打光預設按鈕（**柔光棚拍**、**戲劇側光**、**冷暖雙色**、**逆光剪影**）。點擊預設會同步更新主光／輪廓光色溫、環境光、輪廓光強度與全部滑桿數值，並可繼續以滑桿微調光源角度、打光強度、曝光與高光銳利度，光源亦會隨滑鼠移動微調。
- **深度（Depth）**：14 位角色皆已內建由 **Depth Anything 3（DA3）主系列**多視角推論生成的真實 `depthFrames`（半解析度灰階、前景對齊去背遮罩、背景純黑歸零並經 360° 環形接縫平滑）；未提供時仍自動降級為 Shader 即時估算。
- **法線（Normal）**：由平滑後的多視角深度經前景正規化高斯平滑與 Sobel 梯度計算 OpenGL 切線空間 `normalFrames`（背景歸中性法線 `(128, 128, 255)`）；未提供時自動降級為多尺度 Sobel 即時運算。

### 3. 多角色切換、LRU 快取與去背支援（目前收錄 14 位角色）
- **右側直向角色切換側邊欄**：固定於畫面右側的毛玻璃捲動清單（附 `30×30` 去背縮圖與統一命名 `角色 1`～`角色 14`，窄螢幕 `< 720px` 自動收合為純縮圖直排），點擊即可動態載入對應角色。
- **LRU 記憶體快取上限**：已解碼的角色保留於 `decodedLibraryCache`（預設 `MAX_CACHED_CHARACTERS = 4`），超過上限時自動逐出最久未使用的角色以控制記憶體佔用，切回被逐出角色時會自動重新解碼載入。
- **統一旋轉方向**：全部 14 位角色皆已統一為「俯視鏡頭順時針環繞（人物逆時針自轉）」，且 `depthFrames`／`normalFrames` 與 `frames`／`alphaFrames` 維持 1:1 同步反序對齊。
- **支援多來源去背**：支援 WebM 原生透明通道無損解碼（`libvpx-vp9` / `alpha_mode=1`）、純黑底快速去背，以及 `rembg`（預設 `birefnet-general-lite` 模型）AI 自動去背。

### 4. 操作方式與快捷鍵

| 操作 | 功能 |
| :--- | :--- |
| 左鍵左右拖曳 / 單指滑動 | 360° 旋轉檢視（手動拖曳時會自動暫停自動環繞） |
| 滾輪 / 雙指捏合 | 1.0x ～ 4.0x 平滑縮放局部細節 |
| 右鍵拖曳 / `Shift` + 左鍵拖曳 | 放大狀態下平移檢視區域 |
| 雙擊畫面 / 點擊「放大觀察」 | 在 `1.0x` 與 `2.2x` 之間快速切換 |
| 點擊左下角第 1 幀縮圖 | 重置視角至 `0°` 並還原 `1.0x` 縮放 |
| `Space` | 切換「自動環繞」播放／暫停 |
| `←` / `→` | 逐幀微調水平視角 |
| `1` / `2` / `3` | 切換顯示模式（`1` 彩色 HD、`2` 深度、`3` 法線） |
| `R` | 重置縮放與平移位置 |

## 專案目錄結構

```text
orbit/
├── index.html               # 單檔離線檢視器（內嵌 CSS + 原生 WebGL GLSL 渲染器 + 右側角色列與底部控制面板）
├── assets-data.js           # 多角色清單 manifest（window.TURNTABLE_LIBRARY，目前收錄 14 位角色與縮圖）
├── assets/                  # 各角色獨立分檔素材（14 支，皆為 80 幀 608×1080 彩色＋Alpha＋半解析度真實深度／法線）
│   ├── camera_orbiting_frozen_subject_ae8d9_77c5de.js   # 角色 1 (ae8d9b10)
│   ├── camera_panning_around_frozen_sub__a7_0b0652.js   # 角色 2 (a7fe6fba)
│   ├── grok-video-0de184df-7ff3-4e2e-80d7-7_d904bb.js   # 角色 3 (0de184df)
│   ├── grok-video-5d47ce4b-f801-4584-86b8-2_e441ed.js   # 角色 4 (5d47ce4b)
│   ├── grok-video-701d2113-f9eb-46a2-94da-f_e0629a.js   # 角色 5 (701d2113)
│   ├── grok-video-88a42cfb-6c3f-41d1-a6d9-a_64f8e2.js   # 角色 6 (88a42cfb)
│   ├── grok-video-a445e283-943f-422d-b560-0_f3be7f.js   # 角色 7 (a445e283)
│   ├── grok-video-b205cbd7-1d8a-4679-827d-4_038975.js   # 角色 8 (b205cbd7)
│   ├── grok-video-c4a1a5d7-7334-4963-9f2e-e_2f5e25.js   # 角色 9 (c4a1a5d7)
│   ├── grok-video-c4d86931-318d-4aaf-a2b5-9_828b47.js   # 角色 10 (c4d86931)
│   ├── grok-video-c9516539-8f0a-4caf-9015-3_649a96.js   # 角色 11 (c9516539)
│   ├── grok-video-d64b6439-b6b1-4449-bcf0-5_52b7f2.js   # 角色 12 (d64b6439)
│   ├── grok-video-e94baeeb-05db-4699-9893-e_d4995b.js   # 角色 13 (e94baeeb)
│   └── grok-video-fb399d17-ea6b-43c1-8079-8_7acc05.js   # 角色 14 (fb399d17)
├── build_turntable.py       # 多影片自動抽幀、AI 去背、DA3 多視角深度／法線生成與增量打包腳本
├── .venv/                   # 專案獨立 Python 3.12 虛擬環境（含 rembg、Pillow、SciPy、PyTorch、Depth Anything 3；已加入 .gitignore）
├── videos/                  # 原始 360° 環繞影片檔（共 14 支 .mp4 / .webm；已加入 .gitignore）
├── .gitignore               # Git 忽略規則（忽略 videos/ 與 .venv/，保留執行期素材 assets/ 與 assets-data.js）
├── README.md                # 本說明文件
└── ARCHITECTURE.md          # 系統架構、模組與資料流程文件
```

## 快速啟動

### 直接開啟檢視器
1. 開啟本專案根目錄（`orbit/`）。
2. 直接**雙擊 `index.html`**（或將其拖曳至 Chrome / Safari / Edge 瀏覽器分頁）。
3. 畫面載入完成後即可拖曳旋轉、於右側角色側邊欄切換 14 位角色、調整打光或切換深度／法線模式。

### 新增或更新角色影片

將新的環繞影片（`.mp4`、`.mov`、`.webm`、`.m4v`）放入 `videos/` 子目錄後，在終端機執行：

```bash
cd <專案目錄>/orbit
./.venv/bin/python build_turntable.py
```

腳本會自動跳過已轉換且未異動的舊影片，只處理新增的影片並更新 `assets-data.js`。處理完成後重新整理瀏覽器分頁（`Cmd + R`）即可看到新角色。

#### 常用指令參數

| 參數 | 預設值 | 說明 |
| :--- | :--- | :--- |
| `--frames <N>` | `80` | 每支影片均勻抽取的總幀數 |
| `--max-edge <PX>` | `1080` | 影格長邊縮放上限（維持原始比例） |
| `--model <NAME>` | `birefnet-general-lite` | `rembg` 使用的去背模型名稱 |
| `--no-rembg` | `False` | 跳過 AI 去背（極速預覽模式） |
| `--force` | `False` | 忽略快取，強制重新轉換資料夾內所有影片 |
| `--with-depth` | `False` | 啟用 Depth Anything 3 主系列輸出真實 `depthFrames` 與 `normalFrames`（自動偵測 CUDA → MPS → CPU；已有去背快取時自動重用免重跑 rembg） |
| `--depth-model <NAME>` | `da3-small` | DA3 主系列模型（支援 `da3-small` / `da3-base` / `da3-large` / `da3-giant`，不支援 Mono/Metric 變體） |
| `--depth-scale <RATIO>` | `0.5` | 深度與法線輸出解析度縮放比例（預設半解析度壓低 Base64 體積） |
| `--depth-quality <Q>` | `75` | 深度與法線 JPEG 編碼品質（1–100） |
| `--only <關鍵字>` | `None` | 僅處理檔名或 ID 包含指定關鍵字的影片，適合單支測試且會保留其餘角色清單 |

常用範例：

```bash
# 單支影片補算 DA3 深度與法線（自動重用既有去背）
./.venv/bin/python build_turntable.py --with-depth --only ae8d9b10

# 批次補齊所有尚未包含深度／法線的角色
./.venv/bin/python build_turntable.py --with-depth

# 跳過 AI 去背並抽取 72 幀（極速預覽）
./.venv/bin/python build_turntable.py --no-rembg --frames 72
```

> **首次啟用 `--with-depth` 的 `.venv` 套件安裝**：
> ```bash
> ./.venv/bin/pip install torch torchvision huggingface_hub safetensors einops omegaconf addict opencv-python-headless
> ./.venv/bin/pip install --no-deps git+https://github.com/ByteDance-Seed/Depth-Anything-3.git
> ```
