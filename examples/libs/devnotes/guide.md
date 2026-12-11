# Local Full-Text Search Notes / 本地全文检索笔记

〔p.1〕

## 1. Why trigram / 为什么用三元组分词

SQLite FTS5 ships a trigram tokenizer. It indexes every run of three characters, so the same index works for English words and for Chinese text, which has no spaces between words.

SQLite 的 FTS5 自带 trigram 分词器。它把每三个连续字符记为一个索引单位，所以同一份索引既能检索英文单词，也能检索词与词之间没有空格的中文。

〔p.2〕

## 2. Short queries / 短查询

A trigram index cannot answer a query shorter than three characters. For one- or two-character queries the engine falls back to a LIKE scan over the chunk table.

三元组索引无法回答少于三个字符的查询。遇到一两个字的查询，引擎退回到对片段表的逐行扫描，例如只查「索引」两个字的时候。

〔p.3〕

## 3. Page numbers / 页码

Printed page numbers rarely equal PDF page numbers. Front matter, blank pages and two-page scans all shift the count. Every chunk keeps both numbers so a reader can open the right page of the original file.

印刷页码很少等于 PDF 页码。前言、空白页和双页扫描都会造成偏移。每个片段同时记录两种页码，读者据此打开原件的正确一页。

> （注）A two-page scan puts two printed pages on one PDF page; the engine calls this a spread.
