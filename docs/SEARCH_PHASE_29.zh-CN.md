# P29 · DocReader 环境恢复与 PDF 原页验证

2026-12-29 · [阶段索引](SEARCH_ARCHITECTURE.zh-CN.md#正式阶段记录) · [变更记录](../CHANGELOG.md#unreleased)

## 本地运行环境

P28 目录发现测试在读取合成 Word 时抛出 Private DocReader runtime unavailable。直接加载固定的 Office 读取链曾定位到缺少 NumPy。Word 的 Docx2Parser 同时加载表格和 Markdown 解析模块。[原失败用例](../tests/test_catalogue_discovery.py#L133) · [模块加载](../src/library/document_revisions/_weknora_office_worker.py#L74)

本次在 P28 使用的本地 Python 3.12.13 测试虚拟环境中通过 uv 安装二进制包。按 WeKnora DocReader 的锁定版本选择 numpy 2.3.4、pandas 2.3.3、markitdown 0.1.3 的 docx 和 pptx 扩展、python-pptx 1.0.2、mammoth 1.11.0、cobble 0.1.4。含传递依赖共新增 20 个包。uv pip check 核对 106 个包，依赖兼容。ONNX Runtime 1.20.1 导入时对 Windows Server 2019 提示平台支持警告。[读取环境约定](PDF-PADDLE-OCR.md) · [Word 依赖](../scripts/deploy/weknora-docx-runtime/requirements.txt)

## 回归结果

各组有重复用例，按实际执行批次记录。测试使用工作树现状、合成输入和既有测试夹具。[私有清单验收](SEARCH_ACCEPTANCE.md)

| 范围 | 结果 | 耗时 |
| --- | --- | ---: |
| 单独复跑目录发现原件定位 | 1 项通过 | 7.07 秒 |
| P28 原筛选条件 | 165 项通过，20 项未选 | 25.06 秒 |
| 公盘扩展回归 | 196 项通过，1 项跳过 | 158.82 秒 |

扩展回归覆盖正文、分区、API、连接器、DocReader、OCR、版本、PDF 修订和自然问句九个测试文件。跳过项依赖 Linux 的 O_NOFOLLOW 描述符语义，留待 Linux 验收。[平台条件](../tests/test_share_index_connector.py#L200)

## 原页渲染与下一步

现有 PDFium 子进程可从标准输入读取 PDF 字节，按从 1 开始的物理页输出 JPEG。用三页不同颜色的合成 PDF 验证，第 1、2、3 页均输出 991 × 1400 像素的正确页面，第 0、4 页均拒绝且图像输出为空。单页耗时约 357–447 毫秒，含子进程启动。视觉模型辨读、真实公盘原页和图像引用仍待验证。[原页渲染器](../src/library/document_revisions/_page_image.py#L9)

P28 新增的 22 个私有工具候选都指向 PDF。建议在所有者隔离环境先验证单页回读。拟增加私有工具 share_read_page，输入为本会话候选 ID 和物理页号。由宿主按现有授权核对来源、解析计划、当前修订和原件摘要，经只读代理取得原件，核对读取回执后在内存渲染。向获准的视觉模型交付一页和证据 ID，随引用重验权限、摘要和页号。适用范围限所有者会话，OCR 继续用于解析归档与私有定位。[候选核验](../tools/share_agent.py#L149) · [只读代理](../src/library/share_index/connector.py#L223) · [原件摘要核对](../src/library/share_index/ocr_queue.py#L159)

工具协议和图像交付范围待确认。验收先覆盖越界、跨会话、换版和撤权，再从原问重新搜索这 5 题，记录候选变化、可回读率、物理页正确率、原页引用复开、回答正确性、拒答、延迟与费用。[P28 基线](SEARCH_PHASE_28.zh-CN.md)
