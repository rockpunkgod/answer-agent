# 图像、OCR、PDF 和模型在 Windows 上的迁移

基线为测试版 `4a2558d`。下文的模型与 DLL 摘要直接取自该版解包目录。Rust 实现尚待逐项与该版本回放比对。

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

第 276 单的作文识图失败回退应把三个正确来源的图交给模型。第 277 单的两页稿只问语法，第 278 单的学生已理解另两篇，实际追问 C 篇。参考工作区 `E:/作业帮/tmp/269起真实业务影子-20261129` 已存 `fallback-276-4a2558d.json`、两单的 `retention-*-4a2558d.json` 和 `scope-handoff-*-4a2558d.json`，分别可核对图像摘要、页次和任务归属。每轮应从同一批原图与消息重建，两版独立使用临时存储，再用未参与迁移的新工单验一轮组三次。历史参照和新工单结果应分别记。本次仅核对了文件和源码，未执行模型推理、未操作聊天窗口，以上记录属于 Python 基线。
