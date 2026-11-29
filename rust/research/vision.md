# 图像、OCR、PDF 和模型在 Windows 上的迁移

基线为测试版 `4a2558d`。模型与 DLL 摘要取自该版解包目录。以下记录包含原图、识别结果和归题的本地对照，文末列出样本范围。

## 原图到 OCR

| 入口（helpdesk/autopilot 下） | Rust 迁移和判等依据 |
| --- | --- |
| `images.py` 的 `find_original`、`retain_original`、`original_text` | 以原文件的字节计算 SHA-256，保留原扩展名（小写）；在同目录写临时文件，关闭后原子发布。先保留再 OCR。已保留原图、预览和记录图有各自来源。用缓存清理前后的首页摘要、页序和尺寸验证，解码后重新压缩会破坏这个身份。 |
| `vision.py` 的 `ocr`、`_pad_narrow`，`images.py` 的 `upright`、`photo_text` | Windows 版可从 Rust 调用同版本 ONNX Runtime C API。还须移植 RapidOCR 3.10.0 的缩放、检测框恢复、分类、字典解码、行排序。保持已有 RGB 输入及 RapidOCR 内部的通道处理，推理线程为 4/1；细行模式临时使用 0.25/0.45，并在同一把锁里恢复。高窄截图右填边缘中位色、框裁回原宽，upright 请求关闭方向分类。四向判页的字符数与横框条件、同分时的顺序均参与最终页向。对照每行文本、顺序、坐标以及依赖分数的最终分支。 |
| `vision.py` 的 `parse_chat`，`grading.py` 的 `_ink`，`reading_ink.py`、`bottom_ink.py`、`record_pages.py` | OpenCV Rust 绑定可调用原有形态学、连通域、轮廓及模板匹配算子。记录实际参数重载、输入通道、数值提升、坐标端点和像素舍入。Python wheel 带有原生实现，Rust 绑定仍需链接可用的 Windows OpenCV 库。检查每页候选框、页内题号、笔色、字母和跨页归属，单独比较 OCR 总字数不足以验收。 |

OCR 权重的 SHA-256 如下。同名替换也应按摘要区分。配置 `config.yaml` 的摘要为 `06623941e188461a0bc263fe16175cb5e5f6f6b01f4387e546d3a741569fc021`。

| 文件 | SHA-256 |
| --- | --- |
| ch_ppocr_mobile_v2.0_cls_mobile.onnx | e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c |
| PP-OCRv6_det_small.onnx | 090f04abcd9d9a7498bc4ebf677e4cb9bdce1fe4197ddb7e529f1ef44e1ff94f |
| PP-OCRv6_rec_small.onnx | 6f327246b50388f3c176ae304bd95767ea6dc0c9ae92153ef8cbe210b3c14884 |
| onnxruntime.dll | 68d0d5f502be4509e2a16f932627a95137d748b2fae519027f80125c0b1f550b |

