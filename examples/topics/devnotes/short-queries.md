# Short queries and page numbers / 短查询与页码

> 库：devnotes ｜ 建：editor 2026-12-01

## 导读【議】editor 2026-12-01

Two-character queries cannot use the trigram index [B01]; the commentary argues the slower scan is acceptable [B02], see [Y01].
The Operations Manual keeps printed and PDF pages apart [B03].

## 条目

- [B01]【書】guide_00002｜PDF 无｜印 2｜未回图｜适用：通用
  > 三元组索引无法回答少于三个字符的查询。
  白话：A trigram index cannot answer a query shorter than three characters.
- [B02]【書】guide_commentary_00001｜PDF 无｜印 无｜未回图｜适用：限定：large libraries only
  > In practice this is acceptable because short queries are rare and the scan stays inside one library.
- [B03]【書】manual_00004｜PDF 4｜印 2｜未回图｜适用：通用
  > Compare its checksum with the value recorded at backup time before replacing the live file.
- [Y01]【異】B01×B02｜补充｜editor 2026-12-01｜未裁
- [P01]【議】editor 2026-12-01
  This page is an example of the topic-page format; it is not a claim about any real system.

## 今人说法

- Example of a modern view: "short queries are rare" is an assumption, not a measurement.
