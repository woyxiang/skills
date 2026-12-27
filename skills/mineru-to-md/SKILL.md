---
name: mineru-to-md
description: 用于阅读扫描版 PDF 等需要 OCR 的场景
---

# 文档批量转 Markdown

把一个目录下的 PDF / DOCX / DOC 用 MinerU 精准解析 API（vlm 模型）转成与源文件同目录同名的 `.md`

## 前置条件

- 环境变量 `MINERU_TOKEN`

## 用法

```sh
# 转换某目录下所有支持格式（默认当前目录）
python scripts/mineru_to_md.py --input <文档目录>

# 只处理路径含某子串的文件
python scripts/mineru_to_md.py --input refs --match Baker

# 覆盖已存在的 .md
python scripts/mineru_to_md.py --input refs --force
```

## 行为约定

- 输出与源文件同目录同名：`refs/Baker_1992.pdf` → `refs/Baker_1992.md`
- 已存在且非空的 `.md` 默认跳过；`--force` 覆盖
- PDF 超过 200 页自动按 190 页分片提交，解析完按序合并回同一个 `.md`
- 损坏 PDF（xref 坏）先用 `mutool clean` 修复再上传；修不好按原文件上传
- 断点续跑：批次状态存临时目录下的 `mineru-to-md/state.json`，中断后重跑同一命令即可续
- 结果 zip 只 Range 取其中最小的 `full.md`（整包回退），6 线程并发下载
- 解析参数：vlm 模型、表格/公式开启、language=ch

## 常见问题

- 想先小范围试跑 → 用 `--match` 过滤一两个文件