推理入口、原识别器及图像算子见 [ONNX Runtime C API](https://onnxruntime.ai/docs/get-started/with-c.html)、[RapidOCR](https://github.com/RapidAI/RapidOCR)、[OpenCV Rust 绑定](https://github.com/twistedfall/opencv-rust)、[Pillow 的 EXIF 方向处理](https://pillow.readthedocs.io/en/stable/reference/ImageOps.html#PIL.ImageOps.exif_transpose)。

## 文档与模型材料

- `documents.py::_pdf` 用 pypdf 依次提取前 20 页，各页去空白再用换行连接。扫描件读不到正文时走已有反馈。搜索侧另经 `keyword_search.py::_pdf_match` 和 `_scan_page`，用 PDFium 以长边最多 1700、倍率最多 3 的比例渲染扫描页，释放页面、位图和渲染锁后才 OCR。候选 Rust 库 lopdf 可提取文本、pdfium-render 可调用随包 PDFium；两种文本抽取器对双栏、字体映射和读序不承诺等价。两条路径应分别对照试卷，检查摘录、题号及原文归属。PDFium DLL 的参考 SHA-256 为 `01be7a757183793f15eb35de9d9da424fc07d24b5560e8c3822f52812b2ad89a`。[pypdf 文本抽取边界](https://pypdf.readthedocs.io/en/stable/user/extract-text.html)、[lopdf](https://docs.rs/lopdf/latest/lopdf/struct.Document.html#method.extract_text)、[pdfium-render](https://docs.rs/pdfium-render/latest/pdfium_render/)。
- `writing_units.py::_photo_url` 处理 EXIF 和方向，用 Lanczos 缩图后以质量 88 编 JPEG，按照片归属生成 data URL。不同 JPEG 编码器即使同质量也须实测字节、尺寸及笔迹可见性。以原图摘要定位页，以提交的图像内容核对送模材料，记录编码字节差异。原模型响应来自自然来单或已留存的响应，在传输前截取两版请求即可对照。[Pillow 缩放滤镜](https://pillow.readthedocs.io/en/stable/handbook/concepts.html#filters)。
- `brain.py::DeepSeek._chat`、`model_transport.py::open_completion`、`grading.py::chat`、`local_intent.py::api` 分别覆盖 DeepSeek、U2 和本地 Ollama。保持角色与正文顺序、图片与题目对应、输出约束、超时、重试及用量回执的分类。作文图须使用配置允许的官方端点，保留已有重定向与代理策略，本地 Ollama 的回环地址验证和禁代理同样要移植。对照传输前请求的模型、消息数组和内容块，再以历史成功、超时、拒绝等回执核对处理分支。缓存只凭自然业务回执认定，不能从离线前缀相同推算实际命中率。[DeepSeek 前缀缓存](https://api-docs.deepseek.com/guides/kv_cache/)、[Ollama 聊天 API](https://docs.ollama.com/api/chat)、[reqwest 重定向策略](https://docs.rs/reqwest/latest/reqwest/redirect/struct.Policy.html)。

## 真实业务对照入口

第 276 单的作文识图失败回退应交付三张来源相符的图。第 277 单的两页稿只问语法，第 278 单的学生已理解另两篇，实际追问 C 篇。原有回退和任务归属证据位于 `E:/作业帮/tmp/269起真实业务影子-20261129` 中的 `fallback-276-4a2558d.json`、`retention-*-4a2558d.json` 和 `scope-handoff-*-4a2558d.json`。

## 原生实现回放

本地构建使用 `cargo build --release --manifest-path rust/vision/Cargo.toml --features ocr --examples`。加载 x64 MSVC 工具链后用 `rust/vision/use-windows-deps.ps1` 配置本工作区依赖。JPEG 使用静态 libjpeg-turbo 3.1.4.1，图像算子使用 OpenCV 4.13 原生库。本机 `opencv_world4130.dll` 的 SHA-256 为 `d6ad6fcc7908e8e90625fa8614d0480b111d7cc887054ed01a3ed2ad5f872d79`。批量识别时，等高宽比裁片的分组次序会改变模型的补边宽度，因此按 NumPy 2.4.6 实际使用的 x86-simd-sort 提交 `5adb33411f3cea8bdbafa9d91bd75bc4bf19c7dd` 构建。[libjpeg-turbo](https://github.com/libjpeg-turbo/libjpeg-turbo/releases/tag/3.1.4.1)、[OpenCV](https://github.com/opencv/opencv/releases/tag/4.13.0)、[NumPy](https://github.com/numpy/numpy/tree/v2.4.6/numpy/_core/src/npysort)、[x86-simd-sort](https://github.com/intel/x86-simd-sort/tree/5adb33411f3cea8bdbafa9d91bd75bc4bf19c7dd)。

对照脚本位于 `rust/vision/tests`。数据库以只读模式打开，需要写工单时只写临时副本。识别使用已安装的本地 ONNX 权重，历史 U2 识图回执直接从留档读取。该组检查的付费调用数为 0。

| 对照入口 | 已核对的真实输入和结果 |
| --- | --- |
| `verify_photos.py`、`verify_paper.py` | 第 276–280 单 13 对原图及缩略图，26 份解码像素逐字节相同，52 份粗、细图像特征摘要相同。三轮每轮均找回相同的 13 份原图。13 页四向选页、分栏和整页 OCR 输出全部相同。后续新收的第 281、283 单 5 页从原始文件重跑，5 页选定方向、完整 OCR 字符串及其摘要相同。 |
| `verify_recognizer.py`、`verify_page.py` | 65 份实际裁片分别开启、关闭方向分类，130 份文本及置信度相同。整页常规模式 123 行、细行模式 141 行，两版每行的框、顺序、文字和分数完全相同。 |
| `verify_ink.py`、`verify_mark_ownership.py`、`verify_mark_records.py` | 13 单 24 页、64 个候选框，颜色、蒙版、黑笔和订正分色以及候选区域皆相同。第 209 单剔除笔杆后将浅红 C 归到第 2 题，广告卷第 31 题识别黑 C 被划、红 A 写在页底。两单合计 3 页，三轮共 9 份从原图重建的最终入档记录与基线逐字段一致。 |
| `verify_gap_pages.py`、`verify_checked_pages.py` | 276 对真实相邻页中，仅第 217 单图 3–4 符合七选五跨页条件，七个候选字母及内容全同。215 份原图与判卷留档的复核结果全同。第 210 单三轮分别恢复第 9、10、12、13 题红笔 D、B、D、C，并恢复第 14 题原版面 D 选项标签。 |
| `verify_prepare.py`、`verify_has_marks.py` | 截至第 283 单，260 单重新准备原图、裁片、判型和订正材料，逐项一致。第 280、281 单各跑三轮，整份阅读补文分别为 1,753、3,166 字，完全一致。33 张卷面判断中，两版都认出 21 张有批改，包括第 116 单的浅红笔和第 115 单的黑笔反例。 |
| `verify_stacked.py`、`verify_grade_looks.py` | 第 230 单原卷三个历史轮次独立复核，六张跨题笔迹分行图像素相同，四题订正均为 B、A、A、C。230 份试卷的 920 份 U2 既有半页识图回执重新组合，产生的 1,913 条结果逐字段一致。 |
| `verify_grade_views.py` | 第 115、116、202、209、210、230、281 单的 10 张原图重建，40 个半页、33 个彩笔特写及 33 个手写答案特写的 JPEG、题号和题干均一致。已修正编号 R 和数字笔画交叠处的透明度合成。 |
| `verify_photo_url.py`、`verify_photo_fallback.py` | 第 276、279 单 7 份原图以 512、1,600、2,048 三种长边编码，21 组完整图片请求一致。第 169、276 单三项作文任务回退，逐项核对页码、图注和实发图片哈希。 |
| `verify_upload.py` | 416 份原图，380 份两家服务都保留原字节，19 份仅作业帮缩图，17 份两家都缩图。两版实际会上传的字节完全相同。另核验两份中断文件及一份限制更低的 JPEG。未上传文件。 |

本机原版使用 FreeType 2.14.3。给批改框绘制 R 编号时，Rust 使用同版字体栅格化库，从运行机器读取 Arial。无该字体时使用 Pillow 默认 Aileron 的数字字形。构建源目录为 `freetype-VER-2-14-3`，与 `x86-simd-sort` 并列，也可通过 `FREETYPE_SOURCE` 指定。GitHub 标签存档的 SHA-256 为 `dc49de6b01a266eef4876a4dd34d9842c475d3e28ff2eff63bd2fb760ab56261`。[FreeType 2.14.3](https://github.com/freetype/freetype/releases/tag/VER-2-14-3)、[Pillow 字形合成](https://github.com/python-pillow/Pillow/blob/12.2.0/src/_imagingft.c)、[Aileron](https://dotcolon.net/fonts/aileron/)。

## 清理回执与作文送模材料

- `verify_cleaned.py` 从 293 份既有付费回执的原始图像字段重建 PNG。两版 293 份像素与 293 个落盘文件 SHA-256 分别相同。第一次仅 87 个文件哈希相同，原因是压缩流的输出缓冲大小不同。保留 Pillow 的 65,536 字节边界后，余下 206 份缓存键恢复一致。构建使用 zlib-ng 2.3.3 的 zlib 兼容模式，存档 SHA-256 为 `f9c65aa9c852eb8255b636fd9f07ce1c406f061ec19a2e7d508b318ca0c907d1`。[zlib-ng 2.3.3](https://github.com/zlib-ng/zlib-ng/releases/tag/2.3.3)
- `verify_writing.py` 对照 36 份作文清点回执、57 单的材料重新绑定、11 个任务的图文送模包和 8 份完整写作用户消息。首次清点请求复用第 124、200、203 单各自留存的实际回执，两版的原图编码、提示、输出预算与规范化单元一致。第 286 单首次作为留出时沿用了线上实际经过的写作来源通道。应用文绑定图 13、16，续写绑定图 14、15，两份送模前文字逐字相同。该单没有独立库存回执。所有比较均在本地进行，新增付费请求 0。
